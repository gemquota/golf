import csv, datetime, json, random, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

import config, db, server
from account_scheduler import partition_urls_by_account
from run_progress import RunProgress
from state_persistence import atomic_write_json
import network as net
from errors import normalize_error_code
from scrape_worker import (
    classify_error,
    is_retryable_error,
    ensure_site,
    mark_site_result,
    process_bonus,
    try_scrape,
)

RAW_DIR = Path("data/raw_responses")
TMP_DIR = Path("data")
DEBUG_DIR = Path("data/debug")
ACCOUNT_SUCCESS = Path("data/account_success.json")
ACCOUNT_STATE = Path("data/account_state.json")
ACCOUNT_SUCCESS_LOCK = threading.Lock()
ERROR_REPORT_LOCK = threading.Lock()
SITE_ERRORS_CSV = Path("data/site_errors.csv")
PROBE_ATTEMPTS_CSV = Path("data/probe_attempts.csv")
PROBE_ATTEMPT_LOCK = threading.Lock()
CURRENT_RUN_ID = None
CURRENT_RUN_ACCOUNT_RESULTS = {}
CAPTCHA_QUEUE = Path("data/captcha_required.txt")

# Back-compat aliases for callers/tests that imported these from scraper.
try_scrape_url = try_scrape


def _load_json_mapping(path):
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(data, dict):
            return {}
        for item in data.values():
            if isinstance(item, dict):
                for key in ("last_error_code", "attempted_error_codes"):
                    if key in item:
                        value = item[key]
                        item[key] = ([normalize_error_code(code) for code in value]
                                     if isinstance(value, list) else normalize_error_code(value))
        return data
    except Exception:
        return {}


def load_account_successes():
    """Derive scheduler associations from canonical account_state.

    account_success.json is read only as a one-time legacy fallback for older
    installations; new successful associations are written only to
    account_state.json.
    """
    with ACCOUNT_SUCCESS_LOCK:
        state = _load_json_mapping(ACCOUNT_STATE)
        registered = {
            url: item.get("account_id")
            for url, item in state.items()
            if isinstance(item, dict)
            and item.get("status") == "registered"
            and item.get("account_id")
        }
        legacy = _load_json_mapping(ACCOUNT_SUCCESS)
        legacy.update(registered)
        return legacy


def _save_account_state_locked(data):
    atomic_write_json(ACCOUNT_STATE, data)


def record_probe_attempt(url, account_id, attempt_number, outcome, error_code=None, exception=None):
    """Append each worker retry observation without conflating error namespaces."""
    checked_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")
    message = " ".join(str(exception).split())[:1000] if exception is not None else ""
    error_type = type(exception).__name__ if exception is not None else ""
    with PROBE_ATTEMPT_LOCK:
        PROBE_ATTEMPTS_CSV.parent.mkdir(parents=True, exist_ok=True)
        needs_header = not PROBE_ATTEMPTS_CSV.exists() or PROBE_ATTEMPTS_CSV.stat().st_size == 0
        with PROBE_ATTEMPTS_CSV.open("a", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=[
                "timestamp", "run_id", "url", "account_id", "attempt_number",
                "outcome", "error_code", "error_type", "message",
            ])
            if needs_header:
                writer.writeheader()
            writer.writerow({
                "timestamp": checked_at, "run_id": CURRENT_RUN_ID or "",
                "url": url, "account_id": account_id,
                "attempt_number": attempt_number, "outcome": outcome,
                "error_code": error_code if error_code is not None else "",
                "error_type": error_type, "message": message,
            })
        if outcome != "retrying":
            CURRENT_RUN_ACCOUNT_RESULTS[(url, account_id)] = error_code


def record_site_error(url, account_id, error_code, exception):
    """Append non-authentication failures using the shared error registry."""
    error_code = normalize_error_code(error_code)
    if error_code == "S03":
        return
    from errors import get_error
    definition = get_error(error_code)
    category = definition.label.lower().replace(" ", "_") if definition else "unknown_error"
    checked_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    message = " ".join(str(exception).split())[:1000]
    with ERROR_REPORT_LOCK:
        SITE_ERRORS_CSV.parent.mkdir(parents=True, exist_ok=True)
        needs_header = not SITE_ERRORS_CSV.exists() or SITE_ERRORS_CSV.stat().st_size == 0
        with SITE_ERRORS_CSV.open("a", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=[
                "timestamp", "url", "account_id", "error_code", "category", "message"
            ])
            if needs_header:
                writer.writeheader()
            writer.writerow({
                "timestamp": checked_at, "url": url, "account_id": account_id,
                "error_code": error_code, "category": category, "message": message,
            })
        if error_code == "P02" and "captcha" in message.lower():
            CAPTCHA_QUEUE.parent.mkdir(parents=True, exist_ok=True)
            existing = set(
                line.strip() for line in CAPTCHA_QUEUE.read_text(encoding="utf-8").splitlines()
            ) if CAPTCHA_QUEUE.exists() else set()
            if url not in existing:
                with CAPTCHA_QUEUE.open("a", encoding="utf-8") as stream:
                    stream.write(url + "\n")


def record_account_success(url, account_id):
    """Persist a verified association and an auditable recovery transition."""
    verified_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    with ACCOUNT_SUCCESS_LOCK:
        state = _load_json_mapping(ACCOUNT_STATE)
        previous = state.get(url, {})
        previous_status = previous.get("status") if isinstance(previous, dict) else None
        history = list(previous.get("transitions", [])) if isinstance(previous, dict) else []
        if previous_status != "registered" or previous.get("account_id") != account_id:
            history.append({
                "from": previous_status or "unknown",
                "to": "registered",
                "at": verified_at,
                "account_id": account_id,
                "evidence": "successful_authenticated_scrape",
            })
        state[url] = {
            **(previous if isinstance(previous, dict) else {}),
            "status": "registered",
            "account_id": account_id,
            "verified_at": verified_at,
            "last_verified_at": verified_at,
            "last_attempt_at": verified_at,
            "last_error_code": None,
            "status_changed_at": verified_at if previous_status != "registered" else previous.get("status_changed_at", verified_at),
            "transitions": history[-20:],
        }
        _save_account_state_locked(state)


def record_account_discovery_result(url, attempted_codes, all_accounts_attempted=False):
    """Record account discovery while preserving positive evidence and transitions."""
    checked_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    codes = [normalize_error_code(code) for code in (attempted_codes or [])]
    conclusive_failures = all_accounts_attempted and bool(codes) and all(normalize_error_code(code) == "S03" for code in codes)
    with ACCOUNT_SUCCESS_LOCK:
        state = _load_json_mapping(ACCOUNT_STATE)
        previous = state.get(url, {})
        if not isinstance(previous, dict):
            previous = {}
        previous_status = previous.get("status")
        # A confirmed account association is stronger evidence than a later
        # incomplete or unsuccessful discovery pass.
        if previous_status == "registered" and previous.get("account_id"):
            previous["last_attempt_at"] = checked_at
            previous["last_error_code"] = codes[-1] if codes else None
            previous["attempted_error_codes"] = codes
            state[url] = previous
        else:
            new_status = "unregistered" if conclusive_failures else "unknown"
            history = list(previous.get("transitions", []))
            if previous_status != new_status:
                history.append({
                    "from": previous_status or "unknown",
                    "to": new_status,
                    "at": checked_at,
                    "evidence": "all_attempted_accounts_rejected" if conclusive_failures else "inconclusive_attempts",
                    "error_codes": codes,
                })
            previous.update({
                "status": new_status,
                "account_id": None,
                "verified_at": None,
                "classified_at": checked_at if conclusive_failures else previous.get("classified_at"),
                "last_attempt_at": checked_at,
                "last_error_code": codes[-1] if codes else None,
                "attempted_error_codes": codes,
                "attempt_count": int(previous.get("attempt_count", 0) or 0) + len(codes),
                "status_changed_at": checked_at if previous_status != new_status else previous.get("status_changed_at", checked_at),
                "transitions": history[-20:],
            })
            state[url] = previous
        _save_account_state_locked(state)

def worker(chunk_id, stats, stats_lock, total_tasks, ip_score, record_raw, worker_count, tasks, proxy_pool, on_update):
    """Run one worker batch and always release its HTTP session."""
    session = net.create_session(random.choice(proxy_pool) if proxy_pool else None)
    try:
        return _worker_tasks(
            session, chunk_id, stats, stats_lock, total_tasks, ip_score,
            record_raw, worker_count, tasks, proxy_pool, on_update,
        )
    finally:
        session.close()


def _worker_tasks(scraper_session, chunk_id, stats, stats_lock, total_tasks, ip_score, record_raw, worker_count, tasks, proxy_pool, on_update):
    for sequence, batch_position, url, username, password, account_id in tasks:
        if server.STOPPED:
            break
        while server.PAUSED and not server.STOPPED:
            time.sleep(0.5)
        if server.STOPPED:
            break

        current_index = sequence

        ensure_site(url)
        start_time = time.perf_counter()
        time.sleep(random.uniform(config.MIN_DELAY, config.MAX_DELAY))

        html_content = ""
        success = False
        error_code = 0
        exception = None
        site_bonuses = 0
        site_new = 0
        max_retries = 3

        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    scraper_session.timeout = config.TIMEOUT + (attempt * 10)
                    time.sleep(min(30.0, 1.5 * (2 ** (attempt - 1)) + random.uniform(0.0, 0.5)))

                success, html_content, site_bonuses, site_new = try_scrape(
                    scraper_session, url, username, password,
                    record_raw=record_raw, chunk_id=chunk_id, write_csv=True,
                )
                record_probe_attempt(url, account_id, attempt + 1, "scrape_success", 200)
                break

            except Exception as exc:
                exception = exc
                error_code = classify_error(exception)
                will_retry = is_retryable_error(exception) and attempt < max_retries - 1
                record_probe_attempt(
                    url, account_id, attempt + 1,
                    "retrying" if will_retry else ("authentication_rejected" if normalize_error_code(error_code) == "S03" else "failed"),
                    error_code, exception,
                )
                if not will_retry:
                    record_site_error(url, account_id, error_code, exception)
                    mark_site_result(url, error_code)
                    with stats_lock["stats"]:
                        stats["failures"] += 1

                    if error_code in ("P01", "P02", "S02"):
                        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
                        safe_url = url.replace("https://", "").replace("/", "_")
                        timestamp_string = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
                        if html_content:
                            (DEBUG_DIR / f"E{error_code}_{timestamp_string}_{safe_url}.html").write_text(html_content)
                        diagnostics = getattr(exception, "diagnostics", None)
                        if isinstance(diagnostics, dict):
                            (DEBUG_DIR / f"E{error_code}_{timestamp_string}_{safe_url}.json").write_text(
                                json.dumps(diagnostics, indent=2, ensure_ascii=False) + "\n",
                                encoding="utf-8",
                            )

                    db.log_event(f"E{error_code}", url, str(exception))
                    break
                else:
                    continue

        if success:
            record_account_success(url, account_id)
            with stats_lock["stats"]:
                stats["total_bonuses"] += site_bonuses
                stats["successes"] += 1
                stats["new_bonuses"] += site_new

            mark_site_result(url, 200)

            if on_update:
                on_update({
                    "index": current_index,
                    "batch_index": batch_position,
                    "worker_number": chunk_id + 1,
                    "successes": stats["successes"],
                    "failures": stats["failures"],
                    "total_bonuses": stats["total_bonuses"],
                    "site_url": url,
                    "account_id": account_id,
                    "account_username": username,
                    "status_message": "DONE",
                    "site_bonuses_gt_zero": site_bonuses,
                    "N": total_tasks,
                    "elapsed": time.perf_counter() - start_time,
                    "ip_score": ip_score,
                    "site_new_bonuses": site_new,
                    "total_new_bonuses": stats["new_bonuses"],
                    "nw": worker_count
                })
        elif on_update:
            on_update({
                "index": current_index,
                "batch_index": batch_position,
                "worker_number": chunk_id + 1,
                "successes": stats["successes"],
                "failures": stats["failures"],
                "total_bonuses": stats["total_bonuses"],
                "site_url": url,
                "account_id": account_id,
                "account_username": username,
                "status_message": f"E{error_code}" if error_code else "FAIL",
                "site_bonuses_gt_zero": 0,
                "N": total_tasks,
                "elapsed": time.perf_counter() - start_time,
                "ip_score": ip_score,
                "error_details": str(exception),
                "total_new_bonuses": stats["new_bonuses"],
                "nw": worker_count
            })

def _run_scrape(on_update=None, on_launcher=None, on_completion=None):
    global CURRENT_RUN_ID, CURRENT_RUN_ACCOUNT_RESULTS
    CURRENT_RUN_ID = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")
    CURRENT_RUN_ACCOUNT_RESULTS = {}
    resume_mode = "-r" in sys.argv
    shuffle_mode = "-s" in sys.argv
    verbose_index = sys.argv.index("-v") if "-v" in sys.argv else -1
    record_raw_responses = verbose_index >= 0 and verbose_index + 1 < len(sys.argv) and sys.argv[verbose_index + 1] == "max"

    url_list, account_list = config.parse_account_records(shuffle_mode)
    execution_stats = {"index": 0, "successes": 0, "failures": 0, "total_bonuses": 0, "new_bonuses": 0}
    if not url_list:
        raise RuntimeError(
            "No scraper URLs were loaded from in/config/urls.txt. "
            "Restore or populate that file before running Golf."
        )
    if not account_list:
        raise RuntimeError(
            "No usable scraper accounts are configured. Add non-empty u and p "
            "values under [U1] in in/config/config.local.ini, or set "
            "GOLF_U1_USER and GOLF_U1_PASS. The committed config.ini is an empty template."
        )
    if resume_mode:
        # datetime(), unlike date(), enforces a true rolling 24-hour window.
        completed_urls = {
            row[0]
            for row in db.execute(
                "SELECT url FROM sites WHERE updated_at > datetime('now','-1 day') AND error_code=200"
            )
        }
        url_list = [url for url in url_list if url not in completed_urls]

    if not url_list:
        print("No URLs need scraping: every configured URL was successful within the resume window.")
        server.IS_RUNNING = False
        if on_completion:
            on_completion(execution_stats)
        return None
    thread_locks = {"index": threading.Lock(), "stats": threading.Lock()}
    ip_score, _ = net.check_ip_reputation(config.ABUSEIPDB_KEY)
    proxy_list = config.load_proxies()

    run_timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    final_csv_path = TMP_DIR / f"bonuses_{run_timestamp}.csv"
    db._init_csv(str(final_csv_path))

    next_attempt_sequence = 0
    # Progress is run-wide, not reset for each sequential account cohort or S03 fallback.
    run_progress = RunProgress(len(url_list))

    def process_url_batch(current_url_list, account_index=0):
        if not current_url_list:
            return
        account_id, username, password = account_list[account_index]
        nonlocal next_attempt_sequence
        task_list = []
        for batch_position, url in enumerate(current_url_list, start=1):
            next_attempt_sequence += 1
            task_list.append((next_attempt_sequence, batch_position, url, username, password, account_id))
        max_workers = config.SCRAPE_WORKERS
        num_workers = min(max_workers, len(task_list))
        task_chunks = [task_list[i::num_workers] for i in range(num_workers)]

        if server.STOPPED:
            return
        # Workers finish concurrently; emit their results in task order.
        pending_updates = {}
        next_display_position = [1]
        display_lock = threading.Lock()
        csv_flush_lock = threading.Lock()

        def flush_completed_worker_csv(data):
            # Each worker writes only to its own temporary CSV. Its callback runs
            # after the site scrape has finished, so that worker's file is safe
            # to drain without waiting for the entire worker batch to finish.
            worker_index = max(0, int(data.get("worker_number", 1)) - 1)
            temp_file_path = TMP_DIR / f"tmp_{worker_index}.csv"
            with csv_flush_lock:
                if not temp_file_path.exists() or temp_file_path.stat().st_size == 0:
                    return
                with temp_file_path.open("r+", newline="", encoding="utf-8") as stream:
                    rows = list(csv.DictReader(stream, fieldnames=db.HEADERS))
                    stream.seek(0)
                    stream.truncate()
                for csv_row in rows:
                    db.append_csv_row(csv_row, str(final_csv_path))

        def ordered_update(data):
            flush_completed_worker_csv(data)
            if not on_update:
                return
            position = data.get("batch_index")
            with display_lock:
                pending_updates[position] = data
                while next_display_position[0] in pending_updates:
                    ready = pending_updates.pop(next_display_position[0])
                    next_display_position[0] += 1
                    on_update(run_progress.apply(ready))

        with ThreadPoolExecutor(max_workers=num_workers) as executor:
            futures = [
                executor.submit(
                    worker, i, execution_stats, thread_locks, len(task_list),
                    ip_score, record_raw_responses, num_workers, task_chunks[i],
                    proxy_list, ordered_update
                )
                for i in range(num_workers)
            ]
            for future in futures:
                future.result()

        for i in range(num_workers):
            temp_file_path = TMP_DIR / f"tmp_{i}.csv"
            if temp_file_path.exists():
                with temp_file_path.open(newline="") as csv_file:
                    for csv_row in csv.DictReader(csv_file, fieldnames=db.HEADERS):
                        db.append_csv_row(csv_row, str(final_csv_path))
                temp_file_path.unlink()

    if on_launcher:
        on_launcher(len(url_list), len(proxy_list), min(config.SCRAPE_WORKERS, len(url_list)), shuffle_mode, ip_score)

    # Honour verified URL/account associations before discovery. Unknown URLs
    # start with U1; known URLs start with the account that last succeeded.
    known_successes = load_account_successes()
    original_known_by_account, unknown_urls = partition_urls_by_account(
        url_list, known_successes, len(account_list),
        account_ids=[record[0] for record in account_list],
    )
    # Persisted site status is historical state, not evidence that this run
    # attempted the URL. Keep all scheduling decisions scoped to this run.
    run_success_urls = set()
    run_error_codes = {}

    attempted_accounts = {url: set() for url in url_list}
    attempted_codes = {url: [] for url in url_list}

    def run_account_batch(urls, account_index):
        pending = [url for url in urls if url in attempted_accounts and
                   url not in run_success_urls and
                   account_index not in attempted_accounts[url]]
        if not pending or server.STOPPED:
            return
        random.shuffle(pending)
        account_id = account_list[account_index][0]
        process_url_batch(pending, account_index)
        for url in pending:
            # Do not infer an attempt from a stale sites row. Workers may have
            # skipped queued tasks after pause/stop; only a terminal observation
            # recorded by this run counts as an attempted account.
            key = (url, account_id)
            if key not in CURRENT_RUN_ACCOUNT_RESULTS:
                continue
            attempted_accounts[url].add(account_index)
            code = CURRENT_RUN_ACCOUNT_RESULTS[key]
            run_error_codes[url] = code
            if code == 200:
                run_success_urls.add(url)
            attempted_codes[url].append(code)

    # Process known account cohorts sequentially (U1 through U5). URLs are
    # shuffled within each cohort, and each URL keeps its verified account first.
    known_account_order = sorted(original_known_by_account)
    for account_index in known_account_order:
        if server.STOPPED:
            break
        run_account_batch(original_known_by_account[account_index], account_index)

    # Unknown URLs use the primary account for discovery.
    if not server.STOPPED:
        run_account_batch(unknown_urls, 0)

    # Only explicit S03 authentication rejections permit account rotation.
    # Network failures, timeouts, CAPTCHA and merchant errors never trigger it.
    for account_index in range(len(account_list)):
        if server.STOPPED:
            break
        fallback_urls = [
            url for url in url_list
            if normalize_error_code(run_error_codes.get(url)) == "S03"
            and account_index not in attempted_accounts[url]
        ]
        run_account_batch(fallback_urls, account_index)

    # Persist the aggregate discovery outcome. A URL is labelled unregistered
    # only when every attempted account produced the explicit S03 rejection.
    for url in url_list:
        if attempted_codes[url] and url not in run_success_urls:
            complete_discovery = (
                not server.STOPPED
                and len(attempted_accounts[url]) == len(account_list)
            )
            record_account_discovery_result(
                url, attempted_codes[url],
                all_accounts_attempted=complete_discovery,
            )

    if SITE_ERRORS_CSV.exists():
        with SITE_ERRORS_CSV.open(newline="", encoding="utf-8") as stream:
            error_count = max(0, sum(1 for _ in stream) - 1)
        print(f"Non-authentication error report: {SITE_ERRORS_CSV} ({error_count} recorded events)")
    if CAPTCHA_QUEUE.exists():
        captcha_count = sum(1 for line in CAPTCHA_QUEUE.read_text(encoding="utf-8").splitlines() if line.strip())
        print(f"Manual CAPTCHA review queue: {CAPTCHA_QUEUE} ({captcha_count} sites pending)")
    reconciliation_report = TMP_DIR / "bonus_reconciliation.csv"
    if reconciliation_report.exists():
        print(f"Per-site bonus reconciliation report: {reconciliation_report}")

    server.IS_RUNNING = False
    if on_completion:
        on_completion(execution_stats)
    return final_csv_path


def run_scrape(on_update=None, on_launcher=None, on_completion=None):
    """Run a scrape while guaranteeing process state and worker temp cleanup."""
    server.IS_RUNNING = True
    try:
        return _run_scrape(on_update, on_launcher, on_completion)
    except BaseException:
        for temporary in TMP_DIR.glob("tmp_*.csv"):
            try:
                temporary.unlink()
            except OSError:
                pass
        raise
    finally:
        server.IS_RUNNING = False

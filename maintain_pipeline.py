#!/usr/bin/env python3
"""Maintain URL health, quarantine history, account inventory and scrape exports.

Only URLs with a recorded attempt in the completed run are evaluated. A URL is
quarantined after failed attempts span at least 72 hours; skipped URLs never
accumulate failures. SQLite CURRENT_TIMESTAMP is UTC, so run markers are UTC.
"""
import csv
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from bonus_scoring import number
from errors import normalize_error_code

DB = Path("data/base.db")
URLS = Path("in/config/urls.txt")
DOWN = Path("in/config/down.txt")
STATE = Path("data/site_state.json")
ACCOUNT_STATE = Path("data/account_state.json")
ACCOUNT_SUCCESS = Path("data/account_success.json")  # legacy migration fallback
PROBE_ATTEMPTS = Path("data/probe_attempts.csv")
ACCOUNTS = Path("data/accounts.csv")
HISTORY = Path("data/bonus_history.csv")
THREE_DAYS = dt.timedelta(hours=72)
UTC = dt.timezone.utc


def now():
    return dt.datetime.now(UTC)


def parse_dt(value):
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        value = dt.datetime.fromisoformat(text)
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def fmt(value):
    parsed = value if isinstance(value, dt.datetime) else parse_dt(value)
    if not parsed:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


def sql_timestamp(value):
    parsed = value if isinstance(value, dt.datetime) else parse_dt(value)
    parsed = parsed or now()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def load_lines(path):
    if not path.exists():
        return []
    return [
        line.strip() for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def unique(values):
    return list(dict.fromkeys(values))


def load_json(path, default):
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else default
        return value if isinstance(value, type(default)) else default
    except (OSError, ValueError, TypeError):
        return default


def atomic_write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def save_json(path, value):
    atomic_write(path, json.dumps(value, indent=2, sort_keys=True) + "\n")


def save_lines(path, values):
    values = unique(values)
    atomic_write(path, "\n".join(values) + ("\n" if values else ""))


def account_phone_map():
    try:
        import config
        result = {}
        for section in config.config_parser.sections():
            if section.startswith("U"):
                user = config._env(f"GOLF_{section.upper()}_USER") or config.config_parser[section].get("u", "")
                if user:
                    result[section] = str(user)
        return result
    except Exception:
        return {}


def _attempts_for_run(run_started):
    if not DB.exists():
        return {}
    started = parse_dt(run_started) or now()
    marker = sql_timestamp(started)
    conn = sqlite3.connect(DB)
    try:
        rows = conn.execute(
            "SELECT url, error_code, updated_at FROM sites WHERE updated_at IS NOT NULL AND updated_at >= ? ORDER BY updated_at",
            (marker,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    attempts = {}
    for url, error_code, timestamp in rows:
        checked = parse_dt(timestamp)
        if url and checked:
            attempts[url] = {
                "error_code": normalize_error_code(error_code), "checked_at": checked,
                "reachable_at": None, "reachable_code": None,
            }

    # The sites table stores only the latest account result for each URL.
    # Preserve any positive reachability evidence from earlier account/retry
    # attempts in this run so a later proxy/transport failure cannot erase it.
    if PROBE_ATTEMPTS.exists():
        try:
            with PROBE_ATTEMPTS.open("r", newline="", encoding="utf-8") as stream:
                for row in csv.DictReader(stream):
                    url = row.get("url")
                    checked = parse_dt(row.get("timestamp"))
                    try:
                        code = normalize_error_code(row.get("error_code", ""))
                        if code == "304" and (
                            row.get("outcome") == "authentication_rejected"
                            or row.get("error_type") == "AuthenticationError"
                        ):
                            code = "S03"
                    except (TypeError, ValueError):
                        continue
                    if not url or not checked or checked < started:
                        continue
                    if code not in ("200", "S03", "304"):
                        continue
                    item = attempts.setdefault(url, {
                        "error_code": code, "checked_at": checked,
                        "reachable_at": None, "reachable_code": None,
                    })
                    previous = item.get("reachable_at")
                    if previous is None or checked > previous:
                        item["reachable_at"] = checked
                        item["reachable_code"] = code
        except (OSError, csv.Error, UnicodeError):
            pass
    return attempts


def maintain_sites(run_started):
    """Update only attempted URLs; return active count, moved URLs, state and stats."""
    started = parse_dt(run_started) or now()
    urls = unique(load_lines(URLS))
    down = unique(load_lines(DOWN))
    state = load_json(STATE, {})
    account_state = load_json(ACCOUNT_STATE, {})
    successes = {
        url: item.get("account_id")
        for url, item in account_state.items()
        if isinstance(item, dict)
        and item.get("status") == "registered"
        and item.get("account_id")
    }
    # Read the former mapping only when no canonical registrations exist.
    legacy_successes = load_json(ACCOUNT_SUCCESS, {})
    legacy_successes.update(successes)
    successes = legacy_successes
    attempts_by_url = _attempts_for_run(started)
    attempts = len(attempts_by_url)
    success_count = 0
    moved = []
    kept = []

    for url in urls:
        item = state.get(url)
        if not isinstance(item, dict):
            item = {}
        attempt = attempts_by_url.get(url)

        # A URL skipped by resume mode, pause/stop, or an incomplete run is
        # deliberately left unchanged: no attempt means no evidence of failure.
        if attempt is None:
            state[url] = item
            kept.append(url)
            continue

        checked = attempt["checked_at"]
        if checked < started:
            state[url] = item
            kept.append(url)
            continue

        if item.get("last_processed_attempt") == fmt(checked):
            state[url] = item
            kept.append(url)
            continue

        item["last_processed_attempt"] = fmt(checked)
        item["last_attempt"] = fmt(checked)
        error_code = attempt["error_code"]

        if error_code in ("200", "S03", "304") or attempt.get("reachable_at") is not None:
            # 200 is a complete scrape. S03 is an application-level login
            # rejection, and 304 is an unexpected HTTP 304; both still prove
            # that the site responded. Neither is evidence of host failure.
            if error_code == "200":
                success_count += 1
                item["last_success"] = fmt(checked)
                item["last_probe_outcome"] = "scrape_success"
            elif error_code == "S03":
                item["last_probe_outcome"] = "authentication_rejected"
                item["last_auth_rejection_at"] = fmt(checked)
            elif error_code == "304":
                item["last_probe_outcome"] = "http_not_modified"
            else:
                item["last_probe_outcome"] = "reachable_before_later_error"
            item["last_reachable"] = fmt(attempt.get("reachable_at") or checked)
            item["last_reachable_code"] = attempt.get("reachable_code") or error_code
            item["status"] = "up"
            item["failures"] = 0
            item["first_failure_at"] = None
            item["last_failure_at"] = None
            # A reachable URL is never quarantined solely for an account
            # authentication rejection or a body-less HTTP 304 response.
            down = [entry for entry in down if entry != url]
            kept.append(url)
        else:
            first_failure = parse_dt(item.get("first_failure_at"))
            if not first_failure or item.get("status") == "up":
                first_failure = checked
            item["first_failure_at"] = fmt(first_failure)
            item["last_failure_at"] = fmt(checked)
            item["failures"] = int(item.get("failures", 0) or 0) + 1

            if checked - first_failure >= THREE_DAYS:
                item["status"] = "down"
                moved.append(url)
                if url not in down:
                    down.append(url)
            else:
                item["status"] = "degraded"
                kept.append(url)

        state[url] = item

    # Keep previously quarantined URLs in down.txt, including entries that
    # are not currently in urls.txt. Recovered active URLs are removed above.
    save_lines(URLS, kept)
    save_lines(DOWN, down)
    save_json(STATE, state)

    phones = account_phone_map()
    for url, account_id in successes.items():
        if url in state and isinstance(state[url], dict):
            state[url]["last_account"] = account_id
    save_json(STATE, state)

    ACCOUNTS.parent.mkdir(parents=True, exist_ok=True)
    fields = ["url", "account_id", "account_phone", "last_success", "last_checked", "status", "failures"]
    with tempfile.NamedTemporaryFile("w", newline="", encoding="utf-8", dir=str(ACCOUNTS.parent), delete=False) as stream:
        temp_name = stream.name
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for url in kept:
            item = state.get(url, {})
            account_id = item.get("last_account", "")
            writer.writerow({
                "url": url, "account_id": account_id, "account_phone": phones.get(account_id, ""),
                "last_success": item.get("last_success", ""), "last_checked": item.get("last_attempt", ""),
                "status": item.get("status", "unknown"), "failures": item.get("failures", 0),
            })
    os.replace(temp_name, ACCOUNTS)
    return len(kept), moved, state, attempts, success_count


def append_history(run_started):
    """Append successful-site snapshots once per (run marker, bonus UID)."""
    started = parse_dt(run_started) or now()
    marker = sql_timestamp(started)
    run_marker = fmt(started)
    metrics = {"count": 0, "new_count": 0, "sum_perceived_value": 0.0}
    if not DB.exists():
        return metrics
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT bonus_uid,external_id,url,amount,perceived_value,expiry,fingerprint,mirrors,"
            "first_seen,last_seen,merchant_name,name FROM bonuses"
        ).fetchall()
        success_urls = {
            row[0] for row in conn.execute(
                "SELECT url FROM sites WHERE error_code=200 AND updated_at>=?", (marker,)
            ).fetchall()
        }
    finally:
        conn.close()

    fields = ["run_ts", "uid", "eid", "url", "merchant", "name", "amount", "perceived_value",
              "expiry", "first_seen", "last_seen", "fingerprint", "mirrors"]
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    existing_keys = set()
    has_content = HISTORY.exists() and HISTORY.stat().st_size > 0
    if has_content:
        with HISTORY.open("r", newline="", encoding="utf-8") as stream:
            for archived in csv.DictReader(stream):
                if archived.get("run_ts") and archived.get("uid"):
                    existing_keys.add((archived["run_ts"], archived["uid"]))

    existing_rows = []
    existing_fields = []
    if has_content:
        with HISTORY.open("r", newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            existing_fields = list(reader.fieldnames or [])
            existing_rows = [dict(item) for item in reader]
    output_fields = list(dict.fromkeys(existing_fields + fields))
    additions = []
    for row in rows:
        if row["url"] not in success_urls or not row["bonus_uid"]:
            continue
        uid = str(row["bonus_uid"])
        key = (run_marker, uid)
        metrics["count"] += 1
        first_seen = parse_dt(row["first_seen"])
        if first_seen and first_seen >= started:
            metrics["new_count"] += 1
        perceived = number(row["perceived_value"])
        if perceived is not None:
            metrics["sum_perceived_value"] += perceived
        if key in existing_keys:
            continue
        additions.append({
            "run_ts": run_marker, "uid": uid, "eid": row["external_id"], "url": row["url"],
            "merchant": row["merchant_name"] or "", "name": row["name"] or "",
            "amount": row["amount"] if row["amount"] is not None else "",
            "perceived_value": row["perceived_value"] if row["perceived_value"] is not None else "",
            "expiry": row["expiry"] or "", "first_seen": row["first_seen"] or "",
            "last_seen": row["last_seen"] or "", "fingerprint": row["fingerprint"] or "",
            "mirrors": row["mirrors"] or "",
        })
        existing_keys.add(key)

    # Rebuild through a same-directory temporary file. A process interruption
    # can no longer leave a half-written CSV that breaks the next retry.
    if additions or not has_content:
        fd, temp_name = tempfile.mkstemp(prefix=f".{HISTORY.name}.", dir=str(HISTORY.parent))
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=output_fields)
                writer.writeheader()
                writer.writerows(existing_rows)
                writer.writerows(additions)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, HISTORY)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
    return metrics


def record_run(run_started, finished_at, active_sites, moved_down, attempts, successes, history):
    """Persist one idempotent scrape-run summary in the canonical SQLite store."""
    started = parse_dt(run_started) or now()
    finished = parse_dt(finished_at) or now()
    run_id = fmt(started)
    DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS scrape_runs ("
            "run_id TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, duration REAL, "
            "count INT, new_count INT, sum_perceived_value REAL, error_count INT)"
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(scrape_runs)")}
        if "run_id" not in columns:
            conn.execute("ALTER TABLE scrape_runs ADD COLUMN run_id TEXT")
            columns.add("run_id")
        for name, declaration in (
            ("active_sites", "INTEGER"), ("moved_down", "INTEGER"),
            ("attempts", "INTEGER"), ("successes", "INTEGER"),
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE scrape_runs ADD COLUMN {name} {declaration}")
        conn.execute(
            "DELETE FROM scrape_runs WHERE run_id IS NOT NULL AND rowid NOT IN "
            "(SELECT MAX(rowid) FROM scrape_runs WHERE run_id IS NOT NULL GROUP BY run_id)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_scrape_runs_run_id ON scrape_runs(run_id)"
        )
        conn.execute(
            "INSERT INTO scrape_runs "
            "(run_id, created_at, duration, count, new_count, sum_perceived_value, error_count, "
            "active_sites, moved_down, attempts, successes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET "
            "created_at=excluded.created_at, duration=excluded.duration, count=excluded.count, "
            "new_count=excluded.new_count, sum_perceived_value=excluded.sum_perceived_value, "
            "error_count=excluded.error_count, active_sites=excluded.active_sites, "
            "moved_down=excluded.moved_down, attempts=excluded.attempts, successes=excluded.successes",
            (
                run_id, sql_timestamp(started), max(0.0, (finished - started).total_seconds()),
                int(history.get("count", 0)), int(history.get("new_count", 0)),
                float(history.get("sum_perceived_value", 0.0)), max(0, attempts - successes),
                active_sites, moved_down, attempts, successes,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def run_pipeline(run_started=None):
    started = parse_dt(run_started) or now()
    active, moved, _, attempts, successes = maintain_sites(started)
    history = append_history(started)
    finished = now()
    record_run(started, finished, active, len(moved), attempts, successes, history)
    print(
        f"Pipeline state: {active} active URLs, {len(moved)} moved to down.txt, "
        f"{attempts} attempted ({successes} successful), {history['count']} bonus rows archived"
    )
    return active, moved, attempts, successes, history["count"]

if __name__ == "__main__":
    run_pipeline(os.environ.get("GOLF_RUN_STARTED"))

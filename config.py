import configparser, os, random
from pathlib import Path
def _env(name):
    return os.environ.get(name)

config_parser = configparser.ConfigParser()
config_parser.read([str(Path("in/config.ini")), str(Path("in/config/config.ini")), str(Path("in/config/config.local.ini"))])

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
# Temporary conservative mode: set False to restore configured concurrency and delays.
TEMPORARY_SINGLE_WORKER_MODE = True
TIMEOUT = 15
if TEMPORARY_SINGLE_WORKER_MODE:
    SCRAPE_WORKERS = 1
    MIN_DELAY = 5.0
    MAX_DELAY = 10.0
else:
    SCRAPE_WORKERS = max(1, config_parser.getint("SETTINGS", "workers", fallback=10))
    MIN_DELAY = config_parser.getfloat("SETTINGS", "min_delay", fallback=8.0)
    MAX_DELAY = config_parser.getfloat("SETTINGS", "max_delay", fallback=15.0)
ABUSEIPDB_KEY = _env("GOLF_ABUSEIPDB_KEY") or config_parser.get("SETTINGS", "abuseipdb_key", fallback=None)
UI_USER = _env("GOLF_UI_USER") or config_parser.get("SETTINGS", "ui_user", fallback="admin")
UI_PASS = _env("GOLF_UI_PASS") or config_parser.get("SETTINGS", "ui_pass", fallback=None)
DEFAULT_MAX_WITHDRAW = 3776.0

_PLACEHOLDER_CREDENTIALS = {
    "YOUR_USERNAME", "YOUR_PASSWORD", "YOUR_USER", "YOUR_PASS",
    "USERNAME", "PASSWORD", "CHANGEME", "CHANGE_ME", "TODO",
    "EXAMPLE", "PLACEHOLDER", "REPLACE_ME",
}

def is_placeholder_credential(value):
    """True for obvious template values that must never reach a login attempt."""
    normalized = (value or "").strip().upper()
    return (not normalized or normalized in _PLACEHOLDER_CREDENTIALS
            or normalized.startswith("YOUR_") or "PLACEHOLDER" in normalized)

def load_proxies():
    proxy_path = Path("in/config/proxies.txt")
    if proxy_path.exists():
        return [line.strip() for line in proxy_path.read_text().splitlines() if line.strip()]
    return []

def parse_account_records(shuffle=False):
    """Return URLs and (stable section ID, username, password) account records."""
    import db
    url_path = Path("in/config/urls.txt")
    urls = [line.strip() for line in url_path.read_text().splitlines() if line.strip()]
    
    if shuffle or random.random() < 0.1:
        random.shuffle(urls)
    else:
        scores = db.get_url_scores()
        urls.sort(key=lambda url_item: scores.get(url_item, 0), reverse=True)
        
    accounts = []
    for section in config_parser.sections():
        if section and section[0] == "U":
            # Env vars win over the committed INI so credentials can live outside git.
            user = _env(f"GOLF_{section.upper()}_USER") or config_parser[section].get("u", "").strip()
            pwd = _env(f"GOLF_{section.upper()}_PASS") or config_parser[section].get("p", "").strip()
            # Ignore template/empty credentials rather than attempting blank
            # or placeholder logins (own-account guard, before any network).
            if is_placeholder_credential(user) or is_placeholder_credential(pwd):
                continue
            accounts.append((section, user, pwd))
    return urls, accounts


def parse_urls_and_accounts(shuffle=False):
    """Backward-compatible URL/credential-pair interface."""
    urls, records = parse_account_records(shuffle)
    return urls, [(user, password) for _section, user, password in records]

def normalize_url(url):
    for prefix in ["https://www.", "http://www.", "https://", "http://"]:
        if url.startswith(prefix):
            url = url[len(prefix):]
            break
    return url.split("/")[0].replace("-", " ")

def load_config_dict():
    return {section: dict(config_parser[section]) for section in config_parser.sections()}

def save_config_dict(data: dict):
    """Persist dashboard-editable settings to the ignored local config only."""
    local_path = Path("in/config/config.local.ini")
    local_parser = configparser.ConfigParser()
    local_parser.read(local_path)
    for section, keys in data.items():
        if section not in local_parser:
            local_parser[section] = {}
        for key, value in keys.items():
            local_parser[section][key] = str(value)

        if section not in config_parser:
            config_parser[section] = {}
        for key, value in keys.items():
            config_parser[section][key] = str(value)

    local_path.parent.mkdir(parents=True, exist_ok=True)
    with local_path.open("w", encoding="utf-8") as config_file:
        local_parser.write(config_file)

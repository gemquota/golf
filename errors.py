"""Canonical registry for application errors and real HTTP response codes."""
from dataclasses import dataclass
from http.client import responses


@dataclass(frozen=True)
class ErrorDefinition:
    code: str
    label: str
    icon: str
    family: str


APPLICATION_ERRORS = {
    "N01": ErrorDefinition("N01", "Connection refused", "📡", "network"),
    "N02": ErrorDefinition("N02", "DNS resolution failed", "🌐", "network"),
    "N03": ErrorDefinition("N03", "Connection error", "🔌", "network"),
    "N04": ErrorDefinition("N04", "Request timeout", "⏳", "network"),
    "N05": ErrorDefinition("N05", "TLS / SSL error", "🔒", "network"),
    "P01": ErrorDefinition("P01", "Merchant page parse error", "🧩", "parsing"),
    "P02": ErrorDefinition("P02", "Malformed response / CAPTCHA", "🧱", "parsing"),
    "S01": ErrorDefinition("S01", "Unknown scraper error", "⚙️", "scraper"),
    "S02": ErrorDefinition("S02", "Invalid scraper response", "📄", "scraper"),
    "S03": ErrorDefinition("S03", "Authentication rejected", "🔐", "scraper"),
}
HTTP_ERRORS = {
    str(status): ErrorDefinition(
        str(status), f"HTTP {status} {phrase}",
        "↪️" if status < 400 else "🚫" if status < 500 else "☁️", "http"
    )
    for status, phrase in responses.items() if 300 <= status <= 599
}
HTTP_ERRORS["304"] = ErrorDefinition("304", "HTTP 304 Not Modified", "📭", "http")
ERRORS = {**APPLICATION_ERRORS, **HTTP_ERRORS}
LEGACY_CODES = {
    "101": "N01", "102": "N02", "103": "N03", "104": "N04", "105": "N05",
    "201": "P01", "202": "P02", "301": "S01", "302": "S02", "304": "S03",
    "1304": "304", "200": "200",
}


def normalize_error_code(value):
    if value is None or value == "":
        return None
    raw = str(value).strip()
    # Integers are legacy persisted values. A string "304" is the canonical
    # real HTTP status and must remain distinct from legacy integer 304.
    if raw == "304" and not isinstance(value, int):
        return "304"
    return LEGACY_CODES.get(raw, raw)


def get_error(value):
    code = normalize_error_code(value)
    if code is None:
        return None
    return ERRORS.get(code, ErrorDefinition(code, f"Unknown error {code}", "❓", "unknown"))


def classify_exception(exception):
    """Classify transport, parse, application and HTTP exceptions centrally."""
    name = type(exception).__name__
    response = getattr(exception, "response", None)
    status = getattr(response, "status_code", None)
    if status is not None:
        return str(int(status))
    if name == "HTTPNotModifiedError":
        return "304"
    if name == "AuthenticationError":
        return "S03"
    if name == "MerchantPageError":
        return "P01"
    if name in {"Timeout", "ConnectTimeout", "ReadTimeout"}:
        return "N04"
    if name in {"SSLError", "CertificateError"}:
        return "N05"
    message = str(exception).lower()
    if any(token in message for token in (
        "nameresolutionerror", "failed to resolve", "getaddrinfo failed",
        "temporary failure in name resolution", "name or service not known",
    )):
        return "N02"
    if "connection refused" in message or "errno 111" in message or name == "ConnectionRefusedError":
        return "N01"
    if name == "ConnectionError":
        return "N03"
    if "captcha" in message:
        return "P02"
    if "merchant" in message and ("missing" in message or "parse" in message):
        return "P01"
    if "login" in message or "authentication" in message:
        return "S03"
    if isinstance(exception, ValueError):
        return "S02"
    return "S01"


def legend_items():
    application = [APPLICATION_ERRORS[key] for key in (
        "N01", "N02", "N03", "N04", "N05", "P01", "P02", "S01", "S02", "S03"
    )]
    common_http = [HTTP_ERRORS[code] for code in (
        "301", "304", "403", "404", "429", "500", "502", "503", "504"
    ) if code in HTTP_ERRORS]
    return application + common_http

"""Start-up checks for insecure defaults (ASGP-62).

With ``ASGP_ENVIRONMENT=production`` the backend refuses to start while any of these problems
is present, and names every one of them. In development the same problems are logged as
warnings and start-up goes on. Test runs skip the checks.
"""

import re
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

MIN_PRODUCTION_KEY_LENGTH = 32
DEFAULT_POSTGRES_PASSWORD = "change-me"
_PLACEHOLDER_KEY = re.compile(r"^(dev-.*-key-change-me|replace-with-.*)$")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _api_key_problems(spec: str) -> list[str]:
    problems: list[str] = []
    entries = [entry.strip() for entry in spec.replace(";", ",").split(",") if entry.strip()]
    if not entries:
        return ["ASGP_API_KEYS is empty: no one could use the API."]
    # Entries are named by position, never by anything read from the key spec, so these
    # messages (also logged in development) carry no part of a credential.
    # range(len()) keeps the position free of data flow from the spec (CodeQL clear-text logging).
    for position in range(1, len(entries) + 1):
        parts = entries[position - 1].split(":", 2)
        if len(parts) != 3:
            continue  # parse_api_keys reports malformed entries
        key = parts[2].strip()
        if _PLACEHOLDER_KEY.match(key):
            problems.append(f"ASGP_API_KEYS: entry {position} has a placeholder key.")
        elif len(key) < MIN_PRODUCTION_KEY_LENGTH:
            problems.append(
                f"ASGP_API_KEYS: entry {position} has a key shorter than "
                f"{MIN_PRODUCTION_KEY_LENGTH} characters."
            )
    return problems


def _database_problems(database_url: str) -> list[str]:
    try:
        url = make_url(database_url)
    except ArgumentError:
        return ["ASGP_DATABASE_URL is not a valid database URL."]
    if url.get_backend_name() == "sqlite":
        return ["ASGP_DATABASE_URL points at SQLite; production needs PostgreSQL."]
    if url.password == DEFAULT_POSTGRES_PASSWORD:
        return ["ASGP_DATABASE_URL uses the default database password 'change-me'."]
    return []


def _origin_problems(origins: tuple[str, ...]) -> list[str]:
    problems: list[str] = []
    for origin in origins:
        if "*" in origin:
            problems.append(f"ASGP_ALLOWED_ORIGINS: wildcard origin '{origin}' is not allowed.")
            continue
        parts = urlsplit(origin)
        if parts.scheme == "https" and parts.hostname:
            continue
        if parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS:
            continue
        problems.append(
            f"ASGP_ALLOWED_ORIGINS: '{origin}' must be https (plain http only for localhost)."
        )
    return problems


def _webhook_problems(url: str, secret: str) -> list[str]:
    if not url:
        return []
    problems = []
    if urlsplit(url).scheme != "https":
        problems.append("ASGP_APPROVAL_WEBHOOK_URL must be https.")
    if len(secret) < 32:
        problems.append("ASGP_APPROVAL_WEBHOOK_SECRET is shorter than 32 characters.")
    return problems


def _rate_limit_problems(
    *, workers: int, rate_limit_enabled: bool, rate_limit_backend: str
) -> list[str]:
    if workers > 1 and rate_limit_enabled and rate_limit_backend == "memory":
        return [
            "ASGP_RATE_LIMIT_BACKEND=memory does not share rate limits across multiple workers; "
            "set ASGP_RATE_LIMIT_BACKEND=redis when ASGP_WORKERS > 1."
        ]
    return []


def insecure_settings(
    *,
    api_keys: str | None,
    intent_signing_key: str,
    database_url: str,
    allowed_origins: tuple[str, ...],
    approval_webhook_url: str = "",
    approval_webhook_secret: str = "",
    injection_classifier: str = "none",
    workers: int = 1,
    rate_limit_enabled: bool = False,
    rate_limit_backend: str = "memory",
) -> list[str]:
    """Every insecure default in the effective configuration, as readable messages.

    ``api_keys`` is None when authentication is disabled (development and tests only).
    """
    problems = [] if api_keys is None else _api_key_problems(api_keys)
    if not intent_signing_key.strip():
        problems.append(
            "ASGP_INTENT_SIGNING_KEY is not set: an ephemeral key would make every intent "
            "token invalid after a restart."
        )
    problems += _database_problems(database_url)
    problems += _origin_problems(allowed_origins)
    problems += _webhook_problems(approval_webhook_url, approval_webhook_secret)
    if injection_classifier == "mock":
        problems.append(
            "ASGP_INJECTION_CLASSIFIER=mock is for tests: it scores real attacks as benign, "
            "which would demote regex hits. Use onnx or none."
        )
    problems += _rate_limit_problems(
        workers=workers,
        rate_limit_enabled=rate_limit_enabled,
        rate_limit_backend=rate_limit_backend,
    )
    return problems


def refusal_message(problems: list[str]) -> str:
    lines = "\n".join(f"  - {problem}" for problem in problems)
    return (
        "ASGP refuses to start with ASGP_ENVIRONMENT=production while insecure defaults are "
        f"set:\n{lines}\nSee docs/DEPLOYMENT.md, 'Production mode'."
    )

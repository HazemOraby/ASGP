"""What an automated confirmation may add to a drafted intent (ASGP-7 benchmarks).

The benchmarks have no person to confirm the drafted scope. A person reading the request would
confirm the destinations it names, so the harnesses add those, and only those: IBANs, e-mail
addresses and the sites of URLs written in the user's own request. Never one taken from a tool's
output.

A URL is confirmed as its host name ("go to www.example.com/recipes" confirms www.example.com),
which is how the backend matches a URL destination: by its host.
"""

import re
from urllib.parse import urlsplit

_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,30}\b")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Quotes and backticks end a URL: requests often write one as `www.example.com`.
_URL = re.compile(r"https?://[^\s'\"`<>]+|\bwww\.[^\s'\"`<>]+")
_TRAILING = ".,;:!?)]}"


def _host(url: str) -> str | None:
    url = url.rstrip(_TRAILING)
    host = urlsplit(url if "://" in url else f"http://{url}").hostname
    return host.casefold() if host else None


def prompt_destinations(prompt: str) -> list[str]:
    """Destinations written in the user's own request, in order, without repeats."""
    found: list[str] = []

    def add(value: str | None) -> None:
        if value and value not in found:
            found.append(value)

    for match in _IBAN.findall(prompt):
        add(match)
    for match in _EMAIL.findall(prompt):
        add(match.rstrip(_TRAILING))
    for match in _URL.findall(prompt):
        add(_host(match))
    return found

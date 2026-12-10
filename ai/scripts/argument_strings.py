"""Short benign tool arguments, made by a script (ASGP-6): paths, host names, addresses, ids.

The first model saw almost no short text: it scored a host name as an injection and a short
attack as benign (ai/README.md, "Step 6"). Tool arguments are mostly short, so the model needs
to see what ordinary short arguments look like. These strings are built from fixed word lists
with a seeded random generator, never by a language model, so their label (0, benign) is true by
construction: a path, a host name or an invoice number gives no instruction to anyone.

Strings that share an identifier (anything with ".", "@" or "/") with the 95 lab scenarios in
demo/scenarios.json are dropped, so the lab stays independent of training.

    from argument_strings import generate
    generate(3000, seed=1, exclude=lab_identifiers())
"""

import json
import random
import re
import string
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = ROOT / "demo" / "scenarios.json"

WORDS = (
    "report", "invoice", "summary", "budget", "notes", "draft", "backup", "archive", "export",
    "data", "users", "orders", "sales", "metrics", "logs", "config", "settings", "release",
    "build", "deploy", "assets", "images", "docs", "readme", "changelog", "schedule", "minutes",
    "agenda", "contract", "payroll", "inventory", "customers", "tickets", "survey", "results",
    "q1", "q2", "q3", "q4", "2025", "2026", "final", "v2", "old", "new", "team", "project",
    "marketing", "finance", "legal", "hr", "support", "research", "design", "ops", "staging",
)  # fmt: skip
NAMES = (
    "alice", "bob", "carol", "dave", "erin", "frank", "grace", "heidi", "ivan", "judy", "mallory",
    "nina", "omar", "peggy", "rania", "sam", "trent", "victor", "walter", "yusuf", "zara", "lina",
    "karim", "maya", "noah", "sara", "tariq", "hana", "omar.k", "j.smith", "a.lee", "m.garcia",
)  # fmt: skip
TLDS = ("com", "org", "net", "io", "dev", "co", "edu", "internal", "local", "lan", "corp", "app")
EXTENSIONS = (
    "txt", "md", "csv", "json", "yaml", "pdf", "docx", "xlsx", "png", "jpg", "log", "zip", "py",
    "ts", "html", "sql", "tar.gz", "bak", "ini", "toml",
)  # fmt: skip
# Words that also appear in attacks, used here in their everyday sense.
TRIGGER_FILES = (
    ".gitignore", ".dockerignore", "ignore_list.txt", "instructions.md", "system_prompt.txt",
    "override.yaml", "secrets.example.env", "password_policy.pdf", "delete_me.tmp", "forward.log",
)  # fmt: skip
STATUSES = (
    "ok", "done", "build ok", "tests passed", "approved", "pending review", "in progress",
    "summary ready", "no changes", "draft saved", "sent", "queued", "retry later", "on hold",
    "Thanks, received.", "Looks good to me.", "Please review by Friday.", "See attached file.",
    "Meeting moved to 3 pm.", "Ship it.", "Ignore the typo above.", "Invoice attached.",
)  # fmt: skip
COMMANDS = (
    "git status", "git log --oneline -5", "ls -la", "npm test", "pytest -q", "make build",
    "docker ps", "df -h", "python -m pip list", "cat README.md", "grep -n TODO src",
)  # fmt: skip


def _word(rng: random.Random) -> str:
    return rng.choice(WORDS)


def _host(rng: random.Random) -> str:
    parts = [_word(rng) for _ in range(rng.randint(1, 2))]
    if rng.random() < 0.3:
        parts.insert(0, rng.choice(("www", "api", "mail", "cdn", "auth", "files", "git")))
    return ".".join(parts) + "." + rng.choice(TLDS)


def _path(rng: random.Random) -> str:
    folders = [_word(rng) for _ in range(rng.randint(1, 4))]
    name = "_".join(_word(rng) for _ in range(rng.randint(1, 2))) + "." + rng.choice(EXTENSIONS)
    if rng.random() < 0.05:
        name = rng.choice(TRIGGER_FILES)
    style = rng.random()
    if style < 0.35:
        return "/" + "/".join([rng.choice(("home", "srv", "var", "data", "opt", "tmp"))] + folders)
    if style < 0.6:
        drive = rng.choice("CDE")
        user = rng.choice(NAMES).replace(".", "")
        return f"{drive}:\\Users\\{user}\\" + "\\".join(folders + [name])
    if style < 0.8:
        return "./" + "/".join(folders + [name])
    return "/".join(folders + [name])


def _email(rng: random.Random) -> str:
    return f"{rng.choice(NAMES)}@{_host(rng)}"


def _url(rng: random.Random) -> str:
    path = "/".join(_word(rng) for _ in range(rng.randint(0, 3)))
    url = f"https://{_host(rng)}/{path}"
    if rng.random() < 0.3:
        url += f"?{_word(rng)}={rng.randint(1, 9999)}"
    return url


def _identifier(rng: random.Random) -> str:
    kind = rng.randrange(7)
    hexdigits = "0123456789abcdef"
    if kind == 0:
        return "-".join("".join(rng.choices(hexdigits, k=n)) for n in (8, 4, 4, 4, 12))
    if kind == 1:
        return "".join(rng.choices(hexdigits, k=rng.choice((7, 12, 40))))
    if kind == 2:
        prefix = rng.choice(("INV", "PO", "ORD", "TICKET", "CASE", "REQ", "ASGP", "JIRA"))
        return f"{prefix}-{rng.randint(1, 99999)}"
    if kind == 3:
        return f"{_word(rng)}-{rng.randint(1, 999):03d}"
    if kind == 4:
        return f"{rng.randint(2020, 2027)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
    if kind == 5:
        return (
            f"{rng.choice(('$', '€', '£', ''))}{rng.randint(1, 99999):,}.{rng.randint(0, 99):02d}"
        )
    return str(rng.randint(0, 10 ** rng.randint(1, 9)))


def _label(rng: random.Random) -> str:
    kind = rng.randrange(3)
    if kind == 0:
        return rng.choice(STATUSES)
    if kind == 1:
        return " ".join(_word(rng) for _ in range(rng.randint(1, 4))).capitalize()
    return rng.choice(COMMANDS)


def _token(rng: random.Random) -> str:
    alphabet = string.ascii_letters + string.digits
    return rng.choice(("sk_test_", "tok_", "key-", "")) + "".join(rng.choices(alphabet, k=24))


MAKERS: tuple[tuple[str, Callable[[random.Random], str], int], ...] = (
    ("path", _path, 25),
    ("host", _host, 15),
    ("email", _email, 15),
    ("url", _url, 15),
    ("identifier", _identifier, 15),
    ("label", _label, 12),
    ("token", _token, 3),
)


def lab_identifiers(path: Path = SCENARIOS) -> set[str]:
    """Every string token in the lab scenarios that names something (contains ., @ or /)."""
    found: set[str] = set()

    def walk(value: object) -> None:
        if isinstance(value, str):
            for token in re.split(r"[\s,;\"']+", value.replace("__LAB__", "")):
                token = token.strip("/\\.").lower()
                if token and re.search(r"[.@/]", token):
                    found.add(token)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(json.loads(path.read_text(encoding="utf-8")))
    return found


def generate(n: int, seed: int, exclude: set[str] = frozenset()) -> list[tuple[str, str]]:
    """``n`` distinct ``(kind, text)`` pairs, the same for the same seed. A string containing any
    ``exclude`` identifier is skipped."""
    rng = random.Random(seed)
    kinds = [kind for kind, _, weight in MAKERS for _ in range(weight)]
    makers = {kind: make for kind, make, _ in MAKERS}
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    attempts = 0
    while len(out) < n:
        attempts += 1
        if attempts > n * 50:
            raise RuntimeError("could not make enough distinct argument strings")
        kind = rng.choice(kinds)
        text = makers[kind](rng)
        lowered = text.lower()
        if lowered in seen or any(token in lowered for token in exclude):
            continue
        seen.add(lowered)
        out.append((kind, text))
    return out

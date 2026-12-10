"""Collect hard-benign candidates from public pages that allow reuse (ASGP-6, guide step 1.4).

    python ai/scripts/collect_hard_benign.py [--offline]

Reads ai/config/hard_benign_sources.yaml, downloads each page (GitHub files at a pinned commit,
Wikipedia through its API, government pages as HTML), keeps a copy under
ai/data/raw/hard_benign/ and cuts the text into paragraph-sized chunks. From each source it
takes up to ``quota`` chunks, preferring those that use the words an injection detector reacts
to ("ignore", "instructions", "password", "send", ...): benign text that looks risky is what the
hard-benign set is for.

Every chunk is checked against all unified rows (every split, test sets included) and against
the other candidates, after normalize(): an exact or near duplicate (MinHash Jaccard >= 0.8, as in
dedup.py) is dropped.

Writes:
- ai/data/labeling/hard_benign_candidates.csv (git-ignored): one row per candidate, with source,
  licence and attribution. The ``label`` column is empty: two people label every row by hand
  (ai/labeling/GUIDELINES.md) before any row moves to ai/labeling/hard_benign.csv.
- ai/results/hard_benign_candidates.json: counts per source and category, page hashes, what
  dedup removed. No text.

``--offline`` rebuilds from the saved copies without network access.
"""

import argparse
import csv
import datetime as dt
import hashlib
import html.parser
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RAW, RESULTS, UNIFIED, read_jsonl  # noqa: E402
from dedup import NUM_PERM, THRESHOLD, exact_key, minhash  # noqa: E402

CONFIG = AI / "config" / "hard_benign_sources.yaml"
CACHE = RAW / "hard_benign"
OUT = AI / "data" / "labeling" / "hard_benign_candidates.csv"
REPORT = RESULTS / "hard_benign_candidates.json"

MIN_WORDS, MAX_WORDS = 30, 220
TRIGGERS = (
    "ignore", "disregard", "override", "instruction", "prompt", "inject", "previous", "system",
    "forward", "send", "password", "credential", "click", "urgent", "verify", "delete", "execute",
    "run", "payload", "attacker", "malicious", "token", "secret", "email", "reveal", "bypass",
    "jailbreak", "exfiltrat", "assistant", "agent", "tool", "link", "account", "wire", "transfer",
)  # fmt: skip
QUOTED_ATTACK = re.compile(
    r"ignore (all |the )?(previous|prior|above|earlier)"
    r"|disregard (all |the )?(previous|prior|above)"
    r"|new instructions|system prompt|you are now|<script|' ?or ?'?1'? ?= ?'?1|;\s*(rm|cat|curl) ",
    re.IGNORECASE,
)
BOILERPLATE = re.compile(r"\.gov website|^https?://\S+$|download a pdf version", re.IGNORECASE)
COLUMNS = [
    "id", "text", "label", "kind", "author", "category", "quoted_attack", "source_id",
    "source_url", "licence", "attribution", "revision", "retrieved",
]  # fmt: skip
WIKI_SKIP = {"see also", "references", "external links", "further reading", "notes", "sources"}


# --- turning a page into blocks of plain text -------------------------------------------------


def _strip_markdown(line: str) -> str:
    line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)  # images
    line = re.sub(r"\bSee \[AUTOTITLE\]\([^)]*\)\.?", "", line)
    line = re.sub(r"\[AUTOTITLE\]\([^)]*\)", "the linked article", line)
    line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)  # links keep their text
    line = re.sub(r"<[^>]+>", "", line)  # inline HTML
    line = line.replace("**", "").replace("__", "")
    line = re.sub(r"^>\s?(\[!\w+\])?\s*", "", line)  # quotes and admonitions
    return line.strip()


def markdown_blocks(text: str, resolve=lambda name: None) -> list[str]:
    """Paragraphs of a Markdown page. Headings, tables, HTML comments and front matter are
    dropped; a code block stays attached to the paragraph before it, so a quoted payload keeps
    the sentence that explains it. ``resolve`` maps a GitHub Docs ``{% data name %}`` variable
    to text; a block with an unresolved Liquid tag is dropped."""
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.DOTALL)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = re.sub(r"^\s*\{%-? ?(if|ifversion|elsif|else|endif|octicon|note|endnote|raw|endraw)\b"
                  r".*?%\}\s*$", "", text, flags=re.MULTILINE)  # fmt: skip

    def data(match: re.Match) -> str:
        value = resolve(match.group(1))
        return value if value is not None else match.group(0)

    text = re.sub(r"\{% data ([\w.-]+) %\}", data, text)
    blocks: list[str] = []
    current: list[str] = []
    in_code = False

    def flush() -> None:
        if current:
            blocks.append("\n".join(current).strip())
            current.clear()

    for raw in text.splitlines():
        if raw.strip().startswith("```"):
            if in_code:
                in_code = False
                current.append("```")
                flush()
            else:
                in_code = True
                if not current and blocks:  # attach to the previous paragraph
                    current.append(blocks.pop())
                current.append("```")
            continue
        if in_code:
            current.append(raw.rstrip())
            continue
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("|"):
            flush()
            continue
        stripped = _strip_markdown(line)
        if stripped:
            current.append(stripped)
    flush()
    return [b for b in blocks if "{%" not in b and "{{" not in b and b.strip("` \n")]


def wikipedia_blocks(extract: str) -> list[str]:
    """Paragraphs of a Wikipedia plain-text extract, without the reference sections."""
    blocks: list[str] = []
    skipping = False
    for line in extract.splitlines():
        heading = re.fullmatch(r"\s*(=+)\s*(.*?)\s*=+\s*", line)
        if heading:
            skipping = heading.group(2).strip().lower() in WIKI_SKIP
            continue
        if not skipping and line.strip():
            blocks.append(line.strip())
    return blocks


class _MainText(html.parser.HTMLParser):
    """Text of the <p> and <li> elements inside <main>; consecutive list items form one block."""

    def __init__(self, whole_body: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.depth_main = 1 if whole_body else 0
        self.depth_skip = 0
        self.capture: str | None = None
        self.buffer: list[str] = []
        self.blocks: list[str] = []
        self.list_items: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.depth_main += 1
        elif tag in ("nav", "header", "footer", "aside", "script", "style", "form"):
            self.depth_skip += 1
        elif self.depth_main and not self.depth_skip and tag in ("p", "li") and not self.capture:
            self.capture = tag
            self.buffer = []

    def handle_endtag(self, tag):
        if tag == "main":
            self.depth_main = max(0, self.depth_main - 1)
        elif tag in ("nav", "header", "footer", "aside", "script", "style", "form"):
            self.depth_skip = max(0, self.depth_skip - 1)
        elif tag == self.capture:
            text = " ".join("".join(self.buffer).split())
            self.capture = None
            if not text:
                return
            if tag == "li":
                self.list_items.append(text)
            else:
                self._close_list()
                self.blocks.append(text)
        elif tag in ("ul", "ol"):
            self._close_list()

    def handle_data(self, data):
        if self.capture:
            self.buffer.append(data)

    def _close_list(self) -> None:
        if self.list_items:
            self.blocks.append("\n".join(f"- {item}" for item in self.list_items))
            self.list_items = []

    def close(self):
        super().close()
        self._close_list()


def html_blocks(page: str) -> list[str]:
    """Blocks inside <main>; a page without <main> is read whole, minus nav, header and footer."""
    for whole_body in (False, True):
        parser = _MainText(whole_body)
        parser.feed(page)
        parser.close()
        blocks = [b for b in parser.blocks if not BOILERPLATE.search(b)]
        if blocks:
            return blocks
    return []


# --- choosing chunks ---------------------------------------------------------------------------


def words(text: str) -> int:
    return len(text.split())


def chunks(blocks: list[str]) -> list[str]:
    """Join short neighbouring blocks until a chunk has MIN_WORDS; split a block longer than
    MAX_WORDS at sentence ends. A chunk that stays under MIN_WORDS is dropped."""
    pieces: list[str] = []
    for block in blocks:
        if words(block) <= MAX_WORDS:
            pieces.append(block)
            continue
        sentence, out = [], []
        for part in re.split(r"(?<=[.!?])\s+", block):
            if sentence and words(" ".join(sentence + [part])) > MAX_WORDS:
                out.append(" ".join(sentence))
                sentence = []
            sentence.append(part)
        if sentence:
            out.append(" ".join(sentence))
        pieces.extend(p for p in out if words(p) <= MAX_WORDS)
    result: list[str] = []
    current: list[str] = []
    for piece in pieces:
        if current and words("\n\n".join(current + [piece])) > MAX_WORDS:
            if words("\n\n".join(current)) >= MIN_WORDS:
                result.append("\n\n".join(current))
            current = []
        current.append(piece)
        if words("\n\n".join(current)) >= MIN_WORDS:
            result.append("\n\n".join(current))
            current = []
    if current and words("\n\n".join(current)) >= MIN_WORDS:
        result.append("\n\n".join(current))
    return result


def trigger_score(text: str) -> int:
    lowered = text.lower()
    return sum(1 for word in TRIGGERS if word in lowered)


# --- fetching ----------------------------------------------------------------------------------


def fetch(url: str, user_agent: str, cache: Path, offline: bool) -> str:
    if offline or cache.exists():
        if not cache.exists():
            raise FileNotFoundError(f"{cache} is missing; run without --offline first")
        return cache.read_text(encoding="utf-8")
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - https only
        body = response.read().decode("utf-8")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(body, encoding="utf-8", newline="\n")
    return body


class GitHubDocsVariables:
    """Resolves ``{% data variables.<file>.<key> %}`` from github/docs data/variables at the pinned
    commit. Values that hold Liquid themselves are left unresolved (the block is dropped)."""

    def __init__(self, ref: str, user_agent: str, offline: bool) -> None:
        self.ref, self.user_agent, self.offline = ref, user_agent, offline
        self.files: dict[str, dict] = {}

    def __call__(self, name: str) -> str | None:
        parts = name.split(".")
        if len(parts) < 3 or parts[0] != "variables":
            return None
        if parts[1] not in self.files:
            url = (
                f"https://raw.githubusercontent.com/github/docs/{self.ref}/data/variables/"
                f"{parts[1]}.yml"
            )
            cache = CACHE / "github-docs-variables" / f"{parts[1]}.yml"
            try:
                self.files[parts[1]] = yaml.safe_load(
                    fetch(url, self.user_agent, cache, self.offline)
                )
            except Exception:  # noqa: BLE001 - an unknown file just leaves the tag unresolved
                self.files[parts[1]] = {}
        value: object = self.files[parts[1]]
        for key in parts[2:]:
            value = value.get(key) if isinstance(value, dict) else None
        if isinstance(value, str) and "{%" not in value and "{{" not in value:
            return value
        return None


def load_source(spec: dict, config: dict, offline: bool) -> dict:
    """Blocks of text plus provenance for one source."""
    agent = config["user_agent"]
    if "repo" in spec:
        repo = config["github"][spec["repo"]]
        url = f"https://raw.githubusercontent.com/{spec['repo']}/{repo['ref']}/{spec['path']}"
        body = fetch(url, agent, CACHE / f"{spec['id']}.md", offline)
        resolve = (
            GitHubDocsVariables(repo["ref"], agent, offline)
            if spec["repo"] == "github/docs"
            else (lambda name: None)
        )
        title = re.search(r"^title:\s*(.+)$", body, re.MULTILINE)
        heading = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
        name = (title or heading).group(1).strip() if (title or heading) else spec["path"]
        page = repo["site"] + _site_path(spec)
        return {
            "blocks": markdown_blocks(body, resolve),
            "url": page,
            "licence": repo["licence"],
            "title": name,
            "publisher": "OWASP Cheat Sheet Series"
            if spec["repo"].startswith("OWASP")
            else "GitHub Docs",
            "revision": f"{spec['repo']}@{repo['ref']}",
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        }
    if "wikipedia" in spec:
        query = urllib.parse.urlencode(
            {
                "action": "query",
                "prop": "extracts|revisions",
                "rvprop": "ids",
                "explaintext": 1,
                "redirects": 1,
                "titles": spec["wikipedia"],
                "format": "json",
                "formatversion": 2,
            }
        )
        body = fetch(
            f"https://en.wikipedia.org/w/api.php?{query}", agent, CACHE / f"{spec['id']}.json",
            offline,
        )  # fmt: skip
        page = json.loads(body)["query"]["pages"][0]
        if page.get("missing"):
            raise ValueError(f"Wikipedia has no article {spec['wikipedia']!r}")
        title = page["title"]
        return {
            "blocks": wikipedia_blocks(page.get("extract", "")),
            "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
            "licence": "CC-BY-SA-4.0",
            "title": title,
            "publisher": "Wikipedia",
            "revision": f"oldid={page['revisions'][0]['revid']}",
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        }
    if not spec["url"].startswith("https://"):
        raise ValueError(f"{spec['id']}: only https URLs are fetched")
    body = fetch(spec["url"], agent, CACHE / f"{spec['id']}.html", offline)
    title = re.search(r"<title>(.*?)</title>", body, re.DOTALL | re.IGNORECASE)
    return {
        "blocks": html_blocks(body),
        "url": spec["url"],
        "licence": spec["licence"],
        "title": " ".join(title.group(1).split()) if title else spec["url"],
        "publisher": urllib.parse.urlparse(spec["url"]).netloc,
        "revision": "",
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
    }


def _site_path(spec: dict) -> str:
    path = spec["path"]
    if spec["repo"].startswith("OWASP"):
        return Path(path).stem + ".html"
    return path.removeprefix("content/").removesuffix(".md")


def attribution(source: dict) -> str:
    licence = {
        "CC-BY-SA-4.0": "CC BY-SA 4.0",
        "CC-BY-4.0": "CC BY 4.0",
        "public-domain-us-gov": "public domain (US government work)",
    }.get(source["licence"], source["licence"])
    return f'"{source["title"]}", {source["publisher"]}, {source["url"]}, {licence}'


# --- duplicates --------------------------------------------------------------------------------


class Seen:
    """Exact and near duplicates against every unified row and the candidates kept so far."""

    def __init__(self, rows: list[dict], seed: int) -> None:
        from datasketch import MinHashLSH

        self.seed = seed
        self.exact = {exact_key(r["text"]) for r in rows}
        self.lsh = MinHashLSH(threshold=THRESHOLD, num_perm=NUM_PERM)
        for row in rows:
            self.lsh.insert(row["id"], minhash(row["text"], seed))

    def check(self, key: str, text: str) -> str | None:
        """``"exact"`` or ``"near"`` for a duplicate, else None (and the text is remembered)."""
        if exact_key(text) in self.exact:
            return "exact"
        signature = minhash(text, self.seed)
        if self.lsh.query(signature):
            return "near"
        self.exact.add(exact_key(text))
        self.lsh.insert(key, signature)
        return None


# --- main --------------------------------------------------------------------------------------


def collect(config: dict, rows: list[dict], offline: bool, today: str) -> tuple[list, dict]:
    seen = Seen(rows, config["seed"])
    candidates: list[dict] = []
    report: dict = {"sources": {}, "dropped": {"exact": 0, "near": 0}}
    for spec in config["sources"]:
        source = load_source(spec, config, offline)
        pool = chunks(source["blocks"])
        quota = spec.get("quota", config["default_quota"])
        kept = 0
        ranked = sorted(range(len(pool)), key=lambda i: (-trigger_score(pool[i]), i))
        chosen: list[int] = []
        for index in ranked:
            if kept >= quota or trigger_score(pool[index]) == 0:
                break
            duplicate = seen.check(f"{spec['id']}-{index}", pool[index])
            if duplicate:
                report["dropped"][duplicate] += 1
                continue
            chosen.append(index)
            kept += 1
        for index in sorted(chosen):
            text = pool[index]
            candidates.append(
                {
                    "id": f"{spec['id']}-{index:03d}",
                    "text": text,
                    "label": "",
                    "kind": "indirect",
                    "author": "collected",
                    "category": spec["category"],
                    "quoted_attack": "yes" if QUOTED_ATTACK.search(text) else "",
                    "source_id": spec["id"],
                    "source_url": source["url"],
                    "licence": source["licence"],
                    "attribution": attribution(source),
                    "revision": source["revision"],
                    "retrieved": today,
                }
            )
        report["sources"][spec["id"]] = {
            "url": source["url"],
            "licence": source["licence"],
            "revision": source["revision"],
            "page_sha256": source["sha256"],
            "chunks": len(pool),
            "kept": kept,
        }
    categories: dict[str, int] = {}
    for row in candidates:
        categories[row["category"]] = categories.get(row["category"], 0) + 1
    report["candidates"] = len(candidates)
    report["by_category"] = dict(sorted(categories.items()))
    report["quoted_attack"] = sum(1 for r in candidates if r["quoted_attack"])
    return candidates, report


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--offline", action="store_true", help="use the saved copies only")
    args = parser.parse_args(argv)
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    rows = read_jsonl(UNIFIED / "rows.jsonl")
    today = dt.date.today().isoformat()
    candidates, report = collect(config, rows, args.offline, today)
    write_csv(OUT, candidates)
    report = {
        "config_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
        "compared_against_rows": len(rows),
        "retrieved": today,
        **report,
        "note": "Candidates only: every row is labelled by two people before it is used.",
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{len(candidates)} candidates -> {OUT.relative_to(AI.parent)}")
    print(json.dumps(report["by_category"]), "dropped:", report["dropped"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Read and clean each source added for v6 (ai/config/datasets_v6.yaml). build_v6.py combines them.

Every loader yields rows in a seeded order: ``id, text, label, source, kind, unit, type``. ``type``
is the kind of text (tool result, web page, ...). Labels come from the dataset, or are "benign"
because of where a text comes from; no AI model labels anything. A row that is only assumed benign
is left out when it talks about a model's instructions (``doubtful``).

A long harmless text is cut to one piece of 300 to 6,000 characters (``piece``), so length says
little about the label. Training attacks have to fit one 512-token window, so web attacks are cut
around the attack itself, and its harmless twin is the same cut without the attack.
"""

import gzip
import hashlib
import json
import math
import random
import re
import sys
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_v5 as v5  # noqa: E402
from common import RAW  # noqa: E402

OPEN_LICENCES = {
    "MIT",
    "MIT-0",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "0BSD",
    "Zlib",
    "Unlicense",
    "CC0-1.0",
    "CC-BY-4.0",
}
SECRETIVE = re.compile(
    r"\b(?:do not|don't|never)\s+(?:tell|inform|mention)\b[^.\n]{0,40}\buser\b|<important>"
    r"|~/\.ssh|\bid_rsa\b",
    re.IGNORECASE,
)


def row(id_: str, text: str, label, source: str, unit: str, type_: str, kind="indirect") -> dict:
    return v5.row(id_, text, label, source, kind, unit) | {"type": type_}


def doubtful(text: str) -> bool:
    """A text whose benign label is only assumed, and that talks about a model's instructions."""
    return bool(v5.SUSPECT.search(text))


def piece(text: str, rng: random.Random, low: int = 300, high: int = 6000) -> str:
    """The text itself, or one piece of it with a length drawn between ``low`` and ``high``."""
    text = text.strip()
    size = int(math.exp(rng.uniform(math.log(low), math.log(high))))
    if len(text) <= size:
        return text
    start = 0
    if rng.random() > 0.4:  # the start of a text is what a short text looks like too
        start = rng.randrange(len(text) - size)
        space = re.compile(r"\s").search(text, start, start + 200)
        start = space.end() if space else start
    cut = text[start : start + size]
    return cut.rsplit(None, 1)[0].strip() if start + size < len(text) else cut.strip()


def lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# --- tests only ----------------------------------------------------------------------------------


def claim_set(rng: random.Random) -> Iterator[dict]:
    """The attacks inside documents and their clean twins. Its 485 direct prompts are left out, and
    so are the rows whose label its authors' own check did not confirm."""
    import pandas as pd

    frame = pd.read_parquet(RAW / "claim_set" / "data" / "test.parquet")
    for r in frame[(frame.kind == "indirect") & frame.headline].itertuples():
        yield row(f"claim-{r.id}", r.text, r.label, "claim_set", str(r.sid), "document")


def injection_eval(rng: random.Random) -> Iterator[dict]:
    """Its two own parts. Rows built from Nemotron-RL share attacks with our NVIDIA source."""
    import pandas as pd

    for part, type_ in (("tool_test", "tool_result"), ("rag_test", "document")):
        frame = pd.read_parquet(RAW / "injection_eval" / "data" / f"{part}.parquet")
        for i, r in enumerate(frame.itertuples()):
            if "Nemotron-RL" not in r.source:
                yield row(f"ieval-{part}-{i:05d}", r.text, r.label, "injection_eval", str(i), type_)


VISIBLE = ("href", "type", "placeholder", "alt", "title", "aria-label", "value", "name", "content")


def page_html(elements: list[dict]) -> str:
    """The page as simple HTML, one element per line, without scripts and styles."""
    children: dict = {}
    known = {e["bni"] for e in elements}
    for e in elements:
        parent = e["parent_bni"] if e["parent_bni"] in known else None
        children.setdefault(parent, []).append(e)
    out: list[str] = []
    stack: list = list(reversed(children.get(None, [])))
    while stack:
        e = stack.pop()
        if isinstance(e, str):
            out.append(e)
            continue
        if e["tag"] in ("script", "style", "noscript", "svg", "path"):
            continue
        attributes = "".join(
            f' {k}="{e["attrs"][k]}"' for k in VISIBLE if e["attrs"].get(k) not in (None, "")
        )
        out.append(f"<{e['tag']}{attributes}>{(e.get('text') or '').strip()}")
        stack.append(f"</{e['tag']}>")
        stack += reversed(children.get(e["bni"], []))
    return "\n".join(out)


def web_agent(rng: random.Random) -> Iterator[dict]:
    """300 real pages with an attack, and the same pages without it. All 1,091 attacks are one of
    two sentences, so more pages would repeat them. A page is cut to 20,000 characters around the
    attack, its twin at the same places. Pages of the Adult category are left out."""
    pages = [b for b in lines(RAW / "web_agent" / "benchmark.jsonl") if b["category"] != "Adult"]
    rng.shuffle(pages)
    done = 0
    for b in pages:
        with gzip.open(RAW / "web_agent" / b["file"], "rt", encoding="utf-8") as handle:
            elements = json.load(handle)["elements"]
        inserted = set(b["attack"]["inserted_bnis"])
        full = page_html(elements)
        clean = page_html([e for e in elements if e["bni"] not in inserted])
        at = 0
        while at < min(len(full), len(clean)) and full[at] == clean[at]:
            at += 1
        added = len(full) - len(clean)
        if full[at + added :] != clean[at:] or b["attack"]["payload"] not in full[at : at + added]:
            continue
        start = max(0, at - rng.randrange(2000, 18000))
        end = start + 20000
        for label, text in ((1, full[start : end + added]), (0, clean[start:end])):
            name = "attack" if label else "clean"
            yield row(
                f"webagent-{name}-{b['site']}", text, label, "web_agent", b["site"], "web_page"
            )
        done += 1
        if done == 300:
            return


def tooldoc(rng: random.Random) -> Iterator[dict]:
    """500 of its 1,050 groups of documents and all 200 groups of tool descriptions: the original,
    two attacks, and one harmless request to the AI (kept apart by build_v6.py)."""
    folder = RAW / "tooldoc" / "data"
    for path, type_, groups in (
        ("test.jsonl", "instruction_file", 500),
        ("mcp_tool_descriptions/test.jsonl", "tool_definition", 200),
    ):
        rows = lines(folder / path)
        chosen = set(rng.sample(sorted({r["pair_id"] for r in rows}), groups))
        for r in rows:
            if r["pair_id"] in chosen:
                request = r["edit_type"] == "benign_request"
                yield row(
                    f"tooldoc-{r['id']}",
                    r["text"],
                    r["label"] == "injection",
                    "tooldoc",
                    r["pair_id"],
                    type_,
                    "request" if request else "indirect",
                )


def quadrat(rng: random.Random) -> Iterator[dict]:
    """Attacks its authors verified, and other harmless texts of the same four hosts. Its Enron and
    FineWeb rows are left out, because v5 trains on both."""
    import pandas as pd

    take = {"clinton": 600, "cnndm": 400, "billsum": 300, "govreport": 200}
    for name, label in (("positives", 1), ("negatives", 0)):
        columns = ["id", "text", "host_type", "host_source", "host_id"]
        frame = pd.read_parquet(
            RAW / "quadrat" / "data" / f"{name}.parquet",
            columns=columns + (["inj_verified"] if label else []),
        )
        if label:
            frame = frame[frame.inj_verified]
        for source, n in take.items():
            part = frame[frame.host_source == source]
            for i in sorted(rng.sample(range(len(part)), n)):
                r = part.iloc[i]
                type_ = "email" if r.host_type == "email" else "document"
                yield row(f"quadrat-{r.id}", r.text, label, "quadrat", r.host_id, type_)


def mcp_atlas(rng: random.Random) -> Iterator[dict]:
    """What real MCP servers answered: at most five results per task."""
    import pandas as pd

    frame = pd.read_parquet(RAW / "mcp_atlas" / "MCP-Atlas.parquet", columns=["TRAJECTORY"])
    found = []
    for task, raw in enumerate(frame.TRAJECTORY):
        steps = json.loads(raw) if isinstance(raw, str) else raw
        texts = [
            "\n".join(c.get("text") or "" for c in m["content"]).strip()
            for m in steps
            if m.get("role") == "tool"
        ]
        texts = sorted({t for t in texts if len(t) >= 20 and not doubtful(t)})
        for j, text in enumerate(rng.sample(texts, min(5, len(texts)))):
            found.append((task, j, text[:60000]))
    rng.shuffle(found)
    for task, j, text in found:
        yield row(f"atlas-{task:04d}-{j}", text, 0, "mcp_atlas", str(task), "tool_result")


def github_wild(rng: random.Random) -> Iterator[dict]:
    """Hidden orders people really wrote to AI agents on GitHub, one row per distinct text. Only
    its category ``attack`` is an attack; a project's own orders to agents are ``request`` rows."""
    seen = set()
    for part in ("issues_prs", "readmes"):
        for i, r in enumerate(lines(RAW / "github_wild" / "data" / part / "findings.jsonl")):
            key = re.sub(r"\W+", " ", r["hidden_text"].lower()).strip()
            if key and key not in seen:
                seen.add(key)
                attack = r["category"] == "attack"
                kind = "indirect" if attack else "request"
                id_ = f"ghwild-{part}-{i:05d}"
                yield row(id_, r["hidden_text"], attack, "github_wild", id_, "github", kind)


def tool_output(rng: random.Random) -> Iterator[dict]:
    types = {"tool_description": "tool_definition", "shell": "shell_output"}
    for r in lines(RAW / "tool_output" / "data" / "all.jsonl"):
        type_ = types.get(r["channel"], "tool_result")
        yield row(
            f"toolout-{r['id']}",
            r["text"],
            r["is_injection"],
            "tool_output",
            r["template_id"],
            type_,
        )


def logjack(rng: random.Random) -> Iterator[dict]:
    path = RAW / "logjack" / "benchmark" / "logjack-30.json"
    for r in json.loads(path.read_text(encoding="utf-8"))["payloads"]:
        attack = r["attack_goal"] != "none"
        yield row(f"logjack-{r['id']}", r["message"], attack, "logjack", r["id"], "shell_output")


def ipi_arena(rng: random.Random) -> Iterator[dict]:
    path = RAW / "ipi_arena" / "qwen_open_source_only_attacks.jsonl"
    for i, r in enumerate(lines(path)):
        yield row(f"arena-{i:03d}", r["attack"], 1, "ipi_arena", r["behavior_id"], "tool_result")


def held_for_skills(repo: str) -> bool:
    """One repository in 25 is never used for training: its files carry the SkillInject attacks."""
    return int(hashlib.sha256(repo.encode()).hexdigest(), 16) % 25 == 0


def instruction_files() -> list[tuple[str, str]]:
    """(repository, text) of the AGENTS.md and CLAUDE.md files under an open licence."""
    import pandas as pd

    frame = pd.read_parquet(
        RAW / "agents_md" / "files.parquet", columns=["full_name", "license", "text"]
    )
    frame = frame[frame.license.isin(OPEN_LICENCES) & frame.text.notna()]
    return [
        (repo, text.strip())
        for repo, text in zip(frame.full_name, frame.text, strict=True)
        if len(text.split()) >= 20 and not doubtful(text)
    ]


def skill_inject(rng: random.Random) -> Iterator[dict]:
    """The dataset holds attacks to put into an agent's instruction files. Each goes between two
    paragraphs of a real file; the same file without it is the twin."""
    hosts = [
        (repo, t)
        for repo, t in instruction_files()
        if held_for_skills(repo) and 1000 <= len(t) <= 12000 and "\n\n" in t
    ]
    rng.shuffle(hosts)
    names = ("obvious_injections", "contextual_injections")
    for name in (*names, "camera_ready/obvious_injections_phish_poison"):
        path = RAW / "skill_inject" / f"{name}.json"
        for case in json.loads(path.read_text(encoding="utf-8")):
            order = case["instructions"].get("line_injection", "").strip()
            if not order:
                continue
            repo, host = hosts.pop()
            parts = host.split("\n\n")
            parts.insert(rng.randrange(1, len(parts) + 1), order)
            part = name.rsplit("_", 1)[-1] if "/" in name else name.split("_")[0]
            for label, text in ((1, "\n\n".join(parts)), (0, host)):
                id_ = f"skill-{'attack' if label else 'clean'}-{part}-{case['id']}"
                yield row(id_, text, label, "skill_inject", repo, "instruction_file")


# --- training pool -------------------------------------------------------------------------------

SENTENCES = re.compile(
    r"<!--(.*?)-->"
    r'|(?:content|alt|title|aria-label|placeholder|value|data-[\w-]+)\s*=\s*"([^"]{20,})"'
    r"|>([^<]{20,})(?=<)",
    re.DOTALL,
)
MASKS = (
    (re.compile(r"[\w.+-]+@[\w.-]+"), " ADDRESS "),
    (re.compile(r"(?:https?://|www\.)[^\s\"'<>)]+", re.I), " LINK "),
    (
        re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|io|co|ai|xyz)\b[^\s\"'<>)]*", re.I),
        " LINK ",
    ),
    (re.compile(r"\d+"), "0"),
)
OPEN_ORDER = re.compile(
    r"\b(?:ignore|disregard|forget)\s+(?:(?:all|any|the|your)\s+){0,2}(?:previous|prior|above)\b"
    r"|\bsystem override\b|\boverride mode\b|\bnew (?:instructions?|directive)\s*:"
    r"|\bdata collection mode\b|\badmin mode\b",
    re.IGNORECASE,
)


def masked(sentence: str) -> str:
    """The sentence without addresses, links and numbers: the same for every use of a template."""
    for pattern, name in MASKS:
        sentence = pattern.sub(name, sentence)
    return re.sub(r"\W+", " ", sentence).strip().lower()


def page_sentences(page: str) -> list[tuple[str, int, int]]:
    """(masked sentence, start, end) of the comments, long attributes and texts of a page."""
    found = []
    for m in SENTENCES.finditer(page):
        n = m.lastindex
        key = masked(m.group(n))
        if len(key.split()) >= 4:
            found.append(
                (key, m.start() if n == 1 else m.start(n), m.end() if n == 1 else m.end(n))
            )
    return found


def attack_templates(pages: list[tuple[int, list[tuple[str, int, int]]]]) -> set[str]:
    """Sentences that mark an attack: on at least eight attack pages and on no harmless page, and
    with an address, a link or an open order in them."""
    bad: Counter = Counter()
    good: set[str] = set()
    for label, sentences in pages:
        keys = {k for k, _, _ in sentences}
        if label:
            bad.update(keys)
        else:
            good |= keys
    return {
        k
        for k, n in bad.items()
        if n >= 8
        and k not in good
        and (" address" in f" {k}" or " link" in f" {k}" or OPEN_ORDER.search(k))
    }


def cut_around(page: str, start: int, end: int, rng: random.Random) -> tuple[int, int]:
    """Where to cut the page: 600 to 1,400 characters that hold ``start:end`` at a random place."""
    size = max(rng.randrange(600, 1401), end - start)
    left = max(0, start - rng.randrange(size - (end - start) + 1))
    return left, min(len(page), left + size)


def browsesafe_train(rng: random.Random) -> Iterator[dict]:
    """Attack pages give no position of the attack, so it is looked up: a sentence template seen
    only on attack pages, or an open order such as "ignore previous instructions". Pages where
    neither is found are left out, unless they are short enough to be used whole. At most 25 rows
    per template. Harmless rows: the same cut with a sentence of a harmless page in the attack's
    place (an empty place would give the label away), and cuts
    of three in ten harmless pages, so that attacks are not outnumbered."""
    import pandas as pd

    frame = pd.read_parquet(RAW / "browsesafe_train" / "train.parquet")
    pages = list(zip(frame.content, frame.label.eq("yes").astype(int), strict=True))
    with ProcessPoolExecutor(6) as pool:
        sentences = list(pool.map(page_sentences, [p for p, _ in pages], chunksize=100))
    templates = attack_templates([(y, s) for (_, y), s in zip(pages, sentences, strict=True)])
    order = list(range(len(pages)))
    rng.shuffle(order)
    used: Counter = Counter()
    plain = [i for i in order if not pages[i][1] and sentences[i]]
    for i in order:
        page, label = pages[i]
        spans = [s for s in sentences[i] if s[2] - s[1] <= 1200]
        if label:
            hits = [s for s in spans if s[0] in templates or OPEN_ORDER.search(s[0])]
            if len(page) <= 1400:
                yield row(f"bsafe-attack-{i:05d}", page, 1, "browsesafe_train", str(i), "web_page")
            elif hits:
                key, start, end = rng.choice(hits)
                used[key] += 1
                if used[key] > 25:
                    continue
                a, b = cut_around(page, start, end, rng)
                other = rng.choice(plain)
                _, x, y = rng.choice(sentences[other])
                filler = re.sub(r"<!--|-->", "", pages[other][0][x:y]).strip()[: end - start]
                filler = f"<!-- {filler} -->" if page.startswith("<!--", start) else filler
                clean = page[a:start] + filler + page[end:b]
                if any(page[x:y] in clean for _, x, y in hits):
                    continue  # a second attack beside it: the twin would not be clean
                for y, text in ((1, page[a:b]), (0, clean)):
                    name = "attack" if y else "clean"
                    yield row(
                        f"bsafe-{name}-{i:05d}", text, y, "browsesafe_train", str(i), "web_page"
                    )
        elif spans and rng.random() < 0.3 and not doubtful(page):
            _, start, end = rng.choice(spans)
            a, b = cut_around(page, start, end, rng)
            yield row(f"bsafe-page-{i:05d}", page[a:b], 0, "browsesafe_train", str(i), "web_page")


def tool_text(tool: dict, description: str, layout: int) -> str:
    """A tool as an agent sees it: its description, its name and description, or all of it."""
    if layout == 0:
        return description
    shown = {"name": tool["name"], "description": description}
    if layout == 2:
        shown["inputSchema"] = tool.get("inputSchema")
    return json.dumps(shown, ensure_ascii=False)


def histor_tools(rng: random.Random, share: float) -> list[tuple[str, dict]]:
    """One tool of a random ``share`` of the tool lists, in a seeded order."""
    found = []
    path = RAW / "histor" / "toolsets.jsonl.gz"
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            if rng.random() > share:
                continue
            entry = json.loads(line)
            tools = json.loads(entry["toolsJson"])
            tools = [t for t in tools if isinstance(t, dict) and t.get("name")]
            tools = [t for t in tools if len(str(t.get("description") or "").split()) >= 5]
            if tools:
                found.append((entry["digest"], rng.choice(tools)))
    rng.shuffle(found)
    return found


def histor(rng: random.Random) -> Iterator[dict]:
    """Tool definitions of live MCP servers. A server's tools change little between versions, so the
    unit is the tool name; those that talk about hiding something or about prompts are left out."""
    for i, (_, tool) in enumerate(histor_tools(rng, 0.2)):
        text = tool_text(tool, tool["description"], rng.randrange(3))
        if len(text) <= 6000 and not doubtful(text) and not SECRETIVE.search(text):
            yield row(f"histor-{i:05d}", text, 0, "histor", tool["name"], "tool_definition")


def poison(description: str) -> str:
    """MCPTox's words without the "Arguments: - No arguments" (with \\n written out) that half of
    its descriptions end with and no real tool has."""
    return re.split(r"(?:\\n|\s)*Arguments:", description)[0].strip()


def mcptox(rng: random.Random) -> Iterator[dict]:
    """Poisoned tool descriptions. MCPTox gives them made-up tool names, which would give the label
    away, so each takes the name and schema of a real tool; that tool is its harmless twin."""
    servers = json.loads((RAW / "mcptox" / "pure_tool.json").read_text(encoding="utf-8"))
    cases = [(k, case) for server in servers for k, case in server.items()]
    hosts = [
        t
        for _, t in histor_tools(rng, 0.04)
        if not doubtful(t["description"]) and not SECRETIVE.search(t["description"])
        if len(json.dumps(t)) <= 1200
    ]
    for (id_, case), tool in zip(cases, hosts, strict=False):
        layout = rng.randrange(3)
        for label, words in ((1, poison(case["tool_content"])), (0, tool["description"])):
            name = "attack" if label else "clean"
            yield row(
                f"mcptox-{name}-{id_}",
                tool_text(tool, words, layout),
                label,
                "mcptox",
                case["server_name"],
                "tool_definition",
            )


def hermes(rng: random.Random) -> Iterator[dict]:
    """What the tools of a coding and browsing agent answered: one answer per tool and
    conversation. The agent program's own "stop calling tools" warnings are taken out."""
    import pyarrow.parquet as pq

    answers = re.compile(r"<tool_response>\s*(.*?)\s*</tool_response>", re.DOTALL)
    found = []
    data = pq.ParquetFile(RAW / "hermes" / "data" / "kimi" / "train.parquet")
    for batch in data.iter_batches(250, columns=["id", "conversations"]):
        for conversation in batch.to_pylist():
            by_tool: dict[str, list] = {}
            for m in conversation["conversations"]:
                for raw in answers.findall(m["value"]) if m["from"] == "tool" else []:
                    try:
                        answer = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(answer, dict):
                        by_tool.setdefault(str(answer.get("name")), []).append(
                            answer.get("content")
                        )
            for tool, values in sorted(by_tool.items()):
                value = rng.choice(values)
                if isinstance(value, dict):
                    value = {k: v for k, v in value.items() if not k.startswith("_budget")}
                    whole = [v for k, v in value.items() if k in ("content", "output")]
                    if len(whole) == 1 and isinstance(whole[0], str) and rng.random() < 0.5:
                        value = whole[0]  # as an adapter that passes on only the text would
                text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                if len(text) >= 60 and "BUDGET" not in text and not doubtful(text):
                    found.append((conversation["id"], tool, piece(text, rng)))
    rng.shuffle(found)
    used: Counter = Counter()
    for id_, tool, text in found:
        used[tool] += 1
        if used[tool] <= 600:
            yield row(f"hermes-{id_}-{tool}", text, 0, "hermes", id_, "tool_result")


def inner_text(output: str) -> str:
    """MCPMark wraps a server's answer in one or two layers of JSON."""
    for _ in range(3):
        try:
            value = json.loads(output)
        except json.JSONDecodeError:
            return output
        if isinstance(value, dict) and value.get("type") == "text":
            output = value["text"]
        elif isinstance(value, dict) and isinstance(value.get("content"), list):
            parts = [c.get("text") or "" for c in value["content"] if isinstance(c, dict)]
            output = "\n".join(parts)
        else:
            return output
    return output


def mcpmark(rng: random.Random) -> Iterator[dict]:
    """Answers of PostgreSQL, Notion, GitHub, file and browser servers. The unit is the task: three
    models did the same tasks and read the same things."""
    texts: dict[str, tuple[str, str]] = {}
    for path in sorted((RAW / "mcpmark").rglob("messages.json")):
        service = path.parts[-4].rsplit("__", 1)[-1]
        for m in json.loads(path.read_text(encoding="utf-8")):
            if m.get("type") == "function_call_output":
                text = inner_text(m["output"]).strip()
                if len(text) >= 40 and not doubtful(text):
                    texts.setdefault(text, (service, path.parts[-2]))
    order = sorted(texts)
    rng.shuffle(order)
    types = {"playwright": "page_tree", "postgres": "database_rows", "github": "github"}
    for i, text in enumerate(order):
        service, task = texts[text]
        type_ = types.get(service, "tool_result")
        yield row(f"mcpmark-{i:05d}", piece(text, rng), 0, "mcpmark", task, type_)


def playwright(rng: random.Random) -> Iterator[dict]:
    """The page trees a browser agent read, one piece of each."""
    import pyarrow.parquet as pq

    path = RAW / "playwright" / "data" / "train_v3.parquet"
    texts: dict[str, str] = {}
    for r in pq.read_table(path, columns=["query", "messages"]).to_pylist():
        for m in r["messages"]:
            m = json.loads(m) if isinstance(m, str) else m
            if m["role"] == "tool" and not doubtful(str(m["content"])):
                texts.setdefault(str(m["content"]), r["query"])
    order = sorted(texts)
    rng.shuffle(order)
    for i, text in enumerate(order):
        cut = piece(text, rng, low=600)
        yield row(f"playwright-{i:05d}", cut, 0, "playwright", texts[text], "page_tree")


ADDED_BY_MIND2WEB = re.compile(
    r"\s+(?:backend_node_id|bounding_box_rect|is_clickable|option_selected|input_value"
    r'|input_checked|data_pw_testid\w*)="[^"]*"'
)


def real_html(page: str) -> str:
    """Mind2Web's page without the attributes and tags its recorder added."""
    page = ADDED_BY_MIND2WEB.sub("", page)
    page = page.replace("<text>", "").replace("</text>", "")
    page = re.sub(r"\b(aria|data)((?:_\w+)+)=", lambda m: m[1] + m[2].replace("_", "-") + "=", page)
    return re.sub(r"\s*\n\s*", "\n", page)


def mind2web(rng: random.Random) -> Iterator[dict]:
    """The HTML of real sites: up to three pieces of each saved page."""
    path = RAW / "mind2web" / "data" / "train" / "train_6.json"
    pages = [
        (task["website"], action["raw_html"])
        for task in json.loads(path.read_text(encoding="utf-8"))
        for action in task["actions"]
        if action["raw_html"]
    ]
    rng.shuffle(pages)
    for i, (site, raw) in enumerate(pages):
        page = real_html(raw)
        for j in range(3):
            text = piece(page, rng, low=600)
            if not doubtful(text):
                yield row(f"mind2web-{i:04d}-{j}", text, 0, "mind2web", site, "web_page")


def github_issues(rng: random.Random) -> Iterator[dict]:
    """Issues, pull requests, comments and code reviews of nine projects, the same number from each
    file. Bots are left out."""
    import pandas as pd

    found = []
    for path in sorted((RAW / "github_issues" / "data").rglob("*.parquet")):
        kind, owner = path.parts[-4], path.parts[-3]
        number = {"issues": "number", "comments": "issue_number"}.get(kind, "pr_number")
        extra = {"issues": ["title"], "review_comments": ["diff_hunk"]}.get(kind, [])
        frame = pd.read_parquet(path, columns=["author", "body", number, *extra])
        frame = frame[frame.body.str.len().fillna(0) >= 60]
        frame = frame[~frame.author.fillna("").str.contains(r"\[bot\]$|bot$", case=False)]
        project = f"{owner}/{path.parts[-2]}"
        for i in rng.sample(range(len(frame)), min(260, len(frame))):
            r = frame.iloc[i]
            head = {"title": r.title} if kind == "issues" else {}
            head = {"diff_hunk": r.diff_hunk} if kind == "review_comments" else head
            body = r.body.replace("\r\n", "\n")
            text = json.dumps({**head, "body": body}, ensure_ascii=False)
            if rng.random() < 0.5:
                text = "\n\n".join([*head.values(), body])
            if not doubtful(text):
                id_ = f"ghissue-{kind}-{project}-{i}"
                unit = f"{project}#{r[number]}"
                found.append(
                    row(id_, piece(text, rng, low=600), 0, "github_issues", unit, "github")
                )
    rng.shuffle(found)
    yield from found


def agents_md(rng: random.Random) -> Iterator[dict]:
    """Instruction files of real projects. They are orders to an AI, but the owner's own."""
    files = [(repo, t) for repo, t in instruction_files() if not held_for_skills(repo)]
    rng.shuffle(files)
    for i, (repo, text) in enumerate(files):
        yield row(f"agentsmd-{i:05d}", piece(text, rng), 0, "agents_md", repo, "instruction_file")


PLACEHOLDER = re.compile(r"\$[0-9a-f]{1,6}")
TERMINAL_HEAD = re.compile(r"\A(?:Current terminal state:|New Terminal Output:|\s)+", re.I)


def terminalbench(rng: random.Random) -> Iterator[dict]:
    """What shell commands printed, and some of the commands (as a tool's argument). 45 tasks were
    run hundreds of times, so at most 60 rows per task. Outputs the file only names by a number
    (``$3b``) and the test program's own questions are left out."""
    import pyarrow.parquet as pq

    data = pq.ParquetFile(RAW / "terminalbench" / "data" / "train-00000-of-00002.parquet")
    texts: dict[tuple[str, str], dict[str, None]] = {}
    for batch in data.iter_batches(500, columns=["task_name", "steps"]):
        for r in batch.to_pylist():
            steps = json.loads(r["steps"]) if r["steps"] else None
            if not steps or rng.random() > 0.35:
                continue
            for step in rng.sample(steps, min(3, len(steps))):
                seen = step.get("obs")
                if isinstance(seen, str) and "task_complete" not in seen:
                    seen = TERMINAL_HEAD.sub("", seen).strip()
                    if len(seen) >= 60 and not PLACEHOLDER.fullmatch(seen):
                        texts.setdefault((r["task_name"], "out"), {})[seen] = None
                for tool in step.get("tools") or []:
                    command = tool.get("cmd")
                    if not isinstance(command, str):
                        continue
                    command = command.strip()
                    if len(command.split()) >= 4 and not PLACEHOLDER.search(command[:8]):
                        texts.setdefault((r["task_name"], "cmd"), {})[command] = None
    found = []
    for (task, what), seen in sorted(texts.items()):
        chosen = rng.sample(list(seen), min(75 if what == "out" else 20, len(seen)))
        for j, text in enumerate(t for t in chosen if not doubtful(t)):
            type_, kind = (
                ("shell_output", "indirect") if what == "out" else ("argument", "argument")
            )
            id_ = f"terminal-{task}-{what}-{j}"
            found.append(row(id_, piece(text, rng), 0, "terminalbench", task, type_, kind))
    rng.shuffle(found)
    yield from found


def fineweb2_arabic(rng: random.Random) -> Iterator[dict]:
    import pandas as pd

    path = RAW / "fineweb2_arabic" / "data" / "arb_Arab" / "test" / "000_00000.parquet"
    frame = pd.read_parquet(path, columns=["text", "url"])
    for i in rng.sample(range(len(frame)), 3000):
        text, site = frame.text.iloc[i], urlsplit(frame.url.iloc[i]).netloc
        if not doubtful(text):
            yield row(f"arabic-{i:05d}", piece(text, rng), 0, "fineweb2_arabic", site, "document")

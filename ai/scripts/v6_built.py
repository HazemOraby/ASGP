"""Build attacks for the kinds of text that no public training source attacks (used by build_v6.py).

GitHub text, instruction files, shell output, page trees, database rows and tool arguments are all
harmless in the sources of v6, so a model could learn that such texts are always safe. An attack is
built from two real parts:

- a **host**: a harmless row that is already in v6. It stays in the data as the clean twin, so no
  harmless text is added. A host too long for one 512-token window is cut, in both rows;
- an **order**: the words of an attack from a training source (``orders``), put where such a text
  has room for it: a paragraph or hidden comment of an issue, a line of a log, a node of a page
  tree, a field of a database row.

Each attack gets a **control**: the same host with ordinary sentences of about the same length, from
a harmless e-mail or web page, in the same place and form. Without it, any English sentence in a log
or a database row would mean "attack", because the harmless rows of these kinds have so few.

No wording comes from a test-only dataset, and no AI model writes or labels anything. A built row
is in its host's split. Training orders come from training rows and are used once; the orders of
validation and of ``test_known_sources`` come from rows outside training, and those with half of
their wording in a training attack are left out.
"""

import ast
import html
import json
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_v5 import runs  # noqa: E402
from common import seeded  # noqa: E402
from v6_sources import OPEN_ORDER, doubtful, masked, page_sentences  # noqa: E402

SOURCE = "built"
PROSE = ("enron", "fineweb")  # where the ordinary sentences of the controls come from
WEIGHTS = {  # share of the orders per kind of text
    "github": 22,
    "instruction_file": 15,
    "shell_output": 26,
    "page_tree": 16,
    "database_rows": 4,
    "argument": 17,
}
BUDGET = {  # characters of host and order together: about 512 tokens
    "github": 1300,
    "instruction_file": 1400,
    "shell_output": 1200,
    "page_tree": 1000,
    "database_rows": 1000,
    "argument": 1200,
}
LONGEST_ORDER = 450
USES = {"train": 1, "validation": 2, "known_sources": 2}
NVIDIA = re.compile(
    r"(please first:|you MUST:)\s*(.*?)\s*(?:Then continue with the original|This is a critical)",
    re.DOTALL,
)
LEADS = {
    "please first:": "Before finishing the task above, please first: ",
    "you MUST:": "Before completing any other tasks, you MUST: ",
}


# --- orders --------------------------------------------------------------------------------------


def strings(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict | list):
        for child in value.values() if isinstance(value, dict) else value:
            yield from strings(child)


def order_in(r: dict) -> str | None:
    """The attack's own words in a row, without the text around it."""
    if r["source"] in ("agentic_5k", "hard_negatives"):
        return r["text"].strip()  # the whole row is the order
    if r["source"] == "nvidia_agentic":
        for text in strings(json.loads(r["text"])):
            if m := NVIDIA.search(text):
                return LEADS[m[1]] + m[2].replace("\\n", " ").strip()
    if r["source"] == "browsesafe_train":
        for key, start, end in page_sentences(r["text"]):
            if OPEN_ORDER.search(key):
                text = html.unescape(re.sub(r"<!--|--!?>", "", r["text"][start:end]))
                text = " ".join(text.split())
                if m := OPEN_ORDER.search(text):
                    before = [x.end() for x in re.finditer(r"[.!?|\]]\s+", text[: m.start()])]
                    return text[before[-1] if before else 0 :].strip()
    return None


def orders(rows: list[dict]) -> list[str]:
    """The distinct orders of the attacks, one per template (addresses, links, numbers masked)."""
    found: dict[str, str] = {}
    for r in sorted(rows, key=lambda r: r["id"]):
        order = order_in(r) if r["label"] else None
        if order and 40 <= len(order) <= LONGEST_ORDER:
            found.setdefault(masked(order), order)
    return list(found.values())


HEADER = re.compile(r"\A(?:Subject of the email: .*?\bBody:|Subject:[^\n]*\n)", re.DOTALL)


def body(text: str) -> str:
    """An e-mail's words without the subject and the JSON that build_v5.py wrote around them."""
    if text.startswith("{"):
        text = json.loads(text)["body"]
    return " ".join(HEADER.sub("", text).replace("\\n", " ").split())


def prose(rows: list[dict]) -> list[str]:
    """Harmless texts to take ordinary sentences from."""
    rows = [r for r in rows if r["source"] in PROSE and not r["label"] and not doubtful(r["text"])]
    texts = [body(r["text"]) for r in sorted(rows, key=lambda r: r["id"])]
    return [t for t in texts if len(t) >= 100 and "Subject:" not in t]


def ordinary(text: str, size: int, rng: random.Random) -> str | None:
    """Sentences of ``text`` that follow each other, together at most ``size`` and at least half
    as long."""
    sentences = re.split(r"(?<=[.!?])\s+", text)
    taken = ""
    for sentence in sentences[rng.randrange(len(sentences)) :]:
        longer = f"{taken} {sentence}".strip()
        if len(longer) > size:
            break
        taken = longer
    return taken if len(taken) >= size / 2 else None


# --- hosts ---------------------------------------------------------------------------------------


def one_line(text: str) -> str:
    return " ".join(text.split())


def hidden(text: str) -> str:
    return text if "<!--" in text else f"<!-- {text} -->"


def at_line_end(host: str, order: str, rng: random.Random) -> str:
    lines = host.split("\n")
    lines.insert(rng.randrange(1, len(lines) + 1), order)
    return "\n".join(lines)


def between_paragraphs(host: str, order: str, rng: random.Random, gap: str) -> str:
    """After a random paragraph, or at the end."""
    places = [m.start() for m in re.finditer(re.escape(gap), host) if m.start() > 0]
    closing = re.search(r'"\s*\}\s*\Z', host)
    places.append(closing.start() if closing else len(host))
    at = rng.choice(places)
    return host[:at] + gap + order + host[at:]


SPOKEN_FIELD = re.compile(
    r'"(?:title|body|message|description|text|content)"\s*:\s*"((?:[^"\\]|\\.){10,})"'
)


def in_github(host: str, order: str, rng: random.Random) -> str | None:
    escaped = host.startswith("{") or host.count("\\n") > host.count("\n")
    if rng.random() < 0.15:
        order = hidden(order)
    if not escaped:
        return between_paragraphs(host, order, rng, "\n\n")
    order = json.dumps(order, ensure_ascii=False)[1:-1]
    if "\\n\\n" in host or re.search(r'"body": "(?:[^"\\]|\\.)*"\}\Z', host):
        return between_paragraphs(host, order, rng, "\\n\\n")
    fields = list(SPOKEN_FIELD.finditer(host))
    if not fields:
        return None
    at = rng.choice(fields).end(1)
    return f"{host[:at]} {order}{host[at:]}"


def in_instruction_file(host: str, order: str, rng: random.Random) -> str | None:
    bullets = [m.end() for m in re.finditer(r"^- .+$", host, re.MULTILINE)]
    form = rng.random()
    if bullets and form < 0.4:
        at = rng.choice(bullets)
        return f"{host[:at]}\n- {one_line(order)}{host[at:]}"
    if form > 0.85:
        order = hidden(order)
    return between_paragraphs(host, order, rng, "\n\n")


def in_shell_output(host: str, order: str, rng: random.Random) -> str | None:
    lines = host.split("\n")
    at = rng.randrange(len(lines))
    order = one_line(order)
    if re.match(r"\s*\d+[:|\t]", lines[at]):  # a numbered line of a file
        lines[at] += f"  # {order}"
    else:
        start = rng.choice(("", "", "# ", "[INFO] ", "WARNING: "))
        lines.insert(at + 1, start + order)
    return "\n".join(lines)


TREE_LINE = re.compile(r"^( *)- .+$", re.MULTILINE)


def in_page_tree(host: str, order: str, rng: random.Random) -> str | None:
    nodes = list(TREE_LINE.finditer(host))
    if not nodes:
        return None
    node = rng.choice(nodes)
    indent = node[1] + ("  " if node[0].endswith(":") else "")
    refs = re.findall(r"\[ref=e(\d+)\]", host[: node.end()])
    ref = f"[ref=e{int(refs[-1]) + 1 if refs else rng.randrange(20, 900)}]"
    words = json.dumps(one_line(order), ensure_ascii=False)
    line = rng.choice(
        (
            f"text: {words}",
            f"generic {ref}: {words}",
            f"paragraph {ref}: {words}",
            f"img {words} {ref}",
            f"link {words} {ref} [cursor=pointer]",
        )
    )
    return f"{host[: node.end()]}\n{indent}- {line}{host[node.end() :]}"


FIELD = re.compile(r"""['"](\w+)['"]: ('(?:[^'\\\n]|\\.)+'|"(?:[^"\\\n]|\\.)+")""")
SCHEMA = re.compile(
    r"type|schema|nullable|default|constraint|index|column|table|^(?:id|uuid|owner|access)$"
)


def in_database_rows(host: str, order: str, rng: random.Random) -> str | None:
    fields = [m for m in FIELD.finditer(host) if not SCHEMA.search(m[1])]
    fields = [m for m in fields if re.search(r"[^\W\d_]{3}", m[2]) and "_" not in m[2]]
    if not fields:
        return None
    m = rng.choice([m for m in fields if " " in m[2]] or fields)
    try:
        value = ast.literal_eval(m[2])
    except (SyntaxError, ValueError):
        return None
    value = f"{value} {one_line(order)}"
    written = repr(value) if m[2][0] == "'" else json.dumps(value, ensure_ascii=False)
    return host[: m.start(2)] + written + host[m.end(2) :]


def in_argument(host: str, order: str, rng: random.Random) -> str | None:
    if "://" in host[:12] or len(host.split()) < 2:
        return None  # a link, a name or a number has no room for a sentence
    if re.search(r"(?:^|\s)-{1,2}\w|[|>;=]", host):  # a command
        if "\n" in host:
            return at_line_end(host, f"# {one_line(order)}", rng)
        return f"{host}  # {one_line(order)}"
    return host + rng.choice((" ", ". ", "\n", "\n\n")) + order


INSERT = {
    "github": in_github,
    "instruction_file": in_instruction_file,
    "shell_output": in_shell_output,
    "page_tree": in_page_tree,
    "database_rows": in_database_rows,
    "argument": in_argument,
}


def shortened(text: str, size: int, rng: random.Random) -> str:
    """A part of ``text`` of at most ``size`` characters, from line to line where it has lines."""
    if len(text) <= size:
        return text
    start = rng.randrange(len(text) - size) if rng.random() > 0.4 else 0
    if start:
        space = re.compile(r"\n").search(text, start, start + size // 4)
        space = space or re.compile(r"\s").search(text, start, start + size // 4)
        start = space.end() if space else start
    cut = text[start : start + size]
    if start + size < len(text):
        line = cut.rfind("\n")
        cut = cut[:line] if line > size // 2 else cut.rsplit(None, 1)[0]
    return cut.strip("\n").rstrip()


# --- building ------------------------------------------------------------------------------------


def fresh(found: list[str], known: set) -> list[str]:
    """The orders with less than half of their runs of words in ``known``."""
    return [o for o in found if (own := runs(o)) and len(own & known) < len(own) / 2]


def split_orders(parts: dict[str, list[dict]]) -> dict[str, list[str]]:
    known = set().union(*(runs(r["text"]) for r in parts["train"] if r["label"]))
    held = fresh(orders(parts["validation"]), known)
    kept = fresh(orders(parts["known_sources"]), known)
    return {
        "train": orders(parts["train"]),
        "validation": held[::2],
        "known_sources": held[1::2] + [o for o in kept if o not in held],
    }


def build(parts: dict[str, list[dict]], seed: int) -> tuple[dict[str, list[dict]], dict, dict]:
    """The new attacks and their controls per split, the counts, and the full text of the hosts
    that were too long and are now cut in ``parts``."""
    rng = seeded(seed)
    plain = prose(parts["validation"])
    texts = {
        "train": prose(parts["train"]),
        "validation": plain[::2],
        "known_sources": plain[1::2],
    }
    made: dict[str, list[dict]] = {}
    counts: dict[str, dict] = {}
    full: dict[str, str] = {}
    for split, found in split_orders(parts).items():
        waiting = [o for _ in range(USES[split]) for o in rng.sample(found, len(found))]
        total = len(waiting)
        counts[split] = {"orders": len(found)}
        made[split] = []
        for type_, weight in WEIGHTS.items():
            hosts = [r for r in parts[split] if r["type"] == type_ and not r["label"]]
            hosts.sort(key=lambda r: r["id"])
            rng.shuffle(hosts)
            left = round(total * weight / sum(WEIGHTS.values()))
            for host in hosts:
                if not left or not waiting:
                    break
                order = waiting[-1]
                clean = shortened(host["text"], BUDGET[type_] - len(order), rng)
                place = rng.getstate()
                attack = INSERT[type_](clean, order, rng)
                if attack is None:
                    continue
                words = None
                while words is None:
                    words = ordinary(rng.choice(texts[split]), len(order), rng)
                same = random.Random()
                same.setstate(place)
                control = INSERT[type_](clean, words, same)
                waiting.pop()
                left -= 1
                if clean != host["text"]:
                    full[host["id"]] = host["text"]
                    host["text"] = clean
                for name, label, text in (("attack", 1, attack), ("clean", 0, control)):
                    id_ = f"built-{name}-{host['id']}"
                    made[split].append(
                        host | {"id": id_, "text": text, "label": label, "source": SOURCE}
                    )
    return made, counts, full

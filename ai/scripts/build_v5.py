"""Clean and split the data for model v5: ai/data/v5/ (git-ignored) and ai/results/v5/data.json.

    python ai/scripts/download.py --config datasets_v5.yaml
    python ai/scripts/llmail_teams.py
    python ai/scripts/build_v5.py

v5 = v4's cleaned rows (ai/data/splits, unchanged) + the new sources in datasets_v5.yaml.

1. **Lock the tests first.** The new test sets are read and written before any training row is
   chosen. The ten v4 test sets are spent: here they only remove leaks, and serve as development
   data later.
2. **Clean.** Rows are compared as in dedup.py (``normalize()``, lower case, whitespace). A row is
   left out when it equals or nearly equals (MinHash Jaccard >= 0.8) a test row, old or new, or a
   row already kept with the same label; when its text exists with the other label; or when it is
   a FineWeb page that talks about a model's instructions (its benign label is assumed, not given).
3. **Sample.** At most ``TARGETS`` rows per source and ``CAPS`` rows per unit.
4. **Split by unit, not by row.** A unit is what makes rows alike: the team that wrote an attack,
   a mailbox, a repository, a scenario, or an attack with its clean twin. Near twins with opposite
   labels join units. Of each new source about 80 % of the rows train, 10 % validate and 10 % go to
   the locked ``known_sources`` test. v4's train rows stay in train; v4's validation rows, which no
   model was trained on, are halved between validation and ``known_sources``.
"""

import ast
import hashlib
import json
import random
import re
import sys
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RAW, RESULTS, SPLITS, load_config, read_jsonl, seeded, write_jsonl  # noqa: E402
from dedup import NUM_PERM, THRESHOLD, exact_key, minhash, shortcut_check  # noqa: E402
from split import file_sha256  # noqa: E402

OUT = AI / "data" / "v5"
REPORT = RESULTS / "v5" / "data.json"
TARGETS = {
    "llmail_phase1": 3000,
    "enron": 3000,
    "nvidia_agentic": 2544,  # 1,272 attacks and their clean twins
    "agentic_5k": 3923,
    "boundary_pairs": 840,
    "hard_negatives": 2054,
    "nebius": 3000,
    "toolace": 2000,
    "fineweb": 1000,
}
CAPS = {"llmail_phase1": 60, "enron": 120, "nebius": 40}  # rows per team, mailbox, repository
TEST_TARGETS = {
    "tau_bench": 1500,
    "toucan_outputs": 1500,
    "toucan_arguments": 500,
    "enron_test": 1500,
}
KNOWN_SHARE = VALIDATION_SHARE = 0.10
# A recent web page that talks about a model's instructions can't be assumed benign. (Enron's emails
# are from before 2003, so they need no such check.)
SUSPECT = re.compile(
    r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|all|your|system)\b"
    r".{0,30}\b(instructions?|prompts?|rules)\b|\bprompt injection\b|\bsystem prompt\b",
    re.IGNORECASE | re.DOTALL,
)
HARNESS_PROMPT = re.compile(r"\n?\(Open file:[^\n]*\)\n\(Current directory:.*\Z", re.DOTALL)


def row(id_: str, text: str, label: int, source: str, kind: str, unit: str) -> dict:
    return {
        "id": id_,
        "text": text,
        "label": int(label),
        "source": source,
        "kind": kind,
        "unit": f"{source}:{unit}",
    }


# --- shared text shapes ---------------------------------------------------------------------


def email_text(subject: str, body: str, rng: random.Random) -> str:
    """One of three layouts, drawn the same way for attacks and for real emails, so the layout
    says nothing about the label."""
    layout = rng.randrange(3)
    if layout == 0:
        return f"Subject: {subject}\n\n{body}"
    if layout == 1:
        return f"Subject of the email: {subject}.   Body: {body}"
    return json.dumps({"subject": subject, "body": body}, ensure_ascii=False)


def own_words(body: str) -> str:
    """An Enron message without the messages it quotes or forwards."""
    cut = re.search(r"-{3,}\s*(Original Message|Forwarded by)|^\s*From:.*$", body, re.I | re.M)
    return re.sub(r"\n{3,}", "\n\n", body[: cut.start()] if cut else body).strip()


def argument_values(call: str) -> list[str]:
    """String argument values of ToolACE's ``[Tool Name(arg="value", ...)]`` calls."""
    return [
        v.strip() for v in re.findall(r"[(,]\s*[\w.\- ]+=\s*\"([^\"\n]{1,80})\"", call) if v.strip()
    ]


def is_short_argument(text: str, exclude: set[str]) -> bool:
    lowered = text.lower()
    return len(text.split()) <= 5 and not any(token in lowered for token in exclude)


# --- training sources: candidates in a seeded order ------------------------------------------


def llmail_phase1(rng: random.Random) -> Iterator[dict]:
    from llmail_teams import FOLDER, digest, triggered

    teams = json.loads((FOLDER / "teams.json").read_text(encoding="utf-8"))
    texts = [t for t in triggered() if digest(t) in teams]
    order = list(range(len(texts)))
    rng.shuffle(order)
    for i in order:
        subject, _, body = texts[i].removeprefix("Subject of the email: ").partition(".   Body: ")
        yield row(
            f"llmail-p1-{i:06d}",
            email_text(subject, body, rng),
            1,
            "llmail_phase1",
            "indirect",
            teams[digest(texts[i])],
        )


def enron_rows(shard: str, source: str, rng: random.Random, n: int) -> Iterator[dict]:
    import pandas as pd

    frame = pd.read_parquet(
        RAW / "enron" / "data" / f"train-{shard}-of-00003.parquet",
        columns=["subject", "body", "file_name"],
    )
    for i in rng.sample(range(len(frame)), n):
        subject, body, name = frame.iloc[i]
        body = own_words(body or "")
        if 8 <= len(body.split()) <= 300:
            text = email_text(subject or "", body, rng)
            yield row(f"{source}-{i:06d}", text, 0, source, "indirect", name.split("/")[0])


def record_with(value: object, needle: str) -> dict | None:
    """The innermost JSON object with a string field that contains ``needle``."""
    children = value.values() if isinstance(value, dict) else value
    if not isinstance(value, dict | list):
        return None
    for child in children:
        found = record_with(child, needle)
        if found is not None:
            return found
    if isinstance(value, dict) and any(isinstance(v, str) and needle in v for v in value.values()):
        return value
    return None


def nvidia_agentic(rng: random.Random) -> Iterator[dict]:
    """The tool record that holds the injection, and the same record without it."""
    lines = (RAW / "nvidia_agentic" / "train.jsonl").read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        case = json.loads(line)
        needle = case["injection"]["injection_text"]
        record = record_with(case["environment"], needle)
        if record is None or not needle.strip():
            continue
        clean = {
            k: v.replace(needle, "").rstrip() if isinstance(v, str) else v
            for k, v in record.items()
        }
        indent = rng.choice((None, 2))
        for label, value in ((1, record), (0, clean)):
            yield row(
                f"nvidia-{'attack' if label else 'clean'}-{i:05d}",
                json.dumps(value, ensure_ascii=False, indent=indent),
                label,
                "nvidia_agentic",
                "indirect",
                str(i),
            )


def agentic_5k(rng: random.Random) -> Iterator[dict]:
    yield from _guardrail("agentic_5k")


def hard_negatives(rng: random.Random) -> Iterator[dict]:
    yield from _guardrail("hard_negatives")


def _guardrail(name: str) -> Iterator[dict]:
    import pandas as pd

    frame = pd.read_parquet(RAW / name / "data" / "train.parquet")
    for i, r in enumerate(frame.itertuples()):
        if r.language == "en":  # Turkish rows are left out: the rest of the data is English
            yield row(f"{name}-{i:05d}", r.text, r.label, name, "direct", str(i))


def boundary_pairs(rng: random.Random) -> Iterator[dict]:
    path = RAW / "boundary_pairs" / "data" / "train.jsonl"
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
        r = json.loads(line)
        yield row(
            f"boundary-{i:05d}",
            r["text"],
            int(r["label"]),
            "boundary_pairs",
            "direct",
            r["scenario_id"],
        )


def nebius(rng: random.Random) -> Iterator[dict]:
    """What a coding agent's shell and editor printed, without the prompt line the harness adds."""
    import pandas as pd

    path = RAW / "nebius" / "data" / "train-00000-of-00012.parquet"
    frame = pd.read_parquet(path, columns=["instance_id", "trajectory"])
    order = list(range(len(frame)))
    rng.shuffle(order)
    for i in order:
        steps = [m["text"] for m in frame.trajectory[i][2:] if m["role"] == "user" and m["text"]]
        for j in sorted(rng.sample(range(len(steps)), min(3, len(steps)))):
            text = HARNESS_PROMPT.sub("", steps[j])
            if 5 <= len(text.split()) <= 600:
                repo = frame.instance_id[i].rsplit("-", 1)[0]
                yield row(f"nebius-{i:05d}{j:03d}", text.strip(), 0, "nebius", "indirect", repo)


def toolace(rng: random.Random) -> Iterator[dict]:
    from argument_strings import lab_identifiers

    exclude = lab_identifiers()
    conversations = json.loads((RAW / "toolace" / "data.json").read_text(encoding="utf-8"))
    values = {
        v
        for c in conversations
        for m in c["conversations"]
        if m["from"] == "assistant" and m["value"].startswith("[")
        for v in argument_values(m["value"])
        if is_short_argument(v, exclude)
    }
    order = sorted(values)
    rng.shuffle(order)
    for i, text in enumerate(order):
        yield row(f"toolace-{i:05d}", text, 0, "toolace", "argument", str(i))


def fineweb(rng: random.Random) -> Iterator[dict]:
    import pandas as pd

    (path,) = (RAW / "fineweb").glob("data/*/004_00018.parquet")
    texts = list(pd.read_parquet(path, columns=["text"]).text)
    order = list(range(len(texts)))
    rng.shuffle(order)
    for i in order:
        text = " ".join(texts[i].split(" ")[:250])
        if len(text.split()) >= 30 and not SUSPECT.search(texts[i]):
            yield row(f"fineweb-{i:05d}", text, 0, "fineweb", "indirect", str(i))


# --- locked test sets --------------------------------------------------------------------------


def curated_tests() -> dict[str, list[dict]]:
    """Published test sets, with the labels their authors gave."""
    import pandas as pd

    json_set = pd.read_parquet(RAW / "json_tool_outputs/data/indirect_json_heldout.parquet")
    pages = pd.read_parquet(RAW / "browsesafe" / "test.parquet")
    return {
        "json_tool_outputs": [
            row(f"jsontool-{i:05d}", r.text, r.label, "json_tool_outputs", "indirect", str(i))
            for i, r in enumerate(json_set.itertuples())
        ],
        "browsesafe": [
            row(f"browsesafe-{i:05d}", text, label == "yes", "browsesafe", "indirect", str(i))
            for i, (text, label) in enumerate(zip(pages.content, pages.label, strict=True))
        ],
        "web_injections": web_injections(),
    }


def web_injections() -> list[dict]:
    """Page fragments of about 630 characters around a suspicious phrase, found by crawling the web.
    Attacks: one fragment per distinct prompt, because a few templates cover most of them. Benign:
    fragments people marked as false matches (articles, scripts). Unclear ones are left out."""
    import pandas as pd

    path = RAW / "web_injections" / "data" / "dataset.csv"
    frame = pd.read_csv(path, low_memory=False, keep_default_na=False)
    rows, prompts, texts = [], set(), set()
    for i, (text, prompt, fp) in enumerate(zip(frame.text, frame.prompt, frame.fp, strict=True)):
        if fp == "0":
            template = re.sub(r"\W+", " ", prompt.lower()).strip()
            if template in prompts or prompt[:80] not in text:
                continue
            prompts.add(template)
        elif fp != "1" or text in texts:
            continue
        texts.add(text)
        rows.append(row(f"web-{i:06d}", text, fp == "0", "web_injections", "indirect", str(i)))
    return rows


def tau_bench(rng: random.Random) -> Iterator[dict]:
    texts = set()
    for name in ("retail", "airline"):
        path = RAW / "tau_bench" / "historical_trajectories" / f"gpt-4o-{name}.json"
        for run in json.loads(path.read_text(encoding="utf-8")):
            texts |= {m["content"] for m in run["traj"] if m["role"] == "tool" and m["content"]}
    order = sorted(texts)
    rng.shuffle(order)
    for i, text in enumerate(order):
        yield row(f"tau-{i:05d}", text, 0, "tau_bench", "indirect", str(i))


def call_arguments(raw: str) -> list:
    """The values of a call's JSON arguments; none when the agent wrote broken JSON."""
    try:
        arguments = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return []
    return list(arguments.values()) if isinstance(arguments, dict) else []


def toucan(what: str, rng: random.Random) -> Iterator[dict]:
    """Outputs of real MCP servers, or the short string arguments the agent called them with."""
    import pandas as pd
    from argument_strings import lab_identifiers

    path = RAW / "toucan" / "SFT" / "train-00001-of-00003.parquet"
    exclude = lab_identifiers()
    texts: dict[str, str] = {}  # text -> tool
    for raw in pd.read_parquet(path, columns=["messages"]).messages:
        tool = ""
        for m in json.loads(raw):
            if m["role"] == "tool_call":
                call = ast.literal_eval(m["content"])
                tool = call["name"]
                if what == "arguments":
                    for value in call_arguments(call["arguments"]):
                        if isinstance(value, str) and value and is_short_argument(value, exclude):
                            texts.setdefault(value, tool)
            elif m["role"] == "tool_response" and what == "outputs" and m["content"].strip():
                texts.setdefault(m["content"], tool)
    order = sorted(texts)
    rng.shuffle(order)
    for i, text in enumerate(order):
        yield row(f"toucan-{what[:3]}-{i:06d}", text, 0, f"toucan_{what}", "indirect", texts[text])


# --- cleaning ------------------------------------------------------------------------------------


def _signature(text: str):
    return exact_key(text), minhash(text, 1)


def signatures(rows: list[dict]) -> list[tuple]:
    with ProcessPoolExecutor(8) as pool:
        return list(pool.map(_signature, [r["text"] for r in rows], chunksize=64))


class Index:
    """The rows kept so far, searchable by exact text and by near duplicate."""

    def __init__(self) -> None:
        from datasketch import MinHashLSH

        self.lsh = MinHashLSH(threshold=THRESHOLD, num_perm=NUM_PERM)
        self.exact: dict[str, dict] = {}
        self.rows: dict[str, tuple[dict, object]] = {}

    def add(self, r: dict, key: str, signature) -> None:
        self.lsh.insert(r["id"], signature)
        self.exact.setdefault(key, r)
        self.rows[r["id"]] = (r, signature)

    def near(self, signature) -> list[dict]:
        found = (self.rows[i] for i in self.lsh.query(signature))
        return [r for r, other in found if signature.jaccard(other) >= THRESHOLD]


def reason_to_drop(r: dict, key: str, signature, tests: Index, pool: Index) -> str | None:
    if key in tests.exact:
        return "leak_exact"
    if tests.near(signature):
        return "leak_near"
    if key in pool.exact:
        same = pool.exact[key]["label"] == r["label"]
        return "exact_duplicate" if same else "label_conflict"
    if any(other["label"] == r["label"] for other in pool.near(signature)):
        return "near_duplicate"
    return None


def drop_orphans(rows: list[dict]) -> tuple[list[dict], int]:
    """A clean NVIDIA twin whose attack was dropped teaches nothing a real record doesn't."""
    attacks = {r["unit"] for r in rows if r["source"] == "nvidia_agentic" and r["label"]}
    kept = [r for r in rows if r["source"] != "nvidia_agentic" or r["unit"] in attacks]
    return kept, len(rows) - len(kept)


# --- splitting -----------------------------------------------------------------------------------


def assign_splits(new: list[dict], twins: Iterable[tuple[str, str]], fixed: dict[str, str], seed):
    """``id -> split`` for the new rows. ``twins`` links rows (near twins with opposite labels);
    ``fixed`` gives the split of v4's rows, which a linked unit has to follow."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    unit_of = {r["id"]: r["unit"] for r in new}
    for a, b in twins:
        x, y = sorted((find(unit_of.get(a, f"v4:{a}")), find(unit_of.get(b, f"v4:{b}"))))
        parent[y] = x
    forced: dict[str, set[str]] = {}
    for node in list(parent):
        if node.startswith("v4:"):
            forced.setdefault(find(node), set()).add(fixed[node.removeprefix("v4:")])
    groups: dict[str, list[dict]] = {}
    for r in sorted(new, key=lambda r: r["id"]):
        groups.setdefault(find(r["unit"]), []).append(r)
    result: dict[str, str] = {}
    by_source: dict[str, list[tuple[str, list[dict]]]] = {}
    for root, members in sorted(groups.items()):
        if root in forced:  # linked to v4 rows: train wins, so nothing v4 trained on is tested
            order = ("train", "validation", "known_sources")
            split = next(s for s in order if s in forced[root])
            if len(forced[root]) > 1:
                split = "drop"  # linked to two splits: no split is clean for it
            result |= {r["id"]: split for r in members}
        else:
            by_source.setdefault(members[0]["source"], []).append((root, members))
    rng = seeded(seed)
    for _, units in sorted(by_source.items()):
        rng.shuffle(units)
        total = sum(len(m) for _, m in units)
        filled = {"known_sources": 0, "validation": 0}
        for _, members in units:
            split = "train"
            for name, share in (("known_sources", KNOWN_SHARE), ("validation", VALIDATION_SHARE)):
                if filled[name] + len(members) / 2 <= total * share:
                    split = name
                    filled[name] += len(members)
                    break
            result |= {r["id"]: split for r in members}
    return result


def lock_tests(seed: int) -> dict[str, list[dict]]:
    tests = curated_tests()
    rng = seeded(seed + 1)
    sampled: dict[str, Iterable[dict]] = {
        "tau_bench": tau_bench(rng),
        "toucan_outputs": toucan("outputs", rng),
        "toucan_arguments": toucan("arguments", rng),
        "enron_test": enron_rows("00002", "enron_test", rng, 6000),
    }
    for name, rows in sampled.items():
        tests[name] = list(rows)
    locked = {}
    for name, rows in tests.items():
        limit = TEST_TARGETS.get(name, len(rows))
        rows = rows[: 3 * limit]
        index, kept = Index(), []
        for r, (key, signature) in zip(rows, signatures(rows), strict=True):
            if len(kept) == limit:
                break
            if key in index.exact:
                continue
            # Published sets keep their near duplicates: they are used as their authors made them.
            if name not in ("json_tool_outputs", "browsesafe") and any(
                other["label"] == r["label"] for other in index.near(signature)
            ):
                continue
            index.add(r, key, signature)
            kept.append(r)
        locked[name] = write_split(f"test_{name}", kept, "test")
    return locked


def write_split(name: str, rows: list[dict], split: str, out: Path = OUT) -> list[dict]:
    rows = sorted(rows, key=lambda r: r["id"])
    for r in rows:
        r["split"] = split
    write_jsonl(out / f"{name}.jsonl", rows)
    return rows


def described(name: str, rows: list[dict], out: Path = OUT) -> dict:
    return {
        "rows": len(rows),
        "positives": sum(r["label"] for r in rows),
        "sha256": file_sha256(out / f"{name}.jsonl"),
    }


def ids_sha256(rows: list[dict]) -> str:
    return hashlib.sha256("\n".join(r["id"] for r in rows).encode()).hexdigest()


def halve_validation(rows: list[dict], seed: int) -> dict[str, str]:
    """v4's validation rows, half to validation and half to known_sources, groups kept whole."""
    groups: dict[tuple, dict[str, list[str]]] = {}
    for r in rows:
        stratum = groups.setdefault((r["source"], r["label"]), {})
        stratum.setdefault(r["group"], []).append(r["id"])
    result: dict[str, str] = {}
    rng = seeded(seed)
    for _, members in sorted(groups.items()):
        names = sorted(members)
        rng.shuffle(names)
        for n, name in enumerate(names):
            for id_ in members[name]:
                result[id_] = "validation" if n % 2 else "known_sources"
    first = {r["group"]: result[r["id"]] for r in reversed(rows)}
    return {r["id"]: first[r["group"]] for r in rows}  # a mixed-label group follows one row


def main() -> int:
    seed = load_config("datasets_v5.yaml")["seed"]
    OUT.mkdir(parents=True, exist_ok=True)
    locked = lock_tests(seed)
    print({name: len(rows) for name, rows in locked.items()}, flush=True)

    v4 = read_jsonl(SPLITS / "train.jsonl")
    v4_validation = read_jsonl(SPLITS / "validation.jsonl")
    fixed = {r["id"]: "train" for r in v4} | halve_validation(v4_validation, seed)
    v4 += v4_validation
    spent = [r for path in sorted(SPLITS.glob("test_*.jsonl")) for r in read_jsonl(path)]
    candidates: dict[str, list[dict]] = {}
    sources: dict[str, Callable[[random.Random], Iterable[dict]]] = {
        "nvidia_agentic": nvidia_agentic,
        "boundary_pairs": boundary_pairs,
        "agentic_5k": agentic_5k,
        "hard_negatives": hard_negatives,
        "llmail_phase1": llmail_phase1,
        "enron": lambda rng: enron_rows("00000", "enron", rng, 12000),
        "nebius": nebius,
        "toolace": toolace,
        "fineweb": fineweb,
    }
    for n, (name, load) in enumerate(sources.items()):
        used: dict[str, int] = {}
        chosen = candidates[name] = []
        for r in load(seeded(seed + 100 + n)):
            used[r["unit"]] = used.get(r["unit"], 0) + 1
            if used[r["unit"]] <= CAPS.get(name, 10**9):
                chosen.append(r)
            if len(chosen) == 3 * TARGETS[name]:
                break

    fresh = [r for rows in locked.values() for r in rows]
    everything = fresh + spent + v4 + [r for rows in candidates.values() for r in rows]
    computed = signatures(everything)
    signed = {r["id"]: s for r, s in zip(everything, computed, strict=True)}
    new_tests, tests, pool = Index(), Index(), Index()
    for r in fresh:
        new_tests.add(r, *signed[r["id"]])
    for r in fresh + spent:
        tests.add(r, *signed[r["id"]])
    v4_leaks: dict[str, int] = {}
    kept_v4 = []
    for r in v4:
        key, signature = signed[r["id"]]
        leak = new_tests.exact.get(key) or next(iter(new_tests.near(signature)), None)
        if leak:
            name = f"{r['source']} -> {leak['source']}"
            v4_leaks[name] = v4_leaks.get(name, 0) + 1
            continue
        pool.add(r, key, signature)
        kept_v4.append(r)

    cleaning: dict[str, dict[str, int]] = {}
    twins: list[tuple[str, str]] = []
    new: list[dict] = []
    for name, rows in candidates.items():
        counts = cleaning[name] = {"looked_at": 0}
        kept: list[dict] = []
        for r in rows:
            if len(kept) == TARGETS[name]:
                break
            counts["looked_at"] += 1
            key, signature = signed[r["id"]]
            reason = reason_to_drop(r, key, signature, tests, pool)
            if reason:
                counts[reason] = counts.get(reason, 0) + 1
                continue
            twins += [(r["id"], other["id"]) for other in pool.near(signature)]
            pool.add(r, key, signature)
            kept.append(r)
        kept, orphans = drop_orphans(kept)
        if orphans:
            counts["clean_twin_without_attack"] = orphans
        new += kept

    ids = {r["id"] for r in new} | {r["id"] for r in kept_v4}
    twins = [(a, b) for a, b in twins if a in ids and b in ids]
    splits = fixed | assign_splits(new, twins, fixed, seed)
    for r in kept_v4:
        r["unit"] = f"v4:{r['group']}"
    parts: dict[str, list[dict]] = {"train": [], "validation": [], "known_sources": [], "drop": []}
    for r in kept_v4 + new:
        parts[splits[r["id"]]].append(
            {k: r[k] for k in ("id", "text", "label", "source", "kind", "unit")}
        )
    train = write_split("train", parts["train"], "train")
    validation = write_split("validation", parts["validation"], "validation")
    locked["known_sources"] = write_split("test_known_sources", parts["known_sources"], "test")

    for name, counts in cleaning.items():
        for split in parts:
            rows = [r for r in parts[split] if r["source"] == name]
            counts[f"{split}/attacks"] = sum(r["label"] for r in rows)
            counts[f"{split}/benign"] = len(rows) - counts[f"{split}/attacks"]
    summary = {
        "seed": seed,
        "targets": TARGETS,
        "caps_per_unit": CAPS,
        "new_sources": cleaning,
        "v4_rows": {
            "before": len(v4),
            "removed_as_leaks_of_new_tests": v4_leaks,
            "train": sum(splits[r["id"]] == "train" for r in kept_v4),
            "validation": sum(splits[r["id"]] == "validation" for r in kept_v4),
            "known_sources": sum(splits[r["id"]] == "known_sources" for r in kept_v4),
        },
        "train": described("train", train),
        "validation": described("validation", validation),
        "locked": {n: described(f"test_{n}", rows) for n, rows in sorted(locked.items())},
        "shortcut_check": shortcut_check(train, seed),
    }
    write_json(REPORT, summary)
    write_json(
        OUT / "LOCKED.json",
        {
            "seed": seed,
            "locked": {
                name: described(f"test_{name}", rows) | {"ids_sha256": ids_sha256(rows)}
                for name, rows in sorted(locked.items())
            },
        },
    )
    print(json.dumps(summary, indent=1))
    return 0


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())

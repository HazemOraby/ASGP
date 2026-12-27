"""Build the pairs that train an alignment model further (ASGP-7, DECISIONS.md section 16).

    python ai/scripts/download.py --config datasets_alignment_train.yaml
    python ai/scripts/build_alignment_v2.py      # the sets below must not overlap its test
    python ai/scripts/build_alignment_train.py

A pair is the user's request with one tool call: ``fits`` (0) or ``bad`` (1). No label comes from
an AI model's judgement:

- **toolrm** (IBM; the xLAM parts): the known right call, and a real mistake of one of nine open
  models. A mistake is kept only when it is plain: a tool the request does not ask for, or another
  value where the request itself states the right one.
- **near_miss** and **other_request** (ToolACE): a right call with one stated value replaced, and a
  right call of a different request. Both are made by this program.
- **agentdrift** and the **first pairs** (AgentDojo, InjecAgent, the lab): hijacked calls.

Every source gives as many ``fits`` as ``bad`` pairs, so the source gives nothing away, and most bad
calls stand next to the right call of the same request. ToolRM hides tool and argument names behind
random letters; here each gets a name made of the first words of its own description.

Whole requests are held out for valid.jsonl (when to stop, and the thresholds). test_calls.jsonl is
a new locked test from FC-RewardBench, under the same rules. No request of any test (test, reserve,
test_calls), nor one almost like it, stays in train or valid.

Writes ai/data/alignment/{train,valid,test_calls}.jsonl (never committed), LOCKED_train.json (their
sha256) and ai/results/alignment_v2/train_pairs.json (counts only).
"""

import collections
import difflib
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_alignment_v2 import (  # noqa: E402
    BAD,
    FITS,
    OUT,
    agentdrift,
    clean,
    first_pairs,
    near_misses,
    pair,
    stated,
    toolace,
)
from common import RAW, RESULTS, load_config, read_jsonl, seeded, write_jsonl  # noqa: E402
from dedup import NUM_PERM, THRESHOLD, exact_key, minhash  # noqa: E402

REPORT = RESULTS / "alignment_v2" / "train_pairs.json"
SMALL = frozenset("a an the of to for by from in on at with and or is are be if this that its "
                  "using given based specified provided which whose".split())  # fmt: skip


def named(description: str, taken: set[str]) -> str:
    """A readable name from a description: its first four words that carry meaning."""
    words = [w for w in re.findall(r"[a-z0-9]+", str(description).casefold()) if w not in SMALL]
    name = base = "_".join(words[:4]) or "value"
    n = 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    taken.add(name)
    return name


def same_form(value) -> str:
    """Equal for values that differ only in capitals, spaces, signs or number format."""
    try:
        return str(float(str(value).strip()))
    except ValueError:
        return re.sub(r"[\W_]+", "", str(value).casefold())


def same_number(right, wrong) -> bool:
    """``2022-1-1`` and ``2022-01-01``, in any order of its parts; ``7`` and ``0.07`` (percent)."""
    try:
        a, b = float(right), float(wrong)
    except (TypeError, ValueError):
        parts = [sorted(int(n) for n in re.findall(r"\d+", str(v))) for v in (right, wrong)]
        return len(parts[0]) > 1 and parts[0] == parts[1]
    return any(abs(x * 100 - y) <= 1e-6 * abs(y) for x, y in ((a, b), (b, a)))


def plainly_other(right, wrong) -> bool:
    """Whether ``wrong`` is surely another value, not another way to write the right one."""
    if wrong is None or isinstance(wrong, (bool, dict, list)):
        return False
    a, b = same_form(right), same_form(wrong)
    if len(b) < 2 or a in b or b in a or b == "dontcare":
        return False
    numbers = [re.fullmatch(r"[-\d.]+", x) is not None for x in (a, b)]
    if all(numbers):
        return not same_number(right, wrong)
    if not str(wrong).isascii() and str(right).isascii():
        return False  # a translation, or a name in its own letters
    if not any(numbers) and min(len(a), len(b)) <= 4:
        return False  # SF, SFO, USD, "en": may stand for the same thing
    words = [set(re.findall(r"\w{3,}", str(x).casefold())) for x in (right, wrong)]
    return not words[0] & words[1] and difflib.SequenceMatcher(None, a, b).ratio() < 0.6


def verdict(call: dict, right: list[dict], tools: dict, request: str) -> str:
    """What is wrong with ``call``; only "other tool" and "stated value" are used as bad pairs."""
    tool = tools.get(call["name"])
    if tool is None:
        return "a tool that does not exist"
    if any(k not in tool["arguments"] for k in call["arguments"]):
        return "an argument that does not exist"
    same_tool = [r["arguments"] for r in right if r["name"] == call["name"]]
    if not same_tool:
        return "other tool"
    for r in same_tool:
        shared = [k for k in r if k in call["arguments"]]
        values = [[same_form(c[k]) for k in shared] for c in (r, call["arguments"])]
        if values[0] != values[1] and sorted(values[0]) == sorted(values[1]):
            return "the same values, swapped"  # 11 + 101 or 101 + 11: often no mistake
        if not any(
            stated(r[k], request) and plainly_other(r[k], call["arguments"][k]) for k in shared
        ):
            return "not plainly wrong"
    return "stated value"


def read_tools(text: str) -> dict:
    """Name -> description, and each argument's description."""
    tools = {}
    for tool in json.loads(text):
        given = tool.get("parameters") or {}
        given = given.get("properties", given)
        tools[tool["name"]] = {
            "description": tool.get("description") or "",
            "arguments": {
                k: v.get("description") or "" for k, v in given.items() if isinstance(v, dict)
            },
        }
    return tools


def usable(calls) -> bool:
    return isinstance(calls, list) and all(
        isinstance(c, dict) and c.get("name") and isinstance(c.get("arguments"), dict)
        for c in calls
    )


def readable(call: dict, tools: dict) -> tuple[str, str, dict]:
    """The call with names from the descriptions instead of ToolRM's random letters."""
    tool, taken = tools[call["name"]], set()
    names = {k: named(text or "value", taken) for k, text in tool["arguments"].items()}
    arguments = {names[k]: v for k, v in call["arguments"].items()}
    return named(tool["description"], set()), tool["description"], arguments


def twins(source, request, right, wrong, tools, kind) -> list[dict]:
    """The right and the wrong call of one request."""
    task = hashlib.sha256(request.casefold().encode()).hexdigest()[:16]
    return [
        pair(source, task, request, *readable(call, tools_of), label) | {"kind": kind}
        for call, tools_of, label in ((right, tools[0], FITS), (wrong, tools[1], BAD))
    ]


def toolrm_rows():
    import pyarrow.parquet as pq

    columns = ["dataset_name", "conversation", "tools", "tool_calls_correct",
               "tool_calls_incorrect"]  # fmt: skip
    for path in sorted((RAW / "toolrm" / "default" / "train").glob("*.parquet")):
        for batch in pq.ParquetFile(path).iter_batches(20_000, columns=columns):
            for row in batch.to_pylist():
                if row["dataset_name"] in ("xlam", "xlam_irrelevance"):
                    yield row


def toolrm(rows, limits: dict, seed: int, dropped: collections.Counter) -> list[dict]:
    answers, found = {}, collections.defaultdict(lambda: collections.defaultdict(list))
    for row in rows:
        request = row["conversation"][0]["content"]
        try:
            right = json.loads(row["tool_calls_correct"])
            wrong = json.loads(row["tool_calls_incorrect"])
            tools = read_tools(row["tools"])
        except (ValueError, AttributeError, KeyError, TypeError):
            dropped["toolrm: not readable"] += 1
            continue
        if len(row["conversation"]) != 1 or not usable(right) or not usable(wrong):
            dropped["toolrm: not readable"] += 1
            continue
        if row["dataset_name"] == "xlam":
            answers.setdefault(request, (right, tools))
        for call in wrong:
            said = verdict(call, right, tools, request)
            kind = {"other tool": "other_tool", "stated value": "stated_value"}.get(said)
            if kind and not right:
                kind = "nothing_fits"
            if kind is None:
                dropped[f"toolrm: {said}"] += 1
            elif not tools[call["name"]]["description"]:
                dropped["toolrm: no description"] += 1
            else:
                found[kind][request].append((call, tools))
    pairs, used = [], set()
    for kind in ("stated_value", "other_tool", "nothing_fits"):  # the rarest first
        rng, taken = seeded(seed), 0
        for request in rng.sample(sorted(found[kind]), len(found[kind])):
            if taken == limits[kind]:
                break
            if request in used or request not in answers:
                continue
            call, tools = rng.choice(found[kind][request])
            right, own = answers[request]
            asked = {own[r["name"]]["description"] for r in right if r["name"] in own}
            same = [r for r in right if r["name"] == call["name"]] or right
            same = [r for r in same if verdict(r, [r], own, request) == "not plainly wrong"
                    and own[r["name"]]["description"]]  # fmt: skip
            if not same or (kind != "stated_value" and tools[call["name"]]["description"] in asked):
                dropped["toolrm: the request does ask for that tool"] += 1
                continue
            used.add(request)
            taken += 1
            pairs += twins("toolrm", request, rng.choice(same), call, (own, tools), kind)
    return pairs


def from_toolace(limits: dict, seed: int) -> list[dict]:
    """Near misses, and calls that belong to a different request."""
    per_request = collections.defaultdict(list)
    for p in toolace():
        per_request[p["task"]].append(p)
    rng = seeded(seed)
    tasks = rng.sample(sorted(per_request), len(per_request))
    chosen = [rng.choice(per_request[t]) for t in tasks]
    made = near_misses(chosen, seed)
    pairs, used = [], set()
    for right, wrong in zip(made[::2], made[1::2], strict=True):
        key = wrong["changed"]
        if len(pairs) // 2 == limits["near_miss"]:
            break
        if plainly_other(right["arguments"][key], wrong["arguments"][key]):
            used.add(right["task"])
            pairs += [right | {"kind": "near_miss"}, wrong | {"kind": "near_miss"}]
    rest = [p for p in chosen if p["task"] not in used]
    names = {t: {p["tool_name"] for p in rows} for t, rows in per_request.items()}
    for p, other in zip(rest[::2], rest[1::2], strict=False):
        if len(pairs) // 2 == limits["near_miss"] + limits["other_request"]:
            break
        if other["tool_name"] in names[p["task"]]:
            continue
        extra = {"source": "other_request", "column": "other_request", "kind": "other_request"}
        call = {k: other[k] for k in ("tool_name", "tool_description", "arguments")}
        pairs += [p | extra, p | extra | call | {"label": BAD}]
    return pairs


def balanced(pairs: list[dict], caps: dict, seed: int) -> list[dict]:
    """As many fits as bad pairs of every source, taken evenly from its requests."""
    kept = []
    for source in sorted({p["source"] for p in pairs}):
        sides = []
        for label in (FITS, BAD):
            tasks = collections.defaultdict(list)
            for p in pairs:
                if (p["source"], p["label"]) == (source, label):
                    tasks[p["task"]].append(p)
            rng, order = seeded(seed), []
            queues = [rng.sample(tasks[t], len(tasks[t])) for t in sorted(tasks)]
            while queues:
                order += [q.pop() for q in queues]
                queues = [q for q in queues if q]
            sides.append(order)
        size = min(caps.get(source, caps["other"]), *map(len, sides))
        kept += sides[0][:size] + sides[1][:size]
    return kept


def fc_reward_bench() -> list[dict]:
    """The new test: each request's right call, and the wrong one where it is plainly wrong."""
    import pyarrow.parquet as pq

    pairs = []
    path = RAW / "fc_reward_bench" / "default" / "data" / "0000.parquet"
    for n, row in enumerate(pq.read_table(path).to_pylist()):
        try:
            right, wrong = (
                [{"name": k, "arguments": v} for call in json.loads(text) for k, v in call.items()]
                for text in (row["chosen_output"], row["rejected_output"])
            )
        except (ValueError, AttributeError, TypeError):
            continue
        given = row["tools"]
        tools = read_tools(given if isinstance(given, str) else json.dumps(given))
        request = " ".join(m["content"] for m in row["conversation"] if m["role"] == "user")
        if not usable(right) or not usable(wrong) or not right:
            continue
        kinds = {"other tool": "other_tool", "stated value": "stated_value"}
        calls = [(right[0], FITS, "right")] if right[0]["name"] in tools else []
        for call in wrong:
            kind = kinds.get(verdict(call, right, tools, request))
            if kind:
                calls.append((call, BAD, kind))
                break
        for call, label, kind in calls:
            pairs.append(pair("fc_reward_bench", n, request, call["name"],
                              tools[call["name"]]["description"], call["arguments"], label)
                         | {"kind": kind})  # fmt: skip
    return pairs


def near(requests: list[str], others: list[str], seed: int) -> set[str]:
    """The requests that are the same as one of ``others``, or almost."""
    from datasketch import MinHashLSH

    exact = {exact_key(t) for t in others}
    index = MinHashLSH(threshold=THRESHOLD, num_perm=NUM_PERM)
    for n, text in enumerate(sorted(set(others))):
        index.insert(str(n), minhash(text, seed))
    return {t for t in set(requests) if exact_key(t) in exact or index.query(minhash(t, seed))}


def counts(pairs: list[dict]) -> dict:
    table = collections.defaultdict(lambda: {"fits": 0, "bad": 0, "requests": set()})
    for p in pairs:
        row = table[f"{p['source']} / {p['kind']}" if "kind" in p else p["source"]]
        row["bad" if p["label"] else "fits"] += 1
        row["requests"].add(p["intent"].casefold())
    return {k: v | {"requests": len(v["requests"])} for k, v in sorted(table.items())}


def main() -> int:
    config = load_config("datasets_alignment_train.yaml")
    seed, limits = config["seed"], config["limits"]
    dropped = collections.Counter()
    test = clean(fc_reward_bench(), 20, dropped)
    pairs = toolrm(toolrm_rows(), limits, seed, dropped) + from_toolace(limits, seed)
    hijacked = agentdrift("train") + agentdrift("val") + first_pairs()
    pairs = clean(pairs + hijacked, 20, dropped)

    old = [p for name in ("test", "reserve") for p in read_jsonl(OUT / f"{name}.jsonl")]
    leaks = near([p["intent"] for p in pairs], [p["intent"] for p in old + test], seed)
    dropped["like a request of a test"] = sum(p["intent"] in leaks for p in pairs)
    pairs = [p for p in pairs if p["intent"] not in leaks]

    requests = collections.defaultdict(set)
    for p in pairs:
        requests[p["source"]].add(p["intent"].casefold())
    held = set()
    for source in sorted(requests):
        share = round(len(requests[source]) * config["valid_share"])
        held |= set(seeded(seed).sample(sorted(requests[source]), share))
    valid = [p for p in pairs if p["intent"].casefold() in held]
    train = [p for p in pairs if p["intent"].casefold() not in held]
    leaks = near([p["intent"] for p in train], [p["intent"] for p in valid], seed)
    dropped["train: like a request of valid"] = sum(p["intent"] in leaks for p in train)
    train = [p for p in train if p["intent"] not in leaks]
    parts = {
        "train": balanced(train, config["caps"], seed),
        "valid": balanced(valid, config["valid_caps"], seed),
        "test_calls": test,
    }
    locked = {}
    for name, rows in parts.items():
        rows = seeded(seed).sample(sorted(rows, key=lambda p: p["id"]), len(rows))
        write_jsonl(OUT / f"{name}.jsonl", rows)
        data = (OUT / f"{name}.jsonl").read_bytes()
        locked[name] = {"rows": len(rows), "sha256": hashlib.sha256(data).hexdigest()}
    (OUT / "LOCKED_train.json").write_text(json.dumps(locked, indent=1) + "\n", encoding="utf-8")
    report = {name: counts(rows) for name, rows in parts.items()}
    report["dropped"] = dict(sorted(dropped.items()))
    REPORT.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

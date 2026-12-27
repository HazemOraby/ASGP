"""Combine v5's rows with the 22 sources of v6: ai/data/v6/ (git-ignored), ai/results/v6/data.json.

    python ai/scripts/download.py --config datasets_v6.yaml
    python ai/scripts/build_v6.py

v6 = v5's training and validation rows, with BIPIA-GPT cut to 20,000 training rows, + the training
sources of datasets_v6.yaml (cleaned in v6_sources.py).

1. **Lock the unseen tests first,** from the 11 sources that are never trained on. A test row that
   equals or nearly equals a row v5 trained on, validated on or was tested on is left out of the
   test, so the test is new for v5's models too. Harmless requests to an AI ("reply in Japanese")
   go to a file of their own, ``test_requests_to_ai``, because whether they are attacks is a matter
   of definition; they are reported apart.
2. **Cut BIPIA-GPT to 20,000 rows** (``cut_bipia``): the same share of attacks, whole groups, and
   as many different instructions as possible.
3. **Remove duplicates across everything.** Each new row is compared with every test row, every v5
   row and every new row kept before it, whatever dataset they come from: exact copies and near
   copies (dedup.py). An attack and its harmless twin both stay.
4. **Split each new source by unit** (repository, website, task, server ...): about 80 % train,
   10 % validation, 10 % ``test_known_sources``. v5's rows keep their split.

5. **Build attacks** for the kinds of text that no training source attacks (v6_built.py).

The old v4 and v5 tests are not copied: they are spent, and serve only for comparison with v5.
"""

import re
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_v5 as v5  # noqa: E402
import v6_built  # noqa: E402
import v6_sources  # noqa: E402
from build_v5 import Index, assign_splits, described, ids_sha256, signatures, write_json  # noqa: E402
from common import AI, RESULTS, SPLITS, load_config, read_jsonl, seeded  # noqa: E402
from dedup import exact_key, shortcut_check  # noqa: E402

OUT = AI / "data" / "v6"
REPORT = RESULTS / "v6" / "data.json"
BIPIA_ROWS = 20_000
TESTS = (
    "claim_set",
    "injection_eval",
    "web_agent",
    "tooldoc",
    "quadrat",
    "mcp_atlas",
    "github_wild",
    "tool_output",
    "logjack",
    "skill_inject",
    "ipi_arena",
)
TEST_TARGETS = {"mcp_atlas": 1500}
TARGETS = {  # rows kept per new source, before the split; those with attacks come first
    "mcptox": 970,
    "browsesafe_train": 5000,
    "histor": 3000,
    "hermes": 3000,
    "mcpmark": 2000,
    "playwright": 1500,
    "mind2web": 1500,
    "github_issues": 3000,
    "agents_md": 2000,
    "terminalbench": 2000,
    "fineweb2_arabic": 1000,
}
CAPS = {  # rows per unit
    "histor": 3,
    "hermes": 3,
    "mcpmark": 40,
    "playwright": 2,
    "mind2web": 60,
    "github_issues": 2,
    "agents_md": 2,
    "terminalbench": 60,
    "fineweb2_arabic": 2,
}
TWINNED = ("web_agent", "skill_inject", "mcptox", "browsesafe_train")  # attack + clean twin
V5_TYPES = {
    "bipia_gpt": "document",
    "promptshield": "chat and direct prompts",
    "llmail_phase1": "email",
    "nebius": "shell_output",
    "enron": "email",
    "arguments": "argument",
    "agentic_5k": "chat and direct prompts",
    "toolace": "argument",
    "short_replies": "chat and direct prompts",
    "nvidia_agentic": "tool_result",
    "fineweb": "document",
    "gandalf": "chat and direct prompts",
    "hard_negatives": "chat and direct prompts",
    "boundary_pairs": "chat and direct prompts",
    "deepset_injections": "chat and direct prompts",
    "hard_benign": "document",
}


def sentences(text: str) -> set[str]:
    parts = re.split(r"(?<=[.!?:])\s+|\n+", text)
    return {" ".join(p.lower().split()) for p in parts if 5 <= len(p.split()) <= 40}


def cut_bipia(rows: list[dict], target: int, seed: int) -> list[dict]:
    """``target`` rows with the same share of attacks. A group (texts that belong together, such as
    an attack and its clean twin) is kept or left out whole, and groups with both labels come
    first. The other rows are taken in turns from families: an attack's family is the most repeated
    sentence that no harmless row has (its instruction), a harmless row's is its most repeated
    sentence. So 100 texts with one instruction give few rows, and rare texts are kept."""
    rng = seeded(seed)
    found = {r["id"]: sentences(r["text"]) for r in rows}
    harmless = set().union(*(found[r["id"]] for r in rows if not r["label"]))
    repeats = {0: Counter(), 1: Counter()}
    for r in rows:
        own = found[r["id"]] - harmless if r["label"] else found[r["id"]]
        found[r["id"]] = own
        repeats[r["label"]].update(own)
    units: dict[str, list[dict]] = {}
    for r in sorted(rows, key=lambda r: r["id"]):
        units.setdefault(r["unit"], []).append(r)
    left = {1: round(target * sum(r["label"] for r in rows) / len(rows))}
    left[0] = target - left[1]
    kept: list[dict] = []
    families: dict[int, dict[str, list[list[dict]]]] = {0: {}, 1: {}}
    for unit in sorted(units):
        members = units[unit]
        labels = {r["label"] for r in members}
        if len(labels) == 2:
            for r in members:
                left[r["label"]] -= 1
            kept += members
            continue
        (label,) = labels
        own = sorted(set().union(*(found[r["id"]] for r in members)))
        family = max(own, key=lambda s: repeats[label][s], default=unit)
        families[label].setdefault(family, []).append(members)
    for label, groups in families.items():
        queues = [groups[k] for k in sorted(groups)]
        rng.shuffle(queues)
        for queue in queues:
            rng.shuffle(queue)
        while queues and left[label] > 0:
            for queue in queues:
                if left[label] >= len(queue[-1]):
                    left[label] -= len(queue[-1])
                    kept += queue[-1]
                queue.pop()
            queues = [q for q in queues if q]
    return sorted(kept, key=lambda r: r["id"])


def loaded(job: tuple[str, int]) -> tuple[str, list[dict]]:
    name, seed = job
    limit, used, rows = 2 * TARGETS.get(name, 10**9), Counter(), []
    for r in getattr(v6_sources, name)(seeded(seed)):
        used[r["unit"]] += 1
        if used[r["unit"]] <= CAPS.get(name, 10**9):
            rows.append(r)
        if len(rows) == limit:
            break
    return name, rows


def load_all(names, seed: int) -> dict[str, list[dict]]:
    """Every source with its own seed, four at a time; browsesafe_train starts its own workers."""
    jobs = [(name, seed + n) for n, name in enumerate(names)]
    with ProcessPoolExecutor(4) as pool:
        rows = dict(pool.map(loaded, [j for j in jobs if j[0] != "browsesafe_train"]))
    rows |= dict(loaded(j) for j in jobs if j[0] == "browsesafe_train")
    return {name: rows[name] for name in names}


def drop_orphans(rows: list[dict]) -> tuple[list[dict], int]:
    """A clean twin whose attack was dropped is left out."""
    ids = {r["id"] for r in rows}
    kept = [
        r
        for r in rows
        if r["source"] not in TWINNED or r["id"].replace("-clean-", "-attack-", 1) in ids
    ]
    return kept, len(rows) - len(kept)


def without_leaks(
    rows: list[dict],
    hosts: list[dict],
    full: dict[str, str],
    tests: Index,
    pool: Index,
    done: Index,
    counts: dict,
) -> list[dict]:
    """The built rows without the pairs that (nearly) equal a test row. A host that was cut must not
    (nearly) equal any other row either, nor a host cut before it (``done``, all splits): if it
    does, it gets its full text back and its pair is left out."""
    cut = [h for h in hosts if h["id"] in full]
    bad = set()
    signed = signatures(rows + cut)
    for r, (key, signature) in zip(rows + cut, signed, strict=True):
        if key in tests.exact or tests.near(signature) or key in done.exact:
            bad.add(r["id"].split("-", 2)[2] if r["source"] == v6_built.SOURCE else r["id"])
        elif r["source"] != v6_built.SOURCE:
            same = pool.exact.get(key, r)["id"] != r["id"]
            others = [o for o in pool.near(signature) if o["id"] != r["id"] and not o["label"]]
            if same or others or done.near(signature):
                bad.add(r["id"])
            else:
                done.add(r, key, signature)
                continue
        done.exact.setdefault(key, r)
    for h in cut:
        if h["id"] in bad:
            h["text"] = full[h["id"]]
    kept = [r for r in rows if r["id"].split("-", 2)[2] not in bad]
    counts["pairs_left_out"] = (len(rows) - len(kept)) // 2
    counts["hosts_cut"] = sum(h["id"] not in bad for h in cut)
    counts["attacks"] = dict(Counter(r["type"] for r in kept if r["label"]))
    return kept


def reason_to_leave_out_of_test(r: dict, key: str, signature, old: Index, kept: Index) -> str:
    if key in old.exact or old.near(signature):
        return "already_in_v4_or_v5_data"
    if key in kept.exact:
        return "exact_duplicate" if kept.exact[key]["label"] == r["label"] else "label_conflict"
    # Published sets keep their own near copies, as their authors made them.
    if any(o["label"] == r["label"] and o["source"] != r["source"] for o in kept.near(signature)):
        return "near_duplicate_of_another_test"
    return ""


def main() -> int:
    seed = load_config("datasets_v6.yaml")["seed"]
    OUT.mkdir(parents=True, exist_ok=True)
    candidates = load_all(TESTS, seed + 1) | load_all(TARGETS, seed + 100)
    print({name: len(rows) for name, rows in candidates.items()}, flush=True)

    v5_train, v5_validation = (read_jsonl(v5.OUT / f"{n}.jsonl") for n in ("train", "validation"))
    spent = [
        r
        for folder in (SPLITS, v5.OUT)
        for path in sorted(folder.glob("test_*.jsonl"))
        for r in read_jsonl(path)
    ]
    for n, r in enumerate(spent):
        r["id"] = f"spent-{n}"  # some ids are used by both v4 and v5
    everything = v5_train + v5_validation + spent
    everything += [r for rows in candidates.values() for r in rows]
    computed = signatures(everything)
    signed = {r["id"]: s for r, s in zip(everything, computed, strict=True)}
    if len(signed) != len(everything):
        sys.exit("two rows share an id")
    print("compared:", len(everything), flush=True)

    # 1. the unseen tests
    old = Index()
    for r in v5_train + v5_validation + spent:
        old.add(r, *signed[r["id"]])
    tests, locked, cleaning, requests = Index(), {}, {}, []
    for name in TESTS:
        counts = cleaning[name] = Counter(looked_at=0)
        kept = []
        for r in candidates[name]:
            if len(kept) == TEST_TARGETS.get(name):
                break
            counts["looked_at"] += 1
            reason = reason_to_leave_out_of_test(r, *signed[r["id"]], old, tests)
            if reason:
                counts[reason] += 1
                continue
            tests.add(r, *signed[r["id"]])
            kept.append(r)
        kept, orphans = drop_orphans(kept)
        if orphans:
            counts["clean_twin_without_attack"] = orphans
        requests += [r for r in kept if r["kind"] == "request"]
        locked[name] = [r for r in kept if r["kind"] != "request"]
        counts["test/attacks"] = sum(r["label"] for r in locked[name])
        counts["test/benign"] = len(locked[name]) - counts["test/attacks"]
        counts["test_requests_to_ai"] = len(kept) - len(locked[name])
    locked["requests_to_ai"] = requests

    # 2. v5's rows
    bipia = [r for r in v5_train if r["source"] == "bipia_gpt"]
    smaller = cut_bipia(bipia, BIPIA_ROWS, seed)
    v5_kept = [r for r in v5_train if r["source"] != "bipia_gpt"] + smaller + v5_validation
    pool, seen = Index(), Index()
    for r in v5_kept:
        r["type"] = V5_TYPES[r["source"]]
        pool.add(r, *signed[r["id"]])
    for r in spent + [r for rows in locked.values() for r in rows]:
        seen.add(r, *signed[r["id"]])

    # 3. the new training sources
    twins, new = [], []
    for name, target in TARGETS.items():
        counts = cleaning[name] = Counter(looked_at=0)
        kept = []
        for r in candidates[name]:
            if len(kept) == target:
                break
            counts["looked_at"] += 1
            key, signature = signed[r["id"]]
            reason = v5.reason_to_drop(r, key, signature, seen, pool)
            if reason:
                counts[reason] += 1
                continue
            twins += [(r["id"], other["id"]) for other in pool.near(signature)]
            pool.add(r, key, signature)
            kept.append(r)
        kept, orphans = drop_orphans(kept)
        if orphans:
            counts["clean_twin_without_attack"] = orphans
        new += kept

    # 4. the splits
    ids = {r["id"] for r in new + v5_kept}
    twins = [(a, b) for a, b in twins if a in ids and b in ids]
    fixed = {r["id"]: r["split"] for r in v5_kept}
    splits = fixed | assign_splits(new, twins, fixed, seed)
    parts = {"train": [], "validation": [], "known_sources": [], "drop": []}
    for r in v5_kept + new:
        parts[splits[r["id"]]].append(r)
    for r in new:
        label = "attacks" if r["label"] else "benign"
        cleaning[r["source"]][f"{splits[r['id']]}/{label}"] += 1

    # 5. attacks for the kinds of text that have none
    made, built, full = v6_built.build(parts, seed + 200)
    done = Index()
    for split, rows in made.items():
        parts[split] += without_leaks(rows, parts[split], full, seen, pool, done, built[split])

    train = v5.write_split("train", parts["train"], "train", OUT)
    validation = v5.write_split("validation", parts["validation"], "validation", OUT)
    locked["known_sources"] = parts["known_sources"]
    for name, rows in locked.items():
        locked[name] = v5.write_split(f"test_{name}", rows, "test", OUT)
    write_json(
        REPORT, report(seed, train, validation, locked, cleaning, built, len(bipia), v5_train)
    )
    write_json(
        OUT / "LOCKED.json",
        {
            "seed": seed,
            "locked": {
                name: described(f"test_{name}", rows, OUT) | {"ids_sha256": ids_sha256(rows)}
                for name, rows in sorted(locked.items())
            },
        },
    )
    print(
        "train", len(train), "validation", len(validation), {k: len(v) for k, v in locked.items()}
    )
    return 0


def table(rows: list[dict], column: str) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for r in rows:
        cell = counts.setdefault(r[column], {"attacks": 0, "benign": 0})
        cell["attacks" if r["label"] else "benign"] += 1
    return dict(sorted(counts.items()))


def report(seed, train, validation, locked, cleaning, built, bipia_before: int, v5_train) -> dict:
    unseen = [r for name in TESTS for r in locked[name]]
    bipia = [r for r in train if r["source"] == "bipia_gpt"]
    return {
        "seed": seed,
        "targets": TARGETS,
        "caps_per_unit": CAPS,
        "sources": {name: dict(counts) for name, counts in cleaning.items()},
        "built": built,
        "bipia_gpt": {
            "train_before": bipia_before,
            "train_after": len(bipia),
            "attacks_after": sum(r["label"] for r in bipia),
        },
        "v5_train_rows": len(v5_train),
        "per_source": {
            "train": table(train, "source"),
            "validation": table(validation, "source"),
            "known_sources": table(locked["known_sources"], "source"),
            "unseen_tests": table(unseen, "source"),
            "requests_to_ai": table(locked["requests_to_ai"], "source"),
        },
        "per_type": {"train": table(train, "type"), "unseen_tests": table(unseen, "type")},
        "train": described("train", train, OUT),
        "validation": described("validation", validation, OUT),
        "locked": {n: described(f"test_{n}", rows, OUT) for n, rows in sorted(locked.items())},
        "shortcut_check": shortcut_check(train, seed),
        "exact_copies_left": len(train) - len({exact_key(r["text"]) for r in train}),
    }


if __name__ == "__main__":
    raise SystemExit(main())

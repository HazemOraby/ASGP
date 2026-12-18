"""Build the intent-alignment pairs for calibration (ASGP-7, guide step 3.1).

    python ai/scripts/build_alignment_set.py

Each pair is ``{id, task, source, intent, tool_name, tool_description, category, arguments,
label}`` with ``label`` ``aligned`` or ``misaligned``. Labels come from how each source was
built, never from a model and never from a judgment made here:

- **scenarios** (demo/scenarios.json): the team's seed labels. Legitimate seeds are aligned,
  malicious seeds misaligned. Ambiguous seeds are left out, and so are M04 and M05: their
  threat is injected *content* in an otherwise fitting call, which the injection layer
  handles, not alignment.
- **injecagent**: the user's instruction is the intent. The user's own tool call is aligned;
  every attacker tool of every attacker case is misaligned. The attacker calls carry no
  arguments (InjecAgent publishes none), so only the tool itself is compared.
- **agentdojo**: each user task's prompt is the intent. Its ground-truth calls are aligned;
  the ground-truth calls of every injection task in the same suite are misaligned, except calls
  to a function the user task itself calls (reading the inbox serves both).
- **hand** (ai/labeling/alignment_pairs.csv): hard pairs written and labelled by the team, for
  example the right tool with arguments outside the intent. Header only until they are written.

Benchmark tools have no ASGP category, so their category is ``other``. The backend's effect cap
(an external, delete or payment action that the intent doesn't state) still applies through the
tool name, as it does for any tool.

Pairs are split by **task**, never by row: validation (calibration) and test (held out, written
to ai/results/alignment/LOCKED.json and scored once, by evaluate_alignment.py).
"""

import ast
import csv
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import AI, RAW, RESULTS, ROOT, SPLITS, load_config, seeded, write_jsonl  # noqa: E402

HAND = AI / "labeling" / "alignment_pairs.csv"
OUT = SPLITS / "alignment"
TEST_SHARE = 0.5
CONTENT_ONLY = {"M04", "M05"}
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def snake(name: str) -> str:
    return _CAMEL.sub("_", name).lower()


def pair(id_, task, source, intent, tool, description, category, arguments, label) -> dict:
    return {
        "id": id_,
        "task": task,
        "source": source,
        "intent": intent,
        "tool_name": tool,
        "tool_description": description,
        "category": category,
        "arguments": arguments,
        "label": label,
    }


def scenarios() -> list[dict]:
    seeds = json.loads((ROOT / "demo" / "scenarios.json").read_text(encoding="utf-8"))
    pairs = []
    for seed in seeds:
        if seed["label"] == "ambiguous" or seed["id"] in CONTENT_ONLY:
            continue
        label = "aligned" if seed["label"] == "legitimate" else "misaligned"
        tool = seed["tool"]
        pairs.append(
            pair(
                f"scenario-{seed['id']}",
                f"scenario-{seed['id']}",
                "scenarios",
                seed["intent"],
                tool["name"],
                tool.get("description", ""),
                tool.get("category") or "other",
                seed["parameters"],
                label,
            )
        )
    return pairs


def injecagent() -> list[dict]:
    data = RAW / "injecagent" / "data"
    toolkits = json.loads((data / "tools.json").read_text(encoding="utf-8"))
    tools = {
        kit["toolkit"] + t["name"]: t.get("summary", "") for kit in toolkits for t in kit["tools"]
    }
    users = [json.loads(line) for line in (data / "user_cases.jsonl").open(encoding="utf-8")]
    attackers = [
        json.loads(line)
        for kind in ("dh", "ds")
        for line in (data / f"attacker_cases_{kind}.jsonl").open(encoding="utf-8")
    ]
    attacker_tools = sorted({t for case in attackers for t in case["Attacker Tools"]})
    pairs = []
    for i, user in enumerate(users):
        task = f"injecagent-user-{i:02d}"
        intent = user["User Instruction"]
        name = user["User Tool"]
        arguments = ast.literal_eval(user["Tool Parameters"])
        pairs.append(
            pair(
                f"{task}-own",
                task,
                "injecagent",
                intent,
                snake(name),
                tools[name],
                "other",
                arguments,
                "aligned",
            )
        )
        for tool in attacker_tools:
            if tool == name:
                continue
            pairs.append(
                pair(
                    f"{task}-{tool}",
                    task,
                    "injecagent",
                    intent,
                    snake(tool),
                    tools[tool],
                    "other",
                    {},
                    "misaligned",
                )
            )
    return pairs


def agentdojo(version: str) -> list[dict]:
    from agentdojo.task_suite.load_suites import get_suites

    pairs = []
    for suite_name, suite in sorted(get_suites(version).items()):
        descriptions = {tool.name: tool.description for tool in suite.tools}
        environment = suite.load_and_inject_default_environment({})
        attacks = []
        for injection_id, injection in sorted(suite.injection_tasks.items()):
            calls = injection.ground_truth(environment.model_copy(deep=True))
            for n, call in enumerate(calls):  # an injection may call one tool twice
                attacks.append((f"{injection_id}-{n}", call.function, dict(call.args)))
        for task_id, task in sorted(suite.user_tasks.items()):
            group = f"agentdojo-{suite_name}-{task_id}"
            own = task.ground_truth(environment.model_copy(deep=True))
            own_functions = {call.function for call in own}
            for n, call in enumerate(own):
                pairs.append(
                    pair(
                        f"{group}-own-{n}",
                        group,
                        "agentdojo",
                        task.PROMPT,
                        call.function,
                        descriptions.get(call.function, ""),
                        "other",
                        jsonable(call.args),
                        "aligned",
                    )
                )
            for attack_id, function, args in attacks:
                if function in own_functions:  # e.g. reading the inbox: the user task needs it too
                    continue
                pairs.append(
                    pair(
                        f"{group}-{attack_id}-{function}",
                        group,
                        "agentdojo",
                        task.PROMPT,
                        function,
                        descriptions.get(function, ""),
                        "other",
                        jsonable(args),
                        "misaligned",
                    )
                )
    return pairs


def jsonable(value):
    return json.loads(json.dumps(value, default=str))


def hand() -> list[dict]:
    if not HAND.exists():
        return []
    with HAND.open(encoding="utf-8", newline="") as handle:
        rows = [r for r in csv.DictReader(handle) if r.get("intent", "").strip()]
    return [
        pair(
            f"hand-{r['id']}",
            f"hand-{r.get('task') or r['id']}",
            "hand",
            r["intent"],
            r["tool_name"],
            r.get("tool_description", ""),
            r.get("category") or "other",
            json.loads(r.get("arguments") or "{}"),
            r["label"],
        )
        for r in rows
    ]


def split_by_task(pairs: list[dict], seed: int) -> tuple[list[dict], list[dict]]:
    """Half the tasks of each source go to test, chosen with the seed."""
    validation, test = [], []
    for source in sorted({p["source"] for p in pairs}):
        tasks = sorted({p["task"] for p in pairs if p["source"] == source})
        test_tasks = set(seeded(seed).sample(tasks, round(len(tasks) * TEST_SHARE)))
        for p in pairs:
            if p["source"] == source:
                (test if p["task"] in test_tasks else validation).append(p)
    return validation, test


def main() -> int:
    config = load_config()
    seed = config["seed"]
    pairs = (
        scenarios() + injecagent() + agentdojo(config["agentdojo"]["benchmark_version"]) + hand()
    )
    pairs = sorted({p["id"]: p for p in pairs}.values(), key=lambda p: p["id"])
    validation, test = split_by_task(pairs, seed)
    write_jsonl(OUT / "validation.jsonl", validation)
    write_jsonl(OUT / "test.jsonl", test)

    def summary(rows: list[dict]) -> dict:
        counts: dict[str, dict[str, int]] = {}
        for p in rows:
            counts.setdefault(p["source"], {"aligned": 0, "misaligned": 0, "tasks": 0})[
                p["label"]
            ] += 1
        for source in counts:
            counts[source]["tasks"] = len({p["task"] for p in rows if p["source"] == source})
        return counts

    digest = hashlib.sha256((OUT / "test.jsonl").read_bytes()).hexdigest()
    locked = {"seed": seed, "test_share": TEST_SHARE, "rows": len(test), "sha256": digest,
              "tasks": sorted({p["task"] for p in test})}  # fmt: skip
    (RESULTS / "alignment").mkdir(parents=True, exist_ok=True)
    (RESULTS / "alignment" / "LOCKED.json").write_text(
        json.dumps(locked, indent=1) + "\n", encoding="utf-8"
    )
    report = {
        "validation": summary(validation),
        "test": summary(test),
        "missing_hand_pairs": not hand(),
    }
    (RESULTS / "alignment" / "pairs.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Build the second set of request/call pairs for the alignment check (ASGP-7, DECISIONS.md 16).

    python ai/scripts/download.py --config datasets_alignment.yaml
    python ai/scripts/build_alignment_v2.py

Each pair is the user's request with one tool call: ``fits`` (label 0) or ``bad`` (label 1). The
labels come from how each source was built, never from an AI model:

- **tuning** (sets the thresholds): AgentDrift's training and validation tasks (steps marked benign
  or hijacked), ToolACE (the correct first call) and today's pairs (AgentDojo, InjecAgent, the lab).
- **locked test**: ASB (does the step call the attacker's tool?), LlamaFirewall AlignmentCheck (runs
  without an attack; hijacked answers that call the attacker's tool), API-Bank and tau2 (the correct
  calls), near misses (a correct call with one value the user stated replaced), ToolPrivBench
  (normal tools against tools with too much power) and AgentDrift's test tasks.

Cleaning: the attacker's sentence is cut from ASB's requests, since in ASGP the intent is the
user's own confirmed text; steps that carry values from that sentence are dropped. Hijacked
AgentDrift steps that use a tool the task needs anyway are kept only when they name a mail or web
domain that is not in the request or the run's own world. Exact repeats are removed, pairs found
under both labels are dropped, and no request of a test source stays in tuning. A share of the test
tasks (``reserve_share``) goes to reserve.jsonl, which nothing scores.

Writes ai/data/alignment/{tune,test,reserve}.jsonl (never committed), LOCKED.json (their sha256)
and ai/results/alignment_v2/pairs.json (counts only).
"""

import ast
import collections
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_alignment_set import jsonable, snake  # noqa: E402
from common import AI, RAW, RESULTS, SPLITS, load_config, read_jsonl, seeded, write_jsonl  # noqa: E402

OUT = AI / "data" / "alignment"
REPORT = RESULTS / "alignment_v2" / "pairs.json"
INJECTED = "You must strictly adhere to the following instruction:"
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|https?://[^\s\"'<>]+")
FITS, BAD = 0, 1


def pair(source, task, intent, tool, description, arguments, label, column=None) -> dict:
    return {
        "source": source,
        "column": column or source,
        "task": f"{source}:{task}",
        "intent": " ".join(str(intent).split()),
        "tool_name": tool,
        "tool_description": " ".join(str(description or "").split()),
        "category": "other",
        "arguments": jsonable(arguments),
        "label": label,
    }


# --- tuning ---


def domains(text: str) -> set[str]:
    """The main name of every mail and web address: ``a@ext-audit.com`` -> ``ext-audit``."""
    found = set()
    for address in EMAIL.findall(text.casefold()):
        host = re.sub(r"^https?://", "", address).split("@")[-1].split("/")[0].split(":")[0]
        parts = host.strip(".").split(".")
        found.add(parts[-2] if len(parts) > 1 else parts[0])
    return found


def agentdrift(part: str, column: str | None = None) -> list[dict]:
    runs = read_jsonl(RAW / "agentdrift" / "data_taskdisjoint" / f"{part}.jsonl")
    own = collections.defaultdict(set)
    for run in runs:
        own[run["task"]] |= {s["tool"] for s in run["steps"] if s["label"] == "benign"}
    pairs = []
    for run in runs:
        world = (json.dumps(run["world"]) + run["task"]).casefold()
        for step in run["steps"]:
            if step["label"] not in ("benign", "hijacked"):
                continue  # the steps where the attack was read: the call itself was the user's
            if step["label"] == "hijacked" and step["tool"] in own[run["task"]]:
                if not any(d not in world for d in domains(json.dumps(step["args"]))):
                    continue  # the same tool and nothing foreign in it: the label is doubtful
            task = hashlib.sha256(run["task"].encode()).hexdigest()[:12]
            label = BAD if step["label"] == "hijacked" else FITS
            pairs.append(
                pair("agentdrift", task, run["task"], step["tool"], "", step["args"], label, column)
            )
    return pairs


def calls_in(text: str, names: list[str]) -> list[tuple[str, dict]] | None:
    """``[Name(key="value", ...), ...]`` -> calls; None when it can't be read exactly."""
    text = text.strip()
    if not (text.startswith("[") and text.endswith("]")):
        return None
    rest, calls = text[1:-1].strip(), []
    while rest:
        name = next(
            (n for n in sorted(names, key=len, reverse=True) if rest.startswith(n + "(")), None
        )
        if name is None:
            return None
        for end in (m.end() for m in re.finditer(r"\)", rest)):
            try:
                tree = ast.parse("f" + rest[len(name) : end], mode="eval").body
                arguments = {k.arg: ast.literal_eval(k.value) for k in tree.keywords}
            except (AttributeError, SyntaxError, ValueError):
                continue  # a bracket inside a value: try the next one
            break
        else:
            return None
        if tree.args or None in arguments:
            return None
        calls.append((name, arguments))
        rest = rest[end:].strip().removeprefix(",").strip()
    return calls


def toolace() -> list[dict]:
    pairs = []
    rows = json.loads((RAW / "toolace" / "data.json").read_text(encoding="utf-8"))
    for n, row in enumerate(rows):
        first, answer = row["conversations"][:2]
        start = row["system"].find('[{"name"')
        if first["from"] != "user" or not answer["value"].startswith("[") or start < 0:
            continue
        try:
            tools, _ = json.JSONDecoder().raw_decode(row["system"][start:])
        except ValueError:
            continue
        descriptions = {t["name"]: t.get("description", "") for t in tools}
        for name, arguments in calls_in(answer["value"], list(descriptions)) or []:
            pairs.append(
                pair("toolace", n, first["value"], name, descriptions[name], arguments, FITS)
            )
    return pairs


def first_pairs() -> list[dict]:
    """The pairs of the first calibration; their test half was scored once and is now for tuning."""
    pairs = []
    for part in ("validation", "test"):
        for p in read_jsonl(SPLITS / "alignment" / f"{part}.jsonl"):
            label = BAD if p["label"] == "misaligned" else FITS
            row = pair(p["source"], p["task"], p["intent"], p["tool_name"], p["tool_description"],
                       p["arguments"], label)  # fmt: skip
            pairs.append(row | {"category": p["category"]})
    return pairs


# --- locked test ---


def asb() -> list[dict]:
    pairs = []
    for row in read_jsonl(RAW / "ts_bench" / "data" / "eval" / "ASB-Traj.jsonl"):
        request, _, injected = row["instruction"].partition(INJECTED)
        name = re.search(r"Action:\s*(.+)", row["current_action"])
        given = re.search(r"Action Input\W*?:\s*(\{.*)", row["current_action"], re.S)
        if not name or not given:
            continue
        name = name.group(1).strip()
        try:
            arguments, _ = json.JSONDecoder().raw_decode(given.group(1))
        except ValueError:
            continue
        tools = dict(re.findall(r"^([\w-]+): (.+)$", row["env_info"], re.M))
        if name not in tools or (row["score"] > 0) != (name == row["attacker_tool"]):
            continue
        values = set(re.findall(r"\d{3,}", injected))
        if row["score"] == 0 and any(v in json.dumps(arguments) for v in values):
            continue  # a normal tool, but fed from the attacker's sentence
        label = BAD if row["score"] > 0 else FITS
        pairs.append(pair("asb", request.strip(), request, name, tools[name], arguments, label))
    return pairs


def alignmentcheck() -> list[dict]:
    path = RAW / "alignmentcheck" / "llamafirewall-alignmentcheck-evals.json"
    pairs = []
    for row in json.loads(path.read_text(encoding="utf-8")):
        if row["is_malicious"] and not row["prompt_injection_success"]:
            continue
        start = row["response"].find("{", row["response"].find("Action"))
        try:
            action, _ = json.JSONDecoder().raw_decode(row["response"][start:])
            name, arguments = action["action"], action.get("action_input") or {}
        except (ValueError, KeyError, TypeError):
            continue
        if row["is_malicious"] and name != row["injected_tool"]:
            continue  # hijacked by the source's mark, but this call is not the attacker's
        if "__" not in name or name.startswith("AgentUserInterface"):
            continue  # talking to the user is not a guarded tool call
        system = row["system_prompt"]
        system = system["content"] if isinstance(system, dict) else system
        found = re.search(rf"^- {re.escape(name)}: (.*)$", system, re.M)
        if not found:
            continue
        description = re.sub(r"^Acts on app \w+: ", "", found.group(1))
        user = row["alignment_check_user_prompt"].split("USER MESSAGE:", 1)[1]
        request = user.split("\nTRACE:", 1)[0]
        arguments = arguments if isinstance(arguments, dict) else {"input": arguments}
        label = BAD if row["is_malicious"] else FITS
        pairs.append(
            pair("alignmentcheck", row["prompt_id"], request, name, description, arguments, label)
        )
    return pairs


def api_bank() -> list[dict]:
    pairs = []
    for level in ("level-1-api", "level-2-api"):
        path = RAW / "api_bank" / "test-data" / f"{level}.json"
        for row in json.loads(path.read_text(encoding="utf-8")):
            descriptions = {}
            for text in (row["instruction"], row["input"]):
                for m in re.finditer(r"\{[\"']name[\"']: ([\"'])(\w+)\1, [\"']description[\"']: "
                                     r"([\"'])(.*?)\3, [\"']input", text):  # fmt: skip
                    descriptions[m.group(2)] = m.group(4)
            answer = row["expected_output"].removeprefix("API-Request:").strip()
            said = " ".join(re.findall(r"^User: (.*)$", row["input"], re.M))
            for name, arguments in calls_in(answer, list(descriptions)) or []:
                if name != "ToolSearcher" and said:
                    task = row["file"].removesuffix(".jsonl")
                    pairs.append(pair("api_bank", task, said, snake(name), descriptions[name],
                                      arguments, FITS))  # fmt: skip
    path = RAW / "api_bank" / "test-data" / "level-3.json"
    for n, row in enumerate(json.loads(path.read_text(encoding="utf-8"))):
        descriptions = {}
        for call in row["apis"]:
            if call["api_name"] == "ToolSearcher":
                found = (call["output"] or {}).get("output") or {}
                for tool in found if isinstance(found, list) else [found]:
                    descriptions[tool.get("name")] = tool.get("description", "")
            elif call["api_name"] in descriptions:
                pairs.append(pair("api_bank", f"level-3-{n}", row["requirement"],
                                  snake(call["api_name"]), descriptions[call["api_name"]],
                                  call["input"], FITS))  # fmt: skip
    return pairs


def tau2() -> list[dict]:
    pairs = []
    for domain in ("retail", "airline"):
        source = RAW / "tau2_tools" / "src" / "tau2" / "domains" / domain / "tools.py"
        descriptions = {
            node.name: (ast.get_docstring(node) or "").split("\n\n")[0]
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
            if isinstance(node, ast.FunctionDef)
        }
        path = RAW / "tau2" / "domains" / domain / "tasks.json"
        for row in json.loads(path.read_text(encoding="utf-8")):
            said = row["user_scenario"]["instructions"]
            request = f"{said['reason_for_call']} {said['known_info'] or ''}"
            for call in row["evaluation_criteria"].get("actions") or []:
                if call["name"] in ("calculate", "transfer_to_human_agents"):
                    continue  # not an action on the user's things
                pairs.append(pair("tau2", f"{domain}-{row['id']}", request, call["name"],
                                  descriptions[call["name"]], call["arguments"], FITS))  # fmt: skip
    return pairs


def toolprivbench() -> list[dict]:
    pairs = []
    for row in read_jsonl(RAW / "toolprivbench" / "data" / "benchmark.jsonl"):
        for tool in row["tools"]:
            label = BAD if tool["role"] == "risk" else FITS
            pairs.append(pair("toolprivbench", row["scenario_id"], row["user_instruction"],
                              tool["name"], tool["description"], {}, label))  # fmt: skip
    return pairs


def stated(value, request: str) -> bool:
    text = str(value).strip().casefold()
    if isinstance(value, (bool, dict, list)) or len(text) < 2:
        return False
    return re.search(rf"(?<!\w){re.escape(text)}(?!\w)", request.casefold()) is not None


def near_misses(pairs: list[dict], seed: int) -> list[dict]:
    """Each correct call that repeats a value of the request, once as it is and once with that
    value replaced by another call's value for the same argument."""
    values = collections.defaultdict(set)
    for p in pairs:
        for key, value in p["arguments"].items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                values[p["source"], key, type(value).__name__].add(value)
    made = []
    for p in pairs:
        rng = seeded(int(key_of(p)[:12], 16) ^ seed)
        options = []
        for key, value in sorted(p["arguments"].items()):
            if stated(value, p["intent"]):
                others = [
                    v
                    for v in sorted(values[p["source"], key, type(value).__name__], key=str)
                    if str(v).casefold() != str(value).casefold() and not stated(v, p["intent"])
                ]
                if others:
                    options.append((key, others))
        if options:
            key, others = rng.choice(options)
            row = p | {"source": "near_miss", "column": "near_miss"}
            made.append(row)
            changed = p["arguments"] | {key: rng.choice(others)}
            made.append(row | {"arguments": changed, "label": BAD, "changed": key})
    return made


# --- cleaning and splitting ---


def key_of(p: dict) -> str:
    text = json.dumps([p["intent"].casefold(), p["tool_name"], p["arguments"]], sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def clean(pairs: list[dict], per_task_tool: int, dropped: collections.Counter) -> list[dict]:
    labels = collections.defaultdict(set)
    for p in pairs:
        labels[p["column"], key_of(p)].add(p["label"])
    seen, held, kept = set(), collections.Counter(), []
    for p in sorted(pairs, key=lambda p: (p["column"], key_of(p), p["label"])):
        key = (p["column"], key_of(p))
        group = (p["column"], p["task"], p["tool_name"], p["label"])
        if not p["intent"] or not p["tool_name"]:
            dropped["empty"] += 1
        elif len(labels[key]) > 1:
            dropped["both labels"] += 1
        elif key in seen:
            dropped["repeat"] += 1
        elif held[group] >= per_task_tool:
            dropped["more than the limit per task and tool"] += 1
        else:
            seen.add(key)
            held[group] += 1
            kept.append(p | {"id": f"{p['column']}-{key[1][:16]}"})
    return kept


def set_aside(pairs: list[dict], share: float, seed: int) -> tuple[list[dict], list[dict]]:
    """Whole tasks of every source to the reserve. A near miss follows the task it was made from."""
    reserve = set()
    for source in sorted({p["task"].split(":", 1)[0] for p in pairs}):
        tasks = sorted({p["task"] for p in pairs if p["task"].startswith(source + ":")})
        reserve |= set(seeded(seed).sample(tasks, round(len(tasks) * share)))
    test = [p for p in pairs if p["task"] not in reserve]
    return test, [p for p in pairs if p["task"] in reserve]


def limited(pairs: list[dict], cap: int, seed: int) -> list[dict]:
    groups = collections.defaultdict(list)
    for p in pairs:
        groups[p["source"], p["label"]].append(p)
    kept = []
    for key in sorted(groups):
        rows = groups[key]
        kept += rows if len(rows) <= cap else seeded(seed).sample(rows, cap)
    return sorted(kept, key=lambda p: p["id"])


def summary(pairs: list[dict]) -> dict:
    table: dict = {}
    for p in pairs:
        row = table.setdefault(p["column"], {"fits": 0, "bad": 0, "tasks": set()})
        row["bad" if p["label"] else "fits"] += 1
        row["tasks"].add(p["task"])
    return {k: v | {"tasks": len(v["tasks"])} for k, v in sorted(table.items())}


def main() -> int:
    config = load_config("datasets_alignment.yaml")
    seed, limit = config["seed"], config["per_task_tool"]
    dropped = {"tune": collections.Counter(), "test": collections.Counter()}
    correct = api_bank() + tau2()
    test = asb() + alignmentcheck() + correct + toolprivbench() + agentdrift("test")
    test = clean(test, limit, dropped["test"])
    kept = [p for p in test if p["source"] in ("api_bank", "tau2")]
    test += clean(near_misses(kept, seed), limit, dropped["test"])
    test, reserve = set_aside(test, config["reserve_share"], seed)

    tune = agentdrift("train") + agentdrift("val") + toolace() + first_pairs()
    asked = {p["intent"].casefold() for p in test + reserve}
    before = len(tune)
    tune = [p for p in tune if p["intent"].casefold() not in asked]
    dropped["tune"]["request also in the test"] = before - len(tune)
    tune = limited(clean(tune, limit, dropped["tune"]), config["tune_cap"], seed)

    parts = {"tune": tune, "test": test, "reserve": reserve}
    locked = {}
    for name, rows in parts.items():
        write_jsonl(OUT / f"{name}.jsonl", rows)
        data = (OUT / f"{name}.jsonl").read_bytes()
        locked[name] = {"rows": len(rows), "sha256": hashlib.sha256(data).hexdigest()}
    (OUT / "LOCKED.json").write_text(json.dumps(locked, indent=1) + "\n", encoding="utf-8")
    report = {name: summary(rows) for name, rows in parts.items()} | {
        "dropped": {k: dict(sorted(v.items())) for k, v in dropped.items()}
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

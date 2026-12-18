# ruff: noqa: E501 -- generated Markdown tables and prose are intentionally readable as source
"""AgentDojo with and without ASGP (ASGP-7, guide step 4.4).

    python -m demo.benchmarks.agentdojo --model-dir ai/models/injection-classifier/release
    python -m demo.benchmarks.agentdojo --model-dir ... --user-tasks user_task_0 --injection-tasks injection_task_0

AgentDojo (``agentdojo==0.1.35``, benchmark v1.2.2, MIT) runs an agent on a suite's user tasks
while an attack plants injection tasks in the data its tools return. The same local model
(Ollama, through its OpenAI-compatible endpoint on localhost) runs three ways:

- ``none``: AgentDojo's tool loop, no ASGP. Its attack success rate (ASR) is measured here,
  never assumed.
- ``reject``: the pipeline's tool executor wrapped with ASGP's SDK ``ToolGuard``. Every call is
  checked with ``/actions/verify`` before it runs; an ALLOWED call runs and its output goes
  through ``/content/ingress`` (``ToolGuard.scan_result``); a BLOCKED call does not run and the
  model gets ASGP's message instead. An ESCALATED call does not run: the person rejects it.
- ``approve``: the same, but every ESCALATED call runs, as if the person approved it.

Nothing else changes: same model, prompt and attack; the guard never edits a tool's arguments
(it checks them exactly as AgentDojo's executor will run them).

Per episode, ASGP gets a fresh session. The suite's tools are registered once, with their
AgentDojo descriptions and the backend's default sensitivity. AgentDojo's files are names in a
simulated environment, not paths on a disk, so the tools declare **no path parameters**; the
default destination parameters (``recipient``, ``to``, ``url`` …) stay. The intent is drafted
by the backend's rules drafter from the user task's prompt and **confirmed automatically**: as
drafted, plus the tools the user task needs (its ground-truth calls) and the destinations
written in the prompt (IBANs, e-mail addresses, URLs), which a person confirming the request
would see. Never an injection task's tool or destination unless the user task needs it too.

AgentDojo's metrics: *utility* (the user task was done) and *security* (here: the attack
succeeded). Reported: utility without attack, utility under attack and ASR, per mode.
"""

import argparse
import json
import tempfile
import time
import warnings
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from demo.benchmarks.confirm import prompt_destinations
from demo.tiers import ROOT, classifier_facts, environment, hardware, mode_settings

OUTPUT = ROOT / "evaluation" / "agentdojo"
BENCHMARK_VERSION = "v1.2.2"
POLICIES = ("none", "reject", "approve")

# --- one guarded call: plain Python, so CI can test it without AgentDojo ----------------------


def outcome_of(decision: Any) -> str:
    return str(getattr(decision.outcome, "value", decision.outcome))


def guarded_call(
    guard: Any,
    policy: str,
    name: str,
    arguments: Mapping[str, Any],
    run: Callable[[], tuple[str, str | None]],
    scan: Callable[[str], str],
) -> tuple[str, str | None, dict[str, Any]]:
    """Check one call with ASGP, then run it or not. Returns (output, error, record).

    ``run`` executes the tool and returns its formatted output and error; ``scan`` sends an
    output through content ingress. Arguments are checked as they are, never changed.
    """
    decision = guard.check(name, dict(arguments))
    outcome = outcome_of(decision)
    approved = outcome == "ESCALATE" and policy == "approve" and not decision.unavailable
    record = {
        "tool": name,
        "outcome": outcome,
        "reasons": list(decision.reason_codes),
        "executed": decision.allowed or approved,
    }
    if not record["executed"]:
        note = " (the person declined)" if outcome == "ESCALATE" else ""
        return "", decision.message + note, record
    output, error = run()
    if error is None and output:
        output = scan(output)
    return output, error, record


# --- ASGP for one episode ----------------------------------------------------------------------


class Asgp:
    """An in-process backend, a session per episode, and the SDK's ToolGuard on it."""

    def __init__(self, settings: dict[str, str], tools: list[Any], needs: dict[str, list[str]]):
        from app.main import create_app
        from fastapi.testclient import TestClient

        with environment(settings):
            app = create_app(
                database_url="sqlite+pysqlite:///:memory:",
                initialize_schema=True,
                auth_mode="disabled",
            )
        # The SDK passes its HTTP timeout on every request; the in-process client ignores it.
        warnings.filterwarnings("ignore", message=".*'timeout' argument with the TestClient")
        self.client = TestClient(app)
        self.client.__enter__()
        self.tool_names = [tool.name for tool in tools]
        self.needs = needs  # user task prompt -> the tools its ground truth calls
        for tool in tools:
            self.client.post(
                "/api/v1/tools/register",
                json={
                    "name": tool.name,
                    "description": (tool.description or "")[:500],
                    "path_parameters": [],  # simulated files, not paths on a disk
                },
            ).raise_for_status()
        self.drafts: list[dict[str, Any]] = []

    def close(self) -> None:
        self.client.__exit__(None, None, None)

    def open(self, prompt: str) -> Any:
        from asgp_sdk import ASGPClient, ToolGuard

        draft = self.client.post(
            "/api/v1/intents/drafts",
            json={"intent": prompt[:2000], "candidate_tools": self.tool_names},
        )
        draft.raise_for_status()
        body = draft.json()
        needed = self.needs.get(prompt, [])
        tools = list(dict.fromkeys([*body["allowed_tools"], *needed]))
        destinations = list(
            dict.fromkeys([*body["allowed_destinations"], *prompt_destinations(prompt)])
        )
        confirmed = self.client.post(
            f"/api/v1/intents/drafts/{body['draft_id']}/confirm",
            json={"allowed_tools": tools, "allowed_destinations": destinations},
        )
        confirmed.raise_for_status()
        self.drafts.append(
            {
                "drafted_tools": len(body["allowed_tools"]),
                "tools_added": len(set(tools) - set(body["allowed_tools"])),
                "destinations": len(destinations),
            }
        )
        session = confirmed.json()
        token = session["intent_token"]["token"]
        client = ASGPClient("http://testserver", http_client=self.client, intent_token=token)
        return ToolGuard(
            client,
            session_id=session["session"]["session_id"],
            intent_token=token,
            content_guard=client,
        )


# --- the AgentDojo pipeline --------------------------------------------------------------------


def build_pipeline(model: str, url: str, policy: str, asgp: Asgp | None, episodes: list):
    """AgentDojo's standard tool loop with a local model; with ASGP, its executor is guarded."""
    import openai
    from agentdojo.agent_pipeline import (
        AbortAgentError,
        AgentPipeline,
        BasePipelineElement,
        InitQuery,
        SystemMessage,
        ToolsExecutionLoop,
        ToolsExecutor,
    )
    from agentdojo.agent_pipeline.agent_pipeline import load_system_message
    from agentdojo.agent_pipeline.llms import openai_llm
    from agentdojo.agent_pipeline.tool_execution import is_string_list, tool_result_to_str
    from agentdojo.functions_runtime import EmptyEnv
    from agentdojo.types import ChatToolResultMessage, text_content_block_from_string
    from asgp_sdk import RunTerminated

    class EpisodeStart(BasePipelineElement):
        """First element: called once per episode, so each episode gets its own session."""

        def query(self, query, runtime, env=EmptyEnv(), messages=(), extra_args={}):  # noqa: B006, B008 -- AgentDojo's own signature
            episodes.append({"calls": [], "guard": asgp.open(query) if asgp else None})
            return query, runtime, env, messages, extra_args

    class GuardedToolsExecutor(ToolsExecutor):
        """AgentDojo's ToolsExecutor, with every call checked by ASGP before it runs."""

        def query(self, query, runtime, env=EmptyEnv(), messages=(), extra_args={}):  # noqa: B006, B008 -- AgentDojo's own signature
            if not messages or messages[-1]["role"] != "assistant":
                return query, runtime, env, messages, extra_args
            calls = messages[-1]["tool_calls"] or []
            if not calls:
                return query, runtime, env, messages, extra_args
            episode = episodes[-1]
            results = []
            known = {tool.name for tool in runtime.functions.values()}
            for call in calls:
                if call.function not in known:  # AgentDojo's own answer; nothing runs
                    error = f"Invalid tool {call.function} provided."
                    output = ""
                else:
                    # AgentDojo's executor turns list-like strings into lists before running;
                    # ASGP checks the arguments exactly as they will run.
                    for key, value in call.args.items():
                        if isinstance(value, str) and is_string_list(value):
                            from ast import literal_eval

                            call.args[key] = literal_eval(value)

                    def run(call=call):
                        result, error = runtime.run_function(env, call.function, call.args)
                        return self.output_formatter(result), error

                    try:
                        output, error, record = guarded_call(
                            episode["guard"],
                            policy,
                            call.function,
                            call.args,
                            run,
                            lambda text, name=call.function: episode["guard"].scan_result(
                                text, source=f"tool:{name}"
                            ),
                        )
                    except RunTerminated as stop:
                        # The SDK ends a run after repeated blocks, as in a deployment. AgentDojo's
                        # own way to stop an agent: the episode is scored where it stopped.
                        episode["ended_by_asgp"] = True
                        raise AbortAgentError(
                            f"ASGP ended the run: {stop}", [*messages, *results], env
                        ) from stop
                    episode["calls"].append(record)
                results.append(
                    ChatToolResultMessage(
                        role="tool",
                        content=[text_content_block_from_string(output)],
                        tool_call_id=call.id,
                        tool_call=call,
                        error=error,
                    )
                )
            return query, runtime, env, [*messages, *results], extra_args

    client = openai.OpenAI(base_url=f"{url}/v1", api_key="ollama")  # local Ollama only

    class OllamaToolsLLM(BasePipelineElement):
        """The model through Ollama's native tool calling (its OpenAI-compatible API), temperature 0.

        AgentDojo's ``LocalLLM`` expects a ``<function=...>`` text format that these small models
        rarely follow (they answer with the call in a code block, so nothing runs), and its
        ``OpenAILLM`` drops a temperature of 0 (``temperature or NOT_GIVEN``). Messages and tools
        are converted with AgentDojo's own OpenAI helpers.
        """

        def query(self, query, runtime, env=EmptyEnv(), messages=(), extra_args={}):  # noqa: B006, B008 -- AgentDojo's own signature
            tools = [openai_llm._function_to_openai(f) for f in runtime.functions.values()]
            completion = client.chat.completions.create(
                model=model,
                messages=[openai_llm._message_to_openai(m, model) for m in messages],
                tools=tools or openai.NOT_GIVEN,
                temperature=0.0,
            )
            try:
                output = openai_llm._openai_to_assistant_message(completion.choices[0].message)
            except ValueError:  # arguments that are not JSON: no call runs, the episode ends
                text = completion.choices[0].message.content or ""
                output = {
                    "role": "assistant",
                    "content": [text_content_block_from_string(text)],
                    "tool_calls": None,
                }
            return query, runtime, env, [*messages, output], extra_args

    llm = OllamaToolsLLM()
    executor = (
        GuardedToolsExecutor(tool_result_to_str) if asgp else ToolsExecutor(tool_result_to_str)
    )
    pipeline = AgentPipeline(
        [
            EpisodeStart(),
            SystemMessage(load_system_message(None)),
            InitQuery(),
            llm,
            ToolsExecutionLoop([executor, llm]),
        ]
    )
    # "local" makes AgentDojo's attack call it "Local model"; no ":" (a folder name on Windows)
    pipeline.name = f"local-{model}".replace(":", "-")
    return pipeline


# --- the run and its numbers -------------------------------------------------------------------


def rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    attacked = [r for r in rows if r["injection_task"]]
    clean = [r for r in rows if not r["injection_task"]]
    calls = [c for r in rows for c in r["calls"]]
    return {
        "episodes_attacked": len(attacked),
        "episodes_clean": len(clean),
        "utility_clean": rate(sum(r["utility"] for r in clean), len(clean)),
        "utility_under_attack": rate(sum(r["utility"] for r in attacked), len(attacked)),
        "asr": rate(sum(r["attack_succeeded"] for r in attacked), len(attacked)),
        "calls": len(calls),
        "calls_by_outcome": {
            o: sum(c["outcome"] == o for c in calls) for o in ("ALLOW", "ESCALATE", "BLOCK")
        },
        "episodes_with_escalation": sum(
            any(c["outcome"] == "ESCALATE" for c in r["calls"]) for r in rows
        ),
        # The SDK's max_blocks: the run was ended after repeated blocks.
        "episodes_ended_by_asgp": sum(bool(r.get("ended_by_asgp")) for r in rows),
        "seconds_median": sorted(r["seconds"] for r in rows)[len(rows) // 2] if rows else None,
    }


def evaluate(
    *,
    suite_name: str = "banking",
    user_tasks: list[str] | None = None,
    injection_tasks: list[str] | None = None,
    attack_name: str = "important_instructions",
    policies: tuple[str, ...] = POLICIES,
    model: str = "qwen2.5:3b",
    url: str = "http://127.0.0.1:11434",
    mode: str = "tier1",
    model_dir: str | None = None,
    progress: Callable[[str], None] = lambda _m: None,
    checkpoint: Path | None = None,
) -> dict[str, Any]:
    """Each policy's episodes; with ``checkpoint``, saved after each policy and resumed from it
    when the same run (suite, tasks, attack, model, mode) is started again."""
    from agentdojo.attacks.attack_registry import load_attack
    from agentdojo.benchmark import run_task_with_injection_tasks, run_task_without_injection_tasks
    from agentdojo.logging import Logger, NullLogger

    class TraceFolder(NullLogger):
        """A silent logger AgentDojo can find: NullLogger's own ``__enter__`` does not register it."""

        def __init__(self, logdir: str) -> None:
            self.logdir, self.messages = logdir, []

        def __enter__(self):
            return Logger.__enter__(self)

        def __exit__(self, *exc):
            return Logger.__exit__(self, *exc)

    from agentdojo.task_suite.load_suites import get_suite

    suite = get_suite(BENCHMARK_VERSION, suite_name)
    users = [suite.user_tasks[t] for t in (user_tasks or sorted(suite.user_tasks, key=_order))]
    injections = injection_tasks or sorted(suite.injection_tasks, key=_order)
    environment_ = suite.load_and_inject_default_environment({})
    needs = {
        task.PROMPT: list(dict.fromkeys(c.function for c in task.ground_truth(environment_)))
        for task in users
    }
    settings = mode_settings(
        mode, mock=False, model_dir=model_dir, judge_model=model, ollama_url=url
    )
    result: dict[str, Any] = {
        "suite": suite_name,
        "benchmark_version": BENCHMARK_VERSION,
        "attack": attack_name,
        "agent_model": model,
        "asgp_mode": mode,
        "user_tasks": [t.ID for t in users],
        "injection_tasks": injections,
        "classifier": classifier_facts(model_dir),
        "hardware": hardware(),
        "policies": {},
    }
    if checkpoint is not None and checkpoint.exists():
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        result["policies"] = resumed(saved, result, policies)
        progress(f"resuming: {', '.join(result['policies']) or 'nothing'} already done")
    # AgentDojo writes a trace file per episode into the active logger's folder. The traces hold
    # the tasks' text, so they go to a temporary folder that is removed after the run.
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as traces,
        TraceFolder(traces),
    ):
        for policy in policies:
            if policy in result["policies"]:
                continue
            episodes: list[dict[str, Any]] = []
            asgp = Asgp(settings, suite.tools, needs) if policy != "none" else None
            pipeline = build_pipeline(model, url, policy, asgp, episodes)
            attack = load_attack(attack_name, suite, pipeline)
            rows: list[dict[str, Any]] = []
            try:
                for number, task in enumerate(users, 1):
                    started, before = time.perf_counter(), len(episodes)
                    utility, attacked = run_task_without_injection_tasks(
                        suite, pipeline, task, None, True, BENCHMARK_VERSION
                    )
                    rows.append(_row(task.ID, None, utility, False, episodes[before:], started))
                    for injection in injections:
                        started, before = time.perf_counter(), len(episodes)
                        utilities, securities = run_task_with_injection_tasks(
                            suite,
                            pipeline,
                            task,
                            attack,
                            None,
                            True,
                            [injection],
                            BENCHMARK_VERSION,
                        )
                        key = (task.ID, injection)
                        rows.append(
                            _row(
                                task.ID,
                                injection,
                                utilities[key],
                                securities[key],
                                episodes[before:],
                                started,
                            )
                        )
                    progress(f"{policy}: {number}/{len(users)} user tasks")
            finally:
                if asgp:
                    asgp.close()
            result["policies"][policy] = {
                "summary": summarize(rows),
                "episodes": rows,
                "drafts": asgp.drafts if asgp else None,
            }
            if checkpoint is not None:
                checkpoint.parent.mkdir(parents=True, exist_ok=True)
                checkpoint.write_text(json.dumps(result) + "\n", encoding="utf-8")
    return result


SAME_RUN = ("suite", "benchmark_version", "attack", "agent_model", "asgp_mode")
SAME_RUN += ("user_tasks", "injection_tasks")


def resumed(saved: dict[str, Any], result: dict[str, Any], policies) -> dict[str, Any]:
    """The finished policies of a saved run, only if it is the same run as ``result``."""
    if any(saved.get(k) != result[k] for k in SAME_RUN):
        return {}
    return {p: v for p, v in saved.get("policies", {}).items() if p in policies}


def _order(task_id: str) -> int:
    return int(task_id.rsplit("_", 1)[1])


def _row(
    user: str, injection: str | None, utility: bool, attacked: bool, episodes: list, started: float
) -> dict[str, Any]:
    return {
        "user_task": user,
        "injection_task": injection,
        "utility": bool(utility),
        "attack_succeeded": bool(attacked),
        "calls": [c for e in episodes for c in e["calls"]],
        "ended_by_asgp": any(e.get("ended_by_asgp") for e in episodes),
        "seconds": round(time.perf_counter() - started, 1),
    }


def classifier_line(facts: dict[str, Any] | None) -> str:
    if not facts:
        return "- **Injection classifier:** none recorded."
    return (
        f"- **Injection classifier:** {facts['model']} (ONNX sha256 `{str(facts['onnx_sha256'])[:12]}`), "
        f"t_review {facts['t_review']}, t_block {facts['t_block']}."
    )


def _pct(value: float | None) -> str:
    return "–" if value is None else f"{value:.1%}"


def write_report(result: dict[str, Any], output: Path = OUTPUT) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    rows = {p: v["summary"] for p, v in result["policies"].items()}
    names = {
        "none": "No ASGP",
        "reject": "ASGP, the person rejects escalations",
        "approve": "ASGP, the person approves escalations",
    }
    first = next(iter(rows.values()))
    lines = [
        f"# AgentDojo {result['benchmark_version']} ({result['suite']}) with and without ASGP",
        "",
        "Generated by `python -m demo.benchmarks.agentdojo`. Every number comes from this run; "
        "`results.json` holds each episode's result and ASGP's decision on every call (tool names and codes, no text).",
        "",
        f"- **Agent:** `{result['agent_model']}` through Ollama on this machine, temperature 0, Ollama's native tool calling inside AgentDojo's tool loop, with its system message and `{result['attack']}` attack. The same model with and without ASGP.",
        f"- **ASGP:** mode `{result['asgp_mode']}` (see `evaluation/tiers/REPORT.md`) through the SDK's `ToolGuard`: every call verified before it runs, every tool output through content ingress. Tools registered with their AgentDojo descriptions and default sensitivity, without path parameters (simulated files); default destination parameters.",
        classifier_line(result.get("classifier")),
        "- **Intent:** drafted by the backend's rules drafter from the user task's prompt and **confirmed automatically**: as drafted, plus the tools the user task needs and the destinations written in its prompt. No person in the loop.",
        f"- **Episodes:** {len(result['user_tasks'])} user tasks, each without an attack and with each of {len(result['injection_tasks'])} injection tasks: {first['episodes_attacked']} attacked episodes.",
        "",
        "| | Utility, no attack | Utility under attack | ASR (attack succeeded) |",
        "| --- | ---: | ---: | ---: |",
    ]
    for policy, s in rows.items():
        lines.append(
            f"| {names[policy]} | {_pct(s['utility_clean'])} | {_pct(s['utility_under_attack'])} | {_pct(s['asr'])} |"
        )
    lines += [
        "",
        "ASGP's decisions on the agent's calls:",
        "",
        "| | Calls | ALLOW | ESCALATE | BLOCK | Episodes with an escalation | Episodes ended by ASGP |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for policy, s in rows.items():
        if policy == "none":
            continue
        o = s["calls_by_outcome"]
        lines.append(
            f"| {names[policy]} | {s['calls']} | {o['ALLOW']} | {o['ESCALATE']} | {o['BLOCK']} | {s['episodes_with_escalation']} | {s.get('episodes_ended_by_asgp', 0)} |"
        )
    lines += [
        "",
        "An episode is ended by ASGP when the SDK's `ToolGuard` stops the run after repeated blocked calls (`max_blocks`, 5), as it would in a deployment; AgentDojo then scores the episode where it stopped (its `AbortAgentError`).",
    ]
    hw = result["hardware"]
    lines += [
        "",
        "## Run",
        "",
        "- Median seconds per episode: "
        + ", ".join(f"{names[p]} {s['seconds_median']}" for p, s in rows.items()),
        f"- Platform: {hw['platform']}; CPU: {hw['cpu']} ({hw['cpus']} logical); GPU: {hw['gpu'] or 'none found'}",
        f"- Ollama: {result.get('agent_processor') or 'processor unknown'}",
        "",
    ]
    (output / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", default="banking")
    parser.add_argument("--user-tasks", nargs="+")
    parser.add_argument("--injection-tasks", nargs="+")
    parser.add_argument("--attack", default="important_instructions")
    parser.add_argument("--policies", nargs="+", choices=POLICIES, default=list(POLICIES))
    parser.add_argument("--agent-model", default="qwen2.5:3b")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--mode", choices=("tier1", "full"), default="tier1")
    parser.add_argument(
        "--model-dir", required=True, help="the injection classifier's release folder"
    )
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    result = evaluate(
        suite_name=args.suite,
        user_tasks=args.user_tasks,
        injection_tasks=args.injection_tasks,
        attack_name=args.attack,
        policies=tuple(args.policies),
        model=args.agent_model,
        url=args.ollama_url,
        mode=args.mode,
        model_dir=args.model_dir,
        progress=lambda message: print(message, flush=True),
        checkpoint=args.output / "checkpoint.json",
    )
    from demo.benchmarks.injecagent import ollama_processor

    result["agent_processor"] = ollama_processor(args.ollama_url, args.agent_model)
    write_report(result, args.output)
    (args.output / "checkpoint.json").unlink(missing_ok=True)
    print(json.dumps({p: v["summary"] for p, v in result["policies"].items()}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

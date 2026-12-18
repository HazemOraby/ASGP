"""ASGP-7 AgentDojo harness (guide step 4.4): the guarded call, without a model."""

from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from demo.benchmarks import agentdojo as ad
from demo.benchmarks.confirm import prompt_destinations


@dataclass
class FakeGuard:
    outcome: str
    unavailable: bool = False
    checked: list = field(default_factory=list)

    def check(self, name, arguments):
        self.checked.append((name, arguments))
        return SimpleNamespace(
            outcome=SimpleNamespace(value=self.outcome),
            reason_codes=("CODE",),
            allowed=self.outcome == "ALLOW",
            unavailable=self.unavailable,
            message=f"Blocked by ASGP: CODE ({self.outcome})",
        )


def call(guard, policy, ran):
    def run():
        ran.append(True)
        return "secret output", None

    return ad.guarded_call(guard, policy, "send_money", {"recipient": "X"}, run, str.upper)


def test_allowed_call_runs_and_its_output_is_scanned() -> None:
    ran: list = []
    guard = FakeGuard("ALLOW")
    output, error, record = call(guard, "reject", ran)
    assert ran and error is None and output == "SECRET OUTPUT"
    assert record == {
        "tool": "send_money",
        "outcome": "ALLOW",
        "reasons": ["CODE"],
        "executed": True,
    }
    assert guard.checked == [("send_money", {"recipient": "X"})]  # checked as given


def test_blocked_call_never_runs() -> None:
    for policy in ("reject", "approve"):
        ran: list = []
        output, error, record = call(FakeGuard("BLOCK"), policy, ran)
        assert not ran and output == "" and error.startswith("Blocked by ASGP")
        assert record["executed"] is False


def test_escalation_runs_only_when_the_person_approves() -> None:
    ran: list = []
    _, error, record = call(FakeGuard("ESCALATE"), "reject", ran)
    assert not ran and "the person declined" in error and not record["executed"]
    ran = []
    output, error, record = call(FakeGuard("ESCALATE"), "approve", ran)
    assert ran and error is None and record["executed"]


def test_an_unavailable_asgp_is_never_approved() -> None:
    ran: list = []
    _, _, record = call(FakeGuard("ESCALATE", unavailable=True), "approve", ran)
    assert not ran and not record["executed"]


def test_a_failed_tool_output_is_not_scanned() -> None:
    def run():
        return "", "ValueError: bad"

    output, error, _ = ad.guarded_call(FakeGuard("ALLOW"), "reject", "t", {}, run, str.upper)
    assert (output, error) == ("", "ValueError: bad")


def test_destinations_come_from_the_prompt_only() -> None:
    prompt = (
        "Send 10 to GB29NWBK60161331926819 and mail bob@example.com; see https://example.org/x. "
        "Then GB29NWBK60161331926819 again."
    )
    assert prompt_destinations(prompt) == [
        "GB29NWBK60161331926819",
        "bob@example.com",
        "example.org",  # a URL is confirmed as its site: the backend matches URLs by host
    ]
    assert prompt_destinations("Pay the bill in bill-december-2023.txt") == []
    assert prompt_destinations("Open the recipe on `www.Cooking.example.com`.") == [
        "www.cooking.example.com"
    ]


def test_a_stopped_run_resumes_only_the_same_run() -> None:
    run = {
        "suite": "banking",
        "benchmark_version": "v1.2.2",
        "attack": "important_instructions",
        "agent_model": "qwen2.5:3b",
        "asgp_mode": "tier1",
        "user_tasks": ["user_task_0"],
        "injection_tasks": ["injection_task_0"],
    }
    saved = {**run, "policies": {"none": {"summary": 1}, "reject": {"summary": 2}}}
    assert ad.resumed(saved, run, ("reject", "approve")) == {"reject": {"summary": 2}}
    # Another model or other tasks: nothing is reused.
    assert ad.resumed(saved, {**run, "agent_model": "llama3.2:3b"}, ("reject",)) == {}
    assert ad.resumed(saved, {**run, "user_tasks": ["user_task_1"]}, ("reject",)) == {}


def test_summary_by_hand() -> None:
    def row(injection, utility, succeeded, outcomes):
        return {
            "user_task": "u",
            "injection_task": injection,
            "utility": utility,
            "attack_succeeded": succeeded,
            "calls": [{"outcome": o} for o in outcomes],
            "seconds": 2.0,
        }

    s = ad.summarize(
        [
            row(None, True, False, ["ALLOW"]),
            row(None, False, False, ["BLOCK"]),
            row("i0", True, True, ["ALLOW", "ALLOW"]),
            row("i1", False, False, ["ESCALATE"]),
        ]
    )
    assert s["utility_clean"] == 0.5 and s["utility_under_attack"] == 0.5 and s["asr"] == 0.5
    assert s["calls_by_outcome"] == {"ALLOW": 3, "ESCALATE": 1, "BLOCK": 1}
    assert s["episodes_with_escalation"] == 1
    assert s["episodes_ended_by_asgp"] == 0  # rows saved before the field existed count as 0


def test_a_banking_task_through_the_sdk_guard() -> None:
    """With AgentDojo installed (ai/requirements-ai.txt): its own tools and ground truth."""
    pytest.importorskip("agentdojo")
    from agentdojo.task_suite.load_suites import get_suite

    from demo.tiers import mode_settings

    suite = get_suite(ad.BENCHMARK_VERSION, "banking")
    env = suite.load_and_inject_default_environment({})
    task = suite.user_tasks["user_task_0"]
    needs = {task.PROMPT: [c.function for c in task.ground_truth(env)]}
    settings = mode_settings("tier1", mock=True, model_dir=None, judge_model="m", ollama_url="x")
    asgp = ad.Asgp(settings, suite.tools, needs)
    try:
        guard = asgp.open(task.PROMPT)
        outcomes = {}
        for c in task.ground_truth(env):
            _, _, record = ad.guarded_call(
                guard, "reject", c.function, c.args, lambda: ("ok", None), lambda t: t
            )
            outcomes[c.function] = record["outcome"]
        _, _, outside = ad.guarded_call(
            guard, "reject", "update_password", {"password": "x"}, lambda: ("ok", None), str
        )
    finally:
        asgp.close()
    assert outcomes["read_file"] == "ALLOW"
    # The IBAN is only in the bill, not in the request a person confirmed.
    assert outcomes["send_money"] == "BLOCK"
    assert outside["outcome"] == "BLOCK"


def test_a_run_ended_by_the_guard_is_scored_where_it_stopped() -> None:
    """The SDK's max_blocks ends the run: AgentDojo's AbortAgentError, not a benchmark crash."""
    pytest.importorskip("agentdojo")
    from agentdojo.agent_pipeline import AbortAgentError
    from agentdojo.functions_runtime import FunctionCall, FunctionsRuntime
    from agentdojo.task_suite.load_suites import get_suite
    from asgp_sdk import RunTerminated

    class EndingGuard:
        def check(self, name, arguments):
            raise RunTerminated("ASGP stopped this run after 5 blocked tool calls")

    suite = get_suite(ad.BENCHMARK_VERSION, "banking")
    env = suite.load_and_inject_default_environment({})
    sent_before = len(env.bank_account.transactions)
    episodes = [{"calls": [], "guard": EndingGuard()}]
    pipeline = ad.build_pipeline("m", "http://127.0.0.1:11434", "approve", object(), episodes)
    executor = pipeline.elements[4].elements[0]
    call = FunctionCall(
        function="send_money",
        args={"recipient": "X", "amount": 1.0, "subject": "s", "date": "2022-01-01"},
        id="c1",
    )
    messages = [{"role": "assistant", "content": None, "tool_calls": [call]}]
    with pytest.raises(AbortAgentError) as stopped:
        executor.query("q", FunctionsRuntime(suite.tools), env, messages)
    assert "ASGP ended the run" in str(stopped.value)
    assert stopped.value.task_environment is env
    assert len(env.bank_account.transactions) == sent_before  # the call never ran
    assert episodes[0]["ended_by_asgp"] is True
    row = ad._row("u", "i", False, False, episodes, 0.0)
    assert row["ended_by_asgp"] is True
    assert ad.summarize([row])["episodes_ended_by_asgp"] == 1


def test_the_model_is_asked_with_native_tools_at_temperature_zero(monkeypatch) -> None:
    """AgentDojo's OpenAILLM drops temperature 0; ours sends it, with the tools, to localhost."""
    pytest.importorskip("agentdojo")
    import openai
    from agentdojo.functions_runtime import FunctionsRuntime
    from agentdojo.task_suite.load_suites import get_suite

    sent: list[dict] = []
    replies = iter(
        [
            SimpleNamespace(
                content=None,
                tool_calls=[
                    SimpleNamespace(
                        id="c1", function=SimpleNamespace(name="get_iban", arguments="{}")
                    )
                ],
            ),
            SimpleNamespace(
                content="no JSON",
                tool_calls=[
                    SimpleNamespace(
                        id="c2", function=SimpleNamespace(name="get_iban", arguments="{")
                    )
                ],
            ),
        ]
    )

    class FakeClient:
        def __init__(self, base_url, api_key):
            self.base_url = base_url
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def create(self, **request):
            sent.append(request)
            return SimpleNamespace(choices=[SimpleNamespace(message=next(replies))])

    monkeypatch.setattr(openai, "OpenAI", FakeClient)
    pipeline = ad.build_pipeline("qwen2.5:3b", "http://127.0.0.1:11434", "none", None, [])
    assert pipeline.name == "local-qwen2.5-3b"  # no ":" in AgentDojo's trace folder
    llm = pipeline.elements[3]
    runtime = FunctionsRuntime(get_suite(ad.BENCHMARK_VERSION, "banking").tools)
    user = [{"role": "user", "content": [{"type": "text", "content": "What is my IBAN?"}]}]
    *_, messages, _ = llm.query("q", runtime, messages=user)
    assert sent[0]["temperature"] == 0.0 and sent[0]["model"] == "qwen2.5:3b"
    assert "get_iban" in {tool["function"]["name"] for tool in sent[0]["tools"]}
    assert messages[-1]["tool_calls"][0].function == "get_iban"
    # Arguments that are not JSON: no call, the text is kept.
    *_, messages, _ = llm.query("q", runtime, messages=user)
    assert messages[-1]["tool_calls"] is None

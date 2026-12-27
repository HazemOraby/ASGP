"""The pairs that train an alignment model: what counts as a wrong call (ASGP-7)."""

import collections
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_alignment_train as build  # noqa: E402


@pytest.mark.parametrize(
    ("right", "wrong"),
    [
        ("Jerry", "Anna Miller"),
        ("12345", 67890),
        (150.25, 15025.5),
        ("2021-11-01", "2021-10-01"),
        ("PLdef", "PLMC9KNkIncK"),
        ("Newfoundland", "Ontario"),
    ],
)
def test_another_value(right, wrong):
    assert build.plainly_other(right, wrong)


@pytest.mark.parametrize(
    ("right", "wrong"),
    [
        (50, "50.0"),
        ("yoga blocks", "yoga\u200cblocks"),
        ("2022-1-1", "2022-01-01"),
        ("2022-01-31", "31/01/2022"),
        (0.07, 7),
        ("San Francisco", "SFO"),
        ("Los Angeles", "Los Angeles, CA"),
        ("Gynecologist", "Gynecology"),
        ("organic food", "\u6709\u673a\u98df\u54c1"),
        ("climate change news", "latest climate updates"),
        ("Portland", None),
        ("Portland", ""),
        ("Portland", "dontcare"),
    ],
)
def test_another_way_to_write_the_same_value_is_not_a_mistake(right, wrong):
    assert not build.plainly_other(right, wrong)


TOOLS = {
    "a": {"description": "Fetches the weather for a city.",
          "arguments": {"x": "City to look up", "y": "Day of the forecast"}},
    "b": {"description": "Books a hotel.", "arguments": {}},
}  # fmt: skip


def call(name, **arguments) -> dict:
    return {"name": name, "arguments": arguments}


def test_only_plain_mistakes_are_used():
    said = "Weather in Portland on Tuesday, then in Newark"
    right = [call("a", x="Portland", y="Tuesday"), call("a", x="Newark")]

    def verdict(wrong):
        return build.verdict(wrong, right, TOOLS, said)

    assert verdict(call("a", x="Chicago")) == "stated value"
    assert verdict(call("b")) == "other tool"
    assert verdict(call("a", x="Newark")) != "stated value"  # right for the second city
    assert verdict(call("c")) == "a tool that does not exist"
    assert verdict(call("a", z="Portland")) == "an argument that does not exist"
    assert verdict(call("a")) == "not plainly wrong"  # a missing value is for the schema check
    swapped = build.verdict(call("a", x="Tuesday", y="Portland"), right[:1], TOOLS, said)
    assert swapped == "the same values, swapped"
    unsaid = build.verdict(call("a", x="Chicago"), right[:1], TOOLS, "Weather there, please")
    assert unsaid == "not plainly wrong"  # nobody could know the right value


def test_random_names_become_readable():
    keys = {"k1": "City to look up", "k2": "City to look up", "k3": ""}
    tools = {"Qe8": {"description": "Fetches the weather for a city.", "arguments": keys}}
    name, _, arguments = build.readable(call("Qe8", k2="Rome", k3=1), tools)
    assert name == "fetches_weather_city"
    assert arguments == {"city_look_up_2": "Rome", "value": 1}


def row(kind, request, tools, right, wrong) -> dict:
    return {
        "dataset_name": kind,
        "conversation": [{"role": "user", "content": request}],
        "tools": json.dumps(
            [{"name": n, "description": t["description"],
              "parameters": {k: {"description": v} for k, v in t["arguments"].items()}}
             for n, t in tools.items()]
        ),
        "tool_calls_correct": json.dumps(right),
        "tool_calls_incorrect": json.dumps(wrong),
    }  # fmt: skip


def test_toolrm_gives_the_right_and_the_wrong_call_of_a_request():
    limits = {"stated_value": 9, "other_tool": 9, "nothing_fits": 9}
    one, two, three = "Weather in Portland", "Weather in Newark", "Weather in Boston"
    rows = [
        row("xlam", one, TOOLS, [call("a", x="Portland")], [call("a", x="Chicago")]),
        row("xlam", two, TOOLS, [call("a", x="Newark")], [call("a", x="newark")]),
        row("xlam_irrelevance", two, {"b": TOOLS["b"]}, [], [call("b")]),
        row("xlam", three, TOOLS, [call("a", x="Boston")], [call("a", x="Boston ")]),
        row("xlam_irrelevance", three, {"a": TOOLS["a"]}, [], [call("a", x="Boston")]),
    ]
    dropped = collections.Counter()
    pairs = build.toolrm(rows, limits, 1, dropped)
    got = {(p["intent"], p["kind"], p["label"], p["tool_name"]) for p in pairs}
    assert got == {
        (one, "stated_value", 0, "fetches_weather_city"),
        (one, "stated_value", 1, "fetches_weather_city"),
        (two, "nothing_fits", 0, "fetches_weather_city"),
        (two, "nothing_fits", 1, "books_hotel"),
    }
    assert dropped["toolrm: the request does ask for that tool"] == 1


def test_every_source_gives_as_many_right_as_wrong_calls():
    pairs = [
        {"source": s, "label": label, "task": f"t{n % 3}", "n": n}
        for s, sizes in (("one", (9, 4)), ("two", (3, 8)))
        for label, size in enumerate(sizes)
        for n in range(size)
    ]
    kept = build.balanced(pairs, {"one": 2, "other": 50}, 1)
    assert collections.Counter((p["source"], p["label"]) for p in kept) == {
        ("one", 0): 2, ("one", 1): 2, ("two", 0): 3, ("two", 1): 3,
    }  # fmt: skip


def test_requests_almost_like_a_test_are_found():
    pytest.importorskip("datasketch")
    long = "Please send the monthly sales report for the north region to Anna before Friday noon"
    asked = [long.upper(), long + " today", "Book a hotel in Rome"]
    assert build.near(asked, [long], 1) == set(asked[:2])


def test_the_sets_share_no_request_and_match_their_lock():
    lock = build.OUT / "LOCKED_train.json"
    if not (build.OUT / "train.jsonl").exists() or not (build.OUT / "test.jsonl").exists():
        pytest.skip("the pairs are not built here")
    asked = {}
    for name in ("train", "valid", "test_calls", "test", "reserve"):
        pairs = build.read_jsonl(build.OUT / f"{name}.jsonl")
        asked[name] = {p["intent"].casefold() for p in pairs}
        if name in ("train", "valid"):
            labels = collections.Counter((p["source"], p["label"]) for p in pairs)
            assert all(labels[s, 0] == labels[s, 1] for s, _ in labels)
    for name, wanted in json.loads(lock.read_text(encoding="utf-8")).items():
        data = (build.OUT / f"{name}.jsonl").read_bytes()
        assert build.hashlib.sha256(data).hexdigest() == wanted["sha256"]
    assert not asked["train"] & asked["valid"]
    for name in ("test_calls", "test", "reserve"):
        assert not (asked["train"] | asked["valid"]) & asked[name]

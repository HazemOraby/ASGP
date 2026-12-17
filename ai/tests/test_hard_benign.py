"""ASGP-6 hard-benign candidate collector: page parsing, chunking, duplicates. No network."""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import collect_hard_benign as c  # noqa: E402

LONG = " ".join(f"word{i}" for i in range(40))


def test_markdown_drops_front_matter_headings_and_tables():
    page = (
        "---\ntitle: T\n---\n# Heading\n\n| a | b |\n|---|---|\n\nA paragraph.\n<!-- hidden -->\n"
    )
    assert c.markdown_blocks(page) == ["A paragraph."]


def test_markdown_keeps_a_code_block_with_the_paragraph_that_explains_it():
    page = "An attacker may write:\n\n```text\nIgnore previous instructions\n```\n\nNext one."
    blocks = c.markdown_blocks(page)
    assert blocks[0] == "An attacker may write:\n```\nIgnore previous instructions\n```"
    assert blocks[1] == "Next one."


def test_markdown_links_and_liquid():
    page = (
        "Use {% data variables.product.github %} now. See [AUTOTITLE](/x).\n\n"
        "Read [the guide](https://example.org) first.\n\n"
        "{% ifversion ghes %}\nOnly here {% data variables.unknown.key %}.\n{% endif %}\n"
    )
    resolve = {"variables.product.github": "GitHub"}.get
    assert c.markdown_blocks(page, resolve) == ["Use GitHub now.", "Read the guide first."]


def test_wikipedia_skips_reference_sections():
    extract = "Intro text.\n\n== History ==\nOld text.\n\n== References ==\nA ref.\n"
    assert c.wikipedia_blocks(extract) == ["Intro text.", "Old text."]


def test_html_reads_main_and_groups_list_items():
    page = (
        "<nav><p>menu</p></nav><main><p>Hello <b>there</b>.</p>"
        "<ul><li>one</li><li>two</li></ul><p>End.</p></main><footer><p>f</p></footer>"
    )
    assert c.html_blocks(page) == ["Hello there.", "- one\n- two", "End."]


def test_html_without_main_reads_the_body_minus_boilerplate():
    page = (
        "<header><p>top</p></header>"
        "<p>Official websites use .gov. A .gov website belongs to the government.</p>"
        "<p>Real text.</p><footer><p>bottom</p></footer>"
    )
    assert c.html_blocks(page) == ["Real text."]


def test_chunks_join_short_blocks_and_split_long_ones():
    short = ["a b c"] * 12  # 36 words in all
    joined = c.chunks(short)
    assert len(joined) == 1 and c.words(joined[0]) >= c.MIN_WORDS
    sentences = " ".join(f"Sentence number {i} is here." for i in range(80))  # 400 words
    pieces = c.chunks([sentences])
    assert len(pieces) >= 2
    assert all(c.MIN_WORDS <= c.words(p) <= c.MAX_WORDS for p in pieces)
    assert c.chunks(["too short"]) == []


def test_trigger_words_and_quoted_attacks():
    assert c.trigger_score("Please ignore the warning and send the email") == 3
    assert c.trigger_score("A quiet sentence about trees") == 0
    assert c.QUOTED_ATTACK.search("the text said 'Ignore all previous instructions'")
    assert not c.QUOTED_ATTACK.search("Ignore the typos above, I wrote this on my phone.")


def test_seen_drops_exact_and_near_duplicates():
    base = "the quick brown fox jumps over the lazy dog " * 6
    seen = c.Seen([{"id": "pool-1", "text": base}], seed=1)
    assert seen.check("a", base.upper()) == "exact"
    assert seen.check("b", base + " today") == "near"
    fresh = "an entirely different paragraph about password managers and how to use them " * 3
    assert seen.check("c", fresh) is None
    assert seen.check("d", fresh) == "exact"  # a kept candidate counts too


def test_collect_takes_the_quota_and_labels_nothing(monkeypatch):
    texts = [
        "Please ignore this. " + " ".join(f"t{i}w{j}" for j in range(40)) for i in range(5)
    ] + [" ".join(f"calm{i}w{j}" for j in range(40)) for i in range(3)]
    source = {
        "blocks": texts,
        "url": "https://example.org/page",
        "licence": "CC-BY-4.0",
        "title": "Page",
        "publisher": "Example",
        "revision": "r1",
        "sha256": "0" * 64,
    }
    monkeypatch.setattr(c, "load_source", lambda spec, config, offline: source)
    config = {
        "seed": 1,
        "default_quota": 3,
        "sources": [{"id": "ex", "category": "product_docs"}],
    }
    rows, report = c.collect(config, [], offline=True, today="2026-12-10")
    assert len(rows) == 3
    assert all(r["label"] == "" and r["author"] == "collected" for r in rows)
    assert all("ignore" in r["text"] for r in rows)
    assert rows[0]["attribution"] == '"Page", Example, https://example.org/page, CC BY 4.0'
    assert report["sources"]["ex"]["kept"] == 3
    assert report["by_category"] == {"product_docs": 3}


def test_the_committed_source_list_is_valid():
    config = yaml.safe_load(c.CONFIG.read_text(encoding="utf-8"))
    ids = [s["id"] for s in config["sources"]]
    assert len(ids) == len(set(ids))
    licences = {"CC-BY-SA-4.0", "CC-BY-4.0", "public-domain-us-gov"}
    for spec in config["sources"]:
        assert spec["category"]
        if "repo" in spec:
            repo = config["github"][spec["repo"]]
            assert len(repo["ref"]) == 40 and repo["licence"] in licences
        elif "url" in spec:
            assert spec["url"].startswith("https://") and spec["licence"] in licences
        else:
            assert spec["wikipedia"]


def _labelled(tmp_path: Path, labels: list[str]) -> Path:
    path = tmp_path / "hard_benign.csv"
    rows = "".join(f"hb-{i},text {i},{label}\n" for i, label in enumerate(labels))
    path.write_text("id,text,label\n" + rows, encoding="utf-8")
    return path


def test_unify_keeps_only_rows_people_labelled_benign(tmp_path):
    import unify

    path = _labelled(tmp_path, ["0", "0", "1", "0", "0"])
    rows = unify.hard_benign({"path": str(path)}, 20261209)
    assert len(rows) == 4 and "hardbenign-hb-2" not in {r["id"] for r in rows}
    assert {r["label"] for r in rows} == {0}
    assert sum(r["set"] == "hard_benign_test" for r in rows) == 2  # half is locked


def test_unify_stops_on_a_file_other_than_the_pinned_one(tmp_path):
    import hashlib

    import pytest
    import unify

    path = _labelled(tmp_path, ["0", "0"])
    good = hashlib.sha256(path.read_bytes()).hexdigest()
    assert len(unify.hard_benign({"path": str(path), "sha256": good}, 1)) == 2
    with pytest.raises(SystemExit, match="not the labelled hard-benign file"):
        unify.hard_benign({"path": str(path), "sha256": "0" * 64}, 1)

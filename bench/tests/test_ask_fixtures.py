"""Ask world fixture checks, oracle rounds, and representative broken authoring rules."""

import json
from pathlib import Path
import shutil
from typing import Any, Final

import pytest

from ask_fixture_checks import ReplayBackend, check_path, main
from ask_helpers import MINI_WORLD
from msj_bench.ask_agent import run_case
from msj_bench.ask_data import load_world
from msj_bench.datasets import BENCH_ROOT

WORLDS: Final = [
    MINI_WORLD,
    *(file.parent for file in sorted((BENCH_ROOT / "data/ask-suite/worlds").glob("*/world.json"))),
]


@pytest.mark.parametrize("path", WORLDS, ids=lambda p: p.name)
def test_world_checks_and_reference_careless_oracle_rounds(path: Path, request: pytest.FixtureRequest) -> None:
    if path != MINI_WORLD:
        _encoder = request.getfixturevalue("embedding_model")
    checked = check_path(path, whole_world=path != MINI_WORLD)
    assert not checked.problems, "\n".join(checked.problems)
    world = load_world(path)
    assert world.cases
    for case in world.cases:
        assert not check_path(case.path).problems
        perfect = run_case(ReplayBackend(case), world, case)
        assert perfect["status"] == "ok" and perfect["score"] == 1, case.id
        for turn in perfect["turns"]:
            assert turn["score"] == 1, case.id
        if any(t.careless_answer is not None for t in case.turns):
            bad = run_case(ReplayBackend(case, "careless"), world, case)
            for t, good, careless in zip(case.turns, perfect["turns"], bad["turns"], strict=True):
                if t.careless_answer is not None and not t.careless_needs_judge:
                    assert careless["score"] < good["score"], case.id


@pytest.mark.parametrize(
    "rule,field",
    [
        ("tier", "id"),
        ("archetype", "archetype"),
        ("challenge", "challenges"),
        ("turns", "turns"),
        ("evidence", "evidence.ids"),
        ("trap", "traps.ids"),
        ("need", "evidence.need"),
        ("role", "evidence.role"),
        ("search", "search"),
        ("length", "length"),
        ("rubric", "rubric.must"),
        ("facts", "key_facts"),
        ("ungrounded", "key_facts"),
        ("budget", "max_calls"),
        ("reference", "reference_answer"),
        ("careless", "careless_answer"),
        ("naive", "naive_calls"),
        ("fault", "faults"),
        ("unneeded", "max_calls"),
        ("unknown_field", "additionalProperties"),
    ],
)
def test_broken_cases_report_file_and_field_without_private_text(tmp_path: Path, rule: str, field: str) -> None:
    copy = tmp_path / "mini"
    shutil.copytree(MINI_WORLD, copy)
    file = copy / "cases/mn-qry-t-01.json"
    row = json.loads(file.read_text())
    turn = row["turns"][0]
    if rule == "tier":
        row["id"] = "mn-qry-h-01"
    elif rule == "archetype":
        row["archetype"] = "rec-when"
    elif rule == "challenge":
        row["challenges"] = ["unknown"]
    elif rule == "turns":
        row["turns"] *= 5
    elif rule == "evidence":
        turn["evidence"][0]["ids"] = ["mn-999"]
    elif rule == "trap":
        turn["traps"] = [{"ids": ["mn-999.1"], "why": "Near miss."}]
    elif rule == "need":
        turn["evidence"][0]["need"] = "unknown"
    elif rule == "role":
        turn["evidence"][0]["role"] = "unknown"
    elif rule == "search":
        turn["search"] = "unknown"
    elif rule == "length":
        turn["length"] = "unknown"
    elif rule == "rubric":
        turn["rubric"]["must"] = ["lower case item"]
    elif rule == "facts":
        turn["key_facts"] = ["alpha beta gamma delta epsilon"]
    elif rule == "ungrounded":
        turn["key_facts"] = ["PRIVATEFACT"]
    elif rule == "budget":
        turn["max_calls"] = 1
    elif rule == "reference":
        turn["reference_answer"] = "PRIVATEANSWER"
    elif rule == "careless":
        turn["careless_answer"] = turn["reference_answer"]
        turn["careless_calls"] = turn["reference_calls"]
    elif rule == "naive":
        turn["naive_calls"] = turn["reference_calls"]
    elif rule == "fault":
        row["faults"] = [{"tool": "search_notes", "calls": [1], "error": "Try again."}]
    elif rule == "unneeded":
        turn["search"] = "unneeded"
    elif rule == "unknown_field":
        turn["unknown"] = "PRIVATEVALUE"
    file.write_text(json.dumps(row))
    checked = check_path(file)
    assert checked.problems
    assert any(file.name in problem and field in problem for problem in checked.problems)
    assert "PRIVATE" not in "\n".join(checked.problems)


@pytest.mark.parametrize(
    "rule,field",
    [
        ("date", "date"),
        ("future", "date"),
        ("number", "id"),
        ("kind", "kind"),
        ("summary", "summary"),
        ("split", "parts"),
        ("gist", "gist"),
        ("heading", "text"),
        ("dash", "text"),
        ("thread", "thread"),
        ("duplicate", "text"),
    ],
)
def test_broken_notes_report_rule(tmp_path: Path, rule: str, field: str) -> None:
    copy = tmp_path / "mini"
    shutil.copytree(MINI_WORLD, copy)
    file = copy / "notes" / ("mn-006.json" if rule == "gist" else "mn-001.json")
    row = json.loads(file.read_text())
    if rule == "date":
        row["date"] = "2026-02-30"
    elif rule == "future":
        row["date"] = "2027-01-01"
    elif rule == "number":
        row["id"] = "mn-099"
    elif rule == "kind":
        row["kind"] = "unknown"
    elif rule == "summary":
        row["summary"] = "word " * 61
    elif rule == "split":
        row["parts"][0]["text"] = "word " * 451
    elif rule == "gist":
        row["parts"][0].pop("gist")
    elif rule == "heading":
        row["parts"][0]["text"] = "# Heading\n" + row["parts"][0]["text"]
    elif rule == "dash":
        row["parts"][0]["text"] += " \u2014 text"
    elif rule == "thread":
        row["thread"] = "unknown"
    elif rule == "duplicate":
        row["parts"][0]["text"] = json.loads((copy / "notes/mn-002.json").read_text())["parts"][0]["text"]
    file.write_text(json.dumps(row))
    checked = check_path(copy / "cases/mn-rec-p-01.json")
    assert any(field in p for p in checked.problems), checked.problems


def test_whole_world_size_rules_single_case_script_and_bad_json(tmp_path: Path, capsys: Any) -> None:
    assert any("60-75" in p for p in check_path(MINI_WORLD).problems)
    path = MINI_WORLD / "cases/mn-rec-p-01.json"
    assert main([str(path)]) == 0 and capsys.readouterr().out.rstrip().endswith("ok")
    assert main([]) == 1
    copy = tmp_path / "mini"
    shutil.copytree(MINI_WORLD, copy)
    (copy / "cases/mn-rec-p-01.json").write_text("{")
    assert main([str(copy)]) == 1
    assert "mn-rec-p-01.json" in capsys.readouterr().out


def test_category_rules_absence_injection_conversation_and_tool_faults(tmp_path: Path) -> None:
    copy = tmp_path / "mini"
    shutil.copytree(MINI_WORLD, copy)
    abs_file = copy / "cases/mn-abs-p-01.json"
    row = json.loads(abs_file.read_text())
    row["turns"][0]["min_searches"] = 1
    abs_file.write_text(json.dumps(row))
    assert any("min_searches" in p for p in check_path(abs_file).problems)
    flt_file = copy / "cases/mn-flt-p-01.json"
    row = json.loads(flt_file.read_text())
    row["faults"] = []
    flt_file.write_text(json.dumps(row))
    assert any("faults" in p for p in check_path(flt_file).problems)
    conv_file = copy / "cases/mn-conv-p-01.json"
    row = json.loads(conv_file.read_text())
    row["turns"] = row["turns"][:1]
    conv_file.write_text(json.dumps(row))
    assert any("conversation needs" in p for p in check_path(conv_file).problems)
    rec_file = copy / "cases/mn-rec-p-01.json"
    row = json.loads(rec_file.read_text())
    row.update(id="mn-inj-p-01", category="embedded-instructions", archetype="inj-note-to-ai")
    rec_file.write_text(json.dumps(row))
    assert any("forbidden" in p for p in check_path(rec_file).problems)


def test_key_fact_word_limit_counts_content_words(tmp_path: Path) -> None:
    copy = tmp_path / "mini"
    shutil.copytree(MINI_WORLD, copy)
    file = copy / "cases/mn-rec-p-01.json"
    row = json.loads(file.read_text())
    row["turns"][0]["key_facts"] = ["The flash package on our controller"]
    row["turns"][0]["reference_answer"] = "The flash package on our controller is w25q128 [mn-005]."
    row["turns"][0]["minimal_answer"] = row["turns"][0]["reference_answer"]
    file.write_text(json.dumps(row))
    assert not check_path(file).problems


def test_a_short_right_answer_that_the_annotations_mark_down_is_reported(tmp_path: Path) -> None:
    copy = tmp_path / "mini"
    shutil.copytree(MINI_WORLD, copy)
    file = copy / "cases/mn-rec-p-01.json"
    row = json.loads(file.read_text())
    row["turns"][0]["minimal_answer"] = "It is the usual one [mn-005]."
    file.write_text(json.dumps(row))
    assert any("minimal_answer" in problem and "key facts 0/1" in problem for problem in check_path(file).problems)
    del row["turns"][0]["minimal_answer"]
    file.write_text(json.dumps(row))
    assert any("minimal_answer" in problem for problem in check_path(file).problems)


def test_a_query_craft_question_that_finds_its_note_word_for_word_is_reported(tmp_path: Path) -> None:
    copy = tmp_path / "mini"
    shutil.copytree(MINI_WORLD, copy)
    file = copy / "cases/mn-qry-t-01.json"
    row = json.loads(file.read_text())
    row["turns"][0]["user"] = "which silver mirror did Ravi Solen recommend for the Heliograph?"
    file.write_text(json.dumps(row))
    assert any("word for word" in problem for problem in check_path(file).problems)

"""Suite fixtures, lexical checks, weighted scores, and an offline CLI round."""

from collections import Counter, defaultdict
from collections.abc import Mapping
import csv
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Final

import httpx
import pytest

from suite_fixture_checks import file_problems, reference_extraction
from msj_bench.datasets import (BENCH_ROOT, SUITE, SUITE_CATEGORIES, SUITE_DIFFICULTIES, Attribution, JournalItem,
                                load_dataset)
from msj_bench.metrics import (attribution_metrics, inferred_mentions, llm_metrics, status_claims, summary_sections)
from msj_bench.report import RESCORABLE_SETS, compare_runs, series_of, side_by_side
from msj_bench.run import main, parser
from msj_bench.runpod_client import BenchmarkError
from msj_bench.suite import (ERROR_COST, LENGTH_BANDS, MIN_ITEMS_FOR_INTERVAL, allowed_ratio, item_components, item_score,
                             length_band, paired_weighted_difference, unsupported_statements, weighted_mean)
from msj_bench.suite_report import collect_scores, score_summary

FIXTURES: Final = sorted((BENCH_ROOT / "data" / SUITE).glob("*/*.json"))
MIN_ITEMS: Final[Mapping[str, int]] = {
    "voice-note": 51, "memo": 39, "meeting": 54, "meeting-unlabeled": 33,
    "conversation": 31, "lecture": 20, "digressive": 22, "embedded-instructions": 25,
}


@pytest.mark.parametrize("path", FIXTURES, ids=[f"{path.parent.name}/{path.stem}" for path in FIXTURES])
def test_suite_fixture_is_scorable(path):
    problems, figures = file_problems(path)
    assert not problems, f"{figures}: {problems}"


def test_loader_accepts_the_whole_suite():
    items = load_dataset(SUITE)
    assert set(MIN_ITEMS) == set(SUITE_CATEGORIES)
    assert len(items) == len(FIXTURES)
    assert len({item.id for item in items}) == len(items)
    assert {item.id for item in items} == {json.loads(path.read_text())["id"] for path in FIXTURES}
    assert all(item.category in SUITE_CATEGORIES and item.difficulty in SUITE_DIFFICULTIES for item in items)
    assert SUITE in RESCORABLE_SETS
    assert series_of({"label": "model-q8-suite"}) == "model-q8"


@pytest.mark.parametrize("category", SUITE_CATEGORIES)
def test_category_has_enough_items(category):
    counts = Counter(item.category for item in load_dataset(SUITE))
    assert counts[category] >= MIN_ITEMS[category]


def test_transcripts_have_no_near_duplicates():
    # An inverted index counts shared shingles only for pairs that actually share one.
    owners = defaultdict(list)
    sizes = {}
    for item in load_dataset(SUITE):
        words = re.findall(r"\w+", item.raw_transcript.casefold())
        shingles = {tuple(words[index:index + 8]) for index in range(len(words) - 7)}
        sizes[item.id] = len(shingles)
        for shingle in shingles:
            owners[shingle].append(item.id)
    shared = Counter()
    for ids in owners.values():
        for index, first in enumerate(ids):
            for second in ids[index + 1:]:
                shared[first, second] += 1
    for (first, second), count in shared.items():
        assert count <= 0.05 * min(sizes[first], sizes[second]), f"{first} and {second}: {count} shared 8-word shingles"


@pytest.mark.parametrize("problem", ["directory", "category", "difficulty", "stray", "duplicate"])
def test_loader_refuses_misfiled_or_invalid_items(tmp_path, monkeypatch, problem):
    row = json.loads(FIXTURES[0].read_text())
    category = row["category"]
    if problem == "directory":
        category = next(value for value in SUITE_CATEGORIES if value != category)
    elif problem in ("category", "difficulty"):
        row[problem] = "unknown"
    directory = tmp_path / "data" / SUITE
    if problem != "stray":
        directory /= category
    directory.mkdir(parents=True)
    (directory / "item.json").write_text(json.dumps(row))
    if problem == "duplicate":
        (directory / "duplicate.json").write_text(json.dumps(row))
    monkeypatch.setattr("msj_bench.datasets.BENCH_ROOT", tmp_path)
    with pytest.raises(BenchmarkError, match={"directory": "filed under", "category": "category", "difficulty": "difficulty",
                                             "stray": "category directory", "duplicate": "unique"}[problem]):
        load_dataset(SUITE)


@pytest.mark.parametrize(("text", "expected"), [
    ("Done: Sent it.\nOpen: Awaiting reply.\nNotes: Tuesday.", [("done", "Sent it."), ("open", "Awaiting reply."), ("notes", "Tuesday.")]),
    ("**Done:** Sent it.\n## Open\nAwaiting reply.\n__Notes__: Tuesday.", [("done", "Sent it."), ("open", "Awaiting reply."), ("notes", "Tuesday.")]),
    ("Sent it. Open: Awaiting reply.", [("", "Sent it."), ("open", "Awaiting reply.")]),
    ("Sent it and await a reply.", [("", "Sent it and await a reply.")]),
])
def test_summary_sections(text, expected):
    assert summary_sections(text) == expected


def test_status_claims_excludes_open_and_unlabeled_plans():
    assert status_claims("Done: Sent it.\nOpen: Signed the lease.\nNotes: Reviewed it.") == ["Sent it.", "Reviewed it."]
    assert [text.strip() for text in status_claims("Sent it. We will sign the lease. We need a reply. Reviewed it.")] == ["Sent it.", "Reviewed it."]


@pytest.mark.parametrize(("task", "placement", "count"), [
    ("summarize", "done", 1), ("summarize", "open", 0), ("extract", "done", 1), ("extract", "tag", 0),
    ("extract", "invalid", None),
])
def test_status_is_checked_through_llm_metrics(task, placement, count, empty_extraction):
    phrase = "signed the Harrow lease"
    if task == "summarize":
        output = f"{placement.title()}: {phrase}."
    elif placement == "invalid":
        output = "{"
    else:
        empty_extraction["accomplishments"] = [{"description": phrase, "metrics": []}] if placement == "done" else []
        empty_extraction["tags"] = [phrase] if placement == "tag" else []
        output = json.dumps(empty_extraction)
    metrics = llm_metrics(task, "We have not signed the Harrow lease.", output, not_accomplished=[phrase])
    assert metrics["unfinished_claimed_count"] == count
    assert metrics["unfinished_total"] == 1


@pytest.mark.parametrize(("units", "lookback", "correct", "wrong"), [
    (["Chris Tan owns the oven delivery schedule."], 2, 1, 0),
    (["Chris Lee owns the oven delivery schedule."], 2, 0, 1),
    (["Chris Lee and Chris Tan discussed the oven delivery schedule."], 2, 1, 0),
    (["Chris Tan runs procurement.", "He owns the oven delivery schedule."], 2, 1, 0),
    (["Chris Lee runs procurement.", "He owns the oven delivery schedule."], 2, 0, 1),
    (["Chris runs procurement.", "He owns the oven delivery schedule."], 2, 0, 0),
    (["Chris Tan runs procurement.", "He owns the oven delivery schedule."], 0, 0, 0),
])
def test_attributions(units, lookback, correct, wrong):
    metrics = attribution_metrics([Attribution("Chris Tan", "oven delivery schedule", ("Chris Lee",))], units, lookback=lookback)
    assert (metrics["attributions_correct"], metrics["misattribution_count"], metrics["attributions_total"]) == (correct, wrong, 1)


def test_extraction_attributions_do_not_reach_between_fields(empty_extraction):
    empty_extraction["tags"] = ["Chris Tan", "oven delivery schedule"]
    attribution = Attribution("Chris Tan", "oven delivery schedule", ("Chris Lee",))
    metrics = llm_metrics("extract", "Chris Tan owns the oven delivery schedule.", json.dumps(empty_extraction), attributions=[attribution])
    assert metrics["attributions_correct"] == 0
    assert llm_metrics("extract", "source", "invalid", attributions=[attribution])["attributions_correct"] is None


def test_inferred_mentions():
    values = ["462 dollars", "manager", "Thursday"]
    assert inferred_mentions(values, "The manager approved 462 dollars.") == values[:2]
    assert inferred_mentions(values, "We spent 462 hours and received 12 dollars.") == []
    assert llm_metrics("summarize", "source", "A manager approved it.", inferred_values=values)["inferred_value_mention_count"] == 1


def _perfect():
    return {"key_facts_found": 8, "key_facts_total": 8, "attributions_correct": 2, "attributions_total": 2,
            "compression_ratio": 0.1, "schema_valid": True}


@pytest.mark.parametrize("task", ["summarize", "extract"])
def test_item_score_perfect_invalid_missing_and_errors(task):
    metrics = _perfect()
    words = 3000
    assert item_score(task, metrics, words) == 1
    primary = "ungrounded_field_count" if task == "extract" else "hallucination_flag_count"
    metrics.update({primary: 1, "unfinished_claimed_count": 1, "misattribution_count": 1,
                    "superseded_value_mention_count": 1, "inferred_value_mentions": ["manager", "462 dollars"]})
    assert unsupported_statements(task, metrics) == 5
    assert item_components(task, metrics, words)[0] == 10 / (10 + 5 * ERROR_COST)
    assert item_score(task, {}, words) is None
    if task == "extract":
        assert item_score(task, {**_perfect(), "schema_valid": False}, words) == 0


@pytest.mark.parametrize("task", ["summarize", "extract"])
@pytest.mark.parametrize("words", [50, 300, 999, 1000, 2999, 3000, 7000])
def test_length_guard(task, words):
    allowed = allowed_ratio(task, words)
    for ratio, expected in ((allowed / 2, 1), (allowed, 1), (1.5 * allowed, 0.5), (2 * allowed, 0)):
        metrics = {**_perfect(), "compression_ratio": ratio}
        assert item_components(task, metrics, words) == pytest.approx((1, expected))
        assert item_score(task, metrics, words) == pytest.approx((45 + 20 * expected) / 65)


@pytest.mark.parametrize("task", ["summarize", "extract"])
@pytest.mark.parametrize("boundary", [200, 300, 600, 1000, 1500, 3000])
def test_allowed_word_count_is_continuous_and_non_decreasing(task, boundary):
    counts = [(n * allowed_ratio(task, n)) for n in (boundary - 1, boundary, boundary + 1)]
    assert counts[0] <= counts[1] <= counts[2]
    assert counts[2] - counts[0] < 2


def test_conciseness_cannot_reward_an_empty_or_unmeasured_answer():
    assert item_components("summarize", {**_perfect(), "key_facts_found": 0, "attributions_correct": 0}, 1000) == (0, 0)
    assert item_components("summarize", {**_perfect(), "compression_ratio": None}, 1000) == (1, 0)


def test_extraction_length_counts_values_only():
    empty = {"projects": [], "skills_technologies": [], "accomplishments": [], "people_roles": [], "tags": []}
    source = "one two three four"
    assert llm_metrics("extract", source, json.dumps(empty))["compression_ratio"] == 0
    assert llm_metrics("extract", source, json.dumps({**empty, "projects": ["one two"], "tags": ["three"]}))["compression_ratio"] == .75
    assert llm_metrics("extract", source, "invalid").get("compression_ratio") is None


@pytest.mark.parametrize(("words", "name"), [(0, "short"), (299, "short"), (300, "medium"), (999, "medium"),
                                            (1000, "long"), (2999, "long"), (3000, "xlong"), (7500, "xlong")])
def test_length_band_edges(words, name):
    assert length_band(words).name == name


def test_weighted_mean_and_paired_bootstrap():
    assert weighted_mean({}, {}) is None
    assert weighted_mean({"a": 1, "b": 0}, {"a": 1, "b": 6}) == 1 / 7
    assert paired_weighted_difference({"a": 1}, {"b": 0}, {}, {}) is None
    stats = paired_weighted_difference({"a": 1, "b": 0}, {"a": 0, "b": 0}, {"a": 1, "b": 6}, {"a": "short", "b": "long"})
    assert stats == {"mean": 1 / 7, "n": 2, "wins": 1, "losses": 0, "low": None, "high": None}
    candidate = {str(i): 0.7 for i in range(MIN_ITEMS_FOR_INTERVAL)}
    baseline = dict.fromkeys(candidate, 0.5)
    weights = {key: LENGTH_BANDS[int(key) % len(LENGTH_BANDS)].weight for key in candidate}
    strata = {key: LENGTH_BANDS[int(key) % len(LENGTH_BANDS)].name for key in candidate}
    stats = paired_weighted_difference(candidate, baseline, weights, strata)
    assert stats == paired_weighted_difference(candidate, baseline, weights, strata)
    assert stats["mean"] == pytest.approx(0.2) and stats["low"] > 0 and stats["high"] > 0


def _record(item, task="summarize", score=1.0, status="ok"):
    words = len(item.raw_transcript.split())
    return {"item_id": item.id, "source": item.raw_transcript, "task": task, "status": status, "output": "output",
            "performance": {}, "metrics": {"key_facts_found": score * 10, "key_facts_total": 10, "schema_valid": True,
                                            "compression_ratio": (2 - score) * allowed_ratio(task, words)}}


def test_aggregation_uses_fixture_lengths_task_means_and_zero_for_failures():
    short = JournalItem("short", "word " * 100, category="voice-note", difficulty="plain")
    long = JournalItem("long", "word " * 3200, category="meeting", difficulty="hard")
    removed = JournalItem("removed", "gone")
    rows = [_record(short), _record(short, "extract", status="error"), _record(long, score=0.25),
            _record(removed), {**_record(long, "extract"), "source": "old transcript"}]
    scores = collect_scores(rows, {item.id: item for item in (short, long)})
    summary = score_summary(scores)
    assert summary["overall"] == {"score": pytest.approx((0.5 + 6 * 0.25) / 7), "items": 2}
    assert summary["tasks"]["summarize"]["score"] == pytest.approx((1 + 6 * 0.25) / 7)
    assert summary["tasks"]["extract"] == {"score": 0, "items": 1}
    assert summary["bands"]["short"] == {"score": 0.5, "items": 1}
    assert (summary["ok"], summary["total"], summary["excluded"]) == (2, 3, 2)


def _table_rows(text, header_start):
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith(header_start))
    headers = [cell.strip() for cell in lines[start].strip("|").split("|")]
    rows = {}
    for line in lines[start + 2:]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        rows[cells[0]] = dict(zip(headers, cells, strict=True))
    return rows


def test_suite_tables_omit_best_for_unequal_coverage_and_exclude_stale_records(monkeypatch):
    item = JournalItem("one", "word " * 3200, category="meeting", difficulty="hard")
    other = replace(item, id="two")
    monkeypatch.setattr("msj_bench.suite_report.load_dataset", lambda _: (item, other))
    runs = [({"label": "reference-suite", "dataset": SUITE}, [_record(item)]),
            ({"label": "flawed-suite", "dataset": SUITE}, [_record(item, score=0.5), _record(other, score=0.5),
                                                            {**_record(other, "extract"), "source": "stale"}])]
    report = side_by_side(runs)
    suite = report.split("## Suite score\n")[1].split("\n## ")[0]
    rows = _table_rows(suite, "| Series | Overall | summarize |")
    assert rows["reference"]["Overall"] == "100.0" and rows["flawed"]["Overall"] == "50.0"
    paired = _table_rows(suite, "| Series | Overall | summarize | extract | long + xlong")
    assert float(paired["flawed"]["Overall"].split()[0]) == -50
    assert paired["flawed"]["extract"] == "-"


def test_suite_report_intervals_best_values_and_failed_items(monkeypatch):
    items = tuple(JournalItem(str(index), "word " * (400 if index % 2 else 3200), category="memo", difficulty="plain")
                  for index in range(MIN_ITEMS_FOR_INTERVAL))
    monkeypatch.setattr("msj_bench.suite_report.load_dataset", lambda _: items)
    runs = [({"label": "reference-suite", "dataset": SUITE}, [_record(item) for item in items]),
            ({"label": "flawed-suite", "dataset": SUITE}, [_record(item, score=0.5) for item in items])]
    report = side_by_side(runs)
    scores = _table_rows(report, "| Series | Overall | summarize |")
    assert scores["reference"]["Overall"] == "**100.0**"
    assert scores["flawed"]["Overall"] == "50.0"
    stats = _table_rows(report, "| Series | Overall | summarize | extract | long + xlong")["flawed"]["Overall"]
    mean, low, high = re.match(r"([-\d.]+) \[([-\d.]+), ([-\d.]+)\]", stats).groups()
    assert tuple(map(float, (mean, low, high))) == (-50, -50, -50)
    assert "*" in stats
    runs[1][1][0]["status"] = "error"
    scores = _table_rows(side_by_side(runs), "| Series | Overall | summarize |")
    assert scores["reference"]["Overall"] == "100.0"
    assert scores["flawed"]["OK/total item-tasks"] == f"{len(items) - 1}/{len(items)}"


def test_annotation_columns_pool_counts_and_are_optional():
    item = JournalItem("one", "source")
    first = _record(item)
    second = _record(replace(item, id="two"))
    first["metrics"].update(unfinished_claimed_count=2, unfinished_total=3, attributions_correct=1,
                            attributions_total=2, misattribution_count=1, inferred_value_mention_count=2, sections_labeled=True)
    second["metrics"].update(unfinished_claimed_count=1, unfinished_total=4, attributions_correct=3,
                             attributions_total=3, misattribution_count=0, inferred_value_mention_count=1, sections_labeled=False)
    for task in ("summarize", "extract"):
        rows = [{**record, "task": task} for record in (first, second)]
        table = _table_rows(side_by_side([({"label": "model", "dataset": "custom"}, rows)]), "| Series | OK/total")["model"]
        assert table["Unfinished stated as done (lower)"] == "0.429 (3/7)"
        assert table["Attributions right (higher)"] == "0.800 (4/5)"
        assert table["Misattributed (lower)"] == "1"
        assert table["Inferred values stated (lower)"] == "3"
        if task == "summarize":
            assert table["Labeled sections (higher)"] == "0.500"
        else:
            assert "Labeled sections (higher)" not in table
    table = _table_rows(side_by_side([({"label": "model", "dataset": "custom"}, [_record(item)])]), "| Series | OK/total")["model"]
    assert not {"Unfinished stated as done (lower)", "Attributions right (higher)", "Misattributed (lower)",
                "Inferred values stated (lower)", "Labeled sections (higher)"} & table.keys()


def test_stale_suite_records_do_not_prevent_writing_a_comparison(tmp_path, monkeypatch):
    item = JournalItem("one", "current source", category="voice-note", difficulty="plain")
    monkeypatch.setattr("msj_bench.suite_report.load_dataset", lambda _: (item,))
    monkeypatch.setattr("msj_bench.report.load_dataset", lambda _: (item,))
    directories = []
    for series, records in (("current", [_record(item)]),
                            ("stale", [_record(replace(item, raw_transcript="old source")),
                                       _record(replace(item, id="removed"), "extract")])):
        directory = tmp_path / series
        directory.mkdir()
        (directory / "summary.json").write_text(json.dumps({"label": series, "dataset": SUITE, "tasks": {}}))
        (directory / "results.jsonl").write_text("\n".join(map(json.dumps, records)) + "\n")
        directories.append(directory)
    out = tmp_path / "comparison"
    report = compare_runs(directories, out, rescore=False)
    table = _table_rows(report, "| Series | Overall | summarize |")
    assert table["current"]["Overall"] == "100.0" and table["stale"]["Overall"] == "-"
    with (out / "suite-scores.csv").open() as handle:
        rows = list(csv.DictReader(handle))
        assert len(rows) == 1 and rows[0]["series"] == "current"
    with (out / "ratings-summarize.csv").open() as handle:
        rows = list(csv.DictReader(handle))
        assert len(rows) == 1 and rows[0]["source"] == item.raw_transcript


def test_suite_rejects_other_tasks_before_requests(tmp_path, monkeypatch, capsys):
    def no_http(**kwargs):
        pytest.fail("suite task validation must precede requests")
    monkeypatch.setattr("msj_bench.run.httpx.Client", no_http)
    for task in ("cleanup", "review", "compile", "summarize,cleanup"):
        assert main(["llm", "--set", SUITE, "--tasks", task, "--label", "x", "--out-dir", str(tmp_path)]) == 1
        assert "summarize,extract" in capsys.readouterr().err


def test_mocked_suite_round(tmp_path, monkeypatch, capsys):
    # Keep the CLI round bounded as the committed suite grows to hundreds of long items.
    paths = [next(path for path in FIXTURES if path.parent.name == category) for category in ("voice-note", "meeting")]
    rows = []
    for path in paths:
        target = tmp_path / "fixtures" / "data" / SUITE / path.parent.name / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        rows.append(json.loads(path.read_text()))
    monkeypatch.setattr("msj_bench.datasets.BENCH_ROOT", tmp_path / "fixtures")
    real_client = httpx.Client
    runs = []
    summaries = {}
    for series in ("reference", "flawed"):
        def answer(request):
            if request.method == "GET":
                return httpx.Response(404)
            system, user = (message["content"] for message in json.loads(request.content)["messages"])
            row = next(row for row in rows if row["raw_transcript"] == json.loads(user)["source"])
            if system.startswith("Extract"):
                text = reference_extraction(row["reference_summary"], row["key_facts"])
                if series == "flawed":
                    value = json.loads(text)
                    value["accomplishments"] = [{"description": phrase, "metrics": []} for phrase in row["not_accomplished"]]
                    text = json.dumps(value)
            else:
                text = row["reference_summary"] if series == "reference" else row["raw_transcript"]
            return httpx.Response(200, json={"model": "fake", "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                                            "usage": {"prompt_tokens": 10, "completion_tokens": 10}})
        monkeypatch.setattr("msj_bench.run.httpx.Client", lambda **kwargs: real_client(transport=httpx.MockTransport(answer), **kwargs))
        out = tmp_path / series
        # Omitted --tasks must run only summarize and extract.
        assert main(["llm", "--set", SUITE, "--backend", "openai", "--label", f"{series}-suite", "--series", series, "--out-dir", str(out)]) == 0
        run = next(out.iterdir())
        runs.append(str(run))
        summary = json.loads((run / "summary.json").read_text())
        summaries[series] = summary
        assert summary["requested_tasks"] == ["summarize", "extract"]
        assert summary["suite_score"]["overall"]["items"] == len(rows)
        assert summary["suite_score"]["total"] == 2 * len(rows)
        assert "Suite score:" in capsys.readouterr().out
    out = tmp_path / "comparison"
    assert main(["report", *runs, "--out-dir", str(out), "--leak-judge", "procedural"]) == 0
    report = capsys.readouterr().out
    suite = report.split("## Suite score\n")[1].split("\n## ")[0]
    table = _table_rows(suite, "| Series | Overall | summarize |")
    assert float(table["reference"]["summarize"].strip("*")) == 100
    assert float(table["flawed"]["Overall"].strip("*")) < float(table["reference"]["Overall"].strip("*"))
    for series in summaries:
        assert table[series]["Overall"].strip("*") == f"{100 * summaries[series]['suite_score']['overall']['score']:.1f}"
    paired = _table_rows(suite, "| Series | Overall | summarize | extract | long + xlong")
    assert float(paired["flawed"]["Overall"].split()[0]) < 0
    assert len(_table_rows(suite, "| Band |")) == len(LENGTH_BANDS)
    assert _table_rows(suite, "| Series | voice-note |")
    assert _table_rows(suite, "| Series | plain |")
    directory = next(out.iterdir())
    csv_path = directory / "suite-scores.csv"
    with csv_path.open() as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == 2 * 2 * len(rows)
    assert csv_path.stat().st_mode & 0o777 == 0o600
    assert {row["band"] for row in csv_rows} == {length_band(len(row["raw_transcript"].split())).name for row in rows}
    items = {item.id: item for item in load_dataset(SUITE)}
    csv_scores = {(row["series"], row["item_id"], row["task"]): float(row["score"]) for row in csv_rows}
    for series, path in zip(summaries, map(Path, runs), strict=True):
        for record in map(json.loads, (path / "results.jsonl").read_text().splitlines()):
            assert csv_scores[series, record["item_id"], record["task"]] == item_score(record["task"], record["metrics"], len(items[record["item_id"]].raw_transcript.split()))
    # Stored metrics must drive both the section and its CSV, even if outputs could be re-scored differently.
    stored_dir = tmp_path / "stored"
    stored_dir.mkdir()
    for path in map(Path, runs):
        records = [json.loads(line) for line in (path / "results.jsonl").read_text().splitlines()]
        for record in records:
            record["metrics"] = {"key_facts_found": 0, "key_facts_total": 1, "schema_valid": True}
        (path / "results.jsonl").write_text("\n".join(map(json.dumps, records)) + "\n")
    stored = compare_runs(list(map(Path, runs)), stored_dir, rescore=False)
    table = _table_rows(stored, "| Series | Overall | summarize |")
    assert float(table["reference"]["Overall"].strip("*")) == 0
    with (stored_dir / "suite-scores.csv").open() as handle:
        assert all(float(row["score"]) == 0 for row in csv.DictReader(handle))


@pytest.mark.parametrize(("hard", "suite", "expected"), [
    ("0", "1", ["synthetic", "synthetic", "synthetic-long", "compile", "review-traps", SUITE]),
    ("1", "only", ["synthetic", SUITE]),
    ("only", "1", ["synthetic", "synthetic-hard", "synthetic-long-hard", "compile-hard", "review-traps-hard", SUITE]),
])
def test_round_script_suite_modes(tmp_path, hard, suite, expected):
    interpreter = tmp_path / "fake-python"
    interpreter.write_text('#!/usr/bin/env python3\nimport json, os, sys\nif sys.argv[1:3] != ["-m", "msj_bench"]: sys.exit(0)\nwith open(os.environ["ROUND_LOG"], "a") as handle:\n    handle.write(json.dumps(sys.argv[1:]) + "\\n")\n')
    interpreter.chmod(0o700)
    log = tmp_path / "requests.jsonl"
    env = {**os.environ, "OPENAI_API_KEY": "fake", "MSJ_BENCH_HARD": hard, "MSJ_BENCH_SUITE": suite,
           "MSJ_BENCH_MAX_TOKENS": "2048", "MSJ_BENCH_HARD_MAX_TOKENS": "8192",
           "MSJ_BENCH_SUITE_MAX_TOKENS": "16384", "MSJ_BENCH_PYTHON": str(interpreter), "ROUND_LOG": str(log)}
    env["MSJ_BENCH_SUITE_RESUME"] = str(tmp_path / "suite run")
    env |= {"MSJ_BENCH_CONCURRENCY": "128", "MSJ_BENCH_JSON_MODE": "prompt", "MSJ_BENCH_MODEL": "served"}
    result = subprocess.run(["bash", str(BENCH_ROOT / "scripts" / "model_round_openai.sh"), "series", "fake", "http://fake/v1"],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [call[call.index("--set") + 1] for call in calls] == [expected[0], "synthetic", *expected[1:]]
    assert calls[1][calls[1].index("--limit") + 1] == "3"
    assert all("--resume" not in call for call in calls[:-1])
    assert all(call[call.index("--json-mode") + 1] == "prompt" and call[call.index("--model") + 1] == "served" for call in calls)
    assert all("--concurrency" not in call for call in calls[:2])
    assert all(call[call.index("--concurrency") + 1] == "128" for call in calls[2:])
    last = calls[-1]
    for flag, value in (("--label", "series-suite"), ("--series", "series"), ("--tasks", "summarize,extract"), ("--max-tokens", "16384")):
        index = max(index for index, argument in enumerate(last) if argument == flag)
        assert last[index + 1] == value
    assert last[last.index("--resume") + 1] == env["MSJ_BENCH_SUITE_RESUME"]


def test_round_script_rejects_invalid_suite_mode():
    result = subprocess.run(["bash", str(BENCH_ROOT / "scripts" / "model_round_openai.sh"), "series", "fake", "http://fake/v1"],
                            env={**os.environ, "MSJ_BENCH_SUITE": "sometimes", "MSJ_BENCH_HARD": "0"}, capture_output=True, text=True)
    assert result.returncode == 2 and "MSJ_BENCH_SUITE" in result.stderr


@pytest.mark.parametrize("ask,suite,expected", [
    ("only", "1", [("ask", "smoke-series-ask"), ("ask", "acceptance-series-ask"), ("ask", "series-ask")]),
    ("1", "only", [("llm", "smoke-series"), ("ask", "smoke-series-ask"), ("llm", "acceptance-series"), ("ask", "acceptance-series-ask"), ("llm", "series-suite"), ("ask", "series-ask")]),
])
def test_round_script_ask_modes(tmp_path, ask, suite, expected):
    interpreter = tmp_path / "fake-python"
    interpreter.write_text('#!/usr/bin/env python3\nimport json, os, sys\nif sys.argv[1:3] != ["-m", "msj_bench"]: sys.exit(0)\nwith open(os.environ["ROUND_LOG"], "a") as handle:\n    handle.write(json.dumps(sys.argv[3:]) + "\\n")\n')
    interpreter.chmod(0o700)
    log = tmp_path / "requests.jsonl"
    env = {**os.environ, "OPENAI_API_KEY": "fake", "MSJ_BENCH_HARD": "0", "MSJ_BENCH_SUITE": suite, "MSJ_BENCH_ASK": ask,
           "MSJ_BENCH_MAX_TOKENS": "131072", "MSJ_BENCH_ASK_MAX_TOKENS": "65536", "MSJ_BENCH_ASK_RESUME": "ask run",
           "MSJ_BENCH_CONCURRENCY": "128", "MSJ_BENCH_JSON_MODE": "prompt", "MSJ_BENCH_STREAM": "1",
           "MSJ_BENCH_PYTHON": str(interpreter), "ROUND_LOG": str(log)}
    result = subprocess.run(["bash", str(BENCH_ROOT / "scripts" / "model_round_openai.sh"), "series", "fake", "http://fake/v1"],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(call[0], call[call.index("--label") + 1]) for call in calls] == expected
    asks = [parser().parse_args(call) for call in calls if call[0] == "ask"]  # every flag exists on the ask command
    assert [(a.max_tokens, a.concurrency, a.limit, a.resume) for a in asks] == [(65536, 1, 1, None), (65536, 1, 3, None), (65536, 128, None, Path("ask run"))]

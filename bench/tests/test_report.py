import csv
import json
import random

import pytest

from msj_bench.report import compare_runs, comparison_table, summarize, write_json, write_rating_sheets
from msj_bench.runpod_client import BenchmarkError


def record(item_id="one", output="candidate", source="shared source"):
    return {"item_id": item_id, "task": "cleanup", "source": source, "output": output,
            "status": "ok", "server_model": "private-model", "metrics": {"reference_wer": 0.1},
            "performance": {"wall_time_s": 2, "estimated_cost_usd": None}}


def test_anonymization_and_separate_key(tmp_path):
    runs = [({"label": f"secret-label-{i}", "run_id": f"run-{i}"},
             [record(output=f"output {i}"), record(item_id="two", output=f"second {i}")]) for i in range(3)]
    write_rating_sheets(runs, tmp_path, rng=random.Random(3))
    raw = (tmp_path / "ratings-cleanup.csv").read_text()
    assert "secret-label" not in raw and "private-model" not in raw and "run-0" not in raw
    rows = list(csv.DictReader(raw.splitlines()))
    keys = json.loads((tmp_path / "ratings-cleanup-key.json").read_text())
    assert len(rows) == len(keys) == 6
    assert len({row["anonymous_id"] for row in rows}) == 6
    aliases = {key["anonymous_id"]: key for key in keys}
    for row in rows:
        assert row["anonymous_id"] in aliases
        assert row["faithfulness_1_5"] == row["fluency_1_5"] == row["usefulness_1_5"] == ""
    assert {key["label"] for key in keys} == {f"secret-label-{i}" for i in range(3)}


def test_aggregation_errors_and_missing_cost(tmp_path):
    records = [record(), {"task": "cleanup", "item_id": "bad", "status": "error", "source": "other", "error": "failed"}]
    summary = summarize(records, {"label": "A|B", "run_id": "run"})
    task = summary["tasks"]["cleanup"]
    assert task["items"] == 2 and task["failures"] == 1
    assert task["estimated_cost_usd_total"] is None
    assert task["means"]["wall_time_s"] == 2
    assert "A\\|B" in comparison_table([summary])
    run = tmp_path / "input"
    run.mkdir()
    write_json(run / "summary.json", summary)
    _written = (run / "results.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    out = tmp_path / "comparison"
    table = compare_runs([run], out)
    assert "1/2" in table
    assert (out / "ratings-cleanup.csv").is_file()
    with pytest.raises(BenchmarkError, match="only once"):
        compare_runs([run, run], out)


def test_reject_mismatched_sources(tmp_path):
    with pytest.raises(BenchmarkError, match="different source"):
        write_rating_sheets([({"label": "a"}, [record()]), ({"label": "b"}, [record(source="changed")])], tmp_path)


def test_failed_task_still_has_an_empty_sheet(tmp_path):
    write_rating_sheets([({"label": "a", "requested_tasks": ["cleanup"]}, [])], tmp_path)
    with (tmp_path / "ratings-cleanup.csv").open() as handle:
        assert list(csv.DictReader(handle)) == []
    assert json.loads((tmp_path / "ratings-cleanup-key.json").read_text()) == []


def _run(series, dataset, task, rows, **meta):
    """rows: item id -> (output, metrics)."""
    records = [{"item_id": item, "task": task, "source": f"source {item}", "output": output, "status": "ok",
                "server_model": f"{series}.gguf", "metrics": metrics,
                "performance": {"wall_time_s": 1.0, "completion_tokens": 10, "truncated": False}}
               for item, (output, metrics) in rows.items()]
    return ({"label": f"{series}-{dataset}", "series": series, "run_id": f"run-{series}-{dataset}-{task}", "dataset": dataset,
             "requested_tasks": [task], "server_models": [f"{series}.gguf"], "prompt_sha256": {task: "p1"}, **meta}, records)


def _facts(found, total=10):
    return {"key_facts_found": found, "key_facts_total": total, "key_fact_recall": found / total, "hallucination_flag_count": 0}


def test_side_by_side_groups_series_marks_best_and_reports_paired_differences():
    from msj_bench.report import side_by_side
    items = [f"i{n}" for n in range(8)]
    base = _run("gemma-q4", "synthetic", "summarize", {i: ("same", _facts(8)) for i in items})
    better = _run("gemma-q8", "synthetic", "summarize", {i: ("same" if i == "i0" else "other", _facts(8 if i == "i0" else 10)) for i in items})
    compile_base = _run("gemma-q4", "compile", "compile", {"c1": ("x", {**_facts(5), "not_accomplished_leaks": 1, "not_accomplished_total": 5})})
    compile_other = _run("gemma-q8", "compile", "compile", {"c1": ("y", {**_facts(5), "not_accomplished_leaks": 0, "not_accomplished_total": 5})},
                         prompt_sha256={"compile": "p2"})
    text = side_by_side([base, better, compile_base, compile_other])
    assert text.count("## ") == 3 and "## summarize - synthetic (8 items)" in text and "## compile - compile (1 items)" in text
    summarize, compiled = text.split("## summarize")[1], text.split("## compile - compile")[1].split("## summarize")[0]
    assert "**0.975 (78/80)**" in summarize and "| 0.800 (64/80) |" in summarize and "| 1/8 |" in summarize
    assert "+0.175 [" in summarize and "*; better on 7, worse on 0 of 8" in summarize
    assert "**0.000 (0/5)**" in compiled and "too few items for an interval" in compiled
    assert "0.500 (5/10)" in compiled and "**0.500 (5/10)**" not in compiled  # a tie is not a best
    assert "different prompt versions" in text
    reversed_baseline = side_by_side([base, better], baseline="gemma-q8")
    assert "-0.175 [" in reversed_baseline
    with pytest.raises(BenchmarkError, match="two runs"):
        side_by_side([base, base])
    with pytest.raises(BenchmarkError, match="--baseline"):
        side_by_side([base], baseline="missing")


def test_paired_difference_interval_covers_zero_for_noise():
    from msj_bench.report import paired_difference
    noisy = paired_difference({f"i{n}": (0.1 if n % 2 else -0.1) for n in range(12)}, {f"i{n}": 0.0 for n in range(12)})
    assert noisy["low"] < 0 < noisy["high"] and (noisy["wins"], noisy["losses"], noisy["n"]) == (6, 6, 12)
    assert paired_difference({"a": 1.0}, {"b": 1.0}) is None
    assert paired_difference({"a": 1.0, "b": 2.0}, {"a": 0.0, "b": 0.0})["low"] is None


def test_report_rescores_stored_outputs_with_current_metrics(tmp_path):
    from msj_bench.datasets import load_dataset
    item = load_dataset("synthetic")[2]
    assert item.superseded_values == ("12 cm",)
    stale = {"key_fact_recall": 0.0, "missing_key_facts": ["everything"]}
    summary, records = _run("old", "synthetic", "summarize", {item.id: (item.reference_cleaned, stale), "gone": ("text", stale)})
    records[0]["source"] = item.raw_transcript
    run = tmp_path / "old"
    run.mkdir()
    write_json(run / "summary.json", {**summary, "tasks": {}})
    _written = (run / "results.jsonl").write_text("\n".join(json.dumps(r) for r in records))
    text = compare_runs([run], tmp_path / "cmp")
    assert f"({len(item.key_facts)}/{len(item.key_facts)})" in text and "1 record(s) keep stored metrics" in text
    assert "keep stored metrics" not in compare_runs([run], tmp_path / "cmp2", rescore=False)


def test_rescoring_leaves_star_fragments_out_of_stored_extractions(empty_extraction):
    from msj_bench.datasets import load_dataset
    from msj_bench.report import rescore_run, without_unscored_fields
    item = load_dataset("synthetic")[2]
    current = {**empty_extraction, "tags": list(item.key_facts)}
    fragment = {"situation": "An invented 999 cm shelf", "task": "", "action": "", "result": ""}
    summary, records = _run("old", "synthetic", "extract", {item.id: (json.dumps({**current, "star_fragments": [fragment]}), {})})
    records[0]["source"] = item.raw_transcript
    metrics = rescore_run(summary, records)[0][0]["metrics"]
    assert metrics["schema_valid"] and metrics["key_fact_recall"] == 1 and metrics["ungrounded_field_count"] == 0
    assert all(without_unscored_fields(text) == text for text in ("not JSON", "[]", json.dumps(current)))


def test_failed_items_block_best_marks_and_count_as_zero_recall():
    from msj_bench.report import side_by_side
    items = [f"i{n}" for n in range(8)]
    full = _run("a", "synthetic", "summarize", {i: ("x", _facts(8)) for i in items})
    partial = _run("b", "synthetic", "summarize", {i: ("y", _facts(10)) for i in items})
    for record in partial[1][:2]:
        record.update(status="error", error="request failed", failure_metrics={"key_fact_recall": 0.0})
        del record["output"], record["metrics"]
    text = side_by_side([full, partial])
    assert "| 6/8 |" in text and "**" not in text
    assert "failed items (b 2)" in text and "better on 6, worse on 2 of 8" in text and "-0.050 [" in text
    assert "**1.000 (80/80)**" in side_by_side([full, _run("c", "synthetic", "summarize", {i: ("y", _facts(10)) for i in items})])


def test_speed_columns_are_not_mixed_and_decode_rate_needs_every_series():
    from msj_bench.report import side_by_side
    timed = _run("timed", "synthetic", "summarize", {"i0": ("x", _facts(8))})
    untimed = _run("untimed", "synthetic", "summarize", {"i0": ("y", _facts(8))})
    timed[1][0]["performance"].update(decode_tokens_per_s=200.0, tokens_per_s=150.0)
    untimed[1][0]["performance"].update(tokens_per_s=40.0)
    text = side_by_side([timed, untimed])
    assert "Decode tok/s, server timings" in text and "Tok/s, tokens over request time" in text
    assert "| 200.000 | 150.000 |" in text and "| - | 40.000 |" in text and "**200.000**" not in text


def test_rescore_keeps_stored_review_metrics_when_the_candidate_changed(tmp_path):
    from msj_bench.datasets import load_dataset
    from msj_bench.report import rescore_run
    item = load_dataset("review-traps")[1]
    stored = {"seeded_error_recall": 0.5, "seeded_errors_detected": 1, "seeded_errors_total": 2}
    def run(candidate):
        summary, records = _run("old", "review-traps", "review", {item.id: ('{"unsupported_claims": []}', dict(stored))})
        records[0].update(source=item.raw_transcript, review_candidate=candidate)
        return summary, records
    same, note = rescore_run(*run(item.reference_cleaned))
    assert note is None and same[0]["metrics"]["seeded_errors_detected"] == 0
    changed, note = rescore_run(*run(item.reference_cleaned + " Extra sentence."))
    assert changed[0]["metrics"]["seeded_errors_detected"] == 1 and "reviewed candidate differs" in note
    failed = run(item.reference_cleaned)
    failed[1][0].update(status="error")
    rescored, _ = rescore_run(*failed)
    assert rescored[0]["failure_metrics"]["seeded_error_recall"] == 0


def test_sampling_is_shown_per_series_and_differences_are_flagged():
    from msj_bench.report import side_by_side
    rows = {"i1": ("same", _facts(8))}
    greedy = _run("a", "synthetic", "summarize", rows)
    explicit_greedy = _run("b", "synthetic", "summarize", rows, sampling={"temperature": 0.0})
    assert "different sampling" not in side_by_side([greedy, explicit_greedy])
    sampled = _run("c", "synthetic", "summarize", rows, sampling={"temperature": 1.0, "top_p": 0.95, "top_k": 64})
    text = side_by_side([greedy, sampled])
    assert "| greedy |" in text and "temperature=1, top_k=64, top_p=0.95" in text
    assert "different sampling settings (a: greedy, c: temperature=1, top_k=64, top_p=0.95)" in text


def stored_run(tmp_path, name, version, series=None):
    summary = {"label": name, "run_id": name, "dataset": "synthetic", "requested_tasks": ["cleanup"],
               "tasks": {"cleanup": {}}, "metrics_version": version}
    if series:
        summary["series"] = series
    run = tmp_path / name
    run.mkdir()
    write_json(run / "summary.json", summary)
    _written = (run / "results.jsonl").write_text(json.dumps(record()))
    return run


def test_stored_metrics_of_different_versions_are_refused_unless_allowed(tmp_path):
    old, new = stored_run(tmp_path, "old-run", 4), stored_run(tmp_path, "new-run", 5)
    with pytest.raises(BenchmarkError, match=r"old-run.*new-run|metrics version 4: old-run.*metrics version 5: new-run"):
        compare_runs([old, new], tmp_path / "refused", rescore=False)
    assert not (tmp_path / "refused").exists()
    table = compare_runs([old, new], tmp_path / "allowed", rescore=False, allow_mixed_metrics=True)
    assert "WARNING mixed metrics versions" in table and "Stored metrics versions 4, 5." in table
    same = compare_runs([stored_run(tmp_path, "a", 5), stored_run(tmp_path, "b", 5)], tmp_path / "same", rescore=False)
    assert "Stored metrics version 5." in same and "WARNING" not in same


def test_a_duplicate_series_or_unknown_baseline_fails_before_the_judge_runs(tmp_path):
    from msj_bench.leak_judge import JudgeCache, LeakJudge

    def refuse():
        raise AssertionError("the judge must not be reached")
    judge = LeakJudge(JudgeCache(tmp_path / "cache"), client_factory=refuse)
    summary = {"label": "m-compile", "run_id": "r", "dataset": "compile", "requested_tasks": ["compile"], "tasks": {"compile": {}}}
    runs = []
    for name in ("one", "two"):
        run = tmp_path / name
        run.mkdir()
        write_json(run / "summary.json", {**summary, "label": f"m-{name}", "series": "m"})
        _written = (run / "results.jsonl").write_text(json.dumps({**record(), "task": "compile"}))
        runs.append(run)
    with pytest.raises(BenchmarkError, match="two runs"):
        compare_runs(runs, tmp_path / "out", rescore=False, leak_judge="both", judge=judge)
    with pytest.raises(BenchmarkError, match="--baseline"):
        compare_runs(runs[:1], tmp_path / "out2", rescore=False, baseline="nope", leak_judge="both", judge=judge)

"""Offline and mocked rubric comparisons of complete Ask transcripts."""

import csv
import json
from pathlib import Path
from typing import Any

import pytest

from ask_helpers import mini_world
from ask_report_helpers import FakeClient, judge_reply, judgeable_mini, make_run, no_client, rubric_reply
from msj_bench.ask_judge import AskJudge
from msj_bench.ask_report import BOOTSTRAP_RESAMPLES, compare_runs, paired_difference
from msj_bench.leak_judge import JudgeCache
from msj_bench.report import compare_runs as report, write_json
from msj_bench.run import main
from msj_bench.runpod_client import BenchmarkError


def edit_metadata(run: Path, **changes: Any) -> None:
    path = run / "run.json"
    write_json(path, {**json.loads(path.read_text()), **changes})


def edit_records(run: Path, action: Any) -> None:
    path = run / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    action(rows)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_procedural_report_tables_paired_csv_and_permissions(tmp_path: Path, monkeypatch: Any) -> None:
    good = make_run(tmp_path / "good", "good")
    bad = make_run(tmp_path / "bad", "bad", careless=True)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("msj_bench.ask_judge.ask_client", no_client)
    text = report([good, bad], tmp_path / "report", ask_judge="procedural")
    assert text == (tmp_path / "report" / "comparison.md").read_text()
    assert all(heading in text for heading in ("## Score", "## Scores by difficulty", "## Scores by world", "## Behavior",
                                              "## Paired differences from good", "## Per archetype", "## Comparability notes"))
    assert "**100.00**" in text and "too few cases for an interval" in text
    assert "ctx-rejected-proposal" in text and "Brief words/answer" in text and "Evidence context" in text
    assert "| bad | Offline | Overall | 6 | -" in text and "] *" in text
    assert "Must held/total" not in text
    rows = list(csv.DictReader((tmp_path / "report" / "ask-scores.csv").open()))
    assert len(rows) == 14 and {r["series"] for r in rows} == {"good", "bad"}
    assert all(r["offline_score"] == "1.0" for r in rows if r["series"] == "good")
    assert all(r["judged_score"] == "" for r in rows)
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in (tmp_path / "report").iterdir())
    assert not (tmp_path / "report" / "ask-judge-verdicts.jsonl").exists()


def test_llm_report_second_run_cached_and_usage_files(tmp_path: Path, monkeypatch: Any) -> None:
    judgeable_mini(monkeypatch)
    run = make_run(tmp_path / "run", "reference", dataset="ask-suite")
    client = FakeClient(rubric_reply)
    cache = JudgeCache(tmp_path / "cache")
    judge = AskJudge(cache, client_factory=lambda: client)
    text = report([run], tmp_path / "first", judge=judge)
    assert len(client.calls) == 7 and "100.00 / 100.00" in text
    assert all(k in text for k in ("Must held/total", "Nice held/total", "Must_not held", "Unsupported", "Turns unjudged"))
    verdicts = [json.loads(line) for line in (tmp_path / "first" / "ask-judge-verdicts.jsonl").read_text().splitlines()]
    assert len(verdicts) == 7 and verdicts[0]["origin"] == "live"
    assert {"series", "run", "case", "turn", "items", "unsupported", "usage"} <= verdicts[0].keys()
    assert {"kind", "text", "holds", "quote", "reason"} <= verdicts[0]["items"][0].keys()
    first = json.loads((tmp_path / "first" / "ask-judge-summary.json").read_text())
    assert first["turns_unjudged"] == 0 and first["live_cost_usd"] > 0 and first["answered_live"] == 7
    second_text = report([run], tmp_path / "second", judge=AskJudge(cache, client_factory=no_client))
    second = json.loads((tmp_path / "second" / "ask-judge-summary.json").read_text())
    assert second["answered_from_cache"] == 7 and second["live_cost_usd"] == 0
    assert second["cached_verdicts_original_usage"] == first["live_usage"]
    assert "100.00 / 100.00" in second_text
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in (tmp_path / "second").iterdir())


def test_private_set_is_never_sent(tmp_path: Path) -> None:
    run = make_run(tmp_path / "private", "private")
    text = report([run], tmp_path / "report", judge=AskJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client))
    assert "never sent to the hosted judge" in text and "7 turn(s) unjudged" in text
    assert "- / 100.00" in text
    rows = list(csv.DictReader((tmp_path / "report" / "ask-scores.csv").open()))
    assert all(row["judged_score"] == "" for row in rows)


def test_changed_fingerprint_omitted_even_with_stored_metrics(tmp_path: Path, monkeypatch: Any) -> None:
    judgeable_mini(monkeypatch)
    run = make_run(tmp_path / "run", "reference", dataset="ask-suite")
    edit_records(run, lambda rows: rows[0].update(case_fingerprint="changed"))
    client = FakeClient(rubric_reply)
    text = compare_runs([run], tmp_path / "report", rescore=False,
                        judge=AskJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client))
    assert "1 case(s) of reference left out: the case or its world's notes changed since the run" in text
    assert len(client.calls) == 6
    rows = list(csv.DictReader((tmp_path / "report" / "ask-scores.csv").open()))
    assert len(rows) == 6 and all(row["case"] != "mn-abs-p-01" for row in rows)


def test_rescore_default_and_stored_metrics(tmp_path: Path) -> None:
    run = make_run(tmp_path / "run", "reference")

    def old(rows: list[dict[str, Any]]) -> None:
        for record in rows:
            record["score"] = 0.25
            for turn in record["turns"]:
                turn["score"] = turn["metrics"]["score"] = 0.25

    edit_records(run, old)
    assert "100.00" in compare_runs([run], tmp_path / "new", ask_judge="procedural")
    stored = compare_runs([run], tmp_path / "stored", ask_judge="procedural", rescore=False)
    assert "25.00" in stored and "Stored metrics were used" in stored


def test_failed_and_empty_turns_use_no_client(tmp_path: Path, monkeypatch: Any) -> None:
    judgeable_mini(monkeypatch)
    failed = make_run(tmp_path / "failed", "failed", failed=True, dataset="ask-suite")
    text = compare_runs([failed], tmp_path / "out", judge=AskJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client))
    assert "6 failed case(s)" in text and "0.00 / 0.00" in text and "**" not in text
    summary = json.loads((tmp_path / "out" / "ask-judge-summary.json").read_text())
    assert summary["turns_deterministic"] == 7 and summary["turns_unjudged"] == 0
    assert summary["turns_requested"] == 0
    empty = make_run(tmp_path / "empty", "empty", dataset="ask-suite")

    def blank(rows: list[dict[str, Any]]) -> None:
        for record in rows:
            for turn in record["turns"]:
                turn["answer"] = ""

    edit_records(empty, blank)
    compare_runs([empty], tmp_path / "empty-out", judge=AskJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client))
    rows = list(csv.DictReader((tmp_path / "empty-out" / "ask-scores.csv").open()))
    assert all(row["must_held"] == row["must_not_held"] == "0" and row["judged_score"] != "" for row in rows)


def test_unjudged_is_missing_not_substituted_or_bold(tmp_path: Path, monkeypatch: Any) -> None:
    judgeable_mini(monkeypatch)
    run = make_run(tmp_path / "run", "reference", dataset="ask-suite")
    client = FakeClient(lambda _: judge_reply({"items": [], "unsupported": []}))
    text = compare_runs([run], tmp_path / "report", judge=AskJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client))
    assert len(client.calls) == 14 and "7 turn(s) unjudged" in text and "- / 100.00" in text
    summary = json.loads((tmp_path / "report" / "ask-judge-summary.json").read_text())
    assert len(summary["errors"]) == 7 and summary["turns_judged"] == 0 and summary["live_cost_usd"] > 0
    assert not (tmp_path / "report" / "ask-judge-verdicts.jsonl").read_text()


def test_series_disjoint_runs_and_overlap_refused_before_judging(tmp_path: Path) -> None:
    cases = mini_world().cases
    first = make_run(tmp_path / "a", "model", cases=cases[:3])
    second = make_run(tmp_path / "b", "model", cases=cases[3:])
    text = compare_runs([first, second], tmp_path / "report", ask_judge="procedural")
    assert text.count("| model | 100.00 |") >= 1
    duplicate = make_run(tmp_path / "c", "model", cases=cases[:1])
    with pytest.raises(BenchmarkError, match="more than once"):
        compare_runs([first, duplicate], tmp_path / "invalid", judge=AskJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client))
    with pytest.raises(BenchmarkError, match="--baseline"):
        compare_runs([first], tmp_path / "invalid", baseline="missing", ask_judge="procedural")
    with pytest.raises(BenchmarkError, match="only once"):
        compare_runs([first, first], tmp_path / "invalid", ask_judge="procedural")


def test_comparability_notes_and_no_bold_for_unequal_cases(tmp_path: Path) -> None:
    a = make_run(tmp_path / "a", "a")
    b = make_run(tmp_path / "b", "b", cases=mini_world().cases[:3], careless=True)
    edit_metadata(b, prompt_sha256="other", schema_sha256="other", ask_index_version=99, ask_metrics_version=99,
                  max_tokens=1024, max_steps=6)
    text = compare_runs([a, b], tmp_path / "report", ask_judge="procedural")
    assert "different case sets" in text and "**" not in text
    for field in ("prompts", "tool schemas", "index versions", "Ask metrics versions", "token caps", "max_steps"):
        assert f"different {field}" in text
    with pytest.raises(BenchmarkError, match="different metrics versions"):
        compare_runs([a, b], tmp_path / "stored", ask_judge="procedural", rescore=False)
    text = compare_runs([a, b], tmp_path / "mixed", ask_judge="procedural", rescore=False, allow_mixed_metrics=True)
    assert "different Ask metrics versions" in text


def test_stratified_paired_difference_category_mix_and_small_samples() -> None:
    assert BOOTSTRAP_RESAMPLES == 10_000
    candidate = {str(i): 1.0 if i < 5 else 0.0 for i in range(6)}
    baseline = {str(i): 0.0 for i in range(6)}
    categories = {str(i): "many" if i < 5 else "one" for i in range(6)}
    result = paired_difference(candidate, baseline, categories)
    assert result == {"n": 6, "mean": 0.5, "wins": 5, "losses": 0, "low": 0.5, "high": 0.5}
    assert paired_difference(candidate, baseline, categories) == result
    small = paired_difference({"0": 1}, baseline, categories)
    assert small["low"] is small["high"] is None
    assert paired_difference({"missing": 0}, baseline, categories) is None


def test_cli_procedural_and_mixed_run_refused(tmp_path: Path, capsys: Any, monkeypatch: Any) -> None:
    run = make_run(tmp_path / "ask", "reference")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert main(["report", str(run), "--ask-judge", "procedural", "--out-dir", str(tmp_path / "out")]) == 0
    assert "# Ask comparison" in capsys.readouterr().out
    other = tmp_path / "other"
    other.mkdir()
    write_json(other / "run.json", {"label": "other"})
    with pytest.raises(BenchmarkError, match="separately"):
        report([run, other], tmp_path / "mixed", ask_judge="procedural")
    assert main(["report", str(run), str(other), "--out-dir", str(tmp_path / "out")]) == 1
    assert "separately" in capsys.readouterr().err
    assert main(["report", str(run), "--ask-judge", "procedural", "--fresh-judge", "--out-dir", str(tmp_path / "out")]) == 1
    assert "--ask-judge llm" in capsys.readouterr().err


def test_malformed_replay_is_actionable_and_private(tmp_path: Path) -> None:
    run = make_run(tmp_path / "run", "reference")
    edit_records(run, lambda rows: rows[0].update(messages=[]))
    with pytest.raises(BenchmarkError, match="cannot replay the stored transcript") as caught:
        compare_runs([run], tmp_path / "out", ask_judge="procedural")
    assert "price" not in str(caught.value)


def test_two_judged_series_and_explicit_baseline(tmp_path: Path, monkeypatch: Any) -> None:
    judgeable_mini(monkeypatch)
    good = make_run(tmp_path / "good", "good", dataset="ask-suite")
    bad = make_run(tmp_path / "bad", "bad", careless=True, dataset="ask-suite")
    reference_answers = {t.reference_answer for c in mini_world().cases for t in c.turns}

    def fake(request: Any) -> Any:
        content = "\n".join(b["text"] for b in request["messages"][0]["content"])
        answer = content.split("<answer>\n")[1].split("\n</answer>")[0]
        response = rubric_reply(request)
        body = json.loads(response.content[0].text)
        for item in body["items"]:
            item["holds"] = answer in reference_answers
        return judge_reply(body)

    client = FakeClient(fake)
    text = compare_runs([good, bad], tmp_path / "out", baseline="bad",
                        judge=AskJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client))
    assert "Baseline: bad" in text and "| good | Judged | Overall | 6 | +" in text
    rows = list(csv.DictReader((tmp_path / "out" / "ask-scores.csv").open()))
    assert all(r["judged_score"] == "1.0" and r["must_held"] == "1" for r in rows if r["series"] == "good")
    assert all(r["must_held"] == "0" for r in rows if r["series"] == "bad")

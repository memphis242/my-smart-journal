import json
from types import SimpleNamespace

import pytest

from ask_report_helpers import FakeClient, judgeable_mini, make_run, rubric_reply
from ask_helpers import MINI
from msj_bench import composite as c
from msj_bench.ask_data import load_set
from msj_bench.runpod_client import BenchmarkError


def test_gate_is_per_task_and_efficiency_requires_complete_usage():
    good = c.Components(1, 1, 1, 1)
    rounds = [dict.fromkeys(c.TASKS, good) for _ in range(5)]
    assert c.model_result(rounds, .8, True)["score"] == 100
    assert c.model_result(rounds, .8, False)["score"] is None
    for r in rounds:
        r["extract"] = c.Components(.79, 1, 1)
    assert c.model_result(rounds, .8, True)["score"] is None
    assert c.model_result(rounds, .79, True)["score"] == pytest.approx(96.85)
    rounds[0]["ask"] = c.Components(1, 1, None, 1)
    assert c.model_result(rounds, .79, True)["score"] is None
    call = {"performance": {"completion_tokens": 1024, "reasoning_tokens": 500}}
    assert c.efficiency([call, call]) == .5
    assert c.efficiency([call, {}]) is None


def test_balanced_categories_and_incomplete_verdict():
    def case(category, fidelity):
        return {"category": category, "case_id": category, "turns": [{
            "status": "ok", "answer": "x", "model_calls": [{"performance": {"completion_tokens": 2048}}],
            "metrics": {"fidelity": fidelity, "agentic": 1, "conciseness": .5}}]}
    cases = [case("a", 1), case("a", 1), case("b", 0)]
    assert c.ask_scores(cases, False) == c.Components(.5, .5, .5, 1)
    with pytest.raises(BenchmarkError, match="verdict"):
        c.ask_scores(cases, True)


def test_five_round_report_with_local_judge_double(tmp_path, monkeypatch):
    judgeable_mini(monkeypatch)
    monkeypatch.setattr(c, "load_set", lambda: load_set(MINI))
    item = SimpleNamespace(id="one", raw_transcript="source words")
    monkeypatch.setattr(c, "load_dataset", lambda _: [item])
    paths = []
    for n in range(1, 6):
        ask = make_run(tmp_path / f"ask-{n}", "local", dataset="ask-suite")
        meta = json.loads((ask / "run.json").read_text())
        meta.update(metrics_version=c.METRICS_VERSION, repetition=n)
        (ask / "run.json").write_text(json.dumps(meta))
        records = [json.loads(line) for line in (ask / "results.jsonl").read_text().splitlines()]
        for record in records:
            for turn in record["turns"]:
                for call in turn["model_calls"]:
                    call["performance"]["completion_tokens"] = 100
        (ask / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
        suite = tmp_path / f"suite-{n}"
        suite.mkdir()
        meta.update(dataset=c.SUITE, run_id=suite.name, tasks={})
        for file in ("run.json", "summary.json"):
            (suite / file).write_text(json.dumps(meta))
        row = dict(item_id=item.id, source=item.raw_transcript, status="ok", output="source",
                   metrics=dict(schema_valid=True, key_facts_found=1, key_facts_total=1, compression_ratio=.5),
                   performance=dict(completion_tokens=n*200))
        (suite / "results.jsonl").write_text("".join(json.dumps(dict(row, task=t))+"\n" for t in c.SUITE_TASKS))
        paths.extend([ask, suite])
    with pytest.raises(BenchmarkError, match="missing repetitions"):
        c.inventory(paths[:-1])
    with pytest.raises(BenchmarkError, match="duplicate"):
        c.inventory(paths + paths[:1])
    out = tmp_path / "report"
    c.main(["--out-dir", str(out), *map(str, paths)])
    preview = json.loads((out / "composite.json").read_text())
    assert preview["minimum_fidelity"] == .60
    assert preview["models"]["local"]["score"] is None
    def reply(request):
        response = rubric_reply(request)
        response.model = request["model"]
        return response

    client = FakeClient(reply)
    factory = c.AskJudge
    monkeypatch.setattr(c, "AskJudge", lambda *a, **kw: factory(*a, client_factory=lambda: client, **kw))
    args = ["--judge", "--judge-cache-dir", str(tmp_path / "cache"), "--out-dir", str(out),
            "--minimum-fidelity", ".01", *map(str, paths)]
    c.main([*args, "--judge-model", "claude-haiku-5-5", "--judge-effort", "medium"])
    graded = json.loads((out / "composite.json").read_text())
    assert graded["judge"] == "claude-haiku-5-5" and graded["judge_effort"] == "medium"
    assert client.calls[0]["output_config"]["effort"] == "medium"
    result = graded["models"]["local"]
    assert client.calls and result["score"] > 0 and result["round_sd"] > 0
    assert len(result["round_scores"]) == 5
    count = len(client.calls)
    c.main(args)
    assert len(client.calls) > count
    assert client.calls[-1]["model"] == "claude-opus-5-5"
    assert client.calls[-1]["output_config"]["effort"] == "low"


def test_semantic_scores_replace_lexical_matches_and_keep_failed_answers():
    item = SimpleNamespace(raw_transcript="one two three")
    records = [dict(item_id="one", task=t, source=item.raw_transcript, status="ok", output="different",
                    metrics=dict(key_facts_found=0, key_facts_total=1, compression_ratio=.3),
                    performance=dict(completion_tokens=2048)) for t in c.SUITE_TASKS]
    records[1]["status"] = "error"
    with pytest.raises(BenchmarkError, match="semantic verdict"):
        c.suite_scores(records, {"one": item}, {})
    parts = c.suite_scores(records, {"one": item}, {("one", "summarize"): .9})
    assert parts["summarize"] == c.Components(.9, 1, .5)
    assert parts["extract"] == c.Components(0, 0, 0)


def test_default_floor_includes_sixty_percent():
    rounds = [dict.fromkeys(c.TASKS, c.Components(.6, 1, .5, 1)) for _ in range(5)]
    assert c.model_result(rounds, c.MIN_FIDELITY, True)["score"] == pytest.approx(74.5)
    rounds[0]["summarize"] = c.Components(.599, 1, .5)
    result = c.model_result(rounds, c.MIN_FIDELITY, True)
    assert result["score"] is None and result["ask_score"] is None

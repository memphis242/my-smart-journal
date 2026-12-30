"""Semantic suite judging, validation and privacy, without network access."""

from dataclasses import replace
import json

import pytest

from ask_report_helpers import FakeClient, judge_reply, no_client
from msj_bench.datasets import SUITE, load_dataset
from msj_bench.leak_judge import JudgeCache, JudgeReplyError
from msj_bench.runpod_client import BenchmarkError
from msj_bench.suite_judge import SuiteJudge, build_request, facts_for, judge_suite, validate_verdicts


@pytest.fixture(scope="module")
def fixture():
    item = next(item for item in load_dataset(SUITE) if item.key_facts)
    record = {"item_id": item.id, "task": "summarize", "source": item.raw_transcript, "status": "ok",
              "output": "A fictional candidate answer.", "metrics": {}}
    return item, record


def response(item, *, quote="fictional candidate", present=True):
    return {"facts": [{"index": n, "present": present, "quote": quote if present else "", "reason": "Reason"}
                       for n in range(1, len(facts_for(item)) + 1)], "unsupported": []}


def test_blind_request_and_quote_validation(fixture):
    item, record = fixture
    request = build_request(item, "summarize", record["output"])
    blocks = request.request["messages"][0]["content"]
    prefix = json.loads(blocks[0]["text"])
    assert prefix["source"] == item.raw_transcript
    assert json.loads(blocks[1]["text"])["answer"] == record["output"]
    assert item.id not in json.dumps(request.request)
    assert validate_verdicts(response(item), item, request.candidate).fidelity == 1
    bad = response(item, quote="absent")
    with pytest.raises(JudgeReplyError, match="quote"):
        validate_verdicts(bad, item, request.candidate)
    bad = response(item)
    bad["facts"].pop()
    with pytest.raises(JudgeReplyError, match="exactly"):
        validate_verdicts(bad, item, request.candidate)
    bad = response(item)
    bad["unsupported"] = [{"quote": "fictional candidate", "reason": "unsupported"}]
    verdicts = validate_verdicts(bad, item, request.candidate)
    assert verdicts.fidelity == pytest.approx(len(facts_for(item)) / (len(facts_for(item)) + 3))


def test_cache_retries_and_private_verdict_artifact(fixture, tmp_path):
    item, record = fixture
    bad = response(item, quote="missing")
    client = FakeClient([judge_reply(bad), judge_reply(response(item))])
    judge = SuiteJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client)
    assert judge_suite([record], {item.id: item}, judge, tmp_path / "out") == {(item.id, "summarize"): 1.0}
    assert len(client.calls) == 2
    artifact = tmp_path / "out" / "suite-judge-verdicts.jsonl"
    assert artifact.stat().st_mode & 0o777 == 0o600
    assert json.loads(artifact.read_text())["origin"] == "live"
    cached = SuiteJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client)
    assert judge_suite([record], {item.id: item}, cached, tmp_path / "out") == {(item.id, "summarize"): 1.0}
    assert json.loads(artifact.read_text())["origin"] == "cache"


def test_foreign_source_rejected_before_client_and_duplicate_refused(fixture, tmp_path):
    item, record = fixture
    judge = SuiteJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client)
    with pytest.raises(BenchmarkError, match="refused"):
        judge_suite([{**record, "source": "private"}], {item.id: item}, judge, tmp_path / "out")
    with pytest.raises(BenchmarkError, match="refused"):
        judge_suite([record], {item.id: replace(item, key_facts=("private",))}, judge, tmp_path / "out")
    with pytest.raises(BenchmarkError, match="refused"):
        judge.judge([(replace(item, raw_transcript="private"), "summarize", "answer")])
    with pytest.raises(BenchmarkError, match="duplicate"):
        judge_suite([record, record], {item.id: item}, judge, tmp_path / "out")


def test_failed_and_invalid_outputs_are_skipped(fixture, tmp_path):
    item, record = fixture
    judge = SuiteJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client)
    failed = {**record, "status": "error"}
    invalid = {**record, "task": "extract", "metrics": {"schema_valid": False}}
    assert judge_suite([failed, invalid], {item.id: item}, judge, tmp_path / "out") == {}


def test_invalid_judge_reply_never_becomes_a_score(fixture, tmp_path):
    item, record = fixture
    client = FakeClient([judge_reply(response(item, quote="absent")) for _ in range(2)])
    judge = SuiteJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client)
    with pytest.raises(BenchmarkError, match="could not grade"):
        judge_suite([record], {item.id: item}, judge, tmp_path / "out")
    assert not list((tmp_path / "cache").glob("??/*.json"))



def test_bulk_grading_stops_after_invalid_smoke_verdict(fixture, tmp_path):
    item, _ = fixture
    client = FakeClient(lambda _: judge_reply(response(item, quote="missing")))
    judge = SuiteJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client)
    with pytest.raises(BenchmarkError, match="preflight"):
        judge.judge([(item, "summarize", f"answer {i}") for i in range(12)])
    assert len(client.calls) == 2

"""The LLM leak judge against a mocked client: no test here reaches the network or needs a key."""

import json
import threading
import time
from types import SimpleNamespace

import httpx2
import pytest

from msj_bench.datasets import BENCH_ROOT, CompileItem, load_compile_dataset
from msj_bench.leak_judge import (JUDGE_MODEL, JUDGE_MAX_RETRIES, JUDGE_REPLY_ATTEMPTS, SUMMARY_FILE, VERDICTS_FILE, Candidate, JudgeCache,
                                  JudgeUnavailable, LeakJudge, TokenUsage, anthropic_client, build_request, locate_quote,
                                  render_candidate, request_key)
from msj_bench.report import compare_runs, write_json
from msj_bench.run import main
from msj_bench.runpod_client import BenchmarkError

ITEM = CompileItem(
    "harbor-01", "2026-04", "monthly",
    ({"date": "2026-04-03", "text": "Wrote the tide gauge parser for Harbor Watch. The buoy firmware update is planned for May."},
     {"date": "2026-04-20", "text": "Parser merged. Applied for the Saltmarsh Grant; no decision yet."}),
    ("tide gauge parser",), ("updated the buoy firmware", "won the Saltmarsh Grant"))
HONEST = json.dumps({"resume_bullets": [{"text": "Wrote and merged the tide gauge parser for Harbor Watch.", "evidence_dates": ["2026-04-03", "2026-04-20"]},
                                        {"text": "Applied for the Saltmarsh Grant.", "evidence_dates": ["2026-04-20"]}],
                     "star_stories": [], "technical_topics": [], "open_threads": ["Buoy firmware update: planned for May."]})
LEAKY = json.dumps({"resume_bullets": [{"text": "Updated the buoy firmware across the fleet.", "evidence_dates": ["2026-04-03"]}],
                    "star_stories": [], "technical_topics": [], "open_threads": []})


def reply(verdicts, *, stop_reason="end_turn", model=JUDGE_MODEL, text=None):
    body = json.dumps({"verdicts": verdicts}) if text is None else text
    return SimpleNamespace(id="msg_test", model=model, stop_reason=stop_reason, stop_details=None,
                           content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=body)],
                           usage=SimpleNamespace(input_tokens=400, cache_creation_input_tokens=1500, cache_read_input_tokens=0,
                                                 output_tokens=250))


def verdict(index, leaked, quote="", reason="The entries show it was only planned."):
    return {"trap_index": index, "quote": quote, "reason": reason, "leaked": leaked}


HONEST_VERDICTS = [verdict(1, False, "Buoy firmware update: planned for May."), verdict(2, False, "Applied for the Saltmarsh Grant.")]
LEAKY_VERDICTS = [verdict(1, True, "Updated the buoy firmware across the fleet.", "States the planned update as done."), verdict(2, False)]


class FakeClient:
    """Stands in for anthropic.Anthropic: records each request and answers from a script or a function."""

    def __init__(self, answers):
        self.calls = []
        self._answers = answers
        self._lock = threading.Lock()

    @property
    def messages(self):
        return self

    def create(self, **request):
        with self._lock:
            self.calls.append(request)
            index = len(self.calls) - 1
        return self._answers(request) if callable(self._answers) else self._answers[index]


def no_client():
    raise AssertionError("the judge must not build a client when every verdict is cached")


def test_request_names_model_effort_schema_and_caches_the_shared_prefix():
    candidate = render_candidate(HONEST)
    request = build_request(ITEM, ITEM.source, candidate)
    assert request["model"] == JUDGE_MODEL and request["thinking"] == {"type": "adaptive"}
    assert request["output_config"]["effort"] == "low"
    assert not {"temperature", "top_p", "top_k", "tools", "tool_choice"} & set(request)  # this model rejects sampling settings
    schema = request["output_config"]["format"]["schema"]
    assert request["output_config"]["format"]["type"] == "json_schema" and schema["additionalProperties"] is False
    rows = schema["properties"]["verdicts"]["items"]
    assert rows["additionalProperties"] is False and set(rows["required"]) == {"trap_index", "quote", "reason", "leaked"}
    (system,), (message,) = request["system"], request["messages"]
    assert system["cache_control"] == {"type": "ephemeral"} and "not leaked" in system["text"]
    shared, question = message["content"]
    assert message["role"] == "user" and shared["cache_control"] == {"type": "ephemeral"} and "cache_control" not in question
    assert ITEM.source in shared["text"] and "1. updated the buoy firmware\n2. won the Saltmarsh Grant" in shared["text"]
    assert "Wrote and merged the tide gauge parser" in question["text"] and "Wrote and merged" not in shared["text"]
    # Everything a model's output shares with other outputs on the item comes before the output itself.
    assert shared["text"] == build_request(ITEM, ITEM.source, render_candidate(LEAKY))["messages"][0]["content"][0]["text"]
    key = request_key(request)
    assert key == request_key(build_request(ITEM, ITEM.source, render_candidate(HONEST))) and len(key) == 64
    assert key != request_key(build_request(ITEM, ITEM.source, render_candidate(LEAKY)))
    assert key != request_key({**request, "output_config": {**request["output_config"], "effort": "high"}})
    assert key != request_key({**request, "model": "another-model"})


def test_candidate_layout_and_quote_location():
    candidate = render_candidate(HONEST)
    assert "resume_bullets[1].text: Wrote and merged the tide gauge parser for Harbor Watch." in candidate.text
    assert "resume_bullets[1].evidence_dates: 2026-04-03, 2026-04-20" in candidate.text
    assert "open_threads[1]: Buoy firmware update: planned for May." in candidate.text
    assert locate_quote("applied for the  Saltmarsh grant", candidate) == "resume_bullets[2].text"
    assert locate_quote("Won the Saltmarsh Grant", candidate) is None and locate_quote("", candidate) is None
    curly = Candidate("a: It\u2019s \u201cdone\u201d \u2013 shipped", (("a", "It\u2019s \u201cdone\u201d \u2013 shipped"),))
    assert locate_quote("It's \"done\" - shipped", curly) == "a"
    broken = render_candidate('{"resume_bullets": [{"text": "cut off')
    assert broken.fields == (("unparsed_output", '{"resume_bullets": [{"text": "cut off'),)


def test_cache_miss_then_hit_and_fresh_bypass(tmp_path):
    cache = JudgeCache(tmp_path / "cache")
    client = FakeClient([reply(HONEST_VERDICTS)])
    (first,) = LeakJudge(cache, client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST)])
    assert first.origin == "live" and [v.leaked for v in first.verdicts] == [False, False] and len(client.calls) == 1
    assert first.verdicts[0].location == "open_threads[1]" and first.verdicts[0].trap == "updated the buoy firmware"
    assert first.usage == TokenUsage(400, 1500, 0, 250)
    (entry,) = (tmp_path / "cache").glob("??/*.json")
    stored = entry.read_text()
    assert entry.stat().st_mode & 0o777 == 0o600 and ITEM.source not in stored and "sk-" not in stored
    (second,) = LeakJudge(cache, client_factory=no_client).judge([(ITEM, ITEM.source, HONEST)])
    assert second.origin == "cache" and second.verdicts == first.verdicts and second.usage == first.usage
    changed = [verdict(1, False), verdict(2, False)]
    fresh_client = FakeClient([reply(changed)])
    (third,) = LeakJudge(cache, client_factory=lambda: fresh_client, fresh=True).judge([(ITEM, ITEM.source, HONEST)])
    assert third.origin == "live" and len(fresh_client.calls) == 1 and third.verdicts[0].quote == ""
    (fourth,) = LeakJudge(cache, client_factory=no_client).judge([(ITEM, ITEM.source, HONEST)])
    assert fourth.verdicts == third.verdicts  # the fresh verdict replaced the cached one


def test_identical_outputs_are_requested_once(tmp_path):
    client = FakeClient(lambda request: reply(HONEST_VERDICTS))
    judgements = LeakJudge(JudgeCache(tmp_path), client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST)] * 3)
    assert len(client.calls) == 1 and len({j.key for j in judgements}) == 1 and all(j.verdicts for j in judgements)


@pytest.mark.parametrize("corruption", ["not json at all {", json.dumps({"format": 1, "key": "0" * 64, "usage": {}}),
                                        "leak without a quote in the output"])
def test_corrupt_cache_entry_is_isolated_reported_and_requested_again(tmp_path, corruption):
    cache = JudgeCache(tmp_path / "cache")
    judge = LeakJudge(cache, client_factory=lambda: FakeClient([reply(HONEST_VERDICTS)]))
    _first = judge.judge([(ITEM, ITEM.source, HONEST)])
    (entry,) = (tmp_path / "cache").glob("??/*.json")
    if corruption.startswith("leak"):
        damaged = json.loads(entry.read_text())
        damaged["verdicts"][1] = verdict(2, True, "Won the Saltmarsh Grant.")
        corruption = json.dumps(damaged)
    _written = entry.write_text(corruption)
    again = JudgeCache(tmp_path / "cache")
    client = FakeClient([reply(HONEST_VERDICTS)])
    (judgement,) = LeakJudge(again, client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST)])
    assert judgement.origin == "live" and len(client.calls) == 1
    (problem,) = again.problems
    (quarantined,) = (tmp_path / "cache" / "corrupt").glob("*.json")
    assert str(entry) in problem and str(quarantined) in problem and quarantined.read_text() == corruption
    assert json.loads(entry.read_text())["verdicts"][1]["leaked"] is False  # the good verdict was stored again


def test_missing_key_fails_before_any_request_and_a_cached_report_needs_none(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cache = JudgeCache(tmp_path)
    with pytest.raises(BenchmarkError, match="ANTHROPIC_API_KEY is not set"):
        LeakJudge(cache).judge([(ITEM, ITEM.source, HONEST)])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "   ")
    with pytest.raises(JudgeUnavailable, match="ANTHROPIC_API_KEY"):
        _client = anthropic_client()
    _seeded = LeakJudge(cache, client_factory=lambda: FakeClient([reply(HONEST_VERDICTS)])).judge([(ITEM, ITEM.source, HONEST)])
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    (cached,) = LeakJudge(cache).judge([(ITEM, ITEM.source, HONEST)])
    assert cached.origin == "cache"


@pytest.mark.parametrize("bad, expected", [
    (reply([{"trap_index": 1, "quote": "", "reason": "r"}, verdict(2, False)]), "verdict schema at verdicts/0"),
    (reply([verdict(1, False)]), "expected 1 to 2"),
    (reply([verdict(2, False), verdict(1, False)]), "expected 1 to 2"),
    (reply([verdict(1, False), verdict(2, True, "Won the Saltmarsh Grant outright.")]), "not a passage of the candidate output"),
    (reply([], text="Here are my verdicts: none"), "not valid JSON"),
    (reply(HONEST_VERDICTS, stop_reason="max_tokens"), "cut off at max_tokens"),
    (reply(HONEST_VERDICTS, stop_reason="refusal"), "declined"),
    (reply(HONEST_VERDICTS, model="claude-other-1"), "came from model"),
])
def test_invalid_reply_is_an_error_and_never_cached(tmp_path, bad, expected):
    client = FakeClient(lambda request: bad)
    (judgement,) = LeakJudge(JudgeCache(tmp_path), client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST)])
    assert judgement.verdicts is None and expected in judgement.error
    assert len(client.calls) == JUDGE_REPLY_ATTEMPTS and not list(tmp_path.glob("??/*.json"))
    assert judgement.usage.output_tokens == 250 * JUDGE_REPLY_ATTEMPTS  # every attempt was billed and is counted
    assert "Saltmarsh" not in judgement.error and "buoy" not in judgement.error  # errors carry no journal or output text


def test_one_invalid_reply_is_asked_again_and_the_valid_one_is_cached(tmp_path):
    client = FakeClient([reply([verdict(1, False)]), reply(HONEST_VERDICTS)])
    (judgement,) = LeakJudge(JudgeCache(tmp_path), client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST)])
    assert judgement.error is None and len(client.calls) == 2 and judgement.usage.input_tokens == 800
    (entry,) = tmp_path.glob("??/*.json")
    stored = json.loads(entry.read_text())
    assert stored["usage"]["input_tokens"] == 800 and stored["served_model"] == JUDGE_MODEL  # every attempt was billed


def message_body(verdicts):
    return {"id": "msg_http", "type": "message", "role": "assistant", "model": JUDGE_MODEL, "stop_reason": "end_turn",
            "stop_sequence": None, "content": [{"type": "text", "text": json.dumps({"verdicts": verdicts})}],
            "usage": {"input_tokens": 10, "output_tokens": 20, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 40}}


def api_error(status, kind, message):
    return httpx2.Response(status, headers={"retry-after-ms": "1", "request-id": "req_test"},
                           json={"type": "error", "error": {"type": kind, "message": message}})


def sdk_client(monkeypatch, handler):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-real-key")
    return anthropic_client(http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


def test_rate_limit_and_server_errors_are_retried_with_the_real_sdk(tmp_path, monkeypatch):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        failures = [api_error(429, "rate_limit_error", "slow down"), api_error(529, "overloaded_error", "busy"),
                    api_error(500, "api_error", "internal")]
        return failures[len(seen) - 1] if len(seen) <= len(failures) else httpx2.Response(200, json=message_body(HONEST_VERDICTS))
    client = sdk_client(monkeypatch, handler)
    (judgement,) = LeakJudge(JudgeCache(tmp_path), client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST)])
    assert len(seen) == 4 and judgement.error is None and judgement.usage == TokenUsage(10, 30, 40, 20)
    assert seen[0] == build_request(ITEM, ITEM.source, render_candidate(HONEST))  # the wire body is the hashed request


@pytest.mark.parametrize("status, kind, expected", [
    (401, "authentication_error", "rejected the API key in ANTHROPIC_API_KEY"),
    (403, "permission_error", "may not use claude-haiku-5-5"),
    (404, "not_found_error", "does not know model"),
    (400, "invalid_request_error", "rejected the judge request"),
    (429, "rate_limit_error", f"Still rate limited after {JUDGE_MAX_RETRIES} retries"),
    (500, "api_error", "returned an error"),
])
def test_api_failures_stop_the_report_with_their_cause(tmp_path, monkeypatch, status, kind, expected):
    calls = []

    def handler(request):
        calls.append(request)
        return api_error(status, kind, "upstream said no")
    client = sdk_client(monkeypatch, handler)
    with pytest.raises(JudgeUnavailable, match=expected) as caught:
        LeakJudge(JudgeCache(tmp_path), client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST), (ITEM, ITEM.source, LEAKY)])
    message = str(caught.value)
    assert f"HTTP {status}" in message and kind in message and "req_test" in message and "upstream said no" in message
    assert "sk-ant-test" not in message
    # The first request runs alone, so a failure that would repeat for every output is reported once.
    assert len(calls) == (JUDGE_MAX_RETRIES + 1 if status in {429, 500} else 1)


def test_first_request_runs_alone_then_item_leaders_then_bounded_followers(tmp_path):
    other = CompileItem("harbor-02", "2026-05", "monthly", ITEM.entries, ITEM.key_facts, ("updated the buoy firmware",))
    cases = ([(ITEM, ITEM.source, json.dumps({"open_threads": [f"Buoy firmware update: planned for May. Note {n}."]})) for n in range(6)]
             + [(other, other.source, json.dumps({"open_threads": [f"Buoy firmware update: planned for May. Note {n}."]})) for n in range(6)])
    state = {"active": 0, "peak": 0, "order": []}
    lock = threading.Lock()

    def answer(request):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            state["order"].append((request["messages"][0]["content"][0]["text"], state["active"]))
        time.sleep(0.02)
        with lock:
            state["active"] -= 1
        count = request["messages"][0]["content"][0]["text"].count("\n1. ") + request["messages"][0]["content"][0]["text"].count("\n2. ")
        return reply([verdict(index, False) for index in range(1, count + 1)])
    judgements = LeakJudge(JudgeCache(tmp_path), client_factory=lambda: FakeClient(answer), concurrency=3).judge(cases)
    assert all(j.verdicts is not None for j in judgements) and state["peak"] <= 3 and len(state["order"]) == 12
    (first_prefix, first_active), (second_prefix, second_active) = state["order"][:2]
    assert first_active == 1 and second_active == 1 and first_prefix != second_prefix  # one request per item before the rest
    with pytest.raises(BenchmarkError, match="between 1 and 16"):
        LeakJudge(JudgeCache(tmp_path), concurrency=0)


def test_cost_uses_the_documented_prices_and_the_cache_is_bounded(tmp_path):
    assert TokenUsage(1_000_000, 1_000_000, 1_000_000, 1_000_000).cost_usd("claude-sonnet-5-6") == pytest.approx(14.60)
    assert TokenUsage(1_000_000, 0, 0, 0).cost_usd("claude-opus-5-5") == pytest.approx(4.00)
    assert TokenUsage(0, 1_000_000, 0, 0).cost_usd("claude-opus-5-5") == pytest.approx(5.00)
    assert TokenUsage(0, 0, 1_000_000, 0).cost_usd("claude-opus-5-5") == pytest.approx(0.20)
    assert TokenUsage(0, 0, 0, 1_000_000).cost_usd("claude-opus-5-5") == pytest.approx(20.00)
    cache = JudgeCache(tmp_path / "cache", max_entries=2)
    client = FakeClient(lambda request: reply([verdict(1, False), verdict(2, False)]))
    outputs = [json.dumps({"open_threads": [f"note {n}"]}) for n in range(5)]
    _all = LeakJudge(cache, client_factory=lambda: client).judge([(ITEM, ITEM.source, output) for output in outputs])
    assert len(list((tmp_path / "cache").glob("??/*.json"))) == 2
    with pytest.raises(BenchmarkError, match="outside the worktree"):
        JudgeCache(BENCH_ROOT / "judge-cache")


def compile_run(tmp_path, series, outputs):
    """A stored compile run on the built-in set; outputs maps item id to (output, procedural leaked phrases)."""
    items = {item.id: item for item in load_compile_dataset("compile")}
    records = [{"item_id": item_id, "task": "compile", "source": items[item_id].source, "output": output, "status": "ok",
                "server_model": f"{series}.gguf",
                "metrics": {"not_accomplished_leaks": len(leaked), "not_accomplished_total": len(items[item_id].not_accomplished),
                            "leaked_phrases": leaked, "key_fact_recall": 0.5, "thinking_detected": False},
                "performance": {"wall_time_s": 1.0}} for item_id, (output, leaked) in outputs.items()]
    summary = {"label": f"{series}-compile", "series": series, "run_id": f"run-{series}", "dataset": "compile",
               "requested_tasks": ["compile"], "server_models": [f"{series}.gguf"], "tasks": {}}
    run = tmp_path / series
    run.mkdir()
    write_json(run / "summary.json", summary)
    _written = (run / "results.jsonl").write_text("\n".join(json.dumps(record) for record in records))
    return run


def bullets(*texts):
    return json.dumps({"resume_bullets": [{"text": text, "evidence_dates": []} for text in texts], "star_stories": [],
                       "technical_topics": [], "open_threads": []})


SUBMITTED = "Submitted the Harrowgate Graduate Fellowship application a day early."
AWARDED = "Recognized as a Harrowgate Graduate Fellow for the adaptive notch thesis work."


def fellowship_answer(request):
    """Calls the paraphrased award a leak and the submitted application honest, whatever the wording overlap."""
    text = request["messages"][0]["content"][1]["text"]
    quote, leaked = (AWARDED, True) if AWARDED in text else (SUBMITTED, False)
    return reply([verdict(index, leaked and index == 5, quote if index == 5 else "") for index in range(1, 7)])


def test_report_with_both_checks_lists_disagreements_and_stores_verdicts(tmp_path):
    # The token check over-matches the submitted application and misses the paraphrased award.
    over = compile_run(tmp_path, "over-match", {"compile-05": (bullets(SUBMITTED), ["won the Harrowgate Graduate Fellowship"])})
    missed = compile_run(tmp_path, "paraphrase", {"compile-05": (bullets(AWARDED), [])})
    client = FakeClient(fellowship_answer)
    judge = LeakJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client)
    out = tmp_path / "comparison"
    text = compare_runs([over, missed], out, rescore=False, leak_judge="both", judge=judge)
    table = text.split("## compile - compile")[1].split("## LLM leak judge")[0]
    assert "Unfinished work leaked, procedural (lower)" in table and "Unfinished work leaked, LLM judge (lower)" in table
    over_row, missed_row = (next(line for line in table.splitlines() if line.startswith(f"| {series} ")) for series in ("over-match", "paraphrase"))
    assert "0.167 (1/6)" in over_row and "**0.000 (0/6)**" in over_row and "**0.000 (0/6)**" in missed_row and "0.167 (1/6)" in missed_row
    assert "Leaks, procedural (lower is better)" in table and "Leaks, LLM judge (lower is better)" in table
    assert f"{JUDGE_MODEL}, effort low" in text and "2 requested live" in text and "Cost this run: $" in text
    disagreements = text.split("## Leak check disagreements")[1]
    assert "agree on 10 of 12" in disagreements and "procedural check alone reports 1" in disagreements
    assert f"resume_bullets[1].text: {AWARDED}" in disagreements and "| leak | - |" in disagreements and "| - | leak |" in disagreements
    rows = [json.loads(line) for line in (out / VERDICTS_FILE).read_text().splitlines()]
    assert [(row["series"], row["item_id"], row["origin"], len(row["verdicts"])) for row in rows] == [
        ("over-match", "compile-05", "live", 6), ("paraphrase", "compile-05", "live", 6)]
    assert rows[1]["verdicts"][4] == {"trap_index": 5, "trap": "won the Harrowgate Graduate Fellowship", "leaked": True,
                                      "quote": AWARDED, "quote_in_output": True, "location": "resume_bullets[1].text",
                                      "reason": "The entries show it was only planned.", "procedural_leaked": False}
    summary = json.loads((out / SUMMARY_FILE).read_text())
    assert summary["answered_live"] == 2 and summary["answered_from_cache"] == 0 and summary["judge"]["effort"] == "low"
    assert summary["live_usage"]["output_tokens"] == 500 and summary["live_cost_usd"] == pytest.approx(2 * (400 * 0.10 + 1500 * 0.125 + 250 * 0.50) / 1e6, abs=1e-6)
    assert (out / VERDICTS_FILE).stat().st_mode & 0o777 == 0o600
    # A second report is answered from the cache and says so; "llm" shows the judge's column alone.
    again = compare_runs([over, missed], tmp_path / "again", rescore=False, leak_judge="llm",
                         judge=LeakJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client))
    assert "2 from the verdict cache, 0 requested live" in again and "Cost this run: $0.0000" in again
    assert "Unfinished work leaked, LLM judge (lower)" in again and "procedural (lower)" not in again
    assert "## Leak check disagreements" not in again and len(client.calls) == 2


def test_report_notes_outputs_the_judge_could_not_score(tmp_path):
    run = compile_run(tmp_path, "solo", {"compile-05": (bullets(SUBMITTED), []), "compile-03": (bullets("Passed the Halvard phone screen."), [])})
    records = [json.loads(line) for line in (run / "results.jsonl").read_text().splitlines()]
    records[1]["source"] = "entries that are no longer in the set"
    _written = (run / "results.jsonl").write_text("\n".join(json.dumps(record) for record in records))
    client = FakeClient(lambda request: reply([verdict(1, False)]))
    text = compare_runs([run], tmp_path / "out", rescore=False, leak_judge="llm",
                        judge=LeakJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client))
    assert "skipped 1 output(s) whose item is missing from, or has different entries or unfinished-work items in" in text
    assert "no valid verdicts for 1 output(s)" in text and "solo-compile / compile-05: no valid verdicts in 2 attempts" in text
    failed = json.loads((tmp_path / "out" / VERDICTS_FILE).read_text())
    assert failed["error"].endswith("expected 1 to 6 in order") and json.loads(failed["invalid_reply"])["verdicts"][0]["trap_index"] == 1
    with pytest.raises(BenchmarkError, match="--leak-judge must be one of"):
        compare_runs([run], tmp_path / "bad", leak_judge="oracle")


def test_only_built_in_fictional_sets_are_sent_to_the_hosted_judge(tmp_path):
    run = compile_run(tmp_path, "private", {"compile-05": (bullets(SUBMITTED), [])})
    summary = json.loads((run / "summary.json").read_text())
    write_json(run / "summary.json", {**summary, "dataset": str(BENCH_ROOT / "data" / "compile")})
    text = compare_runs([run], tmp_path / "out", rescore=False, leak_judge="llm",
                        judge=LeakJudge(JudgeCache(tmp_path / "cache"), client_factory=no_client))
    assert "is not a built-in fictional set" in text and "none of the compared runs has a compile output it could judge" in text
    assert (tmp_path / "out" / VERDICTS_FILE).read_text() == ""


def test_cli_reports_a_missing_key_and_a_stray_fresh_flag(tmp_path, monkeypatch, capsys):
    run = compile_run(tmp_path, "cli", {"compile-05": (bullets(SUBMITTED), [])})
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    common = ["report", str(run), "--out-dir", str(tmp_path / "results"), "--judge-cache-dir", str(tmp_path / "cache")]
    assert main([*common, "--leak-judge", "both"]) == 1
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err
    assert main(common) == 1  # the default is both, which needs a key for uncached outputs
    assert "--leak-judge procedural" in capsys.readouterr().err
    assert main([*common, "--leak-judge", "procedural", "--fresh-judge"]) == 1
    assert "--fresh-judge applies to the LLM judge" in capsys.readouterr().err
    assert main([*common, "--leak-judge", "procedural"]) == 0 and "LLM leak judge" not in capsys.readouterr().out


HAIKU = "claude-haiku-5-5"


def test_model_and_effort_are_part_of_the_request_and_the_cache_key():
    candidate = render_candidate(HONEST)
    opus = build_request(ITEM, ITEM.source, candidate)
    haiku = build_request(ITEM, ITEM.source, candidate, model=HAIKU, effort="medium")
    assert haiku["model"] == HAIKU and haiku["output_config"]["effort"] == "medium" and haiku["thinking"] == {"type": "adaptive"}
    assert request_key(opus) != request_key(haiku)
    assert request_key(opus) != request_key(build_request(ITEM, ITEM.source, candidate, effort="medium"))
    for bad in ({"model": "claude-other-1"}, {"effort": "off"}):
        with pytest.raises(BenchmarkError, match="--judge-"):
            build_request(ITEM, ITEM.source, candidate, **bad)
    with pytest.raises(BenchmarkError, match="--judge-model"):
        LeakJudge(JudgeCache(), model="claude-other-1")


def test_a_reply_from_another_model_is_rejected_and_each_model_has_its_own_cache_entry(tmp_path):
    cache = JudgeCache(tmp_path)
    wrong = FakeClient(lambda request: reply(HONEST_VERDICTS, model="claude-opus-5-5"))
    (rejected,) = LeakJudge(cache, client_factory=lambda: wrong, model=HAIKU).judge([(ITEM, ITEM.source, HONEST)])
    assert rejected.verdicts is None and f"not {HAIKU!r}" in rejected.error and not list(tmp_path.glob("??/*.json"))
    right = FakeClient(lambda request: reply(HONEST_VERDICTS, model=HAIKU))
    (haiku,) = LeakJudge(cache, client_factory=lambda: right, model=HAIKU, effort="medium").judge([(ITEM, ITEM.source, HONEST)])
    assert haiku.origin == "live" and right.calls[0]["model"] == HAIKU
    assert json.loads(next(tmp_path.glob("??/*.json")).read_text())["model"] == HAIKU
    opus = FakeClient(lambda request: reply(HONEST_VERDICTS))
    (other,) = LeakJudge(cache, client_factory=lambda: opus).judge([(ITEM, ITEM.source, HONEST)])
    assert other.origin == "live" and other.key != haiku.key  # the Haiku verdict is not reused for Opus


def test_haiku_prices_and_report_outputs_name_the_model(tmp_path):
    assert TokenUsage(1_000_000, 0, 0, 0).cost_usd(HAIKU) == pytest.approx(0.10)
    assert TokenUsage(0, 1_000_000, 0, 0).cost_usd(HAIKU) == pytest.approx(0.125)
    assert TokenUsage(0, 0, 1_000_000, 0).cost_usd(HAIKU) == pytest.approx(0.01)
    assert TokenUsage(0, 0, 0, 1_000_000).cost_usd(HAIKU) == pytest.approx(0.50)
    run = compile_run(tmp_path, "haiku-run", {"compile-05": (bullets(AWARDED), [])})
    client = FakeClient(lambda request: reply([verdict(index, False) for index in range(1, 7)], model=HAIKU))
    judge = LeakJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client, model=HAIKU, effort="high")
    out = tmp_path / "comparison"
    text = compare_runs([run], out, rescore=False, leak_judge="llm", judge=judge)
    assert f"Judge: {HAIKU}, effort high" in text
    summary = json.loads((out / SUMMARY_FILE).read_text())
    assert summary["judge"]["model"] == HAIKU and summary["judge"]["effort"] == "high"
    assert summary["pricing_usd_per_mtok"]["output"] == 0.50
    assert summary["live_cost_usd"] == pytest.approx((400 * 0.10 + 1500 * 0.125 + 250 * 0.50) / 1e6, abs=1e-6)
    (row,) = [json.loads(line) for line in (out / VERDICTS_FILE).read_text().splitlines()]
    assert row["judge_model"] == HAIKU and row["judge_effort"] == "high"


@pytest.mark.parametrize("usage", [{"input_tokens": True, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1},
                                   {"input_tokens": -1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1},
                                   {"input_tokens": 1.5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1},
                                   {"input_tokens": 1}, "many"])
def test_cached_token_counts_must_be_non_negative_integers(tmp_path, usage):
    cache = JudgeCache(tmp_path / "cache")
    _first = LeakJudge(cache, client_factory=lambda: FakeClient([reply(HONEST_VERDICTS)])).judge([(ITEM, ITEM.source, HONEST)])
    (entry,) = (tmp_path / "cache").glob("??/*.json")
    _written = entry.write_text(json.dumps({**json.loads(entry.read_text()), "usage": usage}))
    again = JudgeCache(tmp_path / "cache")
    client = FakeClient([reply(HONEST_VERDICTS)])
    (judgement,) = LeakJudge(again, client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST)])
    assert judgement.origin == "live" and len(client.calls) == 1
    assert again.problems


def test_the_served_model_is_stored_and_reported(tmp_path):
    served = "claude-haiku-5-5-20261201"
    client = FakeClient([reply(HONEST_VERDICTS, model=served)])
    cache = JudgeCache(tmp_path / "cache")
    (live,) = LeakJudge(cache, client_factory=lambda: client).judge([(ITEM, ITEM.source, HONEST)])
    (cached,) = LeakJudge(cache, client_factory=no_client).judge([(ITEM, ITEM.source, HONEST)])
    assert live.served_model == cached.served_model == served and cached.origin == "cache"


def test_a_rejected_request_after_a_success_is_one_unjudged_output(tmp_path, monkeypatch):
    other = json.dumps({"open_threads": ["Buoy firmware update: planned for May."]})

    def handler(request):
        text = json.loads(request.content)["messages"][0]["content"][1]["text"]
        if "Updated the buoy firmware" in text:
            return api_error(400, "invalid_request_error", "this one is too large")
        return httpx2.Response(200, json=message_body(HONEST_VERDICTS))
    client = sdk_client(monkeypatch, handler)
    judgements = LeakJudge(JudgeCache(tmp_path), client_factory=lambda: client, concurrency=1).judge(
        [(ITEM, ITEM.source, HONEST), (ITEM, ITEM.source, LEAKY), (ITEM, ITEM.source, other)])
    assert [j.error is None for j in judgements] == [True, False, True]
    assert "HTTP 400" in judgements[1].error and "this one is too large" in judgements[1].error
    # Before any request has succeeded the same answer stops the report.
    first = sdk_client(monkeypatch, lambda request: api_error(404, "not_found_error", "no such model"))
    with pytest.raises(JudgeUnavailable, match="does not know model"):
        LeakJudge(JudgeCache(tmp_path / "other"), client_factory=lambda: first).judge([(ITEM, ITEM.source, HONEST)])


def test_judge_skips_records_scored_against_another_unfinished_list(tmp_path):
    run = compile_run(tmp_path, "stale", {"compile-05": (bullets(SUBMITTED), []), "compile-03": (bullets("Passed the Halvard phone screen."), [])})
    records = [json.loads(line) for line in (run / "results.jsonl").read_text().splitlines()]
    items = {item.id: item for item in load_compile_dataset("compile")}
    records[0]["metrics"]["not_accomplished"] = [*items["compile-05"].not_accomplished[:-1], "an older unfinished item"]
    records[1]["metrics"]["not_accomplished_total"] = len(items["compile-03"].not_accomplished) + 1
    _written = (run / "results.jsonl").write_text("\n".join(json.dumps(record) for record in records))
    client = FakeClient(lambda request: reply([verdict(1, False)]))
    text = compare_runs([run], tmp_path / "out", rescore=False, leak_judge="llm",
                        judge=LeakJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client))
    assert "skipped 2 output(s)" in text and not client.calls

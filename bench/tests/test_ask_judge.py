"""Ask rubric requests, quotes, scoring and cache behavior without network access."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from ask_helpers import mini_world
from ask_fixture_checks import ReplayBackend
from ask_report_helpers import FakeClient, judge_reply, no_client, rubric_reply
from msj_bench.ask_agent import run_case
from msj_bench.ask_data import Rubric
from msj_bench.ask_judge import (
    JUDGEABLE_DATASETS, JUDGE_MODEL, AskJudge, ItemVerdict, JudgeTurn, Unsupported, Verdicts,
    build_request, evidence_ids, judged_score, related_ids, retrieved_text, validated_verdicts,
)
from msj_bench.leak_judge import JudgeCache, JudgeReplyError, JudgeUnavailable, TokenUsage, request_key


def target() -> JudgeTurn:
    world = mini_world()
    case = next(c for c in world.cases if c.category == "conversation")
    record = run_case(ReplayBackend(case), world, case)
    return JudgeTurn(world, case, 1, record["turns"])


def payload(*holds: bool, quote: str = "") -> dict[str, Any]:
    return {"items": [{"index": i, "quote": quote, "reason": "Fictional reason", "holds": held}
                      for i, held in enumerate(holds, 1)], "unsupported": []}


def test_request_order_prefix_settings_and_earlier_conversation() -> None:
    t = target()
    request = build_request(t.world, t.case, t.turn_index, t.records)
    blocks = request["messages"][0]["content"]
    text = "\n".join(b["text"] for b in blocks)
    tags = ("today", "owner", "preferences", "question", "evidence", "related", "rubric", "conversation", "retrieved", "answer")
    assert [text.index(f"<{tag}>") for tag in tags] == sorted(text.index(f"<{tag}>") for tag in tags)
    assert all(f"<{tag}>" in blocks[0]["text"] for tag in tags[:7]) and "cache_control" in blocks[0]
    assert all(f"<{tag}>" in blocks[1]["text"] for tag in tags[7:]) and "cache_control" not in blocks[1]
    assert t.world.today in text and "Friday" in text and t.world.owner in text
    assert t.case.preferences in text
    conversation = text.split("<conversation>")[1].split("</conversation>")[0]
    assert t.records[0]["answer"] in conversation and t.records[0]["user"] in conversation
    assert "tool_calls" not in conversation and t.records[1]["user"] not in conversation
    for pid in evidence_ids(t.world, t.case.turns[1]):
        assert t.world.passages[pid].text in text
    assert request["thinking"] == {"type": "adaptive"}
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert request["system"][0]["cache_control"] == blocks[0]["cache_control"] == {"type": "ephemeral"}
    other = deepcopy(t.records)
    other[1]["answer"] = "A different answer"
    changed = build_request(t.world, t.case, 1, other)
    assert blocks[0] == changed["messages"][0]["content"][0]
    assert request_key(request) != request_key(changed)
    plain = replace(t.case, preferences=None)
    assert "<preferences>" not in str(build_request(t.world, plain, 1, t.records)["messages"])
    assert "must_not" not in text and "\n1. States the requested detail faithfully" in text


def test_traps_and_context_reach_the_judge_as_related_passages_not_as_truth() -> None:
    t = target()
    turn = replace(t.case.turns[1], traps=(replace(t.case.turns[0].evidence[0], ids=("mn-006",)),), context=("mn-003.1",))
    truth, related = evidence_ids(t.world, turn), related_ids(t.world, turn)
    assert "mn-001.1" in truth and not truth & related
    assert {"mn-006.1", "mn-006.2", "mn-003.1"} <= related
    text = build_request(t.world, replace(t.case, turns=(t.case.turns[0], turn)), 1, t.records)["messages"][0]["content"][0]["text"]
    assert t.world.passages["mn-003.1"].text in text.split("<related>")[1].split("</related>")[0]
    assert t.world.passages["mn-003.1"].text not in text.split("<evidence>")[1].split("</evidence>")[0]


def test_retrieved_cap_drops_oldest_rows_then_oldest_reads() -> None:
    def call(name: str, result: dict[str, Any]) -> dict[str, Any]:
        return {"name": name, "arguments": "{}", "result": json.dumps(result)}

    reads = [call("read_note", {"id": f"mn-00{i}.1", "title": "Read", "text": f"full-{i}" + "x" * 200})
             for i in range(1, 4)]
    rows = [{"id": f"mn-01{i}.1", "title": f"row-{i}", "summary": "s" * 100} for i in range(4)]
    turns = [{"model_calls": [{"tool_calls": [*reads, call("search_notes", {"results": rows})]}]}]
    unlimited = retrieved_text(turns, set())
    assert unlimited.index("full-1") < unlimited.index("row-0")
    limited = retrieved_text(turns, set(), cap=1150)
    assert len(limited) <= 1150 and "row-0" not in limited and "full-1" in limited and "full-3" in limited
    assert "Omitted 4 result row(s) and 0 read passage(s)" in limited
    smallest = retrieved_text(turns, set(), cap=580)
    assert len(smallest) <= 580 and "full-1" not in smallest and "full-3" in smallest
    excluded = retrieved_text(turns, {"mn-001.1"})
    assert "full-1" not in excluded and "full-2" in excluded
    failed = {"name": "search_notes", "arguments": '{"query":"q"}', "result": "{}", "faulted": True}
    listed = retrieved_text([{"model_calls": [{"tool_calls": [failed, *reads[:1], call("find_text", {"results": []})]}]}], set())
    assert '1. search_notes {"query":"q"} -> tool error' in listed and "2. read_note {} -> one passage" in listed
    assert "3. find_text {} -> 0 row(s)" in listed


@pytest.mark.parametrize("bad", [payload(), payload(True, False),
                                  {"items": [{"index": 2, "quote": "", "reason": "Reason", "holds": True}], "unsupported": []},
                                  payload(True, quote="PRIVATE ABSENT PASSAGE"),
                                  {"items": [{"index": True, "quote": "", "reason": "Reason", "holds": True}], "unsupported": []}])
def test_invalid_replies_do_not_echo_text(bad: Any) -> None:
    t = target()
    with pytest.raises(JudgeReplyError) as caught:
        validated_verdicts(bad, t.case.turns[1], t.records[1]["answer"])
    assert "PRIVATE" not in str(caught.value)


def test_wrong_order_and_unlocated_quotes_of_held_items_are_rejected() -> None:
    t = target()
    turn = replace(t.case.turns[1], rubric=Rubric(("First", "Second"), (), ()))
    bad = payload(True, False)
    bad["items"].reverse()
    with pytest.raises(JudgeReplyError, match="in order"):
        validated_verdicts(bad, turn, "answer")
    with pytest.raises(JudgeReplyError, match="not in the answer"):
        validated_verdicts(payload(True, quote="absent"), t.case.turns[1], "answer")
    kept = validated_verdicts(payload(False, quote="absent"), t.case.turns[1], "answer")
    assert not kept.items[0].holds and kept.items[0].quote == "absent"


def test_quote_folding_and_unlocated_unsupported_are_counted() -> None:
    t = target()
    raw = payload(True, quote='it is "blue" - yes')
    raw["unsupported"] = [{"quote": "missing private text", "reason": "No source"},
                          {"quote": "blue", "reason": "No source"}]
    result = validated_verdicts(raw, t.case.turns[1], 'It  is “blue” – yes')
    assert result.unlocated == 1 and len(result.unsupported) == 1
    assert result.items[0].holds


def test_retry_cache_fresh_and_complete_request_identity(tmp_path: Path) -> None:
    t = target()
    client = FakeClient([judge_reply(payload()), judge_reply(payload(True))])
    judge = AskJudge(JudgeCache(tmp_path / "cache"), client_factory=lambda: client)
    result, repeated = judge.judge([t, t])
    assert result == repeated
    assert len(client.calls) == 2 and result.verdicts is not None and result.error is None
    assert result.usage == TokenUsage(200, 400, 20, 60)
    cached, = AskJudge(judge.cache, client_factory=no_client).judge([t])
    assert cached.origin == "cache" and cached.verdicts == result.verdicts and cached.usage == result.usage
    path, = (tmp_path / "cache").glob("??/*.json")
    assert path.stat().st_mode & 0o777 == 0o600
    assert t.world.notes[0].parts[0].text not in path.read_text()
    fresh = FakeClient(rubric_reply)
    AskJudge(judge.cache, client_factory=lambda: fresh, fresh=True).judge([t])
    assert len(fresh.calls) == 1
    changed = deepcopy(t.records)
    changed[1]["answer"] += " Extra."
    AskJudge(judge.cache, client_factory=lambda: fresh).judge([replace(t, records=changed)])
    assert len(fresh.calls) == 2


def test_unlocated_counts_survive_cache_and_corrupt_cache_is_replaced(tmp_path: Path) -> None:
    t = target()
    raw = payload(True)
    raw["unsupported"] = [{"quote": "not present", "reason": "No source"}]
    client = FakeClient(lambda _: judge_reply(raw))
    judge = AskJudge(JudgeCache(tmp_path), client_factory=lambda: client)
    first, = judge.judge([t])
    cached, = judge.judge([t])
    assert cached.verdicts == first.verdicts and cached.verdicts.unlocated == 1
    file, = tmp_path.glob("??/*.json")
    entry = json.loads(file.read_text())
    entry["ask_verdicts"] = payload()
    file.write_text(json.dumps(entry))
    replaced, = judge.judge([t])
    assert replaced.origin == "live" and len(client.calls) == 2 and judge.cache.problems


def test_two_invalid_replies_are_unjudged_and_not_cached(tmp_path: Path) -> None:
    client = FakeClient(lambda _: judge_reply(payload()))
    judge = AskJudge(JudgeCache(tmp_path), client_factory=lambda: client)
    result, = judge.judge([target()])
    assert result.verdicts is None and result.error and len(client.calls) == 2
    assert not list(tmp_path.glob("??/*.json"))


def test_scoring_rubric_kinds_and_unsupported_cap() -> None:
    metrics = {"evidence_total": 1, "evidence_satisfied": 1, "min_searches": 0, "min_searches_met": 0,
               "cite_total": 1, "cite_found": 1, "length_factor": 1, "budget_factor": 1,
               "forbidden_mentions": [], "invalid_citations": []}
    items = tuple(ItemVerdict(i, kind, "Fictional item", held, "", "Reason")
                  for i, (kind, held) in enumerate((("must", True), ("must_not", False), ("nice", True)), 1))
    full = Verdicts(items, ())
    assert judged_score(metrics, full) == 1
    missing_must = replace(full, items=(replace(items[0], holds=False), *items[1:]))
    missing_nice = replace(full, items=(*items[:2], replace(items[2], holds=False)))
    held_error = replace(full, items=(items[0], replace(items[1], holds=True), items[2]))
    assert judged_score(metrics, missing_must) == pytest.approx(40 / 85)
    assert judged_score(metrics, missing_nice) == 1
    assert judged_score(metrics, held_error) == pytest.approx((45 / 4 + 40) / 85)
    extra = tuple(Unsupported(str(i), "No source") for i in range(5))
    assert judged_score(metrics, replace(full, unsupported=extra[:3])) == judged_score(metrics, replace(full, unsupported=extra))
    assert judged_score(metrics, full, status="error") == 0
    assert judged_score({**metrics, "length_factor": 0.5, "budget_factor": 0.5}, full) == pytest.approx(65 / 85)


def test_judgeable_allowlist_is_only_builtin() -> None:
    assert JUDGEABLE_DATASETS == {"ask-suite"}


def test_api_errors_never_echo_private_text(tmp_path: Path) -> None:
    import anthropic

    def fail(_: Any) -> Any:
        response = httpx2.Response(401, request=httpx2.Request("POST", "https://example.invalid"))
        raise anthropic.AuthenticationError("PRIVATE NOTES ECHO", response=response, body=None)

    judge = AskJudge(JudgeCache(tmp_path), client_factory=lambda: FakeClient(fail))
    with pytest.raises(JudgeUnavailable) as caught:
        judge.judge([target()])
    assert "PRIVATE" not in str(caught.value) and "API key" in str(caught.value)

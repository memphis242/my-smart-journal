import json

import httpx2
import pytest

from ask_helpers import mini_world
from msj_bench.anthropic_backend import AnthropicBackend, AnthropicBatchBackend, anthropic_http_client
from msj_bench.ask_agent import run_case
from msj_bench.ask_tools import ASK_TOOLS
from msj_bench.run import main
from msj_bench.runpod_client import BenchmarkError

MESSAGES = [{"role": "system", "content": "Summarize."}, {"role": "user", "content": "private transcript"}]


def _stream(text, stop="end_turn"):
    events = [
        {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test",
                                              "content": [], "stop_reason": None, "stop_sequence": None,
                                              "usage": {"input_tokens": 11, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 7}},
        {"type": "message_stop"}]
    return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                           content="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())


def _backend(monkeypatch, handler):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-real-key")
    client = anthropic_http_client(http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    return AnthropicBackend(client, model="claude-test", effort="low")


def test_request_shape_and_usage(monkeypatch):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return _stream("Done.")
    generation = _backend(monkeypatch, handler).generate(MESSAGES, max_tokens=100, schema={"$schema": "x", "type": "object"})
    assert (generation.text, generation.prompt_tokens, generation.completion_tokens, generation.finish_reason) == ("Done.", 11, 7, "stop")
    body, = sent
    assert body["system"] == "Summarize." and [m["role"] for m in body["messages"]] == ["user"]
    assert body["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": {"type": "object"}}}
    assert not {"temperature", "top_p", "top_k", "thinking"} & body.keys()


@pytest.mark.parametrize("stop", ["refusal", "schema_enforcement_failed"])
def test_unusable_stops_are_errors(monkeypatch, stop):
    with pytest.raises(BenchmarkError, match=stop):
        _backend(monkeypatch, lambda request: _stream("partial", stop)).generate(MESSAGES, max_tokens=100)


def test_provider_message_stays_out_of_the_error(monkeypatch):
    def handler(request):
        return httpx2.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": "private transcript"}})
    with pytest.raises(BenchmarkError, match="HTTP 400") as caught:
        _backend(monkeypatch, handler).generate(MESSAGES, max_tokens=100)
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("extra", [[], ["--model", "claude-test"], ["--model", "claude-test", "--reasoning-effort", "on"],
                                   ["--model", "claude-test", "--reasoning-effort", "low", "--temperature", "1"]])
def test_cli_settings_are_validated_before_any_request(tmp_path, monkeypatch, extra):
    def unexpected(**kwargs):
        pytest.fail("invalid settings must be rejected before a client exists")
    monkeypatch.setattr("msj_bench.run.anthropic_http_client", unexpected)
    dataset = tmp_path / "one.json"
    _written = dataset.write_text(json.dumps([{"id": "a", "raw_transcript": "Mira tested v2."}]))
    assert main(["llm", "--set", str(dataset), "--backend", "anthropic", "--tasks", "summarize", "--label", "x",
                 "--out-dir", str(tmp_path / "out"), *extra]) == 1


def test_batch_is_submitted_once_and_failures_are_sent_again(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-real-key")
    submitted, failing = [], [True]

    def handler(request):
        path = request.url.path
        batch = {"id": "msgbatch_1", "type": "message_batch", "processing_status": "ended", "created_at": "2026-01-01T00:00:00Z",
                 "expires_at": "2026-01-02T00:00:00Z", "results_url": "https://api.anthropic.com/v1/messages/batches/msgbatch_1/results",
                 "request_counts": {"processing": 0, "succeeded": 0, "errored": 0, "canceled": 0, "expired": 0}}
        if request.method == "POST":
            submitted.append(json.loads(request.content)["requests"])
            return httpx2.Response(200, json=batch)
        if not path.endswith("/results"):
            return httpx2.Response(200, json=batch)
        rows = []
        for sent in submitted[-1]:
            text = sent["params"]["messages"][0]["content"]
            message = {"id": "m", "type": "message", "role": "assistant", "model": "claude-test", "stop_reason": "end_turn", "stop_sequence": None,
                       "content": [{"type": "text", "text": f"answer to {text}"}], "usage": {"input_tokens": 3, "output_tokens": 4}}
            result = {"type": "expired"} if text == "two" and failing[0] else {"type": "succeeded", "message": message}
            rows.append(json.dumps({"custom_id": sent["custom_id"], "result": result}))
        return httpx2.Response(200, content="\n".join(reversed(rows)).encode())
    requests = [([{"role": "system", "content": "s"}, {"role": "user", "content": text}], None) for text in ("one", "two")]

    def run(wanted):
        client = anthropic_http_client(http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
        backend = AnthropicBatchBackend(client, model="claude-test", effort="low", state=tmp_path / "batch.json")
        backend.submit(wanted, max_tokens=10)
        return backend
    backend = run(requests)
    assert backend.generate(requests[0][0], max_tokens=10).text == "answer to one"
    with pytest.raises(BenchmarkError, match="expired"):
        backend.generate(requests[1][0], max_tokens=10)
    failing[0] = False
    assert run(requests[1:]).generate(requests[1][0], max_tokens=10).text == "answer to two"
    assert [len(batch) for batch in submitted] == [2, 1]
    _again = run(requests[1:])  # the saved batch holds the same requests, so nothing new is paid for
    assert len(submitted) == 2


def _tool_stream(stop="tool_use"):
    blocks = [({"type": "thinking", "thinking": "", "signature": ""}, {"type": "signature_delta", "signature": "sig-1"}),
              ({"type": "tool_use", "id": "toolu_1", "name": "find_text", "input": {}}, {"type": "input_json_delta", "partial_json": '{"text": "x"}'}),
              ({"type": "tool_use", "id": "toolu_2", "name": "find_text", "input": {}}, {"type": "input_json_delta", "partial_json": '{"text": "y"}'})]
    events = [{"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test", "content": [],
                                                    "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 11, "output_tokens": 1}}}]
    for i, (start, delta) in enumerate(blocks):
        events += [{"type": "content_block_start", "index": i, "content_block": start},
                   {"type": "content_block_delta", "index": i, "delta": delta}, {"type": "content_block_stop", "index": i}]
    events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 7}}, {"type": "message_stop"}]
    return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                           content="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode())


def test_ask_conversation_returns_claudes_blocks_unchanged_and_groups_tool_results(monkeypatch):
    world = mini_world()
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return _tool_stream() if len(sent) == 1 else _stream("Answer.")
    case = next(c for c in world.cases if len(c.turns) == 2)
    record = run_case(_backend(monkeypatch, handler), world, case, max_steps=1, allow_thinking=True)
    assert record["status"] == "ok" and [t["answer"] for t in record["turns"]] == ["Answer.", "Answer."]
    first, second, third = sent
    assert [t["name"] for t in first["tools"]] == [t["function"]["name"] for t in ASK_TOOLS] and first["cache_control"]
    assert "tool_choice" not in first and second["tool_choice"] == {"type": "none"}
    assert second["messages"][1] == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "sig-1"},
        {"type": "tool_use", "id": "toolu_1", "name": "find_text", "input": {"text": "x"}},
        {"type": "tool_use", "id": "toolu_2", "name": "find_text", "input": {"text": "y"}}]}
    assert [b["tool_use_id"] for b in second["messages"][2]["content"]] == ["toolu_1", "toolu_2"]
    # Later requests only add to earlier ones; Claude rejects an edited history.
    assert third["messages"][:3] == second["messages"] and [m["role"] for m in third["messages"]] == ["user", "assistant", "user", "assistant", "user"]
    assert "sig-1" not in json.dumps(record)


def test_a_tool_call_cut_off_by_the_token_cap_is_an_error(monkeypatch):
    with pytest.raises(BenchmarkError, match="--max-tokens"):
        _backend(monkeypatch, lambda request: _tool_stream("max_tokens")).chat(MESSAGES, max_tokens=5, tools=ASK_TOOLS)

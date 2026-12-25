import json

import httpx2
import pytest

from msj_bench.anthropic_backend import AnthropicBackend, anthropic_http_client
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

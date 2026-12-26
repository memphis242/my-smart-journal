import json

import httpx
import pytest

from msj_bench.ask_tools import ASK_TOOLS
from msj_bench.hosted_backends import GeminiBackend, ResponsesBackend
from msj_bench.runpod_client import BenchmarkError

START = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
CALL = {"type": "function_call", "id": "fc", "call_id": "c1", "name": "read_note", "arguments": '{"id":"a"}'}
GPT_USAGE = {"input_tokens": 9, "output_tokens": 7, "output_tokens_details": {"reasoning_tokens": 3}}
GEMINI_USAGE = {"promptTokenCount": 9, "candidatesTokenCount": 4, "thoughtsTokenCount": 3}


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k-openai")
    monkeypatch.setenv("GEMINI_API_KEY", "k-gemini")


def scripted(kind, replies):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        status, reply = replies.pop(0)
        return httpx.Response(status, json=reply)
    return kind(httpx.Client(transport=httpx.MockTransport(handler)), model="m", effort="low"), bodies


def gemini(parts, reason="STOP"):
    return {"modelVersion": "m", "responseId": "r", "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": reason}], "usageMetadata": GEMINI_USAGE}


def after_tools(first):
    calls = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}} for c in first.tool_calls]
    return [*START, {"role": "assistant", "content": first.text, "tool_calls": calls, **first.replay},
            *({"role": "tool", "tool_call_id": c.id, "content": "R"} for c in first.tool_calls)]


def test_gpt_reasoning_and_calls_go_back_unchanged():
    output = [{"type": "reasoning", "id": "rs", "encrypted_content": "x"}, CALL]
    answer = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "A"}]}]
    llm, bodies = scripted(ResponsesBackend, [(200, {"status": "completed", "model": "m", "output": o, "usage": GPT_USAGE}) for o in (output, answer)])
    first = llm.chat(START, max_tokens=50, tools=ASK_TOOLS)
    second = llm.chat(after_tools(first), max_tokens=50, tools=ASK_TOOLS, tool_choice="none")
    assert (first.finish_reason, second.text, second.finish_reason) == ("tool_calls", "A", "stop")
    assert (first.prompt_tokens, first.completion_tokens, first.reasoning_tokens) == (9, 7, 3)
    assert bodies[1]["input"][1:] == [*output, {"type": "function_call_output", "call_id": "c1", "output": "R"}]
    assert bodies[0]["store"] is False and bodies[0]["reasoning"] == {"effort": "low"} and "temperature" not in bodies[0]
    assert bodies[1]["tool_choice"] == "none" and len(bodies[0]["tools"]) == len(ASK_TOOLS)


def test_gemini_signatures_go_back_and_thinking_counts_as_output():
    parts = [{"functionCall": {"name": "read_note", "args": {"id": x}}, "thoughtSignature": x} for x in "ab"]
    llm, bodies = scripted(GeminiBackend, [(200, gemini(parts)), (200, gemini([{"text": "plan", "thought": True}, {"text": "A"}]))])
    first = llm.chat(START, max_tokens=50, tools=ASK_TOOLS)
    second = llm.chat(after_tools(first), max_tokens=50, tools=ASK_TOOLS, tool_choice="none")
    assert (second.text, second.finish_reason, first.completion_tokens, first.reasoning_tokens) == ("A", "stop", 7, 3)
    sent = bodies[1]["contents"]
    assert [p["thoughtSignature"] for p in sent[1]["parts"]] == ["a", "b"] and len(sent) == 3
    assert [p["functionResponse"]["id"] for p in sent[2]["parts"]] == [c.id for c in first.tool_calls]
    assert len({c.id for c in first.tool_calls}) == 2 and bodies[1]["toolConfig"] == {"functionCallingConfig": {"mode": "NONE"}}


@pytest.mark.parametrize(("kind", "reply"), [
    (ResponsesBackend, {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "model": "m", "output": [], "usage": GPT_USAGE}),
    (GeminiBackend, gemini([], "MAX_TOKENS"))])
def test_a_capped_answer_is_reported_as_cut_off(kind, reply):
    llm, _ = scripted(kind, [(200, reply)])
    assert llm.generate(START, max_tokens=5).finish_reason == "length"


@pytest.mark.parametrize(("kind", "reply"), [
    (ResponsesBackend, {"status": "completed", "model": "m", "usage": GPT_USAGE, "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "PRIVATE"}]}]}),
    (ResponsesBackend, {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "model": "m", "output": [], "usage": GPT_USAGE}),
    (GeminiBackend, {"promptFeedback": {"blockReason": "SAFETY"}}), (GeminiBackend, gemini([{"text": "PRIVATE"}], "SAFETY")), (GeminiBackend, [])])
def test_unusable_answers_fail_without_their_text(kind, reply):
    llm, _ = scripted(kind, [(200, reply)])
    with pytest.raises(BenchmarkError) as caught:
        llm.generate(START, max_tokens=5)
    assert "PRIVATE" not in str(caught.value)


def test_busy_servers_are_retried_and_errors_hide_messages(monkeypatch):
    llm, bodies = scripted(GeminiBackend, [(503, {}), (429, {}), (200, gemini([{"text": "A"}])), (400, {"error": {"message": "PRIVATE", "status": "INVALID_ARGUMENT"}})])
    monkeypatch.setattr(llm._cancelled, "wait", lambda _: False)
    assert llm.generate(START, max_tokens=5).text == "A" and len(bodies) == 3
    with pytest.raises(BenchmarkError, match="HTTP 400, INVALID_ARGUMENT") as caught:
        llm.generate(START, max_tokens=5)
    assert "PRIVATE" not in str(caught.value) and len(bodies) == 4

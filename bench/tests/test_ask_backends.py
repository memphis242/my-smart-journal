"""Tool-call wire formats, streaming fragments, and privacy for both chat backends."""

import json
from typing import Any

import httpx
import pytest

from msj_bench.ask_tools import ASK_TOOLS
from msj_bench.backends import Generation, OpenAIBackend, RunPodLLM, ToolCall, chat_body, parse_chat, thinking_evidence
from msj_bench.runpod_client import BenchmarkError, RunPodClient


def response(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": "actual",
        "choices": [{"message": message, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 10},
    }


def test_both_backends_send_tools_choice_and_roundtrip_assistant_tool_messages() -> None:
    bodies: list[dict[str, Any]] = []
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "first", "type": "function", "function": {"name": "list_notes", "arguments": "{}"}}],
        },
        {"role": "tool", "content": '{"results":[]}', "tool_call_id": "first"},
    ]
    data = response(
        {"content": None, "tool_calls": [{"function": {"name": "search_notes", "arguments": '{  "query": "flash" }'}}]}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if request.url.host == "pod.test":
            return httpx.Response(200, json={"id": "job", "status": "COMPLETED", "output": data, "executionTime": 50})
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        pod = RunPodLLM(RunPodClient(http, api_key="fake", endpoint_id="test", api_base="https://pod.test"))
        local = OpenAIBackend(http, base_url="http://cpu.test/v1")
        for backend in (pod, local):
            result = backend.chat(messages, max_tokens=77, tools=ASK_TOOLS, tool_choice="auto")
            assert result.text == "" and result.tool_calls == (
                ToolCall("call_1", "search_notes", '{  "query": "flash" }'),
            )
    for body in (bodies[0]["input"]["openai_input"], bodies[1]):
        assert body["tools"] == ASK_TOOLS and body["tool_choice"] == "auto" and body["messages"] == messages
        assert body["max_tokens"] == 77 and "response_format" not in body
    assert bodies[0]["input"]["openai_input"]["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}


def test_parse_preserves_raw_arguments_content_and_generates_unique_missing_ids() -> None:
    data = response(
        {
            "content": "Checking.",
            "tool_calls": [
                {"id": "call_1", "function": {"name": "list_notes", "arguments": "{}"}},
                {"function": {"name": "read_note", "arguments": "{malformed"}},
                {"function": {"name": "find_text", "arguments": '{"text":"x"}'}},
            ],
        }
    )
    parsed = parse_chat(data, 1)
    assert parsed.text == "Checking." and [c.id for c in parsed.tool_calls] == ["call_1", "call_2", "call_3"]
    assert parsed.tool_calls[1].arguments == "{malformed"
    assert parse_chat({"body": json.dumps([data])}, 1).tool_calls == parsed.tool_calls
    assert thinking_evidence(parsed) is None
    assert "completion tokens" in thinking_evidence(
        Generation("", None, 1, completion_tokens=300, tool_calls=parsed.tool_calls)
    )


@pytest.mark.parametrize(
    "calls",
    [
        {},
        [None],
        [{"function": None}],
        [{"function": {"name": 5, "arguments": "{}"}}],
        [{"function": {"name": "list_notes", "arguments": {}}}],
        [{"id": 7, "function": {"name": "list_notes", "arguments": "{}"}}],
        [{"id": "", "function": {"name": "list_notes", "arguments": "{}"}}],
        [{"id": "same", "function": {"name": "list_notes", "arguments": "{}"}}] * 2,
    ],
)
def test_malformed_call_envelopes_are_safe_backend_errors(calls: Any) -> None:
    with pytest.raises(BenchmarkError, match="tool_calls"):
        parse_chat(response({"content": None, "tool_calls": calls}), 1)


def sse(*chunks: dict[str, Any]) -> str:
    return "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"


def test_stream_reassembles_multiple_interleaved_tools_by_index_and_preserves_usage() -> None:
    chunks = [
        {
            "model": "actual",
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": 1, "id": "b", "function": {"name": "read_note", "arguments": '{"id":'}},
                            {"index": 0, "function": {"name": "search_notes", "arguments": '{"que'}},
                        ]
                    }
                }
            ],
        },
        {
            "choices": [
                {
                    "delta": {
                        "content": "Checking",
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": 'ry":"flash"}'}},
                            {"index": 1, "id": None, "type": None, "function": {"name": None, "arguments": '"mn-005"}'}},
                        ],
                    }
                }
            ]
        },
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        {
            "choices": [],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            "timings": {"predicted_per_second": 50},
        },
    ]
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, text=sse(*chunks))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        result = OpenAIBackend(http, base_url="http://cpu.test/v1", stream=True).chat(
            [{"role": "user", "content": "x"}], max_tokens=100, tools=ASK_TOOLS, tool_choice="auto"
        )
    assert result.tool_calls == (
        ToolCall("call_1", "search_notes", '{"query":"flash"}'),
        ToolCall("b", "read_note", '{"id":"mn-005"}'),
    )
    assert result.text == "Checking" and result.prompt_tokens == 100 and result.completion_tokens == 20
    assert result.first_token_s is not None and result.decode_tokens_per_s == 50 and thinking_evidence(result) is None
    assert bodies[0]["stream_options"] == {"include_usage": True} and bodies[0]["tools"] == ASK_TOOLS


@pytest.mark.parametrize(
    "fragment",
    [
        "PRIVATE",
        {"index": True},
        {"index": -1},
        {"index": 0, "function": []},
        {"index": 0, "id": 3},
        {"index": 0, "function": {"name": 4}},
        {"index": 0, "function": {"arguments": {}}},
    ],
)
def test_stream_rejects_malformed_tool_fragments_without_reflecting_content(fragment: Any) -> None:
    text = sse({"choices": [{"delta": {"tool_calls": [fragment]}, "finish_reason": "tool_calls"}]})
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=text))) as http:
        with pytest.raises(BenchmarkError) as caught:
            OpenAIBackend(http, base_url="http://cpu.test/v1", stream=True).chat([], max_tokens=10, tools=ASK_TOOLS)
    assert "PRIVATE" not in str(caught.value)


@pytest.mark.parametrize("backend_name", ["openai", "stream", "runpod"])
def test_ask_errors_and_logs_omit_echoed_provider_text(backend_name: str, caplog: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if backend_name == "stream":
            return httpx.Response(200, text=sse({"error": {"message": "PRIVATE NOTE TEXT", "code": "PRIVATE"}}))
        return httpx.Response(
            400, json={"error": "PRIVATE NOTE TEXT", "detail": "PRIVATE NOTE TEXT", "code": "PRIVATE"}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        backend = (
            RunPodLLM(RunPodClient(http, api_key="fake", endpoint_id="test"))
            if backend_name == "runpod"
            else OpenAIBackend(http, base_url="http://cpu.test/v1", stream=backend_name == "stream")
        )
        with pytest.raises(BenchmarkError) as caught:
            backend.chat([{"role": "user", "content": "PRIVATE NOTE TEXT"}], max_tokens=10, tools=ASK_TOOLS)
    assert "PRIVATE" not in str(caught.value) and "PRIVATE" not in caplog.text


def test_tool_choice_none_and_default_wire_behavior() -> None:
    body = chat_body([], "m", 100, None, passthrough=False, tools=ASK_TOOLS, tool_choice="none")
    assert body["tool_choice"] == "none"
    assert "tools" not in chat_body([], "m", 100, None, passthrough=False)
    calls = (ToolCall("x", "read_note", '{"id":"mn-005"}'),)
    assert thinking_evidence(Generation("", None, 1, completion_tokens=25, tool_calls=calls)) is None


@pytest.mark.parametrize("value", [{}, 0, "", "PRIVATE"])
def test_stream_rejects_non_array_tool_calls_even_when_empty(value: Any) -> None:
    text = sse({"choices": [{"delta": {"tool_calls": value}, "finish_reason": "stop"}]})
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=text))) as http:
        with pytest.raises(BenchmarkError, match="array"):
            OpenAIBackend(http, base_url="http://cpu.test/v1", stream=True).chat([], max_tokens=10, tools=ASK_TOOLS)


@pytest.mark.parametrize("name", ["reasoning", "reasoning_content"])
@pytest.mark.parametrize("stream", [False, True])
def test_reasoning_is_kept_for_replay_under_the_name_the_server_uses(name: str, stream: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if not stream:
            return httpx.Response(200, json=response({"content": "Done.", name: "Look first."}))
        deltas: list[dict[str, Any]] = [{name: "Look "}, {name: "first."}, {"content": "Done."}]
        events = [{"choices": [{"delta": d}]} for d in deltas] + [{"choices": [{"delta": {}, "finish_reason": "stop"}]}]
        return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        backend = OpenAIBackend(http, base_url="http://cpu.test/v1", stream=stream, reasoning_effort="low")
        generation = backend.chat([{"role": "user", "content": "?"}], max_tokens=9, tools=ASK_TOOLS)
    assert generation.text == "Done." and generation.replay == {name: "Look first."}
    assert "Look first." not in repr(generation)

"""worker/handler.py: the request/response contract against a fake llama-server."""

import asyncio
from collections.abc import AsyncIterator, Callable
import json
from typing import Any

import httpx
import pytest

import handler

CHAT_REPLY = {"id": "c1", "model": "org/m:Q4", "choices": [{"index": 0, "finish_reason": "stop",
              "message": {"role": "assistant", "content": "hello"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}


def run(job: dict[str, Any], respond: Callable[[httpx.Request], httpx.Response],
        image_tag: str | None = None) -> tuple[list[Any], list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(request)

    async def collect() -> list[Any]:
        async with httpx.AsyncClient(base_url="http://llama", transport=httpx.MockTransport(transport)) as client:
            return [item async for item in handler.handle(client, job, image_tag=image_tag)]

    return asyncio.run(collect()), seen


def ok(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/models":
        return httpx.Response(200, json={"data": [{"id": "org/m:Q4"}]})
    return httpx.Response(200, json=CHAT_REPLY)


def test_chat_is_forwarded_with_extra_body_merged_and_sdk_keys_dropped() -> None:
    job = {"openai_route": "/v1/chat/completions", "openai_input": {
        "model": "any", "max_tokens": 5, "stream": False, "timeout": 3, "extra_headers": {"x": "y"},
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        "messages": [{"role": "user", "content": "hi"}]}}
    items, seen = run(job, ok)
    assert items == [CHAT_REPLY]
    body = json.loads(seen[0].content)
    assert seen[0].url.path == "/v1/chat/completions"
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["max_tokens"] == 5 and body["messages"][0]["content"] == "hi"
    assert not {"extra_body", "extra_headers", "timeout"} & set(body)


def test_models_route_lists_models() -> None:
    items, _ = run({"openai_route": "/v1/models"}, ok)
    assert items == [{"object": "list", "data": [{"id": "org/m:Q4"}]}]


def test_legacy_messages_and_prompt_use_the_first_model() -> None:
    items, seen = run({"messages": [{"role": "user", "content": "hi"}]}, ok)
    assert items == [CHAT_REPLY]
    assert json.loads(seen[-1].content) == {"model": "org/m:Q4", "messages": [{"role": "user", "content": "hi"}],
                                            "stream": False}
    _, seen = run({"prompt": "hi"}, ok)
    assert seen[-1].url.path == "/v1/completions" and json.loads(seen[-1].content)["prompt"] == "hi"


def test_streaming_yields_data_lines_then_done() -> None:
    sse = 'data: {"a": 1}\n\ndata: {"a": 2}\n\ndata: [DONE]\n\n'

    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    items, _ = run({"openai_route": "/v1/chat/completions", "openai_input": {"stream": True, "messages": []}}, respond)
    assert items == ['data: {"a":1}\n\n', 'data: {"a":2}\n\n', "data: [DONE]"]


def test_bad_route_and_bad_input_yield_errors() -> None:
    items, seen = run({"openai_route": "/v1/embeddings", "openai_input": {}}, ok)
    assert "invalid route" in items[0]["error"] and not seen
    items, _ = run({"openai_route": "/v1/chat/completions", "openai_input": "x"}, ok)
    assert "openai_input must be an object" in items[0]["error"]
    items, _ = run({}, ok)
    assert "unsupported job input" in items[0]["error"]


def test_upstream_error_status_is_reported_with_its_message() -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Expected 'messages' to be an array"}})

    items, _ = run({"openai_route": "/v1/chat/completions", "openai_input": {"messages": 1}}, respond)
    assert items == [{"error": "llama-server returned HTTP 400: Expected 'messages' to be an array"}]


def test_unreachable_and_timeout_and_garbage_are_errors_not_exceptions() -> None:
    job = {"openai_route": "/v1/chat/completions", "openai_input": {"messages": []}}

    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    def slow(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    assert "cannot reach llama-server" in run(job, refuse)[0][0]["error"]
    assert "did not answer in time" in run(job, slow)[0][0]["error"]
    assert "unexpected llama-server response" in run(job, lambda _: httpx.Response(200, text="not json"))[0][0]["error"]


def test_models_route_reports_the_image_tag_only_when_known() -> None:
    items, _ = run({"openai_route": "/v1/models"}, ok, image_tag="b1-abc1234")
    assert items[0]["msj_image_tag"] == "b1-abc1234" and items[0]["data"] == [{"id": "org/m:Q4"}]
    items, _ = run({"openai_route": "/v1/models"}, ok)
    assert "msj_image_tag" not in items[0]


def test_models_lookup_failure_for_legacy_input_uses_the_upstream_message() -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "Loading model"}})

    items, _ = run({"prompt": "hi"}, respond)
    assert items == [{"error": "llama-server returned HTTP 503: Loading model"}]


def test_transport_errors_keep_a_bounded_cause() -> None:
    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused " + "x" * 5000)

    error = run({"openai_route": "/v1/chat/completions", "openai_input": {"messages": []}}, refuse)[0][0]["error"]
    assert "ConnectError: connection refused" in error and len(error) < 2100


def test_runpod_sdk_turns_an_error_item_into_a_failed_job(monkeypatch: pytest.MonkeyPatch) -> None:
    rp_job = pytest.importorskip("runpod.serverless.modules.rp_job")

    async def run_job(job: dict[str, Any]) -> AsyncIterator[Any]:
        transport = httpx.MockTransport(ok)
        async with httpx.AsyncClient(base_url="http://llama", transport=transport) as client:
            async for item in handler.handle(client, job["input"]):
                yield item

    async def ignore(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(rp_job, "send_result", ignore)
    monkeypatch.setattr(rp_job, "stream_result", ignore)
    config = {"handler": run_job, "return_aggregate_stream": True}

    async def submit(payload: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = await rp_job.handle_job(None, config, {"id": "j1", "input": payload})
        return result

    good = asyncio.run(submit({"openai_route": "/v1/chat/completions", "openai_input": {"messages": []}}))
    assert good == {"output": [CHAT_REPLY]}
    bad = asyncio.run(submit({"openai_route": "/v1/embeddings", "openai_input": {}}))
    assert set(bad) == {"error"} and "invalid route" in bad["error"]

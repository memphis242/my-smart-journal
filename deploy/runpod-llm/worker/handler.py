"""RunPod job handler: proxies OpenAI-style requests to the local llama-server.

Request/response contract (relied on by the backend provider and the benchmark harness):

* ``{"openai_route": "/v1/chat/completions" | "/v1/completions" | "/v1/models",
  "openai_input": {...}}`` is forwarded to llama-server. ``openai_input["extra_body"]`` is
  merged into the top level of the request body (OpenAI SDK semantics).
* ``{"messages": [...]}`` or ``{"prompt": "..."}`` (with optional ``"stream"``) is the legacy
  shorthand for a chat or text completion on the server's first model.
* A non-streamed result is yielded once as the server's JSON object, so the aggregated job
  output is a one-element list. A streamed result is yielded as ``"data: <json>\\n\\n"``
  strings followed by ``"data: [DONE]"``.
* Any failure is yielded as ``{"error": "<message>"}`` rather than raised.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
import json
from typing import Any

import httpx

SUPPORTED_ROUTES = ("/v1/models", "/v1/chat/completions", "/v1/completions")
# SDK-only keyword arguments of the OpenAI client; they never reach the server body.
_SDK_ONLY_KEYS = frozenset({"extra_body", "extra_headers", "extra_query", "timeout"})
_ERROR_TEXT_LIMIT = 2000


def _error(message: str) -> dict[str, str]:
    return {"error": message}


def _bounded(text: str) -> str:
    return text if len(text) <= _ERROR_TEXT_LIMIT else f"{text[:_ERROR_TEXT_LIMIT]}... (truncated)"


def request_body(openai_input: Mapping[str, Any]) -> dict[str, Any]:
    """Server request body: the input without SDK-only keys, plus ``extra_body`` merged on top."""
    body = {key: value for key, value in openai_input.items() if key not in _SDK_ONLY_KEYS}
    extra = openai_input.get("extra_body")
    if isinstance(extra, Mapping):
        body.update(extra)
    return body


def _upstream_error(response: httpx.Response) -> dict[str, str]:
    detail = ""
    try:
        parsed = response.json()
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        error = parsed.get("error")
        detail = str(error.get("message", error) if isinstance(error, dict) else error or "")
    if not detail:
        detail = response.text
    return _error(_bounded(f"llama-server returned HTTP {response.status_code}: {detail}"))


async def _first_model_id(client: httpx.AsyncClient) -> str:
    response = await client.get("/v1/models")
    response.raise_for_status()
    return str(response.json()["data"][0]["id"])


def _normalize(job_input: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]] | dict[str, str]:
    route = job_input.get("openai_route")
    if route is None:
        return _error(
            "unsupported job input: send openai_route and openai_input, or messages, or prompt"
        )
    if route not in SUPPORTED_ROUTES:
        return _error(f"invalid route {route!r}; supported routes: {', '.join(SUPPORTED_ROUTES)}")
    openai_input = job_input.get("openai_input")
    if route != "/v1/models" and not isinstance(openai_input, Mapping):
        return _error(f"openai_input must be an object for route {route}")
    return route, openai_input if isinstance(openai_input, Mapping) else {}


async def handle(
    client: httpx.AsyncClient, job_input: Mapping[str, Any], *, image_tag: str | None = None
) -> AsyncIterator[Any]:
    """Yield the job result(s) for one job input; never raises for request-level failures.

    ``image_tag`` is the deployed image's tag; the ``/v1/models`` result carries it as the extra
    top-level field ``msj_image_tag`` so a deploy can confirm which worker version answered.
    """
    try:
        if "openai_route" not in job_input and ("messages" in job_input or "prompt" in job_input):
            model = await _first_model_id(client)
            stream = bool(job_input.get("stream", False))
            if "messages" in job_input:
                job_input = {
                    "openai_route": "/v1/chat/completions",
                    "openai_input": {"model": model, "messages": job_input["messages"], "stream": stream},
                }
            else:
                job_input = {
                    "openai_route": "/v1/completions",
                    "openai_input": {"model": model, "prompt": job_input["prompt"], "stream": stream},
                }
        normalized = _normalize(job_input)
        if isinstance(normalized, dict):
            yield normalized
            return
        route, openai_input = normalized
        if route == "/v1/models":
            response = await client.get("/v1/models")
            if not response.is_success:
                yield _upstream_error(response)
                return
            result: dict[str, Any] = {"object": "list", "data": response.json().get("data", [])}
            if image_tag:
                result["msj_image_tag"] = image_tag
            yield result
            return
        body = request_body(openai_input)
        if not body.get("stream"):
            response = await client.post(route, json=body)
            if not response.is_success:
                yield _upstream_error(response)
                return
            yield response.json()
            return
        async with client.stream("POST", route, json=body) as response:
            if not response.is_success:
                await response.aread()
                yield _upstream_error(response)
                return
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if payload == "[DONE]":
                    break
                yield "data: " + json.dumps(json.loads(payload), separators=(",", ":")) + "\n\n"
        yield "data: [DONE]"
    except httpx.HTTPStatusError as exc:
        yield _upstream_error(exc.response)
    except httpx.TimeoutException as exc:
        yield _error(_bounded(f"llama-server did not answer in time ({type(exc).__name__}: {exc}); "
                              "the request exceeded the worker's timeout"))
    except httpx.HTTPError as exc:
        yield _error(_bounded(f"cannot reach llama-server: {type(exc).__name__}: {exc}"))
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        yield _error(f"unexpected llama-server response: {type(exc).__name__}: {_bounded(str(exc))}")

"""Claude models through the Anthropic Messages API, as a reference point for the self-hosted candidates."""

from collections.abc import Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Final

import anthropic

from .backends import Generation, Message, ToolCall
from .runpod_client import BenchmarkError

CLAUDE_EFFORTS: Final = ("low", "medium", "high", "xhigh")
MAX_RETRIES: Final = 6
TIMEOUT_S: Final = 900.0
BATCH_POLL_S: Final = 30.0


def anthropic_http_client(*, http_client: Any = None) -> anthropic.Anthropic:
    """The live client; `http_client` lets tests answer requests without a network."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise BenchmarkError("Set ANTHROPIC_API_KEY in the environment before using --backend anthropic")
    return anthropic.Anthropic(api_key=key, max_retries=MAX_RETRIES, timeout=TIMEOUT_S, http_client=http_client)


def message_request(messages: Sequence[Message], model: str, max_tokens: int, schema: Mapping[str, Any] | None,
                    effort: str) -> dict[str, Any]:
    """The request body. Claude takes neither sampling settings nor a switch that turns thinking off."""
    assert messages and messages[0]["role"] == "system", "every task prompt starts with its system message"
    assert effort in CLAUDE_EFFORTS, effort
    output: dict[str, Any] = {"effort": effort}
    if schema is not None:
        output["format"] = {"type": "json_schema", "schema": {k: v for k, v in schema.items() if k != "$schema"}}
    return {"model": model, "max_tokens": max_tokens, "system": messages[0]["content"],
            "messages": [dict(message) for message in messages[1:]], "output_config": output}


def chat_request(messages: Sequence[Message], model: str, max_tokens: int, effort: str,
                 tools: Sequence[Mapping[str, Any]], tool_choice: str | Mapping[str, Any] | None) -> dict[str, Any]:
    """A conversation with tools. Claude's own turns go back exactly as they came, thinking blocks included.

    Every request repeats the conversation so far, so the prompt cache is on; it makes the repeated part cheap.
    """
    assert tool_choice in (None, "none"), tool_choice
    turns: list[dict[str, Any]] = []
    for message in messages[1:]:
        match message["role"]:
            case "tool":
                block = {"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message["content"]}
                # The results of parallel calls belong in one user message.
                if turns[-1]["role"] == "user":
                    turns[-1]["content"].append(block)
                else:
                    turns.append({"role": "user", "content": [block]})
            case "assistant":
                turns.append({"role": "assistant", "content": message["claude_content"]})
            case role:
                assert role == "user", role
                turns.append({"role": "user", "content": [{"type": "text", "text": message["content"]}]})
    body = message_request(messages[:1], model, max_tokens, None, effort)
    body.update(messages=turns, cache_control={"type": "ephemeral"},
                tools=[{"name": tool["function"]["name"], "description": tool["function"]["description"],
                        "input_schema": tool["function"]["parameters"]} for tool in tools])
    if tool_choice == "none":
        body["tool_choice"] = {"type": "none"}
    return body


def _failure(exc: anthropic.APIError) -> str:
    """Status and machine code only: provider messages can quote the request."""
    kind = getattr(exc, "type", None)
    code = f", {kind}" if isinstance(kind, str) else ""
    match exc:
        case anthropic.AuthenticationError():
            return f"Anthropic rejected the API key (HTTP 401{code}); check ANTHROPIC_API_KEY"
        case anthropic.RateLimitError():
            return f"Still rate limited after {MAX_RETRIES} retries (HTTP 429{code}); lower --concurrency and resume the run"
        case anthropic.APIStatusError():
            return f"Anthropic API error (HTTP {exc.status_code}{code}); a 400 can also mean the account is out of credits"
        case anthropic.APITimeoutError():
            return f"The Anthropic API timed out after {MAX_RETRIES} retries"
        case _:
            return f"Anthropic API request failed ({type(exc).__name__}); check the network and resume the run"


def parse_message(message: Any, wall_time_s: float, *, first_token_s: float | None = None) -> Generation:
    match message.stop_reason:
        case "end_turn" | "stop_sequence":
            finish = "stop"
        case "tool_use":
            finish = "tool_calls"
        case "max_tokens":
            finish = "length"
        case reason:
            raise BenchmarkError(f"Claude stopped without a usable answer (stop_reason {reason})")
    calls = tuple(ToolCall(block.id, block.name, json.dumps(block.input, ensure_ascii=False))
                  for block in message.content if block.type == "tool_use")
    if calls and finish != "tool_calls":
        raise BenchmarkError(f"Claude stopped inside a tool call (stop_reason {message.stop_reason}); raise --max-tokens (ask: also --step-max-tokens)")
    usage = message.usage
    thinking = getattr(getattr(usage, "output_tokens_details", None), "thinking_tokens", None)
    return Generation(
        text="".join(block.text for block in message.content if block.type == "text"), model=message.model,
        wall_time_s=wall_time_s, finish_reason=finish, first_token_s=first_token_s,
        prompt_tokens=usage.input_tokens + (usage.cache_creation_input_tokens or 0) + (usage.cache_read_input_tokens or 0),
        completion_tokens=usage.output_tokens, reasoning_tokens=thinking if isinstance(thinking, int) else None,
        tool_calls=calls, replay={"claude_content": [block.to_dict() for block in message.content]})


class AnthropicBackend:
    """No fallback model is requested: a refusal must count against the model under test, not be answered by another."""

    def __init__(self, client: anthropic.Anthropic, *, model: str, effort: str,
                 cancelled: threading.Event | None = None) -> None:
        self._client = client
        self._model = model
        self._effort = effort
        self._cancelled = cancelled if cancelled is not None else threading.Event()

    def generate(self, messages: Sequence[Message], *, max_tokens: int,
                 schema: Mapping[str, Any] | None = None) -> Generation:
        if max_tokens <= 0:
            raise BenchmarkError("max_tokens must be positive")
        return self._send(message_request(messages, self._model, max_tokens, schema, self._effort))

    def chat(self, messages: Sequence[Message], *, max_tokens: int,
             tools: Sequence[Mapping[str, Any]], tool_choice: str | Mapping[str, Any] | None = None) -> Generation:
        if max_tokens <= 0:
            raise BenchmarkError("max_tokens must be positive")
        return self._send(chat_request(messages, self._model, max_tokens, self._effort, tools, tool_choice))

    def _send(self, body: Mapping[str, Any]) -> Generation:
        if self._cancelled.is_set():
            raise BenchmarkError("Request cancelled")
        started = time.monotonic()
        first: float | None = None
        try:
            with self._client.messages.stream(**body) as stream:
                for event in stream:
                    if self._cancelled.is_set():
                        raise BenchmarkError("Request cancelled")
                    if first is None and event.type == "content_block_delta":
                        first = time.monotonic() - started
                message = stream.get_final_message()
        except anthropic.APIError as exc:
            raise BenchmarkError(_failure(exc)) from None
        return parse_message(message, time.monotonic() - started, first_token_s=first)


class AnthropicBatchBackend:
    """Half-price requests through the Message Batches API: submitted together, then answered from the results.

    `state` keeps the batch id on disk from the moment it exists, so a resumed run collects a batch it has already
    paid for. Batch answers carry no timing.
    """

    def __init__(self, client: anthropic.Anthropic, *, model: str, effort: str, state: Path) -> None:
        self._client = client
        self._model = model
        self._effort = effort
        self._state = state
        self._results: dict[str, Generation | str] = {}

    def _keyed(self, messages: Sequence[Message], max_tokens: int, schema: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]]:
        body = message_request(messages, self._model, max_tokens, schema, self._effort)
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:48], body

    def submit(self, requests: Sequence[tuple[Sequence[Message], Mapping[str, Any] | None]], *, max_tokens: int) -> None:
        """Send every request, or pick up the saved batch when it holds exactly these requests, and wait for the end."""
        bodies = dict(self._keyed(messages, max_tokens, schema) for messages, schema in requests)
        if not bodies:
            return
        try:
            saved = json.loads(self._state.read_text(encoding="utf-8")) if self._state.exists() else None
            if saved is not None and set(saved["keys"]) == set(bodies):
                batch_id = saved["id"]
                print(f"Batch: collecting {batch_id}, submitted earlier", flush=True)
            else:
                batch_id = self._client.messages.batches.create(
                    requests=[{"custom_id": key, "params": body} for key, body in bodies.items()]).id  # type: ignore[typeddict-item]
                _written = self._state.write_text(json.dumps({"id": batch_id, "keys": sorted(bodies)}), encoding="utf-8")
                print(f"Batch: submitted {len(bodies)} requests as {batch_id}", flush=True)
            while self._client.messages.batches.retrieve(batch_id).processing_status != "ended":
                time.sleep(BATCH_POLL_S)
            for row in self._client.messages.batches.results(batch_id):
                self._results[row.custom_id] = _batch_result(row.result)
        except anthropic.APIError as exc:
            raise BenchmarkError(f"{_failure(exc)}. A submitted batch is kept: resume the run to collect it") from None
        # A finished batch that lost requests must not be collected again: the next resume submits those anew.
        if any(isinstance(result, str) for result in self._results.values()):
            self._state.unlink()

    def generate(self, messages: Sequence[Message], *, max_tokens: int,
                 schema: Mapping[str, Any] | None = None) -> Generation:
        result = self._results.get(self._keyed(messages, max_tokens, schema)[0], "the batch returned no result for this request")
        if isinstance(result, str):
            raise BenchmarkError(f"Batch request failed: {result}")
        return result


def _batch_result(result: Any) -> Generation | str:
    """The answer, or the reason there is none (machine codes only)."""
    match result.type:
        case "succeeded":
            try:
                return parse_message(result.message, 0.0)
            except BenchmarkError as exc:
                return str(exc)
        case "errored":
            return f"errored ({getattr(result.error.error, 'type', 'unknown')})"
        case kind:
            return str(kind)

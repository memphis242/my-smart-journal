"""Claude models through the Anthropic Messages API, as a reference point for the self-hosted candidates."""

from collections.abc import Mapping, Sequence
import os
import threading
import time
from typing import Any, Final

import anthropic

from .backends import Generation, Message
from .runpod_client import BenchmarkError

CLAUDE_EFFORTS: Final = ("low", "medium", "high", "xhigh")
MAX_RETRIES: Final = 6
TIMEOUT_S: Final = 900.0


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
        started = time.monotonic()
        first: float | None = None
        try:
            with self._client.messages.stream(**message_request(messages, self._model, max_tokens, schema, self._effort)) as stream:
                for event in stream:
                    if self._cancelled.is_set():
                        raise BenchmarkError("Request cancelled")
                    if first is None and event.type == "content_block_delta":
                        first = time.monotonic() - started
                message = stream.get_final_message()
        except anthropic.APIError as exc:
            raise BenchmarkError(_failure(exc)) from None
        match message.stop_reason:
            case "end_turn" | "stop_sequence":
                finish = "stop"
            case "max_tokens":
                finish = "length"
            case reason:
                raise BenchmarkError(f"Claude stopped without a usable answer (stop_reason {reason})")
        usage = message.usage
        details = getattr(usage, "output_tokens_details", None)
        thinking = getattr(details, "thinking_tokens", None)
        return Generation(
            text="".join(block.text for block in message.content if block.type == "text"), model=message.model,
            wall_time_s=time.monotonic() - started, finish_reason=finish, first_token_s=first,
            prompt_tokens=usage.input_tokens + (usage.cache_creation_input_tokens or 0) + (usage.cache_read_input_tokens or 0),
            completion_tokens=usage.output_tokens, reasoning_tokens=thinking if isinstance(thinking, int) else None)

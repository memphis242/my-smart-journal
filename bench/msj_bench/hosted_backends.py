"""GPT through OpenAI's Responses API and Gemini through Google's own API, as reference points for the self-hosted candidates.

Both keep the model's reasoning across tool calls only when its earlier output is sent back unchanged, which the
OpenAI-compatible chat endpoints of these two providers do not offer together with tools and complete token counts.
No sampling settings are sent: the providers' defaults apply.
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
import json
import os
import random
import threading
import time
from typing import Any, Final

import httpx

from .backends import Generation, Message, ToolCall
from .runpod_client import BenchmarkError

HOSTED_EFFORTS: Final = ("low", "medium", "high", "xhigh")
MAX_RETRIES: Final = 6
MAX_WAIT_S: Final = 60.0
TIMEOUT_S: Final = 900.0
RETRIED_STATUS: Final = frozenset({408, 409, 429, 500, 502, 503, 504})
OPENAI_URL: Final = "https://api.openai.com/v1/responses"
GEMINI_URL: Final = "https://generativelanguage.googleapis.com/v1beta/models"


def _required_key(name: str) -> str:
    key = os.environ.get(name, "").strip()
    if not key:
        raise BenchmarkError(f"Set {name} in the environment before using this backend")
    return key


def _machine_code(response: httpx.Response) -> str:
    """Machine codes only: provider messages can quote the request."""
    try:
        error = response.json()["error"]
        code = error.get("code") if isinstance(error.get("code"), str) else error.get("status") or error.get("type")
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""
    return f", {code}" if isinstance(code, str) else ""


class HostedBackend(ABC):
    provider: str

    def __init__(self, http: httpx.Client, *, model: str, effort: str, cancelled: threading.Event | None = None) -> None:
        assert effort in HOSTED_EFFORTS, effort
        self._http = http
        self._model = model
        self._effort = effort
        self._cancelled = cancelled if cancelled is not None else threading.Event()

    def generate(self, messages: Sequence[Message], *, max_tokens: int, schema: Mapping[str, Any] | None = None) -> Generation:
        if schema is not None:
            raise BenchmarkError(f"The {self.provider} backend takes schemas in the prompt; use --json-mode prompt")
        return self._send(messages, max_tokens, (), None)

    def chat(self, messages: Sequence[Message], *, max_tokens: int, tools: Sequence[Mapping[str, Any]],
             tool_choice: str | Mapping[str, Any] | None = None) -> Generation:
        assert tool_choice in (None, "none"), tool_choice
        return self._send(messages, max_tokens, tools, tool_choice)

    def _send(self, messages: Sequence[Message], max_tokens: int, tools: Sequence[Mapping[str, Any]], tool_choice: Any) -> Generation:
        if max_tokens <= 0:
            raise BenchmarkError("max_tokens must be positive")
        assert messages and messages[0]["role"] == "system", "every task prompt starts with its system message"
        body = self.request_body(messages, max_tokens, tools, tool_choice)
        started = time.monotonic()
        data = self._post(body)
        try:
            return self.parse(data, time.monotonic() - started)
        except (KeyError, IndexError, TypeError, AttributeError):
            raise BenchmarkError(f"{self.provider} returned a response in an unexpected format") from None

    def _post(self, body: Mapping[str, Any]) -> Any:
        for attempt in range(MAX_RETRIES + 1):
            if self._cancelled.is_set():
                raise BenchmarkError("Request cancelled")
            wait = min(MAX_WAIT_S, 2.0 ** attempt) * random.uniform(0.75, 1.25)
            try:
                response = self._http.post(self.url(), headers=self.headers(), json=dict(body), timeout=TIMEOUT_S)
            except httpx.HTTPError as exc:
                failure = f"{self.provider} request failed ({type(exc).__name__})"
            else:
                if response.is_success:
                    try:
                        return response.json()
                    except ValueError:
                        raise BenchmarkError(f"{self.provider} returned invalid JSON") from None
                failure = f"{self.provider} API error (HTTP {response.status_code}{_machine_code(response)})"
                if response.status_code not in RETRIED_STATUS or "insufficient_quota" in failure:
                    raise BenchmarkError(failure)
                try:
                    wait = max(wait, min(MAX_WAIT_S, float(response.headers.get("retry-after", 0))))
                except ValueError:
                    pass
            if attempt < MAX_RETRIES and self._cancelled.wait(wait):
                raise BenchmarkError("Request cancelled")
        raise BenchmarkError(f"{failure} after {MAX_RETRIES} retries; lower --concurrency or resume the run")

    @abstractmethod
    def url(self) -> str: ...

    @abstractmethod
    def headers(self) -> dict[str, str]: ...

    @abstractmethod
    def request_body(self, messages: Sequence[Message], max_tokens: int, tools: Sequence[Mapping[str, Any]], tool_choice: Any) -> dict[str, Any]: ...

    @abstractmethod
    def parse(self, data: Any, wall_time_s: float) -> Generation: ...


class ResponsesBackend(HostedBackend):
    provider = "OpenAI"

    def url(self) -> str:
        return OPENAI_URL

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {_required_key('OPENAI_API_KEY')}"}

    def request_body(self, messages: Sequence[Message], max_tokens: int, tools: Sequence[Mapping[str, Any]], tool_choice: Any) -> dict[str, Any]:
        turns: list[dict[str, Any]] = []
        for message in messages[1:]:
            match message["role"]:
                case "tool":
                    turns.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": message["content"]})
                case "assistant" if "openai_output" in message:
                    turns.extend(message["openai_output"])
                case role:
                    turns.append({"role": role, "content": message["content"]})
        # Nothing is stored at OpenAI, so the reasoning travels with the conversation in encrypted form.
        body: dict[str, Any] = {"model": self._model, "instructions": messages[0]["content"], "input": turns, "max_output_tokens": max_tokens,
                                "reasoning": {"effort": self._effort}, "store": False, "include": ["reasoning.encrypted_content"]}
        if tools:
            body["tools"] = [{"type": "function", "strict": False, "name": tool["function"]["name"], "description": tool["function"]["description"],
                              "parameters": tool["function"]["parameters"]} for tool in tools]
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
        return body

    def parse(self, data: Any, wall_time_s: float) -> Generation:
        output = data["output"]
        calls = tuple(ToolCall(item["call_id"], item["name"], item["arguments"]) for item in output if item["type"] == "function_call")
        parts = [part for item in output if item["type"] == "message" for part in item["content"]]
        if any(part["type"] == "refusal" for part in parts):
            raise BenchmarkError("GPT refused the request")
        reason = (data.get("incomplete_details") or {}).get("reason")
        match data["status"], reason:
            case "completed", _:
                finish = "tool_calls" if calls else "stop"
            case "incomplete", "max_output_tokens":
                finish = "length"
                if calls:
                    raise BenchmarkError("GPT reached the output cap inside a tool call; raise --max-tokens (ask: also --step-max-tokens)")
            case status, _:
                raise BenchmarkError(f"GPT stopped without a usable answer (status {status}, reason {reason})")
        usage = data["usage"]
        return Generation(text="".join(part["text"] for part in parts if part["type"] == "output_text"), model=data["model"],
                          wall_time_s=wall_time_s, finish_reason=finish, prompt_tokens=usage["input_tokens"],
                          completion_tokens=usage["output_tokens"], reasoning_tokens=usage["output_tokens_details"]["reasoning_tokens"],
                          tool_calls=calls, replay={"openai_output": output})


class GeminiBackend(HostedBackend):
    provider = "Gemini"

    def url(self) -> str:
        return f"{GEMINI_URL}/{self._model}:generateContent"

    def headers(self) -> dict[str, str]:
        return {"x-goog-api-key": _required_key("GEMINI_API_KEY")}

    def request_body(self, messages: Sequence[Message], max_tokens: int, tools: Sequence[Mapping[str, Any]], tool_choice: Any) -> dict[str, Any]:
        contents: list[dict[str, Any]] = []
        names: dict[str, str] = {}
        for message in messages[1:]:
            for call in message.get("tool_calls", []):
                names[call["id"]] = call["function"]["name"]
            match message["role"]:
                case "tool":
                    cid = message["tool_call_id"]
                    part = {"functionResponse": {"id": cid, "name": names[cid], "response": {"result": message["content"]}}}
                    # The results of parallel calls belong in one user turn.
                    if "functionResponse" in contents[-1]["parts"][-1]:
                        contents[-1]["parts"].append(part)
                    else:
                        contents.append({"role": "user", "parts": [part]})
                case "assistant" if "gemini_content" in message:
                    contents.append(message["gemini_content"])
                case role:
                    contents.append({"role": "model" if role == "assistant" else "user", "parts": [{"text": message["content"]}]})
        body: dict[str, Any] = {"systemInstruction": {"parts": [{"text": messages[0]["content"]}]}, "contents": contents,
                                "generationConfig": {"maxOutputTokens": max_tokens, "thinkingConfig": {"thinkingLevel": self._effort}}}
        if tools:
            body["tools"] = [{"functionDeclarations": [{"name": tool["function"]["name"], "description": tool["function"]["description"],
                                                        "parametersJsonSchema": tool["function"]["parameters"]} for tool in tools]}]
        if tool_choice == "none":
            body["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
        return body

    def parse(self, data: Any, wall_time_s: float) -> Generation:
        if not data.get("candidates"):
            raise BenchmarkError(f"Gemini gave no answer (block reason {(data.get('promptFeedback') or {}).get('blockReason')})")
        candidate = data["candidates"][0]
        content = candidate.get("content") or {}
        parts = content.get("parts") or []
        # Every id must be there and unique, because the results refer to it.
        for number, part in enumerate(parts, 1):
            if "functionCall" in part:
                part["functionCall"].setdefault("id", f"call_{data.get('responseId', '')}_{number}")
        calls = tuple(ToolCall(part["functionCall"]["id"], part["functionCall"]["name"], json.dumps(part["functionCall"].get("args") or {}, ensure_ascii=False))
                      for part in parts if "functionCall" in part)
        match candidate.get("finishReason"):
            case "STOP":
                finish = "tool_calls" if calls else "stop"
            case "MAX_TOKENS" if not calls:
                finish = "length"
            case reason:
                raise BenchmarkError(f"Gemini stopped without a usable answer (finish reason {reason})")
        usage = data["usageMetadata"]
        thinking = usage.get("thoughtsTokenCount", 0)
        # Without parts there is nothing to send back: the plain text form is used instead.
        replay = {"gemini_content": {"role": "model", "parts": parts}} if parts else {}
        return Generation(text="".join(part["text"] for part in parts if "text" in part and not part.get("thought")), model=data.get("modelVersion"),
                          wall_time_s=wall_time_s, finish_reason=finish, prompt_tokens=usage["promptTokenCount"],
                          completion_tokens=usage.get("candidatesTokenCount", 0) + thinking, reasoning_tokens=thinking,
                          tool_calls=calls, replay=replay)


HOSTED_BACKENDS: Final[Mapping[str, type[HostedBackend]]] = {"openai-responses": ResponsesBackend, "gemini": GeminiBackend}

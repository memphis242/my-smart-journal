"""Wire formats for faster-whisper, llama.cpp passthrough, and local chat servers."""

import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Final, NamedTuple, NotRequired, Protocol, TypedDict

import httpx

from .runpod_client import BenchmarkError, JobResult, RunPodClient, http_error_message, parse_provider_error, request_json

# Reasoning markup that reaches the visible answer when a chat template ignores enable_thinking=false.
THINKING_TAG_RE: Final = re.compile(
    r"</?think(?:ing)?>|<\|?channel\|?>|<\|?(?:start|begin|end)_of_(?:thought|thinking)\|?>|<unused\d+>|\u25c1/?think\u25b7",
    re.IGNORECASE)


# Reasoning blocks that lead the content or stand on their own lines.
_THINKING_BLOCKS: Final = (
    r"<think(?:ing)?>.*?</think(?:ing)?>",
    r"<\|?channel\|?>\s*thought.*?<\|?channel\|?>",
)
_LEADING_BLOCK_RES: Final = tuple(re.compile(r"\A\s*" + block, re.IGNORECASE | re.DOTALL) for block in _THINKING_BLOCKS)
_STANDALONE_BLOCK_RES: Final = tuple(
    re.compile(r"(?:^|(?<=\n))[ \t]*" + block + r"[ \t]*(?:\n|\Z)", re.IGNORECASE | re.DOTALL) for block in _THINKING_BLOCKS)
# A lone closing tag means the chat template opened the block itself, so everything before it is reasoning.
_LEADING_LONE_CLOSE_RE: Final = re.compile(r"\A(?:(?!<think(?:ing)?>).)*?</think(?:ing)?>", re.IGNORECASE | re.DOTALL)
# Harmony: reasoning arrives on an analysis channel and the answer on the final channel.
_HARMONY_FINAL_RE: Final = re.compile(r"<\|channel\|>\s*final\s*<\|message\|>", re.IGNORECASE)
_HARMONY_END_RE: Final = re.compile(r"(?:<\|(?:return|end)\|>\s*)+\Z", re.IGNORECASE)
# "on" is for templates with only an on/off switch (enable_thinking=true, no effort levels).
REASONING_EFFORTS: Final = ("on", "low", "medium", "high", "xhigh")


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def visible_answer(text: str) -> str:
    """The answer with any reasoning markup that leaked into content removed; metrics score only this.

    Only leading and standalone reasoning blocks are removed, and a Harmony final channel is kept alone. Text
    that is a JSON document, or starts like one, keeps every tag inside its string values.
    """
    if _is_json(text):
        return text
    finals = list(_HARMONY_FINAL_RE.finditer(text))
    if finals:
        return _HARMONY_END_RE.sub("", text[finals[-1].end():]).strip()
    cleaned = text
    changed = True
    while changed:
        changed = False
        for block in _LEADING_BLOCK_RES:
            stripped = block.sub("", cleaned, count=1)
            changed = changed or stripped != cleaned
            cleaned = stripped
    if not cleaned.lstrip().startswith(("{", "[")):
        cleaned = _LEADING_LONE_CLOSE_RE.sub("", cleaned, count=1)
        for block in _STANDALONE_BLOCK_RES:
            cleaned = block.sub("", cleaned)
        cleaned = THINKING_TAG_RE.sub("", cleaned)
    return cleaned if cleaned == text else cleaned.strip()


class Message(TypedDict):
    role: str
    content: str
    tool_calls: NotRequired[list[dict[str, Any]]]
    tool_call_id: NotRequired[str]
    # What a server needs back with its own earlier message: see Generation.replay.
    reasoning: NotRequired[str]
    reasoning_content: NotRequired[str]
    claude_content: NotRequired[list[dict[str, Any]]]
    openai_output: NotRequired[list[dict[str, Any]]]
    gemini_content: NotRequired[dict[str, Any]]


class ToolCall(NamedTuple):
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Generation:
    text: str
    model: str | None
    wall_time_s: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    delay_time_ms: float | None = None
    execution_time_ms: float | None = None
    worker_id: str | None = None
    job_id: str | None = None
    finish_reason: str | None = None
    # Characters of separate reasoning output (message.reasoning_content); nonzero means thinking ran.
    reasoning_chars: int = 0
    # Reasoning tokens when the server reports them (usage.completion_tokens_details.reasoning_tokens).
    reasoning_tokens: int | None = None
    # Server-measured rates (llama.cpp "timings"), free of network and queue time.
    decode_tokens_per_s: float | None = None
    prompt_tokens_per_s: float | None = None
    first_token_s: float | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    # Fields to add to this message when it is sent back in a conversation: the reasoning, under the name the server
    # gave it, or Claude's content blocks. Never written to results.
    replay: Mapping[str, Any] = field(default_factory=dict, repr=False)
    # Completion tokens of the request that produced `text`, when completion_tokens also covers earlier attempts.
    answer_tokens: int | None = None


def thinking_evidence(generation: Generation) -> str | None:
    """Why this generation looks like the model reasoned despite enable_thinking=false, or None.

    Reports counts only, never text. The token check catches reasoning a server strips without
    reporting: visible text of n characters cannot need more than about n tokens.
    """
    if generation.reasoning_chars:
        return f"the server returned {generation.reasoning_chars} characters of reasoning_content"
    tag = THINKING_TAG_RE.search(generation.text)
    if tag:
        return f"the answer contains reasoning markup {tag.group()!r}"
    tokens = generation.answer_tokens if generation.answer_tokens is not None else generation.completion_tokens
    visible = len(generation.text) + sum(len(c.name) + len(c.arguments) for c in generation.tool_calls)
    if tokens is not None and tokens > visible / 1.25 + 16:
        return f"{tokens} completion tokens were reported for {visible} visible characters"
    return None


class LLMBackend(Protocol):
    def generate(self, messages: Sequence[Message], *, max_tokens: int,
                 schema: Mapping[str, Any] | None = None) -> Generation: ...


# Sampling parameters a run can set. The first group is standard OpenAI chat-completions; the second is
# server-specific (repeat_penalty is llama.cpp's name, repetition_penalty vLLM's), which the RunPod passthrough worker takes inside extra_body.
STANDARD_SAMPLING: Final = ("temperature", "top_p", "presence_penalty")
EXTENSION_SAMPLING: Final = ("top_k", "min_p", "repeat_penalty", "repetition_penalty")


def chat_body(messages: Sequence[Message], model: str, max_tokens: int,
              schema: Mapping[str, Any] | None, *, passthrough: bool, stream: bool = False,
              reasoning_effort: str | None = None, sampling: Mapping[str, float] | None = None,
              tools: Sequence[Mapping[str, Any]] | None = None, tool_choice: str | Mapping[str, Any] | None = None,
              template_kwargs: bool = True) -> dict[str, Any]:
    if max_tokens <= 0:
        raise BenchmarkError("max_tokens must be positive")
    assert not (passthrough and stream), "the RunPod passthrough worker returns one complete response"
    body: dict[str, Any] = {"model": model, "messages": list(messages),
                            "max_tokens": max_tokens, "temperature": 0, "stream": stream}
    if tools is not None:
        body["tools"] = list(tools)
    if tool_choice is not None:
        body["tool_choice"] = tool_choice
    chosen = dict(sampling or {})
    assert set(chosen) <= {*STANDARD_SAMPLING, *EXTENSION_SAMPLING}, sorted(chosen)
    body.update({key: chosen[key] for key in STANDARD_SAMPLING if key in chosen})
    extension = {key: chosen[key] for key in EXTENSION_SAMPLING if key in chosen}
    if stream:
        body["stream_options"] = {"include_usage": True}
    if reasoning_effort is None:
        template: dict[str, Any] = {"chat_template_kwargs": {"enable_thinking": False}}
    elif reasoning_effort == "on":
        template = {"chat_template_kwargs": {"enable_thinking": True}}
    else:
        assert reasoning_effort in REASONING_EFFORTS, reasoning_effort
        # Models that cannot disable thinking take an effort level through the template, and some servers
        # read the top-level field instead.
        template = {"chat_template_kwargs": {"reasoning_effort": reasoning_effort}, "reasoning_effort": reasoning_effort}
    if not template_kwargs:
        assert "reasoning_effort" in template, "without template arguments, reasoning is set only by an effort level"
        del template["chat_template_kwargs"]
    if passthrough:
        body["extra_body"] = {**template, **extension}
    else:
        # extra_body is an SDK argument; direct OpenAI-compatible HTTP flattens it.
        body.update(template)
        body.update(extension)
    if schema is not None:
        body["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "journal_result", "strict": True, "schema": dict(schema)}}
    return body


def _rate(timings: Any, key: str) -> float | None:
    value = timings.get(key) if isinstance(timings, dict) else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def parse_chat(data: Any, wall_time_s: float, job: JobResult | None = None, *,
               first_token_s: float | None = None) -> Generation:
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            raise BenchmarkError("LLM worker returned invalid JSON") from None
    # The RunPod llama.cpp worker returns its (non-streamed) output as a one-element list.
    if isinstance(data, list) and len(data) == 1:
        return parse_chat(data[0], wall_time_s, job, first_token_s=first_token_s)
    # Some passthrough worker releases wrap the HTTP response in a body field.
    if isinstance(data, dict) and "choices" not in data and "body" in data:
        return parse_chat(data["body"], wall_time_s, job, first_token_s=first_token_s)
    try:
        choice = data["choices"][0]
        message = choice["message"]
        text = message["content"]
        reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
        timings = data.get("timings")
        model = data.get("model")
        usage = data.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        details = usage.get("completion_tokens_details")
        reasoning_tokens = details.get("reasoning_tokens") if isinstance(details, dict) else None
        finish_reason = choice.get("finish_reason")
    except (KeyError, IndexError, TypeError, AttributeError):
        raise BenchmarkError("LLM response lacks choices[0].message.content") from None
    calls = parse_tool_calls(message.get("tool_calls"))
    if text is None and (reasoning or calls):
        text = ""  # tool calls and separate reasoning may have no accompanying visible text
    if not isinstance(text, str) or (model is not None and not isinstance(model, str)):
        raise BenchmarkError("LLM content/model has an invalid type; check for refusals or unsupported schemas")
    if not isinstance(reasoning, str):
        raise BenchmarkError("LLM response has a non-text reasoning_content")
    if finish_reason is not None and not isinstance(finish_reason, str):
        raise BenchmarkError("LLM response has an invalid finish_reason")
    for value in (prompt_tokens, completion_tokens, reasoning_tokens):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise BenchmarkError("LLM response has invalid token usage")
    return Generation(text, model, wall_time_s, prompt_tokens, completion_tokens,
                      job.delay_time_ms if job else None, job.execution_time_ms if job else None,
                      job.worker_id if job else None, job.job_id if job else None, finish_reason,
                      len(reasoning), reasoning_tokens, _rate(timings, "predicted_per_second"),
                      _rate(timings, "prompt_per_second"), first_token_s, calls,
                      {"reasoning_content" if message.get("reasoning_content") else "reasoning": reasoning} if reasoning else {})


def parse_tool_calls(value: Any) -> tuple[ToolCall, ...]:
    """Parse call envelopes while preserving the server's raw argument strings."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise BenchmarkError("LLM tool_calls must be an array; check the server's tool template")
    calls: list[ToolCall] = []
    supplied = {c.get("id") for c in value if isinstance(c, dict) and isinstance(c.get("id"), str)}
    for index, call in enumerate(value, 1):
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            raise BenchmarkError("LLM tool_calls entries need a function object")
        function = call["function"]
        name, arguments = function.get("name"), function.get("arguments")
        if not isinstance(name, str) or not isinstance(arguments, str):
            raise BenchmarkError("LLM tool_calls function name and arguments must be strings")
        cid = call.get("id")
        if cid is None:
            number = index
            while f"call_{number}" in supplied:
                number += 1
            cid = f"call_{number}"
            supplied.add(cid)
        if not isinstance(cid, str) or not cid:
            raise BenchmarkError("LLM tool_calls id must be a nonempty string")
        calls.append(ToolCall(cid, name, arguments))
    if len({c.id for c in calls}) != len(calls):
        raise BenchmarkError("LLM tool_calls ids must be unique within a reply")
    return tuple(calls)


class RunPodLLM:
    def __init__(self, client: RunPodClient, model: str = "any", reasoning_effort: str | None = None,
                 sampling: Mapping[str, float] | None = None) -> None:
        self._client = client
        self._model = model
        self._effort = reasoning_effort
        self._sampling = dict(sampling or {})

    def generate(self, messages: Sequence[Message], *, max_tokens: int,
                 schema: Mapping[str, Any] | None = None) -> Generation:
        body = chat_body(messages, self._model, max_tokens, schema, passthrough=True, reasoning_effort=self._effort,
                         sampling=self._sampling)
        job = self._client.run({"openai_route": "/v1/chat/completions", "openai_input": body})
        return parse_chat(job.output, job.wall_time_s, job)

    def chat(self, messages: Sequence[Message], *, max_tokens: int,
             tools: Sequence[Mapping[str, Any]], tool_choice: str | Mapping[str, Any] | None = None) -> Generation:
        body = chat_body(messages, self._model, max_tokens, None, passthrough=True,
                         reasoning_effort=self._effort, sampling=self._sampling, tools=tools, tool_choice=tool_choice)
        job = self._client.run({"openai_route": "/v1/chat/completions", "openai_input": body}, private_errors=True)
        return parse_chat(job.output, job.wall_time_s, job)


STREAM_ERROR_LIMIT: Final = 300


def _stream_error(error: Any) -> str:
    """Code, type and message of a server error event, printable and bounded."""
    fields = error if isinstance(error, dict) else {"message": error}
    parts = [f"{key}={fields[key]}" for key in ("code", "type", "message") if isinstance(fields.get(key), (str, int))]
    text = "; ".join(parts) or "no code or message given"
    return "".join(char for char in text if char.isprintable())[:STREAM_ERROR_LIMIT]


def _model_id(model: str) -> str:
    """A model id that is a filesystem path is reduced to its file name; repository ids ("org/name:quant") stay."""
    is_path = model.startswith(("/", "~", ".")) or "\\" in model or ("/" in model and model.casefold().endswith(".gguf"))
    return Path(model.replace("\\", "/")).name if is_path else model


class OpenAIBackend:
    def __init__(self, http: httpx.Client, *, base_url: str, model: str = "local",
                 api_key: str | None = None, timeout_s: float = 300, stream: bool = False,
                 reasoning_effort: str | None = None, sampling: Mapping[str, float] | None = None,
                 cancelled: threading.Event | None = None, template_kwargs: bool = True) -> None:
        self._http = http
        self._cancelled = cancelled
        self._template_kwargs = template_kwargs
        self._base = base_url.rstrip("/")
        self._url = f"{self._base}/chat/completions"
        self._model = model
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._timeout_s = timeout_s
        self._stream = stream
        self._effort = reasoning_effort
        self._sampling = dict(sampling or {})

    def generate(self, messages: Sequence[Message], *, max_tokens: int,
                 schema: Mapping[str, Any] | None = None) -> Generation:
        body = chat_body(messages, self._model, max_tokens, schema, passthrough=False, stream=self._stream,
                         reasoning_effort=self._effort, sampling=self._sampling, template_kwargs=self._template_kwargs)
        return self._complete(body)

    def chat(self, messages: Sequence[Message], *, max_tokens: int,
             tools: Sequence[Mapping[str, Any]], tool_choice: str | Mapping[str, Any] | None = None) -> Generation:
        body = chat_body(messages, self._model, max_tokens, None, passthrough=False, stream=self._stream,
                         reasoning_effort=self._effort, sampling=self._sampling, tools=tools, tool_choice=tool_choice,
                         template_kwargs=self._template_kwargs)
        return self._complete(body)

    def _complete(self, body: dict[str, Any]) -> Generation:
        if self._cancelled is not None and self._cancelled.is_set():
            raise BenchmarkError("Request abandoned: the run was interrupted")
        started = time.monotonic()
        if self._stream:
            data, first_token_s = self._streamed(body, started)
            return parse_chat(data, time.monotonic() - started, first_token_s=first_token_s)
        data = request_json(self._http, "POST", self._url, headers=self._headers, json=body, timeout=self._timeout_s, private_errors="tools" in body)
        return parse_chat(data, time.monotonic() - started)

    def _streamed(self, body: Mapping[str, Any], started: float) -> tuple[dict[str, Any], float | None]:
        """Read a server-sent-event completion and rebuild the non-streamed response shape.

        Streaming keeps bytes flowing, so an HTTP proxy with a response time limit (RunPod's is about
        100 s) does not cut a long generation.
        """
        calls: dict[int, dict[str, Any]] = {}
        content: list[str] = []
        reasoning: list[str] = []
        reasoning_field = "reasoning_content"
        merged: dict[str, Any] = {}
        finish: str | None = None
        first_token_s: float | None = None
        try:
            with self._http.stream("POST", self._url, headers=self._headers, json=dict(body), timeout=self._timeout_s) as response:
                if not response.is_success:
                    _body = response.read()
                    raise BenchmarkError(http_error_message("POST", response.status_code, "", {} if "tools" in body else parse_provider_error(response)))
                for line in response.iter_lines():
                    if self._cancelled is not None and self._cancelled.is_set():
                        raise BenchmarkError("Request abandoned: the run was interrupted")
                    if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(line[5:])
                    except ValueError:
                        raise BenchmarkError("Streamed completion contained an event that is not valid JSON") from None
                    if not isinstance(chunk, dict):
                        raise BenchmarkError("Streamed completion event must be a JSON object")
                    if chunk.get("error"):
                        raise BenchmarkError(f"Server reported an error mid-stream after {len(content)} content events: "
                                             f"{('check the server and tool template' if 'tools' in body else _stream_error(chunk['error']))}")
                    choices = chunk.get("choices") or []
                    if not isinstance(choices, list) or not all(
                            isinstance(choice, dict) and isinstance(choice.get("delta") or {}, dict) for choice in choices):
                        raise BenchmarkError("Streamed completion event has malformed choices; expected a list of "
                                             "objects with a delta object")
                    for key in ("model", "usage", "timings"):
                        if chunk.get(key):
                            merged[key] = chunk[key]
                    for choice in choices:
                        delta = choice.get("delta") or {}
                        # llama.cpp streams reasoning_content; vLLM streams reasoning.
                        if delta.get("reasoning") and not delta.get("reasoning_content"):
                            reasoning_field = "reasoning"
                        for parts, key in ((content, "content"), (reasoning, reasoning_field)):
                            if isinstance(delta.get(key), str) and delta[key]:
                                parts.append(delta[key])
                                first_token_s = first_token_s if first_token_s is not None else time.monotonic() - started
                        fragments = delta.get("tool_calls", [])
                        if fragments is None:
                            fragments = []
                        if not isinstance(fragments, list):
                            raise BenchmarkError("Streamed tool_calls must be an array")
                        for fragment in fragments:
                            if not isinstance(fragment, dict):
                                raise BenchmarkError("Streamed tool_calls fragment must be an object")
                            index = fragment.get("index")
                            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                                raise BenchmarkError("Streamed tool_calls fragment needs a nonnegative integer index")
                            call = calls.setdefault(index, {"function": {"arguments": ""}})
                            function = fragment.get("function", {})
                            if not isinstance(function, dict):
                                raise BenchmarkError("Streamed tool_calls function must be an object")
                            for container, source, key in ((call, fragment, "id"), (call["function"], function, "name")):
                                # Some of vLLM's tool parsers send null for the id and name after a call's first fragment.
                                if source.get(key) is not None:
                                    if not isinstance(source[key], str):
                                        raise BenchmarkError("Streamed tool_calls id and name must be strings")
                                    container[key] = source[key]
                            if "arguments" in function:
                                if not isinstance(function["arguments"], str):
                                    raise BenchmarkError("Streamed tool_calls arguments must be strings")
                                call["function"]["arguments"] += function["arguments"]
                            first_token_s = first_token_s if first_token_s is not None else time.monotonic() - started
                        if choice.get("finish_reason") is not None and not isinstance(choice["finish_reason"], str):
                            raise BenchmarkError("Streamed completion event has a non-text finish_reason")
                        finish = choice.get("finish_reason") or finish
        except httpx.HTTPError as exc:
            raise BenchmarkError(f"POST stream failed with {type(exc).__name__} after {len(content)} content events; "
                                 "check connectivity, the proxy time limit, and [openai].timeout_s") from None
        if finish is None:
            raise BenchmarkError(f"Streamed completion ended without a finish_reason after {len(content)} content events; "
                                 "the server or proxy closed the stream early")
        merged["choices"] = [{"message": {"content": "".join(content), reasoning_field: "".join(reasoning),
                                       "tool_calls": [calls[i] for i in sorted(calls)]},
                              "finish_reason": finish}]
        return merged, first_token_s

    def served_models(self) -> list[dict[str, Any]]:
        """Models the server itself lists (GET /models): ids plus llama.cpp's numeric metadata (size,
        parameters) and vLLM's context limit."""
        data = request_json(self._http, "GET", f"{self._base}/models", headers=self._headers, timeout=min(self._timeout_s, 30))
        rows = data.get("data")
        if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows):
            raise BenchmarkError("GET /models returned no model list; the server cannot be asked which model it serves")
        return [{"id": _model_id(row["id"]), **{key: value for key, value in {**(row.get("meta") or {}), "max_model_len": row.get("max_model_len")}.items()
                                     if isinstance(value, (int, float)) and not isinstance(value, bool)}}
                for row in rows]

    def server_props(self) -> dict[str, Any] | None:
        """llama.cpp server properties (GET /props beside /v1), or None for servers without that route."""
        root = self._base[:-3] if self._base.endswith("/v1") else self._base
        try:
            data = request_json(self._http, "GET", f"{root}/props", headers=self._headers, timeout=min(self._timeout_s, 30))
        except BenchmarkError:
            return None
        settings = data.get("default_generation_settings")
        template = data.get("chat_template")
        path = data.get("model_path")
        return {"n_ctx": settings.get("n_ctx") if isinstance(settings, dict) else None,
                "total_slots": data.get("total_slots"),
                "model_file": Path(path).name if isinstance(path, str) else None,
                "build_info": data.get("build_info") if isinstance(data.get("build_info"), str) else None,
                "chat_template_sha256": hashlib.sha256(template.encode()).hexdigest() if isinstance(template, str) else None}


class WhisperBackend:
    def __init__(self, client: RunPodClient, model: str = "turbo") -> None:
        self._client = client
        self._model = model

    def transcribe(self, audio: Path | str) -> Generation:
        payload: dict[str, Any] = {"model": self._model}
        if isinstance(audio, str) and audio.startswith(("https://", "http://")):
            payload["audio"] = audio
        else:
            try:
                payload["audio_base64"] = base64.b64encode(Path(audio).read_bytes()).decode("ascii")
            except OSError:
                raise BenchmarkError("Cannot read audio file; check its path and permissions") from None
        job = self._client.run(payload)
        output = job.output
        if not isinstance(output, dict):
            raise BenchmarkError("Whisper output must be a JSON object")
        text = output.get("transcription", output.get("text"))
        if text is None and isinstance(output.get("segments"), list):
            segments = output["segments"]
            if not all(isinstance(s, dict) and isinstance(s.get("text"), str) for s in segments):
                raise BenchmarkError("Whisper returned invalid segments")
            text = " ".join(s["text"].strip() for s in segments)
        if not isinstance(text, str):
            raise BenchmarkError("Whisper response contains no transcription, text, or usable segments")
        model = output.get("model")
        if model is not None and not isinstance(model, str):
            raise BenchmarkError("Whisper returned invalid model metadata")
        return Generation(text, model, job.wall_time_s, delay_time_ms=job.delay_time_ms,
                          execution_time_ms=job.execution_time_ms, worker_id=job.worker_id, job_id=job.job_id)

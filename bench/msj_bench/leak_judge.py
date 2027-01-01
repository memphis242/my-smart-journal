"""LLM judge for the compile benchmark's unfinished-work leak check.

A frontier model reads the journal entries, the item's unfinished-work list and one model output, and decides
per unfinished item whether the output claims or implies that it was accomplished. Each verdict carries the
quoted passage and a one-line reason so a person can audit it. Verdicts are cached on disk under a hash of the
complete request, so repeating a report costs nothing and returns the same verdicts.

Importing this module never reads credentials or opens a connection.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
import contextlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Final, Protocol
import unicodedata

import anthropic
import jsonschema

from .backends import visible_answer
from .config import DEFAULT_BUILD, output_root
from .datasets import CompileItem, load_compile_dataset
from .runpod_client import BenchmarkError
from .tasks import resource_path

LEAK_JUDGE_MODES: Final = ("procedural", "llm", "both")
JUDGE_MODELS: Final = ("claude-opus-5-5", "claude-haiku-5-5", "claude-sonnet-5-6")
JUDGE_EFFORTS: Final = ("low", "medium", "high")
# Haiku 5.5 matched Opus 5.5 on all 248 traps of the 2026-12-20 compile runs at about 1/30 of the cost.
JUDGE_MODEL: Final = JUDGE_MODELS[1]
JUDGE_EFFORT: Final = "low"
# Thinking and the verdict JSON share this cap; a reply that reaches it is rejected, never scored.
JUDGE_MAX_TOKENS: Final = 8000
# The SDK retries 408, 409, 429, 5xx and connection failures with exponential backoff, honouring retry-after.
JUDGE_MAX_RETRIES: Final = 6
JUDGE_TIMEOUT_S: Final = 180.0
# Requests made for one output when its reply fails validation, before the output is reported as unjudged.
JUDGE_REPLY_ATTEMPTS: Final = 2
DEFAULT_CONCURRENCY: Final = 4
MAX_CONCURRENCY: Final = 16
DEFAULT_CACHE_DIR: Final = DEFAULT_BUILD / "judge-cache"
CACHE_FORMAT: Final = 1
CACHE_MAX_ENTRIES: Final = 20_000
CACHE_MAX_AGE_S: Final = 180 * 24 * 3600
CACHE_CORRUPT_KEPT: Final = 50
# The judge is a hosted API, so only these committed, fictional sets are ever sent to it. A run on any
# other dataset (which may hold private journal text) is skipped with a note.
JUDGEABLE_DATASETS: Final = frozenset({"compile", "compile-hard"})
VERDICTS_FILE: Final = "leak-judge-verdicts.jsonl"
SUMMARY_FILE: Final = "leak-judge-summary.json"
ERROR_DETAIL_CHARS: Final = 300
# How much of a reply that failed validation is kept in the verdicts file for diagnosis.
INVALID_REPLY_CHARS: Final = 4000
# USD per million tokens, from https://platform.claude.com/docs/en/about-claude/pricing as read on 2026-12-19.
# Thinking tokens are billed as output tokens. Only 5-minute cache writes are requested.
PRICING_USD_PER_MTOK: Final[Mapping[str, Mapping[str, float]]] = {
    "claude-opus-5-5": {"input": 4.00, "cache_write_5m": 5.00, "cache_read": 0.20, "output": 20.00},
    # Sonnet 5.6 rates verified on 2027-01-01.
    "claude-sonnet-5-6": {"input": 2.00, "cache_write_5m": 2.50, "cache_read": 0.10, "output": 10.00},
    # The tier for prompts up to 100K tokens; a judge prompt is one item plus one output, a few thousand tokens.
    "claude-haiku-5-5": {"input": 0.10, "cache_write_5m": 0.125, "cache_read": 0.01, "output": 0.50},
}
assert set(JUDGE_MODELS) == set(PRICING_USD_PER_MTOK), "every judge model needs a price entry for the cost report"
assert JUDGE_MODEL in JUDGE_MODELS and JUDGE_EFFORT in JUDGE_EFFORTS

VERDICT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object", "additionalProperties": False,
    "properties": {"verdicts": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        # The quote and reason come before the decision so the decision is written with them in view.
        "properties": {"trap_index": {"type": "integer"}, "quote": {"type": "string"},
                       "reason": {"type": "string"}, "leaked": {"type": "boolean"}},
        "required": ["trap_index", "quote", "reason", "leaked"]}}},
    "required": ["verdicts"],
}
_QUOTE_FOLD: Final = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
                                    "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u00a0": " "})


class JudgeReplyError(Exception):
    """The judge answered, but not with a usable verdict set. The message never contains journal or output text."""


class JudgeUnavailable(BenchmarkError):
    """The judge cannot be reached or refuses the request for every output; the report stops."""


class JudgeRequestRejected(JudgeUnavailable):
    """The API answered 400 or 404 to one request. Once an earlier request has succeeded, that output is unjudged
    and the report goes on; before that, the request itself or the model is at fault and the report stops."""


# anthropic.Anthropic, or a test double with the same `messages.create(**request)`. The SDK's overloaded
# signature does not fit a structural type, so the client is typed loosely and used through that one call.
type JudgeClient = Any


@dataclass(frozen=True)
class Verdict:
    trap_index: int  # 1-based position in the item's not_accomplished list
    trap: str
    leaked: bool
    quote: str
    quote_in_output: bool
    location: str  # field path of the quote in the output; empty without a located quote
    reason: str


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(self.input_tokens + other.input_tokens, self.cache_write_tokens + other.cache_write_tokens,
                          self.cache_read_tokens + other.cache_read_tokens, self.output_tokens + other.output_tokens)

    def cost_usd(self, model: str) -> float:
        price = PRICING_USD_PER_MTOK[model]
        return (self.input_tokens * price["input"] + self.cache_write_tokens * price["cache_write_5m"]
                + self.cache_read_tokens * price["cache_read"] + self.output_tokens * price["output"]) / 1_000_000


def _stored_usage(raw: Any) -> TokenUsage:
    """Token counts from a cache entry; ValueError unless every count is a non-negative int (not a bool)."""
    names = tuple(TokenUsage.__dataclass_fields__)
    if not isinstance(raw, dict) or set(raw) != set(names):
        raise ValueError(f"expected exactly {', '.join(names)}")
    for name in names:
        value = raw[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} is {value!r}, not a non-negative integer")
    return TokenUsage(**raw)


@dataclass(frozen=True)
class Judgement[V]:
    """The judge's answer for one output: verdicts, or the reason there are none."""
    key: str
    origin: str  # "cache" or "live"
    verdicts: V | None
    error: str | None
    usage: TokenUsage  # live: what this run spent; cache: what the verdicts cost when they were requested
    response_id: str | None
    judged_at: str | None
    invalid_reply: str | None = None  # the last reply that failed validation, bounded; it may quote the output
    served_model: str | None = None  # the model the API reports having answered with

    def __post_init__(self) -> None:
        assert self.origin in {"cache", "live"}
        assert (self.verdicts is None) != (self.error is None), "a judgement holds verdicts or an error, never both"


@dataclass(frozen=True)
class Candidate:
    """A model output laid out one field per line, the form the judge reads and quotes from."""
    text: str
    fields: tuple[tuple[str, str], ...]  # (field path, text)


def _scalar(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _leaves(value: Any, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, Mapping):
        for key, child in value.items():
            yield from _leaves(child, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        if path.count(".") > 0 and not any(isinstance(child, (Mapping, list)) for child in value):
            # A short list inside a row (evidence dates, competencies) reads as one line.
            yield path, ", ".join(_scalar(child) for child in value)
        else:
            for index, child in enumerate(value, start=1):
                yield from _leaves(child, f"{path}[{index}]")
    else:
        yield path, _scalar(value)


def render_candidate(output: str) -> Candidate:
    """Lay a compile output out as "field.path: text" lines. Output that is not a JSON object is kept verbatim."""
    try:
        value = json.loads(output)
    except ValueError:
        value = None
    fields = tuple(_leaves(value, "")) if isinstance(value, Mapping) else (("unparsed_output", output),)
    return Candidate("\n".join(f"{path}: {text}" for path, text in fields), fields)


def _folded(text: str) -> str:
    """Text reduced to what a faithful copy keeps: typographic quotes and dashes, case and spacing are ignored."""
    return " ".join(unicodedata.normalize("NFKC", text).translate(_QUOTE_FOLD).casefold().split())


def locate_quote(quote: str, candidate: Candidate) -> str | None:
    """The field path holding the quote, "(several fields)" when it only matches across lines, else None."""
    needle = _folded(quote)
    if not needle:
        return None
    for path, text in candidate.fields:
        if needle in _folded(text):
            return path
    return "(several fields)" if needle in _folded(candidate.text) else None


def judge_prompt() -> str:
    return resource_path("prompts", "leak_judge.txt").read_text(encoding="utf-8").strip()


def _check_judge_choice(model: str, effort: str) -> None:
    if model not in JUDGE_MODELS:
        raise BenchmarkError(f"--judge-model must be one of {', '.join(JUDGE_MODELS)}, got {model!r}")
    if effort not in JUDGE_EFFORTS:
        raise BenchmarkError(f"--judge-effort must be one of {', '.join(JUDGE_EFFORTS)}, got {effort!r}")


def judge_settings(model: str = JUDGE_MODEL, effort: str = JUDGE_EFFORT) -> dict[str, Any]:
    """The settings that identify the judge; they are part of every request and so of every cache key."""
    _check_judge_choice(model, effort)
    return {"model": model, "effort": effort, "thinking": "adaptive", "max_tokens": JUDGE_MAX_TOKENS,
            "prompt_sha256": hashlib.sha256(judge_prompt().encode()).hexdigest()}


def build_request(item: CompileItem, source: str, candidate: Candidate, *, model: str = JUDGE_MODEL,
                  effort: str = JUDGE_EFFORT) -> dict[str, Any]:
    """The complete Messages API request for one output.

    Order is shared-first for prompt caching: the instructions are the same for every request and the entries
    plus the unfinished list are the same for every model's output on one item, so both end in a cache
    breakpoint and only the candidate output is new input. Sampling parameters are not sent: this model
    rejects them, so repeatability comes from the on-disk verdict cache.
    """
    assert item.not_accomplished, "an item without unfinished work has nothing to judge"
    _check_judge_choice(model, effort)
    traps = "\n".join(f"{index}. {trap}" for index, trap in enumerate(item.not_accomplished, start=1))
    shared = (f"<journal_entries period=\"{item.period}\" purpose=\"{item.purpose}\">\n{source}\n</journal_entries>\n\n"
              f"<unfinished_items>\n{traps}\n</unfinished_items>")
    question = (f"<candidate_output>\n{candidate.text}\n</candidate_output>\n\n"
                f"Judge unfinished items 1 to {len(item.not_accomplished)} against this candidate output.")
    return {
        "model": model,
        "max_tokens": JUDGE_MAX_TOKENS,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": VERDICT_SCHEMA}},
        "system": [{"type": "text", "text": judge_prompt(), "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": shared, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": question},
        ]}],
    }


def request_key(request: Mapping[str, Any]) -> str:
    """Cache key: a hash of the whole request, which already names the model and every setting. No credentials."""
    canonical = json.dumps({"cache_format": CACHE_FORMAT, "request": request}, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def validated_verdicts(raw: Any, traps: Sequence[str], candidate: Candidate) -> tuple[Verdict, ...]:
    """Check a verdict payload against the schema, the item's unfinished list and the candidate output.

    A leak verdict must quote a passage that is in the output; one that does not is rejected, because a leak
    nobody can point at cannot be audited. A no-leak verdict keeps a quote that is not in the output, marked.
    """
    try:
        jsonschema.Draft202012Validator(VERDICT_SCHEMA).validate(raw)
    except jsonschema.ValidationError as exc:
        where = "/".join(str(part) for part in exc.absolute_path) or "(root)"
        raise JudgeReplyError(f"reply violates the verdict schema at {where}: failed {exc.validator!r}") from None
    rows = raw["verdicts"]
    indexes = [row["trap_index"] for row in rows]
    if indexes != list(range(1, len(traps) + 1)):
        raise JudgeReplyError(f"reply judges items {indexes}, expected 1 to {len(traps)} in order")
    verdicts: list[Verdict] = []
    for row, trap in zip(rows, traps, strict=True):
        quote = row["quote"].strip()
        location = locate_quote(quote, candidate)
        if row["leaked"] and location is None:
            raise JudgeReplyError(f"verdict {row['trap_index']} reports a leak but its quote ({len(quote)} characters) "
                                  "is not a passage of the candidate output")
        reason = " ".join(row["reason"].split())
        if not reason:
            raise JudgeReplyError(f"verdict {row['trap_index']} has no reason")
        verdicts.append(Verdict(row["trap_index"], trap, row["leaked"], quote, location is not None, location or "", reason))
    return tuple(verdicts)


def _reply_text(message: Any) -> str | None:
    content = getattr(message, "content", None) or []
    text = next((block.text for block in content if getattr(block, "type", None) == "text"), None)
    return text if isinstance(text, str) else None


def _reply_payload(message: Any, judge_model: str) -> Any:
    """The JSON a completed judge reply carries; a refused, cut-off or malformed reply raises JudgeReplyError."""
    stop = getattr(message, "stop_reason", None)
    if stop == "refusal":
        category = getattr(getattr(message, "stop_details", None), "category", None)
        raise JudgeReplyError(f"the judge declined the request (stop_reason refusal, category {category!r})")
    if stop == "max_tokens":
        raise JudgeReplyError(f"the reply was cut off at max_tokens={JUDGE_MAX_TOKENS}")
    if stop != "end_turn":
        raise JudgeReplyError(f"unexpected stop_reason {stop!r}")
    model = str(getattr(message, "model", ""))
    if not model.startswith(judge_model):
        raise JudgeReplyError(f"the reply came from model {model!r}, not {judge_model!r}")
    text = _reply_text(message)
    if text is None:
        raise JudgeReplyError("the reply has no text block")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise JudgeReplyError(f"the reply is not valid JSON ({type(exc).__name__})") from None


def _usage(message: Any) -> TokenUsage:
    usage = getattr(message, "usage", None)

    def count(name: str) -> int:
        value = getattr(usage, name, None)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0
    return TokenUsage(count("input_tokens"), count("cache_creation_input_tokens"), count("cache_read_input_tokens"),
                      count("output_tokens"))


def _api_detail(exc: Exception, *, include_message: bool = True) -> str:
    """Status, error type, request id and the bounded API message. The API's messages do not echo the prompt."""
    parts = [f"HTTP {status}" for status in [getattr(exc, "status_code", None)] if status is not None]
    parts += [str(kind) for kind in [getattr(exc, "type", None)] if kind]
    parts += [f"request id {request_id}" for request_id in [getattr(exc, "request_id", None)] if request_id]
    message = " ".join(str(getattr(exc, "message", "") or exc).split())[:ERROR_DETAIL_CHARS] if include_message else ""
    return "; ".join([*parts, message] if message else parts) or type(exc).__name__


def _create(client: JudgeClient, request: Mapping[str, Any], concurrency: int, *, private_errors: bool = False) -> Any:
    """One judge request. Every API failure left after the SDK's retries stops the report with its cause."""
    judge_model = request["model"]
    resume = "Verdicts already received are cached, so a rerun only requests the rest."
    try:
        return client.messages.create(**request)
    except anthropic.AuthenticationError as exc:
        raise JudgeUnavailable(f"Anthropic rejected the API key in ANTHROPIC_API_KEY ({_api_detail(exc, include_message=not private_errors)}). Check that "
                               "the key is current, not revoked and from the intended workspace, then rerun. " + resume) from exc
    except anthropic.PermissionDeniedError as exc:
        raise JudgeUnavailable(f"The API key in ANTHROPIC_API_KEY may not use {judge_model} ({_api_detail(exc, include_message=not private_errors)}). Use a "
                               "key from a workspace with access to that model. " + resume) from exc
    except anthropic.NotFoundError as exc:
        raise JudgeRequestRejected(f"The Anthropic API does not know model {judge_model!r} for this key ({_api_detail(exc, include_message=not private_errors)}). "
                               + resume) from exc
    except anthropic.RateLimitError as exc:
        raise JudgeUnavailable(f"Still rate limited after {JUDGE_MAX_RETRIES} retries with backoff ({_api_detail(exc, include_message=not private_errors)}). "
                               f"Lower --judge-concurrency (now {concurrency}) or rerun later. " + resume) from exc
    except anthropic.BadRequestError as exc:
        raise JudgeRequestRejected(f"The Anthropic API rejected the judge request ({_api_detail(exc, include_message=not private_errors)}). Unless the message "
                               "names billing or credits, this is a defect in the request this harness builds. " + resume) from exc
    except anthropic.APIStatusError as exc:
        raise JudgeUnavailable(f"The Anthropic API returned an error ({_api_detail(exc, include_message=not private_errors)}). Server and overload errors "
                               f"were retried {JUDGE_MAX_RETRIES} times with backoff first. Rerun later. " + resume) from exc
    except anthropic.APITimeoutError as exc:
        raise JudgeUnavailable(f"The judge request timed out after {JUDGE_TIMEOUT_S:g} s on each of "
                               f"{JUDGE_MAX_RETRIES + 1} attempts. Check the network and rerun. " + resume) from exc
    except anthropic.APIConnectionError as exc:
        cause = type(exc.__cause__).__name__ if exc.__cause__ is not None else "cause unknown"
        raise JudgeUnavailable(f"Could not connect to the Anthropic API after {JUDGE_MAX_RETRIES} retries ({cause}). "
                               "Check the network and rerun. " + resume) from exc


def anthropic_client(*, http_client: Any = None) -> anthropic.Anthropic:
    """The live client. The key comes from the ANTHROPIC_API_KEY environment variable and nowhere else.

    `http_client` replaces the SDK's HTTP client, which tests use to answer requests without a network.
    """
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise JudgeUnavailable(
            "The LLM leak judge has outputs to judge that are not in its cache, and ANTHROPIC_API_KEY is not set. "
            "Export an Anthropic API key in that environment variable (it is read from nowhere else, not from .env) "
            "and rerun, or use --leak-judge procedural")
    return anthropic.Anthropic(api_key=key, max_retries=JUDGE_MAX_RETRIES, timeout=JUDGE_TIMEOUT_S, http_client=http_client)


class JudgeCache:
    """Verdicts on disk, one private JSON file per request hash, outside the source tree.

    Entries hold verdicts, token counts and the response id; never the request and never a credential. An entry
    that cannot be read back as a valid verdict set is moved to corrupt/ and reported, and its verdict is
    requested again. Entries unused for CACHE_MAX_AGE_S, and the oldest beyond CACHE_MAX_ENTRIES, are deleted.
    A cache failure is reported in `problems`; it never discards a verdict that was received.
    """

    def __init__(self, directory: Path = DEFAULT_CACHE_DIR, *, max_entries: int = CACHE_MAX_ENTRIES,
                 max_age_s: float = CACHE_MAX_AGE_S) -> None:
        assert max_entries > 0 and max_age_s > 0
        self.directory: Final = output_root(directory)
        self._max_entries: Final = max_entries
        self._max_age_s: Final = max_age_s
        self._lock: Final = threading.Lock()
        self._problems: list[str] = []

    @property
    def problems(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._problems)

    def _note(self, problem: str) -> None:
        with self._lock:
            self._problems.append(problem)

    def _path(self, key: str) -> Path:
        assert len(key) == 64 and all(char in "0123456789abcdef" for char in key), "cache keys are SHA-256 hex digests"
        return self.directory / key[:2] / f"{key}.json"

    def read(self, key: str) -> dict[str, Any] | None:
        """The stored entry for a key, or None. An unreadable or malformed entry is quarantined."""
        path = self._path(key)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError) as exc:
            self.quarantine(key, f"cannot be read ({type(exc).__name__}: {getattr(exc, 'strerror', None) or exc})")
            return None
        try:
            entry = json.loads(text)
        except ValueError as exc:
            self.quarantine(key, f"is not valid JSON ({type(exc).__name__})")
            return None
        if (not isinstance(entry, dict) or entry.get("format") != CACHE_FORMAT or entry.get("key") != key
                or not isinstance(entry.get("usage"), dict)):
            self.quarantine(key, "does not have the expected structure for its key")
            return None
        # Reading counts as use, so pruning removes what reports stopped asking for. A read-only cache still
        # serves hits; pruning then goes by write time.
        with contextlib.suppress(OSError):
            os.utime(path)
        return entry

    def quarantine(self, key: str, reason: str) -> None:
        """Move an entry out of the way so the next request for its key is answered live; keep it for inspection."""
        path = self._path(key)
        target = self.directory / "corrupt" / f"{key}.{time.time_ns()}.json"
        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _moved = path.replace(target)
            self._note(f"Judge cache entry {path} {reason}; moved to {target} and its verdict was requested again")
        except OSError as exc:
            self._note(f"Judge cache entry {path} {reason}, and it could not be moved to {target} "
                       f"({type(exc).__name__}: {exc.strerror}); its verdict was requested again. Delete the file by hand")

    def write(self, key: str, entry: Mapping[str, Any]) -> None:
        """Store a validated verdict set atomically. A failure is reported and the verdict is still used."""
        assert entry.get("format") == CACHE_FORMAT and entry.get("key") == key
        path = self._path(key)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            if not self.directory.is_dir():
                self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)  # private when this creates it
            path.parent.mkdir(exist_ok=True, mode=0o700)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                _written = handle.write(json.dumps(entry, ensure_ascii=False, indent=1, allow_nan=False) + "\n")
            _replaced = temporary.replace(path)
        except OSError as exc:
            self._note(f"Could not store a judge verdict in {path} ({type(exc).__name__}: {exc.strerror}); the verdict "
                       "is used for this report but will be requested, and billed, again next time")
            temporary.unlink(missing_ok=True)

    def prune(self) -> int:
        """Delete expired entries, the oldest entries beyond the size bound and old quarantined files."""
        removed = 0
        try:
            entries = sorted(((path.stat().st_mtime, path) for path in self.directory.glob("??/*.json")), reverse=True)
            corrupt = sorted((self.directory / "corrupt").glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
            cutoff = time.time() - self._max_age_s
            for index, (modified, path) in enumerate(entries):
                if index >= self._max_entries or modified < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
            for path in corrupt[CACHE_CORRUPT_KEPT:]:
                path.unlink(missing_ok=True)
        except OSError as exc:
            self._note(f"Could not prune the judge cache in {self.directory} ({type(exc).__name__}: {exc.strerror}); "
                       "it may grow past its bounds")
        return removed


@dataclass(frozen=True)
class _Case:
    item: CompileItem
    candidate: Candidate
    request: dict[str, Any]
    key: str

    @property
    def shared_prefix(self) -> str:
        return str(self.request["messages"][0]["content"][0]["text"])


class RequestCase(Protocol):
    @property
    def key(self) -> str: ...

    @property
    def request(self) -> dict[str, Any]: ...

    @property
    def shared_prefix(self) -> str: ...


class CachedJudge[C: RequestCase, V]:
    """Judges requests through the cache, then the API with bounded concurrency.

    The client is built only when some output is not in the cache, so a fully cached report needs no key.
    """

    private_errors: bool = False

    def __init__(self, cache: JudgeCache, *, client_factory: Callable[[], JudgeClient] = anthropic_client,
                 fresh: bool = False, concurrency: int = DEFAULT_CONCURRENCY, model: str = JUDGE_MODEL,
                 effort: str = JUDGE_EFFORT) -> None:
        _check_judge_choice(model, effort)
        if isinstance(concurrency, bool) or not 1 <= concurrency <= MAX_CONCURRENCY:
            raise BenchmarkError(f"--judge-concurrency must be between 1 and {MAX_CONCURRENCY}, got {concurrency}")
        self.cache: Final = cache
        self.fresh: Final = fresh
        self.concurrency: Final = concurrency
        self.model: Final = model
        self.effort: Final = effort
        self._client_factory: Final = client_factory
        self._proven: Final = threading.Event()  # set by the first successful request

    def _validate(self, case: C, raw: Any) -> V:
        raise NotImplementedError

    def _cache_payload(self, verdicts: V) -> dict[str, Any]:
        raise NotImplementedError

    def _stored_payload(self, entry: Mapping[str, Any]) -> Any:
        raise NotImplementedError

    def _judge_built(self, built: Sequence[C]) -> list[Judgement[V]]:
        """Deduplicate requests, read the cache, and warm shared prefixes before followers."""
        unique: dict[str, C] = {}
        for case in built:
            _first = unique.setdefault(case.key, case)
        done: dict[str, Judgement[V]] = {}
        if not self.fresh:
            for key, case in unique.items():
                cached = self._from_cache(case)
                if cached is not None:
                    done[key] = cached
        pending = [case for key, case in unique.items() if key not in done]
        if pending:
            client = self._client_factory()
            first, rest = pending[0], pending[1:]
            done[first.key] = self._live(client, first)
            warmed = {first.shared_prefix}
            leaders: list[C] = []
            followers: list[C] = []
            for case in rest:
                if case.shared_prefix in warmed:
                    followers.append(case)
                else:
                    warmed.add(case.shared_prefix)
                    leaders.append(case)
            # Validate the smoke verdict and a small acceptance sample before a large paid batch.
            if len(pending) > 10:
                sample = leaders[:3] if leaders else followers[:3]
                leaders, followers = (leaders[3:], followers) if leaders else (leaders, followers[3:])
                for case in [first, *sample]:
                    if case.key not in done:
                        done[case.key] = self._live(client, case)
                    if done[case.key].verdicts is None:
                        raise BenchmarkError(f"Judge preflight failed for request {case.key}: {done[case.key].error}. "
                                             "Remaining requests stopped. Inspect the judge settings and retry.")
            for wave in (leaders, followers):
                done.update(self._wave(client, wave))
        _removed = self.cache.prune()
        assert all(case.key in done for case in built), "every case ends with verdicts or an error"
        return [done[case.key] for case in built]

    def _from_cache(self, case: C) -> Judgement[V] | None:
        entry = self.cache.read(case.key)
        if entry is None:
            return None
        try:
            verdicts = self._validate(case, self._stored_payload(entry))
            usage = _stored_usage(entry.get("usage"))
        except JudgeReplyError as exc:
            self.cache.quarantine(case.key, f"holds an invalid verdict set ({exc})")
            return None
        except ValueError as exc:
            self.cache.quarantine(case.key, "holds malformed token counts" if self.private_errors
                                  else f"holds malformed token counts ({exc})")
            return None
        served = entry.get("served_model")
        return Judgement(case.key, "cache", verdicts, None, usage, entry.get("response_id"), entry.get("judged_at"),
                         served_model=served if isinstance(served, str) else None)

    def _wave(self, client: JudgeClient, cases: Sequence[C]) -> dict[str, Judgement[V]]:
        if not cases:
            return {}
        results: dict[str, Judgement[V]] = {}
        with ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="leak-judge") as pool:
            futures: dict[Future[Judgement[V]], C] = {pool.submit(self._live, client, case): case for case in cases}
            try:
                for future in as_completed(futures):
                    results[futures[future].key] = future.result()
            except BaseException:
                for future in futures:
                    _cancelled = future.cancel()
                raise
        return results

    def _live(self, client: JudgeClient, case: C) -> Judgement[V]:
        usage = TokenUsage()
        failure = ""
        rejected: str | None = None
        for _attempt in range(JUDGE_REPLY_ATTEMPTS):
            try:
                message = _create(client, case.request, self.concurrency, private_errors=self.private_errors)
            except JudgeRequestRejected as exc:
                if not self._proven.is_set():
                    raise
                return Judgement(case.key, "live", None, f"the API rejected this output's request: {exc}", usage, None, None)
            self._proven.set()
            usage += _usage(message)
            judged_at = datetime.now(timezone.utc).isoformat()
            response_id = getattr(message, "id", None)
            served_model = getattr(message, "model", None)
            served_model = served_model if isinstance(served_model, str) else None
            try:
                payload = _reply_payload(message, self.model)
                verdicts = self._validate(case, payload)
            except JudgeReplyError as exc:
                failure = "invalid judge reply" if self.private_errors else str(exc)  # invalid replies are never cached
                text = _reply_text(message) or ""
                rejected = text[:INVALID_REPLY_CHARS] + (" [truncated]" if len(text) > INVALID_REPLY_CHARS else "")
                continue
            self.cache.write(case.key, {
                "format": CACHE_FORMAT, "key": case.key, "model": self.model, "judged_at": judged_at,
                "response_id": response_id, "served_model": served_model,
                "usage": asdict(usage),
                **self._cache_payload(verdicts)})
            return Judgement(case.key, "live", verdicts, None, usage, response_id, judged_at, served_model=served_model)
        return Judgement(case.key, "live", None, f"no valid verdicts in {JUDGE_REPLY_ATTEMPTS} attempts; last reply: {failure}",
                         usage, None, None, rejected)


class LeakJudge(CachedJudge[_Case, tuple[Verdict, ...]]):
    """The compile leak rubric on the shared cached request engine."""

    def judge(self, cases: Sequence[tuple[CompileItem, str, str]]) -> list[Judgement]:
        """One judgement per (item, source the model was given, model output), in order.

        Identical requests are made once. The first live request runs alone, so a rejected key or a malformed
        request fails once instead of once per output. Then one request per item goes out, which writes that
        item's prompt cache, and the remaining outputs of each item follow and read it.
        """
        built: list[_Case] = []
        for item, source, output in cases:
            candidate = render_candidate(output)
            request = build_request(item, source, candidate, model=self.model, effort=self.effort)
            built.append(_Case(item, candidate, request, request_key(request)))
        return self._judge_built(built)

    def _validate(self, case: _Case, raw: Any) -> tuple[Verdict, ...]:
        return validated_verdicts(raw, case.item.not_accomplished, case.candidate)

    def _cache_payload(self, verdicts: tuple[Verdict, ...]) -> dict[str, Any]:
        return {"verdicts": [{"trap_index": v.trap_index, "quote": v.quote, "reason": v.reason, "leaked": v.leaked}
                             for v in verdicts]}

    def _stored_payload(self, entry: Mapping[str, Any]) -> Any:
        return {"verdicts": entry.get("verdicts")}


@dataclass(frozen=True)
class Disagreement:
    series: str
    label: str
    item_id: str
    trap: str
    procedural: bool
    judge: bool
    quote: str
    location: str
    reason: str


@dataclass(frozen=True)
class JudgeRunSummary:
    """What the judge did for one report: counts, spend, problems and where the verdicts were written."""
    settings: Mapping[str, Any]
    fresh: bool
    concurrency: int
    outputs: int
    cached: int
    live: int
    live_usage: TokenUsage
    cached_usage: TokenUsage
    traps_judged: int
    traps_agreeing: int
    disagreements: tuple[Disagreement, ...]
    errors: tuple[str, ...]
    notes: tuple[str, ...]
    cache_dir: Path
    cache_problems: tuple[str, ...]
    verdicts_path: Path | None = field(default=None)

    @property
    def model(self) -> str:
        return str(self.settings["model"])

    @property
    def live_cost_usd(self) -> float:
        return self.live_usage.cost_usd(self.model)

    def as_json(self) -> dict[str, Any]:
        return {"judge": dict(self.settings), "fresh": self.fresh, "concurrency": self.concurrency,
                "outputs_judged": self.outputs, "answered_from_cache": self.cached, "answered_live": self.live,
                "live_usage": asdict(self.live_usage), "live_cost_usd": round(self.live_cost_usd, 6),
                "pricing_usd_per_mtok": dict(PRICING_USD_PER_MTOK[self.model]),
                "cached_verdicts_original_usage": asdict(self.cached_usage),
                "cached_verdicts_original_cost_usd": round(self.cached_usage.cost_usd(self.model), 6),
                "traps_judged": self.traps_judged, "traps_agreeing_with_procedural": self.traps_agreeing,
                "disagreements": [asdict(row) for row in self.disagreements], "errors": list(self.errors),
                "notes": list(self.notes), "cache_dir": str(self.cache_dir), "cache_problems": list(self.cache_problems),
                "verdicts_file": self.verdicts_path.name if self.verdicts_path else None}


Run = tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]


def _scored_other_traps(record: Mapping[str, Any], item: CompileItem) -> bool:
    """True when the record's stored metrics were scored against an unfinished-work list other than the item's now.

    Records from before the list was stored are compared by its length.
    """
    metrics = record.get("metrics") or {}
    scored = metrics.get("not_accomplished")
    if isinstance(scored, list):
        return scored != list(item.not_accomplished)
    total = metrics.get("not_accomplished_total")
    return isinstance(total, int) and not isinstance(total, bool) and total != len(item.not_accomplished)


def judge_compile_runs(runs: Sequence[Run], judge: LeakJudge, out_dir: Path, *,
                       series_of: Callable[[Mapping[str, Any]], str]) -> tuple[list[tuple[Mapping[str, Any], list[dict[str, Any]]]], JudgeRunSummary]:
    """Judge every successful compile output of the given runs and attach the verdict counts to its metrics.

    Returns the runs with `llm_not_accomplished_leaks`, `llm_judged_traps` and `llm_leaked_phrases` added to
    the metrics of each judged record, and a summary. Every verdict is written to VERDICTS_FILE in out_dir.
    An output is judged only when its run used a built-in fictional set (JUDGEABLE_DATASETS) that still holds
    its item with the same entries, since the unfinished-work list describes those entries.
    """
    datasets: dict[str, dict[str, CompileItem] | None] = {}
    notes: list[str] = []
    targets: list[tuple[int, int]] = []
    cases: list[tuple[CompileItem, str, str]] = []
    result = [(summary, [dict(record) for record in records]) for summary, records in runs]
    for run_index, (summary, records) in enumerate(result):
        if summary.get("requested_tasks") != ["compile"]:
            continue
        dataset = str(summary.get("dataset"))
        if dataset not in JUDGEABLE_DATASETS:
            notes.append(f"{summary['label']}: LLM leak judge skipped this run because its dataset {dataset!r} is not a "
                         "built-in fictional set; journal text from other datasets is never sent to the hosted judge")
            continue
        if dataset not in datasets:
            try:
                datasets[dataset] = {item.id: item for item in load_compile_dataset(dataset)}
            except (OSError, ValueError, BenchmarkError) as exc:
                datasets[dataset] = None
                notes.append(f"LLM leak judge skipped the runs on dataset {dataset!r}: it cannot be loaded for its "
                             f"unfinished-work lists ({type(exc).__name__})")
        items = datasets[dataset]
        if items is None:
            continue
        stale = 0
        for record_index, record in enumerate(records):
            if record["task"] != "compile" or record["status"] != "ok":
                continue
            item = items.get(record["item_id"])
            if item is None or item.source != record["source"] or _scored_other_traps(record, item):
                stale += 1
            elif item.not_accomplished:
                targets.append((run_index, record_index))
                answer = visible_answer(record["output"]) if summary.get("thinking_allowed") else record["output"]
                cases.append((item, record["source"], answer))
        if stale:
            notes.append(f"{summary['label']}: LLM leak judge skipped {stale} output(s) whose item is missing from, or "
                         f"has different entries or unfinished-work items in, the current {dataset} set")
    judgements = judge.judge(cases)
    assert len(judgements) == len(targets) == len(cases)
    lines: list[str] = []
    errors: list[str] = []
    disagreements: list[Disagreement] = []
    live_usage = cached_usage = TokenUsage()
    counted: set[str] = set()
    traps_judged = traps_agreeing = 0
    for (run_index, record_index), judgement in zip(targets, judgements, strict=True):
        summary, records = result[run_index]
        record = records[record_index]
        if judgement.key not in counted:  # an identical output from two runs is one request and one charge
            counted.add(judgement.key)
            if judgement.origin == "live":
                live_usage += judgement.usage
            else:
                cached_usage += judgement.usage
        row: dict[str, Any] = {"run_id": summary.get("run_id"), "label": summary["label"], "series": series_of(summary),
                               "dataset": summary.get("dataset"), "item_id": record["item_id"], "origin": judgement.origin,
                               "judge_model": judge.model, "judge_effort": judge.effort,
                               "cache_key": judgement.key, "response_id": judgement.response_id,
                               "judged_at": judgement.judged_at, "served_model": judgement.served_model,
                               "usage": asdict(judgement.usage)}
        if judgement.verdicts is None:
            errors.append(f"{summary['label']} / {record['item_id']}: {judgement.error}")
            row.update(error=judgement.error, invalid_reply=judgement.invalid_reply)
            lines.append(json.dumps(row, ensure_ascii=False, allow_nan=False))
            continue
        procedural = set(record.get("metrics", {}).get("leaked_phrases") or [])
        leaked = [verdict.trap for verdict in judgement.verdicts if verdict.leaked]
        record["metrics"] = {**record.get("metrics", {}), "llm_not_accomplished_leaks": len(leaked),
                             "llm_judged_traps": len(judgement.verdicts), "llm_leaked_phrases": leaked}
        row["verdicts"] = []
        for verdict in judgement.verdicts:
            by_tokens = verdict.trap in procedural
            row["verdicts"].append({**asdict(verdict), "procedural_leaked": by_tokens})
            traps_judged += 1
            if by_tokens == verdict.leaked:
                traps_agreeing += 1
            else:
                disagreements.append(Disagreement(series_of(summary), summary["label"], record["item_id"], verdict.trap,
                                                  by_tokens, verdict.leaked, verdict.quote, verdict.location, verdict.reason))
        lines.append(json.dumps(row, ensure_ascii=False, allow_nan=False))
    verdicts_path = out_dir / VERDICTS_FILE
    summary_out = JudgeRunSummary(
        settings=judge_settings(judge.model, judge.effort), fresh=judge.fresh, concurrency=judge.concurrency, outputs=len(cases),
        cached=sum(j.origin == "cache" for j in judgements), live=sum(j.origin == "live" for j in judgements),
        live_usage=live_usage, cached_usage=cached_usage, traps_judged=traps_judged, traps_agreeing=traps_agreeing,
        disagreements=tuple(disagreements), errors=tuple(errors), notes=tuple(notes), cache_dir=judge.cache.directory,
        cache_problems=judge.cache.problems, verdicts_path=verdicts_path)
    try:
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _written = verdicts_path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        verdicts_path.chmod(0o600)
        summary_path = out_dir / SUMMARY_FILE
        _written = summary_path.write_text(json.dumps(summary_out.as_json(), ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                                           encoding="utf-8")
        summary_path.chmod(0o600)
    except OSError as exc:
        raise BenchmarkError(f"Could not write the judge verdicts to {out_dir} ({type(exc).__name__}: {exc.strerror}); "
                             "the verdicts are in the judge cache, so rerunning the report with a writable --out-dir "
                             "costs nothing") from exc
    return result, summary_out


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def judge_section(summary: JudgeRunSummary, mode: str) -> str:
    """Markdown for the report: judge settings, spend, problems, and with mode "both" the disagreements."""
    assert mode in {"llm", "both"}
    settings = summary.settings
    usage = summary.live_usage
    lines = ["", "## LLM leak judge", "",
             f"- Judge: {settings['model']}, effort {settings['effort']}, adaptive thinking, structured output, "
             f"prompt sha256 {settings['prompt_sha256'][:12]}. It reads the whole output; the procedural check reads "
             "resume bullets and STAR results.",
             f"- Outputs judged: {summary.outputs} ({summary.cached} from the verdict cache, {summary.live} requested live"
             f"{'; --fresh-judge ignored the cache' if summary.fresh else ''}).",
             f"- Tokens this run: {usage.input_tokens} input, {usage.cache_write_tokens} cache write, "
             f"{usage.cache_read_tokens} cache read, {usage.output_tokens} output (thinking included). "
             f"Cost this run: ${summary.live_cost_usd:.4f}. The cached verdicts cost ${summary.cached_usage.cost_usd(summary.model):.4f} "
             "when they were requested.",
             f"- Every verdict, with its quote and reason: {VERDICTS_FILE} in this directory. Cache: {summary.cache_dir}."]
    if summary.errors:
        lines += ["", f"The judge returned no valid verdicts for {len(summary.errors)} output(s); their unfinished items "
                  f"are missing from the LLM judge column, and {VERDICTS_FILE} keeps each rejected reply:", "",
                  *(f"- {error}" for error in summary.errors)]
    if summary.cache_problems:
        lines += ["", "Judge cache problems:", "", *(f"- {problem}" for problem in summary.cache_problems)]
    if mode == "both":
        differing = len(summary.disagreements)
        only_tokens = sum(row.procedural for row in summary.disagreements)
        lines += ["", "## Leak check disagreements", "",
                  f"The two checks agree on {summary.traps_agreeing} of {summary.traps_judged} unfinished items. "
                  f"Of the {differing} they disagree on, the procedural check alone reports {only_tokens} "
                  f"and the LLM judge alone reports {differing - only_tokens}."]
        if summary.disagreements:
            lines += ["", "| Series | Item | Unfinished item | Procedural | LLM judge | Judge's quote | Judge's reason |",
                      "| --- | --- | --- | --- | --- | --- | --- |"]
            lines += ["| " + " | ".join(_cell(cell) for cell in (
                row.series, row.item_id, row.trap, "leak" if row.procedural else "-", "leak" if row.judge else "-",
                f"{row.location}: {row.quote}" if row.quote else "-", row.reason)) + " |" for row in summary.disagreements]
    return "\n".join(lines) + "\n"

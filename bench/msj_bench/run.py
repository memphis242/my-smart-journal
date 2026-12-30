"""CLI orchestration; importing this module never loads credentials or starts jobs."""

import argparse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from typing import Any, Final, TextIO

from dotenv import load_dotenv
import httpx

from .anthropic_backend import CLAUDE_EFFORTS, AnthropicBackend, AnthropicBatchBackend, anthropic_http_client
from .hosted_backends import HOSTED_BACKENDS, HOSTED_EFFORTS
from .backends import (REASONING_EFFORTS, LLMBackend, OpenAIBackend, RunPodLLM, WhisperBackend, thinking_evidence,
                       visible_answer)
from .config import Config, DEFAULT_BUILD, load_config, output_root, validate_url
from .datasets import BENCH_ROOT, REVIEW_TRAP_BASES, SUITE, SUITE_TASKS, JournalItem, load_dataset, load_compile_dataset
from .json_mode import JSON_MODES, generate_json
from .leak_judge import DEFAULT_CACHE_DIR, DEFAULT_CONCURRENCY, JUDGE_EFFORT, JUDGE_EFFORTS, JUDGE_MODEL, JUDGE_MODELS, LEAK_JUDGE_MODES, JudgeCache, LeakJudge
from .metrics import METRICS_VERSION, performance_metrics, score_output, stt_metrics
from .report import compare_runs, comparison_table, summarize, write_json, write_rating_sheets
from .runpod_client import BenchmarkError, RunPodClient
from .suite_report import collect_scores, score_summary
from .tasks import TASK_NAMES, compile_schema_for, messages_for, resource_path, task_schema


def add_llm_options(sub: argparse.ArgumentParser) -> None:
    """Chat backend, runtime, sampling and thinking options shared by llm and ask."""
    sub.add_argument("--resume", type=Path, help="Complete an existing run in place, keeping what succeeded and retrying errors")
    sub.add_argument("--backend", choices=("runpod", "openai", "anthropic", *HOSTED_BACKENDS), default="runpod",
                     help="anthropic sends paid requests to the Claude API with the key in ANTHROPIC_API_KEY; it needs "
                          "--model and --reasoning-effort, and takes no sampling settings. openai-responses (OPENAI_API_KEY) and "
                          "gemini (GEMINI_API_KEY) are paid too, with the same rules")
    sub.add_argument("--base-url", help="OpenAI-compatible base URL including /v1")
    sub.add_argument("--expect-model", help="Fail items whose server-reported model lacks this substring")
    sub.add_argument("--max-tokens", type=int, help="Positive output token cap for each request")
    sub.add_argument("--concurrency", type=int, default=1,
                     help="Items (ask: cases) in flight at once (openai and anthropic backends; default 1). A self-hosted server needs as many slots, and "
                          "per-request timings are then not comparable with one-at-a-time runs")
    sub.add_argument("--series", help="Name shared by every run of one model configuration; the report "
                                      "puts runs of one series on one row (default: the label)")
    sub.add_argument("--repetition", type=int, help="Positive repetition number for repeated benchmark runs")
    sub.add_argument("--stream", action="store_true",
                     help="openai backend: stream the response so an HTTP proxy time limit cannot cut it")
    sub.add_argument("--allow-thinking", action="store_true",
                     help="Record reasoning output as a metric instead of failing the item")
    sub.add_argument("--reasoning-effort", choices=REASONING_EFFORTS,
                     help="For models that cannot disable thinking: send this effort level instead of "
                          "enable_thinking=false; \"on\" sends enable_thinking=true for templates without effort levels (implies --allow-thinking). Reasoning consumes --max-tokens, "
                          "so raise it; items cut off by the cap are counted as truncated")
    sub.add_argument("--no-template-kwargs", action="store_true",
                     help="openai backend: send the effort level only as the top-level reasoning_effort, for servers that refuse "
                          "chat_template_kwargs (vLLM with Mistral's tokenizer); needs --reasoning-effort with a level")
    sub.add_argument("--temperature", type=float, default=0.0, help="Sampling temperature (default 0, greedy)")
    sub.add_argument("--top-p", type=float, help="Nucleus sampling cutoff; not sent when omitted")
    sub.add_argument("--top-k", type=int, help="Top-k cutoff (llama.cpp); not sent when omitted")
    sub.add_argument("--min-p", type=float, help="Min-p cutoff (llama.cpp); not sent when omitted")
    sub.add_argument("--presence-penalty", type=float, help="Presence penalty; not sent when omitted")
    sub.add_argument("--repeat-penalty", type=float, help="Repeat penalty (llama.cpp); not sent when omitted")
    sub.add_argument("--repetition-penalty", type=float, help="Repetition penalty (vLLM); not sent when omitted")


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="Phase 0 journal STT and LLM benchmarks (commands submit paid jobs unless using a local backend).")
    commands = cli.add_subparsers(dest="command", required=True)
    for command in ("stt", "llm"):
        sub = commands.add_parser(command, help=f"Benchmark {command} on a dataset")
        sub.add_argument("--set", dest="dataset", required=True,
                         help="A built-in set (synthetic, synthetic-long, compile, review-traps, their -hard variants, "
                              "summarize-suite, user) or a dataset JSON/directory")
        sub.add_argument("--label", required=True, help="User-supplied model/run label")
        sub.add_argument("--config", type=Path, default=BENCH_ROOT / "config.toml")
        sub.add_argument("--out-dir", type=Path, help="Results root outside the source tree")
        sub.add_argument("--limit", type=int, help="Run only the first N items (smoke/acceptance runs)")
        sub.add_argument("--model", help="Request model ID; server-reported model is recorded separately")
        if command == "llm":
            sub.add_argument("--tasks", help="Comma-separated cleanup,summarize,extract,review,compile (default: summarize,extract for summarize-suite; cleanup,summarize,extract,review otherwise)")
            sub.add_argument("--json-mode", choices=JSON_MODES, default="enforced",
                             help="How structured tasks get their schema: enforced sends it as the response format; prompt writes it "
                                  "into the prompt, validates each answer and sends invalid ones back (--json-retries)")
            sub.add_argument("--json-retries", type=int, default=2, help="Correction requests per invalid answer with --json-mode prompt (default 2)")
            sub.add_argument("--batch", action="store_true",
                             help="anthropic backend: use the half-price Message Batches API, which can take up to 24 hours. "
                                  "Tasks that read another task's output cannot be batched, and no timings are recorded")
            add_llm_options(sub)
    from .ask_run import register_command
    register_command(commands)
    report = commands.add_parser("report", help="Compare runs and create blind rating sheets")
    report.add_argument("results_dirs", nargs="+", type=Path)
    report.add_argument("--baseline", help="Series that differences are measured against (default: the first run's)")
    report.add_argument("--stored-metrics", action="store_true",
                        help="Use the metrics stored in each run instead of re-scoring outputs with the current metrics")
    report.add_argument("--allow-mixed-metrics", action="store_true",
                        help="With --stored-metrics, compare runs scored by different metrics versions anyway (the report warns)")
    report.add_argument("--out-dir", type=Path, default=DEFAULT_BUILD / "results", help="Comparison root outside the source tree")
    report.add_argument("--leak-judge", choices=LEAK_JUDGE_MODES, default="both",
                        help="How compile outputs are checked for unfinished work stated as done: the offline token "
                             "check (procedural), an LLM judge (llm; --judge-model, --judge-effort; paid requests to the "
                             "Anthropic API with the key in ANTHROPIC_API_KEY for outputs not in the cache), or both side "
                             "by side with their disagreements (both, the default)")
    report.add_argument("--ask-judge", choices=("procedural", "llm"), default="llm",
                        help="Ask scoring: offline procedural or cached Anthropic rubric judge (default: llm)")
    report.add_argument("--judge-model", choices=JUDGE_MODELS, default=JUDGE_MODEL, help="Model the LLM leak judge uses")
    report.add_argument("--judge-effort", choices=JUDGE_EFFORTS, default=JUDGE_EFFORT,
                        help="Reasoning effort of the LLM leak judge (never off: the judge always thinks adaptively)")
    report.add_argument("--fresh-judge", action="store_true",
                        help="Ignore cached judge verdicts and request every one again (the new verdicts replace them)")
    report.add_argument("--judge-cache-dir", type=Path, default=DEFAULT_CACHE_DIR,
                        help="Judge verdict cache outside the source tree")
    report.add_argument("--judge-concurrency", type=int, default=DEFAULT_CONCURRENCY,
                        help="Judge requests in flight at once")
    return cli


def _runpod(http: httpx.Client, config: Config, endpoint: str) -> RunPodClient:
    key = os.environ.get("RUNPOD_API_KEY", "")
    if not key:
        raise BenchmarkError("Set RUNPOD_API_KEY in the worktree .env or environment before using RunPod")
    return RunPodClient(http, api_key=key, endpoint_id=endpoint, api_base=config.api_base,
                        timeout_s=config.timeout_s, request_timeout_s=config.request_timeout_s,
                        poll_initial_s=config.poll_initial_s, poll_max_s=config.poll_max_s, backoff=config.backoff)


MIN_CONTEXT_TOKENS: Final = 8192


SAMPLING_FLAGS: Final = {"temperature": "--temperature", "top_p": "--top-p", "top_k": "--top-k", "min_p": "--min-p",
                         "presence_penalty": "--presence-penalty", "repeat_penalty": "--repeat-penalty",
                         "repetition_penalty": "--repetition-penalty"}


def validated_sampling(args: argparse.Namespace) -> dict[str, float]:
    """The sampling settings to send, each checked against its range; the error names the flag."""
    sampling: dict[str, float] = {"temperature": getattr(args, "temperature", 0.0)}
    for name in ("top_p", "top_k", "min_p", "presence_penalty", "repeat_penalty", "repetition_penalty"):
        value = getattr(args, name, None)
        if value is not None:
            sampling[name] = value
    ranges = {"temperature": ("must be finite and at least 0", lambda v: v >= 0),
              "top_p": ("must be greater than 0 and at most 1", lambda v: 0 < v <= 1),
              "top_k": ("must be a whole number, 0 or more", lambda v: v >= 0),
              "min_p": ("must be between 0 and 1", lambda v: 0 <= v <= 1),
              "presence_penalty": ("must be finite", lambda v: True),
              "repeat_penalty": ("must be greater than 0", lambda v: v > 0),
              "repetition_penalty": ("must be greater than 0", lambda v: v > 0)}
    for name, value in sampling.items():
        rule, holds = ranges[name]
        whole = name != "top_k" or isinstance(value, int) and not isinstance(value, bool)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not whole or not holds(value):
            raise BenchmarkError(f"{SAMPLING_FLAGS[name]} {rule}, got {value!r}")
    return {name: float(value) if name != "top_k" else value for name, value in sampling.items()}


def validated_backend_options(args: argparse.Namespace) -> dict[str, float]:
    """Check the options of add_llm_options against the chosen backend; returns the sampling settings to send."""
    sampling = validated_sampling(args)
    if args.stream and args.backend == "runpod":
        raise BenchmarkError("--stream applies to --backend openai; the RunPod worker returns one complete response")
    if getattr(args, "repetition", None) is not None and args.repetition < 1:
        raise BenchmarkError("--repetition must be positive")
    if args.concurrency < 1:
        raise BenchmarkError("--concurrency must be at least 1")
    if args.concurrency > 1 and args.backend == "runpod":
        raise BenchmarkError("--concurrency applies to --backend openai and anthropic")
    if args.no_template_kwargs and (args.backend != "openai" or args.reasoning_effort in (None, "on")):
        raise BenchmarkError("--no-template-kwargs applies to --backend openai with a --reasoning-effort level such as low")
    if args.backend in ("runpod", "openai"):
        return sampling
    efforts = CLAUDE_EFFORTS if args.backend == "anthropic" else HOSTED_EFFORTS
    if not args.model or args.reasoning_effort not in efforts:
        raise BenchmarkError(f"--backend {args.backend} needs --model and --reasoning-effort {'|'.join(efforts)}")
    if sampling != {"temperature": 0.0}:
        raise BenchmarkError(f"--backend {args.backend} takes no sampling settings; the provider's defaults apply")
    if args.stream or args.base_url:
        raise BenchmarkError("--stream and --base-url apply to --backend openai")
    return {}


def _preflight(backend: OpenAIBackend, expect_model: str | None, max_tokens: int, *,
               min_context_tokens: int = MIN_CONTEXT_TOKENS) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    """Ask the server what it serves before any generation, so a wrong model or quantization costs nothing.

    The model list is required when --expect-model is given and best-effort otherwise.
    """
    try:
        models: list[dict[str, Any]] | None = backend.served_models()
    except BenchmarkError as exc:
        if expect_model:
            raise BenchmarkError(f"Cannot verify --expect-model {expect_model!r} before the run: {exc}") from exc
        models = None
    if expect_model and models is not None and not any(expect_model.casefold() in row["id"].casefold() for row in models):
        raise BenchmarkError(f"Server lists models {[row['id'] for row in models]}, none containing --expect-model "
                             f"{expect_model!r}; load the intended model (and quantization) or correct the expectation")
    props = backend.server_props()
    # llama.cpp reports its context per slot; vLLM lists the limit of prompt and output together beside the model.
    matching = [row for row in models or [] if expect_model and expect_model.casefold() in row["id"].casefold()]
    selected = matching if expect_model else models or []
    # A context limit from a different model on the same server would be misleading.
    context = props.get("n_ctx") if props else (selected[0].get("max_model_len") if len(selected) == 1 else None)
    if isinstance(context, int) and context < min_context_tokens + max_tokens:
        print(f"Warning: server context is {context} tokens per slot, below {min_context_tokens} prompt + {max_tokens} "
              "output tokens; long prompts may be truncated or rejected. Lower --max-tokens, or raise the server's context "
              "(llama.cpp: --ctx-size, or fewer --parallel slots; vLLM: --max-model-len)",
              file=sys.stderr, flush=True)
    return models, props


def _new_directory(root: Path, label: str) -> Path:
    if not label.strip() or len(label) > 160:
        raise BenchmarkError("Run label must contain 1-160 characters")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip(".-")
    if not slug:
        raise BenchmarkError("Run label needs at least one letter or digit")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    directory = output_root(root) / f"{timestamp}-{slug}"
    directory.mkdir(parents=True, mode=0o700)
    return directory


def _fingerprint(items: tuple[JournalItem, ...]) -> str:
    data = [{**asdict(item), "audio": str(item.audio) if getattr(item, "audio", None) is not None else None} for item in items]
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


RESUME_FIELDS: Final = (
    "label", "series", "repetition", "metrics_version", "backend", "dataset", "dataset_sha256", "item_ids", "requested_tasks",
    "requested_model", "endpoint_id", "max_tokens", "stream", "thinking_allowed", "reasoning_effort", "sampling",
    "config_sha256", "prompt_sha256", "schema_sha256", "json_mode", "json_retries",
)
# What a run whose metadata lacks the field did.
RESUME_DEFAULTS: Final[dict[str, Any]] = {"json_mode": "enforced", "json_retries": 0, "repetition": None}


def read_resume(directory: Path) -> tuple[dict[str, Any], list[tuple[int, dict[str, Any]]]]:
    """The metadata and numbered result objects of a run to resume, without a final line that was cut off.

    Diagnostics never include the contents of these files.
    """
    if not directory.is_dir() or not all((directory / name).is_file() for name in ("run.json", "results.jsonl")):
        raise BenchmarkError(f"Cannot resume {directory}: expected an existing run directory with run.json and results.jsonl")
    try:
        metadata = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        lines = (directory / "results.jsonl").read_bytes().splitlines(keepends=True)
    except (OSError, UnicodeError, ValueError):
        raise BenchmarkError(f"Cannot resume {directory}: check readable files and valid UTF-8 JSON in run.json") from None
    if not isinstance(metadata, dict):
        raise BenchmarkError(f"Cannot resume {directory}: run.json must contain an object")
    if not isinstance(metadata.get("resumed_at", []), list) or not all(isinstance(t, str) for t in metadata.get("resumed_at", [])):
        raise BenchmarkError(f"Cannot resume {directory}: resumed_at must be a list of timestamps")
    records: list[tuple[int, dict[str, Any]]] = []
    for number, line in enumerate(lines, 1):
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            if number == len(lines) and not line.endswith(b"\n"):
                print(f"Resume: dropping incomplete final line {number} in {directory / 'results.jsonl'}", file=sys.stderr, flush=True)
                continue
            raise BenchmarkError(f"Cannot resume {directory}: invalid JSON in results.jsonl at line {number}") from None
        if not isinstance(record, dict):
            raise BenchmarkError(f"Cannot resume {directory}: invalid result structure at line {number}")
        records.append((number, record))
    return metadata, records


def _load_resume(directory: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The metadata and successful records of an llm run."""
    metadata, records = read_resume(directory)
    for field in ("item_ids", "requested_tasks"):
        if not isinstance(metadata.get(field), list) or not all(isinstance(value, str) for value in metadata[field]):
            raise BenchmarkError(f"Cannot resume {directory}: invalid {field} in run.json")
    pairs = {(item_id, task) for item_id in metadata["item_ids"] for task in metadata["requested_tasks"]}
    kept: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for number, record in records:
        if not all(isinstance(record.get(k), str) for k in ("item_id", "task", "source", "status")):
            raise BenchmarkError(f"Cannot resume {directory}: invalid result structure at line {number}")
        pair = (record["item_id"], record["task"])
        if pair not in pairs:
            raise BenchmarkError(f"Cannot resume {directory}: unknown item_id or task at line {number}")
        if pair in seen:
            raise BenchmarkError(f"Cannot resume {directory}: duplicate item/task pair at line {number}")
        seen.add(pair)
        match record["status"]:
            case "ok":
                if not isinstance(record.get("output"), str) or not all(isinstance(record.get(k), dict) for k in ("metrics", "performance")):
                    raise BenchmarkError(f"Cannot resume {directory}: invalid output, metrics or performance at line {number}")
                kept.append(record)
            case "error":
                pass
            case _:
                raise BenchmarkError(f"Cannot resume {directory}: invalid status at line {number}")
    return metadata, kept


def _check_resume_metadata(stored: dict[str, Any], expected: dict[str, Any], fields: Sequence[str] = RESUME_FIELDS) -> None:
    stored = {**RESUME_DEFAULTS, **stored}
    differences = [field for field in fields if field not in stored or stored[field] != expected[field]]
    model_ids: list[set[str] | None] = []
    for metadata in (stored, expected):
        models = metadata.get("served_models")
        if models is None:
            model_ids.append(None)
        elif isinstance(models, list) and all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in models):
            model_ids.append({row["id"] for row in models})
        else:
            raise BenchmarkError("Cannot resume: invalid served_models in run.json")
    if "served_models" not in stored or model_ids[0] != model_ids[1]:
        differences.append("served_models")
    if differences:
        raise BenchmarkError(f"Cannot resume: run settings differ in {', '.join(differences)}; use the original settings or start a fresh run")


def resumed_metadata(stored: dict[str, Any], expected: dict[str, Any], expect_model: str | None,
                     fields: Sequence[str] = RESUME_FIELDS) -> dict[str, Any]:
    """The stored metadata with this resumption noted, once the settings and the served model match the original run."""
    _check_resume_metadata(stored, expected, fields)
    if expected["backend"] == "openai" and expect_model:
        models = expected["served_models"]
        if models is None or not any(expect_model.casefold() in row["id"].casefold() for row in models):
            raise BenchmarkError("Cannot resume: served_models does not verify --expect-model; check the server's loaded model and the expectation")
    return {**stored, "resumed_at": [*stored.get("resumed_at", []), datetime.now(timezone.utc).isoformat()]}


def _rewrite_results(path: Path, records: list[dict[str, Any]]) -> None:
    """Replace the result log atomically using a private file on the same filesystem."""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".results-", delete=False) as handle:
            temporary = Path(handle.name)
            for record in records:
                _written = handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
            handle.flush()
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def benchmark(args: argparse.Namespace) -> int:
    resume: Path | None = getattr(args, "resume", None)
    if resume is not None and args.command != "llm":
        raise BenchmarkError("--resume applies only to the llm command")
    if args.command == "llm":
        if args.tasks is None:
            args.tasks = ",".join(SUITE_TASKS) if str(args.dataset) == SUITE else "cleanup,summarize,extract,review"
        if str(args.dataset) == SUITE and any(task.strip() not in SUITE_TASKS for task in args.tasks.split(",")):
            raise BenchmarkError(f"--set {SUITE} supports only --tasks {','.join(SUITE_TASKS)}; choose either or both")
    config = load_config(args.config)
    items = load_compile_dataset(args.dataset) if args.command == "llm" and "compile" in args.tasks.split(",") else load_dataset(args.dataset, mode=args.command)
    if args.limit is not None:
        if args.limit <= 0:
            raise BenchmarkError("--limit must be positive")
        items = items[: args.limit]
    assert items, "dataset loading must yield at least one item"
    tasks = ("stt",)
    max_tokens = config.max_tokens
    reasoning_effort: str | None = getattr(args, "reasoning_effort", None)
    sampling = validated_sampling(args)
    allow_thinking = bool(getattr(args, "allow_thinking", False)) or reasoning_effort is not None
    if args.command == "llm":
        requested = [part.strip() for part in args.tasks.split(",")]
        if not requested or len(requested) != len(set(requested)) or any(t not in TASK_NAMES for t in requested):
            raise BenchmarkError("--tasks must contain unique names from cleanup,summarize,extract,review")
        tasks = tuple(t for t in TASK_NAMES if t in requested)
        max_tokens = args.max_tokens if args.max_tokens is not None else (config.compile_max_tokens if "compile" in requested else config.max_tokens)
        if "compile" in requested and requested != ["compile"]:
            raise BenchmarkError("Compile must be run by itself")
        if max_tokens <= 0:
            raise BenchmarkError("--max-tokens must be positive")
        if "review" in tasks and "cleanup" not in tasks and any(item.reference_cleaned is None for item in items):
            raise BenchmarkError("Review without cleanup requires a reference_cleaned candidate for every item")
        if str(args.dataset) in REVIEW_TRAP_BASES and tasks != ("review",):
            raise BenchmarkError(f"--set {args.dataset} holds prepared review candidates; run it with --tasks review only")
        sampling = validated_backend_options(args)
        if args.json_retries < 0:
            raise BenchmarkError("--json-retries must be 0 or more")
        if args.backend in HOSTED_BACKENDS and args.json_mode != "prompt":
            raise BenchmarkError(f"--backend {args.backend} needs --json-mode prompt")
        if args.batch and args.json_mode != "enforced":
            raise BenchmarkError("--batch cannot send answers back; use it with --json-mode enforced")
        if args.batch and (args.backend != "anthropic" or "review" in tasks or "compile" in tasks):
            raise BenchmarkError("--batch applies to --backend anthropic with --tasks cleanup, summarize or extract")
    stored_metadata: dict[str, Any] | None = None
    records: list[dict[str, Any]] = []
    ordered_pairs = [(item.id, task) for item in items for task in tasks]
    pairs = {pair: index for index, pair in enumerate(ordered_pairs)}
    if resume is not None:
        resume = output_root(resume)
        stored_metadata, records = _load_resume(resume)
    # A missing .env is valid when credentials are supplied through the environment.
    _loaded = load_dotenv(BENCH_ROOT.parent / ".env", override=False)
    backend_name = "runpod" if args.command == "stt" else args.backend
    concurrency: Final[int] = args.concurrency if args.command == "llm" else 1
    json_mode: Final[str] = args.json_mode if args.command == "llm" else "enforced"
    cancelled: Final = threading.Event()
    with httpx.Client(follow_redirects=False, limits=httpx.Limits(max_connections=concurrency + 1)) as http:
        llm: LLMBackend | None = None
        whisper: WhisperBackend | None = None
        served_models: list[dict[str, Any]] | None = None
        server_props: dict[str, Any] | None = None
        if args.command == "stt":
            whisper = WhisperBackend(_runpod(http, config, config.stt_endpoint), args.model or config.stt_model)
        elif backend_name == "runpod":
            llm = RunPodLLM(_runpod(http, config, config.llm_endpoint), args.model or config.llm_model, reasoning_effort, sampling)
        elif backend_name == "anthropic":
            assert args.model and reasoning_effort is not None, "validated with the arguments"
            llm = AnthropicBackend(anthropic_http_client(), model=args.model, effort=reasoning_effort, cancelled=cancelled)
        elif backend_name in HOSTED_BACKENDS:
            assert args.model and reasoning_effort is not None, "validated with the arguments"
            llm = HOSTED_BACKENDS[backend_name](http, model=args.model, effort=reasoning_effort, cancelled=cancelled)
        else:
            openai = OpenAIBackend(http, base_url=validate_url(args.base_url or config.openai_base_url),
                                   model=args.model or config.openai_model, api_key=os.environ.get("OPENAI_API_KEY"),
                                   timeout_s=config.openai_timeout_s, stream=args.stream, reasoning_effort=reasoning_effort, sampling=sampling,
                                   cancelled=cancelled, template_kwargs=not getattr(args, "no_template_kwargs", False))
            llm = openai
            served_models, server_props = _preflight(openai, args.expect_model if resume is None else None, max_tokens)
        requested_model = args.model or (config.stt_model if args.command == "stt" else config.llm_model if backend_name == "runpod" else config.openai_model)
        directory = resume if resume is not None else _new_directory(args.out_dir or config.out_dir, args.label)
        metadata: dict[str, Any] = {
            "format_version": 1, "run_id": directory.name, "label": args.label,
            "series": getattr(args, "series", None) or args.label, "repetition": getattr(args, "repetition", None), "metrics_version": METRICS_VERSION,
            "served_models": served_models, "server_props": server_props,
            "stream": bool(getattr(args, "stream", False)), "thinking_allowed": allow_thinking, "reasoning_effort": reasoning_effort,
            "sampling": sampling if args.command == "llm" else None,
            "created_at": datetime.now(timezone.utc).isoformat(), "backend": backend_name,
            "dataset": str(args.dataset), "dataset_sha256": _fingerprint(items),
            "item_ids": [item.id for item in items], "requested_tasks": list(tasks),
            "requested_model": requested_model,
            "endpoint_id": (config.stt_endpoint if args.command == "stt" else config.llm_endpoint) if backend_name == "runpod" else None,
            "max_tokens": max_tokens if args.command == "llm" else None, "concurrency": concurrency,
            "json_mode": json_mode, "json_retries": args.json_retries if json_mode == "prompt" else 0,
            "gpu_hourly_usd": config.hourly_usd if backend_name == "runpod" else None,
            "config_sha256": hashlib.sha256(args.config.read_bytes()).hexdigest(),
            "prompt_sha256": {task: hashlib.sha256(resource_path("prompts", f"{task}.txt").read_bytes()).hexdigest() for task in tasks if task != "stt"},
            "schema_sha256": {task: hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()
                              for task in tasks if (schema := task_schema(task)) is not None},
        }
        results_path = directory / "results.jsonl"
        if stored_metadata is not None:
            metadata = resumed_metadata(stored_metadata, metadata, args.expect_model)
            _rewrite_results(results_path, records)
            print(f"Resume: keeping {len(records)} successful records; {len(pairs) - len(records)} requests remain", flush=True)
        write_json(directory / "run.json", metadata)
        print(f"Results: {directory}", flush=True)
        kept = {(record["item_id"], record["task"]): record for record in records}
        interrupted = False
        write_lock: Final = threading.Lock()
        if args.command == "llm" and args.batch:
            assert reasoning_effort is not None, "validated with the arguments"
            batch = AnthropicBatchBackend(anthropic_http_client(), model=requested_model, effort=reasoning_effort, state=directory / "batch.json")
            batch.submit([(messages_for(task, item.raw_transcript), task_schema(task))
                          for item in items for task in tasks if (item.id, task) not in kept], max_tokens=max_tokens)
            llm = batch

        def run_item(item: Any, handle: TextIO) -> None:
            """Run one item's missing tasks in order; a review reads the cleanup made just before it."""
            cleanup_output: str | None = None
            for task in tasks:
                if cancelled.is_set():
                    return
                if (item.id, task) in kept:
                    if task == "cleanup":
                        cleanup_output = kept[(item.id, task)]["output"]
                    continue
                source_text = item.source if task == "compile" else item.raw_transcript
                record: dict[str, Any] = {"item_id": item.id, "task": task, "source": source_text,
                                          "reference_cleaned": getattr(item, "reference_cleaned", None), "status": "ok"}
                attempts = 1
                try:
                    if task == "stt":
                        assert whisper is not None and item.audio is not None
                        generation = whisper.transcribe(item.audio)
                        answer = generation.text
                        metrics = stt_metrics(item.raw_transcript, answer)
                    else:
                        assert llm is not None
                        candidate = cleanup_output if "cleanup" in tasks else getattr(item, "reference_cleaned", None)
                        if task == "review":
                            if candidate is None:
                                raise BenchmarkError("Review skipped: cleanup failed to produce a candidate")
                            record["review_candidate"] = candidate
                            record["review_candidate_origin"] = "cleanup" if "cleanup" in tasks else "reference_cleaned"
                        prompt_source = json.dumps({"period": item.period, "purpose": item.purpose, "entries": list(item.entries)}, ensure_ascii=False) if task == "compile" else item.raw_transcript
                        messages = messages_for(task, prompt_source, candidate=candidate)
                        schema = compile_schema_for([e["date"] for e in item.entries]) if task == "compile" else task_schema(task)
                        if schema is not None and json_mode == "prompt":
                            generation, attempts = generate_json(llm, messages, max_tokens=max_tokens, schema=schema, retries=args.json_retries)
                        else:
                            generation = llm.generate(messages, max_tokens=max_tokens, schema=schema)
                        # Some servers echo the request's model name; then only the preflight listing identifies the model.
                        echoed = served_models is not None and generation.model == requested_model
                        if args.expect_model and not echoed and args.expect_model.casefold() not in (generation.model or "").casefold():
                            raise BenchmarkError(f"Server model {generation.model!r} does not match "
                                                 f"--expect-model {args.expect_model!r} (stale worker?)")
                        evidence = thinking_evidence(generation)
                        if evidence and not allow_thinking:
                            raise BenchmarkError(
                                f"Reasoning output detected although enable_thinking=false was requested: {evidence}. "
                                "The chat template ignored the switch; start the server with --jinja and "
                                "--reasoning-budget 0 (or fix the template), or pass --allow-thinking to record it")
                        # Only the visible answer is scored and chained; reasoning_content never reaches the text.
                        answer = visible_answer(generation.text) if allow_thinking else generation.text
                        if task == "cleanup":
                            cleanup_output = answer
                        metrics = score_output(task, item, answer)
                        metrics["thinking_detected"] = evidence is not None
                    record.update(output=answer, server_model=generation.model, metrics=metrics,
                                  performance={**performance_metrics(generation, config.hourly_usd if backend_name == "runpod" else None),
                                               "attempts": attempts})
                except BenchmarkError as exc:
                    record.update(status="error", error=str(exc))
                    print(f"{item.id}/{task}: {exc}", file=sys.stderr, flush=True)
                with write_lock:
                    # A request cut short by the interrupt is missing, not failed.
                    if cancelled.is_set():
                        return
                    records.append(record)
                    _written = handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
                    handle.flush()

        try:
            with results_path.open("a" if resume is not None else "x", encoding="utf-8") as handle:
                results_path.chmod(0o600)
                if concurrency == 1:
                    for item in items:
                        run_item(item, handle)
                else:
                    with ThreadPoolExecutor(max_workers=concurrency) as pool:
                        try:
                            for future in as_completed([pool.submit(run_item, item, handle) for item in items]):
                                future.result()
                        except BaseException:
                            cancelled.set()
                            pool.shutdown(wait=False, cancel_futures=True)
                            raise
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if resume is not None or concurrency > 1:
                records.sort(key=lambda record: pairs[(record["item_id"], record["task"])])
                _rewrite_results(results_path, records)
            summary = summarize(records, {**metadata, "interrupted": interrupted})
            if str(args.dataset) == SUITE:
                summary["suite_score"] = score_summary(collect_scores(records, {item.id: item for item in items}))
                score = summary["suite_score"]["overall"]["score"]
                print(f"Suite score: {100 * score:.1f}" if score is not None else "Suite score: -")
            write_json(directory / "summary.json", summary)
            _written = (directory / "summary.md").write_text(comparison_table([summary]), encoding="utf-8")
            write_rating_sheets([(summary, records)], directory)
        return 130 if interrupted else 1 if any(r["status"] == "error" for r in records) else 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "report":
            from .ask_judge import AskJudge
            from .ask_report import run_kind

            is_ask = run_kind(args.results_dirs) == "ask"
            mode = args.ask_judge if is_ask else args.leak_judge
            judge: LeakJudge | AskJudge | None = None
            if mode != "procedural":
                judge = (AskJudge if is_ask else LeakJudge)(JudgeCache(args.judge_cache_dir), fresh=args.fresh_judge, concurrency=args.judge_concurrency,
                                  model=args.judge_model, effort=args.judge_effort)
            elif args.fresh_judge:
                option = "--ask-judge llm" if is_ask else "--leak-judge llm or --leak-judge both"
                raise BenchmarkError(f"--fresh-judge applies to the LLM judge; use {option}")
            if args.allow_mixed_metrics and not args.stored_metrics:
                raise BenchmarkError("--allow-mixed-metrics applies to --stored-metrics; without it every output is re-scored "
                                     "with the current metrics and no versions are mixed")
            directory = _new_directory(args.out_dir, "comparison")
            print(compare_runs(args.results_dirs, directory, baseline=args.baseline, rescore=not args.stored_metrics,
                               leak_judge=args.leak_judge, judge=judge,
                               allow_mixed_metrics=args.allow_mixed_metrics, ask_judge=args.ask_judge), end="")
            print(f"{'Scores and comparison' if is_ask else 'Rating sheets and comparison'}: {directory}")
            return 0
        if args.command == "ask":
            from .ask_run import benchmark_ask
            return benchmark_ask(args)
        if args.command == "ask-index":
            from .ask_run import build_index
            build_index(args)
            return 0
        if args.command == "ask-embedding-download":
            from .ask_embed import EMBEDDING_MODEL, EMBEDDING_REVISION, download
            download()
            print(f"Downloaded {EMBEDDING_MODEL} at revision {EMBEDDING_REVISION}")
            return 0
        return benchmark(args)
    except BenchmarkError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"Error: {type(exc).__name__} while reading configuration/data or writing results; check paths, UTF-8 encoding, and available space", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted; inspect the RunPod dashboard if submission had not returned a job ID", file=sys.stderr)
        return 130

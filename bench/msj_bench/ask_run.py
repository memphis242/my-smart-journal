"""Ask command registration, private run persistence, and procedural summary tables."""

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
from typing import Any, Final, TextIO

import httpx

from .anthropic_backend import AnthropicBackend, anthropic_http_client
from .hosted_backends import HOSTED_BACKENDS
from .ask_agent import ChatBackend, run_case, sum_performance
from .ask_data import AskSet, Case, World, load_set
from .ask_metrics import ASK_METRICS_VERSION, aggregate
from .ask_embed import EMBEDDING_MODEL, EMBEDDING_REVISION, default_encoder
from .ask_index_file import ASK_INDEX_VERSION, rebuild
from .ask_tools import AskIndex
from .backends import OpenAIBackend, RunPodLLM
from .config import load_config, output_root, validate_url
from .datasets import BENCH_ROOT
from .metrics import METRICS_VERSION
from .report import write_json
from .runpod_client import BenchmarkError
from .tasks import resource_path

MIN_ASK_CONTEXT: Final = 24_000

# What a resumed run must share with the original, beside the served model.
RESUME_FIELDS: Final = (
    "kind",
    "label",
    "series",
    "repetition",
    "backend",
    "requested_model",
    "endpoint_id",
    "stream",
    "thinking_allowed",
    "reasoning_effort",
    "sampling",
    "dataset",
    "set_fingerprint",
    "case_ids",
    "max_steps",
    "max_tokens",
    "step_max_tokens",
    "reasoning_replayed",
    "ask_metrics_version",
    "ask_index_version",
    "embedding_model",
    "embedding_revision",
    "index_sha256",
    "config_sha256",
    "prompt_sha256",
    "schema_sha256",
)


def register_command(commands: Any) -> None:
    from .run import add_llm_options

    sub = commands.add_parser("ask", help="Benchmark the Ask assistant on scripted notes conversations")
    sub.add_argument("--set", dest="dataset", default="ask-suite", help="ask-suite or a private set directory")
    sub.add_argument("--label", required=True, help="User-supplied model/run label")
    sub.add_argument("--config", type=Path, default=BENCH_ROOT / "config.toml")
    sub.add_argument("--out-dir", type=Path, help="Results root outside the source tree")
    sub.add_argument("--limit", type=int, help="Run the first N selected cases")
    sub.add_argument("--model", help="Request model ID; server-reported model is recorded separately")
    sub.add_argument("--worlds", help="Comma-separated world ids")
    sub.add_argument("--categories", help="Comma-separated categories")
    sub.add_argument("--cases", help="Comma-separated case ids")
    sub.add_argument(
        "--max-steps", type=int, help="Model calls per turn before forcing an answer (default: [ask].max_steps)"
    )
    sub.add_argument(
        "--step-max-tokens",
        type=int,
        help="Output token cap of a model call that is not yet the final answer (default: [ask].step_max_tokens). "
        "An answer cut off by it is written again with --max-tokens",
    )
    add_llm_options(sub)
    _parser = commands.add_parser(
        "ask-embedding-download", help="Fetch the embedding model of the Ask search index into the local cache"
    )
    build = commands.add_parser(
        "ask-index", help="Embed the notes of an Ask set and store the search index beside them, where it is out of date"
    )
    build.add_argument("--set", dest="dataset", default="ask-suite", help="ask-suite or a private set directory")


def build_index(args: argparse.Namespace) -> None:
    rebuild(load_set(args.dataset).worlds, default_encoder())


def select_cases(dataset: AskSet, args: argparse.Namespace) -> list[tuple[World, Case]]:
    selected = [(world, case) for world in dataset.worlds for case in world.cases]
    for flag, available, value in (
        ("worlds", {w.id for w in dataset.worlds}, lambda w, c: w.id),
        ("categories", {c.category for w in dataset.worlds for c in w.cases}, lambda w, c: c.category),
        ("cases", {c.id for w in dataset.worlds for c in w.cases}, lambda w, c: c.id),
    ):
        raw = getattr(args, flag, None)
        if raw is not None:
            choices = [p.strip() for p in raw.split(",")]
            if any(not p for p in choices) or len(set(choices)) != len(choices) or not set(choices) <= available:
                raise BenchmarkError(f"--{flag} must contain unique existing ids or names from the set")
            selected = [(w, c) for w, c in selected if value(w, c) in choices]
    if args.limit is not None:
        if args.limit <= 0:
            raise BenchmarkError("--limit must be positive")
        selected = selected[: args.limit]
    if not selected:
        raise BenchmarkError("No Ask cases selected; check --set and the world, category and case filters")
    return selected


def summarize_ask(records: Sequence[Mapping[str, Any]], metadata: Mapping[str, Any]) -> dict[str, Any]:
    calls = [call for r in records for t in r["turns"] for call in t["model_calls"]]
    return {
        **metadata,
        **aggregate(records),
        "cases_ok": sum(r["status"] == "ok" for r in records),
        "cases_total": len(records),
        "cases_selected": len(metadata.get("case_ids", [])),
        "performance": sum_performance(calls),
        "server_models": sorted({c["server_model"] for c in calls if c.get("server_model")}),
    }


def summary_markdown(summary: Mapping[str, Any]) -> str:
    lines = [
        "| Group | Cases | Score |",
        "| --- | ---: | ---: |",
        f"| Overall | {summary['cases_ok']}/{summary['cases_total']} | {_cell(summary['overall'])} |",
    ]
    for dimension in ("category", "difficulty", "world"):
        for name, stats in summary["per_" + dimension].items():
            lines.append(f"| {dimension}: {_cell(name)} | {stats['cases']} | {_cell(stats['score'])} |")
    lines += ["", "| Pooled count | Value |", "| --- | ---: |"]
    pooled = summary["pooled"]
    for name in ("evidence", "key_facts", "cite"):
        found = {"evidence": "satisfied", "key_facts": "found", "cite": "found"}[name]
        lines.append(f"| {name} | {pooled[name + '_' + found]}/{pooled[name + '_total']} |")
    for role, counts in pooled["evidence_by_role"].items():
        lines.append(f"| evidence {role} | {counts['satisfied']}/{counts['total']} |")
    for name, value in pooled.items():
        if name.startswith(("evidence", "key_facts", "cite")):
            continue
        if isinstance(value, dict):
            value = f"{value['met']}/{value['total']} ({_cell(value['share'])})"
        lines.append(f"| {name} | {_cell(value)} |")
    lines += ["", "| Performance total | Value |", "| --- | ---: |"]
    for name, value in summary["performance"].items():
        lines.append(f"| {name} | {_cell(value)} |")
    return "\n".join(lines) + "\n"


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def read_run(directory: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load Ask run metadata and replayable case records for a later judge or report."""
    try:
        metadata = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        records = [
            json.loads(line)
            for line in (directory / "results.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, ValueError, UnicodeError):
        raise BenchmarkError(
            "Cannot read run.json and results.jsonl; check the run directory and JSON encoding"
        ) from None
    if not isinstance(metadata, dict) or metadata.get("kind") != "ask":
        raise BenchmarkError("run.json: field kind must be ask")
    if not all(
        isinstance(r, dict)
        and isinstance(r.get("case_id"), str)
        and isinstance(r.get("turns"), list)
        and isinstance(r.get("messages"), list)
        for r in records
    ):
        raise BenchmarkError("results.jsonl: each case needs case_id, turns and messages fields")
    return metadata, records


def load_resume(directory: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The metadata and successful cases of an Ask run; failed and interrupted cases are left out, to be run again."""
    from .run import read_resume

    metadata, records = read_resume(directory)
    if metadata.get("kind") != "ask" or not isinstance(metadata.get("case_ids"), list):
        raise BenchmarkError(f"Cannot resume {directory}: it is not an Ask run")
    kept: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, record in records:
        case_id, status = record.get("case_id"), record.get("status")
        if case_id not in metadata["case_ids"] or case_id in seen:
            raise BenchmarkError(f"Cannot resume {directory}: unknown or repeated case_id at line {number}")
        if status not in ("ok", "error") or not all(isinstance(record.get(k), list) for k in ("turns", "messages")):
            raise BenchmarkError(f"Cannot resume {directory}: invalid status, turns or messages at line {number}")
        seen.add(case_id)
        if status == "ok":
            kept.append(record)
    return metadata, kept


def tools_unused(selected: Sequence[tuple[World, Case]], records: Sequence[Mapping[str, Any]]) -> bool:
    """Whether no model call used a tool although an answered case needs evidence from the notes."""
    needs = {case.id for _, case in selected if any(turn.evidence for turn in case.turns)}
    return any(r["case_id"] in needs and r["status"] == "ok" for r in records) and not any(
        call["tool_calls"] for r in records for turn in r["turns"] for call in turn["model_calls"]
    )


def benchmark_ask(args: argparse.Namespace) -> int:
    from . import run as harness

    config = load_config(args.config)
    dataset = load_set(args.dataset)
    selected = select_cases(dataset, args)
    max_tokens = args.max_tokens if args.max_tokens is not None else config.ask_max_tokens
    max_steps = args.max_steps if args.max_steps is not None else config.ask_max_steps
    step_max_tokens = args.step_max_tokens if args.step_max_tokens is not None else config.ask_step_max_tokens
    if max_tokens <= 0 or max_steps <= 0 or step_max_tokens <= 0:
        raise BenchmarkError("--max-tokens, --step-max-tokens and --max-steps must be positive")
    sampling = harness.validated_backend_options(args)
    allow_thinking = args.allow_thinking or args.reasoning_effort is not None
    resume: Final[Path | None] = output_root(args.resume) if args.resume is not None else None
    stored: dict[str, Any] | None = None
    records: list[dict[str, Any]] = []
    if resume is not None:
        stored, records = load_resume(resume)
    _loaded = harness.load_dotenv(BENCH_ROOT.parent / ".env", override=False)
    # Loaded before the first request, so that a stale index or a missing embedding model costs no model time and leaves no run.
    indices = {world.id: AskIndex(world) for world in {w.id: w for w, _ in selected}.values()}
    model = args.model or (config.llm_model if args.backend == "runpod" else config.openai_model)
    concurrency: Final[int] = args.concurrency
    cancelled: Final = threading.Event()
    with httpx.Client(follow_redirects=False, limits=httpx.Limits(max_connections=concurrency + 1)) as http:
        models = props = None
        backend: ChatBackend
        if args.backend == "runpod":
            backend = RunPodLLM(
                harness._runpod(http, config, config.llm_endpoint), model, args.reasoning_effort, sampling
            )
        elif args.backend == "anthropic":
            backend = AnthropicBackend(
                anthropic_http_client(), model=model, effort=args.reasoning_effort, cancelled=cancelled
            )
        elif args.backend in HOSTED_BACKENDS:
            backend = HOSTED_BACKENDS[args.backend](http, model=model, effort=args.reasoning_effort, cancelled=cancelled)
        else:
            backend = openai = OpenAIBackend(
                http,
                base_url=validate_url(args.base_url or config.openai_base_url),
                model=model,
                api_key=os.environ.get("OPENAI_API_KEY"),
                timeout_s=config.openai_timeout_s,
                stream=args.stream,
                reasoning_effort=args.reasoning_effort,
                sampling=sampling,
                cancelled=cancelled,
                template_kwargs=not args.no_template_kwargs,
            )
            models, props = harness._preflight(
                openai, args.expect_model if resume is None else None, max_tokens, min_context_tokens=MIN_ASK_CONTEXT
            )
        directory = resume or harness._new_directory(args.out_dir or config.out_dir, args.label)
        metadata: dict[str, Any] = {
            "format_version": 1,
            "kind": "ask",
            "run_id": directory.name,
            "label": args.label,
            "series": args.series or args.label,
            "repetition": args.repetition,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "backend": args.backend,
            "requested_model": model,
            "served_models": models,
            "server_props": props,
            "endpoint_id": config.llm_endpoint if args.backend == "runpod" else None,
            "stream": args.stream,
            "thinking_allowed": allow_thinking,
            "reasoning_effort": args.reasoning_effort,
            "sampling": sampling,
            "dataset": str(args.dataset),
            "set_fingerprint": dataset.fingerprint,
            "dataset_sha256": dataset.fingerprint,
            "metrics_version": METRICS_VERSION,
            "item_ids": [c.id for _, c in selected],
            "requested_tasks": ["ask"],
            "case_ids": [c.id for _, c in selected],
            "max_steps": max_steps,
            "max_tokens": max_tokens,
            "step_max_tokens": step_max_tokens,
            "concurrency": concurrency,
            "reasoning_replayed": True,
            "ask_metrics_version": ASK_METRICS_VERSION,
            "ask_index_version": ASK_INDEX_VERSION,
            "embedding_model": EMBEDDING_MODEL,
            "embedding_revision": EMBEDDING_REVISION,
            "index_sha256": {world: index.stored_sha256 for world, index in indices.items()},
            "config_sha256": hashlib.sha256(args.config.read_bytes()).hexdigest(),
            "prompt_sha256": hashlib.sha256(resource_path("prompts", "ask.txt").read_bytes()).hexdigest(),
            "schema_sha256": hashlib.sha256(resource_path("schemas", "ask_tools.json").read_bytes()).hexdigest(),
            "gpu_hourly_usd": config.hourly_usd if args.backend == "runpod" else None,
        }
        results_path = directory / "results.jsonl"
        if stored is not None:
            metadata = harness.resumed_metadata(stored, metadata, args.expect_model, RESUME_FIELDS)
            harness._rewrite_results(results_path, records)
            print(f"Resume: keeping {len(records)} cases; {len(selected) - len(records)} remain", flush=True)
        write_json(directory / "run.json", metadata)
        print(f"Results: {directory}", flush=True)
        order: Final = {case.id: position for position, (_, case) in enumerate(selected)}
        kept: Final = frozenset(record["case_id"] for record in records)
        remaining: Final = [(world, case) for world, case in selected if case.id not in kept]
        write_lock: Final = threading.Lock()
        interrupted = False

        def run_one(world: World, case: Case, handle: TextIO) -> bool:
            """Run and store one case; False when it was interrupted."""
            if cancelled.is_set():
                return False
            record = run_case(
                backend,
                world,
                case,
                max_tokens=max_tokens,
                max_steps=max_steps,
                step_max_tokens=step_max_tokens,
                allow_thinking=allow_thinking,
                hourly_usd=metadata["gpu_hourly_usd"],
                expect_model=args.expect_model,
                requested_model=model,
                served_models=models,
                index=indices[world.id],
            )
            with write_lock:
                # A case cut short because the whole run stops is missing, not failed.
                if cancelled.is_set():
                    return False
                records.append(record)
                _written = handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
                handle.flush()
            if record["status"] == "error":
                reason = next(turn["error"] for turn in record["turns"] if turn["status"] == "error")
                print(f"{case.id}: case failed: {reason}", file=sys.stderr, flush=True)
            return not record.get("interrupted", False)

        try:
            with results_path.open("a" if resume is not None else "x", encoding="utf-8") as handle:
                results_path.chmod(0o600)
                if concurrency == 1:
                    interrupted = not all(run_one(world, case, handle) for world, case in remaining)
                else:
                    with ThreadPoolExecutor(max_workers=concurrency) as pool:
                        try:
                            for future in as_completed([pool.submit(run_one, w, c, handle) for w, c in remaining]):
                                _finished = future.result()
                        except BaseException:
                            cancelled.set()
                            pool.shutdown(wait=False, cancel_futures=True)
                            raise
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if resume is not None or concurrency > 1:
                records.sort(key=lambda record: order[record["case_id"]])
                harness._rewrite_results(results_path, records)
            summary = summarize_ask(records, {**metadata, "interrupted": interrupted})
            write_json(directory / "summary.json", summary)
            path = directory / "summary.md"
            _written = path.write_text(summary_markdown(summary), encoding="utf-8")
            path.chmod(0o600)
        if interrupted:
            return 130
        if tools_unused(selected, records):
            print(
                "Error: the model never called a tool. If the answers contain tool markup, the server does not parse this "
                "model's tool calls (llama.cpp: --jinja; vLLM: --enable-auto-tool-choice and --tool-call-parser)",
                file=sys.stderr,
                flush=True,
            )
            return 1
        return 1 if any(r["status"] == "error" for r in records) else 0

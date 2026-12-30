#!/usr/bin/env python3
"""Run repeated benchmarks against an already-running OpenAI-compatible inference server."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

import model_sweep

DEEPINFRA_URL = "https://api.deepinfra.com/v1/openai"


def checked_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise model_sweep.SweepError("--base-url must be an HTTP(S) URL without credentials, a query, or a fragment")
    return value.rstrip("/")


def run(args: argparse.Namespace) -> int:
    os.umask(0o077)
    if args.profile == "deepinfra":
        key = os.environ.get("DEEPINFRA_API_KEY", "")
        if not key:
            raise model_sweep.SweepError("DEEPINFRA_API_KEY is missing; set it before a DeepInfra run")
        if not args.model_id or args.max_tokens is None or args.ask_max_tokens is None:
            raise model_sweep.SweepError("DeepInfra needs --model-id, --max-tokens, and --ask-max-tokens for the selected hosted model")
        url = checked_url(args.base_url or DEEPINFRA_URL)
        if url != DEEPINFRA_URL:
            raise model_sweep.SweepError("DeepInfra credentials are only sent to https://api.deepinfra.com/v1/openai")
    else:
        key = os.environ.get("MSJ_LOCAL_API_KEY", "local")
        url = checked_url(args.base_url or "http://127.0.0.1:8000/v1")
    selected = model_sweep.select(model_sweep.load_manifest()["models"], args.model)
    if len(selected) != 1:
        raise model_sweep.SweepError("--model must name exactly one model")
    model = dict(selected[0])
    if args.model_id:
        if not args.series:
            raise model_sweep.SweepError("--model-id needs --series to identify the actual served configuration")
        model["repo"] = args.model_id
    if args.series:
        if not args.series.strip():
            raise model_sweep.SweepError("--series cannot be empty")
        model["series"] = args.series
    if args.max_tokens is not None:
        model["max_tokens"] = args.max_tokens
    if args.ask_max_tokens is not None:
        model["ask_max_tokens"] = args.ask_max_tokens
    if min(model["max_tokens"], model["ask_max_tokens"]) < 1:
        raise model_sweep.SweepError("--max-tokens and --ask-max-tokens must be positive")
    expect = args.expect_model or model["repo"]
    if not expect.strip():
        raise model_sweep.SweepError("--expect-model cannot be empty")
    directory = args.state.expanduser().resolve()
    if directory.is_relative_to(model_sweep.BENCH.parent):
        raise model_sweep.SweepError("--state must be outside the source tree")
    directory.mkdir(parents=True, exist_ok=True)
    identity = {"model": model, "url": url, "profile": args.profile, "expect_model": expect, "concurrency": args.concurrency,
                "benchmark_sha256": model_sweep.benchmark_fingerprint()}
    identity_hash = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    path = directory / "state.json"
    with (directory / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise model_sweep.SweepError(f"{directory} is already in use by another benchmark process") from exc
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("identity_sha256") != identity_hash:
                raise model_sweep.SweepError(f"{path} belongs to a different model or configuration; use the original options or a new --state directory")
        else:
            state = {"format_version": 1, "identity": identity, "identity_sha256": identity_hash, "repetitions": {}}
            model_sweep.save(path, state)
        for repetition in range(1, args.repetitions + 1):
            index = str(repetition)
            previous = state["repetitions"].get(index, {})
            if previous.get("status") == "done":
                print(f"repetition {repetition}: already complete", flush=True)
                continue
            attempt = previous.get("attempt", 0) + 1
            output = directory / f"repetition-{repetition}" / f"attempt-{attempt}"
            output.mkdir(parents=True, exist_ok=False)
            entry = {"status": "running", "attempt": attempt, "output": str(output)}
            state["repetitions"][index] = entry
            model_sweep.save(path, state)
            environment = model_sweep.round_environment({**model, "_repetition": repetition, "_out": output}, key)
            # The inference server receives only its own credential.
            allowed = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
                       "XDG_CACHE_HOME", "HF_HOME", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "SSL_CERT_FILE",
                       "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CUDA_VISIBLE_DEVICES", "OMP_NUM_THREADS",
                       "REASONING_EFFORT", "OPENAI_API_KEY"}
            environment = {name: value for name, value in environment.items() if name in allowed or name.startswith("MSJ_BENCH_")}
            environment["MSJ_BENCH_CONCURRENCY"] = str(args.concurrency)
            command = [str(model_sweep.BENCH / "scripts" / "model_round_openai.sh"), model["series"], expect, url]
            print(f"repetition {repetition}/{args.repetitions}, attempt {attempt}; log {output / 'round.log'}", flush=True)
            try:
                with (output / "round.log").open("ab") as log:
                    result = subprocess.run(command, env=environment, stdout=log, stderr=subprocess.STDOUT, check=False)
            except OSError as exc:
                entry.update(status="failed", error=f"Could not start benchmark: {exc}")
                model_sweep.save(path, state)
                raise model_sweep.SweepError(f"repetition {repetition}: {entry['error']}") from exc
            complete, failures, detail = (False, 0, "")
            if result.returncode:
                complete, failures, detail = model_sweep.completed_round(output, repetition)
            entry["status"] = "done" if result.returncode == 0 or complete else "failed"
            entry["exit_code"] = result.returncode
            if complete:
                entry["failed_items"] = failures
                print(f"repetition {repetition}: complete with {failures} failed items; retained", flush=True)
            elif result.returncode:
                entry["error"] = detail
            model_sweep.save(path, state)
            if result.returncode and not complete:
                raise model_sweep.SweepError(f"repetition {repetition} failed with exit code {result.returncode}: {detail}; see {output / 'round.log'}. Re-run this command to retry it")
        print(f"Completed {args.repetitions} repetitions; results and state in {directory}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("local", "deepinfra"), default="local")
    parser.add_argument("--model", required=True, help="One model name from sweep.toml")
    parser.add_argument("--series", help="Unique series for the served configuration; required with --model-id")
    parser.add_argument("--model-id", help="Override the requested model ID on the server")
    parser.add_argument("--expect-model", help="Substring expected in the server model list (default: requested model ID)")
    parser.add_argument("--base-url", help="OpenAI-compatible base URL")
    parser.add_argument("--state", type=Path, required=True, help="Output and resumable state directory outside the source tree")
    parser.add_argument("--repetitions", type=model_sweep.positive_int, default=5)
    parser.add_argument("--concurrency", type=model_sweep.positive_int, default=1)
    parser.add_argument("--max-tokens", type=model_sweep.positive_int)
    parser.add_argument("--ask-max-tokens", type=model_sweep.positive_int)
    try:
        return run(parser.parse_args())
    except (model_sweep.SweepError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

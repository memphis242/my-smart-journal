"""Worker entrypoint: start llama-server, wait until it is healthy, then serve RunPod jobs."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
import os
import subprocess
import sys
import threading
import time
from typing import Any

import httpx

import handler
import server

DEFAULT_MAX_CONCURRENCY = 8
DEFAULT_REQUEST_TIMEOUT_S = 600.0
DEFAULT_FAIL_DELAY_S = 20.0


def fail(message: str, delay_s: float, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """Log a fatal error, keep the container up for ``delay_s`` so the log is captured, then exit 1."""
    print(f"worker: ERROR: {message}", file=sys.stderr, flush=True)
    print(f"worker: exiting in {delay_s:.0f} s so the message reaches the worker log", file=sys.stderr, flush=True)
    sleep(delay_s)
    sys.exit(1)


def positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise server.ConfigError(f"{name}={raw!r} is not a number.") from None
    if not 0 < value < float("inf"):
        raise server.ConfigError(f"{name}={raw!r} must be a positive, finite number.")
    return value


def positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "")
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise server.ConfigError(f"{name}={raw!r} is not an integer.") from None
    if value < 1:
        raise server.ConfigError(f"{name}={raw!r} must be at least 1.")
    return value


def watch(
    process: subprocess.Popen[bytes],
    stopping: threading.Event,
    exit_process: Callable[[int], None] = os._exit,
) -> None:
    """Exit the worker when llama-server dies on its own; a requested shutdown is silent."""
    code = process.wait()
    if stopping.is_set():
        return
    print(f"worker: llama-server exited with status {code}; exiting so RunPod replaces this worker",
          file=sys.stderr, flush=True)
    exit_process(1)


def stop_server(process: subprocess.Popen[bytes], stopping: threading.Event, grace_s: float = 30.0) -> None:
    """Terminate llama-server (killing it after ``grace_s``) without triggering the watcher's crash exit."""
    stopping.set()
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def main() -> None:
    env = server.current_environment()
    fail_delay_s = DEFAULT_FAIL_DELAY_S
    process: subprocess.Popen[bytes] | None = None
    try:
        fail_delay_s = positive_float(env, "LLAMA_FAIL_DELAY_S", DEFAULT_FAIL_DELAY_S)
        timeout_s = server.startup_timeout_s(env)
        request_timeout_s = positive_float(env, "LLAMA_REQUEST_TIMEOUT_S", DEFAULT_REQUEST_TIMEOUT_S)
        max_concurrency = positive_int(env, "MAX_CONCURRENCY", DEFAULT_MAX_CONCURRENCY)
        process = server.start(env)
        server.wait_until_healthy(process, server.base_url(), timeout_s)
    except (server.ConfigError, server.StartupError) as exc:
        if process is not None:
            stop_server(process, threading.Event())
        fail(str(exc), fail_delay_s)
        return
    assert process is not None

    stopping = threading.Event()
    threading.Thread(target=watch, args=(process, stopping), daemon=True).start()
    print("worker: llama-server is healthy; starting the RunPod handler", file=sys.stderr, flush=True)

    import runpod  # imported late: only the container installs the RunPod SDK

    image_tag = env.get("MSJ_IMAGE_TAG") or None
    client = httpx.AsyncClient(base_url=server.base_url(), timeout=httpx.Timeout(request_timeout_s, connect=10.0))

    async def run_job(job: dict[str, Any]) -> AsyncIterator[Any]:
        async for item in handler.handle(client, job.get("input") or {}, image_tag=image_tag):
            yield item

    try:
        runpod.serverless.start(
            {
                "handler": run_job,
                "concurrency_modifier": lambda _current: max_concurrency,
                "return_aggregate_stream": True,
            }
        )
    finally:
        # The SDK returns on SIGTERM/SIGINT; llama-server is stopped here, not in a signal handler.
        stop_server(process, stopping)


if __name__ == "__main__":
    main()

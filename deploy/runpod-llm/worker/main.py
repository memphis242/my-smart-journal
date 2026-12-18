"""Worker entrypoint: start llama-server, wait until it is healthy, then serve RunPod jobs."""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
import signal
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


def _fail(message: str, delay_s: float) -> None:
    # A fatal error that exits within milliseconds can leave the worker log empty, so the
    # container stays up briefly to let this message reach the log.
    print(f"worker: ERROR: {message}", file=sys.stderr, flush=True)
    print(f"worker: exiting in {delay_s:.0f} s so the message reaches the worker log", file=sys.stderr, flush=True)
    time.sleep(delay_s)
    sys.exit(1)


def _positive_float(env: dict[str, str], name: str, default: float) -> float:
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


def _watch(process: subprocess.Popen[bytes]) -> None:
    code = process.wait()
    print(f"worker: llama-server exited with status {code}; exiting so RunPod replaces this worker",
          file=sys.stderr, flush=True)
    os._exit(1)


def main() -> None:
    env = server.current_environment()
    fail_delay_s = DEFAULT_FAIL_DELAY_S
    process: subprocess.Popen[bytes] | None = None
    try:
        fail_delay_s = _positive_float(env, "LLAMA_FAIL_DELAY_S", DEFAULT_FAIL_DELAY_S)
        timeout_s = server.startup_timeout_s(env)
        request_timeout_s = _positive_float(env, "LLAMA_REQUEST_TIMEOUT_S", DEFAULT_REQUEST_TIMEOUT_S)
        max_concurrency = int(_positive_float(env, "MAX_CONCURRENCY", DEFAULT_MAX_CONCURRENCY))
        process = server.start(env)
        server.wait_until_healthy(process, server.base_url(), timeout_s)
    except (server.ConfigError, server.StartupError) as exc:
        if process is not None and process.poll() is None:
            process.terminate()
        _fail(str(exc), fail_delay_s)
        return
    assert process is not None

    child = process

    def terminate(_signum: int, _frame: Any) -> None:
        child.terminate()
        sys.exit(0)

    signal.signal(signal.SIGTERM, terminate)
    threading.Thread(target=_watch, args=(child,), daemon=True).start()
    print("worker: llama-server is healthy; starting the RunPod handler", file=sys.stderr, flush=True)

    import runpod  # imported late: only the container installs the RunPod SDK

    client = httpx.AsyncClient(base_url=server.base_url(), timeout=httpx.Timeout(request_timeout_s, connect=10.0))

    async def run_job(job: dict[str, Any]) -> AsyncIterator[Any]:
        async for item in handler.handle(client, job.get("input") or {}):
            yield item

    runpod.serverless.start(
        {
            "handler": run_job,
            "concurrency_modifier": lambda _current: max_concurrency,
            "return_aggregate_stream": True,
        }
    )


if __name__ == "__main__":
    main()

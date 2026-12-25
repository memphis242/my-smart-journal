"""Measure an OpenAI-compatible server's total generation speed as the number of simultaneous requests rises.

Workers send the summarization suite's own prompts back to back; each level adds workers to the ones already
running, waits out a warm-up, then counts streamed tokens for a fixed window. Outputs are neither kept nor scored.
The server needs at least as many slots as the highest level. A vLLM server's own token counters (GET /metrics)
are recorded beside the streamed events, since one event can hold several tokens there. OPENAI_API_KEY holds the server's key.
"""

import argparse
from collections import Counter
import itertools
import json
import multiprocessing
from multiprocessing.connection import Connection
import os
from pathlib import Path
import random
import re
import signal
import sys
import threading
import time
from typing import Any, Final

import httpx

from msj_bench.backends import REASONING_EFFORTS, chat_body
from msj_bench.config import output_root, validate_url
from msj_bench.datasets import SUITE, SUITE_TASKS, load_dataset
from msj_bench.runpod_client import BenchmarkError
from msj_bench.tasks import messages_for, task_schema

SEED: Final = 20261224
PROCESSES: Final = 12


class Worker:
    """One process's share of the requests in flight, one thread each; the lock guards its counters."""

    def __init__(self, url: str, key: str, bodies: list[bytes], limit: int) -> None:
        self._url = f"{url}/chat/completions"
        # Uncompressed, so that streamed events can be counted without decoding.
        self._headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept-Encoding": "identity"}
        self._bodies = itertools.cycle(bodies)
        self._lock = threading.Lock()
        self._counts: Counter[str] = Counter()
        self._http = httpx.Client(timeout=300, limits=httpx.Limits(max_connections=limit))
        self._running = 0

    def grow(self, requests: int) -> None:
        for _ in range(requests - self._running):
            threading.Thread(target=self._work, daemon=True).start()
        self._running = max(self._running, requests)

    def snapshot(self) -> Counter[str]:
        with self._lock:
            return Counter(self._counts)

    def _add(self, **counts: int) -> None:
        with self._lock:
            self._counts.update(counts)

    def _work(self) -> None:
        while True:
            with self._lock:
                body = next(self._bodies)
            try:
                self._request(body)
            except httpx.HTTPError as exc:
                self._add(errors=1, **{f"error {type(exc).__name__}": 1})
                time.sleep(1)

    def _request(self, body: bytes) -> None:
        events = 0
        tail = b""
        with self._http.stream("POST", self._url, headers=self._headers, content=body) as response:
            if not response.is_success:
                self._add(errors=1, **{f"error HTTP {response.status_code}": 1})
                time.sleep(1)
                return
            for chunk in response.iter_raw():
                # Whole lines only; llama-server sends one event per token, so counting them avoids parsing under load.
                lines, newline, rest = (tail + chunk).rpartition(b"\n")
                tail = rest
                if newline:
                    count = lines.count(b'"content":"') + lines.count(b'"reasoning_content":"') + lines.count(b'"reasoning":"')
                    events += count
                    self._add(events=count)
                    if b'"usage"' in lines:
                        self._finish(lines, events)
                        return
        self._add(errors=1, **{"error stream ended early": 1})

    def _finish(self, lines: bytes, events: int) -> None:
        line = next(line for line in lines.splitlines() if b'"usage"' in line)
        usage = json.loads(line.removeprefix(b"data:")).get("usage") or {}
        self._add(finished=1, finished_events=events, finished_tokens=int(usage.get("completion_tokens") or 0),
                  prompt_tokens=int(usage.get("prompt_tokens") or 0))


def serve_worker(pipe: Connection, url: str, key: str, bodies: list[bytes], limit: int) -> None:
    """Child process: grow to the number received, or answer None with the counters so far."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    worker = Worker(url, key, bodies, limit)
    while True:
        try:
            requests = pipe.recv()
        except EOFError:
            return
        if requests is None:
            pipe.send(worker.snapshot())
        else:
            worker.grow(requests)


class Load:
    """The requests in flight, spread over processes so that reading the streams never limits the server."""

    def __init__(self, url: str, key: str, bodies: list[bytes], limit: int) -> None:
        self._pipes: list[Connection] = []
        self._processes: list[multiprocessing.Process] = []
        for index in range(PROCESSES):
            parent, child = multiprocessing.Pipe()
            process = multiprocessing.Process(target=serve_worker, daemon=True,
                                              args=(child, url, key, bodies[index::PROCESSES], limit))
            process.start()
            child.close()
            self._pipes.append(parent)
            self._processes.append(process)

    def grow(self, requests: int) -> None:
        for index, pipe in enumerate(self._pipes):
            pipe.send(requests // PROCESSES + (index < requests % PROCESSES))

    def snapshot(self) -> Counter[str]:
        for pipe in self._pipes:
            pipe.send(None)
        return sum((pipe.recv() for pipe in self._pipes), Counter())

    def close(self) -> None:
        for process in self._processes:
            process.terminate()


SERVER_COUNTERS: Final = re.compile(r"^vllm:(generation_tokens_total|prompt_tokens_total|num_preemptions_total)(?:\{.*\})? (\S+)$", re.MULTILINE)


def server_counters(url: str) -> dict[str, float]:
    """vLLM's cumulative token counters, or nothing for servers that do not publish them."""
    try:
        response = httpx.get(f"{url.removesuffix('/v1')}/metrics", timeout=10)
    except httpx.HTTPError:
        return {}
    totals: Counter[str] = Counter()
    if response.is_success:
        for name, value in SERVER_COUNTERS.findall(response.text):
            totals[name] += float(value)
    return dict(totals)


def request_bodies(args: argparse.Namespace) -> list[bytes]:
    sampling = {"temperature": args.temperature}
    bodies = [json.dumps({**chat_body(messages_for(task, item.raw_transcript), "local", args.max_tokens, task_schema(task),
                                   passthrough=False, stream=True, reasoning_effort=args.reasoning_effort,
                                   sampling=sampling), **args.extra}).encode()
              for item in load_dataset(SUITE) for task in args.tasks.split(",")]
    random.Random(SEED).shuffle(bodies)
    return bodies


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Server URL including /v1")
    parser.add_argument("--levels", default="1,8,16,32,64,128", help="Rising numbers of simultaneous requests")
    parser.add_argument("--warmup", default="20", help="Seconds before each level's window: one value, or one per level "
                        "(a level is only settled once the prompts it added have been read)")
    parser.add_argument("--window", type=float, default=40, help="Seconds measured at each level")
    parser.add_argument("--max-tokens", type=int, default=131072)
    parser.add_argument("--reasoning-effort", choices=REASONING_EFFORTS)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--tasks", default=",".join(SUITE_TASKS), help="Comma-separated suite tasks to draw requests from")
    parser.add_argument("--extra", type=json.loads, default={}, metavar="JSON",
                        help='Extra request fields, for example {"backend_sampling": true}')
    parser.add_argument("--out", type=Path, required=True, help="JSON result file outside the source tree")
    args = parser.parse_args()
    try:
        levels = [int(level) for level in args.levels.split(",")]
        warmups = [float(seconds) for seconds in args.warmup.split(",")]
        warmups = warmups * len(levels) if len(warmups) == 1 else warmups
        if levels != sorted(set(levels)) or levels[0] < 1 or args.window <= 0 or min(warmups) < 0 or len(warmups) != len(levels):
            raise ValueError
    except ValueError:
        parser.error("--levels needs rising positive integers, --window a positive and --warmup one non-negative number or one per level")
    if not set(args.tasks.split(",")) <= set(SUITE_TASKS) or not isinstance(args.extra, dict):
        parser.error(f"--tasks takes {','.join(SUITE_TASKS)}; --extra takes a JSON object")
    key = os.environ.get("OPENAI_API_KEY", "")
    if not key:
        parser.error("set OPENAI_API_KEY to the server's key")
    try:
        out = output_root(args.out)
        url = validate_url(args.base_url).rstrip("/")
        load = Load(url, key, request_bodies(args), levels[-1])
    except BenchmarkError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    rows: list[dict[str, Any]] = []
    try:
        for level, warmup in zip(levels, warmups, strict=True):
            load.grow(level)
            time.sleep(warmup)
            counters, counted = server_counters(url), time.monotonic()
            before, started = load.snapshot(), time.monotonic()
            time.sleep(args.window)
            after, seconds = load.snapshot(), time.monotonic() - started
            delta = Counter({name: after[name] - before[name] for name in after})
            rate = delta["events"] / seconds
            counters_after, counter_seconds = server_counters(url), time.monotonic() - counted
            server = {f"server_{name}_per_s": (counters_after[name] - counters[name]) / counter_seconds
                      for name in counters.keys() & counters_after.keys()}
            rows.append({"requests": level, "events_per_s": rate, "per_request": rate / level, "seconds": seconds, **server, **delta})
            print(f"{level:4} requests: {rate:7.0f} events/s total, {rate / level:6.1f} each; "
                  f"{''.join(f'{name} {value:.0f}; ' for name, value in sorted(server.items()))}"
                  f"{delta['finished']} finished, {delta['errors']} errors", flush=True)
    except KeyboardInterrupt:
        print("Interrupted; keeping the levels measured so far", file=sys.stderr)
    finally:
        total = load.snapshot()
        load.close()
        # How many tokens one streamed event stands for, by the server's own count.
        ratio = total["finished_tokens"] / total["finished_events"] if total["finished_events"] else None
        out.parent.mkdir(parents=True, exist_ok=True)
        _written = out.write_text(json.dumps({"tasks": args.tasks, "extra": args.extra, "levels": rows, "tokens_per_event": ratio, "totals": dict(total)}, indent=2) + "\n")
        print(f"tokens per event: {ratio if ratio is None else round(ratio, 3)}; totals: {dict(total)}; saved {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

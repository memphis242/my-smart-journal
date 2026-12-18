#!/usr/bin/env python3
"""Post-deploy checks for the RunPod LLM endpoint, used by the CD smoke.

    check_worker.py --endpoint-id ID --expect-image-tag TAG --expect-model NAME [--timeout S]
    check_worker.py --verify-results DIR --expect-model NAME

The first form submits a ``/v1/models`` job and requires the answering worker to report the
deployed image tag (so a stale worker from before the update cannot pass) and exactly the
expected model name. A stale worker is retried until the timeout. The second form requires every
record the benchmark wrote under DIR to be ok and to report exactly the expected model, the same
exact match the backend applies through ``expect_model``. RUNPOD_API_KEY comes from the environment.

Exit status: 0 pass, 1 check failed, 2 usage or environment error.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
import urllib.error
import urllib.request

API_BASE = "https://api.runpod.ai/v2"
POLL_INTERVAL_S = 5.0
RETRY_INTERVAL_S = 20.0
REQUEST_TIMEOUT_S = 30.0
_TERMINAL_FAILURES = {"FAILED", "CANCELLED", "TIMED_OUT"}


class CheckError(Exception):
    """A check failed; the message says which and what to do."""


def _request(method: str, url: str, api_key: str, body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    request = urllib.request.Request(
        url, method=method, data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
            payload = json.loads(response.read(1 << 20))
    except urllib.error.HTTPError as exc:
        exc.close()
        raise CheckError(f"{method} {url} returned HTTP {exc.code}; check RUNPOD_API_KEY and the endpoint id") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise CheckError(f"{method} {url} failed ({type(exc).__name__}); check connectivity and retry") from None
    if not isinstance(payload, dict):
        raise CheckError(f"{method} {url} returned a non-object body")
    return payload


def evaluate_models_output(output: Any, expect_tag: str, expect_model: str) -> str | None:
    """None when the job output passes; ``"stale"`` for a worker on another image tag.

    Raises CheckError for any other mismatch (wrong model, malformed output, error item).
    """
    item = output[0] if isinstance(output, list) and len(output) == 1 else output
    if not isinstance(item, dict):
        raise CheckError("the /v1/models job returned an unexpected output shape")
    if "error" in item:
        raise CheckError(f"the worker answered with an error: {str(item['error'])[:300]}")
    if item.get("msj_image_tag") != expect_tag:
        return "stale"
    data = item.get("data")
    model = data[0].get("id") if isinstance(data, list) and data and isinstance(data[0], dict) else None
    if model != expect_model:
        raise CheckError(f"the worker reports model {model!r} but endpoint.toml expects exactly {expect_model!r}")
    return None


def check_worker(
    endpoint_id: str, api_key: str, expect_tag: str, expect_model: str, timeout_s: float,
    *, call: Callable[..., dict[str, Any]] = _request,
    clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
) -> None:
    deadline = clock() + timeout_s
    base = f"{API_BASE}/{endpoint_id}"
    last_seen = "no answer"
    while clock() < deadline:
        job = call("POST", f"{base}/run", api_key, {"input": {"openai_route": "/v1/models"}})
        job_id = job.get("id")
        if not isinstance(job_id, str) or not job_id:
            raise CheckError(f"POST {base}/run returned no job id")
        while True:
            state = call("GET", f"{base}/status/{job_id}", api_key)
            status = state.get("status")
            if status == "COMPLETED":
                verdict = evaluate_models_output(state.get("output"), expect_tag, expect_model)
                if verdict is None:
                    print(f"worker check passed: image tag {expect_tag!r}, model {expect_model!r}")
                    return
                output = state.get("output")
                item = output[0] if isinstance(output, list) and output else {}
                last_seen = f"worker reported image tag {item.get('msj_image_tag') if isinstance(item, dict) else None!r}"
                break
            if status in _TERMINAL_FAILURES:
                raise CheckError(f"the /v1/models job ended with status {status}; inspect the endpoint's worker logs")
            if clock() >= deadline:
                call("POST", f"{base}/cancel/{job_id}", api_key)
                raise CheckError(f"no worker answered within {timeout_s:.0f} s (job cancelled); last status {status}")
            sleep(POLL_INTERVAL_S)
        print(f"stale worker ({last_seen}, expected {expect_tag!r}); retrying", file=sys.stderr, flush=True)
        sleep(RETRY_INTERVAL_S)
    raise CheckError(f"only stale workers answered within {timeout_s:.0f} s; {last_seen}, expected {expect_tag!r}. "
                     "Check that the endpoint update was applied and old workers are being replaced.")


def verify_results(directory: Path, expect_model: str) -> int:
    """Check every benchmark record under ``directory``; returns how many were verified."""
    files = sorted(directory.rglob("results.jsonl"))
    if not files:
        raise CheckError(f"no results.jsonl under {directory}; the benchmark did not write results")
    count = 0
    for path in files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            record = json.loads(line)
            where = f"{path.name}:{number} ({record.get('item_id')}/{record.get('task')})"
            if record.get("status") != "ok":
                raise CheckError(f"{where} did not succeed: {str(record.get('error'))[:300]}")
            if record.get("server_model") != expect_model:
                raise CheckError(f"{where} reports model {record.get('server_model')!r}; "
                                 f"expected exactly {expect_model!r}")
            count += 1
    if count == 0:
        raise CheckError(f"{directory} holds no benchmark records")
    return count


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--endpoint-id", default=os.environ.get("RUNPOD_ENDPOINT_ID", ""))
    parser.add_argument("--expect-image-tag")
    parser.add_argument("--expect-model", required=True)
    parser.add_argument("--timeout", type=float, default=2400.0)
    parser.add_argument("--verify-results", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.verify_results is not None:
            count = verify_results(args.verify_results, args.expect_model)
            print(f"verified {count} benchmark record(s): all ok, model exactly {args.expect_model!r}")
            return 0
        api_key = os.environ.get("RUNPOD_API_KEY", "")
        if not (api_key and args.endpoint_id and args.expect_image_tag):
            print("check_worker.py: needs RUNPOD_API_KEY, --endpoint-id and --expect-image-tag", file=sys.stderr)
            return 2
        check_worker(args.endpoint_id, api_key, args.expect_image_tag, args.expect_model, args.timeout)
        return 0
    except (CheckError, OSError, ValueError) as exc:
        print(f"check_worker.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

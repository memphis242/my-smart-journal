#!/usr/bin/env python3
"""Benchmark many models on one Pod: the Pod stays up while pod_supervisor.py swaps the served model.

  model_sweep.py plan [--models a,b]          time and cost estimate; starts nothing
  model_sweep.py run --state DIR [--models a,b]   creates a paid Pod, runs every set for each model, deletes the Pod

`run` keeps its progress in DIR/state.json and skips models that are done, so the same command continues a sweep. A model that
fails is recorded and the sweep goes on. Results live under --state. The MSJ_BENCH_PYTHON interpreter
needs requirements-ask.txt and the embedding model.
"""
import argparse
import base64
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

BENCH: Final = Path(__file__).resolve().parents[1]
MANIFEST: Final = BENCH / "sweep.toml"
POD_NAME: Final = "msj-bench-sweep"
BOOT_MINUTES: Final = (10, 25)  # measured on 2026-12-25: 9 to 24
SWAP_MINUTES: Final = (3, 7)  # stop, load from local disk, compile, smoke test
IDLE_MINUTES: Final = 20
START_LIMIT_S: Final = 25 * 60
SUPPLIED_TO_POD: Final = ("name", "repo", "drafter", "exclude", "weights_gb", "context", "args", "vllm", "setup")


class SweepError(Exception):
    pass


def load_manifest(path: Path = MANIFEST) -> dict[str, Any]:
    manifest = tomllib.loads(path.read_text(encoding="utf-8"))
    models = [{**manifest["defaults"], **model, "args": [*manifest["args"], *model["args"]]} for model in manifest["models"]]
    for model in models:
        # The server refuses a request whose prompt and output cap exceed the context.
        if model["max_tokens"] >= model["context"] or model["ask_max_tokens"] + 24_000 > model["context"]:
            raise SweepError(f"{model['name']}: the output caps do not fit in the context of {model['context']} tokens")
    if len({model["name"] for model in models}) != len(models) or len({model["series"] for model in models}) != len(models):
        raise SweepError("model names and series must be unique")
    return {**manifest, "models": models}


def benchmark_fingerprint() -> str:
    """Identify inputs that must stay fixed across the repetitions of a comparison."""
    digest = hashlib.sha256()
    paths = [BENCH / "config.toml"]
    for folder in ("msj_bench", "prompts", "schemas", "data", "scripts"):
        paths.extend(path for path in (BENCH / folder).rglob("*") if path.is_file() and "__pycache__" not in path.parts
                     and not (folder == "data" and "user" in path.relative_to(BENCH / folder).parts))
    for path in sorted(paths):
        digest.update(str(path.relative_to(BENCH)).encode() + b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def select(models: Sequence[Mapping[str, Any]], names: str | None) -> list[Mapping[str, Any]]:
    if names is None:
        return list(models)
    wanted = names.split(",")
    unknown = sorted(set(wanted) - {model["name"] for model in models})
    if unknown:
        raise SweepError(f"unknown models: {', '.join(unknown)}; known: {', '.join(model['name'] for model in models)}")
    return [model for model in models if model["name"] in wanted]


def estimate_minutes(models: Sequence[Mapping[str, Any]], repetitions: int = 5) -> tuple[int, int]:
    low, high = (BOOT_MINUTES[i] + sum(repetitions * model["bench_minutes"][i] + SWAP_MINUTES[i] for model in models) for i in (0, 1))
    return low, high


def hourly_price(gpu: str) -> float:
    listed = json.loads(subprocess.run(["runpodctl", "gpu", "list"], check=True, capture_output=True, text=True).stdout)
    price = next((entry.get("securePricePerHr") for entry in listed if entry["gpuId"] == gpu), None)
    if not price:
        raise SweepError(f"RunPod lists no secure-cloud price for {gpu}")
    return float(price)


def round_environment(model: Mapping[str, Any], key: str) -> dict[str, str]:
    """What model_round_openai.sh needs to run every set for this model."""
    environment = {name: value for name, value in os.environ.items() if name != "REASONING_EFFORT" and not name.startswith("MSJ_BENCH_")}
    environment.update({name: os.environ[name] for name in ("MSJ_BENCH_PYTHON", "MSJ_BENCH_OUT") if name in os.environ})
    environment.update(OPENAI_API_KEY=key, MSJ_BENCH_MODEL=model["repo"], MSJ_BENCH_STREAM="1", MSJ_BENCH_JSON_MODE="prompt",
                       MSJ_BENCH_CONCURRENCY="128", MSJ_BENCH_SAMPLING=" ".join(model["sampling"]),
                       MSJ_BENCH_MAX_TOKENS=str(model["max_tokens"]), MSJ_BENCH_ASK_MAX_TOKENS=str(model["ask_max_tokens"]),
                       MSJ_BENCH_SUITE="1", MSJ_BENCH_HARD="1", MSJ_BENCH_ASK="only" if model.get("ask_only", False) else "1")
    if "_repetition" in model:
        environment["MSJ_BENCH_REPETITION"] = str(model["_repetition"])
    if "_out" in model:
        environment["MSJ_BENCH_OUT"] = str(model["_out"])
    if not model.get("stream", True):
        environment["MSJ_BENCH_STREAM"] = "0"
    if not model.get("template_kwargs", True):
        environment["MSJ_BENCH_TEMPLATE_KWARGS"] = "0"
    if model.get("ask_smoke_optional", False):
        environment["MSJ_BENCH_ASK_SMOKE_OPTIONAL"] = "1"
    if "reasoning" in model:
        environment["REASONING_EFFORT"] = model["reasoning"]
    return environment


def pod_arguments(manifest: Mapping[str, Any], models: Sequence[Mapping[str, Any]], key: str, max_minutes: int) -> list[str]:
    packed = base64.b64encode(zlib.compress((BENCH / "scripts" / "pod_supervisor.py").read_bytes(), 9)).decode()
    supplied = [{name: model[name] for name in SUPPLIED_TO_POD if name in model} for model in models]
    environment = {"SWEEP_CODE": packed, "SWEEP_KEY": key, "SWEEP_MODELS": json.dumps(supplied, separators=(",", ":")),
                   "SWEEP_MAX_MINUTES": str(max_minutes), "SWEEP_IDLE_MINUTES": str(IDLE_MINUTES)}
    start = {"entrypoint": ["python3", "-c"],
             "cmd": ["import base64,os,zlib;exec(compile(zlib.decompress(base64.b64decode(os.environ.pop('SWEEP_CODE'))),'pod_supervisor','exec'))"]}
    return ["runpodctl", "pod", "create", "--name", POD_NAME, "--gpu-id", manifest["gpu"], "--image", manifest["image"],
            "--container-disk-in-gb", str(manifest["disk_gb"]), "--ports", "8000/http,8001/http", "--ssh=false",
            "--min-cuda-version", manifest["min_cuda"], "--env", json.dumps(environment), "--docker-args", json.dumps(start)]


class Control:
    """The supervisor's API. Failed requests are retried by the callers that poll."""

    def __init__(self, url: str, key: str) -> None:
        self._url: Final = url
        self._key: Final = key

    def request(self, method: str, path: str, timeout: float = 90) -> str:
        request = urllib.request.Request(self._url + path, method=method, data=b"" if method == "POST" else None,
                                         headers={"Authorization": f"Bearer {self._key}", "User-Agent": "model-sweep"})
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return str(reply.read().decode())

    def status(self) -> dict[str, Any] | None:
        try:
            return dict(json.loads(self.request("GET", "/status", timeout=15)))
        except (OSError, ValueError):
            return None

    def post(self, path: str) -> None:
        try:
            self.request("POST", path)
        except urllib.error.HTTPError as exc:
            raise SweepError(f"{path} was refused: {exc.read().decode(errors='replace')[:300]}") from exc
        except OSError as exc:
            raise SweepError(f"{path} failed: {exc}") from exc


def wait_for(control: Control, name: str, ready: str, limit_s: float, poll_s: float = 10) -> None:
    """Wait until the model's weights are on the Pod ("weights") or the model answers ("server")."""
    assert ready in ("weights", "server"), ready
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        status = control.status()
        if status is not None:
            weights = status["weights"][name]
            if weights["state"] == "failed":
                raise SweepError(f"preparing {name} failed: {weights['error']}")
            if ready == "weights" and weights["state"] == "ready":
                return
            if ready == "server":
                if status["exit_code"] is not None:
                    raise SweepError(f"the server of {name} exited with code {status['exit_code']}")
                if status["serving"] == name and status["healthy"]:
                    return
        time.sleep(poll_s)
    raise SweepError(f"{name}: the {ready} was not ready within {limit_s / 60:.0f} minutes")


def run_round(model: Mapping[str, Any], url: str, key: str, control: Control, log: Path) -> str:
    """Run every set for the served model; returns "done" or "incomplete" (some sets had failed items)."""
    limit_s = 2 * 60 * model["bench_minutes"][1]
    command = [str(BENCH / "scripts" / "model_round_openai.sh"), model["series"], model["repo"].rsplit("/", 1)[1], f"{url}/v1"]
    with log.open("ab") as output:
        process = subprocess.Popen(command, env=round_environment(model, key), stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + limit_s
        try:
            while process.poll() is None:
                if time.monotonic() > deadline:
                    raise SweepError(f"the benchmark ran longer than {limit_s / 60:.0f} minutes and was stopped")
                control.status()  # contact with the Pod, which deletes itself when nobody asks
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGINT)
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
    if process.returncode == 0:
        return "done"
    if f"smoke ok: {model['series']}" not in log.read_text(encoding="utf-8", errors="replace"):
        raise SweepError(f"the smoke test failed; see {log}")
    return "incomplete"


FULL_SETS: Final = frozenset({"synthetic", "synthetic-long", "compile", "review-traps", "synthetic-hard",
                             "synthetic-long-hard", "compile-hard", "review-traps-hard", "summarize-suite", "ask-suite"})


def completed_round(output: Path, repetition: int, *, ask_only: bool = False) -> tuple[bool, int, str]:
    """Check full set coverage, retaining model errors as results of this repetition."""
    expected_sets = {"ask-suite"} if ask_only else FULL_SETS
    found: set[str] = set()
    failures = 0
    try:
        for metadata_path in output.glob("*/run.json"):
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if metadata.get("series", "").startswith(("smoke-", "acceptance-")):
                continue
            dataset = metadata.get("dataset")
            if dataset not in expected_sets or dataset in found or metadata.get("repetition") != repetition:
                return False, failures, f"unexpected or duplicate set, or wrong repetition in {metadata_path}"
            found.add(dataset)
            if dataset == "ask-suite":
                expected = {(case_id, "ask") for case_id in metadata["case_ids"]}
            else:
                expected = {(item_id, task) for item_id in metadata["item_ids"] for task in metadata["requested_tasks"]}
            if not expected:
                return False, failures, f"no requested items in {metadata_path}"
            seen: set[tuple[str, str]] = set()
            results_path = metadata_path.parent / "results.jsonl"
            for line in results_path.read_text(encoding="utf-8").splitlines():
                record = json.loads(line)
                pair = (record["case_id"], "ask") if dataset == "ask-suite" else (record["item_id"], record["task"])
                if pair not in expected or pair in seen or record.get("status") not in ("ok", "error"):
                    return False, failures, f"invalid or duplicate record in {results_path}"
                seen.add(pair)
                failures += record["status"] != "ok"
            if seen != expected:
                return False, failures, f"{results_path} is missing {len(expected - seen)} requested records"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return False, failures, f"cannot validate completed results under {output}: {exc}"
    if found != expected_sets:
        return False, failures, f"missing full sets: {', '.join(sorted(expected_sets - found))}"
    return True, failures, ""


def save(path: Path, state: Mapping[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def delete_pod(pod: str) -> bool:
    for _ in range(5):
        if subprocess.run(["runpodctl", "pod", "delete", pod], capture_output=True, check=False).returncode == 0:
            return True
        time.sleep(5)
    print(f"Error: could not delete Pod {pod}; it may still be billing. Run: runpodctl pod delete {pod}", file=sys.stderr)
    return False


def check_ask_ready() -> None:
    """A missing embedding model must not cost GPU time."""
    python = os.environ.get("MSJ_BENCH_PYTHON", "/workspace/build/my-smart-journal-phase0/.venv/bin/python")
    code = "from msj_bench.ask_embed import default_encoder; default_encoder()"
    result = subprocess.run([python, "-c", code], env={**os.environ, "PYTHONPATH": str(BENCH), "PYTHONDONTWRITEBYTECODE": "1"},
                            capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise SweepError(f"the Ask suite cannot run with {python}: {result.stderr.strip()[-400:]}")


def sweep(control: Control, url: str, key: str, models: Sequence[Mapping[str, Any]], directory: Path,
          state: dict[str, Any], repetitions: int = 5) -> None:
    for model in models:
        name = model["name"]
        started = time.monotonic()
        fingerprint = hashlib.sha256((json.dumps(model, sort_keys=True) + benchmark_fingerprint()).encode()).hexdigest()
        entry = state.setdefault(name, {"status": "pending", "repetitions": {}, "model_sha256": fingerprint})
        if entry.get("model_sha256") != fingerprint:
            raise SweepError(f"{name}: model configuration changed since the first repetition; use a new state directory")
        if "repetitions" not in entry:
            raise SweepError(f"{name}: legacy sweep state has no repetition records; use a new state directory")
        results = entry["repetitions"]
        try:
            wait_for(control, name, "weights", START_LIMIT_S)
            control.post(f"/serve/{name}")
            wait_for(control, name, "server", START_LIMIT_S)
            entry["swap_s"] = round(time.monotonic() - started)
            print(f"{name}: serving after {entry['swap_s']} s", flush=True)
            for repetition in range(1, repetitions + 1):
                index = str(repetition)
                previous = results.get(index, {})
                if previous.get("status") == "done":
                    continue
                attempt = previous.get("attempt", 0) + 1
                out = directory / name / f"repetition-{repetition}" / f"attempt-{attempt}"
                out.mkdir(parents=True, exist_ok=False)
                results[index] = {"status": "running", "attempt": attempt, "output": str(out)}
                save(directory / "state.json", state)
                try:
                    status = run_round({**model, "_repetition": repetition, "_out": out}, url, key, control, out / "round.log")
                    if status != "done":
                        complete, failures, detail = completed_round(out, repetition, ask_only=model.get("ask_only", False))
                        if complete:
                            status = "done"
                            results[index]["failed_items"] = failures
                            print(f"{name}, repetition {repetition}: complete with {failures} failed items; retained", flush=True)
                        else:
                            results[index]["error"] = detail
                    results[index]["status"] = status
                except SweepError as exc:
                    results[index].update(status="failed", error=str(exc))
                save(directory / "state.json", state)
                if results[index]["status"] != "done":
                    break
            entry["status"] = "done" if all(results.get(str(i), {}).get("status") == "done" for i in range(1, repetitions + 1)) else "incomplete"
            if model.get("ask_only", False):
                entry["sets"] = "ask"
        except SweepError as exc:
            entry.update(status="failed", error=str(exc))
        try:
            (directory / f"{name}.server.log").write_text(control.request("GET", "/log"), encoding="utf-8")
            control.post(f"/release/{name}")
        except (OSError, SweepError) as exc:
            print(f"{name}: could not collect the log and free the disk: {exc}", file=sys.stderr)
        entry["total_s"] = round(time.monotonic() - started)
        save(directory / "state.json", state)
        print(f"{name}: {entry}", flush=True)
        if control.status() is None and control.status() is None:
            raise SweepError("the Pod no longer answers; run the same command again to continue with the remaining models")


def run(arguments: argparse.Namespace) -> int:
    os.umask(0o077)
    manifest = load_manifest()
    directory: Path = arguments.state.expanduser().resolve()
    if directory.resolve().is_relative_to(BENCH.parent):
        raise SweepError("--state must be outside the source tree")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "state.json"
    state: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    selected = select(manifest["models"], arguments.models)
    if any("repetitions" not in state[model["name"]] for model in selected if model["name"] in state):
        raise SweepError("legacy sweep state has no repetition records; use a new state directory")
    models = [model for model in selected if not all(state.get(model["name"], {}).get("repetitions", {}).get(str(i), {}).get("status") == "done" for i in range(1, arguments.repetitions + 1))]
    ask_only = set(arguments.ask_only.split(",")) if arguments.ask_only else set()
    if not ask_only <= {model["name"] for model in selected}:
        raise SweepError("--ask-only names models that are not selected")
    ask_only.update(model["name"] for model in selected if state.get(model["name"], {}).get("sets") == "ask")
    models = [{**model, "ask_only": model["name"] in ask_only} for model in models]
    for model in [{**model, "ask_only": model["name"] in ask_only} for model in selected]:
        old = state.get(model["name"])
        fingerprint = hashlib.sha256((json.dumps(model, sort_keys=True) + benchmark_fingerprint()).encode()).hexdigest()
        if old is not None and old.get("model_sha256") != fingerprint:
            raise SweepError(f"{model['name']}: model configuration changed since the first repetition; use a new state directory")
    if not models:
        print("every selected model is done")
        return 0
    check_ask_ready()
    price = hourly_price(manifest["gpu"])
    max_minutes = arguments.max_minutes or estimate_minutes(models, arguments.repetitions)[1]
    key = secrets.token_hex(24)
    created = subprocess.run(pod_arguments(manifest, models, key, max_minutes), capture_output=True, text=True, check=False)
    if created.returncode != 0:
        raise SweepError(f"the Pod was not created: {created.stderr.replace(key, '<key>').strip()[-600:]}\nCheck 'runpodctl pod list' in case it exists.")
    pod = json.loads(created.stdout)["id"]
    print(f"Pod {pod} created; it deletes itself after {max_minutes} minutes (at most ${max_minutes / 60 * price:.0f})", flush=True)
    started = time.monotonic()
    try:
        control = Control(f"https://{pod}-8001.proxy.runpod.net", key)
        while control.status() is None:
            if time.monotonic() - started > 2 * 60 * BOOT_MINUTES[1]:
                raise SweepError("the Pod did not start in time")
            time.sleep(10)
        print(f"Pod up after {(time.monotonic() - started) / 60:.0f} minutes", flush=True)
        sweep(control, f"https://{pod}-8000.proxy.runpod.net", key, models, directory, state, arguments.repetitions)
    finally:
        deleted = delete_pod(pod)
        minutes = (time.monotonic() - started) / 60
        print(f"{'Pod deleted' if deleted else 'Pod NOT deleted'} after {minutes:.0f} minutes, about ${minutes / 60 * price:.2f}", flush=True)
    unfinished = {model["name"]: state[model["name"]]["status"] for model in models if state[model["name"]]["status"] != "done"}
    if unfinished:
        print(f"Error: not complete: {unfinished}; see {directory}", file=sys.stderr)
    return 1 if unfinished else 0


def plan(arguments: argparse.Namespace) -> int:
    manifest = load_manifest()
    models = select(manifest["models"], arguments.models)
    price = hourly_price(manifest["gpu"])
    for model in models:
        low, high = model["bench_minutes"]
        print(f"{model['name']:32} {model['repo']:55} {model['weights_gb']:4} GB  {low:3}-{high} min")
    low, high = estimate_minutes(models, arguments.repetitions)
    print(f"{len(models)} models on one {manifest['gpu']} at ${price:.2f}/h, with startup and swaps: "
          f"{low / 60:.1f} to {high / 60:.1f} hours, ${low / 60 * price:.0f} to ${high / 60 * price:.0f}")
    return 0


def positive_int(value: str) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if result < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, action in (("plan", plan), ("run", run)):
        command = commands.add_parser(name)
        command.add_argument("--repetitions", type=positive_int, default=5, help="Independent repetitions per model (default 5)")
        command.add_argument("--models", help="Comma-separated names from sweep.toml (default: all)")
        command.set_defaults(action=action)
        if name == "run":
            command.add_argument("--state", type=Path, required=True, help="Directory for progress and logs, outside the source tree")
            command.add_argument("--ask-only", help="Comma-separated selected models that run only the Ask suite")
            command.add_argument("--max-minutes", type=int, help="When the Pod deletes itself (default: the high estimate)")
    arguments = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))
    try:
        return int(arguments.action(arguments))
    except SweepError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

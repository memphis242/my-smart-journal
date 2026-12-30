"""The sweep driver against the real supervisor process, with stand-ins for `hf` and `vllm`. No network, no Pod."""

import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
KEY = "offline-fake"
CONNECT = socket.socket.connect  # before conftest.py forbids connections

FAKE_HF = """#!{python}
import pathlib, sys
repo, target = sys.argv[2], pathlib.Path(sys.argv[4])
if "missing" in repo: sys.exit("no such repository")
target.mkdir(parents=True, exist_ok=True); (target / "weights").write_text(repo)
"""
FAKE_VLLM = """#!{python}
import http.server, os, pathlib, sys
assert "RUNPOD_API_KEY" not in os.environ and "SWEEP_KEY" not in os.environ
print("key is", os.environ["VLLM_API_KEY"], "arguments", sys.argv[1:], flush=True)
assert (pathlib.Path(sys.argv[2]) / "weights").exists()
if "--broken" in sys.argv: sys.exit("unrecognized arguments")
class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self): self.send_response(200); self.end_headers()
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("127.0.0.1", 8000), Health).serve_forever()
"""


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    """These tests talk to a local process; every other address stays forbidden."""
    def connect(sock, address):
        assert address[0] == "127.0.0.1", "Tests must not make live network connections"
        return CONNECT(sock, address)
    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture(scope="module")
def driver():
    spec = importlib.util.spec_from_file_location("model_sweep", SCRIPTS / "model_sweep.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def model(name, **extra):
    return {"name": name, "repo": f"org/{name}", "series": name, "weights_gb": 0, "context": 4096, "args": [], "sampling": [],
            "max_tokens": 1, "ask_max_tokens": 1, "bench_minutes": [1, 1], **extra}


@pytest.fixture
def pod(tmp_path, driver, monkeypatch):
    """Starts a supervisor for a list of models; returns its control client."""
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", 8000)) == 0:
            pytest.skip("port 8000 is in use; the supervisor serves models there")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name, text in (("hf", FAKE_HF), ("vllm", FAKE_VLLM)):
        (binaries / name).write_text(text.replace("{python}", sys.executable))
        (binaries / name).chmod(0o755)
    monkeypatch.setattr(driver.wait_for, "__defaults__", (0.1,))
    processes = []

    def start(models):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        supplied = [{key: item[key] for key in driver.SUPPLIED_TO_POD if key in item} for item in models]
        environment = {**os.environ, "PATH": f"{binaries}:{os.environ['PATH']}", "SWEEP_ROOT": str(tmp_path / "root"), "SWEEP_PORT": str(port),
                       "SWEEP_HOST": "127.0.0.1", "SWEEP_KEY": KEY, "SWEEP_MODELS": json.dumps(supplied), "SWEEP_MAX_MINUTES": "5",
                       "SWEEP_IDLE_MINUTES": "5", "RUNPOD_API_KEY": "pod-key"}
        processes.append(subprocess.Popen([sys.executable, SCRIPTS / "pod_supervisor.py"], env=environment))
        control = driver.Control(f"http://127.0.0.1:{port}", KEY)
        deadline = time.monotonic() + 10
        while control.status() is None:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        return control

    yield start
    for process in processes:
        process.terminate()
        process.wait()


def test_sweep_swaps_models_and_survives_failures(pod, driver, tmp_path, monkeypatch):
    models = [model("first", drafter="org/draft", args=["--draft", "org/draft"]), model("missing"), model("broken", args=["--broken"]),
              model("setup-fails", setup="echo why; exit 3"), model("last", setup="true")]
    control = pod(models)
    served = []

    def benchmark(item, url, key, active, log):
        status = active.status()
        assert status["healthy"] and status["serving"] == item["name"]
        served.append((item["name"], active.request("GET", "/log")))
        return "done"

    monkeypatch.setattr(driver, "run_round", benchmark)
    state = {}
    driver.sweep(control, "http://127.0.0.1:8000", KEY, models, tmp_path, state, repetitions=1)
    assert {name: entry["status"] for name, entry in state.items()} == {
        "first": "done", "missing": "failed", "broken": "failed", "setup-fails": "failed", "last": "done"}
    assert [name for name, _ in served] == ["first", "last"]
    assert "no such repository" in state["missing"]["error"] and "why" in state["setup-fails"]["error"]
    log = served[0][1]
    assert KEY not in log and "org--draft" in log and "'org/first'" in log
    assert json.loads((tmp_path / "state.json").read_text()) == state
    assert control.status()["serving"] is None
    assert not list((tmp_path / "root" / "weights").glob("*first")) and not list((tmp_path / "root" / "weights").glob("*draft"))


def test_control_api_needs_the_key_and_a_listed_model(pod, driver):
    control = pod([model("only")])
    stranger = driver.Control(control._url, "wrong")
    for method, path in (("GET", "/status"), ("GET", "/log"), ("POST", "/serve/only")):
        with pytest.raises(urllib.error.HTTPError) as refused:
            stranger.request(method, path)
        assert refused.value.code == 401
    for path in ("/serve/other", "/run/only", "/serve/../only"):
        with pytest.raises(driver.SweepError):
            control.post(path)


@pytest.mark.parametrize(("smoke", "code", "expected"), [(True, 0, "done"), (True, 1, "incomplete"), (False, 1, None)])
def test_round_result(driver, tmp_path, monkeypatch, smoke, code, expected):
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / "model_round_openai.sh"
    script.write_text(f"#!/bin/sh\n[ {int(smoke)} = 1 ] && echo \"smoke ok: $1\"\nexit {code}\n")
    script.chmod(0o755)
    monkeypatch.setattr(driver, "BENCH", tmp_path)
    arguments = (model("m"), "http://unused", KEY, driver.Control("http://127.0.0.1:1", KEY), tmp_path / "m.log")
    if expected is None:
        with pytest.raises(driver.SweepError):
            driver.run_round(*arguments)
    else:
        assert driver.run_round(*arguments) == expected


def test_manifest_and_environment(driver, monkeypatch):
    manifest = driver.load_manifest()
    monkeypatch.setenv("MSJ_BENCH_SUITE_RESUME", "/stale")
    monkeypatch.setenv("REASONING_EFFORT", "xhigh")
    from msj_bench.run import parser, validated_sampling
    for item in manifest["models"]:
        environment = driver.round_environment(item, KEY)
        assert "MSJ_BENCH_SUITE_RESUME" not in environment and environment.get("REASONING_EFFORT") == item.get("reasoning")
        effort = ["--reasoning-effort", item["reasoning"]] if "reasoning" in item else []
        parsed = parser().parse_args(["llm", "--set", "synthetic", "--label", "x", *effort, *item["sampling"]])
        assert validated_sampling(parsed)["temperature"] > 0
    command = driver.pod_arguments(manifest, manifest["models"], KEY, 60)
    assert max(len(part) for part in command) < 128 * 1024  # Linux's limit for one argument or environment string


def test_ask_only_runs_nothing_but_the_ask_suite(driver):
    model = driver.load_manifest()["models"][0]
    assert driver.round_environment(model, KEY)["MSJ_BENCH_ASK"] == "1"
    assert driver.round_environment({**model, "ask_only": True}, KEY)["MSJ_BENCH_ASK"] == "only"


def test_repetitions_resume_without_repeating_completed_rounds(driver, tmp_path, monkeypatch):
    class OfflineControl:
        def status(self):
            return {"available": True}

        def post(self, path):
            return None

        def request(self, method, path):
            return "server log"

    seen = []
    fail_once = True

    def run_round(item, url, key, control, log):
        nonlocal fail_once
        seen.append((item["_repetition"], item["_out"]))
        if item["_repetition"] == 2 and fail_once:
            fail_once = False
            return "incomplete"
        return "done"

    monkeypatch.setattr(driver, "wait_for", lambda *args: None)
    monkeypatch.setattr(driver, "run_round", run_round)
    state = {}
    models = [model("test")]
    driver.sweep(OfflineControl(), "http://unused", KEY, models, tmp_path, state)
    assert state["test"]["status"] == "incomplete"
    driver.sweep(OfflineControl(), "http://unused", KEY, models, tmp_path, state)
    assert state["test"]["status"] == "done"
    assert [repetition for repetition, _ in seen] == [1, 2, 2, 3, 4, 5]
    assert len({path for _, path in seen}) == 6
    assert state["test"]["repetitions"]["2"]["attempt"] == 2


def test_sweep_retains_complete_rounds_with_errors(driver, tmp_path, monkeypatch):
    class OfflineControl:
        def status(self):
            return {"available": True}
        def post(self, path):
            return None
        def request(self, method, path):
            return "server log"

    calls = []
    monkeypatch.setattr(driver, "wait_for", lambda *args: None)
    monkeypatch.setattr(driver, "run_round", lambda item, *args: calls.append(item["_repetition"]) or "incomplete")
    monkeypatch.setattr(driver, "completed_round", lambda *args, **kwargs: (True, 2, ""))
    state = {}
    driver.sweep(OfflineControl(), "http://unused", KEY, [model("test")], tmp_path, state)
    assert state["test"]["status"] == "done"
    assert calls == [1, 2, 3, 4, 5]
    assert all(entry["failed_items"] == 2 for entry in state["test"]["repetitions"].values())

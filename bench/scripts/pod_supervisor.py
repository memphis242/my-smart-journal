"""Runs on the Pod in place of `vllm serve`: serves one model of a fixed list at a time and downloads the next ones meanwhile.

Standard library only; model_sweep.py passes this file and the model list through the environment. The control API (port 8001,
bearer key) accepts only names from that list, never commands or arguments:
  GET /status, GET /log, POST /serve/<name>, POST /release/<name> (stops the model and deletes its weights)
The Pod deletes itself after SWEEP_MAX_MINUTES, or after SWEEP_IDLE_MINUTES without a request to this API, so it stops billing
when the machine that drives the sweep goes away.
"""
import hmac
import json
import os
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final

ROOT: Final = Path(os.environ.get("SWEEP_ROOT", "/opt/sweep"))
DISK_MARGIN_GB: Final = 15
STOP_SECONDS: Final = 60


class Supervisor:
    def __init__(self, models: list[dict[str, Any]], key: str) -> None:
        self._models: Final = {model["name"]: model for model in models}
        assert len(self._models) == len(models), "model names are unique"
        self._key: Final = key
        self._lock: Final = threading.RLock()
        self._space: Final = threading.Condition(self._lock)
        self._weights: Final = {name: {"state": "queued", "error": ""} for name in self._models}
        self._process: subprocess.Popen[bytes] | None = None
        self._serving: str | None = None
        self.last_contact = time.monotonic()
        self.started: Final = time.monotonic()

    def _directory(self, repo: str) -> Path:
        return ROOT / "weights" / repo.replace("/", "--")

    def _repos(self, model: dict[str, Any]) -> list[str]:
        return [model["repo"], *([model["drafter"]] if model.get("drafter") else [])]

    def _mark(self, name: str, state: str, error: str = "") -> None:
        with self._space:
            self._weights[name] = {"state": state, "error": error[-1500:]}
            self._space.notify_all()

    def prepare_all(self) -> None:
        """Download the weights in list order, waiting for released space when the disk is full."""
        for name, model in self._models.items():
            with self._space:
                while shutil.disk_usage(ROOT).free / 1e9 < model["weights_gb"] + DISK_MARGIN_GB:
                    if not any(weights["state"] == "ready" for weights in self._weights.values()):
                        break
                    self._space.wait(timeout=30)
            if shutil.disk_usage(ROOT).free / 1e9 < model["weights_gb"]:
                self._mark(name, "failed", "not enough disk space on the Pod")
                continue
            self._mark(name, "downloading")
            error = self._prepare(model)
            self._mark(name, "failed" if error else "ready", error)

    def _prepare(self, model: dict[str, Any]) -> str:
        """Fetch one model's weights and run its setup; returns the error, empty on success."""
        commands = [["hf", "download", repo, "--local-dir", str(self._directory(repo)),
                     *(part for pattern in model.get("exclude", []) for part in ("--exclude", pattern))] for repo in self._repos(model)]
        for command in commands:
            for attempt in range(3):
                result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
                if result.returncode == 0:
                    break
                time.sleep(5 * attempt)
            else:
                return f"download failed: {result.stderr.decode(errors='replace')}"
        if model.get("setup"):
            result = subprocess.run(["bash", "-c", model["setup"]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
            (ROOT / "setup.log").write_bytes(result.stdout)
            if result.returncode != 0:
                return f"setup failed: {result.stdout.decode(errors='replace')}"
        return ""

    def _stop(self) -> None:
        process, self._process, self._serving = self._process, None, None
        if process is None:
            return
        for sig, seconds in ((signal.SIGTERM, STOP_SECONDS), (signal.SIGKILL, 15)):
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                break
            try:
                process.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                continue
        process.wait()
        # Worker processes of the group can outlive the server and hold GPU memory.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def serve(self, name: str) -> str:
        """Replace the running model; returns the error, empty on success."""
        with self._lock:
            if self._weights[name]["state"] != "ready":
                return f"weights are {self._weights[name]['state']}"
            self._stop()
            model = self._models[name]
            # Local directories replace repository names, so nothing is downloaded at start; clients still see the repository name.
            paths = {repo: str(self._directory(repo)) for repo in self._repos(model)}
            arguments = [paths.get(argument, argument) for argument in model["args"]]
            command = [model.get("vllm", "vllm"), "serve", paths[model["repo"]], "--served-model-name", model["repo"], "--port", "8000",
                       "--max-model-len", str(model["context"]), *arguments]
            with (ROOT / "server.log").open("wb") as log:
                self._process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                                 env={**os.environ, "VLLM_API_KEY": self._key, "VLLM_ENGINE_READY_TIMEOUT_S": "3600"})
            self._serving = name
            return ""

    def release(self, name: str) -> str:
        with self._space:
            if self._weights[name]["state"] == "downloading":
                return "weights are downloading"
            if self._serving == name:
                self._stop()
            for repo in self._repos(self._models[name]):
                shutil.rmtree(self._directory(repo), ignore_errors=True)
            self._mark(name, "released")
            return ""

    def status(self) -> dict[str, Any]:
        with self._lock:
            process, serving = self._process, self._serving
            weights = {name: dict(value) for name, value in self._weights.items()}
        exit_code = process.poll() if process else None
        return {"weights": weights, "serving": serving, "exit_code": exit_code,
                "healthy": process is not None and exit_code is None and healthy(),
                "disk_free_gb": round(shutil.disk_usage(ROOT).free / 1e9), "minutes": round((time.monotonic() - self.started) / 60, 1)}

    def knows(self, name: str) -> bool:
        return name in self._models


def healthy() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=3) as reply:
            return reply.status == 200
    except OSError:
        return False


def log_tail(key: str) -> str:
    path = ROOT / "server.log"
    text = path.read_bytes()[-200_000:].decode(errors="replace") if path.exists() else ""
    return text.replace(key, "<key>")


def handler_for(supervisor: Supervisor, key: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, body: str, kind: str = "application/json") -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _allowed(self) -> bool:
            if hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {key}".encode()):
                supervisor.last_contact = time.monotonic()
                return True
            self._reply(401, '{"error": "unauthorized"}')
            return False

        def do_GET(self) -> None:
            if not self._allowed():
                return
            if self.path == "/status":
                self._reply(200, json.dumps(supervisor.status()))
            elif self.path == "/log":
                self._reply(200, log_tail(key), "text/plain; charset=utf-8")
            else:
                self._reply(404, '{"error": "not found"}')

        def do_POST(self) -> None:
            if not self._allowed():
                return
            action, _, name = self.path.strip("/").partition("/")
            actions = {"serve": supervisor.serve, "release": supervisor.release}
            if action not in actions or not supervisor.knows(name):
                self._reply(404, '{"error": "unknown action or model"}')
                return
            error = actions[action](name)
            self._reply(409 if error else 200, json.dumps({"error": error}))

        def log_message(self, format: str, *args: object) -> None:
            print(f"control: {format % args}", flush=True)

    return Handler


def delete_this_pod(reason: str, pod_key: str) -> None:
    print(f"deleting this Pod: {reason}", flush=True)
    body = json.dumps({"query": "mutation($id: String!) { podTerminate(input: {podId: $id}) }",
                       "variables": {"id": os.environ["RUNPOD_POD_ID"]}}).encode()
    request = urllib.request.Request("https://api.runpod.io/graphql", data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": "pod-supervisor", "Authorization": f"Bearer {pod_key}"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        print(f"delete request answered {reply.status}: {reply.read(500).decode(errors='replace')}", flush=True)


def watch(supervisor: Supervisor, pod_key: str, max_minutes: float, idle_minutes: float) -> None:
    while True:
        time.sleep(5)
        now = time.monotonic()
        reason = ("time limit reached" if now - supervisor.started > max_minutes * 60
                  else "no contact from the driver" if now - supervisor.last_contact > idle_minutes * 60 else "")
        if reason:
            try:
                delete_this_pod(reason, pod_key)
            except (OSError, KeyError) as exc:
                print(f"could not delete the Pod: {exc!r}", flush=True)
            time.sleep(30)


def main() -> None:
    os.umask(0o077)
    ROOT.mkdir(parents=True, exist_ok=True)
    key = os.environ.pop("SWEEP_KEY")
    # Taken out of the environment before any other program starts: some models run code from their repository.
    pod_key = os.environ.pop("RUNPOD_API_KEY", "")
    supervisor = Supervisor(json.loads(os.environ.pop("SWEEP_MODELS")), key)
    limits = float(os.environ["SWEEP_MAX_MINUTES"]), float(os.environ["SWEEP_IDLE_MINUTES"])
    threading.Thread(target=watch, args=(supervisor, pod_key, *limits), daemon=True).start()
    threading.Thread(target=supervisor.prepare_all, daemon=True).start()
    server = ThreadingHTTPServer((os.environ.get("SWEEP_HOST", "0.0.0.0"), int(os.environ.get("SWEEP_PORT", "8001"))), handler_for(supervisor, key))
    server.serve_forever()


if __name__ == "__main__":
    main()

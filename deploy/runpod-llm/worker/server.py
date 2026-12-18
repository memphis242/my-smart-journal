"""Build and supervise the llama-server child process of the RunPod worker."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request

LLAMA_SERVER_BINARY = "/app/llama-server"
SERVER_HOST = "127.0.0.1"
SERVER_PORT = 3098
DEFAULT_STARTUP_TIMEOUT_S = 1800.0
HEALTH_POLL_INTERVAL_S = 1.0
HEALTH_REQUEST_TIMEOUT_S = 5.0
MODEL_ENV_VARS = ("LLAMA_ARG_HF_REPO", "LLAMA_ARG_MODEL", "LLAMA_ARG_MODEL_URL")
# Credential-carrying flags are refused: secrets would show in the process list and in the config.
FORBIDDEN_FLAGS = frozenset({"-hft", "--hf-token", "--api-key", "--api-key-file"})
MODEL_FLAGS = frozenset({"-hf", "--hf-repo", "-m", "--model", "-mu", "--model-url"})


class ConfigError(Exception):
    """The worker environment cannot produce a valid llama-server invocation."""


class StartupError(Exception):
    """llama-server exited or never became healthy."""


def base_url() -> str:
    return f"http://{SERVER_HOST}:{SERVER_PORT}"


def resolve_environment(env: Mapping[str, str]) -> dict[str, str]:
    """Return the environment for llama-server.

    llama-server reads its own LLAMA_ARG_* variables. LLAMA_HF_QUANT is joined to
    LLAMA_ARG_HF_REPO as ``repo:quant`` unless the repository already carries a quant
    tag or an explicit GGUF file (LLAMA_ARG_HF_FILE) is configured. A LLAMA_HF_QUANT
    that names a .gguf file is used as LLAMA_ARG_HF_FILE.
    """
    resolved = dict(env)
    quant = resolved.pop("LLAMA_HF_QUANT", "")
    if quant.endswith(".gguf"):
        resolved.setdefault("LLAMA_ARG_HF_FILE", quant)
        quant = ""
    repo = resolved.get("LLAMA_ARG_HF_REPO", "")
    if quant and repo and ":" not in repo and not resolved.get("LLAMA_ARG_HF_FILE"):
        resolved["LLAMA_ARG_HF_REPO"] = f"{repo}:{quant}"
    return resolved


def build_command(env: Mapping[str, str]) -> list[str]:
    """Return the llama-server argv for a resolved environment.

    The host and port are fixed because the handler proxies to them; LLAMA_SERVER_CMD_ARGS
    carries any further flags, split with shell quoting rules.
    """
    try:
        extra = shlex.split(env.get("LLAMA_SERVER_CMD_ARGS", ""))
    except ValueError as exc:
        raise ConfigError(f"LLAMA_SERVER_CMD_ARGS is not valid shell quoting: {exc}") from None
    model_in_env = any(env.get(name) for name in MODEL_ENV_VARS)
    model_in_args = any(arg.split("=", 1)[0] in MODEL_FLAGS for arg in extra)
    if not (model_in_env or model_in_args):
        raise ConfigError(
            "No model configured: set LLAMA_ARG_HF_REPO (optionally with LLAMA_HF_QUANT), "
            "LLAMA_ARG_MODEL, or pass -hf/-m in LLAMA_SERVER_CMD_ARGS."
        )
    used = sorted({arg.split("=", 1)[0] for arg in extra} & FORBIDDEN_FLAGS)
    if used:
        raise ConfigError(
            f"LLAMA_SERVER_CMD_ARGS must not contain {', '.join(used)}: credentials do not belong in "
            "command-line flags; pass them through a RunPod secret in an environment variable "
            "(for example HF_TOKEN)."
        )
    for flag in ("--port", "--host"):
        if any(arg.split("=", 1)[0] == flag for arg in extra):
            raise ConfigError(
                f"LLAMA_SERVER_CMD_ARGS must not contain {flag}: the worker fixes the server "
                f"address at {SERVER_HOST}:{SERVER_PORT}."
            )
    return [LLAMA_SERVER_BINARY, *extra, "--host", SERVER_HOST, "--port", str(SERVER_PORT)]


def startup_timeout_s(env: Mapping[str, str]) -> float:
    raw = env.get("LLAMA_STARTUP_TIMEOUT_S", "")
    if not raw:
        return DEFAULT_STARTUP_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"LLAMA_STARTUP_TIMEOUT_S={raw!r} is not a number of seconds.") from None
    if not 0 < value < float("inf"):
        raise ConfigError(f"LLAMA_STARTUP_TIMEOUT_S={raw!r} must be a positive, finite number.")
    return value


def probe_health(url: str) -> bool:
    """True when llama-server answers /health with HTTP 200 (model loaded)."""
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=HEALTH_REQUEST_TIMEOUT_S) as response:
            return bool(response.status == 200)
    except (urllib.error.URLError, OSError):
        return False


def wait_until_healthy(
    process: subprocess.Popen[bytes],
    url: str,
    timeout_s: float,
    *,
    probe: Callable[[str], bool] = probe_health,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Block until llama-server is healthy; raise StartupError if it exits or times out."""
    deadline = clock() + timeout_s
    while True:
        code = process.poll()
        if code is not None:
            raise StartupError(
                f"llama-server exited with status {code} before becoming healthy; "
                "see the llama-server log lines above for the reason."
            )
        if probe(url):
            return
        if clock() >= deadline:
            raise StartupError(
                f"llama-server was not healthy after {timeout_s:.0f} s (model download or load "
                "too slow?); raise LLAMA_STARTUP_TIMEOUT_S or the endpoint's initTimeout."
            )
        sleep(HEALTH_POLL_INTERVAL_S)


def start(env: Mapping[str, str]) -> subprocess.Popen[bytes]:
    """Launch llama-server with inherited stdout/stderr so its log reaches the worker log."""
    resolved = resolve_environment(env)
    command = build_command(resolved)
    print(f"worker: starting {' '.join(command)}", file=sys.stderr, flush=True)
    child_env = {**resolved, "LD_LIBRARY_PATH": f"/app:{resolved.get('LD_LIBRARY_PATH', '')}".rstrip(":")}
    return subprocess.Popen(command, env=child_env)


def current_environment() -> dict[str, str]:
    return dict(os.environ)

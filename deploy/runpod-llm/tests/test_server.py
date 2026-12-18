"""worker/server.py: environment resolution, command construction, readiness wait."""

from typing import Any

import pytest

import server


def test_quant_is_joined_to_the_repository() -> None:
    env = server.resolve_environment({"LLAMA_ARG_HF_REPO": "org/model-GGUF", "LLAMA_HF_QUANT": "UD-Q4_K_XL"})
    assert env["LLAMA_ARG_HF_REPO"] == "org/model-GGUF:UD-Q4_K_XL"
    assert "LLAMA_HF_QUANT" not in env


def test_quant_does_not_override_an_existing_tag_or_file() -> None:
    tagged = server.resolve_environment({"LLAMA_ARG_HF_REPO": "org/m:Q8_0", "LLAMA_HF_QUANT": "Q4_K_M"})
    assert tagged["LLAMA_ARG_HF_REPO"] == "org/m:Q8_0"
    with_file = server.resolve_environment(
        {"LLAMA_ARG_HF_REPO": "org/m", "LLAMA_ARG_HF_FILE": "x.gguf", "LLAMA_HF_QUANT": "Q4_K_M"}
    )
    assert with_file["LLAMA_ARG_HF_REPO"] == "org/m"


def test_gguf_file_name_in_quant_becomes_the_file_selector() -> None:
    env = server.resolve_environment({"LLAMA_ARG_HF_REPO": "org/m", "LLAMA_HF_QUANT": "m-Q4.gguf"})
    assert env["LLAMA_ARG_HF_FILE"] == "m-Q4.gguf" and env["LLAMA_ARG_HF_REPO"] == "org/m"


def test_command_fixes_host_and_port_and_keeps_extra_args() -> None:
    command = server.build_command(
        {"LLAMA_ARG_HF_REPO": "org/m", "LLAMA_SERVER_CMD_ARGS": "--override-tensor 'a=CPU' --no-warmup"}
    )
    assert command[0] == server.LLAMA_SERVER_BINARY
    assert command[1:4] == ["--override-tensor", "a=CPU", "--no-warmup"]
    assert command[-4:] == ["--host", "127.0.0.1", "--port", "3098"]


@pytest.mark.parametrize("args", ["--port 1", "--host=0.0.0.0"])
def test_command_rejects_address_flags(args: str) -> None:
    with pytest.raises(server.ConfigError, match="must not contain"):
        server.build_command({"LLAMA_ARG_HF_REPO": "org/m", "LLAMA_SERVER_CMD_ARGS": args})


@pytest.mark.parametrize("args", ["-hft abc", "--hf-token=abc", "--api-key abc", "--api-key-file /x"])
def test_command_rejects_credential_flags(args: str) -> None:
    with pytest.raises(server.ConfigError, match="credentials do not belong"):
        server.build_command({"LLAMA_ARG_HF_REPO": "org/m", "LLAMA_SERVER_CMD_ARGS": args})


def test_command_requires_a_model_and_valid_quoting() -> None:
    with pytest.raises(server.ConfigError, match="No model configured"):
        server.build_command({})
    with pytest.raises(server.ConfigError, match="shell quoting"):
        server.build_command({"LLAMA_ARG_HF_REPO": "org/m", "LLAMA_SERVER_CMD_ARGS": "'unterminated"})
    assert server.build_command({"LLAMA_SERVER_CMD_ARGS": "-hf org/m"})


def test_startup_timeout_parsing() -> None:
    assert server.startup_timeout_s({}) == server.DEFAULT_STARTUP_TIMEOUT_S
    assert server.startup_timeout_s({"LLAMA_STARTUP_TIMEOUT_S": "90"}) == 90.0
    for bad in ("abc", "0", "-5", "inf"):
        with pytest.raises(server.ConfigError, match="LLAMA_STARTUP_TIMEOUT_S"):
            server.startup_timeout_s({"LLAMA_STARTUP_TIMEOUT_S": bad})


class FakeProcess:
    def __init__(self, exit_after_polls: int | None = None) -> None:
        self._polls = 0
        self._exit_after = exit_after_polls

    def poll(self) -> int | None:
        self._polls += 1
        return 3 if self._exit_after is not None and self._polls > self._exit_after else None


def _wait(process: FakeProcess, probe: Any, timeout_s: float = 10.0) -> None:
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    server.wait_until_healthy(
        process,  # type: ignore[arg-type]
        "http://x", timeout_s, probe=probe, clock=lambda: now[0], sleep=sleep,
    )


def test_wait_returns_once_healthy() -> None:
    answers = iter([False, False, True])
    _wait(FakeProcess(), lambda _url: next(answers))


def test_wait_reports_early_exit_with_status() -> None:
    with pytest.raises(server.StartupError, match="exited with status 3"):
        _wait(FakeProcess(exit_after_polls=2), lambda _url: False)


def test_wait_reports_timeout_with_remedy() -> None:
    with pytest.raises(server.StartupError, match="LLAMA_STARTUP_TIMEOUT_S"):
        _wait(FakeProcess(), lambda _url: False, timeout_s=3.0)


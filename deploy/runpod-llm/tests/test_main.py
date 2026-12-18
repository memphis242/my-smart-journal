"""worker/main.py: settings parsing, fatal-error delay, and the llama-server watcher."""

import subprocess
import threading
from typing import Any

import pytest

import main
import server


def test_fail_waits_then_exits_with_status_1(capsys: pytest.CaptureFixture[str]) -> None:
    slept: list[float] = []
    with pytest.raises(SystemExit) as excinfo:
        main.fail("boom", 7.0, sleep=slept.append)
    assert excinfo.value.code == 1 and slept == [7.0]
    assert "ERROR: boom" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["abc", "1.5", "0", "-2"])
def test_max_concurrency_must_be_an_integer_of_at_least_one(raw: str) -> None:
    with pytest.raises(server.ConfigError, match="MAX_CONCURRENCY"):
        main.positive_int({"MAX_CONCURRENCY": raw}, "MAX_CONCURRENCY", 8)


def test_max_concurrency_default_and_value() -> None:
    assert main.positive_int({}, "MAX_CONCURRENCY", 8) == 8
    assert main.positive_int({"MAX_CONCURRENCY": "3"}, "MAX_CONCURRENCY", 8) == 3


@pytest.mark.parametrize("raw", ["abc", "0", "-1", "inf", "nan"])
def test_float_settings_reject_bad_values(raw: str) -> None:
    with pytest.raises(server.ConfigError, match="LLAMA_FAIL_DELAY_S"):
        main.positive_float({"LLAMA_FAIL_DELAY_S": raw}, "LLAMA_FAIL_DELAY_S", 20.0)


class FakeProcess:
    def __init__(self, status: int | None = 3) -> None:
        self.status = status
        self.terminated = False

    def wait(self, timeout: float | None = None) -> int:
        return self.status if self.status is not None else 0

    def poll(self) -> int | None:
        return self.status

    def terminate(self) -> None:
        self.terminated = True


def test_watcher_exits_the_worker_when_llama_server_dies(capsys: pytest.CaptureFixture[str]) -> None:
    codes: list[int] = []
    main.watch(FakeProcess(3), threading.Event(), codes.append)  # type: ignore[arg-type]
    assert codes == [1] and "status 3" in capsys.readouterr().err


def test_watcher_is_silent_on_requested_shutdown(capsys: pytest.CaptureFixture[str]) -> None:
    codes: list[int] = []
    stopping = threading.Event()
    stopping.set()
    main.watch(FakeProcess(0), stopping, codes.append)  # type: ignore[arg-type]
    assert codes == [] and capsys.readouterr().err == ""


def test_stop_server_sets_the_flag_before_terminating() -> None:
    stopping = threading.Event()
    process: Any = FakeProcess(None)
    main.stop_server(process, stopping)
    assert stopping.is_set() and process.terminated


def test_stop_server_kills_after_the_grace_period() -> None:
    class Stubborn(FakeProcess):
        killed = False

        def wait(self, timeout: float | None = None) -> int:
            if timeout is not None:
                raise subprocess.TimeoutExpired("llama-server", timeout)
            return 0

        def kill(self) -> None:
            self.killed = True

    process = Stubborn(None)
    main.stop_server(process, threading.Event(), grace_s=0.01)  # type: ignore[arg-type]
    assert process.terminated and process.killed

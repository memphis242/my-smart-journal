"""Behavioural tests for the failure paths of the box scripts msj-release and msj-backup-verify.

Each script runs from a copy whose paths point into a per-test directory. common.sh is the
real one with the root, volume and service-account helpers replaced, and the host tools are
fakes on PATH that log their calls. No test needs root or reaches the network.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
START_AGAIN = "systemctl start msj-serve.service msj-worker.service"
STOP = "systemctl stop msj-worker.service msj-serve.service"

FAKE_TOOL = """#!/usr/bin/env bash
name=$(basename "$0")
printf '%s %s\\n' "$name" "$*" >>"$FAKE_LOG"
case $name in
  systemctl)
    [[ $1 == stop && -n ${FAKE_HANGUP:-} ]] && kill -HUP "$PPID"
    [[ -n ${FAKE_FAIL_UNIT:-} && $* == "start $FAKE_FAIL_UNIT" ]] && exit 1
    ;;
  sqlite3) date -u +%Y-%m-%dT%H:%M:%SZ ;;
esac
exit 0
"""

# Stands in for the system interpreter and for every release's venv/bin/python.
FAKE_PYTHON = """#!/usr/bin/env bash
if [[ "$1 $2" == "-m venv" ]]; then
  mkdir -p "$3/bin" && ln -s "$(realpath "$0")" "$3/bin/python"
elif [[ $1 == -c ]]; then
  [[ ! -e ${0%/venv/bin/python}/BROKEN ]] || { echo 'ImportError: broken release' >&2; exit 1; }
elif [[ " $* " == *" freeze "* ]]; then
  echo 'torch==2.0+cpu'
elif [[ -n ${FAKE_PIP_FAILS:-} && " $* " == *" --require-hashes "* ]]; then
  echo 'pip: hash mismatch' >&2
  exit 1
fi
"""


class Box:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.releases = root / "opt" / "releases"
        self.current = root / "opt" / "current"
        self.secrets = root / "srv" / "secrets"
        self.log = root / "calls.log"
        self.bin = root / "bin"
        for directory in (self.releases, self.secrets, root / "etc", self.bin):
            directory.mkdir(parents=True)
        for tool in ("systemctl", "restic", "restorecon", "curl", "sqlite3", "journalctl"):
            self._executable(self.bin / tool, FAKE_TOOL)
        self.python = self._executable(self.bin / "fake-python", FAKE_PYTHON)

    @staticmethod
    def _executable(path: Path, text: str) -> Path:
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
        return path

    def script(self, name: str, python: str, replace: tuple[str, str] | None = None) -> Path:
        common = (SCRIPTS / "lib" / "common.sh").read_text(encoding="utf-8")
        for real in ("/srv/msj", "/opt/msj", "/etc/msj"):
            common = common.replace(real, f"{self.root}/{real.split('/')[1]}")
        common = common.replace("/usr/bin/python3.14", python)
        common += "msj_require_root() { :; }\nmsj_require_unlocked() { :; }\n"
        common += 'msj_as_service_user() { "$@"; }\nmsj_app() { :; }\n'
        stub = self.root / "common.sh"
        stub.write_text(common, encoding="utf-8")
        text = (SCRIPTS / name).read_text(encoding="utf-8").replace("/usr/local/lib/msj/common.sh", str(stub))
        if replace is not None:
            assert replace[0] in text
            text = text.replace(*replace)
        return self._executable(self.root / name, text)

    def run(self, script: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        self.log.write_text("", encoding="utf-8")
        return subprocess.run(
            ["bash", str(script), *args],
            env={
                "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "HOME": str(self.root),
                "FAKE_LOG": str(self.log),
                **env,
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines()

    def release(self, name: str, previous: str | None = None, broken: bool = False) -> Path:
        directory = self.releases / name
        (directory / "venv" / "bin").mkdir(parents=True)
        (directory / "venv" / "bin" / "python").symlink_to(self.python)
        if previous is not None:
            (directory / "PREVIOUS").write_text(f"{self.releases / previous}\n", encoding="utf-8")
        if broken:
            (directory / "BROKEN").touch()
        return directory

    def tarball(self, release_id: str) -> Path:
        stage = self.root / "stage"
        for relative, text in {
            "RELEASE": f"id={release_id}\n",
            "wheel/msj.whl": "",
            "web/index.html": "",
            "requirements/deploy.txt": "",
        }.items():
            path = stage / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        tarball = self.root / "release.tar.gz"
        with tarfile.open(tarball, "w:gz") as archive:
            archive.add(stage, arcname=".")
        return tarball


@pytest.fixture
def box(tmp_path: Path) -> Box:
    box = Box(tmp_path)
    box.current.symlink_to(box.release("old"))
    return box


def install(box: Box, **env: str) -> subprocess.CompletedProcess[str]:
    script = box.script("msj-release", str(box.python))
    return box.run(script, "install", str(box.tarball("new")), **env)


def test_install_switches_and_starts_the_new_release(box: Box) -> None:
    result = install(box)
    assert result.returncode == 0, result.stderr
    assert box.current.resolve() == box.releases / "new"
    assert "systemctl start msj.target" in box.calls()
    assert START_AGAIN not in box.calls()


def test_failed_pip_removes_the_partial_release_so_a_retry_works(box: Box) -> None:
    result = install(box, FAKE_PIP_FAILS="1")
    assert result.returncode != 0
    assert not (box.releases / "new").exists()
    assert not list(box.releases.glob(".incoming.*"))
    assert STOP not in box.calls()
    assert install(box).returncode == 0


@pytest.mark.parametrize("unit", ["msj-migrate.service", "msj.target"])
def test_failure_after_the_stop_starts_the_services_again(box: Box, unit: str) -> None:
    result = install(box, FAKE_FAIL_UNIT=unit)
    assert result.returncode != 0
    assert box.calls().index(STOP) < box.calls().index(START_AGAIN)


def test_dropped_session_after_the_stop_starts_the_services_again(box: Box) -> None:
    result = install(box, FAKE_HANGUP="1")
    assert result.returncode != 0
    assert START_AGAIN in box.calls()
    assert box.current.resolve() == box.releases / "old"


@pytest.mark.parametrize("broken", [False, True])
def test_rollback_only_switches_to_a_release_that_imports(box: Box, broken: bool) -> None:
    box.release("older", broken=broken)
    live = box.release("live", previous="older")
    box.current.unlink()
    box.current.symlink_to(live)
    result = box.run(box.script("msj-release", str(box.python)), "rollback")
    assert (result.returncode != 0) is broken, result.stderr
    assert box.current.resolve() == box.releases / ("live" if broken else "older")
    assert (STOP in box.calls()) is not broken


class B2(BaseHTTPRequestHandler):
    status = 200
    capabilities: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        body = json.dumps({"apiInfo": {"storageApi": {"allowed": {"capabilities": self.capabilities}}}})
        self.send_response(self.status)
        self.end_headers()
        _ = self.wfile.write(body.encode())

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def b2() -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), B2) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        yield f"http://127.0.0.1:{server.server_address[1]}"
        server.shutdown()
        thread.join()


UPLOAD_ONLY = ["listAllBucketNames", "listBuckets", "listFiles", "readFiles", "writeFiles"]


@pytest.mark.parametrize(
    ("status", "capabilities", "message"),
    [
        (200, UPLOAD_ONLY, None),
        (200, [*UPLOAD_ONLY, "deleteFiles"], "may do more than read and upload (deleteFiles)"),
        (401, UPLOAD_ONLY, "did not say what the storage key may do"),
    ],
)
def test_backup_verify_fails_unless_the_key_cannot_delete(
    box: Box,
    b2: str,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    capabilities: list[str],
    message: str | None,
) -> None:
    monkeypatch.setattr(B2, "status", status)
    monkeypatch.setattr(B2, "capabilities", capabilities)
    password = box.secrets / "restic-password"
    password.write_text("x\n", encoding="utf-8")
    (box.secrets / "backup.env").write_text(
        "RESTIC_REPOSITORY=s3:https://s3.us-west-004.backblazeb2.com/bucket/msj\n"
        f"RESTIC_PASSWORD_FILE={password}\nAWS_ACCESS_KEY_ID=id\nAWS_SECRET_ACCESS_KEY=key\n",
        encoding="utf-8",
    )
    script = box.script("msj-backup-verify", sys.executable, ("https://api.backblazeb2.com", b2))
    result = box.run(script, no_proxy="*")
    assert any(call.startswith("restic check") for call in box.calls())
    if message is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert message in result.stderr

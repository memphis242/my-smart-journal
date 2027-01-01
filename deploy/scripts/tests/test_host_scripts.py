"""Behavioural tests for the failure paths of bootstrap.sh, msj-release and msj-backup-verify.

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
  sqlite3)
    case "$*" in
      *.backup*) args="$*"; dest=${args#*.backup \\'}; : >"${dest%\\'}" ;;
      *integrity_check*) echo "${FAKE_INTEGRITY:-ok}" ;;
      *schema_migrations*)
        if [[ $* == *"/data/journal.db "* ]]; then echo "${FAKE_LIVE_MIGRATIONS-9}"; else echo 9; fi ;;
      *) date -u +%Y-%m-%dT%H:%M:%SZ ;;
    esac ;;
esac
exit 0
"""

# install without the ownership options, which need root.
FAKE_INSTALL = """#!/usr/bin/env bash
args=()
while (($#)); do
  case $1 in
    -o|-g) shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
exec /usr/bin/install "${args[@]}"
"""

# mv -T is how a release is activated.
FAKE_MV = """#!/usr/bin/env bash
if [[ -n ${FAKE_FAIL_ACTIVATE:-} && $1 == -T ]]; then
  echo 'mv: activation failed' >&2
  exit 1
fi
exec /usr/bin/mv "$@"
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
        self.data = root / "srv" / "data"
        self.log = root / "calls.log"
        self.bin = root / "bin"
        for directory in (self.releases, self.secrets, root / "etc", self.bin):
            directory.mkdir(parents=True)
        for tool in ("systemctl", "restic", "restorecon", "curl", "sqlite3", "journalctl"):
            self._executable(self.bin / tool, FAKE_TOOL)
        self._executable(self.bin / "install", FAKE_INSTALL)
        self._executable(self.bin / "mv", FAKE_MV)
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
        text = (
            (SCRIPTS / name)
            .read_text(encoding="utf-8")
            .replace("/usr/local/lib/msj/common.sh", str(stub))
        )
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

    def database(self) -> Path:
        self.data.mkdir(parents=True, exist_ok=True)
        (self.root / "srv" / "backup").mkdir(exist_ok=True)
        journal = self.data / "journal.db"
        journal.write_text("live\n", encoding="utf-8")
        return journal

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


def test_failure_after_the_stop_starts_the_services_again(box: Box) -> None:
    result = install(box, FAKE_FAIL_UNIT="msj.target")
    assert result.returncode != 0
    assert box.calls().index(STOP) < box.calls().index(START_AGAIN)


def starts(box: Box) -> list[str]:
    """The calls that start the journal's services."""
    return [call for call in box.calls() if call in (START_AGAIN, "systemctl start msj.target")]


def test_failed_migration_that_applied_nothing_returns_to_the_previous_release(box: Box) -> None:
    box.database()
    result = install(box, FAKE_FAIL_UNIT="msj-migrate.service")
    assert result.returncode != 0
    assert box.current.resolve() == box.releases / "old"
    assert (box.releases / "new").is_dir()
    assert starts(box) == ["systemctl start msj.target"]


@pytest.mark.parametrize("live", ["10", ""])
def test_failed_migration_that_may_have_applied_leaves_the_services_stopped(
    box: Box, live: str
) -> None:
    box.database()
    result = install(box, FAKE_FAIL_UNIT="msj-migrate.service", FAKE_LIVE_MIGRATIONS=live)
    assert result.returncode != 0
    assert starts(box) == []
    assert "left STOPPED" in result.stderr
    assert "msj-release rollback --restore-db" in result.stderr
    assert box.current.resolve() == box.releases / "new"


def test_failed_first_migration_leaves_the_services_stopped(box: Box) -> None:
    result = install(box, FAKE_FAIL_UNIT="msj-migrate.service")
    assert result.returncode != 0
    assert starts(box) == []
    assert "left STOPPED" in result.stderr


def test_failed_migration_of_a_surviving_database_without_a_release_stays_stopped(box: Box) -> None:
    box.current.unlink()
    box.database()
    result = install(box, FAKE_FAIL_UNIT="msj-migrate.service")
    assert result.returncode != 0
    assert starts(box) == []
    assert box.current.resolve() == box.releases / "new"
    assert not (box.releases / "new" / "PREVIOUS").exists()


def test_damaged_database_leaves_the_services_stopped(box: Box) -> None:
    box.database()
    result = install(box, FAKE_INTEGRITY="row 3 missing from index")
    assert result.returncode != 0
    assert STOP in box.calls()
    assert starts(box) == []
    assert "left STOPPED" in result.stderr
    assert box.current.resolve() == box.releases / "old"


def test_failed_activation_during_a_database_restore_starts_nothing(box: Box) -> None:
    journal = box.database()
    box.release("older")
    live = box.release("live", previous="older")
    snapshot = box.root / "srv" / "snapshot.db"
    snapshot.write_text("snapshot\n", encoding="utf-8")
    (live / "PRE_MIGRATE_SNAPSHOT").write_text(f"{snapshot}\n", encoding="utf-8")
    box.current.unlink()
    box.current.symlink_to(live)
    script = box.script("msj-release", str(box.python))
    result = box.run(script, "rollback", "--restore-db", FAKE_FAIL_ACTIVATE="1")
    assert result.returncode != 0
    assert journal.read_text(encoding="utf-8") == "snapshot\n"
    assert not [call for call in box.calls() if call.startswith("systemctl start")]
    assert "left STOPPED" in result.stderr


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
    buckets: ClassVar[list[dict[str, str]] | None] = None
    name_prefix: str | None = None

    def do_GET(self) -> None:
        allowed = {
            "capabilities": self.capabilities,
            "buckets": self.buckets,
            "namePrefix": self.name_prefix,
        }
        body = json.dumps({"apiInfo": {"storageApi": {"allowed": allowed}}})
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


OWN_BUCKET = [{"id": "1", "name": "bucket"}]


def verify(box: Box, b2: str) -> subprocess.CompletedProcess[str]:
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
    return result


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
    monkeypatch.setattr(B2, "buckets", OWN_BUCKET)
    result = verify(box, b2)
    if message is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert message in result.stderr


@pytest.mark.parametrize(
    ("buckets", "prefix", "accepted"),
    [
        (OWN_BUCKET, None, True),
        (OWN_BUCKET, "", True),
        (OWN_BUCKET, "ms", True),
        (OWN_BUCKET, "msj/", True),
        (OWN_BUCKET, "other/", False),
        (OWN_BUCKET, "msj/data/", False),
        (None, None, False),
        ([], None, False),
        ([{"id": "2", "name": "another"}], None, False),
        ([*OWN_BUCKET, {"id": "2", "name": "another"}], None, False),
    ],
)
def test_backup_verify_fails_unless_the_key_is_limited_to_the_repository(
    box: Box,
    b2: str,
    monkeypatch: pytest.MonkeyPatch,
    buckets: list[dict[str, str]] | None,
    prefix: str | None,
    accepted: bool,
) -> None:
    monkeypatch.setattr(B2, "capabilities", UPLOAD_ONLY)
    monkeypatch.setattr(B2, "buckets", buckets)
    monkeypatch.setattr(B2, "name_prefix", prefix)
    result = verify(box, b2)
    assert (result.returncode == 0) is accepted, result.stderr


def bootstrap(box: Box, function: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run one function of bootstrap.sh, with its host paths moved into the box."""
    library = box.root / "lib"
    library.mkdir()
    box.script("msj-release", str(box.python))  # writes the stubbed common.sh
    (library / "common.sh").write_text(
        (box.root / "common.sh").read_text(encoding="utf-8"), encoding="utf-8"
    )
    text = (
        (SCRIPTS / "bootstrap.sh").read_text(encoding="utf-8").split("case ${1:-} in\n  host)")[0]
    )
    for real, fake in {
        "/etc/ssh": f"{box.root}/ssh",
        "/etc/caddy": f"{box.root}/caddy",
        "/usr/local/bin/caddy": f"{box.bin}/caddy",
        "/run/msj-caddy-restart": f"{box.root}/caddy-restart",
    }.items():
        text = text.replace(real, fake)
    script = box.root / "bootstrap.sh"
    script.write_text(f"{text}{function}\n", encoding="utf-8")
    return box.run(script, **env)


@pytest.mark.parametrize(
    ("root_login", "accepted"),
    [("without-password", True), ("prohibit-password", True), ("yes", False)],
)
def test_bootstrap_accepts_either_name_for_key_only_root_login(
    box: Box, root_login: str, accepted: bool
) -> None:
    (box.root / "ssh" / "sshd_config.d").mkdir(parents=True)
    box._executable(
        box.bin / "sshd",
        "#!/usr/bin/env bash\n[[ $1 == -T ]] || exit 0\n"
        f"printf '%s\\n' 'passwordauthentication no' 'kbdinteractiveauthentication no' 'permitrootlogin {root_login}'\n",
    )
    result = bootstrap(box, "setup_sshd")
    assert (result.returncode == 0) is accepted, result.stderr


TOKEN = "secret-token-value"

# Refuses the configuration, quoting the token as the DNS provider module does.
FAKE_CADDY = """#!/usr/bin/env bash
echo "xdg $XDG_DATA_HOME $XDG_CONFIG_HOME"
echo "Error: API token '$CF_API_TOKEN' appears invalid"
echo 'reason: line 3'
exit 1
"""


@pytest.mark.parametrize("loads", [True, False])
def test_bootstrap_never_prints_the_dns_token(box: Box, loads: bool) -> None:
    (box.root / "caddy-restart").touch()
    (box.root / "etc" / "host.env").write_text(
        "MSJ_HOSTNAME=journal.example.com\n", encoding="utf-8"
    )
    value = TOKEN if loads else f"{TOKEN} ("
    (box.secrets / "caddy.env").write_text(f"CF_API_TOKEN={value}\n", encoding="utf-8")
    box._executable(box.bin / "caddy", FAKE_CADDY)
    result = bootstrap(box, "enable_units")
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert TOKEN not in output
    assert "systemctl restart caddy" not in box.calls()
    assert ("does not validate" in output) is loads
    assert ("does not load" in output) is not loads
    if loads:
        assert "reason: line 3" in output
        unit = (SCRIPTS.parent / "systemd" / "caddy.service").read_text(encoding="utf-8")
        assert (
            "Environment=XDG_DATA_HOME=/srv/msj/caddy XDG_CONFIG_HOME=/srv/msj/caddy/config\n"
            in unit
        )
        assert "xdg /srv/msj/caddy /srv/msj/caddy/config" in output

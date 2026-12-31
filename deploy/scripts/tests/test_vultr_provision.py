"""Behavioural tests for deploy/scripts/vultr-provision.sh against a fake vultr-cli.

The fake (fake_vultr_cli.py) is put first on PATH, serves canned JSON from a per-test
state file, applies creates to that state, and logs every call. The JSON shapes follow the
printers of vultr-cli v3.8.0. No test reaches the network.
"""

from __future__ import annotations

import base64
import copy
import fcntl
import json
import os
import pty
import select
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "vultr-provision.sh"
FAKE = HERE / "fake_vultr_cli.py"

API_KEY = "TESTKEY-d41d8cd98f00b204e9800998ecf8427e"
SETUP_KEY = "SENTINEL-SETUP-KEY-0000"
PLAN = "vhp-2c-4gb-amd"
USERDATA = f"#cloud-config\nruncmd:\n  - echo {SETUP_KEY}\n"
PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTONLYKEYMATERIAL0000000000000000 test@example"
OTHER_PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDIFFERENTKEYMATERIAL111111111111111 other@example"
INERT_RULE: dict[str, Any] = {
    "id": 1,
    "ip_type": "v4",
    "protocol": "tcp",
    "port": "9",
    "subnet": "192.0.2.1",
    "subnet_size": 32,
    "action": "accept",
}


@pytest.fixture(autouse=True)
def require_jq() -> None:
    """The script needs jq; its absence fails the suite instead of skipping it."""
    if shutil.which("jq") is None:
        pytest.fail("jq is not installed, so none of the vultr-provision tests can run; install jq")


def base_state() -> dict[str, Any]:
    """A healthy empty account: the region, plan and image exist; no msj resources."""
    return {
        "regions": [
            {"id": "ewr", "city": "Piscataway", "country": "US", "options": ["block_storage_high_perf"]},
            {"id": "sgp", "city": "Singapore", "country": "SG", "options": ["ddos_protection"]},
        ],
        "plans": [
            {
                "id": PLAN,
                "vcpu_count": 2,
                "ram": 4096,
                "disk": 80,
                "monthly_cost": 30,
                "locations": ["ewr"],
            }
        ],
        "availability": {"ewr": [PLAN], "sgp": [PLAN]},
        "os": [{"id": 1234, "name": "AlmaLinux 10 x64"}, {"id": 99, "name": "Debian 12 x64"}],
        "ssh_keys": [],
        "firewall_groups": [],
        "rules": {},
        "instances": [],
        "blocks": [],
        "snapshots": [],
        "backups": [],
        "reserved_ips": [],
        "counter": 0,
    }


def deployed_state(userdata: str = USERDATA) -> dict[str, Any]:
    """Everything the runbook describes, already in place."""
    st = base_state()
    st["firewall_groups"] = [{"id": "fwg-1", "description": "msj", "rule_count": 1, "instance_count": 1}]
    st["rules"] = {"fwg-1": [copy.deepcopy(INERT_RULE)]}
    st["instances"] = [
        {
            "id": "inst-1",
            "label": "msj-host",
            "region": "ewr",
            "plan": PLAN,
            # The instance record spells the image with a space; the /os list does not.
            "os": "Alma Linux 10 x64",
            "status": "active",
            "power_status": "running",
            "main_ip": "203.0.113.10",
            "v6_main_ip": "",
            "internal_ip": "",
            "features": [],
            "firewall_group_id": "fwg-1",
            "user_data": base64.b64encode(userdata.encode()).decode(),
        }
    ]
    st["blocks"] = [
        {
            "id": "blk-1",
            "label": "msj-data",
            "region": "ewr",
            "size_gb": 20,
            "block_type": "high_perf",
            "status": "active",
            "attached_to_instance": "inst-1",
        }
    ]
    return st


@dataclass
class Result:
    rc: int
    out: str  # stdout and stderr combined
    calls: list[dict[str, Any]]
    state: dict[str, Any]

    def argvs(self) -> list[str]:
        return [" ".join(c["argv"]) for c in self.calls]

    def called(self, prefix: str) -> bool:
        return any(a.startswith(prefix) for a in self.argvs())


class Env:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        (self.bin / "vultr-cli").symlink_to(FAKE)
        self.state_path = root / "state.json"
        self.calls_path = root / "calls.jsonl"
        self.calls_path.touch()
        # Outside any git work tree (tmp dirs are not repositories).
        self.work = root / "work"
        self.work.mkdir()
        self.run_dir = root / "run"
        self.run_dir.mkdir()
        self.extra_env: dict[str, str] = {}
        self.userdata = self.userdata_file()
        self.pubkey = self.pubkey_file()

    def userdata_file(self, text: str = USERDATA, name: str = "user-data.yaml", mode: int = 0o600) -> Path:
        path = self.work / name
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def pubkey_file(self, text: str = PUBKEY + "\n", name: str = "key.pub") -> Path:
        path = self.work / name
        path.write_text(text, encoding="utf-8")
        return path

    def run(
        self,
        state: dict[str, Any],
        *args: str | Path,
        api_key: str | None = API_KEY,
    ) -> Result:
        proc = subprocess.run(
            ["bash", str(SCRIPT), *map(str, args)],
            env=self.environ(state, api_key),
            stdin=subprocess.DEVNULL,  # never a terminal
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return self.result(proc.returncode, proc.stdout + proc.stderr)

    def environ(self, state: dict[str, Any], api_key: str | None) -> dict[str, str]:
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        self.calls_path.write_text("", encoding="utf-8")
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "XDG_RUNTIME_DIR": str(self.run_dir),
            "FAKE_VULTR_STATE": str(self.state_path),
            "FAKE_VULTR_CALLS": str(self.calls_path),
        }
        if api_key is not None:
            env["VULTR_API_KEY"] = api_key
        env.update(self.extra_env)
        return env

    def result(self, rc: int, out: str) -> Result:
        calls = [json.loads(line) for line in self.calls_path.read_text().splitlines() if line]
        return Result(rc, out, calls, json.loads(self.state_path.read_text()))

    def apply_args(self, *extra: str) -> list[str | Path]:
        return ["apply", "--region", "ewr", "--user-data", self.userdata, "--ssh-pubkey", self.pubkey, *extra]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


MUTATING = ("ssh-key create", "firewall group create", "firewall rule create", "instance create", "block-storage create", "block-storage attach")


def assert_nothing_mutated(res: Result) -> None:
    for prefix in MUTATING:
        assert not res.called(prefix), f"unexpected call {prefix!r}: {res.argvs()}"


# ---- plan ------------------------------------------------------------------


def test_plan_passes_and_is_read_only(env: Env) -> None:
    res = env.run(base_state(), "plan", "--region", "ewr")
    assert res.rc == 0, res.out
    assert_nothing_mutated(res)


def test_plan_fails_for_missing_region(env: Env) -> None:
    res = env.run(base_state(), "plan", "--region", "zzz")
    assert res.rc != 0
    assert_nothing_mutated(res)


def test_plan_fails_when_region_has_no_nvme(env: Env) -> None:
    res = env.run(base_state(), "plan", "--region", "sgp")
    assert res.rc != 0


def test_plan_fails_when_plan_missing_from_catalogue(env: Env) -> None:
    st = base_state()
    st["plans"] = []
    assert env.run(st, "plan", "--region", "ewr").rc != 0


def test_plan_fails_when_plan_unavailable_in_region(env: Env) -> None:
    st = base_state()
    st["availability"]["ewr"] = ["vc2-1c-1gb"]
    assert env.run(st, "plan", "--region", "ewr").rc != 0


def test_plan_fails_when_image_missing(env: Env) -> None:
    st = base_state()
    st["os"] = [{"id": 99, "name": "Debian 12 x64"}]
    assert env.run(st, "plan", "--region", "ewr").rc != 0


def test_plan_fails_when_api_listing_errors(env: Env) -> None:
    st = base_state()
    st["fail"] = {"regions list": "401 unauthorized"}
    res = env.run(st, "plan", "--region", "ewr")
    assert res.rc != 0
    assert "401" in res.out  # the upstream cause is passed on


# ---- apply -----------------------------------------------------------------


def test_apply_happy_path_ends_in_passing_verify(env: Env) -> None:
    res = env.run(base_state(), *env.apply_args("--yes"))
    assert res.rc == 0, res.out
    st = res.state
    assert [k["name"] for k in st["ssh_keys"]] == ["msj-operator"]
    (grp,) = st["firewall_groups"]
    assert grp["description"] == "msj"
    (rule,) = st["rules"][grp["id"]]
    assert (rule["protocol"], rule["port"], rule["subnet"], rule["subnet_size"]) == ("tcp", "9", "192.0.2.1", 32)
    (inst,) = st["instances"]
    assert inst["label"] == "msj-host"
    assert inst["features"] == []  # auto backups off
    assert inst["v6_main_ip"] == ""
    assert inst["firewall_group_id"] == grp["id"]
    (blk,) = st["blocks"]
    assert blk["attached_to_instance"] == inst["id"]
    assert blk["block_type"] == "high_perf"
    # The generated root password is never echoed.
    assert "FAKE-ROOT-PASSWORD" not in res.out


def test_apply_is_idempotent_with_allow_existing(env: Env) -> None:
    first = env.run(base_state(), *env.apply_args("--yes"))
    assert first.rc == 0, first.out
    second = env.run(first.state, *env.apply_args("--yes", "--allow-existing-instance"))
    assert second.rc == 0, second.out
    assert not second.called("instance create")
    assert not second.called("block-storage create")
    assert len(second.state["instances"]) == 1


def test_apply_refuses_without_yes_when_not_a_tty(env: Env) -> None:
    res = env.run(base_state(), *env.apply_args())
    assert res.rc != 0
    # Nothing, not even the free SSH key and firewall group, is created before the confirmation.
    assert_nothing_mutated(res)


def test_apply_refuses_existing_instance_without_flag(env: Env) -> None:
    res = env.run(deployed_state(), *env.apply_args("--yes"))
    assert res.rc != 0
    assert not res.called("instance create")


def test_apply_with_flag_adopts_existing_instance(env: Env) -> None:
    st = deployed_state()
    st["blocks"] = []
    res = env.run(st, *env.apply_args("--yes", "--allow-existing-instance"))
    assert res.rc == 0, res.out
    assert not res.called("instance create")
    assert res.called("block-storage create")


def test_apply_refuses_group_with_extra_rules(env: Env) -> None:
    st = base_state()
    st["firewall_groups"] = [{"id": "fwg-1", "description": "msj"}]
    extra = {**INERT_RULE, "id": 2, "port": "22", "subnet": "0.0.0.0", "subnet_size": 0}
    st["rules"] = {"fwg-1": [copy.deepcopy(INERT_RULE), extra]}
    res = env.run(st, *env.apply_args("--yes"))
    assert res.rc != 0
    assert not res.called("firewall rule create")
    assert not res.called("instance create")


def test_apply_reuses_ssh_key_with_same_material_under_another_name(env: Env) -> None:
    st = base_state()
    st["ssh_keys"] = [{"id": "key-9", "name": "laptop", "ssh_key": PUBKEY}]
    res = env.run(st, *env.apply_args("--yes"))
    assert res.rc == 0, res.out
    assert not res.called("ssh-key create")
    assert res.state["instances"][0]["id"]
    assert any("key-9" in a for a in res.argvs() if a.startswith("instance create"))


def test_apply_refuses_key_name_with_different_material(env: Env) -> None:
    st = base_state()
    st["ssh_keys"] = [{"id": "key-9", "name": "msj-operator", "ssh_key": OTHER_PUBKEY}]
    res = env.run(st, *env.apply_args("--yes"))
    assert res.rc != 0
    assert not res.called("ssh-key create")
    assert not res.called("instance create")


def test_apply_stops_before_creating_when_preflight_fails(env: Env) -> None:
    res = env.run(base_state(), "apply", "--region", "sgp", "--user-data", env.userdata,
                  "--ssh-pubkey", env.pubkey, "--yes")
    assert res.rc != 0
    assert_nothing_mutated(res)


def test_apply_requires_userdata_and_pubkey(env: Env) -> None:
    for args in (["apply", "--region", "ewr", "--ssh-pubkey", env.pubkey],
                 ["apply", "--region", "ewr", "--user-data", env.userdata]):
        res = env.run(base_state(), *args)
        assert res.rc == 64, res.out
        assert res.calls == []


# ---- user-data and public key rejection (all before any API call) -----------


def _git_tree_userdata(env: Env) -> Path:
    repo = env.root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    path = repo / "user-data.yaml"
    path.write_text(USERDATA, encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.mark.parametrize(
    "case",
    ["placeholder", "git_tree", "group_readable", "world_readable", "no_header", "oversized", "empty", "missing"],
)
def test_userdata_rejected_before_any_api_call(env: Env, case: str) -> None:
    ud: Path
    match case:
        case "placeholder":
            ud = env.userdata_file("#cloud-config\nkey: REPLACE_WITH_ONE_OFF_SETUP_KEY\n")
        case "git_tree":
            ud = _git_tree_userdata(env)
        case "group_readable":
            ud = env.userdata_file(mode=0o640)
        case "world_readable":
            ud = env.userdata_file(mode=0o604)
        case "no_header":
            ud = env.userdata_file("runcmd:\n  - true\n")
        case "oversized":
            ud = env.userdata_file("#cloud-config\n" + "# padding\n" * 8000)
        case "empty":
            ud = env.userdata_file("")
        case "missing":
            ud = env.work / "nope.yaml"
        case _:
            raise AssertionError(case)
    res = env.run(base_state(), "apply", "--region", "ewr", "--user-data", ud,
                  "--ssh-pubkey", env.pubkey, "--yes")
    assert res.rc != 0, res.out
    assert res.calls == []


def test_oversized_fixture_really_exceeds_the_limit(env: Env) -> None:
    assert len(("#cloud-config\n" + "# padding\n" * 8000).encode()) > 65536


@pytest.mark.parametrize(
    "text",
    ["-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n", "not a key\n", PUBKEY + "\n" + OTHER_PUBKEY + "\n", ""],
)
def test_bad_ssh_pubkey_rejected_before_any_api_call(env: Env, text: str) -> None:
    res = env.run(base_state(), "apply", "--region", "ewr", "--user-data", env.userdata,
                  "--ssh-pubkey", env.pubkey_file(text, "bad.pub"), "--yes")
    assert res.rc != 0
    assert res.calls == []


# ---- verify ----------------------------------------------------------------


def test_verify_passes_on_deployed_state(env: Env) -> None:
    res = env.run(deployed_state(), "verify", "--region", "ewr", "--user-data", env.userdata)
    assert res.rc == 0, res.out


def test_verify_passes_when_userdata_file_lacks_trailing_newline_match(env: Env) -> None:
    # The instance holds the content without trailing newlines; the file has one.
    res = env.run(deployed_state(USERDATA.rstrip("\n")), "verify", "--user-data", env.userdata)
    assert res.rc == 0, res.out


def _mutate(kind: str, st: dict[str, Any]) -> None:
    inst = st["instances"][0]
    match kind:
        case "backups_on":
            inst["features"] = ["auto_backups"]
        case "ipv6":
            inst["v6_main_ip"] = "2001:db8::10"
        case "ipv6_feature":
            inst["features"] = ["ipv6"]
        case "internal_ip":
            inst["internal_ip"] = "10.1.96.3"
        case "extra_rule":
            st["rules"]["fwg-1"].append({**INERT_RULE, "id": 2, "port": "22"})
        case "no_rules":
            st["rules"]["fwg-1"] = []
        case "wrong_rule":
            st["rules"]["fwg-1"][0]["port"] = "22"
        case "wrong_subnet":
            st["rules"]["fwg-1"][0]["subnet"] = "0.0.0.0"
            st["rules"]["fwg-1"][0]["subnet_size"] = 0
        case "volume_detached":
            st["blocks"][0]["attached_to_instance"] = ""
        case "volume_missing":
            st["blocks"] = []
        case "instance_missing":
            st["instances"] = []
        case "no_firewall":
            inst["firewall_group_id"] = ""
        case "wrong_plan":
            inst["plan"] = "vc2-1c-1gb"
        case "userdata_not_cloud_config":
            inst["user_data"] = base64.b64encode(b"#!/bin/sh\ntrue\n").decode()
        case _:
            raise AssertionError(kind)


@pytest.mark.parametrize(
    "kind",
    [
        "backups_on", "ipv6", "extra_rule", "no_rules", "wrong_rule", "wrong_subnet",
        "volume_detached", "volume_missing", "no_firewall", "wrong_plan",
        "userdata_not_cloud_config",
        "instance_missing", "ipv6_feature", "internal_ip",
    ],
)
def test_verify_fails_on_drift(env: Env, kind: str) -> None:
    st = deployed_state()
    _mutate(kind, st)
    res = env.run(st, "verify", "--region", "ewr")
    assert res.rc != 0, res.out
    assert "FAIL" in res.out


def test_verify_fails_when_userdata_differs_from_file(env: Env) -> None:
    res = env.run(deployed_state("#cloud-config\nruncmd:\n  - echo something-else\n"),
                  "verify", "--user-data", env.userdata)
    assert res.rc != 0


def test_verify_never_prints_userdata_content(env: Env) -> None:
    res = env.run(deployed_state(), "verify", "--user-data", env.userdata)
    assert SETUP_KEY not in res.out


def test_verify_is_read_only(env: Env) -> None:
    res = env.run(deployed_state(), "verify")
    assert_nothing_mutated(res)


# ---- inventory -------------------------------------------------------------


def test_inventory_lists_everything_and_succeeds(env: Env) -> None:
    res = env.run(deployed_state(), "inventory")
    assert res.rc == 0, res.out
    assert "inst-1" in res.out
    assert "blk-1" in res.out
    assert_nothing_mutated(res)


@pytest.mark.parametrize("section", ["instance list", "block-storage list", "snapshot list",
                                     "backups list", "reserved-ip list", "firewall group list",
                                     "ssh-key list"])
def test_inventory_fails_when_any_section_fails(env: Env, section: str) -> None:
    st = deployed_state()
    st["fail"] = {section: "503 service unavailable"}
    res = env.run(st, "inventory")
    assert res.rc != 0
    assert "503" in res.out
    # The other sections are still reported (the audit is as complete as possible).
    assert "inst-1" in res.out or section == "instance list"


def test_inventory_fails_on_non_json_output(env: Env) -> None:
    st = deployed_state()
    st["nonjson"] = {"snapshot list": "plain text, not json"}
    assert env.run(st, "inventory").rc != 0


# ---- API key handling ------------------------------------------------------


@pytest.mark.parametrize("args", [["plan", "--region", "ewr"], ["verify"], ["inventory"]])
def test_unset_api_key_fails_before_any_call(env: Env, args: list[str]) -> None:
    res = env.run(base_state(), *args, api_key=None)
    assert res.rc != 0
    assert res.calls == []


def test_api_key_with_whitespace_fails_before_any_call(env: Env) -> None:
    res = env.run(base_state(), "inventory", api_key="abc def")
    assert res.rc != 0
    assert res.calls == []


@pytest.mark.parametrize("which", ["apply", "verify", "inventory", "plan"])
def test_api_key_is_in_env_only_never_argv_or_output(env: Env, which: str) -> None:
    if which == "apply":
        res = env.run(base_state(), *env.apply_args("--yes"))
    elif which == "plan":
        res = env.run(base_state(), "plan", "--region", "ewr")
    else:
        res = env.run(deployed_state(), which)
    assert res.rc == 0, res.out
    assert res.calls
    assert all(c["key_in_env"] for c in res.calls)
    assert API_KEY not in json.dumps(res.calls)
    assert API_KEY not in res.out
    assert API_KEY not in env.calls_path.read_text()


def test_api_key_echoed_in_upstream_error_is_redacted(env: Env) -> None:
    st = deployed_state()
    st["fail"] = {"snapshot list": f"invalid token {API_KEY} for this account"}
    res = env.run(st, "inventory")
    assert res.rc != 0
    assert API_KEY not in res.out


# ---- usage -----------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [[], ["bogus"], ["plan"], ["plan", "--region", "EWR1"], ["verify", "--yes"],
     ["inventory", "--allow-existing-instance"], ["plan", "--region"], ["plan", "--region", "ewr", "--nope"]],
)
def test_usage_errors_exit_64_without_calls(env: Env, args: list[str]) -> None:
    res = env.run(base_state(), *args)
    assert res.rc == 64, res.out
    assert res.calls == []


def test_help_succeeds(env: Env) -> None:
    res = env.run(base_state(), "--help", api_key=None)
    assert res.rc == 0
    assert res.calls == []


# ---- response shapes and the vultr-cli version gate ---------------------------


def test_plan_accepts_the_flat_availability_shape(env: Env) -> None:
    st = base_state()
    st["availability_flat"] = True
    assert env.run(st, "plan", "--region", "ewr").rc == 0


@pytest.mark.parametrize(
    ("argv", "key"),
    [
        (["plan", "--region", "ewr"], "regions list"),
        (["plan", "--region", "ewr"], "plans list"),
        (["inventory"], "snapshot list"),
        (["verify"], "instance list"),
    ],
)
def test_missing_list_key_is_an_error_not_an_empty_list(env: Env, argv: list[str], key: str) -> None:
    list_key = {"regions list": "regions", "plans list": "plans", "snapshot list": "snapshots",
                "instance list": "instances"}[key]
    st = deployed_state()
    st["drop_key"] = {key: list_key}
    res = env.run(st, *argv)
    assert res.rc != 0, res.out
    assert list_key in res.out
    if argv == ["inventory"]:
        assert "FAILED" in res.out  # the section is reported failed, not "0 found"


def test_apply_does_not_create_when_a_list_lacks_its_key(env: Env) -> None:
    # A renamed key would otherwise read as "no instance exists" and create a second one.
    st = deployed_state()
    st["drop_key"] = {"instance list": "instances"}
    res = env.run(st, *env.apply_args("--yes", "--allow-existing-instance"))
    assert res.rc != 0
    assert_nothing_mutated(res)


def test_null_list_is_an_empty_list(env: Env) -> None:
    # The fake prints `null` for every empty list, as the real printers do.
    res = env.run(base_state(), "inventory")
    assert res.rc == 0, res.out
    assert "0 found" in res.out


def test_ssh_key_listing_with_capitalised_meta_is_read(env: Env) -> None:
    st = base_state()
    st["ssh_keys"] = [{"id": "key-9", "name": "laptop", "ssh_key": PUBKEY}]
    res = env.run(st, "inventory")
    assert res.rc == 0, res.out
    assert "key-9" in res.out


@pytest.mark.parametrize("version", ["Vultr-CLI v2.9.0", "Vultr-CLI v4.0.1", "dev", ""])
def test_unsupported_cli_version_is_refused_before_any_call(env: Env, version: str) -> None:
    st = base_state()
    st["cli_version"] = version
    res = env.run(st, "inventory")
    assert res.rc != 0
    assert res.calls == []
    assert "3" in res.out


def test_other_3x_cli_versions_are_accepted(env: Env) -> None:
    st = base_state()
    st["cli_version"] = "Vultr-CLI v3.12.4"
    assert env.run(st, "inventory").rc == 0


# ---- API key sources ---------------------------------------------------------------


@pytest.mark.parametrize("where", [".vultr-cli.yaml", ".config/vultr-cli.yaml"])
def test_config_file_api_key_is_refused_before_any_call(env: Env, where: str) -> None:
    cfg = env.root / where
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("output: json\napi-key: 'NOT-THE-ENV-KEY'\n", encoding="utf-8")
    res = env.run(base_state(), "inventory")
    assert res.rc != 0
    assert res.calls == []
    assert "NOT-THE-ENV-KEY" not in res.out
    assert str(cfg) in res.out


def test_config_file_without_api_key_is_fine(env: Env) -> None:
    (env.root / ".vultr-cli.yaml").write_text("output: json\n", encoding="utf-8")
    assert env.run(base_state(), "inventory").rc == 0


def drain(fd: int) -> str:
    """Everything currently readable from a pty master."""
    chunks: list[bytes] = []
    while select.select([fd], [], [], 0.2)[0]:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        chunks.append(data)
    return b"".join(chunks).decode(errors="replace")


def test_api_key_is_prompted_for_on_a_terminal(env: Env) -> None:
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(
            ["bash", str(SCRIPT), "inventory"],
            env=env.environ(base_state(), None),
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=slave,
            text=True,
        )
        os.close(slave)
        # Type the key only once the prompt is up, so echo is already off.
        tty_text = ""
        while "input hidden" not in tty_text:
            assert select.select([master], [], [], 30)[0], f"no prompt appeared: {tty_text!r}"
            tty_text += os.read(master, 4096).decode(errors="replace")
        os.write(master, (API_KEY + "\n").encode())
        out, _ = proc.communicate(timeout=60)
        tty_text += drain(master)
    finally:
        os.close(master)
    res = env.result(proc.returncode, out)
    assert API_KEY not in tty_text  # neither echoed back nor written to stderr
    assert res.rc == 0, res.out
    assert res.calls
    assert all(c["key_in_env"] for c in res.calls)
    assert API_KEY not in res.out
    assert API_KEY not in json.dumps(res.calls)


# ---- apply: ordering, locking and duplicate detection -------------------------------


def test_apply_creates_free_resources_only_after_the_confirmation(env: Env) -> None:
    res = env.run(base_state(), *env.apply_args("--yes"))
    assert res.rc == 0, res.out
    order = [a.split(" ")[0] for a in res.argvs() if a.split(" ")[0] in ("ssh-key", "firewall", "instance")
             and any(a.startswith(p) for p in MUTATING)]
    assert order.index("ssh-key") < order.index("instance")
    assert order.index("firewall") < order.index("instance")


def test_a_second_concurrent_apply_is_refused(env: Env) -> None:
    lock = env.run_dir / f"vultr-provision-{os.getuid()}.lock"
    with open(lock, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = env.run(base_state(), *env.apply_args("--yes"))
    assert res.rc != 0
    assert res.calls == []
    assert "lock" in res.out


@pytest.mark.parametrize("kind", ["instance", "ssh-key", "firewall-group", "block"])
def test_apply_stops_when_a_create_leaves_duplicates(env: Env, kind: str) -> None:
    st = base_state()
    st["create_dup"] = [kind]
    res = env.run(st, *env.apply_args("--yes"))
    assert res.rc != 0, res.out
    assert "inventory" in res.out
    if kind == "instance":
        assert not res.called("block-storage create")


def test_failed_instance_create_says_it_may_exist(env: Env) -> None:
    st = base_state()
    st["create_then_fail"] = True
    res = env.run(st, *env.apply_args("--yes"))
    assert res.rc != 0
    assert "500" in res.out  # the upstream cause is passed on
    assert "inventory" in res.out
    assert len(res.state["instances"]) == 1  # the fake did record it: the warning is warranted
    assert "Access Control" not in res.out


def test_non_json_instance_create_reply_is_not_echoed(env: Env) -> None:
    st = base_state()
    st["nonjson"] = {"instance create": f"root password {SETUP_KEY} created"}
    res = env.run(st, *env.apply_args("--yes"))
    assert res.rc != 0
    assert SETUP_KEY not in res.out
    assert "characters" in res.out
    assert "inventory" in res.out


def test_non_json_user_data_reply_is_not_echoed(env: Env) -> None:
    st = deployed_state()
    st["nonjson"] = {"instance user-data": f"data {SETUP_KEY}"}
    res = env.run(st, "verify")
    assert res.rc != 0
    assert SETUP_KEY not in res.out


def test_non_json_reply_of_a_plain_call_shows_its_start(env: Env) -> None:
    st = deployed_state()
    st["nonjson"] = {"snapshot list": "plain text, not json"}
    assert "plain text" in env.run(st, "inventory").out


@pytest.mark.parametrize(
    ("stderr", "hint"),
    [("401 unauthorized", True), ("403 Forbidden: ip not allowed", True), ("500 internal server error", False),
     ("connection reset by peer", False)],
)
def test_access_control_hint_only_on_authorization_errors(env: Env, stderr: str, hint: bool) -> None:
    st = base_state()
    st["fail"] = {"regions list": stderr}
    res = env.run(st, "plan", "--region", "ewr")
    assert res.rc != 0
    assert ("Access Control" in res.out) is hint
    assert stderr.split(":")[0] in res.out


def test_unexpected_failure_is_reported_once(env: Env) -> None:
    # An unguarded command substitution (stat) fails inside user-data validation.
    stub = env.bin / "stat"
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    res = env.run(base_state(), "verify", "--user-data", env.userdata)
    assert res.rc != 0
    assert res.out.count("unexpected failure") == 1


# ---- apply: adopting an instance -------------------------------------------------------


def test_adoption_refuses_an_instance_in_another_region(env: Env) -> None:
    st = deployed_state()
    st["instances"][0]["region"] = "sgp"
    st["blocks"] = []
    res = env.run(st, *env.apply_args("--yes", "--allow-existing-instance"))
    assert res.rc != 0
    assert "sgp" in res.out
    assert_nothing_mutated(res)


def test_adoption_refuses_an_instance_on_another_firewall_group(env: Env) -> None:
    st = deployed_state()
    st["instances"][0]["firewall_group_id"] = "fwg-other"
    st["blocks"] = []
    res = env.run(st, *env.apply_args("--yes", "--allow-existing-instance"))
    assert res.rc != 0
    assert "fwg-other" in res.out
    assert_nothing_mutated(res)


def test_adoption_refuses_when_the_firewall_group_is_missing(env: Env) -> None:
    st = deployed_state()
    st["firewall_groups"] = []
    st["blocks"] = []
    res = env.run(st, *env.apply_args("--yes", "--allow-existing-instance"))
    assert res.rc != 0
    assert_nothing_mutated(res)


# ---- apply: an existing data volume -----------------------------------------------------


def orphan_volume_state(**volume: Any) -> dict[str, Any]:
    """Instance lost, volume intact and detached; keyword arguments override volume fields."""
    st = deployed_state()
    st["instances"] = []
    st["blocks"][0]["attached_to_instance"] = ""
    st["blocks"][0].update(volume)
    return st


def test_existing_volume_is_not_reused_without_the_flag(env: Env) -> None:
    res = env.run(orphan_volume_state(), *env.apply_args("--yes"))
    assert res.rc != 0
    assert "--reuse-volume" in res.out
    assert_nothing_mutated(res)  # not even the instance: the gate runs before any create


def test_existing_volume_is_reattached_with_the_flag(env: Env) -> None:
    res = env.run(orphan_volume_state(), *env.apply_args("--yes", "--reuse-volume"))
    assert res.rc == 0, res.out
    assert not res.called("block-storage create")
    assert res.called("block-storage attach")
    (inst,) = res.state["instances"]
    (blk,) = res.state["blocks"]
    assert blk["attached_to_instance"] == inst["id"]


def test_reuse_refuses_a_volume_in_another_region(env: Env) -> None:
    res = env.run(orphan_volume_state(region="sgp"), *env.apply_args("--yes", "--reuse-volume"))
    assert res.rc != 0
    assert "sgp" in res.out
    assert_nothing_mutated(res)


def test_reuse_refuses_a_volume_attached_elsewhere(env: Env) -> None:
    res = env.run(orphan_volume_state(attached_to_instance="inst-elsewhere"), *env.apply_args("--yes", "--reuse-volume"))
    assert res.rc != 0
    assert "inst-elsewhere" in res.out
    assert_nothing_mutated(res)


def test_reuse_flag_without_a_volume_is_refused(env: Env) -> None:
    res = env.run(base_state(), *env.apply_args("--yes", "--reuse-volume"))
    assert res.rc != 0
    assert_nothing_mutated(res)


def test_volume_attached_to_the_adopted_instance_needs_no_flag(env: Env) -> None:
    # A resumed apply of the same deployment: the volume already belongs to the adopted instance.
    res = env.run(deployed_state(), *env.apply_args("--yes", "--allow-existing-instance"))
    assert res.rc == 0, res.out
    assert_nothing_mutated(res)


def test_adopted_instance_does_not_license_a_volume_attached_elsewhere(env: Env) -> None:
    st = deployed_state()
    st["blocks"][0]["attached_to_instance"] = ""
    res = env.run(st, *env.apply_args("--yes", "--allow-existing-instance"))
    assert res.rc != 0
    assert "--reuse-volume" in res.out
    assert_nothing_mutated(res)


def test_reuse_volume_flag_is_apply_only(env: Env) -> None:
    res = env.run(base_state(), "plan", "--region", "ewr", "--reuse-volume")
    assert res.rc == 64
    assert res.calls == []


# ---- plan availability shapes ----------------------------------------------------------


@pytest.mark.parametrize("shape", ["empty", "plans_key"])
def test_plan_fails_on_an_empty_or_unrecognised_availability_reply(env: Env, shape: str) -> None:
    st = base_state()  # the plan lists ewr among its locations, which must not rescue the check
    if shape == "empty":
        st["availability"]["ewr"] = []
    else:
        st["nonjson"] = {"regions availability": json.dumps({"plans": [PLAN]})}
    res = env.run(st, "plan", "--region", "ewr")
    assert res.rc != 0, res.out
    assert "not in a recognised shape" in res.out


# ---- authorization hint ------------------------------------------------------------------


def test_access_control_hint_ignores_ids_containing_401(env: Env) -> None:
    st = deployed_state()
    st["instances"][0]["id"] = "inst-401-abc"
    st["fail"] = {"instance get inst-401-abc": "502 bad gateway"}
    res = env.run(st, "apply", "--region", "ewr", "--user-data", env.userdata, "--ssh-pubkey", env.pubkey,
                  "--yes", "--allow-existing-instance")
    assert res.rc != 0
    assert "inst-401-abc" in res.out
    assert "Access Control" not in res.out


def test_access_control_hint_on_a_status_shaped_403(env: Env) -> None:
    st = base_state()
    st["fail"] = {"regions list": '{"error":"IP not allowed","status":403}'}
    assert "Access Control" in env.run(st, "plan", "--region", "ewr").out


# ---- vultr-cli config file ---------------------------------------------------------------


def test_api_key_entry_is_detected_case_insensitively(env: Env) -> None:
    (env.root / ".vultr-cli.yaml").write_text("API-KEY: NOT-THE-ENV-KEY\n", encoding="utf-8")
    res = env.run(base_state(), "inventory")
    assert res.rc != 0
    assert res.calls == []


def test_xdg_config_without_the_home_config_is_refused_with_the_fix(env: Env) -> None:
    cfg = env.root / ".config" / "vultr-cli.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("output: json\n", encoding="utf-8")
    res = env.run(base_state(), "inventory")
    assert res.rc != 0
    assert res.calls == []
    assert "Error Reading in file:" in res.out
    assert ".vultr-cli.yaml" in res.out


def test_config_read_error_on_stdout_is_named(env: Env) -> None:
    st = base_state()
    st["config_error"] = True
    res = env.run(st, "inventory")
    assert res.rc != 0
    assert "Error Reading in file:" in res.out
    assert "empty config file" in res.out


# ---- version window ----------------------------------------------------------------------


@pytest.mark.parametrize("version", ["Vultr-CLI v3.7.9", "Vultr-CLI v3.0.0"])
def test_cli_older_than_3_8_is_refused(env: Env, version: str) -> None:
    st = base_state()
    st["cli_version"] = version
    res = env.run(st, "inventory")
    assert res.rc != 0
    assert res.calls == []
    assert "3.8" in res.out


# ---- redaction of a non-JSON reply -----------------------------------------------------


def test_api_key_in_a_non_json_reply_is_redacted(env: Env) -> None:
    st = base_state()
    st["nonjson"] = {"snapshot list": f"oops key={API_KEY} not json"}
    res = env.run(st, "inventory")
    assert "oops" in res.out
    assert API_KEY not in res.out


# ---- lock file ownership -----------------------------------------------------------------


def test_a_lock_path_that_is_not_a_regular_file_is_refused(env: Env) -> None:
    (env.run_dir / f"vultr-provision-{os.getuid()}.lock").mkdir()
    res = env.run(base_state(), *env.apply_args("--yes"))
    assert res.rc != 0
    assert res.calls == []


# ---- waiting and paging -------------------------------------------------------------------

FAST_WAITS = {
    "VULTR_PROVISION_TEST_MODE": "1",
    "VULTR_PROVISION_POLL_S": "1",
    "VULTR_PROVISION_WAIT_INSTANCE_S": "4",
    "VULTR_PROVISION_WAIT_VOLUME_S": "4",
}


def test_apply_waits_through_pending_instance_and_volume(env: Env) -> None:
    env.extra_env = FAST_WAITS
    st = base_state()
    st["pending_polls"] = 2
    res = env.run(st, *env.apply_args("--yes"))
    assert res.rc == 0, res.out
    assert sum(a.startswith("instance get") for a in res.argvs()) >= 3
    assert sum(a.startswith("block-storage get") for a in res.argvs()) >= 3


def test_instance_wait_times_out_with_guidance(env: Env) -> None:
    env.extra_env = FAST_WAITS
    st = base_state()
    st["pending_polls"] = 1000
    res = env.run(st, *env.apply_args("--yes"))
    assert res.rc != 0
    assert "timed out after 4s waiting for instance" in res.out
    assert "--allow-existing-instance" in res.out
    assert not res.called("block-storage create")


def test_volume_wait_times_out_and_says_it_can_be_resumed(env: Env) -> None:
    env.extra_env = FAST_WAITS
    st = deployed_state()
    st["blocks"][0]["attached_to_instance"] = ""
    st["blocks"][0]["status"] = "pending"
    st["pending"] = {"blk-1": 1000}
    res = env.run(st, *env.apply_args("--yes", "--allow-existing-instance", "--reuse-volume"))
    assert res.rc != 0
    assert "timed out after 4s waiting for volume" in res.out
    assert "--reuse-volume" in res.out


def test_wait_overrides_are_ignored_outside_test_mode(env: Env) -> None:
    env.extra_env = {"VULTR_PROVISION_POLL_S": "1", "VULTR_PROVISION_WAIT_INSTANCE_S": "1"}
    st = base_state()
    st["pending_polls"] = 1
    res = env.run(st, *env.apply_args("--yes"))  # a 1 s timeout would fail; 10 s polls pass
    assert res.rc == 0, res.out


def test_wait_override_must_be_a_bounded_whole_number(env: Env) -> None:
    env.extra_env = {"VULTR_PROVISION_TEST_MODE": "1", "VULTR_PROVISION_POLL_S": "0"}
    res = env.run(base_state(), "inventory")
    assert res.rc == 64
    assert res.calls == []


@pytest.mark.parametrize("key", ["regions", "instances"])
def test_more_than_one_page_aborts(env: Env, key: str) -> None:
    st = base_state()
    st["paged"] = [key]
    args = ["plan", "--region", "ewr"] if key == "regions" else ["inventory"]
    res = env.run(st, *args)
    assert res.rc != 0
    assert ("more than 500 entries" if key == "regions" else "more than one page") in res.out

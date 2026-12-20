"""Behavioural tests for deploy/scripts/vultr-provision.sh against a fake vultr-cli.

The fake (fake_vultr_cli.py) is put first on PATH, serves canned JSON from a per-test
state file, applies creates to that state, and logs every call. The JSON shapes are
assumed, not captured from a real account. No test reaches the network.
"""

from __future__ import annotations

import base64
import copy
import json
import os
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

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required by the script")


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
            "os": "AlmaLinux 10 x64",
            "status": "active",
            "power_status": "running",
            "main_ip": "203.0.113.10",
            "v6_main_ip": "",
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
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        self.calls_path.write_text("", encoding="utf-8")
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "FAKE_VULTR_STATE": str(self.state_path),
            "FAKE_VULTR_CALLS": str(self.calls_path),
        }
        if api_key is not None:
            env["VULTR_API_KEY"] = api_key
        proc = subprocess.run(
            ["bash", str(SCRIPT), *map(str, args)],
            env=env,
            stdin=subprocess.DEVNULL,  # never a terminal
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        calls = [json.loads(line) for line in self.calls_path.read_text().splitlines() if line]
        return Result(proc.returncode, proc.stdout + proc.stderr, calls, json.loads(self.state_path.read_text()))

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
    assert not res.called("instance create")
    assert not res.called("block-storage create")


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
        pytest.param(
            "instance_missing",
            marks=pytest.mark.xfail(
                strict=True,
                reason="script bug: verify returns before the VFAILS check when no msj-host "
                "instance exists, so it prints FAIL but exits 0",
            ),
        ),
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

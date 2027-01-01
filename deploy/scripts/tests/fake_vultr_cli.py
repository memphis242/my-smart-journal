#!/usr/bin/env python3
"""A fake `vultr-cli` for testing deploy/scripts/vultr-provision.sh.

State lives in the JSON file named by FAKE_VULTR_STATE (read and rewritten on every call).
Every call appends one JSON line (argv, and whether VULTR_API_KEY was in the environment,
never its value) to the file named by FAKE_VULTR_CALLS.

SHAPES: the JSON follows the printers of vultr-cli v3.8.0 (cmd/*/printer.go): list replies
carry their array under a per-resource key plus a `meta` paging object (the ssh-key listing
names it `Meta`), an empty list is `null` (Go nil slice), and `regions availability` nests
the array as {"available_plans": {"available_plans": [...]}}.

State keys, all optional:
  "fail"            argv prefix (after `--output json`) -> stderr text; a matching call exits 1.
  "nonjson"         argv prefix -> stdout text printed with exit 0.
  "drop_key"        argv prefix -> top-level JSON key removed from that call's reply.
  "availability_flat" true: `regions availability` replies {"available_plans": [...]}.
  "cli_version"     text printed by `vultr-cli version` (default "Vultr-CLI v3.8.0").
  "create_dup"      list of resource kinds ("instance", "ssh-key", "firewall-group", "block")
                    whose create adds a second record with the same name.
  "create_then_fail" true: `instance create` records the instance, then exits 1.
  "pending_polls"   N: an instance or volume created by this fake reports "pending" (instance
                    also main_ip 0.0.0.0) for its first N `get` calls, then "active".
  "paged"           list of `listing` keys whose `meta.links.next` is non-empty.
  "config_error"    true: every call except `version` first prints "Error Reading in file: ..."
                    on stdout, as vultr-cli 3.8.0 does without ~/.vultr-cli.yaml.
`version` is not logged: the script runs it before any account call.
"""

from __future__ import annotations

import base64
import json
import os
import sys
from typing import Any

state_path = os.environ["FAKE_VULTR_STATE"]
calls_path = os.environ["FAKE_VULTR_CALLS"]
argv = sys.argv[1:]
if argv[:2] == ["--output", "json"]:
    argv = argv[2:]

if argv[:1] == ["version"]:
    with open(state_path, encoding="utf-8") as fh:
        print(json.load(fh).get("cli_version", "Vultr-CLI v3.8.0"))
    sys.exit(0)

with open(calls_path, "a", encoding="utf-8") as calls:
    calls.write(json.dumps({"argv": argv, "key_in_env": bool(os.environ.get("VULTR_API_KEY"))}) + "\n")

with open(state_path, encoding="utf-8") as fh:
    st: dict[str, Any] = json.load(fh)

line = " ".join(argv)
for prefix, text in st.get("fail", {}).items():
    if line.startswith(prefix):
        sys.stderr.write(text)
        sys.exit(1)
for prefix, text in st.get("nonjson", {}).items():
    if line.startswith(prefix):
        sys.stdout.write(text)
        sys.exit(0)


def opt(name: str) -> str | None:
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def new_id(prefix: str) -> str:
    st["counter"] = st.get("counter", 0) + 1
    return f"{prefix}-{st['counter']:04d}"


def listing(key: str, items: list[Any]) -> dict[str, Any]:
    meta_key = "Meta" if key == "ssh_keys" else "meta"
    nxt = "cursor-2" if key in st.get("paged", []) else ""
    return {key: items or None, meta_key: {"total": len(items), "links": {"next": nxt, "prev": ""}}}


def pending(ident: str) -> bool:
    """True while <ident> is still in its pending phase; each call uses up one poll."""
    left = st.setdefault("pending", {}).get(ident, 0)
    if left > 0:
        st["pending"][ident] = left - 1
        return True
    return False


def out(doc: Any) -> None:
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    if st.get("config_error"):
        sys.stdout.write("Error Reading in file: /home/fake/.vultr-cli.yaml\n")
    for prefix, key in st.get("drop_key", {}).items():
        if line.startswith(prefix) and isinstance(doc, dict):
            doc.pop(key, None)
    sys.stdout.write(json.dumps(doc))
    sys.exit(0)


def find(items: list[dict[str, Any]], ident: str) -> dict[str, Any]:
    for it in items:
        if it["id"] == ident:
            return it
    sys.stderr.write(f"fake vultr-cli: no such id {ident}\n")
    sys.exit(1)


cmd = argv[0] if argv else ""
sub = argv[1] if len(argv) > 1 else ""
pos = [a for a in argv[2:] if not a.startswith("--")]

if cmd == "regions" and sub == "list":
    out(listing("regions", st["regions"]))
elif cmd == "regions" and sub == "availability":
    plans = st["availability"].get(argv[2], []) or None
    out({"available_plans": plans if st.get("availability_flat") else {"available_plans": plans}})
elif cmd == "plans" and sub == "list":
    out(listing("plans", st["plans"]))
elif cmd == "os" and sub == "list":
    out(listing("os", st["os"]))
elif cmd == "ssh-key" and sub == "list":
    out(listing("ssh_keys", st["ssh_keys"]))
elif cmd == "ssh-key" and sub == "create":
    key = {"id": new_id("key"), "name": opt("--name"), "ssh_key": opt("--key")}
    st["ssh_keys"].append(key)
    if "ssh-key" in st.get("create_dup", []):
        st["ssh_keys"].append({**key, "id": new_id("key")})
    out({"ssh_key": key})
elif cmd == "firewall" and sub == "group" and argv[2] == "list":
    out(listing("firewall_groups", st["firewall_groups"]))
elif cmd == "firewall" and sub == "group" and argv[2] == "create":
    grp = {"id": new_id("fwg"), "description": opt("--description"), "rule_count": 0, "instance_count": 0}
    st["firewall_groups"].append(grp)
    st["rules"][grp["id"]] = []
    if "firewall-group" in st.get("create_dup", []):
        st["firewall_groups"].append({**grp, "id": new_id("fwg")})
    out({"firewall_group": grp})
elif cmd == "firewall" and sub == "rule" and argv[2] == "list":
    out(listing("firewall_rules", st["rules"].get(argv[3], [])))
elif cmd == "firewall" and sub == "rule" and argv[2] == "create":
    rule = {
        "id": 1000 + len(st["rules"][argv[3]]),
        "ip_type": opt("--ip-type"),
        "protocol": opt("--protocol"),
        "port": opt("--port"),
        "subnet": opt("--subnet"),
        "subnet_size": int(opt("--size") or 0),
        "action": "accept",
        "notes": opt("--notes"),
    }
    st["rules"][argv[3]].append(rule)
    out({"firewall_rule": rule})
elif cmd == "instance" and sub == "list":
    out(listing("instances", st["instances"]))
elif cmd == "instance" and sub == "create":
    flags = [(opt(f"--{n}") or "").lower() for n in ("auto-backup", "ipv6")]
    inst = {
        "id": new_id("inst"),
        "label": opt("--label"),
        "region": opt("--region"),
        "plan": opt("--plan"),
        # Instance records spell the image "Alma Linux"; the /os list says "AlmaLinux".
        "os": next((o["name"] for o in st["os"] if o["id"] == int(opt("--os") or 0)), "unknown").replace("AlmaLinux", "Alma Linux"),
        "status": "active",
        "power_status": "running",
        "main_ip": "203.0.113.10",
        "v6_main_ip": "2001:db8::10" if flags[1] == "true" else "",
        "internal_ip": "",
        "features": (["auto_backups"] if flags[0] == "true" else []) + (["ipv6"] if flags[1] == "true" else []),
        "firewall_group_id": opt("--firewall-group"),
        "user_data": base64.b64encode((opt("--userdata") or "").encode()).decode(),
    }
    st["instances"].append(inst)
    st.setdefault("pending", {})[inst["id"]] = st.get("pending_polls", 0)
    if "instance" in st.get("create_dup", []):
        st["instances"].append({**inst, "id": new_id("inst")})
    if st.get("create_then_fail"):
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        sys.stderr.write("500 internal server error\n")
        sys.exit(1)
    out({"instance": {**inst, "default_password": "FAKE-ROOT-PASSWORD-0000"}})
elif cmd == "instance" and sub == "get":
    found = find(st["instances"], argv[2])
    if pending(found["id"]):
        found = {**found, "status": "pending", "main_ip": "0.0.0.0"}
    out({"instance": found})
elif cmd == "instance" and sub == "user-data":
    out({"user_data": {"data": find(st["instances"], argv[3])["user_data"]}})
elif cmd == "block-storage" and sub == "list":
    out(listing("blocks", st["blocks"]))
elif cmd == "block-storage" and sub == "create":
    blk = {
        "id": new_id("blk"),
        "label": opt("--label"),
        "region": opt("--region"),
        "size_gb": int(opt("--size") or 0),
        "block_type": opt("--block-type"),
        "status": "active",
        "attached_to_instance": "",
    }
    st["blocks"].append(blk)
    st.setdefault("pending", {})[blk["id"]] = st.get("pending_polls", 0)
    if "block" in st.get("create_dup", []):
        st["blocks"].append({**blk, "id": new_id("blk")})
    out({"block": blk})
elif cmd == "block-storage" and sub == "get":
    found = find(st["blocks"], argv[2])
    if pending(found["id"]):
        found = {**found, "status": "pending"}
    out({"block": found})
elif cmd == "block-storage" and sub == "attach":
    find(st["blocks"], pos[0])["attached_to_instance"] = opt("--instance")
    out({})
elif cmd == "snapshot" and sub == "list":
    out(listing("snapshots", st["snapshots"]))
elif cmd == "backups" and sub == "list":
    out(listing("backups", st["backups"]))
elif cmd == "reserved-ip" and sub == "list":
    out(listing("reserved_ips", st["reserved_ips"]))
else:
    sys.stderr.write(f"fake vultr-cli: unsupported call: {line}\n")
    sys.exit(2)

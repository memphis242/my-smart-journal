#!/usr/bin/env python3
"""Validate endpoint.toml and render or apply the RunPod REST v2 endpoint update.

Dry run is the default: the script prints the PATCH request it would send and touches nothing.
``--apply`` sends it and needs RUNPOD_API_KEY in the environment.

    endpoint.py --validate-only
    endpoint.py --print-repository | --role ROLE --print-expected-model
    endpoint.py --role staging --endpoint-id ID --image-tag TAG            # dry run
    RUNPOD_API_KEY=... endpoint.py --role staging --endpoint-id ID --image-tag TAG --apply

Exit status: 0 success, 1 the RunPod API call failed, 2 invalid configuration or usage.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
import sys
import tomllib
from typing import Any
import urllib.error
import urllib.request

API_BASE = "https://api.runpod.io/v2"
DEFAULT_CONFIG = Path(__file__).resolve().parent / "endpoint.toml"
ROLES = ("staging", "production")
REQUEST_TIMEOUT_S = 60.0
_FIELD_LIMIT = 300
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.IGNORECASE)
_SECRET_REFERENCE = re.compile(r"\{\{\s*RUNPOD_SECRET_[A-Za-z0-9_]+\s*\}\}")
_ENDPOINT_ID = re.compile(r"[A-Za-z0-9_-]{3,64}")
_IMAGE_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_REPOSITORY = re.compile(r"[a-z0-9.-]+(:[0-9]+)?(/[a-z0-9._-]+)+")
_POOL = re.compile(r"[A-Z0-9_]+")
_CUDA = re.compile(r"\d+\.\d+")
_ID = re.compile(r"[A-Za-z0-9_-]+")
_FLASHBOOT = ("OFF", "FLASHBOOT", "PRIORITY_FLASHBOOT")
_SCALING = ("QUEUE_DELAY", "REQUEST_COUNT")
_TOP_LEVEL = {"image", "env", "gpu", "storage", "workers", "scaling", "flashboot",
              "execution_timeout_ms", "container_disk_gb", "role"}


class ConfigError(Exception):
    """The configuration or command line is invalid; the message names the field."""


class ApiError(Exception):
    """The RunPod API rejected or failed the request; the message is safe to print."""


def _table(data: Mapping[str, Any], name: str, *, required: bool = False) -> Mapping[str, Any]:
    value = data.get(name)
    if value is None:
        if required:
            raise ConfigError(f"[{name}] is required")
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table")
    return value


def _unknown(table: Mapping[str, Any], allowed: set[str], where: str) -> None:
    extra = sorted(set(table) - allowed)
    if extra:
        raise ConfigError(f"{where}: unknown field(s) {', '.join(extra)}; allowed: {', '.join(sorted(allowed))}")


def _int(table: Mapping[str, Any], key: str, where: str, *, minimum: int, maximum: int | None = None) -> int | None:
    if key not in table:
        return None
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or (
            maximum is not None and value > maximum):
        bound = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ConfigError(f"{where}.{key} must be an integer {bound}, got {value!r}")
    return value


def _string(table: Mapping[str, Any], key: str, where: str, pattern: re.Pattern[str]) -> str | None:
    if key not in table:
        return None
    value = table[key]
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ConfigError(f"{where}.{key} has an invalid value {value!r}; expected pattern {pattern.pattern}")
    return value


def _string_list(table: Mapping[str, Any], key: str, where: str, pattern: re.Pattern[str]) -> list[str] | None:
    if key not in table:
        return None
    value = table[key]
    if not isinstance(value, list) or not value or len(set(map(str, value))) != len(value):
        raise ConfigError(f"{where}.{key} must be a non-empty list of unique strings, got {value!r}")
    for item in value:
        if not isinstance(item, str) or not pattern.fullmatch(item):
            raise ConfigError(f"{where}.{key} has an invalid entry {item!r}; expected pattern {pattern.pattern}")
    return list(value)


def _check_env(env: Mapping[str, Any], where: str) -> dict[str, str]:
    checked: dict[str, str] = {}
    for name, value in env.items():
        if not _ENV_NAME.fullmatch(name):
            raise ConfigError(f"{where}.{name}: not a valid environment variable name")
        if name.startswith("RUNPOD_") and not _SECRET_REFERENCE.fullmatch(str(value)):
            raise ConfigError(f"{where}.{name}: names starting with RUNPOD_ are reserved by the platform")
        if not isinstance(value, str):
            raise ConfigError(f"{where}.{name} must be a string (quote numbers and booleans), got {value!r}")
        if _SECRET_NAME.search(name) and not _SECRET_REFERENCE.fullmatch(value):
            raise ConfigError(
                f"{where}.{name} looks like a secret but is not a RunPod secret reference. This file is "
                "public: create the value as a RunPod secret and reference it as \"{{ RUNPOD_SECRET_<name> }}\"."
            )
        checked[name] = value
    return checked


def validate(config: Mapping[str, Any], role: str | None = None) -> dict[str, Any]:
    """Return the effective, validated configuration for ``role`` (or the base when None)."""
    _unknown(config, _TOP_LEVEL, "config")
    if role is not None and role not in ROLES:
        raise ConfigError(f"role must be one of {', '.join(ROLES)}, got {role!r}")
    image = _table(config, "image", required=True)
    _unknown(image, {"repository", "registry"}, "[image]")
    repository = _string(image, "repository", "[image]", _REPOSITORY)
    if repository is None:
        raise ConfigError("[image].repository is required")
    if repository != repository.lower():
        raise ConfigError(f"[image].repository must be lowercase, got {repository!r}")
    registry = _string(image, "registry", "[image]", _ID)

    roles = _table(config, "role")
    _unknown(roles, set(ROLES), "[role]")
    for name, override in roles.items():
        if not isinstance(override, dict):
            raise ConfigError(f"[role.{name}] must be a table")
        _unknown(override, {"env", "workers"}, f"[role.{name}]")
        _check_env(_table(override, "env"), f"[role.{name}.env]")

    env = dict(_table(config, "env", required=True))
    workers = dict(_table(config, "workers", required=True))
    if role is not None and role in roles:
        env.update(_table(roles[role], "env"))
        workers.update(_table(roles[role], "workers"))
    env = _check_env(env, "[env]")
    if not (env.get("LLAMA_ARG_HF_REPO") or env.get("LLAMA_ARG_MODEL") or env.get("LLAMA_SERVER_CMD_ARGS")):
        raise ConfigError("[env] must name a model: set LLAMA_ARG_HF_REPO (and LLAMA_HF_QUANT), LLAMA_ARG_MODEL "
                          "or LLAMA_SERVER_CMD_ARGS")
    for name in ("LLAMA_ARG_CTX_SIZE", "LLAMA_ARG_N_GPU_LAYERS", "LLAMA_ARG_BATCH", "LLAMA_ARG_UBATCH",
                 "LLAMA_ARG_N_PARALLEL", "LLAMA_ARG_N_CPU_MOE", "MAX_CONCURRENCY"):
        if name in env and not re.fullmatch(r"\d+", env[name]):
            raise ConfigError(f"[env].{name} must be a non-negative integer string, got {env[name]!r}")

    gpu = _table(config, "gpu", required=True)
    _unknown(gpu, {"pools", "min_cuda_version", "count"}, "[gpu]")
    pools = _string_list(gpu, "pools", "[gpu]", _POOL)
    if pools is None:
        raise ConfigError("[gpu].pools is required")
    min_cuda = _string(gpu, "min_cuda_version", "[gpu]", _CUDA)
    count = _int(gpu, "count", "[gpu]", minimum=1, maximum=8)

    storage = _table(config, "storage")
    _unknown(storage, {"network_volume_id", "data_center_ids"}, "[storage]")
    volume = _string(storage, "network_volume_id", "[storage]", _ID)
    data_centers = _string_list(storage, "data_center_ids", "[storage]", re.compile(r"[A-Z0-9-]+"))

    _unknown(workers, {"min", "max", "idle_timeout_s", "init_timeout_s"}, "[workers]")
    workers_min = _int(workers, "min", "[workers]", minimum=0)
    workers_max = _int(workers, "max", "[workers]", minimum=0)
    if workers_min is None or workers_max is None:
        raise ConfigError("[workers].min and [workers].max are required")
    if workers_min > workers_max:
        raise ConfigError(f"[workers].min ({workers_min}) must not exceed [workers].max ({workers_max})")
    idle = _int(workers, "idle_timeout_s", "[workers]", minimum=1, maximum=3600)
    init = _int(workers, "init_timeout_s", "[workers]", minimum=60, maximum=14400)

    scaling = _table(config, "scaling")
    _unknown(scaling, {"type", "queue_delay_s", "request_count"}, "[scaling]")
    scaling_type = scaling.get("type")
    if scaling and scaling_type not in _SCALING:
        raise ConfigError(f"[scaling].type must be one of {', '.join(_SCALING)}, got {scaling_type!r}")
    queue_delay = scaling.get("queue_delay_s")
    request_count = _int(scaling, "request_count", "[scaling]", minimum=1)
    if scaling_type == "QUEUE_DELAY" and (isinstance(queue_delay, bool) or not isinstance(queue_delay, (int, float))
                                          or queue_delay < 0.5 or request_count is not None):
        raise ConfigError("[scaling] QUEUE_DELAY needs queue_delay_s >= 0.5 and no request_count")
    if scaling_type == "REQUEST_COUNT" and (request_count is None or queue_delay is not None):
        raise ConfigError("[scaling] REQUEST_COUNT needs request_count >= 1 and no queue_delay_s")

    flashboot = config.get("flashboot")
    if flashboot is not None and flashboot not in _FLASHBOOT:
        raise ConfigError(f"flashboot must be one of {', '.join(_FLASHBOOT)}, got {flashboot!r}")
    timeout_ms = _int(config, "execution_timeout_ms", "config", minimum=1000)
    disk = _int(config, "container_disk_gb", "config", minimum=1)

    return {
        "repository": repository, "registry": registry, "env": env, "pools": pools, "min_cuda": min_cuda,
        "count": count, "volume": volume, "data_centers": data_centers, "workers_min": workers_min,
        "workers_max": workers_max, "idle": idle, "init": init, "scaling_type": scaling_type,
        "queue_delay": queue_delay, "request_count": request_count, "flashboot": flashboot,
        "timeout_ms": timeout_ms, "disk": disk,
    }


def render(config: Mapping[str, Any], role: str, image_tag: str) -> dict[str, Any]:
    """Return the JSON body of ``PATCH /v2/serverless/{id}`` for ``role`` and ``image_tag``."""
    if not _IMAGE_TAG.fullmatch(image_tag):
        raise ConfigError(f"--image-tag {image_tag!r} is not a valid image tag")
    v = validate(config, role)
    env = {**v["env"], "MSJ_IMAGE_TAG": image_tag}
    gpu: dict[str, Any] = {"pools": v["pools"]}
    if v["min_cuda"] is not None:
        gpu["minCudaVersion"] = v["min_cuda"]
    if v["count"] is not None:
        gpu["count"] = v["count"]
    workers: dict[str, Any] = {"min": v["workers_min"], "max": v["workers_max"]}
    if v["idle"] is not None:
        workers["idleTimeout"] = v["idle"]
    if v["init"] is not None:
        workers["initTimeout"] = v["init"]
    body: dict[str, Any] = {"image": f"{v['repository']}:{image_tag}", "env": env, "gpu": gpu, "workers": workers}
    if v["registry"] is not None:
        body["registry"] = v["registry"]
    if v["volume"] is not None:
        body["mounts"] = {"network": [{"volumeId": v["volume"]}]}
    if v["data_centers"] is not None:
        body["dataCenterIds"] = v["data_centers"]
    if v["scaling_type"] == "QUEUE_DELAY":
        body["scaling"] = {"type": "QUEUE_DELAY", "queueDelay": v["queue_delay"]}
    elif v["scaling_type"] == "REQUEST_COUNT":
        body["scaling"] = {"type": "REQUEST_COUNT", "requestCount": v["request_count"]}
    if v["flashboot"] is not None:
        body["flashboot"] = v["flashboot"]
    if v["timeout_ms"] is not None:
        body["timeout"] = v["timeout_ms"]
    if v["disk"] is not None:
        body["disk"] = v["disk"]
    return body


def expected_model(config: Mapping[str, Any], role: str) -> str:
    """The model name llama-server reports for ``role``: the alias, else ``repo[:quant]``."""
    env = validate(config, role)["env"]
    if env.get("LLAMA_ARG_ALIAS"):
        return str(env["LLAMA_ARG_ALIAS"])
    repo = env.get("LLAMA_ARG_HF_REPO", "")
    if not repo:
        raise ConfigError("the expected model name is only known when [env].LLAMA_ARG_HF_REPO or "
                          "LLAMA_ARG_ALIAS is set")
    quant = env.get("LLAMA_HF_QUANT", "")
    if quant and ":" not in repo and not env.get("LLAMA_ARG_HF_FILE") and not quant.endswith(".gguf"):
        return f"{repo}:{quant}"
    return str(repo)


def load(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or type(exc).__name__}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from None


def _clean(value: object) -> str:
    return "".join(ch for ch in str(value) if ch.isprintable())[:_FIELD_LIMIT]


def describe_http_error(status: int, endpoint_id: str, body: bytes, retry_after: str | None = None) -> str:
    """A safe, actionable message for a failed update; only whitelisted problem fields are shown."""
    fields: dict[str, str] = {}
    errors: list[str] = []
    try:
        parsed = json.loads(body[:8192])
    except (ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict):
        for name in ("code", "title", "detail"):
            if isinstance(parsed.get(name), str) and _clean(parsed[name]):
                fields[name] = _clean(parsed[name])
        if isinstance(parsed.get("errors"), list):
            errors = [_clean(item) for item in parsed["errors"][:5] if isinstance(item, str)]
    guidance = {
        400: "The update was rejected as invalid; the provider detail names the field. Fix endpoint.toml.",
        401: "RUNPOD_API_KEY was rejected; check the key is valid and unexpired.",
        403: "RUNPOD_API_KEY lacks permission; it needs the serverless:write scope.",
        404: "Endpoint not found; check the endpoint id (the RUNPOD_*_ENDPOINT_ID repository variable).",
        409: "The update conflicts with the account state (for example a FlashBoot or GPU quota); "
             "retrying unchanged will not help.",
        413: "The update body was too large.",
        422: "The update is well-formed but unprocessable; the provider detail names the field.",
        429: "Rate limited by RunPod" + (f"; retry after {_clean(retry_after)} s." if retry_after else "; retry later."),
    }.get(status, "RunPod-side error; retry later." if status >= 500 else "Unexpected response.")
    parts = [f"PATCH {API_BASE}/serverless/{endpoint_id} returned HTTP {status}. {guidance}"]
    for name in ("code", "title", "detail"):
        if name in fields:
            parts.append(f"provider {name}: {fields[name]}")
    if errors:
        parts.append("provider errors: " + "; ".join(errors))
    return " ".join(parts)


def apply(endpoint_id: str, body: Mapping[str, Any], api_key: str) -> dict[str, Any]:
    """Send the update; return a summary of the endpoint RunPod reports back."""
    request = urllib.request.Request(
        f"{API_BASE}/serverless/{endpoint_id}",
        data=json.dumps(body).encode("utf-8"),
        method="PATCH",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
            payload = json.loads(response.read(1 << 20))
    except urllib.error.HTTPError as exc:
        raise ApiError(describe_http_error(exc.code, endpoint_id, exc.read(8192), exc.headers.get("Retry-After"))) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ApiError(f"PATCH {API_BASE}/serverless/{endpoint_id} failed before a response ({type(reason).__name__}); "
                       "check connectivity to api.runpod.io and retry.") from None
    except ValueError:
        raise ApiError(f"PATCH {API_BASE}/serverless/{endpoint_id} returned a non-JSON success response; "
                       "check the endpoint in the RunPod console.") from None
    if not isinstance(payload, dict):
        raise ApiError(f"PATCH {API_BASE}/serverless/{endpoint_id} returned an unexpected success body; "
                       "check the endpoint in the RunPod console.")
    workers = payload.get("workers") if isinstance(payload.get("workers"), dict) else {}
    return {"id": _clean(payload.get("id", endpoint_id)), "image": _clean(payload.get("image", "")),
            "version": payload.get("version"), "workers": workers}


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="endpoint config (default: endpoint.toml)")
    parser.add_argument("--validate-only", action="store_true", help="validate the config for every role and exit")
    parser.add_argument("--print-repository", action="store_true", help="print [image].repository and exit")
    parser.add_argument("--print-expected-model", action="store_true",
                        help="print the model name the worker will report for --role and exit")
    parser.add_argument("--role", choices=ROLES, help="which endpoint role to render")
    parser.add_argument("--endpoint-id", default=os.environ.get("RUNPOD_ENDPOINT_ID", ""),
                        help="endpoint to update (default: $RUNPOD_ENDPOINT_ID)")
    parser.add_argument("--image-tag", help="tag of the image to deploy")
    parser.add_argument("--apply", action="store_true", help="send the update (needs RUNPOD_API_KEY); default is a dry run")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    config = load(args.config)
    if args.validate_only or args.print_repository:
        validated = [validate(config, None), *(validate(config, role) for role in ROLES)]
        if args.print_repository:
            print(validated[0]["repository"])
        else:
            print(f"{args.config}: valid for roles {', '.join(ROLES)}")
        return 0
    if args.print_expected_model:
        if not args.role:
            raise ConfigError("--print-expected-model needs --role")
        print(expected_model(config, args.role))
        return 0
    if not (args.role and args.image_tag):
        raise ConfigError("--role and --image-tag are required (or use --validate-only)")
    if not _ENDPOINT_ID.fullmatch(args.endpoint_id):
        raise ConfigError("an endpoint id is required: pass --endpoint-id or set RUNPOD_ENDPOINT_ID "
                          f"(got {_clean(args.endpoint_id)!r})")
    body = render(config, args.role, args.image_tag)
    print(f"{'APPLY' if args.apply else 'DRY RUN'}: PATCH {API_BASE}/serverless/{args.endpoint_id} (role {args.role})")
    print(json.dumps(body, indent=2, sort_keys=True))
    if not args.apply:
        print("dry run only: nothing was sent; add --apply (with RUNPOD_API_KEY set) to update the endpoint")
        return 0
    api_key = os.environ.get("RUNPOD_API_KEY", "")
    if not api_key:
        raise ConfigError("--apply needs RUNPOD_API_KEY in the environment (it is never read from a file or flag)")
    summary = apply(args.endpoint_id, body, api_key)
    print(f"applied: endpoint {summary['id']} now reports image {summary['image']!r}, "
          f"version {summary['version']}, workers {json.dumps(summary['workers'], sort_keys=True)}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except ConfigError as exc:
        print(f"endpoint.py: invalid configuration or usage: {exc}", file=sys.stderr)
        return 2
    except ApiError as exc:
        print(f"endpoint.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

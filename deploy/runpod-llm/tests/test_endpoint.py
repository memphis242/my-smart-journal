"""endpoint.py: config validation, payload rendering and failure messages."""

import copy
import json
from pathlib import Path
import tomllib
from typing import Any, Self
import urllib.request

import pytest

import endpoint

CONFIG_PATH = Path(endpoint.__file__).resolve().parent / "endpoint.toml"


@pytest.fixture
def config() -> dict[str, Any]:
    return copy.deepcopy(tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8")))


def test_checked_in_config_is_valid_for_every_role(config: dict[str, Any]) -> None:
    for role in (None, *endpoint.ROLES):
        endpoint.validate(config, role)


def test_render_matches_the_documented_update_shape(config: dict[str, Any]) -> None:
    body = endpoint.render(config, "staging", "b1-abc1234")
    assert body["image"].endswith("/msj-runpod-llm:b1-abc1234")
    assert body["gpu"]["pools"] == config["gpu"]["pools"]
    assert body["gpu"]["minCudaVersion"] == "12.8"
    assert body["mounts"] == {"network": [{"volumeId": config["storage"]["network_volume_id"]}]}
    assert body["env"]["MSJ_IMAGE_TAG"] == "b1-abc1234"
    assert body["env"]["LLAMA_ARG_HF_REPO"] == config["env"]["LLAMA_ARG_HF_REPO"]
    assert set(body["workers"]) == {"min", "max"}
    json.dumps(body)


def test_unset_optional_fields_are_not_sent(config: dict[str, Any]) -> None:
    body = endpoint.render(config, "production", "t1")
    for absent in ("scaling", "flashboot", "timeout", "disk", "registry"):
        assert absent not in body


def test_optional_fields_are_rendered(config: dict[str, Any]) -> None:
    config["scaling"] = {"type": "QUEUE_DELAY", "queue_delay_s": 4}
    config["flashboot"] = "FLASHBOOT"
    config["execution_timeout_ms"] = 600000
    config["workers"].update(idle_timeout_s=5, init_timeout_s=1800)
    body = endpoint.render(config, "production", "t1")
    assert body["scaling"] == {"type": "QUEUE_DELAY", "queueDelay": 4}
    assert body["flashboot"] == "FLASHBOOT"
    assert body["timeout"] == 600000
    assert body["workers"] == {"min": 0, "max": 1, "idleTimeout": 5, "initTimeout": 1800}


def test_role_override_replaces_env_and_workers(config: dict[str, Any]) -> None:
    config["role"] = {"staging": {"workers": {"max": 3}, "env": {"LLAMA_ARG_CTX_SIZE": "8192"}}}
    staging = endpoint.render(config, "staging", "t1")
    production = endpoint.render(config, "production", "t1")
    assert staging["workers"]["max"] == 3 and staging["env"]["LLAMA_ARG_CTX_SIZE"] == "8192"
    assert production["workers"]["max"] == 1 and production["env"]["LLAMA_ARG_CTX_SIZE"] == "16384"


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda c: c["env"].update(HF_TOKEN="hf_realvalue"), "looks like a secret"),
        (lambda c: c["env"].update(LLAMA_ARG_CTX_SIZE=16384), "must be a string"),
        (lambda c: c["env"].update(LLAMA_ARG_CTX_SIZE="big"), "non-negative integer"),
        (lambda c: c["env"].update(RUNPOD_X="1"), "reserved"),
        (lambda c: c["env"].update({"BAD NAME": "1"}), "valid environment variable name"),
        (lambda c: c["env"].pop("LLAMA_ARG_HF_REPO"), "must name a model"),
        (lambda c: c["gpu"].update(pools=[]), "[gpu].pools"),
        (lambda c: c["gpu"].update(min_cuda_version="12"), "min_cuda_version"),
        (lambda c: c["workers"].update(min=2, max=1), "must not exceed"),
        (lambda c: c["workers"].update(max=True), "[workers].max"),
        (lambda c: c["workers"].update(init_timeout_s=5), "init_timeout_s"),
        (lambda c: c["scaling"].update(type="NOPE") if "scaling" in c else c.update(scaling={"type": "NOPE"}), "[scaling].type"),
        (lambda c: c.update(flashboot="ON"), "flashboot"),
        (lambda c: c.update(surprise=1), "unknown field"),
        (lambda c: c["image"].update(repository="ghcr.io/Owner/Name"), "[image].repository"),
        (lambda c: c.update(role={"qa": {}}), "unknown field"),
    ],
)
def test_invalid_config_names_the_field(config: dict[str, Any], mutate: Any, fragment: str) -> None:
    mutate(config)
    with pytest.raises(endpoint.ConfigError, match=fragment.replace("[", r"\[").replace("]", r"\]")):
        endpoint.validate(config, "production")


def test_secret_reference_is_allowed(config: dict[str, Any]) -> None:
    config["env"]["HF_TOKEN"] = "{{ RUNPOD_SECRET_hf_token }}"
    assert endpoint.render(config, "staging", "t1")["env"]["HF_TOKEN"].startswith("{{")


def test_bad_tag_and_role_are_rejected(config: dict[str, Any]) -> None:
    with pytest.raises(endpoint.ConfigError, match="image tag"):
        endpoint.render(config, "staging", "bad tag!")
    with pytest.raises(endpoint.ConfigError, match="role"):
        endpoint.validate(config, "qa")


def test_dry_run_is_default_and_needs_no_key(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
    code = endpoint.main(["--role", "staging", "--endpoint-id", "ep123", "--image-tag", "t1"])
    out = capsys.readouterr().out
    assert code == 0 and "DRY RUN" in out and "nothing was sent" in out


def test_apply_without_key_fails_before_any_request(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RUNPOD_API_KEY", raising=False)

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no request may be sent without a key")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    code = endpoint.main(["--role", "staging", "--endpoint-id", "ep123", "--image-tag", "t1", "--apply"])
    assert code == 2 and "RUNPOD_API_KEY" in capsys.readouterr().err


def test_missing_endpoint_id_is_a_usage_error(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUNPOD_ENDPOINT_ID", raising=False)
    assert endpoint.main(["--role", "staging", "--image-tag", "t1"]) == 2
    assert "endpoint id is required" in capsys.readouterr().err


def test_http_errors_are_specific_and_never_echo_unlisted_fields() -> None:
    body = json.dumps({
        "title": "Bad Request", "status": 400, "detail": "gpu.pools: unknown pool",
        "errors": ["$.gpu.pools[0]: invalid"], "debug": "SECRET-LEAK", "code": "X_CODE",
    }).encode()
    message = endpoint.describe_http_error(400, "ep123", body)
    assert "HTTP 400" in message and "ep123" in message and "gpu.pools: unknown pool" in message
    assert "X_CODE" in message and "$.gpu.pools[0]" in message
    assert "SECRET-LEAK" not in message


@pytest.mark.parametrize(
    ("status", "fragment"),
    [(401, "RUNPOD_API_KEY was rejected"), (403, "serverless:write"), (404, "endpoint id"),
     (409, "conflicts"), (429, "retry after 7"), (502, "retry later")],
)
def test_each_status_has_its_own_guidance(status: int, fragment: str) -> None:
    assert fragment in endpoint.describe_http_error(status, "ep123", b"not json", "7")


def test_apply_sends_bearer_patch_and_summarizes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    class Reply:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self, _limit: int) -> bytes:
            return json.dumps({"id": "ep123", "image": "img:t1", "version": 4, "workers": {"min": 0, "max": 1}}).encode()

    def fake_urlopen(request: Any, timeout: float) -> Reply:
        seen.update(method=request.get_method(), url=request.full_url, auth=request.get_header("Authorization"),
                    body=json.loads(request.data), timeout=timeout)
        return Reply()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    summary = endpoint.apply("ep123", {"image": "img:t1"}, "k-test")
    assert seen["method"] == "PATCH" and seen["url"] == "https://api.runpod.io/v2/serverless/ep123"
    assert seen["auth"] == "Bearer k-test" and seen["body"] == {"image": "img:t1"}
    assert summary["version"] == 4 and summary["workers"] == {"min": 0, "max": 1}


def test_expected_model_follows_the_worker_naming(config: dict[str, Any]) -> None:
    assert endpoint.expected_model(config, "staging") == "unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL"
    config["env"]["LLAMA_ARG_ALIAS"] = "journal-llm"
    assert endpoint.expected_model(config, "production") == "journal-llm"

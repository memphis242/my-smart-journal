"""Exercise production routing through SQLite and both HTTP protocols."""

import json
import threading
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from msj import cli
from msj.batch import BatchCoordinator
from msj.cli import _next_nightly
from msj.config import Settings, TaskRoute
from msj.pipeline import Runner
from msj.providers import InferenceProvider, SafeProviderError
from msj.storage import Store


def production(tmp_path: Path) -> Settings:
    path = Path(__file__).resolve().parents[2] / "deploy/config.production.toml"
    config = tomllib.loads(path.read_text())
    assert config["embedding"]["provider"] == "sentence-transformers"
    config["embedding"]["provider"] = "fake"
    return Settings(data_dir=tmp_path, **config)


@pytest.mark.parametrize("manual", [False, True])
def test_voice_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, manual: bool) -> None:
    settings = production(tmp_path)
    store = Store(settings)
    store.migrate()
    _ = store.create_entry(audio=b"synthetic", extension="wav")
    monkeypatch.setenv("HOME_INFERENCE_API_KEY", "mesh")
    monkeypatch.setenv("DEEPINFRA_API_KEY", "cloud")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"] == ("Bearer cloud" if manual else "Bearer mesh")
        assert request.url.host == ("api.deepinfra.com" if manual else "100.64.0.1")
        if len(requests) == 1:
            assert request.url.path == (
                "/v1/inference/openai/whisper-large-v3-turbo"
                if manual
                else "/v1/audio/transcriptions"
            )
            assert (b'name="audio"' if manual else b'name="file"') in request.content
            assert b"synthetic" in request.content
            return httpx.Response(200, json={"text": "Synthetic transcript."})
        assert request.url.path == (
            "/v1/openai/chat/completions" if manual else "/v1/chat/completions"
        )
        body = json.loads(request.content)
        assert "Muse-Glimmer-1.5-30B" in body["model"]
        content = "Synthetic text."
        if "response_format" in body:
            schema = body["response_format"]["json_schema"]["schema"]
            content = json.dumps({name: [] for name in schema["required"]})
        return httpx.Response(
            200, json={"model": body["model"], "choices": [{"message": {"content": content}}]}
        )

    with httpx.Client() as client:
        provider = InferenceProvider(
            settings, client, openai_transport=httpx.MockTransport(respond)
        )
        coordinator = BatchCoordinator(store, Runner(store, settings, provider))
        if manual:
            assert coordinator.request()
            result = coordinator.run_requested()
        else:
            result = coordinator.run_sync("schedule")
    assert result is not None and not result["failed"], store.list_jobs()
    assert all(job["status"] == "done" for job in store.list_jobs())
    assert len(requests) == 7


def test_home_never_substitutes_cloud_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = production(tmp_path)
    monkeypatch.delenv("HOME_INFERENCE_API_KEY", raising=False)
    monkeypatch.setenv("DEEPINFRA_API_KEY", "cloud")
    with httpx.Client() as client:
        provider = InferenceProvider(settings, client)
        with pytest.raises(SafeProviderError, match="HOME_INFERENCE_API_KEY"):
            provider.generate("cleanup", settings.tasks["cleanup"], "test")


def test_custom_deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPINFRA_API_KEY", "cloud")
    settings = production(tmp_path)
    route = TaskRoute(
        provider="deepinfra", base_url="https://api.deepinfra.com/v1", model="deploy_id:custom-123"
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["model"] == route.model
        return httpx.Response(401)

    with httpx.Client() as client:
        provider = InferenceProvider(
            settings, client, openai_transport=httpx.MockTransport(respond)
        )
        with pytest.raises(SafeProviderError, match="DEEPINFRA_API_KEY"):
            provider.generate("cleanup", route, "test")


def test_nightly_boundary() -> None:
    night = datetime(2026, 12, 31, 7, tzinfo=UTC)
    assert _next_nightly(night.timestamp() - 1, 7) == night.timestamp()
    assert _next_nightly(night.timestamp(), 7) == (night + timedelta(days=1)).timestamp()


def test_scheduled_revision_never_reuses_external_producer(tmp_path: Path) -> None:
    settings = production(tmp_path)
    store = Store(settings)
    store.migrate()
    _ = store.create_entry(text="Synthetic source.")
    coordinator = BatchCoordinator(store, Runner(store, settings))
    manual = coordinator.acquire("manual")
    assert manual
    cleanup = store.claim({job["id"] for job in store.list_jobs()}, batch_id=manual)
    assert cleanup and cleanup["_route"].provider == "deepinfra"
    assert store.finish_job(cleanup, "Draft.", "model", "digest", producer_route=cleanup["_route"])
    coordinator.release(manual, {})
    nightly = coordinator.acquire("schedule")
    assert nightly
    review = store.claim({job["id"] for job in store.list_jobs()}, batch_id=nightly)
    assert review and review["_route"].provider == "home"
    assert store.finish_job(
        review, '{"unsupported_claims":["claim"]}', "model", "digest", unsupported_claims=("claim",)
    )
    revision = store.claim({job["id"] for job in store.list_jobs()}, batch_id=nightly)
    assert revision and revision["kind"] == "revise"
    assert revision["_route"] == settings.tasks["cleanup"]
    coordinator.release(nightly, {})


def test_worker_keeps_nightly_slot_after_manual_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = production(tmp_path)
    store = Store(settings)
    store.migrate()
    coordinator = BatchCoordinator(store, Runner(store, settings))
    due = datetime(2026, 12, 31, 7, tzinfo=UTC)
    now = due.timestamp() - 4
    monkeypatch.setattr(cli.time, "time", lambda: now)
    wake = threading.Event()
    ticks = 0

    def tick(delay: float) -> bool:
        nonlocal ticks, now
        ticks += 1
        now += delay
        status = coordinator.status()
        if ticks == 1:
            assert status["batch"]["last_finished_at"] is None
            assert coordinator.request()
        elif ticks == 2:
            assert not status["batch"]["request_pending"]
            assert datetime.fromisoformat(status["worker"]["next_run_at"]) == due
            _ = store.create_entry(text="Synthetic entry.")
        else:
            wake.set()
        return wake.is_set()

    monkeypatch.setattr(wake, "wait", tick)
    monkeypatch.delenv("HOME_INFERENCE_API_KEY", raising=False)
    cli._worker_loop(settings, wake)
    assert datetime.fromisoformat(coordinator.status()["worker"]["next_run_at"]) == due + timedelta(
        days=1
    )
    assert any("HOME_INFERENCE_API_KEY" in (job["last_error"] or "") for job in store.list_jobs())


def test_production_rejects_legacy_config() -> None:
    with pytest.raises(ValueError, match="nightly_hour_utc"):
        Settings(require_home_inference=True)

"""End-to-end API behavior with SQLite and deterministic fake inference."""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from msj.api import EntryCreate, EntryPatch, create_app
from msj.auth import create_token
from msj.batch import BatchCoordinator
from msj.config import TASKS, EmbeddingSettings, Settings, TaskRoute
from msj.pipeline import Runner


@pytest.fixture
def client(tmp_path: Path) -> Iterator[tuple[TestClient, str]]:
    app = create_app(
        Settings(
            data_dir=tmp_path,
            upload_limit_bytes=4,
            embedding=EmbeddingSettings(provider="fake"),
            tasks={kind: TaskRoute(provider="fake") for kind in TASKS},
        )
    )
    token = create_token(app.state.store)
    with TestClient(app) as test_client:
        yield test_client, token


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_text_entry_batch_artifacts_and_search(client: tuple[TestClient, str]) -> None:
    http, token = client
    unauthorized = http.get("/api/v1/entries")
    assert unauthorized.status_code == 401
    assert unauthorized.headers["content-type"].startswith("application/problem+json")

    response = http.post(
        "/api/v1/entries",
        headers=_headers(token),
        json={"text": "I finished Atlas migration on Friday."},
    )
    assert response.status_code == 201
    entry_id = response.json()["id"]
    batch = http.post("/api/v1/batches/run", headers=_headers(token))
    assert batch.status_code == 202
    assert batch.json()["requested"] is True
    store = http.app.state.store
    result = BatchCoordinator(store, Runner(store, store.settings)).run_requested()
    assert result is not None
    state = http.get("/api/v1/queue", headers=_headers(token)).json()
    assert state["batch"]["last_result"]["failed"] == 0

    entry = http.get(f"/api/v1/entries/{entry_id}", headers=_headers(token)).json()
    assert {target: session["status"] for target, session in entry["review_sessions"].items()} == {
        "cleanup": "accepted",
        "summarize": "accepted",
        "extract": "accepted",
    }
    assert all(len(session["history"]) == 1 for session in entry["review_sessions"].values())
    artifacts = {item["kind"]: item for item in entry["artifacts"]}
    assert {"user_text", "cleaned", "summary", "extraction", "review"} <= set(artifacts)
    assert json.loads(artifacts["extraction"]["content"])["projects"] == []
    search = http.get("/api/v1/search", params={"q": "Atlas migration"}, headers=_headers(token))
    assert search.status_code == 200
    events: list[dict[str, Any]] = [json.loads(line) for line in search.text.splitlines()]
    assert [event.get("tier") for event in events[:-1]] == [1, 2, 3, 4, 5]
    assert events[0]["results"][0]["entry_id"] == entry_id
    assert events[-1]["done"] is True


def test_audio_upload_validation_and_size_limit(client: tuple[TestClient, str]) -> None:
    http, token = client
    headers = _headers(token)
    accepted = http.post(
        "/api/v1/entries", headers=headers, files={"file": ("voice.wav", b"1234", "audio/wav")}
    )
    assert accepted.status_code == 201
    assert accepted.json()["source"] == "audio"
    webm = http.post(
        "/api/v1/entries",
        headers=headers,
        files={"file": ("voice.webm", b"x", "audio/webm;codecs=opus")},
    )
    assert webm.status_code == 201
    rejected_type = http.post(
        "/api/v1/entries", headers=headers, files={"file": ("voice.txt", b"x", "text/plain")}
    )
    assert rejected_type.status_code == 415
    too_large = http.post(
        "/api/v1/entries", headers=headers, files={"file": ("voice.wav", b"12345", "audio/wav")}
    )
    assert too_large.status_code == 413


def test_patch_validation_history_delete_and_health(client: tuple[TestClient, str]) -> None:
    http, token = client
    headers = _headers(token)
    assert http.get("/api/v1/health").json() == {"status": "ok"}
    created = http.post(
        "/api/v1/entries", headers=headers, json={"text": "First version", "tags": ["work"]}
    ).json()
    entry_id = created["id"]
    invalid = http.patch(f"/api/v1/entries/{entry_id}", headers=headers, json={"tags": "work"})
    assert invalid.status_code == 422
    revised = http.patch(
        f"/api/v1/entries/{entry_id}",
        headers=headers,
        json={"text": "Second version", "tags": ["work", "journal"]},
    )
    assert revised.status_code == 200
    history = http.get(f"/api/v1/entries/{entry_id}?history=1", headers=headers).json()
    texts = [
        artifact["content"] for artifact in history["artifacts"] if artifact["kind"] == "user_text"
    ]
    assert texts == ["First version", "Second version"]
    deleted = http.delete(f"/api/v1/entries/{entry_id}", headers=headers)
    assert deleted.status_code == 204
    assert http.get(f"/api/v1/entries/{entry_id}", headers=headers).status_code == 404


def test_patch_expected_version_and_metadata_versioning(client: tuple[TestClient, str]) -> None:
    http, token = client
    headers = _headers(token)
    created = http.post(
        "/api/v1/entries", headers=headers, json={"text": "Original", "title": "First"}
    ).json()
    entry_id = created["id"]
    assert created["version"] == 1
    assert created["revision"] == 1

    updated = http.patch(
        f"/api/v1/entries/{entry_id}",
        headers=headers,
        json={"title": "Second", "expected_version": 1},
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    assert updated.json()["revision"] == 1

    stale = http.patch(
        f"/api/v1/entries/{entry_id}",
        headers=headers,
        json={"tags": ["work"], "expected_version": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "ENTRY_CHANGED"
    assert stale.json()["current_version"] == 2
    assert "now version 2" in stale.json()["detail"]

    summaries = http.get("/api/v1/entries", headers=headers).json()["items"]
    assert summaries[0]["version"] == 2
    assert http.get(f"/api/v1/entries/{entry_id}", headers=headers).json()["version"] == 2


def test_patch_expected_version_rejects_boolean(client: tuple[TestClient, str]) -> None:
    http, token = client
    created = http.post("/api/v1/entries", headers=_headers(token), json={"text": "Original"})
    response = http.patch(
        f"/api/v1/entries/{created.json()['id']}",
        headers=_headers(token),
        json={"title": "Changed", "expected_version": True},
    )
    assert response.status_code == 422


def test_concurrent_stale_patch_returns_current_version(client: tuple[TestClient, str]) -> None:
    http, token = client
    headers = _headers(token)
    created = http.post("/api/v1/entries", headers=headers, json={"text": "Original"})
    entry_id = created.json()["id"]

    def update(title: str) -> Any:
        return http.patch(
            f"/api/v1/entries/{entry_id}",
            headers=headers,
            json={"title": title, "expected_version": 1},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(update, ("First", "Second")))

    assert sorted(response.status_code for response in responses) == [200, 409]
    stale = next(response for response in responses if response.status_code == 409)
    assert stale.json()["code"] == "ENTRY_CHANGED"
    assert stale.json()["current_version"] == 2


def test_token_storage_keeps_only_a_keyed_hash(client: tuple[TestClient, str]) -> None:
    http, token = client
    stored_hash = http.app.state.store.token_hash()
    assert stored_hash is not None
    assert token not in stored_hash
    assert stored_hash.startswith("hmac-sha256$")
    assert http.get("/api/v1/jobs", headers=_headers("invalid-token")).status_code == 401


def test_failed_jobs_filter_and_manual_retry(tmp_path: Path) -> None:
    routes = {kind: TaskRoute(provider="fake") for kind in TASKS}
    routes["cleanup"] = TaskRoute(provider="fake", expect_model="expected-real-model")
    app = create_app(Settings(data_dir=tmp_path, tasks=routes, max_attempts=1))
    token = create_token(app.state.store)
    with TestClient(app) as http:
        headers = _headers(token)
        created = http.post("/api/v1/entries", headers=headers, json={"text": "Planned a release."})
        assert created.status_code == 201
        batch = http.post("/api/v1/batches/run", headers=headers)
        assert batch.status_code == 202
        store = app.state.store
        result = BatchCoordinator(store, Runner(store, store.settings)).run_requested()
        assert result is not None
        state = http.get("/api/v1/queue", headers=headers).json()
        assert state["batch"]["last_result"]["failed"] == 1
        failed = http.get("/api/v1/jobs", params={"status": "failed"}, headers=headers)
        assert failed.status_code == 200
        job = failed.json()[0]
        assert job["kind"] == "cleanup"
        assert "wrong model" in job["last_error"]
        retried = http.post(f"/api/v1/jobs/{job['id']}/retry", headers=headers)
        assert retried.status_code == 200
        assert retried.json()["status"] == "queued"
        assert retried.json()["attempts"] == 0
        assert (
            http.get("/api/v1/jobs", params={"status": "unknown"}, headers=headers).status_code
            == 422
        )


def test_date_inputs_are_canonicalized() -> None:
    created = EntryCreate.model_validate({"text": "date", "entry_date": "20261106"})
    patched = EntryPatch.model_validate({"entry_date": "2026-W45-6"})
    assert created.entry_date == "2026-11-06"
    assert patched.entry_date == "2026-11-07"


def test_create_and_patch_return_canonical_entry_dates(client: tuple[TestClient, str]) -> None:
    http, token = client
    headers = _headers(token)
    created = http.post(
        "/api/v1/entries",
        headers=headers,
        json={"text": "dated entry", "entry_date": "20261106"},
    )
    assert created.status_code == 201
    entry_id = created.json()["id"]
    assert created.json()["entry_date"] == "2026-11-06"
    patched = http.patch(
        f"/api/v1/entries/{entry_id}", headers=headers, json={"entry_date": "2026-W45-6"}
    )
    assert patched.status_code == 200
    assert patched.json()["entry_date"] == "2026-11-07"


_AUTH_CASES: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("GET", "/api/v1/streams", {}),
    ("PUT", "/api/v1/streams/not-found", {"json": {}}),
    ("DELETE", "/api/v1/streams/not-found?version=1", {}),
    ("POST", "/api/v1/streams/not-found/suggestions", {"json": {}}),
    ("POST", "/api/v1/entries", {"json": {"text": "authenticated"}}),
    ("GET", "/api/v1/entries", {}),
    ("GET", "/api/v1/entries/not-found", {}),
    ("PATCH", "/api/v1/entries/not-found", {"json": {"title": "title"}}),
    ("DELETE", "/api/v1/entries/not-found", {}),
    ("GET", "/api/v1/jobs", {}),
    ("POST", "/api/v1/jobs/not-found/retry", {}),
    ("GET", "/api/v1/search?q=journal", {}),
    ("GET", "/api/v1/facets", {}),
    ("GET", "/api/v1/queue", {}),
    ("POST", "/api/v1/retrieve", {"json": {"query": "test"}}),
    ("POST", "/api/v1/export", {"json": {"entry_ids": [], "format": "text"}}),
    ("POST", "/api/v1/batches/run", {}),
    (
        "POST",
        "/api/v1/compilations",
        {"json": {"entry_ids": [], "purpose": "test", "period": "today"}},
    ),
    ("GET", "/api/v1/compilations", {}),
    ("GET", "/api/v1/compilations/not-found", {}),
    ("DELETE", "/api/v1/compilations/not-found", {}),
    ("GET", "/api/v1/entries/not-found/neighbors", {}),
)


@pytest.mark.parametrize(("method", "path", "kwargs"), _AUTH_CASES)
def test_every_api_route_requires_authentication(
    client: tuple[TestClient, str], method: str, path: str, kwargs: dict[str, Any]
) -> None:
    http, token = client

    def request(headers: dict[str, str] | None = None) -> Any:
        return http.request(method, path, headers=headers, **kwargs)

    assert request().status_code == 401
    assert request({"Authorization": "Bearer wrong-token"}).status_code == 401
    assert request(_headers(token)).status_code != 401


def test_auth_cases_cover_each_route_except_health(client: tuple[TestClient, str]) -> None:
    http, _ = client
    actual = {
        (method, route.path)
        for route in http.app.routes
        if hasattr(route, "methods") and route.path.startswith("/api/v1/")
        for method in route.methods or set()
        if route.path not in {"/api/v1/health", "/api/v1/session"}
    }
    covered = {
        (
            method,
            path.split("?", maxsplit=1)[0]
            .replace("/entries/not-found", "/entries/{entry_id}")
            .replace("/jobs/not-found/", "/jobs/{job_id}/")
            .replace("/streams/not-found", "/streams/{stream_id}")
            .replace("/compilations/not-found", "/compilations/{compilation_id}"),
        )
        for method, path, _ in _AUTH_CASES
    }
    assert covered == actual


def test_multipart_date_is_stored_canonically(client: tuple[TestClient, str]) -> None:
    http, token = client
    response = http.post(
        "/api/v1/entries",
        headers=_headers(token),
        files={"file": ("voice.wav", b"1234", "audio/wav")},
        data={"entry_date": "20261106"},
    )
    assert response.status_code == 201
    assert response.json()["entry_date"] == "2026-11-06"

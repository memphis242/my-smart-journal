"""Model output with invalid Unicode, and removal of deleted text from the database file."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from msj.api import create_app
from msj.auth import create_token
from msj.compilations import CompilationService
from msj.config import TASKS, EmbeddingSettings, ReviewSettings, Settings, TaskRoute
from msj.json_text import parse_stored_json
from msj.pipeline import Runner, validate_output
from msj.providers import SafeProviderError
from msj.storage import Store

_EXTRACTION = (
    '{"projects":["Atlas \\ud83d"],"skills_technologies":[],"accomplishments":[],'
    '"people_roles":[],"tags":[]}'
)
_COMPILATION = (
    '{"resume_bullets":[],"star_stories":[],"technical_topics":[],"open_threads":["Atlas \\ud83d"]}'
)
_REVIEW = '{"unsupported_claims":["Atlas \\ud83d"]}'
_SECRET = "zyxwquartz"


@pytest.fixture
def app_client(tmp_path: Path) -> Iterator[tuple[TestClient, Store]]:
    app = create_app(
        Settings(
            data_dir=tmp_path,
            embedding=EmbeddingSettings(provider="fake"),
            review=ReviewSettings(enabled_for=("extract",)),
            tasks={kind: TaskRoute(provider="fake") for kind in TASKS},
        )
    )
    store: Store = app.state.store
    headers = {"Authorization": f"Bearer {create_token(store)}"}
    with TestClient(app, headers=headers, raise_server_exceptions=False) as client:
        yield client, store


@pytest.mark.parametrize(
    ("kind", "content"),
    [("extract", _EXTRACTION), ("compile", _COMPILATION), ("review", _REVIEW)],
)
def test_output_with_a_lone_surrogate_is_rejected(kind: str, content: str) -> None:
    with pytest.raises(SafeProviderError) as caught:
        _ = validate_output(kind, content)
    assert "Atlas" not in str(caught.value)
    _ = validate_output(kind, content.replace("\\ud83d", "\\ud83d\\ude00"))


def test_stored_json_repairs_only_lone_surrogates() -> None:
    assert parse_stored_json('{"\\ud800":["a\\udc00", "\\ud83d\\ude00", 1, null]}') == {
        "\ufffd": ["a\ufffd", "\U0001f600", 1, None]
    }


def test_stored_output_with_a_lone_surrogate_stays_readable(
    app_client: tuple[TestClient, Store],
) -> None:
    client, store = app_client
    entry_id = client.post("/api/v1/entries", json={"text": "Atlas work."}).json()["id"]
    runner = Runner(store, store.settings)
    assert runner.run_batch()["failed"] == 0
    with store.connect() as db:
        for kind, content in (("extraction", _EXTRACTION), ("review", _REVIEW)):
            changed = db.execute("UPDATE artifacts SET content=? WHERE kind=?", (content, kind))
            assert changed.rowcount > 0
        _ = db.execute(
            "UPDATE review_sessions SET remaining_claims=? WHERE target='extract'",
            (json.dumps(["Atlas \ud83d"]),),
        )

    compilation_id = CompilationService(store).create([entry_id], "resume", "2026")["id"]
    assert runner.run_batch()["failed"] == 0
    with store.connect() as db:
        _ = db.execute(
            "UPDATE compilations SET result=? WHERE id=?", (_COMPILATION, compilation_id)
        )

    responses: list[Any] = [
        client.get(path)
        for path in (
            "/api/v1/entries",
            f"/api/v1/entries/{entry_id}",
            "/api/v1/facets",
            "/api/v1/compilations",
        )
    ]
    responses.append(
        client.post("/api/v1/export", json={"format": "json", "entry_ids": [entry_id]})
    )
    assert [response.status_code for response in responses] == [200] * len(responses)
    search = client.get("/api/v1/search", params={"q": "Atlas"})
    assert entry_id in search.text
    assert "INTERNAL_ERROR" not in search.text


def _occurrences(data_dir: Path) -> int:
    return sum(
        path.read_bytes().lower().count(_SECRET.encode()) for path in data_dir.glob("journal.db*")
    )


@pytest.fixture
def store(tmp_path: Path) -> Store:
    store = Store(
        Settings(data_dir=tmp_path, tasks={kind: TaskRoute(provider="fake") for kind in TASKS})
    )
    store.migrate()
    return store


def test_deleting_an_entry_removes_its_words_from_the_database_file(store: Store) -> None:
    _ = store.create_entry(text="An unrelated entry.")
    entry = store.create_entry(text=f"A private {_SECRET} note.")
    _ = store.create_entry(text="Another unrelated entry.")
    assert _occurrences(store.settings.data_dir) > 0
    store.delete_entry(entry["id"])
    assert _occurrences(store.settings.data_dir) == 0


def test_upgrade_removes_words_of_entries_deleted_earlier(store: Store) -> None:
    with store.connect() as db:
        _ = db.execute("INSERT INTO search_index(search_index,rank) VALUES('secure-delete',0)")
        _ = db.execute("DELETE FROM schema_migrations WHERE version LIKE '014_%'")
    kept = store.create_entry(text="A searchable entry.")
    entry = store.create_entry(text=f"A private {_SECRET} note.")
    store.delete_entry(entry["id"])
    assert _occurrences(store.settings.data_dir) > 0, "the index must hold residue to clean up"
    store.migrate()
    assert _occurrences(store.settings.data_dir) == 0
    assert [row["id"] for row in store.list_entries()] == [kept["id"]]
    with store.connect() as db:
        _ = db.execute("INSERT INTO search_index(search_index) VALUES('integrity-check')")

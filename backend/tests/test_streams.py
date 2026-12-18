"""Stream persistence and parent-child integrity through the API."""

from uuid import uuid4

from fastapi.testclient import TestClient

from msj.api import create_app
from msj.auth import create_token
from msj.config import EmbeddingSettings, Settings


def test_stream_lifecycle(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, embedding=EmbeddingSettings(provider="fake")))
    token = create_token(app.state.store)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        sid, item_id, child_id = (str(uuid4()) for _ in range(3))
        item = dict(
            id=item_id,
            kind="step",
            text="step",
            done=False,
            date="",
            mitigation="",
            severity=1,
            likelihood=1,
            urgency=1,
            effectiveness=1,
            feasibility=1,
            answers=[],
        )
        parent = dict(
            id=sid,
            version=0,
            title="Parent",
            objective="Launch the service",
            due="",
            complete=False,
            parent_id="",
            parent_item_id="",
            items=[item],
            breaks=[],
            links=[],
        )
        url = f"/api/v1/streams/{sid}"
        saved = client.put(url, headers=headers, json=parent)
        assert saved.status_code == 200, saved.text
        parent = saved.json()
        child = dict(
            parent,
            id=child_id,
            version=0,
            title="Child",
            parent_id=sid,
            parent_item_id=item_id,
            items=[],
        )
        saved_child = client.put(f"/api/v1/streams/{child_id}", headers=headers, json=child)
        assert saved_child.status_code == 200, saved_child.text
        parent["items"][0]["done"] = True
        assert client.put(url, headers=headers, json=parent).status_code == 409
        assert client.delete(url, headers=headers, params={"version": 1}).status_code == 409
        child = saved_child.json()
        child["complete"] = True
        assert (
            client.put(f"/api/v1/streams/{child_id}", headers=headers, json=child).status_code
            == 200
        )
        updated = client.put(url, headers=headers, json=parent)
        assert updated.status_code == 200
        assert client.put(url, headers=headers, json=parent).status_code == 409
        assert len(client.get("/api/v1/streams", headers=headers).json()["streams"]) == 2


def test_validation_links_and_cookie_csrf(tmp_path):
    import json

    app = create_app(
        Settings(
            data_dir=tmp_path, insecure_cookies=True, embedding=EmbeddingSettings(provider="fake")
        )
    )
    token = create_token(app.state.store)
    with TestClient(app) as client:
        assert client.post("/api/v1/session", json={"token": token}).status_code == 204
        csrf = {"X-MSJ-CSRF": "1"}
        sid = str(uuid4())
        item = dict(
            id=str(uuid4()),
            kind="daily",
            text="Check",
            done=False,
            date="",
            mitigation="",
            severity=1,
            likelihood=1,
            urgency=1,
            effectiveness=1,
            feasibility=1,
            answers=[],
        )
        stream = dict(
            id=sid,
            version=0,
            title="Stream",
            objective="Launch the service",
            due="",
            complete=False,
            parent_id="",
            parent_item_id="",
            items=[item],
            breaks=[],
            links=[],
        )
        url = f"/api/v1/streams/{sid}"
        assert client.put(url, json=stream).status_code == 403
        for answers in (
            [{"date": "", "text": "yes"}],
            [{"date": "2026-12-18", "text": " "}],
            [{"date": "2026-12-18", "text": "a"}, {"date": "2026-12-18", "text": "b"}],
        ):
            item["answers"] = answers
            assert client.put(url, headers=csrf, json=stream).status_code == 422
        item["answers"] = []
        item["text"] = " "
        assert client.put(url, headers=csrf, json=stream).status_code == 422
        item["text"] = "\ud800"
        response = client.put(
            url,
            headers={**csrf, "Content-Type": "application/json"},
            content=json.dumps(stream).encode(),
        )
        assert response.status_code == 422
        item["text"] = "Check"
        entry = client.post("/api/v1/entries", headers=csrf, json={"text": "entry"})
        assert entry.status_code == 201
        entry_id = entry.json()["id"]
        stream["links"] = [{"entry_id": entry_id, "note": ""}]
        response = client.put(url, headers=csrf, json=stream)
        assert response.status_code == 200, response.text
        assert client.delete(f"/api/v1/entries/{entry_id}", headers=csrf).status_code == 204
        saved = client.get("/api/v1/streams").json()["streams"][0]
        assert saved["links"] == []
        assert saved["version"] == 2
        assert client.delete(url, headers=csrf, params={"version": 1}).status_code == 409
        assert client.delete(url, headers=csrf, params={"version": 2}).status_code == 204


def test_suggestions_include_children_and_reject_child_changes(tmp_path, monkeypatch):
    from msj.stream_suggestions import SuggestionService
    from msj.streams import Stream, save_stream

    app = create_app(Settings(data_dir=tmp_path, embedding=EmbeddingSettings(provider="fake")))
    token = create_token(app.state.store)
    headers = {"Authorization": f"Bearer {token}"}
    sid, item_id, child_id = (str(uuid4()) for _ in range(3))
    item = dict(
        id=item_id,
        kind="step",
        text="step",
        done=False,
        date="",
        mitigation="",
        severity=1,
        likelihood=1,
        urgency=1,
        effectiveness=1,
        feasibility=1,
        answers=[],
    )
    parent = dict(
        id=sid,
        version=0,
        title="Parent",
        objective="Launch the service",
        due="",
        complete=False,
        parent_id="",
        parent_item_id="",
        items=[item],
        breaks=[],
        links=[],
    )
    child = dict(
        parent, id=child_id, title="Child", parent_id=sid, parent_item_id=item_id, items=[]
    )
    seen = []

    def generate(self, stream, today, fresh, settings, stop):
        seen.append(stream["children"])
        updated = dict(child, version=1, due="2026-12-31")
        save_stream(app.state.store, Stream.model_validate(updated))
        return {"cached": False, "questions": [], "risks": []}

    monkeypatch.setattr(SuggestionService, "generate", generate)
    with TestClient(app) as client:
        assert client.put(f"/api/v1/streams/{sid}", headers=headers, json=parent).status_code == 200
        assert (
            client.put(f"/api/v1/streams/{child_id}", headers=headers, json=child).status_code
            == 200
        )
        response = client.post(
            f"/api/v1/streams/{sid}/suggestions",
            headers=headers,
            json={"version": 1, "today": "2026-12-18", "fresh": False},
        )
        assert response.status_code == 409
        assert seen[0][0]["title"] == "Child"
        assert seen[0][0]["version"] == 1

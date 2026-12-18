"""Validated stream records and transactional relationships."""

import json
import sqlite3
from datetime import date
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .storage import Conflict, NotFound, Store


def valid_date(value: str) -> str:
    if value and date.fromisoformat(value).isoformat() != value:
        raise ValueError("Use an ISO date in YYYY-MM-DD format")
    return value


def valid_id(value: str) -> str:
    if value and str(UUID(value)) != value:
        raise ValueError("Use a canonical UUID")
    return value


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("*", mode="after")
    @classmethod
    def valid_unicode(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("Text must contain valid Unicode characters") from exc
        return value


class Answer(StrictModel):
    date: str
    text: str = Field(max_length=10000)
    _date = field_validator("date")(valid_date)

    @model_validator(mode="after")
    def check_answer(self) -> Self:
        if not self.date or not self.text.strip():
            raise ValueError("An answer requires a date and nonblank text")
        return self


class Item(StrictModel):
    id: str
    kind: Literal["step", "todo", "question", "daily", "highlight", "blocker", "risk"]
    text: str = Field(min_length=1, max_length=10000)
    done: bool
    date: str
    mitigation: str = Field(max_length=10000)
    severity: int = Field(ge=1, le=5)
    likelihood: int = Field(ge=1, le=5)
    urgency: int = Field(ge=1, le=5)
    effectiveness: int = Field(ge=1, le=5)
    feasibility: int = Field(ge=1, le=5)
    answers: list[Answer] = Field(max_length=1000)
    _date = field_validator("date")(valid_date)
    _id = field_validator("id")(valid_id)

    @model_validator(mode="after")
    def check_item(self) -> Self:
        if not self.text.strip():
            raise ValueError("Item text cannot be blank")
        dates = [answer.date for answer in self.answers]
        if len(dates) != len(set(dates)):
            raise ValueError("An item may have only one answer per date")
        return self


class Break(StrictModel):
    start: str
    end: str
    _dates = field_validator("start", "end")(valid_date)

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if not self.start or not self.end or self.start > self.end:
            raise ValueError("An unavailable period requires an ordered start and end date")
        return self


class Link(StrictModel):
    entry_id: str = Field(min_length=1, max_length=100)
    note: str = Field(max_length=10000)


class Stream(StrictModel):
    id: str
    version: int = Field(ge=0)
    title: str = Field(min_length=1, max_length=500)
    objective: str = Field(max_length=10000)
    due: str
    complete: bool
    parent_id: str
    parent_item_id: str
    items: list[Item] = Field(max_length=1000)
    breaks: list[Break] = Field(max_length=1000)
    links: list[Link] = Field(max_length=1000)
    _date = field_validator("due")(valid_date)
    _ids = field_validator("id", "parent_id", "parent_item_id")(valid_id)

    @model_validator(mode="after")
    def check_shape(self) -> Self:
        if (
            not self.id
            or not self.objective.strip()
            or not self.title.strip()
            or bool(self.parent_id) != bool(self.parent_item_id)
        ):
            raise ValueError(
                "A stream needs an ID, title, objective and both parent references when nested"
            )
        ids = [item.id for item in self.items]
        if not all(ids) or len(ids) != len(set(ids)):
            raise ValueError("Stream item IDs must be nonempty and unique")
        if len({link.entry_id for link in self.links}) != len(self.links):
            raise ValueError("An entry may be linked only once")
        if self.complete and any(
            not item.done for item in self.items if item.kind in ("step", "blocker")
        ):
            raise ValueError("Complete all steps and blockers before completing the stream")
        return self


def stream_index(store: Store) -> dict[str, Any]:
    """Read plans and just the linked journal labels in the same snapshot."""
    with store.connect() as db:
        _ = db.execute("BEGIN")
        plans = [
            json.loads(row[0]) for row in db.execute("SELECT data FROM streams ORDER BY rowid")
        ]
        linked = [
            dict(row)
            for row in db.execute(
                "SELECT id, title, entry_date FROM entries WHERE id IN "
                "(SELECT json_extract(link.value, '$.entry_id') FROM streams, "
                "json_each(streams.data, '$.links') AS link)"
            )
        ]
        return {"streams": plans, "entries": linked}


def related_streams(store: Store, stream_id: str) -> list[dict[str, Any]]:
    with store.connect() as db:
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT data FROM streams WHERE id=? OR parent_id=?", (stream_id, stream_id)
            )
        ]


def _check_parent(store_db: sqlite3.Connection, stream: Stream) -> None:
    if not stream.parent_id:
        return
    parent = store_db.execute("SELECT data FROM streams WHERE id=?", (stream.parent_id,)).fetchone()
    if parent is None:
        raise Conflict("The parent stream no longer exists.")
    parent_data = json.loads(parent[0])
    item = next(
        (item for item in parent_data["items"] if item["id"] == stream.parent_item_id), None
    )
    if item is None or item["kind"] not in ("step", "blocker"):
        raise Conflict("The parent step or blocker no longer exists.")
    if not stream.complete and (parent_data["complete"] or item["done"]):
        raise Conflict("Reopen the parent stream and its step or blocker first.")


def save_stream(store: Store, stream: Stream) -> dict[str, Any]:
    with store.connect() as db:
        _ = db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT data FROM streams WHERE id=?", (stream.id,)).fetchone()
        old = json.loads(row[0]) if row else None
        if old is None and stream.version != 0:
            raise Conflict("Stream does not exist. Reload streams before saving.")
        if old is not None and old["version"] != stream.version:
            raise Conflict("Stream changed elsewhere. Reload it before saving.")
        if old is not None and (old["parent_id"], old["parent_item_id"]) != (
            stream.parent_id,
            stream.parent_item_id,
        ):
            raise Conflict("A stream's parent cannot be changed.")
        _check_parent(db, stream)
        by_id = {item.id: item for item in stream.items}
        children = [
            json.loads(child[0])
            for child in db.execute("SELECT data FROM streams WHERE parent_id=?", (stream.id,))
        ]
        for child in children:
            item = by_id.get(child["parent_item_id"])
            if item is None or item.kind not in ("step", "blocker"):
                raise Conflict("A child stream refers to a removed step or blocker.")
            if not child["complete"] and (stream.complete or item.done):
                raise Conflict(
                    "Complete child streams before closing their parent step, blocker, or stream."
                )
        for link in stream.links:
            if db.execute("SELECT 1 FROM entries WHERE id=?", (link.entry_id,)).fetchone() is None:
                raise Conflict(f"Linked entry {link.entry_id} does not exist.")
        result = stream.model_dump()
        result["version"] = stream.version + 1
        _ = db.execute(
            "INSERT INTO streams(id, version, parent_id, data) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET version=excluded.version, data=excluded.data",
            (
                stream.id,
                result["version"],
                stream.parent_id or None,
                json.dumps(result, ensure_ascii=False),
            ),
        )
        return result


def delete_stream(store: Store, stream_id: str, version: int) -> None:
    with store.connect() as db:
        _ = db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT version FROM streams WHERE id=?", (stream_id,)).fetchone()
        if row is None:
            raise NotFound("Stream does not exist.")
        if row[0] != version:
            raise Conflict("Stream changed elsewhere. Reload it before deleting.")
        if db.execute("SELECT 1 FROM streams WHERE parent_id=?", (stream_id,)).fetchone():
            raise Conflict("Delete child streams before deleting their parent.")
        _ = db.execute("DELETE FROM streams WHERE id=?", (stream_id,))

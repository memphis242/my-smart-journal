"""Immutable Ask fixtures, strict structural loading, and content fingerprints."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Final

from jsonschema import Draft202012Validator
from jsonschema.validators import extend

from .datasets import BENCH_ROOT
from .runpod_client import BenchmarkError

KINDS: Final = ("voice-note", "memo", "typed-note", "meeting", "call", "lecture")
ROLES: Final = ("primary", "update", "bridge", "context")
LENGTHS: Final = {"brief": 80, "normal": 200, "detailed": 500}
TOOLS: Final = ("search_notes", "find_text", "list_notes", "read_note")
StrictValidator: Final = extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine(
        "integer", lambda checker, value: isinstance(value, int) and not isinstance(value, bool)
    ),
)
TEXT: Final = {"type": "string", "minLength": 1, "pattern": r"\S"}
STRINGS: Final = {"type": "array", "items": TEXT}
INTEGER: Final = {"type": "integer", "minimum": 0}


def _object(properties: dict[str, Any], optional: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
        "required": [key for key in properties if key not in optional],
    }


def _array(item: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": item}


CALL_SCHEMA: Final = _object({"tool": TEXT, "args": {"type": "object"}})
TURN_SCHEMA: Final = _object(
    {
        "user": TEXT,
        "search": TEXT,
        "evidence": _array(_object({"ids": STRINGS, "need": TEXT, "role": TEXT, "why": TEXT})),
        "traps": _array(_object({"ids": STRINGS, "why": TEXT})),
        "min_searches": INTEGER,
        "max_calls": INTEGER,
        "length": TEXT,
        "max_words": {"type": "integer", "minimum": 1},
        "key_facts": STRINGS,
        "forbidden": STRINGS,
        "cite": STRINGS,
        "rubric": _object({"must": STRINGS, "must_not": STRINGS, "nice": STRINGS}),
        "reference_calls": _array(CALL_SCHEMA),
        "naive_calls": _array(CALL_SCHEMA),
        "reference_answer": TEXT,
        "careless_calls": _array(CALL_SCHEMA),
        "careless_answer": TEXT,
        "careless_needs_judge": {"type": "boolean"},
        "derived_key_facts": STRINGS,
        "minimal_answer": TEXT,
        "context": STRINGS,
    },
    ("max_words", "naive_calls", "careless_calls", "careless_answer", "careless_needs_judge", "derived_key_facts",
     "minimal_answer", "context"),
)
CASE_SCHEMA: Final = _object(
    {
        "id": TEXT,
        "fictional": {"type": "boolean"},
        "world": TEXT,
        "category": TEXT,
        "archetype": TEXT,
        "difficulty": TEXT,
        "challenges": STRINGS,
        "setting": TEXT,
        "preferences": {"type": ["string", "null"]},
        "faults": _array(
            _object(
                {
                    "tool": TEXT,
                    "calls": {"oneOf": [{"const": "all"}, _array({"type": "integer", "minimum": 1})]},
                    "error": TEXT,
                }
            )
        ),
        "turns": {**_array(TURN_SCHEMA), "minItems": 1},
    }
)
NOTE_SCHEMA: Final = _object(
    {
        "id": TEXT,
        "fictional": {"type": "boolean"},
        "date": TEXT,
        "time": TEXT,
        "kind": TEXT,
        "title": TEXT,
        "summary": TEXT,
        "tags": STRINGS,
        "thread": TEXT,
        "role": TEXT,
        "parts": {**_array(_object({"text": TEXT, "gist": TEXT}, ("gist",))), "minItems": 1},
    },
    ("time",),
)
WORLD_SCHEMA: Final = _object(
    {
        "id": TEXT,
        "fictional": {"type": "boolean"},
        "note_prefix": TEXT,
        "today": TEXT,
        "owner": TEXT,
        "about": TEXT,
        "cast": _array(_object({"name": TEXT, "role": TEXT})),
        "threads": _array(_object({"id": TEXT, "what": TEXT, "notes": STRINGS})),
    }
)


def canonical_json(value: Any) -> str:
    """Stable JSON encoding used by fingerprints and call identity."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def real_date(value: str) -> bool:
    try:
        return re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is not None and date.fromisoformat(value) is not None
    except ValueError:
        return False


def _reject_constant(value: str) -> None:
    raise ValueError("Nonfinite JSON constant")


def load_json(path: Path, schema: Mapping[str, Any]) -> dict[str, Any]:
    """Validate without reflecting JSON values or validation messages containing private text."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise BenchmarkError(f"{path.name}: JSON must be readable UTF-8 and valid finite JSON") from None
    error = next(iter(StrictValidator(schema).iter_errors(data)), None)
    if error is not None:
        field = ".".join(str(part) for part in error.absolute_path) or "$"
        if error.validator == "required":
            missing = [key for key in error.schema["required"] if key not in error.instance]
            field += "." + missing[0]
        raise BenchmarkError(f"{path.name}: field {field} fails {error.validator}; check the fixture format")
    return data


@dataclass(frozen=True)
class Passage:
    id: str
    note: str
    number: int
    text: str
    gist: str | None


@dataclass(frozen=True)
class Note:
    id: str
    fictional: bool
    date: str
    time: str | None
    kind: str
    title: str
    summary: str
    tags: tuple[str, ...]
    thread: str
    role: str
    parts: tuple[Passage, ...]
    path: Path


@dataclass(frozen=True)
class Evidence:
    ids: tuple[str, ...]
    need: str
    role: str
    why: str


@dataclass(frozen=True)
class Trap:
    ids: tuple[str, ...]
    why: str


@dataclass(frozen=True)
class ReferenceCall:
    tool: str
    arguments: str

    @property
    def args(self) -> dict[str, Any]:
        return json.loads(self.arguments)


@dataclass(frozen=True)
class Fault:
    tool: str
    calls: tuple[int, ...] | str
    error: str


@dataclass(frozen=True)
class Rubric:
    must: tuple[str, ...]
    must_not: tuple[str, ...]
    nice: tuple[str, ...]


@dataclass(frozen=True)
class Turn:
    user: str
    search: str
    evidence: tuple[Evidence, ...]
    traps: tuple[Trap, ...]
    min_searches: int
    max_calls: int
    length: str
    max_words: int | None
    key_facts: tuple[str, ...]
    forbidden: tuple[str, ...]
    cite: tuple[str, ...]
    rubric: Rubric
    reference_calls: tuple[ReferenceCall, ...]
    naive_calls: tuple[ReferenceCall, ...]
    reference_answer: str
    careless_calls: tuple[ReferenceCall, ...]
    careless_answer: str | None
    careless_needs_judge: bool
    # Key facts that follow from the evidence by arithmetic or combination and occur in no passage as such.
    derived_key_facts: tuple[str, ...] = ()
    minimal_answer: str | None = None
    context: tuple[str, ...] = ()


@dataclass(frozen=True)
class Case:
    id: str
    fictional: bool
    world: str
    category: str
    archetype: str
    difficulty: str
    challenges: tuple[str, ...]
    setting: str
    preferences: str | None
    faults: tuple[Fault, ...]
    turns: tuple[Turn, ...]
    fingerprint: str
    path: Path


@dataclass(frozen=True)
class CastMember:
    name: str
    role: str


@dataclass(frozen=True)
class Thread:
    id: str
    what: str
    notes: tuple[str, ...]


@dataclass(frozen=True)
class World:
    id: str
    fictional: bool
    note_prefix: str
    today: str
    owner: str
    about: str
    cast: tuple[CastMember, ...]
    threads: tuple[Thread, ...]
    notes: tuple[Note, ...]
    cases: tuple[Case, ...]
    notes_fingerprint: str
    fingerprint: str
    path: Path

    @property
    def passages(self) -> dict[str, Passage]:
        return {part.id: part for note in self.notes for part in note.parts}

    @property
    def notes_by_id(self) -> dict[str, Note]:
        return {note.id: note for note in self.notes}


@dataclass(frozen=True)
class AskSet:
    worlds: tuple[World, ...]
    fingerprint: str
    path: Path


def load_case(path: Path, notes_fingerprint: str) -> Case:
    row = load_json(path, CASE_SCHEMA)
    turns: list[Turn] = []
    for t in row["turns"]:
        calls = {
            key: tuple(ReferenceCall(c["tool"], canonical_json(c["args"])) for c in t.get(key, []))
            for key in ("reference_calls", "naive_calls", "careless_calls")
        }
        turns.append(
            Turn(
                t["user"],
                t["search"],
                tuple(Evidence(tuple(e["ids"]), e["need"], e["role"], e["why"]) for e in t["evidence"]),
                tuple(Trap(tuple(e["ids"]), e["why"]) for e in t["traps"]),
                t["min_searches"],
                t["max_calls"],
                t["length"],
                t.get("max_words"),
                tuple(t["key_facts"]),
                tuple(t["forbidden"]),
                tuple(t["cite"]),
                Rubric(*(tuple(t["rubric"][key]) for key in ("must", "must_not", "nice"))),
                calls["reference_calls"],
                calls["naive_calls"],
                t["reference_answer"],
                calls["careless_calls"],
                t.get("careless_answer"),
                t.get("careless_needs_judge", False),
                tuple(t.get("derived_key_facts", ())),
                t.get("minimal_answer"),
                tuple(t.get("context", ())),
            )
        )
    return Case(
        *(row[key] for key in ("id", "fictional", "world", "category", "archetype", "difficulty")),
        tuple(row["challenges"]),
        row["setting"],
        row["preferences"],
        tuple(
            Fault(f["tool"], f["calls"] if isinstance(f["calls"], str) else tuple(f["calls"]), f["error"])
            for f in row["faults"]
        ),
        tuple(turns),
        fingerprint({"case": row, "notes": notes_fingerprint}),
        path,
    )


def load_world(path: Path, *, case_path: Path | None = None) -> World:
    row = load_json(path / "world.json", WORLD_SCHEMA)
    if not real_date(row["today"]):
        raise BenchmarkError("world.json: field today must be a real YYYY-MM-DD date")
    notes: list[Note] = []
    note_rows: list[dict[str, Any]] = []
    for file in sorted((path / "notes").glob("*.json")):
        n = load_json(file, NOTE_SCHEMA)
        if not real_date(n["date"]):
            raise BenchmarkError(f"{file.name}: field date must be a real YYYY-MM-DD date")
        if n.get("time") is not None and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", n["time"]):
            raise BenchmarkError(f"{file.name}: field time must use HH:MM")
        parts = tuple(
            Passage(f"{n['id']}.{i}", n["id"], i, p["text"], p.get("gist"))
            for i, p in enumerate(n["parts"], 1)
        )
        notes.append(
            Note(
                *(n[key] for key in ("id", "fictional", "date")),
                n.get("time"),
                n["kind"],
                n["title"],
                n["summary"],
                tuple(n["tags"]),
                n["thread"],
                n["role"],
                parts,
                file,
            )
        )
        note_rows.append(n)
    if not notes:
        raise BenchmarkError(f"{path.name}/notes: add at least one note JSON file")
    if len({n.id for n in notes}) != len(notes):
        raise BenchmarkError(f"{path.name}/notes: field id must be unique")
    notes.sort(key=lambda n: (n.date, n.time or "", n.id))
    notes_hash = fingerprint(sorted(note_rows, key=lambda n: n["id"]))
    case_files = [case_path] if case_path is not None else sorted((path / "cases").glob("*.json"))
    cases = tuple(load_case(file, notes_hash) for file in case_files)
    if len({c.id for c in cases}) != len(cases):
        raise BenchmarkError(f"{path.name}/cases: field id must be unique")
    content = {
        "world": row,
        "notes": sorted(note_rows, key=lambda n: n["id"]),
        "cases": [load_json(c.path, CASE_SCHEMA) for c in sorted(cases, key=lambda c: c.id)],
    }
    return World(
        *(row[key] for key in ("id", "fictional", "note_prefix", "today", "owner", "about")),
        tuple(CastMember(**c) for c in row["cast"]),
        tuple(Thread(t["id"], t["what"], tuple(t["notes"])) for t in row["threads"]),
        tuple(notes),
        cases,
        notes_hash,
        fingerprint(content),
        path,
    )


def load_set(dataset: str | Path = "ask-suite") -> AskSet:
    path = BENCH_ROOT / "data" / "ask-suite" if str(dataset) == "ask-suite" else Path(dataset).expanduser()
    worlds = tuple(load_world(file.parent) for file in sorted((path / "worlds").glob("*/world.json")))
    if not worlds:
        raise BenchmarkError(f"{path.name}/worlds: no worlds found; add worlds/<id>/world.json or correct --set")
    if len({w.id for w in worlds}) != len(worlds) or len({c.id for w in worlds for c in w.cases}) != sum(
        len(w.cases) for w in worlds
    ):
        raise BenchmarkError(f"{path.name}: world and case id fields must be unique across the set")
    return AskSet(
        worlds,
        fingerprint(
            [
                {
                    "world": load_json(w.path / "world.json", WORLD_SCHEMA),
                    "notes": [load_json(n.path, NOTE_SCHEMA) for n in sorted(w.notes, key=lambda n: n.id)],
                    "cases": [load_json(c.path, CASE_SCHEMA) for c in sorted(w.cases, key=lambda c: c.id)],
                }
                for w in sorted(worlds, key=lambda w: w.id)
            ]
        ),
        path,
    )

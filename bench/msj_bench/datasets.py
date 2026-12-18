"""Strict, immutable dataset loading without reading unrelated private files."""

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Final

from .runpod_client import BenchmarkError

BENCH_ROOT: Final = Path(__file__).resolve().parents[1]
AUDIO_SUFFIXES: Final = frozenset({".wav", ".m4a", ".mp3", ".ogg"})


BUILTIN_SETS: Final = frozenset({"synthetic", "synthetic-long", "compile", "review-traps", "user"})
REVIEW_TRAPS: Final = "review-traps"


@dataclass(frozen=True)
class SeededError:
    """One factual error planted in a review candidate, and the words a reviewer's claim must use to name it."""
    kind: str
    find: str
    replace: str
    markers: tuple[str, ...]


@dataclass(frozen=True)
class JournalItem:
    id: str
    raw_transcript: str
    reference_cleaned: str | None = None
    key_facts: tuple[str, ...] = ()
    audio: Path | str | None = None
    # Values the speaker stated and then corrected away; a summary or extraction should not repeat them.
    superseded_values: tuple[str, ...] = ()
    # None: an ordinary item. Empty: a clean review control. Otherwise the errors planted in reference_cleaned.
    seeded_errors: tuple[SeededError, ...] | None = None


@dataclass(frozen=True)
class CompileItem:
    id: str
    period: str
    purpose: str
    entries: tuple[dict[str, str], ...]
    key_facts: tuple[str, ...]
    not_accomplished: tuple[str, ...]

    @property
    def source(self) -> str:
        return "\n".join(f"{entry['date']}: {entry['text']}" for entry in self.entries)


def load_compile_dataset(dataset: str | Path) -> tuple[CompileItem, ...]:
    path = BENCH_ROOT / "data" / str(dataset) if str(dataset) == "compile" else Path(dataset)
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    result: list[CompileItem] = []
    for file in files:
        data = json.loads(file.read_text(encoding="utf-8"))
        records = data if isinstance(data, list) else [data]
        for row in records:
            entries = row.get("entries")
            if not isinstance(entries, list) or not all(isinstance(e, dict) and isinstance(e.get("date"), str) and isinstance(e.get("text"), str) for e in entries):
                raise BenchmarkError("Compile entries must contain date and text strings")
            facts, unfinished = row.get("key_facts", []), row.get("not_accomplished", [])
            if not isinstance(facts, list) or not all(isinstance(x, str) for x in facts) or not isinstance(unfinished, list) or not all(isinstance(x, str) for x in unfinished):
                raise BenchmarkError("Compile key_facts and not_accomplished must be string lists")
            result.append(CompileItem(_text(row.get("id"), "id"), _text(row.get("period"), "period"),
                                      _text(row.get("purpose"), "purpose"), tuple(entries), tuple(facts), tuple(unfinished)))
    return tuple(result)


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BenchmarkError(f"Dataset field {field} must be a nonempty string")
    return value


def _json_items(path: Path) -> list[JournalItem]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BenchmarkError(f"Cannot read valid dataset JSON: {path.name}") from None
    records = data if isinstance(data, list) else [data]
    items: list[JournalItem] = []
    for entry in records:
        if not isinstance(entry, dict):
            raise BenchmarkError("Each dataset entry must be an object")
        item_id = _text(entry.get("id"), "id")
        raw = _text(entry.get("raw_transcript"), "raw_transcript")
        reference = entry.get("reference_cleaned")
        if reference is not None:
            reference = _text(reference, "reference_cleaned")
        facts = entry.get("key_facts", [])
        superseded = entry.get("superseded_values", [])
        for field, values in (("key_facts", facts), ("superseded_values", superseded)):
            if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
                raise BenchmarkError(f"{field} must be a list of nonempty strings (item {item_id} in {path.name})")
        audio_value = entry.get("audio")
        audio: Path | str | None = None
        if audio_value is not None:
            value = _text(audio_value, "audio")
            audio = value if value.startswith(("http://", "https://")) else (path.parent / value).resolve()
            if isinstance(audio, Path) and not audio.is_file():
                raise BenchmarkError(f"Missing audio file for item {item_id}")
        items.append(JournalItem(item_id, raw, reference, tuple(facts), audio, tuple(superseded)))
    return items


def _review_trap_items(path: Path) -> list[JournalItem]:
    """Review candidates with known answers, built from the synthetic set.

    Each synthetic entry yields a clean control (its cleaned reference, which has no unsupported claims)
    and a seeded candidate: the same reference with the edits listed in traps.json applied.
    """
    bases = {item.id: item for item in load_dataset("synthetic")}
    try:
        rows = json.loads((path / "traps.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BenchmarkError(f"Cannot read valid review traps JSON: {path / 'traps.json'}") from None
    items: list[JournalItem] = []
    for row in rows:
        base = bases.get(row.get("base")) if isinstance(row, dict) else None
        edits = row.get("edits") if isinstance(row, dict) else None
        if base is None or base.reference_cleaned is None or not isinstance(edits, list) or not edits:
            raise BenchmarkError("Each review trap needs a synthetic base id with a cleaned reference and a nonempty edits list")
        candidate = base.reference_cleaned
        seeded: list[SeededError] = []
        for edit in edits:
            fields = [edit.get(key) for key in ("kind", "find", "replace")] if isinstance(edit, dict) else []
            markers = edit.get("markers") if isinstance(edit, dict) else None
            if not fields or not all(isinstance(v, str) and v for v in fields) or not isinstance(markers, list) \
                    or not markers or not all(isinstance(m, str) and m.strip() for m in markers):
                raise BenchmarkError(f"Review trap edits for {base.id} need kind, find, replace and markers")
            kind, find, replace = fields
            if candidate.count(find) != 1:
                raise BenchmarkError(f"Review trap text {find!r} must occur exactly once in the candidate for {base.id}")
            candidate = candidate.replace(find, replace)
            seeded.append(SeededError(kind, find, replace, tuple(markers)))
        items.append(JournalItem(f"{base.id}-clean", base.raw_transcript, base.reference_cleaned, seeded_errors=()))
        items.append(JournalItem(f"{base.id}-seeded", base.raw_transcript, candidate, seeded_errors=tuple(seeded)))
    return items


def load_dataset(dataset: str | Path, *, mode: str = "llm") -> tuple[JournalItem, ...]:
    path = BENCH_ROOT / "data" / str(dataset) if str(dataset) in BUILTIN_SETS else Path(dataset)
    if not path.exists():
        raise BenchmarkError(f"Dataset does not exist: {path}")
    items: list[JournalItem] = []
    if str(dataset) == REVIEW_TRAPS:
        items.extend(_review_trap_items(path))
        files = []
    else:
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    for file in files:
        items.extend(_json_items(file))
    if path.is_dir():
        audios = sorted(p for p in path.iterdir() if p.suffix.lower() in AUDIO_SUFFIXES)
        existing_audio = {item.audio for item in items if isinstance(item.audio, Path)}
        for audio in audios:
            if audio.resolve() in existing_audio:
                continue
            reference_path = audio.with_suffix(".txt")
            if not reference_path.is_file():
                raise BenchmarkError(f"Missing verbatim transcript {reference_path.name}")
            try:
                raw = _text(reference_path.read_text(encoding="utf-8"), "reference transcript")
            except OSError:
                raise BenchmarkError(f"Cannot read transcript {reference_path.name}") from None
            cleaned_path = audio.with_suffix(".cleaned.txt")
            try:
                cleaned = _text(cleaned_path.read_text(encoding="utf-8"), "reference_cleaned") if cleaned_path.exists() else None
            except OSError:
                raise BenchmarkError(f"Cannot read cleaned reference {cleaned_path.name}") from None
            items.append(JournalItem(audio.stem, raw, cleaned, (), audio.resolve()))
    if not items:
        raise BenchmarkError("Dataset contains no entries")
    ids = [item.id for item in items]
    if len(ids) != len(set(ids)):
        raise BenchmarkError("Dataset item IDs must be unique (including recording stems)")
    if mode == "stt" and any(item.audio is None for item in items):
        raise BenchmarkError("STT requires audio for every item; synthetic entries are text-only. Use paired user recordings or JSON audio fields")
    assert len(items) == len(set(ids))
    return tuple(items)

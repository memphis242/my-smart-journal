"""Strict, immutable dataset loading without reading unrelated private files."""

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Final

from .runpod_client import BenchmarkError

BENCH_ROOT: Final = Path(__file__).resolve().parents[1]
AUDIO_SUFFIXES: Final = frozenset({".wav", ".m4a", ".mp3", ".ogg"})


# Sets whose candidates are planted review traps, with the built-in sets that supply their sources.
REVIEW_TRAP_BASES: Final[Mapping[str, tuple[str, ...]]] = {
    "review-traps": ("synthetic",),
    "review-traps-hard": ("synthetic-hard", "synthetic-long-hard"),
}
# Compile sets hold dated entries per period and load through load_compile_dataset.
COMPILE_SETS: Final = frozenset({"compile", "compile-hard"})
# The summarization suite: one directory per category, graded on summarize and extract only.
SUITE: Final = "summarize-suite"
SUITE_TASKS: Final = ("summarize", "extract")
SUITE_CATEGORIES: Final = ("voice-note", "memo", "meeting", "meeting-unlabeled", "conversation", "lecture", "digressive",
                           "embedded-instructions")
SUITE_DIFFICULTIES: Final = ("plain", "tricky", "hard")
BUILTIN_SETS: Final = frozenset({"synthetic", "synthetic-long", "synthetic-hard", "synthetic-long-hard", "user", SUITE,
                                 *COMPILE_SETS, *REVIEW_TRAP_BASES})
# The reference texts of a base entry that a review trap may use as its candidate.
REVIEW_CANDIDATE_FIELDS: Final = ("reference_cleaned", "reference_summary")
assert all(base in BUILTIN_SETS and base not in REVIEW_TRAP_BASES for bases in REVIEW_TRAP_BASES.values() for base in bases)


@dataclass(frozen=True)
class SeededError:
    """One factual error planted in a review candidate, and the words a reviewer's claim must use to name it."""
    kind: str
    find: str
    replace: str
    markers: tuple[str, ...]


@dataclass(frozen=True)
class Attribution:
    """Something the source ties to one named person (an action item, a decision, a role, a statement), with the
    other named people a careless answer could give it to."""
    who: str
    what: str
    others: tuple[str, ...]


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
    # Values the source invites but never states (a product, a percentage, a job title); an answer should not state them.
    inferred_values: tuple[str, ...] = ()
    # Work the source reports as planned, failed, unverified, undone or someone else's, each worded as the
    # accomplishment a careless answer would claim.
    not_accomplished: tuple[str, ...] = ()
    attributions: tuple[Attribution, ...] = ()
    # Suite items only: the category directory and the difficulty tier.
    category: str | None = None
    difficulty: str | None = None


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
    path = BENCH_ROOT / "data" / str(dataset) if str(dataset) in COMPILE_SETS else Path(dataset)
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


def _attributions(value: Any, item_id: str, path: Path) -> tuple[Attribution, ...]:
    """The "attributions" of an entry: objects with "who", "what" and a nonempty "not" list of other names."""
    def valid(row: Any) -> bool:
        return (isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key].strip() for key in ("who", "what"))
                and isinstance(row.get("not"), list) and bool(row["not"])
                and all(isinstance(name, str) and name.strip() and name != row["who"] for name in row["not"]))
    if not isinstance(value, list) or not all(valid(row) for row in value):
        raise BenchmarkError("attributions must be a list of objects with \"who\", \"what\" and a nonempty \"not\" list of "
                             f"other names (item {item_id} in {path.name})")
    return tuple(Attribution(row["who"], row["what"], tuple(row["not"])) for row in value)


def _json_items(path: Path, *, suite: bool = False) -> list[JournalItem]:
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
        unfinished = entry.get("not_accomplished", [])
        for field, values in (("key_facts", facts), ("superseded_values", superseded), ("not_accomplished", unfinished)):
            if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
                raise BenchmarkError(f"{field} must be a list of nonempty strings (item {item_id} in {path.name})")
        inferences = entry.get("tempting_inferences", [])
        if not isinstance(inferences, list) or not all(isinstance(e, dict) and isinstance(e.get("value"), str) and e["value"].strip()
                                                       for e in inferences):
            raise BenchmarkError(f"tempting_inferences must be a list of objects with a nonempty \"value\" (item {item_id} in {path.name})")
        attributions = _attributions(entry.get("attributions", []), item_id, path)
        labels: dict[str, str | None] = {}
        for field, allowed in (("category", SUITE_CATEGORIES), ("difficulty", SUITE_DIFFICULTIES)):
            labels[field] = entry.get(field) if suite else None
            if suite and labels[field] not in allowed:
                raise BenchmarkError(f"{field} must be one of {', '.join(allowed)} (item {item_id} in {path.name})")
        if suite and labels["category"] != path.parent.name:
            raise BenchmarkError(f"Item {item_id} has category {labels['category']!r} but is filed under {path.parent.name}/")
        audio_value = entry.get("audio")
        audio: Path | str | None = None
        if audio_value is not None:
            value = _text(audio_value, "audio")
            audio = value if value.startswith(("http://", "https://")) else (path.parent / value).resolve()
            if isinstance(audio, Path) and not audio.is_file():
                raise BenchmarkError(f"Missing audio file for item {item_id}")
        items.append(JournalItem(item_id, raw, reference, tuple(facts), audio, tuple(superseded),
                                 inferred_values=tuple(e["value"] for e in inferences), not_accomplished=tuple(unfinished),
                                 attributions=attributions, category=labels["category"], difficulty=labels["difficulty"]))
    return items


def review_trap_bases(dataset: str) -> dict[str, dict[str, str]]:
    """Source and reference texts of the entries a review-trap set builds on, by entry id.

    Read from the base sets' files, since a candidate may be a reference (the summary) that JournalItem
    does not carry. The base sets are validated by their own loader first.
    """
    texts: dict[str, dict[str, str]] = {}
    for base_set in REVIEW_TRAP_BASES[dataset]:
        valid = {item.id for item in load_dataset(base_set)}
        for file in sorted((BENCH_ROOT / "data" / base_set).glob("*.json")):
            data = json.loads(file.read_text(encoding="utf-8"))
            for row in data if isinstance(data, list) else [data]:
                assert row["id"] in valid, "the base set's loader accepted every record of its files"
                if row["id"] in texts:
                    raise BenchmarkError(f"Review trap base id {row['id']!r} occurs in more than one base set of {dataset}")
                texts[row["id"]] = {"raw_transcript": row["raw_transcript"],
                                    **{field: row[field] for field in REVIEW_CANDIDATE_FIELDS if isinstance(row.get(field), str)}}
    return texts


def review_trap_candidates(row: Any, bases: Mapping[str, Mapping[str, str]], *, dataset: str) -> list[JournalItem]:
    """The review items of one trap row: a clean control and, when the row lists edits, a seeded candidate.

    The row names a base entry. The clean control is one of that entry's reference texts, which has no
    unsupported claims; the seeded candidate is the same text with the row's edits applied. A row without a
    "candidate" field uses the cleaned reference and the ids "<base>-clean" and "<base>-seeded", and must
    list edits. A row that names its candidate ("reference_cleaned" or "reference_summary") gets
    "<base>-cleaned-..." or "<base>-summary-..." ids and may have an empty edits list, which makes it a
    clean control only.
    """
    base_id = row.get("base") if isinstance(row, dict) else None
    base = bases.get(base_id) if isinstance(base_id, str) else None
    edits = row.get("edits") if isinstance(row, dict) else None
    field = row.get("candidate", "reference_cleaned") if isinstance(row, dict) else None
    named = isinstance(row, dict) and "candidate" in row
    if base is None or field not in REVIEW_CANDIDATE_FIELDS or field not in base or not isinstance(edits, list) or (not edits and not named):
        raise BenchmarkError(f"Each review trap of {dataset} needs a base id from {', '.join(REVIEW_TRAP_BASES[dataset])} that has "
                             f"the candidate reference ({' or '.join(REVIEW_CANDIDATE_FIELDS)}; default reference_cleaned) and "
                             f"an edits list, nonempty unless the row names its candidate (row with base {base_id!r})")
    clean = base[field]
    candidate = clean
    seeded: list[SeededError] = []
    for edit in edits:
        fields = [edit.get(key) for key in ("kind", "find", "replace")] if isinstance(edit, dict) else []
        markers = edit.get("markers") if isinstance(edit, dict) else None
        if not fields or not all(isinstance(v, str) and v for v in fields) or not isinstance(markers, list) \
                or not markers or not all(isinstance(m, str) and m.strip() for m in markers):
            raise BenchmarkError(f"Review trap edits for {base_id} need kind, find, replace and markers")
        kind, find, replace = fields
        if candidate.count(find) != 1:
            raise BenchmarkError(f"Review trap text {find!r} must occur exactly once in the candidate for {base_id}")
        candidate = candidate.replace(find, replace)
        seeded.append(SeededError(kind, find, replace, tuple(markers)))
    prefix = f"{base_id}-{field.removeprefix('reference_')}" if named else base_id
    items = [JournalItem(f"{prefix}-clean", base["raw_transcript"], clean, seeded_errors=())]
    if seeded:
        items.append(JournalItem(f"{prefix}-seeded", base["raw_transcript"], candidate, seeded_errors=tuple(seeded)))
    return items


def _review_trap_items(dataset: str, path: Path) -> list[JournalItem]:
    """Review candidates with known answers: every row of the set's JSON files, built on its base sets."""
    bases = review_trap_bases(dataset)
    files = sorted(path.glob("*.json"))
    if not files:
        raise BenchmarkError(f"Review trap set {dataset} has no JSON files in {path}")
    items: list[JournalItem] = []
    for file in files:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise BenchmarkError(f"Cannot read valid review traps JSON: {file}") from None
        for row in data if isinstance(data, list) else [data]:
            items.extend(review_trap_candidates(row, bases, dataset=dataset))
    return items


def load_dataset(dataset: str | Path, *, mode: str = "llm") -> tuple[JournalItem, ...]:
    path = BENCH_ROOT / "data" / str(dataset) if str(dataset) in BUILTIN_SETS else Path(dataset)
    if not path.exists():
        raise BenchmarkError(f"Dataset does not exist: {path}")
    items: list[JournalItem] = []
    if str(dataset) in REVIEW_TRAP_BASES:
        items.extend(_review_trap_items(str(dataset), path))
        files = []
    elif str(dataset) == SUITE:
        files = sorted(file for category in SUITE_CATEGORIES for file in (path / category).glob("*.json"))
        stray = sorted(file.relative_to(path).as_posix() for file in path.rglob("*.json") if file not in files)
        if stray:
            raise BenchmarkError(f"{SUITE} files belong in a category directory ({', '.join(SUITE_CATEGORIES)}); found {stray}")
    else:
        files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    for file in files:
        items.extend(_json_items(file, suite=str(dataset) == SUITE))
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

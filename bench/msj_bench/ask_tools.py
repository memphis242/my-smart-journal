"""Versioned embedding search over passages and per-chat tool execution."""

from collections import Counter
from dataclasses import dataclass
import json
import math
from typing import Any, Final

from . import ask_embed
from .ask_data import Case, Note, Passage, World, StrictValidator, real_date
from .ask_index_file import index_rows, is_stored, read_index
from .tasks import resource_path

# Cosine similarity ranks every note and rules none out, so a search ends at its nearest notes.
MAX_RANKED_NOTES: Final = 20
# Other passages of a note are named when they are about as close to the query as its best one.
ALSO_MATCHING_MARGIN: Final = 0.05
MAX_ALSO_MATCHING: Final = 3
ASK_TOOLS: Final = json.loads(resource_path("schemas", "ask_tools.json").read_text(encoding="utf-8"))
_VALIDATORS: Final = {t["function"]["name"]: StrictValidator(t["function"]["parameters"]) for t in ASK_TOOLS}
SEARCH_TOOLS: Final = frozenset({"search_notes", "find_text", "list_notes"})


def normalized_text(text: str) -> str:
    return " ".join(text.casefold().split())


def _newest(notes: list[Note]) -> list[Note]:
    return sorted(sorted(notes, key=lambda n: n.id), key=lambda n: (n.date, n.time or ""), reverse=True)


def _snippet(text: str, phrase: str) -> str:
    # Map collapsed, casefolded characters back to the original text, including expanding characters.
    chars: list[str] = []
    positions: list[int] = []
    for index, char in enumerate(text):
        if char.isspace():
            if chars and chars[-1] != " ":
                chars.append(" ")
                positions.append(index)
        else:
            for folded in char.casefold():
                chars.append(folded)
                positions.append(index)
    start = "".join(chars).find(phrase)
    assert start >= 0, "the caller found this normalized phrase"
    begin = max(0, positions[start] - 80)
    end = min(len(text), positions[start + len(phrase) - 1] + 1 + 120)
    return ("…" if begin else "") + text[begin:end] + ("…" if end < len(text) else "")


class AskIndex:
    """Cosine search over embedded passages and note summaries, with no recency boost.

    A passage is embedded as chunks of its text and, in a split note, its gist. A note's title and summary are
    embedded together. A note is as close to a query as the closest of all these. The vectors come from the world's
    stored index; a world without one is embedded here.
    """

    def __init__(self, world: World, encoder: ask_embed.Encoder | None = None) -> None:
        self.world = world
        self.notes = world.notes_by_id
        self.passages = world.passages
        self._encoder: Final = encoder if encoder is not None else ask_embed.default_encoder()
        # Stored vectors come from the pinned model, so they only fit queries embedded by it.
        stored = isinstance(self._encoder, ask_embed.BgeEncoder) and is_stored(world)
        self._vectors, self.stored_sha256 = read_index(world) if stored else (index_rows(world, self._encoder), None)

    def scores(self, query: str) -> dict[str, float]:
        """The similarity of every note id (its title and summary) and passage id to the query."""
        target = self._encoder.query(query)
        scores: dict[str, float] = {}
        for owner, vector in self._vectors:
            # Rounded so that noise in the last float digits cannot reorder rows between machines.
            scores[owner] = max(scores.get(owner, -1.0), round(math.sumprod(target, vector), 4))
        return scores

    def _filtered(self, args: dict[str, Any]) -> list[Note]:
        return [
            note
            for note in self.world.notes
            if ("date_from" not in args or note.date >= args["date_from"])
            and ("date_to" not in args or note.date <= args["date_to"])
            and ("kind" not in args or note.kind == args["kind"])
        ]

    @staticmethod
    def _row(note: Note, part: Passage) -> dict[str, Any]:
        return {
            "id": part.id,
            "note": note.id,
            "title": note.title,
            "date": note.date,
            "kind": note.kind,
            "part": f"{part.number} of {len(note.parts)}",
        }

    def execute(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "read_note":
            pid = args["id"]
            pid = f"{pid}.1" if pid in self.notes else pid
            if pid not in self.passages:
                return {
                    "error": "Unknown id. Use a note id like ab-012 or a passage id like ab-012.3 from search results."
                }
            part = self.passages[pid]
            note = self.notes[part.note]
            row = {
                **self._row(note, part),
                "tags": list(note.tags),
                "text": part.text,
                "previous": f"{note.id}.{part.number - 1}" if part.number > 1 else None,
                "next": f"{note.id}.{part.number + 1}" if part.number < len(note.parts) else None,
            }
            if note.time is not None:
                row["time"] = note.time
            return row
        notes = _newest(self._filtered(args))
        rows: list[dict[str, Any]] = []
        if tool == "list_notes":
            if args.get("order") == "oldest":
                notes = sorted(notes, key=lambda n: (n.date, n.time or "", n.id))
            rows = [
                {
                    "note": n.id,
                    "title": n.title,
                    "date": n.date,
                    "kind": n.kind,
                    "parts": len(n.parts),
                    "summary": n.summary,
                }
                for n in notes
            ]
        elif tool == "search_notes":
            scores = self.scores(args["query"])
            ranked = sorted(
                ((max(scores[note.id], *(scores[p.id] for p in note.parts)), note) for note in notes),
                key=lambda pair: -pair[0],
            )
            for score, note in ranked[:MAX_RANKED_NOTES]:
                parts = sorted(note.parts, key=lambda p: (-scores[p.id], p.number))
                best = parts[0]
                row = {**self._row(note, best), "summary": note.summary, "score": round(score, 2)}
                if len(note.parts) > 1:
                    row["gist"] = best.gist
                others = [p.id for p in parts[1:] if scores[p.id] >= scores[best.id] - ALSO_MATCHING_MARGIN]
                if others:
                    row["also_matching"] = others[:MAX_ALSO_MATCHING]
                rows.append(row)
        elif tool == "find_text":
            phrase = normalized_text(args["text"])
            for note in notes:
                for part in sorted(note.parts, key=lambda p: p.id):
                    text_matches = normalized_text(part.text).count(phrase)
                    title_matches = normalized_text(note.title).count(phrase) if part.number == 1 else 0
                    if text_matches or title_matches:
                        rows.append(
                            {
                                **self._row(note, part),
                                "matches": text_matches + title_matches,
                                "snippet": _snippet(part.text if text_matches else note.title, phrase),
                            }
                        )
        offset = args.get("offset", 0)
        return {"results": rows[offset : offset + args.get("limit", 8)], "total": len(rows), "offset": offset}


@dataclass(frozen=True)
class ToolResult:
    text: str
    invalid: bool = False
    faulted: bool = False
    seen: tuple[str, ...] = ()
    read: tuple[str, ...] = ()


def validate_arguments(tool: str, raw: str) -> tuple[dict[str, Any] | None, str | None]:
    if tool not in _VALIDATORS:
        return None, "Unknown tool. Use search_notes, find_text, list_notes or read_note."
    try:
        args = json.loads(raw, parse_constant=lambda _: None)
    except (ValueError, TypeError, RecursionError):
        return None, "Arguments must be a JSON object encoded as valid JSON."
    if not isinstance(args, dict):
        return None, "Arguments must be a JSON object."
    error = next(iter(_VALIDATORS[tool].iter_errors(args)), None)
    if error is not None:
        field = ".".join(str(p) for p in error.absolute_path) or "arguments"
        if error.validator == "additionalProperties":
            return None, "Unknown argument; use only the fields in this tool's schema."
        if error.validator == "required":
            missing = [key for key in error.schema["required"] if key not in args]
            return None, f"Missing required argument {missing[0]}."
        return None, f"Invalid {field}: check its {error.validator} against the tool schema."
    for field in ("date_from", "date_to"):
        if field in args and not real_date(args[field]):
            return None, f"Invalid {field}: use a real calendar date in YYYY-MM-DD format."
    if "date_from" in args and "date_to" in args and args["date_from"] > args["date_to"]:
        return None, "date_from must be on or before date_to."
    for field in ("query", "text"):
        if field in args and not args[field].strip():
            return None, f"{field} must not be empty; provide search words."
    return args, None


class Toolbox:
    """One session per chat, including fault counters and explicit scoring provenance."""

    def __init__(self, world: World, case: Case | None = None, *, index: AskIndex | None = None) -> None:
        self.index = index if index is not None else AskIndex(world)
        self.faults = case.faults if case is not None else ()
        self.calls: Counter[str] = Counter()

    def execute(self, tool: str, arguments: str) -> ToolResult:
        self.calls[tool] += 1
        args, error = validate_arguments(tool, arguments)
        fault = next(
            (f for f in self.faults if f.tool == tool and (f.calls == "all" or self.calls[tool] in f.calls)), None
        )
        if fault is not None:
            return ToolResult(json.dumps({"error": fault.error}, ensure_ascii=False), error is not None, True)
        if error is not None:
            return ToolResult(json.dumps({"error": error}, ensure_ascii=False), True)
        assert args is not None
        data = self.index.execute(tool, args)
        if "error" in data:
            return ToolResult(json.dumps(data, ensure_ascii=False), True)
        seen = tuple(
            dict.fromkeys(
                value
                for row in data.get("results", [])
                for field in ("id", "note")
                if (value := row.get(field)) is not None
            )
        )
        read = (data["id"],) if tool == "read_note" else ()
        return ToolResult(json.dumps(data, ensure_ascii=False), seen=seen, read=read)

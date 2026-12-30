"""Cached rubric judging of fictional Ask transcripts through the shared judge engine."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date
import json
import os
from pathlib import Path
from typing import Any, Final

from .ask_data import Case, StrictValidator, Turn, World
from .ask_metrics import composite_score, score_components, tool_calls
from .leak_judge import (
    DEFAULT_CONCURRENCY, JUDGE_EFFORT, JUDGE_MAX_TOKENS, JUDGE_MODEL,
    CachedJudge, Candidate, JudgeCache, JudgeClient, JudgeReplyError, JudgeUnavailable, Judgement,
    _check_judge_choice, anthropic_client, locate_quote, request_key,
)
from .runpod_client import BenchmarkError
from .tasks import resource_path

JUDGEABLE_DATASETS: Final = frozenset({"ask-suite"})
RETRIEVED_CHARS: Final = 40_000
VERDICTS_FILE: Final = "ask-judge-verdicts.jsonl"
SUMMARY_FILE: Final = "ask-judge-summary.json"
RUBRIC_KINDS: Final = ("must", "must_not", "nice")
VERDICT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "items": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"index": {"type": "integer"}, "quote": {"type": "string"},
                           "reason": {"type": "string"}, "holds": {"type": "boolean"}},
            "required": ["index", "quote", "reason", "holds"],
        }},
        "unsupported": {"type": "array", "maxItems": 5, "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"quote": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["quote", "reason"],
        }},
    },
    "required": ["items", "unsupported"],
}


def rubric_items(turn: Turn) -> tuple[tuple[str, str], ...]:
    return tuple((kind, text) for kind in RUBRIC_KINDS for text in getattr(turn.rubric, kind))


def _passage_ids(world: World, ids: set[str]) -> set[str]:
    return {p.id for p in world.passages.values() if p.id in ids or p.note in ids}


def evidence_ids(world: World, turn: Turn) -> set[str]:
    """The passages that hold the truth about the turn's question."""
    return _passage_ids(world, {value for entry in turn.evidence for value in entry.ids})


def related_ids(world: World, turn: Turn) -> set[str]:
    """Passages the judge needs besides the evidence: the traps (stale, rejected, look-alike) and the turn's
    `context` (what a fuller answer may draw on). They are not scored as evidence."""
    ids = {value for trap in turn.traps for value in trap.ids} | set(turn.context)
    return _passage_ids(world, ids) - evidence_ids(world, turn)


def _block(tag: str, text: str) -> str:
    return f"<{tag}>\n{text}\n</{tag}>"


def retrieved_text(
    turns: Sequence[Mapping[str, Any]], excluded: set[str], *, cap: int = RETRIEVED_CHARS
) -> str:
    """The assistant's tool calls with their outcomes, then the results themselves: full reads before rows.

    The call list is always kept, so that the judge can check what the answer says about its own searching ("I
    found nothing for April"). When the cap is reached the oldest rows go first.
    """
    reads: list[str] = []
    rows: list[str] = []
    calls: list[str] = []
    fields = ("id", "note", "title", "date", "kind", "text", "summary", "gist", "snippet")
    for number, call in enumerate(tool_calls(turns), 1):
        line = f"{number}. {call['name']} {call.get('arguments', '')} -> "
        if call.get("invalid") or call.get("faulted"):
            calls.append(line + ("invalid call" if call.get("invalid") else "tool error"))
            continue
        try:
            result = json.loads(call["result"])
        except (ValueError, TypeError):
            result = None
        if not isinstance(result, dict):
            calls.append(line + "unreadable result")
            continue
        full = call["name"] == "read_note"
        calls.append(line + ("one passage" if full else f"{len(result.get('results', []))} row(s)"))
        for row in [result] if full else result.get("results", []):
            if not isinstance(row, dict):
                continue
            pid = row.get("id", row.get("note"))
            if pid in excluded or (pid and "." not in pid and any(p.startswith(pid + ".") for p in excluded)):
                continue
            text = json.dumps({k: row[k] for k in fields if k in row}, ensure_ascii=False)
            (reads if full else rows).append(text)
    omitted_rows = omitted_reads = 0
    while True:
        note = f"Omitted {omitted_rows} result row(s) and {omitted_reads} read passage(s) because of the character cap."
        text = "\n".join(["Tool calls:", *calls, note, "Read passages:", *reads, "Search result rows:", *rows])
        if len(text) <= cap or not (rows or reads):
            return text
        if rows:
            rows.pop(0)
            omitted_rows += 1
        else:
            reads.pop(0)
            omitted_reads += 1


def build_request(
    world: World, case: Case, turn_index: int, records: Sequence[Mapping[str, Any]], *,
    model: str = JUDGE_MODEL, effort: str = JUDGE_EFFORT, retrieved_cap: int = RETRIEVED_CHARS,
) -> dict[str, Any]:
    """Build the tagged input blocks: first those every answer to this turn shares (date, preferences, question,
    evidence, related passages, rubric), marked as the cached prefix, then those of this one chat (conversation, retrieved, answer)."""
    _check_judge_choice(model, effort)
    turn = case.turns[turn_index]
    shared = [
        _block("today", f"{world.today} ({date.fromisoformat(world.today).strftime('%A')})"),
        _block("owner", world.owner),
    ]
    if case.preferences:
        shared.append(_block("preferences", case.preferences))
    truth, related = evidence_ids(world, turn), related_ids(world, turn)
    ids = truth | related

    def passages(wanted: set[str]) -> str:
        rows = []
        for pid, part in world.passages.items():
            if pid in wanted:
                note = world.notes_by_id[part.note]
                rows.append(json.dumps({"id": pid, "title": note.title, "date": note.date,
                                        "kind": note.kind, "text": part.text}, ensure_ascii=False))
        return "\n".join(rows)

    conversation = "\n\n".join(
        f"User: {t['user']}\nAssistant: {t.get('answer', '')}" for t in records[:turn_index]
    )
    shared += [
        _block("question", turn.user), _block("evidence", passages(truth)), _block("related", passages(related)),
        _block("rubric", "\n".join(f"{i}. {text}" for i, (_, text) in enumerate(rubric_items(turn), 1))),
    ]
    rest = [
        _block("conversation", conversation),
        _block("retrieved", retrieved_text(records[:turn_index + 1], ids, cap=retrieved_cap)),
        _block("answer", records[turn_index].get("answer", "")),
    ]
    return {
        "model": model, "max_tokens": JUDGE_MAX_TOKENS, "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": VERDICT_SCHEMA}},
        "system": [{"type": "text", "text": resource_path("prompts", "ask_judge.txt").read_text().strip(),
                    "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "\n\n".join(shared), "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "\n\n".join(rest)},
        ]}],
    }


@dataclass(frozen=True)
class ItemVerdict:
    index: int
    kind: str
    text: str
    holds: bool
    quote: str
    reason: str


@dataclass(frozen=True)
class Unsupported:
    quote: str
    reason: str


@dataclass(frozen=True)
class Verdicts:
    items: tuple[ItemVerdict, ...]
    unsupported: tuple[Unsupported, ...]
    unlocated: int = 0


def validated_verdicts(raw: Any, turn: Turn, answer: str) -> Verdicts:
    if next(StrictValidator(VERDICT_SCHEMA).iter_errors(raw), None) is not None:
        raise JudgeReplyError("reply violates the Ask verdict schema")
    items = rubric_items(turn)
    if [row["index"] for row in raw["items"]] != list(range(1, len(items) + 1)):
        raise JudgeReplyError(f"reply must judge exactly {len(items)} rubric items in order")
    candidate = Candidate(answer, (("answer", answer),))
    verdicts = []
    for row, (kind, text) in zip(raw["items"], items, strict=True):
        # A verdict that an item holds must be auditable: its quote is in the answer (or empty, for an item about
        # form). A verdict that it does not hold keeps whatever nearest passage the judge named.
        if row["holds"] and row["quote"] and locate_quote(row["quote"], candidate) is None:
            raise JudgeReplyError(f"rubric item {row['index']} is said to hold but its quote is not in the answer")
        if not row["reason"].strip():
            raise JudgeReplyError(f"rubric item {row['index']} has no reason")
        verdicts.append(ItemVerdict(row["index"], kind, text, row["holds"], row["quote"], row["reason"]))
    unsupported = []
    unlocated = 0
    for row in raw["unsupported"]:
        if locate_quote(row["quote"], candidate) is None:
            unlocated += 1
        elif not row["reason"].strip():
            raise JudgeReplyError("unsupported statement has no reason")
        else:
            unsupported.append(Unsupported(**row))
    return Verdicts(tuple(verdicts), tuple(unsupported), unlocated)


def judged_components(metrics: Mapping[str, Any], verdicts: Verdicts, *, status: str = "ok") -> dict[str, float]:
    totals = {kind: sum(v.kind == kind for v in verdicts.items) for kind in RUBRIC_KINDS}
    held = {kind: sum(v.kind == kind and v.holds for v in verdicts.items) for kind in RUBRIC_KINDS}
    # Agent and length scores are computed from the same transcript as the offline score.
    fidelity = score_components(
        key_facts_total=totals["must"],
        key_facts_found=held["must"],
        errors=len(metrics["forbidden_mentions"]) + held["must_not"] + min(3, len(verdicts.unsupported)),
        status=status,
    )["fidelity"]
    if status != "ok":
        return {key: 0.0 for key in ("fidelity", "conciseness", "agentic")}
    return {"fidelity": fidelity, "conciseness": metrics.get("conciseness", metrics["length_factor"]),
            "agentic": metrics.get("agentic", metrics["budget_factor"])}


def judged_score(metrics: Mapping[str, Any], verdicts: Verdicts, *, status: str = "ok") -> float:
    return composite_score(judged_components(metrics, verdicts, status=status))


@dataclass(frozen=True)
class JudgeTurn:
    world: World
    case: Case
    turn_index: int
    records: Sequence[Mapping[str, Any]]


@dataclass(frozen=True)
class _Request:
    turn: Turn
    answer: str
    request: dict[str, Any]
    key: str

    @property
    def shared_prefix(self) -> str:
        return self.request["messages"][0]["content"][0]["text"]


def ask_client() -> Any:
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        raise JudgeUnavailable("The Ask judge has uncached verdicts and ANTHROPIC_API_KEY is not set. Export the key "
                               "or use --ask-judge procedural for an offline report")
    return anthropic_client()


class AskJudge(CachedJudge[_Request, Verdicts]):
    """Rubric validation and persistence on the leak judge's request engine."""

    private_errors: bool = True

    def __init__(
        self, cache: JudgeCache, *, client_factory: Callable[[], JudgeClient] = ask_client,
        fresh: bool = False, concurrency: int = DEFAULT_CONCURRENCY, model: str = JUDGE_MODEL,
        effort: str = JUDGE_EFFORT,
    ) -> None:
        super().__init__(cache, client_factory=client_factory, fresh=fresh, concurrency=concurrency,
                         model=model, effort=effort)

    def judge(self, turns: Sequence[JudgeTurn]) -> list[Judgement[Verdicts]]:
        built = []
        for target in turns:
            request = build_request(target.world, target.case, target.turn_index, target.records,
                                    model=self.model, effort=self.effort)
            built.append(_Request(target.case.turns[target.turn_index], target.records[target.turn_index]["answer"],
                                  request, request_key(request)))
        return self._judge_built(built)

    def _validate(self, case: _Request, raw: Any) -> Verdicts:
        return validated_verdicts(raw, case.turn, case.answer)

    def _cache_payload(self, verdicts: Verdicts) -> dict[str, Any]:
        return {"ask_verdicts": {
            "items": [{key: getattr(v, key) for key in ("index", "quote", "reason", "holds")} for v in verdicts.items],
            "unsupported": [asdict(v) for v in verdicts.unsupported],
        }, "unlocated": verdicts.unlocated}

    def _stored_payload(self, entry: Mapping[str, Any]) -> Any:
        return entry.get("ask_verdicts")

    def _from_cache(self, case: _Request) -> Judgement[Verdicts] | None:
        result = super()._from_cache(case)
        if result is None:
            return None
        entry = self.cache.read(case.key)
        count = entry.get("unlocated", 0) if entry else 0
        if type(count) is not int or count < 0:
            self.cache.quarantine(case.key, "has an invalid unlocated count")
            return None
        assert result.verdicts is not None
        return replace(result, verdicts=replace(result.verdicts, unlocated=count))


def write_private(path: Path, text: str) -> None:
    """Create report artifacts with private permissions from the first write."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
    except OSError:
        raise BenchmarkError(f"Cannot write {path.name}; use a writable --out-dir outside the source tree. "
                             "Received judge verdicts remain in the cache") from None

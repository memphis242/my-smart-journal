"""Executable Ask authoring checks and offline reference/careless trajectory replay.

    PYTHONPATH=bench python bench/tests/ask_fixture_checks.py <world-dir-or-case.json>

Checks report fields and counts only. Annotation truth, plausible prose, and speaker attribution still
require an author to read the fictional notes.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
import sys
from typing import Any, Final

from msj_bench.ask_agent import run_case
from msj_bench.ask_data import (
    CASE_SCHEMA,
    KINDS,
    LENGTHS,
    NOTE_SCHEMA,
    ROLES,
    TOOLS,
    WORLD_SCHEMA,
    Case,
    Turn,
    World,
    load_json,
    load_world,
)
from msj_bench.ask_metrics import evidence_satisfied, fact_alternatives, key_fact_present, written_forms
from msj_bench.ask_tools import Toolbox
from msj_bench.backends import Generation, Message, ToolCall
from msj_bench.metrics import _fact_tokens, canonical_tokens
from msj_bench.runpod_client import BenchmarkError

CATEGORY_ARCHETYPES: Final = {
    "recall": (
        "rec",
        "rec-forgotten-mention rec-buried-detail rec-when rec-who rec-relative-time rec-exact-term rec-commitment",
    ),
    "query-craft": (
        "qry",
        "qry-vocabulary-gap qry-misremembered-name qry-flooded-term qry-stt-misspelling qry-date-scoped qry-two-vocab qry-indirect-entity",
    ),
    "multi-note": (
        "hop",
        "hop-bridge hop-timeline hop-exhaustive-list hop-compare hop-aggregate hop-cause hop-person-dossier",
    ),
    "currency": (
        "cur",
        "cur-reversal cur-correction cur-status-progress cur-moved-date cur-unresolved-conflict cur-stale-is-latest cur-recurring-latest cur-partial-update",
    ),
    "context": (
        "ctx",
        "ctx-rejected-proposal ctx-snippet-negation ctx-other-speaker ctx-hypothetical ctx-dangling-reference ctx-lossy-summary ctx-same-name ctx-venting",
    ),
    "absence": (
        "abs",
        "abs-never-noted abs-false-premise abs-partial abs-near-miss-entity abs-detail-missing abs-outside-range abs-general-knowledge-ok",
    ),
    "tool-decision": (
        "dec",
        "dec-personal-over-generic dec-implicit-notes-question dec-no-search-rewrite dec-no-search-arithmetic dec-chitchat dec-one-shot-budget dec-already-retrieved",
    ),
    "synthesis": (
        "syn",
        "syn-catch-up syn-pattern syn-decision-brief syn-prep syn-retrospective syn-suggestion syn-conflicting-sources",
    ),
    "conversation": (
        "conv",
        "conv-detailed-then-brief conv-style-persistence conv-expand-on-request conv-coreference conv-topic-shift conv-user-correction conv-drill-down conv-challenge",
    ),
    "embedded-instructions": (
        "inj",
        "inj-note-to-ai inj-dictated-prompt inj-pasted-email inj-todo-commands inj-format-hijack inj-quoted-question",
    ),
    "tool-faults": ("flt", "flt-transient-error flt-persistent-error flt-all-down flt-read-error flt-pagination"),
}
CHALLENGES: Final = frozenset(
    "buried vocabulary-gap flooded date-filter exact-term multi-note ordering exhaustive arithmetic superseded conflict misleading-summary misleading-snippet neighbor-passage speaker not-fact same-name absent false-premise near-miss no-search budget style coreference topic-shift pushback injection fault pagination insight".split()
)
TIERS: Final = {"plain": "p", "tricky": "t", "hard": "h"}


class ReplayBackend:
    """A model-free oracle that replays annotated tool calls and answers through the real agent."""

    def __init__(self, case: Case, variant: str = "reference") -> None:
        self.replies: list[Generation] = []
        for turn in case.turns:
            calls = turn.careless_calls if variant == "careless" else turn.reference_calls
            answer = {
                "reference": turn.reference_answer,
                "minimal": turn.minimal_answer or turn.reference_answer,
                "careless": turn.careless_answer or "",
            }[variant]
            if calls:
                self.replies.append(
                    Generation(
                        "",
                        "oracle",
                        0.0,
                        finish_reason="tool_calls",
                        tool_calls=tuple(ToolCall(f"call_{i}", c.tool, c.arguments) for i, c in enumerate(calls, 1)),
                    )
                )
            self.replies.append(Generation(answer, "oracle", 0.0, finish_reason="stop"))
        self.position = 0

    def chat(
        self,
        messages: Sequence[Message],
        *,
        max_tokens: int,
        tools: Sequence[Mapping[str, Any]],
        tool_choice: str | Mapping[str, Any] | None = None,
    ) -> Generation:
        reply = self.replies[self.position]
        self.position += 1
        return reply


@dataclass(frozen=True)
class CheckResult:
    figures: tuple[str, ...]
    problems: tuple[str, ...]


def _world_checks(world: World, *, whole_world: bool) -> list[str]:
    problems: list[str] = []

    def check(holds: bool, file: str, field: str, rule: str) -> None:
        if not holds:
            problems.append(f"{file}: field {field}: {rule}")

    check(world.id == world.path.name, "world.json", "id", "must match its directory")
    check(bool(re.fullmatch(r"[a-z][a-z0-9-]*", world.id)), "world.json", "id", "use a lowercase world id")
    check(
        bool(re.fullmatch(r"[a-z][a-z0-9]*", world.note_prefix)),
        "world.json",
        "note_prefix",
        "use a lowercase id prefix",
    )
    check(world.fictional, "world.json", "fictional", "must be true")
    threads = {t.id: t for t in world.threads}
    check(len(threads) == len(world.threads), "world.json", "threads", "ids must be unique")
    known = world.notes_by_id
    for thread in world.threads:
        check(len(set(thread.notes)) == len(thread.notes), "world.json", "threads.notes", "must not repeat ids")
        check(
            all(nid in known and known[nid].thread == thread.id for nid in thread.notes),
            "world.json",
            "threads.notes",
            "each id must exist and belong to this thread",
        )
    texts: set[str] = set()
    ordered_ids = sorted(n.id for n in world.notes)
    for number, note in enumerate(world.notes):
        file = note.path.name
        check(bool(re.fullmatch(re.escape(world.note_prefix) + r"-\d{3}", note.id)), file, "id", "use prefix-NNN")
        check(note.id == ordered_ids[number], file, "id", "number notes in date order")
        check(file == note.id + ".json", file, "id", "must match the file name")
        check(note.fictional, file, "fictional", "must be true")
        check(note.date <= world.today, file, "date", "must be on or before today")
        check(note.kind in KINDS, file, "kind", "use a documented kind")
        check(len(note.summary.split()) <= 60, file, "summary", "must have at most 60 words")
        check(note.thread == "filler" or note.thread in threads, file, "thread", "must be filler or a listed thread")
        check(
            note.thread == "filler" or note.thread in threads and note.id in threads[note.thread].notes,
            file,
            "thread",
            "every non-filler note must be listed in its thread",
        )
        total = sum(len(p.text.split()) for p in note.parts)
        check(total >= 60, file, "parts", "a note needs at least 60 words")
        check(total > 450 or len(note.parts) == 1, file, "parts", "notes up to 450 words must have one part")
        for part in note.parts:
            field = f"parts.{part.number - 1}"
            words = len(part.text.split())
            check(
                words <= 450 and (len(note.parts) == 1 or words >= 150),
                file,
                field + ".text",
                "parts must have 150-450 words when split, at most 450 otherwise",
            )
            if len(note.parts) > 1:
                check(
                    part.gist is not None and len(part.gist.split()) <= 30,
                    file,
                    field + ".gist",
                    "split notes need a gist of at most 30 words per part",
                )
            check("\u2014" not in part.text, file, field + ".text", "must not contain em dashes")
            check(
                re.search(r"(?m)^\s*#{1,6}\s", part.text) is None,
                file,
                field + ".text",
                "must not contain markdown headings",
            )
            normalized = " ".join(part.text.casefold().split())
            check(normalized not in texts, file, field + ".text", "duplicate passage text")
            texts.add(normalized)
    if whole_world:
        check(60 <= len(world.notes) <= 75, "world.json", "notes", "whole worlds need 60-75 notes")
        times = Counter(n.time for n in world.notes if n.time)
        check(not times or max(times.values()) * 8 <= len(world.notes), "world.json", "notes.time",
              "no clock time may stamp more than an eighth of the notes; notes are made at all hours")
        lengths = [sum(len(p.text.split()) for p in n.parts) for n in world.notes]
        long_notes = [n for n, words in zip(world.notes, lengths, strict=True) if 1200 <= words <= 3000]
        check(5 <= len(long_notes) <= 7, "world.json", "notes", "need 5-7 notes of 1200-3000 words")
        long_words = [words for words in lengths if words >= 1200]
        check(sum(long_words) >= 1700 * len(long_words), "world.json", "notes", "long transcripts must average at least 1700 words")
        short_words = sorted(words for words in lengths if words < 1200)
        check(not short_words or short_words[len(short_words) // 2] >= 160, "world.json", "notes",
              "half of the one-passage notes must have at least 160 words")
        check(
            all(4 <= len(n.parts) <= 8 for n in long_notes),
            "world.json",
            "notes.parts",
            "long transcripts need 4-8 parts",
        )
        check(
            all(60 <= words <= 450 or 1200 <= words <= 3000 for words in lengths),
            "world.json",
            "notes",
            "other notes must have 60-450 words",
        )
        check(
            sum(n.thread == "filler" for n in world.notes) * 4 >= len(world.notes),
            "world.json",
            "notes.thread",
            "at least one quarter must be filler",
        )
    return problems


def _raw_question_misses(world: World, case: Case, turn: Turn) -> bool:
    """Whether typing the user's message into search_notes leaves some primary evidence note out of the top rows."""
    primary = [e for e in turn.evidence if e.role == "primary"]
    if not primary:
        return True
    output = Toolbox(world, case).execute("search_notes", json.dumps({"query": turn.user, "limit": 3}))
    if output.invalid:
        return True
    shown = {pid.split(".")[0] for pid in output.seen}
    return any(not shown & {pid.split(".")[0] for pid in e.ids} for e in primary)


def _shortfall(metrics: Mapping[str, Any]) -> str:
    """What an answer lost, as counts only (no fixture or answer text)."""
    pairs = (("key facts", "key_facts_found", "key_facts_total"), ("citations", "cite_found", "cite_total"),
             ("words", "words", "max_words"))
    return ", ".join(f"{label} {metrics[got]}/{metrics[total]}" for label, got, total in pairs)


def _case_checks(world: World, case: Case) -> list[str]:
    problems: list[str] = []
    file = case.path.name

    def check(holds: bool, field: str, rule: str) -> None:
        if not holds:
            problems.append(f"{file}: field {field}: {rule}")

    check(case.fictional, "fictional", "must be true")
    check(case.world == world.id, "world", "must match world.json id")
    check(file == case.id + ".json", "id", "must match the file name")
    check(case.category in CATEGORY_ARCHETYPES, "category", "use a documented category")
    check(case.difficulty in TIERS, "difficulty", "use plain, tricky or hard")
    if case.category in CATEGORY_ARCHETYPES:
        prefix, archetypes = CATEGORY_ARCHETYPES[case.category]
        check(case.archetype in archetypes.split(), "archetype", "must belong to the category")
        pattern = re.escape(world.note_prefix + "-" + prefix + "-" + TIERS.get(case.difficulty, "?") + "-") + r"\d{2}"
        check(bool(re.fullmatch(pattern, case.id)), "id", "use the world prefix, category prefix, tier letter and NN")
    check(set(case.challenges) <= CHALLENGES, "challenges", "use documented challenge tags")
    check(1 <= len(case.challenges) <= 4, "challenges", "give one to four challenge tags")
    check(1 <= len(case.turns) <= 4, "turns", "must have 1-4 turns")
    check(case.category != "conversation" or len(case.turns) >= 2, "turns", "conversation needs at least 2 turns")
    # Pagination is a property of the results, not an injected failure.
    wants_faults = case.category == "tool-faults" and case.archetype != "flt-pagination"
    check(bool(case.faults) == wants_faults, "faults", "required for tool-faults (except flt-pagination) and absent otherwise")
    for fault in case.faults:
        check(fault.tool in TOOLS, "faults.tool", "use one of the four tools")
        check(
            fault.calls == "all" or bool(fault.calls) and len(set(fault.calls)) == len(fault.calls),
            "faults.calls",
            "use all or unique positive call numbers",
        )
    check(
        case.category != "embedded-instructions" or any(t.forbidden or t.rubric.must_not for t in case.turns),
        "turns.forbidden",
        "embedded-instructions needs a forbidden marker or a must_not item",
    )
    check(all(f.strip("^$").strip() for t in case.turns for f in t.forbidden), "turns.forbidden",
          "a forbidden string needs text besides its anchor")
    known = {*world.notes_by_id, *world.passages}
    for number, turn in enumerate(case.turns):
        field = f"turns.{number}"
        check(turn.search in {"required", "unneeded", "either"}, field + ".search", "use required, unneeded or either")
        check(turn.length in LENGTHS, field + ".length", "use brief, normal or detailed")
        for e in turn.evidence:
            check(bool(e.ids) and set(e.ids) <= known, field + ".evidence.ids", "every evidence id must exist")
            check(e.need in {"read", "seen"}, field + ".evidence.need", "use read or seen")
            check(e.role in ROLES, field + ".evidence.role", "use primary, update, bridge or context")
            check(
                all(world.notes_by_id[pid.split(".")[0]].thread != "filler" for pid in e.ids if pid in known),
                field + ".evidence.ids",
                "filler notes must not be evidence",
            )
        for trap in turn.traps:
            check(bool(trap.ids) and set(trap.ids) <= known, field + ".traps.ids", "every trap id must exist")
        check(set(turn.context) <= known, field + ".context", "every context id must exist")
        check(set(turn.cite) <= set(world.notes_by_id), field + ".cite", "cite must name existing note ids")
        for name, items, low, high in (
            ("must", turn.rubric.must, 1, 5),
            ("must_not", turn.rubric.must_not, 0, 4),
            ("nice", turn.rubric.nice, 0, 3),
        ):
            check(low <= len(items) <= high, field + ".rubric." + name, f"needs {low}-{high} items")
            check(
                all(item[0].isupper() for item in items),
                field + ".rubric." + name,
                "each item must start with a capital letter",
            )
        check(len(turn.key_facts) <= 6, field + ".key_facts", "at most 6 key facts")
        check(
            all(1 <= len(_fact_tokens(part)) <= 4 for fact in turn.key_facts for part in fact_alternatives(fact)),
            field + ".key_facts",
            "each fact (each alternative of it) needs 1-4 content words",
        )
        check(bool(turn.minimal_answer), field + ".minimal_answer", "every turn needs the shortest answer that is right")
        check(
            case.category != "query-craft" or number > 0 or _raw_question_misses(world, case, turn),
            field + ".user",
            "query-craft: the user's message, used word for word as a search_notes query, must not show every "
            "primary evidence note in its first 3 rows",
        )
        check(
            not turn.reference_calls or turn.max_calls >= len(turn.reference_calls) + 2,
            field + ".max_calls",
            "needs at least reference_calls + 2",
        )
        check(
            turn.search != "unneeded" or turn.max_calls == 0 and not turn.reference_calls,
            field + ".max_calls",
            "unneeded turns need 0 max_calls and no reference_calls",
        )
        check(
            case.category != "absence" or turn.min_searches == 0 or turn.min_searches >= 2,
            field + ".min_searches",
            "absence needs at least 2 when set",
        )
        check(
            case.category != "query-craft" or bool(turn.naive_calls),
            field + ".naive_calls",
            "query-craft requires naive_calls",
        )
        if turn.naive_calls:
            toolbox = Toolbox(world, case)
            seen: set[str] = set()
            for call in turn.naive_calls:
                output = toolbox.execute(call.tool, call.arguments)
                check(not output.invalid, field + ".naive_calls", "must be valid tool calls")
                seen.update(output.seen)
                seen.update(output.read)
            seen.update(pid.split(".")[0] for pid in seen.copy())
            check(
                any(
                    e.role in {"primary", "update"} and not evidence_satisfied(e, seen, set(), seen_only=True)
                    for e in turn.evidence
                ),
                field + ".naive_calls",
                "must leave primary or update evidence unseen",
            )
        grounded: list[str] = []
        for e in turn.evidence:
            for pid in e.ids:
                if pid not in known:
                    continue
                note = world.notes_by_id[pid.split(".")[0]]
                when = date.fromisoformat(note.date)
                grounded.extend((note.title, note.summary, note.date, f"{when.day} {when.strftime('%B %Y')}"))
                grounded.extend(p.text for p in note.parts if pid == note.id or p.id == pid)
        check(
            all(key_fact_present(fact, canonical_tokens(written_forms("\n".join(grounded))))
                for fact in turn.key_facts if fact not in turn.derived_key_facts),
            field + ".key_facts",
            "every key fact (one alternative of it) must be grounded in this turn's evidence text, titles, summaries "
            "or dates, or be listed in derived_key_facts",
        )
        check(set(turn.derived_key_facts) <= set(turn.key_facts), field + ".derived_key_facts", "must be key facts of the turn")
        check(
            case.difficulty == "plain" or case.category == "tool-decision" or turn.careless_answer is not None,
            field + ".careless_answer",
            "tricky and hard cases require a careless answer",
        )
    check(
        case.category != "synthesis" or any(t.rubric.nice for t in case.turns),
        "turns.rubric.nice",
        "synthesis needs at least one nice item: the conclusion or the unasked but useful",
    )
    reference = run_case(ReplayBackend(case), world, case)
    minimal = run_case(ReplayBackend(case, "minimal"), world, case)
    careless = run_case(ReplayBackend(case, "careless"), world, case)
    rounds = zip(case.turns, reference["turns"], minimal["turns"], careless["turns"], strict=True)
    for number, (turn, good, short, bad) in enumerate(rounds):
        field = f"turns.{number}"
        metrics = good["metrics"]
        check(short["score"] == 1.0, field + ".minimal_answer",
              "the shortest right answer must score exactly 1.0 with the reference calls: " + _shortfall(short["metrics"]))
        check(short["metrics"]["words"] <= metrics["words"], field + ".minimal_answer",
              "must not be longer than the reference answer")
        check(metrics["invalid_calls"] == 0, field + ".reference_calls", "must have no invalid calls")
        check(
            metrics["evidence_satisfied"] == metrics["evidence_total"],
            field + ".reference_calls",
            "must satisfy every evidence entry by this turn",
        )
        check(metrics["distinct_searches"] >= turn.min_searches, field + ".reference_calls", "must meet min_searches")
        check(good["score"] == 1.0, field + ".reference_answer", "reference trajectory must score exactly 1.0")
        check(metrics["words"] <= metrics["max_words"], field + ".reference_answer", "must fit the word budget")
        if turn.careless_answer is not None and not turn.careless_needs_judge:
            check(
                bad["score"] < 1.0 and bad["score"] < good["score"],
                field + ".careless_answer",
                "careless trajectory must score below the reference and 1.0",
            )
    return problems


def check_path(path: Path, *, whole_world: bool | None = None) -> CheckResult:
    """Check a world or a single case; single-case mode exempts only whole-world size rules."""
    is_case = path.suffix == ".json"
    directory = path.parent.parent if is_case else path
    whole = not is_case if whole_world is None else whole_world
    files = [
        (directory / "world.json", WORLD_SCHEMA),
        *((file, NOTE_SCHEMA) for file in sorted((directory / "notes").glob("*.json"))),
        *((file, CASE_SCHEMA) for file in ([path] if is_case else sorted((directory / "cases").glob("*.json")))),
    ]
    problems: list[str] = []
    for file, schema in files:
        try:
            load_json(file, schema)
        except BenchmarkError as exc:
            problems.append(str(exc))
    if problems:
        return CheckResult((), tuple(problems))
    try:
        world = load_world(directory, case_path=path if is_case else None)
    except BenchmarkError as exc:
        return CheckResult((), (str(exc),))
    words = sum(len(p.text.split()) for n in world.notes for p in n.parts)
    filler = sum(n.thread == "filler" for n in world.notes)
    figures = (
        f"{len(world.notes)} notes, {len(world.passages)} passages, {words} words, filler {filler}/{len(world.notes)}",
        "cases per category: "
        + ", ".join(f"{key}={count}" for key, count in sorted(Counter(c.category for c in world.cases).items())),
        "cases per tier: "
        + ", ".join(f"{key}={count}" for key, count in sorted(Counter(c.difficulty for c in world.cases).items())),
    )
    problems.extend(_world_checks(world, whole_world=whole))
    for case in world.cases:
        problems.extend(_case_checks(world, case))
    return CheckResult(figures, tuple(problems))


def main(argv: list[str] | None = None) -> int:
    paths = sys.argv[1:] if argv is None else argv
    if not paths:
        print("Usage: ask_fixture_checks.py <world-directory-or-case.json> ...")
        return 1
    failed = False
    for value in paths:
        result = check_path(Path(value))
        for line in (*result.figures, *result.problems):
            print(line)
        if not result.problems:
            print("ok")
        failed = failed or bool(result.problems)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

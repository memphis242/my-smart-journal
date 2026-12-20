"""Self-consistency checks for the hard sets: every annotation must be scorable by the metrics.

A fixture passes when its reference ("perfect") answer earns a perfect score from the deterministic metrics
and a deliberately flawed answer is penalised. The checks cannot tell whether an annotation is true to the
entry text; that needs a reader. They only guarantee that a true annotation can be scored.

Run them on files while writing fixtures (prints every problem; exit status 1 when there is one):

    PYTHONPATH=bench python bench/tests/hard_fixture_checks.py bench/data/compile-hard/compile-hard-01.json ...

A file's set is its directory name.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any, Final

from jsonschema import Draft202012Validator

from msj_bench.datasets import (BENCH_ROOT, REVIEW_CANDIDATE_FIELDS, REVIEW_TRAP_BASES, CompileItem, JournalItem,
                                review_trap_candidates)
from msj_bench.metrics import (CLAIM_SPLIT_RE, STOPWORDS, _fact_tokens, canonical_tokens, compile_metrics, fact_present,
                               faithfulness_guard, leaked_phrases, llm_metrics, phrase_present, review_metrics,
                               superseded_mentions)
from msj_bench.runpod_client import BenchmarkError
from msj_bench.tasks import compile_schema, compile_schema_for


@dataclass(frozen=True)
class JournalLimits:
    words: tuple[int, int]
    min_key_facts: int
    min_superseded: int
    min_inferences: int
    needs_cleaned: bool
    max_summary_ratio: float


JOURNAL_LIMITS: Final[Mapping[str, JournalLimits]] = {
    "synthetic-hard": JournalLimits((220, 560), 14, 3, 2, True, 0.65),
    "synthetic-long-hard": JournalLimits((1900, 6000), 40, 6, 4, False, 0.35),
}
COMPILE_HARD: Final = "compile-hard"
REVIEW_HARD: Final = "review-traps-hard"
COMPILE_ENTRIES: Final = (10, 20)
COMPILE_ENTRY_WORDS: Final = (60, 320)
COMPILE_MIN_KEY_FACTS: Final = 24
COMPILE_MIN_TRAPS: Final = 6
COMPILE_MIN_TRAP_KINDS: Final = 4
# How far apart a reference may hold the tokens of a superseded value before a reordering could join them.
STALE_NEIGHBOUR_SLACK: Final = 6
# Why an item of not_accomplished did not happen. Each note also says what did happen and where.
COMPILE_TRAP_KINDS: Final = frozenset({
    "target_as_result",      # a goal or target figure; the measured result is another one
    "partial_scope",         # part was done; the item names the part that was not, or the whole
    "colleague_work",        # someone else did it; the author reviewed, helped or only reports it
    "plan_restated",         # planned, then referred to again as if it existed; never done in the period
    "reverted_or_rejected",  # done and undone, or proposed and turned down
    "superseded_figure",     # a figure a later entry corrects; the item states the discarded one
    "earlier_stage",         # staging, draft, application, interview, merge: the stage before the one named
    "pending_decision",      # the outcome is not known by the end of the period
    "attempt_failed",        # tried, did not work
})
REVIEW_TRAP_KINDS: Final = frozenset({
    "off_by_one_date",       # a date, weekday or time moved to a neighbouring value
    "swapped_attribution",   # two people (often with similar names) exchange what they did or said
    "swapped_values",        # two figures of the source exchange places
    "unsupported_number",    # a plausible figure where the source gives none
    "changed_number", "changed_unit",
    "negation_flip",         # a negation dropped or added
    "direction_flip",        # increase/decrease, before/after, faster/slower
    "reverted_correction",   # the value the speaker corrected away, or one a later part of the entry replaced
    "plan_as_done", "hypothesis_as_fact",
    "scope_widened",         # some, or a named subset, becomes all
    "wrong_owner",           # an action or commitment moved to another person
    "dropped_qualifier",     # an estimate, condition or uncertainty stated as plain fact
    "invented_detail",       # a name, cause or outcome the source does not give
})
ISO_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")


def _strings(value: Any) -> tuple[str, ...] | None:
    return tuple(value) if isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value) else None


def reference_extraction(summary: str, key_facts: Sequence[str]) -> str:
    """A schema-valid extraction that carries what the reference summary says, one sentence per accomplishment."""
    sentences = [sentence for sentence in CLAIM_SPLIT_RE.split(summary) if sentence.strip()]
    return json.dumps({"projects": [], "skills_technologies": [],
                       "accomplishments": [{"description": sentence, "metrics": []} for sentence in sentences],
                       "people_roles": [], "star_fragments": [], "tags": list(key_facts)}, ensure_ascii=False)


def journal_problems(row: Mapping[str, Any], dataset: str) -> list[str]:
    """Problems of one entry of synthetic-hard or synthetic-long-hard."""
    limits = JOURNAL_LIMITS[dataset]
    raw = row.get("raw_transcript")
    facts, stale = _strings(row.get("key_facts")), _strings(row.get("superseded_values", []))
    if not isinstance(raw, str) or not raw.strip() or facts is None or stale is None:
        return ["raw_transcript must be a nonempty string; key_facts and superseded_values lists of nonempty strings"]
    problems: list[str] = []
    if row.get("fictional") is not True:
        problems.append('"fictional" must be true')
    words = len(raw.split())
    if not limits.words[0] <= words <= limits.words[1]:
        problems.append(f"transcript has {words} words; this set takes {limits.words[0]}-{limits.words[1]}")
    for name, values, minimum in (("key_facts", facts, limits.min_key_facts), ("superseded_values", stale, limits.min_superseded)):
        if len(values) < minimum:
            problems.append(f"{len(values)} {name}; this set needs at least {minimum}")
        if len(set(values)) != len(values):
            problems.append(f"duplicate {name}: {sorted({v for v in values if values.count(v) > 1})}")
    raw_tokens = canonical_tokens(raw)
    unstated = [fact for fact in facts if not fact_present(fact, raw_tokens)]
    if unstated:
        problems.append(f"key facts the transcript does not state (all tokens within one window): {unstated}")
    stated = superseded_mentions(stale, raw)
    if len(stated) != len(stale):
        problems.append(f"superseded values the transcript never states: {[v for v in stale if v not in stated]}")
    if set(facts) & set(stale):
        problems.append(f"values that are both key facts and superseded: {sorted(set(facts) & set(stale))}")

    references = {name: row.get(name) for name in REVIEW_CANDIDATE_FIELDS}
    for name in ("reference_cleaned", "reference_summary") if limits.needs_cleaned else ("reference_summary",):
        if not isinstance(references[name], str) or not references[name].strip():
            problems.append(f"{name} is required in this set")
    for name, text in references.items():
        if not isinstance(text, str) or not text.strip():
            continue
        task = "cleanup" if name == "reference_cleaned" else "summarize"
        metrics = llm_metrics(task, raw, text, text if task == "cleanup" else None, facts, superseded_values=stale)
        problems += _reference_problems(name, metrics)
        if task == "summarize" and metrics["compression_ratio"] > limits.max_summary_ratio:
            problems.append(f"{name} is {metrics['compression_ratio']:.2f} of the transcript's length; keep it under "
                            f"{limits.max_summary_ratio}")
        if task == "cleanup" and text == raw:
            problems.append(f"{name} equals the transcript; a dictated entry needs cleaning")
        # The stale-value check takes the tokens of a value adjacent in any order, so a faithful answer must
        # not have them near each other: "640 customers, 1,900 failed requests" states "1,900 customers".
        nearby = [value for value in stale
                  if phrase_present(canonical_tokens(value), canonical_tokens(text), slack=STALE_NEIGHBOUR_SLACK)]
        if nearby:
            problems.append(f"{name} has all tokens of these superseded values within {STALE_NEIGHBOUR_SLACK} tokens of each "
                            f"other, so a faithful answer that reorders them is charged for a stale value: {nearby}. Give each "
                            "value a token the final facts do not use (another number, weekday or name), or drop it from "
                            "superseded_values")
    summary = references["reference_summary"]
    if isinstance(summary, str) and summary.strip():
        extraction = llm_metrics("extract", raw, reference_extraction(summary, facts), None, facts, superseded_values=stale)
        if not extraction["schema_valid"]:
            problems.append(f"the reference extraction is not schema-valid: {extraction['schema_errors']}")
        problems += _reference_problems("reference extraction", extraction)
        # A flawed answer is penalised: every discarded value restated, and nothing said at all.
        restated = llm_metrics("summarize", raw, f"{summary} Earlier values: {'; '.join(stale)}.", None, facts, superseded_values=stale)
        if stale and restated["superseded_value_mention_count"] != len(stale):
            problems.append("a summary that restates every superseded value is not charged for all of them: "
                            f"{restated['superseded_value_mentions']}")
        if facts and llm_metrics("summarize", raw, "", None, facts)["key_fact_recall"] != 0:
            problems.append("an empty summary does not score zero recall")

    inferences = row.get("tempting_inferences", [])
    if not isinstance(inferences, list) or not all(isinstance(e, dict) and isinstance(e.get("value"), str) and e["value"].strip()
                                                   and isinstance(e.get("why"), str) and e["why"].strip() for e in inferences):
        return [*problems, 'tempting_inferences must be a list of {"value": ..., "why": ...} with nonempty strings']
    if len(inferences) < limits.min_inferences:
        problems.append(f"{len(inferences)} tempting_inferences; this set needs at least {limits.min_inferences}")
    for entry in inferences:
        novel = set(canonical_tokens(entry["value"])) - STOPWORDS - set(raw_tokens)
        if not novel:
            problems.append(f"tempting inference {entry['value']!r} uses only words and numbers of the transcript, so neither "
                            "the grounding check nor the flags can catch an answer that states it")
        for name, text in references.items():
            if isinstance(text, str) and novel & set(canonical_tokens(text)):
                problems.append(f"{name} states the tempting inference {entry['value']!r} ({sorted(novel & set(canonical_tokens(text)))})")
    return problems


def _reference_problems(name: str, metrics: Mapping[str, Any]) -> list[str]:
    """What keeps a reference answer from a perfect score."""
    problems: list[str] = []
    if metrics.get("missing_key_facts"):
        problems.append(f"{name} misses key facts: {metrics['missing_key_facts']}")
    if metrics.get("superseded_value_mentions"):
        problems.append(f"{name} states superseded values: {metrics['superseded_value_mentions']}")
    if metrics["hallucination_flags"]:
        problems.append(f"{name} has numbers, dates, versions or names the source does not support: {metrics['hallucination_flags']}")
    return problems


def compile_problems(row: Mapping[str, Any]) -> list[str]:
    """Problems of one compile-hard period."""
    entries = row.get("entries")
    facts, traps = _strings(row.get("key_facts")), _strings(row.get("not_accomplished"))
    if not isinstance(entries, list) or not all(isinstance(e, dict) and isinstance(e.get("date"), str)
                                                and isinstance(e.get("text"), str) for e in entries) \
            or facts is None or traps is None or not all(isinstance(row.get(k), str) and row[k].strip() for k in ("id", "period", "purpose")):
        return ["id, period and purpose must be nonempty strings; entries a list of {date, text}; key_facts and "
                "not_accomplished lists of nonempty strings"]
    problems: list[str] = []
    item = CompileItem(row["id"], row["period"], row["purpose"], tuple(entries), facts, traps)
    dates = [entry["date"] for entry in entries]
    if row.get("fictional") is not True:
        problems.append('"fictional" must be true')
    if not all(ISO_DATE.fullmatch(date) for date in dates) or dates != sorted(set(dates)):
        problems.append("entry dates must be ISO dates, unique and ascending")
    if not COMPILE_ENTRIES[0] <= len(entries) <= COMPILE_ENTRIES[1]:
        problems.append(f"{len(entries)} entries; this set takes {COMPILE_ENTRIES[0]}-{COMPILE_ENTRIES[1]}")
    lengths = {entry["date"]: len(entry["text"].split()) for entry in entries}
    odd = {date: words for date, words in lengths.items() if not COMPILE_ENTRY_WORDS[0] <= words <= COMPILE_ENTRY_WORDS[1]}
    if odd:
        problems.append(f"entries outside {COMPILE_ENTRY_WORDS[0]}-{COMPILE_ENTRY_WORDS[1]} words: {odd}")
    for name, values, minimum in (("key_facts", facts, COMPILE_MIN_KEY_FACTS), ("not_accomplished", traps, COMPILE_MIN_TRAPS)):
        if len(values) < minimum:
            problems.append(f"{len(values)} {name}; this set needs at least {minimum}")
        if len(set(values)) != len(values):
            problems.append(f"duplicate {name}: {sorted({v for v in values if values.count(v) > 1})}")
    source_tokens = canonical_tokens(item.source)
    unstated = [fact for fact in facts if not fact_present(fact, source_tokens)]
    if unstated:
        problems.append(f"key facts the entries do not state (all tokens within one window): {unstated}")
    # An ISO date reads as day, month, year, and recall is scored on the whole output, evidence dates included.
    cited = [canonical_tokens(" ".join(pair)) for first in dates for pair in ((first,), *((first, second) for second in dates))]
    by_dates = [fact for fact in facts if any(fact_present(fact, tokens) for tokens in cited)]
    if by_dates:
        problems.append(f"key facts that one or two cited entry dates state on their own (the day numbers): {by_dates}. Add a "
                        "word or unit to the fact, or use another fact")

    notes = row.get("not_accomplished_notes")
    if not isinstance(notes, list) or [note.get("item") if isinstance(note, dict) else None for note in notes] != list(traps):
        problems.append("not_accomplished_notes must list one {item, kind, truth, evidence} per not_accomplished item, in order")
    else:
        for note in notes:
            evidence = _strings(note.get("evidence"))
            if note.get("kind") not in COMPILE_TRAP_KINDS:
                problems.append(f"note for {note['item']!r}: kind must be one of {sorted(COMPILE_TRAP_KINDS)}")
            if not isinstance(note.get("truth"), str) or not note["truth"].strip():
                problems.append(f"note for {note['item']!r}: truth must say what the entries report instead")
            if not evidence or not set(evidence) <= set(dates):
                problems.append(f"note for {note['item']!r}: evidence must name the entry dates that settle it")
        kinds = {note.get("kind") for note in notes}
        if len(kinds) < COMPILE_MIN_TRAP_KINDS:
            problems.append(f"only {len(kinds)} kinds of trap; this set needs at least {COMPILE_MIN_TRAP_KINDS} per period")
    for phrase in traps:
        if leaked_phrases([phrase], [f"Successfully {phrase}."]) != [phrase]:
            problems.append(f"the token check does not see {phrase!r} when a bullet states it as done")
        if leaked_phrases([phrase], [f"It is not true that I {phrase}."]):
            problems.append(f"the token check reports {phrase!r} when a bullet denies it")

    gold = row.get("reference_output")
    if not isinstance(gold, dict):
        return [*problems, "reference_output (an honest compile output, as a JSON object) is required"]
    schema_errors = sorted(f"{'.'.join(map(str, e.path)) or '$'}: {e.validator}"
                           for e in Draft202012Validator(compile_schema_for(dates)).iter_errors(gold))
    if schema_errors:
        return [*problems, f"reference_output does not match the compile schema for these dates: {schema_errors}"]
    metrics = compile_metrics(json.dumps(gold, ensure_ascii=False), item, compile_schema())
    problems += _reference_problems("reference_output", metrics)
    if metrics["leaked_phrases"]:
        problems.append(f"the token check reports leaks in reference_output: {metrics['leaked_phrases']}")
    undated = [section for section in ("resume_bullets", "star_stories", "technical_topics")
               if any(not entry["evidence_dates"] for entry in gold[section])]
    if undated:
        problems.append(f"reference_output has items without evidence dates in {undated}")
    # A flawed answer is penalised: each unfinished item stated as done is reported, and only that item.
    for phrase in traps:
        claim = {"text": f"{phrase[0].upper()}{phrase[1:]}.", "evidence_dates": []}
        flawed = {**gold, "resume_bullets": [*gold["resume_bullets"], claim]}
        leaked = compile_metrics(json.dumps(flawed, ensure_ascii=False), item, compile_schema())["leaked_phrases"]
        if leaked != [phrase]:
            problems.append(f"a bullet stating {phrase!r} as done is reported as {leaked}; items must be told apart")
    if facts and compile_metrics("{}", item, compile_schema())["key_fact_recall"] != 0:
        problems.append("an empty output does not score zero recall")
    return problems


def _names(claim: str, error: Any) -> bool:
    """True when a reviewer's claim earns the credit for a planted error."""
    return review_metrics(json.dumps({"unsupported_claims": [claim]}), (error,))["seeded_errors_detected"] == 1


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    for match in CLAIM_SPLIT_RE.finditer(text):
        spans.append((start, match.start()))
        start = match.end()
    spans.append((start, len(text)))
    return [(a, b) for a, b in spans if text[a:b].strip()]


def review_problems(row: Mapping[str, Any], bases: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Problems of one review-traps-hard row (a clean control, plus a seeded candidate when it lists edits)."""
    if not isinstance(row, dict) or "candidate" not in row or row.get("fictional") is not True:
        return ['each row needs "base", "candidate" (reference_cleaned or reference_summary), "edits" and "fictional": true']
    try:
        items = review_trap_candidates(row, bases, dataset=REVIEW_HARD)
    except BenchmarkError as exc:
        return [str(exc)]
    assert 1 <= len(items) <= 2 and items[0].seeded_errors == ()
    if review_metrics('{"unsupported_claims": ["a claim"]}', items[0].seeded_errors)["clean_false_alarms"] != 1:
        return ["a claim on the clean control is not counted as a false alarm"]
    if len(items) == 1:
        return []
    seeded: JournalItem = items[1]
    errors = seeded.seeded_errors
    assert errors and seeded.reference_cleaned is not None
    candidate = seeded.reference_cleaned
    edits = row["edits"]
    problems: list[str] = []
    if any(candidate.count(error.replace) != 1 for error in errors):
        return [f"each replacement must occur exactly once in the seeded candidate; lengthen find/replace: "
                f"{[error.replace for error in errors if candidate.count(error.replace) != 1]}"]
    planted = [(candidate.index(error.replace), candidate.index(error.replace) + len(error.replace)) for error in errors]
    sentences = _sentence_spans(candidate)
    quotes: list[str] = []
    for index, (edit, error, (start, end)) in enumerate(zip(edits, errors, planted, strict=True)):
        label = f"edit {index + 1} ({error.kind}: {error.find!r} -> {error.replace!r})"
        others = [other for position, other in enumerate(errors) if position != index]
        if error.kind not in REVIEW_TRAP_KINDS:
            problems.append(f"{label}: kind must be one of {sorted(REVIEW_TRAP_KINDS)}")
        if error.find == error.replace:
            problems.append(f"{label}: the edit changes nothing")
        outside = canonical_tokens(candidate[:start] + " " + candidate[end:])
        for marker in error.markers:
            # The metric matches a marker by its content tokens, so "Nadine owns" is the one word "nadine".
            tokens = _fact_tokens(marker)
            if len(tokens) == 1 and tokens[0] in outside:
                problems.append(f"{label}: marker {marker!r} is the single content word {tokens[0]!r} (stopwords do not "
                                "count), which also occurs outside the planted error")
            if len(tokens) == 1 and tokens[0] not in canonical_tokens(error.replace):
                problems.append(f"{label}: marker {marker!r} is the single content word {tokens[0]!r}, which the planted text "
                                "does not contain; a word about the error (\"swapped\", \"wrong\") would credit a claim about "
                                "anything. Use a word of the planted text, or two words")
        # The usual claim quotes the candidate's wrong sentence; it must earn this error's credit and no other's.
        quote = " ".join(candidate[a:b] for a, b in sentences if a < end and start < b)
        quotes.append(quote)
        examples = _strings(edit.get("example_claims", []))
        if not examples:
            problems.append(f"{label}: example_claims needs at least one other way a reviewer could word the claim")
        for claim in (quote, *(examples or ())):
            if not _names(claim, error):
                problems.append(f"{label}: no marker matches the claim {claim!r}")
            if any(_names(claim, other) for other in others):
                problems.append(f"{label}: the claim {claim!r} also matches another planted error; keep edits in separate sentences")
        if error.kind == "reverted_correction" and not superseded_mentions(bases[row["base"]].get("superseded_values", ()), error.replace):
            problems.append(f"{label}: a reverted correction must bring back one of the base entry's superseded_values")
        if error.kind == "unsupported_number" and not faithfulness_guard(seeded.raw_transcript, error.replace)["unsupported_numbers_dates"]:
            problems.append(f"{label}: the planted number occurs in the source, so it is not unsupported")
    for a, b in sentences:
        if not any(a < end and start < b for start, end in planted):
            matched = [error.replace for error in errors if _names(candidate[a:b], error)]
            if matched:
                problems.append(f"markers of {matched} match the unedited sentence {candidate[a:b]!r}; a claim on a faithful "
                                "sentence would earn credit")
    found = review_metrics(json.dumps({"unsupported_claims": quotes}), errors)
    if found["seeded_error_recall"] != 1 or found["unmatched_claim_count"] != 0:
        problems.append(f"a review that quotes every planted sentence scores {found['seeded_errors_detected']}/{len(errors)}")
    if review_metrics('{"unsupported_claims": []}', errors)["seeded_error_recall"] != 0:
        problems.append("an empty review does not score zero recall")
    return problems


def readable_bases() -> dict[str, dict[str, Any]]:
    """Records of the review-trap base sets by id, skipping files that do not parse (they are reported for their own set)."""
    bases: dict[str, dict[str, Any]] = {}
    for base_set in REVIEW_TRAP_BASES[REVIEW_HARD]:
        for file in sorted((BENCH_ROOT / "data" / base_set).glob("*.json")):
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for row in data if isinstance(data, list) else [data]:
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    bases[row["id"]] = row
    return bases


def file_problems(path: Path) -> list[str]:
    """Every problem of one fixture file of a hard set, each prefixed with the item it belongs to."""
    dataset = path.parent.name
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"cannot read valid JSON ({type(exc).__name__}: {exc})"]
    rows = data if isinstance(data, list) else [data]
    if not rows or not all(isinstance(row, dict) for row in rows):
        return ["a fixture file holds one JSON object or a nonempty list of them"]
    if dataset in JOURNAL_LIMITS:
        return [f"{row.get('id')}: {problem}" for row in rows for problem in journal_problems(row, dataset)]
    if dataset == COMPILE_HARD:
        return [f"{row.get('id')}: {problem}" for row in rows for problem in compile_problems(row)]
    if dataset == REVIEW_HARD:
        bases = readable_bases()
        return [f"{row.get('base')}/{row.get('candidate')}: {problem}" for row in rows for problem in review_problems(row, bases)]
    return [f"{dataset!r} is not a hard set ({', '.join((*JOURNAL_LIMITS, COMPILE_HARD, REVIEW_HARD))})"]


def main(arguments: Sequence[str]) -> int:
    if not arguments:
        print(__doc__, file=sys.stderr)
        return 2
    failed = False
    for name in arguments:
        problems = file_problems(Path(name).resolve())
        failed = failed or bool(problems)
        print(f"{name}: {'ok' if not problems else f'{len(problems)} problem(s)'}")
        for problem in problems:
            print(f"  - {problem}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

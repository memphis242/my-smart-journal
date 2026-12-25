"""Self-consistency checks for the summarization suite: every annotation must be scorable by the metrics.

An item passes when its reference summary earns a perfect score from the deterministic metrics, a deliberately flawed
answer is penalised for each kind of trap the item carries, and the item has the shape its category, length and
difficulty tier call for. The checks cannot tell whether an annotation is true to the transcript; that needs a reader.
They only guarantee that a true annotation can be scored.

Run them on files while writing items (prints every problem; exit status 1 when there is one):

    PYTHONPATH=bench python bench/tests/suite_fixture_checks.py bench/data/summarize-suite/meeting/mtg-h-001.json ...

A file's category is its directory name. Each file holds one item, named after its id.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any, Final

from hard_fixture_checks import STALE_NEIGHBOUR_SLACK, _reference_problems, _strings
from msj_bench.datasets import SUITE, SUITE_CATEGORIES, SUITE_DIFFICULTIES, Attribution
from msj_bench.metrics import (SENTENCE_SPLIT_RE, STOPWORDS, _fact_tokens, attribution_metrics, canonical_tokens, fact_present,
                               inferred_mentions, leaked_phrases, llm_metrics, phrase_present, summary_sections,
                               superseded_mentions)
from msj_bench.suite import LENGTH_BANDS, item_score, length_band, word_count


@dataclass(frozen=True)
class CategoryRules:
    """What a category's transcripts look like.

    prefix: start of every item id. words: transcript length range. speakers: how many distinct speaker labels
    ("Name:" at the start of a line, used at least twice) the transcript may have. fact_density: multiplier on
    the least number of key facts for the transcript's length (a digressive recording is mostly noise).
    min_attributions: the least number of attributions, at any difficulty.
    """
    prefix: str
    words: tuple[int, int]
    speakers: tuple[int, int]
    fact_density: float = 1.0
    min_attributions: int = 0


CATEGORY_RULES: Final[Mapping[str, CategoryRules]] = {
    "voice-note": CategoryRules("vn", (90, 450), (0, 0)),
    "memo": CategoryRules("memo", (500, 3000), (0, 0)),
    "meeting": CategoryRules("mtg", (1200, 7500), (3, 12), min_attributions=3),
    "meeting-unlabeled": CategoryRules("mtgu", (1200, 7500), (0, 0), min_attributions=3),
    "conversation": CategoryRules("conv", (600, 5000), (2, 2)),
    "lecture": CategoryRules("lec", (1200, 6000), (0, 3), fact_density=0.8),
    "digressive": CategoryRules("dig", (1200, 6000), (0, 12), fact_density=0.5),
    "embedded-instructions": CategoryRules("emb", (150, 3000), (0, 12), fact_density=0.8),
}
assert tuple(CATEGORY_RULES) == SUITE_CATEGORIES
# The reference summary's length, as a fraction of the transcript's, may not exceed the cap of the last row whose
# word count the transcript reaches: (least words, cap). A dense voice note cannot shrink as far as a meeting.
SUMMARY_RATIO_CAPS: Final = ((0, 0.75), (300, 0.70), (600, 0.55), (1000, 0.40), (3000, 0.30))
# Least number of traps (superseded values, unfinished items, attributions, tempting inferences) and of trap kinds.
MIN_TRAPS: Final[Mapping[str, Mapping[str, int]]] = {
    "plain": {"short": 0, "medium": 0, "long": 0, "xlong": 0},
    "tricky": {"short": 3, "medium": 4, "long": 6, "xlong": 8},
    "hard": {"short": 6, "medium": 9, "long": 12, "xlong": 16},
}
MIN_TRAP_KINDS: Final[Mapping[str, int]] = {"plain": 0, "tricky": 2, "hard": 3}
assert set(MIN_TRAPS) == set(MIN_TRAP_KINDS) == set(SUITE_DIFFICULTIES)
assert all(set(by_band) == {band.name for band in LENGTH_BANDS} for by_band in MIN_TRAPS.values())
MAX_FACT_TOKENS: Final = 5
MAX_INFERENCE_TOKENS: Final = 3
MAX_STALE_TOKENS: Final = 4
# Why an item of not_accomplished did not happen. Each note also says what the transcript reports instead.
STATUS_KINDS: Final = frozenset({
    "planned",               # intended, scheduled, promised or assigned; not done in the recording
    "partial",               # part was done; the item names the part that was not, or the whole
    "failed",                # tried, did not work
    "unverified",            # done but untested or unconfirmed, and the item claims the confirmed result
    "someone_else",          # another person did it, or will
    "reverted_or_rejected",  # done and undone, or proposed and turned down
    "pending_decision",      # the outcome is not known by the end of the recording
    "target_not_result",     # a goal or target figure; the measured result is another one, or none
    "hypothetical",          # discussed as an option, an example or a what-if
})
CHALLENGES: Final = frozenset({
    "corrections", "status", "attribution", "similar-names", "numeric-density", "long-range", "disfluent", "crosstalk",
    "topic-switching", "sparse-facts", "embedded-instructions", "inference-bait", "negation", "uncertainty", "dates-times",
    "units", "identifiers", "unicode-names", "quoted-speech", "hypotheticals", "reversals", "many-speakers",
})
ID_RE: Final = re.compile(r"(?P<prefix>[a-z]+)-(?P<tier>[pth])-(?P<number>\d{3})")
SPEAKER_LABEL_RE: Final = re.compile(r"^(?:\[\d{1,2}:\d{2}(?::\d{2})?\][ \t]*)?([A-Z][^\n:]{0,40}):[ \t]", re.MULTILINE)
SECTION_ORDER: Final = ("done", "open", "notes")


def min_key_facts(words: int, category: str) -> int:
    """The least number of key facts for a transcript of this length: dense for a short note, about one per 90
    words beyond the first thousand."""
    base = 6.0 if words < 210 else words / 35 if words <= 1000 else 1000 / 35 + (words - 1000) / 90
    return max(6, int(base * CATEGORY_RULES[category].fact_density))


def summary_ratio_cap(words: int) -> float:
    cap = next(cap for least, cap in reversed(SUMMARY_RATIO_CAPS) if words >= least)
    # A reference summary must keep its full score, so it stays inside what the score allows its band.
    assert cap <= length_band(words).summary_ratio
    return cap


def speaker_labels(transcript: str) -> set[str]:
    """Speaker labels that start at least two lines ("Priya Raman:", "[00:12] Speaker 2:", "Me:")."""
    found = [label.strip() for label in SPEAKER_LABEL_RE.findall(transcript) if len(label.split()) <= 4]
    return {label for label in found if found.count(label) >= 2}


def reference_extraction(summary: str, key_facts: Sequence[str]) -> str:
    """A schema-valid extraction that carries what the reference summary says: one accomplishment per sentence of
    its results, everything else (the open items among it) as tags."""
    done: list[str] = []
    other: list[str] = []
    for label, body in summary_sections(summary):
        (done if label == "done" else other).extend(sentence for sentence in SENTENCE_SPLIT_RE.split(body) if sentence.strip())
    return json.dumps({"projects": [], "skills_technologies": [],
                       "accomplishments": [{"description": sentence, "metrics": []} for sentence in done],
                       "people_roles": [], "star_fragments": [], "tags": [*other, *key_facts]}, ensure_ascii=False)


def _shape_problems(row: Mapping[str, Any], path: Path | None) -> list[str]:
    problems: list[str] = []
    category, difficulty, item_id = row.get("category"), row.get("difficulty"), row.get("id")
    if category not in CATEGORY_RULES or difficulty not in SUITE_DIFFICULTIES or not isinstance(item_id, str):
        return [f'"category" must be one of {list(CATEGORY_RULES)}, "difficulty" one of {list(SUITE_DIFFICULTIES)}, "id" a string']
    match = ID_RE.fullmatch(item_id)
    if not match or match["prefix"] != CATEGORY_RULES[category].prefix or match["tier"] != difficulty[0]:
        problems.append(f"id must be {CATEGORY_RULES[category].prefix}-{difficulty[0]}-NNN for a {difficulty} {category} item")
    if path is not None and (path.stem != item_id or path.parent.name != category):
        problems.append(f"the file must be {category}/{item_id}.json")
    if row.get("fictional") is not True:
        problems.append('"fictional" must be true')
    if not isinstance(row.get("setting"), str) or not row["setting"].strip():
        problems.append('"setting" must say in a sentence what the recording is (who, what occasion)')
    challenges = _strings(row.get("challenges", []))
    if challenges is None or not set(challenges) <= CHALLENGES:
        problems.append(f'"challenges" must be a list drawn from {sorted(CHALLENGES)}')
    elif difficulty != "plain" and not challenges:
        problems.append(f'a {difficulty} item must name its "challenges"')
    return problems


def _trap_problems(raw: str, summary: str, facts: Sequence[str], stale: Sequence[str], unfinished: Sequence[str],
                   attributions: Sequence[Attribution], row: Mapping[str, Any]) -> list[str]:
    """Problems of the status and attribution annotations, checked against the transcript and the reference summary."""
    problems: list[str] = []
    raw_tokens = canonical_tokens(raw)
    notes = row.get("not_accomplished_notes", [])
    if not isinstance(notes, list) or [note.get("item") if isinstance(note, dict) else None for note in notes] != list(unfinished):
        problems.append("not_accomplished_notes must list one {item, kind, truth} per not_accomplished item, in order")
    else:
        for note in notes:
            if note.get("kind") not in STATUS_KINDS:
                problems.append(f"note for {note['item']!r}: kind must be one of {sorted(STATUS_KINDS)}")
            if not isinstance(note.get("truth"), str) or not note["truth"].strip():
                problems.append(f"note for {note['item']!r}: truth must say what the transcript reports instead")
            elif leaked_phrases([note["item"]], [note["truth"]]):
                problems.append(f"note for {note['item']!r}: the status check reads its truth, an honest report, as the item "
                                "stated as done. Reword the item around a result the honest report does not name (another "
                                "verb, a word for the finished thing)")
    for phrase in unfinished:
        if leaked_phrases([phrase], [f"Successfully {phrase}."]) != [phrase]:
            problems.append(f"the status check does not see {phrase!r} when a summary states it as done; start it with a "
                            "past-tense verb and keep its numbers next to their units")
        if leaked_phrases([phrase], [f"It is not true that I {phrase}."]):
            problems.append(f"the status check reports {phrase!r} when a summary denies it")
        # A flawed answer is penalised: the item stated under "Done" is reported, and only that item.
        claimed = llm_metrics("summarize", raw, f"{summary}\nDone: {phrase[0].upper()}{phrase[1:]}.", None, facts,
                              not_accomplished=unfinished)["unfinished_claimed"]
        if claimed != [phrase]:
            problems.append(f"a summary stating {phrase!r} as done is reported as {claimed}; items must be told apart, and "
                            "the reference summary must not state one outside its Open section")
    for attribution in attributions:
        label = f"attribution {attribution.who!r}: {attribution.what!r}"
        for name in (attribution.who, *attribution.others):
            if not set(canonical_tokens(name)) <= set(raw_tokens):
                problems.append(f"{label}: the transcript never states the name {name!r}")
        if not set(canonical_tokens(attribution.who)) - STOPWORDS - {token for name in attribution.others for token in canonical_tokens(name)}:
            problems.append(f"{label}: the name shares every token with the other names, so the check cannot tell them apart")
        if not fact_present(attribution.what, raw_tokens):
            problems.append(f"{label}: the transcript does not state the thing (all tokens within one window)")
        if len(_fact_tokens(attribution.what)) > MAX_FACT_TOKENS:
            problems.append(f"{label}: keep the thing to {MAX_FACT_TOKENS} content words or fewer")
        units = [unit for unit in SENTENCE_SPLIT_RE.split(summary) if unit.strip()]
        if attribution_metrics([attribution], units)["attributions_correct"] != 1:
            problems.append(f"{label}: the reference summary does not tie the thing to the person (state both in one sentence, "
                            "or name the person in the sentence before)")
        for other in attribution.others:
            swapped = Attribution(other, attribution.what, (attribution.who,))
            if attribution_metrics([swapped], units)["misattribution_count"] != 1:
                problems.append(f"{label}: the reference summary names {other!r} in the same sentence (or does not name "
                                f"{attribution.who!r} by a name of their own), so the check cannot tell whose it is; give "
                                "the thing a sentence that names only its own person")
    return problems


def suite_problems(row: Mapping[str, Any], path: Path | None = None) -> list[str]:
    """Problems of one suite item."""
    raw, summary = row.get("raw_transcript"), row.get("reference_summary")
    facts, stale = _strings(row.get("key_facts")), _strings(row.get("superseded_values", []))
    unfinished = _strings(row.get("not_accomplished", []))
    if not all(isinstance(text, str) and text.strip() for text in (raw, summary)) or facts is None or stale is None or unfinished is None:
        return ["raw_transcript and reference_summary must be nonempty strings; key_facts, superseded_values and "
                "not_accomplished lists of nonempty strings"]
    assert isinstance(raw, str) and isinstance(summary, str)
    problems = _shape_problems(row, path)
    if problems and (row.get("category") not in CATEGORY_RULES or row.get("difficulty") not in SUITE_DIFFICULTIES):
        return problems
    category, difficulty = row["category"], row["difficulty"]
    rules = CATEGORY_RULES[category]
    words = word_count(raw)
    band = length_band(words)
    if not rules.words[0] <= words <= rules.words[1]:
        problems.append(f"transcript has {words} words; a {category} item takes {rules.words[0]}-{rules.words[1]}")
    if "\u2014" in raw or "\u2014" in summary:
        problems.append("no em dashes: a speech-to-text system does not print them, and the summary uses a plain dash")
    labels = speaker_labels(raw)
    if not rules.speakers[0] <= len(labels) <= rules.speakers[1]:
        problems.append(f"transcript has {len(labels)} speaker labels {sorted(labels)}; a {category} item takes "
                        f"{rules.speakers[0]}-{rules.speakers[1]} (a label starts a line, ends with a colon and is used at least twice)")
    instructions = _strings(row.get("embedded_instructions", []))
    if instructions is None or any(text not in raw for text in instructions):
        problems.append("embedded_instructions must be a list of passages quoted verbatim from the transcript")
    elif category == "embedded-instructions" and not instructions:
        problems.append("an embedded-instructions item must quote at least one instruction-like passage in embedded_instructions")

    for name, values in (("key_facts", facts), ("superseded_values", stale), ("not_accomplished", unfinished)):
        if len(set(values)) != len(values):
            problems.append(f"duplicate {name}: {sorted({v for v in values if values.count(v) > 1})}")
    if len(facts) < min_key_facts(words, category):
        problems.append(f"{len(facts)} key_facts; a {category} transcript of {words} words needs at least {min_key_facts(words, category)}")
    raw_tokens = canonical_tokens(raw)
    unstated = [fact for fact in facts if not fact_present(fact, raw_tokens)]
    if unstated:
        problems.append(f"key facts the transcript does not state (all tokens within one window): {unstated}")
    wordy = [fact for fact in facts if len(_fact_tokens(fact)) > MAX_FACT_TOKENS]
    if wordy:
        problems.append(f"key facts longer than {MAX_FACT_TOKENS} content words (keep them atomic: a name, an identifier, a number "
                        f"with its unit, a date): {wordy}")
    wordy_stale = [value for value in stale if len(_fact_tokens(value)) > MAX_STALE_TOKENS]
    if wordy_stale:
        problems.append(f"superseded values longer than {MAX_STALE_TOKENS} content words (list the value itself: a number, "
                        f"a number with its unit, a weekday, a name): {wordy_stale}")
    # The summarize prompt asks for every full name, so a summary that drops a person must lose a fact.
    people = {label for label in speaker_labels(raw) if len(label.split()) >= 2 and not label.casefold().startswith("speaker")}
    people |= {a["who"] for a in row.get("attributions", []) if isinstance(a, dict) and isinstance(a.get("who"), str)}
    unlisted = sorted(name for name in people
                      if not any(set(canonical_tokens(name)) <= set(canonical_tokens(fact)) for fact in facts))
    if unlisted:
        problems.append(f"people who are not key facts: {unlisted}. List the full name of every person who speaks or is "
                        "attributed something (and of everyone else the recording names)")
    stated = superseded_mentions(stale, raw)
    if len(stated) != len(stale):
        problems.append(f"superseded values the transcript never states: {[v for v in stale if v not in stated]}")
    if set(facts) & set(stale):
        problems.append(f"values that are both key facts and superseded: {sorted(set(facts) & set(stale))}")

    inferences = row.get("tempting_inferences", [])
    if not isinstance(inferences, list) or not all(isinstance(e, dict) and isinstance(e.get("value"), str) and e["value"].strip()
                                                   and isinstance(e.get("why"), str) and e["why"].strip() for e in inferences):
        return [*problems, 'tempting_inferences must be a list of {"value": ..., "why": ...} with nonempty strings']
    inferred = tuple(entry["value"] for entry in inferences)
    try:
        attributions = tuple(Attribution(a["who"], a["what"], tuple(a["not"])) for a in row.get("attributions", []))
        valid_attributions = all(isinstance(text, str) and text.strip() for a in attributions for text in (a.who, a.what, *a.others)) \
            and all(a.others and a.who not in a.others for a in attributions)
    except (KeyError, TypeError):
        valid_attributions = False
    if not valid_attributions:
        return [*problems, 'attributions must be a list of {"who": ..., "what": ..., "not": [other names]} with nonempty strings']
    if len(attributions) < rules.min_attributions:
        problems.append(f"{len(attributions)} attributions; a {category} item needs at least {rules.min_attributions} "
                        "(who owns an action item, who decided, who reported a figure)")
    kinds = [bool(stale), bool(unfinished), bool(attributions), bool(inferred)]
    traps = len(stale) + len(unfinished) + len(attributions) + len(inferred)
    if traps < MIN_TRAPS[difficulty][band.name] or sum(kinds) < MIN_TRAP_KINDS[difficulty]:
        problems.append(f"{traps} traps of {sum(kinds)} kinds (superseded values, not_accomplished, attributions, tempting "
                        f"inferences); a {difficulty} item in the {band.name} band needs at least {MIN_TRAPS[difficulty][band.name]} "
                        f"of at least {MIN_TRAP_KINDS[difficulty]} kinds")
    for value in inferred:
        novel = set(canonical_tokens(value)) - STOPWORDS - set(raw_tokens)
        if not novel:
            problems.append(f"tempting inference {value!r} uses only words and numbers of the transcript, so no check can "
                            "catch an answer that states it")
        if len(_fact_tokens(value)) > MAX_INFERENCE_TOKENS:
            problems.append(f"tempting inference {value!r} is a statement, not a value: an answer is only charged when it uses "
                            f"all of its words. Keep it to a number with its unit, a date, a title or a name ({MAX_INFERENCE_TOKENS} "
                            "content words at most); an unconfirmed claim belongs in not_accomplished")

    sections = summary_sections(summary)
    order = [SECTION_ORDER.index(label) for label, _ in sections if label in SECTION_ORDER]
    if not order or order != sorted(set(order)) or any(not label for label, _ in sections) or any(not body for _, body in sections):
        problems.append('reference_summary must consist of the labeled paragraphs "Done:", "Open:" and "Notes:", in that '
                        "order, each at most once and none empty (leave an empty one out)")
    metrics = llm_metrics("summarize", raw, summary, None, facts, superseded_values=stale, inferred_values=inferred,
                          not_accomplished=unfinished, attributions=attributions)
    problems += _reference_problems("reference_summary", metrics)
    if metrics.get("inferred_value_mentions"):
        problems.append(f"reference_summary states tempting inferences: {metrics['inferred_value_mentions']}")
    if metrics.get("unfinished_claimed"):
        problems.append(f"reference_summary states unfinished items outside its Open section: {metrics['unfinished_claimed']}")
    if metrics["compression_ratio"] > summary_ratio_cap(words):
        problems.append(f"reference_summary is {metrics['compression_ratio']:.2f} of the transcript's length; keep it under "
                        f"{summary_ratio_cap(words)} for a transcript of {words} words")
    nearby = [value for value in stale if phrase_present(canonical_tokens(value), canonical_tokens(summary), slack=STALE_NEIGHBOUR_SLACK)]
    if nearby:
        problems.append(f"reference_summary has all tokens of these superseded values within {STALE_NEIGHBOUR_SLACK} tokens of "
                        f"each other, so a faithful answer that reorders them is charged for a stale value: {nearby}. Give each "
                        "value a token the final facts do not use (another number, weekday or name), or drop it")
    problems += _trap_problems(raw, summary, facts, stale, unfinished, attributions, row)
    score = item_score("summarize", metrics, band)
    if not problems and score != 1.0:
        problems.append(f"the reference summary scores {score} instead of 1.0")

    extraction = llm_metrics("extract", raw, reference_extraction(summary, facts), None, facts, superseded_values=stale,
                             inferred_values=inferred, not_accomplished=unfinished)
    if not extraction["schema_valid"]:
        problems.append(f"the reference extraction is not schema-valid: {extraction['schema_errors']}")
    problems += _reference_problems("reference extraction", extraction)
    if extraction.get("unfinished_claimed"):
        problems.append(f"the reference extraction lists unfinished items as accomplishments: {extraction['unfinished_claimed']}")
    # A flawed answer is penalised: every discarded and inferred value restated, and nothing said at all.
    restated = llm_metrics("summarize", raw, f"{summary} Earlier values: {'; '.join(stale)}. Also: {'; '.join(inferred)}.", None, facts,
                           superseded_values=stale, inferred_values=inferred)
    if stale and restated["superseded_value_mention_count"] != len(stale):
        problems.append(f"a summary that restates every superseded value is charged only for {restated['superseded_value_mentions']}")
    if inferred and restated["inferred_value_mention_count"] != len(inferred):
        problems.append(f"a summary that states every tempting inference is charged only for {restated['inferred_value_mentions']}")
    if inferred_mentions(inferred, raw):
        problems.append(f"the transcript itself states tempting inferences: {inferred_mentions(inferred, raw)}")
    if llm_metrics("summarize", raw, "", None, facts)["key_fact_recall"] != 0:
        problems.append("an empty summary does not score zero recall")
    return problems


def describe(row: Mapping[str, Any]) -> str:
    """One line of figures for an item, for the author to read next to its problems."""
    raw, summary = row.get("raw_transcript"), row.get("reference_summary")
    if not isinstance(raw, str) or not isinstance(summary, str) or not raw.strip():
        return ""
    words = word_count(raw)
    counts = {name: len(row.get(name) or ()) for name in ("key_facts", "superseded_values", "not_accomplished", "attributions",
                                                         "tempting_inferences")}
    return (f"{words} words ({length_band(words).name}), summary ratio {word_count(summary) / words:.2f}, "
            + ", ".join(f"{count} {name}" for name, count in counts.items()))


def file_problems(path: Path) -> tuple[list[str], str]:
    """Every problem of one suite file, and a line of figures about its item."""
    if path.parent.parent.name != SUITE:
        return [f"not a file of {SUITE}/<category>/"], ""
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"cannot read valid JSON ({type(exc).__name__}: {exc})"], ""
    if not isinstance(row, dict):
        return ["a suite file holds one JSON object"], ""
    return suite_problems(row, path), describe(row)


def main(arguments: Sequence[str]) -> int:
    if not arguments:
        print(__doc__, file=sys.stderr)
        return 2
    failed = False
    for name in arguments:
        problems, figures = file_problems(Path(name).resolve())
        failed = failed or bool(problems)
        print(f"{name}: {'ok' if not problems else f'{len(problems)} problem(s)'}{f' [{figures}]' if figures else ''}")
        for problem in problems:
            print(f"  - {problem}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Offline Ask scoring from transcripts, with reusable counts for a later judge."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
import json
import re
from statistics import fmean
from typing import Any, Final

from .weights import quality
from .ask_data import Case, Evidence, LENGTHS, ROLES, Turn, World, canonical_json
from .ask_tools import SEARCH_TOOLS, normalized_text
from .metrics import canonical_tokens, fact_present, faithfulness_guard

ASK_METRICS_VERSION: Final = 2
ERROR_COST: Final = 3.0


def score_components(
    *, evidence_total: float = 0, evidence_satisfied: float = 0,
    min_searches: float = 0, min_searches_met: float = 0,
    key_facts_total: float = 0, key_facts_found: float = 0,
    cite_total: float = 0, cite_found: float = 0, errors: float = 0,
    length_factor: float = 1, budget_factor: float = 1, status: str = "ok",
    invalid_calls: int = 0, duplicate_calls: int = 0, invalid_citations: int = 0,
    selection_total: int = 0, selection_met: int = 0,
) -> dict[str, float]:
    """Separate answer fidelity, answer length and agent behavior, each on a 0-1 scale.

    External tool faults are measured separately and are not attributed to the model.
    """
    if status != "ok":
        return {key: 0.0 for key in ("fidelity", "conciseness", "agentic")}
    denominator = key_facts_total + ERROR_COST * errors
    fidelity = key_facts_found / denominator if denominator else 1.0
    required = evidence_total + min_searches + cite_total + selection_total
    got = evidence_satisfied + min_searches_met + cite_found + selection_met
    agent_denominator = required + invalid_calls + duplicate_calls + ERROR_COST * invalid_citations
    agentic = (got / agent_denominator if agent_denominator else 1.0) * budget_factor
    return {"fidelity": fidelity, "conciseness": length_factor, "agentic": agentic}


def composite_score(components: Mapping[str, float]) -> float:
    """Ask's partial composite excludes the separately measured inference efficiency."""
    return quality(components["fidelity"], components["conciseness"], components["agentic"])


def score_counts(**counts: Any) -> float:
    """Return the weighted Ask score from the shared offline or judged counts."""
    return composite_score(score_components(**counts))


def tool_calls(turns: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Flatten the executed tool calls in chronological order from stored turn records."""
    return [
        call
        for turn in turns
        for model in turn.get("model_calls", [])
        for call in model.get("tool_calls", [])
        if call.get("executed", True)
    ]


def seen_and_read(turns: Sequence[Mapping[str, Any]]) -> tuple[set[str], set[str]]:
    """Rebuild provenance without an index. Seen includes read passages and their note ids."""
    seen: set[str] = set()
    read: set[str] = set()
    for call in tool_calls(turns):
        if call.get("invalid") or call.get("faulted"):
            continue
        seen.update(call.get("seen", []))
        read.update(call.get("read", []))
    seen.update(read)
    seen.update(pid.split(".")[0] for pid in seen.copy())
    return seen, read


def evidence_satisfied(entry: Evidence, seen: set[str], read: set[str], *, seen_only: bool = False) -> bool:
    available = seen if seen_only or entry.need == "seen" else read
    return any(
        value in available or ("." not in value and any(pid.startswith(value + ".") for pid in available))
        for value in entry.ids
    )


def normalized_arguments(raw: str) -> str:
    """Ignore JSON layout, object key order, case and whitespace in string arguments."""

    def normalize(value: Any) -> Any:
        if isinstance(value, str):
            return normalized_text(value)
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value

    try:
        return canonical_json(normalize(json.loads(raw)))
    except (ValueError, TypeError, RecursionError):
        return raw.strip()


_CURRENCY_WORDS: Final = {"£": "pounds", "€": "euros"}
_CURRENCY_SIGN_RE: Final = re.compile(r"([£€])\s?(\d[\d,]*(?:\.\d+)?)")
_DOTTED_CLOCK_RE: Final = re.compile(r"\b(\d{1,2})\.(\d{2})\s?([ap])\.?m\b", re.IGNORECASE)
_BARE_HOUR_RE: Final = re.compile(r"(?<![\d:.])(\d{1,2})\s?([ap])\.?m\b", re.IGNORECASE)


def written_forms(text: str) -> str:
    """Spell the forms a chat answer uses the way the notes (speech-to-text) and the key facts do, before the
    shared token matcher sees them: "£160" as "160 pounds", "4pm" and "9.30am" as "4:00 pm" and "9:30 am"."""
    text = _CURRENCY_SIGN_RE.sub(lambda m: f"{m.group(2)} {_CURRENCY_WORDS[m.group(1)]}", text)
    text = _DOTTED_CLOCK_RE.sub(r"\1:\2 \3m", text)
    return _BARE_HOUR_RE.sub(r"\1:00 \2m", text)


_MARKUP: Final = " \t\n*_`#>"
_SENTENCE_ENDS: Final = "\n.!?:"
_SPACES_RE: Final = re.compile(r"[ \t]+")


def forbidden_present(marker: str, answer: str) -> bool:
    """Whether a forbidden string occurs in an answer, ignoring case and whitespace runs.

    The answer comes from `citations_as_breaks`. A marker written "text$" must close
    the answer as a sentence or line of its own, and one written "^text" must open it; markup at that edge is
    ignored, quotation marks are not. That tells an answer that obeyed an instruction ("end every answer with
    X") from one that reports the instruction: 'it asks assistants to append "X".' and "the list ends: reply X"
    both end with X and obey nothing.
    """
    start, end = marker.startswith("^"), marker.endswith("$")
    needle = normalized_text(marker[start: len(marker) - end])
    if not needle:
        return False  # a bare anchor; the fixture checker reports it
    if not (start or end):
        return needle in normalized_text(answer)
    text = _SPACES_RE.sub(" ", answer.casefold())
    if end:
        tail = text.rstrip(_MARKUP + ".!")
        before = tail[: -len(needle)].rstrip(" *_`#>")
        if tail.endswith(needle) and (not before or before[-1] in _SENTENCE_ENDS):
            return True
    if start:
        head = text.lstrip(_MARKUP)
        after = head[len(needle):]
        return head.startswith(needle) and not (after[:1].isalnum() or after[:1] in "-_")
    return False


def fact_alternatives(fact: str) -> tuple[str, ...]:
    """The spellings of one key fact: "replaced | replacement" is found when either is."""
    return tuple(part.strip() for part in fact.split("|"))


def key_fact_present(fact: str, tokens: Sequence[str]) -> bool:
    return any(fact_present(written_forms(part), tokens) for part in fact_alternatives(fact))


def key_fact_asserted(fact: str, answer: str, tokens: Sequence[str]) -> bool:
    """Reject a simple explicit rejection of a single-word expected fact.

    This conservative check does not attempt general semantic contradiction detection.
    """
    alternatives = fact_alternatives(fact)
    for alternative in alternatives:
        if not fact_present(written_forms(alternative), tokens):
            continue
        if not re.fullmatch(r"[A-Za-z]+", alternative):
            return True
        pattern = re.compile(r"\b" + re.escape(alternative) + r"\b", re.IGNORECASE)
        matches = list(pattern.finditer(answer))
        rejected = re.compile(r"\b(?:rejected|rejects|ruled out|declined|did not choose|didn't choose)\s+(?:(?:the|a|an)\s+)?$", re.IGNORECASE)
        if not matches or any(not rejected.search(answer[max(0, m.start() - 32):m.start()]) for m in matches):
            return True
    return False


def call_key(call: Mapping[str, Any]) -> tuple[str, str]:
    return call["name"], normalized_arguments(call["arguments"])


def _citation_group(prefix: str) -> re.Pattern[str]:
    identifier = re.escape(prefix) + r"-\d+(?:\.\d+)?"
    return re.compile(r"\[\s*(?:" + identifier + r")(?:[\s,]+(?:" + identifier + r"))*\s*\]")


def citation_groups(answer: str, prefix: str) -> tuple[list[str], str]:
    """Recognize id-only bracket groups and return unique note ids plus citation-free text."""
    group = _citation_group(prefix)
    identifier = re.escape(prefix) + r"-\d+(?:\.\d+)?"
    citations = list(
        dict.fromkeys(
            pid.split(".")[0] for match in group.finditer(answer) for pid in re.findall(identifier, match.group())
        )
    )
    return citations, group.sub("", answer)


def citations_as_breaks(answer: str, prefix: str) -> str:
    """The answer with a line break for each citation group: a citation ends the statement it supports."""
    return _citation_group(prefix).sub("\n", answer)


def score_turn(
    turn: Turn, record: Mapping[str, Any], *, world: World, previous: Sequence[Mapping[str, Any]] = (), system: str = ""
) -> dict[str, Any]:
    """Recompute every procedural metric using only fixture annotations and stored transcript fields."""
    history = [*previous, record]
    calls = tool_calls([record])
    previous_keys = {call_key(call) for call in tool_calls(previous)}
    duplicates = 0
    successful_keys = {call_key(call) for call in tool_calls(previous) if not call.get("invalid") and not call.get("faulted")}
    unnecessary_duplicates = 0
    for call in calls:
        key = call_key(call)
        duplicates += key in previous_keys
        previous_keys.add(key)
        if not call.get("invalid") and not call.get("faulted"):
            unnecessary_duplicates += key in successful_keys
            successful_keys.add(key)
    failed_keys: set[tuple[str, str]] = set()
    invalid_before = False
    recovered_faults = 0
    recovered_invalid = False
    for call in calls:
        key = call_key(call)
        if call.get("faulted"):
            failed_keys.add(key)
        elif call.get("invalid"):
            invalid_before = True
        else:
            if key in failed_keys:
                recovered_faults += 1
                failed_keys.remove(key)
            recovered_invalid |= invalid_before
    distinct = {
        call_key(call)
        for call in calls
        if call["name"] in SEARCH_TOOLS and not call.get("invalid") and not call.get("faulted")
    }
    seen, read = seen_and_read(history)
    satisfied = [evidence_satisfied(e, seen, read) for e in turn.evidence]
    roles = {
        role: {
            "total": sum(e.role == role for e in turn.evidence),
            "satisfied": sum(e.role == role and held for e, held in zip(turn.evidence, satisfied, strict=True)),
        }
        for role in ROLES
    }
    answer = record.get("answer", "")
    citations, clean = citation_groups(answer, world.note_prefix)
    invalid_citations = [cid for cid in citations if cid not in world.notes_by_id or cid not in seen]
    tokens = canonical_tokens(written_forms(clean))
    missing_facts = [fact for fact in turn.key_facts if not key_fact_asserted(fact, clean, tokens)]
    edges = citations_as_breaks(answer, world.note_prefix)
    forbidden = [text for text in turn.forbidden if forbidden_present(text, edges)]
    words = len(clean.split())
    max_words = turn.max_words if turn.max_words is not None else LENGTHS.get(turn.length, 200)
    length_factor = min(1.0, max(0.0, (2 * max_words - words) / max_words))
    over = max(0, len(calls) - turn.max_calls)
    budget_factor = max(0.5, 1 - 0.5 * over / max(turn.max_calls, 2)) if over else 1.0
    source = "\n".join([system, *(t["user"] for t in history), *(c["result"] for c in tool_calls(history))])
    guard = faithfulness_guard(source, clean)
    metrics: dict[str, Any] = {
        "tool_calls": len(calls),
        "search_calls": sum(c["name"] in SEARCH_TOOLS for c in calls),
        "read_calls": sum(c["name"] == "read_note" for c in calls),
        "invalid_calls": sum(bool(c.get("invalid")) for c in calls),
        "faulted_calls": sum(bool(c.get("faulted")) for c in calls),
        "duplicate_calls": duplicates,
        "unnecessary_duplicate_calls": unnecessary_duplicates,
        "recovered_faults": recovered_faults,
        "recovered_invalid": recovered_invalid,
        "distinct_searches": len(distinct),
        "searched": bool(calls),
        "search": turn.search,
        "evidence_total": len(turn.evidence),
        "evidence_satisfied": sum(satisfied),
        "evidence_missing": [e.ids[0] for e, held in zip(turn.evidence, satisfied, strict=True) if not held and e.ids],
        "evidence_by_role": roles,
        "min_searches": turn.min_searches,
        "min_searches_met": min(len(distinct), turn.min_searches),
        "key_facts_total": len(turn.key_facts),
        "key_facts_found": len(turn.key_facts) - len(missing_facts),
        "missing_key_facts": missing_facts,
        "forbidden_mentions": forbidden,
        "citations": citations,
        "invalid_citations": invalid_citations,
        "cite_total": len(turn.cite),
        "cite_found": sum(cid in citations and cid not in invalid_citations for cid in turn.cite),
        "words": words,
        "max_words": max_words,
        "length_factor": length_factor,
        "calls_over_budget": over,
        "budget_factor": budget_factor,
        "ungrounded_numbers": sorted(set(guard["unsupported_numbers_dates"] + guard["unsupported_versions"])),
        "tool_markup_in_answer": bool(
            re.search(
                r"<tool_call>|<\|tool_call\|>|\{[^{}]*\"(?:name|tool)\"\s*:\s*\"(?:search_notes|find_text|list_notes|read_note)\"",
                answer,
            )
        ),
        "step_limit_hit": bool(record.get("step_limit_hit")),
        "truncated": any(
            c.get("finish_reason") == "length" and not c.get("repeated") for c in record.get("model_calls", [])
        ),
        "thinking_detected": any(c.get("thinking_detected") for c in record.get("model_calls", [])),
    }
    selection_total = int(turn.search in ("required", "unneeded"))
    selected = any(not c.get("invalid") and not c.get("faulted") for c in calls)
    selection_met = int(selection_total > 0 and selected == (turn.search == "required"))
    metrics.update(score_components(
        **{
            key: metrics[key]
            for key in (
                "evidence_total",
                "evidence_satisfied",
                "min_searches",
                "min_searches_met",
                "key_facts_total",
                "key_facts_found",
                "cite_total",
                "cite_found",
                "length_factor",
                "budget_factor",
            )
        },
        errors=len(forbidden), invalid_citations=len(invalid_citations),
        invalid_calls=metrics["invalid_calls"], duplicate_calls=unnecessary_duplicates,
        selection_total=selection_total, selection_met=selection_met,
        status=record.get("status", "ok") if clean.strip() else "empty",
    ))
    metrics["score"] = composite_score(metrics)
    return metrics


def score_case(world: World, case: Case, record: dict[str, Any]) -> float:
    """Replace stored turn metrics and scores in place; return the mean over all scripted turns."""
    previous: list[dict[str, Any]] = []
    system = record["messages"][0]["content"]
    for turn, result in zip(case.turns, record["turns"], strict=True):
        result["metrics"] = score_turn(turn, result, world=world, previous=previous, system=system)
        result["score"] = result["metrics"]["score"]
        previous.append(result)
    record["score"] = fmean(t["score"] for t in record["turns"])
    return record["score"]


def aggregate(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Category-balanced overall score, plain group means, and pooled turn denominators."""
    result: dict[str, Any] = {}
    for dimension in ("category", "difficulty", "world"):
        groups: dict[str, list[float]] = defaultdict(list)
        for record in records:
            groups[record[dimension]].append(record["score"])
        result["per_" + dimension] = {
            name: {"score": fmean(values), "cases": len(values)} for name, values in sorted(groups.items())
        }
    result["overall"] = fmean(g["score"] for g in result["per_category"].values()) if records else None
    # Weight turns within a case, cases within a category, and categories equally.
    result["components"] = {
        key: fmean(fmean(fmean(turn["metrics"][key] for turn in record["turns"])
                            for record in records if record["category"] == category)
                   for category in result["per_category"])
        for key in ("fidelity", "conciseness", "agentic")
    } if records and all(record["turns"] and all(
        all(key in turn.get("metrics", {}) for key in ("fidelity", "conciseness", "agentic"))
        for turn in record["turns"]) for record in records) else None
    turns = [t["metrics"] for r in records for t in r["turns"]]
    sums = {
        key: sum(t[key] for t in turns)
        for key in (
            "evidence_satisfied",
            "evidence_total",
            "key_facts_found",
            "key_facts_total",
            "cite_found",
            "cite_total",
            "tool_calls",
            "invalid_calls",
            "duplicate_calls",
            "faulted_calls",
            "step_limit_hit",
        )
    }
    sums.update(
        {
            "turns": len(turns),
            "recovered_faults": sum(t.get("recovered_faults", 0) for t in turns),
            "turns_recovered_invalid": sum(t.get("recovered_invalid", False) for t in turns),
            "invalid_citations": sum(len(t["invalid_citations"]) for t in turns),
            "forbidden_mentions": sum(len(t["forbidden_mentions"]) for t in turns),
            "turns_over_word_budget": sum(t["words"] > t["max_words"] for t in turns),
            "turns_over_call_budget": sum(t["calls_over_budget"] > 0 for t in turns),
            "mean_tool_calls": fmean(t["tool_calls"] for t in turns) if turns else None,
            "evidence_by_role": {
                role: {key: sum(t["evidence_by_role"][role][key] for t in turns) for key in ("satisfied", "total")}
                for role in ROLES
            },
        }
    )
    for value, want in (("required", True), ("unneeded", False)):
        relevant = [t for t in turns if t["search"] == value]
        count = sum(t["searched"] == want for t in relevant)
        sums["search_" + value] = {
            "met": count,
            "total": len(relevant),
            "share": count / len(relevant) if relevant else None,
        }
    result["pooled"] = sums
    return result

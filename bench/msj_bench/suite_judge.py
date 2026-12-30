"""Semantic assessment of answers to the built-in fictional summarization suite."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sys
from typing import Any, Final

import jsonschema

from .ask_judge import write_private
from .datasets import SUITE, SUITE_TASKS, JournalItem, load_dataset
from .leak_judge import (JUDGE_EFFORT, JUDGE_MAX_TOKENS, JUDGE_MODEL, CachedJudge, Candidate, Judgement,
                         JudgeReplyError, _check_judge_choice, locate_quote, render_candidate, request_key)
from .runpod_client import BenchmarkError
from .suite import ERROR_COST
from .tasks import resource_path

VERDICTS_FILE: Final = "suite-judge-verdicts.jsonl"
SCHEMA: Final[dict[str, Any]] = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "facts": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "properties": {"index": {"type": "integer"}, "present": {"type": "boolean"},
                           "quote": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["index", "present", "quote", "reason"]}},
        "unsupported": {"type": "array", "maxItems": 5, "items": {"type": "object", "additionalProperties": False,
            "properties": {"quote": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["quote", "reason"]}},
    }, "required": ["facts", "unsupported"],
}


@dataclass(frozen=True)
class SuiteVerdicts:
    facts: tuple[dict[str, Any], ...]
    unsupported: tuple[dict[str, Any], ...]

    @property
    def fidelity(self) -> float:
        assert self.facts
        return sum(row["present"] for row in self.facts) / (len(self.facts) + ERROR_COST * len(self.unsupported))


@dataclass(frozen=True)
class _Request:
    item: JournalItem
    candidate: Candidate
    request: dict[str, Any]
    key: str

    @property
    def shared_prefix(self) -> str:
        return str(self.request["messages"][0]["content"][0]["text"])


def facts_for(item: JournalItem) -> tuple[str, ...]:
    """Include explicit attribution annotations alongside the key facts."""
    return item.key_facts + tuple(f"{a.who}: {a.what}" for a in item.attributions)


def build_request(item: JournalItem, task: str, output: str, *, model: str = JUDGE_MODEL,
                  effort: str = JUDGE_EFFORT) -> _Request:
    _check_judge_choice(model, effort)
    assert task in SUITE_TASKS and facts_for(item)
    candidate = render_candidate(output) if task == "extract" else Candidate(output, (("answer", output),))
    prefix = json.dumps({"source": item.raw_transcript, "key_facts": [{"index": n, "fact": fact} for n, fact in enumerate(facts_for(item), 1)],
                         "task": task}, ensure_ascii=False)
    request = {"model": model, "max_tokens": JUDGE_MAX_TOKENS, "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        "system": [{"type": "text", "text": resource_path("prompts", "suite_judge.txt").read_text().strip(),
                    "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prefix, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": json.dumps({"answer": candidate.text}, ensure_ascii=False)}]}]}
    return _Request(item, candidate, request, request_key(request))


def validate_verdicts(raw: Any, item: JournalItem, candidate: Candidate) -> SuiteVerdicts:
    if next(jsonschema.Draft202012Validator(SCHEMA).iter_errors(raw), None) is not None:
        raise JudgeReplyError("reply violates the suite verdict schema")
    if [row["index"] for row in raw["facts"]] != list(range(1, len(facts_for(item)) + 1)):
        raise JudgeReplyError(f"reply must judge exactly {len(facts_for(item))} facts in order")
    for row in raw["facts"]:
        if not row["reason"].strip():
            raise JudgeReplyError("a fact verdict has no reason")
        location = locate_quote(row["quote"], candidate)
        if len(row["quote"]) > 300 or (row["present"] and (not location or location == "(several fields)")):
            raise JudgeReplyError("a present fact has no located candidate quote")
    for row in raw["unsupported"]:
        location = locate_quote(row["quote"], candidate)
        if (not row["reason"].strip() or len(row["quote"]) > 300 or not location
                or location == "(several fields)"):
            raise JudgeReplyError("an unsupported claim lacks a reason or located candidate quote")
    return SuiteVerdicts(tuple(raw["facts"]), tuple(raw["unsupported"]))


class SuiteJudge(CachedJudge[_Request, SuiteVerdicts]):
    """Cache successful, validated semantic judgments with bounded retries."""

    private_errors = True

    def judge(self, cases: Sequence[tuple[JournalItem, str, str]]) -> list[Judgement[SuiteVerdicts]]:
        canonical = {item.id: item for item in load_dataset(SUITE)}
        for item, task, _output in cases:
            if canonical.get(item.id) != item or task not in SUITE_TASKS:
                raise BenchmarkError(f"Suite judge refused {item.id!r}: only built-in fictional suite fixtures are allowed")
        built = [build_request(item, task, output, model=self.model, effort=self.effort)
                 for item, task, output in cases]
        return self._judge_built(built)

    def _validate(self, case: _Request, raw: Any) -> SuiteVerdicts:
        return validate_verdicts(raw, case.item, case.candidate)

    def _cache_payload(self, verdicts: SuiteVerdicts) -> dict[str, Any]:
        return {"suite_verdicts": asdict(verdicts)}

    def _stored_payload(self, entry: Mapping[str, Any]) -> Any:
        return entry.get("suite_verdicts")


def judge_suite(records: Sequence[Mapping[str, Any]], items: Mapping[str, JournalItem], judge: SuiteJudge,
                out_dir: Path) -> dict[tuple[str, str], float]:
    """Judge only records whose entire fixture and source match the built-in fictional suite.

    Failed, invalid, empty and unannotated responses are not sent and have no entry in the result.
    Rejected or missing judge verdicts raise an error. This function must not silently replace them with lexical scores.
    """
    canonical = {item.id: item for item in load_dataset(SUITE)}
    cases: list[tuple[JournalItem, str, str]] = []
    keys: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for record in records:
        item_id, task = record.get("item_id"), record.get("task")
        if task not in SUITE_TASKS or not isinstance(item_id, str):
            raise BenchmarkError("Suite judge received an unsupported task or missing item id")
        item = canonical.get(item_id)
        if item is None or items.get(item_id) != item or record.get("source") != item.raw_transcript:
            raise BenchmarkError(f"Suite judge refused {item_id!r}: fixture and source must match the built-in fictional suite")
        key = (item_id, task)
        if key in seen:
            raise BenchmarkError(f"Suite judge received duplicate item and task {item_id!r}, {task!r}")
        seen.add(key)
        output, metrics = record.get("output"), record.get("metrics")
        if (record.get("status") != "ok" or not isinstance(output, str) or not output.strip() or not facts_for(item)
                or not isinstance(metrics, Mapping) or (task == "extract" and metrics.get("schema_valid") is not True)):
            continue
        keys.append(key)
        cases.append((item, task, output))
    judgements = judge.judge(cases)
    if len(judgements) != len(cases):
        raise BenchmarkError("Suite judge returned an incomplete set of verdicts; retry the report")
    scores: dict[tuple[str, str], float] = {}
    lines: list[str] = []
    failures: list[str] = []
    for key, result in zip(keys, judgements, strict=True):
        verdicts = result.verdicts
        if verdicts is None:
            failures.append(f"{key[0]}/{key[1]}: {result.error}")
        else:
            scores[key] = verdicts.fidelity
        lines.append(json.dumps({"item_id": key[0], "task": key[1], "origin": result.origin, "key": result.key,
                                 "error": result.error, "verdicts": asdict(verdicts) if verdicts else None,
                                 "usage": asdict(result.usage), "served_model": result.served_model,
                                 "judged_at": result.judged_at, "response_id": result.response_id, "invalid_reply": result.invalid_reply},
                                ensure_ascii=False))
    write_private(out_dir / VERDICTS_FILE, "\n".join(lines) + ("\n" if lines else ""))
    for problem in judge.cache.problems:
        print(problem, file=sys.stderr)
    if failures:
        raise BenchmarkError(f"Suite judge could not grade {len(failures)} answer(s): " + "; ".join(failures[:5])
                             + f". See {out_dir / VERDICTS_FILE} and retry")
    return scores

"""Structured answers without grammar decoding: the schema goes into the prompt, and invalid answers are sent back."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
import json
import re
from typing import Any, Final

from .backends import Generation, LLMBackend, Message, visible_answer
from .metrics import json_checks

JSON_MODES: Final = ("enforced", "prompt")
MAX_REPORTED_ERRORS: Final = 10
_FENCE_RE: Final = re.compile(r"\s*```(?:json)?[ \t]*\n(.*)\n[ \t]*```\s*", re.IGNORECASE | re.DOTALL)


def _sum(first: int | None, second: int | None) -> int | None:
    return first + second if first is not None and second is not None else None


def unfenced(answer: str) -> str:
    """The answer without a Markdown code fence around all of it. Any client removes one, so it says nothing about quality."""
    match = _FENCE_RE.fullmatch(answer)
    return match[1] if match else answer


def with_schema(messages: Sequence[Message], schema: Mapping[str, Any]) -> list[Message]:
    assert messages and messages[0]["role"] == "system", "every task prompt starts with its system message"
    system: Message = {"role": "system", "content": f"{messages[0]['content']}\n\nJSON schema:\n{json.dumps(schema)}"}
    return [system, *messages[1:]]


def generate_json(llm: LLMBackend, messages: Sequence[Message], *, max_tokens: int, schema: Mapping[str, Any],
                  retries: int) -> tuple[Generation, int]:
    """The answer and the number of requests it took; tokens and wall time cover all of them.

    A retry shows the model its answer and the violated constraints, since a greedy model would only repeat itself.
    An answer cut off by the token cap is final: asking again would spend the whole cap again.
    """
    assert retries >= 0
    prompt = with_schema(messages, schema)
    total = llm.generate(prompt, max_tokens=max_tokens)
    attempts = 1
    while attempts <= retries and total.finish_reason != "length":
        answer = unfenced(visible_answer(total.text))
        checks = json_checks(answer, schema)
        if checks["schema_valid"]:
            break
        problems = "; ".join(checks["schema_errors"][:MAX_REPORTED_ERRORS])
        repair: list[Message] = [{"role": "assistant", "content": answer}, {
            "role": "user", "content": f"That answer does not match the JSON schema ({problems}). Return the complete corrected JSON only."}]
        # An empty answer leaves nothing to correct.
        latest = llm.generate([*prompt, *repair] if answer.strip() else prompt, max_tokens=max_tokens)
        attempts += 1
        total = replace(latest, wall_time_s=total.wall_time_s + latest.wall_time_s, first_token_s=total.first_token_s,
                        prompt_tokens=_sum(total.prompt_tokens, latest.prompt_tokens),
                        completion_tokens=_sum(total.completion_tokens, latest.completion_tokens),
                        answer_tokens=latest.completion_tokens,
                        reasoning_tokens=_sum(total.reasoning_tokens, latest.reasoning_tokens),
                        reasoning_chars=total.reasoning_chars + latest.reasoning_chars)
    text = unfenced(visible_answer(total.text))
    return (replace(total, text=text) if json_checks(text, schema)["json_parses"] else total), attempts

from dataclasses import replace
import json

import pytest

from msj_bench.backends import Generation, thinking_evidence
from msj_bench.json_mode import generate_json

SCHEMA = {"type": "object", "additionalProperties": False, "properties": {"tags": {"type": "array"}}, "required": ["tags"]}
MESSAGES = [{"role": "system", "content": "Extract."}, {"role": "user", "content": "source"}]
VALID = json.dumps({"tags": []})


class Scripted:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def generate(self, messages, *, max_tokens, schema=None):
        assert schema is None, "the server must not be asked to enforce the format"
        self.requests.append(list(messages))
        text, finish = self.answers.pop(0)
        return Generation(text, "m", 1.0, 10, 5, finish_reason=finish)


def test_a_valid_answer_takes_one_request_with_the_schema_in_the_prompt():
    llm = Scripted((VALID, "stop"))
    generation, attempts = generate_json(llm, MESSAGES, max_tokens=9, schema=SCHEMA, retries=2)
    assert (generation.text, attempts) == (VALID, 1)
    assert json.dumps(SCHEMA) in llm.requests[0][0]["content"] and llm.requests[0][1] == MESSAGES[1]


@pytest.mark.parametrize("bad", ['{"tags": [', '{"tags": [], "extra": 1}', ""])
def test_an_invalid_answer_is_corrected_and_every_request_is_counted(bad):
    llm = Scripted((bad, "stop"), (VALID, "stop"))
    generation, attempts = generate_json(llm, MESSAGES, max_tokens=9, schema=SCHEMA, retries=2)
    assert (generation.text, attempts) == (VALID, 2)
    assert (generation.prompt_tokens, generation.completion_tokens, generation.wall_time_s) == (20, 10, 2.0)
    assert [m["role"] for m in llm.requests[1]] == (["system", "user", "assistant", "user"] if bad else ["system", "user"])


@pytest.mark.parametrize(("finish", "retries", "expected"), [("stop", 2, 3), ("stop", 0, 1), ("length", 2, 1)])
def test_retries_are_bounded_and_a_capped_answer_is_final(finish, retries, expected):
    llm = Scripted(*[("not json", finish)] * 5)
    generation, attempts = generate_json(llm, MESSAGES, max_tokens=9, schema=SCHEMA, retries=retries)
    assert (generation.text, attempts, len(llm.requests)) == ("not json", expected, expected)


@pytest.mark.parametrize("fenced", [f"```json\n{VALID}\n```", f"\n```\n{VALID}\n```\n", f"<think>x</think>```JSON\n{VALID}\n```"])
def test_a_fence_around_the_whole_answer_is_removed_without_a_retry(fenced):
    generation, attempts = generate_json(Scripted((fenced, "stop")), MESSAGES, max_tokens=9, schema=SCHEMA, retries=2)
    assert (generation.text, attempts) == (VALID, 1)


def test_prose_around_a_fence_stays_invalid():
    answer = f"Here it is:\n```json\n{VALID}\n```"
    generation, attempts = generate_json(Scripted((answer, "stop")), MESSAGES, max_tokens=9, schema=SCHEMA, retries=0)
    assert (generation.text, attempts) == (answer, 1)


def test_retries_do_not_look_like_hidden_reasoning():
    class Wordy(Scripted):
        def generate(self, messages, *, max_tokens, schema=None):
            return replace(super().generate(messages, max_tokens=max_tokens, schema=schema), completion_tokens=20)

    generation, attempts = generate_json(Wordy(("not json", "stop"), ("not json", "stop"), (VALID, "stop")), MESSAGES, max_tokens=99, schema=SCHEMA, retries=2)
    assert (attempts, generation.completion_tokens) == (3, 60)
    assert thinking_evidence(generation) is None

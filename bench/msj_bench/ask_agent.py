"""HTTP-independent Ask conversations with tool provenance and replayable turn records."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import date
from typing import Any, Final, Protocol

from .ask_data import Case, World
from .ask_metrics import score_case
from .ask_tools import ASK_TOOLS, AskIndex, Toolbox
from .backends import Generation, Message, thinking_evidence, visible_answer
from .metrics import performance_metrics
from .runpod_client import BenchmarkError
from .tasks import resource_path


# Reasoning is counted, never stored.
REPLAY_FIELDS: Final = frozenset({"reasoning", "reasoning_content", "claude_content", "openai_output", "gemini_content"})


class ChatBackend(Protocol):
    def chat(
        self,
        messages: Sequence[Message],
        *,
        max_tokens: int,
        tools: Sequence[Mapping[str, Any]],
        tool_choice: str | Mapping[str, Any] | None = None,
    ) -> Generation: ...


def system_message(world: World, case: Case) -> str:
    text = (
        resource_path("prompts", "ask.txt")
        .read_text(encoding="utf-8")
        .strip()
        .format(weekday=date.fromisoformat(world.today).strftime("%A"), today=world.today, owner=world.owner)
    )
    if case.preferences:
        text += "\n\nThe user's standing preferences: " + case.preferences
    return text


def sum_performance(calls: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Sum additive figures and retain unknown measurements as null when none were reported."""
    performance: dict[str, Any] = {"model_calls": len(calls)}
    for key in (
        "wall_time_s",
        "prompt_tokens",
        "completion_tokens",
        "delayTime",
        "executionTime",
        "estimated_cost_usd",
        "reasoning_chars",
        "reasoning_tokens",
    ):
        values = [call["performance"][key] for call in calls if call.get("performance", {}).get(key) is not None]
        performance[key] = sum(values) if values else None
    seconds = performance["executionTime"]
    seconds = seconds / 1000 if seconds is not None else performance["wall_time_s"]
    tokens = performance["completion_tokens"]
    performance["tokens_per_s"] = tokens / seconds if tokens is not None and seconds else None
    return performance


def run_case(
    backend: ChatBackend,
    world: World,
    case: Case,
    *,
    max_tokens: int = 2048,
    max_steps: int = 12,
    step_max_tokens: int | None = None,
    allow_thinking: bool = False,
    hourly_usd: float | None = None,
    expect_model: str | None = None,
    requested_model: str | None = None,
    served_models: Sequence[Mapping[str, Any]] | None = None,
    index: AskIndex | None = None,
) -> dict[str, Any]:
    """Run a chat; backend failures terminate this case while preserving all completed model calls.

    A model call may write `step_max_tokens`, enough to pick the next tool. The final answer may use `max_tokens`:
    a call cut off while it was writing an answer is repeated with that cap, and so is the forced last call.

    An interrupt returns a partial record marked interrupted so the CLI can flush it before stopping.
    """
    if max_steps <= 0 or max_tokens <= 0 or (step_max_tokens is not None and step_max_tokens <= 0):
        raise BenchmarkError("Ask max_steps, max_tokens and step_max_tokens must be positive")
    step_cap = max_tokens if step_max_tokens is None else min(step_max_tokens, max_tokens)
    messages: list[Message] = [{"role": "system", "content": system_message(world, case)}]
    toolbox = Toolbox(world, case, index=index)
    record: dict[str, Any] = {
        "case_id": case.id,
        "world": world.id,
        "category": case.category,
        "archetype": case.archetype,
        "difficulty": case.difficulty,
        "case_fingerprint": case.fingerprint,
        "status": "ok",
        "messages": messages,
        "turns": [],
    }
    stopped = False
    for turn in case.turns:
        result: dict[str, Any] = {
            "user": turn.user,
            "answer": "",
            "status": "not_run" if stopped else "ok",
            "model_calls": [],
            "step_limit_hit": False,
        }
        record["turns"].append(result)
        if stopped:
            result["performance"] = sum_performance([])
            continue
        messages.append({"role": "user", "content": turn.user})
        try:
            step = 0
            answering = False
            while True:
                forced = step == max_steps
                cap = max_tokens if forced or answering else step_cap
                result["step_limit_hit"] = forced
                generation = backend.chat(
                    messages, max_tokens=cap, tools=ASK_TOOLS, tool_choice="none" if forced else None
                )
                evidence = thinking_evidence(generation)
                model_call: dict[str, Any] = {
                    "text": visible_answer(generation.text) if allow_thinking else generation.text,
                    "server_model": generation.model,
                    "finish_reason": generation.finish_reason,
                    "max_tokens": cap,
                    "repeated": False,
                    "thinking_detected": evidence is not None,
                    "performance": performance_metrics(generation, hourly_usd),
                    "tool_calls": [
                        {
                            "id": c.id,
                            "name": c.name,
                            "arguments": c.arguments,
                            "result": "",
                            "invalid": False,
                            "faulted": False,
                            "seen": [],
                            "read": [],
                            "executed": False,
                        }
                        for c in generation.tool_calls
                    ],
                }
                result["model_calls"].append(model_call)
                echoed = served_models is not None and generation.model == requested_model
                if expect_model and not echoed and expect_model.casefold() not in (generation.model or "").casefold():
                    raise BenchmarkError(
                        "Server model does not match --expect-model; load the intended model or correct the expectation"
                    )
                if evidence and not allow_thinking:
                    raise BenchmarkError(
                        f"Reasoning output detected although enable_thinking=false was requested: {evidence}. "
                        "Fix the server's chat template or pass --allow-thinking to record it"
                    )
                text = model_call["text"]
                cut = generation.finish_reason == "length" and not generation.tool_calls and bool(text.strip())
                if cut and cap < max_tokens:
                    # The cut answer stays in the record and its tokens count, but the model never sees it.
                    model_call["repeated"] = answering = True
                    continue
                # Reasoning goes back with the message: models plan their next search from it, and Claude requires it.
                assistant: Message = {"role": "assistant", "content": text, **generation.replay}  # type: ignore[typeddict-item]
                # Tool calls sent despite tool_choice=none stay unexecuted (recorded with executed=False) and out
                # of the chat, so the next turn's request has no call without a result; the text is the answer.
                if generation.tool_calls and not forced:
                    assistant["tool_calls"] = [
                        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                        for c in generation.tool_calls
                    ]
                messages.append(assistant)
                if forced or not generation.tool_calls:
                    result["answer"] = text
                    break
                for call, stored in zip(generation.tool_calls, model_call["tool_calls"], strict=True):
                    output = toolbox.execute(call.name, call.arguments)
                    stored.update(
                        result=output.text,
                        executed=True,
                        **{key: value for key, value in asdict(output).items() if key != "text"},
                    )
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": output.text})
                step += 1
                answering = False
        except BenchmarkError as exc:
            result.update(status="error", error=str(exc))
            record["status"] = "error"
            stopped = True
        except KeyboardInterrupt:
            result.update(status="error", error="Interrupted during this turn")
            record.update(status="error", interrupted=True)
            stopped = True
        finally:
            result["performance"] = sum_performance(result["model_calls"])
    score_case(world, case, record)
    record["messages"] = [{k: v for k, v in m.items() if k not in REPLAY_FIELDS} for m in messages]
    record["performance"] = sum_performance([call for t in record["turns"] for call in t["model_calls"]])
    return record

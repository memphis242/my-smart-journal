"""Shared fictional fixtures and an HTTP-free scripted Ask backend."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
import hashlib
import math
from pathlib import Path
import re
from typing import Any, Final

from msj_bench.ask_data import World, load_world
from msj_bench.ask_embed import Vector
from msj_bench.backends import Generation, Message, ToolCall

MINI: Final = Path(__file__).parent / "data" / "ask-mini"
MINI_WORLD: Final = MINI / "worlds" / "mini"


class WordEncoder:
    """A model-free encoder: texts are close when they share words, compared by their first five letters."""

    SIZE: Final = 512

    def chunks(self, text: str) -> tuple[str, ...]:
        return (text,)

    def passages(self, texts: Sequence[str]) -> list[Vector]:
        return [self.query(text) for text in texts]

    def query(self, text: str) -> Vector:
        counts = [0.0] * self.SIZE
        for word in {w[:5] for w in re.findall(r"\w+", text.casefold())}:
            counts[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4]) % self.SIZE] += 1.0
        norm = math.hypot(*counts) or 1.0
        return tuple(c / norm for c in counts)


def mini_world() -> World:
    return load_world(MINI_WORLD)


def reply(text: str = "", *calls: tuple[str, dict[str, Any] | str], **kwargs: Any) -> Generation:
    import json

    return Generation(
        text,
        "fiction-model",
        0.2,
        tool_calls=tuple(
            ToolCall(f"call_{i}", name, arguments if isinstance(arguments, str) else json.dumps(arguments))
            for i, (name, arguments) in enumerate(calls, 1)
        ),
        **kwargs,
    )


class ScriptedBackend:
    def __init__(self, *replies: Generation | BaseException) -> None:
        self.replies = iter(replies)
        self.requests: list[dict[str, Any]] = []

    def chat(
        self,
        messages: Sequence[Message],
        *,
        max_tokens: int,
        tools: Sequence[Mapping[str, Any]],
        tool_choice: str | Mapping[str, Any] | None = None,
    ) -> Generation:
        self.requests.append(
            deepcopy(
                {"messages": list(messages), "tools": list(tools), "max_tokens": max_tokens, "tool_choice": tool_choice}
            )
        )
        generation = next(self.replies)
        if isinstance(generation, BaseException):
            raise generation
        return generation

"""Relative weights shared by task diagnostics and the five-round comparison."""

from types import MappingProxyType
from typing import Final

FIDELITY: Final = 45
CONCISENESS: Final = 20
AGENTIC: Final = 20
EFFICIENCY: Final = 15
WEIGHTS: Final = MappingProxyType({"fidelity": FIDELITY, "conciseness": CONCISENESS,
                                  "agentic": AGENTIC, "efficiency": EFFICIENCY})
assert sum(WEIGHTS.values()) == 100 and min(WEIGHTS.values()) > 0


def quality(fidelity: float, conciseness: float, agentic: float | None = None) -> float:
    points = FIDELITY * fidelity + CONCISENESS * conciseness
    weight = FIDELITY + CONCISENESS
    return points / weight if agentic is None else (points + AGENTIC * agentic) / (weight + AGENTIC)

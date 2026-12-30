"""The summarization suite's score: one number per item and task, weighted by input length.

The suite exists to tell closely tied models apart on the inputs that matter most, long recordings. Every item gets a
score between 0 and 1 from its deterministic metrics, items are weighted by the length band of their transcript, and a
difference between two models comes with a bootstrap interval that resamples items inside each band.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import pairwise
import random
from typing import Any, Final

from .weights import quality
from .metrics import canonical_tokens


@dataclass(frozen=True)
class LengthBand:
    """Transcripts of at least `min_words` words (up to the next band).

    weight: what one item of the band counts in a suite score.
    """
    name: str
    min_words: int
    weight: float


# A voice note, a long dictated note, a short meeting or call, a full meeting.
LENGTH_BANDS: Final = (LengthBand("short", 0, 1.0), LengthBand("medium", 300, 2.0),
                       LengthBand("long", 1000, 4.0), LengthBand("xlong", 3000, 6.0))
assert all(low.min_words < high.min_words and low.weight < high.weight
           for low, high in pairwise(LENGTH_BANDS)), "longer bands weigh more"
# An extraction may be this many times as long as a summary because its schema can repeat facts.
EXTRACTION_ALLOWANCE: Final = 1.25
# Anchor the envelope to complete reference summaries, independently of candidate outputs.
WORD_LIMITS: Final = ((0, 0), (200, 150), (300, 210), (600, 330), (1000, 510), (1500, 600), (3000, 900))
assert all(x < y and a < b and a * y >= b * x for (x, a), (y, b) in pairwise(WORD_LIMITS))
# An unsupported statement costs as much as this many missed key facts: a missing detail can be looked up in the
# entry, a confident wrong one is only found by rereading everything.
ERROR_COST: Final = 3.0
SUITE_SCORE_TASKS: Final = ("summarize", "extract")
BOOTSTRAP_RESAMPLES: Final = 10000
BOOTSTRAP_SEED: Final = 20261224
MIN_ITEMS_FOR_INTERVAL: Final = 6


def word_count(text: str) -> int:
    return len(text.split())


def length_band(words: int) -> LengthBand:
    assert words >= 0
    return next(band for band in reversed(LENGTH_BANDS) if words >= band.min_words)


def allowed_ratio(task: str, words: int) -> float:
    """Continuous allowance based on linearly interpolated output word limits."""
    assert task in SUITE_SCORE_TASKS
    assert words >= 0
    # Interpolating word counts keeps the allowance nondecreasing with input size.
    anchors = WORD_LIMITS
    if words == 0:
        ratio = anchors[1][1] / anchors[1][0]
    elif words >= anchors[-1][0]:
        ratio = anchors[-1][1] / anchors[-1][0]
    else:
        for (lo, left), (hi, right) in pairwise(anchors):
            if words <= hi:
                allowance = left + (right - left) * (words - lo) / (hi - lo)
                ratio = allowance / words
                break
        else:
            raise AssertionError("word count must fall within an allowance segment")
    return ratio * (EXTRACTION_ALLOWANCE if task == "extract" else 1.0)


def length_multiplier(task: str, ratio: float, words: int) -> float:
    """1 up to the allowed length, then falling linearly to 0 at twice that length."""
    return min(1.0, max(0.0, 2.0 - ratio / allowed_ratio(task, words)))


def _count(metrics: Mapping[str, Any], key: str) -> float:
    value = metrics.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def unsupported_statements(task: str, metrics: Mapping[str, Any]) -> float:
    """How many things the output states that the source does not support.

    Flags for a summary and ungrounded fields for an extraction, plus values the speaker corrected away, unfinished
    work presented as done, things tied to the wrong person, and inferred values. An inferred number is left to
    the flags or the grounding check, which already see a number the source lacks, so only inferred words count here.
    """
    inferred = [value for value in metrics.get("inferred_value_mentions") or ()
                if not any(token[-1].isdigit() for token in canonical_tokens(value))]
    primary = "ungrounded_field_count" if task == "extract" else "hallucination_flag_count"
    return (_count(metrics, primary) + _count(metrics, "superseded_value_mention_count")
            + _count(metrics, "unfinished_claimed_count") + _count(metrics, "misattribution_count") + len(inferred))


def item_components(task: str, metrics: Mapping[str, Any], words: int) -> tuple[float, float] | None:
    """Return lexical fidelity and conciseness, or None when no annotations are scorable."""
    assert task in SUITE_SCORE_TASKS
    total = _count(metrics, "key_facts_total") + _count(metrics, "attributions_total")
    if not total:
        return None
    if task == "extract" and metrics.get("schema_valid") is not True:
        return 0.0, 0.0
    found = _count(metrics, "key_facts_found") + _count(metrics, "attributions_correct")
    fidelity = found / (total + ERROR_COST * unsupported_statements(task, metrics))
    ratio = metrics.get("compression_ratio")
    # A missing length or an answer with no credited facts cannot earn brevity credit.
    concise = (length_multiplier(task, ratio, words)
               if found > 0 and isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and ratio >= 0 else 0.0)
    assert 0.0 <= fidelity <= 1.0 and 0.0 <= concise <= 1.0
    return fidelity, concise


def item_score(task: str, metrics: Mapping[str, Any], words: int) -> float | None:
    """Combine the two measured dimensions in the requested 45:20 ratio."""
    components = item_components(task, metrics, words)
    return None if components is None else quality(*components)


def weighted_mean(scores: Mapping[str, float], weights: Mapping[str, float]) -> float | None:
    """The weighted mean of the scores, each item weighing what `weights` gives it; None without items."""
    total = sum(weights[item] for item in scores)
    return sum(weights[item] * score for item, score in scores.items()) / total if total else None


def paired_weighted_difference(candidate: Mapping[str, float], baseline: Mapping[str, float], weights: Mapping[str, float],
                               strata: Mapping[str, str]) -> dict[str, Any] | None:
    """The weighted mean difference (candidate - baseline) over shared items, with a 95% bootstrap interval.

    The bootstrap resamples items inside each stratum (the length band), so every resample has the suite's own mix
    of lengths and the interval speaks to "would this hold on other items like these". With fewer than
    MIN_ITEMS_FOR_INTERVAL shared items no interval is given.
    """
    shared = sorted(set(candidate) & set(baseline))
    if not shared:
        return None
    deltas = {item: candidate[item] - baseline[item] for item in shared}
    mean = weighted_mean(deltas, weights)
    assert mean is not None
    result: dict[str, Any] = {"n": len(shared), "mean": mean, "wins": sum(d > 0 for d in deltas.values()),
                              "losses": sum(d < 0 for d in deltas.values()), "low": None, "high": None}
    if len(shared) >= MIN_ITEMS_FOR_INTERVAL:
        groups: dict[str, list[tuple[float, float]]] = {}
        for item in shared:
            groups.setdefault(strata[item], []).append((weights[item], deltas[item]))
        rng = random.Random(BOOTSTRAP_SEED)
        means: list[float] = []
        for _ in range(BOOTSTRAP_RESAMPLES):
            drawn = [pair for rows in groups.values() for pair in rng.choices(rows, k=len(rows))]
            means.append(sum(weight * delta for weight, delta in drawn) / sum(weight for weight, _ in drawn))
        means.sort()
        result.update(low=means[int(0.025 * BOOTSTRAP_RESAMPLES)], high=means[int(0.975 * BOOTSTRAP_RESAMPLES) - 1])
    return result

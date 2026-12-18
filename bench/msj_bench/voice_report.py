"""Evaluate anonymized voice traces locally. No network, model calls or journal access."""

import argparse
import json
import math
import statistics
from collections import Counter
from pathlib import Path

# The first meaningful sound excludes a filler chime or a speculative acknowledgement.
STAGES = ("speech_end", "capture_end", "transcript", "reply", "audible")
CASES = {"answer", "done", "child", "skip", "repeat", "correct", "cancel", "ambiguous"}
FIELDS = {"case", "pause_ms", "outcome_ok", "unsafe_write", "restart", *STAGES}


def _ms(value: object, field: str) -> int:
    if type(value) is not int or not 0 <= value <= 86_400_000:
        raise ValueError(
            f"{field} must be integer milliseconds in the range 0 to 86400000"
        )
    return value


def _distribution(values: list[int]) -> dict[str, float]:
    assert values
    return {
        "median_ms": statistics.median(values),
        "p95_ms": sorted(values)[math.ceil(0.95 * len(values)) - 1],
        "max_ms": max(values),
    }


def evaluate(trace: object) -> dict[str, object]:
    if not isinstance(trace, dict) or set(trace) != {"startup_ms", "turns"}:
        raise ValueError("Provide exactly startup_ms and turns at the top level")
    startup = _ms(trace["startup_ms"], "startup_ms")
    turns = trace["turns"]
    if not isinstance(turns, list) or not turns:
        raise ValueError("turns must be a nonempty array, including failed attempts")
    durations = {key: [] for key in STAGES[1:]}
    total: list[int] = []
    counts: Counter[str] = Counter()
    problems: list[str] = []
    longest_pause = 0
    for index, row in enumerate(turns, 1):
        if not isinstance(row, dict) or set(row) != FIELDS:
            raise ValueError(
                f"Turn {index}: supply only the fields listed in docs/voice-check-ins.md"
            )
        case = row["case"]
        if not isinstance(case, str) or case not in CASES:
            raise ValueError(
                f"Turn {index}: unknown test case, see docs/voice-check-ins.md"
            )
        counts[case] += 1
        pause = _ms(row["pause_ms"], f"Turn {index} pause_ms")
        if index > 1:
            longest_pause = max(longest_pause, pause)
        for flag, expected in (
            ("outcome_ok", True),
            ("unsafe_write", False),
            ("restart", False),
        ):
            if type(row[flag]) is not bool:
                raise ValueError(f"Turn {index}: {flag} must be a boolean")
            if row[flag] != expected:
                problems.append(f"Turn {index}: {flag} was {row[flag]}")
        if row["audible"] is None:
            problems.append(f"Turn {index}: no audible response")
            continue
        marks = [_ms(row[key], f"Turn {index} {key}") for key in STAGES]
        if marks != sorted(marks):
            raise ValueError(
                f"Turn {index}: timestamps must follow {' <= '.join(STAGES)}"
            )
        total.append(marks[-1] - marks[0])
        for n, key in enumerate(STAGES[1:], 1):
            durations[key].append(marks[n] - marks[n - 1])
    if len(turns) < 30:
        problems.append("Collect at least 30 turns")
    if missing := CASES.difference(counts):
        problems.append("Missing cases: " + ", ".join(sorted(missing)))
    if longest_pause < 60_000:
        problems.append("Include a pause of at least 60 seconds before a turn")
    timings = _distribution(total) if total else None
    if timings and (timings["median_ms"] > 1500 or timings["p95_ms"] > 2500):
        problems.append(
            "Speech-to-audio latency exceeds the 1500 ms median or 2500 ms p95 target"
        )
    return {
        "startup_ms": startup,
        "attempts": len(turns),
        "spoken_replies": len(total),
        "cases": dict(counts),
        "speech_to_audio": timings,
        "stage_durations": {k: _distribution(v) for k, v in durations.items() if v},
        "passed": not problems,
        "problems": problems,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    args = parser.parse_args()
    try:
        report = evaluate(json.loads(args.trace.read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(f"Cannot evaluate {args.trace}: {exc}")
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

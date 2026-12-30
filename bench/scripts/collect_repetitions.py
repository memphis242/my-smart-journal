#!/usr/bin/env python3
"""Print completed summarization and Ask run directories from sweep state."""
import argparse
import json
from pathlib import Path
import sys


def collect(state_dir: Path) -> list[Path]:
    path = state_dir / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    groups = [state["repetitions"]] if "repetitions" in state else [entry["repetitions"] for entry in state.values() if "repetitions" in entry]
    results = []
    for group in groups:
        for repetition, entry in group.items():
            if entry.get("status") != "done":
                continue
            found = set()
            output = Path(entry["output"])
            for metadata_path in sorted(output.glob("*/run.json")):
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                if metadata.get("series", "").startswith(("smoke-", "acceptance-")):
                    continue
                kind = "ask" if metadata.get("kind") == "ask" else "suite" if metadata.get("dataset") == "summarize-suite" else None
                if kind:
                    if kind in found or metadata.get("repetition") != int(repetition):
                        raise ValueError(f"{output}: duplicate {kind} run or repetition metadata mismatch")
                    found.add(kind)
                    results.append(metadata_path.parent)
            if not found:
                raise ValueError(f"{output}: completed repetition has no suite or Ask runs")
    if not results:
        raise ValueError(f"{path}: no completed suite or Ask runs")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    args = parser.parse_args()
    try:
        for path in collect(args.state):
            print(path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Error collecting results from {args.state}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

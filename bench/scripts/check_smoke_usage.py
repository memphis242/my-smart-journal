#!/usr/bin/env python3
"""Warn if a smoke run did not report token usage."""
import json
from pathlib import Path
import sys


def main() -> None:
    root, series = Path(sys.argv[1]), sys.argv[2]
    for metadata_path in sorted(root.glob("*/run.json")):
        try:
            meta = json.loads(metadata_path.read_text(encoding="utf-8"))
            if meta.get("series") != f"smoke-{series}":
                continue
            rows = [json.loads(line) for line in (metadata_path.parent / "results.jsonl").read_text(encoding="utf-8").splitlines()]
            if not rows or any(row.get("performance", {}).get("completion_tokens") is None or row.get("performance", {}).get("prompt_tokens") is None for row in rows):
                print(f"Warning: token usage missing in {metadata_path.parent}; inference-efficiency scoring may be unavailable", file=sys.stderr)
        except (OSError, ValueError, TypeError) as exc:
            print(f"Warning: could not check token usage at {metadata_path.parent}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()

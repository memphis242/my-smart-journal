"""Single-run diagnostic charts. Use msj_bench.composite for five-round model selection.

  python -m msj_bench.ranking RUN_DIR... --models models.toml --baseline SERIES --out-dir DIR [--chrome PATH]

Writes suite-ranking.svg, ask-ranking.svg, scores.json and tables.md, using the metrics stored in each run and the offline Ask
score. With --chrome (a Chromium binary) each SVG is also rendered to a PNG. models.toml maps each series to its display name:
`[series."muse-glimmer"]`, `name = "..."`, and `hosted = true` for a hosted reference model. Series it leaves out are refused.
"""
import argparse
import json
import subprocess
import tomllib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final
from xml.sax.saxutils import escape

from .ask_metrics import aggregate
from .ask_report import paired_difference
from .datasets import SUITE, SUITE_TASKS, load_dataset
from .metrics import METRICS_VERSION
from .suite import LENGTH_BANDS, paired_weighted_difference, weighted_mean
from .suite_report import collect_scores

SURFACE: Final = "#ffffff"
INK: Final = "#191919"
MUTED: Final = "#666666"
GRID: Final = "#e4e4e4"
SELF_HOSTED: Final = "#257de0"
HOSTED: Final = "#f47230"
FONT: Final = "system-ui, 'Adwaita Sans', 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
WIDTH: Final = 1200
ROW: Final = 32
TOP: Final = 128
PLOT_LEFT: Final = 270
PLOT_RIGHT: Final = 1000


@dataclass(frozen=True)
class Entry:
    """One model's score in points (0 to 100), its interval, and its paired difference from the baseline."""

    series: str
    name: str
    hosted: bool
    score: float
    low: float
    high: float
    difference: tuple[float, float, float] | None
    groups: Mapping[str, float]
    items: int

    def __post_init__(self) -> None:
        assert 0 <= self.low <= self.score <= self.high <= 100, self


def _points(stats: Mapping[str, Any] | None) -> tuple[float, float, float]:
    if stats is None or stats["low"] is None:
        raise ValueError("too few shared items for a 95% interval")
    return 100 * stats["mean"], 100 * stats["low"], 100 * stats["high"]


def read_runs(paths: Sequence[Path], kind: str) -> dict[str, list[dict[str, Any]]]:
    """The records of each series' run on the dataset `kind` ("suite" or "ask"), refusing two runs of one series."""
    runs: dict[str, list[dict[str, Any]]] = {}
    for path in paths:
        if not path.name.endswith(f"-{kind}"):
            continue
        series = json.loads((path / "run.json").read_text())["series"]
        if series in runs:
            raise ValueError(f"two {kind} runs of {series}")
        runs[series] = [json.loads(line) for line in (path / "results.jsonl").read_text().splitlines()]
    return runs


def rank(entries: Sequence[Entry]) -> list[Entry]:
    return sorted(entries, key=lambda entry: (-entry.score, entry.name))


def suite_entries(runs: Mapping[str, Sequence[Mapping[str, Any]]], names: Mapping[str, Mapping[str, Any]],
                  baseline: str) -> list[Entry]:
    items = {item.id: item for item in load_dataset(SUITE)}
    collected = {series: collect_scores(records, items) for series, records in runs.items()}
    reference = collected[baseline].scores()
    entries = []
    for series, scores in collected.items():
        if scores.excluded:
            raise ValueError(f"{series}: {scores.excluded} records do not match the current fixtures")
        values, weights = scores.scores(), scores.weights
        strata = {row["item_id"]: row["band"] for row in scores.rows}
        mean, low, high = _points(paired_weighted_difference(values, dict.fromkeys(values, 0.0), weights, strata))
        groups = {task: weighted_mean(scores.scores(task), weights) for task in SUITE_TASKS}
        groups |= {band.name: weighted_mean(scores.scores(band=band.name), weights) for band in LENGTH_BANDS}
        difference = None if series == baseline else _points(
            paired_weighted_difference(values, reference, weights, strata))
        entries.append(Entry(series, names[series]["name"], names[series].get("hosted", False), mean, low, high, difference,
                             {key: 100 * value for key, value in groups.items() if value is not None}, scores.ok))
    return rank(entries)


def ask_entries(runs: Mapping[str, Sequence[Mapping[str, Any]]], names: Mapping[str, Mapping[str, Any]],
                baseline: str) -> list[Entry]:
    values = {series: {r["case_id"]: r["score"] for r in records} for series, records in runs.items()}
    entries = []
    for series, records in runs.items():
        categories = {r["case_id"]: r["category"] for r in records}
        mean, low, high = _points(paired_difference(values[series], dict.fromkeys(values[series], 0.0), categories))
        summary = aggregate(records)
        groups = {name: 100 * group["score"] for dimension in ("per_category", "per_difficulty")
                  for name, group in summary[dimension].items()}
        difference = None if series == baseline else _points(
            paired_difference(values[series], values[baseline], categories))
        entries.append(Entry(series, names[series]["name"], names[series].get("hosted", False), mean, low, high, difference,
                             groups, sum(r["status"] == "ok" for r in records)))
    return rank(entries)


def _text(x: float, y: float, content: str, *, size: int = 14, fill: str = INK, anchor: str = "start",
          weight: int = 400) -> str:
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" text-anchor="{anchor}" '
            f'font-weight="{weight}">{escape(content)}</text>')


def _marker(x: float, y: float, hosted: bool) -> str:
    """A circle for a self-hosted model, a diamond for a hosted one, so that color is not the only difference."""
    if hosted:
        shape = f'<path d="M{x:.1f} {y - 6:.1f}l6 6l-6 6l-6 -6z"'
    else:
        shape = f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5"'
    return f'{shape} fill="{HOSTED if hosted else SELF_HOSTED}"/>'


def chart(entries: Sequence[Entry], title: str, subtitle: str) -> str:
    """A ranked dot plot, best model first, with a whisker for each 95% interval."""
    def x(score: float) -> float:
        return PLOT_LEFT + (PLOT_RIGHT - PLOT_LEFT) * score / 100

    bottom = TOP + ROW * len(entries)
    height = bottom + 60
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" width="{WIDTH}" height="{height}" '
             f'role="img" aria-label="{escape(title, {chr(34): "&quot;"})}" font-family="{FONT}">',
             f'<rect width="{WIDTH}" height="{height}" fill="{SURFACE}"/>',
             _text(24, 38, title, size=22, weight=600), _text(24, 64, subtitle, fill=MUTED),
             _marker(30, 91, False), _text(42, 96, "Self-hosted", fill=MUTED),
             _marker(146, 91, True), _text(158, 96, "Hosted reference, low reasoning", fill=MUTED),
             _text(WIDTH - 24, TOP - 10, "Score [95% interval]", size=13, fill=MUTED, anchor="end")]
    for tick in range(0, 101, 20):
        parts += [f'<line x1="{x(tick):.1f}" x2="{x(tick):.1f}" y1="{TOP}" y2="{bottom}" stroke="{GRID}"/>',
                  _text(x(tick), bottom + 20, str(tick), size=13, fill=MUTED, anchor="middle")]
    parts.append(_text((PLOT_LEFT + PLOT_RIGHT) / 2, bottom + 44, "Score (0 to 100, higher is better)", size=13, fill=MUTED,
                       anchor="middle"))
    for position, entry in enumerate(entries, 1):
        y = TOP + ROW * (position - 0.5)
        low, high = x(entry.low), x(entry.high)
        color = HOSTED if entry.hosted else SELF_HOSTED
        parts += [_text(46, y + 5, str(position), fill=MUTED, anchor="end"), _text(58, y + 5, entry.name),
                  f'<path d="M{low:.1f} {y:.1f}H{high:.1f}M{low:.1f} {y - 7:.1f}v14M{high:.1f} {y - 7:.1f}v14" '
                  f'stroke="{color}" stroke-width="2" fill="none"/>',
                  _marker(x(entry.score), y, entry.hosted),
                  _text(WIDTH - 24, y + 5, f"{entry.score:.1f} [{entry.low:.1f}, {entry.high:.1f}]", anchor="end")]
    return "\n".join([*parts, "</svg>", ""])


def table(entries: Sequence[Entry], groups: Sequence[str], baseline_name: str, unit: str) -> str:
    rows = [["#", "Model", "Score", "95% interval", f"Difference from {baseline_name} [95% interval]", *groups, unit]]
    rows.append(["---:", "---", *["---:"] * (len(rows[0]) - 2)])
    for position, entry in enumerate(entries, 1):
        difference = "baseline"
        if entry.difference is not None:
            mean, low, high = entry.difference
            difference = f"{mean:+.1f} [{low:+.1f}, {high:+.1f}]{' *' if low > 0 or high < 0 else ''}"
        rows.append([str(position), f"*{entry.name}*" if entry.hosted else entry.name, f"{entry.score:.1f}",
                     f"{entry.low:.1f} to {entry.high:.1f}", difference,
                     *(f"{entry.groups[group]:.1f}" if group in entry.groups else "-" for group in groups), str(entry.items)])
    return "\n".join("| " + " | ".join(row) + " |" for row in rows) + "\n"


def render_png(chrome: Path, svg: Path, height: int) -> None:
    target = svg.with_suffix(".png")
    subprocess.run([str(chrome), "--headless", "--hide-scrollbars", "--force-device-scale-factor=2",
                    f"--window-size={WIDTH},{height}", f"--screenshot={target.resolve()}", svg.resolve().as_uri()],
                   check=True, capture_output=True, timeout=60)
    if not target.exists():
        raise RuntimeError(f"{chrome} did not write {target}")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--chrome", type=Path)
    args = parser.parse_args(argv)
    names = tomllib.loads(args.models.read_text())["series"]
    suite, ask = read_runs(args.runs, "suite"), read_runs(args.runs, "ask")
    for kind, runs in (("suite", suite), ("Ask", ask)):
        if unnamed := sorted(runs.keys() - names.keys()):
            parser.error(f"{args.models} does not name {', '.join(unnamed)}")
        if args.baseline not in runs:
            parser.error(f"the baseline {args.baseline} has no {kind} run")
    versions: dict[int, list[str]] = defaultdict(list)
    for path in args.runs:
        versions[json.loads((path / "run.json").read_text())["metrics_version"]].append(path.name)
    if len(versions) != 1:
        parser.error(f"runs were scored by different metrics versions: {dict(versions)}")
    if next(iter(versions)) != METRICS_VERSION:
        parser.error(f"Stored metrics are from a different scoring version. Use version {METRICS_VERSION} runs "
                     "or use the original benchmark checkout to reproduce a historical chart.")
    ranked = {"suite": suite_entries(suite, names, args.baseline), "ask": ask_entries(ask, names, args.baseline)}
    charts = {"suite": ("Summarization suite: single-run diagnostic", "275 fictional recordings, summarized and extracted. "
                        "Whiskers: 95% bootstrap interval over the recordings."),
              "ask": ("Ask suite: single-run diagnostic", "102 fictional questions answered by searching notes; offline score. "
                      "Whiskers: 95% bootstrap interval over the questions.")}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    for kind, (title, subtitle) in charts.items():
        svg = args.out_dir / f"{kind}-ranking.svg"
        svg.write_text(chart(ranked[kind], title, subtitle))
        if args.chrome:
            render_png(args.chrome, svg, TOP + ROW * len(ranked[kind]) + 60)
    baseline_name = names[args.baseline]["name"]
    categories = sorted({r["category"] for records in ask.values() for r in records})
    (args.out_dir / "tables.md").write_text(
        "## Suite\n\n" + table(ranked["suite"], [*SUITE_TASKS, *(b.name for b in LENGTH_BANDS)], baseline_name, "Answers")
        + "\n## Ask\n\n" + table(ranked["ask"], [*categories, "plain", "tricky", "hard"], baseline_name, "Cases"))
    (args.out_dir / "scores.json").write_text(json.dumps(
        {"metrics_version": next(iter(versions)), "baseline": args.baseline,
         **{kind: [asdict(entry) for entry in entries] for kind, entries in ranked.items()}},
        indent=1, default=dict) + "\n")


if __name__ == "__main__":
    main()

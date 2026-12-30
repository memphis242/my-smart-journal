"""Length-weighted suite aggregates shared by run summaries and comparison reports."""

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
import csv
from dataclasses import dataclass, field
from pathlib import Path
from statistics import fmean
from typing import Any, Final

from .weights import quality
from .datasets import SUITE, SUITE_CATEGORIES, SUITE_DIFFICULTIES, SUITE_TASKS, JournalItem, load_dataset
from .suite import (BOOTSTRAP_RESAMPLES, ERROR_COST, EXTRACTION_ALLOWANCE, LENGTH_BANDS, MIN_ITEMS_FOR_INTERVAL, WORD_LIMITS,
                    item_components, length_band, paired_weighted_difference, weighted_mean, word_count)

CSV_COLUMNS: Final = ("series", "item_id", "task", "category", "difficulty", "band", "words", "weight", "score", "fidelity", "conciseness")


@dataclass
class SuiteScores:
    rows: list[dict[str, Any]] = field(default_factory=list)
    excluded: int = 0
    ok: int = 0
    total: int = 0

    def scores(self, task: str | None = None, *, component: str = "score", **filters: str) -> dict[str, float]:
        grouped: dict[str, list[float]] = defaultdict(list)
        for row in self.rows:
            if (task is None or row["task"] == task) and all(row[key] == value for key, value in filters.items()):
                if row[component] is not None:
                    grouped[row["item_id"]].append(row[component])
        return {item: fmean(values) for item, values in grouped.items()}

    @property
    def weights(self) -> dict[str, float]:
        return {row["item_id"]: row["weight"] for row in self.rows}


def collect_scores(records: Sequence[Mapping[str, Any]], items: Mapping[str, JournalItem]) -> SuiteScores:
    result = SuiteScores()
    for record in records:
        if record["task"] not in SUITE_TASKS:
            continue
        item = items.get(record["item_id"])
        if item is None or item.raw_transcript != record["source"]:
            result.excluded += 1
            continue
        words = word_count(item.raw_transcript)
        band = length_band(words)
        successful = record["status"] == "ok"
        result.ok += successful
        result.total += 1
        components = item_components(record["task"], record["metrics"], words) if successful else (0.0, 0.0)
        fidelity, conciseness = components if components is not None else (None, None)
        score = quality(fidelity, conciseness) if fidelity is not None and conciseness is not None else None
        result.rows.append({"item_id": item.id, "task": record["task"], "category": item.category,
                            "difficulty": item.difficulty, "band": band.name, "words": words, "weight": band.weight,
                            "score": score, "fidelity": fidelity, "conciseness": conciseness})
    return result


def score_summary(scores: SuiteScores) -> dict[str, Any]:
    def group(task: str | None = None, *, component: str = "score", **filters: str) -> dict[str, Any]:
        values = scores.scores(task, component=component, **filters)
        return {"score": weighted_mean(values, scores.weights), "items": len(values)}
    return {"overall": group(), "fidelity": group(component="fidelity"),
            "conciseness": group(component="conciseness"), "tasks": {task: group(task) for task in SUITE_TASKS},
            "bands": {band.name: group(band=band.name) for band in LENGTH_BANDS},
            "ok": scores.ok, "total": scores.total, "excluded": scores.excluded}


def _collect_runs(runs: Sequence[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]],
                  series_of: Callable[[Mapping[str, Any]], str]) -> tuple[dict[str, SuiteScores], dict[str, JournalItem]]:
    records: dict[str, list[Mapping[str, Any]]] = {}
    for summary, rows in runs:
        if summary.get("dataset") == SUITE:
            records.setdefault(series_of(summary), []).extend(rows)
    items = {item.id: item for item in load_dataset(SUITE)} if records else {}
    return {series: collect_scores(rows, items) for series, rows in records.items()}, items


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(str(cell).replace("|", "\\|").replace("\n", " ") for cell in cells) + " |"


def suite_section(runs: Sequence[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]], order: Sequence[str],
                  baseline: str, *, series_of: Callable[[Mapping[str, Any]], str]) -> tuple[list[str], list[str]]:
    collected, items = _collect_runs(runs, series_of)
    if not collected:
        return [], []
    present = [series for series in order if series in collected]
    notes = [f"{series}: {scores.excluded} record(s) left out of the suite score and rating sheets (item missing from, or source differs in, "
             "the current fixture set)" for series, scores in collected.items() if scores.excluded]
    coverage = {series: {(row["item_id"], row["task"]) for row in scores.rows if row["score"] is not None}
                for series, scores in collected.items()}
    if len({frozenset(pairs) for pairs in coverage.values()}) > 1:
        notes.append("Suite score: series cover different items or tasks; scores use each series' own items and tasks, "
                     "paired differences use shared items only; no best is marked")
    comparable = len(set(map(frozenset, coverage.values()))) == 1 and all(s.ok == s.total for s in collected.values())
    lines = ["", "## Suite score", "",
             f"Fidelity = (key facts found + attributions right) / (key facts total + attributions total + "
             f"{ERROR_COST:g} * unsupported statements). Invalid-schema extractions and failed requests score 0. "
             "The task score combines fidelity and conciseness with weights 45 and 20. "
             "An item's overall score averages its scored suite tasks; group scores are weighted means over items. "
             "Missing records are omitted. Unsupported statements count flags (summary) or ungrounded fields "
             "(extraction), stale values, unfinished claims, misattributions and inferred words; inferred numbers "
             "are already covered by flags or grounding.", "",
             "Conciseness = min(1, max(0, 2 - compression ratio / allowed ratio)); an extraction is allowed "
             f"{EXTRACTION_ALLOWANCE:g} times the summary ratio. Allowed word counts interpolate continuously between "
             f"{WORD_LIMITS}, and rise by 0.3 words per source word thereafter. "
             "A response with no credited facts or no length receives zero conciseness credit. "
             "Scores below are points on a 0-100 scale. Bands use the current fixture transcript.", "",
             _row(["Band", "Words", "Weight/item", "Suite items", "Share of total weight"]), _row(["---"] * 5)]
    counts = {band.name: sum(length_band(word_count(item.raw_transcript)) == band for item in items.values()) for band in LENGTH_BANDS}
    total_weight = sum(counts[band.name] * band.weight for band in LENGTH_BANDS)
    for index, band in enumerate(LENGTH_BANDS):
        end = str(LENGTH_BANDS[index + 1].min_words - 1) if index + 1 < len(LENGTH_BANDS) else "up"
        lines.append(_row([band.name, f"{band.min_words}-{end}", f"{band.weight:g}", str(counts[band.name]),
                           f"{100 * counts[band.name] * band.weight / total_weight:.1f}%"]))

    def table(headers: Sequence[str], groups: Sequence[Mapping[str, dict[str, float]]], *, counts: bool = False) -> None:
        lines.extend(["", _row(["Series", *headers, *(["OK/total item-tasks"] if counts else [])]),
                      _row(["---"] * (len(headers) + 1 + counts))])
        values = [{series: weighted_mean(group[series], collected[series].weights) for series in present} for group in groups]
        for series in present:
            cells = [series]
            for column in values:
                value = column[series]
                known = [v for v in column.values() if v is not None]
                best = max(known) if comparable and len(known) == len(present) > 1 and len(set(known)) > 1 else None
                shown = "-" if value is None else f"{100 * value:.1f}"
                cells.append(f"**{shown}**" if value is not None and value == best else shown)
            if counts:
                cells.append(f"{collected[series].ok}/{collected[series].total}")
            lines.append(_row(cells))

    overall = {series: scores.scores() for series, scores in collected.items()}
    tasks = {task: {series: scores.scores(task) for series, scores in collected.items()} for task in SUITE_TASKS}
    table(["Overall", *SUITE_TASKS, *(band.name for band in LENGTH_BANDS)],
          [overall, *tasks.values(), *({series: scores.scores(band=band.name) for series, scores in collected.items()}
                                     for band in LENGTH_BANDS)], counts=True)
    table(["Fidelity", "Conciseness"], [{series: scores.scores(component=component) for series, scores in collected.items()}
                                      for component in ("fidelity", "conciseness")])
    for field_name, labels in (("category", SUITE_CATEGORIES), ("difficulty", SUITE_DIFFICULTIES)):
        lines += ["", f"Overall score by {field_name}:"]
        table(labels, [{series: scores.scores(**{field_name: label}) for series, scores in collected.items()} for label in labels])
    lines += ["", f"Paired difference from {baseline} (series - baseline), in points; 95% percentile bootstrap with "
              f"{BOOTSTRAP_RESAMPLES:,} resamples inside length bands. * = interval excludes 0; fewer than "
              f"{MIN_ITEMS_FOR_INTERVAL} shared items gives no interval.", "",
              _row(["Series", "Overall", *SUITE_TASKS, "long + xlong only"]), _row(["---"] * 5)]
    long_only = {series: {item: score for item, score in values.items()
                          if length_band(word_count(items[item].raw_transcript)).name in ("long", "xlong")}
                 for series, values in overall.items()}
    strata = {item.id: length_band(word_count(item.raw_transcript)).name for item in items.values()}
    weights = {item.id: length_band(word_count(item.raw_transcript)).weight for item in items.values()}
    for series in present:
        if series == baseline:
            continue
        cells = [series]
        for group in (overall, *tasks.values(), long_only):
            stats = paired_weighted_difference(group[series], group.get(baseline, {}), weights, strata)
            if stats is None:
                cells.append("-")
                continue
            interval = " (too few items for an interval)" if stats["low"] is None else f" [{100 * stats['low']:+.1f}, {100 * stats['high']:+.1f}]"
            clear = stats["low"] is not None and (stats["low"] > 0 or stats["high"] < 0)
            cells.append(f"{100 * stats['mean']:+.1f}{interval}{' *' if clear else ''}; better on {stats['wins']}, "
                         f"worse on {stats['losses']} of {stats['n']}")
        lines.append(_row(cells))
    return lines, notes


def write_suite_scores(runs: Sequence[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]], out_dir: Path, *,
                       series_of: Callable[[Mapping[str, Any]], str]) -> None:
    collected, _items = _collect_runs(runs, series_of)
    if not collected:
        return
    path = out_dir / "suite-scores.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for series, scores in collected.items():
            writer.writerows({"series": series, **row} for row in scores.rows)
    path.chmod(0o600)

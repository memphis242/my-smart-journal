"""Per-task aggregates and blind, randomized human-rating packets."""

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
import csv
from dataclasses import dataclass
import json
from pathlib import Path
import random
import re
from statistics import fmean
from typing import Any, Final
import uuid

from .hosted_backends import HOSTED_BACKENDS
from .ask_judge import AskJudge
from .backends import visible_answer
from .datasets import SUITE, load_compile_dataset, load_dataset
from .leak_judge import LEAK_JUDGE_MODES, JudgeRunSummary, LeakJudge, judge_compile_runs, judge_section
from .metrics import METRICS_VERSION, score_output
from .runpod_client import BenchmarkError
from .suite_report import suite_section, write_suite_scores

RATING_COLUMNS: Final = ("item_id", "anonymous_id", "source", "review_candidate", "output",
                         "faithfulness_1_5", "fluency_1_5", "usefulness_1_5")


def write_json(path: Path, value: Any) -> None:
    _written = path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    path.chmod(0o600)


def summarize(records: Sequence[Mapping[str, Any]], metadata: Mapping[str, Any]) -> dict[str, Any]:
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in records:
        groups[record["task"]].append(record)
    tasks: dict[str, Any] = {}
    for task, items in sorted(groups.items()):
        good = [r for r in items if r["status"] == "ok"]
        values: dict[str, list[float]] = defaultdict(list)
        for record in good:
            for key, value in {**record["metrics"], **record["performance"]}.items():
                if isinstance(value, (int, float)):
                    values[key].append(float(value))
        tasks[task] = {"items": len(items), "successes": len(good), "failures": len(items) - len(good),
                       "means": {key: fmean(v) for key, v in sorted(values.items())},
                       "metric_samples": {key: len(v) for key, v in sorted(values.items())},
                       "estimated_cost_usd_total": sum(values["estimated_cost_usd"]) if values["estimated_cost_usd"] else None}
    return {**metadata, "tasks": tasks, "server_models": sorted({r["server_model"] for r in records if r.get("server_model")})}


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def comparison_table(summaries: Sequence[Mapping[str, Any]]) -> str:
    headers = ["Run", "Server model", "Task", "OK/total", "WER", "Flags", "Preservation", "Schema valid",
               "Key fact recall", "Evidence dates", "Not accomplished leaks", "Compression", "Wall s", "Tokens/s", "Est. USD"]
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for summary in summaries:
        for task, stats in sorted(summary["tasks"].items()):
            means = stats["means"]
            row = [summary["label"], ", ".join(summary.get("server_models", [])), task,
                   f"{stats['successes']}/{stats['items']}", means.get("wer", means.get("reference_wer")),
                   means.get("hallucination_flag_count"), means.get("content_preservation_recall"),
                   means.get("schema_valid"), means.get("key_fact_recall"), means.get("evidence_dates_valid"),
                   means.get("not_accomplished_leaks"), means.get("compression_ratio"), means.get("wall_time_s"),
                   means.get("tokens_per_s"), stats["estimated_cost_usd_total"]]
            lines.append("| " + " | ".join(_cell(v) for v in row) + " |")
    return "\n".join(lines) + "\n"


def read_run(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        summary = json.loads((path / "summary.json").read_text(encoding="utf-8"))
        records = [json.loads(line) for line in (path / "results.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError as exc:
        raise BenchmarkError(f"Cannot read summary.json and results.jsonl in run directory {path}: {type(exc).__name__} "
                             f"({exc.strerror}); pass the directory a benchmark run printed as 'Results:'") from None
    except ValueError as exc:
        raise BenchmarkError(f"Run directory {path} holds invalid JSON ({type(exc).__name__}); the run may have been "
                             "interrupted while writing") from None
    if not isinstance(summary, dict) or not isinstance(summary.get("tasks"), dict) or not isinstance(summary.get("label"), str):
        raise BenchmarkError("Invalid run summary structure")
    for record in records:
        if not isinstance(record, dict) or not all(isinstance(record.get(k), str) for k in ("item_id", "task", "source", "status")):
            raise BenchmarkError("Invalid per-item result structure")
        if record["status"] == "ok" and not isinstance(record.get("output"), str):
            raise BenchmarkError("Successful per-item result has no text output")
    return summary, records


def write_rating_sheets(runs: Sequence[tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]],
                        out_dir: Path, *, rng: random.Random | None = None) -> None:
    randomizer = rng if rng is not None else random.SystemRandom()
    grouped: dict[str, dict[str, list[tuple[Mapping[str, Any], Mapping[str, Any]]]]] = {}
    for summary, records in runs:
        for task in summary.get("requested_tasks", []):
            grouped.setdefault(task, {})
        seen: set[tuple[str, str]] = set()
        for record in records:
            key = (record["task"], record["item_id"])
            if key in seen:
                raise BenchmarkError("Run has duplicate task/item results")
            seen.add(key)
            grouped.setdefault(key[0], {})
            if record["status"] != "ok":
                continue
            grouped[key[0]].setdefault(key[1], []).append((summary, record))
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for task, items in sorted(grouped.items()):
        if task not in {"cleanup", "summarize", "extract", "review", "compile", "stt"}:
            raise BenchmarkError("Unsupported task in rating sheet")
        rows: list[dict[str, Any]] = []
        keys: list[dict[str, Any]] = []
        for item_id, candidates in sorted(items.items()):
            if len({r["source"] for _, r in candidates}) != 1:
                raise BenchmarkError(f"Cannot compare different source texts for item {item_id}")
            # Each row gets an independent alias; ordering cannot reveal a model across items.
            shuffled = list(candidates)
            randomizer.shuffle(shuffled)
            for summary, record in shuffled:
                anonymous_id = uuid.uuid4().hex[:12]
                rows.append({"item_id": item_id, "anonymous_id": anonymous_id, "source": record["source"],
                             "review_candidate": record.get("review_candidate", ""), "output": record["output"],
                             "faithfulness_1_5": "", "fluency_1_5": "", "usefulness_1_5": ""})
                keys.append({"anonymous_id": anonymous_id, "item_id": item_id, "task": task,
                             "label": summary["label"], "run_id": summary.get("run_id"),
                             "server_model": record.get("server_model")})
        assert len(rows) == len(keys)
        csv_path = out_dir / f"ratings-{task}.csv"
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=RATING_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        csv_path.chmod(0o600)
        write_json(out_dir / f"ratings-{task}-key.json", keys)


Record = Mapping[str, Any]
RESCORABLE_SETS: Final = frozenset({"synthetic", "synthetic-long", "compile", "review-traps",
                                    "synthetic-hard", "synthetic-long-hard", "compile-hard", "review-traps-hard", SUITE})
SERIES_SUFFIX_RE: Final = re.compile(r"-(?:(?:long|compile|review-traps|traps)(?:-hard)?|hard|suite)$")
BOOTSTRAP_RESAMPLES: Final = 2000
BOOTSTRAP_SEED: Final = 20261218
MIN_ITEMS_FOR_INTERVAL: Final = 6


def series_of(summary: Mapping[str, Any]) -> str:
    """The model configuration a run belongs to: its recorded series, else its label minus a set suffix."""
    series = summary.get("series")
    return series if isinstance(series, str) and series else SERIES_SUFFIX_RE.sub("", summary["label"])


# Extraction fields that stored runs may hold and the current schema does not have.
UNSCORED_EXTRACTION_FIELDS: Final = frozenset({"star_fragments"})


def without_unscored_fields(answer: str) -> str:
    """A stored extraction without the fields the schema lacks, so that its other fields can still be scored."""
    try:
        value = json.loads(answer)
    except (ValueError, RecursionError):
        return answer
    if not isinstance(value, dict) or not UNSCORED_EXTRACTION_FIELDS & value.keys():
        return answer
    return json.dumps({key: field for key, field in value.items() if key not in UNSCORED_EXTRACTION_FIELDS}, ensure_ascii=False)


def rescore_run(summary: Mapping[str, Any], records: Sequence[Record]) -> tuple[list[dict[str, Any]], str | None]:
    """Recompute quality metrics from stored outputs with the current metric code and fixture annotations.

    Returns the records and, when some could not be re-scored, a note saying why they keep stored metrics.
    """
    dataset = summary.get("dataset")
    label = summary["label"]
    if dataset not in RESCORABLE_SETS:
        return [dict(r) for r in records], f"{label}: stored metrics kept (dataset {dataset!r} is not a built-in set)"
    compiling = summary.get("requested_tasks") == ["compile"]
    items: dict[str, Any] = {item.id: item for item in (load_compile_dataset(dataset) if compiling else load_dataset(dataset))}
    kept = 0
    candidates_differ = 0
    result: list[dict[str, Any]] = []
    for record in records:
        updated = dict(record)
        if record["task"] != "stt":
            item = items.get(record["item_id"])
            source = (item.source if compiling else item.raw_transcript) if item is not None else None
            seeded = getattr(item, "seeded_errors", None) is not None
            if source != record["source"]:
                kept += 1
            elif record["status"] != "ok":
                # What an empty answer would have scored, so a failed item can count against the series.
                assert item is not None
                updated["failure_metrics"] = score_output(record["task"], item, "")
            elif record["task"] == "review" and seeded and record.get("review_candidate") != item.reference_cleaned:
                # The planted errors describe the current candidate, not the one this run reviewed.
                candidates_differ += 1
            else:
                assert item is not None
                if record["task"] == "review" and not seeded:
                    # The candidate was that run's cleanup output; there is no ground truth to re-read.
                    item = type(item)(item.id, item.raw_transcript)
                answer = visible_answer(record["output"]) if summary.get("thinking_allowed") else record["output"]
                if record["task"] == "extract":
                    answer = without_unscored_fields(answer)
                updated["output"] = answer
                updated["metrics"] = {**score_output(record["task"], item, answer),
                                      "thinking_detected": record["metrics"].get("thinking_detected")}
        result.append(updated)
    notes = [f"{kept} record(s) keep stored metrics (item missing from, or source differs in, the current {dataset} set)"] if kept else []
    if candidates_differ:
        notes.append(f"{candidates_differ} review record(s) keep stored metrics (the reviewed candidate differs from the "
                     f"current {dataset} candidate, so the current planted errors do not describe it)")
    return result, f"{label}: {'; '.join(notes)}" if notes else None


@dataclass(frozen=True)
class Column:
    header: str
    better: str | None  # "high", "low", or None for context columns that are not ranked
    value: Callable[[Sequence[Record]], tuple[float | None, str]]


def _values(records: Sequence[Record], key: str) -> list[float]:
    found = [{**r["metrics"], **r["performance"]}.get(key) for r in records]
    return [float(v) for v in found if isinstance(v, (int, float))]


def _mean(key: str, *fallback: str) -> Callable[[Sequence[Record]], tuple[float | None, str]]:
    def compute(records: Sequence[Record]) -> tuple[float | None, str]:
        for name in (key, *fallback):
            values = _values(records, name)
            if values:
                return fmean(values), f"{fmean(values):.3f}"
        return None, "-"
    return compute


def _pooled(numerator: str, denominator: str) -> Callable[[Sequence[Record]], tuple[float | None, str]]:
    """Sum over items before dividing, so every fact or trap weighs the same and the counts stay visible."""
    def compute(records: Sequence[Record]) -> tuple[float | None, str]:
        pairs = [(r["metrics"].get(numerator), r["metrics"].get(denominator)) for r in records]
        pairs = [(n, d) for n, d in pairs if isinstance(n, (int, float)) and isinstance(d, (int, float))]
        total = sum(d for _, d in pairs)
        if not total:
            return None, "-"
        hits = sum(n for n, _ in pairs)
        return hits / total, f"{hits / total:.3f} ({hits:g}/{total:g})"
    return compute


def _total(key: str) -> Callable[[Sequence[Record]], tuple[float | None, str]]:
    def compute(records: Sequence[Record]) -> tuple[float | None, str]:
        values = _values(records, key)
        return (sum(values), f"{sum(values):g}") if values else (None, "-")
    return compute


KEY_FACTS: Final = Column("Key facts", "high", _pooled("key_facts_found", "key_facts_total"))
FLAGS: Final = Column("Flags/item", "low", _mean("hallucination_flag_count"))
STALE: Final = Column("Stale values", "low", _total("superseded_value_mention_count"))
SCHEMA: Final = Column("Schema valid", "high", _mean("schema_valid"))
LEAKS: Final = Column("Unfinished work leaked", "low", _pooled("not_accomplished_leaks", "not_accomplished_total"))
ANNOTATION_COLUMNS: Final = (
    Column("Unfinished stated as done", "low", _pooled("unfinished_claimed_count", "unfinished_total")),
    Column("Attributions right", "high", _pooled("attributions_correct", "attributions_total")),
    Column("Misattributed", "low", _total("misattribution_count")),
    Column("Inferred values stated", "low", _total("inferred_value_mention_count")),
)
TASK_COLUMNS: Final[dict[str, tuple[Column, ...]]] = {
    "stt": (Column("WER", "low", _mean("wer")), Column("CER", "low", _mean("cer"))),
    "cleanup": (Column("WER vs reference", "low", _mean("reference_wer")),
                Column("Preservation", "high", _mean("content_preservation_recall")), KEY_FACTS, FLAGS),
    "summarize": (KEY_FACTS, Column("Length ratio", None, _mean("compression_ratio")), FLAGS, STALE),
    "extract": (SCHEMA, KEY_FACTS, Column("Ungrounded fields/item", "low", _mean("ungrounded_field_count")),
                # Context, not ranked: a reworded field may be a faithful paraphrase or an invention around source words.
                Column("Reworded fields/item", None, _mean("reworded_field_count")), FLAGS, STALE),
    "review": (SCHEMA, Column("Seeded errors found", "high", _pooled("seeded_errors_detected", "seeded_errors_total")),
               Column("False alarms/clean item", "low", _mean("clean_false_alarms")),
               Column("Claims/item", None, _mean("unsupported_claim_count"))),
    "compile": (SCHEMA, KEY_FACTS, LEAKS, Column("Evidence dates valid", "high", _mean("evidence_dates_valid")), FLAGS),
}
# The compile leak column by --leak-judge mode. The LLM judge's denominator counts only the outputs it judged.
LEAKS_LLM: Final = Column("Unfinished work leaked, LLM judge", "low", _pooled("llm_not_accomplished_leaks", "llm_judged_traps"))
LEAK_COLUMNS: Final[dict[str, tuple[Column, ...]]] = {
    "procedural": (LEAKS,),
    "llm": (LEAKS_LLM,),
    "both": (Column("Unfinished work leaked, procedural", "low", _pooled("not_accomplished_leaks", "not_accomplished_total")),
             LEAKS_LLM),
}
LEAK_PAIRED: Final[dict[str, tuple[tuple[str, str, str], ...]]] = {
    "procedural": (("not_accomplished_leaks", "Leaks", "low"),),
    "llm": (("llm_not_accomplished_leaks", "Leaks, LLM judge", "low"),),
    "both": (("not_accomplished_leaks", "Leaks, procedural", "low"), ("llm_not_accomplished_leaks", "Leaks, LLM judge", "low")),
}
assert set(LEAK_COLUMNS) == set(LEAK_PAIRED) == set(LEAK_JUDGE_MODES)


def task_columns(task: str, leak_judge: str = "procedural") -> tuple[Column, ...]:
    """A task's quality columns; the compile leak column follows the --leak-judge mode."""
    columns = TASK_COLUMNS.get(task, ())
    if task in ("summarize", "extract"):
        return (*columns, *ANNOTATION_COLUMNS, *((Column("Labeled sections", "high", _mean("sections_labeled")),) if task == "summarize" else ()))
    if task != "compile":
        return columns
    return tuple(replacement for column in columns
                 for replacement in (LEAK_COLUMNS[leak_judge] if column is LEAKS else (column,)))


def paired_metrics(task: str, leak_judge: str = "procedural") -> tuple[tuple[str, str, str], ...]:
    paired = PAIRED_METRICS.get(task, ())
    if task != "compile":
        return paired
    return tuple(replacement for spec in paired
                 for replacement in (LEAK_PAIRED[leak_judge] if spec[0] == "not_accomplished_leaks" else (spec,)))
COMMON_COLUMNS: Final = (
    Column("Truncated", "low", _total("truncated")), Column("Thinking", "low", _total("thinking_detected")),
    Column("Out tokens", None, _mean("completion_tokens")),
    Column("Reasoning tokens", None, _mean("reasoning_tokens")), Column("Reasoning chars", None, _mean("reasoning_chars")), Column("Chars/token", None, _mean("chars_per_completion_token")),
    # Two sources, never mixed: the server's own decode rate, and completion tokens over request time (prefill included).
    Column("Decode tok/s, server timings", "high", _mean("decode_tokens_per_s")),
    Column("Tok/s, tokens over request time", None, _mean("tokens_per_s")), Column("Wall s", None, _mean("wall_time_s")),
)
# Per-item metrics whose paired difference against the baseline is reported, with the better direction.
PAIRED_METRICS: Final[dict[str, tuple[tuple[str, str, str], ...]]] = {
    "stt": (("wer", "WER", "low"),),
    "cleanup": (("reference_wer", "WER vs reference", "low"), ("key_fact_recall", "Key-fact recall", "high")),
    "summarize": (("key_fact_recall", "Key-fact recall", "high"), ("hallucination_flag_count", "Flags", "low")),
    "extract": (("key_fact_recall", "Key-fact recall", "high"), ("ungrounded_field_count", "Ungrounded fields", "low")),
    "review": (("seeded_error_recall", "Seeded-error recall", "high"), ("clean_false_alarms", "False alarms", "low")),
    "compile": (("key_fact_recall", "Key-fact recall", "high"), ("not_accomplished_leaks", "Leaks", "low")),
}


def paired_difference(candidate: Mapping[str, float], baseline: Mapping[str, float]) -> dict[str, Any] | None:
    """Mean per-item difference (candidate - baseline) over shared items, with a percentile bootstrap interval.

    The interval resamples items, so it speaks to "would this hold on other entries like these", which a
    repeat run at temperature 0 cannot. With fewer than MIN_ITEMS_FOR_INTERVAL items no interval is given.
    """
    shared = sorted(set(candidate) & set(baseline))
    if not shared:
        return None
    deltas = [candidate[item] - baseline[item] for item in shared]
    result: dict[str, Any] = {"n": len(deltas), "mean": fmean(deltas), "wins": sum(d > 0 for d in deltas),
                              "losses": sum(d < 0 for d in deltas), "low": None, "high": None}
    if len(deltas) >= MIN_ITEMS_FOR_INTERVAL:
        rng = random.Random(BOOTSTRAP_SEED)
        means = sorted(fmean(rng.choices(deltas, k=len(deltas))) for _ in range(BOOTSTRAP_RESAMPLES))
        result.update(low=means[int(0.025 * BOOTSTRAP_RESAMPLES)], high=means[int(0.975 * BOOTSTRAP_RESAMPLES) - 1])
    return result


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in cells) + " |"


def _per_item(records: Sequence[Record], key: str, better: str = "low") -> dict[str, float]:
    """Per-item values of a metric. For a higher-is-better metric a failed item counts as what an empty
    answer scores (zero recall); a failed item has no value for a lower-is-better metric."""
    values: dict[str, float] = {}
    for record in records:
        metrics = record["metrics"] if record["status"] == "ok" else record.get("failure_metrics", {}) if better == "high" else {}
        if isinstance(metrics.get(key), (int, float)):
            values[record["item_id"]] = float(metrics[key])
    return values


def stored_metric_versions(runs: Sequence[tuple[Mapping[str, Any], Sequence[Record]]]) -> dict[tuple[str, str], dict[str, list[str]]]:
    """For each (dataset, task), the metrics version each run's stored metrics were scored with, naming its runs."""
    found: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for summary, records in runs:
        version = summary.get("metrics_version")
        label = "unrecorded" if version is None else str(version)
        for task in sorted({*summary.get("tasks", {}), *(record["task"] for record in records)}):
            found[(str(summary.get("dataset")), task)][label].append(summary["label"])
    return {key: dict(versions) for key, versions in found.items()}


def mixed_metric_versions(runs: Sequence[tuple[Mapping[str, Any], Sequence[Record]]]) -> list[str]:
    """One line per (dataset, task) whose runs carry stored metrics of different versions, naming each run and version."""
    return [f"{task} on {dataset}: " + "; ".join(f"metrics version {version}: {', '.join(labels)}" for version, labels in sorted(versions.items()))
            for (dataset, task), versions in sorted(stored_metric_versions(runs).items()) if len(versions) > 1]


def validate_series(runs: Sequence[tuple[Mapping[str, Any], Sequence[Record]]], baseline: str | None
                    ) -> tuple[list[str], dict[tuple[str, str], dict[str, tuple[Mapping[str, Any], list[Record]]]], str]:
    """The series in order, the runs of each (dataset, task) by series, and the baseline series.

    Refuses two runs of one series for the same dataset and task, and a baseline that is not compared; the
    report calls this before it spends anything on a judge.
    """
    assert runs, "a comparison needs at least one run"
    order: list[str] = []
    cells: dict[tuple[str, str], dict[str, tuple[Mapping[str, Any], list[Record]]]] = defaultdict(dict)
    for summary, records in runs:
        series = series_of(summary)
        if series not in order:
            order.append(series)
        by_task: dict[str, list[Record]] = defaultdict(list)
        for record in records:
            by_task[record["task"]].append(record)
        for task, rows in by_task.items():
            key = (str(summary.get("dataset")), task)
            if series in cells[key]:
                raise BenchmarkError(f"Series {series!r} has two runs for {task} on {key[0]} ({cells[key][series][0]['label']!r} and "
                                     f"{summary['label']!r}); pass only one of them, or give a repeat run its own --series")
            cells[key][series] = (summary, rows)
    base = baseline or order[0]
    if base not in order:
        raise BenchmarkError(f"--baseline {base!r} is not among the compared series {order}")
    return order, cells, base


def side_by_side(runs: Sequence[tuple[Mapping[str, Any], Sequence[Record]]], *, baseline: str | None = None,
                 notes: Sequence[str] = (), leak_judge: str = "procedural", stored_metrics: bool = False) -> str:
    """One table per dataset and task with a row per series, the best value of each ranked column in bold,
    followed by paired per-item differences against the baseline series."""
    assert leak_judge in LEAK_JUDGE_MODES
    order, cells, base = validate_series(runs, baseline)
    if stored_metrics:
        versions = sorted({version for by_version in stored_metric_versions(runs).values() for version in by_version})
        metrics_label = f"Stored metrics version{'s' if len(versions) > 1 else ''} {', '.join(versions)}"
    else:
        metrics_label = f"Metrics version {METRICS_VERSION}"
    lines = ["# Model comparison", "", f"Baseline: {base}. Bold marks the best value in a ranked column (ties share it). "
             f"{metrics_label}.", "", _row(["Series", "Server model", "Model file", "Size GiB", "Reasoning effort", "Sampling", "Runs"]), _row(["---"] * 7)]
    for series in order:
        own = [summary for summary, _ in runs if series_of(summary) == series]
        models = sorted({m for summary in own for m in summary.get("server_models", [])})
        files = sorted({(summary.get("server_props") or {}).get("model_file") or "" for summary in own} - {""})
        sizes = sorted({f"{row['size'] / 2**30:.1f}" for summary in own for row in summary.get("served_models") or []
                        if isinstance(row.get("size"), (int, float))})
        lines.append(_row([series, ", ".join(models) or "-", ", ".join(files) or "-", ", ".join(sizes) or "-",
                           ", ".join(sorted({str(summary["reasoning_effort"]) for summary in own if summary.get("reasoning_effort")})) or "-",
                           ", ".join(sorted({sampling_label(summary) for summary in own})),
                           ", ".join(summary.get("run_id") or summary["label"] for summary in own)]))
    warnings = list(notes)
    suite_lines, suite_notes = suite_section(runs, order, base, series_of=series_of)
    lines += suite_lines
    warnings += suite_notes
    for (dataset, task), by_series in sorted(cells.items()):
        present = [series for series in order if series in by_series]
        ok = {series: [r for r in by_series[series][1] if r["status"] == "ok"] for series in present}
        item_count = max(len(by_series[series][1]) for series in present)
        every = {series: by_series[series][1] for series in present}
        failures = {series: len(every[series]) - len(ok[series]) for series in present if len(every[series]) != len(ok[series])}
        if failures:
            warnings.append(f"{task} on {dataset}: failed items ({', '.join(f'{series} {count}' for series, count in failures.items())}); "
                            "means and pooled columns cover each series' successful items only, so no best is marked, and "
                            "paired recall differences count a failed item as zero")
        columns = [c for c in (*task_columns(task, leak_judge), *COMMON_COLUMNS) if any(c.value(ok[series])[0] is not None for series in present)]
        base_outputs = {r["item_id"]: r["output"] for r in ok.get(base, [])}
        lines += ["", f"## {task} - {dataset} ({item_count} items)", "",
                  _row(["Series", "OK/total", *(c.header + {"high": " (higher)", "low": " (lower)", None: ""}[c.better] for c in columns),
                        "Same output as baseline"]), _row(["---"] * (len(columns) + 3))]
        computed = {series: [c.value(ok[series]) for c in columns] for series in present}
        # The LLM judge column covers only the outputs it judged; unequal coverage makes the rates incomparable.
        judged_traps = {series: sum(r["metrics"].get("llm_judged_traps") or 0 for r in ok[series]) for series in present}
        same_judged_traps = len(set(judged_traps.values())) == 1
        for series in present:
            row = [series, f"{len(ok[series])}/{len(by_series[series][1])}"]
            for index, column in enumerate(columns):
                value, shown = computed[series][index]
                ranked = [computed[other][index][0] for other in present if computed[other][index][0] is not None]
                # No best when a series lacks the value or lost items: the rows do not cover the same thing.
                comparable = not failures and len(ranked) == len(present) > 1 and len(set(ranked)) > 1
                comparable = comparable and (same_judged_traps or column is not LEAKS_LLM)
                best = (max(ranked) if column.better == "high" else min(ranked)) if column.better and comparable else None
                row.append(f"**{shown}**" if best is not None and value == best else shown)
            shared = [r for r in ok[series] if r["item_id"] in base_outputs]
            row.append("-" if series == base or not shared else
                       f"{sum(r['output'] == base_outputs[r['item_id']] for r in shared)}/{len(shared)}")
            lines.append(_row(row))
        others = [series for series in present if series != base]
        paired = paired_metrics(task, leak_judge)
        paired = tuple(spec for spec in paired if base in ok and _per_item(every[base], spec[0], spec[2])
                       and any(_per_item(every[series], spec[0], spec[2]) for series in others))
        if others and paired:
            table: list[str] = []
            for series in others:
                row = [series]
                for key, _header, better in paired:
                    stats = paired_difference(_per_item(every[series], key, better), _per_item(every[base], key, better))
                    if stats is None:
                        row.append("-")
                        continue
                    good, bad = (stats["wins"], stats["losses"]) if better == "high" else (stats["losses"], stats["wins"])
                    interval = (f" [{stats['low']:+.3f}, {stats['high']:+.3f}]" if stats["low"] is not None else " (too few items for an interval)")
                    clear = stats["low"] is not None and (stats["low"] > 0 or stats["high"] < 0)
                    row.append(f"{stats['mean']:+.3f}{interval}{' *' if clear else ''}; better on {good}, worse on {bad} of {stats['n']}")
                table.append(_row(row))
            lines += ["", f"Per-item difference from {base} (series - baseline; 95% bootstrap interval over items; "
                      "* = interval excludes 0):", "",
                      _row(["Series", *(f"{header} ({better}er is better)" for _key, header, better in paired)]),
                      _row(["---"] * (len(paired) + 1)), *table]
        for field, what in (("prompt_sha256", "prompt"), ("schema_sha256", "schema")):
            hashes = {(by_series[series][0].get(field) or {}).get(task) for series in present}
            if len(hashes) > 1:
                warnings.append(f"{task} on {dataset}: runs used different {what} versions; their rows are not directly comparable")
        if len({sampling_label(by_series[series][0]) for series in present}) > 1:
            warnings.append(f"{task} on {dataset}: runs used different sampling settings "
                            f"({', '.join(f'{series}: {sampling_label(by_series[series][0])}' for series in present)})")
        if len({by_series[series][0].get("json_mode") or "enforced" for series in present}) > 1 and task in ("extract", "review", "compile"):
            warnings.append(f"{task} on {dataset}: some runs had their JSON format enforced by the server, others only validated it and retried")
        if len({by_series[series][0].get("max_tokens") for series in present}) > 1:
            warnings.append(f"{task} on {dataset}: runs used different max_tokens")
        if len({tuple(sorted(r["item_id"] for r in by_series[series][1])) for series in present}) > 1:
            warnings.append(f"{task} on {dataset}: runs cover different items; pooled columns use each run's own items, "
                            "paired differences only the shared ones")
    if warnings:
        lines += ["", "## Comparability notes", "", *(f"- {warning}" for warning in warnings)]
    return "\n".join(lines) + "\n"


def sampling_label(summary: Mapping[str, Any]) -> str:
    """"greedy" for temperature 0 with nothing else set, else the set parameters. Runs without a record were greedy."""
    if summary.get("backend") in ("anthropic", *HOSTED_BACKENDS):
        return "the API's own"
    sampling = summary.get("sampling") or {}
    settings = {"temperature": 0, **sampling}
    if settings == {"temperature": 0}:
        return "greedy"
    return ", ".join(f"{key}={value:g}" for key, value in sorted(settings.items()))


def compare_runs(paths: Sequence[Path], out_dir: Path, *, baseline: str | None = None, rescore: bool = True,
                 leak_judge: str = "procedural", judge: LeakJudge | AskJudge | None = None, allow_mixed_metrics: bool = False,
                 ask_judge: str = "llm") -> str:
    """Compare runs and write comparison.md plus rating sheets to out_dir.

    With rescore=False the stored metrics are compared as they are; runs scored by different metrics versions
    for the same dataset and task are refused unless allow_mixed_metrics is set, which adds a warning instead.

    With leak_judge "llm" or "both", `judge` scores the compile outputs as well; its verdicts go to out_dir.
    """
    from .ask_report import compare_runs as compare_ask_runs, run_kind

    if run_kind(paths) == "ask":
        return compare_ask_runs(paths, out_dir, baseline=baseline, rescore=rescore, ask_judge=ask_judge,
                                judge=judge, allow_mixed_metrics=allow_mixed_metrics)
    if leak_judge not in LEAK_JUDGE_MODES:
        raise BenchmarkError(f"--leak-judge must be one of {', '.join(LEAK_JUDGE_MODES)}, got {leak_judge!r}")
    assert (judge is not None) == (leak_judge != "procedural"), "a judge is supplied exactly when the mode uses one"
    resolved = [path.resolve() for path in paths]
    if len(resolved) != len(set(resolved)):
        raise BenchmarkError("Supply each results directory only once")
    runs = [read_run(path) for path in resolved]
    notes: list[str] = []
    if rescore:
        rescored = [(summary, *rescore_run(summary, records)) for summary, records in runs]
        notes = [note for _, _, note in rescored if note]
        runs = [(summary, records) for summary, records, _ in rescored]
    else:
        notes.append("Stored metrics were used instead of re-scoring the outputs")
        mixed = mixed_metric_versions(runs)
        if mixed and not allow_mixed_metrics:
            raise BenchmarkError("--stored-metrics would compare runs scored by different metrics versions (" + " | ".join(mixed)
                                 + "). Drop --stored-metrics to re-score every output with the current metrics, or pass "
                                 "--allow-mixed-metrics to compare them anyway")
        notes += [f"WARNING mixed metrics versions ({line}); the scores are not strictly comparable" for line in mixed]
    _checked = validate_series(runs, baseline)  # fails before any judge request is paid for
    if not any(record["task"] == "compile" for _, records in runs for record in records):
        leak_judge, judge = "procedural", None  # nothing to judge, so no judge section or key is needed
    judged: JudgeRunSummary | None = None
    if judge is not None:
        runs, judged = judge_compile_runs(runs, judge, out_dir, series_of=series_of)
        notes += judged.notes
        if judged.errors:
            notes.append(f"LLM leak judge: no valid verdicts for {len(judged.errors)} output(s), listed under \"LLM leak "
                         "judge\"; the LLM judge column and its paired differences leave those outputs out")
        if not judged.outputs:
            notes.append("LLM leak judge: none of the compared runs has a compile output it could judge")
    table = side_by_side(runs, baseline=baseline, notes=notes, leak_judge=leak_judge, stored_metrics=not rescore)
    if judged is not None:
        table += judge_section(judged, leak_judge)
    # Stale suite sources cannot share a blind rating row with their current fixture's outputs.
    suite_items = {item.id: item for item in load_dataset(SUITE)} if any(s.get("dataset") == SUITE for s, _ in runs) else {}
    rating_runs = [(summary, [record for record in records
                             if (item := suite_items.get(record["item_id"])) is not None and item.raw_transcript == record["source"]])
                   if summary.get("dataset") == SUITE else (summary, records) for summary, records in runs]
    write_rating_sheets(rating_runs, out_dir)
    write_suite_scores(runs, out_dir, series_of=series_of)
    _written = (out_dir / "comparison.md").write_text(table, encoding="utf-8")
    return table

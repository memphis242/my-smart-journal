"""Compare five complete paired rounds. Only --judge can make paid requests."""

import argparse
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
from statistics import fmean, stdev
from typing import TYPE_CHECKING, Any, Final

from . import ask_report, report
from .ask_data import load_set
from .ask_judge import AskJudge, write_private
from .ask_metrics import ASK_METRICS_VERSION, aggregate, composite_score
from .config import output_root
from .datasets import SUITE, SUITE_TASKS, load_dataset
from .leak_judge import DEFAULT_CACHE_DIR, JUDGE_EFFORTS, JUDGE_MODELS, JudgeCache
from .metrics import METRICS_VERSION
from .runpod_client import BenchmarkError
from .suite import item_components, length_band, length_multiplier, word_count
from .weights import WEIGHTS

if TYPE_CHECKING:
    from .suite_judge import SuiteJudge

REPEATS: Final = 5
MIN_FIDELITY: Final = 0.60
DEFAULT_JUDGE: Final = "claude-opus-5-5"
DEFAULT_EFFORT: Final = "low"
HALF_CREDIT_TOKENS: Final = 2048
TASKS: Final = (*SUITE_TASKS, "ask")
type Row = Mapping[str, Any]
type Key = tuple[str, int]


@dataclass(frozen=True)
class Components:
    fidelity: float
    conciseness: float
    efficiency: float | None
    agentic: float = 0.0

    def __post_init__(self) -> None:
        assert all(0 <= x <= 1 for x in (self.fidelity, self.conciseness, self.agentic))
        assert self.efficiency is None or 0 <= self.efficiency <= 1


def efficiency(calls: Sequence[Row]) -> float | None:
    """Completion usage includes reasoning. Require measurements on every call, including retries."""
    counts = [call.get("performance", {}).get("completion_tokens") for call in calls]
    if not counts or any(type(n) is not int or n <= 0 for n in counts):
        return None
    return HALF_CREDIT_TOKENS / (HALF_CREDIT_TOKENS + sum(counts))


def average(rows: Sequence[Components], weights: Sequence[float] | None = None) -> Components:
    assert rows and (weights is None or len(weights) == len(rows))
    def mean(key: str) -> float:
        return fmean((getattr(r, key) for r in rows), weights=weights)
    return Components(mean("fidelity"), mean("conciseness"),
                      None if any(r.efficiency is None for r in rows) else mean("efficiency"), mean("agentic"))


def suite_scores(records: Sequence[Row], items: Mapping[str, Any],
                 semantic: Mapping[tuple[str, str], float] | None = None) -> dict[str, Components]:
    expected = {(item, task) for item in items for task in SUITE_TASKS}
    values: dict[str, list[Components]] = defaultdict(list)
    weights: dict[str, list[float]] = defaultdict(list)
    for row in records:
        item, task = row["item_id"], row["task"]
        if (item, task) not in expected or items[item].raw_transcript != row["source"]:
            raise BenchmarkError(f"Duplicate, unexpected or changed suite item {item}/{task}. Check run fixtures.")
        expected.remove((item, task))
        words = word_count(row["source"])
        weights[task].append(length_band(words).weight)
        pair = item_components(task, row["metrics"], words) if row["status"] == "ok" else None
        usable = bool(pair and row["output"].strip() and (task != "extract" or row["metrics"].get("schema_valid")))
        if not usable:
            values[task].append(Components(0, 0, 0))
            continue
        assert pair is not None
        if semantic is not None:
            if (item, task) not in semantic:
                raise BenchmarkError(f"{item}/{task} lacks a semantic verdict. Check suite judge diagnostics.")
            fidelity = semantic[item, task]
            ratio = row["metrics"].get("compression_ratio")
            concise = length_multiplier(task, ratio, words) if fidelity and ratio is not None else 0.0
            pair = fidelity, concise
        values[task].append(Components(*pair, efficiency([row])))
    if expected:
        raise BenchmarkError(f"Missing {len(expected)} suite answers including {min(expected)}. Resume the run.")
    return {task: average(values[task], weights[task]) for task in SUITE_TASKS}


def ask_scores(records: Sequence[Row], judged: bool) -> Components:
    groups: dict[str, list[Components]] = defaultdict(list)
    for case in records:
        turns = []
        for index, turn in enumerate(case["turns"], 1):
            parts = turn.get("judged_components" if judged else "metrics")
            if not parts:
                raise BenchmarkError(f"{case['case_id']} turn {index} lacks a verdict. Check judge diagnostics and retry.")
            usable = turn["status"] == "ok" and turn["answer"].strip()
            turns.append(Components(parts["fidelity"], parts["conciseness"],
                                    efficiency(turn["model_calls"]) if usable else 0, parts["agentic"]))
        groups[case["category"]].append(average(turns))
    return average([average(cases) for cases in groups.values()])


def model_result(rounds: Sequence[Mapping[str, Components]], floor: float, judged: bool) -> dict[str, Any]:
    assert len(rounds) == REPEATS
    reasons = [] if judged else ["Offline Ask only. Run with --judge for a final score."]
    tasks = {task: average([r[task] for r in rounds]) for task in TASKS}
    for task, parts in tasks.items():
        if parts.fidelity < floor:
            reasons.append(f"{task} fidelity {parts.fidelity:.2%} below {floor:.2%}")
        if parts.efficiency is None:
            reasons.append(f"{task} lacks complete completion_tokens. Enable usage reporting and rerun.")
    def dimensions(r: Mapping[str, Components]) -> dict[str, float | None]:
        combined = average([r[t] for t in TASKS])
        return {"fidelity": combined.fidelity, "conciseness": combined.conciseness,
                "agentic": r["ask"].agentic, "efficiency": combined.efficiency}
    def points(r: Mapping[str, Components]) -> float:
        return sum(WEIGHTS[k] * v for k, v in dimensions(r).items() if v is not None)
    scores = [] if reasons else [points(r) for r in rounds]
    ask = tasks["ask"]
    return {"score": fmean(scores) if scores else None, "withheld": reasons,
            "ask_score": None if reasons else 100 * composite_score(
                {"fidelity": ask.fidelity, "conciseness": ask.conciseness, "agentic": ask.agentic}),
            "components": {k: 100 * v if v is not None else None for k, v in dimensions(tasks).items()},
            "task_fidelity": {t: 100 * parts.fidelity for t, parts in tasks.items()},
            "round_scores": scores, "round_sd": stdev(scores) if scores else None}


def inventory(paths: Sequence[Path]) -> dict[str, dict[Key, Path]]:
    """Check the entire design before any paid grading."""
    groups: dict[str, dict[Key, Path]] = {SUITE: {}, "ask-suite": {}}
    configs = {}
    seen = set()
    common = ("backend", "requested_model", "sampling", "thinking_allowed", "reasoning_effort")
    controls = ("dataset_sha256", "prompt_sha256", "schema_sha256", "index_sha256", "ask_index_version")
    for path in paths:
        meta = json.loads((path / "run.json").read_text())
        dataset = meta["dataset"]
        rep = meta.get("repetition")
        series = meta["series"]
        if dataset not in groups or type(rep) is not int or not 1 <= rep <= REPEATS or not series:
            raise BenchmarkError(f"{path}: expected a named {SUITE} or ask-suite run with repetition 1..{REPEATS}, "
                                 f"got {series!r}, {dataset!r}, {rep!r}")
        if meta["metrics_version"] != METRICS_VERSION or (
                dataset == "ask-suite" and meta["ask_metrics_version"] != ASK_METRICS_VERSION):
            raise BenchmarkError(f"{path}: incompatible metrics. Collect new runs with version {METRICS_VERSION}, "
                                 f"Ask {ASK_METRICS_VERSION}.")
        key = series, rep
        if key in groups[dataset] or meta["run_id"] in seen:
            raise BenchmarkError(f"{path}: duplicate run or {dataset} repetition {key}. Supply each round once.")
        seen.add(meta["run_id"])
        for scope, fields in ((("series", series), common), (("set", dataset), controls),
                              ((series, dataset), ("max_tokens", "step_max_tokens", "max_steps", "json_mode",
                                                   "json_retries", "stream", "config_sha256"))):
            for field in fields:
                value = meta.get(field)
                if configs.setdefault((scope, field), value) != value:
                    raise BenchmarkError(f"{path}: inconsistent {field} for {scope}. Compare matching configurations.")
        groups[dataset][key] = path
    expected = {(s, n) for runs in groups.values() for s, _ in runs for n in range(1, REPEATS + 1)}
    for dataset, runs in groups.items():
        if missing := expected - runs.keys():
            raise BenchmarkError(f"{dataset}: missing repetitions {sorted(missing)}. Finish all five paired rounds.")
    return groups


def evaluate(paths: Sequence[Path], out: Path, floor: float, judge: AskJudge | None,
             suite_judge: SuiteJudge | None = None) -> dict[str, Any]:
    groups = inventory(paths)
    items = {item.id: item for item in load_dataset(SUITE)}
    rounds = {}
    usage = defaultdict(lambda: defaultdict(list))
    for key, path in groups[SUITE].items():
        _, records = report.read_run(path)
        rounds[key] = suite_scores(records, items)
        for row in records:
            if row["status"] == "ok":
                usage[key[0]][row["task"]].append(row["performance"].get("completion_tokens"))
    keys = list(groups["ask-suite"])
    runs, fixtures, notes = ask_report._prepare(list(groups["ask-suite"].values()), rescore=True)
    required = {case.id for world in load_set().worlds for case in world.cases}
    for key, (_, cases) in zip(keys, runs, strict=True):
        if len(cases) != len(required) or {c["case_id"] for c in cases} != required:
            raise BenchmarkError(f"{key}: incomplete, duplicate or changed Ask fixtures. Resume or rerun. {notes}")
    if judge:
        for key, (_, cases) in zip(keys, runs, strict=True):
            preview = {**rounds[key], "ask": ask_scores(cases, False)}
            for task, parts in preview.items():
                if parts.efficiency is None:
                    raise BenchmarkError(f"{key} {task}: missing completion_tokens. Enable usage reporting and "
                                         "rerun before spending money on grading.")
        notes.extend(ask_report.judge_runs(runs, fixtures, judge, out))
        for note in notes:
            print(note)
    for key, (_, cases) in zip(keys, runs, strict=True):
        rounds[key]["ask"] = ask_scores(cases, judge is not None)
        for case in cases:
            for turn in case["turns"]:
                if turn["status"] == "ok":
                    calls = turn["model_calls"]
                    tokens = sum(c["performance"]["completion_tokens"] for c in calls) if efficiency(calls) else None
                    usage[key[0]]["ask"].append(tokens)
    if suite_judge:
        from .suite_judge import judge_suite
        for i, (key, path) in enumerate(sorted(groups[SUITE].items()), 1):
            _, records = report.read_run(path)
            target = out / "suite-verdicts" / f"run-{i}"
            verdicts = judge_suite(records, items, suite_judge, target)
            rounds[key].update(suite_scores(records, items, verdicts))
            write_private(target / "source.json", json.dumps({"series": key[0], "repetition": key[1], "run": str(path)}))
    models = {series: model_result([rounds[series, n] for n in range(1, REPEATS + 1)], floor, judge is not None)
              for series in sorted({s for s, _ in keys})}
    for series, model in models.items():
        cases = [case for (name, _), (_, records) in zip(keys, runs, strict=True) if name == series for case in records]
        model["ask_behavior"] = aggregate(cases)["pooled"]
        model["mean_completion_tokens"] = {
            t: fmean(counts) if (counts := usage[series][t]) and all(counts) else None for t in TASKS
        }
        model["runs"] = {dataset: [str(paths[series, n]) for n in range(1, REPEATS + 1)]
                         for dataset, paths in groups.items()}
    return {"metrics_version": METRICS_VERSION, "ask_metrics_version": ASK_METRICS_VERSION,
            "judge_effort": judge.effort if judge else None,
            "suite_judge": suite_judge.model if suite_judge else None,
            "judge": judge.model if judge else None, "weights": dict(WEIGHTS), "minimum_fidelity": floor,
            "half_credit_tokens": HALF_CREDIT_TOKENS, "repetitions": REPEATS, "models": models}


def table(result: Row) -> str:
    def number(x: float | None) -> str:
        return f"{x:.2f}" if x is not None else "withheld"
    label = result["judge"] or "offline diagnostics only"
    if result.get("judge_effort"):
        label += f" ({result['judge_effort']} effort)"
    lines = ["# Five-round benchmark", "", f"Ask judge: {label}. "
             f"Suite fidelity: {result['suite_judge'] or 'lexical'}. "
             f"Minimum fidelity per task: {result['minimum_fidelity']:.1%}.", "",
             "| Model | Composite | Round SD | Ask | Fidelity | Conciseness | Agentic | Efficiency |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    warnings = []
    for series, model in sorted(result["models"].items(), key=lambda pair: -(pair[1]["score"] or 0)):
        values = [model["score"], model["round_sd"], model["ask_score"], *model["components"].values()]
        lines.append(report._row([series, *map(number, values)]))
        warnings.extend(f"- {series}: {reason}" for reason in model["withheld"])
    lines += ["", *warnings, "", "## Fidelity by task", "",
              "| Model | Summarize | Extract | Ask |", "|---|---:|---:|---:|"]
    for series, model in result["models"].items():
        lines.append(report._row([series, *map(number, model["task_fidelity"].values())]))
    lines += ["", "## Ask behavior across five rounds", "",
              "| Model | Required calls met | Unnecessary calls avoided | Evidence | Citations | Invalid calls | Duplicates | Over budget (turns) | Faults recovered | Turns with invalid call recovery |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for series, model in result["models"].items():
        b = model["ask_behavior"]
        lines.append(report._row([series, *(f"{b[k]['met']}/{b[k]['total']}" for k in ("search_required", "search_unneeded")),
                                  f"{b['evidence_satisfied']}/{b['evidence_total']}", f"{b['cite_found']}/{b['cite_total']}",
                                  *(str(b[k]) for k in ("invalid_calls", "duplicate_calls", "turns_over_call_budget")),
                                  f"{b['recovered_faults']}/{b['faulted_calls']}", str(b["turns_recovered_invalid"])]))
    lines += ["", "## Mean completion tokens per successful answer or turn", "",
              "| Model | Summarize | Extract | Ask |", "|---|---:|---:|---:|"]
    for series, model in result["models"].items():
        lines.append(report._row([series, *map(number, model["mean_completion_tokens"].values())]))
    return "\n".join([*lines, ""])


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--minimum-fidelity", type=float, default=MIN_FIDELITY)
    parser.add_argument("--judge", action="store_true", help="Submit fictional Ask transcripts for paid Anthropic grading")
    parser.add_argument("--judge-model", choices=JUDGE_MODELS, default=DEFAULT_JUDGE,
                        help="Anthropic model for paid grading (default: %(default)s)")
    parser.add_argument("--judge-effort", choices=JUDGE_EFFORTS, default=DEFAULT_EFFORT,
                        help="Effort for paid grading (default: %(default)s)")
    parser.add_argument("--judge-suite", action="store_true", help="Also pay for semantic summary and extraction grading")
    parser.add_argument("--judge-cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--fresh-judge", action="store_true")
    args = parser.parse_args(argv)
    if not 0 < args.minimum_fidelity <= 1:
        parser.error("--minimum-fidelity must be in (0, 1]")
    if (args.fresh_judge or args.judge_suite) and not args.judge:
        parser.error("--fresh-judge and --judge-suite require --judge")
    try:
        args.out_dir = output_root(args.out_dir)
        judge = AskJudge(JudgeCache(args.judge_cache_dir), fresh=args.fresh_judge,
                         model=args.judge_model, effort=args.judge_effort) if args.judge else None
        suite_judge = None
        if args.judge_suite:
            from .suite_judge import SuiteJudge
            suite_judge = SuiteJudge(JudgeCache(args.judge_cache_dir), fresh=args.fresh_judge,
                                     model=args.judge_model, effort=args.judge_effort)
        result = evaluate(args.runs, args.out_dir, args.minimum_fidelity, judge, suite_judge)
        text = table(result)
        write_private(args.out_dir / "composite.json", json.dumps(result, indent=2, allow_nan=False) + "\n")
        write_private(args.out_dir / "composite.md", text)
        print(text)
    except (BenchmarkError, OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(f"Cannot score benchmark runs ({type(exc).__name__}): {exc}. Check run.json and results.jsonl.")


if __name__ == "__main__":
    main()

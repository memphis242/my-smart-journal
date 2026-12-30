"""Ask comparisons with replayed procedural metrics, rubric scores and paired case differences."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
import csv
from dataclasses import asdict
import hashlib
import io
import json
from pathlib import Path
import random
from statistics import fmean
from typing import Any, Final

from .ask_data import Case, World, canonical_json, load_set
from .ask_judge import (
    JUDGE_MAX_TOKENS, JUDGEABLE_DATASETS, SUMMARY_FILE, VERDICTS_FILE, AskJudge, ItemVerdict, JudgeTurn, Verdicts,
    judged_components, rubric_items, write_private,
)
from .ask_metrics import ASK_METRICS_VERSION, aggregate, composite_score, score_case
from .ask_run import read_run
from .leak_judge import PRICING_USD_PER_MTOK, TokenUsage
from .report import (
    BOOTSTRAP_SEED, MIN_ITEMS_FOR_INTERVAL, _row, sampling_label, series_of,
)
from .runpod_client import BenchmarkError
from .tasks import resource_path

BOOTSTRAP_RESAMPLES: Final = 10_000
ASK_JUDGE_MODES: Final = ("procedural", "llm")
CSV_FILE: Final = "ask-scores.csv"
type Run = tuple[dict[str, Any], list[dict[str, Any]]]
type Fixtures = dict[tuple[int, str], tuple[World, Case]]
COUNT_COLUMNS: Final = (
    "evidence_satisfied", "evidence_total", "min_searches", "min_searches_met", "key_facts_found",
    "key_facts_total", "cite_found", "cite_total", "tool_calls", "duplicate_calls", "invalid_calls",
    "step_limit_hit", "words", "max_words", "calls_over_budget", "length_factor", "budget_factor",
)


def run_kind(paths: Sequence[Path]) -> str:
    """Detect Ask from run.json without changing how older non-Ask runs are loaded."""
    kinds = []
    for path in paths:
        try:
            metadata = json.loads((path / "run.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            metadata = {}
        except (OSError, ValueError, UnicodeError):
            raise BenchmarkError("Cannot read run.json; check run directories and JSON encoding") from None
        if not isinstance(metadata, dict):
            raise BenchmarkError("run.json must contain a metadata object")
        kinds.append(metadata.get("kind") == "ask")
    if any(kinds) and not all(kinds):
        raise BenchmarkError("Ask runs and other runs must be reported separately")
    return "ask" if kinds and all(kinds) else "other"


def _prepare(paths: Sequence[Path], rescore: bool) -> tuple[list[Run], Fixtures, list[str]]:
    resolved = [path.resolve() for path in paths]
    if not resolved:
        raise BenchmarkError("Supply at least one Ask run directory")
    if len(set(resolved)) != len(resolved):
        raise BenchmarkError("Supply each results directory only once")
    runs = [read_run(path) for path in resolved]
    loaded: dict[str, dict[str, tuple[World, Case]]] = {}
    fixtures: Fixtures = {}
    notes = []
    for index, (meta, records) in enumerate(runs):
        dataset = str(meta.get("dataset", ""))
        if dataset not in loaded:
            try:
                data = load_set(dataset)
            except BenchmarkError:
                raise BenchmarkError("Cannot load the current Ask fixtures. Restore the set at the run's dataset "
                                     "location before reporting; fingerprints must be checked even with --stored-metrics") from None
            loaded[dataset] = {c.id: (w, c) for w in data.worlds for c in w.cases}
        kept = []
        for record in records:
            pair = loaded[dataset].get(record["case_id"])
            if pair is None or record.get("case_fingerprint") != pair[1].fingerprint:
                continue
            world, case = pair
            if len(record["turns"]) != len(case.turns):
                raise BenchmarkError(f"Case {case.id}: stored turn count differs from its fixture; check results.jsonl")
            # Fixture dimensions are authoritative for both stored and recomputed scores.
            record.update(world=world.id, category=case.category, difficulty=case.difficulty, archetype=case.archetype)
            for turn in record["turns"]:
                turn.pop("judged_score", None)
                turn.pop("judged_components", None)
                turn.pop("judge_counts", None)
            if rescore:
                try:
                    score_case(world, case, record)
                except (KeyError, IndexError, TypeError, ValueError):
                    raise BenchmarkError(f"Case {case.id}: cannot replay the stored transcript; check its messages "
                                         "and tool results in results.jsonl") from None
            if not rescore and any(not all(key in turn.get("metrics", {})
                                           for key in ("fidelity", "conciseness", "agentic"))
                                   for turn in record["turns"]):
                raise BenchmarkError(f"Case {case.id}: stored Ask metrics lack the current component scores; "
                                     "omit --stored-metrics to replay the transcript with current scoring")
            kept.append(record)
            fixtures[index, case.id] = pair
        if len(kept) != len(records):
            notes.append(f"{len(records) - len(kept)} case(s) of {series_of(meta)} left out: "
                         "the case or its world's notes changed since the run")
        runs[index] = meta, kept
    return runs, fixtures, notes


def _series(runs: Sequence[Run], baseline: str | None) -> tuple[dict[str, list[dict[str, Any]]], str]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for meta, records in runs:
        name = series_of(meta)
        own = groups.setdefault(name, [])
        ids = {r["case_id"] for r in own}
        for record in records:
            if record["case_id"] in ids:
                raise BenchmarkError(f"Series {name!r} contains case {record['case_id']} more than once; "
                                     "pass disjoint runs or give repeats their own --series")
            ids.add(record["case_id"])
            own.append(record)
    base = baseline or next(iter(groups))
    if base not in groups:
        raise BenchmarkError(f"--baseline {base!r} is not among the compared series")
    return groups, base


def _attach(result: dict[str, Any], verdicts: Verdicts) -> None:
    status = result.get("status", "ok") if result.get("answer", "").strip() else "empty"
    result["judged_components"] = judged_components(result["metrics"], verdicts, status=status)
    result["judged_score"] = composite_score(result["judged_components"])
    result["judge_counts"] = {
        **{kind + suffix: sum(v.kind == kind and (v.holds if suffix == "_held" else True) for v in verdicts.items)
           for kind in ("must", "must_not", "nice") for suffix in ("_total", "_held")},
        "unsupported": len(verdicts.unsupported), "unlocated": verdicts.unlocated,
    }


def judge_runs(runs: Sequence[Run], fixtures: Fixtures, judge: AskJudge, out_dir: Path) -> list[str]:
    """Apply the hosted-judge privacy gate before request construction, then persist auditable verdicts."""
    targets: list[JudgeTurn] = []
    positions: list[tuple[dict[str, Any], dict[str, Any], int, dict[str, Any]]] = []
    notes = ["Judge input follows the prescribed block order. Prompt caching marks the system prompt and the "
             "invariant date/preferences prefix; question, evidence and rubric occur after run-specific blocks "
             "and cannot all be part of a shared linear prefix."]
    deterministic = 0
    for index, (meta, records) in enumerate(runs):
        allowed = meta.get("dataset") in JUDGEABLE_DATASETS
        if not allowed:
            notes.append(f"{series_of(meta)}: LLM Ask judge skipped this run because its dataset is not the built-in "
                         "fictional ask-suite; journal text from other datasets is never sent to the hosted judge")
        for record in records:
            world, case = fixtures[index, record["case_id"]]
            fictional = world.fictional and case.fictional and all(n.fictional for n in world.notes)
            for ti, (turn, result) in enumerate(zip(case.turns, record["turns"], strict=True)):
                if result.get("status", "ok") != "ok" or not result.get("answer", "").strip():
                    verdicts = Verdicts(tuple(ItemVerdict(i, kind, text, False, "", "No answer")
                                             for i, (kind, text) in enumerate(rubric_items(turn), 1)), ())
                    _attach(result, verdicts)
                    deterministic += 1
                elif allowed and fictional and record.get("case_fingerprint") == case.fingerprint:
                    targets.append(JudgeTurn(world, case, ti, record["turns"]))
                    positions.append((meta, record, ti, result))
                elif allowed:
                    notes.append(f"{series_of(meta)} / {case.id}: LLM Ask judge skipped a case without fictional fixtures")
    judgements = judge.judge(targets)
    lines = []
    errors = []
    live_usage = cached_usage = TokenUsage()
    counted: set[str] = set()
    for (meta, record, ti, result), judgement in zip(positions, judgements, strict=True):
        if judgement.key not in counted:
            counted.add(judgement.key)
            if judgement.origin == "live":
                live_usage += judgement.usage
            else:
                cached_usage += judgement.usage
        if judgement.verdicts is None:
            errors.append(f"{series_of(meta)} / {record['case_id']} / turn {ti + 1}: judge returned no valid verdicts")
            continue
        _attach(result, judgement.verdicts)
        lines.append(json.dumps({
            "series": series_of(meta), "run": meta.get("run_id", meta["label"]), "case": record["case_id"],
            "turn": ti + 1, "origin": judgement.origin, "cache_key": judgement.key,
            "judge_model": judge.model, "judge_effort": judge.effort, "response_id": judgement.response_id,
            "served_model": judgement.served_model, "judged_at": judgement.judged_at,
            **asdict(judgement.verdicts), "usage": asdict(judgement.usage),
        }, ensure_ascii=False, allow_nan=False))
    unjudged = sum(t.get("judged_score") is None for _, records in runs for r in records for t in r["turns"])
    summary = {
        "judge": {"model": judge.model, "effort": judge.effort, "thinking": "adaptive", "max_tokens": JUDGE_MAX_TOKENS,
                  "prompt_sha256": hashlib.sha256(resource_path("prompts", "ask_judge.txt").read_text().strip().encode()).hexdigest()},
        "fresh": judge.fresh, "concurrency": judge.concurrency, "turns_requested": len(targets),
        "turns_judged": len(lines), "turns_deterministic": deterministic, "turns_unjudged": unjudged,
        "answered_from_cache": sum(j.origin == "cache" for j in judgements),
        "answered_live": sum(j.origin == "live" for j in judgements),
        "live_usage": asdict(live_usage), "cached_verdicts_original_usage": asdict(cached_usage),
        "live_cost_usd": live_usage.cost_usd(judge.model),
        "cached_verdicts_original_cost_usd": cached_usage.cost_usd(judge.model),
        "pricing_usd_per_mtok": dict(PRICING_USD_PER_MTOK[judge.model]),
        "unlocated": sum(t.get("judge_counts", {}).get("unlocated", 0) for _, rows in runs for r in rows for t in r["turns"]),
        "errors": errors, "notes": notes, "cache_problems": list(judge.cache.problems),
        "cache_dir": str(judge.cache.directory),
    }
    write_private(out_dir / VERDICTS_FILE, "".join(line + "\n" for line in lines))
    write_private(out_dir / SUMMARY_FILE, json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    notes += errors
    if unjudged:
        notes.append(f"{unjudged} turn(s) unjudged; judged aggregates and paired differences omit those turns, "
                     "with no offline score substituted")
    notes += list(judge.cache.problems)
    notes.append(f"LLM Ask judge: {len(lines)} turns judged, {summary['answered_from_cache']} from cache; "
                 f"live cost ${summary['live_cost_usd']:.6f}. Verdicts: {VERDICTS_FILE}; usage and errors: {SUMMARY_FILE}.")
    return notes


def _case_score(record: Mapping[str, Any], judged: bool) -> float | None:
    if not judged:
        return record["score"]
    values = [t["judged_score"] for t in record["turns"] if t.get("judged_score") is not None]
    return fmean(values) if values else None


def _values(records: Sequence[Mapping[str, Any]], judged: bool) -> dict[str, float]:
    return {r["case_id"]: score for r in records if (score := _case_score(r, judged)) is not None}


def _mean(records: Sequence[Mapping[str, Any]], judged: bool, *, balanced: bool = False) -> float | None:
    if not judged and balanced:
        return aggregate(records)["overall"]
    groups: dict[str, list[float]] = defaultdict(list)
    for record in records:
        score = _case_score(record, judged)
        if score is not None:
            groups[record["category"] if balanced else "all"].append(score)
    return fmean(fmean(values) for values in groups.values()) if groups else None


def paired_difference(
    candidate: Mapping[str, float], baseline: Mapping[str, float], categories: Mapping[str, str]
) -> dict[str, Any] | None:
    """Category-stratified percentile bootstrap of paired case differences, candidate minus baseline."""
    shared = sorted(candidate.keys() & baseline.keys())
    if not shared:
        return None
    grouped: dict[str, list[float]] = defaultdict(list)
    for cid in shared:
        grouped[categories[cid]].append(candidate[cid] - baseline[cid])
    deltas = [candidate[cid] - baseline[cid] for cid in shared]
    result: dict[str, Any] = {"n": len(shared), "mean": fmean(fmean(ds) for ds in grouped.values()),
                              "wins": sum(d > 0 for d in deltas), "losses": sum(d < 0 for d in deltas),
                              "low": None, "high": None}
    if len(shared) >= MIN_ITEMS_FOR_INTERVAL:
        rng = random.Random(BOOTSTRAP_SEED)
        samples = sorted(fmean(fmean(rng.choices(ds, k=len(ds))) for ds in grouped.values())
                         for _ in range(BOOTSTRAP_RESAMPLES))
        result.update(low=samples[int(0.025 * BOOTSTRAP_RESAMPLES)],
                      high=samples[int(0.975 * BOOTSTRAP_RESAMPLES) - 1])
    return result


def _score(value: float | None) -> str:
    return "-" if value is None else f"{100 * value:.2f}"


def _ratio(found: int, total: int) -> str:
    return f"{found}/{total}"


def _behavior(records: Sequence[Mapping[str, Any]], judged: bool, cases: Mapping[str, Case]) -> list[str]:
    pooled = aggregate(records)["pooled"]
    turns = [t for r in records for t in r["turns"]]
    brief = [t["metrics"]["words"] for r in records for spec, t in zip(cases[r["case_id"]].turns, r["turns"], strict=True)
             if spec.length == "brief"]
    values = [_ratio(pooled["evidence_satisfied"], pooled["evidence_total"])]
    for role in ("update", "context"):
        counts = pooled["evidence_by_role"][role]
        values.append(_ratio(counts["satisfied"], counts["total"]))
    for key in ("search_required", "search_unneeded"):
        v = pooled[key]
        values.append(f"{v['met']}/{v['total']} ({_score(v['share'])}%)" if v["total"] else "-")
    mean_calls = pooled["mean_tool_calls"]
    values += ["-" if mean_calls is None else f"{mean_calls:.2f}"]
    values += [str(pooled[k]) for k in ("turns_over_call_budget", "duplicate_calls", "invalid_calls", "recovered_faults", "turns_recovered_invalid", "step_limit_hit",
                                       "turns_over_word_budget")]
    values += [f"{fmean(brief):.2f}" if brief else "-", _ratio(pooled["cite_found"], pooled["cite_total"])]
    values += [str(pooled[k]) for k in ("invalid_citations", "forbidden_mentions")]
    if judged:
        counts = [t["judge_counts"] for t in turns if "judge_counts" in t]
        values += [_ratio(sum(c[kind + "_held"] for c in counts), sum(c[kind + "_total"] for c in counts))
                   for kind in ("must", "nice")]
        values += [str(sum(c[k] for c in counts)) for k in ("must_not_held", "unsupported")]
        values += [str(sum(t.get("judged_score") is None for t in turns))]
    return values


def comparison(runs: Sequence[Run], fixtures: Fixtures, baseline: str | None, notes: Sequence[str], *, judged: bool,
               stored_metrics: bool) -> str:
    groups, base = _series(runs, baseline)
    warnings = list(notes)
    lines = ["# Ask comparison", "", f"Baseline: {base}. Scores are 0 to 100. "
             + ("Cells show judged / offline scores." if judged else "Offline procedural scores.")
             + (" Stored metrics." if stored_metrics else f" Re-scored with Ask metrics version {ASK_METRICS_VERSION}."), "",
             _row(["Series", "Run", "Model", "Sampling", "Thinking", "max_steps", "Token cap", "Index version", "Metrics versions"]),
             _row(["---"] * 9)]
    for meta, records in runs:
        models = sorted({str(call["server_model"]) for r in records for t in r["turns"]
                         for call in t["model_calls"] if call.get("server_model")})
        model = f"requested {meta.get('requested_model')}; served {', '.join(models) or '-'}"
        lines.append(_row([series_of(meta), str(meta.get("run_id", meta["label"])), model,
                           sampling_label(meta), f"{meta.get('thinking_allowed')} / {meta.get('reasoning_effort')}",
                           str(meta.get("max_steps")), str(meta.get("max_tokens")), str(meta.get("ask_index_version")),
                           f"Ask {meta.get('ask_metrics_version')}, core {meta.get('metrics_version')}"]))
    case_sets = [{r["case_id"] for r in rows} for rows in groups.values()]
    same_cases = all(ids == case_sets[0] for ids in case_sets)
    failures = any(r["status"] != "ok" for rows in groups.values() for r in rows)
    if not same_cases:
        warnings.append("Series cover different case sets; paired differences use shared cases only")
    for name, records in groups.items():
        failed = sum(r["status"] != "ok" for r in records)
        if failed:
            warnings.append(f"{name}: {failed} failed case(s); unanswered turns score zero; no best values are marked")
        unjudged = sum(t.get("judged_score") is None for r in records for t in r["turns"])
        if judged and unjudged:
            warnings.append(f"{name}: {unjudged} turn(s) unjudged; judged case means cover their judged turns only")
    for field, label in (("dataset", "datasets"), ("prompt_sha256", "prompts"), ("schema_sha256", "tool schemas"),
                         ("ask_index_version", "index versions"), ("ask_metrics_version", "Ask metrics versions"),
                         ("metrics_version", "core metrics versions"), ("max_tokens", "token caps"),
                         ("max_steps", "max_steps"), ("sampling", "sampling settings"),
                         ("thinking_allowed", "thinking settings"), ("reasoning_effort", "reasoning efforts")):
        if len({canonical_json(m.get(field)) for m, _ in runs}) > 1:
            warnings.append(f"Runs used different {label}")

    def score_table(title: str, dimension: str, *, overall: bool = False) -> None:
        names = sorted({r[dimension] for rows in groups.values() for r in rows})
        columns = (["Overall"] if overall else []) + names
        lines.extend(["", f"## {title}", "", _row(["Series", *columns]), _row(["---"] * (len(columns) + 1))])
        subsets = {name: [records if overall and column == "Overall" else [r for r in records if r[dimension] == column]
                          for column in columns] for name, records in groups.items()}
        for name in groups:
            cells = []
            for ci, column in enumerate(columns):
                balanced = overall and column == "Overall"
                shown = []
                for use_judge in ([True, False] if judged else [False]):
                    values = {n: _mean(subsets[n][ci], use_judge, balanced=balanced) for n in groups}
                    value = values[name]
                    complete = not use_judge or all(t.get("judged_score") is not None
                                                   for n in groups for r in subsets[n][ci] for t in r["turns"])
                    ranked = [v for v in values.values() if v is not None]
                    best = (same_cases and not failures and complete and len(ranked) == len(groups) > 1
                            and len(set(ranked)) > 1 and value == max(ranked))
                    shown.append(f"**{_score(value)}**" if best else _score(value))
                cells.append(" / ".join(shown))
            lines.append(_row([name, *cells]))

    score_table("Score", "category", overall=True)
    score_table("Scores by difficulty", "difficulty")
    score_table("Scores by world", "world")
    lines += ["", "## Component scores", "", _row(["Series", "Fidelity", "Conciseness", "Agentic"]),
              _row(["---"] * 4)]
    for name, records in groups.items():
        component_modes = [("offline", "metrics")] + ([("judged", "judged_components")] if judged else [])
        for label, component_key in component_modes:
            per_category: dict[str, list[dict[str, float]]] = defaultdict(list)
            for record in records:
                components = [item for turn in record["turns"] if (item := turn.get(component_key)) is not None]
                if components:
                    per_category[record["category"]].append({key: fmean(item[key] for item in components)
                                                              for key in ("fidelity", "conciseness", "agentic")})
            values = [fmean(fmean(item[key] for item in group) for group in per_category.values())
                      if per_category else None for key in ("fidelity", "conciseness", "agentic")]
            lines.append(_row([f"{name} ({label})", *(_score(value) for value in values)]))
    headers = ["Evidence", "Evidence update", "Evidence context", "Required with call", "Unneeded without call",
               "Calls/turn", "Over call budget", "Duplicate calls", "Invalid calls", "Fault retries recovered", "Invalid call recovered", "Step limits", "Over word budget",
               "Brief words/answer", "Cited/to cite", "Invalid citations", "Forbidden mentions"]
    if judged:
        headers += ["Must held/total", "Nice held/total", "Must_not held", "Unsupported", "Turns unjudged"]
    lines += ["", "## Behavior", "", _row(["Series", *headers]), _row(["---"] * (len(headers) + 1))]
    for name, records in groups.items():
        cases = {cid: c for (_, cid), (_, c) in fixtures.items()}
        lines.append(_row([name, *_behavior(records, judged, cases)]))
    lines += ["", f"## Paired differences from {base}", "",
              "Candidate minus baseline in score points over shared cases. Overall is the mean of category means. "
              "95% percentile bootstrap intervals use 10,000 resamples of cases inside each category. "
              "* means the interval excludes 0; fewer than 6 shared cases receive no interval.", "",
              _row(["Series", "Score", "Group", "Shared cases", "Difference [95% interval]", "Wins", "Losses"]),
              _row(["---"] * 7)]
    categories = {r["case_id"]: r["category"] for rows in groups.values() for r in rows}
    for name, records in groups.items():
        if name == base:
            continue
        for use_judge in ([True, False] if judged else [False]):
            candidate, baseline_values = _values(records, use_judge), _values(groups[base], use_judge)
            if use_judge:
                # A pair must compare the same answered/judged turns within its case.
                masks = [{r["case_id"]: tuple(t.get("judged_score") is not None for t in r["turns"]) for r in rows}
                         for rows in (records, groups[base])]
                mismatched = {cid for cid in masks[0].keys() & masks[1].keys() if masks[0][cid] != masks[1][cid]}
                candidate = {cid: value for cid, value in candidate.items() if cid not in mismatched}
            for category in [None, *sorted(set(categories.values()))]:
                a = {cid: value for cid, value in candidate.items() if category is None or categories[cid] == category}
                b = {cid: value for cid, value in baseline_values.items() if category is None or categories[cid] == category}
                stats = paired_difference(a, b, categories)
                if stats is None:
                    continue
                interval = " (too few cases for an interval)" if stats["low"] is None else (
                    f" [{100 * stats['low']:+.2f}, {100 * stats['high']:+.2f}]"
                    + (" *" if stats["low"] > 0 or stats["high"] < 0 else ""))
                lines.append(_row([name, "Judged" if use_judge else "Offline", category or "Overall", str(stats["n"]),
                                   f"{100 * stats['mean']:+.2f}{interval}", str(stats["wins"]), str(stats["losses"])]))
    score_table("Per archetype", "archetype")
    lines += ["", "## Comparability notes", "", *(f"- {note}" for note in warnings or ["No comparability differences found."])]
    return "\n".join(lines) + "\n"


def write_scores(runs: Sequence[Run], out_dir: Path) -> None:
    output = io.StringIO(newline="")
    columns = ["series", "run", "case", "turn", "category", "archetype", "difficulty", "world", "status", "offline_score",
               "judged_score", "fidelity", "conciseness", "agentic", "judged_fidelity", "judged_conciseness", "judged_agentic", *COUNT_COLUMNS, "forbidden_mentions", "invalid_citations", "must_held", "must_total",
               "nice_held", "nice_total", "must_not_held", "unsupported", "unlocated", "unjudged"]
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    for meta, records in runs:
        for record in records:
            for index, result in enumerate(record["turns"], 1):
                metrics = result["metrics"]
                counts = result.get("judge_counts", {})
                writer.writerow({
                    "series": series_of(meta), "run": meta.get("run_id", meta["label"]), "case": record["case_id"],
                    "turn": index, **{key: record[key] for key in ("category", "archetype", "difficulty", "world")},
                    "status": result["status"], "offline_score": result["score"], "judged_score": result.get("judged_score"),
                    **{key: metrics.get(key) for key in ("fidelity", "conciseness", "agentic")},
                    **{"judged_" + key: result.get("judged_components", {}).get(key)
                       for key in ("fidelity", "conciseness", "agentic")},
                    **{key: metrics[key] for key in COUNT_COLUMNS},
                    **{key: len(metrics[key]) for key in ("forbidden_mentions", "invalid_citations")},
                    **{key: counts.get(key) for key in ("must_held", "must_total", "nice_held", "nice_total", "must_not_held",
                                                       "unsupported", "unlocated")},
                    "unjudged": result.get("judged_score") is None,
                })
    write_private(out_dir / CSV_FILE, output.getvalue())


def compare_runs(paths: Sequence[Path], out_dir: Path, *, baseline: str | None = None, rescore: bool = True,
                 ask_judge: str = "llm", judge: AskJudge | None = None, allow_mixed_metrics: bool = False) -> str:
    if run_kind(paths) != "ask":
        raise BenchmarkError("Ask comparison needs Ask run directories; report other runs separately")
    if ask_judge not in ASK_JUDGE_MODES:
        raise BenchmarkError("--ask-judge must be procedural or llm")
    runs, fixtures, notes = _prepare(paths, rescore)
    # Check repeats in the original records too: a stale duplicate must not hide an invalid series.
    _series([read_run(p) for p in paths], baseline)
    if not rescore:
        notes.append("Stored metrics were used instead of re-scoring the transcripts")
        versions = {(m.get("ask_metrics_version"), m.get("metrics_version")) for m, _ in runs}
        if len(versions) > 1 and not allow_mixed_metrics:
            raise BenchmarkError("--stored-metrics would compare different metrics versions; drop --stored-metrics "
                                 "or pass --allow-mixed-metrics")
    if ask_judge == "llm":
        if not isinstance(judge, AskJudge):
            raise BenchmarkError("LLM Ask comparison needs an AskJudge; use --ask-judge procedural for an offline report")
        notes += judge_runs(runs, fixtures, judge, out_dir)
    text = comparison(runs, fixtures, baseline, notes, judged=ask_judge == "llm", stored_metrics=not rescore)
    write_scores(runs, out_dir)
    write_private(out_dir / "comparison.md", text)
    return text

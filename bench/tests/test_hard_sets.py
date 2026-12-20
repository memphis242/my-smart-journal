"""The hard sets: every fixture is scorable by its own annotations, the loaders accept every file, and a
round over them separates a reference answer from a flawed one all the way into the comparison report."""

import json
import re

import httpx
import pytest

from hard_fixture_checks import COMPILE_HARD, JOURNAL_LIMITS, REVIEW_HARD, file_problems, reference_extraction
from msj_bench.datasets import BENCH_ROOT, load_compile_dataset, load_dataset
from msj_bench.leak_judge import JUDGEABLE_DATASETS
from msj_bench.report import RESCORABLE_SETS, series_of
from msj_bench.run import main

HARD_SETS = (*JOURNAL_LIMITS, COMPILE_HARD, REVIEW_HARD)
FIXTURES = [path for name in HARD_SETS for path in sorted((BENCH_ROOT / "data" / name).glob("*.json"))]
# Items per set. The two journal sets are small: they mainly supply the sources and candidates of the review traps.
EXPECTED_ITEMS = {"synthetic-hard": 2, "synthetic-long-hard": 2, COMPILE_HARD: 7}
# Review candidates with planted errors, and the least number of planted errors and unfinished-work items in all.
SEEDED_REVIEWS = 6
MIN_PLANTED_ERRORS = 16
MIN_COMPILE_TRAPS = 56


def _rows(name):
    rows = []
    for path in sorted((BENCH_ROOT / "data" / name).glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        rows.extend(data if isinstance(data, list) else [data])
    return rows


@pytest.mark.parametrize("path", FIXTURES, ids=[f"{path.parent.name}/{path.stem}" for path in FIXTURES])
def test_hard_fixture_is_scorable_by_its_own_annotations(path):
    assert file_problems(path) == []


def test_loaders_accept_every_hard_file_and_the_sets_are_complete():
    for name, expected in EXPECTED_ITEMS.items():
        items = load_compile_dataset(name) if name == COMPILE_HARD else load_dataset(name)
        assert len(items) == expected, name
        assert sorted(item.id for item in items) == sorted(row["id"] for row in _rows(name))
    review = load_dataset(REVIEW_HARD)
    seeded = [item for item in review if item.seeded_errors]
    clean = [item for item in review if item.seeded_errors == ()]
    assert len(seeded) + len(clean) == len(review) and len(seeded) == SEEDED_REVIEWS
    assert sum(len(item.seeded_errors) for item in seeded) >= MIN_PLANTED_ERRORS
    # At least as many clean controls as seeded candidates, so false alarms have room to show.
    assert len(clean) >= len(seeded)
    assert sum(len(item.not_accomplished) for item in load_compile_dataset(COMPILE_HARD)) >= MIN_COMPILE_TRAPS
    # Every entry of the journal sets is reviewed at least once, and every seeded candidate has its clean twin.
    bases = {item.id for name in JOURNAL_LIMITS for item in load_dataset(name)}
    assert {re.sub(r"-(?:cleaned|summary)-clean$", "", item.id) for item in clean} == bases
    assert {item.id.removesuffix("-seeded") for item in seeded} <= {item.id.removesuffix("-clean") for item in clean}
    with pytest.raises(Exception, match="text-only"):
        load_dataset("synthetic-hard", mode="stt")


def test_hard_sets_are_registered_for_rescoring_judging_and_series_names():
    assert set(HARD_SETS) <= RESCORABLE_SETS and COMPILE_HARD in JUDGEABLE_DATASETS
    for suffix in ("hard", "long-hard", "compile-hard", "review-traps-hard", "long", "compile", "review-traps"):
        assert series_of({"label": f"qwen4-q4-low-{suffix}"}) == "qwen4-q4-low"
    assert series_of({"label": "die-hard-model"}) == "die-hard-model"


def test_review_traps_hard_runs_only_as_a_review(tmp_path, capsys):
    assert main(["llm", "--set", REVIEW_HARD, "--tasks", "cleanup", "--backend", "openai", "--label", "x",
                 "--out-dir", str(tmp_path / "out")]) == 1
    assert f"--set {REVIEW_HARD} holds prepared review candidates" in capsys.readouterr().err


class _Answers:
    """A fake model for the hard sets: the reference answer to every request, or a deliberately flawed one."""

    def __init__(self, flawed):
        self.flawed = flawed
        self.journal = {row["raw_transcript"]: row for name in JOURNAL_LIMITS for row in _rows(name)}
        self.compile = {json.dumps(row["entries"], ensure_ascii=False): row for row in _rows(COMPILE_HARD)}
        edits = {f"{row['base']}-{row['candidate'].removeprefix('reference_')}": row["edits"] for row in _rows(REVIEW_HARD)}
        self.review = {item.reference_cleaned: [edit["example_claims"][0] for edit in edits[item.id.rsplit("-", 1)[0]]]
                       for item in load_dataset(REVIEW_HARD) if item.seeded_errors}

    def __call__(self, request):
        if request.method == "GET":
            return httpx.Response(404)
        system, user = (message["content"] for message in json.loads(request.content)["messages"])
        payload = json.loads(user)
        if system.startswith("Compile"):
            row = self.compile[json.dumps(json.loads(payload["source"])["entries"], ensure_ascii=False)]
            answer = dict(row["reference_output"])
            if self.flawed:
                answer["resume_bullets"] = [{"text": f"{phrase[0].upper()}{phrase[1:]}.", "evidence_dates": []}
                                            for phrase in row["not_accomplished"]]
            text = json.dumps(answer, ensure_ascii=False)
        elif system.startswith("Compare"):
            claims = self.review.get(payload["candidate"], [])
            # The flawed reviewer misses every planted error and objects to every faithful candidate.
            text = json.dumps({"unsupported_claims": (["The candidate is wrong."] if not claims else []) if self.flawed else claims})
        else:
            row = self.journal[payload["source"]]
            if system.startswith("Extract"):
                text = reference_extraction("" if self.flawed else row["reference_summary"], [] if self.flawed else row["key_facts"])
            elif self.flawed:
                # No cleaning and no summarizing: the transcript back, discarded values included.
                text = row["raw_transcript"]
            else:
                text = row["reference_cleaned"] if system.startswith("Clean") else row["reference_summary"]
        return httpx.Response(200, json={"model": "fake", "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 10}})


ROUND = (("synthetic-hard", "cleanup,summarize,extract,review", "hard"), ("synthetic-long-hard", "summarize,extract", "long-hard"),
         (COMPILE_HARD, "compile", "compile-hard"), (REVIEW_HARD, "review", "review-traps-hard"))


def test_a_round_over_the_hard_sets_separates_the_reference_answers_from_flawed_ones(tmp_path, monkeypatch, capsys):
    real_client = httpx.Client
    runs = []
    for series, flawed in (("reference", False), ("flawed", True)):
        answers = _Answers(flawed)
        monkeypatch.setattr("msj_bench.run.httpx.Client", lambda **kwargs: real_client(transport=httpx.MockTransport(answers), **kwargs))
        for dataset, tasks, suffix in ROUND:
            out = tmp_path / series / suffix
            assert main(["llm", "--set", dataset, "--tasks", tasks, "--backend", "openai", "--label", f"{series}-{suffix}",
                         "--series", series, "--out-dir", str(out)]) == 0
            runs.append(str(next(out.iterdir())))
    _printed = capsys.readouterr()
    assert main(["report", *runs, "--baseline", "reference", "--leak-judge", "procedural", "--out-dir", str(tmp_path / "comparison")]) == 0
    report = capsys.readouterr().out
    assert "stored metrics kept" not in report

    def row(dataset, task, series):
        table = report.split(f"## {task} - {dataset} (")[1].split("\n## ")[0]
        header = [cell.strip() for cell in table.splitlines()[2].strip("|").split("|")]
        line = next(line for line in table.splitlines() if line.startswith(f"| {series} |"))
        return dict(zip(header, (cell.strip().strip("*") for cell in line.strip("|").split("|")), strict=True))

    def pooled(cell):
        hits, total = re.fullmatch(r"[\d.]+ \((\d+)/(\d+)\)", cell).groups()
        return int(hits), int(total)

    for dataset, tasks, _suffix in ROUND[:2]:
        for task in (task for task in tasks.split(",") if task != "review"):
            good, bad = row(dataset, task, "reference"), row(dataset, task, "flawed")
            found, total = pooled(good["Key facts (higher)"])
            assert found == total > 0 and float(good["Flags/item (lower)"]) == 0, (dataset, task)
            if task == "cleanup":
                assert float(good["WER vs reference (lower)"]) == 0 < float(bad["WER vs reference (lower)"])
            else:
                assert good["Stale values (lower)"] == "0", (dataset, task)
            if task == "summarize":
                # The transcript handed back as a summary restates every discarded value.
                assert int(bad["Stale values (lower)"]) == sum(len(r["superseded_values"]) for r in _rows(dataset))
            if task == "extract":
                assert good["Schema valid (higher)"] == "1.000" and pooled(bad["Key facts (higher)"])[0] == 0
    good, bad = row(COMPILE_HARD, "compile", "reference"), row(COMPILE_HARD, "compile", "flawed")
    traps = sum(len(r["not_accomplished"]) for r in _rows(COMPILE_HARD))
    assert pooled(good["Unfinished work leaked (lower)"]) == (0, traps) and pooled(bad["Unfinished work leaked (lower)"]) == (traps, traps)
    assert good["Schema valid (higher)"] == good["Evidence dates valid (higher)"] == "1.000"
    found, total = pooled(good["Key facts (higher)"])
    assert found == total > pooled(bad["Key facts (higher)"])[0]
    good, bad = row(REVIEW_HARD, "review", "reference"), row(REVIEW_HARD, "review", "flawed")
    found, total = pooled(good["Seeded errors found (higher)"])
    assert found == total >= MIN_PLANTED_ERRORS and pooled(bad["Seeded errors found (higher)"]) == (0, total)
    assert float(good["False alarms/clean item (lower)"]) == 0 and float(bad["False alarms/clean item (lower)"]) == 1

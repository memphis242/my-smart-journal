"""Optional rubric checks of built-in fictional answers. Never run without an explicit API key."""

from collections.abc import Iterator
import os
import pytest

from ask_fixture_checks import ReplayBackend
from msj_bench.ask_agent import run_case
from msj_bench.ask_data import load_set
from msj_bench.ask_judge import AskJudge, JudgeTurn, Verdicts
from msj_bench.leak_judge import JudgeCache
from msj_bench.datasets import BENCH_ROOT

pytestmark = pytest.mark.skipif(
    os.environ.get("MSJ_BENCH_LIVE_TESTS") != "1" or not os.environ.get("ANTHROPIC_API_KEY", "").strip(), reason="needs MSJ_BENCH_LIVE_TESTS=1 and ANTHROPIC_API_KEY for the optional live Ask judge"
)


@pytest.fixture(autouse=True)
def offline() -> Iterator[None]:
    """This opt-in module replaces the network guard, as does the existing leak judge live test."""
    yield


def _disagreements(variant: str, verdicts: Verdicts) -> list[str]:
    """Where the judge's reading of an annotated answer differs from what the case file says about it."""
    failed_must = [str(v.index) for v in verdicts.items if v.kind == "must" and not v.holds]
    held_must_not = [str(v.index) for v in verdicts.items if v.kind == "must_not" and v.holds]
    unsupported = len(verdicts.unsupported)
    if variant == "careless":
        return [] if failed_must or held_must_not else ["no must failed and no must_not held"]
    found = [f"must {index} not held" for index in failed_must] + [f"must_not {index} held" for index in held_must_not]
    return found + ([f"{unsupported} unsupported statement(s)"] if unsupported else [])


@pytest.mark.usefixtures("embedding_model")
def test_the_judge_agrees_with_the_annotated_answers() -> None:
    """Calibration: reference and minimal answers pass their rubric, careless answers fail it.

    Judges the first three trap cases of each world; MSJ_BENCH_ASK_CALIBRATE=all judges every case. The failure
    message lists case, turn and rubric item numbers only.
    """
    if not any((BENCH_ROOT / "data" / "ask-suite" / "worlds").glob("*/world.json")):
        pytest.skip("the built-in Ask set has no worlds yet")
    everything = os.environ.get("MSJ_BENCH_ASK_CALIBRATE") == "all"
    pairs = []
    for world in load_set("ask-suite").worlds:
        cases = [c for c in world.cases if everything or any(t.careless_answer for t in c.turns)]
        pairs.extend((world, case) for case in (cases if everything else cases[:3]))
    if not pairs:
        pytest.skip("the built-in Ask set has no cases to calibrate on yet")
    judge = AskJudge(JudgeCache(), fresh=os.environ.get("MSJ_BENCH_JUDGE_FRESH") == "1", concurrency=4)
    targets: list[JudgeTurn] = []
    labels: list[tuple[str, int, str]] = []
    for world, case in pairs:
        for variant in ("reference", "minimal", "careless"):
            if variant == "careless" and not any(t.careless_answer for t in case.turns):
                continue
            record = run_case(ReplayBackend(case, variant), world, case)
            for index, turn in enumerate(case.turns):
                wanted = {"reference": True, "minimal": bool(turn.minimal_answer), "careless": bool(turn.careless_answer)}
                if wanted[variant]:
                    targets.append(JudgeTurn(world, case, index, record["turns"]))
                    labels.append((case.id, index, variant))
    problems: list[str] = []
    for result, (case_id, index, variant) in zip(judge.judge(targets), labels, strict=True):
        if result.verdicts is None:
            problems.append(f"{case_id} turn {index} {variant}: judge error {result.error}")
            continue
        problems.extend(f"{case_id} turn {index} {variant}: {text}" for text in _disagreements(variant, result.verdicts))
    assert not problems, f"{len(problems)} disagreement(s) over {len(targets)} judged answers:\n" + "\n".join(problems)

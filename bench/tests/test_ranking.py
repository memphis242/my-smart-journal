from xml.etree import ElementTree

import pytest

from msj_bench.ranking import Entry, ask_entries, chart, rank, table


def entry(name: str, score: float, *, hosted: bool = False) -> Entry:
    return Entry(name, name, hosted, score, score - 1, score + 1, None, {"a": score}, 3)


def test_the_best_model_comes_first_and_ties_are_stable():
    assert [e.name for e in rank([entry("b", 50), entry("c", 90), entry("a", 50)])] == ["c", "a", "b"]


def test_the_chart_is_valid_xml_with_one_marker_per_model_and_escapes_names():
    root = ElementTree.fromstring(chart([entry("A & <B>", 90), entry("C", 50, hosted=True)], "T & T", "s"))
    text = [node.text for node in root.iter("{http://www.w3.org/2000/svg}text")]
    assert "A & <B>" in text and "C" in text
    assert len(list(root.iter("{http://www.w3.org/2000/svg}circle"))) == 2  # one model and the legend


def test_a_score_outside_its_interval_is_refused():
    with pytest.raises(AssertionError):
        Entry("a", "a", False, 50, 60, 70, None, {}, 1)


def test_ask_scores_get_an_interval_and_a_difference_from_the_baseline():
    def records(scores: list[float]) -> list[dict]:
        return [{"case_id": str(i), "category": "c", "difficulty": "plain", "world": "w", "status": "ok", "score": s,
                 "turns": []} for i, s in enumerate(scores)]
    runs = {"base": records([1, 1, 0.5, 1, 1, 1]), "other": records([0, 0.5, 0, 0.5, 0, 0])}
    best, worst = ask_entries(runs, {"base": {"name": "Base"}, "other": {"name": "Other"}}, "base")
    assert best.series == "base" and best.difference is None
    assert worst.low <= worst.score <= worst.high
    assert worst.difference is not None and worst.difference[2] < 0
    assert table([best, worst], ["c"], "Base", "Cases").count("\n") == 4

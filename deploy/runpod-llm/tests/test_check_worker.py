"""check_worker.py: stale-worker detection, exact model matching, benchmark result verification."""

import json
from pathlib import Path
from typing import Any

import pytest

import check_worker

GOOD = [{"object": "list", "data": [{"id": "org/m:Q4"}], "msj_image_tag": "b1-abc1234"}]


def test_matching_tag_and_model_pass() -> None:
    assert check_worker.evaluate_models_output(GOOD, "b1-abc1234", "org/m:Q4") is None


def test_other_tag_is_stale_and_wrong_model_fails() -> None:
    assert check_worker.evaluate_models_output(GOOD, "b2-def5678", "org/m:Q4") == "stale"
    no_tag = [{"object": "list", "data": [{"id": "org/m:Q4"}]}]
    assert check_worker.evaluate_models_output(no_tag, "b1-abc1234", "org/m:Q4") == "stale"
    with pytest.raises(check_worker.CheckError, match="expects exactly"):
        check_worker.evaluate_models_output(GOOD, "b1-abc1234", "org/m")
    with pytest.raises(check_worker.CheckError, match="error"):
        check_worker.evaluate_models_output([{"error": "bad"}], "t", "m")


def _scripted(outputs: list[Any]) -> tuple[Any, list[str]]:
    seen: list[str] = []
    queue = list(outputs)

    def call(method: str, url: str, key: str, body: Any = None) -> dict[str, Any]:
        seen.append(f"{method} {url.rsplit('/', 1)[-1]}")
        if method == "POST" and url.endswith("/run"):
            return {"id": "j1"}
        return {"status": "COMPLETED", "output": queue.pop(0)}

    return call, seen


def test_stale_worker_is_retried_until_the_new_one_answers() -> None:
    stale = [{"data": [{"id": "org/m:Q4"}], "msj_image_tag": "old"}]
    call, seen = _scripted([stale, GOOD])
    now = [0.0]
    check_worker.check_worker("ep1", "k", "b1-abc1234", "org/m:Q4", 600, call=call,
                              clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    assert seen.count("POST run") == 2


def test_only_stale_workers_until_timeout_fails() -> None:
    stale = [{"data": [{"id": "org/m:Q4"}], "msj_image_tag": "old"}]
    call, _ = _scripted([stale] * 50)
    now = [0.0]
    with pytest.raises(check_worker.CheckError, match="only stale workers"):
        check_worker.check_worker("ep1", "k", "new", "org/m:Q4", 60, call=call,
                                  clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))


def _write(directory: Path, records: list[dict[str, Any]]) -> None:
    run = directory / "run1"
    run.mkdir()
    (run / "results.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def test_results_must_be_ok_and_report_the_exact_model(tmp_path: Path) -> None:
    _write(tmp_path, [{"item_id": "a", "task": "cleanup", "status": "ok", "server_model": "org/m:Q4"}])
    assert check_worker.verify_results(tmp_path, "org/m:Q4") == 1
    with pytest.raises(check_worker.CheckError, match="expected exactly"):
        check_worker.verify_results(tmp_path, "org/m")


def test_failed_record_and_missing_results_fail(tmp_path: Path) -> None:
    with pytest.raises(check_worker.CheckError, match=r"no results\.jsonl"):
        check_worker.verify_results(tmp_path, "m")
    _write(tmp_path, [{"item_id": "a", "task": "extract", "status": "error", "error": "schema"}])
    with pytest.raises(check_worker.CheckError, match="did not succeed"):
        check_worker.verify_results(tmp_path, "m")

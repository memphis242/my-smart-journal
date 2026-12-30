"""Repeated runs remain separate, resumable, and isolated from unrelated credentials."""
import argparse
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def local(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("local_sweep", SCRIPTS / "local_sweep.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def options(tmp_path, **kwargs):
    return argparse.Namespace(profile="local", model="muse", model_id=None, series=None, expect_model=None,
                              base_url=None, state=tmp_path, repetitions=5, concurrency=1, max_tokens=None,
                              ask_max_tokens=None, **kwargs)


def test_five_repetitions_resume_and_credentials(local, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "other-provider-secret")
    monkeypatch.setenv("MSJ_LOCAL_API_KEY", "local-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "cloud-secret")
    monkeypatch.setenv("DEEPINFRA_API_KEY", "deepinfra-secret")
    calls = []
    fail = True

    def execute(command, env, **kwargs):
        nonlocal fail
        calls.append((command, env.copy()))
        if env["MSJ_BENCH_REPETITION"] == "2" and fail:
            fail = False
            return SimpleNamespace(returncode=1)
        output = Path(env["MSJ_BENCH_OUT"])
        for kind in ("suite", "ask"):
            path = output / kind
            path.mkdir()
            metadata = {"series": command[1], "repetition": int(env["MSJ_BENCH_REPETITION"])}
            metadata.update({"kind": "ask"} if kind == "ask" else {"dataset": "summarize-suite"})
            (path / "run.json").write_text(json.dumps(metadata))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(local.subprocess, "run", execute)
    with pytest.raises(local.model_sweep.SweepError, match="repetition 2 failed"):
        local.run(options(tmp_path))
    assert local.run(options(tmp_path)) == 0
    assert [env["MSJ_BENCH_REPETITION"] for _, env in calls] == ["1", "2", "2", "3", "4", "5"]
    assert len({env["MSJ_BENCH_OUT"] for _, env in calls}) == 6
    assert all(env["OPENAI_API_KEY"] == "local-key" and "AWS_SECRET_ACCESS_KEY" not in env and
               "DEEPINFRA_API_KEY" not in env for _, env in calls)
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["repetitions"]["2"]["attempt"] == 2
    assert "local-key" not in (tmp_path / "state.json").read_text()
    spec = importlib.util.spec_from_file_location("collector", SCRIPTS / "collect_repetitions.py")
    collector = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(collector)
    collected = collector.collect(tmp_path)
    assert len(collected) == 10
    assert all("attempt-1" not in str(path) for path in collected if "repetition-2" in str(path))
    changed = options(tmp_path)
    changed.concurrency = 2
    with pytest.raises(local.model_sweep.SweepError, match="different model or configuration"):
        local.run(changed)


def test_deepinfra_credentials_are_pinned(local, tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPINFRA_API_KEY", "secret")
    args = options(tmp_path)
    args.profile = "deepinfra"
    args.model_id = "hosted/model"
    args.max_tokens = args.ask_max_tokens = 100
    args.base_url = "https://elsewhere.invalid/v1"
    with pytest.raises(local.model_sweep.SweepError, match="only sent"):
        local.run(args)


def test_requested_model_override_needs_unique_series(local, tmp_path):
    args = options(tmp_path)
    args.model_id = "local/different-quantization"
    with pytest.raises(local.model_sweep.SweepError, match="--series"):
        local.run(args)


def test_resume_metadata_repetition_must_match():
    from msj_bench.run import _check_resume_metadata
    from msj_bench.runpod_client import BenchmarkError
    stored = {"served_models": [{"id": "m"}], "repetition": 1}
    with pytest.raises(BenchmarkError, match="repetition"):
        _check_resume_metadata(stored, {**stored, "repetition": 2}, fields=("repetition",))


def test_completed_failed_items_are_retained(local, tmp_path, monkeypatch):
    calls = []

    def execute(command, env, **kwargs):
        calls.append(env["MSJ_BENCH_REPETITION"])
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(local.subprocess, "run", execute)
    monkeypatch.setattr(local.model_sweep, "completed_round", lambda *args, **kwargs: (True, 3, ""))
    assert local.run(options(tmp_path)) == 0
    assert local.run(options(tmp_path)) == 0
    assert calls == ["1", "2", "3", "4", "5"]
    state = json.loads((tmp_path / "state.json").read_text())
    assert all(entry["status"] == "done" and entry["failed_items"] == 3 for entry in state["repetitions"].values())


def test_complete_transcripts_count_errors_and_reject_missing(local, tmp_path):
    for dataset in local.model_sweep.FULL_SETS:
        output = tmp_path / dataset
        output.mkdir()
        meta = {"dataset": dataset, "series": "series", "repetition": 1}
        if dataset == "ask-suite":
            meta["case_ids"] = ["case"]
            record = {"case_id": "case", "status": "error"}
        else:
            meta.update(item_ids=["item"], requested_tasks=["task"])
            record = {"item_id": "item", "task": "task", "status": "error"}
        (output / "run.json").write_text(json.dumps(meta))
        (output / "results.jsonl").write_text(json.dumps(record) + "\n")
    assert local.model_sweep.completed_round(tmp_path, 1) == (True, 10, "")
    (tmp_path / "synthetic" / "results.jsonl").write_text("")
    complete, _, detail = local.model_sweep.completed_round(tmp_path, 1)
    assert not complete and "missing 1 requested records" in detail


def test_fingerprint_excludes_user_data(local, tmp_path, monkeypatch):
    bench = tmp_path / "bench"
    (bench / "data" / "user").mkdir(parents=True)
    (bench / "config.toml").write_text("")
    (bench / "data" / "user" / "private.txt").write_text("private")
    monkeypatch.setattr(local.model_sweep, "BENCH", bench)
    before = local.model_sweep.benchmark_fingerprint()
    (bench / "data" / "user" / "private.txt").write_text("changed private content")
    assert local.model_sweep.benchmark_fingerprint() == before

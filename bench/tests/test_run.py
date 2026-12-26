import json
import threading
from pathlib import Path

import httpx
import pytest

from msj_bench.config import load_config, output_root
from msj_bench.datasets import BENCH_ROOT
from msj_bench.run import main
from msj_bench.runpod_client import BenchmarkError


def test_cli_llm_all_tasks_and_comparison_offline(tmp_path, monkeypatch, empty_extraction):
    dataset = tmp_path / "input.json"
    _written = dataset.write_text(json.dumps({"id": "fiction", "raw_transcript": "Um, Mira tested v2 at 3.5 V.",
                                           "reference_cleaned": "Mira tested v2 at 3.5 V.", "key_facts": ["Mira", "v2", "3.5 V"]}))
    requests = []
    outputs = iter(["Mira tested v2 at 3.5 V.", "Mira tested v2.", json.dumps(empty_extraction), '{"unsupported_claims": []}'])
    def handler(request):
        if request.method == "GET":
            return httpx.Response(404)
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"model": "server-model", "choices": [{"message": {"content": next(outputs)}, "finish_reason": "stop"}],
                                       "usage": {"prompt_tokens": 30, "completion_tokens": 10}})
    real_client = httpx.Client
    monkeypatch.setattr("msj_bench.run.httpx.Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    code = main(["llm", "--set", str(dataset), "--label", "fiction-model", "--backend", "openai", "--out-dir", str(tmp_path / "results")])
    assert code == 0
    directory, = (tmp_path / "results").iterdir()
    results = [json.loads(line) for line in (directory / "results.jsonl").read_text().splitlines()]
    assert len(results) == len(requests) == 4
    assert {r["task"] for r in results} == {"cleanup", "summarize", "extract", "review"}
    assert all(r["server_model"] == "server-model" and r["performance"]["estimated_cost_usd"] is None for r in results)
    review_input = json.loads(requests[-1]["messages"][-1]["content"])
    assert review_input["candidate"] == results[0]["output"]
    assert json.loads((directory / "summary.json").read_text())["server_models"] == ["server-model"]
    assert main(["report", str(directory), "--out-dir", str(tmp_path / "comparisons")]) == 0
    comparison, = (tmp_path / "comparisons").iterdir()
    assert len(list(comparison.glob("ratings-*.csv"))) == 4


def test_cli_stt_mocked_runpod(tmp_path, monkeypatch):
    _written = (tmp_path / "one.wav").write_bytes(b"fake")
    _written = (tmp_path / "one.txt").write_text("Mira tested 3.5 V.")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-offline-key")
    real_client = httpx.Client
    def handler(request):
        assert "audio_base64" in json.loads(request.content)["input"]
        return httpx.Response(200, json={"id": "job", "status": "COMPLETED", "delayTime": 1000, "executionTime": 2000,
                                       "workerId": "worker", "output": {"transcription": "Mira tested 3.5 V.", "model": "turbo"}})
    monkeypatch.setattr("msj_bench.run.httpx.Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    assert main(["stt", "--set", str(tmp_path), "--label", "whisper", "--out-dir", str(tmp_path / "outputs")]) == 0
    output, = (tmp_path / "outputs").iterdir()
    result = json.loads((output / "results.jsonl").read_text())
    assert result["metrics"] == {"wer": 0, "cer": 0}
    assert result["performance"]["estimated_cost_usd"] == pytest.approx(3 * .58 / 3600)


def test_cli_failure_is_recorded_and_remaining_tasks_continue(tmp_path, monkeypatch):
    dataset = tmp_path / "one.json"
    _written = dataset.write_text(json.dumps({"id": "one", "raw_transcript": "some words"}))
    calls = []
    real_client = httpx.Client
    def handler(request):
        if request.method == "GET":
            return httpx.Response(404)
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(500, text="never reflect remote error contents")
        return httpx.Response(200, json={"choices": [{"message": {"content": "some words"}}]})
    monkeypatch.setattr("msj_bench.run.httpx.Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    assert main(["llm", "--set", str(dataset), "--label", "failure", "--backend", "openai",
                 "--tasks", "cleanup,summarize,review", "--out-dir", str(tmp_path / "out")]) == 1
    directory, = (tmp_path / "out").iterdir()
    records = [json.loads(line) for line in (directory / "results.jsonl").read_text().splitlines()]
    assert [r["status"] for r in records] == ["error", "ok", "error"]
    assert len(calls) == 2
    assert "remote error contents" not in (directory / "results.jsonl").read_text()


def test_config_and_output_validation(tmp_path):
    config = load_config(BENCH_ROOT / "config.toml")
    assert config.hourly_usd == .58 and config.stt_endpoint == "b92qs7e2v6wi3n"
    with pytest.raises(BenchmarkError, match="outside"):
        output_root(BENCH_ROOT / "generated")
    path = tmp_path / "bad.toml"
    _written = path.write_text('[runpod]\ntimeout_s = -1\n')
    with pytest.raises(BenchmarkError, match="timeout_s"):
        load_config(path)


def _serve(monkeypatch, chat, *, models=("models/gemma-4-26B-A4B-it-Q8_0.gguf",), props=None):
    """Fake llama-server: /v1/models, /props and a chat handler; returns the list of chat request bodies."""
    bodies = []
    real_client = httpx.Client
    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": m, "meta": {"size": 2**34, "n_params": 26_000_000_000}} for m in models]})
        if request.url.path == "/props":
            return httpx.Response(200, json=props) if props else httpx.Response(404)
        bodies.append(json.loads(request.content))
        return chat(request)
    monkeypatch.setattr("msj_bench.run.httpx.Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    return bodies


def _one_item(tmp_path):
    dataset = tmp_path / "one.json"
    _written = dataset.write_text(json.dumps({"id": "one", "raw_transcript": "Um, Mira tested v2 at 3.5 V."}))
    return ["llm", "--set", str(dataset), "--backend", "openai", "--tasks", "cleanup", "--out-dir", str(tmp_path / "out"), "--label", "x"]


def _reply(content, **extra):
    message = {"content": content, **{k: v for k, v in extra.items() if k == "reasoning_content"}}
    return httpx.Response(200, json={"model": extra.get("model", "local"), "choices": [{"message": message, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 20, "completion_tokens": extra.get("completion_tokens", 8)}})


def test_expect_model_is_checked_against_the_server_listing_before_any_generation(tmp_path, monkeypatch, capsys):
    bodies = _serve(monkeypatch, lambda request: _reply("Mira tested v2 at 3.5 V."))
    assert main([*_one_item(tmp_path), "--expect-model", "Q4_K_XL"]) == 1
    assert not bodies and not (tmp_path / "out").exists()
    assert "Q8_0" in capsys.readouterr().err
    # The server echoes the request model name ("local"); the listing is what identifies the quantization.
    assert main([*_one_item(tmp_path), "--expect-model", "q8_0", "--series", "gemma-q8"]) == 0
    directory, = (tmp_path / "out").iterdir()
    run = json.loads((directory / "run.json").read_text())
    assert run["served_models"][0]["size"] == 2**34 and run["series"] == "gemma-q8" and run["metrics_version"] >= 2


def test_expect_model_needs_a_model_listing(tmp_path, monkeypatch, capsys):
    real_client = httpx.Client
    monkeypatch.setattr("msj_bench.run.httpx.Client",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(lambda request: httpx.Response(404)), **kwargs))
    assert main([*_one_item(tmp_path), "--expect-model", "gemma"]) == 1
    assert "Cannot verify --expect-model" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [{"reasoning_content": "Let me think."}, {"completion_tokens": 400}])
def test_reasoning_output_fails_the_item_unless_allowed(tmp_path, monkeypatch, extra):
    _bodies = _serve(monkeypatch, lambda request: _reply("Mira tested v2 at 3.5 V.", **extra))
    assert main(_one_item(tmp_path)) == 1
    first, = (tmp_path / "out").iterdir()
    record = json.loads((first / "results.jsonl").read_text())
    assert record["status"] == "error" and "enable_thinking" in record["error"] and "think." not in record["error"]
    assert main([*_one_item(tmp_path), "--allow-thinking", "--label", "allowed"]) == 0
    allowed, = [d for d in (tmp_path / "out").iterdir() if d.name.endswith("allowed")]
    assert json.loads((allowed / "results.jsonl").read_text())["metrics"]["thinking_detected"] is True


def test_api_key_is_sent_but_never_written(tmp_path, monkeypatch):
    seen = []
    def chat(request):
        seen.append(request.headers.get("authorization"))
        return _reply("Mira tested v2 at 3.5 V.")
    _bodies = _serve(monkeypatch, chat, props={"default_generation_settings": {"n_ctx": 16384}, "total_slots": 1,
                                               "model_path": "/models/private-dir/gemma-Q8_0.gguf", "chat_template": "{{ x }}"})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-offline-secret")
    assert main(_one_item(tmp_path)) == 0
    assert seen == ["Bearer sk-offline-secret"]
    directory, = (tmp_path / "out").iterdir()
    written = "".join(path.read_text() for path in directory.iterdir())
    assert "sk-offline-secret" not in written and "private-dir" not in written
    assert json.loads((directory / "run.json").read_text())["server_props"]["model_file"] == "gemma-Q8_0.gguf"


def test_review_traps_run_scores_seeded_errors(tmp_path, monkeypatch):
    def chat(request):
        candidate = json.loads(json.loads(request.content)["messages"][-1]["content"])["candidate"]
        claims = ["The review is on Tuesday"] if "Tuesday" in candidate else []
        return _reply(json.dumps({"unsupported_claims": claims}), completion_tokens=12)
    _bodies = _serve(monkeypatch, chat)
    args = ["llm", "--set", "review-traps", "--backend", "openai", "--out-dir", str(tmp_path / "out"), "--label", "traps", "--limit", "2"]
    assert main([*args, "--tasks", "cleanup,review"]) == 1
    assert main([*args, "--tasks", "review"]) == 0
    directory, = (tmp_path / "out").iterdir()
    clean, seeded = [json.loads(line)["metrics"] for line in (directory / "results.jsonl").read_text().splitlines()]
    assert clean["clean_false_alarms"] == 0 and clean["seeded_error_recall"] is None
    assert seeded["seeded_errors_detected"] == 1 and seeded["seeded_errors_total"] == 2


def test_reasoning_effort_is_sent_recorded_and_only_the_visible_answer_is_scored(tmp_path, monkeypatch):
    bodies = _serve(monkeypatch, lambda request: _reply("<think>Hmm, um.</think>Mira tested v2 at 3.5 V.", reasoning_content="long plan"))
    assert main([*_one_item(tmp_path), "--reasoning-effort", "low"]) == 0
    assert bodies[-1]["chat_template_kwargs"] == {"reasoning_effort": "low"} and bodies[-1]["reasoning_effort"] == "low"
    directory, = (tmp_path / "out").iterdir()
    assert json.loads((directory / "run.json").read_text())["reasoning_effort"] == "low"
    record = json.loads((directory / "results.jsonl").read_text())
    assert record["output"] == "Mira tested v2 at 3.5 V." and record["performance"]["reasoning_chars"] == 9


def test_sampling_flags_are_sent_and_recorded(tmp_path, monkeypatch):
    bodies = _serve(monkeypatch, lambda request: _reply("Mira tested v2 at 3.5 V."))
    assert main([*_one_item(tmp_path), "--temperature", "1.0", "--top-p", "0.95", "--top-k", "64"]) == 0
    assert (bodies[-1]["temperature"], bodies[-1]["top_p"], bodies[-1]["top_k"]) == (1.0, 0.95, 64)
    assert "min_p" not in bodies[-1]
    directory, = (tmp_path / "out").iterdir()
    assert json.loads((directory / "run.json").read_text())["sampling"] == {"temperature": 1.0, "top_p": 0.95, "top_k": 64}


@pytest.mark.parametrize("flag, value, bad", [
    ("temperature", -0.1, "--temperature"), ("temperature", float("nan"), "--temperature"),
    ("top_p", 0.0, "--top-p"), ("top_p", 1.5, "--top-p"), ("top_k", -1, "--top-k"), ("top_k", 1.5, "--top-k"),
    ("min_p", 2.0, "--min-p"), ("repeat_penalty", 0.0, "--repeat-penalty"), ("repetition_penalty", 0.0, "--repetition-penalty"), ("presence_penalty", float("inf"), "--presence-penalty")])
def test_sampling_flags_are_range_checked_and_named(flag, value, bad):
    import argparse
    from msj_bench.run import validated_sampling
    with pytest.raises(BenchmarkError, match=bad):
        validated_sampling(argparse.Namespace(**{flag: value}))
    ok = validated_sampling(argparse.Namespace(temperature=1.0, top_p=1.0, top_k=0, min_p=0.0, repeat_penalty=1.1))
    assert ok == {"temperature": 1.0, "top_p": 1.0, "top_k": 0, "min_p": 0.0, "repeat_penalty": 1.1}


@pytest.mark.parametrize("truncated", [False, True])
def test_resume_interrupted_run_keeps_successes_and_rebuilds_reports(tmp_path, monkeypatch, capsys, truncated):
    args = [*_one_item(tmp_path), "--tasks", "cleanup,summarize"]
    dataset = tmp_path / "one.json"
    first = json.loads(dataset.read_text())
    dataset.write_text(json.dumps([first, {**first, "id": "two", "raw_transcript": "Mira tested v3."}]))
    phase = "initial"
    def chat(request):
        if phase == "initial" and len(bodies) == 2:
            raise KeyboardInterrupt
        if phase == "resume" and len(bodies) == 3:
            # The incomplete tail is removed before any new generation.
            assert (directory / "results.jsonl").read_text() == kept_text
        return _reply("Mira tested v2 at 3.5 V.")
    bodies = _serve(monkeypatch, chat)
    assert main(args) == 130
    directory, = (tmp_path / "out").iterdir()
    metadata = json.loads((directory / "run.json").read_text())
    kept_text = (directory / "results.jsonl").read_text()
    kept_record = json.loads(kept_text)
    if truncated:
        with (directory / "results.jsonl").open("ab") as handle:
            handle.write(b'{"item_id":"one","output":"private tail \xe2')
    phase = "resume"
    # Volatile served-model details are not part of the identity check.
    metadata["served_models"][0]["size"] = 1
    (directory / "run.json").write_text(json.dumps(metadata))
    assert main([*args, "--resume", str(directory)]) == 0
    assert len(bodies) == 5
    records = [json.loads(line) for line in (directory / "results.jsonl").read_text().splitlines()]
    assert records[0] == kept_record
    assert [(record["item_id"], record["task"]) for record in records] == [
        ("one", "cleanup"), ("one", "summarize"), ("two", "cleanup"), ("two", "summarize")]
    resumed = json.loads((directory / "run.json").read_text())
    assert {key: value for key, value in resumed.items() if key != "resumed_at"} == metadata
    assert len(resumed["resumed_at"]) == 1
    summary = json.loads((directory / "summary.json").read_text())
    assert not summary["interrupted"] and summary["tasks"]["summarize"]["successes"] == 2
    assert len(json.loads((directory / "ratings-summarize-key.json").read_text())) == 2
    assert "summarize" in (directory / "summary.md").read_text()
    captured = capsys.readouterr()
    assert "keeping 1 successful records; 3 requests remain" in captured.out
    assert ("dropping incomplete final line" in captured.err) == truncated
    assert "private tail" not in captured.err
    # A completed run still refreshes its reports and records another resume.
    (directory / "summary.json").unlink()
    assert main([*args, "--resume", str(directory)]) == 0
    assert len(bodies) == 5
    assert len(json.loads((directory / "run.json").read_text())["resumed_at"]) == 2
    assert json.loads((directory / "summary.json").read_text())["tasks"] == summary["tasks"]


def test_resume_retries_errors_and_restores_order_even_when_interrupted(tmp_path, monkeypatch):
    args = [*_one_item(tmp_path), "--tasks", "cleanup,summarize,review"]
    phase = "initial"
    def chat(request):
        match phase:
            case "initial":
                return httpx.Response(500) if len(bodies) == 1 else _reply("Mira tested v2.")
            case "interrupted" if len(bodies) == 4:
                raise KeyboardInterrupt
            case _:
                if len(bodies) == 3:
                    on_disk = [json.loads(line) for line in (directory / "results.jsonl").read_text().splitlines()]
                    assert [record["task"] for record in on_disk] == ["summarize"]
                return _reply("Mira tested v2 at 3.5 V.")
    bodies = _serve(monkeypatch, chat)
    assert main(args) == 1
    directory, = (tmp_path / "out").iterdir()
    phase = "interrupted"
    assert main([*args, "--resume", str(directory)]) == 130
    records = [json.loads(line) for line in (directory / "results.jsonl").read_text().splitlines()]
    assert [record["task"] for record in records] == ["cleanup", "summarize"]
    assert all(record["status"] == "ok" for record in records)
    phase = "complete"
    assert main([*args, "--resume", str(directory)]) == 0
    assert len(bodies) == 5
    candidate = json.loads(bodies[-1]["messages"][-1]["content"])["candidate"]
    assert candidate == records[0]["output"]
    assert [json.loads(line)["task"] for line in (directory / "results.jsonl").read_text().splitlines()] == ["cleanup", "summarize", "review"]


def test_resume_refuses_all_changed_settings_without_modifying_run(tmp_path, monkeypatch, capsys):
    models = ["model-Q8_0"]
    bodies = _serve(monkeypatch, lambda request: _reply("Mira tested v2."), models=models)
    args = [*_one_item(tmp_path), "--expect-model", "Q8_0"]
    assert main(args) == 0
    directory, = (tmp_path / "out").iterdir()
    original = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert main([*args, "--resume", str(directory), "--max-tokens", "42", "--temperature", "1", "--label", "changed"]) == 1
    error = capsys.readouterr().err
    assert all(field in error for field in ("max_tokens", "sampling", "label"))
    assert "changed" not in error and "Mira" not in error
    assert len(bodies) == 1
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == original
    models[0] = "different-model"
    assert main([*args, "--resume", str(directory)]) == 1
    error = capsys.readouterr().err
    assert "served_models" in error and "different-model" not in error
    assert len(bodies) == 1


@pytest.mark.parametrize("damage, message", [
    ("middle", "invalid JSON"), ("duplicate", "duplicate"), ("unknown_item", "unknown item_id or task"),
    ("unknown_task", "unknown item_id or task"), ("status", "invalid status"), ("output", "invalid output"),
    ("missing_results", "run.json and results.jsonl"),
])
def test_resume_rejects_invalid_result_files_without_generation(tmp_path, monkeypatch, capsys, damage, message):
    bodies = _serve(monkeypatch, lambda request: _reply("Mira tested v2."))
    args = _one_item(tmp_path)
    assert main(args) == 0
    directory, = (tmp_path / "out").iterdir()
    path = directory / "results.jsonl"
    original = path.read_text()
    record = json.loads(original)
    match damage:
        case "middle":
            path.write_text('{"private transcript":\n' + original)
        case "duplicate":
            path.write_text(original * 2)
        case "unknown_item" | "unknown_task" | "status" | "output":
            field = {"unknown_item": "item_id", "unknown_task": "task", "status": "status", "output": "output"}[damage]
            record[field] = None if damage == "output" else "private transcript"
            path.write_text(json.dumps(record) + "\n")
        case "missing_results":
            path.unlink()
    assert main([*args, "--resume", str(directory)]) == 1
    error = capsys.readouterr().err
    assert message in error and "private transcript" not in error
    assert len(bodies) == 1


def test_resume_missing_directory_is_rejected_before_preflight(tmp_path, monkeypatch, capsys):
    def unexpected_client(**kwargs):
        pytest.fail("Invalid resume directory must be rejected before constructing a client")
    monkeypatch.setattr("msj_bench.run.httpx.Client", unexpected_client)
    assert main([*_one_item(tmp_path), "--resume", str(tmp_path / "missing")]) == 1
    assert "run.json and results.jsonl" in capsys.readouterr().err


def test_parallel_run_overlaps_requests_and_keeps_item_order(tmp_path, monkeypatch):
    dataset = tmp_path / "many.json"
    ids = [f"item-{n}" for n in range(6)]
    _written = dataset.write_text(json.dumps([{"id": i, "raw_transcript": "Mira tested v2."} for i in ids]))
    # Every wave of three must be in flight together, or the barrier breaks and the requests fail.
    barrier = threading.Barrier(3)
    def chat(request):
        _index = barrier.wait(timeout=10)
        return _reply("Mira tested v2.")
    _bodies = _serve(monkeypatch, chat)
    args = ["llm", "--set", str(dataset), "--backend", "openai", "--tasks", "cleanup,summarize",
            "--out-dir", str(tmp_path / "out"), "--label", "x", "--concurrency", "3"]
    assert main(args) == 0
    directory, = (tmp_path / "out").iterdir()
    records = [json.loads(line) for line in (directory / "results.jsonl").read_text().splitlines()]
    assert [(r["item_id"], r["task"]) for r in records] == [(i, t) for i in ids for t in ("cleanup", "summarize")]
    assert json.loads((directory / "run.json").read_text())["concurrency"] == 3


@pytest.mark.parametrize("extra", [["--concurrency", "0"], ["--concurrency", "2", "--backend", "runpod"]])
def test_concurrency_is_validated(tmp_path, monkeypatch, extra):
    bodies = _serve(monkeypatch, lambda request: _reply("x"))
    assert main([*_one_item(tmp_path), *extra]) == 1
    assert not bodies


def test_prompt_json_mode_retries_within_a_run_and_is_part_of_the_resume_settings(tmp_path, monkeypatch, capsys):
    answers = ["{}", json.dumps({"unsupported_claims": []})]
    bodies = _serve(monkeypatch, lambda request: _reply(answers[min(len(bodies), 2) - 1]))
    dataset = tmp_path / "one.json"
    _written = dataset.write_text(json.dumps({"id": "one", "raw_transcript": "Mira tested v2.", "reference_cleaned": "Mira tested v2."}))
    args = ["llm", "--set", str(dataset), "--backend", "openai", "--tasks", "review", "--label", "x", "--out-dir", str(tmp_path / "out")]
    assert main([*args, "--json-mode", "prompt"]) == 0
    directory, = (tmp_path / "out").iterdir()
    record = json.loads((directory / "results.jsonl").read_text())
    assert record["performance"]["attempts"] == 2 and record["metrics"]["schema_valid"]
    assert len(bodies) == 2 and all("response_format" not in body for body in bodies)
    assert main([*args, "--resume", str(directory)]) == 1
    assert "json_mode" in capsys.readouterr().err

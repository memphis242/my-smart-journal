import json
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
    ("min_p", 2.0, "--min-p"), ("repeat_penalty", 0.0, "--repeat-penalty"), ("presence_penalty", float("inf"), "--presence-penalty")])
def test_sampling_flags_are_range_checked_and_named(flag, value, bad):
    import argparse
    from msj_bench.run import validated_sampling
    with pytest.raises(BenchmarkError, match=bad):
        validated_sampling(argparse.Namespace(**{flag: value}))
    ok = validated_sampling(argparse.Namespace(temperature=1.0, top_p=1.0, top_k=0, min_p=0.0, repeat_penalty=1.1))
    assert ok == {"temperature": 1.0, "top_p": 1.0, "top_k": 0, "min_p": 0.0, "repeat_penalty": 1.1}

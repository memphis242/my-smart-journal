"""Complete offline Ask runs through HTTP transports, including failure and interrupt persistence."""

import json
from pathlib import Path
import threading
from typing import Any

import httpx
import pytest

from ask_helpers import MINI, WordEncoder, mini_world
from ask_fixture_checks import ReplayBackend
from msj_bench.ask_embed import EMBEDDING_MODEL, EMBEDDING_REVISION
from msj_bench.ask_metrics import ASK_METRICS_VERSION, score_case, seen_and_read
from msj_bench.ask_run import read_run
from msj_bench.ask_index_file import ASK_INDEX_VERSION
from msj_bench.config import load_config
from msj_bench.run import main, parser
from msj_bench.runpod_client import BenchmarkError


def cli_args(tmp_path: Path) -> list[str]:
    return ["ask", "--set", str(MINI), "--backend", "openai", "--label", "fiction", "--out-dir", str(tmp_path / "out")]


def install_server(monkeypatch: Any, handler: Any) -> None:
    real_client = httpx.Client
    monkeypatch.setattr(
        "msj_bench.ask_run.httpx.Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs)
    )


def wire(generation: Any) -> dict[str, Any]:
    return {
        "model": "local",
        "choices": [
            {
                "message": {
                    "content": generation.text if generation.text else None,
                    "tool_calls": [
                        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                        for c in generation.tool_calls
                    ],
                },
                "finish_reason": generation.finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }


@pytest.mark.parametrize("backend_name", ["openai", "runpod"])
def test_entire_mini_run_files_permissions_metadata_scores_and_rescoring(
    tmp_path: Path, monkeypatch: Any, backend_name: str, capsys: Any
) -> None:
    world = mini_world()
    replies = iter(g for case in world.cases for g in ReplayBackend(case).replies)
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "fake-Q8.gguf"}]})
        if request.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 25000}})
        body = json.loads(request.content)
        bodies.append(body)
        output = wire(next(replies))
        return httpx.Response(
            200,
            json={"id": "job", "status": "COMPLETED", "output": output, "delayTime": 100, "executionTime": 200}
            if backend_name == "runpod"
            else output,
        )

    install_server(monkeypatch, handler)
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-private-key")
    args = [
        *cli_args(tmp_path),
        "--backend",
        backend_name,
        "--max-tokens",
        "1200",
        "--max-steps",
        "2",
        "--series",
        "fiction-series",
        "--worlds",
        "mini",
        "--temperature",
        "0.5",
        "--top-k",
        "64",
        "--reasoning-effort",
        "low",
        "--expect-model",
        "fake-Q8" if backend_name == "openai" else "local",
    ]
    assert main(args) == 0
    (directory,) = (tmp_path / "out").iterdir()
    assert {p.name for p in directory.iterdir()} == {"run.json", "results.jsonl", "summary.json", "summary.md"}
    assert directory.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in directory.iterdir())
    metadata, records = read_run(directory)
    assert metadata["kind"] == "ask" and metadata["series"] == "fiction-series" and len(metadata["case_ids"]) == 6
    assert metadata["max_steps"] == 2 and metadata["max_tokens"] == 1200
    assert metadata["ask_metrics_version"] == ASK_METRICS_VERSION
    assert metadata["ask_index_version"] == ASK_INDEX_VERSION
    assert metadata["embedding_model"] == EMBEDDING_MODEL and metadata["embedding_revision"] == EMBEDDING_REVISION
    assert all(len(metadata[k]) == 64 for k in ("set_fingerprint", "prompt_sha256", "schema_sha256", "config_sha256"))
    assert len(records) == 6 and all(r["status"] == "ok" and r["score"] == 1 for r in records)
    for record, case in zip(records, world.cases, strict=True):
        assert record["case_fingerprint"] == case.fingerprint and score_case(world, case, record) == 1
        assert record["messages"][0]["role"] == "system"
    assert seen_and_read(records[2]["turns"])[1]
    summary = json.loads((directory / "summary.json").read_text())
    assert summary["overall"] == 1 and summary["cases_ok"] == summary["cases_total"] == 6
    assert summary["performance"]["model_calls"] == len(bodies)
    assert summary["performance"]["prompt_tokens"] == 100 * len(bodies)
    cost = summary["performance"]["estimated_cost_usd"]
    if backend_name == "runpod":
        assert cost == pytest.approx(0.3 * 0.58 / 3600 * len(bodies))
    else:
        assert cost is None
    markdown = (directory / "summary.md").read_text()
    assert all(
        label in markdown
        for label in (
            "Overall",
            "category: recall",
            "difficulty: tricky",
            "world: mini",
            "evidence primary",
            "search_unneeded",
            "estimated_cost_usd",
        )
    )
    assert "fake-private-key" not in "".join(p.read_text() for p in directory.iterdir())
    body = bodies[0]["input"]["openai_input"] if backend_name == "runpod" else bodies[0]
    assert body["max_tokens"] == 1200 and len(body["tools"]) == 4
    assert (body if backend_name == "openai" else body["extra_body"])["top_k"] == 64
    assert metadata["thinking_allowed"] and metadata["reasoning_effort"] == "low"
    if backend_name == "openai":
        assert "24000 prompt + 1200" in capsys.readouterr().err


def test_case_errors_continue_and_not_run_turns_are_preserved(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    world = mini_world()
    case = next(c for c in world.cases if c.category == "recall")
    replies = iter(ReplayBackend(case).replies)
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.method == "GET":
            return httpx.Response(404)
        posts += 1
        if posts == 1:
            return httpx.Response(500, json={"message": "PRIVATE ECHOED NOTES"})
        return httpx.Response(200, json=wire(next(replies)))

    install_server(monkeypatch, handler)
    assert main([*cli_args(tmp_path), "--categories", "conversation,recall"]) == 1
    (directory,) = (tmp_path / "out").iterdir()
    metadata, records = read_run(directory)
    assert [r["status"] for r in records] == ["error", "ok"]
    assert [t["status"] for t in records[0]["turns"]] == ["error", "not_run"]
    assert records[0]["score"] == 0 and records[1]["score"] == 1
    assert "PRIVATE" not in capsys.readouterr().err
    assert "PRIVATE" not in records[0]["turns"][0]["error"]


def test_interrupt_keeps_partial_case_and_summary(tmp_path: Path, monkeypatch: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)
        raise KeyboardInterrupt

    install_server(monkeypatch, handler)
    assert main(cli_args(tmp_path)) == 130
    (directory,) = (tmp_path / "out").iterdir()
    _, records = read_run(directory)
    assert len(records) == 1 and records[0]["interrupted"]
    assert json.loads((directory / "summary.json").read_text())["interrupted"]


@pytest.mark.parametrize(
    "flags,expected",
    [
        (["--limit", "0"], "--limit"),
        (["--max-steps", "0"], "--max-steps"),
        (["--max-tokens", "0"], "--max-tokens"),
        (["--worlds", "missing"], "--worlds"),
        (["--categories", "unknown"], "--categories"),
        (["--cases", "missing"], "--cases"),
        (["--worlds", "mini,mini"], "--worlds"),
        (["--worlds", ""], "--worlds"),
        (["--temperature", "nan"], "--temperature"),
        (["--backend", "runpod", "--stream"], "--stream"),
        (["--concurrency", "0"], "--concurrency"),
        (["--backend", "runpod", "--concurrency", "2"], "--concurrency"),
        (["--backend", "anthropic", "--model", "claude-test"], "--reasoning-effort"),
        (["--resume", "/nonexistent/run"], "Cannot resume"),
    ],
)
def test_cli_validation_happens_before_http(
    tmp_path: Path, monkeypatch: Any, capsys: Any, flags: list[str], expected: str
) -> None:
    def no_http(**kwargs: Any) -> None:
        pytest.fail("Invalid options must not create an HTTP client")

    monkeypatch.setattr("msj_bench.ask_run.httpx.Client", no_http)
    assert main([*cli_args(tmp_path), *flags]) == 1
    assert expected in capsys.readouterr().err and not (tmp_path / "out").exists()


def test_filters_and_limit_and_ask_config_defaults(tmp_path: Path, monkeypatch: Any) -> None:
    config = tmp_path / "config.toml"
    config.write_text("[ask]\nmax_tokens = 345\nmax_steps = 1\n")
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Unknown."}, "finish_reason": "stop"}]})

    install_server(monkeypatch, handler)
    assert (
        main([*cli_args(tmp_path), "--config", str(config), "--cases", "mn-rec-p-01,mn-qry-t-01", "--limit", "1"]) == 1
    )
    (directory,) = (tmp_path / "out").iterdir()
    metadata, records = read_run(directory)
    assert metadata["max_steps"] == 1 and metadata["max_tokens"] == 345
    assert metadata["case_ids"] == ["mn-qry-t-01"] and len(records) == 1 and bodies[0]["max_tokens"] == 345


@pytest.mark.parametrize("table", ["[ask]\nmax_tokens = true", "[ask]\nmax_steps = 0", "ask = 7"])
def test_ask_config_validation(tmp_path: Path, table: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(table)
    with pytest.raises(BenchmarkError):
        load_config(path)


def test_ask_defaults_empty_builtin_help_and_read_run_validation(tmp_path: Path) -> None:
    assert parser().parse_args(["ask", "--label", "x"]).dataset == "ask-suite"
    assert parser().parse_args(["llm", "--set", "synthetic", "--label", "x"]).max_tokens is None
    with pytest.raises(BenchmarkError, match="Cannot read"):
        read_run(tmp_path)
    (tmp_path / "run.json").write_text('{"kind":"llm"}')
    (tmp_path / "results.jsonl").write_text("")
    with pytest.raises(BenchmarkError, match="kind"):
        read_run(tmp_path)
    (tmp_path / "run.json").write_text('{"kind":"ask"}')
    (tmp_path / "results.jsonl").write_text("{}")
    with pytest.raises(BenchmarkError, match="case_id"):
        read_run(tmp_path)
    for command in ("ask", "llm", "stt", "report"):
        with pytest.raises(SystemExit) as caught:
            parser().parse_args([command, "--help"])
        assert caught.value.code == 0


def by_question(fail: frozenset[str] = frozenset()) -> Any:
    """A server that answers any case at any time, from the conversation alone; `fail` names questions that get HTTP 500."""
    script = {}
    for case in mini_world().cases:
        replies = iter(ReplayBackend(case).replies)
        done = 0
        for turn in case.turns:
            script[case.turns[0].user, done] = next(replies)
            while script[case.turns[0].user, done].tool_calls:
                done += 1
                script[case.turns[0].user, done] = next(replies)
            done += 1

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)
        messages = json.loads(request.content)["messages"]
        question = next(m["content"] for m in messages if m["role"] == "user")
        if question in fail:
            return httpx.Response(500, json={})
        return httpx.Response(200, json=wire(script[question, sum(m["role"] == "assistant" for m in messages)]))

    return handler


def test_parallel_cases_overlap_and_are_stored_in_set_order(tmp_path: Path, monkeypatch: Any) -> None:
    answer = by_question()
    together = threading.Barrier(3, timeout=20)
    first = threading.local()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and not getattr(first, "met", False):
            first.met = True
            together.wait()  # passes only when three cases are in flight
        return answer(request)

    install_server(monkeypatch, handler)
    assert main([*cli_args(tmp_path), "--concurrency", "3"]) == 0
    (directory,) = (tmp_path / "out").iterdir()
    metadata, records = read_run(directory)
    assert [r["case_id"] for r in records] == metadata["case_ids"] and metadata["concurrency"] == 3
    assert all(r["score"] == 1 for r in records)
    assert (directory / "results.jsonl").stat().st_mode & 0o777 == 0o600


def test_resume_reruns_only_failed_and_missing_cases(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    cases = mini_world().cases
    install_server(monkeypatch, by_question(frozenset({cases[1].turns[0].user})))
    assert main(cli_args(tmp_path)) == 1
    (directory,) = (tmp_path / "out").iterdir()
    results = directory / "results.jsonl"
    lines = results.read_text().splitlines(keepends=True)
    results.write_text("".join(lines[:-1]) + lines[-1][:50])  # the last case was cut off while being written

    asked = set()
    answer = by_question()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            asked.add(next(m["content"] for m in json.loads(request.content)["messages"] if m["role"] == "user"))
        return answer(request)

    monkeypatch.undo()
    install_server(monkeypatch, handler)
    monkeypatch.setattr("msj_bench.ask_embed.default_encoder", WordEncoder)
    resume = [*cli_args(tmp_path), "--resume", str(directory), "--concurrency", "2"]
    assert main([*resume, "--max-steps", "3"]) == 1
    assert "max_steps" in capsys.readouterr().err and not asked
    assert main(resume) == 0
    assert asked == {cases[1].turns[0].user, cases[-1].turns[0].user}
    metadata, records = read_run(directory)
    assert [r["case_id"] for r in records] == metadata["case_ids"] and all(r["score"] == 1 for r in records)
    assert len(metadata["resumed_at"]) == 1 and list((tmp_path / "out").iterdir()) == [directory]


def test_interrupt_of_a_parallel_run_leaves_a_resumable_run(tmp_path: Path, monkeypatch: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)
        return httpx.Response(500, json={})

    def interrupted(futures: Any) -> Any:
        raise KeyboardInterrupt

    install_server(monkeypatch, handler)
    monkeypatch.setattr("msj_bench.ask_run.as_completed", interrupted)
    assert main([*cli_args(tmp_path), "--concurrency", "2"]) == 130
    (directory,) = (tmp_path / "out").iterdir()
    assert json.loads((directory / "summary.json").read_text())["interrupted"]
    monkeypatch.undo()
    install_server(monkeypatch, by_question())
    monkeypatch.setattr("msj_bench.ask_embed.default_encoder", WordEncoder)
    assert main([*cli_args(tmp_path), "--resume", str(directory)]) == 0
    assert len(read_run(directory)[1]) == len(mini_world().cases)


def test_a_run_without_any_tool_call_is_an_error(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)
        return httpx.Response(200, json={"choices": [{"message": {"content": "<tool_call>"}, "finish_reason": "stop"}]})

    install_server(monkeypatch, handler)
    assert main([*cli_args(tmp_path), "--categories", "recall"]) == 1
    assert "never called a tool" in capsys.readouterr().err

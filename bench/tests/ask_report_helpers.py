"""Scripted Ask runs and a local Messages client for comparison tests."""

from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any

from ask_fixture_checks import ReplayBackend
from ask_helpers import MINI, ScriptedBackend, mini_world, reply
from msj_bench.ask_agent import run_case
from msj_bench.ask_data import Case, load_set
from msj_bench.ask_judge import JUDGE_MODEL
from msj_bench.ask_metrics import ASK_METRICS_VERSION
from msj_bench.ask_index_file import ASK_INDEX_VERSION
from msj_bench.report import write_json
from msj_bench.runpod_client import BenchmarkError


def no_client() -> Any:
    raise AssertionError("No client may be built for this report")


def judge_reply(payload: Any, *, model: str = JUDGE_MODEL, stop: str = "end_turn") -> Any:
    return SimpleNamespace(
        id="msg-fiction", model=model, stop_reason=stop,
        content=[SimpleNamespace(type="text", text=json.dumps(payload))],
        usage=SimpleNamespace(input_tokens=100, cache_creation_input_tokens=200,
                              cache_read_input_tokens=10, output_tokens=30),
    )


class FakeClient:
    def __init__(self, response: Callable[[Mapping[str, Any]], Any] | Sequence[Any]) -> None:
        self.calls: list[Mapping[str, Any]] = []
        self.response = response
        self.lock = threading.Lock()

    @property
    def messages(self) -> "FakeClient":
        return self

    def create(self, **request: Any) -> Any:
        with self.lock:
            self.calls.append(request)
            index = len(self.calls) - 1
        if callable(self.response):
            return self.response(request)
        return self.response[index]


def rubric_reply(request: Mapping[str, Any]) -> Any:
    text = "\n".join(block["text"] for block in request["messages"][0]["content"])
    rubric = text.split("<rubric>\n", 1)[1].split("\n</rubric>", 1)[0].splitlines()
    return judge_reply({"items": [{"index": i, "quote": "", "reason": "Fictional reference answer", "holds": True}
                                  for i in range(1, len(rubric) + 1)], "unsupported": []})


def make_run(directory: Path, series: str, *, careless: bool = False, failed: bool = False,
             cases: Sequence[Case] | None = None, dataset: str | None = None) -> Path:
    world = mini_world()
    selected = list(world.cases if cases is None else cases)
    directory.mkdir(parents=True)
    records = []
    for case in selected:
        if failed:
            backend = ScriptedBackend(BenchmarkError("fictional backend failure"))
        elif careless:
            backend = ReplayBackend(case, "careless") if case.turns[0].careless_answer else ScriptedBackend(
                *(reply("I do not know.") for _ in case.turns))
        else:
            backend = ReplayBackend(case)
        records.append(run_case(backend, world, case))
    metadata = {
        "kind": "ask", "run_id": directory.name, "label": series, "series": series,
        "dataset": dataset or str(MINI), "case_ids": [c.id for c in selected], "requested_model": "fiction-model",
        "max_steps": 12, "max_tokens": 2048, "sampling": {"temperature": 0}, "thinking_allowed": False,
        "reasoning_effort": None, "ask_index_version": ASK_INDEX_VERSION, "ask_metrics_version": ASK_METRICS_VERSION,
        "metrics_version": 1, "prompt_sha256": "prompt-v1", "schema_sha256": "schema-v1",
    }
    write_json(directory / "run.json", metadata)
    (directory / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    return directory


def judgeable_mini(monkeypatch: Any) -> None:
    """Resolve the built-in name to the mini fixtures; leave the production allowlist untouched."""
    original = load_set
    monkeypatch.setattr("msj_bench.ask_report.load_set", lambda name: original(MINI if name == "ask-suite" else name))

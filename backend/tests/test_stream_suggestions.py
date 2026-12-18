"""Behavior of optional stream suggestions."""

import pytest

from msj.config import Settings, TaskRoute
from msj.providers import Generation
from msj.stream_suggestions import SuggestionError, SuggestionService


def test_cache_is_scoped_to_input_and_fresh_bypasses_it(monkeypatch):
    settings = Settings(tasks={"compile": TaskRoute(provider="openai")})
    calls = []

    def generate(*args, **kwargs):
        calls.append((args, kwargs))
        return Generation('{"questions":["What changed?"],"risks":[]}', "fake")

    monkeypatch.setattr("msj.stream_suggestions.InferenceProvider.generate", generate)
    service = SuggestionService()
    assert service.generate({"title": "one"}, "2026-01-01", False, settings)["cached"] is False
    assert service.generate({"title": "one"}, "2026-01-01", False, settings)["cached"] is True
    assert service.generate({"title": "one"}, "2026-01-01", True, settings)["cached"] is False
    assert service.generate({"title": "two"}, "2026-01-01", False, settings)["cached"] is False
    assert len(calls) == 3


def test_invalid_output_is_not_cached(monkeypatch):
    settings = Settings(tasks={"compile": TaskRoute(provider="openai")})
    outputs = iter(
        [
            Generation('{"questions":[""],"risks":[]}', "fake"),
            Generation('{"questions":[],"risks":[]}', "fake"),
        ]
    )
    monkeypatch.setattr(
        "msj.stream_suggestions.InferenceProvider.generate", lambda *args, **kwargs: next(outputs)
    )
    service = SuggestionService()
    with pytest.raises(SuggestionError):
        service.generate({}, "2026-01-01", False, settings)
    assert service.generate({}, "2026-01-01", False, settings)["cached"] is False


def test_real_provider_receives_suggestion_schema_and_cache_bypass(monkeypatch):
    import json

    import httpx

    from msj.providers import InferenceProvider

    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        schema = body["response_format"]["json_schema"]["schema"]
        assert set(schema["properties"]) == {"questions", "risks"}
        return httpx.Response(
            200,
            json={
                "model": "fake",
                "choices": [
                    {
                        "message": {"content": '{"questions":["What changed?"],"risks":[]}'},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    original_init = InferenceProvider.__init__

    def init(self, settings, http, *, stop=None):
        original_init(
            self, settings, http, stop=stop, openai_transport=httpx.MockTransport(handler)
        )

    monkeypatch.setattr(InferenceProvider, "__init__", init)
    settings = Settings(tasks={"compile": TaskRoute(provider="openai")})
    service = SuggestionService()
    assert not service.generate({}, "2026-01-01", False, settings)["cached"]
    assert service.generate({}, "2026-01-01", False, settings)["cached"]
    assert not service.generate({}, "2026-01-01", True, settings)["cached"]
    assert len(requests) == 2


def test_cancelled_response_is_not_cached(monkeypatch):
    import threading

    from msj.shutdown import ShutdownRequested

    stop = threading.Event()
    settings = Settings(tasks={"compile": TaskRoute(provider="openai")})
    service = SuggestionService()

    def generate(*args, **kwargs):
        stop.set()
        return Generation('{"questions":[],"risks":[]}', "fake")

    monkeypatch.setattr("msj.stream_suggestions.InferenceProvider.generate", generate)
    with pytest.raises(ShutdownRequested):
        service.generate({}, "2026-01-01", False, settings, stop)
    stop.clear()
    monkeypatch.setattr(
        "msj.stream_suggestions.InferenceProvider.generate",
        lambda *a, **k: Generation('{"questions":[],"risks":[]}', "fake"),
    )
    assert not service.generate({}, "2026-01-01", False, settings, stop)["cached"]

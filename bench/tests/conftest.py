"""All tests use HTTP MockTransport; a real socket connection is a test error."""

from pathlib import Path
import socket

import pytest

from msj_bench.ask_embed import default_encoder as REAL_ENCODER
from msj_bench.runpod_client import BenchmarkError

BUILD = Path("/workspace/build/my-smart-journal-phase0")


def pytest_configure(config):
    if config.option.basetemp is None and not hasattr(config, "workerinput"):
        config.option.basetemp = str(BUILD / "pytest-tmp")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject_connection(*args, **kwargs):
        raise AssertionError("Tests must not make live network connections")
    monkeypatch.setattr(socket.socket, "connect", reject_connection)
    # Even orchestration tests must never load the worktree's private .env.
    monkeypatch.setattr("msj_bench.run.load_dotenv", lambda *args, **kwargs: False)


@pytest.fixture(autouse=True)
def word_encoder(monkeypatch):
    """The Ask index runs on a model-free encoder; `embedding_model` puts the real one back."""
    from ask_helpers import WordEncoder

    encoder = WordEncoder()
    monkeypatch.setattr("msj_bench.ask_embed.default_encoder", lambda: encoder)


@pytest.fixture
def embedding_model(word_encoder, monkeypatch):
    """The real embedding model, one per test process; it is read from the local cache, never downloaded."""
    try:
        encoder = REAL_ENCODER()
    except BenchmarkError as exc:
        pytest.skip(str(exc))
    monkeypatch.setattr("msj_bench.ask_embed.default_encoder", lambda: encoder)
    return encoder


@pytest.fixture
def empty_extraction():
    return {"projects": [], "skills_technologies": [], "accomplishments": [],
            "people_roles": [], "tags": []}

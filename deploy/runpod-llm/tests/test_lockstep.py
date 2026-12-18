"""The model the CD deploys must be the model the production backend expects."""

from pathlib import Path
import tomllib

import endpoint

PRODUCTION_CONFIG = Path(endpoint.__file__).resolve().parent.parent / "config.production.toml"
LLM_TASKS = ("cleanup", "review", "summarize", "extract", "compile")


def test_endpoint_model_matches_backend_expect_model() -> None:
    backend = tomllib.loads(PRODUCTION_CONFIG.read_text(encoding="utf-8"))["tasks"]
    deployed = endpoint.expected_model(endpoint.load(endpoint.DEFAULT_CONFIG), "production")
    mismatched = {task: backend[task]["expect_model"] for task in LLM_TASKS if backend[task]["expect_model"] != deployed}
    assert not mismatched, (
        f"deploy/runpod-llm/endpoint.toml deploys {deployed!r} but deploy/config.production.toml expects "
        f"{mismatched}; change both together (see deploy/runpod-llm/README.md, 'Changing the model')"
    )

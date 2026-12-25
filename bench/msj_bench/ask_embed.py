"""The embedding model behind `search_notes`, set up the way the journal backend sets up its semantic tier."""

from collections.abc import Sequence
from functools import lru_cache
import threading
from typing import Any, Final, Protocol

from .runpod_client import BenchmarkError

# The backend's defaults (backend/src/msj/config.py, EmbeddingSettings, and embedding.py).
EMBEDDING_MODEL: Final = "BAAI/bge-small-en-v1.5"
EMBEDDING_REVISION: Final = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
QUERY_PREFIX: Final = "Represent this sentence for searching relevant passages: "
CHUNK_TOKENS: Final = 256
CHUNK_OVERLAP: Final = 32
assert 0 <= CHUNK_OVERLAP < CHUNK_TOKENS

INSTALL_HINT: Final = "python -m pip install -r bench/requirements-ask.txt"
DOWNLOAD_HINT: Final = "python -m msj_bench ask-embedding-download"

type Vector = tuple[float, ...]


class Encoder(Protocol):
    """Turns text into vectors of length 1, so that a dot product is the cosine similarity."""

    def chunks(self, text: str) -> tuple[str, ...]: ...

    def passages(self, texts: Sequence[str]) -> list[Vector]: ...

    def query(self, text: str) -> Vector: ...


def _load(*, local_only: bool) -> Any:
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError:
        raise BenchmarkError(f"The Ask search index needs sentence-transformers; run `{INSTALL_HINT}`") from None
    try:
        return SentenceTransformer(
            EMBEDDING_MODEL, device="cpu", revision=EMBEDDING_REVISION, local_files_only=local_only
        )
    except (OSError, ValueError) as exc:
        action = (
            f"it is not in the local Hugging Face cache; run `{DOWNLOAD_HINT}`"
            if local_only
            else "check the network connection and free disk space"
        )
        raise BenchmarkError(
            f"Cannot load the embedding model {EMBEDDING_MODEL} ({type(exc).__name__}): {action}"
        ) from None


def download() -> None:
    """Fetch the pinned model into the local Hugging Face cache; every other use is offline."""
    _load(local_only=False)


class BgeEncoder:
    """The pinned model on the CPU. Results are kept by text, so indexing a world again costs nothing.

    Cases that run at the same time share it; the lock keeps the model and its tokenizer to one of them at a time.
    """

    def __init__(self) -> None:
        self._model: Final = _load(local_only=True)
        self._lock: Final = threading.Lock()
        self._vectors: Final[dict[str, Vector]] = {}
        self._chunks: Final[dict[str, tuple[str, ...]]] = {}

    def chunks(self, text: str) -> tuple[str, ...]:
        """Token windows that cover the text, each short enough for the model to see all of it."""
        with self._lock:
            if text not in self._chunks:
                tokenizer = self._model.tokenizer
                ids = tokenizer.encode(text, add_special_tokens=False, verbose=False)
                starts = range(0, max(len(ids) - CHUNK_OVERLAP, 1), CHUNK_TOKENS - CHUNK_OVERLAP)
                self._chunks[text] = tuple(tokenizer.decode(ids[i : i + CHUNK_TOKENS]).strip() for i in starts)
            return self._chunks[text]

    def passages(self, texts: Sequence[str]) -> list[Vector]:
        with self._lock:
            missing = [text for text in dict.fromkeys(texts) if text not in self._vectors]
            if missing:
                values = self._model.encode(missing, batch_size=16, normalize_embeddings=True, show_progress_bar=False)
                self._vectors.update((t, tuple(map(float, v))) for t, v in zip(missing, values, strict=True))
            return [self._vectors[text] for text in texts]

    def query(self, text: str) -> Vector:
        return self.passages([QUERY_PREFIX + text])[0]


@lru_cache(maxsize=1)
def default_encoder() -> Encoder:
    """The one encoder of this process; loading the model takes seconds and several hundred megabytes."""
    return BgeEncoder()

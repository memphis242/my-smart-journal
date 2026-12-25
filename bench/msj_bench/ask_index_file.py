"""The stored vectors of a world's search index: committed next to the notes, and refused when they do not match them.

`index.json` names everything the vectors depend on; `index.f32` holds them as little-endian 32-bit floats, one row per
owner, exactly as the embedding model returned them.
"""

from array import array
from collections.abc import Iterable, Sequence
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Final

from .ask_data import World, fingerprint
from .ask_embed import CHUNK_OVERLAP, CHUNK_TOKENS, EMBEDDING_MODEL, EMBEDDING_REVISION, QUERY_PREFIX, Encoder, Vector
from .runpod_client import BenchmarkError

# How notes become rows: see `index_rows`. Raise it when that, or the ranking in `AskIndex`, changes.
ASK_INDEX_VERSION: Final = 2
FLOAT_BYTES: Final = 4
REBUILD_HINT: Final = "python -m msj_bench ask-index"

type Row = tuple[str, Vector]


def index_rows(world: World, encoder: Encoder) -> tuple[Row, ...]:
    """One row per note for its title and summary, and one per chunk and gist of each passage."""
    owners: list[str] = []
    texts: list[str] = []
    for note in world.notes:
        owners.append(note.id)
        texts.append(f"{note.title}\n{note.summary}")
        for part in note.parts:
            pieces = [*encoder.chunks(part.text), *([part.gist] if part.gist else [])]
            owners.extend([part.id] * len(pieces))
            texts.extend(pieces)
    return tuple(zip(owners, encoder.passages(texts), strict=True))


def index_inputs(world: World) -> dict[str, Any]:
    """Everything the stored vectors depend on."""
    return {
        "index_version": ASK_INDEX_VERSION,
        "embedding_model": EMBEDDING_MODEL,
        "embedding_revision": EMBEDDING_REVISION,
        "query_prefix": QUERY_PREFIX,
        "chunk_tokens": CHUNK_TOKENS,
        "chunk_overlap": CHUNK_OVERLAP,
        "notes_sha256": fingerprint(
            [[n.id, n.title, n.summary, [[p.id, p.text, p.gist] for p in n.parts]] for n in world.notes]
        ),
    }


def paths(world: World) -> tuple[Path, Path]:
    return world.path / "index.json", world.path / "index.f32"


def is_stored(world: World) -> bool:
    return any(path.exists() for path in paths(world))


def _swapped(values: array[float]) -> array[float]:
    if sys.byteorder == "big":
        values.byteswap()
    return values


def write_index(world: World, rows: Sequence[Row]) -> None:
    assert rows and len({len(vector) for _, vector in rows}) == 1, "a world has notes, and a model has one vector size"
    manifest, vectors = paths(world)
    data = _swapped(array("f", (value for _, vector in rows for value in vector))).tobytes()
    _bytes = vectors.write_bytes(data)
    content = {
        **index_inputs(world),
        "vectors_sha256": hashlib.sha256(data).hexdigest(),
        "dimensions": len(rows[0][1]),
        "owners": [owner for owner, _ in rows],
    }
    _chars = manifest.write_text(json.dumps(content, indent=1) + "\n", encoding="utf-8")


def read_index(world: World) -> tuple[tuple[Row, ...], str]:
    """The stored rows and the hash of their vectors; an error when notes, model or settings have changed since."""
    manifest, vectors = paths(world)
    try:
        content = json.loads(manifest.read_text(encoding="utf-8"))
        data = vectors.read_bytes()
        stored = {key: content[key] for key in index_inputs(world)}
        size, owners, digest = content["dimensions"], content["owners"], content["vectors_sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        raise BenchmarkError(
            f"World {world.id}: index.json or index.f32 is missing or unreadable; run `{REBUILD_HINT}`"
        ) from None
    changed = [key for key, value in index_inputs(world).items() if stored[key] != value]
    if changed:
        raise BenchmarkError(
            f"World {world.id}: the stored search index is out of date ({', '.join(changed)}); run `{REBUILD_HINT}`"
        )
    if hashlib.sha256(data).hexdigest() != digest or len(data) != len(owners) * size * FLOAT_BYTES:
        raise BenchmarkError(f"World {world.id}: index.f32 does not match index.json; run `{REBUILD_HINT}`")
    values = array("f")
    values.frombytes(data)
    flat = _swapped(values).tolist()
    return tuple((owner, tuple(flat[i * size : (i + 1) * size])) for i, owner in enumerate(owners)), digest


def rebuild(worlds: Iterable[World], encoder: Encoder) -> None:
    """Write the index of every world whose stored one is missing or does not match."""
    for world in worlds:
        try:
            rows, _digest = read_index(world)
            state = "up to date"
        except BenchmarkError:
            rows = index_rows(world, encoder)
            write_index(world, rows)
            state = "written"
        print(f"{world.id}: {len(rows)} vectors, {state}", flush=True)

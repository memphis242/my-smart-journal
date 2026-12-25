"""Ask fixture structure, index behavior, and deterministic tool sessions."""

from dataclasses import FrozenInstanceError, replace
import json
import math
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from ask_helpers import MINI, MINI_WORLD, WordEncoder, mini_world
from msj_bench import ask_embed
from msj_bench.ask_data import World, load_case, load_set, load_world
from msj_bench.ask_index_file import index_rows, read_index, rebuild
from msj_bench.ask_tools import AskIndex, Toolbox
from msj_bench.datasets import BENCH_ROOT
from msj_bench.runpod_client import BenchmarkError


@pytest.fixture
def world() -> World:
    return mini_world()


def execute(box: Toolbox, name: str, **args: Any) -> dict[str, Any]:
    result = box.execute(name, json.dumps(args))
    assert not result.invalid
    return json.loads(result.text)


def test_load_order_passage_ids_frozen_and_fingerprints(tmp_path: Path, world: World) -> None:
    dataset = load_set(MINI)
    assert dataset.worlds[0].id == "mini"
    assert len(world.notes) == 10 and len(world.passages) == 12
    assert [n.id for n in world.notes] == sorted(world.notes_by_id)
    assert world.passages["mn-006.2"].number == 2
    with pytest.raises(FrozenInstanceError):
        world.id = "changed"  # type: ignore[misc]
    copy = tmp_path / "private"
    shutil.copytree(MINI, copy)
    assert load_set(copy).fingerprint == dataset.fingerprint
    path = copy / "worlds/mini/notes/mn-001.json"
    row = json.loads(path.read_text())
    path.write_text(json.dumps(row, indent=7, sort_keys=True))
    assert load_set(copy).fingerprint == dataset.fingerprint
    row["parts"][0]["text"] += " Extra fictional material."
    path.write_text(json.dumps(row))
    changed = load_set(copy)
    assert changed.fingerprint != dataset.fingerprint
    assert all(
        a.fingerprint != b.fingerprint for a, b in zip(dataset.worlds[0].cases, changed.worlds[0].cases, strict=True)
    )
    case_file = copy / "worlds/mini/cases/mn-rec-p-01.json"
    old = changed.worlds[0]
    row = json.loads(case_file.read_text())
    row["setting"] += " More documentation."
    case_file.write_text(json.dumps(row))
    new = load_set(copy).worlds[0]
    assert new.notes_fingerprint == old.notes_fingerprint
    assert sum(a.fingerprint != b.fingerprint for a, b in zip(old.cases, new.cases, strict=True)) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("user", None),
        ("max_calls", True),
        ("max_calls", 1.0),
        ("evidence", {}),
        ("key_facts", [4]),
        ("rubric", []),
        ("max_words", 0),
    ],
)
def test_loader_reports_file_field_without_private_values(tmp_path: Path, field: str, value: Any, world: World) -> None:
    case = world.cases[0]
    row = json.loads(case.path.read_text())
    row["turns"][0][field] = value
    row["turns"][0]["user"] = "PRIVATE USER CONTENT" if field != "user" else value
    path = tmp_path / "case.json"
    path.write_text(json.dumps(row))
    with pytest.raises(BenchmarkError) as caught:
        load_case(path, world.notes_fingerprint)
    assert "case.json" in str(caught.value) and field in str(caught.value)
    assert "PRIVATE" not in str(caught.value)


@pytest.mark.parametrize("content", ["{", "null", "[]", '{"id": NaN}', '{"id": "PRIVATE"}'])
def test_loader_rejects_bad_json_and_missing_structure(tmp_path: Path, content: str) -> None:
    path = tmp_path / "case.json"
    path.write_text(content)
    with pytest.raises(BenchmarkError) as caught:
        load_case(path, "hash")
    assert "case.json" in str(caught.value) and "PRIVATE" not in str(caught.value)


def test_loader_dates_time_duplicates_and_empty_directories(tmp_path: Path) -> None:
    copy = tmp_path / "mini"
    shutil.copytree(MINI_WORLD, copy)
    path = copy / "notes/mn-001.json"
    row = json.loads(path.read_text())
    for field, value in [("date", "2026-02-30"), ("time", "29:00")]:
        changed = {**row, field: value}
        path.write_text(json.dumps(changed))
        with pytest.raises(BenchmarkError, match=field):
            load_world(copy)
    path.write_text(json.dumps(row))
    (copy / "notes/duplicate.json").write_text(json.dumps(row))
    with pytest.raises(BenchmarkError, match="unique"):
        load_world(copy)
    with pytest.raises(BenchmarkError, match="no worlds"):
        load_set(tmp_path / "missing")


def test_loader_leaves_authoring_rules_to_checker(tmp_path: Path, world: World) -> None:
    row = json.loads(world.cases[0].path.read_text())
    row.update(category="private-category", difficulty="unusual", archetype="custom")
    path = tmp_path / "custom.json"
    path.write_text(json.dumps(row))
    assert load_case(path, world.notes_fingerprint).category == "private-category"


def test_search_rows_pages_and_fields(world: World) -> None:
    box = Toolbox(world)
    rows = execute(box, "search_notes", query="tracing the wiring traces")
    assert rows["results"][0]["note"] == "mn-007" and rows["total"] == len(world.notes) and rows["offset"] == 0
    page = execute(box, "search_notes", query="tracing the wiring traces", limit=1, offset=1)
    assert page["results"] == rows["results"][1:2] and page["total"] == rows["total"]
    scores = [row["score"] for row in rows["results"]]
    assert scores == sorted(scores, reverse=True)
    long = next(row for row in execute(box, "search_notes", query="ventilation")["results"] if row["note"] == "mn-006")
    assert long["part"].endswith("of 3") and "gist" in long
    assert "gist" not in rows["results"][0] and "also_matching" not in rows["results"][0]
    assert all("text" not in row for row in rows["results"])


def test_every_embedded_piece_can_find_its_note(world: World) -> None:
    note = world.notes[5]
    parts = tuple(
        replace(p, text=text, gist=gist)
        for p, text, gist in zip(note.parts, ("alpha", "bravo", "charlie"), ("delta", "echo", "foxtrot"), strict=True)
    )
    custom = replace(note, title="golf", summary="hotel", tags=("tagword",), parts=parts)
    index = AskIndex(replace(world, notes=(custom,)))
    for word, owner in (("alpha", 0), ("echo", 1), ("charlie", 2)):
        scores = index.scores(word)
        assert scores[parts[owner].id] == max(scores.values()) == pytest.approx(1)
        row = index.execute("search_notes", {"query": word})["results"][0]
        assert row["id"] == parts[owner].id and row["score"] == 1 and "also_matching" not in row
    assert index.scores("hotel")[note.id] == pytest.approx(2**-0.5, abs=1e-3)
    assert not any(index.scores("tagword").values())
    # A query that only the title and summary match ties the passages: the first one leads, the others are named.
    result = Toolbox(replace(world, notes=(custom,))).execute("search_notes", '{"query":"hotel"}')
    row = json.loads(result.text)["results"][0]
    assert row["id"] == parts[0].id and row["also_matching"] == [parts[1].id, parts[2].id]
    assert result.seen == (parts[0].id, note.id)


def test_search_stops_at_the_nearest_notes_and_breaks_ties_newest_first(world: World) -> None:
    note = world.notes[0]

    def clone(number: int, when: str, clock: str) -> Any:
        nid = f"mn-{number:03}"
        part = replace(note.parts[0], id=nid + ".1", note=nid, text="quartz")
        return replace(note, id=nid, date=when, time=clock, title="quartz", summary="", parts=(part,))

    tied = (
        clone(4, "2026-01-02", "10:00"),
        clone(3, "2026-01-02", "10:00"),
        clone(2, "2026-01-02", "09:00"),
        clone(1, "2026-01-01", "12:00"),
    )
    box = Toolbox(replace(world, notes=tied))
    for tool, args in (("search_notes", {"query": "quartz"}), ("find_text", {"text": "quartz"}), ("list_notes", {})):
        assert [r["note"] for r in execute(box, tool, **args)["results"]] == ["mn-003", "mn-004", "mn-002", "mn-001"]
    many = Toolbox(replace(world, notes=tuple(clone(i, "2026-01-02", "10:00") for i in range(1, 26))))
    assert execute(many, "search_notes", query="quartz")["total"] == 20
    assert not execute(many, "search_notes", query="quartz", offset=20)["results"]


def test_the_real_model_matches_meaning_and_covers_long_text(world: World, embedding_model: ask_embed.Encoder) -> None:
    text = " ".join(f"word{i}" for i in range(600)) + " the boiler was serviced"
    chunks = embedding_model.chunks(text)
    assert len(chunks) > 1 and chunks[0].startswith("word0") and chunks[-1].endswith("serviced")
    assert embedding_model.chunks("short text") == ("short text",)
    boiler, cake = embedding_model.passages(["The boiler was serviced on Monday.", "We baked a lemon cake."])
    query = embedding_model.query("who repaired the central heating?")
    assert math.sumprod(query, boiler) > math.sumprod(query, cake)
    assert math.sumprod(boiler, boiler) == pytest.approx(1)


def test_a_missing_embedding_model_names_the_command_that_fixes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    class Absent:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            assert kwargs["local_files_only"] and kwargs["revision"] == ask_embed.EMBEDDING_REVISION
            raise OSError("PRIVATE")

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=Absent))
    with pytest.raises(BenchmarkError, match="ask-embedding-download") as caught:
        ask_embed.BgeEncoder()
    assert "PRIVATE" not in str(caught.value)
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    with pytest.raises(BenchmarkError, match="requirements-ask.txt"):
        ask_embed.BgeEncoder()


@pytest.mark.parametrize(
    "tool,query", [("search_notes", {"query": "workshop"}), ("find_text", {"text": "the"}), ("list_notes", {})]
)
def test_filters_and_inclusive_dates(world: World, tool: str, query: dict[str, str]) -> None:
    rows = execute(Toolbox(world), tool, **query, date_from="2026-01-03", date_to="2026-01-03", kind="typed-note")
    assert rows["total"] == 1 and rows["results"][0]["note"] == "mn-001"
    assert execute(Toolbox(world), tool, **query, date_from="2026-12-01")["total"] == 0
    assert execute(Toolbox(world), tool, **query, kind="lecture")["total"] == 0


def test_list_order_default_limit_and_seen(world: World) -> None:
    box = Toolbox(world)
    output = box.execute("list_notes", "{}")
    rows = json.loads(output.text)
    assert len(rows["results"]) == 8 and rows["total"] == 10
    assert rows["results"][0]["note"] == "mn-010"
    assert output.seen == tuple(f"mn-{i:03}" for i in range(10, 2, -1)) and not output.read
    assert execute(box, "list_notes", order="oldest", limit=1)["results"][0]["note"] == "mn-001"


def test_read_neighbors_note_alias_metadata_and_seen(world: World) -> None:
    box = Toolbox(world)
    first = execute(box, "read_note", id="mn-006")
    assert first["id"] == "mn-006.1" and first["previous"] is None and first["next"] == "mn-006.2"
    middle = execute(box, "read_note", id="mn-006.2")
    assert middle["previous"] == "mn-006.1" and middle["next"] == "mn-006.3"
    last = execute(box, "read_note", id="mn-006.3")
    assert last["next"] is None and last["time"] == "14:30" and last["tags"] == ["air"]
    output = box.execute("read_note", '{"id":"mn-001"}')
    assert output.read == ("mn-001.1",)
    note = replace(world.notes[0], time=None)
    assert "time" not in execute(Toolbox(replace(world, notes=(note,))), "read_note", id=note.id)
    search = box.execute("search_notes", '{"query":"w25q128"}')
    assert search.seen[:2] == ("mn-005.1", "mn-005") and not search.read


def test_find_text_snippet_cuts_counts_whitespace_and_casefold(world: World) -> None:
    note = world.notes[0]
    body = "a" * 100 + "Straße  \n  SENSOR" + "z" * 200 + " Straße sensor"
    part = replace(note.parts[0], text=body)
    custom = replace(world, notes=(replace(note, title="title only", parts=(part,)),))
    box = Toolbox(custom)
    result = execute(box, "find_text", text="STRASSE sensor")["results"][0]
    assert result["matches"] == 2
    assert result["snippet"].startswith("…" + "a" * 80) and result["snippet"].endswith("z" * 120 + "…")
    assert "Straße  \n  SENSOR" in result["snippet"]
    assert execute(box, "find_text", text="title only")["results"][0]["snippet"] == "title only"
    assert execute(box, "find_text", text="not present")["total"] == 0


@pytest.mark.parametrize(
    "name,raw,expected",
    [
        ("bad", "{}", "Unknown tool"),
        ("list_notes", "[]", "JSON object"),
        ("list_notes", "null", "JSON object"),
        ("list_notes", "{", "valid JSON"),
        ("search_notes", "{}", "query"),
        ("read_note", "{}", "id"),
        ("list_notes", '{"extra":"PRIVATE"}', "Unknown argument"),
        ("search_notes", '{"query":5}', "query"),
        ("find_text", '{"text":"   "}', "empty"),
        ("search_notes", '{"query":" "}', "empty"),
        ("list_notes", '{"date_from":"2026-02-30"}', "date_from"),
        ("list_notes", '{"date_to":"2026-2-03"}', "date_to"),
        ("list_notes", '{"date_from":"2026-02-01","date_to":"2026-01-01"}', "on or before"),
        ("list_notes", '{"limit":true}', "limit"),
        ("list_notes", '{"limit":1.0}', "limit"),
        ("list_notes", '{"limit":21}', "limit"),
        ("list_notes", '{"limit":0}', "limit"),
        ("list_notes", '{"offset":-1}', "offset"),
        ("list_notes", '{"kind":"bad"}', "kind"),
        ("list_notes", '{"order":"bad"}', "order"),
        ("read_note", '{"id":42}', "id"),
        ("read_note", '{"id":"PRIVATE"}', "ab-012"),
        ("list_notes", '{"limit":NaN}', "limit"),
    ],
)
def test_invalid_tool_calls_are_safe_results(world: World, name: str, raw: str, expected: str) -> None:
    result = Toolbox(world).execute(name, raw)
    assert result.invalid and not result.faulted and not result.seen and not result.read
    assert expected in json.loads(result.text)["error"] and "PRIVATE" not in result.text


def test_fault_counters_include_invalid_calls_and_span_turns(world: World) -> None:
    case = next(c for c in world.cases if c.category == "tool-faults")
    box = Toolbox(world, case)
    first = box.execute("search_notes", "{")
    assert first.invalid and first.faulted and not first.seen
    second = box.execute("search_notes", '{"query":"flash"}')
    assert not second.faulted and second.seen
    fault = replace(case.faults[0], calls="all")
    all_down = Toolbox(world, replace(case, faults=(fault,)))
    assert all(all_down.execute("search_notes", '{"query":"flash"}').faulted for _ in range(3))
    assert not all_down.execute("list_notes", "{}").faulted


def test_stored_index_reads_back_exactly_and_refuses_changed_notes_or_vectors(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stored = replace(world, path=tmp_path)
    encoder = WordEncoder()
    rebuild([stored], encoder)
    rows, digest = read_index(stored)
    expected = index_rows(world, encoder)
    assert [owner for owner, _ in rows] == [owner for owner, _ in expected]
    assert all(a == pytest.approx(b, abs=1e-6) for (_, a), (_, b) in zip(rows, expected, strict=True))
    rebuild([stored], encoder)
    assert "up to date" in capsys.readouterr().out
    edited = replace(stored, notes=(replace(stored.notes[0], summary="Changed."), *stored.notes[1:]))
    with pytest.raises(BenchmarkError, match="notes_sha256.*ask-index"):
        read_index(edited)
    retagged = replace(stored, notes=(replace(stored.notes[0], tags=("other",)), *stored.notes[1:]))
    assert read_index(retagged)[1] == digest
    vectors = tmp_path / "index.f32"
    vectors.write_bytes(vectors.read_bytes()[:-4] + b"\0\0\0\1")
    with pytest.raises(BenchmarkError, match="does not match"):
        read_index(stored)
    vectors.unlink()
    with pytest.raises(BenchmarkError, match="missing"):
        read_index(stored)


@pytest.mark.parametrize("path", sorted((BENCH_ROOT / "data/ask-suite/worlds").iterdir()), ids=lambda p: p.name)
def test_the_committed_index_matches_its_notes(path: Path) -> None:
    built_in = load_world(path)
    rows, _digest = read_index(built_in)
    assert {owner for owner, _ in rows} == {*built_in.notes_by_id, *built_in.passages}


def test_the_committed_vectors_come_from_the_pinned_model(embedding_model: ask_embed.Encoder) -> None:
    built_in = load_world(BENCH_ROOT / "data/ask-suite/worlds/household")
    few = replace(built_in, notes=built_in.notes[:3])
    rows, _digest = read_index(built_in)
    for (owner, vector), (stored_owner, stored) in zip(index_rows(few, embedding_model), rows, strict=False):
        assert owner == stored_owner and math.sumprod(vector, stored) == pytest.approx(1, abs=1e-4)

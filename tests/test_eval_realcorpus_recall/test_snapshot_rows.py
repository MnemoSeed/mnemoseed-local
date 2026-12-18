import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import lancedb
import pyarrow as pa
import pytest

from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate
from mnemoseed_local.storage.version_gate import StorageMarker

_MARKER = StorageMarker(2, "paired-01", 1.0)
_VECTOR = "d92520e6dc614851dba5725d3513abf2411ce7aef0af59d0571445eb77578c27"
_SCORE = "47b75feebfc7bfaf8320d4effb4dac285081227f85c8a258a2aacd5c3e15b5cd"
_CANONICAL = (
    ScoreUpdate("z", 0.5, 1.0, 2, None, 3),
    ScoreUpdate("猫", 0.25, 2.0, 4, 0.0, 5),
)


def _sparse(schema: pa.Schema, indices: Sequence[int], values: Sequence[float]) -> dict[str, Any]:
    names = [field.name for field in schema.field("vector_sparse").type]
    return {names[0]: list(indices), names[1]: list(values)}


def _canonical(_schema: pa.Schema | None = None) -> list[dict[str, Any]]:
    return [
        {"chunk_id": "z", "text": "alpha", "profile_id": "p", "vector_dense": [0.1, -0.0]},
        {"chunk_id": "猫", "text": "beta", "profile_id": "p", "vector_dense": [1e-45, 0.5]},
    ]


def _simple(ids: Sequence[str]) -> list[dict[str, Any]]:
    return [{"chunk_id": i, "text": "t", "profile_id": "p", "vector_dense": [0.0, 0.0]} for i in ids]


@contextmanager
def _fx(root: Path, rows: Any, updates: Any, *, delete: str | None = None) -> Iterator[tuple[Any, Any, Any]]:
    root.mkdir(parents=True, exist_ok=True)
    uri = str(root / "chunks.lance")
    store = LanceDbEmbeddedStore(uri=uri, dimensions=2)
    schema = store._schema()
    store._table.add(pa.Table.from_pylist(list(rows(schema) if callable(rows) else rows), schema=schema))
    db = lancedb.connect(uri)
    if delete is not None:
        db.open_table("chunks").delete(delete)
    table = db.open_table("chunks", version=db.open_table("chunks").version)
    score_path = root / "scores.db"
    score_store = ScoreStore(score_path, clock=lambda: 1.0)
    score_store.pair_dataset("paired-01")
    score_store.record_new(updates)
    score_store.close()
    with (
        closing(sqlite3.connect(score_path.as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(":memory:")) as memory,
    ):
        source.backup(memory)
        memory.execute("PRAGMA query_only=ON")
        memory.execute("BEGIN")
        from mnemoseed_local.eval.realcorpus_recall.snapshot_rows import measure_snapshot_rows

        yield table, memory, partial(measure_snapshot_rows, marker=_MARKER, dimensions=2)


def test_known_answer_order_and_physical_delete(tmp_path: Path) -> None:
    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, run):
        result = run(table, scores)
        assert (result.row_count, result.vector_sha256, result.score_sha256) == (2, _VECTOR, _SCORE)
        assert scores.in_transaction
    with _fx(tmp_path / "r", _canonical()[::-1], _CANONICAL) as (table, scores, run):
        reversed_result = run(table, scores)
    drows = [*_canonical(), _simple(["extra"])[0]]
    with _fx(tmp_path / "d", drows, _CANONICAL, delete="chunk_id = 'extra'") as (table, scores, run):
        deleted_result = run(table, scores)
    assert reversed_result == deleted_result
    assert (reversed_result.vector_sha256, reversed_result.score_sha256) == (_VECTOR, _SCORE)


@pytest.mark.parametrize("change", ["text", "dense", "sparse", "cues_project", "cues_struct"])
def test_visible_changes_affect_only_vector(tmp_path: Path, change: str) -> None:
    def build(schema: pa.Schema) -> list[dict[str, Any]]:
        row = (rows := _canonical())[0]
        if change == "text":
            row["text"] = "gamma"
        elif change == "dense":
            row["vector_dense"] = [0.2, -0.0]
        elif change == "sparse":
            row["vector_sparse"] = _sparse(schema, [0, 1], [0.5, 0.25])
        elif change == "cues_project":
            row["cues"] = {"project": "project-x"}
        else:
            row["cues"] = {"project": None}
        return rows

    with _fx(tmp_path, build, _CANONICAL) as (table, scores, run):
        result = run(table, scores)
    assert (result.row_count, result.vector_sha256 != _VECTOR, result.score_sha256) == (2, True, _SCORE)


def _view(table: Any, batches: list[pa.RecordBatch], *, versions: list[int] | None = None) -> Any:
    from unittest.mock import Mock, PropertyMock

    view = Mock()
    view.schema = table.schema
    view.name = table.name
    view.count_rows.return_value = table.count_rows()
    view.search.return_value.limit.return_value.to_batches.return_value = batches
    if versions is None:
        view.version = table.version
    else:
        type(view).version = PropertyMock(side_effect=versions)
    return view


@pytest.mark.parametrize("target", ["cues.emotion_valence", "provenance.confidence", "sparse", "dense"])
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_nonfinite_values_raise(tmp_path: Path, target: str, value: float) -> None:
    with _fx(tmp_path, _canonical(), _CANONICAL) as (table, scores, run):
        row = dict(_canonical()[0])
        if target == "dense":
            row["vector_dense"] = [value, 0.0]
        elif target == "sparse":
            row["vector_sparse"] = _sparse(table.schema, [0], [value])
        else:
            name, field = target.split(".")
            row[name] = {field: value}
        batch = pa.RecordBatch.from_pylist([row, _canonical()[1]], schema=table.schema)
        with pytest.raises(InvalidRun):
            run(_view(table, [batch]), scores)


@pytest.mark.parametrize("case", ["sparse_len", "duplicate", "empty_id", "missing_score", "extra_score"])
def test_invalid_contract_inputs_raise(tmp_path: Path, case: str) -> None:
    ids, scored = ("z", "猫"), ("z", "猫")
    if case == "duplicate":
        ids, scored = ("z", "z"), ("z",)
    elif case == "empty_id":
        ids, scored = ("", "猫"), ("", "猫")
    elif case == "missing_score":
        ids, scored = ("z", "猫"), ("z",)
    elif case == "extra_score":
        ids, scored = ("z", "猫"), ("z", "猫", "extra")

    def build(schema: pa.Schema) -> list[dict[str, Any]]:
        if case != "sparse_len":
            return _simple(ids)
        rows = _canonical()
        rows[0]["vector_sparse"] = _sparse(schema, [0, 1], [0.5])
        return rows

    updates = [ScoreUpdate(chunk_id, 0.5, 1.0, 2, None, 3) for chunk_id in scored]
    with _fx(tmp_path, build, updates) as (table, scores, run):
        pytest.raises(InvalidRun, run, table, scores)


def test_invalid_context_and_marker(tmp_path: Path) -> None:
    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, run):
        pytest.raises(InvalidRun, run, table, scores, marker=StorageMarker(1, "paired-01", 1.0))
        with closing(sqlite3.connect(tmp_path / "scores.db")) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            pytest.raises(InvalidRun, run, table, conn)


def test_batch_boundary_and_delete(tmp_path: Path) -> None:
    deleted = "s0257"
    ids = [f"s{i:04d}" for i in range(514)]
    updates = [ScoreUpdate(chunk_id, 0.5, 1.0, 2, None, 3) for chunk_id in ids if chunk_id != deleted]
    rows = _simple(ids)
    survivors = [row for row in rows if row["chunk_id"] != deleted]
    with _fx(tmp_path / "d", rows, updates, delete="chunk_id = 's0257'") as (table, scores, run):
        result = run(table, scores)
    with _fx(tmp_path / "c", survivors, updates) as (table, scores, run):
        clean = run(table, scores)
    assert result.row_count == 513 and result == clean


@pytest.mark.parametrize("case", ["truncation", "unexpected_schema", "version_drift", "driver_raise"])
def test_mocked_view_failures(tmp_path: Path, case: str) -> None:
    with _fx(tmp_path, _canonical(), _CANONICAL) as (table, scores, run):
        rows = _canonical()
        full = [pa.RecordBatch.from_pylist(rows, schema=table.schema)]
        control = run(_view(table, full), scores)
        assert (control.row_count, control.vector_sha256, control.score_sha256) == (2, _VECTOR, _SCORE)
        if case == "truncation":
            view = _view(table, [pa.RecordBatch.from_pylist(rows[:1], schema=table.schema)])
        elif case == "unexpected_schema":
            bad = pa.schema([("unexpected", pa.int64())])
            view = _view(
                table, [pa.RecordBatch.from_pylist([{"unexpected": 1}, {"unexpected": 2}], schema=bad)]
            )
        elif case == "version_drift":
            view = _view(table, full, versions=[table.version, table.version + 1])
        else:
            view = _view(table, full)
            view.search.return_value.limit.return_value.to_batches.side_effect = RuntimeError("boom")
        with pytest.raises(InvalidRun):
            run(view, scores)


def test_rejects_empty_path_temporary_database(tmp_path: Path) -> None:
    from mnemoseed_local.eval.realcorpus_recall.snapshot_rows import InvalidRun

    with _fx(tmp_path, _canonical, _CANONICAL) as (table, _scores, run):
        with (
            closing(sqlite3.connect((tmp_path / "scores.db").as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect("")) as temporary,
        ):
            source.backup(temporary)
            temporary.execute("PRAGMA query_only=ON")
            temporary.execute("BEGIN")
            with pytest.raises(InvalidRun):
                assert run(table, temporary)

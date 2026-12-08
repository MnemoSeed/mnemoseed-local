"""The admission walk and the face build read every row once.

``_admitted_ids`` and ``_build_face`` page an id-ordered projection scan. An
offset cursor makes every page re-scan the table from the top, so a walk of ``k``
pages pays ``k`` scans; a cursor on the ordering key makes each page read only
the rows past it. The oracle is one unbounded ordered scan: same ids, same order,
no row read twice — and a walk that costs about what one scan costs.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy
import pytest
from lancedb.query import ColumnOrdering, LanceQueryBuilder

from mnemoseed_local.eval import admission_walk as walk_mod
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers import lancedb_embedded
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import StaticAdmission
from mnemoseed_local.storage.vector_face import face_row_from_columns

_PROFILE = "default"
_DIM = 4
_LARGE_ROWS = 170_000

_FACE_COLUMNS = ("chunk_id", "vector_dense", "explicit_pin", "provenance", "ingested_at", "consolidated")

#: ids that break a naive cursor: shared prefixes, variable length, digits against
#: letters, the empty id, a quote the WHERE clause must escape, non-ASCII.
_ORDERING_IDS = (
    "",
    " ",
    "0",
    "00",
    "10",
    "2",
    "A",
    "Z",
    "_",
    "a",
    "a0",
    "a00",
    "ab",
    "apple",
    "apple0",
    "apples",
    "b",
    "o'brien",
    "z",
    "é",
    "é0",
)


def _admission() -> StaticAdmission:
    """The static admission of a recall: one profile."""
    return StaticAdmission(profile_id=_PROFILE)


def _store(uri: Path, *, dimensions: int = _DIM) -> LanceDbEmbeddedStore:
    return LanceDbEmbeddedStore(uri=uri, dimensions=dimensions)


def _single_scan(
    store: LanceDbEmbeddedStore, *, columns: tuple[str, ...] = ("chunk_id",), limit: int
) -> list[dict[str, Any]]:
    """One unbounded ordered scan: both the walk's oracle and its cost baseline."""
    where = store._filter_sql(_admission().to_filter())  # noqa: SLF001 - the walk's own clause
    return (
        store._table.search()  # noqa: SLF001
        .where(where)
        .select(list(columns))
        .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
        .limit(limit)
        .to_list()
    )


def _append_rows(store: LanceDbEmbeddedStore, rows: int) -> None:
    """Append `rows` rows of the rebuilt shape in the walk's own batch size."""
    schema = store._schema()  # noqa: SLF001
    written = 0
    while written < rows:
        count = min(walk_mod._SYNTHETIC_BATCH, rows - written)  # noqa: SLF001
        store._table.add(  # noqa: SLF001
            walk_mod._synthetic_batch(schema, written, count, _DIM)  # noqa: SLF001
        )
        written += count


def _stamp(chunk_id: str, index: int) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s1", source="capture.session", confidence=0.5
        ),
        decay_weight=1.0,
        ingested_at=float(index),
    )


def _vector(index: int) -> list[float]:
    angle = float(index + 1)
    return [math.cos(angle), math.sin(angle), (index % 5) / 5.0, 1.0]


def _seed_ordering_ids(store: LanceDbEmbeddedStore) -> None:
    for index, chunk_id in enumerate(_ORDERING_IDS):
        store.upsert_chunk(_stamp(chunk_id, index), _vector(index), None)


def _one_pass_ids(store: LanceDbEmbeddedStore, *, limit: int) -> list[str]:
    """One pass that yields the ids the way the walk does: the cost baseline."""
    return [str(row["chunk_id"]) for row in _single_scan(store, limit=limit)]


def _record_pages(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record how many rows every read returns."""
    pages: list[int] = []
    original = LanceQueryBuilder.to_list

    def spy(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        pages.append(len(result))
        return result

    monkeypatch.setattr(LanceQueryBuilder, "to_list", spy)
    return pages


def _record_offsets(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record every offset a page asks the engine to skip over."""
    offsets: list[object] = []
    original = LanceQueryBuilder.offset

    def spy(self: Any, offset: Any, *args: Any, **kwargs: Any) -> Any:
        offsets.append(offset)
        return original(self, offset, *args, **kwargs)

    monkeypatch.setattr(LanceQueryBuilder, "offset", spy)
    return offsets


def _fastest(read: Callable[[], list[Any]], *, repeats: int = 5) -> tuple[float, list[Any]]:
    """The cheapest of `repeats` reads: noise adds time, it cannot remove it."""
    best = math.inf
    result: list[Any] = []
    for _ in range(repeats):
        began = time.perf_counter()
        result = read()
        best = min(best, (time.perf_counter() - began) * 1000.0)
    return best, result


@pytest.fixture(scope="module")
def large_uri(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uri = tmp_path_factory.mktemp("keyset-large") / "chunks.lance"
    store = _store(uri)
    _append_rows(store, _LARGE_ROWS)
    assert store._table.count_rows() == _LARGE_ROWS  # noqa: SLF001
    return uri


@pytest.fixture
def ordering_store(tmp_path: Path) -> LanceDbEmbeddedStore:
    store = _store(tmp_path / "chunks.lance")
    _seed_ordering_ids(store)
    return store


@pytest.mark.parametrize("rows", [0, 1, 50_000, 50_001])
def test_the_walk_returns_one_unbounded_scans_ids(tmp_path: Path, rows: int) -> None:
    store = _store(tmp_path / "chunks.lance")
    _append_rows(store, rows)

    ids = store._admitted_ids(_admission())  # noqa: SLF001
    expected = [str(row["chunk_id"]) for row in _single_scan(store, limit=max(rows, 1))]

    assert ids == expected
    assert len(set(ids)) == len(ids) == rows


def test_the_walk_of_170k_rows_returns_one_unbounded_scans_ids(large_uri: Path) -> None:
    store = _store(large_uri)

    ids = store._admitted_ids(_admission())  # noqa: SLF001
    expected = [str(row["chunk_id"]) for row in _single_scan(store, limit=_LARGE_ROWS)]

    assert ids == expected
    assert len(set(ids)) == len(ids) == _LARGE_ROWS


@pytest.mark.parametrize("page_size", [2, 3, 5, 8])
def test_a_page_boundary_neither_skips_nor_repeats(
    ordering_store: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch, page_size: int
) -> None:
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", page_size)

    ids = ordering_store._admitted_ids(_admission())  # noqa: SLF001
    expected = [str(row["chunk_id"]) for row in _single_scan(ordering_store, limit=len(_ORDERING_IDS))]

    assert ids == expected
    assert ids == sorted(_ORDERING_IDS)
    assert len(set(ids)) == len(ids)
    assert len(ids) > page_size


def test_a_filter_that_already_names_ids_still_pages(
    ordering_store: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page predicate composes with a filter that carries its own id set."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    named = ("a00", "apple", "apple0", "apples", "b", "o'brien")

    ids = ordering_store._admitted_ids(  # noqa: SLF001
        StaticAdmission(profile_id=_PROFILE, chunk_ids=named)
    )

    assert ids == list(named)


def test_the_walk_of_170k_rows_costs_about_one_full_scan(
    large_uri: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pass, not one scan per page: the walk's pages sum to the row count.

    The baseline is the same one-shot read the walk performs, converted to ids
    the way the walk converts them, so the ratio prices paging and nothing else.
    """
    store = _store(large_uri)
    admission = _admission()
    store._admitted_ids(admission)  # noqa: SLF001 - warm the page cache for both reads
    pages = _record_pages(monkeypatch)

    page_rows = store._admitted_ids(admission)  # noqa: SLF001
    assert sum(pages) == len(page_rows) == _LARGE_ROWS
    assert max(pages) <= lancedb_embedded._SCAN_PAGE  # noqa: SLF001 - the page bound
    pages.clear()

    walk_ms, ids = _fastest(lambda: store._admitted_ids(admission))  # noqa: SLF001
    scan_ms, expected = _fastest(lambda: _one_pass_ids(store, limit=_LARGE_ROWS))

    assert ids == expected
    assert walk_ms <= 1.2 * scan_ms, f"walk {walk_ms:.1f} ms over a {scan_ms:.1f} ms single pass"


def test_the_walk_never_asks_the_engine_to_skip_rows(
    ordering_store: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    offsets = _record_offsets(monkeypatch)

    ids = ordering_store._admitted_ids(_admission())  # noqa: SLF001

    assert len(ids) == len(_ORDERING_IDS)
    assert offsets == []


def test_the_face_build_reads_every_row_once(
    ordering_store: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 3)
    offsets = _record_offsets(monkeypatch)

    face = ordering_store._build_face()  # noqa: SLF001

    assert len(face) == len(_ORDERING_IDS)
    assert offsets == []


def test_the_face_holds_the_rows_one_unbounded_scan_reads(
    ordering_store: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The face is the same face: every row, its own columns, its own vector."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 3)
    rebuilds_before = ordering_store.face_rebuilds

    face = ordering_store._build_face()  # noqa: SLF001

    source = _single_scan(ordering_store, columns=_FACE_COLUMNS, limit=len(_ORDERING_IDS))
    expected_rows = {face_row_from_columns(dict(row)) for row in source}
    query = numpy.array([1.0, 0.0, 0.0, 0.0], dtype=numpy.float32)
    ranked = face.rank(sorted(_ORDERING_IDS, reverse=True), query)

    assert {row for row, _ in ranked} == expected_rows
    assert len(face) == len(source) == len(_ORDERING_IDS)
    assert ordering_store.face_rebuilds == rebuilds_before
    similarities = {row.chunk_id: similarity for row, similarity in ranked}
    for row in source:
        vector = numpy.asarray(row["vector_dense"], dtype=numpy.float32)
        expected = float(vector @ query / numpy.linalg.norm(vector))
        assert similarities[str(row["chunk_id"])] == pytest.approx(expected, rel=1e-6)

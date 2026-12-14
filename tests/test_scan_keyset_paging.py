"""The admission walk and the face build read every row once.

``_admitted_ids`` and ``_build_face`` page an id-ordered projection scan. An
offset cursor makes every page re-scan the table from the top, so a walk of ``k``
pages pays ``k`` scans; a cursor on the ordering key makes each page read only
the rows past it. The oracle is one unbounded ordered scan: same ids, same order,
no row read twice — and a walk that costs about what one scan costs. The one-pass
invariants carry the defect; the cost gates are calibrated per scale, published
against two baselines of the same table, and read as the median of per-round
ratios.
"""

from __future__ import annotations

import math
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass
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
_HUGE_ROWS = 300_000

#: The calibrated bars live in the instrument (``walk_mod.calibrated_bars``) so a
#: publication and this gate can never disagree about the same measurement.
#: The growth gate is the instrument's own published constant, so the record's bar and
#: this gate cannot disagree about the same exponent.
_GROWTH_BAR = walk_mod.GROWTH_BAR

_FACE_COLUMNS = (
    "chunk_id",
    "vector_dense",
    "explicit_pin",
    "provenance",
    "ingested_at",
    "consolidated",
    "profile_id",
)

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


def _seed_ordering_ids(store: LanceDbEmbeddedStore, ids: tuple[str, ...] = _ORDERING_IDS) -> None:
    for index, chunk_id in enumerate(ids):
        store.upsert_chunk(_stamp(chunk_id, index), _vector(index), None)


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


def _timed(read: Callable[[], Any]) -> tuple[Any, float]:
    began = time.perf_counter()
    result = read()
    return result, (time.perf_counter() - began) * 1000.0


@dataclass(frozen=True)
class _CostRounds:
    """The walk and both baselines, one interleaved sample per round.

    Each round pays the walk and the two baselines on the same table, so a ratio
    is only meaningful within a round: the cheapest walk and the cheapest scan can
    come from different rounds, and dividing one by the other flatters the walk.
    """

    walk_ms: tuple[float, ...]
    raw_ms: tuple[float, ...]
    one_pass_ms: tuple[float, ...]
    ids: tuple[str, ...]
    scan_ids: tuple[str, ...]

    @property
    def walk_median_ms(self) -> float:
        return statistics.median(self.walk_ms)

    @property
    def walk_best_ms(self) -> float:
        """The least contaminated round's walk: every disturbance only adds time."""
        return min(self.walk_ms)

    @property
    def over_raw(self) -> float:
        return statistics.median(walk / raw for walk, raw in zip(self.walk_ms, self.raw_ms, strict=True))

    @property
    def over_one_pass(self) -> float:
        return statistics.median(
            walk / one_pass for walk, one_pass in zip(self.walk_ms, self.one_pass_ms, strict=True)
        )

    def report(self) -> str:
        raw_median = statistics.median(self.raw_ms)
        one_pass_median = statistics.median(self.one_pass_ms)
        return (
            f"walk {self.walk_median_ms:.1f} ms (best {self.walk_best_ms:.1f} ms), raw"
            f" {raw_median:.1f} ms, one pass {one_pass_median:.1f} ms: {self.over_raw:.2f}x raw,"
            f" {self.over_one_pass:.2f}x one pass"
        )


def _cost_rounds(store: LanceDbEmbeddedStore, *, rows: int, rounds: int = 5) -> _CostRounds:
    """Walk, then read both baselines of the same table, `rounds` times."""
    admission = _admission()
    store._admitted_ids(admission)  # noqa: SLF001 - warm the page cache for every round
    _single_scan(store, limit=rows)
    walk_ms: list[float] = []
    raw_ms: list[float] = []
    one_pass_ms: list[float] = []
    ids: tuple[str, ...] = ()
    scan_ids: tuple[str, ...] = ()
    for _ in range(rounds):
        walked, walk = _timed(lambda: store._admitted_ids(admission))  # noqa: SLF001
        scanned, raw = _timed(lambda: _single_scan(store, limit=rows))
        began = time.perf_counter()
        expected = [str(row["chunk_id"]) for row in scanned]
        extract = (time.perf_counter() - began) * 1000.0
        walk_ms.append(walk)
        raw_ms.append(raw)
        one_pass_ms.append(raw + extract)
        ids = tuple(walked)
        scan_ids = tuple(expected)
    return _CostRounds(
        walk_ms=tuple(walk_ms),
        raw_ms=tuple(raw_ms),
        one_pass_ms=tuple(one_pass_ms),
        ids=ids,
        scan_ids=scan_ids,
    )


@pytest.fixture(scope="module")
def large_uri(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uri = tmp_path_factory.mktemp("keyset-large") / "chunks.lance"
    store = _store(uri)
    _append_rows(store, _LARGE_ROWS)
    assert store._table.count_rows() == _LARGE_ROWS  # noqa: SLF001
    return uri


@pytest.fixture(scope="module")
def huge_uri(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uri = tmp_path_factory.mktemp("keyset-huge") / "chunks.lance"
    store = _store(uri)
    _append_rows(store, _HUGE_ROWS)
    assert store._table.count_rows() == _HUGE_ROWS  # noqa: SLF001
    return uri


@pytest.fixture(scope="module")
def large_cost(large_uri: Path) -> _CostRounds:
    return _cost_rounds(_store(large_uri), rows=_LARGE_ROWS)


@pytest.fixture(scope="module")
def huge_cost(huge_uri: Path) -> _CostRounds:
    return _cost_rounds(_store(huge_uri), rows=_HUGE_ROWS)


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


def test_a_filter_carrying_a_top_level_or_still_pages(
    ordering_store: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page predicate narrows the whole filter, not its last disjunct.

    A filter renders whatever clause its fields compose, and a disjunction is one
    of them. Appending the cursor to a clause whose top-level operator is ``OR``
    would leave the other disjunct unnarrowed, so the walk would read rows it has
    already returned instead of the rows past the cursor.
    """
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    clause = (
        "profile_id = 'default' AND chunk_id IN ('a00')"
        " OR profile_id = 'default' AND chunk_id IN ('apple', 'apple0', 'apples', 'b', 'o''brien')"
    )
    monkeypatch.setattr(LanceDbEmbeddedStore, "_filter_sql", lambda self, filter: clause)

    ids = ordering_store._admitted_ids(_admission())  # noqa: SLF001
    expected = [str(row["chunk_id"]) for row in _single_scan(ordering_store, limit=len(_ORDERING_IDS))]

    assert ids == expected == ["a00", "apple", "apple0", "apples", "b", "o'brien"]
    assert len(set(ids)) == len(ids)


def test_the_walk_of_170k_rows_holds_the_one_pass_invariants(
    large_uri: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pass, not one scan per page: no offsets, every row once, one probe page.

    The bars below price the walk; this is what carries the defect: an offset
    cursor re-reads rows at every boundary, so the pages either repeat ids or ask
    the engine to skip them.
    """
    store = _store(large_uri)
    offsets = _record_offsets(monkeypatch)
    expected = [str(row["chunk_id"]) for row in _single_scan(store, limit=_LARGE_ROWS)]
    pages = _record_pages(monkeypatch)

    ids = store._admitted_ids(_admission())  # noqa: SLF001
    page_bound = lancedb_embedded._SCAN_PAGE  # noqa: SLF001 - the walk's own page size

    assert offsets == []
    assert sum(pages) == len(ids) == _LARGE_ROWS
    assert max(pages) <= page_bound
    assert len(pages) == _LARGE_ROWS // page_bound + 1, "the rows' pages plus the probe that ends them"
    assert ids == expected


def test_the_walk_of_170k_rows_stays_within_the_calibrated_bars(large_cost: _CostRounds) -> None:
    bars = walk_mod.calibrated_bars("synthetic", _LARGE_ROWS, int(lancedb_embedded._SCAN_PAGE))

    assert bars is not None
    assert bars.raw is not None and bars.one_pass is not None
    assert large_cost.ids == large_cost.scan_ids
    assert len(large_cost.walk_ms) == 5
    assert large_cost.over_raw <= bars.raw, large_cost.report()
    assert large_cost.over_one_pass <= bars.one_pass, large_cost.report()


def test_the_walk_of_300k_rows_stays_within_its_bars_and_its_growth(
    large_cost: _CostRounds, huge_cost: _CostRounds
) -> None:
    bars = walk_mod.calibrated_bars("synthetic", _HUGE_ROWS, int(lancedb_embedded._SCAN_PAGE))

    assert bars is not None
    assert bars.raw is not None and bars.one_pass is not None
    exponent = math.log(huge_cost.walk_best_ms / large_cost.walk_best_ms) / math.log(_HUGE_ROWS / _LARGE_ROWS)
    assert huge_cost.ids == huge_cost.scan_ids
    assert huge_cost.over_raw <= bars.raw, huge_cost.report()
    assert huge_cost.over_one_pass <= bars.one_pass, huge_cost.report()
    assert exponent <= _GROWTH_BAR, f"{exponent:.2f}: {large_cost.report()} -> {huge_cost.report()}"


def test_the_growth_bar_reads_the_least_contaminated_round() -> None:
    """A disturbed round must not decide the growth claim: the medians already do.

    The exponent compares two tables measured at different moments, so it has no
    same-round pairing to lean on. The minimum of each table's rounds is the
    estimate a disturbance cannot inflate, while the medians move with it.
    """
    quiet = _CostRounds(
        walk_ms=(222.0, 224.0, 226.0, 228.0, 230.0),
        raw_ms=(180.0, 182.0, 184.0, 186.0, 188.0),
        one_pass_ms=(192.0, 194.0, 196.0, 198.0, 200.0),
        ids=(),
        scan_ids=(),
    )
    disturbed = _CostRounds(
        walk_ms=(460.0, 1200.0, 1150.0, 1180.0, 470.0),
        raw_ms=(320.0, 322.0, 324.0, 326.0, 328.0),
        one_pass_ms=(340.0, 342.0, 344.0, 346.0, 348.0),
        ids=(),
        scan_ids=(),
    )
    row_growth = math.log(_HUGE_ROWS / _LARGE_ROWS)

    best = math.log(disturbed.walk_best_ms / quiet.walk_best_ms) / row_growth
    median = math.log(disturbed.walk_median_ms / quiet.walk_median_ms) / row_growth

    assert median > _GROWTH_BAR, "the median of a disturbed run reads as superlinear"
    assert best <= _GROWTH_BAR


def test_the_walk_never_asks_the_engine_to_skip_rows(
    ordering_store: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    offsets = _record_offsets(monkeypatch)

    ids = ordering_store._admitted_ids(_admission())  # noqa: SLF001

    assert len(ids) == len(_ORDERING_IDS)
    assert offsets == []


def test_the_band_admits_the_order_the_scan_returns(tmp_path: Path) -> None:
    """The admission's order is the scan's own ORDER BY, on the ids that break ties.

    The ranking breaks a similarity tie by the admission order, so the order has
    to be the engine's and not the slot order: the empty id arrives last and
    sorts first, and the space, the quoted id and the non-ASCII ids are where a
    hand-rolled ordering and a byte-wise one part ways.
    """
    store = _store(tmp_path / "chunks.lance")
    assert "" in _ORDERING_IDS, "the fixture no longer carries the id that sorts before all"
    _seed_ordering_ids(store, tuple(reversed(tuple(ids for ids in _ORDERING_IDS if ids))))
    store._face = store._build_face()  # noqa: SLF001 - the band a store keeps
    _seed_ordering_ids(store, ("",))  # appended last, sorts first
    face = store._face
    assert face is not None

    expected = [str(row["chunk_id"]) for row in _single_scan(store, limit=len(_ORDERING_IDS))]
    admitted = [row.chunk_id for row in face.select(_admission())]

    assert len(admitted) == len(_ORDERING_IDS)
    assert admitted == expected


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

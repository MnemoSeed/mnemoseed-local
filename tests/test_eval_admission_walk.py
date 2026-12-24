"""The admission walk's pagination must be visible page by page.

``_admitted_ids`` walks the projection scan one page at a time, each page starting
past the last id it read. If that cursor is an offset instead of the ordering key,
every page after the first re-scans the table from the top and skips what the
earlier pages already returned, so the page timings are the evidence for whether
the walk is linear or quadratic in row count. The instrument therefore times the
driver's own page query — the page it publishes is the page the driver asks for —
and must return exactly the ids the driver returns.

The shape numbers and the projection are pinned as arithmetic: a dataset's
directory holds every retained version, so "files on disk" is not the fragment
count a read walks, and a projection is only published when it is fitted to
measured pages rather than assumed.
"""

from __future__ import annotations

import statistics
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from lancedb.query import ColumnOrdering

from mnemoseed_local.eval import admission_walk as walk_mod
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers import lancedb_embedded
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter, StaticAdmission

_PROFILE = "alice"
_DIM = 8

#: A table wide enough that the walk pages it: the page size below splits it
#: into enough pages for an offset cursor to show, which the shipped page size
#: does not at any row count this suite can afford.
_WIDE_ROWS = 60_000
_WIDE_PAGE = 5_000
#: The bar the wide table's walk must hold against one pass yielding its ids —
#: this test's own bar, set between the measured keyset walk and the measured
#: offset walk, because the calibrated gates belong to other row counts. The raw
#: bar is left unset: this table's geometry prices a single scan differently and
#: the calibrated pair is what publishes both.
_WIDE_BAR = 3.5


def _wide_bars() -> walk_mod.WalkBars:
    return walk_mod.WalkBars(one_pass=_WIDE_BAR)


def _stamp(chunk_id: str) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s1", source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=1.0,
    )


@pytest.fixture
def driver(tmp_path: Path) -> LanceDbEmbeddedStore:
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    for index in range(5):
        vector = [0.0] * _DIM
        vector[index % _DIM] = 1.0
        store.upsert_chunk(_stamp(f"c{index}"), vector, None)
    return store


def test_the_walk_times_every_page_and_returns_every_id(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))

    walk = walk_mod.walk_pages(driver, admission)

    assert [page.rows for page in walk.per_page] == [2, 2, 1]
    assert [page.cursor for page in walk.per_page] == [None, "c1", "c3"]
    assert walk.pages == 3
    assert len(walk.ids) == 5
    assert walk.ids == driver._admitted_ids(admission)  # noqa: SLF001 - fidelity against the driver


def test_the_instrument_fails_when_the_walk_it_mirrors_changes(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different driver walk is a failed run, never a plausible timing table."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    monkeypatch.setattr(LanceDbEmbeddedStore, "_admitted_ids", lambda self, admission: ["c0"])

    with pytest.raises(RuntimeError, match="no longer mirrors"):
        walk_mod.walk_pages(driver, admission)


def _offset_admitted_ids() -> Any:
    """``_admitted_ids`` re-implemented on an offset cursor: the same ids, no page query.

    An offset walk returns exactly the id sequence the keyset walk returns, so the
    ids cannot tell the two apart: only the page count the instrument saw can.
    """

    def admitted_ids(self: Any, admission: Any) -> list[str]:
        from lancedb.query import ColumnOrdering

        page_size = int(lancedb_embedded._SCAN_PAGE)
        where = self._filter_sql(admission.to_filter())
        ids: list[str] = []
        offset = 0
        while True:
            page = (
                self._table.search()
                .where(where)
                .select(["chunk_id"])
                .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
                .limit(page_size)
                .offset(offset)
                .to_list()
            )
            ids.extend(str(row["chunk_id"]) for row in page)
            if len(page) < page_size:
                return ids
            offset += page_size

    return admitted_ids


def _call_then_discard_admitted_ids() -> Any:
    """``_admitted_ids`` that satisfies the page-query counter and pages by offset anyway.

    Every page asks the timed query exactly once and then throws the answer away, so
    the call count and the cursor sequence are the ones the instrument expects while
    the ids come from an offset walk. Only what was read *out of* those pages can
    tell this apart from the real walk.
    """

    def admitted_ids(self: Any, admission: Any) -> list[str]:
        from lancedb.query import ColumnOrdering

        page_size = int(lancedb_embedded._SCAN_PAGE)
        where = self._filter_sql(admission.to_filter())
        ids: list[str] = []
        cursor: str | None = None
        offset = 0
        while True:
            self._page_query(where, cursor=cursor, columns=("chunk_id",))
            page = (
                self._table.search()
                .where(where)
                .select(["chunk_id"])
                .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
                .limit(page_size)
                .offset(offset)
                .to_list()
            )
            ids.extend(str(row["chunk_id"]) for row in page)
            if len(page) < page_size:
                return ids
            offset += page_size
            cursor = ids[-1]

    return admitted_ids


def test_the_record_refuses_a_driver_that_stops_asking_the_page_query(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk that returns the right ids without paging is refused, not published.

    The timed pages are the driver's own page query. If the driver stops asking it,
    the instrument still measures a plausible walk and publishes a ratio for a read
    path nobody runs, which is what this check is for.
    """
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    expected = driver._admitted_ids(admission)  # noqa: SLF001 - the sequence the walk must match
    inline = _offset_admitted_ids()
    assert inline(driver, admission) == expected, "an offset cursor returns the right ids"

    monkeypatch.setattr(LanceDbEmbeddedStore, "_admitted_ids", inline)

    with pytest.raises(RuntimeError, match="no longer mirrors"):
        walk_mod.walk_pages(driver, admission)


def test_the_record_refuses_a_walk_that_asks_the_page_query_and_discards_it(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking the page query is not using it: the ids must come out of the pages read.

    A driver can call the timed query once per page, with the cursors the instrument
    expects, and still page by offset. Counting calls cannot refuse that; what the
    page *delivered* must add up to the ids the driver returns.
    """
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    expected = driver._admitted_ids(admission)  # noqa: SLF001 - the sequence the walk must match
    mutant = _call_then_discard_admitted_ids()
    assert mutant(driver, admission) == expected, "the mutant returns the same ids"

    monkeypatch.setattr(LanceDbEmbeddedStore, "_admitted_ids", mutant)

    with pytest.raises(RuntimeError, match="read 0 out of the pages it asked for"):
        walk_mod.walk_pages(driver, admission)


def _partially_read_admitted_ids() -> Any:
    """``_admitted_ids`` that asks every page, reads the first, and offsets the rest.

    The call count and the cursor sequence are the ones the instrument expects, and
    one page really is read through the timed query: only the ids it read out of the
    pages can say that the rest of the answer came from somewhere else.
    """

    def admitted_ids(self: Any, admission: Any) -> list[str]:
        from lancedb.query import ColumnOrdering

        page_size = int(lancedb_embedded._SCAN_PAGE)
        where = self._filter_sql(admission.to_filter())
        ids: list[str] = []
        cursor: str | None = None
        offset = 0
        first = True
        while True:
            query = self._page_query(where, cursor=cursor, columns=("chunk_id",))
            if first:
                page = query.to_list()
                first = False
            else:
                page = (
                    self._table.search()
                    .where(where)
                    .select(["chunk_id"])
                    .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
                    .limit(page_size)
                    .offset(offset)
                    .to_list()
                )
            ids.extend(str(row["chunk_id"]) for row in page)
            if len(page) < page_size:
                return ids
            offset += page_size
            cursor = ids[-1]

    return admitted_ids


def test_the_record_refuses_a_walk_that_reads_only_the_pages_it_needs(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count and the cursors can match while most of the answer came from elsewhere."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    expected = driver._admitted_ids(admission)  # noqa: SLF001 - the sequence the walk must match
    mutant = _partially_read_admitted_ids()
    assert mutant(driver, admission) == expected, "the mutant returns the same ids"

    monkeypatch.setattr(LanceDbEmbeddedStore, "_admitted_ids", mutant)

    with pytest.raises(RuntimeError, match="read 2 out of the pages it asked for"):
        walk_mod.walk_pages(driver, admission)


def _over_probed_admitted_ids() -> Any:
    """``_admitted_ids`` that reads every page the walk reads and then probes once more.

    Each of its pages is the timed query, read through it; the extra probe is a page
    the instrument never timed, so the published per-page cost no longer covers the
    pages the driver asks for.
    """

    def admitted_ids(self: Any, admission: Any) -> list[str]:
        page_size = int(lancedb_embedded._SCAN_PAGE)
        where = self._filter_sql(admission.to_filter())
        ids: list[str] = []
        cursor: str | None = None
        while True:
            page = self._page_query(where, cursor=cursor, columns=("chunk_id",)).to_list()
            ids.extend(str(row["chunk_id"]) for row in page)
            if len(page) < page_size:
                break
            cursor = ids[-1]
        self._page_query(where, cursor=ids[-1], columns=("chunk_id",)).to_list()
        return ids

    return admitted_ids


def test_the_record_refuses_a_walk_whose_pages_are_not_the_pages_it_timed(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-page cost is published for the pages the driver asks for, no more."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    expected = driver._admitted_ids(admission)  # noqa: SLF001 - the sequence the walk must match
    mutant = _over_probed_admitted_ids()
    assert mutant(driver, admission) == expected, "the mutant returns the same ids"

    monkeypatch.setattr(LanceDbEmbeddedStore, "_admitted_ids", mutant)

    with pytest.raises(RuntimeError, match="asked for 4 pages but the timed walk asked for 3"):
        walk_mod.walk_pages(driver, admission)


def test_the_walk_returns_what_one_unbounded_scan_returns(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The instrument's own baseline read is the same sequence the walk returns."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))

    walk = walk_mod.walk_pages(driver, admission)

    assert walk.ids == sorted(walk.ids)
    assert walk.one_pass_ids_ms >= walk.single_scan_ms
    assert walk.one_pass_ids_ms > 0.0


def test_the_walk_of_an_empty_scan_reports_the_one_page_it_asked_for(
    driver: LanceDbEmbeddedStore,
) -> None:
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id="nobody", consolidated=False))

    walk = walk_mod.walk_pages(driver, admission)

    assert [page.rows for page in walk.per_page] == [0]
    assert walk.ids == []


def _wide_admission() -> StaticAdmission:
    """The admission of the synthetic shape, which is written under one profile."""
    return StaticAdmission.from_filter(ChunkFilter(profile_id=walk_mod._PROFILE, consolidated=False))


@pytest.fixture(scope="module")
def wide_driver(tmp_path_factory: pytest.TempPathFactory) -> LanceDbEmbeddedStore:
    """A table of the rebuilt shape at a row count where a page is measurable."""
    store = LanceDbEmbeddedStore(uri=tmp_path_factory.mktemp("walk-wide") / "chunks.lance", dimensions=_DIM)
    schema = store._schema()  # noqa: SLF001 - the rebuilt shape, as the driver builds it
    written = 0
    while written < _WIDE_ROWS:
        count = min(walk_mod._SYNTHETIC_BATCH, _WIDE_ROWS - written)
        store._table.add(  # noqa: SLF001 - fixture surgery on the rebuilt shape
            walk_mod._synthetic_batch(schema, written, count, _DIM)  # noqa: SLF001
        )
        written += count
    return store


def _offset_page_query() -> Any:
    """The query an offset cursor asks for: each page skips what the last one read."""
    state = {"offset": 0}

    def page_query(self: Any, where: str | None, *, cursor: str | None, columns: Any) -> Any:
        page_size = int(lancedb_embedded._SCAN_PAGE)
        if cursor is None:
            state["offset"] = 0
        query = self._table.search()
        if where is not None:
            query = query.where(where)
        page = (
            query.select(list(columns))
            .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
            .limit(page_size)
            .offset(state["offset"])
        )
        state["offset"] += page_size
        return page

    return page_query


def test_the_instrument_times_the_drivers_own_page_query(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page the instrument publishes is the page the driver asks for."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    asked: list[str | None] = []
    original = LanceDbEmbeddedStore._page_query

    def spy(self: Any, where: str | None, *, cursor: str | None, columns: Any) -> Any:
        asked.append(cursor)
        return original(self, where, cursor=cursor, columns=columns)

    monkeypatch.setattr(LanceDbEmbeddedStore, "_page_query", spy)

    walk = walk_mod.walk_pages(driver, admission, repeats=2)

    assert walk.pages == 3
    # Two measured rounds, then the guard's two driver runs — the same count, so the
    # cost bound compares like with like: every page is the driver's own.
    assert asked == [None, "c1", "c3"] * 4
    assert walk.driver_walk_best_ms is not None


def test_the_published_ratio_is_the_median_of_the_rounds(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each round pays both sides: a ratio formed across two rounds prices the luckiest."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))

    walk = walk_mod.walk_pages(driver, admission, repeats=5)

    assert len(walk.rounds) == 5
    assert walk.total_ms == statistics.median(round_.walk_ms for round_ in walk.rounds)
    assert walk.single_scan_ms == statistics.median(round_.single_scan_ms for round_ in walk.rounds)
    assert walk.one_pass_ids_ms == statistics.median(round_.one_pass_ids_ms for round_ in walk.rounds)
    assert walk.walk_over_single_scan == pytest.approx(
        statistics.median(round_.walk_over_single_scan for round_ in walk.rounds)
    )
    assert walk.walk_over_one_pass == pytest.approx(
        statistics.median(round_.walk_over_one_pass for round_ in walk.rounds)
    )
    summary = walk.summary(name="driver", rows=5, page_size=2)
    assert summary["walk_over_one_pass"] == round(walk.walk_over_one_pass, 2)
    assert summary["single_scan_ms"] > 0.0
    assert summary["one_pass_ids_ms"] > 0.0


def test_the_instrument_fails_when_the_driver_pages_by_offset(
    wide_driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An offset walk returns the same ids at several times the cost: the run must refuse it."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", _WIDE_PAGE)
    admission = _wide_admission()
    pages = _WIDE_ROWS // _WIDE_PAGE + 1

    honest = walk_mod.walk_pages(wide_driver, admission, bars=_wide_bars())

    assert honest.pages == pages
    assert honest.walk_over_one_pass <= _WIDE_BAR, honest.summary(
        name="wide", rows=_WIDE_ROWS, page_size=_WIDE_PAGE
    )

    monkeypatch.setattr(LanceDbEmbeddedStore, "_page_query", _offset_page_query())
    defective = walk_mod.walk_pages(wide_driver, admission)

    assert defective.ids == honest.ids, "an offset cursor returns the right ids"
    assert defective.pages == pages
    assert defective.walk_over_one_pass > _WIDE_BAR, "the defect reaches the published number"

    with pytest.raises(RuntimeError, match="calibrated bar"):
        walk_mod.walk_pages(wide_driver, admission, bars=_wide_bars())


_QUERY_WORK_MS = 1.0
_SCHEDULING_STALL_FACTOR = 2.0
_REAL_ADMITTED_IDS = LanceDbEmbeddedStore._admitted_ids


class _WorkClock:
    """A clock that advances for query work, never for a host scheduling pause."""

    def __init__(self, *, query_ms: float) -> None:
        self._seconds = 0.0
        self._query_ms = query_ms

    def perf_counter(self) -> float:
        return self._seconds

    def charge_query(self) -> None:
        self._seconds += self._query_ms / 1000.0


class _ChargedQuery:
    """A query whose reads are charged to the work clock, chaining kept intact."""

    def __init__(self, query: Any, clock: _WorkClock) -> None:
        self._query = query
        self._clock = clock

    def to_list(self) -> Any:
        self._clock.charge_query()
        return self._query.to_list()

    def to_arrow(self) -> Any:
        self._clock.charge_query()
        return self._query.to_arrow()

    def to_batches(self) -> Any:
        self._clock.charge_query()
        return self._query.to_batches()

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._query, name)
        if not callable(attr):
            return attr

        def chained(*args: Any, **kwargs: Any) -> Any:
            result = attr(*args, **kwargs)
            if result is self._query:
                return self
            return _ChargedQuery(result, self._clock) if hasattr(result, "to_list") else result

        return chained


class _ChargedTable:
    """A table whose searches are charged to the work clock."""

    def __init__(self, table: Any, clock: _WorkClock) -> None:
        self._table = table
        self._clock = clock

    def search(self, *args: Any, **kwargs: Any) -> _ChargedQuery:
        return _ChargedQuery(self._table.search(*args, **kwargs), self._clock)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._table, name)


def _use_work_clock(driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Price the walk's query reads rather than wall time, so load cannot move a ratio."""
    clock = _WorkClock(query_ms=_QUERY_WORK_MS)
    monkeypatch.setattr(walk_mod, "time", clock)
    monkeypatch.setattr(driver, "_table", _ChargedTable(driver._table, clock))  # noqa: SLF001


def _under_scheduling_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pause the driver's own walk by a multiple of the timed walk, without adding work."""
    timed = {"last_s": 0.0}
    real_walk_once = walk_mod._walk_once  # noqa: SLF001

    def recorded_walk_once(*args: Any, **kwargs: Any) -> Any:
        began = time.perf_counter()
        result = real_walk_once(*args, **kwargs)
        timed["last_s"] = time.perf_counter() - began
        return result

    def stalled(self: Any, admission: Any) -> list[str]:
        ids = _REAL_ADMITTED_IDS(self, admission)
        time.sleep(_SCHEDULING_STALL_FACTOR * timed["last_s"])
        return ids

    monkeypatch.setattr(walk_mod, "_walk_once", recorded_walk_once)
    monkeypatch.setattr(LanceDbEmbeddedStore, "_admitted_ids", stalled)


def _rewalking_admitted_ids() -> Any:
    """The walk's own pages, then an unrecorded offset re-walk of the same table."""

    def admitted_ids(self: Any, admission: Any) -> list[str]:
        from lancedb.query import ColumnOrdering

        ids = _REAL_ADMITTED_IDS(self, admission)
        page_size = int(lancedb_embedded._SCAN_PAGE)
        where = self._filter_sql(admission.to_filter())
        offset = 0
        while True:
            page = (
                self._table.search()
                .where(where)
                .select(["chunk_id"])
                .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
                .limit(page_size)
                .offset(offset)
                .to_list()
            )
            if len(page) < page_size:
                return ids
            offset += page_size

    return admitted_ids


def test_a_walk_past_either_bar_is_refused(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both published bars refuse, and the cost bound still refuses a divergent walk.

    The clock prices query reads rather than wall time, so a scheduling pause on the
    driver's own walk cannot move the ratio, while a walk that re-reads its table
    past the gross-divergence bound still does.
    """
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    _use_work_clock(driver, monkeypatch)
    _under_scheduling_load(monkeypatch)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))

    within = walk_mod.walk_pages(
        driver, admission, repeats=1, bars=walk_mod.WalkBars(raw=99.0, one_pass=99.0)
    )

    assert within.walk_over_single_scan > 0.0
    assert within.walk_over_one_pass > 0.0
    cost = walk_mod.cost_block(within)
    assert cost["compared"] is True
    assert cost["within"] is True
    assert cost["ratio"] == 1.0, "a stalled but honest walk matches the timed walk's work"

    with pytest.raises(RuntimeError, match="raw projection scan"):
        walk_mod.walk_pages(driver, admission, repeats=1, bars=walk_mod.WalkBars(raw=0.05, one_pass=99.0))

    with pytest.raises(RuntimeError, match="one pass yielding"):
        walk_mod.walk_pages(driver, admission, repeats=1, bars=walk_mod.WalkBars(raw=99.0, one_pass=0.05))

    monkeypatch.setattr(LanceDbEmbeddedStore, "_admitted_ids", _rewalking_admitted_ids())
    with pytest.raises(RuntimeError, match="gross-divergence bound"):
        walk_mod.walk_pages(driver, admission, repeats=1, bars=walk_mod.WalkBars(raw=99.0, one_pass=99.0))


def test_the_calibrated_bars_are_keyed_on_shape_rows_and_page_size() -> None:
    """A bar calibrated on one layout is not a bound on another, whatever the rows.

    The bars were measured on tables appended in the rebuilt synthetic shape at the
    walk's own page size. A copied corpus of the same row count carries its own
    fragment layout, and the offset defect's magnitude is the page *count*, so
    neither inherits a bar calibrated for something else.
    """
    page_size = 50_000
    synthetic = walk_mod.calibrated_bars("synthetic", 170_000, page_size)

    assert synthetic is not None
    assert synthetic.raw is not None and synthetic.one_pass is not None
    assert synthetic.one_pass < synthetic.raw, "the walk's own id extraction is the tighter baseline"

    assert walk_mod.calibrated_bars("synthetic", 169_999, page_size) is None
    assert walk_mod.calibrated_bars("synthetic", 170_000, 25_000) is None
    assert walk_mod.calibrated_bars("corpus-copy", 170_000, page_size) is None
    assert walk_mod.calibrated_bars("corpus-copy", 300_000, page_size) is None


def _walk_with_ratios(raw: tuple[float, ...], one_pass: tuple[float, ...]) -> walk_mod.AdmissionWalk:
    """A walk whose per-round ratios are known, so the record's arithmetic can be pinned."""
    rounds = tuple(
        walk_mod.WalkRound(
            walk_ms=200.0,
            single_scan_ms=200.0 / raw_ratio,
            one_pass_ids_ms=200.0 / one_pass_ratio,
        )
        for raw_ratio, one_pass_ratio in zip(raw, one_pass, strict=True)
    )
    return walk_mod.AdmissionWalk(
        ids=["a"],
        per_page=(walk_mod.PageTiming(cursor=None, rows=1, ms=200.0),),
        rounds=rounds,
        total_ms=200.0,
        single_scan_ms=statistics.median(round_.single_scan_ms for round_ in rounds),
        one_pass_ids_ms=statistics.median(round_.one_pass_ids_ms for round_ in rounds),
    )


def test_the_record_publishes_the_bar_and_the_margin_it_held() -> None:
    """A published ratio is read against its bar: the margin is the record's own number."""
    walk = _walk_with_ratios((1.2, 1.25, 1.3), (1.5, 1.6, 1.7))
    bars = walk_mod.calibrated_bars("synthetic", 300_000, 50_000)

    block = walk_mod.bars_block(shape="synthetic", rows=300_000, page_size=50_000, walk=walk)

    assert bars is not None
    assert block["calibrated"] is True
    assert block["raw"] == bars.raw
    assert block["one_pass"] == bars.one_pass
    assert block["measured_over_raw"] == 1.25
    assert block["measured_over_one_pass"] == 1.6
    assert block["margin_raw"] == round(bars.raw - 1.25, 2)
    assert block["margin_one_pass"] == round(bars.one_pass - 1.6, 2)
    assert block["within"] is True

    summary = walk.summary(name="synthetic-300000", rows=300_000, page_size=50_000)

    assert summary["rounds"] == 3
    assert summary["round_ratios"]["walk_over_one_pass"] == [1.5, 1.6, 1.7]
    assert summary["walk_over_one_pass_best"] == 1.5
    assert summary["walk_over_one_pass_worst"] == 1.7


def test_the_record_compares_the_unrounded_ratio_against_the_bar() -> None:
    """A ratio a hair over the bar is outside it, however the margin rounds for display."""
    walk = _walk_with_ratios((1.652,), (1.0,))

    block = walk_mod.bars_block(shape="synthetic", rows=170_000, page_size=50_000, walk=walk)

    assert block["calibrated"] is True
    assert block["raw"] == 1.65
    assert block["measured_over_raw"] == 1.65, "the displayed ratio is the rounded one"
    assert block["margin_raw"] == 0.0, "the displayed margin rounds to zero"
    assert block["within"] is False, "the comparison is the unrounded one, and the gate refuses it"


def test_a_scale_without_a_calibrated_bar_publishes_why() -> None:
    """An ungated ratio says so, so a reader does not take it for a passed bar."""
    walk = _walk_with_ratios((2.4, 2.5, 2.6), (2.2, 2.3, 2.4))

    block = walk_mod.bars_block(shape="corpus-copy", rows=300_000, page_size=50_000, walk=walk)

    assert block["calibrated"] is False
    assert block["raw"] is None
    assert block["one_pass"] is None
    assert block["within"] is None
    assert "ungated" in block["note"]
    assert "corpus-copy" in block["note"]


def test_the_live_shape_counts_tombstones_and_separates_fragments_from_files(
    tmp_path: Path,
) -> None:
    """A read walks the live version; the directory holds every retained one."""
    uri = tmp_path / "chunks.lance"
    store = LanceDbEmbeddedStore(uri=uri, dimensions=_DIM)
    for start in (0, 100):
        store._table.add(  # noqa: SLF001 - fixture surgery on the rebuilt shape
            walk_mod._synthetic_batch(store._schema(), start, 100, _DIM)  # noqa: SLF001
        )

    appended = walk_mod.dataset_shape(store._table, uri)  # noqa: SLF001
    assert appended["live_fragments"] == 2
    assert appended["live_deleted_rows"] == 0
    assert appended["deleted_rows_all_files"] == 0

    store.delete_chunk("000000000003")
    store.delete_chunk("000000000103")
    deleted = walk_mod.dataset_shape(store._table, uri)  # noqa: SLF001
    assert deleted["live_deleted_rows"] == 2, "one tombstone in each served fragment"
    assert deleted["deleted_rows_all_files"] == 2
    assert deleted["live_rows"] == 198

    store._table.optimize(  # noqa: SLF001 - fixture surgery, versions retained
        cleanup_older_than=timedelta(days=3650)
    )
    compacted = walk_mod.dataset_shape(store._table, uri)  # noqa: SLF001
    assert compacted["live_fragments"] == 1
    assert compacted["data_files"] > compacted["live_fragments"]
    assert compacted["live_deleted_rows"] == 0, "the rewritten dataset serves no tombstone"
    assert compacted["deleted_rows_all_files"] == 2, "the orphaned deletion files are still on disk"
    assert compacted["live_rows"] == 198


def _entry(
    *,
    name: str,
    shape: str,
    rows: int,
    pages: list[tuple[str | None, int, float]],
    live_fragments: int = 1,
    hydration_ms: float = 10.0,
    bars: dict[str, object] | None = None,
    walk_ms_per_round: tuple[float, ...] | None = None,
    driver_cost: dict[str, object] | None = None,
) -> dict[str, object]:
    """One corpus entry with a real per-page list (cursor, rows, ms)."""
    page_ms = [ms for _, _, ms in pages]
    total_ms = sum(page_ms)
    single_scan_ms = page_ms[0]
    # The same scan converted to ids, which is what the walk itself produces.
    one_pass_ids_ms = single_scan_ms + rows * 0.0001
    over_raw = total_ms / single_scan_ms if single_scan_ms else 0.0
    over_one_pass = total_ms / one_pass_ids_ms if one_pass_ids_ms else 0.0
    round_raw = [round(over_raw * factor, 2) for factor in (0.9, 1.0, 1.1)]
    round_one_pass = [round(over_one_pass * factor, 2) for factor in (0.9, 1.0, 1.1)]
    walk_ms = walk_ms_per_round or (total_ms * 0.9, total_ms, total_ms * 1.1)
    return {
        "name": name,
        "shape": shape,
        "rows": rows,
        "page_size": 50_000,
        "pages": len(pages),
        "ids": sum(page_rows for _, page_rows, _ in pages),
        "rounds": len(walk_ms),
        "total_ms": total_ms,
        "walk_best_ms": min(walk_ms),
        "walk_ms_per_round": [round(value, 1) for value in walk_ms],
        "us_per_row": total_ms * 1000.0 / rows,
        "page_ms_median": max(page_ms),
        "page_ms_first": page_ms[0],
        "page_ms_last": page_ms[-1],
        "single_scan_ms": single_scan_ms,
        "one_pass_ids_ms": one_pass_ids_ms,
        "walk_over_single_scan": round(over_raw, 2),
        "walk_over_one_pass": round(over_one_pass, 2),
        "walk_over_single_scan_best": min(round_raw),
        "walk_over_single_scan_worst": max(round_raw),
        "walk_over_one_pass_best": min(round_one_pass),
        "walk_over_one_pass_worst": max(round_one_pass),
        "round_ratios": {
            "walk_over_single_scan": round_raw,
            "walk_over_one_pass": round_one_pass,
        },
        "bars": {
            "calibrated": False,
            "raw": None,
            "one_pass": None,
            "within": None,
            "note": f"no calibrated bar for shape {shape!r} at {rows} rows",
        }
        if bars is None
        else bars,
        "driver_cost": {
            "compared": False,
            "note": "the driver's own walk was not compared in this run",
        }
        if driver_cost is None
        else driver_cost,
        "per_page": [{"cursor": cursor, "rows": page_rows, "ms": ms} for cursor, page_rows, ms in pages],
        "dataset": {
            "live_rows": rows,
            "live_fragments": live_fragments,
            "live_small_fragments": 0,
            "live_bytes": rows * 64,
            "live_deleted_rows": 0,
            "deleted_rows_all_files": 0,
            "data_files": live_fragments,
            "version_manifests": live_fragments,
        },
        "hydration": {"window": 80, "median_ms": hydration_ms, "per_candidate_ms": hydration_ms / 80},
    }


def test_a_single_scale_record_claims_no_growth_and_no_projection() -> None:
    """One table cannot separate linear from quadratic, so it claims neither."""
    corpora = [
        _entry(
            name="real-corpus-copy",
            shape="corpus-copy",
            rows=21_894,
            pages=[(None, 21_209, 200.0)],
        )
    ]

    record = walk_mod.build_record(corpora, page_size=50_000)

    assert record["growth"] == []
    assert record["verdict"]["shape"] is None
    assert record["verdict"]["page_size_risk"] is None
    assert "not measured" in record["verdict"]["statement"]

    markdown = walk_mod.render_markdown(record)
    shape_line = next(line for line in markdown.splitlines() if line.startswith("- shape:"))
    assert shape_line == "- shape: **not measured**"
    assert "None" not in shape_line


#: The guard's own seam, captured before any test patches it.
_REAL_GUARD = walk_mod._admitted_ids_under_record  # noqa: SLF001 - the guard's own seam
_REAL_RUN = walk_mod._one_recorded_run  # noqa: SLF001 - one timed run of the driver's walk


def test_the_driver_walk_is_estimated_like_the_timed_one(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound compares the fastest driver run with the fastest timed round.

    One run against the fastest of five inflates the ratio on a loaded host, and a
    defect inside the page query makes the driver and the timed walk slow together:
    the two sides must be estimated the same way for either reading to mean anything.
    """
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    budget = [1000.0, 1.0, 2.0]
    calls = {"n": 0}

    def staged(driver: LanceDbEmbeddedStore, admission: Any, *, reads: Any) -> tuple[Any, float]:
        ids, _ = _REAL_RUN(driver, admission, reads=reads)
        value = budget[calls["n"]]
        calls["n"] += 1
        return ids, value

    monkeypatch.setattr(walk_mod, "_one_recorded_run", staged)

    _, _, best = walk_mod._admitted_ids_under_record(driver, admission, runs=3)  # noqa: SLF001

    assert calls["n"] == 3, "the driver's walk runs as often as the timed walk"
    assert best == 1.0, "the fastest run is the estimate: a disturbance only adds time"

    budget[:] = [1000.0]
    calls["n"] = 0
    _, _, single = walk_mod._admitted_ids_under_record(driver, admission, runs=1)  # noqa: SLF001

    assert calls["n"] == 1
    assert single == 1000.0, "one sample is what a single run reports, and why it is not used"


def _expensive_guard(driver: LanceDbEmbeddedStore, admission: Any, *, runs: int) -> tuple[Any, Any, float]:
    """The guard's seam with a reported cost: an expensive walk without being a slow one."""
    ids, reads, _ = _REAL_GUARD(driver, admission, runs=runs)
    return ids, reads, 5000.0


def test_the_record_refuses_a_walk_that_costs_far_more_than_the_one_it_timed(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cost is the only separator left: a driver can read every page and re-walk anyway.

    The ids, the pages they were read from and the page count can all be right while
    the driver's own walk pays for work the timed pages do not cover. The bound is a
    gross divergence, not a precision claim, so the record refuses only what a walk
    doing the same work cannot reach.
    """
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    monkeypatch.setattr(walk_mod, "_admitted_ids_under_record", _expensive_guard)

    with pytest.raises(RuntimeError, match="gross-divergence bound"):
        walk_mod.walk_pages(driver, admission)


def test_the_calibrated_bar_refuses_before_the_cost_bound(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk past a bar is diagnosed as a walk; the cost bound is the last resort.

    The offset cursor is far past the calibrated bars *and* slower than the timed
    walk, so both checks can fire. The record has to say what it saw first — the
    bars — and keep the cost bound for the shape whose ratios look healthy.
    """
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    monkeypatch.setattr(walk_mod, "_admitted_ids_under_record", _expensive_guard)

    with pytest.raises(RuntimeError, match="raw projection scan"):
        walk_mod.walk_pages(driver, admission, repeats=1, bars=walk_mod.WalkBars(raw=0.05, one_pass=99.0))

    with pytest.raises(RuntimeError, match="gross-divergence bound"):
        walk_mod.walk_pages(driver, admission, repeats=1)


def test_the_cost_block_publishes_the_margin_it_held() -> None:
    """The record says by how much the driver's own walk sat inside the bound."""
    inside = _walk_with_ratios((1.0,), (1.0,))
    inside_walk = walk_mod.AdmissionWalk(
        ids=inside.ids,
        per_page=inside.per_page,
        rounds=inside.rounds,
        total_ms=inside.total_ms,
        single_scan_ms=inside.single_scan_ms,
        one_pass_ids_ms=inside.one_pass_ids_ms,
        driver_walk_best_ms=95.0,
    )
    outside_walk = walk_mod.AdmissionWalk(
        ids=inside.ids,
        per_page=inside.per_page,
        rounds=inside.rounds,
        total_ms=inside.total_ms,
        single_scan_ms=inside.single_scan_ms,
        one_pass_ids_ms=inside.one_pass_ids_ms,
        driver_walk_best_ms=400.0,
    )

    block = walk_mod.cost_block(inside_walk)

    assert block["compared"] is True
    assert block["driver_walk_best_ms"] == 95.0
    assert block["timed_walk_best_ms"] == 200.0
    assert block["ratio"] == 0.47
    assert block["bar"] == walk_mod._DRIVER_WALK_BAR  # noqa: SLF001 - the published bound
    assert block["margin"] == round(walk_mod._DRIVER_WALK_BAR - 0.47, 2)  # noqa: SLF001
    assert block["within"] is True
    assert walk_mod.cost_block(outside_walk)["ratio"] == 2.0
    assert walk_mod.cost_block(outside_walk)["within"] is False
    assert walk_mod.cost_block(_walk_with_ratios((1.0,), (1.0,)))["compared"] is False


def _batches_read_admitted_ids() -> Any:
    """``_admitted_ids`` that reads every page through a method the guard does not record."""

    def admitted_ids(self: Any, admission: Any) -> list[str]:
        page_size = int(lancedb_embedded._SCAN_PAGE)
        where = self._filter_sql(admission.to_filter())
        ids: list[str] = []
        cursor: str | None = None
        while True:
            batches = self._page_query(where, cursor=cursor, columns=("chunk_id",)).to_batches()
            page = [{"chunk_id": value} for batch in batches for value in batch.column("chunk_id")]
            ids.extend(str(row["chunk_id"]) for row in page)
            if len(page) < page_size:
                return ids
            cursor = ids[-1]

    return admitted_ids


def test_the_record_names_the_unrecorded_read_instead_of_blaming_the_mirror(
    driver: LanceDbEmbeddedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page taken through another method is named, because the instrument still mirrors."""
    monkeypatch.setattr(lancedb_embedded, "_SCAN_PAGE", 2)
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    expected = driver._admitted_ids(admission)  # noqa: SLF001 - the sequence the walk must match
    mutant = _batches_read_admitted_ids()
    assert mutant(driver, admission) == expected, "the mutant returns the same ids"

    monkeypatch.setattr(LanceDbEmbeddedStore, "_admitted_ids", mutant)

    with pytest.raises(RuntimeError, match="through \\['to_batches'\\]"):
        walk_mod.walk_pages(driver, admission)


def test_the_record_publishes_the_exponent_the_gate_reads_beside_the_median_one() -> None:
    """The artifact and the gate must not quote different statistics for one claim.

    A run disturbed in one round has a median-based exponent that reads superlinear
    while its fastest rounds read linear. Both are published, the per-round walk
    times are published with them, and the shape word follows the estimate a
    disturbance cannot inflate — the one the gate reads.
    """
    small = _entry(
        name="synthetic-170000",
        shape="synthetic",
        rows=170_000,
        pages=[(None, 50_000, 60.0), ("000000049999", 50_000, 70.0), ("000000099999", 69_500, 88.0)],
        walk_ms_per_round=(215.0, 218.0, 220.0),
    )
    large = _entry(
        name="synthetic-300000",
        shape="synthetic",
        rows=300_000,
        pages=[
            (None, 50_000, 80.0),
            ("000000049999", 50_000, 81.0),
            ("000000099999", 50_000, 81.0),
            ("000000149999", 50_000, 81.0),
            ("000000199999", 50_000, 81.0),
            ("000000249999", 50_000, 82.0),
            ("000000299999", 0, 0.0),
        ],
        walk_ms_per_round=(413.0, 486.0, 500.0),
    )

    record = walk_mod.build_record([small, large], page_size=50_000)
    growth = record["growth"][0]

    assert growth["exponent"] == 1.41, "the median basis is the disturbed reading"
    assert growth["exponent_best_round"] == 1.15, "the fastest rounds are what the gate reads"
    assert "median" in growth["exponent_basis"] and "fastest round" in growth["exponent_basis"]
    assert growth["gate_bar"] == 1.35, "the bar the exponent is read against travels with it"
    assert growth["within_gate"] is True
    assert small["walk_ms_per_round"] == [215.0, 218.0, 220.0]
    assert small["walk_best_ms"] == 215.0

    verdict = record["verdict"]

    assert verdict["worst_exponent"] == 1.15
    assert verdict["worst_exponent_median"] == 1.41
    assert verdict["gate_bar"] == 1.35
    assert verdict["bands"] == {"linear_at": 1.25, "quadratic_at": 1.5}
    assert verdict["shape"] == "linear", "the shape word follows the gate's statistic"
    assert "1.15" in verdict["statement"] and "1.41" in verdict["statement"]
    assert "gate of 1.35" in verdict["statement"]

    markdown = walk_mod.render_markdown(record)
    lines = markdown.splitlines()
    shape_line = next(line for line in lines if line.startswith("- shape:"))

    assert "1.15" in shape_line and "1.41" in shape_line
    assert "gate bar 1.35" in shape_line
    assert any("the gate bar is 1.35" in line for line in lines)


def test_the_growth_gate_bar_is_published_even_when_the_gate_is_passed() -> None:
    """A reader has to see the bar beside the exponent, or 1.31 cannot be read as a pass."""
    small = _entry(name="synthetic-50000", shape="synthetic", rows=50_000, pages=[(None, 50_000, 40.0)])
    large = _entry(
        name="synthetic-150000",
        shape="synthetic",
        rows=150_000,
        pages=[(None, 50_000, 70.0), ("000000049999", 50_000, 90.0), ("000000099999", 50_000, 110.0)],
        walk_ms_per_round=(110.0, 200.0, 220.0),
    )

    record = walk_mod.build_record([small, large], page_size=50_000)
    growth = record["growth"][0]

    assert growth["exponent"] == 1.74, "the median basis reads superlinear here"
    assert growth["exponent"] > growth["gate_bar"]
    assert growth["within_gate"] is True, "the gate reads the fastest round, which passes"
    assert growth["exponent_best_round"] == 1.02
    assert growth["gate_bar"] == walk_mod.GROWTH_BAR


def test_a_two_scale_record_projects_from_the_measured_per_page_cost() -> None:
    """The projection is the measured per-page cost times a page count."""
    small = _entry(name="synthetic-50000", shape="synthetic", rows=50_000, pages=[(None, 50_000, 40.0)])
    large = _entry(
        name="synthetic-150000",
        shape="synthetic",
        rows=150_000,
        pages=[(None, 50_000, 70.0), ("000000049999", 50_000, 90.0), ("000000099999", 50_000, 110.0)],
    )

    record = walk_mod.build_record([small, large], page_size=50_000)
    verdict = record["verdict"]
    risk = verdict["page_size_risk"]

    assert record["growth"][0]["exponent_basis"].startswith("pages x")
    assert verdict["shape"] == "quadratic"
    assert risk is not None
    assert risk["pages_at_1m"] == 20
    assert risk["model"].startswith("measured per-page cost of the largest walk")
    assert risk["projected_per_page_ms"] == 90.0
    assert risk["projected_1m_ms"] == 1800.0
    assert risk["per_page_ms"] == 20.0
    assert risk["measured_1m_ms"] is None
    assert "per-page cost" in risk["statement"]
    assert "full scans" not in risk["statement"]


def test_a_single_page_walk_is_not_a_multi_page_fit() -> None:
    """A second scale whose own walk is one page cannot fit a per-page model."""
    small = _entry(name="synthetic-50000", shape="synthetic", rows=50_000, pages=[(None, 50_000, 40.0)])
    large = _entry(name="synthetic-120000", shape="synthetic", rows=120_000, pages=[(None, 50_000, 90.0)])

    record = walk_mod.build_record([small, large], page_size=50_000)

    assert record["verdict"]["page_size_risk"] is None
    assert "not measured" in record["verdict"]["statement"]


def test_the_page_fit_prices_the_pages_that_carried_rows() -> None:
    """The page a walk ends on is a probe: it carries no rows and no page cost."""
    small = _entry(name="synthetic-50000", shape="synthetic", rows=50_000, pages=[(None, 50_000, 40.0)])
    large = _entry(
        name="synthetic-300000",
        shape="synthetic",
        rows=300_000,
        pages=[
            (None, 50_000, 50.0),
            ("000000049999", 50_000, 55.0),
            ("000000099999", 50_000, 60.0),
            ("000000149999", 0, 4.0),
        ],
    )

    risk = walk_mod.build_record([small, large], page_size=50_000)["verdict"]["page_size_risk"]

    assert risk is not None
    assert risk["fitted_pages"] == 3
    assert risk["per_page_ms"] == pytest.approx(5.0)
    assert risk["intercept_ms"] == pytest.approx(50.0)
    assert risk["measured_1m_ms"] is None
    assert "floor" in risk["statement"]


def test_the_projection_is_marked_a_floor_until_a_million_rows_are_measured() -> None:
    """A projection is not a measurement: the record says which one it is."""
    small = _entry(name="synthetic-50000", shape="synthetic", rows=50_000, pages=[(None, 50_000, 40.0)])
    large = _entry(
        name="synthetic-150000",
        shape="synthetic",
        rows=150_000,
        pages=[(None, 50_000, 70.0), ("000000049999", 50_000, 90.0), ("000000099999", 50_000, 110.0)],
    )
    projected = walk_mod.build_record([small, large], page_size=50_000)["verdict"]["page_size_risk"]

    assert projected is not None
    assert projected["is_floor"] is True
    assert projected["projected_1m_ms"] > 0.0

    million = _entry(
        name="synthetic-1000000",
        shape="synthetic",
        rows=1_000_000,
        pages=[(None if index == 0 else f"{index * 50_000:012d}", 50_000, 112.0) for index in range(20)]
        + [("000000999999", 0, 8.0)],
    )
    measured = walk_mod.build_record([small, large, million], page_size=50_000)["verdict"]["page_size_risk"]

    assert measured is not None
    assert measured["is_floor"] is False
    assert measured["measured_1m_ms"] is not None


def test_the_markdown_publishes_the_rounds_the_median_rests_on() -> None:
    """The JSON carries the per-round spread and the bars; the rendered record must too."""
    corpus = _entry(name="real-corpus-copy", shape="corpus-copy", rows=21_894, pages=[(None, 21_209, 200.0)])
    synthetic = _entry(
        name="synthetic-170000",
        shape="synthetic",
        rows=170_000,
        pages=[(None, 50_000, 200.0), ("000000049999", 50_000, 210.0), ("000000099999", 69_500, 220.0)],
        bars={
            "calibrated": True,
            "raw": 1.4,
            "one_pass": 1.3,
            "measured_over_raw": 1.26,
            "measured_over_one_pass": 1.19,
            "margin_raw": 0.14,
            "margin_one_pass": 0.11,
            "within": True,
        },
        driver_cost={
            "compared": True,
            "driver_walk_best_ms": 231.0,
            "timed_walk_best_ms": 214.0,
            "ratio": 1.08,
            "bar": 1.8,
            "margin": 0.72,
            "within": True,
            "note": "a gross-divergence bound, not a precision claim",
        },
    )

    markdown = walk_mod.render_markdown(walk_mod.build_record([corpus, synthetic], page_size=50_000))
    lines = markdown.splitlines()
    header = next(line for line in lines if line.startswith("| corpus | rounds |"))

    assert "walk/scan best-worst" in header
    assert "walk/one pass best-worst" in header
    assert "raw bar" in header
    assert "margin one pass" in header

    ungated = next(
        line for line in lines if line.startswith("| real-corpus-copy | 3 |") and "ungated" in line
    )
    assert ungated.endswith("| ungated | ungated | ungated | ungated |"), ungated

    calibrated = next(
        line for line in lines if line.startswith("| synthetic-170000 | 3 |") and "| 1.4 |" in line
    )
    assert calibrated.endswith("| 1.4 | 1.3 | 0.14 | 0.11 |"), calibrated
    assert corpus["rounds"] == 3

    cost_header = next(line for line in lines if line.startswith("| corpus | driver ms |"))
    assert "fastest timed round ms" in cost_header and "bound" in cost_header
    assert any(line.startswith("| synthetic-170000 | 231.0 | 214.0 | 1.08 | 1.8 | 0.72 |") for line in lines)


def test_the_dataset_table_names_both_tombstone_scopes() -> None:
    """A tombstone figure without its scope cannot be interpreted by a reader.

    The baseline publishes both: the rows deleted in fragments the served
    version still owns, and the rows in every deletion file the directory holds.
    """
    corpus = _entry(name="real-corpus-copy", shape="corpus-copy", rows=21_894, pages=[(None, 21_209, 200.0)])
    corpus["dataset"]["live_deleted_rows"] = 76_119  # type: ignore[index]
    corpus["dataset"]["deleted_rows_all_files"] = 445_008  # type: ignore[index]

    markdown = walk_mod.render_markdown(walk_mod.build_record([corpus], page_size=50_000))
    lines = markdown.splitlines()

    header = next(line for line in lines if line.startswith("| corpus | rows | live fragments |"))
    assert "deleted rows (served fragments)" in header
    assert "deleted rows (all deletion files)" in header
    row = next(line for line in lines if line.startswith("| real-corpus-copy | 21894 |") and "76,119" in line)
    assert "| 76,119 | 445,008 |" in row, row


def test_the_page_fit_publishes_a_falling_page_cost_as_it_is_measured() -> None:
    """A negative slope is what the pages measured, not a signal to flatten."""
    small = _entry(name="synthetic-50000", shape="synthetic", rows=50_000, pages=[(None, 50_000, 40.0)])
    large = _entry(
        name="synthetic-150000",
        shape="synthetic",
        rows=150_000,
        pages=[(None, 50_000, 60.0), ("000000049999", 50_000, 55.0), ("000000099999", 50_000, 50.0)],
    )

    risk = walk_mod.build_record([small, large], page_size=50_000)["verdict"]["page_size_risk"]

    assert risk is not None
    assert risk["per_page_ms"] == pytest.approx(-5.0)
    assert risk["intercept_ms"] == pytest.approx(60.0)
    # The projection carries the measured per-page cost, not the slope 20 pages out.
    assert risk["projected_per_page_ms"] == pytest.approx(55.0)
    assert risk["projected_1m_ms"] == 1100.0


def test_the_record_publishes_the_measured_million_beside_the_projection() -> None:
    """A million rows that were measured are published as measured, not as a fit."""
    small = _entry(
        name="synthetic-170000",
        shape="synthetic",
        rows=170_000,
        pages=[(None, 50_000, 50.0), ("000000049999", 50_000, 52.0), ("000000099999", 50_000, 54.0)],
    )
    large = _entry(
        name="synthetic-300000",
        shape="synthetic",
        rows=300_000,
        pages=[
            (None, 50_000, 50.0),
            ("000000049999", 50_000, 52.0),
            ("000000099999", 50_000, 54.0),
            ("000000149999", 50_000, 56.0),
            ("000000199999", 50_000, 58.0),
            ("000000249999", 50_000, 60.0),
            ("000000299999", 0, 4.0),
        ],
    )
    million = _entry(
        name="synthetic-1000000",
        shape="synthetic",
        rows=1_000_000,
        pages=[(None if index == 0 else f"{index * 50_000:012d}", 50_000, 112.0) for index in range(20)]
        + [("000000999999", 0, 8.0)],
    )

    risk = walk_mod.build_record([small, large, million], page_size=50_000)["verdict"]["page_size_risk"]

    assert risk is not None
    assert risk["fitted_from"]["rows"] == 1_000_000
    assert risk["measured_1m_ms"] == 2248.0
    assert risk["projected_1m_ms"] == 2240.0
    assert risk["projected_per_page_ms"] == 112.0
    assert "measured" in risk["statement"]

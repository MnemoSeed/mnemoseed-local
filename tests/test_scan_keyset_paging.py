"""The admission walk and the face build read every row once.

``_admitted_ids`` and ``_build_face`` page an id-ordered projection scan. An
offset cursor makes every page re-scan the table from the top, so a walk of ``k``
pages pays ``k`` scans; a cursor on the ordering key makes each page read only
the rows past it. The oracle is one unbounded ordered scan: same ids, same order,
no row read twice — and a walk that costs about what one scan costs. The one-pass
invariants carry the defect; the cost gates are calibrated per scale, published
against two baselines of the same table, and read as the least paired ratio of the
rounds whose baseline prices the table, so a stall on the denominator and a load
on the walk each stay out of the estimate. The growth gate reads the walk's cost
against the raw scan of the same table at each scale, so a host slower at one
moment cannot move it.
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

#: The bars come from the instrument (``walk_mod.calibrated_bars``) so the numbers this
#: gate reads are the published ones. The instrument calibrates them on a run's median
#: ratio and publishes that median, while this test gates the least fair paired ratio,
#: which read 0.76-0.98x of the median across the measured runs: the constants agree and
#: the gate is the looser quantity of the two. The growth bar is the instrument's
#: published constant; this test gates the baseline-normalised exponent while the
#: instrument publishes the absolute one. Read against each table's own scan, the offset
#: cursor's growth over the two scales is ``log(3.06 / 2.11) / log(300k / 170k) ~ 0.66``,
#: inside the growth bar: the growth gate carries none of that defect and the per-scale
#: bars refuse it (2.11x and 3.06x against 1.65 and 1.75).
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


#: The floor a gate ratio must clear to speak: the walk reads every row the one
#: scan reads, page by page, so a ratio far below parity means the baseline round
#: was mismeasured. Without the floor a denominator inflated in every round would
#: read an over-budget walk as healthy instead of refusing the measurement.
_BASELINE_FLOOR = 0.5

#: A baseline round this many times the cheapest baseline of its side is a stall,
#: not a price of the table. Every round's paired ratio is still published, but
#: the gate reads the rounds whose baseline prices the table. The baseline rounds of
#: one run spread 1.09-1.42x here (quiet, both scales), and under pinned contention
#: the bound has dropped three rounds of five.
_BASELINE_STALL = 1.5


def _paired_ratios(walk_ms: tuple[float, ...], baseline_ms: tuple[float, ...]) -> tuple[float, ...]:
    """One walk-to-baseline ratio per round: the only comparison the table supports."""
    return tuple(walk / baseline for walk, baseline in zip(walk_ms, baseline_ms, strict=True))


def _fair_ratios(walk_ms: tuple[float, ...], baseline_ms: tuple[float, ...]) -> tuple[float, ...]:
    """Paired ratios of the rounds whose baseline prices the table, not a stall."""
    bound = min(baseline_ms) * _BASELINE_STALL
    return tuple(
        walk / baseline for walk, baseline in zip(walk_ms, baseline_ms, strict=True) if baseline <= bound
    )


def _ratios_text(ratios: tuple[float, ...]) -> str:
    return "[" + ", ".join(f"{ratio:.2f}" for ratio in ratios) + "]"


@dataclass(frozen=True)
class _CostRounds:
    """The walk and both baselines, one interleaved sample per round.

    Each round pays the walk and the two baselines on the same table, so a ratio
    is only meaningful within a round: the cheapest walk and the cheapest scan can
    come from different rounds, and dividing one by the other flatters the walk.

    The gate reads the least paired ratio of the rounds that price the table. A
    disturbance only adds time, so the cheapest baseline rounds are the table's own
    price and a round whose baseline is more than ``_BASELINE_STALL`` times the
    cheapest is a stall that prices nothing; among the rounds that remain, the least
    paired ratio is the estimate a load on the walk cannot inflate, where the median
    is read off whichever rounds the load happened to hit. A systematic inflation of
    the baseline in every round is inside the gate's tolerance unless the floor
    refuses it, and under sustained contention the estimate itself gets noisy: the
    deterministic invariants above carry the defect, and the bars are the guard.

    Two edges the bound leaves open. A baseline stalled by less than the bound stays
    in and reads as a lower ratio, so one round stalled by 1.28-1.50x hides a walk
    that is over its bar in every round. And the cheapest baseline sets the bound, so
    one scan round far faster than the rest drops the others as stalls and a healthy
    walk fails against that one round. Both are pinned by scripted rounds below.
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
    def raw_median_ms(self) -> float:
        return statistics.median(self.raw_ms)

    @property
    def raw_best_ms(self) -> float:
        """The least contaminated round's raw scan, the baseline the growth claim divides by."""
        return min(self.raw_ms)

    @property
    def raw_ratios(self) -> tuple[float, ...]:
        """Each round's walk-to-raw-scan ratio, stalled baselines included."""
        return _paired_ratios(self.walk_ms, self.raw_ms)

    @property
    def one_pass_ratios(self) -> tuple[float, ...]:
        """Each round's walk-to-one-pass ratio, stalled baselines included."""
        return _paired_ratios(self.walk_ms, self.one_pass_ms)

    @property
    def fair_raw_ratios(self) -> tuple[float, ...]:
        """The rounds whose raw scan prices the table: the gate reads these."""
        return _fair_ratios(self.walk_ms, self.raw_ms)

    @property
    def fair_one_pass_ratios(self) -> tuple[float, ...]:
        """The rounds whose one pass prices the table: the gate reads these."""
        return _fair_ratios(self.walk_ms, self.one_pass_ms)

    @property
    def over_raw(self) -> float:
        """The least paired walk-to-raw-scan ratio of the rounds that price the table."""
        return min(self.fair_raw_ratios)

    @property
    def over_one_pass(self) -> float:
        """The least paired walk-to-one-pass ratio of the rounds that price the table."""
        return min(self.fair_one_pass_ratios)

    def report(self) -> str:
        one_pass_median = statistics.median(self.one_pass_ms)
        return (
            f"walk {self.walk_median_ms:.1f} ms (best {self.walk_best_ms:.1f} ms), raw"
            f" {self.raw_median_ms:.1f} ms (best {self.raw_best_ms:.1f} ms), one pass"
            f" {one_pass_median:.1f} ms: least fair {self.over_raw:.2f}x raw of"
            f" {len(self.fair_raw_ratios)} rounds {_ratios_text(self.raw_ratios)}"
            f" (median {statistics.median(self.raw_ratios):.2f}x), least fair"
            f" {self.over_one_pass:.2f}x one pass of {len(self.fair_one_pass_ratios)} rounds"
            f" {_ratios_text(self.one_pass_ratios)}"
            f" (median {statistics.median(self.one_pass_ratios):.2f}x)"
        )


def _assert_within_bars(rounds: _CostRounds, bars: walk_mod.WalkBars) -> None:
    """The gate both bars apply: the least fair paired ratio inside its bar, above the floor.

    The floor is what refuses a baseline inflated in every round: without it a stalled
    denominator reads an over-budget walk as healthy in the least ratio the gate reads.
    """
    raw, one_pass = bars.raw, bars.one_pass
    assert raw is not None and one_pass is not None, "both bars are calibrated at this scale"
    assert _BASELINE_FLOOR <= rounds.over_raw <= raw, rounds.report()
    assert _BASELINE_FLOOR <= rounds.over_one_pass <= one_pass, rounds.report()


def _growth_exponent(small_ratio: float, large_ratio: float, *, small_rows: int, large_rows: int) -> float:
    """Row-count exponent between a ratio at one scale and the same ratio at the other."""
    return math.log(large_ratio / small_ratio) / math.log(large_rows / small_rows)


def _normalised_growth_exponent(
    small: _CostRounds, large: _CostRounds, *, small_rows: int, large_rows: int
) -> float:
    """Growth of the walk's cost against the raw scan of its own table.

    Each scale divides the walk's best round by the raw scan of the same table, so a
    host slower at one moment moves both sides of that table's ratio together; what is
    left is how far the walk's cost outgrows the baseline it is read against.

    The cheapest walk and the cheapest scan can come from different rounds, so that
    ratio reads below the ratio of the round holding the cheapest scan: the divisor is
    lenient, and the per-scale bars are what read the paired ratios (the least fair of
    the rounds that price the table).
    """
    return _growth_exponent(
        small.walk_best_ms / small.raw_best_ms,
        large.walk_best_ms / large.raw_best_ms,
        small_rows=small_rows,
        large_rows=large_rows,
    )


def _absolute_growth_exponent(
    small: _CostRounds, large: _CostRounds, *, small_rows: int, large_rows: int
) -> float:
    """Growth of the walk's own wall time between two scales, published and not gated."""
    return math.log(large.walk_best_ms / small.walk_best_ms) / math.log(large_rows / small_rows)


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


def _assert_the_walk_reads_every_row_once(
    store: LanceDbEmbeddedStore, *, rows: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No offsets, every row once, one probe page, and the scan's own ids in its order."""
    offsets = _record_offsets(monkeypatch)
    expected = [str(row["chunk_id"]) for row in _single_scan(store, limit=rows)]
    pages = _record_pages(monkeypatch)

    ids = store._admitted_ids(_admission())  # noqa: SLF001
    page_bound = lancedb_embedded._SCAN_PAGE  # noqa: SLF001 - the walk's own page size

    assert offsets == []
    assert sum(pages) == len(ids) == rows
    assert max(pages) <= page_bound
    assert len(pages) == rows // page_bound + 1, "the rows' pages plus the probe that ends them"
    assert ids == expected


def test_the_walk_of_170k_rows_holds_the_one_pass_invariants(
    large_uri: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pass, not one scan per page: no offsets, every row once, one probe page.

    The bars below price the walk; this is what carries the defect: an offset
    cursor re-reads rows at every boundary, so the pages either repeat ids or ask
    the engine to skip them.
    """
    _assert_the_walk_reads_every_row_once(_store(large_uri), rows=_LARGE_ROWS, monkeypatch=monkeypatch)


def test_the_walk_of_300k_rows_holds_the_one_pass_invariants(
    huge_uri: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 300k table carries the same one-pass proof as the 170k table."""
    _assert_the_walk_reads_every_row_once(_store(huge_uri), rows=_HUGE_ROWS, monkeypatch=monkeypatch)


def test_the_walk_of_170k_rows_stays_within_the_calibrated_bars(large_cost: _CostRounds) -> None:
    bars = walk_mod.calibrated_bars("synthetic", _LARGE_ROWS, int(lancedb_embedded._SCAN_PAGE))

    assert bars is not None
    assert large_cost.ids == large_cost.scan_ids
    assert len(large_cost.walk_ms) == 5
    _assert_within_bars(large_cost, bars)


def test_the_walk_of_300k_rows_stays_within_its_bars_and_its_growth(
    large_cost: _CostRounds, huge_cost: _CostRounds
) -> None:
    bars = walk_mod.calibrated_bars("synthetic", _HUGE_ROWS, int(lancedb_embedded._SCAN_PAGE))

    assert bars is not None
    growth = _normalised_growth_exponent(large_cost, huge_cost, small_rows=_LARGE_ROWS, large_rows=_HUGE_ROWS)
    absolute = _absolute_growth_exponent(large_cost, huge_cost, small_rows=_LARGE_ROWS, large_rows=_HUGE_ROWS)
    assert huge_cost.ids == huge_cost.scan_ids
    _assert_within_bars(huge_cost, bars)
    assert growth <= _GROWTH_BAR, (
        f"normalised {growth:.2f} (absolute {absolute:.2f}): {large_cost.report()} -> {huge_cost.report()}"
    )


def test_the_growth_bar_reads_the_least_contaminated_round() -> None:
    """A disturbed round must not decide the growth claim: the medians already do.

    The minimum of each table's rounds is the estimate a disturbance cannot inflate,
    while the medians move with it. Read against each table's own raw scan, the
    disturbed table's medians outgrow their baseline while the best rounds do not.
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
    normalised = _normalised_growth_exponent(quiet, disturbed, small_rows=_LARGE_ROWS, large_rows=_HUGE_ROWS)
    normalised_median = _growth_exponent(
        quiet.walk_median_ms / quiet.raw_median_ms,
        disturbed.walk_median_ms / disturbed.raw_median_ms,
        small_rows=_LARGE_ROWS,
        large_rows=_HUGE_ROWS,
    )

    assert median > _GROWTH_BAR, "the median of a disturbed run reads as superlinear"
    assert best <= _GROWTH_BAR
    assert normalised_median > _GROWTH_BAR, "the normalised median reads past the gate too"
    assert normalised <= _GROWTH_BAR


def _scripted_rounds(
    *, walk_ms: tuple[float, ...], raw_ms: tuple[float, ...], one_pass_ms: tuple[float, ...]
) -> _CostRounds:
    return _CostRounds(walk_ms=walk_ms, raw_ms=raw_ms, one_pass_ms=one_pass_ms, ids=(), scan_ids=())


def _bars(rows: int) -> walk_mod.WalkBars:
    bars = walk_mod.calibrated_bars("synthetic", rows, int(lancedb_embedded._SCAN_PAGE))
    assert bars is not None
    assert bars.raw is not None and bars.one_pass is not None
    return bars


#: Honest rounds at 170k and at 300k: the walk reads the rows the scan reads and
#: pays the page queries on top, so both paired ratios sit inside the bars.
_QUIET_LARGE_WALK_MS = (238.0, 240.0, 242.0, 239.0, 241.0)
_QUIET_LARGE_RAW_MS = (180.0, 181.0, 182.0, 183.0, 184.0)
_QUIET_LARGE_ONE_PASS_MS = (192.0, 194.0, 196.0, 198.0, 200.0)
_QUIET_HUGE_WALK_MS = (468.0, 472.0, 470.0, 474.0, 469.0)
_QUIET_HUGE_RAW_MS = (300.0, 301.0, 302.0, 303.0, 304.0)
_QUIET_HUGE_ONE_PASS_MS = (320.0, 322.0, 324.0, 326.0, 328.0)

#: The 170k table with a walk at 1.9x its raw scan in every round: past the 1.65 bar.
_OVER_BUDGET_WALK_MS = (342.0, 344.0, 342.0, 348.0, 350.0)

#: A cache or scheduler stall on one read: a denominator inflated past every ratio.
_STALLED_MS = 7_200.0


def _quiet_rounds() -> tuple[_CostRounds, _CostRounds]:
    """The scripted honest rounds at both scales."""
    return (
        _scripted_rounds(
            walk_ms=_QUIET_LARGE_WALK_MS,
            raw_ms=_QUIET_LARGE_RAW_MS,
            one_pass_ms=_QUIET_LARGE_ONE_PASS_MS,
        ),
        _scripted_rounds(
            walk_ms=_QUIET_HUGE_WALK_MS,
            raw_ms=_QUIET_HUGE_RAW_MS,
            one_pass_ms=_QUIET_HUGE_ONE_PASS_MS,
        ),
    )


def test_a_scripted_quiet_pair_holds_the_bars_and_the_growth_gate() -> None:
    """Scripted rounds of an honest walk: both bars and the growth gate hold."""
    large, huge = _quiet_rounds()

    _assert_within_bars(large, _bars(_LARGE_ROWS))
    _assert_within_bars(huge, _bars(_HUGE_ROWS))
    assert (
        _normalised_growth_exponent(large, huge, small_rows=_LARGE_ROWS, large_rows=_HUGE_ROWS) <= _GROWTH_BAR
    )


def test_a_scripted_stalled_raw_baseline_round_cannot_mask_an_over_budget_walk() -> None:
    """Four rounds past the bar and one stalled raw scan: the gate still refuses the walk."""
    bars = _bars(_LARGE_ROWS)
    stalled = _scripted_rounds(
        walk_ms=_OVER_BUDGET_WALK_MS,
        raw_ms=_QUIET_LARGE_RAW_MS[:-1] + (_STALLED_MS,),
        one_pass_ms=_QUIET_LARGE_ONE_PASS_MS,
    )

    assert min(stalled.raw_ratios) < _BASELINE_FLOOR, (
        "the stalled round reads as a vanished ratio, which is the masking this gate must survive"
    )
    assert stalled.over_raw > bars.raw, stalled.report()
    assert stalled.over_one_pass > bars.one_pass, stalled.report()


def test_a_scripted_stalled_one_pass_baseline_round_cannot_mask_an_over_budget_walk() -> None:
    """The same stall on the like-for-like baseline is refused the same way."""
    bars = _bars(_LARGE_ROWS)
    stalled = _scripted_rounds(
        walk_ms=_OVER_BUDGET_WALK_MS,
        raw_ms=_QUIET_LARGE_RAW_MS,
        one_pass_ms=_QUIET_LARGE_ONE_PASS_MS[:-1] + (_STALLED_MS,),
    )

    assert min(stalled.one_pass_ratios) < _BASELINE_FLOOR
    assert stalled.over_one_pass > bars.one_pass, stalled.report()


def test_a_scripted_minority_of_stalled_baseline_rounds_cannot_mask_an_over_budget_walk() -> None:
    """The gate tolerates a stalled baseline round, not half the run: two of five still fail."""
    bars = _bars(_LARGE_ROWS)
    stalled = _scripted_rounds(
        walk_ms=_OVER_BUDGET_WALK_MS,
        raw_ms=_QUIET_LARGE_RAW_MS[:2] + (_STALLED_MS, _STALLED_MS, _QUIET_LARGE_RAW_MS[4]),
        one_pass_ms=_QUIET_LARGE_ONE_PASS_MS[:2] + (_STALLED_MS, _STALLED_MS, _QUIET_LARGE_ONE_PASS_MS[4]),
    )

    assert sum(ratio < _BASELINE_FLOOR for ratio in stalled.raw_ratios) == 2
    assert stalled.over_raw > bars.raw, stalled.report()
    assert stalled.over_one_pass > bars.one_pass, stalled.report()


def test_a_scripted_baseline_stalled_in_every_round_is_refused_by_the_floor() -> None:
    """Gross inflation on the denominator is refused, not read as a healthy walk.

    A baseline inflated in every round slips the over-budget walk under its bar from
    about 1.2x inflation on, and the floor refuses it once the ratio falls below half
    of parity, which gross inflation of about 3.8x reaches. Inflation between the two
    reads as inside the bar, which this gate does not refuse.
    """
    bars = _bars(_LARGE_ROWS)
    stalled = _scripted_rounds(
        walk_ms=_OVER_BUDGET_WALK_MS,
        raw_ms=tuple(value * 40.0 for value in _QUIET_LARGE_RAW_MS),
        one_pass_ms=tuple(value * 40.0 for value in _QUIET_LARGE_ONE_PASS_MS),
    )

    assert stalled.over_raw <= bars.raw, "the bar alone reads the over-budget walk as healthy"
    assert stalled.over_one_pass <= bars.one_pass
    assert stalled.over_raw < _BASELINE_FLOOR, stalled.report()
    with pytest.raises(AssertionError):
        _assert_within_bars(stalled, bars)


def test_a_scripted_stalled_walk_round_cannot_lift_a_healthy_walk_over_its_bar() -> None:
    """One stalled walk round raises the average over rounds, never the gate's ratio."""
    bars = _bars(_LARGE_ROWS)
    stalled = _scripted_rounds(
        walk_ms=_QUIET_LARGE_WALK_MS[:-1] + (_STALLED_MS,),
        raw_ms=_QUIET_LARGE_RAW_MS,
        one_pass_ms=_QUIET_LARGE_ONE_PASS_MS,
    )

    assert max(stalled.raw_ratios) > bars.raw, "the stalled round reads past the bar"
    assert statistics.fmean(stalled.raw_ratios) > bars.raw, "an average over the rounds would fail the walk"
    _assert_within_bars(stalled, bars)


def test_a_scripted_stalled_baseline_round_beside_four_healthy_rounds_still_passes() -> None:
    """The stall the gate must survive cannot fail a walk that is inside its bar."""
    bars = _bars(_LARGE_ROWS)
    stalled = _scripted_rounds(
        walk_ms=_QUIET_LARGE_WALK_MS,
        raw_ms=_QUIET_LARGE_RAW_MS[:-1] + (_STALLED_MS,),
        one_pass_ms=_QUIET_LARGE_ONE_PASS_MS[:-1] + (_STALLED_MS,),
    )

    assert min(stalled.raw_ratios) < _BASELINE_FLOOR
    _assert_within_bars(stalled, bars)


def test_a_scripted_mild_baseline_stall_is_dropped_rather_than_deciding_the_gate() -> None:
    """A baseline round just past the stall bound prices nothing: the walk is still refused.

    The stalled round's own ratio reads inside the bar, so a gate that read every
    round would pass the walk; the rounds whose baseline prices the table refuse it.
    """
    bars = _bars(_LARGE_ROWS)
    stalled = _scripted_rounds(
        walk_ms=_OVER_BUDGET_WALK_MS,
        raw_ms=_QUIET_LARGE_RAW_MS[:-1] + (_QUIET_LARGE_RAW_MS[-1] * _BASELINE_STALL * 1.05,),
        one_pass_ms=_QUIET_LARGE_ONE_PASS_MS[:-1] + (_QUIET_LARGE_ONE_PASS_MS[-1] * _BASELINE_STALL * 1.05,),
    )

    assert len(stalled.fair_raw_ratios) == len(_OVER_BUDGET_WALK_MS) - 1, "the stalled round prices nothing"
    assert len(stalled.fair_one_pass_ratios) == len(_OVER_BUDGET_WALK_MS) - 1
    assert min(stalled.raw_ratios) < bars.raw < stalled.over_raw, stalled.report()
    assert min(stalled.one_pass_ratios) < bars.one_pass < stalled.over_one_pass, stalled.report()


def test_a_scripted_baseline_round_at_the_stall_bound_still_prices_the_table() -> None:
    """The bound is inclusive: a baseline exactly ``_BASELINE_STALL`` times the cheapest stays in."""
    bars = _bars(_LARGE_ROWS)
    boundary_raw = _QUIET_LARGE_RAW_MS[:-1] + (_QUIET_LARGE_RAW_MS[0] * _BASELINE_STALL,)
    boundary_one_pass = _QUIET_LARGE_ONE_PASS_MS[:-1] + (_QUIET_LARGE_ONE_PASS_MS[0] * _BASELINE_STALL,)
    boundary = _scripted_rounds(
        walk_ms=_QUIET_LARGE_WALK_MS, raw_ms=boundary_raw, one_pass_ms=boundary_one_pass
    )

    assert len(boundary.fair_raw_ratios) == len(_QUIET_LARGE_WALK_MS)
    assert len(boundary.fair_one_pass_ratios) == len(_QUIET_LARGE_WALK_MS)
    _assert_within_bars(boundary, bars)


def test_a_scripted_sub_threshold_stall_lets_the_offset_defect_read_inside_the_bar() -> None:
    """A single baseline round stalled under the bound is kept, and the defect hides behind it.

    The offset cursor's walk is 2.11x its raw scan in every round. One round's baseline
    stalled by 1.45x stays inside ``_BASELINE_STALL``, its own ratio of 1.46x is the
    least fair one, and the wall-clock gate reads the defect as healthy. The one-pass
    invariants and the page spies are what refuse it; this pins the window as a stated
    limit of the stall bound rather than a slip.
    """
    bars = _bars(_LARGE_ROWS)
    offset_walk = tuple(2.11 * value for value in _QUIET_LARGE_RAW_MS)
    stalled = _scripted_rounds(
        walk_ms=offset_walk,
        raw_ms=(261.0, 181.0, 182.0, 183.0, 184.0),
        one_pass_ms=(273.0, 193.0, 194.0, 195.0, 196.0),
    )

    assert len(stalled.fair_raw_ratios) == len(offset_walk), "a stall under the bound is not dropped"
    assert statistics.median(stalled.raw_ratios) > bars.raw, "the median paired ratio refuses the defect"
    assert _BASELINE_FLOOR <= stalled.over_raw <= bars.raw, stalled.report()
    assert _BASELINE_FLOOR <= stalled.over_one_pass <= bars.one_pass, stalled.report()
    _assert_within_bars(stalled, bars)


def test_a_scripted_fast_baseline_round_collapses_the_priced_rounds_and_fails_a_healthy_walk() -> None:
    """One scan round 1.6x faster than the rest is the bound's other edge.

    The cheapest baseline sets the stall bound, so that one fast round drops the other
    four as if they were stalls and the walk is read against it alone: a healthy walk
    reads 2.12x and fails the bar. The gate fails closed here.
    """
    bars = _bars(_LARGE_ROWS)
    fast = _scripted_rounds(
        walk_ms=_QUIET_LARGE_WALK_MS,
        raw_ms=(112.5, 181.0, 182.0, 183.0, 184.0),
        one_pass_ms=(124.5, 193.0, 194.0, 195.0, 196.0),
    )

    assert len(fast.fair_raw_ratios) == 1, "the fast round sets the bound and the rest drop out"
    assert len(fast.fair_one_pass_ratios) == 1
    assert fast.over_raw > bars.raw, fast.report()
    assert fast.over_one_pass > bars.one_pass, fast.report()
    with pytest.raises(AssertionError):
        _assert_within_bars(fast, bars)


def test_a_scripted_load_burst_on_the_walk_holds_the_bars_the_median_paired_would_fail() -> None:
    """A burst that delays the walk in a majority of rounds is load, not divergence.

    The rounds and the bar are the run a shared runner produced: three walk rounds
    pay about 35% more while the scans price the table as usual, so the median
    paired ratio reads 1.68x and the rounds that price the table read 1.31x.
    """
    bars = _bars(_LARGE_ROWS)
    burst = _scripted_rounds(
        walk_ms=(332.5, 245.1, 320.0, 247.4, 339.5),
        raw_ms=(192.5, 186.4, 190.6, 189.3, 194.0),
        one_pass_ms=(216.5, 210.4, 214.6, 213.3, 218.0),
    )

    assert len(burst.fair_raw_ratios) == len(_OVER_BUDGET_WALK_MS), "load is not a stalled baseline"
    assert statistics.median(burst.raw_ratios) > bars.raw, "the median paired ratio reads as divergence"
    _assert_within_bars(burst, bars)


def test_a_scripted_pair_on_a_slower_host_holds_the_normalised_growth_gate() -> None:
    """The growth gate reads each table against its own scan, not one host against another.

    The 300k rounds are measured on a host about 1.2x slower than the quiet 170k rounds,
    so the walk's own wall time grows past the absolute bar; read against each table's
    own raw scan, it is the same walk.
    """
    large, _ = _quiet_rounds()
    huge = _scripted_rounds(
        walk_ms=(555.0, 560.0, 556.0, 558.0, 557.0),
        raw_ms=(420.0, 421.0, 422.0, 423.0, 424.0),
        one_pass_ms=(440.0, 442.0, 444.0, 446.0, 448.0),
    )
    absolute = _absolute_growth_exponent(large, huge, small_rows=_LARGE_ROWS, large_rows=_HUGE_ROWS)
    normalised = _normalised_growth_exponent(large, huge, small_rows=_LARGE_ROWS, large_rows=_HUGE_ROWS)

    assert absolute > _GROWTH_BAR, f"the slower host reads as superlinear growth: {absolute:.2f}"
    assert normalised <= _GROWTH_BAR, f"normalised {normalised:.2f} reads the same walk at both scales"
    _assert_within_bars(huge, _bars(_HUGE_ROWS))


def test_a_scripted_disturbed_but_linear_pair_passes_on_its_least_fair_ratio() -> None:
    """A disturbance that stalls the table's price in some rounds is not the walk's cost.

    The absolute medians read as superlinear growth, which is the disturbance and not
    the walk; the rounds whose baseline prices the table, and the best round of each
    table, stay inside the bars.
    """
    large, _ = _quiet_rounds()
    huge = _scripted_rounds(
        walk_ms=(468.0, 1500.0, 1600.0, 1560.0, 470.0),
        raw_ms=(300.0, 960.0, 1030.0, 1010.0, 302.0),
        one_pass_ms=(320.0, 980.0, 1050.0, 1030.0, 322.0),
    )

    assert huge.walk_median_ms > 3.0 * huge.walk_best_ms, "the run reads as disturbed"
    assert len(huge.fair_raw_ratios) == 2, "the stalled baselines price nothing"
    _assert_within_bars(huge, _bars(_HUGE_ROWS))
    median_growth = math.log(huge.walk_median_ms / large.walk_median_ms) / math.log(_HUGE_ROWS / _LARGE_ROWS)
    assert median_growth > _GROWTH_BAR, "a growth claim read off the medians fails the run"
    assert (
        _normalised_growth_exponent(large, huge, small_rows=_LARGE_ROWS, large_rows=_HUGE_ROWS) <= _GROWTH_BAR
    )


def test_a_scripted_offset_cursor_walk_fails_the_calibrated_bars() -> None:
    """The offset cursor's measured multiples of the raw scan are past both bars."""
    large_bars = _bars(_LARGE_ROWS)
    huge_bars = _bars(_HUGE_ROWS)
    offset_at_large = 2.11
    offset_at_huge = 3.06
    large = _scripted_rounds(
        walk_ms=tuple(offset_at_large * value for value in _QUIET_LARGE_RAW_MS),
        raw_ms=_QUIET_LARGE_RAW_MS,
        one_pass_ms=_QUIET_LARGE_ONE_PASS_MS,
    )
    huge = _scripted_rounds(
        walk_ms=tuple(offset_at_huge * value for value in _QUIET_HUGE_RAW_MS),
        raw_ms=_QUIET_HUGE_RAW_MS,
        one_pass_ms=_QUIET_HUGE_ONE_PASS_MS,
    )

    assert large.over_raw > large_bars.raw, large.report()
    assert large.over_one_pass > large_bars.one_pass, large.report()
    assert huge.over_raw > huge_bars.raw, huge.report()
    assert huge.over_one_pass > huge_bars.one_pass, huge.report()


def test_a_scripted_defect_that_outgrows_its_baseline_fails_the_normalised_growth_gate() -> None:
    """A walk whose cost pulls away from its own table's scan as rows grow is refused."""
    large_bars = _bars(_LARGE_ROWS)
    huge_bars = _bars(_HUGE_ROWS)
    large = _scripted_rounds(
        walk_ms=(400.0, 404.0, 402.0, 406.0, 401.0),
        raw_ms=_QUIET_LARGE_RAW_MS,
        one_pass_ms=_QUIET_LARGE_ONE_PASS_MS,
    )
    huge = _scripted_rounds(
        walk_ms=(1500.0, 1510.0, 1505.0, 1515.0, 1502.0),
        raw_ms=_QUIET_HUGE_RAW_MS,
        one_pass_ms=_QUIET_HUGE_ONE_PASS_MS,
    )

    assert large.over_raw > large_bars.raw, large.report()
    assert huge.over_raw > huge_bars.raw, huge.report()
    assert (
        _normalised_growth_exponent(large, huge, small_rows=_LARGE_ROWS, large_rows=_HUGE_ROWS) > _GROWTH_BAR
    )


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

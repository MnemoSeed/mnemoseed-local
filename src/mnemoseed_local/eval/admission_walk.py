"""Admission pagination cost (eval, storage kernel S5b, U4).

The exact scan's admission step returns ids only, but it pages: ``ORDER BY
chunk_id LIMIT page_size``, each page starting past the last id it read. The
page cost is what decides whether that walk is one pass over the table or a
re-scan of everything before every boundary, and only a measurement separates
the two: an offset cursor re-scans from the top on every page (cost growing with
the row count twice over), a cursor on the ordering key reads only the rows past
it. This instrument times the driver's own page query — the page it publishes is
the page the driver asks for and reads — on a real corpus copy, and on synthetic
tables of the rebuilt shape at the row counts the trigger rules consider. The
guard's last resort is cost: a driver that materializes every correct page and
then re-walks the table another way returns the same ids over the same pages, so
only the gross divergence between its own walk and the timed one separates it.

The cost is published against two baselines of the same table: the raw
projection scan, and that same scan converted to ids the way the walk converts
them. The second is the like-for-like one — the walk's own id extraction is
charged to the baseline too — and the first keeps the raw read visible. Each
round pays the walk and both baselines, so a ratio is formed inside one round and
published as the median over rounds; the baselines themselves are published as
their own medians. Every walk publishes the rounds behind those medians, its best
and worst round, and — where the shape and row count are calibrated — the bar and
the margin the run held against it.

The synthetic tables are a fresh temp home each run: the real schema, a dim-64
dense vector and none of the content columns, which is all an id projection scan
can read. Nothing here writes to a corpus copy's dataset or to the installed
runtime: the installed runtime and anything under it are refused by name first,
and a home carrying a daemon's boot markers is measured with a warning, because a
copy of a serving home carries them by construction.

Command line: ``python -m mnemoseed_local.eval.admission_walk --home <copy>
--synthetic 170000 300000 --out eval``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import mnemoseed_local.config as config_module
from mnemoseed_local.eval.read_path_parity import (
    pin_config_home,
    refuse_installed_home,
    require_isolated,
    restore_config_home,
)
from mnemoseed_local.eval.record_files import write_record

if TYPE_CHECKING:
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
    from mnemoseed_local.storage.ports import StaticAdmission

__all__ = [
    "AdmissionWalk",
    "PageTiming",
    "WalkBars",
    "WalkRound",
    "bars_block",
    "calibrated_bars",
    "measure_home",
    "measure_synthetic",
    "walk_pages",
]

_PROFILE = "default"

#: Dense width of a synthetic table: the projection scan reads ids only, so the
#: vector width is what makes the table the rebuilt shape without the 5 GB cost.
_SYNTHETIC_DIMENSIONS = 64

#: Rows written per table append while building a synthetic home.
_SYNTHETIC_BATCH = 20_000

#: Rows per synthetic table when no row counts are given on the command line.
_DEFAULT_SYNTHETIC_ROWS = (170_000, 300_000)

#: The candidate window the read path hydrates: ``max(top_k * 4, top_k + 50)``
#: for the shipped top_k of 20.
_HYDRATION_WINDOW = 80

#: The row count the measured per-page cost is projected to.
_MILLION_ROWS = 1_000_000

#: The gross-divergence bound on the driver's own admission walk against the timed one.
#:
#: Both sides are the fastest of their runs — the driver's walk is repeated exactly as
#: often as the timed walk — because one run against the fastest of five inflates the
#: ratio on a loaded host, and a defect inside ``_page_query`` makes both sides take the
#: same slow path, where a single sample reads as a divergence that is not there. With
#: like compared with like an honest driver measures 0.93-1.09 over six walks on this
#: machine, while a driver that materializes every correct page and then pages by OFFSET
#: does the walk twice and measures 2.66-2.84: the bound sits 1.65x above the worst
#: honest reading, and the cheapest divergence is 1.48x above the bound. It is
#: deliberately loose: it answers "is this the walk we timed" and never "how fast is
#: this walk".
_DRIVER_WALK_BAR = 1.8

#: The growth gate: the row-count exponent between two measured scales above which the
#: walk is refused. The verdict's class bands below are what the shape word is chosen
#: from, and they are not this gate.
GROWTH_BAR = 1.35
_GROWTH_LINEAR_AT = 1.25
_GROWTH_QUADRATIC_AT = 1.5


@dataclass(frozen=True)
class WalkBars:
    """The two calibrated bars a walk's ratios must hold, or nothing where none is calibrated.

    Both baselines are gated: the raw projection scan is the read in the record,
    and one pass yielding the same ids is the like-for-like term. A bar that is
    ``None`` is not gated at that baseline.
    """

    raw: float | None = None
    one_pass: float | None = None


#: The page size the bars were calibrated at: the walk's own constant when they were
#: measured. The offset cursor's magnitude is the page count, which is rows over
#: page size, so a bar measured at one page size is not a bound at another.
_CALIBRATION_PAGE_SIZE = 50_000

#: The calibrated bars, per dataset shape, measured row count and page size.
#:
#: Each bar is 1.15 times the **worst** reading seen at that scale, rounded up to
#: the next 0.05. A reading is the median of one run's five per-round ratios taken
#: over independent processes on fresh tables — walk over the raw projection scan
#: 1.212-1.418 at 170k and 1.300-1.496 at 300k, walk over one pass 1.140-1.330 and
#: 1.214-1.389 — so "worst" is the top of a measured spread of run medians, not a
#: single round of a single run: 1.15 x 1.418 -> 1.65, 1.15 x 1.330 -> 1.55,
#: 1.15 x 1.496 -> 1.75, 1.15 x 1.389 -> 1.60. Only the synthetic shape at the
#: walk's own page size is calibrated: a copied corpus of the same row count
#: carries a different fragment layout, so it inherits nothing. The offset cursor —
#: the defect these bars exist to refuse — measures 1.87x and 2.50x one pass at
#: 170k and 300k (2.11x and 3.06x the raw scan), so every bar sits between the two.
_CALIBRATED_BARS: dict[tuple[str, int, int], WalkBars] = {
    ("synthetic", 170_000, _CALIBRATION_PAGE_SIZE): WalkBars(raw=1.65, one_pass=1.55),
    ("synthetic", 300_000, _CALIBRATION_PAGE_SIZE): WalkBars(raw=1.75, one_pass=1.60),
}


def calibrated_bars(shape: str, rows: int, page_size: int) -> WalkBars | None:
    """The calibrated bars of a table of `rows` rows in `shape` at `page_size`, if any."""
    return _CALIBRATED_BARS.get((shape, rows, page_size))


@dataclass(frozen=True)
class PageTiming:
    """One page query: the id it started past, the rows it returned, and its cost."""

    cursor: str | None
    rows: int
    ms: float


@dataclass(frozen=True)
class WalkRound:
    """One measurement round: the walk and both baselines of the same table."""

    walk_ms: float
    single_scan_ms: float
    one_pass_ids_ms: float

    @property
    def walk_over_single_scan(self) -> float:
        return self.walk_ms / self.single_scan_ms if self.single_scan_ms else 0.0

    @property
    def walk_over_one_pass(self) -> float:
        return self.walk_ms / self.one_pass_ids_ms if self.one_pass_ids_ms else 0.0


@dataclass(frozen=True)
class AdmissionWalk:
    """The whole walk: every id, every page, and the wall time it took.

    ``rounds`` is every measured round and the published total and baselines are
    their medians. Each ratio is formed inside a round and published as the median
    over rounds: the cheapest walk and the cheapest scan come from different
    rounds, and dividing one by the other reports a round that never happened.
    """

    ids: list[str]
    per_page: tuple[PageTiming, ...]
    rounds: tuple[WalkRound, ...]
    total_ms: float
    single_scan_ms: float
    one_pass_ids_ms: float
    #: The fastest of the driver's own admission walk runs while the guard held it;
    #: ``None`` when the walk was measured without verification. It is compared with
    #: the fastest timed round, so both sides use the same estimator.
    driver_walk_best_ms: float | None = None

    @property
    def pages(self) -> int:
        return len(self.per_page)

    @property
    def page_ms(self) -> list[float]:
        return [page.ms for page in self.per_page]

    @property
    def walk_over_single_scan(self) -> float:
        return statistics.median(round_.walk_over_single_scan for round_ in self.rounds)

    @property
    def walk_over_one_pass(self) -> float:
        return statistics.median(round_.walk_over_one_pass for round_ in self.rounds)

    def summary(self, *, name: str, rows: int, page_size: int) -> dict[str, Any]:
        """The record entry for one table's walk."""
        page_ms = self.page_ms
        walk_ms = [round_.walk_ms for round_ in self.rounds]
        raw_ratios = [round_.walk_over_single_scan for round_ in self.rounds]
        one_pass_ratios = [round_.walk_over_one_pass for round_ in self.rounds]
        return {
            "name": name,
            "rows": rows,
            "page_size": page_size,
            "pages": self.pages,
            "ids": len(self.ids),
            "rounds": len(self.rounds),
            "total_ms": round(self.total_ms, 1),
            "walk_best_ms": round(min(walk_ms), 1),
            "walk_ms_per_round": [round(value, 1) for value in walk_ms],
            "us_per_row": round(self.total_ms * 1000.0 / rows, 3) if rows else 0.0,
            "page_ms_median": round(statistics.median(page_ms), 1) if page_ms else 0.0,
            "page_ms_first": round(page_ms[0], 1) if page_ms else 0.0,
            "page_ms_last": round(page_ms[-1], 1) if page_ms else 0.0,
            "single_scan_ms": round(self.single_scan_ms, 1),
            "one_pass_ids_ms": round(self.one_pass_ids_ms, 1),
            "walk_over_single_scan": round(self.walk_over_single_scan, 2),
            "walk_over_one_pass": round(self.walk_over_one_pass, 2),
            "walk_over_single_scan_best": round(min(raw_ratios), 2),
            "walk_over_single_scan_worst": round(max(raw_ratios), 2),
            "walk_over_one_pass_best": round(min(one_pass_ratios), 2),
            "walk_over_one_pass_worst": round(max(one_pass_ratios), 2),
            "round_ratios": {
                "walk_over_single_scan": [round(value, 2) for value in raw_ratios],
                "walk_over_one_pass": [round(value, 2) for value in one_pass_ratios],
            },
            "per_page": [
                {"cursor": page.cursor, "rows": page.rows, "ms": round(page.ms, 1)} for page in self.per_page
            ],
        }


def _projection_scan(
    driver: LanceDbEmbeddedStore, where: str, *, limit: int
) -> tuple[list[dict[str, Any]], float]:
    """One unbounded id-projection scan of the same clause, and what it cost."""
    from lancedb.query import ColumnOrdering

    began = time.perf_counter()
    rows = (
        driver._table.search()  # noqa: SLF001
        .where(where)
        .select(["chunk_id"])
        .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
        .limit(limit)
        .to_list()
    )
    return rows, (time.perf_counter() - began) * 1000.0


def _one_pass(driver: LanceDbEmbeddedStore, where: str, *, limit: int) -> tuple[list[str], float, float]:
    """One unbounded scan that yields the ids, priced raw and with its id extraction."""
    rows, scan_ms = _projection_scan(driver, where, limit=limit)
    began = time.perf_counter()
    ids = [str(row["chunk_id"]) for row in rows]
    return ids, scan_ms, scan_ms + (time.perf_counter() - began) * 1000.0


def _walk_once(
    driver: LanceDbEmbeddedStore, where: str | None, page_size: int
) -> tuple[list[str], tuple[PageTiming, ...], float]:
    """One full walk of the driver's own page query, timing every page it asks for."""
    ids: list[str] = []
    per_page: list[PageTiming] = []
    cursor: str | None = None
    began = time.perf_counter()
    while True:
        page_began = time.perf_counter()
        page = driver._page_query(where, cursor=cursor, columns=("chunk_id",)).to_list()  # noqa: SLF001
        per_page.append(
            PageTiming(cursor=cursor, rows=len(page), ms=(time.perf_counter() - page_began) * 1000.0)
        )
        ids.extend(str(row["chunk_id"]) for row in page)
        if len(page) < page_size:
            break
        cursor = ids[-1]
    return ids, tuple(per_page), (time.perf_counter() - began) * 1000.0


@dataclass(frozen=True)
class _Sample:
    """One measurement round: the walk, and the one-pass read of the same clause."""

    ids: list[str]
    per_page: tuple[PageTiming, ...]
    total_ms: float
    one_pass_ids: list[str]
    single_scan_ms: float
    one_pass_ids_ms: float

    @property
    def round_(self) -> WalkRound:
        return WalkRound(
            walk_ms=self.total_ms,
            single_scan_ms=self.single_scan_ms,
            one_pass_ids_ms=self.one_pass_ids_ms,
        )


def _median_pages(samples: list[_Sample]) -> tuple[PageTiming, ...]:
    """Per-position median of the rounds: each position keeps its cursor and rows."""
    first = samples[0].per_page
    for sample in samples:
        if len(sample.per_page) != len(first):
            raise RuntimeError(
                f"the walk asked for {len(sample.per_page)} pages in one round and {len(first)} in"
                f" another: the instrument no longer mirrors _admitted_ids"
            )
    return tuple(
        PageTiming(
            cursor=first[position].cursor,
            rows=first[position].rows,
            ms=statistics.median(sample.per_page[position].ms for sample in samples),
        )
        for position in range(len(first))
    )


@dataclass(frozen=True)
class _DeliveredPage:
    """One page the driver asked for, and the ids it read out of that page."""

    cursor: str | None
    ids: list[str]


@dataclass(frozen=True)
class _PageReads:
    """What the driver read out of the pages it asked for, and what the guard could not see."""

    pages: list[_DeliveredPage]
    unrecorded: list[str]


class _RecordedPage:
    """One page query, with the ids the driver takes out of it recorded as it reads them.

    A page is read through ``to_list`` or ``to_arrow``. Any other access is delegated
    to the wrapped query and remembered by its method name, so the guard can say which
    read it could not see instead of reporting an empty page.
    """

    def __init__(self, query: Any, *, cursor: str | None, reads: _PageReads) -> None:
        self._query = query
        self._cursor = cursor
        self._reads = reads

    def _record(self, ids: list[str]) -> None:
        self._reads.pages.append(_DeliveredPage(cursor=self._cursor, ids=ids))

    def to_list(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = self._query.to_list()
        self._record([str(row["chunk_id"]) for row in rows])
        return rows

    def to_arrow(self) -> Any:
        table = self._query.to_arrow()
        self._record([str(chunk_id) for chunk_id in table.column("chunk_id").to_pylist()])
        return table

    def __getattr__(self, name: str) -> Any:
        self._reads.unrecorded.append(name)
        return getattr(self._query, name)


def _one_recorded_run(
    driver: LanceDbEmbeddedStore, admission: StaticAdmission, *, reads: _PageReads
) -> tuple[list[str], float]:
    """One ``_admitted_ids`` run behind the recorder: the ids, and what it cost."""
    original = driver._page_query  # noqa: SLF001 - the page the instrument times

    def recorded(where: str | None, *, cursor: str | None, columns: Sequence[str]) -> Any:
        query = original(where, cursor=cursor, columns=columns)
        return _RecordedPage(query, cursor=cursor, reads=reads)

    driver._page_query = recorded  # type: ignore[method-assign]
    began = time.perf_counter()
    try:
        ids = driver._admitted_ids(admission)  # noqa: SLF001 - fidelity against the driver
    finally:
        del driver._page_query  # type: ignore[misc]
    return ids, (time.perf_counter() - began) * 1000.0


def _admitted_ids_under_record(
    driver: LanceDbEmbeddedStore, admission: StaticAdmission, *, runs: int
) -> tuple[list[str], _PageReads, float]:
    """What ``_admitted_ids`` returns, what it read out of its first run, and what it best cost.

    The walk is run ``runs`` times and the fastest run is published, because the timed
    walk is compared the same way: one run against the fastest of five would inflate
    the ratio on a loaded host, and a defect inside the page query itself — where the
    driver and the mirrored walk take the same slow path — would read as a divergence
    that is not there. Only the first run's pages are checked: the ids are the same in
    every run, and a page read the guard cannot see shows up there whichever run it is.
    """
    first_reads = _PageReads(pages=[], unrecorded=[])
    ids, first_ms = _one_recorded_run(driver, admission, reads=first_reads)
    costs = [first_ms]
    for _ in range(max(1, runs) - 1):
        _, run_ms = _one_recorded_run(driver, admission, reads=_PageReads(pages=[], unrecorded=[]))
        costs.append(run_ms)
    return ids, first_reads, min(costs)


def walk_pages(
    driver: LanceDbEmbeddedStore,
    admission: StaticAdmission,
    *,
    verify: bool = True,
    repeats: int = 5,
    bars: WalkBars | None = None,
) -> AdmissionWalk:
    """Run the driver's paged walk, timing every page it asks for.

    The page query is the driver's own ``_page_query``: whatever WHERE clause,
    projection, ordering, page size and cursor that method issues is what gets
    timed and published, so a driver that pages some other way publishes the cost
    of paging that way. ``verify`` compares the ids of every round with each other
    and with one unbounded scan of the same clause, then runs ``_admitted_ids``
    behind a recorder on that page query: the pages it reads must be as many as the
    timed walk asked for — at a fixed page size that pins the page boundaries — and
    the ids it returns must be the ids it read out of them. Reading a page through a
    method the recorder does not know is refused by that name. The last check is the
    one no sequence can answer: a driver can read every correct page and then re-walk
    the table another way, so the driver's own walk is run as often as the timed one
    and the fastest of each is compared — one run against the fastest of five would
    inflate the ratio on a loaded host, and a defect inside the page query itself makes
    both sides slow together. A driver past ``_DRIVER_WALK_BAR`` is refused; the bound
    is a gross-divergence check, not a precision claim.
    ``bars`` refuses a walk past either calibrated bar, and it refuses *before* the
    cost bound: a walk whose ratios are past a calibrated bar is diagnosed as a walk,
    and the cost bound is left for the shape whose ratios look healthy.

    The guard is anchored on ``_admitted_ids``: it is the method the instrument
    mirrors, so a read path whose admission scan moves behind another method needs
    this check re-anchored, or the record times a walk nobody runs.

    The walk and its baselines are read `repeats` times in interleaved rounds; the
    ratios are the median of the per-round ones and both baselines are published.
    """
    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module

    page_size = int(driver_module._SCAN_PAGE)  # noqa: SLF001 - the walk's own page size
    where = driver._filter_sql(admission.to_filter())  # noqa: SLF001
    samples: list[_Sample] = []
    limit = 1
    for _ in range(max(1, repeats)):
        ids, per_page, total_ms = _walk_once(driver, where, page_size)
        limit = len(ids) or 1
        one_pass_ids, single_scan_ms, one_pass_ids_ms = _one_pass(driver, where, limit=limit)
        samples.append(
            _Sample(
                ids=ids,
                per_page=per_page,
                total_ms=total_ms,
                one_pass_ids=one_pass_ids,
                single_scan_ms=single_scan_ms,
                one_pass_ids_ms=one_pass_ids_ms,
            )
        )
    ids = samples[0].ids
    pages = len(samples[0].per_page)
    rounds = tuple(sample.round_ for sample in samples)
    driver_walk_best_ms: float | None = None
    if verify:
        if any(sample.ids != ids for sample in samples):
            raise RuntimeError(
                f"the walk returned {len(ids)} ids in one round and {len(samples[-1].ids)} in"
                f" another: the instrument no longer mirrors _admitted_ids"
            )
        expected, reads, driver_walk_best_ms = _admitted_ids_under_record(
            driver, admission, runs=max(1, repeats)
        )
        if expected != ids:
            raise RuntimeError(
                f"the paged walk returned {len(ids)} ids but the driver returned"
                f" {len(expected)}: the instrument no longer mirrors _admitted_ids"
            )
        if reads.unrecorded:
            raise RuntimeError(
                f"the driver read its pages through {sorted(set(reads.unrecorded))}, which this"
                f" guard does not record: the walk it runs cannot be compared with the one timed"
            )
        read = [chunk_id for page in reads.pages for chunk_id in page.ids]
        if read != ids:
            raise RuntimeError(
                f"the driver returned {len(ids)} ids but read {len(read)} out of the pages it asked"
                f" for: the instrument no longer mirrors _admitted_ids"
            )
        if len(reads.pages) != pages:
            raise RuntimeError(
                f"the driver's admission walk asked for {len(reads.pages)} pages but the timed walk"
                f" asked for {pages}: the instrument no longer mirrors _admitted_ids"
            )
        if samples[0].one_pass_ids != ids:
            raise RuntimeError(
                f"the paged walk returned {len(ids)} ids but one unbounded scan of the"
                f" same clause returned {len(samples[0].one_pass_ids)}: the walk is not one pass"
            )
    walk = AdmissionWalk(
        ids=ids,
        per_page=_median_pages(samples),
        rounds=rounds,
        total_ms=statistics.median(round_.walk_ms for round_ in rounds),
        single_scan_ms=statistics.median(round_.single_scan_ms for round_ in rounds),
        one_pass_ids_ms=statistics.median(round_.one_pass_ids_ms for round_ in rounds),
        driver_walk_best_ms=driver_walk_best_ms,
    )
    if bars is not None:
        if bars.raw is not None and walk.walk_over_single_scan > bars.raw:
            raise RuntimeError(
                f"the walk cost {walk.walk_over_single_scan:.2f}x the raw projection scan of the"
                f" same rows, past the calibrated bar of {bars.raw:.2f}x: its pages are re-reading"
                f" rows the earlier pages already returned"
            )
        if bars.one_pass is not None and walk.walk_over_one_pass > bars.one_pass:
            raise RuntimeError(
                f"the walk cost {walk.walk_over_one_pass:.2f}x one pass yielding the same ids over"
                f" {len(ids)} rows, past the calibrated bar of {bars.one_pass:.2f}x: its pages are"
                f" re-reading rows the earlier pages already returned"
            )
    timed_walk_ms = min(round_.walk_ms for round_ in rounds)
    if driver_walk_best_ms is not None and driver_walk_best_ms > _DRIVER_WALK_BAR * timed_walk_ms:
        raise RuntimeError(
            f"the driver's own admission walk took {driver_walk_best_ms:.1f} ms against the"
            f" {timed_walk_ms:.1f} ms the timed walk took at its fastest,"
            f" {driver_walk_best_ms / timed_walk_ms:.2f}x past the gross-divergence bound of"
            f" {_DRIVER_WALK_BAR:.2f}x: it is paying for work the timed pages do not cover"
        )
    return walk


def cost_block(walk: AdmissionWalk) -> dict[str, Any]:
    """How the driver's own walk priced against the timed one, and the bound it is read against.

    Both sides are the fastest of their runs: the driver's own admission walk is repeated
    as often as the timed walk and the minimum of each is what divides the other, so a
    load that slows one run cannot read as a divergence. The bound is a
    gross-divergence check, not a precision claim: the two do the same work, so an
    honest driver lands near 1.0 and only a walk that pays for work the timed pages do
    not cover leaves it.
    """
    if walk.driver_walk_best_ms is None or not walk.rounds:
        return {
            "compared": False,
            "note": "the driver's own walk was not compared with the timed one in this run",
        }
    timed_ms = min(round_.walk_ms for round_ in walk.rounds)
    ratio = walk.driver_walk_best_ms / timed_ms if timed_ms > 0 else 0.0
    return {
        "compared": True,
        "driver_walk_best_ms": round(walk.driver_walk_best_ms, 1),
        "timed_walk_best_ms": round(timed_ms, 1),
        "ratio": round(ratio, 2),
        "bar": _DRIVER_WALK_BAR,
        "margin": round(_DRIVER_WALK_BAR - ratio, 2),
        "within": ratio <= _DRIVER_WALK_BAR,
        "note": (
            "fastest driver run against the fastest timed round: a gross-divergence bound, not a"
            " precision claim, because the two do the same work"
        ),
    }


def bars_block(*, shape: str, rows: int, page_size: int, walk: AdmissionWalk) -> dict[str, Any]:
    """The calibrated bars of one table and how far its measured ratios sit inside them.

    The comparison is the unrounded ratio, the one the walk's own gate refuses on;
    only the published figures are rounded, so a record can never show a ratio
    sitting on a bar with a zero margin while the gate refuses it.
    """
    bars = calibrated_bars(shape, rows, page_size)
    measured_raw = walk.walk_over_single_scan
    measured_one_pass = walk.walk_over_one_pass
    if bars is None:
        return {
            "calibrated": False,
            "raw": None,
            "one_pass": None,
            "measured_over_raw": round(measured_raw, 2),
            "measured_over_one_pass": round(measured_one_pass, 2),
            "margin_raw": None,
            "margin_one_pass": None,
            "within": None,
            "note": (
                f"no calibrated bar for shape {shape!r} at {rows} rows and {page_size} rows a page:"
                " the measured ratios are published ungated"
            ),
        }
    return {
        "calibrated": True,
        "raw": bars.raw,
        "one_pass": bars.one_pass,
        "measured_over_raw": round(measured_raw, 2),
        "measured_over_one_pass": round(measured_one_pass, 2),
        "margin_raw": round(bars.raw - measured_raw, 2) if bars.raw is not None else None,
        "margin_one_pass": (
            round(bars.one_pass - measured_one_pass, 2) if bars.one_pass is not None else None
        ),
        "within": (bars.raw is None or measured_raw <= bars.raw)
        and (bars.one_pass is None or measured_one_pass <= bars.one_pass),
        "note": "margin is the bar minus the measured ratio: positive is inside the bar",
    }


def _warm_walk(driver: LanceDbEmbeddedStore, admission: StaticAdmission) -> None:
    """Read the dataset once so the measured walk does not price the cold cache."""
    driver._admitted_ids(admission)  # noqa: SLF001


def hydration_ms(driver: LanceDbEmbeddedStore, ids: list[str], *, repeats: int = 3) -> float:
    """Median cost of ``_rows_by_ids`` over one candidate window's ids."""
    if not ids:
        return 0.0
    samples: list[float] = []
    for _ in range(repeats):
        began = time.perf_counter()
        rows = driver._rows_by_ids(ids)  # noqa: SLF001
        samples.append((time.perf_counter() - began) * 1000.0)
        if len(rows) != len(ids):
            raise RuntimeError(f"hydration returned {len(rows)} rows for {len(ids)} ids")
    return statistics.median(samples)


def dataset_shape(table: Any, uri: Path) -> dict[str, Any]:
    """How the dataset is stored: the live shape a read walks, and the history.

    ``data_files`` and ``version_manifests`` count what the directory holds,
    which includes every retained version. The live fragment count is what a
    read actually opens, so both are reported: a compacted dataset can hold
    thousands of files and still be one fragment.

    The two tombstone figures are the same distinction one level down: the
    served scope counts the deletion files whose fragment still serves a row,
    while the all-files scope counts every deletion file the directory holds. A
    compaction orphans the files it came from without removing them, so the two
    differ on any home that has ever been rewritten, and each is published.
    """
    from mnemoseed_local.storage.drivers.lancedb_embedded import deletion_row_scopes

    root = Path(uri)
    stats = table.stats()
    fragment_stats = stats.get("fragment_stats") or {}
    scopes = deletion_row_scopes(table, root)
    return {
        "live_rows": int(stats.get("num_rows", table.count_rows())),
        "live_fragments": int(fragment_stats.get("num_fragments", 0)),
        "live_small_fragments": int(fragment_stats.get("num_small_fragments", 0)),
        "live_bytes": int(stats.get("total_bytes", 0)),
        "live_deleted_rows": scopes.served,
        "deleted_rows_all_files": scopes.all_files,
        "data_files": sum(1 for _ in root.rglob("data/*.lance")),
        "version_manifests": sum(1 for _ in root.rglob("_versions/*.manifest")),
    }


def study(driver: LanceDbEmbeddedStore, *, name: str, shape: str, rows: int, uri: Path) -> dict[str, Any]:
    """Measure one table: the admission walk, the hydration window and its shape."""
    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module

    admission = _admission()
    _warm_walk(driver, admission)
    page_size = int(driver_module._SCAN_PAGE)  # noqa: SLF001
    walk = walk_pages(driver, admission, bars=calibrated_bars(shape, rows, page_size))
    window = walk.ids[:_HYDRATION_WINDOW]
    hydration = hydration_ms(driver, window)
    entry = walk.summary(name=name, rows=rows, page_size=page_size)
    entry["shape"] = shape
    entry["bars"] = bars_block(shape=shape, rows=rows, page_size=page_size, walk=walk)
    entry["driver_cost"] = cost_block(walk)
    entry["dataset"] = dataset_shape(driver._table, uri)  # noqa: SLF001
    entry["hydration"] = {
        "window": len(window),
        "median_ms": round(hydration, 2),
        "per_candidate_ms": round(hydration / len(window), 3) if window else 0.0,
    }
    return entry


def measure_home(home: Path, *, expect_rows: int | None = None) -> dict[str, Any]:
    """Walk the admission scan of one corpus copy."""
    home = refuse_installed_home(home)
    previous = pin_config_home(home)
    try:
        config = config_module.load_config()
        uri = require_isolated(config, home)
        spec = config.layer_instances("vector")["main"]
        dimensions = int(spec.params["dimensions"])
        from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

        driver = LanceDbEmbeddedStore(uri=uri, dimensions=dimensions)
        rows = int(driver._table.count_rows())  # noqa: SLF001
        print(f"walking home={home} vector={uri} rows={rows}", file=sys.stderr)
        if expect_rows is not None and rows != expect_rows:
            raise RuntimeError(f"{uri} holds {rows} rows, expected {expect_rows}")
        entry = study(driver, name="real-corpus-copy", shape="corpus-copy", rows=rows, uri=Path(uri))
        entry.update(
            {
                "home": str(home),
                "vector_uri": str(uri),
                "dimensions": dimensions,
                "vector_schema_version": driver.vector_schema_version,
            }
        )
        return entry
    finally:
        restore_config_home(previous)


def measure_synthetic(rows: int, *, scratch: Path, dimensions: int = _SYNTHETIC_DIMENSIONS) -> dict[str, Any]:
    """Build a rebuilt-shape table of ``rows`` rows and walk its admission scan."""
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    if rows <= 0:
        raise ValueError("rows must be positive")
    scratch = scratch / f"synthetic-{rows}-{int(time.time())}"
    uri = scratch / "chunks.lance"
    scratch.mkdir(parents=True, exist_ok=True)
    previous = (
        config_module.CONFIG_DIR,
        config_module.CONFIG_PATH,
        os.environ.get("MNEMOSEED_LOCAL_HOME"),
    )
    # The driver resolves its default uri from the config home; an explicit uri
    # keeps every synthetic table inside the scratch directory.
    config_module.CONFIG_DIR = scratch
    config_module.CONFIG_PATH = scratch / "config.toml"
    try:
        driver = LanceDbEmbeddedStore(uri=uri, dimensions=dimensions)
        schema = driver._schema()  # noqa: SLF001
        build_began = time.perf_counter()
        written = 0
        while written < rows:
            count = min(_SYNTHETIC_BATCH, rows - written)
            driver._table.add(_synthetic_batch(schema, written, count, dimensions))  # noqa: SLF001
            written += count
        build_s = round(time.perf_counter() - build_began, 1)
    finally:
        config_module.CONFIG_DIR, config_module.CONFIG_PATH, environment = previous
        if environment is None:
            os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
        else:
            os.environ["MNEMOSEED_LOCAL_HOME"] = environment
    stored = int(driver._table.count_rows())  # noqa: SLF001
    print(f"built synthetic home={scratch} rows={stored} in {build_s} s", file=sys.stderr)
    entry = study(driver, name=f"synthetic-{rows}", shape="synthetic", rows=stored, uri=Path(uri))
    entry.update(
        {
            "table_uri": str(uri),
            "dimensions": dimensions,
            "build_s": build_s,
            "vector_schema_version": driver.vector_schema_version,
        }
    )
    return entry


def _synthetic_batch(schema: Any, start: int, count: int, dimensions: int) -> Any:
    """One append batch of the rebuilt shape: ids, one profile, dense vectors."""
    import numpy
    import pyarrow as pa

    rng = numpy.random.default_rng(start)
    vectors = rng.random((count, dimensions), dtype=numpy.float32)
    columns: dict[str, Any] = {}
    for field in schema:
        if field.name == "chunk_id":
            columns[field.name] = [f"{start + index:012d}" for index in range(count)]
        elif field.name == "profile_id":
            columns[field.name] = [_PROFILE] * count
        elif field.name == "text":
            columns[field.name] = [f"row {start + index}" for index in range(count)]
        elif field.name == "vector_dense":
            columns[field.name] = pa.array([vector.tolist() for vector in vectors], type=field.type)
        elif field.name == "consolidated":
            columns[field.name] = [False] * count
        elif field.name == "explicit_pin":
            columns[field.name] = [False] * count
        elif field.name == "ingested_at":
            columns[field.name] = [0.0] * count
        elif field.name in ("peripheral_gaps", "needs_reconcile"):
            columns[field.name] = [False] * count
        elif field.name == "cognitive_tier":
            columns[field.name] = [0] * count
        else:
            columns[field.name] = pa.array([None] * count, type=field.type)
    return pa.table(columns, schema=schema)


def _admission() -> StaticAdmission:
    """The static admission of a recall: one profile, unconsolidated rows."""
    from mnemoseed_local.storage.ports import ChunkFilter, StaticAdmission

    return StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))


def build_record(corpora: list[dict[str, Any]], *, page_size: int) -> dict[str, Any]:
    """The U4 record: the walks, their growth, and what the page size risks."""
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ"),
        "kind": "admission-walk-scaling",
        "page_size": page_size,
        "corpora": corpora,
        "growth": _growth(corpora),
        "verdict": _verdict(corpora, page_size),
    }


def _growth(corpora: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The row-count exponent between adjacent scales of one dataset shape.

    The exponent is what the walk's total cost does as rows grow. It is not a
    fragment claim: at a fixed page size the walk multiplies the page count by
    the per-page cost, so an offset cursor that re-scans from the top approaches
    2 while a cursor on the ordering key approaches 1, and a single-scale run
    cannot separate the two at all. The basis is recorded on every row for that
    reason, and it is only computed within one shape: a copied corpus carries
    thousands of live fragments while a table appended in batches carries a
    handful.

    Two fits are published because a disturbed run moves them apart: ``exponent``
    divides each scale's median walk, ``exponent_best_round`` divides each scale's
    fastest walk. A disturbance only adds time, so the second is the estimate the
    growth gate reads, and the first is what the run actually showed.
    """
    measured: list[dict[str, Any]] = []
    shapes = sorted({str(entry["shape"]) for entry in corpora})
    for shape in shapes:
        ordered = sorted(
            (entry for entry in corpora if entry["shape"] == shape), key=lambda entry: int(entry["rows"])
        )
        for small, large in zip(ordered, ordered[1:], strict=False):
            small_rows, large_rows = int(small["rows"]), int(large["rows"])
            small_ms, large_ms = float(small["total_ms"]), float(large["total_ms"])
            if large_rows <= small_rows or small_ms <= 0 or large_ms <= 0:
                continue
            page_ratio = float(large["pages"]) / float(small["pages"]) if small["pages"] else 0.0
            row_ratio = math.log(large_rows / small_rows)
            small_best = small.get("walk_best_ms")
            large_best = large.get("walk_best_ms")
            best_ratio = (
                float(large_best) / float(small_best)
                if small_best and large_best and float(small_best) > 0
                else None
            )
            best_exponent = round(math.log(best_ratio) / row_ratio, 2) if best_ratio is not None else None
            median_exponent = round(math.log(large_ms / small_ms) / row_ratio, 2)
            measured.append(
                {
                    "shape": shape,
                    "from_rows": small_rows,
                    "to_rows": large_rows,
                    "rows_ratio": round(large_rows / small_rows, 2),
                    "total_ms_ratio": round(large_ms / small_ms, 2),
                    "best_round_ms_ratio": round(best_ratio, 2) if best_ratio is not None else None,
                    "pages_ratio": round(page_ratio, 2),
                    "us_per_row_ratio": (
                        round(float(large["us_per_row"]) / float(small["us_per_row"]), 2)
                        if float(small["us_per_row"])
                        else 0.0
                    ),
                    "exponent": median_exponent,
                    "exponent_best_round": best_exponent,
                    "gate_bar": GROWTH_BAR,
                    "within_gate": (
                        (best_exponent if best_exponent is not None else median_exponent) <= GROWTH_BAR
                    ),
                    "exponent_basis": (
                        "pages x per-page cost over one pass (each page reads only the rows past its"
                        " cursor, so the exponent approaches 1); a row-count exponent, not a"
                        " fragment count. exponent divides each scale's median walk;"
                        " exponent_best_round divides each scale's fastest round, the estimate a"
                        " disturbance cannot inflate, and that is the one the growth gate reads"
                    ),
                }
            )
    return measured


def _pages_with_rows(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The pages of the walk: the page it ends on carried no rows and is its probe."""
    return [page for page in pages if int(page["rows"]) > 0]


def _page_fit(pages: list[dict[str, Any]]) -> dict[str, float]:
    """Least-squares line through the measured pages: cost against page position.

    Position is the coordinate every walk has, whatever its cursor: a page that
    starts past the last id it read costs its own rows, so its fitted slope stays
    near zero, while an offset page grows with everything it walks over again.
    Only the pages that carried rows are fitted, and the slope is published as it
    is measured: a falling page cost is a measurement, not a reading to flatten.
    """
    measured = _pages_with_rows(pages)
    positions = [float(index) for index in range(len(measured))]
    costs = [float(page["ms"]) for page in measured]
    if not costs:
        return {"intercept_ms": 0.0, "per_page_ms": 0.0}
    mean_position = sum(positions) / len(positions)
    mean_cost = sum(costs) / len(costs)
    spread = sum((position - mean_position) ** 2 for position in positions)
    slope = (
        sum(
            (position - mean_position) * (cost - mean_cost)
            for position, cost in zip(positions, costs, strict=True)
        )
        / spread
        if spread
        else 0.0
    )
    return {
        "intercept_ms": mean_cost - slope * mean_position,
        "per_page_ms": slope,
    }


def _page_risk(series: list[dict[str, Any]], page_size: int) -> dict[str, Any] | None:
    """Project the walk from the per-page cost the largest measured table pays.

    A projection needs a measured multi-page walk: with one page per table there
    is no per-page cost to carry, and a projection would be an assumption dressed
    as a measurement. The fitted slope is published as the walk's own growth
    signal, and the projection multiplies the page count a million rows need by
    the per-page cost that was measured rather than extrapolating a slope past
    the positions it was fitted on. A million-row table that this run measured is
    published as measured, beside the projection, because per-page cost grows
    with the table and the projection is therefore a floor.
    """
    multi_page = [entry for entry in series if len(_pages_with_rows(entry["per_page"])) >= 2]
    if not multi_page:
        return None
    target = max(multi_page, key=lambda entry: int(entry["rows"]))
    pages_of_target = _pages_with_rows(target["per_page"])
    fit = _page_fit(target["per_page"])
    per_page_ms = statistics.median(float(page["ms"]) for page in pages_of_target)
    pages_at_a_million = math.ceil(_MILLION_ROWS / page_size)
    projected = per_page_ms * pages_at_a_million
    measured = [entry for entry in series if int(entry["rows"]) >= _MILLION_ROWS]
    measured_ms = float(max(measured, key=lambda entry: int(entry["rows"]))["total_ms"]) if measured else None
    statement = (
        f"the page size is the risk, not the row count: at {page_size} rows a page,"
        f" {int(target['rows'])} rows pay {len(pages_of_target)} pages at {per_page_ms:.1f} ms a"
        f" page for {float(target['total_ms']):.1f} ms measured, and the same per-page cost puts"
        f" {pages_at_a_million} pages at about {projected:.0f} ms"
    )
    statement += (
        f"; a table of a million rows was measured in this run at {measured_ms:.0f} ms"
        if measured_ms is not None
        else "; that projection is a floor: per-page cost grows with the table, so a table of a"
        " million rows pays more a page than the largest table measured here"
    )
    return {
        "model": (
            "measured per-page cost of the largest walk times the pages a million rows need; the"
            " fitted page slope is published beside it"
        ),
        "fitted_from": {
            "rows": int(target["rows"]),
            "pages": len(pages_of_target),
            "total_ms": float(target["total_ms"]),
        },
        "fitted_pages": len(pages_of_target),
        "intercept_ms": round(fit["intercept_ms"], 3),
        "per_page_ms": round(fit["per_page_ms"], 3),
        "projected_per_page_ms": round(per_page_ms, 1),
        "pages_at_1m": pages_at_a_million,
        "projected_1m_ms": round(projected, 1),
        "is_floor": measured_ms is None,
        "measured_1m_ms": measured_ms,
        "statement": statement,
    }


def _verdict(corpora: list[dict[str, Any]], page_size: int) -> dict[str, Any]:
    """Classify the walk and say whether the page size is a risk above 170k."""
    growth = _growth(corpora)
    hydration = _hydration_effect(corpora)
    if not growth:
        return {
            "shape": None,
            "worst_exponent": None,
            "worst_exponent_median": None,
            "gate_bar": GROWTH_BAR,
            "bands": {"linear_at": _GROWTH_LINEAR_AT, "quadratic_at": _GROWTH_QUADRATIC_AT},
            "statement": (
                "only one row-count scale was measured, so neither a growth shape nor a page-size"
                " risk is claimed (not measured)"
            ),
            "page_size_risk": None,
            "hydration": hydration,
        }
    median_worst = max(float(entry["exponent"]) for entry in growth)
    worst = max(
        float(entry["exponent_best_round"])
        if entry.get("exponent_best_round") is not None
        else float(entry["exponent"])
        for entry in growth
    )
    if worst <= _GROWTH_LINEAR_AT:
        shape = "linear"
    elif worst >= _GROWTH_QUADRATIC_AT:
        shape = "quadratic"
    else:
        shape = "superlinear"
    series = [entry for entry in corpora if entry["shape"] == "synthetic"]
    largest = max(series or corpora, key=lambda entry: int(entry["rows"]))
    statement = (
        f"the admission walk grows with a row-count exponent of {worst:.2f} between the measured"
        f" scales of one dataset shape ({shape}, from bands at {_GROWTH_LINEAR_AT:.2f} and"
        f" {_GROWTH_QUADRATIC_AT:.2f}), which is"
        f" {'inside' if worst <= GROWTH_BAR else 'past'} the growth gate of {GROWTH_BAR:.2f};"
        f" that figure divides each scale's fastest round,"
        f" the estimate a disturbance cannot inflate, and the same fit on each scale's median round"
        f" reads {median_worst:.2f}; each page reads only the rows past its cursor, so the exponent"
        f" approaches 1"
        f"; the largest measured table ({int(largest['rows'])} rows) pays"
        f" {float(largest['total_ms']):.1f} ms over {int(largest['pages'])} pages of"
        f" {page_size} rows, which is {float(largest['walk_over_one_pass']):.2f}x one pass yielding"
        f" the same ids ({float(largest['one_pass_ids_ms']):.1f} ms) and"
        f" {float(largest['walk_over_single_scan']):.2f}x the raw projection scan of the same table"
        f" ({float(largest['single_scan_ms']):.1f} ms)"
    )
    risk = _page_risk(series or corpora, page_size)
    if risk is None:
        statement += (
            "; no measured table in the series walked more than one page, so the page-size risk is"
            " not measured"
        )
    return {
        "shape": shape,
        "worst_exponent": worst,
        "worst_exponent_median": median_worst,
        "gate_bar": GROWTH_BAR,
        "bands": {"linear_at": _GROWTH_LINEAR_AT, "quadratic_at": _GROWTH_QUADRATIC_AT},
        "statement": statement,
        "page_size_risk": risk,
        "hydration": hydration,
    }


def _hydration_effect(corpora: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Compare hydrating one candidate window across two dataset shapes.

    The hydration window is the same size on every table, so a pair of tables
    holding the same rows but stored in a different number of fragments isolates
    the fragment count from the row count.
    """
    reference = next((entry for entry in corpora if entry["name"] == "real-corpus-copy"), None)
    controls = [
        entry
        for entry in corpora
        if reference is not None and entry is not reference and int(entry["rows"]) == int(reference["rows"])
    ]
    if reference is None or not controls:
        return None
    control = min(controls, key=lambda entry: int(entry["dataset"]["live_fragments"]))
    reference_ms = float(reference["hydration"]["median_ms"])
    control_ms = float(control["hydration"]["median_ms"])
    ratio = round(reference_ms / control_ms, 1) if control_ms else 0.0
    tracks = ratio >= 2.0
    return {
        "rows": int(reference["rows"]),
        "window": int(reference["hydration"]["window"]),
        "reference": {
            "name": reference["name"],
            "live_fragments": int(reference["dataset"]["live_fragments"]),
            "hydration_ms": reference_ms,
        },
        "control": {
            "name": control["name"],
            "live_fragments": int(control["dataset"]["live_fragments"]),
            "hydration_ms": control_ms,
        },
        "ratio": ratio,
        "tracks_fragments": tracks,
        "statement": (
            f"hydrating the same {int(reference['hydration']['window'])} candidate ids costs"
            f" {reference_ms:.1f} ms over {int(reference['dataset']['live_fragments'])} live"
            f" fragments and {control_ms:.1f} ms over {int(control['dataset']['live_fragments'])}"
            f" ({ratio}x): the"
            + (
                " hydration cost tracks the live fragment count, not the row count"
                if tracks
                else " comparison does not separate the fragment count from the row count"
            )
        ),
    }


def _count_cell(value: int | None) -> str:
    """A row count as the table publishes it, or ``unknown`` when nobody read it."""
    return "unknown" if value is None else f"{int(value):,}"


def render_markdown(record: dict[str, Any]) -> str:
    """The human-readable U4 record (the JSON carries the per-page detail)."""
    lines: list[str] = []
    append = lines.append
    append("# Admission walk scaling record (U4)")
    append("")
    append(f"- generated: {record['generated_at']}")
    append(f"- page size: {record['page_size']} rows (the walk's own constant)")
    append(
        "- walk: `ORDER BY chunk_id LIMIT page_size` per page, each page starting past the last id"
        " it read, ids only"
    )
    append("")
    append("## Walk cost")
    append("")
    append(
        "| corpus | rows | pages | ids | total ms | us/row | median page ms | first page ms"
        " | last page ms | single scan ms | walk/scan | one pass ids ms | walk/one pass |"
    )
    append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for entry in record["corpora"]:
        append(
            f"| {entry['name']} | {entry['rows']} | {entry['pages']} | {entry['ids']}"
            f" | {entry['total_ms']} | {entry['us_per_row']} | {entry['page_ms_median']}"
            f" | {entry['page_ms_first']} | {entry['page_ms_last']}"
            f" | {entry['single_scan_ms']} | {entry['walk_over_single_scan']}"
            f" | {entry['one_pass_ids_ms']} | {entry['walk_over_one_pass']} |"
        )
    append("")
    append("## Rounds and calibrated bars")
    append("")
    append(
        "| corpus | rounds | walk/scan best-worst | walk/one pass best-worst | raw bar"
        " | one pass bar | margin raw | margin one pass |"
    )
    append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for entry in record["corpora"]:
        bars = entry["bars"]
        cells = (
            f"{bars['raw']} | {bars['one_pass']} | {bars['margin_raw']} | {bars['margin_one_pass']}"
            if bars["calibrated"]
            else "ungated | ungated | ungated | ungated"
        )
        append(
            f"| {entry['name']} | {entry['rounds']}"
            f" | {entry['walk_over_single_scan_best']}-{entry['walk_over_single_scan_worst']}"
            f" | {entry['walk_over_one_pass_best']}-{entry['walk_over_one_pass_worst']}"
            f" | {cells} |"
        )
    append("")
    append(
        "- every ratio is the median of the rounds in its row; the range beside it is its best and"
        " worst round, so the spread the median rests on is visible"
    )
    append(
        "- margin is the bar minus the measured ratio: positive is inside the bar, and an ungated"
        " bar means this shape and row count has no calibrated bar"
    )
    append("")
    append("## The driver's own walk")
    append("")
    append("| corpus | driver ms | fastest timed round ms | driver/timed | bound | margin |")
    append("| --- | --- | --- | --- | --- | --- |")
    for entry in record["corpora"]:
        cost = entry["driver_cost"]
        cells = (
            f"{cost['driver_walk_best_ms']} | {cost['timed_walk_best_ms']} | {cost['ratio']}"
            f" | {cost['bar']} | {cost['margin']}"
            if cost["compared"]
            else "not compared | not compared | not compared | not compared | not compared"
        )
        append(f"| {entry['name']} | {cells} |")
    append("")
    append(
        "- the driver's own admission walk against the fastest timed round: both do the same work,"
        " so an honest driver lands near 1.0 and the bound is a gross-divergence check, not a"
        " precision claim — a walk that pays for work the timed pages do not cover leaves it"
    )
    append("")
    append("## Per page")
    append("")
    for entry in record["corpora"]:
        append(f"### {entry['name']} ({entry['rows']} rows)")
        append("")
        append("| page | cursor | rows | ms |")
        append("| --- | --- | --- | --- |")
        for index, page in enumerate(entry["per_page"], start=1):
            cursor = "(start)" if page["cursor"] is None else f"after {page['cursor']}"
            append(f"| {index} | {cursor} | {page['rows']} | {page['ms']} |")
        append("")
    append("## Dataset shape and the hydrated candidate window")
    append("")
    append(
        "| corpus | rows | live fragments | deleted rows (served fragments)"
        " | deleted rows (all deletion files) | live MiB | data files on disk"
        " | version manifests | hydration window | hydration ms | per candidate ms |"
    )
    append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for entry in record["corpora"]:
        dataset = entry["dataset"]
        served = _count_cell(dataset["live_deleted_rows"])
        all_files = _count_cell(dataset["deleted_rows_all_files"])
        append(
            f"| {entry['name']} | {entry['rows']} | {dataset['live_fragments']}"
            f" | {served} | {all_files}"
            f" | {round(int(dataset['live_bytes']) / 2**20, 1)}"
            f" | {dataset['data_files']} | {dataset['version_manifests']}"
            f" | {entry['hydration']['window']} | {entry['hydration']['median_ms']}"
            f" | {entry['hydration']['per_candidate_ms']} |"
        )
    append("")
    append("## Growth")
    append("")
    append(
        "| shape | from rows | to rows | rows ratio | total ms ratio | best round ms ratio | pages"
        " ratio | us/row ratio | exponent (median) | exponent (fastest round) |"
    )
    append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for entry in record["growth"]:
        best = entry.get("exponent_best_round")
        append(
            f"| {entry['shape']} | {entry['from_rows']} | {entry['to_rows']} | {entry['rows_ratio']}"
            f" | {entry['total_ms_ratio']} | {entry.get('best_round_ms_ratio')} | {entry['pages_ratio']}"
            f" | {entry['us_per_row_ratio']} | {entry['exponent']}"
            f" | {'not fitted' if best is None else best} |"
        )
    append("")
    append(
        "- the growth gate reads the fastest-round column: a disturbance only adds time, so the"
        " median column is what one run showed and the fastest-round column is its floor"
    )
    if record["growth"]:
        gate_verdict = record["verdict"]
        bands = gate_verdict.get("bands") or {}
        append(
            f"- the gate bar is {gate_verdict.get('gate_bar')} on the fastest-round exponent, and the"
            f" shape word comes from the class bands (linear at {bands.get('linear_at')}, quadratic at"
            f" {bands.get('quadratic_at')}): a superlinear reading can still pass the gate"
        )
    append("")
    verdict = record["verdict"]
    append("## Verdict")
    append("")
    shape = verdict["shape"] or "not measured"
    median_exponent = verdict.get("worst_exponent_median")
    gate_bar = verdict.get("gate_bar")
    exponent = (
        ""
        if verdict["worst_exponent"] is None
        else (
            f" (fastest-round exponent {verdict['worst_exponent']}, median {median_exponent},"
            f" gate bar {gate_bar})"
        )
    )
    append(f"- shape: **{shape}**{exponent}")
    append(f"- {verdict['statement']}")
    if verdict["page_size_risk"] is not None:
        append(f"- {verdict['page_size_risk']['statement']}")
    if verdict["hydration"] is not None:
        append(f"- {verdict['hydration']['statement']}")
    append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Admission walk scaling (eval only, U4)")
    parser.add_argument("--home", type=Path, default=None, help="a disposable corpus copy")
    parser.add_argument("--expect-rows", type=int, default=None)
    parser.add_argument("--synthetic", type=int, nargs="*", default=None, metavar="ROWS")
    parser.add_argument(
        "--scratch",
        type=Path,
        default=Path("eval") / "admission-walk-scratch",
        help="where synthetic tables are built",
    )
    parser.add_argument("--out", type=Path, default=Path("eval"), help="report output dir")
    args = parser.parse_args(argv)

    corpora: list[dict[str, Any]] = []
    if args.home is not None:
        home = args.home.resolve()
        if not (home / "chunks.lance").is_dir():
            parser.error(f"{home} carries no chunks.lance")
        corpora.append(measure_home(home, expect_rows=args.expect_rows))
    synthetic = _DEFAULT_SYNTHETIC_ROWS if args.synthetic == [] else args.synthetic
    for rows in synthetic or ():
        corpora.append(measure_synthetic(int(rows), scratch=args.scratch.resolve()))
    if not corpora:
        parser.error("nothing to measure: give --home and/or --synthetic")

    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module

    page_size = int(driver_module._SCAN_PAGE)  # noqa: SLF001
    record = build_record(corpora, page_size=page_size)
    json_path, markdown_path = write_record(
        record, args.out, name="admission-walk", markdown=render_markdown(record)
    )
    print(json.dumps(record, indent=2, ensure_ascii=False))
    print(f"report: {json_path} {markdown_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

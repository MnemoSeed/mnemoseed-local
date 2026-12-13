"""Admission pagination cost (eval, storage kernel S5b, U4).

The exact scan's admission step returns ids only, but it pages: ``ORDER BY
chunk_id LIMIT page_size``, each page starting past the last id it read. The
page cost is what decides whether that walk is one pass over the table or a
re-scan of everything before every boundary, and only a measurement separates
the two: an offset cursor re-scans from the top on every page (cost growing with
the row count twice over), a cursor on the ordering key reads only the rows past
it. This instrument times the driver's own page query — the page it publishes is
the page the driver asks for — on a real corpus copy, and on synthetic tables of
the rebuilt shape at the row counts the trigger rules consider.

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


@dataclass(frozen=True)
class WalkBars:
    """The two calibrated bars a walk's ratios must hold, or nothing where none is calibrated.

    Both baselines are gated: the raw projection scan is the read in the record,
    and one pass yielding the same ids is the like-for-like term. A bar that is
    ``None`` is not gated at that baseline.
    """

    raw: float | None = None
    one_pass: float | None = None


#: The calibrated bars, per dataset shape and measured row count.
#:
#: Each bar is 1.15 times the median ratio observed at that scale — over
#: independent processes, fresh tables and every round of a run — rounded up to
#: the next 0.05. Only the synthetic shape is calibrated: the bars were measured
#: on tables appended in that shape, and a copied corpus of the same row count
#: carries a different fragment layout, so it inherits nothing. The offset cursor
#: — the defect these bars exist to refuse — measures 1.87x and 2.50x one pass at
#: 170k and 300k, so every bar sits between the two.
_CALIBRATED_BARS: dict[tuple[str, int], WalkBars] = {
    ("synthetic", 170_000): WalkBars(raw=1.65, one_pass=1.55),
    ("synthetic", 300_000): WalkBars(raw=1.75, one_pass=1.60),
}


def calibrated_bars(shape: str, rows: int) -> WalkBars | None:
    """The calibrated bars of a table of `rows` rows in `shape`, if it has any."""
    return _CALIBRATED_BARS.get((shape, rows))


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


def _admitted_ids_under_count(
    driver: LanceDbEmbeddedStore, admission: StaticAdmission
) -> tuple[list[str], int]:
    """What ``_admitted_ids`` returns, and how often it asked the timed page query."""
    original = driver._page_query  # noqa: SLF001 - the page the instrument times
    asked = 0

    def counted(where: str | None, *, cursor: str | None, columns: Sequence[str]) -> Any:
        nonlocal asked
        asked += 1
        return original(where, cursor=cursor, columns=columns)

    driver._page_query = counted  # type: ignore[method-assign]
    try:
        return driver._admitted_ids(admission), asked  # noqa: SLF001 - fidelity against the driver
    finally:
        del driver._page_query  # type: ignore[misc]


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
    of paging that way. ``verify`` compares its ids with what ``_admitted_ids``
    returns and with one unbounded scan of the same clause — the second check —
    and counts the page queries ``_admitted_ids`` asked for, because a walk that
    stopped using them returns the same ids and would otherwise publish a ratio
    for a read path nobody runs. ``bars`` refuses a walk past either calibrated
    bar.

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
    if verify:
        if any(sample.ids != ids for sample in samples):
            raise RuntimeError(
                f"the walk returned {len(ids)} ids in one round and {len(samples[-1].ids)} in"
                f" another: the instrument no longer mirrors _admitted_ids"
            )
        expected, asked = _admitted_ids_under_count(driver, admission)
        if expected != ids:
            raise RuntimeError(
                f"the paged walk returned {len(ids)} ids but the driver returned"
                f" {len(expected)}: the instrument no longer mirrors _admitted_ids"
            )
        if asked != pages:
            raise RuntimeError(
                f"the driver's admission walk asked for {asked} pages but the timed walk asked for"
                f" {pages}: the instrument no longer mirrors _admitted_ids"
            )
        if samples[0].one_pass_ids != ids:
            raise RuntimeError(
                f"the paged walk returned {len(ids)} ids but one unbounded scan of the"
                f" same clause returned {len(samples[0].one_pass_ids)}: the walk is not one pass"
            )
    rounds = tuple(sample.round_ for sample in samples)
    walk = AdmissionWalk(
        ids=ids,
        per_page=_median_pages(samples),
        rounds=rounds,
        total_ms=statistics.median(round_.walk_ms for round_ in rounds),
        single_scan_ms=statistics.median(round_.single_scan_ms for round_ in rounds),
        one_pass_ids_ms=statistics.median(round_.one_pass_ids_ms for round_ in rounds),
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
    return walk


def bars_block(*, shape: str, rows: int, walk: AdmissionWalk) -> dict[str, Any]:
    """The calibrated bars of one table and how far its measured ratios sit inside them."""
    bars = calibrated_bars(shape, rows)
    measured_raw = round(walk.walk_over_single_scan, 2)
    measured_one_pass = round(walk.walk_over_one_pass, 2)
    if bars is None:
        return {
            "calibrated": False,
            "raw": None,
            "one_pass": None,
            "measured_over_raw": measured_raw,
            "measured_over_one_pass": measured_one_pass,
            "margin_raw": None,
            "margin_one_pass": None,
            "within": None,
            "note": (
                f"no calibrated bar for shape {shape!r} at {rows} rows: the measured ratios are"
                " published ungated"
            ),
        }
    return {
        "calibrated": True,
        "raw": bars.raw,
        "one_pass": bars.one_pass,
        "measured_over_raw": measured_raw,
        "measured_over_one_pass": measured_one_pass,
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
    """
    root = Path(uri)
    stats = table.stats()
    fragment_stats = stats.get("fragment_stats") or {}
    versions = table.list_versions()
    deletion_rows = 0
    if versions:
        deletion_rows = int((versions[-1].get("metadata") or {}).get("total_deletion_file_rows", 0))
    return {
        "live_rows": int(stats.get("num_rows", table.count_rows())),
        "live_fragments": int(fragment_stats.get("num_fragments", 0)),
        "live_small_fragments": int(fragment_stats.get("num_small_fragments", 0)),
        "live_bytes": int(stats.get("total_bytes", 0)),
        "live_deleted_rows": deletion_rows,
        "data_files": sum(1 for _ in root.rglob("data/*.lance")),
        "version_manifests": sum(1 for _ in root.rglob("_versions/*.manifest")),
    }


def study(driver: LanceDbEmbeddedStore, *, name: str, shape: str, rows: int, uri: Path) -> dict[str, Any]:
    """Measure one table: the admission walk, the hydration window and its shape."""
    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module

    admission = _admission()
    _warm_walk(driver, admission)
    walk = walk_pages(driver, admission, bars=calibrated_bars(shape, rows))
    window = walk.ids[:_HYDRATION_WINDOW]
    hydration = hydration_ms(driver, window)
    entry = walk.summary(
        name=name,
        rows=rows,
        page_size=int(driver_module._SCAN_PAGE),  # noqa: SLF001
    )
    entry["shape"] = shape
    entry["bars"] = bars_block(shape=shape, rows=rows, walk=walk)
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
            measured.append(
                {
                    "shape": shape,
                    "from_rows": small_rows,
                    "to_rows": large_rows,
                    "rows_ratio": round(large_rows / small_rows, 2),
                    "total_ms_ratio": round(large_ms / small_ms, 2),
                    "pages_ratio": round(page_ratio, 2),
                    "us_per_row_ratio": (
                        round(float(large["us_per_row"]) / float(small["us_per_row"]), 2)
                        if float(small["us_per_row"])
                        else 0.0
                    ),
                    "exponent": round(math.log(large_ms / small_ms) / math.log(large_rows / small_rows), 2),
                    "exponent_basis": (
                        "pages x per-page cost over one pass (each page reads only the rows past its"
                        " cursor, so the exponent approaches 1); a row-count exponent, not a"
                        " fragment count"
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
            "statement": (
                "only one row-count scale was measured, so neither a growth shape nor a page-size"
                " risk is claimed (not measured)"
            ),
            "page_size_risk": None,
            "hydration": hydration,
        }
    exponents = [entry["exponent"] for entry in growth]
    worst = max(exponents)
    if worst <= 1.25:
        shape = "linear"
    elif worst >= 1.5:
        shape = "quadratic"
    else:
        shape = "superlinear"
    series = [entry for entry in corpora if entry["shape"] == "synthetic"]
    largest = max(series or corpora, key=lambda entry: int(entry["rows"]))
    statement = (
        f"the admission walk grows with a row-count exponent of {worst:.2f} between the measured"
        f" scales of one dataset shape ({shape}); each page reads only the rows past its cursor, so"
        f" the exponent approaches 1"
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
        "| corpus | rows | live fragments | live deleted rows | live MiB | data files on disk"
        " | version manifests | hydration window | hydration ms | per candidate ms |"
    )
    append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for entry in record["corpora"]:
        dataset = entry["dataset"]
        append(
            f"| {entry['name']} | {entry['rows']} | {dataset['live_fragments']}"
            f" | {dataset['live_deleted_rows']} | {round(int(dataset['live_bytes']) / 2**20, 1)}"
            f" | {dataset['data_files']} | {dataset['version_manifests']}"
            f" | {entry['hydration']['window']} | {entry['hydration']['median_ms']}"
            f" | {entry['hydration']['per_candidate_ms']} |"
        )
    append("")
    append("## Growth")
    append("")
    append(
        "| shape | from rows | to rows | rows ratio | total ms ratio | pages ratio | us/row ratio"
        " | exponent |"
    )
    append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for entry in record["growth"]:
        append(
            f"| {entry['shape']} | {entry['from_rows']} | {entry['to_rows']} | {entry['rows_ratio']}"
            f" | {entry['total_ms_ratio']} | {entry['pages_ratio']}"
            f" | {entry['us_per_row_ratio']} | {entry['exponent']} |"
        )
    append("")
    verdict = record["verdict"]
    append("## Verdict")
    append("")
    shape = verdict["shape"] or "not measured"
    exponent = "" if verdict["worst_exponent"] is None else f" (worst exponent {verdict['worst_exponent']})"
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

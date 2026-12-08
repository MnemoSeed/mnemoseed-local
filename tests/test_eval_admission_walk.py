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
#: offset walk, because the calibrated gates belong to other row counts.
_WIDE_BAR = 3.5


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
    # Two measured rounds, then the verify walk: every page is the driver's own.
    assert asked == [None, "c1", "c3"] * 3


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

    honest = walk_mod.walk_pages(wide_driver, admission, bar=_WIDE_BAR)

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
        walk_mod.walk_pages(wide_driver, admission, bar=_WIDE_BAR)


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

    store.delete_chunk("000000000003")
    store.delete_chunk("000000000007")
    deleted = walk_mod.dataset_shape(store._table, uri)  # noqa: SLF001
    assert deleted["live_deleted_rows"] == 2
    assert deleted["live_rows"] == 198

    store._table.optimize(  # noqa: SLF001 - fixture surgery, versions retained
        cleanup_older_than=timedelta(days=3650)
    )
    compacted = walk_mod.dataset_shape(store._table, uri)  # noqa: SLF001
    assert compacted["live_fragments"] == 1
    assert compacted["data_files"] > compacted["live_fragments"]
    assert compacted["live_deleted_rows"] == 0
    assert compacted["live_rows"] == 198


def _entry(
    *,
    name: str,
    shape: str,
    rows: int,
    pages: list[tuple[str | None, int, float]],
    live_fragments: int = 1,
    hydration_ms: float = 10.0,
) -> dict[str, object]:
    """One corpus entry with a real per-page list (cursor, rows, ms)."""
    page_ms = [ms for _, _, ms in pages]
    total_ms = sum(page_ms)
    single_scan_ms = page_ms[0]
    # The same scan converted to ids, which is what the walk itself produces.
    one_pass_ids_ms = single_scan_ms + rows * 0.0001
    return {
        "name": name,
        "shape": shape,
        "rows": rows,
        "page_size": 50_000,
        "pages": len(pages),
        "ids": sum(page_rows for _, page_rows, _ in pages),
        "total_ms": total_ms,
        "us_per_row": total_ms * 1000.0 / rows,
        "page_ms_median": max(page_ms),
        "page_ms_first": page_ms[0],
        "page_ms_last": page_ms[-1],
        "single_scan_ms": single_scan_ms,
        "one_pass_ids_ms": one_pass_ids_ms,
        "walk_over_single_scan": total_ms / single_scan_ms if single_scan_ms else 0.0,
        "walk_over_one_pass": total_ms / one_pass_ids_ms if one_pass_ids_ms else 0.0,
        "per_page": [{"cursor": cursor, "rows": page_rows, "ms": ms} for cursor, page_rows, ms in pages],
        "dataset": {
            "live_rows": rows,
            "live_fragments": live_fragments,
            "live_small_fragments": 0,
            "live_bytes": rows * 64,
            "live_deleted_rows": 0,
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

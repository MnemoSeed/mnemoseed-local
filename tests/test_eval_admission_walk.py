"""The admission walk's pagination must be visible page by page.

``_admitted_ids`` walks the projection scan with ``ORDER BY chunk_id LIMIT page
OFFSET n``. Every page after the first re-scans the table from the top and skips
what the earlier pages already returned, so the page timings are the evidence for
whether that walk is linear or quadratic in row count. The instrument reports one
timing per page and must return exactly the ids the driver returns.

The shape numbers and the projection are pinned as arithmetic: a dataset's
directory holds every retained version, so "files on disk" is not the fragment
count a read walks, and a projection is only published when it is fitted to
measured pages rather than assumed.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from mnemoseed_local.eval import admission_walk as walk_mod
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers import lancedb_embedded
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter, StaticAdmission

_PROFILE = "alice"
_DIM = 8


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


def test_a_two_scale_record_projects_from_the_measured_page_fit() -> None:
    """The projection is the fitted per-page line, not a count of full scans."""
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
    assert risk["model"] == "least-squares fit of page ms on page position over the largest measured walk"
    expected = sum(70.0 + 20.0 * index for index in range(20))
    assert risk["extrapolated_1m_ms"] == round(expected, 1)
    assert risk["per_page_ms"] == 20.0
    assert "page fit" in risk["statement"]
    assert "full scans" not in risk["statement"]


def test_a_single_page_walk_is_not_a_multi_page_fit() -> None:
    """A second scale whose own walk is one page cannot fit a per-page model."""
    small = _entry(name="synthetic-50000", shape="synthetic", rows=50_000, pages=[(None, 50_000, 40.0)])
    large = _entry(name="synthetic-120000", shape="synthetic", rows=120_000, pages=[(None, 50_000, 90.0)])

    record = walk_mod.build_record([small, large], page_size=50_000)

    assert record["verdict"]["page_size_risk"] is None
    assert "not measured" in record["verdict"]["statement"]

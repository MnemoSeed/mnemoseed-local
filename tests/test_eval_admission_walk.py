"""The admission walk's pagination must be visible page by page.

``_admitted_ids`` walks the projection scan with ``ORDER BY chunk_id LIMIT page
OFFSET n``. Every page after the first re-scans the table from the top and skips
what the earlier pages already returned, so the page timings are the evidence for
whether that walk is linear or quadratic in row count. The instrument reports one
timing per page and must return exactly the ids the driver returns.
"""

from __future__ import annotations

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
    assert walk.pages == 3
    assert len(walk.ids) == 5
    assert walk.ids == driver._admitted_ids(admission)  # noqa: SLF001 - fidelity against the driver


def test_the_walk_of_an_empty_scan_reports_the_one_page_it_asked_for(
    driver: LanceDbEmbeddedStore,
) -> None:
    admission = StaticAdmission.from_filter(ChunkFilter(profile_id="nobody", consolidated=False))

    walk = walk_mod.walk_pages(driver, admission)

    assert [page.rows for page in walk.per_page] == [0]
    assert walk.ids == []


def test_the_dataset_shape_reports_the_live_fragments_beside_the_history(
    driver: LanceDbEmbeddedStore, tmp_path: Path
) -> None:
    """The directory holds every retained version; a read only walks the live one."""
    shape = walk_mod.dataset_shape(driver, tmp_path / "chunks.lance")

    assert shape["live_rows"] == 5
    assert shape["live_fragments"] >= 1
    assert shape["live_bytes"] > 0
    assert shape["data_files"] >= shape["live_fragments"]
    assert shape["version_manifests"] >= 1

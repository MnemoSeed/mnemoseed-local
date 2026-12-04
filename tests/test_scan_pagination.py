"""The two paginated readers never truncate by density.

``_focal_scan`` and ``_non_focal_count`` bound their SELECTION at
``_SCAN_PAGE_LIMIT``. Once the decay floor stops riding in the storage filter
(which filters the vector row's frozen weight, not the current one), that bound
must apply to survivors — never to the density order, or a page could stop
before it reaches a row that survives.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from score_support import seed_scores

import mnemoseed_local.config as config_module
from mnemoseed_local.config import load_config
from mnemoseed_local.daemon.memory import NON_FOCAL_FLOOR, MemoryService
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.score_store import ScoreUpdate

_PROFILE = "alice"
_SESSION = "s-me"
_QUERY = "how did AtlasDb indexing go"


def _stamp(chunk_id: str, *, decay: float, ingested_at: float, session_id: str = "s-other") -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id=session_id, source="capture.session", confidence=1.0
        ),
        decay_weight=decay,
        ingested_at=ingested_at,
    )


@pytest.fixture
def built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[MemoryService, Stores]]:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions=8\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    config = load_config(cfg)
    stores = build_stores(config)
    service = MemoryService(stores, config)
    yield service, stores
    service.close()


@pytest.fixture
def service(built: tuple[MemoryService, Stores]) -> MemoryService:
    return built[0]


@pytest.fixture
def stores(built: tuple[MemoryService, Stores]) -> Stores:
    return built[1]


def _write(stores: Stores, stamp: ChunkStamp, *, score_decay: float | None = None) -> None:
    stores.vector.upsert_chunk(stamp, [1.0] + [0.0] * 7, None)
    seed_scores(stores.scores, [stamp])
    if score_decay is not None:
        stores.scores.apply(
            [
                ScoreUpdate(
                    chunk_id=stamp.chunk_id, decay_weight=score_decay, last_reinforced=stamp.ingested_at
                )
            ]
        )


def _focal_ids(service: MemoryService) -> list[str]:
    items, _non_focal = service._focal_scan(_PROFILE, _SESSION, _QUERY, set())
    return [item["id"] for item in items]


def test_the_focal_scan_reads_the_current_weight_not_the_frozen_column(
    service: MemoryService, stores: Stores
) -> None:
    """A reinforced row must be focal even though its vector column is faded."""
    _write(stores, _stamp("reinforced", decay=0.1, ingested_at=5.0), score_decay=0.9)

    assert _focal_ids(service) == ["reinforced"]


def test_the_focal_scan_drops_a_row_whose_current_weight_faded(
    service: MemoryService, stores: Stores
) -> None:
    """The mirror case: a row swept below the floor must not be focal."""
    _write(stores, _stamp("swept", decay=0.9, ingested_at=5.0), score_decay=0.1)

    assert _focal_ids(service) == []


def test_a_page_of_faded_rows_cannot_hide_a_survivor(service: MemoryService, stores: Stores) -> None:
    """The mutation this guards: the flat page limit standing in for the floor."""
    for index in range(60):
        _write(stores, _stamp(f"faded{index:02d}", decay=0.2, ingested_at=1000.0 + index))
    _write(stores, _stamp("survivor", decay=0.9, ingested_at=1.0))

    assert _focal_ids(service) == ["survivor"]


def test_the_non_focal_count_sees_survivors_behind_a_page_of_faded_rows(
    service: MemoryService, stores: Stores
) -> None:
    for index in range(60):
        _write(stores, _stamp(f"faded{index:02d}", decay=0.2, ingested_at=1000.0 + index))
    _write(stores, _stamp("survivor", decay=0.9, ingested_at=1.0))

    count = service._non_focal_count(_PROFILE, _SESSION, set(), set())

    assert count >= 1
    assert count == 1


def test_the_non_focal_count_honours_the_floor_at_current_weights(
    service: MemoryService, stores: Stores
) -> None:
    _write(stores, _stamp("healthy", decay=0.2, ingested_at=1.0), score_decay=0.9)
    _write(stores, _stamp("faded", decay=0.9, ingested_at=2.0), score_decay=0.1)

    assert service._non_focal_count(_PROFILE, _SESSION, set(), set()) == 1


def test_a_store_without_score_rows_resolves_the_missing_row_default(
    service: MemoryService, stores: Stores
) -> None:
    """An unscored row weighs its decay-curve default, never the frozen column.

    Semantics this changes deliberately: before the score split, a store with no
    score rows fell back to the vector column's floor, so a fixture's declared
    value decided focus. That column is a snapshot nobody updates, so the
    readers now resolve the missing-row default from the row's own ingestion
    time instead — a home seeded from scratch therefore reads "faded" for
    everything it captured long ago, which is the truth about those rows.
    """
    import time

    fresh = _stamp("fresh", decay=0.1, ingested_at=time.time())
    ancient = _stamp("ancient", decay=0.9, ingested_at=1.0)
    for stamp in (fresh, ancient):
        stores.vector.upsert_chunk(stamp, [1.0] + [0.0] * 7, None)
    stores.scores._conn().execute("DELETE FROM chunk_score")  # noqa: SLF001 - fixture surgery
    assert stores.scores.count() == 0

    assert _focal_ids(service) == ["fresh"]


def test_the_non_focal_floor_sits_below_the_focal_floor() -> None:
    assert NON_FOCAL_FLOOR <= config_module.DEFAULT_AUTO_RECALL_FOCAL_FLOOR


def test_a_long_faded_run_cannot_hide_the_survivors_behind_it(service: MemoryService, stores: Stores) -> None:
    """The walk is exact: it stops on survivors found, never on rows read.

    Six hundred newest rows are faded and a hundred older ones survive. A fixed
    read window would return nothing here; the survivor walk must return the
    full selection.
    """
    stamps = [
        *(_stamp(f"faded{index:03d}", decay=0.1, ingested_at=2000.0 + index) for index in range(600)),
        *(_stamp(f"old{index:03d}", decay=0.9, ingested_at=1000.0 + index) for index in range(100)),
    ]
    for start in range(0, len(stamps), 100):
        batch = stamps[start : start + 100]
        stores.vector.upsert_chunks([(stamp, [1.0] + [0.0] * 7, None) for stamp in batch])
        seed_scores(stores.scores, batch)

    items = _focal_ids(service)

    assert len(items) == 50
    assert all(chunk_id.startswith("old") for chunk_id in items)

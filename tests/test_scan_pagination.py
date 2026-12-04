"""The two paginated readers never truncate by density.

``_focal_scan`` and ``_non_focal_count`` bound their SELECTION at
``_SCAN_PAGE_LIMIT``. Once the decay floor stops riding in the storage filter
(which filters the vector row's frozen weight, not the current one), that bound
must apply to survivors — never to the density order, or a page could stop
before it reaches a row that survives.

Two more properties live here because they are the same walk: it stops on a
wall-clock budget (so a store where the floor is unfillable cannot make the read
unbounded, at the price of dropping survivors it never reached), and the rows it
pages through sit in one fixed order (``ingested_at`` descending, then
``chunk_id``), so the selection never depends on how many rows a page holds.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from score_support import seed_scores

import mnemoseed_local.config as config_module
from mnemoseed_local.config import load_config
from mnemoseed_local.daemon.memory import (
    _SURVIVOR_SCAN_BUDGET_S,
    NON_FOCAL_FLOOR,
    MemoryService,
)
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.ports import ChunkFilter, Page, PageResult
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


def test_the_walk_budget_is_pinned() -> None:
    """The budget is the read's upper bound, so its value is a contract.

    The measured read cost on the fragmented corpus is ≈2.0 ms per row (a
    4,000-row walk took 8.02 s), so 1.5 s reaches ≈750 rows. The /ingest ack
    runs two of these reads (focal and non-focal) inside a 30 s client budget,
    which puts the pair at ≈3 s.
    """
    assert _SURVIVOR_SCAN_BUDGET_S == 1.5


class _FakeMonotonic:
    """A monotonic clock that advances a fixed step each time it is read."""

    def __init__(self, step: float) -> None:
        self._step = step
        self._now = 0.0

    def __call__(self) -> float:
        current = self._now
        self._now += self._step
        return current


class _CountingVector:
    """Counts the page reads a walk issues."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.reads = 0

    def list_chunks(self, chunk_filter: ChunkFilter, page: Page) -> PageResult[ChunkStamp]:
        self.reads += 1
        return self._inner.list_chunks(chunk_filter, page)  # type: ignore[no-any-return]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_an_unfillable_floor_stops_on_the_clock_and_reports_the_loss(
    service: MemoryService, stores: Stores, caplog: pytest.LogCaptureFixture
) -> None:
    """The bound is wall-clock, and what the clock cuts is dropped and logged.

    A hundred and fifty faded rows sit above two hundred healthy ones, so the
    floor is reachable but only after three pages. A pinned mid-store clock
    expires the budget with nothing found; the walk must stop there, log what it
    dropped, and never report a survivor it did not read — while the same read
    on the real clock finds the selection, which is what makes the loss honest
    rather than a store that simply holds nothing.
    """
    faded = [_stamp(f"faded{index:03d}", decay=0.1, ingested_at=2000.0 + index) for index in range(150)]
    healthy = [_stamp(f"old{index:03d}", decay=0.9, ingested_at=1000.0 + index) for index in range(200)]
    for start in range(0, len(faded) + len(healthy), 100):
        batch = (faded + healthy)[start : start + 100]
        stores.vector.upsert_chunks([(stamp, [1.0] + [0.0] * 7, None) for stamp in batch])
        seed_scores(stores.scores, batch)

    page_reads = _CountingVector(stores.vector)
    instances = {**service._stores.instances, "vector": {"main": page_reads}}
    service._stores = replace(service._stores, instances=instances)  # type: ignore[arg-type]
    floor = config_module.DEFAULT_AUTO_RECALL_FOCAL_FLOOR

    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.daemon.memory"):
        dropped = service._survivor_page(ChunkFilter(profile_id=_PROFILE), floor, clock=_FakeMonotonic(0.5))

    assert dropped == [], "the budget must stop before the survivors, not invent them"
    assert page_reads.reads == 3, "a 1.5 s budget at 0.5 s per page read stops on the third page"
    assert any(
        "survivor walk" in record.getMessage() and "budget" in record.getMessage()
        for record in caplog.records
    ), f"the drop must be logged, got {[record.getMessage() for record in caplog.records]}"

    kept = service._survivor_page(ChunkFilter(profile_id=_PROFILE), floor)
    assert len(kept) == 50, "the rows the budget cut were there to be read"
    assert all(chunk.decay_weight >= floor for chunk in kept)


def test_rows_sharing_one_ingested_at_page_in_one_fixed_order(service: MemoryService, stores: Stores) -> None:
    """A tie group must page in one order, or the selection follows page size.

    Three hundred rows share a single ``ingested_at`` and are written
    newest-id-first, so the store's own row order is the reverse of the
    ``chunk_id`` order the walk promises. Every third row is faded, which forces
    the walk past its first page: the selection must be the first fifty
    survivors of the (``ingested_at`` desc, ``chunk_id`` asc) order — the same
    fifty a single-page read of the whole set yields — never the first fifty
    rows the engine happens to hand back.
    """
    order = [f"c{index:03d}" for index in reversed(range(300))]
    row = {
        chunk_id: _stamp(chunk_id, decay=0.1 if int(chunk_id[1:]) % 3 == 0 else 0.9, ingested_at=500.0)
        for chunk_id in order
    }
    for start in range(0, len(order), 50):
        batch = [row[chunk_id] for chunk_id in order[start : start + 50]]
        stores.vector.upsert_chunks([(stamp, [1.0] + [0.0] * 7, None) for stamp in batch])
        seed_scores(stores.scores, batch)

    expected = [f"c{index:03d}" for index in range(300) if index % 3][:50]
    floor = config_module.DEFAULT_AUTO_RECALL_FOCAL_FLOOR

    walked = service._survivor_page(ChunkFilter(profile_id=_PROFILE), floor)
    assert [chunk.chunk_id for chunk in walked] == expected

    single_page = stores.vector.list_chunks(ChunkFilter(profile_id=_PROFILE), Page(0, 300)).items
    assert [chunk.chunk_id for chunk in single_page if chunk.decay_weight >= floor][:50] == expected

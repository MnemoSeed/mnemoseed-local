"""The in-process vector face: build, incremental upkeep, tripwire, fail-open.

The face has no persisted identity (storage kernel v7 R29): the process that
owns the vector store builds it at startup, keeps it in step with its own writes,
and re-checks it against the store's live row count at most once per second. A
count mismatch means a writer outside this process reached the store, so the
next read rebuilds before serving — the one failure this feature must never ship
is a stale face silently dropping newly captured rows.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from score_support import seed_scores

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter
from mnemoseed_local.storage.score_store import ScoreStore

_DIM = 16
_PROFILE = "alice"
_QUERY = [1.0] + [0.0] * (_DIM - 1)


def _stamp(chunk_id: str, *, decay: float = 1.0) -> ChunkStamp:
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
        decay_weight=decay,
        ingested_at=1.0,
    )


def _vector(cosine: float) -> list[float]:
    rest = (max(0.0, 1.0 - cosine * cosine)) ** 0.5
    return [cosine, rest] + [0.0] * (_DIM - 2)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _stack(tmp_path: Path, clock: _Clock | None = None) -> tuple[LanceDbEmbeddedStore, ScoreStore]:
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM, clock=clock)
    scores = ScoreStore(tmp_path / "scores.db")
    store.attach_scores(scores)
    return store, scores


def _write(store: LanceDbEmbeddedStore, scores: ScoreStore, chunk_id: str, cosine: float) -> None:
    stamp = _stamp(chunk_id)
    store.upsert_chunk(stamp, _vector(cosine), None)
    seed_scores(scores, [stamp])


def _search(store: LanceDbEmbeddedStore, *, top_k: int = 5) -> list[str]:
    hits = store.search(_QUERY, None, ChunkFilter(profile_id=_PROFILE, consolidated=False), top_k)
    return [hit.chunk.chunk_id for hit in hits]


# ------------------------------------------------------------ boot build


def test_the_face_is_built_from_the_store_at_startup(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    for index in range(12):
        _write(store, scores, f"c{index:02d}", 0.9 - index * 0.01)

    store.select_recall_path("split")

    assert store.face is not None
    assert len(store.face) == 12
    assert store.face_rebuilds == 1
    assert _search(store)[0] == "c00"


def test_the_legacy_path_carries_no_face(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.9)

    store.select_recall_path("legacy")

    assert store.face is None
    assert store.recall_path == "legacy"


# ------------------------------------------------- incremental upkeep


def test_a_new_row_lands_in_the_face_without_a_rebuild(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.2)
    store.select_recall_path("split")

    _write(store, scores, "fresh", 0.99)

    assert len(store.face) == 2
    assert store.face_rebuilds == 1
    assert _search(store)[0] == "fresh"


def test_a_bulk_write_lands_in_the_face_without_a_rebuild(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.2)
    store.select_recall_path("split")

    batch = [_stamp("b1"), _stamp("b2")]
    store.upsert_chunks([(stamp, _vector(0.9), None) for stamp in batch])
    seed_scores(scores, batch)

    assert len(store.face) == 3
    assert store.face_rebuilds == 1
    assert _search(store)[:2] == ["b1", "b2"]


def test_a_deleted_row_leaves_the_face_without_a_rebuild(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "gone", 0.99)
    _write(store, scores, "kept", 0.5)
    store.select_recall_path("split")

    store.delete_chunk("gone")

    assert len(store.face) == 1
    assert store.face_rebuilds == 1
    assert _search(store) == ["kept"]


def test_a_purged_range_leaves_the_face_without_a_rebuild(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    stamp = _stamp("purged").model_copy(update={"turn_start": 4, "turn_end": 4})
    store.upsert_chunk(stamp, _vector(0.99), None)
    seed_scores(scores, [stamp])
    _write(store, scores, "kept", 0.5)
    store.select_recall_path("split")

    removed = store.purge_range("s1", 1, 9)

    assert removed == 1
    assert len(store.face) == 1
    assert _search(store) == ["kept"]


def test_a_consolidation_flag_reaches_the_face(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.9)
    store.select_recall_path("split")

    store.mark_consolidated(["c00"])

    assert store.face is not None
    rows = {row.chunk_id: row for row, _ in store.face.rank(["c00"], [1.0] + [0.0] * (_DIM - 1))}
    assert rows["c00"].consolidated is True


# ------------------------------------------------------------ the tripwire


def test_an_out_of_band_write_rebuilds_the_face_on_the_next_read(tmp_path: Path) -> None:
    """The mutation this guards: a face that never re-checks its store.

    The second store stands in for another process writing the same dataset.
    Its row is invisible to the first store's face until the count tripwire
    fires, and then it must be served.
    """
    clock = _Clock()
    store, scores = _stack(tmp_path, clock)
    _write(store, scores, "c00", 0.2)
    store.select_recall_path("split")
    assert _search(store) == ["c00"]

    other = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    stamp = _stamp("outofband")
    other.upsert_chunk(stamp, [1.0] + [0.0] * (_DIM - 1), None)
    seed_scores(scores, [stamp])

    assert _search(store) == ["c00"]  # this read ran the count check, so the window is open
    assert store.face_rebuilds == 1

    clock.now += 5.0

    assert _search(store)[0] == "outofband"
    assert store.face is not None
    assert store.face_rebuilds == 2


def test_the_count_check_is_throttled_to_once_a_second(tmp_path: Path) -> None:
    """The tripwire's disclosed window: a mismatch is served stale for <= 1 s."""
    clock = _Clock()
    store, scores = _stack(tmp_path, clock)
    _write(store, scores, "c00", 0.2)
    store.select_recall_path("split")
    assert _search(store) == ["c00"]  # the count check runs here, opening the window

    other = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    stamp = _stamp("outofband")
    other.upsert_chunk(stamp, [1.0] + [0.0] * (_DIM - 1), None)
    seed_scores(scores, [stamp])

    clock.now += 0.5
    assert _search(store) == ["c00"]
    assert store.face_rebuilds == 1

    clock.now += 1.0
    assert _search(store)[0] == "outofband"
    assert store.face is not None
    assert store.face_rebuilds == 2


# ------------------------------------------------------------- fail-open


def test_a_store_without_a_score_link_serves_the_direct_scan(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Ranking without the current weights would rank on the frozen column."""
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    store.upsert_chunk(_stamp("c00"), [1.0] + [0.0] * (_DIM - 1), None)
    store.select_recall_path("split")

    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        hits = _search(store)

    assert hits == ["c00"]
    assert any("score store" in record.message for record in caplog.records)


def test_a_failed_build_serves_the_direct_scan_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.9)

    def explode() -> Any:
        raise RuntimeError("simulated build failure")

    store._build_face = explode  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        store.select_recall_path("split")
        hits = _search(store)

    assert store.face is None
    assert hits == ["c00"]
    assert any("vector face" in record.message for record in caplog.records)


def test_a_failed_rebuild_after_a_mismatch_still_serves_rows(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock = _Clock()
    store, scores = _stack(tmp_path, clock)
    _write(store, scores, "c00", 0.9)
    store.select_recall_path("split")

    other = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    other.upsert_chunk(_stamp("late"), [0.5] * _DIM, None)

    def explode() -> Any:
        raise RuntimeError("simulated rebuild failure")

    store._build_face = explode  # type: ignore[method-assign]
    clock.now += 5.0
    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        hits = _search(store)

    assert hits, "a rebuild failure must never make recall return an empty set"
    assert any("rebuilt" in record.message or "direct scan" in record.message for record in caplog.records)

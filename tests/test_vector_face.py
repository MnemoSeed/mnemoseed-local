"""The in-process vector face: build, incremental upkeep, tripwire, refusal.

The face has no persisted identity (storage kernel v7 R29): the process that
owns the vector store builds it at startup, keeps it in step with its own writes,
and re-checks it against the store's live row count at most once per second. A
count mismatch means a writer outside this process reached the store, so the
next read rebuilds before serving — the one failure this feature must never ship
is a stale face silently dropping newly captured rows. The face is the read
path's only scorer, so a build that fails refuses the read instead of ranking a
different way.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import numpy
import pytest
from score_support import seed_scores

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter, StorageError
from mnemoseed_local.storage.score_store import ScoreSeedIncompleteError, ScoreStore
from mnemoseed_local.storage.vector_face import FaceRow, VectorFace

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


def _focal_score(store: LanceDbEmbeddedStore, chunk_id: str) -> float:
    """The face's own similarity for one id against the query axis."""
    assert store.face is not None
    for row, similarity in store.face.rank([chunk_id], [1.0] + [0.0] * (_DIM - 1)):
        if row.chunk_id == chunk_id:
            return similarity
    raise AssertionError(f"{chunk_id} is not in the face")


def _face_row(chunk_id: str, *, profile_id: str = "") -> FaceRow:
    return FaceRow(
        chunk_id=chunk_id,
        explicit_pin=False,
        source="capture.session",
        confidence=1.0,
        ingested_at=1.0,
        consolidated=False,
        profile_id=profile_id,
    )


def _engage_split(store: LanceDbEmbeddedStore, scores: ScoreStore) -> None:
    """Engage the read path on a store whose rows already carry score rows."""
    store.attach_scores(scores)
    store.select_recall_path("split")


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

    _engage_split(store, scores)

    assert store.face is not None
    assert len(store.face) == 12
    assert store.face_rebuilds == 1
    assert _search(store)[0] == "c00"


def test_the_legacy_path_is_gone(tmp_path: Path) -> None:
    """The direct scan that ranked inside one vector query no longer exists."""
    from mnemoseed_local.storage.version_gate import StorageVersionError

    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.9)

    with pytest.raises(StorageVersionError, match=r"\[recall\] path"):
        store.select_recall_path("legacy")

    assert store.face is None


# ------------------------------------------------- incremental upkeep


def test_a_new_row_lands_in_the_face_without_a_rebuild(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.2)
    _engage_split(store, scores)

    _write(store, scores, "fresh", 0.99)

    assert len(store.face) == 2
    assert store.face_rebuilds == 1
    assert _search(store)[0] == "fresh"


def test_a_bulk_write_lands_in_the_face_without_a_rebuild(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.2)
    _engage_split(store, scores)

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
    _engage_split(store, scores)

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
    _engage_split(store, scores)

    removed = store.purge_range("s1", 1, 9)

    assert removed == 1
    assert len(store.face) == 1
    assert _search(store) == ["kept"]


def test_a_same_id_rewrite_keeps_the_face_counted_as_the_store_counts(tmp_path: Path) -> None:
    """A re-upsert leaves one live row, so the face must still count one.

    The tripwire compares the store's row count with the face's live rows, and a
    same-id write leaves that count where it was. A face that grows a row per
    rewrite fails the comparison on every read and pays a full rebuild of the
    matrix instead — once a second, for as long as the process serves, with a
    climbing rebuild counter as the only symptom.
    """
    clock = _Clock()
    store, scores = _stack(tmp_path, clock)
    for index in range(6):
        _write(store, scores, f"c{index:02d}", 0.5)
    _write(store, scores, "hot", 0.2)
    _engage_split(store, scores)
    assert store.face is not None
    assert store.face_rebuilds == 1

    for _ in range(40):
        _write(store, scores, "hot", 0.99)
        clock.now += 5.0
        _search(store)
        assert len(store.face) == store.row_count
        assert store.face_rebuilds == 1

    assert _focal_score(store, "hot") > 0.95, "the newest version is the one served"


def test_a_consolidation_flag_reaches_the_face(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.9)
    _engage_split(store, scores)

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
    _engage_split(store, scores)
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
    _engage_split(store, scores)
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


def test_a_store_without_a_score_link_refuses_to_serve(tmp_path: Path) -> None:
    """Ranking without the current weights would rank on nothing at all."""
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    store.upsert_chunk(_stamp("c00"), [1.0] + [0.0] * (_DIM - 1), None)

    with pytest.raises(ScoreSeedIncompleteError, match="score store"):
        store.select_recall_path("split")

    with pytest.raises(ScoreSeedIncompleteError, match="score store"):
        _search(store)


def test_a_failed_build_refuses_instead_of_ranking_differently(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The exact scan is the only read path, so its face failing is a failure.

    There is no scan left to fall back to: serving one would rank the same rows
    by different arithmetic under the same name, and serving nothing would look
    like an empty corpus.
    """
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.9)

    def explode() -> Any:
        raise RuntimeError("simulated build failure")

    store._build_face = explode  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        with pytest.raises(StorageError, match="face"):
            _engage_split(store, scores)
        with pytest.raises(StorageError, match="face"):
            _search(store)

    assert store.face is None
    assert any("vector face" in record.message for record in caplog.records)


def test_a_failed_rebuild_after_a_mismatch_refuses_the_read(tmp_path: Path) -> None:
    """A stale face is never served: the read refuses and the next one retries."""
    clock = _Clock()
    store, scores = _stack(tmp_path, clock)
    _write(store, scores, "c00", 0.9)
    _engage_split(store, scores)

    other = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    other.upsert_chunk(_stamp("late"), [0.5] * _DIM, None)

    def explode() -> Any:
        raise RuntimeError("simulated rebuild failure")

    store._build_face = explode  # type: ignore[method-assign]
    clock.now += 5.0
    with pytest.raises(StorageError, match="face"):
        _search(store)


def test_an_in_place_rewrite_rebuilds_the_face(tmp_path: Path) -> None:
    """The count tripwire alone cannot see a re-upsert: the version must too.

    A writer that replaces an existing row's vector leaves the row count equal,
    so a face that only compared counts would serve the old vector forever.
    """
    clock = _Clock()
    store, scores = _stack(tmp_path, clock)
    _write(store, scores, "c00", 0.2)
    _engage_split(store, scores)
    assert _search(store) == ["c00"]
    assert _focal_score(store, "c00") < 0.5

    other = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    other.upsert_chunk(_stamp("c00"), [1.0] + [0.0] * (_DIM - 1), None)

    clock.now += 5.0
    _search(store)

    assert _focal_score(store, "c00") > 0.99
    assert store.face_rebuilds == 2


def test_the_face_reports_its_rows_in_a_stable_order(tmp_path: Path) -> None:
    """The build pages by id order, so a page boundary cannot swap rows."""
    store, scores = _stack(tmp_path)
    for index in range(30):
        _write(store, scores, f"c{index:02d}", 0.5)
    _engage_split(store, scores)

    ids = [
        row.chunk_id
        for row, _ in store.face.rank(  # type: ignore[union-attr]
            [f"c{index:02d}" for index in reversed(range(30))], [1.0] + [0.0] * (_DIM - 1)
        )
    ]
    assert ids == [f"c{index:02d}" for index in reversed(range(30))]


def test_the_face_serves_under_concurrent_writes(tmp_path: Path) -> None:
    """A read snapshots the containers a mutation replaces; nothing tears."""
    store, scores = _stack(tmp_path)
    for index in range(20):
        _write(store, scores, f"c{index:02d}", 0.5)
    _engage_split(store, scores)
    query = [1.0] + [0.0] * (_DIM - 1)
    errors: list[BaseException] = []

    def reader() -> None:
        try:
            for _ in range(50):
                store.face.rank([f"c{index:02d}" for index in range(20)], query)  # type: ignore[union-attr]
        except BaseException as exc:  # noqa: BLE001 - recorded, then asserted
            errors.append(exc)

    def writer() -> None:
        try:
            for index in range(20, 60):
                store.face.add(  # type: ignore[union-attr]
                    [(_face_row(f"c{index:02d}"), numpy.asarray([0.5] * _DIM, dtype=numpy.float32))]
                )
                store.face.discard([f"c{index:02d}"])  # type: ignore[union-attr]
        except BaseException as exc:  # noqa: BLE001 - recorded, then asserted
            errors.append(exc)

    readers = [threading.Thread(target=reader) for _ in range(3)]
    writers = [threading.Thread(target=writer) for _ in range(2)]
    for thread in [*readers, *writers]:
        thread.start()
    for thread in [*readers, *writers]:
        thread.join()

    assert errors == []


def test_a_read_snapshots_the_containers_under_the_lock(tmp_path: Path) -> None:
    """The pairing that matters: a read must not walk containers mid-swap.

    ``add``/``_grow``/``_compact`` replace the index, matrix, norms and slot
    list; a read that grabbed them one by one could pair an old matrix with a
    new index. The snapshot is taken under the face lock, and this pins that.
    """
    store, scores = _stack(tmp_path)
    _write(store, scores, "c00", 0.9)
    _engage_split(store, scores)
    assert store.face is not None
    entered: list[int] = []
    real_lock = store.face._lock  # noqa: SLF001

    class _SpyLock:
        def __enter__(self) -> None:
            entered.append(1)
            real_lock.__enter__()

        def __exit__(self, *exc: object) -> None:
            real_lock.__exit__(None, None, None)

    store.face._lock = _SpyLock()  # type: ignore[assignment]  # noqa: SLF001

    store.face.rank(["c00"], [1.0] + [0.0] * (_DIM - 1))

    assert entered, "rank did not snapshot the face containers under its lock"


def test_every_write_path_keeps_the_tripwire_satisfied(tmp_path: Path) -> None:
    """Each commit must record the version, or the next read rebuilds the face.

    Five paths commit to the vector table: the two upserts, the single delete,
    the range purge and the consolidation flag. A path that forgets the note
    makes every subsequent read pay a full rebuild — exactly the cost the
    incremental upkeep exists to avoid. The score-column writers are not on the
    list because this row shape has no score columns for them to write.
    """
    clock = _Clock()
    store, scores = _stack(tmp_path, clock)
    _write(store, scores, "c00", 0.9)
    _write(store, scores, "c01", 0.5)
    _engage_split(store, scores)
    assert store.face_rebuilds == 1

    writes: list[tuple[str, Any]] = [
        ("upsert_chunk", lambda: store.upsert_chunk(_stamp("c02"), [0.4] * _DIM, None)),
        (
            "upsert_chunks",
            lambda: store.upsert_chunks([(_stamp("c03"), [0.3] * _DIM, None)]),
        ),
        ("delete_chunk", lambda: store.delete_chunk("c03")),
        ("mark_consolidated", lambda: store.mark_consolidated(["c01"])),
        ("purge_range", lambda: store.purge_range("s1", 0, 0)),
    ]
    for name, write in writes:
        write()
        clock.now += 5.0
        _search(store)
        assert store.face_rebuilds == 1, f"{name} forgot to record the version it produced"


# ------------------------------------------------------- profile counts


def _vector_for(cosine: float) -> numpy.ndarray:
    return numpy.asarray([cosine, max(0.0, 1.0 - cosine * cosine)] + [0.0] * 2, dtype=numpy.float32)


def test_count_profile_counts_only_live_slots_of_one_profile() -> None:
    face = VectorFace(dimensions=4)
    face.load(
        [
            (_face_row("a1", profile_id="alice"), _vector_for(0.9)),
            (_face_row("a2", profile_id="alice"), _vector_for(0.8)),
            (_face_row("b1", profile_id="bob"), _vector_for(0.7)),
        ]
    )

    assert face.count_profile("alice") == 2
    assert face.count_profile("bob") == 1
    assert face.count_profile("nobody") == 0
    assert face.count_profile("") == 0


def test_count_profile_drops_tombstones_and_survives_compaction() -> None:
    face = VectorFace(dimensions=4)
    face.load(
        [
            (_face_row("a1", profile_id="alice"), _vector_for(0.9)),
            (_face_row("a2", profile_id="alice"), _vector_for(0.8)),
            (_face_row("b1", profile_id="bob"), _vector_for(0.7)),
        ]
    )

    face.add([(_face_row("a1", profile_id="alice"), _vector_for(0.1))])
    assert face.count_profile("alice") == 2

    face.discard(["a2"])
    assert face.count_profile("alice") == 1

    for _ in range(70):
        face.add([(_face_row("a1", profile_id="alice"), _vector_for(0.1))])
    assert face.used < 16
    assert face.count_profile("alice") == 1
    assert face.count_profile("bob") == 1

    face.add([(_face_row("a1", profile_id="bob"), _vector_for(0.5))])
    assert face.count_profile("alice") == 0
    assert face.count_profile("bob") == 2

    face.discard(["b1", "a1"])
    assert face.count_profile("bob") == 0


def test_count_profile_reads_the_columns_under_the_lock() -> None:
    face = VectorFace(dimensions=4)
    face.load([(_face_row("a1", profile_id="alice"), _vector_for(0.9))])
    entered: list[int] = []
    real_lock = face._lock  # noqa: SLF001

    class _SpyLock:
        def __enter__(self) -> None:
            entered.append(1)
            real_lock.__enter__()

        def __exit__(self, *exc: object) -> None:
            real_lock.__exit__(None, None, None)

    face._lock = _SpyLock()  # type: ignore[assignment]  # noqa: SLF001
    assert face.count_profile("alice") == 1
    assert entered

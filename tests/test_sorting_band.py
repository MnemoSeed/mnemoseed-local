"""The sorting band: step 1 and step 2 off one in-process structure.

The band is the process's copy of the rows the read path admits and ranks. It
answers the static admission out of columns it already holds, so a read no
longer walks the vector table's id projection to learn what the store would
have said. Two things make that safe, and both are oracles here:

- it answers exactly what the projection scan answers — the same ids, in the
  same order, whichever branch serves the read; a filter it cannot answer takes
  the scan, and a band that fails takes the scan, so no filter ever gets a
  second answer;
- it is never staler than the face it belongs to: a foreign write rebuilds it on
  the ``(version, count)`` tripwire and a foreign weight change reaches the
  bands through the score store's own sequence.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import numpy
import pytest
from score_support import seed_scores

from mnemoseed_local.eval import read_path_stages as stages
from mnemoseed_local.schema.stamp import (
    EXPLICIT_PIN_SOURCE,
    ChunkStamp,
    CognitiveTier,
    Cues,
    Provenance,
)
from mnemoseed_local.storage import vector_face
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter, StaticAdmission
from mnemoseed_local.storage.score_store import (
    REBUILD_INTERVAL_S,
    ScoreStore,
    ScoreUpdate,
    quantize_decay,
)
from mnemoseed_local.storage.vector_face import (
    BAND_COLUMNS,
    BAND_VERSION,
    FaceRow,
    VectorFace,
    band_covers,
)

_DIM = 16
_PROFILE = "alice"
_QUERY = [1.0] + [0.0] * (_DIM - 1)
_TOP_K = 20
#: The recall surface's own filter: the shape every measurement uses.
_RECALL = dict(min_decay=0.4, pin_min_decay=0.15, consolidated=False)


def _vector(cosine: float) -> list[float]:
    """A unit vector whose cosine to the query is exactly `cosine`."""
    rest = max(0.0, 1.0 - cosine * cosine) ** 0.5
    return [cosine, rest] + [0.0] * (_DIM - 2)


def _stamp(
    chunk_id: str,
    *,
    decay: float = 1.0,
    profile: str = _PROFILE,
    source: str = "capture.session",
    session_id: str | None = "s1",
    ingested_at: float = 1.0,
    consolidated: bool = False,
) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=profile,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture",
            session_id=session_id,
            source=source,
            confidence=1.0,
        ),
        decay_weight=decay,
        ingested_at=ingested_at,
        consolidated=consolidated,
    )


class _Clock:
    """A clock the test moves by hand: the intervals are time the test owns."""

    def __init__(self, at: float = 1000.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


def _stack(
    path: Path, *, clock: _Clock | None = None, monotonic: _Clock | None = None
) -> tuple[LanceDbEmbeddedStore, ScoreStore]:
    store = LanceDbEmbeddedStore(uri=path, dimensions=_DIM, clock=clock)
    scores = ScoreStore(path.parent / "scores.db", monotonic=monotonic)
    store.attach_scores(scores)
    return store, scores


def _write(
    store: LanceDbEmbeddedStore,
    scores: ScoreStore,
    chunk_id: str,
    cosine: float,
    **kwargs: Any,
) -> None:
    stamp = _stamp(chunk_id, **kwargs)
    store.upsert_chunk(stamp, _vector(cosine), None)
    seed_scores(scores, [stamp])


@contextmanager
def _forced_scan(driver: LanceDbEmbeddedStore) -> Iterator[None]:
    """Step 1 by the projection scan: the parity oracle's reference branch."""
    setattr(driver, "_band_covers", lambda admission: False)  # noqa: B010 - the switch
    try:
        yield
    finally:
        del driver.__dict__["_band_covers"]


def _hits(
    store: LanceDbEmbeddedStore, chunk_filter: ChunkFilter, query: list[float] | None = None
) -> list[Any]:
    return store.search(query if query is not None else _QUERY, None, chunk_filter, _TOP_K)


def _signature(hits: list[Any]) -> list[tuple[Any, float]]:
    """The whole hit: the stamp's every field plus the fused score, in order."""
    return [(hit.chunk, hit.similarity) for hit in hits]


def _digest(hits: list[tuple[Any, float]]) -> str:
    """A byte-level fingerprint of a whole result: "identical" with no rounding."""
    payload = [[chunk.model_dump(mode="json"), similarity] for chunk, similarity in hits]
    text = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(text).hexdigest()


# ----------------------------------------------------------- the band itself


def test_the_band_declares_the_columns_and_the_version_it_answers() -> None:
    """The column tuple is the contract a reader is built against."""
    assert BAND_COLUMNS == (
        "chunk_id",
        "vector",
        "explicit_pin",
        "source",
        "confidence",
        "ingested_at",
        "consolidated",
        "profile_id",
        "decay_weight",
        "last_reinforced",
    )
    assert BAND_VERSION >= 1
    # Two of the ten are answered by the score store's copy, not held twice.
    assert {"decay_weight", "last_reinforced"} <= set(BAND_COLUMNS)


def test_the_band_covers_every_field_it_materializes() -> None:
    assert band_covers(StaticAdmission(profile_id=_PROFILE))
    assert band_covers(
        StaticAdmission(
            profile_id=_PROFILE,
            ingested_after=1.0,
            ingested_before=2.0,
            consolidated=False,
            chunk_ids=("a", "b"),
        )
    )


@pytest.mark.parametrize(
    "admission",
    [
        StaticAdmission(profile_id=_PROFILE, session_id="s1"),
        StaticAdmission(profile_id=_PROFILE, turn_start=1),
        StaticAdmission(profile_id=_PROFILE, turn_end=2),
        StaticAdmission(profile_id=_PROFILE, entities=("AtlasDb",)),
        StaticAdmission(profile_id=_PROFILE, needs_reconcile=True),
        StaticAdmission(profile_id=_PROFILE, rules_not_null=True),
    ],
    ids=["session", "turn_start", "turn_end", "entities", "reconcile", "rules"],
)
def test_a_field_the_band_does_not_hold_sends_the_read_to_the_scan(
    admission: StaticAdmission,
) -> None:
    """A field the band cannot answer would be a different answer, not a slower one."""
    assert not band_covers(admission)


def test_a_filter_the_band_does_not_cover_answers_through_the_scan(tmp_path: Path) -> None:
    store, scores = _stack(tmp_path / "chunks.lance")
    _write(store, scores, "c00", 0.9)
    _write(store, scores, "c01", 0.5)
    store.select_recall_path("split")
    admission = StaticAdmission(profile_id=_PROFILE, session_id="s1")

    with _forced_scan(store):
        scanned = store._admit_ids(store.face, admission)  # noqa: SLF001

    assert store._admit_ids(store.face, admission) == scanned  # noqa: SLF001
    assert scanned == store._admitted_ids(admission)  # noqa: SLF001


def test_the_band_reports_the_arrays_it_holds(tmp_path: Path) -> None:
    """The band's own cost above the matrix is a norm and the admission columns.

    A reserved slot costs 17 B — a norm (4), a profile code (4), an ingestion
    time (8) and a flag (1) — so this figure follows the capacity and not the
    live row count. Which term bounds the capacity depends on the shape: the
    tombstone ratio (``len(face) * _COMPACT_RATIO``) only binds once a band's
    live rows put the compaction trigger above the floor, and below that floor a
    band walks up to ``_COMPACT_FLOOR + 1`` slots whatever its live row count.
    This shape has superseded nothing, so its figure is the build's own; the
    churned bound is pinned in ``test_the_columns_cost_seventeen_bytes_per_reserved_slot``
    and in the band's own compaction oracle.
    """
    store, scores = _stack(tmp_path / "chunks.lance")
    for index in range(8):
        _write(store, scores, f"c{index:02d}", 0.5)
    store.select_recall_path("split")
    face = store.face
    assert face is not None

    assert face.band_bytes > face.vectors_bytes
    assert face.band_bytes - face.vectors_bytes < 64 * len(face)


# ------------------------------------------------------------------ parity


def _corpus(store: LanceDbEmbeddedStore, scores: ScoreStore) -> None:
    """A corpus where every band column and every tie-break can bite."""
    for index in range(40):
        _write(store, scores, f"warm{index:02d}", 0.9 - index * 0.01, decay=0.9)
    for index in range(30):
        _write(store, scores, f"cold{index:02d}", 0.95 - index * 0.01, decay=0.2)
    for index in range(5):
        _write(
            store,
            scores,
            f"pin{index}",
            0.85 - index * 0.01,
            decay=0.2,
            source=EXPLICIT_PIN_SOURCE,
            session_id=None,
        )
    for index in range(6):
        _write(store, scores, f"merged{index}", 0.4, decay=0.9, consolidated=True)
    for index in range(4):
        _write(store, scores, f"other{index}", 0.99, decay=0.9, profile="bob")
    # Rows at the ingestion boundaries the filters below use, and one tick
    # outside each: an inclusive comparison keeps the first, a strict one drops it.
    _write(store, scores, "at-after", 0.3, decay=0.9, ingested_at=2000.0)
    _write(store, scores, "past-after", 0.31, decay=0.9, ingested_at=1999.9)
    _write(store, scores, "at-before", 0.32, decay=0.9, ingested_at=3000.0)
    _write(store, scores, "past-before", 0.33, decay=0.9, ingested_at=3000.1)
    # Exact vector ties: the ranking's order among them is the admission order.
    for chunk_id in ("tie-b", "tie-a"):
        _write(store, scores, chunk_id, 0.5, decay=0.9)


#: The filter surface, and how many queries each is read with: the recall
#: surface's own filter carries the full 120-query set, the rest are read with
#: enough queries to cross their boundaries.
_FILTERS: dict[str, tuple[ChunkFilter, int]] = {
    "recall": (ChunkFilter(profile_id=_PROFILE, **_RECALL), 120),
    "no-floor": (ChunkFilter(profile_id=_PROFILE, consolidated=False), 24),
    "pin-band": (ChunkFilter(profile_id=_PROFILE, min_decay=0.5, pin_min_decay=0.15), 24),
    "other-profile": (ChunkFilter(profile_id="bob", min_decay=0.4), 24),
    "ingested-window": (ChunkFilter(profile_id=_PROFILE, ingested_after=2000.0, ingested_before=3000.0), 24),
    "id-set": (ChunkFilter(profile_id=_PROFILE, chunk_ids=("warm00", "cold29", "at-after", "absent")), 24),
    # Not covered: both branches scan, and they must still agree.
    "session": (ChunkFilter(profile_id=_PROFILE, session_id="s1", min_decay=0.4), 24),
}


@pytest.fixture(scope="module")
def corpus_home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One corpus for the readings: ninety writes, many read-only visitors."""
    path = tmp_path_factory.mktemp("band-corpus") / "chunks.lance"
    store, scores = _stack(path)
    _corpus(store, scores)
    return path


@pytest.fixture
def corpus(corpus_home: Path) -> LanceDbEmbeddedStore:
    """A read path over that corpus: a fresh band, never a fresh write."""
    store, _scores = _stack(corpus_home)
    store.select_recall_path("split")
    return store


@pytest.mark.parametrize("name", sorted(_FILTERS))
def test_both_branches_serve_byte_identical_results(name: str, corpus: LanceDbEmbeddedStore) -> None:
    """The real oracle: the band and the scan are one answer at two speeds."""
    store = corpus
    chunk_filter, count = _FILTERS[name]
    rng = numpy.random.default_rng(20261209)
    queries = [list(rng.normal(size=_DIM)) for _ in range(count)]

    with _forced_scan(store):
        scanned = [_signature(_hits(store, chunk_filter, query)) for query in queries]

    banded = [_signature(_hits(store, chunk_filter, query)) for query in queries]

    assert banded == scanned
    assert [_digest(hits) for hits in banded] == [_digest(hits) for hits in scanned]
    statics = len(store._admitted_ids(StaticAdmission.from_filter(chunk_filter)))  # noqa: SLF001
    cap = min(_TOP_K, statics)
    assert max(len(hits) for hits in scanned) == cap
    assert all(0 < len(hits) <= cap for hits in scanned)


def test_the_band_keeps_the_order_the_scan_returns(tmp_path: Path) -> None:
    """The ranking breaks similarity ties by the admission order, so it must match.

    The band's own order is its slot order, and an incremental write appends: a
    row that sorts before the built ones is the case the sort exists for.
    """
    store, scores = _stack(tmp_path / "chunks.lance")
    for chunk_id in ("tie-b", "tie-c"):
        _write(store, scores, chunk_id, 0.5, decay=0.9)
    store.select_recall_path("split")
    _write(store, scores, "tie-a", 0.5, decay=0.9)  # appended last, sorts first
    admission = StaticAdmission(profile_id=_PROFILE)

    with _forced_scan(store):
        scanned = store._admit_ids(store.face, admission)  # noqa: SLF001

    assert scanned == ["tie-a", "tie-b", "tie-c"]
    assert store._admit_ids(store.face, admission) == scanned  # noqa: SLF001
    assert [hit.chunk.chunk_id for hit in _hits(store, ChunkFilter(profile_id=_PROFILE))] == scanned


def test_an_ingestion_boundary_row_enters_at_the_boundary(tmp_path: Path) -> None:
    """The scan's comparison is inclusive; a strict one would drop a row."""
    store, scores = _stack(tmp_path / "chunks.lance")
    for chunk_id, ingested in (
        ("past-after", 1999.9),
        ("at-after", 2000.0),
        ("at-before", 3000.0),
        ("past-before", 3000.1),
    ):
        _write(store, scores, chunk_id, 0.5, decay=0.9, ingested_at=ingested)
    store.select_recall_path("split")
    admission = StaticAdmission(profile_id=_PROFILE, ingested_after=2000.0, ingested_before=3000.0)

    with _forced_scan(store):
        assert store._admit_ids(store.face, admission) == ["at-after", "at-before"]  # noqa: SLF001

    assert store._admit_ids(store.face, admission) == ["at-after", "at-before"]  # noqa: SLF001

    # A write after the band is built appends a slot, and that slot's ingestion
    # time is part of the window: a column nobody wrote reads as the epoch and
    # the read silently loses the new row.
    _write(store, scores, "mid-band", 0.5, decay=0.9, ingested_at=2500.0)
    _write(store, scores, "past-band", 0.5, decay=0.9, ingested_at=3000.5)

    with _forced_scan(store):
        assert store._admit_ids(store.face, admission) == [  # noqa: SLF001
            "at-after",
            "at-before",
            "mid-band",
        ]

    assert store._admit_ids(store.face, admission) == ["at-after", "at-before", "mid-band"]  # noqa: SLF001


def test_a_row_with_no_ingestion_time_is_not_in_a_windowed_read(tmp_path: Path) -> None:
    """A NULL ingestion time carries no window: the scan excludes it, so does the band."""
    store, scores = _stack(tmp_path / "chunks.lance")
    _write(store, scores, "dated", 0.5, decay=0.9, ingested_at=2500.0)
    row = store._to_row(_stamp("undated", decay=0.9), _vector(0.5), None)  # noqa: SLF001
    row["ingested_at"] = None
    store._table.merge_insert("chunk_id").when_not_matched_insert_all().execute([row])  # noqa: SLF001
    store.select_recall_path("split")

    windowed = StaticAdmission(profile_id=_PROFILE, ingested_before=3000.0)
    with _forced_scan(store):
        assert store._admit_ids(store.face, windowed) == ["dated"]  # noqa: SLF001
    assert store._admit_ids(store.face, windowed) == ["dated"]  # noqa: SLF001

    unbounded = StaticAdmission(profile_id=_PROFILE)
    assert store._admit_ids(store.face, unbounded) == ["dated", "undated"]  # noqa: SLF001


def test_the_ranking_reads_agree_whether_the_set_is_dense_or_gathered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two reads are one order and one cosine to a floating-point ulp.

    They are not the same bytes: the whole-matrix read and the gathered block
    round the last bit differently, so this asserts what actually holds — the
    order of distinct rows and the value to one ulp.
    """
    store, scores = _stack(tmp_path / "chunks.lance")
    cosines = [0.9 - index * 0.01 for index in range(24)]
    for index, cosine in enumerate(cosines):
        _write(store, scores, f"c{index:02d}", cosine)
    store.select_recall_path("split")
    face = store.face
    assert face is not None
    ids = [f"c{index:02d}" for index in range(24)]
    # A query of norm 2, so a read that forgot the query's norm cannot agree by
    # accident: the whole point is that both reads scale the same way.
    query = [2.0] + [0.0] * (_DIM - 1)

    monkeypatch.setattr(vector_face, "_DENSE_SELECTION_SHARE", 0.0)
    dense = face.rank(ids, query)
    monkeypatch.setattr(vector_face, "_DENSE_SELECTION_SHARE", 2.0)
    gathered = face.rank(ids, query)

    assert [row.chunk_id for row, _ in dense] == list(ids)
    assert [row.chunk_id for row, _ in gathered] == [row.chunk_id for row, _ in dense]
    assert [similarity for _, similarity in dense] == pytest.approx(cosines, abs=1e-6)
    assert [similarity for _, similarity in gathered] == pytest.approx(cosines, abs=1e-6)


def test_a_dense_read_breaks_an_exact_tie_by_the_id_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical vectors tie exactly, and an exact tie is the ranking's id order.

    The gathered read may split such a tie on a rounding difference; the
    whole-matrix read is the one that keeps the admission order, so it is the
    read whose answer is the ranking contract's.
    """
    store, scores = _stack(tmp_path / "chunks.lance")
    _write(store, scores, "tie-b", 0.5)
    store.select_recall_path("split")
    _write(store, scores, "tie-a", 0.5)  # the same vector, appended after the build
    face = store.face
    assert face is not None
    ids = [row.chunk_id for row in face.select(StaticAdmission(profile_id=_PROFILE))]
    assert ids == ["tie-a", "tie-b"]  # admission order is chunk id ascending

    monkeypatch.setattr(vector_face, "_DENSE_SELECTION_SHARE", 0.0)
    hits = face.rank(ids, numpy.asarray(_QUERY, dtype=numpy.float32))

    assert [row.chunk_id for row, _ in hits] == ["tie-a", "tie-b"]
    assert hits[0][1] == hits[1][1]  # an exact tie, not a rounding difference


# ------------------------------------------------------- staleness (weights)


def test_a_foreign_weight_change_reaches_the_admission_within_one_interval(tmp_path: Path) -> None:
    """No store commit, no rebuild: the bands read the score copy."""
    elapsed = _Clock(at=0.0)
    store, scores = _stack(tmp_path / "chunks.lance", monotonic=elapsed)
    _write(store, scores, "faded", 0.9, decay=0.2)
    store.select_recall_path("split")
    chunk_filter = ChunkFilter(profile_id=_PROFILE, min_decay=0.4)
    assert _hits(store, chunk_filter) == []
    rebuilds = store.face_rebuilds

    writer = ScoreStore(scores.path)
    writer.apply([ScoreUpdate(chunk_id="faded", decay_weight=0.9, last_reinforced=1001.0)])

    elapsed.at = REBUILD_INTERVAL_S - 0.1
    assert _hits(store, chunk_filter) == []  # inside the interval: the copy is behind

    elapsed.at = REBUILD_INTERVAL_S
    assert [hit.chunk.chunk_id for hit in _hits(store, chunk_filter)] == ["faded"]
    assert store.face_rebuilds == rebuilds  # the vector table never moved


#: The floor's own seam: the floor is compared as a float64, while every stored
#: weight is an f32 widened, so these two differ by their stored width alone.
_FLOOR = 0.4
_SEAM_BELOW = 0.3999999761581421
_SEAM_ON = _FLOOR - 1e-9


def test_a_floor_seam_row_flips_when_the_copy_rebuilds(tmp_path: Path) -> None:
    """A row on the floor's f32 seam: the copy's staleness decides its admission.

    ``quantize_decay(_SEAM_ON)`` is above the float64 floor and ``_SEAM_BELOW`` is
    under it, so the flip cannot happen on a rounding difference: it happens when
    the reader stops answering from a copy the other handle has moved past. The
    copy and the table are compared directly, because steps 3 and 4 are shared by
    both admission branches and no staleness can separate them.
    """
    elapsed = _Clock(at=0.0)
    store, scores = _stack(tmp_path / "chunks.lance", monotonic=elapsed)
    _write(store, scores, "seam", 0.9, decay=_SEAM_BELOW)
    store.select_recall_path("split")
    chunk_filter = ChunkFilter(profile_id=_PROFILE, min_decay=_FLOOR)

    assert _hits(store, chunk_filter) == []
    assert scores.get_many(["seam"])["seam"].decay_weight == _SEAM_BELOW

    writer = ScoreStore(scores.path)
    writer.apply([ScoreUpdate(chunk_id="seam", decay_weight=_SEAM_ON, last_reinforced=1001.0)])

    # The table itself admits the row even though the raw value is under the floor.
    assert scores._read_many(["seam"])["seam"].decay_weight >= _FLOOR  # noqa: SLF001

    elapsed.at = REBUILD_INTERVAL_S - 0.1
    assert scores.get_many(["seam"])["seam"].decay_weight == _SEAM_BELOW  # the copy is behind
    assert _hits(store, chunk_filter) == []

    elapsed.at = REBUILD_INTERVAL_S
    assert scores.get_many(["seam"])["seam"].decay_weight == quantize_decay(_SEAM_ON)
    assert [hit.chunk.chunk_id for hit in _hits(store, chunk_filter)] == ["seam"]


# ------------------------------------------------------ staleness (the store)


def test_a_foreign_consolidation_rebuilds_the_band_before_it_serves(tmp_path: Path) -> None:
    """A same-count rewrite is the version half of the tripwire."""
    clock = _Clock()
    store, scores = _stack(tmp_path / "chunks.lance", clock=clock)
    _write(store, scores, "c00", 0.9, decay=0.9)
    _write(store, scores, "c01", 0.8, decay=0.9)
    store.select_recall_path("split")
    chunk_filter = ChunkFilter(profile_id=_PROFILE, consolidated=True)
    assert _hits(store, chunk_filter) == []
    assert len(store.face) == 2  # the read above ran the count check, opening the window

    other = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    other.mark_consolidated(["c00"])

    clock.at += 5.0

    assert [hit.chunk.chunk_id for hit in _hits(store, chunk_filter)] == ["c00"]
    assert store.face_rebuilds == 2


def test_the_band_returns_after_a_foreign_write_rebuilds_the_face(tmp_path: Path) -> None:
    """A band failure lasts until the face it belongs to is rebuilt."""
    clock = _Clock()
    store, scores = _stack(tmp_path / "chunks.lance", clock=clock)
    _write(store, scores, "c00", 0.9, decay=0.9)
    store.select_recall_path("split")
    chunk_filter = ChunkFilter(profile_id=_PROFILE)
    admission = StaticAdmission(profile_id=_PROFILE)
    expected = [hit.chunk.chunk_id for hit in _hits(store, chunk_filter)]
    face = store.face
    assert face is not None

    def explode(candidate: StaticAdmission) -> list[FaceRow]:
        raise RuntimeError("simulated band failure")

    face.select = explode  # type: ignore[method-assign]
    assert [hit.chunk.chunk_id for hit in _hits(store, chunk_filter)] == expected
    assert store._band_covers(admission) is False  # noqa: SLF001

    other = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    other.upsert_chunk(_stamp("c01", decay=0.9), _vector(0.5), None)
    clock.at += 5.0

    assert [hit.chunk.chunk_id for hit in _hits(store, chunk_filter)] == ["c00", "c01"]
    assert store.face_rebuilds == 2
    assert store._band_covers(admission) is True  # noqa: SLF001
    with _forced_scan(store):
        assert store._admit_ids(store.face, admission) == ["c00", "c01"]  # noqa: SLF001
    assert store._admit_ids(store.face, admission) == ["c00", "c01"]  # noqa: SLF001


# ---------------------------------------------------------------- fail-open


def test_a_band_that_cannot_answer_takes_the_scan_and_says_so_once(
    corpus: LanceDbEmbeddedStore, caplog: pytest.LogCaptureFixture
) -> None:
    """The band has a slower branch with the same answer, so a failure degrades."""
    store = corpus
    chunk_filter = ChunkFilter(profile_id=_PROFILE, **_RECALL)
    expected = _signature(_hits(store, chunk_filter))
    face = store.face
    assert face is not None

    def explode(admission: StaticAdmission) -> list[FaceRow]:
        raise RuntimeError("simulated band failure")

    face.select = explode  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        assert _signature(_hits(store, chunk_filter)) == expected
        assert _signature(_hits(store, chunk_filter)) == expected

    assert store._band_covers(StaticAdmission(profile_id=_PROFILE)) is False  # noqa: SLF001
    assert len([record for record in caplog.records if "band" in record.message]) == 1
    assert _signature(_hits(store, chunk_filter)) == expected


# ------------------------------------------------------------- the instrument


def test_the_stage_record_names_the_branch_it_measured(corpus: LanceDbEmbeddedStore) -> None:
    """A decomposition has to say which step 1 it priced, and mean it."""
    store = corpus
    face = store.face
    assert face is not None
    chunk_filter = ChunkFilter(profile_id=_PROFILE, **_RECALL)
    answered: list[int] = []
    real_select = face.select

    def spy(admission: StaticAdmission) -> list[FaceRow]:
        answered.append(1)
        return real_select(admission)

    face.select = spy  # type: ignore[method-assign]

    banded = stages.staged_search(store, _QUERY, None, chunk_filter, _TOP_K)
    assert answered == [1]
    with _forced_scan(store):
        scanned = stages.staged_search(store, _QUERY, None, chunk_filter, _TOP_K)
    assert answered == [1]  # the forced pass did not touch the band

    assert banded.counts["banded"] == 1
    assert scanned.counts["banded"] == 0
    assert _signature(list(banded.hits)) == _signature(list(scanned.hits))
    assert banded.counts["admitted_ids"] == scanned.counts["admitted_ids"]


def test_the_stage_record_does_not_publish_a_failed_band(corpus: LanceDbEmbeddedStore) -> None:
    """A select that fails is answered by the scan, so the pass is not banded."""
    store = corpus
    face = store.face
    assert face is not None
    chunk_filter = ChunkFilter(profile_id=_PROFILE, **_RECALL)

    def explode(admission: StaticAdmission) -> list[FaceRow]:
        raise RuntimeError("simulated band failure")

    face.select = explode  # type: ignore[method-assign]
    staged = stages.staged_search(store, _QUERY, None, chunk_filter, _TOP_K)

    assert staged.counts["banded"] == 0
    with _forced_scan(store):
        scanned = stages.staged_search(store, _QUERY, None, chunk_filter, _TOP_K)
    assert staged.counts["admitted_ids"] == scanned.counts["admitted_ids"]


# ------------------------------------------------------------ incremental upkeep


def test_the_face_build_reads_the_profile_column(tmp_path: Path) -> None:
    """The band's profile scope comes from the store, like every other column."""
    store, scores = _stack(tmp_path / "chunks.lance")
    _write(store, scores, "a", 0.5, profile="alice")
    _write(store, scores, "b", 0.5, profile="bob")
    store.select_recall_path("split")
    face = store.face
    assert face is not None

    assert [row.chunk_id for row in face.select(StaticAdmission(profile_id="bob"))] == ["b"]
    assert [row.chunk_id for row in face.select(StaticAdmission(profile_id="alice"))] == ["a"]
    assert face.select(StaticAdmission(profile_id="nobody")) == []


def test_a_new_row_carries_its_profile_into_the_band(tmp_path: Path) -> None:
    """An incremental write must fill the admission columns, not only the vector."""
    store, scores = _stack(tmp_path / "chunks.lance")
    _write(store, scores, "seed", 0.2, profile="alice")
    store.select_recall_path("split")
    rebuilds = store.face_rebuilds

    _write(store, scores, "fresh", 0.9, profile="bob")

    assert store.face_rebuilds == rebuilds
    assert [hit.chunk.chunk_id for hit in _hits(store, ChunkFilter(profile_id="bob"))] == ["fresh"]
    assert [hit.chunk.chunk_id for hit in _hits(store, ChunkFilter(profile_id="alice"))] == ["seed"]


def test_a_consolidation_flag_reaches_the_band_column(tmp_path: Path) -> None:
    """The flag has two homes: the row and the array the admission reads."""
    store, scores = _stack(tmp_path / "chunks.lance")
    _write(store, scores, "c00", 0.9)
    store.select_recall_path("split")
    merged = StaticAdmission(profile_id=_PROFILE, consolidated=True)

    assert store._admit_ids(store.face, merged) == []  # noqa: SLF001

    store.mark_consolidated(["c00"])

    assert store._admit_ids(store.face, merged) == ["c00"]  # noqa: SLF001


def test_a_grow_carries_every_admission_column_forward(tmp_path: Path) -> None:
    """A write past the reserved capacity reallocates the columns, not just the matrix.

    The band is built with a reserve and grows by doubling. A grow that carried
    the matrix and the slots forward and left a column at its default would make
    every row written before it invisible to a read filtering on that column,
    while the projection scan still returns them.
    """
    store, scores = _stack(tmp_path / "chunks.lance")
    before = [f"c{index:02d}" for index in range(4)]
    for chunk_id in before:
        _write(store, scores, chunk_id, 0.5, decay=0.9)
    store.select_recall_path("split")

    after = [f"c{index:02d}" for index in range(4, 24)]
    for chunk_id in after:
        _write(store, scores, chunk_id, 0.5, decay=0.9)

    admission = StaticAdmission(profile_id=_PROFILE, consolidated=False)
    with _forced_scan(store):
        scanned = store._admit_ids(store.face, admission)  # noqa: SLF001

    assert scanned == before + after
    assert store._admit_ids(store.face, admission) == scanned  # noqa: SLF001


def test_the_band_leaves_a_deleted_row_unreachable(tmp_path: Path) -> None:
    """A tombstone keeps its slot; the materialized row list drops it.

    The cleared profile code additionally makes the tombstone unreachable to
    every profile, so it is defence in depth rather than the load-bearing guard:
    the row filter on a ``None`` slot is what an admission actually relies on.
    """
    store, scores = _stack(tmp_path / "chunks.lance")
    _write(store, scores, "gone", 0.9)
    _write(store, scores, "kept", 0.5)
    store.select_recall_path("split")

    store.delete_chunk("gone")

    admission = StaticAdmission(profile_id=_PROFILE)
    assert store._admit_ids(store.face, admission) == ["kept"]  # noqa: SLF001
    assert [hit.chunk.chunk_id for hit in _hits(store, ChunkFilter(profile_id=_PROFILE))] == ["kept"]


# ------------------------------------------- one read, one committed version


#: How long a read waits inside the predicate for the injected write. The write
#: it waits for takes microseconds, so this is three orders of magnitude of
#: headroom: a read that owns the face waits it out and finishes on the version
#: it started from, and a read that does not is overtaken by the write.
_WINDOW_WAIT_S = 0.4

#: A harness bound only: the writer always reports, so this keeps a thread that
#: failed to start from hanging the suite.
_JOIN_TIMEOUT_S = 10.0


def _band_row(chunk_id: str, *, ingested_at: float, consolidated: bool, profile: str = _PROFILE) -> FaceRow:
    return FaceRow(
        chunk_id=chunk_id,
        explicit_pin=False,
        source="capture.session",
        confidence=1.0,
        ingested_at=ingested_at,
        consolidated=consolidated,
        profile_id=profile,
    )


def _band_entry(row: FaceRow) -> tuple[FaceRow, numpy.ndarray]:
    return row, numpy.asarray(_vector(0.5), dtype=numpy.float32)


def _admits(row: FaceRow, admission: StaticAdmission) -> bool:
    """Whether a row's own column values satisfy `admission`."""
    if row.profile_id != admission.profile_id:
        return False
    if admission.ingested_after is not None and row.ingested_at < admission.ingested_after:
        return False
    if admission.ingested_before is not None and row.ingested_at > admission.ingested_before:
        return False
    if admission.consolidated is not None and row.consolidated != admission.consolidated:
        return False
    return True


class _UpsertBetweenTheLines:
    """A same-id re-upsert that tries to commit between two lines of one admission.

    The ingestion column is handed over wrapped, so the comparison that ends the
    ingestion window hands control here once it has produced its own result: the
    mask already holds that window's verdict while the consolidation line is
    still ahead. That is the window the predicate is torn in when a write can
    still reach the columns. The write takes the face's public path, so what
    orders it against the read is the face's own locking at both ends and not
    this harness: a reader that owns the face waits the write out and keeps the
    version it started from, and one that does not is overtaken mid-predicate.
    """

    def __init__(self, face: VectorFace, entry: tuple[FaceRow, numpy.ndarray]) -> None:
        self._face = face
        self._entry = entry
        self._wanted = threading.Event()
        self._reported = threading.Event()
        self._writer: threading.Thread | None = None
        self.landed = False

    def __enter__(self) -> _UpsertBetweenTheLines:
        trigger = self._trigger

        class _IngestionColumn(numpy.ndarray):
            def __le__(self, other: Any) -> numpy.ndarray:
                comparison = numpy.ndarray.__le__(self, other)
                trigger()
                return comparison

        column = self._face._ingested.view(_IngestionColumn)  # noqa: SLF001
        self._face._ingested = column  # noqa: SLF001
        self._writer = threading.Thread(target=self._commit, daemon=True)
        self._writer.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._wanted.set()  # a read that never reached the window releases the writer
        if self._writer is not None:
            self._writer.join(_JOIN_TIMEOUT_S)

    def _trigger(self) -> None:
        if self._wanted.is_set():
            return
        self._wanted.set()
        self._reported.wait(_WINDOW_WAIT_S)

    def _commit(self) -> None:
        self._wanted.wait()
        self._face.add([self._entry])
        self.landed = True
        self._reported.set()


def test_a_select_never_answers_with_a_row_the_admission_does_not_admit() -> None:
    """A re-upsert inside the predicate must not leak a row past both versions.

    The first committed version carries the window but not the flag; the second
    carries the flag but not the window. Neither is admitted, so the band's
    answer is empty — and a read that evaluates the window against one version
    and the flag against the next admits the second on the first's verdict.
    """
    first = _band_row("row", ingested_at=10.0, consolidated=True)
    second = _band_row("row", ingested_at=20.0, consolidated=False)
    admission = StaticAdmission(profile_id=_PROFILE, ingested_before=15.0, consolidated=False)
    face = VectorFace(dimensions=_DIM)
    face.load([_band_entry(first)])

    with _UpsertBetweenTheLines(face, _band_entry(second)) as upsert:
        admitted = face.select(admission)

    assert upsert.landed, "the injected re-upsert never committed"
    assert [row for row in admitted if not _admits(row, admission)] == []
    assert admitted == []


def test_a_select_still_serves_a_row_a_committed_version_admits() -> None:
    """The same interleaving, with a version the admission does admit."""
    first = _band_row("row", ingested_at=10.0, consolidated=True)
    second = _band_row("row", ingested_at=20.0, consolidated=False)
    admission = StaticAdmission(profile_id=_PROFILE, ingested_before=15.0, consolidated=True)
    face = VectorFace(dimensions=_DIM)
    face.load([_band_entry(first)])

    with _UpsertBetweenTheLines(face, _band_entry(second)) as upsert:
        admitted = face.select(admission)

    assert upsert.landed, "the injected re-upsert never committed"
    assert [row for row in admitted if not _admits(row, admission)] == []
    assert admitted == [first]

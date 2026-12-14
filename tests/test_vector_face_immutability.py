"""Published slots are immutable, and a read's snapshot decides what it scores.

A read takes the containers it walks under the face lock and then scores outside
it, so nothing a write does to an already-published slot may change what that
read reports. Two halves make that true, and the oracles here are the halves:

- a same-id write appends a slot of its own and hands the id to it; the slot it
  superseded keeps its bytes and its row object, because a reader may still be
  walking them;
- an id the index resolves past the read's snapshot is dropped, because the
  read's arrays end where the snapshot ended: a slot past it is not indexable in
  the whole-matrix branch and not scoreable in the gather branch.

Two more hold the same line a level up: the live count a store-count tripwire
compares never moves inside a write that replaces a row with a row, and the
admission columns ``select`` admits by are read in one hold with the row it
returns, so a flag raised in between cannot answer past its own predicate.

Every oracle is deterministic. The write is fired from inside the read it races,
by a container subclass whose read hook runs one real ``face.add`` where the
branch reads, so no oracle rests on thread pressure. What a read may report is
any version the run committed — never the last two, and never a blend of them.
"""

from __future__ import annotations

import threading
from typing import Any

import numpy

from mnemoseed_local.storage import vector_face
from mnemoseed_local.storage.ports import StaticAdmission
from mnemoseed_local.storage.vector_face import FaceRow, VectorFace

#: How long a hooked read waits for the write it injected to land before it
#: carries on, and how long a test waits for the hook's own thread.
_WINDOW_WAIT_S = 0.4
_JOIN_TIMEOUT_S = 10.0

_DIM = 16
_PROFILE = "alice"
_QUERY = numpy.asarray([1.0] + [0.0] * (_DIM - 1), dtype=numpy.float32)
#: A float32 score agrees with itself to about 1.7e-8 on this shape, and the
#: versions below sit 0.39 apart, so this admits a version's own answer and no
#: answer assembled from two of them.
_TOLERANCE = 1e-5
#: The version a same-id write installs: a new direction *and* a new norm, so a
#: read that divides one version's vector by another's norm cannot pass for one.
#: The old version scores 1.0, the new one 0.196, and the pairing 0.588.
_NEW_COSINE = 0.196
_NEW_NORM = 3.0


def _row(chunk_id: str, *, ingested_at: float = 1.0, consolidated: bool = False) -> FaceRow:
    return FaceRow(
        chunk_id=chunk_id,
        explicit_pin=False,
        source="capture.session",
        confidence=1.0,
        ingested_at=ingested_at,
        consolidated=consolidated,
        profile_id=_PROFILE,
    )


def _vector(cosine: float, norm: float = 1.0) -> numpy.ndarray:
    """A vector of `norm` whose cosine to the query axis is `cosine`."""
    rest = max(0.0, 1.0 - cosine * cosine) ** 0.5
    return numpy.asarray([norm * cosine, norm * rest] + [0.0] * (_DIM - 2), dtype=numpy.float32)


def _band(warm: int, hot: tuple[FaceRow, numpy.ndarray]) -> tuple[VectorFace, list[str]]:
    """A face of `warm` settled rows and the row the oracles rewrite."""
    face = VectorFace(dimensions=_DIM)
    entries = [(_row(f"c{index:02d}"), _vector(0.5)) for index in range(warm)]
    face.load([*entries, hot])
    return face, [row.chunk_id for row, _ in entries] + [hot[0].chunk_id]


class _Committed:
    """Every version the run committed, and the answer each one scores.

    The admissible set is the whole run and not its last two entries: the fix
    may land a read on any version committed while it was in flight, so a
    checker that admitted only the newest would fail a correct answer. A version
    is keyed by its row object, because two commits of one id may carry equal
    columns and still be two versions.
    """

    def __init__(self) -> None:
        self._answers: dict[str, dict[int, float]] = {}

    def commit(self, row: FaceRow, vector: numpy.ndarray) -> None:
        """Record one committed version with the score the band gives it alone."""
        face = VectorFace(dimensions=_DIM)
        face.load([(row, vector)])
        ((_, similarity),) = face.rank([row.chunk_id], _QUERY)
        self._answers.setdefault(row.chunk_id, {})[id(row)] = similarity

    def admits(self, row: FaceRow, similarity: float) -> bool:
        """Whether this row at this similarity is one version's own answer."""
        expected = self._answers.get(row.chunk_id, {}).get(id(row))
        return expected is not None and abs(expected - similarity) <= _TOLERANCE

    def holds(self, row: FaceRow) -> bool:
        """Whether this row object is one the run committed (identity, not value)."""
        return id(row) in self._answers.get(row.chunk_id, {})


class _WriteAtTheRead:
    """One real same-id write, fired from inside the read line it races.

    The matrix is handed over wrapped, so the numeric step of one branch calls
    here at the line it reads through: the matvec of the whole-matrix branch, or
    the slot gather of the branch that reads only its own rows. Both sit after
    the denominator the read already took and before the vectors it has not read
    yet, which is the only window in which one score can come from two commits.
    The write takes the face's public path, so the only thing ordering the two
    is the face's own structure. The write may also grow the matrix, which
    replaces the face's own reference; the read in flight holds the view this
    hook wrapped and a grow copies rather than rewrites it, so the hook holds
    for the whole arm either way.
    """

    def __init__(self, face: VectorFace, entries: list[tuple[FaceRow, numpy.ndarray]], *, at: str) -> None:
        self._face = face
        self._entries = entries
        self._at = at
        self.landed = 0
        self.first: str | None = None

    def install(self) -> None:
        hook = self

        class _Matrix(numpy.ndarray):
            def __array_ufunc__(self, ufunc: Any, method: str, *inputs: Any, **kwargs: Any) -> Any:
                if ufunc is numpy.matmul and method == "__call__":
                    hook._fire("matvec")
                base = tuple(
                    numpy.asarray(value) if isinstance(value, _Matrix) else value for value in inputs
                )
                return getattr(ufunc, method)(*base, **kwargs)

            def __getitem__(self, item: Any) -> Any:
                if isinstance(item, numpy.ndarray) and item.dtype.kind in "iu":
                    hook._fire("gather")
                return super().__getitem__(item)

        self._face._vectors = self._face._vectors.view(_Matrix)  # noqa: SLF001

    def _fire(self, branch: str) -> None:
        if self.first is None:
            self.first = branch
        if branch != self._at or not self._entries:
            return
        row, vector = self._entries.pop(0)
        self._face.add([(row, vector)])
        self.landed += 1


class _InsertAtTheResolution:
    """One real insert, fired where a read resolves its ids against the index.

    The id index is handed over wrapped, so the first lookup a read makes calls
    back here and the insert lands after the read took its snapshot and before
    it finished resolving. No order of the id publish and the used mark closes
    that window, because the read observes the two at different moments.
    """

    def __init__(self, face: VectorFace, entry: tuple[FaceRow, numpy.ndarray]) -> None:
        self._face = face
        self._entry: tuple[FaceRow, numpy.ndarray] | None = entry
        self.landed = 0

    def install(self) -> None:
        hook = self

        class _Index(dict[str, int]):
            def get(self, key: str, default: int | None = None) -> int | None:
                value = dict.get(self, key, default)
                hook._fire()
                return value

            def __contains__(self, key: object) -> bool:
                present = dict.__contains__(self, key)
                hook._fire()
                return present

            def __getitem__(self, key: str) -> int:
                value = dict.__getitem__(self, key)
                hook._fire()
                return value

        self._face._index = _Index(self._face._index)  # noqa: SLF001

    def _fire(self) -> None:
        if self._entry is None:
            return
        entry, self._entry = self._entry, None
        self._face.add([entry])
        self.landed += 1


# ------------------------------------------------------- the two read branches


def test_a_whole_band_read_never_scores_a_row_between_its_versions() -> None:
    """The whole-matrix branch: the write lands at the matvec.

    The read has already taken the norms the matrix is divided by and has not
    yet read the vectors it multiplies. Put a commit between the two and the
    score is neither version's: the installed vector carries three times the
    norm and a direction of its own, so dividing it by the old norm lands on
    0.588 where the versions score 1.0 and 0.196.
    """
    old = (_row("hot"), _vector(1.0))
    new = (_row("hot", ingested_at=2.0), _vector(_NEW_COSINE, _NEW_NORM))
    committed = _Committed()
    committed.commit(*old)
    committed.commit(*new)
    face, ids = _band(9, old)
    nested = _WriteAtTheRead(face, [new], at="matvec")

    nested.install()
    reported = face.rank(ids, _QUERY)

    assert nested.landed == 1, "the injected write never committed"
    assert nested.first == "matvec", "the read took the whole-matrix branch"
    assert len(reported) == len(ids), "the whole band is read, one row per id"
    ((row, similarity),) = [(row, similarity) for row, similarity in reported if row.chunk_id == "hot"]
    assert committed.admits(row, similarity), f"hot scored {similarity}"


def test_a_single_id_read_never_scores_a_row_between_its_versions() -> None:
    """The slot-gather branch: the same write, fired at the gather instead.

    One id reads its own rows rather than the whole matrix, so the branch reads
    the vectors through a gather. The write lands there: the gather must copy
    the version the read's snapshot published, not the one being written. The
    same direction-and-norm perturbation arms the oracle — a read that pairs the
    new vector with the old norm scores 0.588, and neither version does.
    """
    old = (_row("hot"), _vector(1.0))
    new = (_row("hot", ingested_at=2.0), _vector(_NEW_COSINE, _NEW_NORM))
    committed = _Committed()
    committed.commit(*old)
    committed.commit(*new)
    face, _ = _band(9, old)
    nested = _WriteAtTheRead(face, [new], at="gather")

    blended = float(new[1] @ _QUERY / float(numpy.linalg.norm(old[1])))
    assert not committed.admits(new[0], blended), "the torn answer is inside the admissible set"

    nested.install()
    ((row, similarity),) = face.rank(["hot"], _QUERY)

    assert nested.landed == 1, "the injected write never committed"
    assert nested.first == "gather", "the read took the slot-gather branch"
    assert committed.admits(row, similarity), f"hot scored {similarity}"


def test_a_hot_row_read_under_a_writer_is_always_one_committed_version() -> None:
    """A writer rewriting one row while reads run: every answer is one version.

    The deterministic arms above pin the mechanism at both branches; this one
    pins that a real writer thread cannot find a third answer through either
    step of the read under the same facing.
    """
    versions = [
        (_row("hot", ingested_at=float(index + 2)), _vector(0.2 + index * 0.05)) for index in range(4)
    ]
    old = (_row("hot"), _vector(1.0))
    committed = _Committed()
    committed.commit(*old)
    for version in versions:
        committed.commit(*version)
    face, _ = _band(9, old)
    admission = StaticAdmission(profile_id=_PROFILE, chunk_ids=("hot",))
    stop = threading.Event()
    errors: list[str] = []

    def writer() -> None:
        try:
            while not stop.is_set():
                for version in versions:
                    face.add([version])
        except BaseException as exc:  # noqa: BLE001 - recorded, then asserted
            errors.append(f"{type(exc).__name__}: {exc}")

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for _ in range(200):
            for row in face.select(admission):
                if not committed.holds(row):
                    errors.append(f"select reported a row no version committed: {row.ingested_at}")
            for row, similarity in face.rank(["hot"], _QUERY):
                if not committed.admits(row, similarity):
                    errors.append(f"rank reported {row.ingested_at} at {similarity}")
    finally:
        stop.set()
        thread.join(5.0)

    assert errors == []


# ------------------------------------------------- the published slot itself


def test_a_superseded_slot_keeps_the_bytes_and_the_row_a_reader_holds() -> None:
    """The slot a same-id write leaves behind is never written again.

    A read captures the matrix and the row list under the lock and walks them
    afterwards, so the slot it captured has to stay what it captured: the bytes
    it divides by and the row object it reports, both from the version that was
    published when it took its snapshot. The id moves to a slot of its own, and
    the superseded slot becomes a tombstone no admission reaches.
    """
    old = (_row("hot"), _vector(1.0))
    new = (_row("hot", ingested_at=2.0), _vector(_NEW_COSINE, _NEW_NORM))
    face, _ = _band(4, old)
    used_before = face._used  # noqa: SLF001
    published = face._vectors[:used_before].copy()  # noqa: SLF001
    held = list(face._slots)  # noqa: SLF001

    face.add([new])

    assert numpy.array_equal(face._vectors[:used_before], published)  # noqa: SLF001
    assert all(face._slots[slot] is held[slot] for slot in range(used_before))  # noqa: SLF001
    assert len(face) == used_before, "a same-id write is one row either way"
    assert face._index["hot"] == used_before  # noqa: SLF001

    ((row, similarity),) = face.rank(["hot"], _QUERY)
    assert row is new[0]
    assert abs(similarity - _NEW_COSINE) <= _TOLERANCE
    admitted = face.select(StaticAdmission(profile_id=_PROFILE, chunk_ids=("hot",)))
    assert [candidate.chunk_id for candidate in admitted] == ["hot"]
    assert admitted[0] is new[0]
    every = face.select(StaticAdmission(profile_id=_PROFILE))
    assert [candidate.chunk_id for candidate in every].count("hot") == 1
    assert len(every) == used_before, "a tombstone is not a row an admission can return"


def test_same_id_writes_are_reclaimed_by_a_compaction() -> None:
    """Superseded slots count as dead, so a rewrite workload compacts at all.

    A superseded slot is unreachable but still walked by every read, so the
    trigger has to count it: a delete-only count is zero for a workload that
    only rewrites, and the matrix grows one slot per write forever.

    The trigger has two terms and this shape is above the floor, so the ratio is
    the one that binds and every mutation is sampled rather than the last: below
    the floor a band walks its tombstones up to the floor whatever its live row
    count, and it cannot state this bound at all.
    """
    old = (_row("hot"), _vector(1.0))
    face, ids = _band(39, old)
    live = len(face)
    assert live == 40, "the warm rows and the rewritten one"
    assert live * 2 > vector_face._COMPACT_FLOOR, "the ratio, not the floor, bounds this shape"
    assert vector_face._COMPACT_RATIO == 2, "the tombstone cap the trigger is pinned to"

    for index in range(120):
        face.add([(_row("hot", ingested_at=float(index + 2)), _vector(0.2))])
        assert face.used <= 2 * live, f"write {index} left {face.used} slots for {live} live rows"

    assert len(face) == live, "one row per id, however many times it is written"
    assert face.band_bytes - face.vectors_bytes < 64 * live, "the columns the ratio bounds"
    ((row, similarity),) = face.rank(["hot"], _QUERY)
    assert row.ingested_at == 121.0
    assert abs(similarity - 0.2) <= _TOLERANCE
    assert len(face.rank(ids, _QUERY)) == live, "a compaction keeps every live id"


def test_the_columns_cost_seventeen_bytes_per_reserved_slot() -> None:
    """What the band holds above the matrix is priced per reserved slot.

    A norm (4 B), a profile code (4), an ingestion time (8) and a flag (1) are
    reserved together by a build or a grow, so the figure follows the capacity
    and never the live row count. That is why the report publishes the slots
    beside these bytes: a rewrite workload pays more of them than it has rows.
    """
    face, _ = _band(39, (_row("hot"), _vector(1.0)))
    reserved = len(face) + max(1, int(len(face) * vector_face._BUILD_HEADROOM))

    assert face.band_bytes - face.vectors_bytes == 17 * reserved


def test_band_bytes_prices_the_arrays_and_leaves_the_rows_to_the_report() -> None:
    """The byte figure a report prices is the arrays, never the row objects.

    A row object per live row is what the band holds beside the arrays, and a
    cost report has to publish it beside these bytes rather than fold it in:
    only one of the two scales with the live rows instead of the matrix.
    """
    face, _ = _band(8, (_row("hot"), _vector(1.0)))

    arrays = (
        face._vectors.nbytes  # noqa: SLF001
        + face._norms.nbytes  # noqa: SLF001
        + face._profile_codes.nbytes  # noqa: SLF001
        + face._ingested.nbytes  # noqa: SLF001
        + face._consolidated.nbytes  # noqa: SLF001
    )

    assert face.band_bytes == arrays
    assert face.band_bytes > face.vectors_bytes


# -------------------------------------------------------- the read's snapshot


def test_an_id_published_past_the_snapshot_is_dropped_not_scored() -> None:
    """An insert landing between a read's snapshot and its id resolution.

    A read takes the used mark under the lock and resolves ids after it, so it
    can meet a slot that snapshot never covered. The whole-matrix branch then
    indexes an array that ends at the snapshot, and the gather branch would
    score a row the read never admitted. The id is not in this read's snapshot,
    so the answer is the rows the snapshot had and nothing for that one.
    """
    face, ids = _band(9, (_row("hot"), _vector(1.0)))
    nested = _InsertAtTheResolution(face, (_row("fresh"), _vector(0.3)))

    nested.install()
    reported = face.rank([*ids, "fresh"], _QUERY)

    assert nested.landed == 1, "the injected insert never committed"
    assert sorted(row.chunk_id for row, _ in reported) == sorted(ids)
    after = face.rank([*ids, "fresh"], _QUERY)
    assert "fresh" in [row.chunk_id for row, _ in after]


def test_a_repeated_id_loads_as_one_row() -> None:
    """One id holds one slot, so a repeated entry cannot inflate the count.

    A build pages the store by chunk id and the store merges on it, so the same
    id twice is not a shape a build produces; a band that counted both copies
    would report more live rows than ids and leave a slot the index never
    reaches, which is also what a compaction would then keep.
    """
    face = VectorFace(dimensions=_DIM)
    face.load([(_row("dup"), _vector(1.0)), (_row("dup", ingested_at=2.0), _vector(0.2))])

    assert len(face) == 1, "one id is one live row"
    assert face.used == 1, "and one slot"
    assert [row.ingested_at for row in face.select(StaticAdmission(profile_id=_PROFILE))] == [1.0]


# ------------------------------------------- the count a tripwire compares


class _CountAtThePublish:
    """Samples the live count wherever one write touches the id index.

    A supersede replaces one row with one row, so the count a reader outside the
    lock compares with the store's row count has to be that number throughout
    the write. A delta split in two statements is a window in which it is not.
    """

    def __init__(self, face: VectorFace) -> None:
        self._face = face
        self.samples: list[int] = []

    def install(self) -> _CountAtThePublish:
        hook = self

        class _Index(dict[str, int]):
            def get(self, key: str, default: int | None = None) -> int | None:
                hook.samples.append(len(hook._face))
                return dict.get(self, key, default)

            def __setitem__(self, key: str, value: int) -> None:
                dict.__setitem__(self, key, value)
                hook.samples.append(len(hook._face))

        self._face._index = _Index(self._face._index)  # noqa: SLF001
        return self


def test_a_same_id_write_never_moves_the_count_a_tripwire_compares() -> None:
    """A supersede ends where it began, so the count may not pass through two.

    The tripwire compares the face's live count with the store's row count
    without taking the lock. A row replaced by a row leaves that count equal, so
    a count that steps up and back down inside the write is a window in which a
    read outside the lock sees a mismatch and rebuilds the whole matrix.
    """
    face, _ = _band(9, (_row("hot"), _vector(1.0)))
    live = len(face)
    hook = _CountAtThePublish(face).install()

    face.add([(_row("hot", ingested_at=2.0), _vector(0.5))])

    assert hook.samples, "the write never touched the id index"
    assert hook.samples == [live] * len(hook.samples), hook.samples
    assert len(face) == live


# ------------------------------------------- the flag a select's mask reads


class _FlagRaisedAtTheMask:
    """A consolidation flag raised between one select's mask and its row read.

    The flag column is handed over wrapped, so the comparison that ends the
    predicate calls back here once it has produced its own verdict: the mask
    already holds the old one while the row has not been read yet. The write
    takes the face's public path, so what orders the two is the face's own
    locking at both ends and not this harness.
    """

    def __init__(self, face: VectorFace, chunk_id: str) -> None:
        self._face = face
        self._chunk_id = chunk_id
        self._wanted = threading.Event()
        self._reported = threading.Event()
        self._writer: threading.Thread | None = None
        self.landed = False

    def __enter__(self) -> _FlagRaisedAtTheMask:
        trigger = self._trigger

        class _FlagColumn(numpy.ndarray):
            def __eq__(self, other: Any) -> Any:
                comparison = numpy.ndarray.__eq__(self, other)
                trigger()
                return comparison

        self._face._consolidated = self._face._consolidated.view(_FlagColumn)  # noqa: SLF001
        self._writer = threading.Thread(target=self._commit, daemon=True)
        self._writer.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._wanted.set()
        if self._writer is not None:
            self._writer.join(_JOIN_TIMEOUT_S)

    def _trigger(self) -> None:
        if self._wanted.is_set():
            return
        self._wanted.set()
        self._reported.wait(_WINDOW_WAIT_S)

    def _commit(self) -> None:
        self._wanted.wait()
        self._face.set_consolidated([self._chunk_id])
        self.landed = True
        self._reported.set()


def test_a_consolidation_landing_mid_select_cannot_answer_past_its_predicate() -> None:
    """select answers from the columns its own predicate read.

    The flag is raised on a published slot in place, so a read that computed its
    mask and then read the row could report a row whose flag the predicate it
    was chosen by rejects — one row from two committed versions, which is the
    tear the lock over these columns exists to prevent.
    """
    face = VectorFace(dimensions=_DIM)
    face.load([(_row("hot"), _vector(1.0))])
    admission = StaticAdmission(profile_id=_PROFILE, consolidated=False)

    with _FlagRaisedAtTheMask(face, "hot") as flag:
        admitted = face.select(admission)

    assert flag.landed, "the injected consolidation never committed"
    assert [candidate.chunk_id for candidate in admitted] == ["hot"]
    assert admitted[0].consolidated is False, "the row contradicts the predicate that admitted it"
    later = face.select(admission)
    assert later == [], "the read after the flag landed admits nothing"

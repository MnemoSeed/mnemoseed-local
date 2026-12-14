"""In-process band: the rows static admission selects and exact scan ranks.

The band is the process-local copy of every row's dense vector plus the few
columns the read path needs to admit and rank it: the static admission
(``BAND_COLUMNS``) and the dense similarity. It has no persisted identity: the
process that owns the vector store builds it from the store at startup, keeps it
in step with its own writes, and re-checks it against the store's live row count
at most once per second on the read path. A count mismatch means some other
writer reached the store, so the band rebuilds before serving.

Step 1 of a read (the static admission) and step 2 (the exact cosine) are both
answered from these arrays: the admission is a column predicate over columns the
process already holds, and the ranking is one matvec over the matrix it already
holds. A filter the band cannot answer takes the projection scan instead — the
same admission set, computed by the store, only slower.

Storage is one contiguous f32 matrix (so a query is a single matvec) plus a
parallel list of admission rows and one array per numeric admission column. A
slot is published once and never written again: a same-id write appends a slot
of its own and hands the id to it, and a deleted id leaves a tombstone. A
tombstone keeps the bytes of the version it held, because a read that captured
the matrix may still be walking them, but its profile code is cleared, so no
admission reaches it and no id resolves to it. A compaction rebuild, which the
dead slots trigger, is what reclaims them.
"""

from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from operator import attrgetter

import numpy

from mnemoseed_local.schema.stamp import EXPLICIT_PIN_SOURCE
from mnemoseed_local.storage.ports import StaticAdmission

__all__ = [
    "BAND_COLUMNS",
    "BAND_VERSION",
    "FaceRow",
    "VectorFace",
    "band_covers",
    "face_row_from_columns",
    "rebuild_interval_s",
]

#: Version of the band's column contract. A reader built against a different
#: tuple reads a different band, so the version travels with the tuple.
BAND_VERSION = 1

#: Every column a read may take from the band — the union of two structures. The
#: first eight the band owns: a row object, the contiguous matrix and the
#: admission arrays. The last two are the score columns the score store's
#: in-process copy answers, so the band holds no second one of its own. A reader
#: is built against this tuple, and ``BAND_VERSION`` travels with it; what a
#: filter may read from here is ``band_covers``, never this tuple.
BAND_COLUMNS: tuple[str, ...] = (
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

#: Slots of headroom per row the band reserves on a full build, so the ordinary
#: ingest trickle does not pay a matrix copy on its first write.
_BUILD_HEADROOM = 0.1

#: Ratio of dead slots to live rows at which a mutation compacts the matrix back
#: down. Dead means a discarded row and a superseded slot alike: both are
#: unreachable, both stay in the matrix, and a read walks every one of them, so
#: this is also the bound on what the columns a read touches cost above the
#: live rows.
_COMPACT_RATIO = 2

#: Rows below which a mutation leaves the dead slots to the next one: a rebuild
#: this small costs more than the slots it would reclaim.
_COMPACT_FLOOR = 64

#: How much of the band an id set covers before one matvec over the whole matrix
#: beats gathering that set into a block of its own: the gather is ~1.9 ms/MiB
#: and the matvec ~4.9 ms for the whole 21,894-row band, so the crossover sits
#: near a tenth of the band and this keeps the wider margin.
_DENSE_SELECTION_SHARE = 0.25

#: A slot's profile code once the slot is a tombstone, and with it the code that
#: no admission's profile can match.
_NO_PROFILE = -1

_chunk_id = attrgetter("chunk_id")


#: The read-path store-check interval: at most one row count against the store
#: per second. The score store's ``REBUILD_INTERVAL_S`` bounds a different read
#: (its own weight snapshot), so the two are deliberately not coupled.
def rebuild_interval_s() -> float:
    """The read-path count-check interval: at most one store count per second."""
    return 1.0


def band_covers(admission: StaticAdmission) -> bool:
    """Whether the band's columns answer this admission (the coverage rule).

    The band materializes the profile scope, the ingestion window, the
    consolidation flag and an id set; the score bands are resolved from the
    score store, which every read path requires. A field it does not
    materialize is not a slower answer but a different one, so setting a
    session, a turn window, entity cues, the reconcile flag or the rules
    predicate sends the read to the projection scan.

    ``entities_allow_missing`` is a tolerance of the entity predicate and
    carries no constraint on its own, so only ``entities`` decides.
    """
    if admission.session_id is not None:
        return False
    if admission.turn_start is not None or admission.turn_end is not None:
        return False
    if admission.entities:
        return False
    if admission.needs_reconcile is not None:
        return False
    if admission.rules_not_null:
        return False
    return True


def _norm_of(vector: numpy.ndarray) -> float:
    return float(numpy.linalg.norm(vector)) or 1.0


def _norms_of(vectors: numpy.ndarray) -> numpy.ndarray:
    norms = numpy.linalg.norm(vectors, axis=1).astype(numpy.float32)
    norms[norms == 0.0] = 1.0
    return norms  # type: ignore[no-any-return]


def _profile_code(profile_id: str, codes: dict[str, int], names: list[str]) -> int:
    """The interned code of one profile id: the band stores a code per row."""
    code = codes.get(profile_id)
    if code is None:
        code = len(names)
        codes[profile_id] = code
        names.append(profile_id)
    return code


@dataclass(frozen=True, slots=True)
class FaceRow:
    """The admission columns exact scan needs, without the vector itself.

    ``explicit_pin`` is the row's pin class: the stored flag, or — for rows that
    predate the flag — the provenance source the flag is derived from.
    ``profile_id`` is interned at construction, so a band of one profile holds
    one string for all of its rows.
    """

    chunk_id: str
    explicit_pin: bool
    source: str
    confidence: float
    ingested_at: float
    consolidated: bool
    profile_id: str = ""


def face_row_from_columns(row: dict[str, object]) -> FaceRow:
    """One stored row as a band row.

    A row's pin class is the flag the driver writes, with the provenance source
    as the authoritative fallback for rows that predate the flag (the same
    disjunct the legacy WHERE clause renders). A row that carries no ingestion
    time keeps ``nan``: no window compares it true, which is what a NULL column
    does under the scan's own comparison.
    """
    source = ""
    provenance = row.get("provenance")
    if isinstance(provenance, dict):
        raw_source = provenance.get("source")
        source = str(raw_source) if raw_source is not None else ""
    flag = row.get("explicit_pin")
    explicit_pin = bool(flag) if flag is not None else source == EXPLICIT_PIN_SOURCE
    raw_confidence = row.get("confidence")
    if raw_confidence is None and isinstance(provenance, dict):
        raw_confidence = provenance.get("confidence")
    raw_ingested = row.get("ingested_at")
    raw_profile = row.get("profile_id")
    return FaceRow(
        chunk_id=str(row["chunk_id"]),
        explicit_pin=explicit_pin,
        source=source,
        confidence=float(raw_confidence) if isinstance(raw_confidence, (int, float)) else 0.5,
        ingested_at=float(raw_ingested) if isinstance(raw_ingested, (int, float)) else float("nan"),
        consolidated=bool(row.get("consolidated")),
        profile_id=sys.intern(str(raw_profile)) if raw_profile is not None else "",
    )


#: Bytes one row object holds. ``band_bytes`` prices the arrays a band keeps
#: and not the rows it answers with, so a report publishes that cost beside them.
_ROW_BYTES = sys.getsizeof(
    FaceRow(
        chunk_id="",
        explicit_pin=False,
        source="",
        confidence=0.0,
        ingested_at=0.0,
        consolidated=False,
    )
)


class VectorFace:
    """Dense vectors of every row, aligned with its admission columns."""

    def __init__(self, *, dimensions: int) -> None:
        if dimensions <= 0:
            raise ValueError("dimensions must be positive")
        self._dimensions = dimensions
        self._vectors = numpy.zeros((0, dimensions), dtype=numpy.float32)
        self._norms = numpy.zeros(0, dtype=numpy.float32)
        self._slots: list[FaceRow | None] = []
        self._index: dict[str, int] = {}
        self._profile_codes = numpy.zeros(0, dtype=numpy.int32)
        self._ingested = numpy.zeros(0, dtype=numpy.float64)
        self._consolidated = numpy.zeros(0, dtype=numpy.int8)
        self._profiles: dict[str, int] = {}
        self._profile_names: list[str] = []
        self._used = 0
        self._live = 0
        self._rebuilds = 0
        # Mutations replace or resize the containers a read walks, and they
        # write published admission columns in place; the lock keeps a read on
        # one committed version of them for its whole answer. The score needs no
        # such cover: a published slot's vector, norm and row are never written
        # again, so a read that captured them is right whatever a write does.
        self._lock = threading.RLock()

    def __len__(self) -> int:
        """Live rows (tombstones excluded)."""
        return self._live

    @property
    def rebuilds(self) -> int:
        """Full builds so far, including the startup one (diagnostics)."""
        return self._rebuilds

    @property
    def vectors_bytes(self) -> int:
        """Bytes the dense matrix holds, its reserved capacity included."""
        return int(self._vectors.nbytes)

    @property
    def band_bytes(self) -> int:
        """Bytes the band's arrays hold: matrix, norms and the admission columns.

        The row objects and the id index are the process's own, and a band is
        the store's rows in memory either way; these arrays are what a band
        costs above the matrix. ``used`` and ``row_bytes`` are what this figure
        leaves out: the slots a read walks and the row objects it answers with.
        """
        return (
            int(self._vectors.nbytes)
            + int(self._norms.nbytes)
            + int(self._profile_codes.nbytes)
            + int(self._ingested.nbytes)
            + int(self._consolidated.nbytes)
        )

    @property
    def used(self) -> int:
        """Slots the matrix holds: the live rows and the tombstones not yet reclaimed."""
        return self._used

    @property
    def row_bytes(self) -> int:
        """Bytes the live rows' own objects hold, which ``band_bytes`` does not price.

        An estimate: a superseded slot keeps its row object until a compaction
        reclaims it, and that leftover is what ``used`` counts above the live
        rows rather than a second row cost.
        """
        return _ROW_BYTES * self._live

    def set_consolidated(self, chunk_ids: list[str]) -> None:
        """Follow a consolidation flag written on the vector row."""
        with self._lock:
            self._set_consolidated(chunk_ids)

    def _set_consolidated(self, chunk_ids: list[str]) -> None:
        for chunk_id in chunk_ids:
            slot = self._index.get(chunk_id)
            if slot is None:
                continue
            row = self._slots[slot]
            if row is None or row.consolidated:
                continue
            self._slots[slot] = FaceRow(
                chunk_id=row.chunk_id,
                explicit_pin=row.explicit_pin,
                source=row.source,
                confidence=row.confidence,
                ingested_at=row.ingested_at,
                consolidated=True,
                profile_id=row.profile_id,
            )
            self._consolidated[slot] = 1

    @property
    def dimensions(self) -> int:
        return self._dimensions

    # ------------------------------------------------------------- mutation

    def load(self, entries: list[tuple[FaceRow, numpy.ndarray]]) -> None:
        """Replace the whole band with `entries` (startup build / rebuild).

        One id holds one slot: a repeated id keeps its first entry and its later
        copies are dropped, so the live count, the id index and the slot list
        cannot disagree about which row is reachable.
        """
        with self._lock:
            self._load(entries)

    def _load(self, entries: list[tuple[FaceRow, numpy.ndarray]]) -> None:
        unique: list[tuple[FaceRow, numpy.ndarray]] = []
        seen: set[str] = set()
        for row, vector in entries:
            if row.chunk_id not in seen:
                seen.add(row.chunk_id)
                unique.append((row, vector))
        entries = unique
        capacity = len(entries) + max(1, int(len(entries) * _BUILD_HEADROOM))
        vectors = numpy.zeros((capacity, self._dimensions), dtype=numpy.float32)
        slots: list[FaceRow | None] = [None] * capacity
        index: dict[str, int] = {}
        for position, (row, vector) in enumerate(entries):
            vectors[position] = vector
            slots[position] = row
            index.setdefault(row.chunk_id, position)
        self._vectors = vectors
        norms = numpy.zeros(capacity, dtype=numpy.float32)
        norms[: len(entries)] = _norms_of(vectors[: len(entries)])
        self._norms = norms
        self._slots = slots
        self._index = index
        profiles: dict[str, int] = {}
        names: list[str] = []
        codes, ingested, consolidated = self._mask_columns(slots, profiles, names)
        self._profile_codes = codes
        self._ingested = ingested
        self._consolidated = consolidated
        self._profiles = profiles
        self._profile_names = names
        self._used = len(entries)
        self._live = len(entries)
        self._rebuilds += 1

    @staticmethod
    def _mask_columns(
        slots: list[FaceRow | None], profiles: dict[str, int], names: list[str]
    ) -> tuple[numpy.ndarray, numpy.ndarray, numpy.ndarray]:
        """The vectorized view of a slot list: profile code, ingestion, flag."""
        codes = numpy.full(len(slots), _NO_PROFILE, dtype=numpy.int32)
        ingested = numpy.zeros(len(slots), dtype=numpy.float64)
        consolidated = numpy.full(len(slots), _NO_PROFILE, dtype=numpy.int8)
        for position, row in enumerate(slots):
            if row is None:
                continue
            codes[position] = _profile_code(row.profile_id, profiles, names)
            ingested[position] = row.ingested_at
            consolidated[position] = 1 if row.consolidated else 0
        return codes, ingested, consolidated

    def add(self, entries: list[tuple[FaceRow, numpy.ndarray]]) -> None:
        """Record rows the vector store just wrote.

        A known id takes a new slot of its own and leaves the published one a
        tombstone: a read that captured the old slot is still walking its bytes
        and its row, and those must stay the version they were published as.
        """
        with self._lock:
            self._add(entries)

    def _add(self, entries: list[tuple[FaceRow, numpy.ndarray]]) -> None:
        for row, vector in entries:
            slot = self._used
            if slot >= len(self._slots):
                self._grow()
            self._vectors[slot] = vector
            self._norms[slot] = _norm_of(vector)
            self._slots[slot] = row
            self._set_columns(slot, row)
            previous = self._index.get(row.chunk_id)
            if previous is None:
                self._live += 1
            else:
                self._retire(previous, drop=False)
            self._index[row.chunk_id] = slot
            self._used += 1
        self._maybe_compact()

    def _retire(self, slot: int, *, drop: bool) -> None:
        """Turn a slot into a tombstone: unreachable, and never written again.

        The profile code is what a read tests for liveness, so clearing it is
        what makes the slot unreachable; the ingestion column is left as it was,
        exactly as a discard leaves it, because no admission reads a column of a
        slot whose code no profile matches. The bytes and the row object stay:
        the row is kept for a superseded slot and dropped for a deleted one. The
        live count belongs to the caller, which knows whether the row it retires
        is replaced by one or gone.
        """
        if drop:
            self._slots[slot] = None
        self._profile_codes[slot] = _NO_PROFILE
        self._consolidated[slot] = _NO_PROFILE

    def _set_columns(self, slot: int, row: FaceRow) -> None:
        """Record the admission columns of one slot's row."""
        self._profile_codes[slot] = _profile_code(row.profile_id, self._profiles, self._profile_names)
        self._ingested[slot] = row.ingested_at
        self._consolidated[slot] = 1 if row.consolidated else 0

    def discard(self, chunk_ids: list[str]) -> None:
        """Drop rows the vector store no longer carries."""
        with self._lock:
            self._discard(chunk_ids)

    def _discard(self, chunk_ids: list[str]) -> None:
        for chunk_id in chunk_ids:
            slot = self._index.pop(chunk_id, None)
            if slot is not None:
                self._retire(slot, drop=True)
                self._live -= 1
        self._maybe_compact()

    def _maybe_compact(self) -> None:
        """Rebuild the matrix once the dead slots outnumber the live rows.

        Dead slots are the rows a delete dropped and the slots a same-id write
        superseded. Both are unreachable and both stay in the matrix, so a read
        walks them: counting only the deletes would let a workload that only
        rewrites grow the matrix by one slot per write, forever.
        """
        if self._used > _COMPACT_FLOOR and self._live * _COMPACT_RATIO <= self._used:
            self._compact()

    def _grow(self) -> None:
        capacity = max(16, len(self._slots) * 2)
        vectors = numpy.zeros((capacity, self._dimensions), dtype=numpy.float32)
        vectors[: self._used] = self._vectors[: self._used]
        norms = numpy.zeros(capacity, dtype=numpy.float32)
        norms[: self._used] = self._norms[: self._used]
        codes = numpy.full(capacity, _NO_PROFILE, dtype=numpy.int32)
        codes[: self._used] = self._profile_codes[: self._used]
        ingested = numpy.zeros(capacity, dtype=numpy.float64)
        ingested[: self._used] = self._ingested[: self._used]
        consolidated = numpy.full(capacity, _NO_PROFILE, dtype=numpy.int8)
        consolidated[: self._used] = self._consolidated[: self._used]
        self._vectors = vectors
        self._norms = norms
        self._profile_codes = codes
        self._ingested = ingested
        self._consolidated = consolidated
        self._slots.extend([None] * (capacity - len(self._slots)))

    def _compact(self) -> None:
        """Rebuild the matrix from the live slots, keeping the build's headroom.

        A compaction rewrites the matrix whole, and it lands in the middle of a
        mutation, so it reserves the same headroom a build does: without it the
        next write doubles a matrix that was just rebuilt to exactly the live
        row count.
        """
        kept: list[tuple[int, FaceRow]] = [
            (slot, row)
            for slot in range(self._used)
            if (row := self._slots[slot]) is not None and self._profile_codes[slot] != _NO_PROFILE
        ]
        capacity = len(kept) + max(1, int(len(kept) * _BUILD_HEADROOM))
        vectors = numpy.zeros((capacity, self._dimensions), dtype=numpy.float32)
        norms = numpy.zeros(capacity, dtype=numpy.float32)
        slots: list[FaceRow | None] = [None] * capacity
        index: dict[str, int] = {}
        for position, (source_slot, row) in enumerate(kept):
            vectors[position] = self._vectors[source_slot]
            norms[position] = self._norms[source_slot]
            slots[position] = row
            index[row.chunk_id] = position
        self._vectors = vectors
        self._norms = norms
        self._slots = slots
        self._index = index
        profiles: dict[str, int] = {}
        names: list[str] = []
        codes, ingested, consolidated = self._mask_columns(slots, profiles, names)
        self._profile_codes = codes
        self._ingested = ingested
        self._consolidated = consolidated
        self._profiles = profiles
        self._profile_names = names
        self._used = len(kept)
        self._live = len(kept)

    # ----------------------------------------------------------------- read

    def select(self, admission: StaticAdmission) -> list[FaceRow]:
        """Step 1 from the band: the rows static admission selects, by chunk id.

        The predicate is the one the projection scan renders into SQL — profile
        scope, ingestion window, consolidation flag, an id set — evaluated over
        the columns this process already holds. The order is the scan's own
        (chunk id ascending), because the ranking breaks similarity ties by it.

        The window bounds are the scan's, ``>=`` and ``<=``. A row with no
        ingestion time carries ``nan``, which neither bound compares true, so a
        windowed read excludes it exactly as the scan's comparison does while an
        unwindowed read keeps it as the scan does; no write path produces one.
        A NULL consolidation flag is the one divergence left: the band reads it
        as false and the scan's ``= false`` comparison excludes it. No write path
        produces one of those either.

        The predicate and the rows it materializes are both read under the face
        lock, because a published slot's admission columns are still written in
        place: a consolidation flag is raised and a tombstone is cleared on the
        slot they belong to. One read therefore answers from one committed
        version of the columns, which is what makes its answer the scan's answer
        and not a third one assembled from two. The id index and the used mark
        are read inside that same hold, so every slot they name is inside this
        read's snapshot and needs no filter — the ranking resolves its ids after
        the lock is released and therefore does.
        """
        with self._lock:
            code = self._profiles.get(admission.profile_id)
            if code is None:
                return []
            used = self._used
            mask = self._profile_codes[:used] == code
            if admission.ingested_after is not None:
                mask &= self._ingested[:used] >= admission.ingested_after
            if admission.ingested_before is not None:
                mask &= self._ingested[:used] <= admission.ingested_before
            if admission.consolidated is not None:
                mask &= self._consolidated[:used] == (1 if admission.consolidated else 0)
            if admission.chunk_ids:
                wanted = numpy.zeros(used, dtype=bool)
                for chunk_id in admission.chunk_ids:
                    slot = self._index.get(chunk_id)
                    if slot is not None:
                        wanted[slot] = True
                mask &= wanted
            rows = [
                row
                for row in (self._slots[position] for position in numpy.nonzero(mask)[0].tolist())
                if row is not None
            ]
            rows.sort(key=_chunk_id)
            return rows

    def rank(self, chunk_ids: list[str], query: numpy.ndarray) -> list[tuple[FaceRow, float]]:
        """Exact cosine of `query` against `chunk_ids`, dense similarity desc.

        Ids with no live slot are skipped, and so is an id the index resolves
        past this read's snapshot: the write that published it advanced the used
        mark after the read captured it, so the slot it names is not in the
        arrays here, and no order of those two stores would close that gap — the
        read observes them at two different moments. The dense descending order
        is stable over the caller's id order, so equal similarities keep the
        order the admission returned.
        """
        query = numpy.asarray(query, dtype=numpy.float32)
        with self._lock:
            index = self._index
            vectors = self._vectors
            norms = self._norms
            face_slots = self._slots
            used = self._used
        slots = numpy.fromiter(
            (
                slot
                for slot in (index.get(chunk_id) for chunk_id in chunk_ids)
                if slot is not None and slot < used
            ),
            dtype=numpy.int64,
            count=-1,
        )
        if slots.size == 0:
            return []
        similarities = _cosines(vectors, norms, slots, used, query, float(numpy.linalg.norm(query)) or 1.0)
        order = numpy.argsort(-similarities, kind="stable")
        hits: list[tuple[FaceRow, float]] = []
        for position in order.tolist():
            row = face_slots[int(slots[position])]
            if row is not None:
                hits.append((row, float(similarities[position])))
        return hits


def _cosines(
    vectors: numpy.ndarray,
    norms: numpy.ndarray,
    slots: numpy.ndarray,
    used: int,
    query: numpy.ndarray,
    query_norm: float,
) -> numpy.ndarray:
    """Cosine of `query` against the rows at `slots`, by the cheaper of two reads.

    The choice is cost, never precision: gathering a dense set into a block of
    its own costs far more per byte than the one matvec the band's contiguous
    matrix already answers, so a set covering a quarter of the band reads the
    matrix whole. The two reads agree to one ulp and not element for element, so
    on an exact vector tie this switch can change the answer: the whole-matrix
    read keeps the tie (it sees the equality and leaves those rows in the
    admission order, chunk id ascending, which is the ranking's tie-break), while
    the gathered read decides it on a rounding difference — a 1-ulp artefact, and
    the non-conformant reading. Parity is therefore asserted between the band and
    a forced projection scan, both admitted through this same choice; never
    between the base and the band.
    """
    if slots.size >= used * _DENSE_SELECTION_SHARE:
        denominator = norms[:used] * query_norm
        denominator[denominator == 0.0] = 1.0
        return (vectors[:used] @ query / denominator)[slots].astype(numpy.float64)  # type: ignore[no-any-return]
    denominator = norms[slots] * query_norm
    denominator[denominator == 0.0] = 1.0
    return (vectors[slots] @ query / denominator).astype(numpy.float64)  # type: ignore[no-any-return]

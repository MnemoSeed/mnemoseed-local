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

import math
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from operator import attrgetter

import numpy

from mnemoseed_local.schema.stamp import EXPLICIT_PIN_SOURCE
from mnemoseed_local.storage.ports import SparseVector, StaticAdmission

__all__ = [
    "BAND_COLUMNS",
    "BAND_VERSION",
    "FaceRow",
    "VectorFace",
    "band_covers",
    "current_fusion_weights",
    "face_row_from_columns",
    "fusion_weights",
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

#: Fusion weights for the store-level dense and sparse similarities. ``None``
#: keeps the frozen default (0.5 dense, 0.5 sparse); a retriever sets its
#: configured weights for the duration of one store call.
_DEFAULT_FUSION_WEIGHTS: tuple[float, float] = (0.5, 0.5)
_FUSION_WEIGHTS: ContextVar[tuple[float, float] | None] = ContextVar("mnemoseed_fusion_weights", default=None)


def current_fusion_weights() -> tuple[float, float]:
    """The dense and sparse fusion weights active on this call path."""
    weights = _FUSION_WEIGHTS.get()
    return _DEFAULT_FUSION_WEIGHTS if weights is None else weights


@contextmanager
def fusion_weights(dense_weight: float, sparse_weight: float) -> Iterator[None]:
    """Set the dense and sparse fusion weights for one store call."""
    values = (float(dense_weight), float(sparse_weight))
    if not all(math.isfinite(value) and value >= 0.0 for value in values):
        raise ValueError("fusion weights must be finite and non-negative")
    token = _FUSION_WEIGHTS.set(values)
    try:
        yield
    finally:
        _FUSION_WEIGHTS.reset(token)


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


def _normalise_sparse(
    sparse: SparseVector | tuple[Sequence[int], Sequence[float]] | None,
) -> tuple[numpy.ndarray, numpy.ndarray]:
    """One row's sparse vector as sorted int32 indices and float32 values."""
    if sparse is None:
        return numpy.zeros(0, dtype=numpy.int32), numpy.zeros(0, dtype=numpy.float32)
    if isinstance(sparse, SparseVector):
        raw_indices: Sequence[int] = sparse.indices
        raw_values: Sequence[float] = sparse.values
    else:
        raw_indices, raw_values = sparse
    if len(raw_indices) != len(raw_values):
        raise ValueError("sparse indices and values must be parallel")
    if not len(raw_indices):
        return numpy.zeros(0, dtype=numpy.int32), numpy.zeros(0, dtype=numpy.float32)
    indices = numpy.asarray(raw_indices, dtype=numpy.int64)
    values = numpy.asarray(raw_values, dtype=numpy.float64)
    if int(indices.min()) < 0:
        raise ValueError("sparse indices must be non-negative")
    if indices.size > 1 and not bool(numpy.all(indices[1:] > indices[:-1])):
        collapsed: dict[int, float] = {}
        for index, value in zip(indices.tolist(), values.tolist(), strict=True):
            collapsed[int(index)] = float(value)
        ordered = sorted(collapsed)
        indices = numpy.asarray(ordered, dtype=numpy.int64)
        values = numpy.asarray([collapsed[index] for index in ordered], dtype=numpy.float64)
    return indices.astype(numpy.int32), values.astype(numpy.float32)


def _sparse_row_norms(values: numpy.ndarray, row_lengths: numpy.ndarray) -> numpy.ndarray:
    """Per-row sparse norms; an empty row carries 1.0 (no division by zero)."""
    if not len(values):
        return numpy.ones(len(row_lengths), dtype=numpy.float32)
    squares = values * values
    starts = numpy.zeros(len(row_lengths), dtype=numpy.int64)
    numpy.cumsum(row_lengths[:-1], out=starts[1:])
    nonempty = row_lengths > 0
    sums = numpy.zeros(len(row_lengths), dtype=squares.dtype)
    sums[nonempty] = numpy.add.reduceat(squares, starts[nonempty])
    norms = numpy.sqrt(sums).astype(numpy.float32)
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
        self._sparse_indptr = numpy.zeros(0, dtype=numpy.int64)
        self._sparse_indices = numpy.zeros(0, dtype=numpy.int32)
        self._sparse_data = numpy.zeros(0, dtype=numpy.float32)
        self._sparse_norms = numpy.zeros(0, dtype=numpy.float32)
        self._sparse_col_offsets = numpy.zeros(0, dtype=numpy.int32)
        self._sparse_post_rows: numpy.ndarray = numpy.zeros(0, dtype=numpy.uint16)
        self._sparse_post_values = numpy.zeros(0, dtype=numpy.float32)
        self._sparse_postings_dirty = False
        self._sparse_total = 0
        self._sparse_max_index = -1
        self._sparse_loaded_rows = 0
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
    def sparse_bytes(self) -> int:
        """Bytes the sparse view holds: CSR arrays and the column postings."""
        return (
            int(self._sparse_indptr.nbytes)
            + int(self._sparse_indices.nbytes)
            + int(self._sparse_data.nbytes)
            + int(self._sparse_norms.nbytes)
            + int(self._sparse_col_offsets.nbytes)
            + int(self._sparse_post_rows.nbytes)
            + int(self._sparse_post_values.nbytes)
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

    def load(
        self,
        entries: list[tuple[FaceRow, numpy.ndarray]],
        sparse: Sequence[SparseVector | tuple[Sequence[int], Sequence[float]] | None] | None = None,
    ) -> None:
        """Replace the whole band with `entries` (startup build / rebuild).

        One id holds one slot: a repeated id keeps its first entry and its later
        copies are dropped, so the live count, the id index and the slot list
        cannot disagree about which row is reachable.
        """
        with self._lock:
            self._load(entries, sparse)

    def _load(
        self,
        entries: list[tuple[FaceRow, numpy.ndarray]],
        sparse: Sequence[SparseVector | tuple[Sequence[int], Sequence[float]] | None] | None = None,
    ) -> None:
        if sparse is not None and len(sparse) != len(entries):
            raise ValueError("sparse rows must align with the face entries")
        rows: list[tuple[FaceRow, numpy.ndarray]] = []
        sparse_rows: list[SparseVector | tuple[Sequence[int], Sequence[float]] | None] = []
        seen: set[str] = set()
        for position, (row, vector) in enumerate(entries):
            if row.chunk_id not in seen:
                seen.add(row.chunk_id)
                rows.append((row, vector))
                sparse_rows.append(None if sparse is None else sparse[position])
        entries = rows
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
        self._load_sparse_rows(sparse_rows, capacity, complete=sparse is not None)

    def _load_sparse_rows(
        self,
        sparse_rows: Sequence[SparseVector | tuple[Sequence[int], Sequence[float]] | None],
        capacity: int,
        *,
        complete: bool,
    ) -> None:
        normalised = [_normalise_sparse(item) for item in sparse_rows]
        row_lengths = numpy.asarray([len(indices) for indices, _ in normalised], dtype=numpy.int64)
        total = int(row_lengths.sum())
        indptr = numpy.zeros(capacity + 1, dtype=numpy.int64)
        indptr[0] = 0
        if len(row_lengths):
            numpy.cumsum(row_lengths, out=indptr[1 : len(row_lengths) + 1])
            indptr[len(row_lengths) :] = total
        indices_array = numpy.zeros(total, dtype=numpy.int32)
        values_array = numpy.zeros(total, dtype=numpy.float32)
        norms = numpy.ones(capacity, dtype=numpy.float32)
        position = 0
        max_index = -1
        for slot, (indices, values) in enumerate(normalised):
            length = len(indices)
            if length:
                indices_array[position : position + length] = indices
                values_array[position : position + length] = values
                position += length
                max_index = max(max_index, int(indices[-1]))
                norm = float(
                    numpy.sqrt(float(numpy.dot(values.astype(numpy.float64), values.astype(numpy.float64))))
                )
                norms[slot] = norm if norm > 0.0 else 1.0
        self._sparse_indptr = indptr
        self._sparse_indices = indices_array
        self._sparse_data = values_array
        self._sparse_norms = norms
        self._sparse_total = total
        self._sparse_max_index = max_index
        self._sparse_loaded_rows = len(normalised) if complete else 0
        self._sparse_postings_dirty = True
        if complete:
            self._rebuild_postings()

    def finish_sparse_load(self) -> None:
        """Build the column postings after a streamed sparse load."""
        with self._lock:
            self._rebuild_postings()

    def _rebuild_postings(self) -> None:
        used = self._used
        nnz = int(self._sparse_indptr[used]) if used else 0
        row_dtype = numpy.uint16 if used <= 0xFFFF else numpy.int32
        if nnz == 0:
            self._sparse_col_offsets = numpy.zeros(0, dtype=numpy.int32)
            self._sparse_post_rows = numpy.zeros(0, dtype=row_dtype)
            self._sparse_post_values = numpy.zeros(0, dtype=numpy.float32)
            self._sparse_postings_dirty = False
            return
        indices = self._sparse_indices[:nnz]
        data = self._sparse_data[:nnz]
        order = numpy.argsort(indices, kind="stable")
        lengths = numpy.diff(self._sparse_indptr[: used + 1])
        row_ids = numpy.repeat(numpy.arange(used, dtype=row_dtype), lengths)
        post_rows = row_ids[order]
        post_values = numpy.asarray(data[order], dtype=numpy.float32)
        max_index = int(indices.max())
        counts = numpy.bincount(indices, minlength=max_index + 1)
        col_offsets = numpy.zeros(max_index + 2, dtype=numpy.int32)
        col_offsets[1:] = numpy.cumsum(counts, dtype=numpy.int64).astype(numpy.int32)
        self._sparse_col_offsets = col_offsets
        self._sparse_post_rows = post_rows
        self._sparse_post_values = post_values
        self._sparse_postings_dirty = False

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

    def add(
        self,
        entries: list[tuple[FaceRow, numpy.ndarray]],
        sparse: Sequence[SparseVector | tuple[Sequence[int], Sequence[float]] | None] | None = None,
    ) -> None:
        """Record rows the vector store just wrote.

        A known id takes a new slot of its own and leaves the published one a
        tombstone: a read that captured the old slot is still walking its bytes
        and its row, and those must stay the version they were published as.
        """
        with self._lock:
            self._add(entries, sparse)

    def _add(
        self,
        entries: list[tuple[FaceRow, numpy.ndarray]],
        sparse: Sequence[SparseVector | tuple[Sequence[int], Sequence[float]] | None] | None = None,
    ) -> None:
        if sparse is not None and len(sparse) != len(entries):
            raise ValueError("sparse rows must align with the face entries")
        for position, (row, vector) in enumerate(entries):
            slot = self._used
            if slot >= len(self._slots):
                self._grow()
            self._vectors[slot] = vector
            self._norms[slot] = _norm_of(vector)
            self._slots[slot] = row
            self._set_columns(slot, row)
            sparse_item = None if sparse is None else sparse[position]
            self._append_sparse_row(slot, sparse_item)
            previous = self._index.get(row.chunk_id)
            if previous is None:
                self._live += 1
            else:
                self._retire(previous, drop=False)
            self._index[row.chunk_id] = slot
            self._used += 1
        self._maybe_compact()

    def _append_sparse_row(
        self,
        slot: int,
        sparse: SparseVector | tuple[Sequence[int], Sequence[float]] | None,
    ) -> None:
        indices, values = _normalise_sparse(sparse)
        total = self._sparse_total
        needed = total + len(indices)
        if needed > len(self._sparse_indices):
            capacity = max(needed, len(self._sparse_indices) + max(len(self._sparse_indices) // 8, 1024))
            grown_indices = numpy.zeros(capacity, dtype=numpy.int32)
            grown_values = numpy.zeros(capacity, dtype=numpy.float32)
            grown_indices[:total] = self._sparse_indices[:total]
            grown_values[:total] = self._sparse_data[:total]
            self._sparse_indices = grown_indices
            self._sparse_data = grown_values
        if len(indices):
            self._sparse_indices[total:needed] = indices
            self._sparse_data[total:needed] = values
            norm = float(
                numpy.sqrt(float(numpy.dot(values.astype(numpy.float64), values.astype(numpy.float64))))
            )
            self._sparse_norms[slot] = norm if norm > 0.0 else 1.0
            self._sparse_max_index = max(self._sparse_max_index, int(indices[-1]))
            self._sparse_postings_dirty = True
        else:
            self._sparse_norms[slot] = 1.0
        if slot + 1 >= len(self._sparse_indptr):
            raise RuntimeError("sparse index is not aligned with the face slots")
        self._sparse_indptr[slot] = total
        self._sparse_indptr[slot + 1] = needed
        self._sparse_total = needed

    def load_sparse_block(
        self,
        chunk_ids: Sequence[str],
        offsets: numpy.ndarray,
        indices: numpy.ndarray,
        values: numpy.ndarray,
    ) -> None:
        """Append one page of sparse rows to a face built in slot order."""
        with self._lock:
            self._load_sparse_block(chunk_ids, offsets, indices, values)

    def _load_sparse_block(
        self,
        chunk_ids: Sequence[str],
        offsets: numpy.ndarray,
        indices: numpy.ndarray,
        values: numpy.ndarray,
    ) -> None:
        rows = len(chunk_ids)
        if rows == 0:
            return
        if len(offsets) != rows + 1 or int(offsets[0]) != 0:
            raise ValueError("sparse block offsets must cover every row")
        if len(indices) != len(values):
            raise ValueError("sparse indices and values must be parallel")
        expected = self._sparse_loaded_rows
        for position, chunk_id in enumerate(chunk_ids):
            if self._index.get(chunk_id) != expected + position:
                raise ValueError("sparse block rows must follow the face slot order")
        block_offsets = numpy.asarray(offsets, dtype=numpy.int64)
        block_indices = numpy.asarray(indices, dtype=numpy.int64)
        block_values = numpy.asarray(values, dtype=numpy.float64)
        if len(block_indices):
            if int(block_indices.min()) < 0:
                raise ValueError("sparse indices must be non-negative")
            row_lengths = numpy.diff(block_offsets)
            rows_for_entry = numpy.repeat(numpy.arange(rows, dtype=numpy.int64), row_lengths)
            same_row = rows_for_entry[:-1] == rows_for_entry[1:]
            bad = same_row & (block_indices[:-1] >= block_indices[1:])
            if bool(bad.any()):
                block_offsets, block_indices, block_values = self._normalise_sparse_block(
                    block_offsets, block_indices, block_values
                )
        indices32 = block_indices.astype(numpy.int32)
        values32 = block_values.astype(numpy.float32)
        total = self._sparse_total
        block_nnz = len(indices32)
        needed = total + block_nnz
        if needed > len(self._sparse_indices):
            capacity = needed
            grown_indices = numpy.zeros(capacity, dtype=numpy.int32)
            grown_values = numpy.zeros(capacity, dtype=numpy.float32)
            grown_indices[:total] = self._sparse_indices[:total]
            grown_values[:total] = self._sparse_data[:total]
            self._sparse_indices = grown_indices
            self._sparse_data = grown_values
        if block_nnz:
            self._sparse_indices[total:needed] = indices32
            self._sparse_data[total:needed] = values32
        row_lengths = numpy.diff(block_offsets)
        norms = _sparse_row_norms(values32, row_lengths)
        start_slot = expected
        self._sparse_indptr[start_slot + 1 : start_slot + 1 + rows] = total + block_offsets[1:]
        self._sparse_indptr[start_slot + 1 + rows :] = needed
        self._sparse_norms[start_slot : start_slot + rows] = norms
        if block_nnz:
            self._sparse_max_index = max(self._sparse_max_index, int(indices32.max()))
            self._sparse_postings_dirty = True
        self._sparse_total = needed
        self._sparse_loaded_rows = expected + rows

    @staticmethod
    def _normalise_sparse_block(
        offsets: numpy.ndarray,
        indices: numpy.ndarray,
        values: numpy.ndarray,
    ) -> tuple[numpy.ndarray, numpy.ndarray, numpy.ndarray]:
        rows = len(offsets) - 1
        new_indices: list[numpy.ndarray] = []
        new_values: list[numpy.ndarray] = []
        new_offsets = numpy.zeros(rows + 1, dtype=numpy.int64)
        for row in range(rows):
            start = int(offsets[row])
            stop = int(offsets[row + 1])
            collapsed: dict[int, float] = {}
            for index, value in zip(indices[start:stop].tolist(), values[start:stop].tolist(), strict=True):
                collapsed[int(index)] = float(value)
            ordered = sorted(collapsed)
            row_indices = numpy.asarray(ordered, dtype=numpy.int64)
            row_values = numpy.asarray([collapsed[index] for index in ordered], dtype=numpy.float64)
            new_indices.append(row_indices)
            new_values.append(row_values)
            new_offsets[row + 1] = new_offsets[row] + len(row_indices)
        if new_indices:
            return (
                new_offsets,
                numpy.concatenate(new_indices).astype(numpy.int64),
                numpy.concatenate(new_values).astype(numpy.float64),
            )
        return new_offsets, numpy.zeros(0, dtype=numpy.int64), numpy.zeros(0, dtype=numpy.float64)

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
        indptr = numpy.zeros(capacity + 1, dtype=numpy.int64)
        old_indptr = self._sparse_indptr
        copy_len = min(len(old_indptr), self._used + 1, capacity + 1)
        if copy_len:
            indptr[:copy_len] = old_indptr[:copy_len]
        indptr[copy_len:] = self._sparse_total
        sparse_norms = numpy.ones(capacity, dtype=numpy.float32)
        sparse_norms[: self._used] = self._sparse_norms[: self._used]
        self._vectors = vectors
        self._norms = norms
        self._profile_codes = codes
        self._ingested = ingested
        self._consolidated = consolidated
        self._sparse_indptr = indptr
        self._sparse_norms = sparse_norms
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
        self._compact_sparse(kept, capacity)

    def _compact_sparse(self, kept: list[tuple[int, FaceRow]], capacity: int) -> None:
        old_indptr = self._sparse_indptr
        old_indices = self._sparse_indices
        old_data = self._sparse_data
        indptr = numpy.zeros(capacity + 1, dtype=numpy.int64)
        lengths = numpy.asarray(
            [int(old_indptr[source_slot + 1] - old_indptr[source_slot]) for source_slot, _ in kept],
            dtype=numpy.int64,
        )
        total = int(lengths.sum())
        indices = numpy.zeros(total, dtype=numpy.int32)
        data = numpy.zeros(total, dtype=numpy.float32)
        sparse_norms = numpy.ones(capacity, dtype=numpy.float32)
        position = 0
        max_index = -1
        for new_slot, (source_slot, _) in enumerate(kept):
            start = int(old_indptr[source_slot])
            stop = int(old_indptr[source_slot + 1])
            length = stop - start
            if length:
                indices[position : position + length] = old_indices[start:stop]
                data[position : position + length] = old_data[start:stop]
                max_index = max(max_index, int(old_indices[stop - 1]))
                position += length
            sparse_norms[new_slot] = self._sparse_norms[source_slot]
            indptr[new_slot] = position - length
            indptr[new_slot + 1] = position
        if kept:
            indptr[len(kept) :] = total
        self._sparse_indptr = indptr
        self._sparse_indices = indices
        self._sparse_data = data
        self._sparse_norms = sparse_norms
        self._sparse_total = total
        self._sparse_max_index = max_index
        self._sparse_loaded_rows = len(kept)
        self._sparse_postings_dirty = True
        self._sparse_col_offsets = numpy.zeros(0, dtype=numpy.int32)
        self._sparse_post_rows = numpy.zeros(0, dtype=numpy.uint16)
        self._sparse_post_values = numpy.zeros(0, dtype=numpy.float32)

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

    def count_profile(self, profile_id: str) -> int:
        """Live slots of one profile: the default admission, counted.

        The predicate is the one ``select`` admits with no other field set: a
        slot whose profile code matches and that is not a tombstone. A profile
        with no slot in the band counts zero. The empty profile id never reaches
        this method: the caller keeps that filter on the store's own count.
        """
        with self._lock:
            code = self._profiles.get(profile_id)
            if code is None:
                return 0
            return int(numpy.count_nonzero(self._profile_codes[: self._used] == code))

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
        return [(row, similarity) for row, _, similarity in self.rank_with_slots(chunk_ids, query)]

    def rank_with_slots(
        self, chunk_ids: Sequence[str], query: numpy.ndarray
    ) -> list[tuple[FaceRow, int, float]]:
        """Exact cosine with each resolved row's slot address."""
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
        hits: list[tuple[FaceRow, int, float]] = []
        for position in order.tolist():
            slot = int(slots[position])
            row = face_slots[slot]
            if row is not None:
                hits.append((row, slot, float(similarities[position])))
        return hits

    def rank_with_slots_and_sparse(
        self, chunk_ids: Sequence[str], query: numpy.ndarray, sparse: SparseVector
    ) -> tuple[list[tuple[FaceRow, int, float]], numpy.ndarray]:
        """Dense ranking and full sparse scores from ONE face snapshot.

        The face lock is held while both the slot resolution and the sparse
        score vector are taken, so a compaction cannot remap a slot between
        the two. Published slot bytes and the captured sparse arrays are never
        rewritten, so the dense computation can finish outside the lock.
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
            sparse_scores = self.sparse_score_vector(sparse)
        if slots.size == 0:
            return [], sparse_scores
        similarities = _cosines(vectors, norms, slots, used, query, float(numpy.linalg.norm(query)) or 1.0)
        order = numpy.argsort(-similarities, kind="stable")
        hits: list[tuple[FaceRow, int, float]] = []
        for position in order.tolist():
            slot = int(slots[position])
            row = face_slots[slot]
            if row is not None:
                hits.append((row, slot, float(similarities[position])))
        return hits, sparse_scores

    def _sparse_score_vector(self, query: SparseVector) -> tuple[numpy.ndarray, numpy.ndarray, int, float]:
        query_map: dict[int, float] = {}
        for token_index, value in zip(query.indices, query.values, strict=False):
            query_map[int(token_index)] = float(value)
        query_values = numpy.asarray(list(query_map.values()), dtype=numpy.float64)
        query_norm = float(numpy.sqrt(float((query_values * query_values).sum()))) or 1.0
        with self._lock:
            if self._sparse_postings_dirty:
                self._rebuild_postings()
            used = self._used
            indptr = self._sparse_indptr
            norms = self._sparse_norms
            col_offsets = self._sparse_col_offsets
            post_rows = self._sparse_post_rows
            post_values = self._sparse_post_values
            nnz = int(indptr[used]) if used else 0
        if not query_map:
            return numpy.zeros(used, dtype=numpy.float32), norms[:used], nnz, 1.0
        totals = numpy.zeros(used, dtype=numpy.float32)
        if nnz and len(col_offsets):
            for token, weight in query_map.items():
                if token < 0 or token + 1 >= len(col_offsets):
                    continue
                start = int(col_offsets[token])
                stop = int(col_offsets[token + 1])
                if start >= stop:
                    continue
                counts = numpy.bincount(
                    post_rows[start:stop], weights=post_values[start:stop], minlength=used
                )
                totals += counts.astype(numpy.float32) * numpy.float32(weight)
        return totals, norms[:used], nnz, query_norm

    def sparse_score_vector(self, query: SparseVector) -> numpy.ndarray:
        """Sparse cosine of `query` against every used slot, by slot index."""
        totals, norms, nnz, query_norm = self._sparse_score_vector(query)
        used = len(norms)
        if used == 0:
            return numpy.zeros(0, dtype=numpy.float64)
        if nnz == 0:
            return numpy.zeros(used, dtype=numpy.float64)
        denominator = (norms * numpy.float32(query_norm)).astype(numpy.float32)
        denominator[denominator == 0.0] = 1.0
        return (totals / denominator).astype(numpy.float64)  # type: ignore[no-any-return]

    def sparse_scores_for_slots(self, slots: Sequence[int], query: SparseVector) -> numpy.ndarray:
        """Sparse cosine for the given row slots, aligned with `slots`."""
        totals, norms, nnz, query_norm = self._sparse_score_vector(query)
        slot_array = numpy.asarray(slots, dtype=numpy.int64)
        if slot_array.size == 0:
            return numpy.zeros(0, dtype=numpy.float64)
        if nnz == 0:
            return numpy.zeros(slot_array.size, dtype=numpy.float64)
        denominator = (norms[slot_array] * numpy.float32(query_norm)).astype(numpy.float32)
        denominator[denominator == 0.0] = 1.0
        return (totals[slot_array] / denominator).astype(numpy.float64)  # type: ignore[no-any-return]

    def sparse_similarities(self, chunk_ids: Sequence[str], query: SparseVector) -> dict[str, float]:
        """Sparse cosine of `query` against `chunk_ids`, from the CSR view.

        The per-column postings derived from the CSR arrays answer the query:
        only the postings of the query's token ids are visited. Empty stored
        rows and rows without a lexical overlap score 0.0. The face lock covers
        the postings refresh and the snapshot of the arrays, so a concurrent
        write cannot blend two versions into one answer.
        """
        with self._lock:
            slot_index = self._index
            used = self._used
            resolved: list[tuple[str, int]] = []
            for chunk_id in chunk_ids:
                slot = slot_index.get(chunk_id)
                if slot is not None and slot < used:
                    resolved.append((chunk_id, slot))
        if not resolved:
            return {}
        scores = self.sparse_scores_for_slots([slot for _, slot in resolved], query)
        return {
            chunk_id: float(score) for (chunk_id, _), score in zip(resolved, scores.tolist(), strict=True)
        }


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

"""In-process vector face: the vectors exact scan ranks against.

The face is the process-local copy of every row's dense vector plus the few
admission columns the ranking gate needs. It has no persisted identity: the
process that owns the vector store builds it from the store at startup, keeps it
in step with its own writes, and re-checks it against the store's live row count
at most once per second on the read path. A count mismatch means some other
writer reached the store, so the face rebuilds before serving.

Storage is one contiguous f32 matrix (so a query is a single matmul) plus a
parallel list of admission rows. Deleted ids leave a tombstone slot which the
matrix keeps until a compaction rebuild; ids only ever resolve through the live
index, so a tombstone is unreachable.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import numpy

from mnemoseed_local.schema.stamp import EXPLICIT_PIN_SOURCE

__all__ = ["FaceRow", "VectorFace", "face_row_from_columns", "rebuild_interval_s"]

#: Slots of headroom per row the face reserves on a full build, so the ordinary
#: ingest trickle does not pay a matrix copy on its first write.
_BUILD_HEADROOM = 0.1

#: Tombstone ratio at which a mutation compacts the matrix back down.
_COMPACT_RATIO = 4


def rebuild_interval_s() -> float:
    """The read-path count-check interval: at most one store count per second."""
    return 1.0


def _norm_of(vector: numpy.ndarray) -> float:
    return float(numpy.linalg.norm(vector)) or 1.0


def _norms_of(vectors: numpy.ndarray) -> numpy.ndarray:
    norms = numpy.linalg.norm(vectors, axis=1).astype(numpy.float32)
    norms[norms == 0.0] = 1.0
    return norms  # type: ignore[no-any-return]


@dataclass(frozen=True, slots=True)
class FaceRow:
    """The admission columns exact scan needs, without the vector itself.

    ``explicit_pin`` is the row's pin class: the stored flag, or — for rows that
    predate the flag — the provenance source the flag is derived from.
    """

    chunk_id: str
    explicit_pin: bool
    source: str
    confidence: float
    ingested_at: float
    consolidated: bool


def face_row_from_columns(row: dict[str, object]) -> FaceRow:
    """One stored row as a face row.

    A row's pin class is the flag the driver writes, with the provenance source
    as the authoritative fallback for rows that predate the flag (the same
    disjunct the legacy WHERE clause renders).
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
    return FaceRow(
        chunk_id=str(row["chunk_id"]),
        explicit_pin=explicit_pin,
        source=source,
        confidence=float(raw_confidence) if isinstance(raw_confidence, (int, float)) else 0.5,
        ingested_at=float(raw_ingested) if isinstance(raw_ingested, (int, float)) else 0.0,
        consolidated=bool(row.get("consolidated")),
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
        self._used = 0
        self._live = 0
        self._rebuilds = 0
        # Mutations replace or resize the containers a read snapshots; the lock
        # makes "grab a consistent set of four references" atomic.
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
            )

    @property
    def dimensions(self) -> int:
        return self._dimensions

    # ------------------------------------------------------------- mutation

    def load(self, entries: list[tuple[FaceRow, numpy.ndarray]]) -> None:
        """Replace the whole face with `entries` (startup build / rebuild)."""
        with self._lock:
            self._load(entries)

    def _load(self, entries: list[tuple[FaceRow, numpy.ndarray]]) -> None:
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
        self._used = len(entries)
        self._live = len(entries)
        self._rebuilds += 1

    def add(self, entries: list[tuple[FaceRow, numpy.ndarray]]) -> None:
        """Record rows the vector store just wrote (append or replace in place)."""
        with self._lock:
            self._add(entries)

    def _add(self, entries: list[tuple[FaceRow, numpy.ndarray]]) -> None:
        for row, vector in entries:
            slot = self._index.get(row.chunk_id)
            if slot is not None:
                self._vectors[slot] = vector
                self._norms[slot] = _norm_of(vector)
                self._slots[slot] = row
                continue
            slot = self._used
            if slot >= len(self._slots):
                self._grow()
            self._vectors[slot] = vector
            self._norms[slot] = _norm_of(vector)
            self._slots[slot] = row
            self._index[row.chunk_id] = slot
            self._used += 1
            self._live += 1

    def discard(self, chunk_ids: list[str]) -> None:
        """Drop rows the vector store no longer carries."""
        with self._lock:
            self._discard(chunk_ids)

    def _discard(self, chunk_ids: list[str]) -> None:
        removed = 0
        for chunk_id in chunk_ids:
            slot = self._index.pop(chunk_id, None)
            if slot is None:
                continue
            self._slots[slot] = None
            removed += 1
        self._live -= removed
        if removed and self._used > 64 and self._live * _COMPACT_RATIO <= self._used:
            self._compact()

    def _grow(self) -> None:
        capacity = max(16, len(self._slots) * 2)
        vectors = numpy.zeros((capacity, self._dimensions), dtype=numpy.float32)
        vectors[: self._used] = self._vectors[: self._used]
        norms = numpy.zeros(capacity, dtype=numpy.float32)
        norms[: self._used] = self._norms[: self._used]
        self._vectors = vectors
        self._norms = norms
        self._slots.extend([None] * (capacity - len(self._slots)))

    def _compact(self) -> None:
        kept = [(slot, self._slots[slot]) for slot in range(self._used) if self._slots[slot] is not None]
        vectors = numpy.zeros((len(kept), self._dimensions), dtype=numpy.float32)
        norms = numpy.zeros(len(kept), dtype=numpy.float32)
        slots: list[FaceRow | None] = []
        index: dict[str, int] = {}
        for position, (source_slot, row) in enumerate(kept):
            vectors[position] = self._vectors[source_slot]
            norms[position] = self._norms[source_slot]
            slots.append(row)
            assert row is not None
            index[row.chunk_id] = position
        self._vectors = vectors
        self._norms = norms
        self._slots = slots
        self._index = index
        self._used = len(kept)
        self._live = len(kept)

    # ----------------------------------------------------------------- read

    def rank(self, chunk_ids: list[str], query: numpy.ndarray) -> list[tuple[FaceRow, float]]:
        """Exact cosine of `query` against `chunk_ids`, dense similarity desc.

        Ids with no live slot are skipped. The dense descending order is stable
        over the caller's id order, so equal similarities keep the order the
        admission scan produced.
        """
        query = numpy.asarray(query, dtype=numpy.float32)
        with self._lock:
            index = self._index
            vectors = self._vectors
            norms = self._norms
            face_slots = self._slots
        slots = numpy.fromiter(
            (index[chunk_id] for chunk_id in chunk_ids if chunk_id in index),
            dtype=numpy.int64,
            count=-1,
        )
        if slots.size == 0:
            return []
        query_norm = float(numpy.linalg.norm(query)) or 1.0
        denominator = norms[slots] * query_norm
        denominator[denominator == 0.0] = 1.0
        similarities = (vectors[slots] @ query / denominator).astype(numpy.float64)
        order = numpy.argsort(-similarities, kind="stable")
        hits: list[tuple[FaceRow, float]] = []
        for position in order.tolist():
            row = face_slots[int(slots[position])]
            if row is not None:
                hits.append((row, float(similarities[position])))
        return hits

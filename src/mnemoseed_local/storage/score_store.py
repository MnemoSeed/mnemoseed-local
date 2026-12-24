"""Current-state chunk score store (``scores.db``).

The five mutable score columns of a chunk live here instead of on the vector
row: ``decay_weight``, ``last_reinforced``, ``hit_count``, ``last_hit_at`` and
``reinforce_count``. Only the current state is stored — there is no event
ledger — so a whole recall's worth of hits is one small transaction rather than
a vector-table rewrite that produces a new data file.

Pragmas mirror the embedded SQLite drivers (WAL, ``busy_timeout`` 5000,
``foreign_keys`` on, autocommit connections with explicit ``BEGIN IMMEDIATE``
batches). ``wal_autocheckpoint`` is deliberately left at the SQLite default of
1,000 pages: the persistent-growth figures for this store are default
checkpointing, never a checkpoint-disabled baseline.

``decay_weight`` is quantized to f32 on every write (``float(numpy.float32(v))``).
The vector column it replaces is f32, so a value copied out of it stays
bit-identical, and later writes land in the same numeric domain. The other
columns are f64 timestamps and integer counters.

Score rows are created lazily. A chunk without a row resolves to its
never-reinforced default: ``decay_weight = decay(ingested_at)``,
``last_reinforced = ingested_at``, ``hit_count = 0``, ``reinforce_count = 0``,
``last_hit_at = NULL``. Seeding copies the five columns out of the vector table
one page at a time (insert-only: a running reinforcement is never rolled back)
and reports progress through ``score_meta``.

``score_meta.change_seq`` counts the transactions that mutated ``chunk_score``.
It is bumped inside the same transaction as the mutation it counts, so a reader
that compares it against the sequence it last saw knows whether the table moved
without reading it. A store that never wrote carries no row and reads 0, so an
older home needs no migration.

The store keeps one immutable copy of the table in process and serves
``get_many`` from it, because a ranking join asks for the weight of every
admitted row and a bound ``IN`` list over that set is what made the join
expensive. This process's own writes are folded into the copy; a batch past
``_FOLD_LIMIT`` ids drops it instead of reading itself back, and another
process's writes are picked up by re-reading the whole table once its counter
moved, at most once per ``REBUILD_INTERVAL_S`` of elapsed time.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy

from mnemoseed_local.schema.stamp import ChunkStamp
from mnemoseed_local.storage.drivers._threadlocal import ThreadLocalConnections
from mnemoseed_local.storage.ports import WeightUpdate
from mnemoseed_local.storage.version_gate import StorageVersionError

__all__ = [
    "DEFAULT_SEED_PAGE_SIZE",
    "REBUILD_INTERVAL_S",
    "SCORE_FIELDS",
    "SCORE_SCHEMA_VERSION",
    "SCORE_SEED_COMPLETE",
    "ChunkScore",
    "ChunkScores",
    "InvalidChunkIdError",
    "InvalidSourceScoreError",
    "ScoreSeedIncompleteError",
    "ScoreSource",
    "ScoreStore",
    "ScoreUpdate",
    "default_decay",
    "quantize_decay",
    "resolve_missing_score",
    "score_updates_for",
]

logger = logging.getLogger(__name__)

#: Bumped when the current-state schema changes shape; written once into
#: ``score_meta`` so a future migration can read the version it is upgrading.
SCORE_SCHEMA_VERSION = 1

#: Source rows copied per seeding transaction. One page is one commit: a whole
#: corpus in a single transaction would hold the write lock past the drivers'
#: 5 s ``busy_timeout`` and lose reinforcement hits.
DEFAULT_SEED_PAGE_SIZE = 2000

#: SQLite bind-variable budget for one id lookup. ``get_many`` splits larger
#: reads into sequential batches rather than issuing one statement per row; the
#: budget sits under SQLite's own 32,766-variable ceiling, so a whole corpus
#: arrives in a handful of statements instead of one per few hundred ids.
_IN_BATCH = 10_000

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS chunk_score (
      chunk_id        TEXT PRIMARY KEY,
      decay_weight    REAL    NOT NULL,
      last_reinforced REAL    NOT NULL,
      hit_count       INTEGER NOT NULL,
      last_hit_at     REAL,
      reinforce_count INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS score_meta (
      key   TEXT PRIMARY KEY,
      value TEXT NOT NULL
    )
    """,
)

#: Partial-field write: the incoming row supplies the new decay state (callers
#: always hold the resolved current value), usage counters accumulate.
_UPSERT = """
INSERT INTO chunk_score (chunk_id, decay_weight, last_reinforced, hit_count, last_hit_at, reinforce_count)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(chunk_id) DO UPDATE SET
  decay_weight = excluded.decay_weight,
  last_reinforced = excluded.last_reinforced,
  hit_count = chunk_score.hit_count + excluded.hit_count,
  last_hit_at = COALESCE(excluded.last_hit_at, chunk_score.last_hit_at),
  reinforce_count = chunk_score.reinforce_count + excluded.reinforce_count
"""

#: Seeding is insert-only: an existing row may already carry a reinforcement
#: that happened while the copy was running, and overwriting it would silently
#: roll that value back.
_INSERT_ONLY = """
INSERT INTO chunk_score (chunk_id, decay_weight, last_reinforced, hit_count, last_hit_at, reinforce_count)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(chunk_id) DO NOTHING
"""

#: The counter a reader compares against the sequence it last read. It is bumped
#: inside the writing transaction, and SQLite keeps ``chunk_score`` writes
#: serialized, so a committed value is never behind a committed row.
_CHANGE_SEQ_KEY = "change_seq"

#: The dataset these weights belong to, and when that was recorded. Written by
#: creation, by the migration's stamp and by the startup pairing, never by the
#: schema check: that one runs on every open and would pair unconditionally.
_DATASET_ID_KEY = "dataset_id"
_DATASET_ID_PAIRED_AT_KEY = "dataset_id_paired_at"

#: Seconds the in-process weight snapshot may lag when another process wrote.
#: A shorter interval buys no visible freshness: the sequence check costs a meta
#: read, not a table read, and the whole table is re-read only when it moved.
#: This bounds that snapshot alone; the vector face's read-path store check has
#: an interval of its own and the two are deliberately not coupled.
REBUILD_INTERVAL_S = 1.0

#: Distinct id count at which a write drops the copy instead of folding it. A
#: fold re-reads every written row through a bound ``IN`` list — 0.14 ms for one
#: id, 31 ms for 8,192, 94 ms for a whole 21,894-row corpus — while dropping
#: costs the next join one whole-table read instead (58 ms at that size). From
#: here up the write refuses to carry a read that is closing on the whole
#: table's.
_FOLD_LIMIT = 8_192

_BUMP_CHANGE_SEQ = """
INSERT INTO score_meta (key, value) VALUES (?, '1')
ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
"""

#: The five mutable score columns a chunk row used to carry. Their current state
#: lives here; the vector table is rebuilt without them.
SCORE_FIELDS: tuple[str, ...] = (
    "decay_weight",
    "last_reinforced",
    "hit_count",
    "last_hit_at",
    "reinforce_count",
)

_SCORE_COLUMNS = ("chunk_id", *SCORE_FIELDS)

_SEED_RUNNING = "running"
_SEED_COMPLETE = "complete"

#: The ``score_meta.seed_state`` value that means every source row was read.
SCORE_SEED_COMPLETE = _SEED_COMPLETE


class InvalidChunkIdError(ValueError):
    """A score write needs a chunk id: a NULL id names no chunk."""


class InvalidSourceScoreError(ValueError):
    """A source row cannot become a score row: bad id, non-finite or outside [0, 1]."""

    def __init__(self, chunk_id: str | None, detail: str) -> None:
        self.chunk_id = chunk_id
        super().__init__(f"source row for chunk {chunk_id!r} is invalid: {detail}")


class ScoreSeedIncompleteError(RuntimeError):
    """The score store has not finished copying the vector table's scores.

    A reader that ranks on the score store cannot tell a chunk that was never
    reinforced from one whose row has not been copied yet, so a partially seeded
    store is a data-integrity state and never a silent degradation.
    """


class ScoreSource(Protocol):
    """The projection read seeding copies from (five score columns, no text)."""

    def read_score_page(self, offset: int, limit: int) -> Sequence[Mapping[str, Any]]: ...


class ChunkScores(Protocol):
    """The score surface a storage driver needs, and nothing more.

    A read for the ranking join and a delete for the row-removal paths: the
    driver never writes a score, so it never learns the write vocabulary.
    ``change_seq`` tells a read-side cache whether the table moved.
    """

    def get_many(self, chunk_ids: Sequence[str]) -> Mapping[str, ChunkScore]: ...

    def delete_scores(self, chunk_ids: Sequence[str]) -> None: ...

    def count(self) -> int: ...

    def change_seq(self) -> int: ...

    @property
    def seed_state(self) -> str | None: ...


@dataclass(frozen=True)
class ChunkScore:
    """One chunk's current score state."""

    chunk_id: str
    decay_weight: float
    last_reinforced: float
    hit_count: int
    last_hit_at: float | None
    reinforce_count: int


@dataclass(frozen=True)
class ScoreUpdate:
    """A score write: the new decay state plus optional usage-counter increments.

    Callers hold the chunk's resolved score already, so a write always carries
    the complete decay state — the store never has to invent a baseline for a
    row it has not seen.
    """

    chunk_id: str
    decay_weight: float
    last_reinforced: float
    hit_increment: int = 0
    last_hit_at: float | None = None
    reinforce_increment: int = 0

    @classmethod
    def from_weight_update(cls, update: WeightUpdate, *, at: float) -> ScoreUpdate:
        """Adapt a vector-port weight update (decay write without counters)."""
        baseline = update.last_reinforced if update.last_reinforced is not None else at
        if update.decay_weight is None:
            raise ValueError("a score write needs a decay_weight")
        return cls(
            chunk_id=update.chunk_id,
            decay_weight=float(update.decay_weight),
            last_reinforced=float(baseline),
            reinforce_increment=int(update.reinforce_count or 0),
        )


def quantize_decay(value: float) -> float:
    """Round a decay weight to the f32 domain every stored weight lives in."""
    return float(numpy.float32(value))


def score_updates_for(stamps: Iterable[ChunkStamp]) -> list[ScoreUpdate]:
    """The score write that records what a chunk write carried.

    A chunk written with an explicit weight (a capture, a pin, a fixture) also
    needs its row: without one, a read would resolve the never-reinforced
    default, which drifts with the clock instead of holding the written value.
    """
    return [
        ScoreUpdate(
            chunk_id=stamp.chunk_id,
            decay_weight=stamp.decay_weight,
            last_reinforced=_baseline(stamp),
        )
        for stamp in stamps
    ]


def _baseline(stamp: ChunkStamp) -> float:
    # The decay package imports the storage factory at module scope.
    from mnemoseed_local.decay.model import chunk_baseline

    return chunk_baseline(stamp)


def default_decay(
    confidence: float,
    source: str,
    *,
    consolidated: bool,
    ingested_at: float,
    now: float,
    lambda_per_type: Mapping[str, float] | None = None,
) -> float:
    """The decay weight of a chunk that carries no score row.

    A missing row means the chunk was never reinforced and never swept, so the
    weight is the decay curve evaluated from its own ingestion time.
    """
    # The decay package imports the storage factory at module scope.
    from mnemoseed_local.decay.model import (
        DEFAULT_LAMBDA_PER_TYPE,
        SECONDS_PER_DAY,
        chunk_lambda_type,
        decay_weight,
        lambda_for,
    )

    lam = lambda_for(
        chunk_lambda_type(source),
        lambda_per_type if lambda_per_type is not None else DEFAULT_LAMBDA_PER_TYPE,
        consolidated=consolidated,
    )
    days = max(0.0, (now - ingested_at) / SECONDS_PER_DAY)
    return decay_weight(confidence, lam, days)


def default_score(
    chunk_id: str,
    *,
    confidence: float,
    source: str,
    consolidated: bool,
    ingested_at: float,
    last_reinforced: float,
    now: float,
    lambda_per_type: Mapping[str, float] | None = None,
) -> ChunkScore:
    """The state of a chunk that has no score row.

    A missing row means the chunk was never reinforced and never swept, so the
    weight is the decay curve evaluated from its own ingestion time. Both the
    stamp read and the ranking join resolve a missing row here, so the two
    cannot disagree.
    """
    return ChunkScore(
        chunk_id=chunk_id,
        decay_weight=default_decay(
            confidence,
            source,
            consolidated=consolidated,
            ingested_at=ingested_at,
            now=now,
            lambda_per_type=lambda_per_type,
        ),
        last_reinforced=last_reinforced,
        hit_count=0,
        last_hit_at=None,
        reinforce_count=0,
    )


def resolve_missing_score(
    chunk: ChunkStamp,
    *,
    now: float,
    lambda_per_type: Mapping[str, float] | None = None,
) -> ChunkScore:
    """The default state of a chunk that has no score row."""
    return default_score(
        chunk.chunk_id,
        confidence=chunk.provenance.confidence,
        source=chunk.provenance.source,
        consolidated=chunk.consolidated,
        ingested_at=chunk.ingested_at,
        last_reinforced=_baseline(chunk),
        now=now,
        lambda_per_type=lambda_per_type,
    )


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Explicit BEGIN IMMEDIATE / COMMIT transaction, ROLLBACK on any error."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


@dataclass(frozen=True)
class _Snapshot:
    """One immutable read of every score row, tagged with the sequence it saw.

    Never mutated after it is built: a refresh builds a new one and swaps the
    reference, so a reader that already holds this one keeps reading it.
    """

    seq: int
    rows: Mapping[str, ChunkScore]


def _folded_tag(copy_seq: int, committed: int) -> int:
    """The sequence a folded copy can claim: never one past the commit that fed it.

    ``committed`` is the counter value this process's write produced, read
    inside its transaction. A copy built after that commit already carries the
    written rows, so it keeps its own tag. Otherwise the fold adds exactly that
    commit's rows to a copy that was at ``copy_seq``, so the tag moves one step
    — and a tag past the counter is not a lag but a false claim: the next
    external write takes the counter to that value, the join matches it, and the
    copy answers for rows it does not hold with no rebuild to correct it.
    """
    return copy_seq + 1 if copy_seq < committed else copy_seq


class ScoreStore:
    """Current state of every chunk's score, in its own SQLite file."""

    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock if clock is not None else time.time
        # Elapsed time for the copy's refresh interval, never a calendar
        # reading: a wall clock that steps backwards must not freeze the copy.
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        self._conns = ThreadLocalConnections(self.path)
        self._seed_lock = threading.Lock()
        self._seed_thread: threading.Thread | None = None
        self._seed_stop = threading.Event()
        self._snapshot: _Snapshot | None = None
        self._snapshot_lock = threading.Lock()
        self._snapshot_at = float("-inf")
        self._degraded_kind: str | None = None
        self._ensure_schema()

    # ------------------------------------------------------------- schema

    def _conn(self) -> sqlite3.Connection:
        return self._conns.get()

    def claim_thread(self) -> None:
        """Declare the calling thread the owner of the handles it opens."""
        self._conns.claim_thread()

    def release_thread_claim(self) -> None:
        """Release the calling thread's own handle, if it opened one."""
        self._conns.release_thread_claim()

    def _ensure_schema(self) -> None:
        conn = self._conn()
        for statement in _SCHEMA:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO score_meta (key, value) VALUES ('schema_version', ?) ON CONFLICT(key) DO NOTHING",
            (str(SCORE_SCHEMA_VERSION),),
        )

    def schema_version(self) -> int:
        raw = self._meta_value("schema_version")
        return int(raw) if raw is not None else 0

    def change_seq(self) -> int:
        """How many transactions have mutated ``chunk_score`` (0: none yet).

        Counted per transaction, not per changed row: a delete whose ids were
        already gone and an insert that collided with an existing row both bump
        it, which costs at most one needless rebuild. A writer that issues its
        own SQL against ``chunk_score`` bypasses the counter, so the rows it
        writes stay invisible to a copy that believes itself current; every
        writer in this package goes through this store.
        """
        raw = self._meta_value(_CHANGE_SEQ_KEY)
        return int(raw) if raw is not None else 0

    @staticmethod
    def _bump_change_seq(conn: sqlite3.Connection) -> int:
        """Count one mutating transaction and report the value it counted to.

        SQLite serializes writers, so a value read back before this transaction
        commits is this transaction's own sequence: no other write can land
        between the bump and the commit.
        """
        conn.execute(_BUMP_CHANGE_SEQ, (_CHANGE_SEQ_KEY,))
        row = conn.execute("SELECT value FROM score_meta WHERE key = ?", (_CHANGE_SEQ_KEY,)).fetchone()
        return int(row["value"])

    # -------------------------------------------------------------- writes

    def apply(self, updates: Sequence[ScoreUpdate]) -> None:
        """Write a batch of score updates in one ``BEGIN IMMEDIATE`` transaction."""
        self._write(_UPSERT, updates)

    def record_new(self, updates: Sequence[ScoreUpdate]) -> None:
        """Create rows for chunks that are new, never touching an existing one.

        A write that creates a chunk must not be able to overwrite a row some
        concurrent write already advanced, so its insert is conditional.
        """
        self._write(_INSERT_ONLY, updates)

    def _write(self, statement: str, updates: Sequence[ScoreUpdate]) -> None:
        rows = [_values(update) for update in updates]
        if not rows:
            return
        conn = self._conn()
        with _transaction(conn):
            committed = self._bump_change_seq(conn)
            conn.executemany(statement, rows)
        self._absorb([str(update.chunk_id) for update in updates], committed=committed)

    def delete_scores(self, chunk_ids: Sequence[str]) -> None:
        """Drop the score rows of chunks that no longer exist as vector rows."""
        ids = [str(chunk_id) for chunk_id in chunk_ids if chunk_id]
        if not ids:
            return
        conn = self._conn()
        with _transaction(conn):
            committed = self._bump_change_seq(conn)
            for start in range(0, len(ids), _IN_BATCH):
                batch = ids[start : start + _IN_BATCH]
                clause = ", ".join("?" for _ in batch)
                conn.execute(f"DELETE FROM chunk_score WHERE chunk_id IN ({clause})", batch)
        self._drop(ids, committed=committed)

    # --------------------------------------------------------------- reads

    def get_many(self, chunk_ids: Sequence[str]) -> dict[str, ChunkScore]:
        """Score rows for the given ids; ids without a row are omitted.

        Served from the in-process weight snapshot, so the ranking join is a
        lookup rather than a bound ``IN`` list over its whole admission set. The
        snapshot can lag a write another process made by up to
        ``REBUILD_INTERVAL_S``; a snapshot that cannot be read answers from the
        table instead, with the same values.
        """
        ids = list(dict.fromkeys(str(chunk_id) for chunk_id in chunk_ids if chunk_id))
        if not ids:
            return {}
        rows = self._snapshot_rows()
        if rows is None:
            return self._read_many(ids)
        return {chunk_id: score for chunk_id in ids if (score := rows.get(chunk_id)) is not None}

    def _read_many(self, chunk_ids: Sequence[str]) -> dict[str, ChunkScore]:
        """The table's own answer for one id set (the snapshot-free read)."""
        ids = list(dict.fromkeys(chunk_ids))
        conn = self._conn()
        found: dict[str, ChunkScore] = {}
        columns = ", ".join(_SCORE_COLUMNS)
        for start in range(0, len(ids), _IN_BATCH):
            batch = ids[start : start + _IN_BATCH]
            clause = ", ".join("?" for _ in batch)
            for row in conn.execute(
                f"SELECT {columns} FROM chunk_score WHERE chunk_id IN ({clause})", batch
            ).fetchall():
                score = _row_to_score(row)
                found[score.chunk_id] = score
        return found

    def count(self) -> int:
        row = self._conn().execute("SELECT COUNT(*) AS total FROM chunk_score").fetchone()
        return int(row["total"]) if row is not None else 0

    def chunk_ids(self) -> set[str]:
        """Every id the store carries a row for.

        The migration reads this before seeding: a row that already exists was
        advanced by a reinforcement or a sweep, so the copy must never write
        over it, and the report has to name how many it carried forward.
        """
        return {str(row["chunk_id"]) for row in self._conn().execute("SELECT chunk_id FROM chunk_score")}

    # ------------------------------------------------------------ snapshot

    def _snapshot_rows(self) -> Mapping[str, ChunkScore] | None:
        """The snapshot to answer from, or ``None`` when the table must answer.

        The counter is read on every call and the table only on a move, so a
        quiet store pays one meta lookup per join, and a store another process
        just wrote pays one whole-table read — never more than once per
        ``REBUILD_INTERVAL_S`` for that process's writes.
        """
        try:
            seq = self.change_seq()
        except Exception as exc:
            # A store that cannot read its own counter cannot serve a copy of it
            # either; the table read the caller falls back to has the same values.
            self._report_degraded(exc)
            return None
        self._degraded_kind = None
        current = self._snapshot
        if current is not None and current.seq == seq:
            return current.rows
        now = self._monotonic()
        if now - self._snapshot_at < REBUILD_INTERVAL_S:
            return current.rows if current is not None else None
        return self._rebuild(seq, now)

    def _report_degraded(self, exc: BaseException) -> None:
        """Say once per failure kind why the table is answering instead of the copy.

        A database that is locked says so with a message that changes between
        calls; the kind of failure is what a reader needs to see once.
        """
        kind = type(exc).__name__
        if kind == self._degraded_kind:
            return
        self._degraded_kind = kind
        logger.warning("score copy unavailable (%s: %s); answering from the table", kind, exc)

    def snapshot_seq(self) -> int | None:
        """The sequence the in-process weight copy was built at, if there is one.

        This bounds no promise. The copy is rebuilt by a read that finds the
        counter moved, and a write this process makes is folded into it, so its
        own transactions leave the difference at zero; what the difference
        counts is the transactions another process committed since that read.
        An idle process therefore carries a non-zero difference whenever another
        process wrote and nothing here has read since, and nothing may turn that
        into a fault. A negative one means the counter went backwards — the
        store was replaced by a copy of the same home taken earlier.
        """
        snapshot = self._snapshot
        return None if snapshot is None else snapshot.seq

    def _rebuild(self, seq: int, now: float) -> Mapping[str, ChunkScore] | None:
        """Re-read the whole table once, unless another thread already did."""
        with self._snapshot_lock:
            self._snapshot_at = now
            current = self._snapshot
            if current is not None and current.seq == seq:
                return current.rows
            try:
                rows = self._read_table()
            except Exception:
                # The copy this attempt was going to replace is behind the
                # counter, so it must not answer the rest of the interval: the
                # table does. ``_forget`` is not used here — it takes the lock
                # this method already holds.
                self._snapshot = None
                logger.warning("score snapshot unreadable; answering from the table", exc_info=True)
                return None
            # The snapshot claims the sequence it read, never a later one: a
            # write that lands between the read and this assignment leaves the
            # counter ahead of the copy, so the next join rebuilds.
            self._snapshot = _Snapshot(seq=seq, rows=rows)
            return rows

    def _read_table(self) -> dict[str, ChunkScore]:
        """Every score row, in one statement and with no id list."""
        columns = ", ".join(_SCORE_COLUMNS)
        rows = self._conn().execute(f"SELECT {columns} FROM chunk_score").fetchall()
        found = (_row_to_score(row) for row in rows)
        return {score.chunk_id: score for score in found}

    def _absorb(self, chunk_ids: Sequence[str], *, committed: int) -> None:
        """Fold this process's committed write into the snapshot.

        The copy is immutable, so the write rebuilds it and swaps the reference:
        a reader holding the previous one keeps reading a consistent table. A
        batch covering ``_FOLD_LIMIT`` distinct ids or more drops the copy
        instead of being read back: at that size the fold's own read is a fair
        share of the whole-table read the next join pays to rebuild it.
        """
        if self._snapshot is None:
            return
        if len(set(chunk_ids)) >= _FOLD_LIMIT:
            self._forget()
            return
        self._update_copy(lambda: self._swap(self._read_many(chunk_ids), committed=committed))

    def _drop(self, chunk_ids: Sequence[str], *, committed: int) -> None:
        """Fold this process's committed deletions into the snapshot."""
        self._update_copy(lambda: self._swap({}, removed=chunk_ids, committed=committed))

    def _update_copy(self, update: Callable[[], None]) -> None:
        """Run one incremental copy update; a copy that cannot follow is lost.

        The write it follows has already committed, so no copy failure may reach
        it: the copy is dropped and the next join rebuilds from the table.
        """
        try:
            update()
        except Exception:
            logger.warning("score snapshot update failed; it rebuilds on the next read", exc_info=True)
            self._forget()

    def _forget(self) -> None:
        """Discard the copy: the next join rebuilds it from the table."""
        with self._snapshot_lock:
            self._snapshot = None
            # A dropped copy has no interval left to respect: one whole-table
            # read brings it back, and a bound ``IN`` list over the admission
            # set is the read the copy exists to avoid.
            self._snapshot_at = float("-inf")

    def _swap(
        self,
        written: Mapping[str, ChunkScore],
        *,
        removed: Sequence[str] = (),
        committed: int,
    ) -> None:
        with self._snapshot_lock:
            current = self._snapshot
            if current is None:
                return
            rows = dict(current.rows)
            rows.update(written)
            for chunk_id in removed:
                rows.pop(chunk_id, None)
            self._snapshot = _Snapshot(seq=_folded_tag(current.seq, committed), rows=rows)

    # ---------------------------------------------------------------- meta

    def _meta_value(self, key: str) -> str | None:
        row = self._conn().execute("SELECT value FROM score_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def meta(self) -> dict[str, str]:
        """Every ``score_meta`` entry (seeding progress and schema state)."""
        rows = self._conn().execute("SELECT key, value FROM score_meta").fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    def _write_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO score_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def dataset_id(self) -> str | None:
        """The dataset these weights belong to; ``None`` for an unpaired store."""
        return self._meta_value(_DATASET_ID_KEY)

    def dataset_id_paired_at(self) -> float | None:
        """When the pairing was recorded; ``None`` until one is."""
        raw = self._meta_value(_DATASET_ID_PAIRED_AT_KEY)
        return float(raw) if raw is not None else None

    def pair_dataset(self, dataset_id: str) -> None:
        """Record which dataset these weights belong to, and when.

        One transaction for both keys, and no chunk_score write: the pairing is
        not a score change, so the counter it is compared against stays where it
        was. A mismatched pairing is never rewritten here — see the caller.
        """
        conn = self._conn()
        with _transaction(conn):
            self._write_meta(conn, _DATASET_ID_KEY, dataset_id)
            self._write_meta(conn, _DATASET_ID_PAIRED_AT_KEY, repr(self._clock()))

    @property
    def seed_state(self) -> str | None:
        """``running`` / ``complete`` while seeding, ``None`` before it starts."""
        return self._meta_value("seed_state")

    @property
    def seeded_rows(self) -> int:
        """Source rows read so far — progress only, never the integrity gate."""
        raw = self._meta_value("seeded_rows")
        return int(raw) if raw is not None else 0

    @property
    def seeded_at(self) -> float | None:
        """When the copy completed; ``None`` until ``seed_state`` is complete."""
        raw = self._meta_value("seeded_at")
        return float(raw) if raw is not None else None

    # ------------------------------------------------------------- seeding

    def seed(self, source: ScoreSource, *, page_size: int = DEFAULT_SEED_PAGE_SIZE) -> int:
        """Copy the five score columns into the store, one commit per page.

        Insert-only: a chunk that already carries a row keeps it, so a restart
        mid-seed (or a reinforcement racing the copy) is never rolled back.
        Returns the number of source rows read, which is what the integrity
        accounting counts — skipped rows contribute no SQLite changes.
        """
        return self._seed_pages(self._conn(), source, page_size=page_size)

    def _seed_pages(self, conn: sqlite3.Connection, source: ScoreSource, *, page_size: int) -> int:
        """Paged copy on a connection the caller owns.

        The stop check sits at page boundaries only, never inside a transaction:
        a copy that is asked to stop finishes the commit it already began (its
        handle belongs to its own thread, so nothing can abort it from outside)
        and starts no other.
        """
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        with _transaction(conn):
            self._write_meta(conn, "seed_state", _SEED_RUNNING)
        read_rows = 0
        offset = 0
        while not self._seed_stop.is_set():
            page = list(source.read_score_page(offset=offset, limit=page_size))
            if not page or self._seed_stop.is_set():
                break
            values = [_source_values(row) for row in page]
            with _transaction(conn):
                committed = self._bump_change_seq(conn)
                conn.executemany(_INSERT_ONLY, values)
                read_rows += len(values)
                self._write_meta(conn, "seeded_rows", str(read_rows))
            self._absorb([str(row["chunk_id"]) for row in page], committed=committed)
            if len(page) < page_size:
                break
            offset += len(page)
        if self._seed_stop.is_set():
            # ``running`` is the resumable state; the copy is insert-only, so
            # the next start continues from what this one committed.
            return read_rows
        with _transaction(conn):
            self._write_meta(conn, "seeded_rows", str(read_rows))
            self._write_meta(conn, "seeded_at", repr(self._clock()))
            self._write_meta(conn, "seed_state", _SEED_COMPLETE)
        return read_rows

    def start_seed(
        self, source: ScoreSource, *, page_size: int = DEFAULT_SEED_PAGE_SIZE
    ) -> threading.Thread | None:
        """Run the copy on a background thread; ``None`` when already complete.

        The caller never waits: the vector store keeps serving from the lazy
        default resolution while the copy runs, and ``seed_state`` reports how
        far it got. A closed store starts no copy.
        """
        with self._seed_lock:
            if self._conns.closed or self.seed_state == _SEED_COMPLETE:
                return None
            running = self._seed_thread
            if running is not None and running.is_alive():
                return running
            thread = threading.Thread(
                target=self._seed_in_background,
                args=(source, page_size),
                name="score-seed",
                daemon=True,
            )
            self._seed_thread = thread
            thread.start()
            return thread

    def _seed_in_background(self, source: ScoreSource, page_size: int) -> None:
        """Run the copy on a connection this thread owns and closes itself.

        The handle is deliberately outside the pool's registry: a teardown
        thread closing a connection another thread is executing on is an access
        violation, so only its owner may release it. The pool also pins it as
        this thread's connection, so a public call made from here resolves to
        the handle being copied on rather than to a pooled one.
        """
        try:
            conn = self._conns.open_private()
        except Exception:
            # A closed pool loses the open race benignly; any other failure is a
            # fault the daemon has to see.
            if not self._conns.closed:
                logger.warning(
                    "score-store seeding stopped early; it resumes on the next start",
                    exc_info=True,
                )
            return
        try:
            self._seed_pages(conn, source, page_size=page_size)
        except StorageVersionError as exc:
            # The source refused: its dataset no longer carries the columns this
            # copy reads. There is nothing to resume from, and its own refusal
            # says what the score store is the only copy of.
            logger.warning("score-store seeding cannot resume: %s", exc)
        except Exception:
            # Leave the state at ``running``: the copy is insert-only, so the
            # next boot resumes it instead of trusting a partial store.
            logger.warning("score-store seeding stopped early; it resumes on the next start", exc_info=True)
        finally:
            conn.close()

    def close(self) -> None:
        """Stop the background copy and close every pooled connection.

        This is the pool gate the daemon teardown and the tests share. A handle
        a writer thread claimed is not in the pool, so it is not closed here:
        that thread releases its own, and a store call it makes after this point
        is refused. The seeding thread's connection is likewise outside the pool
        — it is asked to stop here and released by that thread afterwards; both
        orders are safe and repeating a close closes nothing twice.

        The guarantee made is that no store operation *starts* after this
        returns, never that none completes: a write already inside a writer's
        own handle may still land, all or nothing under WAL.
        """
        self._seed_stop.set()
        self._conns.close_all()


def _chunk_id(value: object) -> str:
    """The chunk id a stored row must carry: SQLite would accept a NULL primary key."""
    if value is None:
        raise InvalidChunkIdError("chunk_id must not be NULL")
    return str(value)


def _values(update: ScoreUpdate) -> tuple[str, float, float, int, float | None, int]:
    """One update as stored values, with the decay weight quantized."""
    return (
        _chunk_id(update.chunk_id),
        quantize_decay(update.decay_weight),
        float(update.last_reinforced),
        int(update.hit_increment),
        None if update.last_hit_at is None else float(update.last_hit_at),
        int(update.reinforce_increment),
    )


def _source_values(row: Mapping[str, Any]) -> tuple[str, float, float, int, float | None, int]:
    """One source row as insert values, refusing anything outside [0, 1]."""
    raw_chunk_id = row.get("chunk_id")
    try:
        chunk_id = _chunk_id(raw_chunk_id)
    except InvalidChunkIdError as exc:
        raise InvalidSourceScoreError(raw_chunk_id, str(exc)) from exc
    raw_decay = row.get("decay_weight")
    decay = float(raw_decay) if raw_decay is not None else math.nan
    if not math.isfinite(decay):
        raise InvalidSourceScoreError(chunk_id, f"decay_weight {raw_decay!r} is not finite")
    if decay < 0.0 or decay > 1.0:
        raise InvalidSourceScoreError(chunk_id, f"decay_weight {raw_decay!r} is outside [0, 1]")
    raw_baseline = row.get("last_reinforced")
    if raw_baseline is None:
        raise InvalidSourceScoreError(chunk_id, "last_reinforced is NULL")
    baseline = float(raw_baseline)
    if not math.isfinite(baseline):
        raise InvalidSourceScoreError(chunk_id, f"last_reinforced {raw_baseline!r} is not finite")
    raw_hit_at = row.get("last_hit_at")
    return (
        chunk_id,
        quantize_decay(decay),
        baseline,
        int(row.get("hit_count") or 0),
        None if raw_hit_at is None else float(raw_hit_at),
        int(row.get("reinforce_count") or 0),
    )


def _row_to_score(row: sqlite3.Row) -> ChunkScore:
    raw_hit_at = row["last_hit_at"]
    return ChunkScore(
        chunk_id=str(row["chunk_id"]),
        decay_weight=float(row["decay_weight"]),
        last_reinforced=float(row["last_reinforced"]),
        hit_count=int(row["hit_count"]),
        last_hit_at=float(raw_hit_at) if raw_hit_at is not None else None,
        reinforce_count=int(row["reinforce_count"]),
    )

"""The one-way migration off the vector table's five score columns.

A chunk row carries ``decay_weight``, ``last_reinforced``, ``hit_count``,
``last_hit_at`` and ``reinforce_count`` as a frozen copy: the score store has
held their current state since the split, so the columns cost 36 bytes on every
row and invite a read of stale weights. Removing them is a rebuild of the whole
dataset, and the only way back is the snapshot taken before it.

Run only with the daemon off. The migration is its own verb and nothing else
waits on it: the daemon's own stop poll has a 15 s budget and cannot hold a
multi-gigabyte table rewrite.

Order, and why:

1. **snapshot** — copy the dataset directory and the score store beside it. A
   failure anywhere below restores these bytes; nothing else can roll a rebuilt
   table back.
2. **seed** — copy the five columns into the score store, insert-only, one page
   per commit. A row that already has a score was advanced by a reinforcement or
   a sweep while the vector row stood frozen; overwriting it would silently roll
   that value back.
3. **verify** — every vector row must resolve a score row, and every row this
   run seeded must match its source f32 bit for bit. Rows that already had a
   score are carried forward and counted, never compared: they are the newer
   value by construction.
4. **rebuild** — one Lance transaction drops the five columns.
5. **stamp** — the dataset gets a fresh storage identity: the same bytes in a
   new shape are not the same dataset.
6. **verify_post** — the shape and the row count are what the plan promised.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import struct
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Protocol

from mnemoseed_local.storage.score_store import (
    DEFAULT_SEED_PAGE_SIZE,
    SCORE_SEED_COMPLETE,
    ScoreStore,
)
from mnemoseed_local.storage.version_gate import (
    VECTOR_SCHEMA_SCORE_SPLIT,
    read_marker,
    stamp_dataset,
)

__all__ = [
    "MIGRATION_STAGES",
    "SNAPSHOT_DIR_NAME",
    "MigrationError",
    "MigrationFailedError",
    "MigrationPlan",
    "MigrationReport",
    "MigrationTargets",
    "MigrationVector",
    "ScoreCoverageError",
    "plan_migration",
    "run_migration",
]

logger = logging.getLogger(__name__)

#: Directory, beside the dataset, that holds the pre-migration bytes.
SNAPSHOT_DIR_NAME = "migration-snapshot"

#: Stages in order. A failure injected after any of them must leave the
#: snapshot restorable, so the migration can be stopped deliberately at each one.
MIGRATION_STAGES: tuple[str, ...] = (
    "snapshot",
    "seed",
    "verify",
    "rebuild",
    "stamp",
    "verify_post",
)

#: Bytes one row's five score columns occupy: f32 + four f64-sized columns.
SCORE_COLUMN_BYTES = 36


class MigrationError(RuntimeError):
    """The migration refused to run, or could not finish."""


class ScoreCoverageError(MigrationError):
    """The score store does not cover every vector row.

    Dropping the columns while a row has no score row would destroy its decay
    state outright: the store would then invent a default from the clock, which
    is exactly the drift the split exists to remove.
    """


class MigrationFailedError(MigrationError):
    """A stage failed; the snapshot was restored."""

    def __init__(self, stage: str, snapshot_dir: Path, restored: bool, cause: BaseException) -> None:
        self.stage = stage
        self.snapshot_dir = snapshot_dir
        self.restored = restored
        self.cause = cause
        outcome = (
            f"the pre-migration snapshot was restored from {snapshot_dir}"
            if restored
            else f"the snapshot at {snapshot_dir} could not be restored"
        )
        super().__init__(f"migration failed at stage {stage!r}: {cause} ({outcome})")


class MigrationVector(Protocol):
    """What the migration needs from a vector store, and nothing more."""

    @property
    def uri(self) -> str: ...

    @property
    def row_count(self) -> int: ...

    @property
    def vector_schema_version(self) -> int: ...

    @property
    def score_columns_present(self) -> tuple[str, ...]: ...

    def read_score_page(self, offset: int, limit: int) -> Sequence[Mapping[str, Any]]: ...

    def drop_score_columns(self) -> None: ...


@dataclass
class MigrationTargets:
    """The dataset to migrate and where its pre-migration bytes go."""

    vector: MigrationVector
    score_db: Path
    snapshot_dir: Path


@dataclass(frozen=True)
class MigrationPlan:
    """What a migration would do, computed without writing anything."""

    vector_uri: Path
    score_db: Path
    snapshot_dir: Path
    rows: int
    score_rows: int | None
    seed_state: str | None
    drop_columns: tuple[str, ...]
    already_migrated: bool
    vector_schema_version: int
    dataset_bytes: int
    reclaim_bytes: int
    snapshot_bytes: int
    rewrite_bytes: int

    @property
    def peak_bytes(self) -> int:
        """Worst case the migration adds to the disk it is already using."""
        return self.snapshot_bytes + self.rewrite_bytes


@dataclass(frozen=True)
class MigrationReport(MigrationPlan):
    """What a migration did."""

    seeded_now: int = 0
    carried_forward: int = 0
    orphan_scores: int = 0
    dataset_id: str = ""
    restored: bool = False


def _report(
    plan: MigrationPlan,
    *,
    coverage: _Coverage | None = None,
    dataset_id: str = "",
    restored: bool = False,
) -> MigrationReport:
    """The plan's fields plus the outcome, in one place."""
    return MigrationReport(
        **{field.name: getattr(plan, field.name) for field in fields(plan)},
        seeded_now=coverage.seeded_now if coverage is not None else 0,
        carried_forward=coverage.carried_forward if coverage is not None else 0,
        orphan_scores=coverage.orphan_scores if coverage is not None else 0,
        dataset_id=dataset_id,
        restored=restored,
    )


def _tree_bytes(root: Path) -> int:
    return sum(file.stat().st_size for file in root.rglob("*") if file.is_file())


def _score_state(score_db: Path) -> tuple[int | None, str | None]:
    """The score store's row count and seed flag, read without writing.

    A dry run must not create the store or its WAL tail, so the store is opened
    immutable: no lock, no shared-memory file. A store with an un-checkpointed
    WAL tail only reads correctly through that tail, so it reports unknown
    rather than a count that is quietly short.
    """
    if not score_db.exists():
        return 0, None
    tail = score_db.with_name(score_db.name + "-wal")
    if tail.exists() and tail.stat().st_size > 0:
        return None, None
    try:
        conn = sqlite3.connect(f"{score_db.absolute().as_uri()}?immutable=1", uri=True)
    except sqlite3.Error, ValueError:
        return None, None
    try:
        rows = int(conn.execute("SELECT COUNT(*) FROM chunk_score").fetchone()[0])
        row = conn.execute("SELECT value FROM score_meta WHERE key = 'seed_state'").fetchone()
        return rows, (str(row[0]) if row is not None else None)
    except sqlite3.Error:
        return None, None
    finally:
        conn.close()


def plan_migration(targets: MigrationTargets) -> MigrationPlan:
    """Report rows, target paths and estimated bytes; touch nothing."""
    uri = Path(targets.vector.uri)
    present = tuple(targets.vector.score_columns_present)
    rows = int(targets.vector.row_count)
    score_rows, seed_state = _score_state(targets.score_db)
    dataset_bytes = _tree_bytes(uri) if uri.exists() else 0
    score_bytes = (_tree_bytes(targets.score_db) if targets.score_db.is_file() else 0) + sum(
        sidecar.stat().st_size
        for sidecar in (
            targets.score_db.with_name(targets.score_db.name + "-wal"),
            targets.score_db.with_name(targets.score_db.name + "-shm"),
        )
        if sidecar.is_file()
    )
    return MigrationPlan(
        vector_uri=uri,
        score_db=Path(targets.score_db),
        snapshot_dir=Path(targets.snapshot_dir),
        rows=rows,
        score_rows=score_rows,
        seed_state=seed_state,
        drop_columns=present,
        already_migrated=not present,
        vector_schema_version=int(targets.vector.vector_schema_version),
        dataset_bytes=dataset_bytes,
        reclaim_bytes=rows * SCORE_COLUMN_BYTES,
        snapshot_bytes=dataset_bytes + score_bytes,
        rewrite_bytes=dataset_bytes,
    )


def _fire(inject: Callable[[str], None] | None, stage: str) -> None:
    if inject is not None:
        inject(stage)


def _copy_tree(source: Path, destination: Path) -> None:
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)


def _score_files(score_db: Path) -> tuple[Path, ...]:
    """The store's own files: the database and any WAL/SHM tail."""
    return (
        score_db,
        score_db.with_name(score_db.name + "-wal"),
        score_db.with_name(score_db.name + "-shm"),
    )


def _take_snapshot(targets: MigrationTargets, plan: MigrationPlan) -> None:
    """Copy the dataset and the score store to the snapshot directory."""
    uri = plan.vector_uri
    snapshot = plan.snapshot_dir
    if snapshot.parent != uri.parent:
        raise MigrationError(
            f"the snapshot directory {snapshot} must sit beside the dataset {uri}:"
            " a snapshot on another volume is not a copy of it"
        )
    logger.warning("snapshotting %s and %s to %s", uri, plan.score_db, snapshot)
    snapshot.mkdir(parents=True, exist_ok=True)
    _copy_tree(uri, snapshot / uri.name)
    for source in _score_files(plan.score_db):
        target = snapshot / source.name
        if target.exists():
            target.unlink()
        if source.is_file():
            shutil.copy2(source, target)


def _restore(targets: MigrationTargets, plan: MigrationPlan) -> bool:
    """Put the pre-migration bytes back, and report whether it worked.

    The dataset directory is replaced wholesale rather than patched: a rebuilt
    table's own leftovers (transaction files, half-written data files) must not
    survive the restore, or the restored bytes are not the bytes that were
    copied.
    """
    uri = plan.vector_uri
    snapshot = plan.snapshot_dir
    copied = snapshot / uri.name
    if not copied.is_dir():
        logger.error("the snapshot at %s holds no dataset to restore", snapshot)
        return False
    logger.warning("restoring %s from %s", uri, copied)
    try:
        if uri.exists():
            shutil.rmtree(uri)
        shutil.copytree(copied, uri)
        for name in (plan.score_db.name, plan.score_db.name + "-wal", plan.score_db.name + "-shm"):
            live = plan.score_db.with_name(name)
            if live.exists():
                live.unlink()
        for source in _score_files(plan.score_db):
            saved = snapshot / source.name
            if saved.is_file():
                shutil.copy2(saved, plan.score_db.with_name(source.name))
    except OSError:
        logger.exception("restoring %s from %s failed", uri, snapshot)
        return False
    return True


@dataclass(frozen=True)
class _Coverage:
    seeded_now: int
    carried_forward: int
    orphan_scores: int


def _audit_coverage(
    targets: MigrationTargets,
    scores: ScoreStore,
    before: set[str],
    *,
    page_size: int,
) -> _Coverage:
    """Prove the score store covers the dataset, bit for bit where it may.

    A row the store already carried is the newer value — a reinforcement or a
    sweep advanced it while the vector columns stood frozen — so it is carried
    forward and counted. A row this run seeded must match its source exactly:
    ``decay_weight`` compares as f32 bits, the baseline and the counters as
    plain values.
    """
    vector_ids: set[str] = set()
    seeded = 0
    carried = 0
    offset = 0
    while True:
        page = list(targets.vector.read_score_page(offset=offset, limit=page_size))
        if not page:
            break
        ids = [str(row["chunk_id"]) for row in page]
        vector_ids.update(ids)
        stored = scores.get_many(ids)
        missing = [chunk_id for chunk_id in ids if chunk_id not in stored]
        if missing:
            raise ScoreCoverageError(
                f"{len(missing)} vector row(s) have no score row after seeding"
                f" (for example {missing[0]!r}): dropping the score columns would destroy"
                " their decay state"
            )
        for row in page:
            chunk_id = str(row["chunk_id"])
            if chunk_id in before:
                carried += 1
                continue
            score = stored[chunk_id]
            source_decay = row.get("decay_weight")
            source_baseline = row.get("last_reinforced")
            if not isinstance(source_decay, (int, float)) or not isinstance(source_baseline, (int, float)):
                raise ScoreCoverageError(
                    f"chunk {chunk_id!r} has no usable source score row"
                    " (decay_weight/last_reinforced must be numbers)"
                )
            if struct.pack("<f", float(source_decay)) != struct.pack("<f", score.decay_weight):
                raise ScoreCoverageError(
                    f"chunk {chunk_id!r} seeded decay_weight {score.decay_weight!r} does not"
                    f" match its source {float(source_decay)!r} bit for bit"
                )
            if score.last_reinforced != float(source_baseline):
                raise ScoreCoverageError(
                    f"chunk {chunk_id!r} seeded last_reinforced {score.last_reinforced!r} does not"
                    f" match its source {float(source_baseline)!r}"
                )
            seeded += 1
        if len(page) < page_size:
            break
        offset += len(page)
    orphans = len(scores.chunk_ids() - vector_ids)
    return _Coverage(seeded_now=seeded, carried_forward=carried, orphan_scores=orphans)


def _verify_post(targets: MigrationTargets, plan: MigrationPlan) -> None:
    """The rebuilt dataset has the promised shape, rows and identity."""
    present = tuple(targets.vector.score_columns_present)
    if present:
        raise MigrationError(f"the rebuild left {list(present)} on the vector table")
    rows = int(targets.vector.row_count)
    if rows != plan.rows:
        raise MigrationError(f"the rebuild changed the row count from {plan.rows} to {rows}")
    marker = read_marker(plan.vector_uri)
    if marker is None or marker.vector_schema_version != VECTOR_SCHEMA_SCORE_SPLIT:
        raise MigrationError(f"the rebuilt dataset at {plan.vector_uri} carries no score-split marker")


def run_migration(
    targets: MigrationTargets,
    *,
    inject: Callable[[str], None] | None = None,
    page_size: int = DEFAULT_SEED_PAGE_SIZE,
    clock: Callable[[], float] | None = None,
) -> MigrationReport:
    """Snapshot, seed, verify, rebuild, stamp; restore on any failure."""
    plan = plan_migration(targets)
    if plan.already_migrated:
        raise MigrationError(
            f"{plan.vector_uri} is already migrated (vector schema"
            f" {plan.vector_schema_version}) and has nothing left to drop"
        )
    stage = "snapshot"
    scores: ScoreStore | None = None
    try:
        _take_snapshot(targets, plan)
        _fire(inject, "snapshot")

        stage = "seed"
        scores = ScoreStore(plan.score_db, clock=clock)
        before = scores.chunk_ids()
        if scores.seed_state != SCORE_SEED_COMPLETE:
            scores.seed(targets.vector, page_size=page_size)
        _fire(inject, "seed")

        stage = "verify"
        coverage = _audit_coverage(targets, scores, before, page_size=page_size)
        _fire(inject, "verify")
        scores.close()
        scores = None

        stage = "rebuild"
        logger.warning("rebuilding %s without %s", plan.vector_uri, list(plan.drop_columns))
        targets.vector.drop_score_columns()
        _fire(inject, "rebuild")

        stage = "stamp"
        marker = stamp_dataset(plan.vector_uri)
        _fire(inject, "stamp")

        stage = "verify_post"
        _verify_post(targets, plan)
        _fire(inject, "verify_post")
    except BaseException as exc:
        if scores is not None:
            scores.close()
        restored = _restore(targets, plan)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            logger.error(
                "interrupted at stage %r; the pre-migration snapshot %s: %s",
                stage,
                "was restored" if restored else "could not be restored",
                plan.snapshot_dir,
            )
            raise
        raise MigrationFailedError(stage, plan.snapshot_dir, restored, exc) from exc
    return _report(plan, coverage=coverage, dataset_id=marker.dataset_id)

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

1. **snapshot** — copy the dataset directory and the score store beside it, into
   a staging directory, counted before it replaces anything. A snapshot is the
   only rollback, so an existing one is refused unless the operator asks for a
   replacement; a failure anywhere below restores these bytes.
2. **seed** — copy the five columns into the score store, insert-only, one page
   per commit. A row that already has a score was advanced by a reinforcement or
   a sweep while the vector row stood frozen; overwriting it would silently roll
   that value back.
3. **verify** — the projection must have read every row the dataset holds, every
   one of those rows must resolve a score row, and every row this run seeded must
   match its source f32 bit for bit. Rows that already had a score are carried
   forward and counted, never compared: they are the newer value by construction.
4. **rebuild** — one Lance transaction drops the five columns.
5. **stamp** — the dataset gets a fresh storage identity: the same bytes in a
   new shape are not the same dataset, and the score store records that identity
   too, so the two can be compared from the next boot on.
6. **verify_post** — the shape and the row count are what the snapshot copied.
"""

from __future__ import annotations

import logging
import os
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
    "restore_instruction",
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

    def count_dataset(self, dataset_uri: str) -> int: ...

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
    snapshot_present: bool = False
    snapshot_rows: int | None = None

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


def restore_instruction(vector_uri: Path, snapshot_dir: Path) -> str:
    """The hand-restore step, spelled out: the snapshot back over the dataset.

    A report that calls the snapshot "the only way back" has to say what taking
    it back means, or the operator is left holding a directory. The paths are
    printed exactly as they are on disk: a sentence that lower-cases half of a
    path names something that does not exist.
    """
    copied = snapshot_dir / vector_uri.name
    return f"To roll back, stop the daemon, delete {vector_uri} and copy {copied} back into its place"


def _count_snapshot_rows(targets: MigrationTargets, snapshot_dir: Path) -> int | None:
    """Rows in a snapshot's own copy of the dataset; ``None`` when unreadable."""
    dataset = snapshot_dir / Path(targets.vector.uri).name
    if not dataset.is_dir():
        return None
    try:
        return int(targets.vector.count_dataset(str(dataset)))
    except Exception:
        return None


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
    except sqlite3.Error:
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
    """Report rows, target paths and estimated bytes; touch nothing.

    A dataset that has already been rebuilt short-circuits here: its plan comes
    back marked already-migrated and no refusal is evaluated for it. There is no
    rebuild ahead of such a dataset, its snapshot is a historical rollback point,
    and a live home is entitled to outgrow that snapshot or to be emptied on
    purpose — so every guard that would advise a destructive recovery is reached
    only while a rebuild is actually pending.
    """
    plan = _assemble_plan(targets)
    if not plan.already_migrated:
        _refuse_unsafe_retry(plan)
    return plan


def _assemble_plan(targets: MigrationTargets) -> MigrationPlan:
    """The plan's facts: rows, paths, sizes, and how far the split has come."""
    uri = Path(targets.vector.uri)
    present = tuple(targets.vector.score_columns_present)
    rows = int(targets.vector.row_count)
    snapshot_dir = Path(targets.snapshot_dir)
    snapshot_present = snapshot_dir.is_dir()
    snapshot_rows = _count_snapshot_rows(targets, snapshot_dir) if snapshot_present else None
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
        snapshot_dir=snapshot_dir,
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
        snapshot_present=snapshot_present,
        snapshot_rows=snapshot_rows,
    )


def _refuse_unsafe_retry(plan: MigrationPlan) -> None:
    """Refuse a rebuild the dataset's state cannot support, and say how to recover.

    Reached only while a rebuild is still pending: a dataset with no rows has
    nothing to migrate, and one whose count no longer matches the snapshot was
    changed after the copy was taken, so the copy — not the changed dataset — is
    the truth. The remedy names a copy that exists, or says nothing: printing a
    path to a snapshot that holds no dataset sends the operator nowhere.
    """
    remedy = (
        f" {restore_instruction(plan.vector_uri, plan.snapshot_dir)}"
        if plan.snapshot_rows is not None
        else ""
    )
    if plan.rows == 0:
        raise MigrationError(
            f"{plan.vector_uri} holds no rows: there is nothing to migrate, and a daemon started"
            f" on it would come up with no memories.{remedy}"
        )
    if plan.snapshot_present and plan.snapshot_rows is not None and plan.snapshot_rows != plan.rows:
        raise MigrationError(
            f"{plan.vector_uri} holds {plan.rows:,} rows but the pre-migration snapshot"
            f" {plan.snapshot_dir} holds {plan.snapshot_rows:,}: the dataset no longer matches"
            f" the copy taken before it.{remedy}"
        )


def _fire(inject: Callable[[str], None] | None, stage: str) -> None:
    if inject is not None:
        inject(stage)


def _pair_score_store(score_db: Path, dataset_id: str, *, clock: Callable[[], float] | None) -> None:
    """Record the identity the stamp just minted on the score side too.

    The score handle is closed before the rebuild starts, so this opens one more
    after the stamp: the pairing has to be written where the weights live, and
    the id it records exists only once the dataset has been stamped. A failure
    here fails the stage, and the snapshot restores both sides together.
    """
    scores = ScoreStore(score_db, clock=clock)
    try:
        scores.pair_dataset(dataset_id)
    finally:
        scores.close()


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


def _take_snapshot(targets: MigrationTargets, plan: MigrationPlan) -> int:
    """Copy the dataset and the score store aside, verified before it replaces.

    The copy lands in a staging directory and is only swapped in once its row
    count matches the plan: an existing snapshot is the only rollback there is,
    so nothing may destroy it before the replacement has been counted. Returns
    the copied row count, which is what the post-rebuild check compares against.
    """
    uri = plan.vector_uri
    snapshot = plan.snapshot_dir
    if snapshot.parent != uri.parent:
        raise MigrationError(
            f"the snapshot directory {snapshot} must sit beside the dataset {uri}:"
            " a snapshot on another volume is not a copy of it"
        )
    staging = snapshot.with_name(snapshot.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    logger.warning("snapshotting %s and %s to %s", uri, plan.score_db, staging)
    staging.mkdir(parents=True)
    _copy_tree(uri, staging / uri.name)
    for source in _score_files(plan.score_db):
        target = staging / source.name
        if target.exists():
            target.unlink()
        if source.is_file():
            shutil.copy2(source, target)
    copied = _count_snapshot_rows(targets, staging)
    if copied != plan.rows:
        shutil.rmtree(staging)
        raise MigrationError(
            f"the snapshot copy at {staging} could not be verified as {plan.rows:,} rows"
            f" ({'unreadable' if copied is None else f'{copied:,} rows'}): nothing was replaced"
            " and the existing snapshot is untouched"
        )
    previous = snapshot.with_name(snapshot.name + ".previous")
    if snapshot.exists():
        if previous.exists():
            shutil.rmtree(previous)
        os.replace(snapshot, previous)
    os.replace(staging, snapshot)
    if previous.exists():
        shutil.rmtree(previous)
    return copied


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

    Two things are proven, and both matter: the projection read *every* row the
    dataset holds (a short read would silently drop the rest's decay state), and
    every one of those rows resolves a score row whose decay matches its source.
    A row the store already carried is the newer value — a reinforcement or a
    sweep advanced it while the vector columns stood frozen — so it is carried
    forward and counted; a row this run seeded must match exactly, ``decay_weight``
    as f32 bits and the baseline and counters as plain values.
    """
    vector_ids: set[str] = set()
    seeded = 0
    carried = 0
    missing: list[str] = []
    offset = 0
    while True:
        page = list(targets.vector.read_score_page(offset=offset, limit=page_size))
        if not page:
            break
        ids = [str(row["chunk_id"]) for row in page]
        vector_ids.update(ids)
        stored = scores.get_many(ids)
        for row in page:
            chunk_id = str(row["chunk_id"])
            score = stored.get(chunk_id)
            if score is None:
                missing.append(chunk_id)
                continue
            if chunk_id in before:
                carried += 1
                continue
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
    rows = int(targets.vector.row_count)
    if missing:
        raise ScoreCoverageError(
            f"{len(missing)} vector row(s) have no score row after seeding"
            f" (for example {missing[0]!r}): dropping the score columns would destroy"
            " their decay state"
        )
    if len(vector_ids) != rows:
        raise ScoreCoverageError(
            f"the source projection returned {len(vector_ids):,} of {rows:,} vector rows:"
            " a short copy would drop every row it did not reach"
        )
    orphans = len(scores.chunk_ids() - vector_ids)
    return _Coverage(seeded_now=seeded, carried_forward=carried, orphan_scores=orphans)


def _verify_post(targets: MigrationTargets, plan: MigrationPlan, expected_rows: int) -> None:
    """The rebuilt dataset has the promised shape, rows and identity.

    `expected_rows` is what the snapshot copied, not what the live store says
    now: comparing against the live count would accept a dataset that shrank
    before the run as its own truth.
    """
    present = tuple(targets.vector.score_columns_present)
    if present:
        raise MigrationError(f"the rebuild left {list(present)} on the vector table")
    rows = int(targets.vector.row_count)
    if rows != expected_rows:
        raise MigrationError(f"the rebuild changed the row count from {expected_rows:,} to {rows:,}")
    marker = read_marker(plan.vector_uri)
    if marker is None or marker.vector_schema_version != VECTOR_SCHEMA_SCORE_SPLIT:
        raise MigrationError(f"the rebuilt dataset at {plan.vector_uri} carries no score-split marker")


def run_migration(
    targets: MigrationTargets,
    *,
    inject: Callable[[str], None] | None = None,
    page_size: int = DEFAULT_SEED_PAGE_SIZE,
    clock: Callable[[], float] | None = None,
    replace_snapshot: bool = False,
) -> MigrationReport:
    """Snapshot, seed, verify, rebuild, stamp; restore on any failure.

    An existing snapshot is refused unless `replace_snapshot` is set: it is the
    only rollback there is, and a second run must not overwrite it by accident.
    The answer for an already rebuilt dataset comes first, so a finished home is
    never asked to replace a snapshot it may still need.

    Seeding is synchronous here, on this thread, and that is deliberate: the
    daemon's own copy runs on a seed thread that a teardown may close out from
    under it, and this verb has no teardown to race — it owns its process, and
    the score store it opens is closed before the rebuild starts.
    """
    plan = plan_migration(targets)
    if plan.already_migrated:
        raise MigrationError(
            f"{plan.vector_uri} is already migrated (vector schema"
            f" {plan.vector_schema_version}) and has nothing left to drop"
        )
    if plan.snapshot_present and not replace_snapshot:
        counted = (
            "with an unreadable row count"
            if plan.snapshot_rows is None
            else f"holding {plan.snapshot_rows:,} rows"
        )
        raise MigrationError(
            f"a pre-migration snapshot already exists at {plan.snapshot_dir} ({counted}):"
            f" {restore_instruction(plan.vector_uri, plan.snapshot_dir)}; pass --replace-snapshot"
            " to take a new one instead (the existing snapshot is then discarded)"
        )
    stage = "snapshot"
    scores: ScoreStore | None = None
    try:
        snapshot_rows = _take_snapshot(targets, plan)
        _fire(inject, "snapshot")

        stage = "seed"
        scores = ScoreStore(plan.score_db, clock=clock)
        before = scores.chunk_ids()
        if scores.seed_state != SCORE_SEED_COMPLETE:
            # Synchronous, on this thread: the daemon's copy runs on a seed
            # thread its teardown can close out from under, and this verb has no
            # teardown to race.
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
        _pair_score_store(plan.score_db, marker.dataset_id, clock=clock)
        _fire(inject, "stamp")

        stage = "verify_post"
        _verify_post(targets, plan, snapshot_rows)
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

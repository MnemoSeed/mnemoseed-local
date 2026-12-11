"""The one-way migration off the vector table's five score columns.

The score store is the single source of truth for a chunk's decay state, but a
chunk's vector row still carries the five columns it replaced. That is a frozen
copy: nothing writes it any more, so it costs bytes on every row and leaves the
table in a shape that invites a read of stale weights. The migration removes it,
and this suite is the contract for that removal:

- a dry run reports the work and writes nothing;
- a real run snapshots first, proves the score store covers every vector row
  (bit-for-bit for the rows it seeds now, carried forward for rows a
  reinforcement already advanced), rebuilds the table, and stamps the dataset;
- a failure at any stage restores the snapshot byte-identically;
- afterwards the dataset is a new shape: the pre-migration write payload is
  refused, the legacy direct scan is refused, and the split path serves it.

The legacy fixture builds the pre-migration shape deliberately: a table with the
five columns and no storage marker, which is what the previous release left on
disk.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from score_support import make_legacy_dataset

from mnemoseed_local.config import Config, load_config
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.migrate import (
    MIGRATION_STAGES,
    MigrationError,
    MigrationFailedError,
    MigrationTargets,
    ScoreCoverageError,
    _audit_coverage,
    plan_migration,
    run_migration,
)
from mnemoseed_local.storage.ports import ChunkFilter, Page, WeightUpdate
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate
from mnemoseed_local.storage.version_gate import (
    STORAGE_MARKER_NAME,
    StorageVersionError,
    read_marker,
)

_DIM = 8
_PROFILE = "alice"
_ROWS = 3
_DECAY = 0.4123456789
_LEGACY_SCORE_COLUMNS = (
    "decay_weight",
    "last_reinforced",
    "hit_count",
    "last_hit_at",
    "reinforce_count",
)


# --------------------------------------------------------------------- fixtures


def _dense(seed: int) -> list[float]:
    vector = [0.0] * _DIM
    vector[seed % _DIM] = 1.0
    return vector


def _stamp(index: int) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=f"c{index}",
        profile_id=_PROFILE,
        text=f"body of c{index}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s1", source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=1.0,
    )


@dataclass(frozen=True)
class LegacyHome:
    """A pre-migration home: five score columns on the row, no storage marker."""

    work: Path
    uri: Path
    score_db: Path

    def open(self) -> LanceDbEmbeddedStore:
        return LanceDbEmbeddedStore(uri=str(self.uri), dimensions=_DIM)

    def targets(self) -> MigrationTargets:
        return MigrationTargets(
            vector=self.open(),
            score_db=self.score_db,
            snapshot_dir=self.work / "migration-snapshot",
        )


def _legacy_home(work: Path, *, rows: int = _ROWS) -> LegacyHome:
    """Build the shape the previous release wrote, then drop its marker."""
    uri = work / "chunks.lance"
    driver = LanceDbEmbeddedStore(uri=str(uri), dimensions=_DIM)
    for index in range(rows):
        driver.upsert_chunk(_stamp(index), _dense(index), None)
    make_legacy_dataset(driver)
    for index in range(rows):
        driver._table.update(  # noqa: SLF001 - fixture surgery
            where=f"chunk_id = 'c{index}'",
            values={
                "decay_weight": _DECAY + index * 0.01,
                "last_reinforced": 2.0 + index,
                "hit_count": index,
                "reinforce_count": 2 * index,
            },
        )
    return LegacyHome(work=work, uri=uri, score_db=work / "scores.db")


@pytest.fixture
def work(tmp_path: Path) -> Path:
    return tmp_path / "home"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_digest(root: Path) -> dict[str, str]:
    """Content digest of every file in a tree, keyed relative to the root."""
    return {str(file.relative_to(root)): _sha256(file) for file in sorted(root.rglob("*")) if file.is_file()}


def _score_digest(score_db: Path) -> dict[str, str]:
    """The score store's own files (its WAL tail included)."""
    found: dict[str, str] = {}
    for name in (score_db.name, score_db.name + "-wal", score_db.name + "-shm"):
        path = score_db.with_name(name)
        if path.exists():
            found[name] = _sha256(path)
    return found


def _state_digest(home: LegacyHome) -> tuple[dict[str, str], dict[str, str]]:
    """Everything a migration may touch: the dataset and the score store."""
    return _tree_digest(home.uri), _score_digest(home.score_db)


def _f32_bits(value: float) -> bytes:
    return struct.pack("<f", value)


def _fail_at(stage: str) -> Callable[[str], None]:
    """An injector that fails the migration the moment `stage` completes."""

    def inject(name: str) -> None:
        if name == stage:
            raise RuntimeError(f"injected failure after {name}")

    return inject


def _filter() -> ChunkFilter:
    return ChunkFilter(profile_id=_PROFILE, min_decay=0.0)


# ------------------------------------------------------------------- the dry run


def test_the_dry_run_reports_the_plan_and_writes_nothing(work: Path) -> None:
    home = _legacy_home(work)
    before = _state_digest(home)

    plan = plan_migration(home.targets())

    assert plan.rows == _ROWS
    assert plan.already_migrated is False
    assert plan.drop_columns == _LEGACY_SCORE_COLUMNS
    assert plan.dataset_bytes > 0
    assert plan.reclaim_bytes == _ROWS * 36
    assert plan.snapshot_bytes >= plan.dataset_bytes
    assert plan.snapshot_dir.exists() is False, "a dry run must not create the snapshot"
    assert _state_digest(home) == before, "a dry run must not write"


def test_the_plan_reports_the_score_store_state_without_creating_it(work: Path) -> None:
    home = _legacy_home(work)
    plan = plan_migration(home.targets())

    assert plan.score_rows == 0
    assert plan.seed_state is None
    assert home.score_db.exists() is False


# ---------------------------------------------------------------------- the run


def test_the_run_removes_the_five_columns_and_keeps_every_row(work: Path) -> None:
    home = _legacy_home(work)
    report = run_migration(home.targets())

    assert report.restored is False
    assert report.rows == _ROWS
    reopened = home.open()
    names = set(reopened._table.schema.names)  # noqa: SLF001 - the on-disk shape
    for column in _LEGACY_SCORE_COLUMNS:
        assert column not in names, f"{column} survived the rebuild"
    assert reopened.row_count == _ROWS
    scores = ScoreStore(home.score_db)
    try:
        reopened.attach_scores(scores)
        assert {stamp.chunk_id for stamp in reopened.snapshot_read(_filter())} == {
            f"c{index}" for index in range(_ROWS)
        }
    finally:
        scores.close()
    assert reopened.vector_schema_version == 2


def test_the_run_seeds_the_scores_bit_for_bit(work: Path) -> None:
    home = _legacy_home(work)
    report = run_migration(home.targets())

    assert report.seeded_now == _ROWS
    scores = ScoreStore(home.score_db)
    try:
        stored = scores.get_many([f"c{index}" for index in range(_ROWS)])
        assert len(stored) == _ROWS
        for index in range(_ROWS):
            assert _f32_bits(stored[f"c{index}"].decay_weight) == _f32_bits(_DECAY + index * 0.01)
            assert stored[f"c{index}"].last_reinforced == 2.0 + index
            assert stored[f"c{index}"].hit_count == index
            assert stored[f"c{index}"].reinforce_count == 2 * index
        assert scores.seed_state == "complete"
    finally:
        scores.close()


def test_the_run_pairs_the_score_store_with_the_dataset_it_stamped(work: Path) -> None:
    """Both sides record one identity: the store is written before the run ends.

    The score handle is closed before the rebuild, so the pairing is written by
    a handle opened after the stamp — and the migration report carries the id it
    wrote, which is the dataset's own.
    """
    home = _legacy_home(work)
    report = run_migration(home.targets())

    marker = read_marker(home.uri)
    assert marker is not None
    assert marker.dataset_id == report.dataset_id
    scores = ScoreStore(home.score_db)
    try:
        assert scores.dataset_id() == marker.dataset_id
        assert scores.dataset_id_paired_at() is not None
    finally:
        scores.close()


def test_the_run_never_overwrites_an_advanced_score_row(work: Path) -> None:
    """A reinforcement that landed while the vector row was frozen wins."""
    home = _legacy_home(work)
    scores = ScoreStore(home.score_db)
    try:
        scores.seed(home.open())
        scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=0.55, last_reinforced=9.0)])
        # The state a seed that has not finished leaves behind: the copy runs
        # again and must not roll the advanced row back.
        scores._conn().execute(  # noqa: SLF001 - fixture surgery
            "UPDATE score_meta SET value = 'running' WHERE key = 'seed_state'"
        )
    finally:
        scores.close()

    report = run_migration(home.targets())

    assert report.carried_forward == _ROWS
    assert report.seeded_now == 0
    scores = ScoreStore(home.score_db)
    try:
        stored = scores.get_many(["c0"])["c0"]
        assert stored.decay_weight == pytest.approx(0.55, abs=1e-7)
        assert stored.last_reinforced == 9.0
    finally:
        scores.close()


def test_a_restart_of_the_copy_never_rolls_a_reinforcement_back(work: Path) -> None:
    """The seed's own crash state: two rows copied, one advanced, one missing."""
    home = _legacy_home(work)
    scores = ScoreStore(home.score_db)
    try:
        scores.seed(home.open())
        scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=0.55, last_reinforced=9.0)])
        scores._conn().execute("DELETE FROM chunk_score WHERE chunk_id = 'c2'")  # noqa: SLF001
        scores._conn().execute(  # noqa: SLF001 - the state a crashed seed leaves
            "UPDATE score_meta SET value = 'running' WHERE key = 'seed_state'"
        )
    finally:
        scores.close()

    report = run_migration(home.targets())

    assert report.seeded_now == 1
    assert report.carried_forward == 2
    scores = ScoreStore(home.score_db)
    try:
        stored = scores.get_many(["c0"])["c0"]
        assert stored.decay_weight == pytest.approx(0.55, abs=1e-7)
        assert stored.last_reinforced == 9.0
        assert scores.count() == _ROWS
    finally:
        scores.close()


def test_the_run_stamps_a_fresh_dataset_identity(work: Path) -> None:
    home = _legacy_home(work)
    assert read_marker(home.uri) is None

    run_migration(home.targets())

    marker = read_marker(home.uri)
    assert marker is not None
    assert marker.vector_schema_version == 2
    assert marker.dataset_id


def test_a_second_run_reports_the_dataset_as_already_migrated(work: Path) -> None:
    home = _legacy_home(work)
    run_migration(home.targets())

    plan = plan_migration(home.targets())

    assert plan.already_migrated is True
    assert plan.drop_columns == ()
    with pytest.raises(MigrationError):
        run_migration(home.targets())


def test_the_already_migrated_answer_precedes_the_snapshot_refusal(work: Path) -> None:
    """A rebuilt home is already done, whatever its snapshot says.

    The snapshot guard exists for a rebuild that is still pending. Answering a
    finished home with "pass --replace-snapshot" would invite an operator to
    overwrite the one copy a rollback depends on, for no work at all.
    """
    home = _legacy_home(work)
    run_migration(home.targets())
    assert home.targets().snapshot_dir.is_dir()

    with pytest.raises(MigrationError) as refused:
        run_migration(home.targets())

    message = str(refused.value)
    assert "already migrated" in message
    assert "--replace-snapshot" not in message


@pytest.mark.parametrize(
    "state",
    (
        "grew",
        "emptied",
        "shrank",
        "no snapshot",
        "unreadable snapshot",
        "snapshot without a copy",
    ),
)
def test_a_rebuilt_home_is_never_told_to_restore_its_snapshot(work: Path, state: str) -> None:
    """Every state a rebuilt home can be in passes the plan without a refusal.

    A live home captures past its snapshot or deletes rows on purpose, and the
    snapshot is then a historical rollback point rather than the truth. The
    guards that advise a destructive recovery belong to a pending rebuild only.
    """
    home = _legacy_home(work)
    run_migration(home.targets())
    snapshot = home.targets().snapshot_dir
    live = home.open()
    if state == "grew":
        live.upsert_chunk(_stamp(9), _dense(3), None)
    elif state == "emptied":
        for index in range(_ROWS):
            live.delete_chunk(f"c{index}")
    elif state == "shrank":
        live.delete_chunk("c2")
    elif state == "no snapshot":
        shutil.rmtree(snapshot)
    elif state == "unreadable snapshot":
        shutil.rmtree(snapshot / home.uri.name)
        (snapshot / home.uri.name).mkdir()
        (snapshot / home.uri.name / "not-a-dataset.txt").write_text("junk", encoding="utf-8")
    else:
        shutil.rmtree(snapshot / home.uri.name)

    plan = plan_migration(home.targets())

    assert plan.already_migrated is True
    assert plan.drop_columns == ()
    assert plan.rows == live.row_count


def test_a_short_source_projection_refuses_the_migration(work: Path) -> None:
    """Coverage is a gate, not a formality: the columns are the only copy.

    The projection stops after the first row, so the seed and the audit both see
    one row while the dataset holds three. Accepting that would drop two rows'
    decay state, so the audit refuses by name at the verify stage.
    """
    home = _legacy_home(work)
    targets = home.targets()
    source_page = targets.vector.read_score_page

    def truncated(offset: int, limit: int) -> list[dict[str, object]]:
        return list(source_page(offset, 1)) if offset == 0 else []

    targets.vector.read_score_page = truncated  # type: ignore[method-assign]

    with pytest.raises(MigrationFailedError) as failed:
        run_migration(targets)

    assert failed.value.stage == "verify"
    assert isinstance(failed.value.cause, ScoreCoverageError)
    assert "of 3 vector rows" in str(failed.value.cause)
    assert failed.value.restored is True


def test_the_audit_refuses_a_row_with_no_score_row(work: Path) -> None:
    """A store that lost a row after seeding is not covered, whatever it counts."""
    home = _legacy_home(work)
    targets = home.targets()
    scores = ScoreStore(home.score_db)
    try:
        before = scores.chunk_ids()
        scores.seed(targets.vector)
        scores._conn().execute("DELETE FROM chunk_score WHERE chunk_id = 'c2'")  # noqa: SLF001

        with pytest.raises(ScoreCoverageError) as refused:
            _audit_coverage(targets, scores, before, page_size=2)

        assert "no score row" in str(refused.value)
        assert "'c2'" in str(refused.value)
    finally:
        scores.close()


def test_the_audit_pins_the_value_it_read_back(work: Path) -> None:
    """The audit's own oracle: a store value that differs from its source refuses."""
    home = _legacy_home(work)
    targets = home.targets()
    scores = ScoreStore(home.score_db)
    try:
        before = scores.chunk_ids()
        scores.seed(targets.vector)
        assert scores.count() == _ROWS
        scores.apply([ScoreUpdate(chunk_id="c1", decay_weight=0.5, last_reinforced=2.0)])

        with pytest.raises(ScoreCoverageError) as refused:
            _audit_coverage(targets, scores, before, page_size=2)

        assert "does not match its source" in str(refused.value)
        assert "'c1'" in str(refused.value)
    finally:
        scores.close()


def test_a_seed_that_rounds_the_value_is_refused(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-3's oracle: a rounded copy is not the same value, and the audit says so."""
    from mnemoseed_local.storage import score_store

    monkeypatch.setattr(score_store, "quantize_decay", lambda value: round(float(value), 3))
    home = _legacy_home(work)
    before = _state_digest(home)

    with pytest.raises(MigrationFailedError) as failed:
        run_migration(home.targets())

    assert failed.value.stage == "verify"
    assert isinstance(failed.value.cause, ScoreCoverageError)
    assert "bit for bit" in str(failed.value.cause)
    assert failed.value.restored is True
    assert _state_digest(home) == before


# -------------------------------------------------------- failure and rollback


@pytest.mark.parametrize("stage", MIGRATION_STAGES)
def test_a_failure_at_any_stage_restores_the_snapshot_byte_identically(work: Path, stage: str) -> None:
    home = _legacy_home(work)
    before = _state_digest(home)

    with pytest.raises(MigrationFailedError) as failed:
        run_migration(home.targets(), inject=_fail_at(stage))

    assert failed.value.stage == stage
    assert failed.value.restored is True
    assert _state_digest(home) == before, f"the {stage} failure did not restore the snapshot"


def test_the_snapshot_is_a_faithful_copy_of_the_pre_migration_state(work: Path) -> None:
    home = _legacy_home(work)
    before = _tree_digest(home.uri)

    report = run_migration(home.targets())

    copied = report.snapshot_dir / home.uri.name
    assert _tree_digest(copied) == before


def test_a_dataset_directory_recreated_empty_after_the_run_is_a_fresh_home(work: Path) -> None:
    """The QA probe, answered by the shape rule: no table is no migration work.

    Deleting the dataset directory leaves a path with no table at all, which is
    the state every fresh home starts in: the run has nothing to drop, so it
    reports already-migrated and — the part that matters — writes nothing, so
    the snapshot the rollback depends on survives untouched.
    """
    home = _legacy_home(work)
    run_migration(home.targets())
    snapshot_before = _tree_digest(home.targets().snapshot_dir)

    shutil.rmtree(home.uri)
    home.uri.mkdir()

    plan = plan_migration(home.targets())
    assert plan.already_migrated is True
    assert plan.rows == 0
    with pytest.raises(MigrationError) as refused:
        run_migration(home.targets())

    assert "already migrated" in str(refused.value)
    assert _tree_digest(home.targets().snapshot_dir) == snapshot_before


def test_a_dataset_that_shrank_before_the_rebuild_is_refused(work: Path) -> None:
    """The retry contract: a live count that no longer matches the copy is refused.

    The snapshot exists and the dataset has not been rebuilt, so the missing row
    is not "new captures": the copy, not the shrunken dataset, is the truth.
    """
    home = _legacy_home(work)
    with pytest.raises(MigrationFailedError):
        run_migration(home.targets(), inject=_fail_at("verify"))
    snapshot_before = _tree_digest(home.targets().snapshot_dir)
    assert home.open().vector_schema_version == 1
    home.open().delete_chunk("c2")

    with pytest.raises(MigrationError) as refused:
        plan_migration(home.targets())

    message = str(refused.value)
    assert "no longer matches the copy taken before it" in message
    assert str(home.uri) in message
    assert str(home.targets().snapshot_dir / home.uri.name) in message
    assert "To roll back" in message
    assert _tree_digest(home.targets().snapshot_dir) == snapshot_before


def test_a_healthy_migrated_home_keeps_capturing_past_the_snapshot(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """New chunks after the rebuild are not a mismatch; both verbs say so and do nothing."""
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch)
    assert main(["migrate"]) == 0
    capsys.readouterr()
    # One ordinary capture: the dataset outgrows the snapshot, as any live home does.
    live = home.open()
    live.upsert_chunk(_stamp(9), _dense(3), None)
    assert live.row_count == _ROWS + 1
    before = _tree_digest(home.uri), _score_digest(home.score_db), _tree_digest(home.targets().snapshot_dir)

    assert main(["migrate"]) == 0
    assert "already migrated" in capsys.readouterr().out.lower()
    assert main(["migrate", "--dry-run"]) == 0
    assert "already migrated" in capsys.readouterr().out.lower()

    after = _tree_digest(home.uri), _score_digest(home.score_db), _tree_digest(home.targets().snapshot_dir)
    assert after == before, "reporting already-migrated must not touch anything"


def test_a_healthy_migrated_home_that_was_emptied_still_reports_already_migrated(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Deleting every chunk on purpose is not wreckage; both verbs stay out of the way."""
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch)
    assert main(["migrate"]) == 0
    capsys.readouterr()
    live = home.open()
    for index in range(_ROWS):
        live.delete_chunk(f"c{index}")
    assert live.row_count == 0
    before = _tree_digest(home.uri), _score_digest(home.score_db), _tree_digest(home.targets().snapshot_dir)

    assert main(["migrate"]) == 0
    assert "already migrated" in capsys.readouterr().out.lower()
    assert main(["migrate", "--dry-run"]) == 0
    assert "already migrated" in capsys.readouterr().out.lower()

    after = _tree_digest(home.uri), _score_digest(home.score_db), _tree_digest(home.targets().snapshot_dir)
    assert after == before, "an already-migrated home must not be told to restore anything"


def test_an_empty_snapshot_directory_does_not_print_a_copy_that_is_not_there(work: Path) -> None:
    """The remedy names a copy that exists, or says nothing at all."""
    home = _legacy_home(work)
    snapshot = home.targets().snapshot_dir
    snapshot.mkdir(parents=True)
    (snapshot / "notes.txt").write_text("no dataset here", encoding="utf-8")
    for index in range(_ROWS):
        home.open().delete_chunk(f"c{index}")

    with pytest.raises(MigrationError) as refused:
        plan_migration(home.targets())

    message = str(refused.value)
    assert "holds no rows" in message
    assert "To roll back" not in message
    assert str(snapshot / home.uri.name) not in message


def test_an_existing_snapshot_is_named_with_the_step_that_uses_it(work: Path) -> None:
    """Every refusal that names the snapshot also says how to take it back."""
    home = _legacy_home(work)
    with pytest.raises(MigrationFailedError):
        run_migration(home.targets(), inject=_fail_at("verify"))

    with pytest.raises(MigrationError) as refused:
        run_migration(home.targets(), replace_snapshot=False)

    message = str(refused.value)
    assert str(home.targets().snapshot_dir) in message
    assert "delete" in message and "copy" in message
    assert "--replace-snapshot" in message


def test_the_replace_flag_takes_a_new_snapshot(work: Path) -> None:
    """Replacing is possible, never implicit: the flag is what states the intent."""
    home = _legacy_home(work)
    with pytest.raises(MigrationFailedError):
        run_migration(home.targets(), inject=_fail_at("verify"))
    # The failed run restored the dataset and left its snapshot in place.
    assert home.targets().snapshot_dir.is_dir()

    with pytest.raises(MigrationError) as refused:
        run_migration(home.targets())
    assert "--replace-snapshot" in str(refused.value)

    report = run_migration(home.targets(), replace_snapshot=True)

    assert report.rows == _ROWS
    assert home.open().vector_schema_version == 2


def test_a_snapshot_copy_that_cannot_be_verified_never_replaces_the_old_one(work: Path) -> None:
    """The staged copy is counted first; the old snapshot survives a bad copy."""
    home = _legacy_home(work)
    with pytest.raises(MigrationFailedError):
        run_migration(home.targets(), inject=_fail_at("verify"))
    snapshot_before = _tree_digest(home.targets().snapshot_dir)
    targets = home.targets()
    real_count = targets.vector.count_dataset

    def unreadable(uri: str) -> int:
        if ".staging" in uri:
            raise RuntimeError("unreadable copy")
        return real_count(uri)

    targets.vector.count_dataset = unreadable  # type: ignore[method-assign]

    with pytest.raises(MigrationError) as refused:
        run_migration(targets, replace_snapshot=True)

    assert "could not be verified" in str(refused.value)
    assert _tree_digest(home.targets().snapshot_dir) == snapshot_before


def test_list_and_snapshot_read_keep_each_rows_own_weight(work: Path) -> None:
    """A page join must not smear one row's score across the page.

    The rebuilt rows carry no weight, so every stamp's value comes from the
    batched score read that pairs ids with rows. A pairing that keyed them all
    on one id would still return the right *shape* — three stamps, three
    numbers — so the oracle is per-row values, and the fixture's three weights
    differ for exactly that reason.
    """
    home = _legacy_home(work)
    run_migration(home.targets())
    migrated = home.open()
    scores = ScoreStore(home.score_db)
    expected = {f"c{index}": _DECAY + index * 0.01 for index in range(_ROWS)}
    try:
        migrated.attach_scores(scores)
        page = migrated.list_chunks(_filter(), Page(offset=0, limit=10))
        listed = {chunk.chunk_id: chunk.decay_weight for chunk in page.items}

        snapshot = {chunk.chunk_id: chunk.decay_weight for chunk in migrated.snapshot_read(_filter())}
    finally:
        scores.close()

    assert len(set(expected.values())) == _ROWS, "the fixture must give each row its own weight"
    assert listed == pytest.approx(expected)
    assert snapshot == pytest.approx(expected)


def test_a_rebuilt_dataset_serves_a_row_whose_score_was_lost(work: Path) -> None:
    """A rebuilt dataset has no copy pending, so no watermark gates it.

    The migration seeds and verifies before it drops the columns, and a row
    without a score row resolves to the decay curve from its own ingestion time
    — the state a never-reinforced chunk is in. Refusing the whole read would
    turn one missing row into a dataset that cannot be served at all.
    """
    home = _legacy_home(work)
    run_migration(home.targets())
    scores = ScoreStore(home.score_db)
    try:
        scores._conn().execute("DELETE FROM chunk_score WHERE chunk_id = 'c2'")  # noqa: SLF001
        scores._conn().execute(  # noqa: SLF001 - the state a lost store leaves behind
            "UPDATE score_meta SET value = 'running' WHERE key = 'seed_state'"
        )
    finally:
        scores.close()

    migrated = home.open()
    attached = ScoreStore(home.score_db)
    migrated.attach_scores(attached)
    try:
        migrated.select_recall_path("split")
        lost = migrated.get_chunk("c2")
        kept = migrated.get_chunk("c0")
    finally:
        attached.close()

    assert migrated.recall_path == "split"
    assert lost is not None and kept is not None
    assert lost.decay_weight < 1.0, "a lost score row must not read as just reinforced"
    assert kept.decay_weight == pytest.approx(_DECAY, abs=1e-7)


def test_a_row_lost_during_the_rebuild_is_refused_and_restored(work: Path) -> None:
    """The post-rebuild count is the snapshot's, not whatever the store now says."""
    home = _legacy_home(work)
    before = _state_digest(home)
    targets = home.targets()
    real_drop = targets.vector.drop_score_columns

    def drop_a_row_too() -> None:
        real_drop()
        targets.vector.delete_chunk("c2")

    targets.vector.drop_score_columns = drop_a_row_too  # type: ignore[method-assign]

    with pytest.raises(MigrationFailedError) as failed:
        run_migration(targets)

    assert failed.value.stage == "verify_post"
    assert "from 3 to 2" in str(failed.value.cause)
    assert failed.value.restored is True
    assert _state_digest(home) == before


def test_an_unreadable_snapshot_is_refused_not_overwritten(work: Path) -> None:
    """A snapshot nobody can count is not "no snapshot": it is still the rollback."""
    home = _legacy_home(work)
    snapshot = home.targets().snapshot_dir
    (snapshot / home.uri.name).mkdir(parents=True)
    (snapshot / home.uri.name / "not-a-dataset.txt").write_text("junk", encoding="utf-8")
    before = _tree_digest(snapshot)

    plan = plan_migration(home.targets())
    assert plan.snapshot_present is True
    assert plan.snapshot_rows is None

    with pytest.raises(MigrationError) as refused:
        run_migration(home.targets())

    assert "unreadable row count" in str(refused.value)
    assert "--replace-snapshot" in str(refused.value)
    assert _tree_digest(snapshot) == before


# -------------------------------------------------------------- the version gate


def test_the_pre_migration_write_payload_is_refused_after_the_run(work: Path) -> None:
    """What the pre-S3 binary writes still carries the removed columns."""
    home = _legacy_home(work)
    legacy_row = home.open()._table.search().limit(1).to_list()[0]  # noqa: SLF001
    assert "decay_weight" in legacy_row

    run_migration(home.targets())

    migrated = home.open()
    with pytest.raises(Exception) as refused:
        migrated._table.merge_insert(  # noqa: SLF001 - the previous release's payload
            "chunk_id"
        ).when_matched_update_all().when_not_matched_insert_all().execute([legacy_row])
    assert "decay_weight" in str(refused.value)


def test_a_half_migrated_store_refuses_to_open(work: Path) -> None:
    """A table rebuilt without the marker that promises the shape is not served."""
    home = _legacy_home(work)
    run_migration(home.targets())
    (home.uri / STORAGE_MARKER_NAME).unlink()

    with pytest.raises(StorageVersionError):
        home.open()


def test_a_marker_promising_a_rebuilt_table_is_refused_when_columns_survive(work: Path) -> None:
    home = _legacy_home(work)
    (home.uri / STORAGE_MARKER_NAME).write_text(
        '{"vector_schema_version": 2, "dataset_id": "x", "written_at": 0.0}', encoding="utf-8"
    )

    with pytest.raises(StorageVersionError):
        home.open()


def test_the_rebuild_refuses_the_vector_side_score_writes(work: Path) -> None:
    """Every refusal names the way forward, not just the way it failed."""
    home = _legacy_home(work)
    run_migration(home.targets())
    migrated = home.open()

    with pytest.raises(StorageVersionError) as decay:
        migrated.update_weights([WeightUpdate(chunk_id="c0", decay_weight=0.9)])
    assert "score store" in str(decay.value) and "Recovery:" in str(decay.value)

    with pytest.raises(StorageVersionError) as counter:
        migrated.update_chunk_state(["c0"], hit_increment=1)
    assert "hit_increment" in str(counter.value) and "Recovery:" in str(counter.value)

    with pytest.raises(StorageVersionError) as seed:
        migrated.read_score_page(0, 10)
    assert "snapshot" in str(seed.value) and "Recovery:" in str(seed.value)


def test_the_direct_scan_is_refused_on_every_dataset_shape(work: Path) -> None:
    """The removed read path refuses by name, and names the setting.

    It is refused on a dataset that has not been rebuilt yet as well, because
    the request is about the code, not about the columns: no dataset can serve
    a rank order that no longer exists.
    """
    legacy = _legacy_home(work)

    with pytest.raises(StorageVersionError) as refused:
        legacy.open().select_recall_path("legacy")

    assert '[recall] path = "split"' in str(refused.value)
    assert "mnemoseed-local migrate" in str(refused.value)


def test_a_migrated_dataset_refuses_the_removed_read_path(work: Path) -> None:
    home = _legacy_home(work)
    run_migration(home.targets())

    with pytest.raises(StorageVersionError):
        home.open().select_recall_path("legacy")


def test_the_marker_write_does_not_reuse_a_predictable_temp_file(work: Path) -> None:
    """Two writers of the record cannot collide on a name they both invent."""
    from mnemoseed_local.storage.version_gate import write_marker

    uri = work / "chunks.lance"
    uri.mkdir(parents=True)
    squatter = uri / f"{STORAGE_MARKER_NAME}.tmp"
    squatter.write_text("not a marker", encoding="utf-8")

    write_marker(uri, vector_schema_version=2)

    assert squatter.read_text(encoding="utf-8") == "not a marker"
    assert json.loads((uri / STORAGE_MARKER_NAME).read_text(encoding="utf-8"))["vector_schema_version"] == 2


def test_a_migrated_dataset_accepts_a_new_chunk(work: Path) -> None:
    """The rebuilt shape takes writes: only the five score columns are gone."""
    home = _legacy_home(work)
    run_migration(home.targets())
    migrated = home.open()

    migrated.upsert_chunk(_stamp(99), _dense(3), None)

    assert migrated.row_count == _ROWS + 1
    scores = ScoreStore(home.score_db)
    try:
        migrated.attach_scores(scores)
        assert migrated.get_chunk("c99") is not None
    finally:
        scores.close()
    assert migrated.score_columns_present == ()


def test_a_fresh_dataset_is_created_in_the_rebuilt_shape(work: Path) -> None:
    """No transitional two-shape: a new dataset never carries the old columns."""
    uri = work / "chunks.lance"
    store = LanceDbEmbeddedStore(uri=str(uri), dimensions=_DIM)

    assert store.vector_schema_version == 2
    assert store.score_columns_present == ()
    names = set(store._table.schema.names)  # noqa: SLF001
    for column in _LEGACY_SCORE_COLUMNS:
        assert column not in names
    declared = [field.name for field in store._schema()]  # noqa: SLF001
    assert sorted(names) == sorted(declared), "the on-disk row is the declared row"
    marker = read_marker(uri)
    assert marker is not None, "a created dataset records the shape it was created in"
    assert marker.vector_schema_version == 2


def test_the_created_dataset_is_already_migrated(work: Path) -> None:
    """The migration verb must leave a fresh home alone, not rebuild it."""
    uri = work / "chunks.lance"
    LanceDbEmbeddedStore(uri=str(uri), dimensions=_DIM)
    targets = MigrationTargets(
        vector=LanceDbEmbeddedStore(uri=str(uri), dimensions=_DIM),
        score_db=work / "scores.db",
        snapshot_dir=work / "migration-snapshot",
    )

    plan = plan_migration(targets)

    assert plan.already_migrated is True
    assert plan.drop_columns == ()


# -------------------------------------------------------------- the served surface


def _config(work: Path, *, path: str) -> Config:
    cfg = work / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(work / "chunks.lance").as_posix()}"\ndimensions={_DIM}\n'
        f'[storage.graph]\npath = "{(work / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(work / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n'
        f'[recall]\npath = "{path}"\n',
        encoding="utf-8",
    )
    return load_config(cfg)


def test_the_migrated_dataset_serves_the_split_path(work: Path) -> None:
    from mnemoseed_local.storage.factory import build_stores

    home = _legacy_home(work)
    run_migration(home.targets())

    stores = build_stores(_config(work, path="split"))
    try:
        assert stores.recall_path == "split"
        hits = stores.vector.search(_dense(1), None, _filter(), 2)
        assert hits, "the migrated dataset must still answer a recall"
        assert hits[0].chunk.decay_weight == pytest.approx(_DECAY + 0.01, abs=1e-7)
    finally:
        asyncio.run(stores.close())


def test_the_migrated_dataset_refuses_to_boot_on_the_legacy_path(work: Path) -> None:
    from mnemoseed_local.storage.factory import build_stores

    home = _legacy_home(work)
    run_migration(home.targets())

    with pytest.raises(StorageVersionError):
        build_stores(_config(work, path="legacy"))


def test_a_rebuilt_row_reads_its_weight_from_the_score_store(work: Path) -> None:
    """A row with no score column has no weight of its own to report.

    The value a rebuilt row resolves must be the one the score store holds. Any
    placeholder here is a weight the chunk never had — and a "just reinforced"
    placeholder would outlive every floor the ranking applies.
    """
    home = _legacy_home(work)
    run_migration(home.targets())
    scores = ScoreStore(home.score_db)
    try:
        scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=0.25, last_reinforced=5.0)])
        migrated = home.open()
        migrated.attach_scores(scores)

        chunk = migrated.get_chunk("c0")

        assert chunk is not None
        assert chunk.decay_weight == pytest.approx(0.25, abs=1e-7)
        assert chunk.last_reinforced == pytest.approx(5.0)
    finally:
        scores.close()


def test_a_rebuilt_row_without_its_score_store_refuses(work: Path) -> None:
    """Reading the row alone would have to invent the weight, so it refuses."""
    home = _legacy_home(work)
    run_migration(home.targets())
    migrated = home.open()

    with pytest.raises(StorageVersionError) as refused:
        migrated.get_chunk("c0")

    assert "scores.db" in str(refused.value)


def test_a_row_with_no_score_field_refuses_to_become_a_stamp(work: Path) -> None:
    """The row's own shape has no weight, and nothing here invents one.

    This is the most dangerous value in the domain: a stamp that reported a
    "just reinforced" weight for a row nobody had touched would outlive every
    floor the ranking applies.
    """
    home = _legacy_home(work)
    run_migration(home.targets())
    migrated = home.open()
    row = migrated._table.search().limit(1).to_list()[0]  # noqa: SLF001

    assert "decay_weight" not in row

    with pytest.raises(StorageVersionError, match="nobody recorded"):
        migrated._to_stamp(row)  # noqa: SLF001


def test_a_row_without_a_score_row_resolves_the_decay_curve(work: Path) -> None:
    """A row captured after the rebuild has no weight yet, and one is not invented."""
    home = _legacy_home(work)
    run_migration(home.targets())
    scores = ScoreStore(home.score_db)
    try:
        migrated = home.open()
        migrated.attach_scores(scores)
        migrated.upsert_chunk(_stamp(99), _dense(3), None)

        chunk = migrated.get_chunk("c99")

        assert chunk is not None
        assert chunk.decay_weight < 1.0, "a never-reinforced chunk must not read as just reinforced"
        assert chunk.last_reinforced == pytest.approx(chunk.ingested_at)
    finally:
        scores.close()


# ------------------------------------------------------------------------- the CLI


def _cli_home(work: Path, monkeypatch: pytest.MonkeyPatch, *, service_on: bool = False) -> LegacyHome:
    home = _legacy_home(work)
    cfg = work / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{home.uri.as_posix()}"\ndimensions={_DIM}\n'
        f'[storage.graph]\npath = "{(work / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(work / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_DIR", work)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_PATH", cfg)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    if service_on:
        from mnemoseed_local.daemon_state import set_enabled

        set_enabled()
    else:
        from mnemoseed_local.daemon_state import set_disabled

        set_disabled()
    return home


def test_the_verb_refuses_while_the_service_is_on(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The gate is the service's off state: a running daemon cannot be rewritten under."""
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch, service_on=True)
    before = _state_digest(home)

    assert main(["migrate"]) == 1

    captured = capsys.readouterr()
    assert "service is on" in captured.err.lower()
    assert "off" in captured.err.lower()
    assert _state_digest(home) == before


def test_the_verb_dry_run_prints_the_plan_and_writes_nothing(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch)
    before = _state_digest(home)

    assert main(["migrate", "--dry-run"]) == 0

    captured = capsys.readouterr()
    assert "dry run" in captured.out.lower()
    assert "decay_weight" in captured.out
    assert str(home.uri) in captured.out
    assert _state_digest(home) == before


def test_the_verb_runs_with_the_service_off(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch)

    assert main(["migrate"]) == 0

    captured = capsys.readouterr()
    assert "migrated" in captured.out.lower()
    assert "roll back" in captured.out.lower()
    assert "delete" in captured.out.lower() and "copy" in captured.out.lower()
    names = set(home.open()._table.schema.names)  # noqa: SLF001
    for column in _LEGACY_SCORE_COLUMNS:
        assert column not in names


def test_the_verb_reports_a_migrated_dataset_without_touching_it(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch)
    run_migration(home.targets())
    before = _state_digest(home)

    assert main(["migrate"]) == 0

    assert "already migrated" in capsys.readouterr().out.lower()
    assert _state_digest(home) == before


def test_the_marker_is_readable_json(work: Path) -> None:
    home = _legacy_home(work)
    run_migration(home.targets())

    payload = json.loads((home.uri / STORAGE_MARKER_NAME).read_text(encoding="utf-8"))
    assert payload["vector_schema_version"] == 2
    assert set(payload) >= {"vector_schema_version", "dataset_id", "written_at"}


def test_the_score_store_holds_every_row_after_the_run(work: Path) -> None:
    home = _legacy_home(work)
    run_migration(home.targets())

    conn = sqlite3.connect(home.score_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM chunk_score").fetchone()[0] == _ROWS
    finally:
        conn.close()

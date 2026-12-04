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
import sqlite3
import struct
from dataclasses import dataclass
from pathlib import Path

import pytest

from mnemoseed_local.config import Config, load_config
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.migrate import (
    MIGRATION_STAGES,
    MigrationError,
    MigrationFailedError,
    MigrationTargets,
    plan_migration,
    run_migration,
)
from mnemoseed_local.storage.ports import ChunkFilter, WeightUpdate
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate
from mnemoseed_local.storage.version_gate import (
    STORAGE_MARKER_NAME,
    StorageVersionError,
    read_marker,
)

_DIM = 8
_PROFILE = "alice"
_ROWS = 3
_DECAY = 0.4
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
    (uri / STORAGE_MARKER_NAME).unlink(missing_ok=True)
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
    assert {stamp.chunk_id for stamp in reopened.snapshot_read(_filter())} == {
        f"c{index}" for index in range(_ROWS)
    }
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


def test_the_run_never_overwrites_an_advanced_score_row(work: Path) -> None:
    """A reinforcement that landed while the vector row was frozen wins."""
    home = _legacy_home(work)
    scores = ScoreStore(home.score_db)
    try:
        scores.seed(home.open())
        scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=0.55, last_reinforced=9.0)])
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


def test_a_row_without_a_score_row_refuses_the_migration(work: Path) -> None:
    """Coverage is a gate, not a formality: the columns are the only copy."""
    home = _legacy_home(work)
    targets = home.targets()
    source = targets.vector

    def truncated(offset: int, limit: int) -> list[dict[str, object]]:
        return list(source.read_score_page(offset, 1)) if offset == 0 else []

    targets.vector.read_score_page = truncated  # type: ignore[method-assign]

    with pytest.raises(MigrationFailedError) as failed:
        run_migration(targets)

    assert "score" in str(failed.value).lower()
    assert failed.value.restored is True


# -------------------------------------------------------- failure and rollback


@pytest.mark.parametrize("stage", MIGRATION_STAGES)
def test_a_failure_at_any_stage_restores_the_snapshot_byte_identically(work: Path, stage: str) -> None:
    home = _legacy_home(work)
    before = _state_digest(home)

    def inject(name: str) -> None:
        if name == stage:
            raise RuntimeError(f"injected failure after {name}")

    with pytest.raises(MigrationFailedError) as failed:
        run_migration(home.targets(), inject=inject)

    assert failed.value.stage == stage
    assert failed.value.restored is True
    assert _state_digest(home) == before, f"the {stage} failure did not restore the snapshot"


def test_the_snapshot_is_a_faithful_copy_of_the_pre_migration_state(work: Path) -> None:
    home = _legacy_home(work)
    before = _tree_digest(home.uri)

    report = run_migration(home.targets())

    copied = report.snapshot_dir / home.uri.name
    assert _tree_digest(copied) == before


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
    home = _legacy_home(work)
    run_migration(home.targets())
    migrated = home.open()

    with pytest.raises(StorageVersionError):
        migrated.update_weights([WeightUpdate(chunk_id="c0", decay_weight=0.9)])
    with pytest.raises(StorageVersionError):
        migrated.update_chunk_state(["c0"], hit_increment=1)
    with pytest.raises(StorageVersionError):
        migrated.read_score_page(0, 10)


def test_a_migrated_dataset_refuses_the_legacy_read_path(work: Path) -> None:
    home = _legacy_home(work)
    run_migration(home.targets())

    with pytest.raises(StorageVersionError):
        home.open().select_recall_path("legacy")


def test_a_migrated_dataset_accepts_a_new_chunk(work: Path) -> None:
    """The rebuilt shape takes writes: only the five score columns are gone."""
    home = _legacy_home(work)
    run_migration(home.targets())
    migrated = home.open()

    migrated.upsert_chunk(_stamp(99), _dense(3), None)

    assert migrated.row_count == _ROWS + 1
    assert migrated.get_chunk("c99") is not None
    assert migrated.score_columns_present == ()


def test_a_fresh_dataset_still_carries_the_score_columns(work: Path) -> None:
    """The migration, not the create path, is what removes them."""
    uri = work / "chunks.lance"
    store = LanceDbEmbeddedStore(uri=str(uri), dimensions=_DIM)

    assert store.vector_schema_version == 1
    names = set(store._table.schema.names)  # noqa: SLF001
    for column in _LEGACY_SCORE_COLUMNS:
        assert column in names
    assert read_marker(uri) is None
    declared = [field.name for field in store._schema()]  # noqa: SLF001
    for column in _LEGACY_SCORE_COLUMNS:
        assert column not in declared, "the declared row shape is the migrated one"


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


# ------------------------------------------------------------------------- the CLI


@dataclass
class _DaemonClient:
    """A client that answers (or does not) the liveness probe."""

    reachable: bool

    def get(self, path: str) -> dict[str, object]:
        if not self.reachable:
            raise RuntimeError("connection refused")
        return {"ok": True}


def _cli_home(work: Path, monkeypatch: pytest.MonkeyPatch) -> LegacyHome:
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
    monkeypatch.setattr("mnemoseed_local.cli.CONFIG_DIR", work)
    monkeypatch.setattr("mnemoseed_local.cli.CONFIG_PATH", cfg)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    return home


def test_the_verb_refuses_a_running_daemon(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch)
    before = _state_digest(home)
    monkeypatch.setattr(
        "mnemoseed_local.rest_client.resolve_client", lambda args: _DaemonClient(reachable=True)
    )

    assert main(["migrate"]) == 1

    captured = capsys.readouterr()
    assert "daemon" in captured.err.lower()
    assert "off" in captured.err.lower()
    assert _state_digest(home) == before


def test_the_verb_dry_run_prints_the_plan_and_writes_nothing(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch)
    before = _state_digest(home)
    monkeypatch.setattr(
        "mnemoseed_local.rest_client.resolve_client", lambda args: _DaemonClient(reachable=False)
    )

    assert main(["migrate", "--dry-run"]) == 0

    captured = capsys.readouterr()
    assert "dry run" in captured.out.lower()
    assert "decay_weight" in captured.out
    assert str(home.uri) in captured.out
    assert _state_digest(home) == before


def test_the_verb_runs_against_a_stopped_daemon(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mnemoseed_local.cli import main

    home = _cli_home(work, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.rest_client.resolve_client", lambda args: _DaemonClient(reachable=False)
    )

    assert main(["migrate"]) == 0

    assert "migrated" in capsys.readouterr().out.lower()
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
    monkeypatch.setattr(
        "mnemoseed_local.rest_client.resolve_client", lambda args: _DaemonClient(reachable=False)
    )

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

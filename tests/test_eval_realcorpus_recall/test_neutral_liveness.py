"""Liveness of every default persistent writer row W1-W17 on the fixture."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

import auth_support
from fastapi.testclient import TestClient
from neutral_fixture import (
    FIXED_CLOCK,
    FIXED_CREDENTIAL,
    FIXED_INSTANCE_ID,
    FIXED_PID,
    GOLDEN_QUERY,
    GRAPH_DB_NAME,
    PROFILE,
    FixtureOptions,
    build_fixture_home,
    fresh_copy,
)

from mnemoseed_local import config as config_module
from mnemoseed_local.capture.pool import PoolEventKind
from mnemoseed_local.credential import credential_path
from mnemoseed_local.daemon.app import create_app
from mnemoseed_local.dream import DreamScheduler
from mnemoseed_local.eval.realcorpus_recall.neutral import DigestReport, writable_state_digest
from mnemoseed_local.storage.ports import TurnRange

_FIXTURE_TEMPLATE: Path | None = None


def _make_fixture(tmp_path: Path, options: FixtureOptions | None = None) -> Path:
    return build_fixture_home(tmp_path / "fixture", options=options or FixtureOptions())


def _changed(before: DigestReport, after: DigestReport) -> set[str]:
    return {rel for rel, _left, _right in before.diff(after)}


@contextlib.contextmanager
def _boot(home: Path, *, clock: float = FIXED_CLOCK) -> Iterator[tuple[object, TestClient]]:
    previous_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    previous_cwd = os.getcwd()
    os.environ["MNEMOSEED_LOCAL_HOME"] = str(home)
    os.chdir(home)
    config_module.CONFIG_DIR = home
    config_module.CONFIG_PATH = home / "config.toml"
    try:
        with mock.patch("time.time", lambda: clock), mock.patch("os.getpid", lambda: FIXED_PID):
            app = create_app()
            app.state.instance_id = FIXED_INSTANCE_ID
            with TestClient(app, headers=auth_support.credential_headers(FIXED_CREDENTIAL)) as client:
                app.state.memory._clock = lambda: clock
                yield app, client
    finally:
        os.chdir(previous_cwd)
        if previous_home is None:
            os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
        else:
            os.environ["MNEMOSEED_LOCAL_HOME"] = previous_home


async def _noop_run_forever(_self: object) -> None:
    return


def _query(db: Path, sql: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _recall(client: TestClient) -> None:
    response = client.post("/memory/recall", json={"profile_id": PROFILE, "query": GOLDEN_QUERY})
    assert response.status_code == 200


def test_liveness_reinforce_changes_scores_and_graph(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    before = writable_state_digest(home)
    with _boot(home) as (_app, client):
        _recall(client)
    after = writable_state_digest(home)
    changed = _changed(before, after)
    assert after.digest != before.digest and "scores.db" in changed
    assert "graph.db" in changed


def test_liveness_served_rows_appended(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    before = writable_state_digest(home)
    with _boot(home) as (_app, client):
        _recall(client)
    after = writable_state_digest(home)
    assert "meta.db" in _changed(before, after)
    assert _query(home / "meta.db", "SELECT COUNT(*) FROM consumption_events")[0][0] > 0


def test_liveness_graph_flags_written(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    before = writable_state_digest(home)
    with _boot(home) as (_app, client):
        _recall(client)
    after = writable_state_digest(home)
    assert "graph.db" in _changed(before, after)
    rows = _query(
        home / GRAPH_DB_NAME, "SELECT pending_consolidation FROM nodes WHERE node_id = 'golden-node'"
    )
    assert rows and rows[0][0] == 1


def test_liveness_default_boot_creates_daemon_log(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    with _boot(home):
        pass
    log = home / "daemon.log"
    assert log.is_file() and log.stat().st_size > 0


def test_liveness_fresh_home_issues_credential(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    cred = credential_path(home)
    cred.unlink()
    with _boot(home):
        pass
    assert cred.is_file()
    first = cred.read_bytes()
    with _boot(home):
        pass
    assert cred.read_bytes() == first


def test_liveness_default_boot_seeds_unseeded_store(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path, FixtureOptions(seed_state="absent"))
    before = writable_state_digest(home)
    with _boot(home) as (app, _client):
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline and app.state.stores.score_store.seed_state != "complete":
            time.sleep(0.1)
        assert app.state.stores.score_store.seed_state == "complete"
    after = writable_state_digest(home)
    assert "scores.db" in _changed(before, after)
    rows = _query(home / "scores.db", "SELECT value FROM score_meta WHERE key = 'seed_state'")
    assert rows and rows[0][0] == "complete"


def test_liveness_config_import_writes_default(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    before = writable_state_digest(home)
    with _boot(home):
        pass
    after = writable_state_digest(home)
    assert "meta.db" in _changed(before, after)
    rows = _query(home / "meta.db", "SELECT COUNT(*) FROM config WHERE key = 'capture.idle_flush_sec'")
    assert rows and rows[0][0] >= 1


def test_liveness_default_boot_recovers_pending_ingest(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path, FixtureOptions(ingest_pending=True))
    before = writable_state_digest(home)
    with _boot(home) as (app, _client):
        assert app.state.stores.meta.ingest_pending() == ()
    after = writable_state_digest(home)
    assert "meta.db" in _changed(before, after)


def test_liveness_default_boot_runs_deferred_resume(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path, FixtureOptions(journal_snapshot=True))
    before = writable_state_digest(home)
    with _boot(home) as (app, _client):
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline and not app.state.dream_worker.resume_drained.is_set():
            time.sleep(0.1)
        assert app.state.dream_worker.resume_drained.is_set()
    after = writable_state_digest(home)
    changed = _changed(before, after)
    assert any(rel.split("/")[0] == "chunks.lance" for rel in changed) or "meta.db" in changed


def test_liveness_default_idle_flush_drains(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    before = writable_state_digest(home)
    with _boot(home) as (app, client):
        response = client.post(
            "/ingest",
            json={
                "host": "generic",
                "event": "user_prompt",
                "session_id": "idle-session",
                "profile_id": PROFILE,
                "ts": FIXED_CLOCK,
                "content": {"text": "Idle flush note about the LanternLedger."},
                "transcript_ordinal": 0,
            },
        )
        assert response.status_code in (200, 202)
        app.state.idle_flush._clock = lambda: FIXED_CLOCK + 10_000.0
        app.state.idle_flush.run_once()
    after = writable_state_digest(home)
    assert "chunks.lance" in {rel.split("/")[0] for rel in _changed(before, after)}


def test_liveness_default_boot_rebuilds_pins(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path, FixtureOptions(pin_marker=False, explicit_pin_needs_rebuild=True))
    before = writable_state_digest(home)
    with _boot(home):
        pass
    after = writable_state_digest(home)
    assert "meta.db" in _changed(before, after)
    rows = _query(
        home / "meta.db",
        "SELECT COUNT(*) FROM config WHERE key = '__retention__pin_weight_rebuild_v1'",
    )
    assert rows and rows[0][0] >= 1
    assert "scores.db" in _changed(before, after)


def test_liveness_default_decay_sweep_writes(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path, FixtureOptions(decay_enabled=True))
    before = writable_state_digest(home)
    with _boot(home, clock=FIXED_CLOCK + 2 * 86_400.0) as (app, _client):
        app.state.decay.run_once()
    after = writable_state_digest(home)
    changed = _changed(before, after)
    assert "meta.db" in changed and "scores.db" in changed


def test_liveness_default_scheduler_tick_writes(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path, FixtureOptions(dream_auto_trigger=True))
    before = writable_state_digest(home)
    with (
        mock.patch.object(DreamScheduler, "run_forever", new=_noop_run_forever),
        _boot(home) as (app, client),
    ):
        app.state.stores.meta.pool_credit(PROFILE, 1_000_000.0, TurnRange(0, 2))
        with mock.patch.object(
            app.state.dream_worker, "enqueue_event", wraps=app.state.dream_worker.enqueue_event
        ) as delivered:
            emitted = client.portal.call(app.state.scheduler.tick)
        assert delivered.call_count == 1
        event = delivered.call_args.args[0]
        assert event.kind == PoolEventKind.FORCED_CONSOLIDATION
        assert event.profile_id == PROFILE
        assert (event.turn_range.start, event.turn_range.end) == (0, 3)
        assert event.balance == 1_000_000.0
    after = writable_state_digest(home)
    assert "meta.db" in _changed(before, after)
    assert len(emitted) == 1
    eligible = emitted[0]
    assert eligible.profile_id == PROFILE
    assert eligible.reason == "forced_cap"
    assert eligible.pool_points == 1_000_000.0
    assert (eligible.turn_range.start, eligible.turn_range.end) == (0, 3)
    rows = _query(
        home / "meta.db",
        "SELECT balance, filed_points_total, last_event_start, last_event_end "
        f"FROM profile_score_pool WHERE profile_id = '{PROFILE}'",
    )
    assert rows and rows[0][0] == 0.0 and rows[0][1] == 1_000_000.0
    assert rows[0][2] == 0 and rows[0][3] == 3


def test_liveness_neutral_dream_config_pins_forced_cap_over_floor(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path, FixtureOptions(dream_auto_trigger=True, pool_due=True))
    config = config_module.load_config(home / "config.toml")
    assert config.dream.floor_pool_points == 1_000_000
    assert config.dream.pool_forced_cap == 50.0
    assert config.dream.floor_pool_points > config.dream.pool_forced_cap
    assert config.dream.idle_min_sec == 0.0
    with (
        mock.patch.object(DreamScheduler, "run_forever", new=_noop_run_forever),
        _boot(home) as (app, _client),
    ):
        app.state.stores.meta.pool_credit(PROFILE, 50.0, TurnRange(0, 2))
        at_cap = app.state.scheduler.eligibility(PROFILE)
        assert at_cap is not None
        assert at_cap.reason == "forced_cap"
        assert at_cap.pool_points == 50.0
        app.state.stores.meta.pool_credit(PROFILE, 1_000_000.0, TurnRange(0, 2))
        at_floor = app.state.scheduler.eligibility(PROFILE)
        assert at_floor is not None
        assert at_floor.reason == "forced_cap"


def test_liveness_default_maintenance_tick_writes(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    before = writable_state_digest(home)
    with _boot(home) as (app, _client):
        app.state.maintenance_loop.run_tick()
    after = writable_state_digest(home)
    assert any(rel.endswith("dataset.maintenance.json") for rel in _changed(before, after))


def test_liveness_default_boot_writes_and_stop_clears_endpoint(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path)
    endpoint = home / "endpoint.json"
    with _boot(home):
        assert endpoint.exists()
    assert not endpoint.exists()


def test_liveness_default_boot_pairs_unpaired_store(tmp_path: Path) -> None:
    home = _make_fixture(tmp_path, FixtureOptions(pair_dataset=False))
    before = writable_state_digest(home)
    with _boot(home):
        pass
    after = writable_state_digest(home)
    assert "scores.db" in _changed(before, after)
    dataset_id = _query(home / "scores.db", "SELECT value FROM score_meta WHERE key = 'dataset_id'")[0][0]
    marker = _query(home / "scores.db", "SELECT value FROM score_meta WHERE key = 'dataset_id_paired_at'")
    assert dataset_id == "f" * 32 and marker


def test_liveness_scorestore_created_on_fresh_home(tmp_path: Path) -> None:
    home = tmp_path / "empty"
    home.mkdir()
    (home / "config.toml").write_bytes(_empty_home_config().encode("utf-8"))
    with _boot(home):
        pass
    assert (home / "scores.db").is_file()
    tables = {
        row[0] for row in _query(home / "scores.db", "SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"chunk_score", "score_meta"} <= tables


def _empty_home_config() -> str:
    return (
        'preset = "embedded"\n'
        "[storage.vector]\n"
        'uri = "chunks.lance"\n'
        "dimensions = 64\n"
        "[storage.graph]\n"
        'path = "graph.db"\n'
        "[storage.graph.instances.isolated]\n"
        'path = "isolated.db"\n'
        "[storage.meta]\n"
        'path = "meta.db"\n'
        "[storage.embed]\n"
        'driver = "synthetic"\n'
        "dimension = 64\n"
        "[dream]\n"
        "auto_trigger = false\n"
        "[dream.llm.dream]\n"
        'driver = "stub"\n'
        'model = "stub"\n'
        "[decay]\n"
        "enabled = false\n"
        "[capture]\n"
        "idle_flush_sec = 600\n"
    )


def test_liveness_vector_column_added_on_unready_home(tmp_path: Path) -> None:
    source = _make_fixture(tmp_path)
    home = fresh_copy(source, tmp_path / "unready")
    import lancedb

    db = lancedb.connect(str(home / "chunks.lance"))
    table = db.open_table("chunks")
    table.drop_columns(["origin_agent"])
    db = lancedb.connect(str(home / "chunks.lance"))
    assert "origin_agent" not in db.open_table("chunks").schema.names
    before = writable_state_digest(home)
    with _boot(home):
        pass
    after = writable_state_digest(home)
    table = lancedb.connect(str(home / "chunks.lance")).open_table("chunks")
    assert "origin_agent" in table.schema.names
    assert "chunks.lance" in {rel.split("/")[0] for rel in _changed(before, after)}


def test_liveness_sqlite_migrations_on_unready_home(tmp_path: Path) -> None:
    source = _make_fixture(tmp_path)
    home = fresh_copy(source, tmp_path / "unready")
    (home / "meta.db").write_bytes(b"")
    (home / "graph.db").write_bytes(b"")
    before = writable_state_digest(home)
    with _boot(home):
        pass
    after = writable_state_digest(home)
    changed = _changed(before, after)
    assert "meta.db" in changed and "graph.db" in changed
    meta_tables = {
        row[0] for row in _query(home / "meta.db", "SELECT name FROM sqlite_master WHERE type='table'")
    }
    graph_tables = {
        row[0] for row in _query(home / GRAPH_DB_NAME, "SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "config" in meta_tables and "nodes" in graph_tables

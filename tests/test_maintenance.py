"""The compaction maintenance surface: compact, cache the shape, report it.

The dataset's physical shape is a product of ingest: many small fragments and
tombstones left by deletes. Compaction is the maintenance window that rewrites
them, and it changes nothing a reader can observe — the same ids, the same
order, the same rows. These tests hold the three properties that make it safe to
run at all: the compaction is real (fragments and tombstones drop, the scan gets
cheaper), it is neutral (ids and the top-20 are byte-identical), and adopting its
commit inside the write lock keeps the read path from rebuilding the face it
already has. The state surface is a cache, so the request path is served without
measuring the dataset, and the attended verb refuses while the daemon is up.
"""

from __future__ import annotations

import json
import logging
import os
import re
import statistics
import threading
import time
from pathlib import Path
from typing import Any

import auth_support
import httpx
import maintenance_support as fixture
import pytest

from mnemoseed_local.rest_client import DaemonUnavailableError
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.maintenance import (
    MAINTENANCE_STATE_NAME,
    MaintenanceState,
    maintenance_path,
    read_maintenance_state,
    write_maintenance_state,
)
from mnemoseed_local.storage.version_gate import STORAGE_MARKER_NAME
from mnemoseed_local.util import atomic_file

# The fragmented-home fixture, aliased to the identifiers these tests already use.
_DIM = fixture.DIM
_BATCHES = fixture.BATCHES
_ROWS = fixture.ROWS
_DELETED_EVERY = fixture.DELETED_EVERY
_fragment = fixture.fragment
_live_rows = fixture.live_rows
_search = fixture.search
_ids = fixture.ids
_rows = fixture.rows
_stamp = fixture.stamp
_dense = fixture.dense
_write_config = fixture.write_config
_cli_home = fixture.cli_home
_fragment_count = fixture.fragment_count
_record = fixture.record_endpoint


class _Clock:
    """A clock the test advances, so the read path's re-check interval expires."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _search_p50_ms(store: LanceDbEmbeddedStore, samples: int = 9) -> float:
    timings = []
    for _ in range(samples):
        started = time.perf_counter()
        _search(store)
        timings.append((time.perf_counter() - started) * 1000.0)
    return statistics.median(timings)


# ---------------------------------------------------------------- the compaction


def test_a_fragmented_dataset_compacts_into_one_fragment(tmp_path: Path) -> None:
    """The whole point: many small fragments and their tombstones become a few."""
    store, scores = _fragment(tmp_path)
    try:
        before = store.refresh_maintenance_state()
        assert before.live_fragments == _BATCHES
        assert before.live_deleted_rows == len(range(0, _ROWS, _DELETED_EVERY))
        assert before.live_bytes is not None and before.live_bytes > 0
        assert before.retained_versions is not None and before.retained_versions >= _BATCHES

        result = store.maintain()

        assert result.status.value == "done"
        assert result.state.fragments_before == _BATCHES
        assert result.state.fragments_after is not None and result.state.fragments_after <= 2
        assert result.state.live_deleted_rows == 0
        assert result.state.live_bytes is not None
        assert result.before is not None and result.before.live_bytes is not None
        assert result.state.live_bytes < result.before.live_bytes
        assert result.state.last_compact_s is not None and result.state.last_compact_s > 0.0
        assert result.state.last_compact_at is not None
        assert result.state.blocked_reason is None
        assert store.row_count == _live_rows()
    finally:
        scores.close()


def test_the_compaction_makes_the_store_scan_cheaper(tmp_path: Path) -> None:
    """Fragments are pure overhead: the same rows rank faster once they are merged."""
    store, scores = _fragment(tmp_path)
    try:
        before_ms = _search_p50_ms(store)

        store.maintain()
        after_ms = _search_p50_ms(store)

        assert before_ms > 0.0
        assert after_ms < before_ms, f"no gain: {before_ms:.2f} ms -> {after_ms:.2f} ms"
        assert _search(store)  # the compacted dataset still serves
    finally:
        scores.close()


def test_a_compaction_keeps_every_id_and_the_top_twenty(tmp_path: Path) -> None:
    """Neutrality: the same rows answer the same query in the same order."""
    store, scores = _fragment(tmp_path)
    try:
        before_ids = _ids(store)
        before_top = _search(store)
        before_rows = _rows(store)

        store.maintain()

        assert _ids(store) == before_ids
        assert _search(store) == before_top
        assert _rows(store) == before_rows
    finally:
        scores.close()


def test_the_face_is_current_for_the_compaction_so_no_read_rebuilds_it(tmp_path: Path) -> None:
    """The commit the compaction produces is adopted inside the write lock.

    Without it the next read finds a version the face was not built from and
    rebuilds the whole thing — the cost this slice exists to avoid.
    """
    clock = _Clock()
    store, scores = _fragment(tmp_path, clock)
    try:
        _search(store)
        rebuilds = store.face_rebuilds
        version_before = store._table.version  # noqa: SLF001 - the version the read saw

        clock.now += 10.0  # the read path's re-check interval has expired
        store.maintain()
        assert store._table.version > version_before, "the compaction must commit a new version"

        _search(store)

        assert store.face_rebuilds == rebuilds
    finally:
        scores.close()


def test_a_busy_store_reports_busy_and_compacts_nothing(tmp_path: Path) -> None:
    """The attended caller may wait; a bounded caller must return without it."""
    store, scores = _fragment(tmp_path)
    try:
        before = store.refresh_maintenance_state()

        def hold() -> None:
            with store._write_lock:  # noqa: SLF001 - the lock the writer takes
                time.sleep(0.5)

        holder = threading.Thread(target=hold)
        holder.start()
        time.sleep(0.1)
        try:
            result = store.maintain(lock_timeout_s=0.05)
        finally:
            holder.join()

        assert result.status.value == "busy"
        assert result.state.blocked_reason == "busy"
        assert result.state.live_fragments == before.live_fragments
        assert result.state.fragments_after is None
        assert store.row_count == _live_rows()

        # A plain measurement is not an attempt, so it leaves the reason alone.
        assert store.refresh_maintenance_state().blocked_reason == "busy"
    finally:
        scores.close()


def test_a_held_snapshot_does_not_raise_on_the_busy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The automatic loop takes this branch whenever a writer holds the lock.

    A `/healthz` poll opening the snapshot at that moment must not turn the
    answer into an exception: the call reports ``busy`` and the snapshot stays
    as it was.
    """

    store, scores = _fragment(tmp_path)
    try:

        def never(temporary: str, path: Path) -> None:
            raise PermissionError("the target is held open")

        monkeypatch.setattr(atomic_file, "_replace_once", never)

        def hold() -> None:
            with store._write_lock:  # noqa: SLF001 - the lock the writer takes
                time.sleep(0.4)

        holder = threading.Thread(target=hold)
        holder.start()
        time.sleep(0.1)
        try:
            result = store.maintain(lock_timeout_s=0)
        finally:
            holder.join()

        assert result.status.value == "busy"
        assert result.cached is False
        assert not maintenance_path(store.uri).exists()
        assert store.row_count == _live_rows()
    finally:
        scores.close()


def test_a_held_snapshot_does_not_raise_on_the_unsupported_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, scores = _fragment(tmp_path)
    try:

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise NotImplementedError("this engine has no compaction")

        def never(temporary: str, path: Path) -> None:
            raise PermissionError("the target is held open")

        monkeypatch.setattr(type(store._table), "optimize", refuse)  # noqa: SLF001 - fixture surgery
        monkeypatch.setattr(atomic_file, "_replace_once", never)
        result = store.maintain()

        assert result.status.value == "unsupported"
        assert result.cached is False
        assert result.state.live_fragments == _BATCHES, "the measurement still reaches the caller"
    finally:
        scores.close()


def test_an_engine_without_compaction_reports_that_instead_of_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, scores = _fragment(tmp_path)
    try:

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise NotImplementedError("this engine has no compaction")

        monkeypatch.setattr(type(store._table), "optimize", refuse)  # noqa: SLF001 - fixture surgery
        result = store.maintain()

        assert result.status.value == "unsupported"
        assert result.state.blocked_reason == "not_supported"
        assert result.state.fragments_after is None
        # The shape it started from is still a measurement this call made.
        assert result.state.live_fragments == _BATCHES
        assert result.state.live_deleted_rows == len(range(0, _ROWS, _DELETED_EVERY))
        assert result.before is not None and result.before.live_fragments == _BATCHES
    finally:
        scores.close()


def test_a_rewrite_preempted_by_another_writer_is_retried_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second process can commit between this store opening and its rewrite.

    The engine labels that preemption retryable, so the one call that compacts
    adopts the version that won and rewrites again instead of reporting a
    failure the operator cannot tell apart from a real one. A rewrite commits
    against the version its handle opened, so the retry only lands on that
    adopted version — the handle was a stale view of the dataset by then.
    """
    store, scores = _fragment(tmp_path)
    foreign = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    try:
        attempts: list[str] = []
        real = type(store._table).optimize  # noqa: SLF001 - fixture surgery

        def preempted(table: Any, **kwargs: Any) -> None:
            attempts.append("optimize")
            if len(attempts) == 1:
                foreign.upsert_chunk(_stamp(999), _dense(3), None)
                raise RuntimeError(
                    "lance error: Retryable commit conflict for version 41: This Rewrite"
                    " transaction was preempted by concurrent transaction Rewrite at version 41."
                    " Please retry."
                )
            current = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
            if int(table.version) != int(current._table.version):  # noqa: SLF001 - the engine's pair
                raise RuntimeError("Retryable commit conflict for version 41: Please retry.")
            real(table, **kwargs)

        monkeypatch.setattr(type(store._table), "optimize", preempted)  # noqa: SLF001
        result = store.maintain()

        assert attempts == ["optimize", "optimize"]
        assert result.status.value == "done"
        assert result.state.fragments_after is not None and result.state.fragments_after <= 2
        assert store.row_count == _live_rows() + 1, "the foreign row survives the compaction"
    finally:
        scores.close()


def test_an_adopted_foreign_commit_leaves_the_face_to_re_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version that won was not written here, so the face is not its own.

    Claiming the face current for it would serve a read past rows another writer
    added until the next re-check; the adoption has to leave that check pending.
    """
    store, scores = _fragment(tmp_path)
    try:
        attempts: list[str] = []
        real = type(store._table).optimize  # noqa: SLF001 - fixture surgery

        def preempted(table: Any, **kwargs: Any) -> None:
            attempts.append("optimize")
            if len(attempts) == 1:
                raise RuntimeError("Retryable commit conflict for version 41: Please retry.")
            real(table, **kwargs)

        monkeypatch.setattr(type(store._table), "optimize", preempted)  # noqa: SLF001
        rebuilds = store.face_rebuilds
        store.maintain()

        _search(store)

        assert store.face_rebuilds == rebuilds + 1
    finally:
        scores.close()


def test_a_rewrite_that_fails_for_another_reason_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, scores = _fragment(tmp_path)
    try:
        attempts: list[str] = []

        def failed(*args: Any, **kwargs: Any) -> None:
            attempts.append("optimize")
            raise RuntimeError("not a commit conflict: the device has no space left")

        monkeypatch.setattr(type(store._table), "optimize", failed)  # noqa: SLF001 - fixture surgery
        with pytest.raises(RuntimeError, match="no space left"):
            store.maintain()

        assert attempts == ["optimize"]
    finally:
        scores.close()


# ----------------------------------------------------------------- the cache


def test_the_state_is_cached_beside_the_dataset_marker(tmp_path: Path) -> None:
    """One atomic JSON next to the dataset, holding exactly the reported fields."""
    store, scores = _fragment(tmp_path)
    try:
        assert store.maintenance_state().updated_at is None, "nothing has measured it yet"

        state = store.refresh_maintenance_state()
        path = maintenance_path(store.uri)

        assert path.name == MAINTENANCE_STATE_NAME
        assert path.parent == Path(store.uri)
        assert (path.parent / STORAGE_MARKER_NAME).exists()
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload == state.as_dict()
        assert set(payload) == {
            "live_fragments",
            "retained_versions",
            "live_bytes",
            "live_deleted_rows",
            "deleted_rows_all_files",
            "tombstones_at",
            "last_compact_at",
            "last_compact_s",
            "fragments_before",
            "fragments_after",
            "versions_before",
            "versions_after",
            "reclaimed_versions",
            "pruned_at",
            "blocked_reason",
            "updated_at",
        }
        assert payload["pruned_at"] is None, "a measurement reclaims nothing"
        assert payload["reclaimed_versions"] is None
        assert store.maintenance_state() == state
    finally:
        scores.close()


def test_a_compaction_records_the_version_depth_it_started_from(tmp_path: Path) -> None:
    """Versions are retained: the compaction rewrites rows, never history."""
    store, scores = _fragment(tmp_path)
    try:
        before = store.refresh_maintenance_state()

        result = store.maintain()

        assert before.retained_versions is not None
        assert result.state.retained_versions is not None
        assert result.state.retained_versions > before.retained_versions
    finally:
        scores.close()


def test_an_unreadable_snapshot_reads_as_never_measured(tmp_path: Path) -> None:
    """A cache nobody can read is not a measurement, and never an outage."""
    store, scores = _fragment(tmp_path)
    try:
        path = maintenance_path(store.uri)
        for payload in ("{ this is not json", "[]", '"a string"'):
            path.write_text(payload, encoding="utf-8")

            assert read_maintenance_state(store.uri) is None
            assert store.maintenance_state() == MaintenanceState()
    finally:
        scores.close()


def test_an_unreadable_deletion_listing_leaves_the_tombstone_count_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A number nobody could read is reported as unknown, never as zero."""
    store, scores = _fragment(tmp_path)
    try:
        real_listdir = os.listdir

        def unreadable(path: Any) -> list[str]:
            if str(path).endswith("_deletions"):
                raise OSError("the deletion directory cannot be listed")
            return real_listdir(path)

        monkeypatch.setattr(os, "listdir", unreadable)
        state = store.refresh_maintenance_state()

        assert state.live_deleted_rows is None
        assert state.live_fragments == _BATCHES, "the readable fields still report"
    finally:
        scores.close()


def test_the_tombstone_count_publishes_the_scope_it_counted(tmp_path: Path) -> None:
    """A rewrite orphans the deletion files it came from: two scopes, two numbers.

    The served count is what a read walks. The all-files count is what the
    directory still holds, which is larger once anything has been compacted
    without pruning — the two are different answers to different questions, so
    the record carries both instead of one figure with an implied scope.
    """
    store, scores = _fragment(tmp_path)
    try:
        deleted = len(range(0, _ROWS, _DELETED_EVERY))
        before = store.refresh_maintenance_state()
        assert before.live_deleted_rows == deleted
        assert before.deleted_rows_all_files == deleted, "nothing has been orphaned yet"

        store.maintain()

        compacted = store.refresh_maintenance_state()
        assert compacted.live_deleted_rows == 0, "the rewritten dataset carries no tombstone"
        assert compacted.deleted_rows_all_files == deleted, (
            "the deletion files the rewrite orphaned are still on disk, and still counted"
        )

        store.delete_chunk("c0001")

        mixed = store.refresh_maintenance_state()
        assert mixed.live_deleted_rows == 1, "one tombstone landed in the fragment now served"
        assert mixed.deleted_rows_all_files == deleted + 1
    finally:
        scores.close()


def test_a_snapshot_write_held_by_a_reader_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses the rename while another process holds the target open.

    The hold is momentary, so a few attempts turn a diagnostic write into one
    that lands instead of an error on a completed compaction.
    """
    store, scores = _fragment(tmp_path)
    try:
        real_replace = atomic_file._replace_once  # noqa: SLF001 - the rename seam
        failures = {"left": 2}

        def held(temporary: str, path: Path) -> None:
            if failures["left"]:
                failures["left"] -= 1
                raise PermissionError("the target is open in another process")
            real_replace(temporary, path)

        monkeypatch.setattr(atomic_file, "_replace_once", held)
        result = store.maintain()

        assert result.status.value == "done"
        assert result.cached is True
        assert failures["left"] == 0
        payload = json.loads(maintenance_path(store.uri).read_text(encoding="utf-8"))
        assert payload["fragments_after"] is not None
    finally:
        scores.close()


def test_a_completed_compaction_survives_a_snapshot_it_cannot_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The record is a diagnostic: it must not turn a finished rewrite into an error."""

    store, scores = _fragment(tmp_path)
    try:

        def never(temporary: str, path: Path) -> None:
            raise PermissionError("the target is held open")

        monkeypatch.setattr(atomic_file, "_replace_once", never)
        with caplog.at_level(logging.WARNING):
            result = store.maintain()

        assert result.status.value == "done"
        assert result.cached is False
        assert result.state.fragments_after is not None and result.state.fragments_after <= 2
        assert store.row_count == _live_rows(), "the compaction really happened"
        assert any("maintenance snapshot" in record.message for record in caplog.records)
        assert not maintenance_path(store.uri).exists()
    finally:
        scores.close()


# ------------------------------------------------------------- the health block


def _p50_ms(client: Any, path: str, samples: int = 25) -> float:
    timings = []
    for _ in range(samples):
        started = time.perf_counter()
        response = client.get(path)
        timings.append((time.perf_counter() - started) * 1000.0)
        assert response.status_code == 200, response.text
    return statistics.median(timings)


def test_healthz_serves_the_cached_state_and_never_measures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The block is a cache read: a request that measured the dataset would cost
    the handler a fragment scan, which is the cost this state exists to avoid."""
    _write_config(tmp_path)
    store, scores = _fragment(tmp_path)
    store.maintain()
    cached = store.maintenance_state()
    scores.close()

    def never_measure(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the health endpoint measured the dataset")

    monkeypatch.setattr(LanceDbEmbeddedStore, "measure_maintenance", never_measure)

    with auth_support.boot(tmp_path) as client:
        body = client.get("/healthz").json()

    block = body["maintenance"]
    assert {name: value for name, value in block.items() if name != "auto"} == cached.as_dict()
    assert set(block["auto"]) == {"enabled", "last_tick_at", "next_tick_at"}
    assert body["maintenance"]["live_deleted_rows"] == 0
    assert body["maintenance"]["deleted_rows_all_files"] == len(range(0, _ROWS, _DELETED_EVERY)), (
        "the block publishes both scopes: the rewrite serves none, the files are still on disk"
    )
    assert body["maintenance"]["fragments_after"] is not None


#: The cached snapshot is a mapping read over one small JSON file: a per-request
#: measurement costs hundreds of milliseconds on a fragmented home, so the
#: budget is generous against the read and still far below any scan.
_MAINTENANCE_READ_P50_MS = 1.0
#: A catastrophic bound on the whole endpoint: a runner can be slow, a
#: per-request measurement cannot hide behind that.
_HEALTHZ_CEILING_MS = 100.0


def test_the_health_block_is_a_cheap_cache_read_on_a_fragmented_home(tmp_path: Path) -> None:
    """The zero-measurement spy is the real guard; this pins what the block costs.

    ``/health`` is not a usable baseline for this block: ``/healthz`` already
    pays the score coverage and the other boot-time blocks, and on a fragmented
    dataset that is most of the response, so the difference between the two
    endpoints measures the whole payload rather than the maintenance read. Two
    confound-free bounds replace it: the cached property the handler calls is a
    mapping read, and the endpoint stays far below the cost a per-request
    measurement would add, whatever else the runner is doing.
    """
    _write_config(tmp_path)
    store, scores = _fragment(tmp_path)
    store.maintain()
    cached = store.maintenance_state()
    scores.close()

    with auth_support.boot(tmp_path) as client:
        stores = client.app.state.stores
        for _ in range(3):
            cached_read = stores.maintenance
        reads = []
        for _ in range(50):
            started = time.perf_counter()
            block = stores.maintenance
            reads.append((time.perf_counter() - started) * 1000.0)
        assert block == cached_read == cached.as_dict(), "the handler reads the cached snapshot"
        served_ms = _p50_ms(client, "/healthz")

    read_ms = statistics.median(reads)
    assert read_ms < _MAINTENANCE_READ_P50_MS, f"the cached read took {read_ms:.3f} ms"
    assert served_ms < _HEALTHZ_CEILING_MS, f"/healthz served in {served_ms:.1f} ms"


# ------------------------------------------------------------------ the verbs


class _AnsweringDaemon:
    """A daemon that answers the liveness probe."""

    profile_id = "default"

    def get(self, path: str) -> dict[str, Any]:
        return {"status": "ok"}


class _TimedOutDaemon:
    """A daemon whose liveness probe ran out of time: nothing was proven."""

    profile_id = "default"

    def get(self, path: str) -> dict[str, Any]:
        try:
            raise httpx.ConnectTimeout("timed out")
        except httpx.ConnectTimeout as exc:
            raise DaemonUnavailableError("cannot reach http://127.0.0.1:7788: timed out") from exc


class _UnbuildableClient:
    """A client the probe cannot even build."""

    profile_id = "default"

    def get(self, path: str) -> dict[str, Any]:
        raise AssertionError("an unbuildable client is never asked")


def test_the_compact_verb_refuses_while_the_daemon_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A rewrite under a live daemon would race its writer; the refusal is the gate."""
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()
    before = _fragment_count(uri)
    monkeypatch.setattr("mnemoseed_local.rest_client.resolve_client", lambda args: _AnsweringDaemon())

    assert main(["maintain", "--compact"]) == 1

    captured = capsys.readouterr()
    assert "running" in captured.err.lower()
    assert "off" in captured.err.lower()
    assert _fragment_count(uri) == before
    assert not maintenance_path(uri).exists(), "a refused run must not report a compaction"


def test_the_compact_verb_refuses_while_the_service_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The gate is the service's own off state, exactly like `migrate`.

    A home whose service was never turned off is not evidence that no daemon is
    running, so the verb refuses before it looks at the endpoint at all.
    """
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch, service_off=False)
    store, scores = _fragment(tmp_path)
    scores.close()
    before = _fragment_count(uri)

    assert main(["maintain", "--compact"]) == 1

    captured = capsys.readouterr()
    assert "service is on" in captured.err.lower()
    assert "off" in captured.err.lower()
    assert _fragment_count(uri) == before
    assert not maintenance_path(uri).exists()


def test_the_compact_verb_refuses_when_the_probe_cannot_be_evaluated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unknown state is not "no daemon": the verb rewrites the dataset."""
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()
    before = _fragment_count(uri)

    def unbuildable(args: Any) -> Any:
        raise RuntimeError("the endpoint record is unreadable")

    monkeypatch.setattr("mnemoseed_local.rest_client.resolve_client", unbuildable)

    assert main(["maintain", "--compact"]) == 1

    captured = capsys.readouterr()
    assert "could not" in captured.err.lower() or "unknown" in captured.err.lower()
    assert _fragment_count(uri) == before, "nothing may be rewritten on an unknown state"
    assert not maintenance_path(uri).exists()


def test_the_compact_verb_refuses_when_the_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A probe that ran out of time proved nothing; a live daemon may be there."""
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()
    before = _fragment_count(uri)
    monkeypatch.setattr("mnemoseed_local.rest_client.resolve_client", lambda args: _TimedOutDaemon())

    assert main(["maintain", "--compact"]) == 1

    assert "could not" in capsys.readouterr().err.lower()
    assert _fragment_count(uri) == before
    assert not maintenance_path(uri).exists()


def test_the_compact_verb_runs_offline_and_prints_the_shape_it_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The attended path with the daemon off — and, after a clean shutdown, no
    endpoint record to verify either: that absence is the off state, not an
    unknown one, so the verb runs instead of refusing."""
    from _ports import LOOPBACK_HOST, unused_loopback_port

    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch, baseurl=f"http://{LOOPBACK_HOST}:{unused_loopback_port()}")
    store, scores = _fragment(tmp_path)
    scores.close()
    assert not (tmp_path / "endpoint.json").exists()

    assert main(["maintain", "--compact"]) == 0

    out = capsys.readouterr().out
    assert "fragments" in out and "->" in out
    assert "live bytes" in out
    assert "tombstones" in out
    assert "wall time" in out
    assert _fragment_count(uri) <= 2
    payload = json.loads(maintenance_path(uri).read_text(encoding="utf-8"))
    assert payload["fragments_before"] == _BATCHES
    assert payload["live_deleted_rows"] == 0


def test_the_compact_log_names_both_sides_and_the_dataset_they_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One dataset, two readings: the pair must say which figure is which.

    The rewritten dataset is the smaller one, so a reader who takes the second
    figure as the starting point gets the direction of the compaction backwards
    and loses what it bought.
    """
    from _ports import LOOPBACK_HOST, unused_loopback_port

    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch, baseurl=f"http://{LOOPBACK_HOST}:{unused_loopback_port()}")
    store, scores = _fragment(tmp_path)
    before = store.refresh_maintenance_state()
    scores.close()

    assert main(["maintain", "--compact"]) == 0

    out = capsys.readouterr().out
    assert "before = the dataset as found" in out
    assert "after = the same dataset rewritten" in out
    payload = json.loads(maintenance_path(uri).read_text(encoding="utf-8"))
    row = next(line for line in out.splitlines() if "live bytes" in line)
    figures = [int(value.replace(",", "")) for value in re.findall(r"([\d,]+) B", row)]
    assert figures == [before.live_bytes, payload["live_bytes"]], (
        f"the pair must run as found -> rewritten, not the other way round: {row}"
    )
    assert figures[1] < figures[0], "this fixture's rewrite shrinks the dataset"
    tombstones = next(line for line in out.splitlines() if "tombstones" in line)
    assert "in served fragments" in tombstones
    assert "in all deletion files on disk" in tombstones


def test_the_compact_log_reports_an_unreadable_after_side_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A post-rewrite reading nobody could take is not the last snapshot's figure.

    The snapshot outlives the process that wrote it, so printing it in the
    after slot would publish another moment's measurement as this run's.
    """
    from _ports import LOOPBACK_HOST, unused_loopback_port

    from mnemoseed_local.cli import main
    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module

    uri = _cli_home(tmp_path, monkeypatch, baseurl=f"http://{LOOPBACK_HOST}:{unused_loopback_port()}")
    store, scores = _fragment(tmp_path)
    scores.close()
    write_maintenance_state(uri, MaintenanceState(live_bytes=999_999_999, live_deleted_rows=777))

    real_stats = driver_module._engine_stats  # noqa: SLF001 - the engine read under test
    reads = {"n": 0}

    def unreadable_after(table: Any) -> Any:
        reads["n"] += 1
        return real_stats(table) if reads["n"] == 1 else {}

    monkeypatch.setattr(driver_module, "_engine_stats", unreadable_after)

    assert main(["maintain", "--compact"]) == 0

    out = capsys.readouterr().out
    assert "999,999,999" not in out, "a cached figure must not stand in for this run's reading"
    row = next(line for line in out.splitlines() if "live bytes" in line)
    assert row.rstrip().endswith("unknown")


def test_the_status_verb_names_the_scope_of_its_tombstone_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The served count and the on-disk count are different questions."""
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    store.maintain()
    store.delete_chunk("c0001")
    before = store.refresh_maintenance_state()
    scores.close()
    assert (before.live_deleted_rows, before.deleted_rows_all_files) == (1, _ROWS // _DELETED_EVERY + 1)

    assert main(["maintain", "--status"]) == 0

    out = capsys.readouterr().out
    assert f"{before.live_deleted_rows:,} in served fragments" in out
    assert f"({before.deleted_rows_all_files:,} in all deletion files on disk)" in out
    assert uri.exists()


def test_the_compact_log_reports_an_unreadable_after_scope_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A wider figure nobody read after the rewrite is not rendered as a change.

    The pair would otherwise read "20 -> unknown in all deletion files on disk",
    which invites a reader to see a movement this run never measured.
    """
    from _ports import LOOPBACK_HOST, unused_loopback_port

    from mnemoseed_local.cli import main
    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module
    from mnemoseed_local.storage.maintenance import DeletionScopes

    _cli_home(tmp_path, monkeypatch, baseurl=f"http://{LOOPBACK_HOST}:{unused_loopback_port()}")
    store, scores = _fragment(tmp_path)
    scores.close()

    real_scopes = driver_module.deletion_row_scopes  # noqa: SLF001 - the walk under test
    reads = {"n": 0}

    def unreadable_after(table: Any, uri: Any = None) -> Any:
        reads["n"] += 1
        return real_scopes(table, uri) if reads["n"] == 1 else DeletionScopes(None, None)

    monkeypatch.setattr(driver_module, "deletion_row_scopes", unreadable_after)

    assert main(["maintain", "--compact"]) == 0

    row = next(line for line in capsys.readouterr().out.splitlines() if "tombstones" in line)
    assert row.rstrip().endswith(f"{len(range(0, _ROWS, _DELETED_EVERY))} -> unknown in served fragments"), (
        row
    )
    assert "all deletion files" not in row


def test_the_status_verb_omits_the_wider_scope_when_the_two_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A home that was never rewritten has one tombstone answer, and says only it.

    The wider figure is published when it differs: printing it beside an
    identical number would suggest two readings where there is one.
    """
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    state = store.refresh_maintenance_state()
    scores.close()
    assert state.live_deleted_rows == state.deleted_rows_all_files == len(range(0, _ROWS, _DELETED_EVERY))
    assert uri.exists()

    assert main(["maintain", "--status"]) == 0

    row = next(line for line in capsys.readouterr().out.splitlines() if "tombstones" in line)
    assert row.rstrip().endswith(f"{state.live_deleted_rows:,} in served fragments"), row
    assert "all deletion files" not in row


def test_a_wider_figure_with_an_unreadable_side_is_not_rendered_as_a_movement() -> None:
    """The pair is a unit of text: half of it is not published as a change.

    The driver reads both scopes in one walk, so this shape reaches the renderer
    only from a measure that could not read the wider scope; the line still must
    not offer "20 -> unknown" as something the run observed.
    """
    from mnemoseed_local.cli import _tombstone_pair  # noqa: SLF001 - the rendered line
    from mnemoseed_local.storage.maintenance import MaintenanceMeasure

    before = MaintenanceMeasure(live_deleted_rows=20, deleted_rows_all_files=20)
    after = MaintenanceMeasure(live_deleted_rows=7, deleted_rows_all_files=None)

    assert _tombstone_pair(before, after) == "20 -> 7 in served fragments"


def test_the_compact_verb_keeps_a_completed_compaction_when_the_snapshot_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The 52 s rewrite is done: a diagnostic file must not report it as a failure."""
    from _ports import LOOPBACK_HOST, unused_loopback_port

    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch, baseurl=f"http://{LOOPBACK_HOST}:{unused_loopback_port()}")
    store, scores = _fragment(tmp_path)
    scores.close()

    def never(temporary: str, path: Path) -> None:
        raise PermissionError("the target is held open")

    monkeypatch.setattr(atomic_file, "_replace_once", never)

    assert main(["maintain", "--compact"]) == 0

    assert _fragment_count(uri) <= 2, "the dataset was compacted"
    assert "snapshot" in capsys.readouterr().err.lower()


def test_the_status_verb_reports_without_a_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A measurement is a read: the operator needs no service, and no patch."""
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()

    assert main(["maintain", "--status"]) == 0

    out = capsys.readouterr().out
    assert "maintenance state:" in out
    assert "chunks.lance" in out
    assert "fragments" in out and str(_BATCHES) in out
    assert "versions" in out
    assert "tombstones" in out
    payload = json.loads(maintenance_path(uri).read_text(encoding="utf-8"))
    assert payload["live_fragments"] == _BATCHES
    assert payload["live_deleted_rows"] == len(range(0, _ROWS, _DELETED_EVERY))
    assert payload["last_compact_at"] is None


def test_the_status_verb_reports_a_home_with_no_dataset_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reporting that nothing has been written is not a reason to write one."""
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    assert not uri.exists()

    assert main(["maintain", "--status"]) == 0

    out = capsys.readouterr().out
    assert "no dataset" in out.lower()
    assert str(uri).replace("\\", "/") in out.replace("\\", "/")
    assert not uri.exists(), "asking for the state must not create the dataset"


def test_the_compact_verb_refuses_a_live_record_with_no_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A recorded process that will not verify is not proof that nothing serves.

    The record is the only thing between this verb and a rewrite under a daemon
    that is merely too busy to answer, so an unverified one refuses.
    """
    from _ports import LOOPBACK_HOST, unused_loopback_port

    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()
    before = _fragment_count(uri)
    _record("recorded-instance", f"http://{LOOPBACK_HOST}:{unused_loopback_port()}")

    assert main(["maintain", "--compact"]) == 1

    assert "could not be read" in capsys.readouterr().err.lower()
    assert _fragment_count(uri) == before
    assert not maintenance_path(uri).exists()


def test_the_compact_verb_refuses_an_instance_that_answers_as_somebody_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Something serves that address, but not the daemon the record names."""
    from _ports import LOOPBACK_HOST, unused_loopback_port
    from fastapi import FastAPI

    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()
    before = _fragment_count(uri)

    app = FastAPI()

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "instance_id": "somebody-else"}

    port = unused_loopback_port()
    with auth_support.live_server(app, port) as base_url:
        assert base_url == f"http://{LOOPBACK_HOST}:{port}"
        _record("recorded-instance", base_url)

        assert main(["maintain", "--compact"]) == 1

    assert "could not be read" in capsys.readouterr().err.lower()
    assert _fragment_count(uri) == before
    assert not maintenance_path(uri).exists()

"""The daemon's automatic compaction loop: when it acts, and how it stops.

Fragment count is the trigger and retained depth is the budget: the loop samples
the cached shape on its own thread, and only then decides. What these tests hold
is that the decision is the design's (T1 fires, T2/T3 hand the work to the
attended verb), that the cadence cannot turn one rewrite into a stream of them,
that a busy store is left alone rather than waited for, and that teardown never
joins a rewrite that outlasts it.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import auth_support
import maintenance_support as fixture
import pytest

from mnemoseed_local.daemon.maintenance import (
    AUTO_FRAGMENT_TRIGGER,
    AUTO_LIVE_BYTES,
    AUTO_RETAINED_VERSIONS,
    MIN_CYCLE_SPACING_S,
    TICK_COOLING,
    TICK_DUE_MANUAL,
    TICK_NOT_DUE,
    TICK_UNKNOWN,
    MaintenanceLoop,
)
from mnemoseed_local.storage.maintenance import (
    BLOCKED_BUSY,
    BLOCKED_DUE_MANUAL,
    MaintenanceMeasure,
    MaintenanceResult,
    MaintenanceState,
    MaintenanceStatus,
)
from mnemoseed_local.util.daemon_executor import DaemonExecutor


def _measured(**overrides: Any) -> MaintenanceMeasure:
    """The shape a tick reads: the trigger reached, the budget clear."""
    fields: dict[str, Any] = {
        "live_fragments": AUTO_FRAGMENT_TRIGGER,
        "retained_versions": 10,
        "live_bytes": 64 * 1024 * 1024,
        "live_deleted_rows": 5,
    }
    fields.update(overrides)
    return MaintenanceMeasure(**fields)


def _state(measured: MaintenanceMeasure, **overrides: Any) -> MaintenanceState:
    return MaintenanceState(**{**asdict(measured), **overrides})


_MEASURED = _measured()


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _done() -> MaintenanceResult:
    return MaintenanceResult(
        MaintenanceStatus.DONE,
        _state(_MEASURED, last_compact_at=1.0, last_compact_s=0.2, fragments_after=1),
    )


def _busy() -> MaintenanceResult:
    return MaintenanceResult(MaintenanceStatus.BUSY, _state(_MEASURED, blocked_reason=BLOCKED_BUSY))


class _FakeStore:
    """The maintenance surface the loop drives, with every decision recorded."""

    def __init__(
        self,
        measured: MaintenanceMeasure,
        results: list[MaintenanceResult] | None = None,
        *,
        parked: threading.Event | None = None,
    ) -> None:
        self.measured = measured
        self.results = list(results or [])
        self.parked = parked
        self.entered = threading.Event()
        self.measures: list[bool] = []
        self.notes: list[MaintenanceStatus | None] = []
        self.lock_timeouts: list[float | None] = []
        self.prunes: list[bool] = []
        self.measured_on: str | None = None

    def measure_maintenance(self, *, shape_only: bool = False) -> MaintenanceMeasure:
        self.measures.append(shape_only)
        self.measured_on = threading.current_thread().name
        return self.measured

    def note_maintenance(
        self, measure: MaintenanceMeasure, *, outcome: MaintenanceStatus | None = None
    ) -> MaintenanceState:
        self.notes.append(outcome)
        return _state(measure, blocked_reason=BLOCKED_DUE_MANUAL if outcome else None)

    def maintain(self, prune: bool = False, *, lock_timeout_s: float | None = None) -> MaintenanceResult:
        self.prunes.append(prune)
        self.lock_timeouts.append(lock_timeout_s)
        if self.parked is not None:
            self.entered.set()
            self.parked.wait(5.0)
            return _done()
        return self.results.pop(0) if self.results else _done()


def _loop(store: Any, clock: _Clock | None = None, **kwargs: Any) -> tuple[MaintenanceLoop, DaemonExecutor]:
    executor = DaemonExecutor(max_workers=1, thread_name_prefix="test-maintain")
    loop = MaintenanceLoop(store, clock=clock or _Clock(), executor=executor, **kwargs)
    return loop, executor


def _tick(loop: MaintenanceLoop) -> Any:
    return loop.tick().result(timeout=10.0)


# ------------------------------------------------------------------- the triggers


def test_a_tick_with_enough_fragments_runs_the_rewrite() -> None:
    store = _FakeStore(_MEASURED)
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is True
        assert tick.reason is None
        assert store.lock_timeouts == [0], "the loop never waits on the write lock"
        assert store.prunes == [True], "the automatic cycle reclaims the depth it compacts"
        assert store.measures == [True], "the tick takes the cheap path, off the request path"
        assert store.measured_on != threading.current_thread().name, (
            "the measurement runs on the loop's own thread"
        )
        assert loop.status()["last_tick_at"] is not None
    finally:
        loop.stop()


def test_a_home_below_the_fragment_trigger_is_left_alone() -> None:
    store = _FakeStore(_measured(live_fragments=AUTO_FRAGMENT_TRIGGER - 1))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_NOT_DUE
        assert store.lock_timeouts == []
        assert store.notes == [None], "a quiet tick still refreshes the cache"
    finally:
        loop.stop()


def test_a_history_past_the_ratified_budget_is_handed_to_the_attended_path() -> None:
    """The cost law is depth, not rows: past the budget the loop must not start."""
    store = _FakeStore(_measured(retained_versions=257))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_DUE_MANUAL
        assert store.lock_timeouts == []
        assert store.notes == [MaintenanceStatus.MANUAL]
    finally:
        loop.stop()


def test_a_dataset_over_the_byte_budget_is_handed_to_the_attended_path() -> None:
    store = _FakeStore(_measured(live_bytes=AUTO_LIVE_BYTES + 1))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_DUE_MANUAL
        assert store.lock_timeouts == []
        assert store.notes == [MaintenanceStatus.MANUAL]
    finally:
        loop.stop()


def test_a_shape_that_cannot_be_read_is_not_compacted() -> None:
    """A budget nobody can read is not a budget that fits."""
    store = _FakeStore(_measured(retained_versions=None))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_UNKNOWN
        assert store.lock_timeouts == []
        assert store.notes == [MaintenanceStatus.MANUAL]
    finally:
        loop.stop()


def test_the_ratified_thresholds_are_the_ones_the_gate_uses() -> None:
    """The numbers are the ratified design, not whatever the constant says."""
    assert AUTO_FRAGMENT_TRIGGER == 64
    assert AUTO_RETAINED_VERSIONS == 256
    assert AUTO_LIVE_BYTES == 2 * 1024**3


def test_the_window_is_reachable_inside_the_ratified_budget() -> None:
    """The gate must be able to fire: a post-prune shape, and the old 64/65 one."""
    shapes = (
        # After a prune: depth is low and the fragments are the trigger.
        _measured(live_fragments=AUTO_FRAGMENT_TRIGGER, retained_versions=3),
        # The shape the previous budget refused: one commit past the trigger.
        _measured(live_fragments=AUTO_FRAGMENT_TRIGGER, retained_versions=65),
    )
    for shape in shapes:
        store = _FakeStore(shape)
        loop, executor = _loop(store)
        try:
            tick = _tick(loop)
        finally:
            loop.stop()

        assert tick.ran is True, f"versions={shape.retained_versions} must be inside the budget"
        assert store.lock_timeouts == [0]


def test_one_version_past_the_ratified_budget_is_handed_to_the_attended_path() -> None:
    store = _FakeStore(_measured(retained_versions=257))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.reason == TICK_DUE_MANUAL
        assert store.notes == [MaintenanceStatus.MANUAL]
    finally:
        loop.stop()


def test_the_budget_boundaries_are_inclusive() -> None:
    store = _FakeStore(_measured(live_fragments=64, retained_versions=256, live_bytes=2 * 1024**3))
    loop, executor = _loop(store)
    try:
        assert _tick(loop).ran is True
    finally:
        loop.stop()


def test_a_tick_never_reads_the_tombstone_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """T4 is observed, not triggered: the tick must not open a deletion file.

    The walk costs a scan per file (43 ms at 64 files, 401 ms at 1,272), which is
    why the automatic path reads only the three numbers the gate uses. A real
    compaction refreshes the count, so this tick is pinned to ``busy``.
    """
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    store, scores = fixture.fragment(tmp_path, batches=70, per_batch=4, deleted_every=14)
    try:
        full = store.refresh_maintenance_state()
        assert full.live_deleted_rows is not None and full.tombstones_at is not None

        def never_walk(self: Any) -> Any:
            raise AssertionError("the automatic tick walked the tombstones")

        monkeypatch.setattr(LanceDbEmbeddedStore, "_deletion_row_scopes", never_walk)
        monkeypatch.setattr(LanceDbEmbeddedStore, "maintain", lambda self, **kwargs: _busy())
        measured = store.measure_maintenance(shape_only=True)
        assert measured.live_fragments == 70
        assert measured.retained_versions is not None and measured.live_bytes is not None
        assert measured.live_deleted_rows is None, "the walk is not part of a cheap measure"
        assert measured.deleted_rows_all_files is None

        loop = MaintenanceLoop(store, clock=_Clock())
        try:
            tick = _tick(loop)
        finally:
            loop.stop()

        assert tick.reason == BLOCKED_BUSY, "the tick decided without the walk"
        cached = store.maintenance_state()
        assert cached.live_deleted_rows == full.live_deleted_rows, "the last full count survives"
        assert cached.deleted_rows_all_files == full.deleted_rows_all_files
        assert cached.tombstones_at == full.tombstones_at, "an unwalked count is not re-dated"
    finally:
        scores.close()


def test_the_cache_discloses_when_the_tombstones_were_counted(tmp_path: Path) -> None:
    """A cheap tick refreshes the shape; the tombstone line keeps its own as-of."""
    store, scores = fixture.fragment(tmp_path)
    try:
        full = store.refresh_maintenance_state()
        assert full.tombstones_at is not None

        cheap = store.measure_maintenance(shape_only=True)
        recorded = store.note_maintenance(cheap)

        assert recorded.tombstones_at == full.tombstones_at, "an unwalked count is not re-dated"
        assert recorded.live_deleted_rows == full.live_deleted_rows
        assert recorded.updated_at is not None
    finally:
        scores.close()


# --------------------------------------------------------------------- the cadence


def test_a_second_tick_inside_the_cooldown_does_nothing() -> None:
    clock = _Clock()
    store = _FakeStore(_MEASURED)
    loop, executor = _loop(store, clock)
    try:
        assert _tick(loop).ran is True

        clock.now += 800.0
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_COOLING
        assert store.lock_timeouts == [0], "the cooldown stops a second rewrite"
    finally:
        loop.stop()


def test_a_tick_after_the_cooldown_runs_again() -> None:
    clock = _Clock()
    store = _FakeStore(_MEASURED)
    loop, executor = _loop(store, clock)
    try:
        assert _tick(loop).ran is True

        clock.now += 800.0
        quiet = _tick(loop)
        assert quiet.ran is False and quiet.reason == TICK_COOLING

        clock.now += 100.0

        assert _tick(loop).ran is True
        assert store.lock_timeouts == [0, 0]
    finally:
        loop.stop()


def test_an_unsupported_store_is_still_quiet_near_the_end_of_the_cooldown() -> None:
    clock = _Clock()
    unsupported = MaintenanceResult(
        MaintenanceStatus.UNSUPPORTED, _state(_MEASURED, blocked_reason="not_supported")
    )
    store = _FakeStore(_MEASURED, [unsupported, _done()])
    loop, executor = _loop(store, clock)
    try:
        assert _tick(loop).reason == "not_supported"

        clock.now += 800.0
        quiet = _tick(loop)

        assert quiet.ran is False and quiet.reason == TICK_COOLING
        assert store.lock_timeouts == [0], "the backoff holds the whole window"

        clock.now += 100.0

        assert _tick(loop).ran is True
    finally:
        loop.stop()


def test_a_deep_home_records_the_attended_reason_in_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop's decision is what ``/healthz`` and ``--status`` print."""
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    store, scores = fixture.fragment(tmp_path, batches=70, per_batch=4, deleted_every=14)
    try:
        monkeypatch.setattr(
            LanceDbEmbeddedStore,
            "_retained_versions",
            lambda self: 257,
        )
        rows = store.row_count
        loop = MaintenanceLoop(store, clock=_Clock())
        try:
            tick = _tick(loop)
        finally:
            loop.stop()

        assert tick.reason == TICK_DUE_MANUAL
        cached = store.maintenance_state()
        assert cached.blocked_reason == BLOCKED_DUE_MANUAL
        assert store.row_count == rows, "nothing was rewritten"
    finally:
        scores.close()


def test_a_cooling_tick_still_refreshes_the_cached_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The health block must not go stale while the loop is quiet.

    The rewrite is pinned to ``busy`` so the shape stays fragmented: a tick that
    compacts leaves nothing to be cooling about on the next one.
    """
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    clock = _Clock()
    store, scores = fixture.fragment(tmp_path, batches=70, per_batch=4, deleted_every=14)
    try:
        store.refresh_maintenance_state()
        monkeypatch.setattr(LanceDbEmbeddedStore, "maintain", lambda self, **kwargs: _busy())
        loop = MaintenanceLoop(store, clock=clock)
        try:
            first = _tick(loop)
            assert first.reason == BLOCKED_BUSY
            quiet_before = store.maintenance_state().live_fragments

            store.upsert_chunk(fixture.stamp(9000), fixture.dense(3), None)
            clock.now += 100.0
            quiet = _tick(loop)

            assert quiet.reason == TICK_COOLING
            assert quiet_before == 70
            assert store.maintenance_state().live_fragments == quiet_before + 1
        finally:
            loop.stop()
    finally:
        scores.close()


def test_the_spacing_floor_outlasts_a_short_cooldown() -> None:
    """A cycle never lands inside the read window even if the cooldown is lowered."""
    clock = _Clock()
    store = _FakeStore(_MEASURED)
    loop, executor = _loop(store, clock, cooldown_s=5.0)
    try:
        assert _tick(loop).ran is True

        clock.now += MIN_CYCLE_SPACING_S / 2
        assert _tick(loop).reason == TICK_COOLING

        clock.now += MIN_CYCLE_SPACING_S
        assert _tick(loop).ran is True
    finally:
        loop.stop()


def test_a_busy_store_is_left_alone_and_retried_after_the_cooldown() -> None:
    clock = _Clock()
    store = _FakeStore(_MEASURED, [_busy(), _done()])
    loop, executor = _loop(store, clock)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == BLOCKED_BUSY
        assert store.lock_timeouts == [0]

        clock.now += 900.0

        assert _tick(loop).ran is True
        assert store.lock_timeouts == [0, 0]
    finally:
        loop.stop()


def test_an_engine_without_compaction_backs_off() -> None:
    clock = _Clock()
    unsupported = MaintenanceResult(
        MaintenanceStatus.UNSUPPORTED, _state(_MEASURED, blocked_reason="not_supported")
    )
    store = _FakeStore(_MEASURED, [unsupported, _done()])
    loop, executor = _loop(store, clock)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == "not_supported"

        clock.now += 900.0

        assert _tick(loop).ran is True
        assert store.lock_timeouts == [0, 0]
    finally:
        loop.stop()


def test_a_standing_decision_is_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A home past the budget would otherwise warn every minute for its whole life."""
    deep = _measured(retained_versions=257)
    store = _FakeStore(deep)
    loop, executor = _loop(store)
    try:
        with caplog.at_level(logging.WARNING, logger="mnemoseed_local.daemon.maintenance"):
            _tick(loop)
            _tick(loop)
            _tick(loop)

        warned = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warned) == 1, f"logged {len(warned)} times for one standing reason"
        assert "maintenance_due_manual" in warned[0].getMessage()
        assert store.notes == [MaintenanceStatus.MANUAL] * 3, "each tick still records the shape"
    finally:
        loop.stop()


def test_a_changed_decision_is_reported_again(caplog: pytest.LogCaptureFixture) -> None:
    """The line follows the decision, not the tick count."""
    store = _FakeStore(_measured(retained_versions=257))
    loop, executor = _loop(store)
    try:
        with caplog.at_level(logging.DEBUG, logger="mnemoseed_local.daemon.maintenance"):
            _tick(loop)
            store.measured = _measured(live_fragments=AUTO_FRAGMENT_TRIGGER - 1)
            _tick(loop)
            store.measured = _measured(retained_versions=257)
            _tick(loop)

        messages = [record.getMessage() for record in caplog.records]
        assert sum("maintenance_due_manual" in message for message in messages) == 2
        assert sum(TICK_NOT_DUE in message for message in messages) == 1
    finally:
        loop.stop()


def test_every_rewrite_reports_itself(caplog: pytest.LogCaptureFixture) -> None:
    """Two cycles are two events: the done line carries that run's numbers."""
    clock = _Clock()
    store = _FakeStore(_MEASURED)
    loop, executor = _loop(store, clock)
    try:
        with caplog.at_level(logging.INFO, logger="mnemoseed_local.daemon.maintenance"):
            _tick(loop)
            clock.now += 900.0
            _tick(loop)

        done = [record for record in caplog.records if "compaction done" in record.getMessage()]
        assert len(done) == 2, "a second cycle must not be silent"
    finally:
        loop.stop()


def test_a_driver_without_the_whole_surface_is_rejected() -> None:
    """A partial driver must be refused where the loop is built, not on every tick."""
    from mnemoseed_local.storage.factory import Stores
    from mnemoseed_local.storage.maintenance import MaintenanceSurface

    class _Partial:
        def measure_maintenance(self, *, shape_only: bool = False) -> MaintenanceMeasure:
            return _measured()

        def maintain(self, *, lock_timeout_s: float | None = None) -> MaintenanceResult:
            return _done()

    assert isinstance(_FakeStore(_measured()), MaintenanceSurface)
    assert not isinstance(_Partial(), MaintenanceSurface)

    stores = Stores(instances={"vector": {"main": _Partial()}}, report=None)  # type: ignore[arg-type]
    assert stores.maintenance_driver is None, "a partial surface never gets a loop"


def test_a_tick_that_arrives_during_a_rewrite_is_the_same_tick() -> None:
    """A deep rewrite outlasts a cadence; the second tick must not queue behind it."""
    parked = threading.Event()
    store = _FakeStore(_MEASURED, parked=parked)
    loop, executor = _loop(store)
    try:
        first = loop.tick()
        assert store.entered.wait(5.0), "the rewrite started"

        second = loop.tick()

        assert second is first, "the running tick is the answer, not a queued one"
        assert store.lock_timeouts == [0]
    finally:
        parked.set()
        loop.stop()


# -------------------------------------------------------------------- the teardown


def test_the_loop_stops_without_waiting_for_a_parked_rewrite() -> None:
    """A 52 s rewrite must not hold a teardown that has 10 s for everything."""
    parked = threading.Event()
    store = _FakeStore(_MEASURED, parked=parked)
    loop, executor = _loop(store)
    try:
        loop.tick()
        assert store.entered.wait(5.0), "the rewrite started"

        started = time.monotonic()
        loop.stop()
        elapsed = time.monotonic() - started

        assert elapsed < 1.0, f"stop waited {elapsed:.2f} s for the rewrite"
        assert store.lock_timeouts == [0], "the abandoned rewrite is still the same call"
    finally:
        parked.set()


# ------------------------------------------------------------- against the engine


def test_a_tick_compacts_a_fragmented_home(tmp_path: Path) -> None:
    """The end-to-end tick: the same neutrality the attended path holds, automatic.

    The fixture builds a shape the ratified budget reaches — 70 fragments inside
    256 retained versions — so this runs the real driver, with no scaffolding.
    """
    clock = _Clock()
    batches, per_batch = 70, 4
    store, scores = fixture.fragment(tmp_path, clock, batches=batches, per_batch=per_batch, deleted_every=14)
    try:
        before_ids = fixture.ids(store)
        before_top = fixture.search(store)
        assert store.measure_maintenance().live_fragments == batches
        rebuilds = store.face_rebuilds

        loop = MaintenanceLoop(store, clock=clock)
        try:
            tick = _tick(loop)
        finally:
            loop.stop()

        assert tick.ran is True
        state = store.maintenance_state()
        assert state.fragments_before == batches
        assert state.fragments_after is not None and state.fragments_after <= 2
        assert state.live_deleted_rows == 0
        assert state.last_compact_at is not None and state.blocked_reason is None

        clock.now += 10.0
        assert fixture.ids(store) == before_ids
        assert fixture.search(store) == before_top
        assert store.face_rebuilds == rebuilds, "the tick adopted its own commit"
        assert store.row_count == fixture.live_rows(batches=batches, per_batch=per_batch, deleted_every=14)
    finally:
        scores.close()


def test_a_cycle_prunes_the_depth_so_the_next_tick_is_not_due(tmp_path: Path) -> None:
    """The cycle resets the depth it just spent, so it keeps its own gate reachable."""
    clock = _Clock()
    batches, per_batch = AUTO_FRAGMENT_TRIGGER, 4
    store, scores = fixture.fragment(tmp_path, clock, batches=batches, per_batch=per_batch, deleted_every=14)
    try:
        before = store.refresh_maintenance_state()
        assert before.live_fragments == AUTO_FRAGMENT_TRIGGER, "the trigger, exactly"
        assert before.retained_versions is not None and before.retained_versions > 2
        assert before.retained_versions <= AUTO_RETAINED_VERSIONS, "inside the budget"

        loop = MaintenanceLoop(store, clock=clock)
        try:
            assert _tick(loop).ran is True
            state = store.maintenance_state()
            clock.now += 900.0
            quiet = _tick(loop)
        finally:
            loop.stop()

        assert state.versions_before == before.retained_versions
        assert state.versions_after is not None and state.versions_after <= 2
        assert state.reclaimed_versions == state.versions_before - state.versions_after
        assert state.reclaimed_versions > 0
        assert state.pruned_at is not None
        assert quiet.ran is False
        assert quiet.reason == TICK_NOT_DUE, "the reset depth leaves nothing to rewrite"
    finally:
        scores.close()


def _manifests(store: Any) -> int:
    """The version records on disk: the depth a prune would reclaim from."""
    directory = os.path.join(store._table_dir(), "_versions")  # noqa: SLF001 - the engine's layout
    return sum(1 for name in os.listdir(directory) if name.endswith(".manifest"))


def test_a_home_past_the_depth_budget_is_reported_and_never_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Out of budget the loop only records the reason: the reclaim is attended."""
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    store, scores = fixture.fragment(tmp_path, batches=70, per_batch=4, deleted_every=14)
    try:
        monkeypatch.setattr(LanceDbEmbeddedStore, "_retained_versions", lambda self: 257)
        rewrites: list[tuple[str, ...]] = []
        real_optimize = type(store._table).optimize  # noqa: SLF001 - fixture surgery

        def spy(table: Any, **kwargs: Any) -> Any:
            rewrites.append(tuple(sorted(kwargs)))
            return real_optimize(table, **kwargs)

        monkeypatch.setattr(type(store._table), "optimize", spy)  # noqa: SLF001
        depth_before = _manifests(store)

        loop = MaintenanceLoop(store, clock=_Clock())
        try:
            tick = _tick(loop)
        finally:
            loop.stop()

        assert tick.ran is False
        assert tick.reason == TICK_DUE_MANUAL
        assert rewrites == [], "an out-of-budget home is never rewritten on its own"
        assert store.maintenance_state().blocked_reason == BLOCKED_DUE_MANUAL
        assert _manifests(store) == depth_before, "nothing was reclaimed"
    finally:
        scores.close()


# ----------------------------------------------------------------- the surface


def _write_config(home: Path) -> Path:
    """A bootable embedded config whose every store lands in the caller's home."""
    home.mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    config.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(home / "chunks.lance").as_posix()}"\ndimensions = {fixture.DIM}\n'
        f'[storage.graph]\npath = "{(home / "cortex.db").as_posix()}"\n'
        f'[storage.graph.instances.isolated]\npath = "{(home / "isolated.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(home / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n'
        '[dream.llm.dream]\ndriver = "stub"\nmodel = "stub"\n',
        encoding="utf-8",
    )
    return config


def test_the_health_block_serves_the_loop_timers_from_memory(tmp_path: Path) -> None:
    """The auto block is the loop's own counters: no measurement in the handler."""
    _write_config(tmp_path)

    with auth_support.boot(tmp_path) as client:
        loop = client.app.state.maintenance_loop
        before = client.get("/healthz").json()["maintenance"]["auto"]
        assert before["enabled"] is True
        assert before["last_tick_at"] is None

        loop.tick().result(timeout=30.0)

        after = client.get("/healthz").json()["maintenance"]["auto"]

    assert after["last_tick_at"] is not None
    assert after["next_tick_at"] is not None


def test_the_health_block_never_measures_even_with_the_auto_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    _write_config(tmp_path)

    def never_measure(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the health endpoint measured the dataset")

    with auth_support.boot(tmp_path) as client:
        loop = client.app.state.maintenance_loop
        loop.tick().result(timeout=30.0)
        monkeypatch.setattr(LanceDbEmbeddedStore, "measure_maintenance", never_measure)

        body = client.get("/healthz").json()

    assert body["maintenance"]["auto"]["last_tick_at"] is not None


def test_teardown_does_not_wait_for_a_parked_rewrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The daemon's own shutdown path, with a rewrite that never returns."""
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    _write_config(tmp_path)
    parked = threading.Event()
    entered = threading.Event()
    real_maintain = LanceDbEmbeddedStore.maintain
    real_refresh = LanceDbEmbeddedStore.measure_maintenance

    def reported_shape(self: Any, *, shape_only: bool = False) -> MaintenanceMeasure:
        return _measured(retained_versions=1)

    def parked_maintain(self: Any, **kwargs: Any) -> Any:
        entered.set()
        parked.wait(30.0)
        return MaintenanceResult(MaintenanceStatus.DONE, MaintenanceState())

    monkeypatch.setattr(LanceDbEmbeddedStore, "measure_maintenance", reported_shape)
    monkeypatch.setattr(LanceDbEmbeddedStore, "maintain", parked_maintain)
    try:
        started = time.monotonic()
        with auth_support.boot(tmp_path) as client:
            client.app.state.maintenance_loop.tick()
            assert entered.wait(10.0), "the rewrite started"
        elapsed = time.monotonic() - started
    finally:
        parked.set()
        monkeypatch.setattr(LanceDbEmbeddedStore, "maintain", real_maintain)
        monkeypatch.setattr(LanceDbEmbeddedStore, "measure_maintenance", real_refresh)

    assert elapsed < 10.0, f"teardown waited {elapsed:.1f} s for a parked rewrite"

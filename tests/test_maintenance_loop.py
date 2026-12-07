"""The daemon's automatic compaction loop: when it acts, and how it stops.

Fragment count is the trigger and retained depth is the budget: the loop samples
the cached shape on its own thread, and only then decides. What these tests hold
is that the decision is the design's (T1 fires, T2/T3 hand the work to the
attended verb), that the cadence cannot turn one rewrite into a stream of them,
that a busy store is left alone rather than waited for, and that teardown never
joins a rewrite that outlasts it.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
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
    MaintenanceResult,
    MaintenanceState,
    MaintenanceStatus,
)
from mnemoseed_local.util.daemon_executor import DaemonExecutor

_MEASURED = MaintenanceState(
    live_fragments=AUTO_FRAGMENT_TRIGGER,
    retained_versions=10,
    live_bytes=64 * 1024 * 1024,
    live_deleted_rows=5,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _done() -> MaintenanceResult:
    return MaintenanceResult(
        MaintenanceStatus.DONE,
        replace(_MEASURED, last_compact_at=1.0, last_compact_s=0.2, fragments_after=1),
    )


def _busy() -> MaintenanceResult:
    return MaintenanceResult(MaintenanceStatus.BUSY, replace(_MEASURED, blocked_reason=BLOCKED_BUSY))


class _FakeStore:
    """The maintenance store surface, with every decision recorded."""

    def __init__(
        self,
        measured: MaintenanceState,
        results: list[MaintenanceResult] | None = None,
        *,
        parked: threading.Event | None = None,
    ) -> None:
        self.measured = measured
        self.results = list(results or [])
        self.parked = parked
        self.entered = threading.Event()
        self.refreshes: list[bool] = []
        self.deferrals = 0
        self.lock_timeouts: list[float | None] = []
        self.measured_on: str | None = None

    def refresh_maintenance_state(self, *, best_effort: bool = False) -> MaintenanceState:
        self.refreshes.append(best_effort)
        self.measured_on = threading.current_thread().name
        return self.measured

    def defer_maintenance(self) -> MaintenanceState:
        self.deferrals += 1
        return replace(self.measured, blocked_reason=BLOCKED_DUE_MANUAL)

    def maintain(self, *, lock_timeout_s: float | None = None) -> MaintenanceResult:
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
        assert store.refreshes == [True], "the loop measures best-effort, off the request path"
        assert store.measured_on != threading.current_thread().name, (
            "the measurement runs on the loop's own thread"
        )
        assert loop.status()["last_tick_at"] is not None
    finally:
        loop.stop()


def test_a_home_below_the_fragment_trigger_is_left_alone() -> None:
    store = _FakeStore(replace(_MEASURED, live_fragments=AUTO_FRAGMENT_TRIGGER - 1))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_NOT_DUE
        assert store.lock_timeouts == []
        assert store.deferrals == 0
    finally:
        loop.stop()


def test_a_deep_history_is_handed_to_the_attended_path() -> None:
    """The cost law is depth, not rows: past the budget the loop must not start."""
    store = _FakeStore(replace(_MEASURED, retained_versions=AUTO_RETAINED_VERSIONS + 1))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_DUE_MANUAL
        assert store.lock_timeouts == []
        assert store.deferrals == 1
    finally:
        loop.stop()


def test_a_dataset_over_the_byte_budget_is_handed_to_the_attended_path() -> None:
    store = _FakeStore(replace(_MEASURED, live_bytes=AUTO_LIVE_BYTES + 1))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_DUE_MANUAL
        assert store.lock_timeouts == []
        assert store.deferrals == 1
    finally:
        loop.stop()


def test_a_shape_that_cannot_be_read_is_not_compacted() -> None:
    """A budget nobody can read is not a budget that fits."""
    store = _FakeStore(replace(_MEASURED, retained_versions=None))
    loop, executor = _loop(store)
    try:
        tick = _tick(loop)

        assert tick.ran is False
        assert tick.reason == TICK_UNKNOWN
        assert store.lock_timeouts == []
        assert store.deferrals == 1
    finally:
        loop.stop()


def test_the_budget_boundaries_are_inclusive() -> None:
    store = _FakeStore(
        replace(
            _MEASURED,
            live_fragments=AUTO_FRAGMENT_TRIGGER,
            retained_versions=AUTO_RETAINED_VERSIONS,
            live_bytes=AUTO_LIVE_BYTES,
        )
    )
    loop, executor = _loop(store)
    try:
        assert _tick(loop).ran is True
    finally:
        loop.stop()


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

        clock.now += 900.0

        assert _tick(loop).ran is True
        assert store.lock_timeouts == [0, 0]
    finally:
        loop.stop()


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
        MaintenanceStatus.UNSUPPORTED, replace(_MEASURED, blocked_reason="not_supported")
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


class _ReportingShape:
    """A store that reports a shape within the budget and acts on the real one.

    The design's pair cannot be built out of an append-only fixture: every
    fragment costs a commit, so a home with 64 fragments carries more than 64
    retained versions and the budget gate hands it to the attended verb (a prune
    is what lowers that depth again). This wrapper states the shape the gate
    reads and lets the test assert what the loop does with it.
    """

    def __init__(self, store: Any, reported: MaintenanceState) -> None:
        self._store = store
        self._reported = reported

    def refresh_maintenance_state(self, *, best_effort: bool = False) -> MaintenanceState:
        return self._reported

    def defer_maintenance(self) -> MaintenanceState:
        return self._store.defer_maintenance()

    def maintain(self, *, lock_timeout_s: float | None = None) -> MaintenanceResult:
        return self._store.maintain(lock_timeout_s=lock_timeout_s)


def test_a_tick_compacts_a_fragmented_home(tmp_path: Path) -> None:
    """The end-to-end tick: the same neutrality the attended path holds, automatic."""
    clock = _Clock()
    batches, per_batch = 70, 4
    store, scores = fixture.fragment(tmp_path, clock, batches=batches, per_batch=per_batch, deleted_every=14)
    try:
        before_ids = fixture.ids(store)
        before_top = fixture.search(store)
        assert store._measure().live_fragments == batches
        rebuilds = store.face_rebuilds
        reported = MaintenanceState(
            live_fragments=batches, retained_versions=10, live_bytes=1, live_deleted_rows=0
        )

        loop = MaintenanceLoop(_ReportingShape(store, reported), clock=clock)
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
        monkeypatch.setattr(LanceDbEmbeddedStore, "_measure", never_measure)

        body = client.get("/healthz").json()

    assert body["maintenance"]["auto"]["last_tick_at"] is not None


def test_teardown_does_not_wait_for_a_parked_rewrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The daemon's own shutdown path, with a rewrite that never returns."""
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    _write_config(tmp_path)
    parked = threading.Event()
    entered = threading.Event()
    real_maintain = LanceDbEmbeddedStore.maintain
    real_refresh = LanceDbEmbeddedStore.refresh_maintenance_state

    def reported_shape(self: Any, *, best_effort: bool = False) -> MaintenanceState:
        return MaintenanceState(live_fragments=64, retained_versions=1, live_bytes=1)

    def parked_maintain(self: Any, **kwargs: Any) -> Any:
        entered.set()
        parked.wait(30.0)
        return MaintenanceResult(MaintenanceStatus.DONE, MaintenanceState())

    monkeypatch.setattr(LanceDbEmbeddedStore, "refresh_maintenance_state", reported_shape)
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
        monkeypatch.setattr(LanceDbEmbeddedStore, "refresh_maintenance_state", real_refresh)

    assert elapsed < 10.0, f"teardown waited {elapsed:.1f} s for a parked rewrite"

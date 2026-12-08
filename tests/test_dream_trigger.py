"""Dream trigger state machine (PRD-02 T1, FR-2.1 / FR-2.4 trigger side).

The trigger consumes ScorePool events and drives one dream lifecycle per
profile: IDLE -> ACCUMULATING -> TRIGGERED -> SNAPSHOTTING -> DREAMING ->
MERGING -> (IDLE | INTERRUPTED -> ...), exactly the design/02 section 2
state diagram. The snapshot is a seam (Snapshotter Protocol); reflect / merge
completion are callback seams that later tasks (T2 snapshot, T3 reflect)
connect. Every public call is O(1) bookkeeping.
"""

from __future__ import annotations

import logging

import pytest

from mnemoseed_local.capture.pool import PoolEvent, PoolEventKind
from mnemoseed_local.dream import DreamState, DreamTrigger, NullSnapshotter, SnapshotResult, TriggerStatus
from mnemoseed_local.storage.ports import TurnRange

_TRIGGER_LOGGER = "mnemoseed_local.dream.trigger"


class _RecordingSnapshotter:
    """Recording snapshot seam stub: captures every snapshot request."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, TurnRange]] = []

    def request(self, profile_id: str, turn_range: TurnRange) -> SnapshotResult:
        self.requests.append((profile_id, turn_range))
        return SnapshotResult(snapshot=None, ok=True)


_PIN_LOST = (
    "the version this read was pinned at (4001) is gone and the re-pin could not be opened:"
    " Version 4001 no longer exists. Was it cleaned up?"
)


class _FailingSnapshotter:
    """Snapshot seam stub that degrades while ``error`` is set, succeeds at None."""

    def __init__(self, error: str | None = _PIN_LOST) -> None:
        self.error = error
        self.requests: list[tuple[str, TurnRange]] = []

    def request(self, profile_id: str, turn_range: TurnRange) -> SnapshotResult:
        self.requests.append((profile_id, turn_range))
        if self.error is None:
            return SnapshotResult(snapshot=None, ok=True)
        return SnapshotResult(snapshot=None, ok=False, error=self.error)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


_DEFAULT_RANGE = TurnRange(0, 3)


def _event(
    kind: PoolEventKind = PoolEventKind.DREAM_TRIGGER,
    profile: str = "p",
    rng: TurnRange = _DEFAULT_RANGE,
    balance: float = 12.0,
    fired: float = 1000.0,
) -> PoolEvent:
    return PoolEvent(
        kind=kind,
        profile_id=profile,
        turn_range=rng,
        balance=balance,
        fired_at=fired,
    )


# ---------------------------------------------------------------- IDLE/ACCUMULATING


def test_first_turn_moves_idle_to_accumulating() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap)
    trigger.notify_activity("p")
    assert trigger.status("p").state is DreamState.ACCUMULATING
    assert snap.requests == []


def test_repeated_turns_stay_accumulating() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter())
    trigger.notify_activity("p")
    trigger.notify_activity("p")
    assert trigger.status("p").state is DreamState.ACCUMULATING


# ---------------------------------------------------------------- trigger lifecycle


def test_pool_event_requests_snapshot_with_event_range() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger.handle_event(_event(rng=TurnRange(2, 7)))
    assert snap.requests == [("p", TurnRange(2, 7))]
    assert trigger.status("p").state is DreamState.SNAPSHOTTING


def test_snapshot_ready_moves_to_dreaming() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    assert trigger.status("p").state is DreamState.DREAMING


def test_reflect_complete_moves_to_merging() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.on_reflect_complete("p")
    assert trigger.status("p").state is DreamState.MERGING


def test_merge_committed_returns_to_idle() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.on_reflect_complete("p")
    trigger.on_merge_committed("p")
    assert trigger.status("p").state is DreamState.IDLE


def test_dream_failed_resets_in_flight_dream() -> None:
    """A dream attempt that ended without committing (reflect/merge degraded)
    resets the in-flight bookkeeping so a retried event can launch again."""
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    assert trigger.status("p").state is DreamState.DREAMING
    trigger.on_dream_failed("p")
    status = trigger.status("p")
    assert status.state is DreamState.ACCUMULATING
    assert status.current_range is None
    # a retried event launches a fresh dream immediately
    trigger.handle_event(_event(rng=TurnRange(0, 3)))
    assert trigger.status("p").state is DreamState.SNAPSHOTTING


def test_dream_failed_is_noop_when_nothing_in_flight() -> None:
    """The failure seam never disturbs a profile with no dream in flight."""
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter())
    trigger.on_dream_failed("p")  # no profile record at all
    trigger.notify_activity("p")
    trigger.on_dream_failed("p")  # accumulating, nothing in flight
    assert trigger.status("p").state is DreamState.ACCUMULATING


def test_happy_path_completion_order() -> None:
    """The seam fakes record snapshot -> snapshot-ready -> reflect -> merge."""
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger.handle_event(_event(rng=TurnRange(0, 5)))
    assert snap.requests == [("p", TurnRange(0, 5))]
    assert trigger.status("p").state is DreamState.SNAPSHOTTING
    trigger.on_snapshot_ready("p")
    assert trigger.status("p").state is DreamState.DREAMING
    trigger.on_reflect_complete("p")
    assert trigger.status("p").state is DreamState.MERGING
    trigger.on_merge_committed("p")
    assert trigger.status("p").state is DreamState.IDLE


def test_trigger_binds_as_callable_pool_sink() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger(_event())
    assert snap.requests == [("p", TurnRange(0, 3))]


# ---------------------------------------------------------------- forced consolidation


def test_forced_consolidation_launches_from_idle() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event(kind=PoolEventKind.FORCED_CONSOLIDATION, rng=TurnRange(0, 9)))
    assert trigger.status("p").state is DreamState.SNAPSHOTTING


def test_forced_during_dream_queues_not_aborts() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger.handle_event(_event(rng=TurnRange(0, 3)))
    trigger.on_snapshot_ready("p")
    trigger.handle_event(_event(kind=PoolEventKind.FORCED_CONSOLIDATION, rng=TurnRange(4, 9)))
    # the running dream is not aborted and no second snapshot is requested
    assert trigger.status("p").state is DreamState.DREAMING
    assert snap.requests == [("p", TurnRange(0, 3))]
    assert trigger.status("p").pending_queue == 1
    # the dream in flight finishes its scope; the forced event drives a new range
    trigger.on_reflect_complete("p")
    trigger.on_merge_committed("p")
    assert snap.requests == [("p", TurnRange(0, 3)), ("p", TurnRange(4, 9))]
    assert trigger.status("p").state is DreamState.SNAPSHOTTING


def test_pool_event_during_snapshotting_queues() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger.handle_event(_event(rng=TurnRange(0, 3)))
    trigger.handle_event(_event(rng=TurnRange(5, 8)))
    assert snap.requests == [("p", TurnRange(0, 3))]
    assert trigger.status("p").state is DreamState.SNAPSHOTTING
    assert trigger.status("p").pending_queue == 1


def test_pool_event_while_interrupted_queues_not_abort() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.notify_activity("p")
    trigger.handle_event(_event(kind=PoolEventKind.FORCED_CONSOLIDATION, rng=TurnRange(5, 9)))
    assert trigger.status("p").pending_queue == 1


# ---------------------------------------------------------------- interruption


def test_interrupt_mid_dream() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.notify_activity("p")
    assert trigger.status("p").state is DreamState.INTERRUPTED


def test_interrupt_mid_merge() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.on_reflect_complete("p")
    trigger.notify_activity("p")
    assert trigger.status("p").state is DreamState.INTERRUPTED


def test_interrupted_background_reflection_resumes_merging() -> None:
    """Write-back completion edge: INTERRUPTED --(reflect complete)--> MERGING."""
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.notify_activity("p")
    trigger.on_reflect_complete("p")
    assert trigger.status("p").state is DreamState.MERGING


def test_interrupted_merge_commit_finishes_dream() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.on_reflect_complete("p")
    trigger.notify_activity("p")
    trigger.on_merge_committed("p")
    assert trigger.status("p").state is DreamState.IDLE


def test_interrupted_moves_to_accumulating_on_new_turn() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.notify_activity("p")
    trigger.notify_activity("p")
    assert trigger.status("p").state is DreamState.ACCUMULATING


def test_background_dream_completes_after_re_accumulation() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.notify_activity("p")  # DREAMING -> INTERRUPTED
    trigger.notify_activity("p")  # INTERRUPTED -> ACCUMULATING, dream still running
    trigger.on_reflect_complete("p")  # background reflection done -> write-back
    assert trigger.status("p").state is DreamState.MERGING
    trigger.on_merge_committed("p")
    assert trigger.status("p").state is DreamState.IDLE


def test_new_event_while_background_dream_in_flight_queues() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger.handle_event(_event())
    trigger.on_snapshot_ready("p")
    trigger.notify_activity("p")
    trigger.notify_activity("p")  # ACCUMULATING + background dream in flight
    snap.requests.clear()
    trigger.handle_event(_event(rng=TurnRange(6, 9)))
    assert snap.requests == []
    assert trigger.status("p").pending_queue == 1


# ---------------------------------------------------------------- turn_range passthrough


def test_turn_range_passthrough_forced() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger.handle_event(_event(kind=PoolEventKind.FORCED_CONSOLIDATION, rng=TurnRange(10, 20)))
    assert snap.requests == [("p", TurnRange(10, 20))]
    assert trigger.status("p").current_range == TurnRange(10, 20)


def test_turn_range_passthrough_after_reaccumulation() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger.handle_event(_event(rng=TurnRange(0, 3)))
    trigger.on_snapshot_ready("p")
    trigger.handle_event(_event(rng=TurnRange(7, 9)))
    trigger.on_reflect_complete("p")
    trigger.on_merge_committed("p")
    assert snap.requests[-1] == ("p", TurnRange(7, 9))


# ---------------------------------------------------------------- manual-first (FR-2.8)


def test_auto_trigger_false_records_pending_manual_only() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=False)
    trigger.notify_activity("p")
    trigger.handle_event(_event())
    trigger.handle_event(_event(kind=PoolEventKind.FORCED_CONSOLIDATION, rng=TurnRange(5, 8)))
    assert snap.requests == []
    assert trigger.status("p").state is DreamState.ACCUMULATING
    assert trigger.status("p").pending_manual == 2


def test_auto_trigger_constructor_default_is_true() -> None:
    """The shipped product default is pinned: a trigger constructed without the
    kwarg launches on the first pool event — manual-first is an explicit
    opt-out (``auto_trigger=False``), never a silent fallback."""
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap)
    trigger.handle_event(_event())
    assert snap.requests == [("p", TurnRange(0, 3))]
    assert trigger.status("p").state is DreamState.SNAPSHOTTING


def test_dream_once_runs_exactly_one_manual_cycle() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=False)
    trigger.handle_event(_event(rng=TurnRange(0, 3)))
    trigger.handle_event(_event(rng=TurnRange(6, 9)))
    assert trigger.status("p").pending_manual == 2
    assert trigger.dream_once("p") is True
    assert snap.requests == [("p", TurnRange(0, 3))]
    assert trigger.status("p").state is DreamState.SNAPSHOTTING
    # a running dream never overlaps a manual run
    assert trigger.dream_once("p") is False
    # completing the cycle lets the next manual run consume the remaining event
    trigger.on_snapshot_ready("p")
    trigger.on_reflect_complete("p")
    trigger.on_merge_committed("p")
    assert trigger.dream_once("p") is True
    assert snap.requests == [("p", TurnRange(0, 3)), ("p", TurnRange(6, 9))]


def test_dream_once_without_pending_is_no_op() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=False)
    assert trigger.dream_once("p") is False
    assert trigger.status("p").state is DreamState.IDLE


# ---------------------------------------------------------------- one-dream-at-a-time


def test_overlapping_trigger_while_dreaming_queues_one_dream_at_a_time() -> None:
    snap = _RecordingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    trigger.handle_event(_event(rng=TurnRange(0, 3)))
    trigger.on_snapshot_ready("p")
    trigger.handle_event(_event(rng=TurnRange(4, 7)))
    assert snap.requests == [("p", TurnRange(0, 3))]
    assert trigger.status("p").pending_queue == 1
    trigger.on_reflect_complete("p")
    trigger.on_merge_committed("p")
    assert snap.requests == [("p", TurnRange(0, 3)), ("p", TurnRange(4, 7))]


# ---------------------------------------------------------------- isolation + status


def test_multi_profile_isolation() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.notify_activity("a")
    trigger.handle_event(_event(profile="a"))
    trigger.on_snapshot_ready("a")
    trigger.on_reflect_complete("a")
    trigger.handle_event(_event(profile="b"))
    assert trigger.status("a").state is DreamState.MERGING
    assert trigger.status("b").state is DreamState.SNAPSHOTTING
    trigger.on_merge_committed("a")
    assert trigger.status("a").state is DreamState.IDLE
    assert trigger.status("b").state is DreamState.SNAPSHOTTING
    assert trigger.status("a").pending_queue == 0


def test_profile_notices_are_independent() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event(profile="a"))
    trigger.on_snapshot_ready("a")
    trigger.notify_activity("a")  # interrupts only profile a
    trigger.handle_event(_event(profile="b"))
    trigger.on_snapshot_ready("b")
    assert trigger.status("a").state is DreamState.INTERRUPTED
    assert trigger.status("b").state is DreamState.DREAMING


def test_status_observability() -> None:
    trigger = DreamTrigger(snapshotter=_RecordingSnapshotter(), auto_trigger=True)
    ev = _event(rng=TurnRange(1, 4))
    trigger.handle_event(ev)
    status = trigger.status("p")
    assert isinstance(status, TriggerStatus)
    assert status.profile_id == "p"
    assert status.state is DreamState.SNAPSHOTTING
    assert status.pending_queue == 0
    assert status.pending_manual == 0
    assert status.last_event is ev
    assert status.current_range == TurnRange(1, 4)
    # unknown profiles report a neutral idle snapshot, never an error
    assert trigger.status("ghost").state is DreamState.IDLE


def test_null_snapshotter_advances_state_without_recording() -> None:
    trigger = DreamTrigger(snapshotter=NullSnapshotter(), auto_trigger=True)
    trigger.handle_event(_event())
    assert trigger.status("p").state is DreamState.SNAPSHOTTING


# ---------------------------------------------------------------- lost snapshot pin
#
# A failed snapshot request (a lost pin, a storage fault) sends the dream back to
# ACCUMULATING. Left silent, a dream that stopped launching looks exactly like a
# quiet profile, so the loss is reported — once per standing reason, because the
# scheduler keeps retrying the same window.


def test_a_lost_snapshot_pin_warns_and_degrades_to_accumulating(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The degradation is unchanged; it now leaves the reason behind."""
    snap = _FailingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    with caplog.at_level(logging.WARNING, logger=_TRIGGER_LOGGER):
        trigger.handle_event(_event())

    assert snap.requests == [("p", _DEFAULT_RANGE)]
    warned = _warnings(caplog)
    assert len(warned) == 1, f"a lost pin must warn once, logged {len(warned)}"
    assert "profile p" in warned[0]
    assert _PIN_LOST in warned[0]

    status = trigger.status("p")
    assert status.state is DreamState.ACCUMULATING
    assert status.current_range is None


def test_a_standing_lost_pin_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    """Three attempts at the same lost pin are one standing condition."""
    snap = _FailingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    with caplog.at_level(logging.WARNING, logger=_TRIGGER_LOGGER):
        for _ in range(3):
            trigger.handle_event(_event())
            assert trigger.status("p").state is DreamState.ACCUMULATING

    assert snap.requests == [("p", _DEFAULT_RANGE)] * 3, "every attempt still reaches the seam"
    warned = _warnings(caplog)
    assert len(warned) == 1, f"logged {len(warned)} times for one standing reason"


def test_a_changed_lost_pin_reason_warns_again(caplog: pytest.LogCaptureFixture) -> None:
    """The line follows the reason, not the attempt count."""
    snap = _FailingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    with caplog.at_level(logging.WARNING, logger=_TRIGGER_LOGGER):
        trigger.handle_event(_event())
        trigger.handle_event(_event())
        snap.error = "disk full while writing the snapshot"
        trigger.handle_event(_event())

    warned = _warnings(caplog)
    assert len(warned) == 2, f"logged {len(warned)} times for two reasons"
    assert "disk full while writing the snapshot" in warned[-1]


def test_a_pin_that_recovers_is_reported_again_when_lost(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reason that stopped standing is not standing any more."""
    snap = _FailingSnapshotter()
    trigger = DreamTrigger(snapshotter=snap, auto_trigger=True)
    with caplog.at_level(logging.WARNING, logger=_TRIGGER_LOGGER):
        trigger.handle_event(_event())  # lost, warns
        snap.error = None
        trigger.handle_event(_event())  # captured
        assert trigger.status("p").state is DreamState.SNAPSHOTTING
        trigger.on_snapshot_ready("p")
        trigger.on_reflect_complete("p")
        trigger.on_merge_committed("p")
        snap.error = _PIN_LOST
        trigger.handle_event(_event())  # lost again, warns again

    assert len(_warnings(caplog)) == 2

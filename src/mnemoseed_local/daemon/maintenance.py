"""The daemon's automatic compaction loop: a tick decides, its thread rewrites.

Fragment count is the trigger, but depth and size are the budget: the cost of a
compaction follows the version history, not the rows, so a deep or a large home
is handed to the attended verb instead of being rewritten on a timer. A tick
samples the cached shape and decides; the measurement and the rewrite run on
this loop's own thread, never on the event loop and never on a request.

The loop owns no sqlite handle — it drives the vector dataset and one JSON file
— so it runs without a storage claim. Its executor is closed without waiting: an
in-flight rewrite is abandoned to the process, which is safe because the engine's
commit is transactional.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Protocol

from mnemoseed_local.storage.maintenance import (
    BLOCKED_DUE_MANUAL,
    MaintenanceResult,
    MaintenanceState,
    MaintenanceStatus,
    blocked_reason,
)
from mnemoseed_local.util.daemon_executor import DaemonExecutor

logger = logging.getLogger(__name__)

#: T1: how many live fragments make a rewrite worth its hold.
AUTO_FRAGMENT_TRIGGER = 64

#: T2: the version depth the automatic path may spend. Deeper histories are the
#: attended verb's work — the cost of one compaction follows this number.
AUTO_RETAINED_VERSIONS = 64

#: T3: the live size the automatic path may spend.
AUTO_LIVE_BYTES = 2 * 1024 * 1024 * 1024

#: How often the loop looks. The cadence is a bound on how long a fragmented
#: home keeps paying for it, not a schedule for rewriting.
MAINTENANCE_TICK_S = 60.0

#: How long the loop stays quiet after an attempt, whatever its outcome: one
#: cycle per quarter hour.
MAINTENANCE_COOLDOWN_S = 900.0

#: The floor between two cycles, in seconds: a recall read window opens and
#: closes inside it, so a cycle never lands inside a read that is already open.
MIN_CYCLE_SPACING_S = 20.0

#: Why a tick left the dataset alone. The budget reasons come from the snapshot's
#: own vocabulary, so the cache and the tick report the same state.
TICK_NOT_DUE = "not_due"
TICK_COOLING = "cooling_down"
TICK_UNKNOWN = "unknown_shape"
TICK_DUE_MANUAL = BLOCKED_DUE_MANUAL


class MaintenanceStore(Protocol):
    """The store surface the loop drives (structural: keeps the driver out)."""

    def refresh_maintenance_state(self, *, best_effort: bool = False) -> MaintenanceState: ...

    def defer_maintenance(self) -> MaintenanceState: ...

    def maintain(self, *, lock_timeout_s: float | None = None) -> MaintenanceResult: ...


@dataclass(frozen=True)
class MaintenanceTick:
    """What one tick decided; ``reason`` says why it did not rewrite."""

    ran: bool
    reason: str | None = None
    result: MaintenanceResult | None = None


def due(state: MaintenanceState) -> bool:
    """T1: enough fragments that a rewrite is worth its hold."""
    return state.live_fragments is not None and state.live_fragments >= AUTO_FRAGMENT_TRIGGER


def budget_failure(state: MaintenanceState) -> str | None:
    """T2/T3: why this shape may not be spent automatically, or ``None`` if it may.

    An unreadable budget is not an affordable one: a depth nobody measured is
    exactly the case the attended verb exists for.
    """
    if state.retained_versions is None or state.live_bytes is None:
        return TICK_UNKNOWN
    if state.retained_versions > AUTO_RETAINED_VERSIONS or state.live_bytes > AUTO_LIVE_BYTES:
        return TICK_DUE_MANUAL
    return None


class MaintenanceLoop:
    """The daemon's own compaction cadence."""

    def __init__(
        self,
        store: MaintenanceStore,
        *,
        clock: Callable[[], float] | None = None,
        tick_s: float = MAINTENANCE_TICK_S,
        cooldown_s: float = MAINTENANCE_COOLDOWN_S,
        executor: DaemonExecutor | None = None,
    ) -> None:
        self._store = store
        self._clock = clock if clock is not None else time.time
        self._tick_s = tick_s
        self._wait_s = max(cooldown_s, MIN_CYCLE_SPACING_S)
        self._executor = (
            executor
            if executor is not None
            else DaemonExecutor(max_workers=1, thread_name_prefix="mnemoseed-maintain")
        )
        self._enabled = True
        self._last_attempt_at: float | None = None
        self._last_tick_at: float | None = None
        self._next_tick_at: float | None = None
        self._inflight: Future[MaintenanceTick] | None = None

    def status(self) -> dict[str, Any]:
        """The loop's own timers, as the health surface reports them.

        Nothing here measures the dataset: these are this process's counters.
        """
        return {
            "enabled": self._enabled,
            "last_tick_at": self._last_tick_at,
            "next_tick_at": self._next_tick_at,
        }

    def tick(self) -> Future[MaintenanceTick]:
        """Schedule one tick on the loop's thread.

        A tick that arrives while a rewrite is still running is the same tick:
        a deep compaction outlasts a cadence, and queueing behind it would only
        stack decisions on a shape that is about to change.
        """
        if self._inflight is not None and not self._inflight.done():
            return self._inflight
        future = self._executor.submit(self.run_tick)
        future.add_done_callback(self._settle)
        self._inflight = future
        return future

    def run_tick(self) -> MaintenanceTick:
        """One tick on the maintenance thread: measure, decide, maybe rewrite."""
        now = self._clock()
        self._last_tick_at = now
        measured = self._store.refresh_maintenance_state(best_effort=True)
        if not due(measured):
            return MaintenanceTick(False, TICK_NOT_DUE)
        if self._cooling(now):
            return MaintenanceTick(False, TICK_COOLING)
        blocked = budget_failure(measured)
        if blocked is not None:
            self._store.defer_maintenance()
            logger.warning(
                "compaction left to the attended verb (%s): fragments=%s versions=%s bytes=%s",
                blocked,
                measured.live_fragments,
                measured.retained_versions,
                measured.live_bytes,
            )
            return MaintenanceTick(False, blocked)
        self._last_attempt_at = now
        result = self._store.maintain(lock_timeout_s=0)
        ran = result.status is MaintenanceStatus.DONE
        reason = blocked_reason(result.status)
        if ran:
            logger.info(
                "compaction done in %.2f s: %s -> %s fragments",
                result.state.last_compact_s or 0.0,
                result.state.fragments_before,
                result.state.fragments_after,
            )
        else:
            logger.warning("compaction did not run (%s); the next cycle retries", reason)
        return MaintenanceTick(ran, reason, result)

    async def run_forever(self) -> None:
        """Tick every interval; the first tick is one interval after boot.

        Nothing compacts during boot or inside the lifespan: the cadence is what
        keeps a fragmented home bounded, and a boot has its own budget.
        """
        try:
            while True:
                self._next_tick_at = self._clock() + self._tick_s
                await asyncio.sleep(self._tick_s)
                if not self._enabled:
                    return
                try:
                    self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("maintenance tick could not be scheduled")
        finally:
            self.stop()

    def stop(self) -> None:
        """Stop the loop: drop the queued tick and close the executor unwaited.

        A rewrite that is already running is abandoned, not joined: the daemon's
        teardown budget does not include a multi-second engine commit, and an
        interrupted commit leaves the dataset readable for the next boot.
        """
        self._enabled = False
        self._next_tick_at = None
        if self._inflight is not None:
            self._inflight.cancel()
        self._executor.close(timeout=0)

    def _cooling(self, now: float) -> bool:
        """True inside the quiet window that follows an attempt."""
        if self._last_attempt_at is None:
            return False
        return now - self._last_attempt_at < self._wait_s

    @staticmethod
    def _settle(future: Future[MaintenanceTick]) -> None:
        """Report a tick that raised; nothing else consumes the future."""
        if future.cancelled():
            return
        error = future.exception()
        if error is not None:
            logger.error("maintenance tick failed; the next tick retries", exc_info=error)

"""MnemoSeed Local daemon — FastAPI core, A2 local MVP trim.

Boot sequence: load config (loopback-only baseurl) -> build stores (drivers run
their schema migrations at construction) -> capability gate -> serve. The
surface is deliberately small:

- capture write endpoints (/ingest, /session/end, /flush),
- recall/read endpoints (/memory/*),
- the manual dream surface (/memory/dream_once),
- config get/set/rollback over ConfigWriteService (/api/v1/config),
- /healthz liveness + /api/v1/audit read.

The HTTP surface is credential-gated: one default-deny ASGI middleware
(``daemon/auth.py``) refuses every caller that cannot present the daemon
credential, the liveness probes and the enumerated console documents being the
only open paths. NO identity/accounts: the daemon binds loopback by default and
a non-loopback baseurl is rejected at boot; every memory route takes an explicit
profile_id (never guessed, D5 isolation).
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future as ConcurrentFuture
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, ClassVar, cast
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.staticfiles import StaticFiles

from mnemoseed_local import __version__, daemon_state
from mnemoseed_local.capture import (
    ScoringPipeline,
    StrippingPipeline,
    TurnScorer,
    TurnSegmenter,
    WritingPipeline,
)
from mnemoseed_local.capture.pool import PoolEvent, ScorePool
from mnemoseed_local.capture.stamper import WriteContext
from mnemoseed_local.config import Config, load_config
from mnemoseed_local.configwrite.routes import router as configwrite_router
from mnemoseed_local.configwrite.service import ConfigWriteService
from mnemoseed_local.credential import LocalFileTokenVerifier, TokenVerifier, issue_credential
from mnemoseed_local.daemon.actor import resolve_actor
from mnemoseed_local.daemon.auth import (
    CONSOLE_STATIC_DIR,
    auth_middleware,
    console_documents,
)
from mnemoseed_local.daemon.idle_flush import IdleFlushSweeper
from mnemoseed_local.daemon.ingest import router as ingest_router
from mnemoseed_local.daemon.ingest_queue import IngestQueue
from mnemoseed_local.daemon.ingest_recovery import queue_drain_fn, recover_pending
from mnemoseed_local.daemon.maintenance import MaintenanceLoop
from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.daemon.memory import router as memory_router
from mnemoseed_local.daemon.observability import Observability
from mnemoseed_local.daemon.secrets_routes import LazySecretStore
from mnemoseed_local.daemon.secrets_routes import router as secrets_router
from mnemoseed_local.decay import DecaySweeper
from mnemoseed_local.decay.rebuild import rebuild_pin_weights
from mnemoseed_local.dream import (
    DeltaPacker,
    DreamPipeline,
    DreamScheduler,
    DreamTrigger,
    FileSnapshotter,
    Merger,
    ReflectOrchestrator,
    Snapshot,
    TokenLedger,
    TripleVerifier,
    nominate,
    resume_boundary,
)
from mnemoseed_local.dream.pipeline import ExtractFailure, RunCompletion
from mnemoseed_local.dream.readiness import NO_ROUTE_DETAIL, DreamRouteReadiness
from mnemoseed_local.endpoint import EndpointRecord, clear_endpoint, write_endpoint
from mnemoseed_local.llm import RoleRouter
from mnemoseed_local.llm.routes import router as llm_router
from mnemoseed_local.llm.types import (
    ChatResult,
    DreamLLM,
    HealthReport,
    LLMDriverInfo,
    LLMError,
    LLMUnavailable,
)
from mnemoseed_local.mcp_gateway.http_transport import router as mcp_router
from mnemoseed_local.retrieve.cues import CueConfig, _is_tool_name, extract_cues
from mnemoseed_local.schema.stamp import CognitiveTier
from mnemoseed_local.schema.turn import ProfileArchiveRequest, ProfileCreateRequest, Turn, TurnRole
from mnemoseed_local.secrets.store import SecretStore
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.ports import (
    AuditEntry,
    AuditFilter,
    CapabilityIssue,
    GraphStore,
    Page,
    StorageError,
    StoredProfile,
)
from mnemoseed_local.util.daemon_executor import DaemonExecutor
from mnemoseed_local.util.process_memory import process_commit_mb

logger = logging.getLogger("mnemoseed_local.daemon")

# The durable daemon.log is append-forever; bound it at boot. Boot-time
# rotation keeps the hot path untouched — the watchdog fire path opens the file
# by NAME (append), so it keeps working across a rotation, and the handler needs
# no mid-run swap (no rename-while-open race). Tradeoff: within one daemon
# lifetime the live file grows unbounded (the hot path never rotates); the bound
# is per boot cycle — each boot rotates at most one ~cap-sized generation, so disk
# usage is bounded at the next boot.
_DAEMON_LOG_MAX_BYTES = 20 * 1024 * 1024

# The dream role the reflect boundary runs (A2 MVP), and the B1 ensemble
# verify judging seat (design/01 decision 1): roles stay pipeline-internal
# params so a future deep/short split can re-open them. The B5 vote seat B's
# independent generator role (dream_vote) has no factory route; the daemon
# falls back to the dream_verifier judging route (still a distinct model from
# A) when it is unconfigured, so vote never degenerates into a same-model pass.
_REFLECT_ROLE = "dream"
_VERIFIER_ROLE = "dream_verifier"
_VOTE_ROLE = "dream_vote"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

# F2 根治 (PRD-B2.3 append) + B6 (W-C): the bounded stop waits for a wedged
# in-flight dream chain and for the capture drain lane. Worst-case teardown
# budget: dream stop wait (5s) + retriever close (2s) + drain stop wait (2s)
# + store close (~1s) ≈ 10s total — a ~1s margin under the watchdog's
# refused-grace kill window (~10s grace + 1s probe interval).
DREAM_STOP_TIMEOUT_S = 5.0
# DRAIN_STOP_TIMEOUT_S is a WHOLE-QUEUE budget on the single drain worker:
# every buffered session competes for the same 2s window, so a large backlog
# can push tail sessions past the deadline and abandon them. Accepted boundary:
# the host-side B2.2 replay re-posts an abandoned tail on the next session, so
# a graceful restart never permanently loses data (no per-drain knob, KISS).
DRAIN_STOP_TIMEOUT_S = 2.0


def _is_loopback_host(host: str | None) -> bool:
    if host is None:
        return False
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


class _UnavailableLLM:
    """Boot-safe deferred dream LLM (FR-2.6).

    Used when the configured dream route cannot be materialized at boot
    (unknown driver name, or a driver construction failure): boot must never
    crash on a broken route. Dreams stay capture-only — ``chat`` degrades
    through the typed ``LLMUnavailable`` path the reflect boundary already
    handles, and ``check`` reports the reason without raising.
    """

    info: ClassVar[LLMDriverInfo] = LLMDriverInfo(
        name="unavailable",
        description="deferred route: the configured dream driver failed to build",
    )

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def chat(self, *, system: str, user: str) -> ChatResult:
        del system
        raise LLMUnavailable(self._reason)

    def check(self) -> HealthReport:
        return HealthReport(ok=False, detail={"error": self._reason})


#: One honest boot line when no dream route is bound anywhere: capture/recall
#: and the storage layers are unaffected; dreams wait for a binding.
DREAM_NOT_CONFIGURED_NOTICE = (
    "dream not configured; capture/recall unaffected; dreams deferred until a model is bound"
)


def _resolve_boot_llm(router: RoleRouter, role: str, broken_warning: str) -> DreamLLM:
    """Shared boot-safe role resolution: a configured-but-broken route warns
    and degrades typed (FR-2.6); an absent route is normal dormancy (no
    factory route) — the boot notice covers it, so it stays quiet here."""
    try:
        return router.resolve(role)
    except LLMError as exc:
        if role in router.roles():
            logger.warning(broken_warning, exc)
        return _UnavailableLLM(str(exc))


def _build_dream_llm(router: RoleRouter) -> DreamLLM:
    """Materialize the dream-pipeline LLM from the configured routes.

    Resolution performs no network I/O (drivers construct lazy HTTP clients),
    so boot stays fast with or without keys. A route that cannot be built
    (unknown driver, bad params) degrades typed to a deferred LLM instead of
    crashing boot; the reflect boundary then reports ``llm_unavailable`` and
    the snapshot stays journaled (FR-2.6).
    """
    return _resolve_boot_llm(
        router,
        _REFLECT_ROLE,
        "dream route unavailable at boot (%s); dreams degrade to capture-only until the route is fixed",
    )


def _build_verifier_llm(router: RoleRouter) -> DreamLLM:
    """Materialize the ensemble verify judging seat (B1), same degrade-typed
    boot discipline as the dream route. A broken verifier route never crashes
    boot and never blocks a dream: the verify phase falls back to the
    unverified reflect result with an audit record (design/01 decision 1)."""
    return _resolve_boot_llm(
        router,
        _VERIFIER_ROLE,
        "verifier route unavailable at boot (%s); ensemble verify falls back to A's original reflect",
    )


def _build_vote_llm(router: RoleRouter) -> DreamLLM:
    """Materialize the B5 vote seat B's generator route (independent of A).

    Vote is a second full generation over the same delta, so seat B needs its
    own route — never A's model and never the cheaper judge model re-used as a
    generator. The dedicated ``dream_vote`` route is commonly unconfigured:
    fall back to the ``dream_verifier`` judging route (still a distinct model
    from A), so vote degrades to an independent-seat pass rather than a
    same-model duplicate or a crash. A broken dedicated route degrades the
    same way (with a warning)."""
    try:
        return router.resolve(_VOTE_ROLE)
    except LLMError as exc:
        if _VOTE_ROLE in router.roles():
            logger.warning(
                "vote route unavailable (%s); seat B falls back to the dream_verifier route",
                exc,
            )
        return _build_verifier_llm(router)


def _reflect_unavailable(reason: str) -> None:
    """FR-2.6: log each typed provider outage the reflect boundary refuses."""
    logger.warning("dream reflect model unavailable: %s", reason)


@dataclass(frozen=True)
class HealthSnapshot:
    """Boot-time snapshot served by /healthz (captured once, served many)."""

    started_at: float
    preset: str
    stores: dict[str, dict[str, str]]
    migrations: dict[str, int]
    gate_ok: bool
    degradations: list[dict[str, str]]
    hard_missing: list[dict[str, str]]


def _capabilities_payload(snap: HealthSnapshot, readiness: DreamRouteReadiness | None) -> dict[str, Any]:
    """Capability report: core memory is storage-gated, dream is route-gated."""
    dream = readiness.status() if readiness is not None else None
    if dream is None:
        dream = {
            "ready": False,
            "driver": None,
            "model": None,
            "detail": NO_ROUTE_DETAIL,
            "checked_at": None,
        }
    return {
        "capture": {"ready": snap.gate_ok},
        "recall": {"ready": snap.gate_ok},
        "dream": dream,
        "storage": {"ok": snap.gate_ok},
    }


def _issue_payload(issue: CapabilityIssue) -> dict[str, str]:
    return {
        "capability": issue.capability.value,
        "severity": issue.severity.value,
        "layer": issue.layer,
        "instance": issue.instance,
        "driver": issue.driver,
        "feature": issue.feature,
        "behavior": issue.behavior,
    }


def _stores_payload(stores: Stores) -> dict[str, dict[str, str]]:
    return {
        kind: {name: store.info.name for name, store in named.items()}
        for kind, named in stores.instances.items()
    }


def _migrations_payload(stores: Stores) -> dict[str, int]:
    """Meta schema version per named instance — proof the migrations ran."""
    versions: dict[str, int] = {}
    for name, store in stores.instances.get("meta", {}).items():
        getter = getattr(store, "schema_version", None)
        if getter is not None:
            versions[name] = int(getter())
    return versions


def _maintenance_payload(stores: Stores, loop: MaintenanceLoop | None) -> dict[str, Any] | None:
    """The cached compaction snapshot plus the loop's own timers.

    Both halves are cache reads — the snapshot is the file the maintenance path
    wrote and the timers are the loop's counters — so a fragmented dataset costs
    this handler nothing to report.
    """
    cached = stores.maintenance
    if cached is None:
        return None
    return {**cached, "auto": loop.status() if loop is not None else None}


def _turn_tool_names(turn: Turn) -> tuple[str, ...]:
    """Tool-name cues from the turn's TOOL steps (encoding specificity R4).

    First-occurrence order, casefold-deduped (matching the retrieval-side
    overlap semantics), capped at the retrieval cue budget so a tool-heavy turn
    never stores more names than the query side can match. Only names the
    query-side classifier recognises (``_is_tool_name``: camelCase/snake_case/
    kebab/MCP) are stored — a common lowercase host name like ``bash`` would
    otherwise be stored verbatim but never matchable by the real extractor.
    """
    cap = CueConfig().tools_cap
    seen: set[str] = set()
    names: list[str] = []
    for step in turn.steps:
        if step.role is TurnRole.TOOL and step.tool_name and _is_tool_name(step.tool_name):
            key = step.tool_name.casefold()
            if key in seen:
                continue
            if not _is_tool_name(step.tool_name):
                continue
            seen.add(key)
            names.append(step.tool_name)
            if len(names) >= cap:
                break
    return tuple(names)


def _daemon_write_context(turn: Turn, config: Config) -> WriteContext:
    """Per-write encoding context on the serving path (FR-1.6).

    Entity cues are extracted from the turn's user/assistant text — the same
    corpus that stamps the chunk — mirroring the /memory/remember path, which
    extracts cues from the pinned text. Without this fill every capture chunk
    reads as no-entity-evidence to the recall-side entity gate, and every
    entity-bearing query silently excludes the whole capture surface (D2).
    Tool-name cues come from the turn's TOOL steps (Option C): the retrieval
    β_tool overlap term is dead code unless capture stores the names it
    matches on. The agent binding map (#109) resolves the turn's origin agent
    onto the neutral persona carrier — unbound agents leave it None. For
    #130 profile-bound isolation the effective write profile is resolved
    from the same map: a bound agent's captures route to its bound profile,
    otherwise the wire profile_id is kept unchanged (empty wire stays 422).
    """
    text = " ".join(
        step.content
        for step in turn.steps
        if step.role in (TurnRole.USER, TurnRole.ASSISTANT) and step.content
    )
    entities = tuple(extract_cues(text).cues.entities) if text else ()
    effective_profile = config.profiles.profile_for(turn.origin_agent)
    profile_id = effective_profile if effective_profile is not None else turn.profile_id
    return WriteContext(
        profile_id=profile_id,
        agent_label=config.profiles.persona_for(turn.origin_agent),
        cognitive_tier=CognitiveTier.TIER_1,
        origin_agent=turn.origin_agent,
        session_parent_id=turn.session_parent_id,
        host=turn.host.value,
        entities=entities,
        tools_used=_turn_tool_names(turn),
    )


@dataclass(frozen=True)
class DreamSubmission:
    """Immutable result of one manual dream request."""

    launched: bool
    reason: str | None = None


@dataclass(frozen=True)
class _DreamJob:
    """One unit of dream work for the worker thread.

    Exactly one of ``event`` (a fired pool event), ``profile_id`` (a manual
    ``dream_once`` run), or ``pipeline``+``snapshot`` (a boot-recovery resume)
    is set. ``future`` resolves the manual launch decision back to the awaiting
    /memory/dream_once caller.
    """

    event: PoolEvent | None = None
    profile_id: str | None = None
    future: asyncio.Future[DreamSubmission] | None = None
    pipeline: DreamPipeline | None = None
    snapshot: Snapshot | None = None
    release_deferred: bool = False

    def run(self, trigger: DreamTrigger, config: Config | None = None) -> bool | None:
        """Execute on the worker thread; returns the manual launch decision."""
        if self.release_deferred:
            if config is not None:
                trigger.set_auto_trigger(config.dream.auto_trigger)
            trigger.release_provider_events()
            return None
        if self.pipeline is not None and self.snapshot is not None:
            # Boot-recovery replay: no new LLM evidence, so the oversized-delta
            # parking guard must not arm on replayed verdicts (#97/#99).
            self.pipeline.run(self.snapshot, counts_toward_parking=False)
            return None
        if self.event is not None:
            if config is not None:
                # hot-apply seam: re-read the shared Config per delivery so a
                # configwrite auto_trigger flip reaches this event live
                trigger.set_auto_trigger(config.dream.auto_trigger)
            trigger.handle_event(self.event)
            return None
        if self.profile_id is not None:
            return trigger.dream_once(self.profile_id)
        return None


class DreamWorker:
    """Runs the dream chain off the event loop on one dedicated thread.

    The snapshot -> reflect -> merge -> safe-clear chain is synchronous and used
    to run on the app event loop, freezing every other endpoint for its whole
    duration. The worker hands each dream job to a ``DaemonExecutor`` with
    ``max_workers=1``: at most one dream is ever in flight (by construction),
    the event loop only submits jobs and reads ``trigger.status()`` snapshots,
    and all trigger mutations happen on the worker thread. The worker thread is
    a daemon thread never registered with the interpreter's atexit join set, so
    a wedged chain cannot hold the process hostage (F2 根治). ``stop()`` drains
    an in-flight dream with a bounded wait before the stores close during
    lifespan teardown, abandoning a wedged chain instead of joining it.
    """

    def __init__(
        self,
        trigger: DreamTrigger,
        *,
        config: Config | None = None,
        ready: Callable[[], bool] | None = None,
        provider_status: Callable[[], str] | None = None,
        stop_timeout: float = DREAM_STOP_TIMEOUT_S,
        scope: Callable[[], AbstractContextManager[Any]] | None = None,
    ) -> None:
        self._trigger = trigger
        self._config = config
        self._ready = ready
        self._provider_status = provider_status
        self._stop_timeout = stop_timeout
        # The chain writes through handles its own thread claimed, so a teardown
        # thread can never close one it is executing on.
        self._executor = DaemonExecutor(max_workers=1, thread_name_prefix="mnemoseed-dream", scope=scope)
        self._queue: asyncio.Queue[_DreamJob] = asyncio.Queue()
        self._resume_backlog: deque[_DreamJob] = deque()
        self._resume_backlog_wakeup = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._inflight: _DreamJob | None = None  # the job whose chain is running
        self._inflight_cf: ConcurrentFuture[bool | None] | None = None
        # Deferred boot-recovery resumes: the scheduler's first tick waits until
        # every queued resume completed, so it never emits a duplicate dream
        # over a range the resume is about to consolidate.
        self._resume_pending = 0
        self._resume_drained = asyncio.Event()
        self._resume_drained.set()

    @property
    def started(self) -> bool:
        return self._task is not None

    def start(self) -> None:
        """Create the consumer task (idempotent; called from lifespan)."""
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def submit_event(self, event: PoolEvent) -> None:
        """Queue one fired pool event for delivery on the worker thread."""
        await self._queue.put(_DreamJob(event=event, profile_id=None, future=None))

    def enqueue_event(self, event: PoolEvent) -> None:
        """Synchronous event submission (the scheduler tick path)."""
        self._queue.put_nowait(_DreamJob(event=event, profile_id=None, future=None))

    def enqueue_release_deferred(self) -> None:
        """Release provider-deferred events after readiness recovers."""
        self._queue.put_nowait(_DreamJob(release_deferred=True))

    def enqueue_resume(self, pipeline: DreamPipeline, snapshot: Snapshot) -> None:
        """Queue one ordered boot-recovery resume, retaining it while offline."""
        self._resume_pending += 1
        self._resume_drained.clear()
        job = _DreamJob(pipeline=pipeline, snapshot=snapshot)
        if self._ready is not None and not self._ready():
            self._resume_backlog.append(job)
        else:
            self._queue.put_nowait(job)

    @property
    def resume_drained(self) -> asyncio.Event:
        """Set once every deferred boot-recovery resume completed; the
        scheduler awaits it before its first tick."""
        return self._resume_drained

    async def submit_dream_once(self, profile_id: str) -> DreamSubmission:
        """Run one manual cycle and return its request-local launch result."""
        if self._ready is not None and not self._ready():
            return DreamSubmission(False, self._provider_reason_now())
        loop = asyncio.get_running_loop()
        future: asyncio.Future[DreamSubmission] = loop.create_future()
        await self._queue.put(_DreamJob(event=None, profile_id=profile_id, future=future))
        return await future

    def provider_ready(self) -> bool:
        return True if self._ready is None else self._ready()

    def _provider_reason_now(self) -> str:
        return self._provider_status() if self._provider_status is not None else "dream route unavailable"

    async def _run(self) -> None:
        while True:
            if self._resume_backlog and (self._ready is None or self._ready()):
                while self._resume_backlog:
                    self._queue.put_nowait(self._resume_backlog.popleft())
            job = await self._queue.get()
            self._inflight = job
            deferred_resume = False
            resume_completed = False
            submission = DreamSubmission(False)
            try:
                if self._ready is not None and not self._ready():
                    rejection = DreamSubmission(False, self._provider_reason_now())
                    if job.pipeline is not None and job.snapshot is not None:
                        self._resume_backlog.appendleft(job)
                        deferred_resume = True
                        continue
                    if job.future is not None and not job.future.done():
                        job.future.set_result(rejection)
                    if job.event is not None:
                        self._trigger.defer_provider_event(job.event)
                        logger.info(
                            "dream event deferred: configured dream route is unavailable; "
                            "pending pool state remains for a later scheduler tick"
                        )
                    continue
                cf = self._executor.submit(job.run, self._trigger, self._config)
                self._inflight_cf = cf
                result = await asyncio.wrap_future(cf)
                submission = DreamSubmission(result is True)
                if job.pipeline is not None and job.snapshot is not None:
                    resume_completed = True
            except Exception:
                logger.exception("dream worker job failed; the trigger state stays consistent")
            finally:
                if (
                    job.pipeline is not None
                    and job.snapshot is not None
                    and resume_completed
                    and not deferred_resume
                ):
                    self._resume_pending -= 1
                    if self._resume_pending <= 0:
                        self._resume_pending = 0
                        self._resume_drained.set()
            self._inflight = None
            self._inflight_cf = None
            if job.future is not None and not job.future.done():
                job.future.set_result(submission)

    async def stop(self) -> None:
        """Cancel the consumer, drain pending manual jobs, then wait bounded
        for the in-flight chain before shutdown.

        Queued jobs never launched: their pending futures resolve immutable
        ``DreamSubmission(False, reason)`` results here.
        The in-flight chain is awaited for at most ``stop_timeout`` WITHOUT
        jamming the event loop (the pre-fix shutdown(wait=True) blocked the
        loop for the whole wedge); on timeout the chain is ABANDONED — the
        journaled snapshot guarantees re-recovery on the next boot, and the
        lancedb/sqlite writes are atomic, so abandoning never corrupts state.
        The abandoned worker stays a daemon thread and dies with the process.
        The pending future then resolves with the real launch decision (or
        False on failure or abandon), so a /memory/dream_once caller never
        hangs on a dream that will never happen.
        """
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        # queued manual jobs were never launched: resolve them as not-launched
        while True:
            try:
                job = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            future = job.future
            if future is not None and not future.done():
                reason = None if self.provider_ready() else self._provider_reason_now()
                future.set_result(DreamSubmission(False, reason))
        # bounded wait on the in-flight chain without jamming the loop
        inflight_cf = self._inflight_cf
        if inflight_cf is not None:
            try:
                await asyncio.wait_for(
                    asyncio.wrap_future(inflight_cf),
                    timeout=self._stop_timeout,
                )
            except TimeoutError:
                pass  # abandoned: the chain is wedged in unbounded store I/O
            except asyncio.CancelledError:
                pass  # the chain never launched (cancelled while queued)
        self._executor.close(timeout=0)
        inflight = self._inflight
        if inflight is not None and inflight.future is not None and not inflight.future.done():
            inflight.future.set_result(DreamSubmission(self._inflight_launched()))
        self._inflight = None
        self._inflight_cf = None

    def _inflight_launched(self) -> bool:
        """The real launch decision of the drained in-flight chain (False on
        any failure or abandon — the job never actually launched)."""
        cf = self._inflight_cf
        if cf is None or not cf.done():
            return False
        try:
            return cf.result() is True
        except Exception:
            return False


def _log_drain_failure(session_id: str, future: ConcurrentFuture[Any]) -> None:
    """Done-callback for fire-and-forget lane users: log a drain exception the
    moment the future resolves — nobody else ever reads that future."""
    if future.cancelled():
        return
    exc = future.exception()
    if exc is not None:
        logger.warning("drain failed for session %s: %s", session_id, exc)


class DrainLane:
    """Runs the capture drain off the event loop on one dedicated daemon thread.

    ``WritingPipeline.drain`` is store I/O that used to run inline on the app
    loop, blocking every endpoint for its whole duration. The lane executes each
    drain on a ``DaemonExecutor`` with ``max_workers=1`` (per-session FIFO for
    free; the store write lock serializes anyway). The handler awaits the drain
    future, so the ack still means completed-applied; ``stop()`` completes every
    queued drain with a bounded wait before the stores close and abandons a
    wedged one on the deadline — the abandoned worker stays a daemon thread and
    dies with the process (F2 根治 semantics: teardown never hangs).
    """

    def __init__(
        self,
        *,
        stop_timeout: float = DRAIN_STOP_TIMEOUT_S,
        scope: Callable[[], AbstractContextManager[Any]] | None = None,
    ) -> None:
        self._stop_timeout = stop_timeout
        # The lane's drains write through handles its own thread claimed, so a
        # teardown thread can never close one a drain is executing on.
        self._executor = DaemonExecutor(max_workers=1, thread_name_prefix="mnemoseed-drain", scope=scope)
        self._pending: dict[str, ConcurrentFuture[Any]] = {}
        self._lock = threading.Lock()

    def submit(self, fn: Callable[[str], Any], session_id: str) -> None:
        """Queue one drain without awaiting (teardown submits all, then stops).

        A done-callback logs any drain exception as it resolves: a
        fire-and-forget submitter (the idle sweeper) never reads the future,
        and ``stop()`` only sees futures still pending at teardown.
        """
        future = self._executor.submit(fn, session_id)
        future.add_done_callback(partial(_log_drain_failure, session_id))
        with self._lock:
            self._pending[session_id] = future

    async def drain(self, fn: Callable[[str], Any], session_id: str) -> Any:
        """Queue one drain and await its completion (the ack = applied)."""
        future = self._executor.submit(fn, session_id)
        with self._lock:
            self._pending[session_id] = future
        try:
            return await asyncio.wrap_future(future)
        finally:
            with self._lock:
                if self._pending.get(session_id) is future:
                    self._pending.pop(session_id, None)

    async def stop(self) -> tuple[int, int, int]:
        """Complete every queued drain with a bounded wait, then close the lane.

        Returns (completed, failed, abandoned): the drains that finished, the
        ones that raised (a teardown-time data-loss event — the submit
        done-callback logged it with the exception), and the ones wedged past
        the deadline (never joined — the daemon worker dies with the process;
        the host-side B2.2 replay absorbs their undrained turns).
        Close is terminal: no drain can be submitted after stop.
        """
        deadline = time.monotonic() + self._stop_timeout
        completed = 0
        failed: list[str] = []
        abandoned: list[str] = []
        while True:
            with self._lock:
                pending = dict(self._pending)
            if not pending:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                abandoned.extend(pending)
                break
            wrapped = {session_id: asyncio.wrap_future(future) for session_id, future in pending.items()}
            for afut in wrapped.values():
                # retrieve a wrapper's exception on completion so a late-failing
                # abandoned drain never leaves a 'never retrieved' loop warning
                afut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            await asyncio.wait(wrapped.values(), timeout=remaining)
            for session_id, afut in wrapped.items():
                if not afut.done():
                    continue
                with self._lock:
                    if self._pending.get(session_id) is pending[session_id]:
                        self._pending.pop(session_id, None)
                exc = afut.exception()
                if exc is not None:
                    failed.append(session_id)
                else:
                    completed += 1
        if abandoned:
            logger.warning(
                "teardown: abandoned %d wedged drain(s): %s — the undrained "
                "turns are absorbed by the B2.2 host-side replay",
                len(abandoned),
                ", ".join(abandoned),
            )
        self._executor.close(timeout=0)
        return completed, len(failed), len(abandoned)


class _DreamRelay:
    """Deferred dream-event delivery off the scoring hot path.

    The ScorePool fires dream events while the ScoringPipeline is still scoring
    a drained session — before the WritingPipeline has persisted that session's
    chunks to the vector store. A dream launched at that instant would capture
    an empty snapshot and its safe-clear would purge nothing. The relay instead
    collects the fired events and, once the drain wrote the chunks (the daemon
    flushes after ``WritingPipeline.drain``), hands them to the worker in
    order. Manual-first (FR-2.8) is untouched: with auto_trigger=False the
    worker simply delivers events the trigger records as pending-manual.
    """

    def __init__(self, worker: DreamWorker) -> None:
        self._worker = worker
        self._pending: deque[PoolEvent] = deque()

    def handle(self, event: PoolEvent) -> None:
        """ScorePool sink seam: buffer a fired dream event during the drain."""
        self._pending.append(event)

    async def flush(self) -> None:
        """Hand buffered events to the worker, in fire order."""
        while self._pending:
            await self._worker.submit_event(self._pending.popleft())


class _WorkerTriggerForwarder:
    """Scheduler -> worker seam: hands a scheduler-emitted event to the dream
    worker instead of calling the trigger inline, so trigger mutations stay on
    the worker thread (the scheduler tick runs on the event loop)."""

    def __init__(self, worker: DreamWorker) -> None:
        self._worker = worker

    def handle_event(self, event: PoolEvent) -> None:
        self._worker.enqueue_event(event)


def _profile_payload(profile: StoredProfile) -> dict[str, Any]:
    return {
        "profile_id": profile.profile_id,
        "display_name": profile.display_name,
        "created_at": profile.created_at,
        "archived": profile.archived,
    }


def _audit_profile_write(request: Request, action: str, detail: dict[str, Any]) -> None:
    """Best-effort actor-attributed audit for a profile lifecycle write."""
    try:
        request.app.state.stores.meta.audit_append(
            AuditEntry(actor=resolve_actor(request), action=action, detail=detail, at=time.time())
        )
    except Exception:  # noqa: BLE001 - journaling is best-effort
        logger.warning("profile audit failed for %s", action, exc_info=True)


def _audit_extract_failure(meta: Any, failure: ExtractFailure) -> None:
    """Observation log for failed dream extractions: one classified audit row
    per attempt, best-effort — an audit surface fault never breaks the dream
    pipeline."""
    try:
        meta.audit_append(
            AuditEntry(
                actor="dream",
                action="dream_extract_failed",
                detail={
                    "profile_id": failure.profile_id,
                    "stage": failure.stage,
                    "failure_class": failure.failure_class,
                    "detail": failure.detail,
                    "tokens": failure.tokens,
                },
                at=time.time(),
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("extract-failure audit failed for %s: %s", failure.profile_id, exc)


def _build_capture(
    stores: Stores,
    config: Config,
    configwrite: ConfigWriteService,
    secret_store: SecretStore,
    *,
    neutral: bool = False,
) -> tuple[
    WritingPipeline,
    DreamTrigger,
    DreamPipeline,
    DreamWorker,
    _DreamRelay,
    RoleRouter,
    list[tuple[DreamPipeline, Snapshot]],
    ScorePool,
    DreamRouteReadiness,
]:
    """Serving capture funnel: strip -> score -> pool -> stamp/write over the
    resolved storage stack. /ingest stays submit-only; the funnel drains on
    /session/end (v1 drain trigger, off the /ingest hot path).

    Journaled-snapshot recovery is split by cost: the O(1) classification and
    trigger bookkeeping (recover / adopt / resume routing) run synchronously
    here, but the expensive pipeline.run reflect/merge chain is deferred as
    RESUME jobs for the dream worker, so the port binds fast and the watchdog
    PRE_BIND window covers only true hangs. The deferred (pipeline, snapshot)
    pairs are returned for the worker to enqueue in order after start.
    """
    snapshotter = FileSnapshotter(store=stores.vector, meta=stores.meta)
    readiness = DreamRouteReadiness(config.llm)
    trigger = DreamTrigger(
        snapshotter=snapshotter,
        auto_trigger=config.dream.auto_trigger,
        purger=snapshotter.purge_snapshot,
    )
    graph_isolated = cast(GraphStore | None, stores.instances.get("graph", {}).get("isolated"))
    if graph_isolated is None:
        # T3b (design/01 §4.8): the isolated graph instance is MANDATORY. The
        # config surface already enforces it (load-time and configwrite both
        # reject a floor config without it) — this boot-time hard stop is the
        # last line of defense so the daemon never serves a dream that could
        # strand tier-3 output or fail a floor downgrade mid-pass.
        raise RuntimeError(
            "no 'isolated' graph instance configured; add a "
            '[storage.graph.instances.isolated] table (driver = "sqlite_graph") '
            "or run 'mnemoseed init' to write the template"
        )
    router = RoleRouter(
        routes=config.llm,
        audit=None if neutral else stores.meta,
        generation=configwrite.generation_for,
        secrets=secret_store,
    )
    if not config.llm:
        logger.info(DREAM_NOT_CONFIGURED_NOTICE)

    def _resolve_dream_llm() -> DreamLLM:
        return _build_dream_llm(router)

    def _resolve_verifier_llm() -> DreamLLM:
        return _build_verifier_llm(router)

    def _resolve_vote_llm() -> DreamLLM:
        return _build_vote_llm(router)

    ledger = TokenLedger(meta=stores.meta)
    verifier = TripleVerifier(
        llm=_resolve_verifier_llm(),
        resolve_llm=_resolve_verifier_llm,
        config=config,
        meta=stores.meta,
        ledger=ledger,
    )

    reflector = ReflectOrchestrator(
        llm=_resolve_dream_llm(),
        resolve_llm=_resolve_dream_llm,
        directory=snapshotter.directory,
        packer=DeltaPacker(config=config),
        on_done=trigger.on_reflect_complete,
        on_unavailable=_reflect_unavailable,
        on_run_started=lambda run_id, model: stores.meta.update_dream_run_model(run_id, model),
        ledger=ledger,
        verifier=verifier,
        # B5 vote: seat B is a second full generator over the same delta, wired
        # to its OWN route (dream_vote) so the two seats carry an independent
        # signal — never A's model. Unconfigured, it falls back to the
        # dream_verifier judging route (still a distinct model from A), so vote
        # never degenerates into a same-model duplicate or a crash.
        vote_llm=_build_vote_llm(router),
        resolve_vote_llm=_resolve_vote_llm,
        # Batched reflection (#99): 0 keeps the legacy single-pack reflect;
        # a positive cap slices oversized backlogs into model-sized batches.
        batch_max_tokens=config.dream.reflect_batch_max_tokens or None,
    )
    merger = Merger(
        graph_main=stores.graph,
        graph_isolated=graph_isolated,
        meta=stores.meta,
        config=config,
    )

    def _record_run_completion(completion: RunCompletion) -> None:
        """The user-facing dream log: complete the run row (finish + metered
        tokens) and land a queryable audit entry. Best-effort — a journal
        surface failure never disturbs a committed merge."""
        try:
            stores.meta.finish_dream_run(
                completion.run_id,
                finished_at=completion.finished_at,
                tokens=completion.tokens,
                cost=0.0,
                dropped_count=0,
            )
            stores.meta.audit_append(
                AuditEntry(
                    actor="dream",
                    action="dream_committed",
                    detail={
                        "run_id": completion.run_id,
                        "profile_id": completion.profile_id,
                        "duration_s": round(completion.finished_at - completion.started_at, 1),
                        "tokens": completion.tokens,
                    },
                    at=completion.finished_at,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("run-completion journal failed for %s: %s", completion.run_id, exc)

    def _on_run_committed_with_nominations(completion: RunCompletion) -> None:
        """F4: record the run, then materialize nominations
        best-effort. Ordering is frozen (record → scan), both on the dream
        worker thread; the scan swallows every failure so a nomination
        problem can never disturb a committed merge or block ingest."""
        nominate.after_commit(
            _record_run_completion,
            lambda: nominate.run_committed_nominations(stores.graph, stores.meta, completion.profile_id),
            completion,
        )

    pipeline = DreamPipeline(
        trigger=trigger,
        snapshotter=snapshotter,
        reflector=reflector,
        merger=merger,
        on_run_committed=_on_run_committed_with_nominations,
        on_extract_failed=lambda failure: _audit_extract_failure(stores.meta, failure),
        # B5 vote: the live ensemble mode ("off" | "verify" | "vote") read off
        # the config each run, so the pipeline dispatches the vote dual-seat
        # chain when the user opted in (configwrite changes hot-apply).
        mode=lambda: config.dream.ensemble,
    )
    worker = DreamWorker(
        trigger,
        config=config,
        ready=readiness.refresh,
        provider_status=lambda: str(readiness.status()["detail"]),
        scope=stores.claim_private,
    )
    relay = _DreamRelay(worker)
    snapshotter.on_ready = pipeline.on_snapshot_ready
    deferred_resumes: list[tuple[DreamPipeline, Snapshot]] = []
    for snapshot in snapshotter.recover():
        snapshotter.adopt(snapshot)
        boundary = resume_boundary(snapshot)
        if boundary == "reflect":
            trigger.resume(snapshot.profile_id, snapshot.turn_range)
        elif boundary == "merge":
            trigger.resume_merge(snapshot.profile_id, snapshot.turn_range)
        elif boundary in ("reflect_b", "combine"):
            # B5 vote resume: a mid-vote crash left seat B / the combiner
            # un-run. Resume into DREAMING (like "reflect") so the deferred
            # resume's merge-commit fires the safe-clear; resume_merge would
            # wrongly skip the B/combine work this boundary still needs.
            trigger.resume(snapshot.profile_id, snapshot.turn_range)
        deferred_resumes.append((pipeline, snapshot))
    # The capture pool self-fires at the SAME configured floor/idle keys the
    # scheduler reads (dream.floor_pool_points / dream.idle_min_sec): never a
    # fixed literal. The scheduler stays the authority — a pool fire drains the
    # balance, so the scheduler cannot double-service the same window. The
    # forced cap (dream.pool_forced_cap, T3a) is read live through the bound
    # Config, so a configwrite change applies to the SAME pool instance.
    pool = ScorePool(
        clock=time.monotonic,
        backend=stores.meta,
        sink=relay.handle,
        dream_threshold=config.dream.floor_pool_points,
        idle_window_sec=config.dream.idle_min_sec,
        forced_cap=config.dream.pool_forced_cap,
        config=config,
        event_gate=readiness.is_ready,
    )
    for profile_id, state in stores.meta.pool_states().items():
        pool.restore(profile_id, state.balance, state.watermark)
    scoring = ScoringPipeline(
        scorer=TurnScorer(embedder=stores.embed),
        pool=pool,
        config=config,
    )
    return (
        WritingPipeline(
            store=stores.vector,
            inner=scoring,
            embedder=stores.embed,
            config=config,
            scores=stores.score_store,
            # the live config rides the closure, so a profiles.agent_bindings
            # write hot-applies to the next drained turn; the drain snapshots
            # bindings so one session is atomic
            context=lambda turn: _daemon_write_context(turn, config),
        ),
        trigger,
        pipeline,
        worker,
        relay,
        router,
        deferred_resumes,
        pool,
        readiness,
    )


def _rotate_daemon_log_if_oversized() -> None:
    """One-generation boot-time rotation of an oversized daemon.log.

    Renames daemon.log -> daemon.log.1 (replacing any existing .1) before the
    durable handler attaches. Each boot cycle rotates at most the previous
    cycle's file, so within one daemon lifetime the live file can exceed the
    cap (the hot path never rotates); the total on disk is bounded at the next
    boot. CONFIG_DIR is resolved at call time so a relocated home is honored.
    Best-effort: a rotation failure must never block the boot, so the caller's
    attach still proceeds against whatever file is present."""
    from mnemoseed_local.config import CONFIG_DIR

    log_path = CONFIG_DIR / daemon_state.DAEMON_LOG_NAME
    try:
        if not log_path.exists() or log_path.stat().st_size <= _DAEMON_LOG_MAX_BYTES:
            return
        log_path.replace(CONFIG_DIR / daemon_state.DAEMON_LOG_ARCHIVE_NAME)
    except OSError as error:
        # A pre-existing .1 that cannot be replaced, or a held handle, leaves
        # the oversized log in place; the next boot retries. Never fatal.
        logger.warning("daemon.log rotation skipped: %s", error)


def _attach_daemon_log_handler() -> None:
    """Attach the durable daemon.log FileHandler to the ``mnemoseed_local``
    logger (PRD-B2.3 D4), idempotent across repeated lifespan entries in one
    process. The handler flushes per emit, so the file is readable while the
    daemon is alive; the boot/teardown stage lines and the watchdog last-words
    all land here through the daemon logger's propagation. The logger's level
    is lifted to INFO so the info-graded stage lines are not dropped before the
    handler sees them. The handler is a process-global: exactly one live boot
    per process is the supported embedding shape, and its teardown releases
    the handler again (``_release_daemon_log_handler``)."""
    target = logging.getLogger("mnemoseed_local")
    for handler in target.handlers:
        if getattr(handler, "name", None) == daemon_state.DAEMON_LOG_NAME:
            return
    # Resolve CONFIG_DIR at call time, not import time, so a test (or a
    # process that relocated its home) monkeypatching config.CONFIG_DIR is
    # honored — otherwise every TestClient boot in the suite writes the real
    # user home's daemon.log (QA I-1).
    from mnemoseed_local.config import CONFIG_DIR

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Bound the append-forever log before opening it (never rotate a file the
    # handler already holds open).
    _rotate_daemon_log_if_oversized()
    handler = logging.FileHandler(CONFIG_DIR / daemon_state.DAEMON_LOG_NAME, encoding="utf-8")
    handler.name = daemon_state.DAEMON_LOG_NAME
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    target.addHandler(handler)
    target.setLevel(logging.INFO)


def _release_daemon_log_handler() -> None:
    """Teardown counterpart of ``_attach_daemon_log_handler``: close and drop
    the named handler so a torn-down boot never keeps its daemon.log open
    (undeletable log) or bleeds into a later boot's file. Assumes one live
    boot per process — the shape pinned at the attach site."""
    target = logging.getLogger("mnemoseed_local")
    for handler in list(target.handlers):
        if getattr(handler, "name", None) == daemon_state.DAEMON_LOG_NAME:
            target.removeHandler(handler)
            handler.close()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    config = load_config()
    neutral = bool(getattr(app.state, "neutral", False))
    host = urlparse(config.baseurl).hostname
    if not _is_loopback_host(host):
        raise RuntimeError(
            f"daemon refuses non-loopback baseurl {config.baseurl!r}: the local MVP "
            "is localhost-only (no identity/accounts)"
        )
    if not neutral:
        _attach_daemon_log_handler()
    issue_credential()
    app.state.console_documents = console_documents()
    logger.info(
        "daemon boot: pid=%d version=%s preset=%s port=%s",
        os.getpid(),
        __version__,
        config.preset,
        urlparse(config.baseurl).port or 7788,
    )
    stores = build_stores(config)
    # Score-state seeding runs off the boot path; the store reports progress
    # through score_meta.
    if not neutral:
        stores.start_score_seed()
    app.state.config = config
    app.state.stores = stores
    # Since-boot observability counters (B2.12): a fresh instance per boot so
    # the counts are honest since-boot signals for the doctor surface.
    app.state.observability = Observability()
    # ConfigWriteService: the daemon's single config writer behind every
    # CLI settings change; boot reconciliation (E1-4 DB-primary) imports the
    # registry keys once and then lets the DB win over a hand-edited file.
    app.state.configwrite = ConfigWriteService(config, stores.meta)
    app.state.configwrite.reconcile_boot()
    if getattr(app.state, "secret_store", None) is None:
        app.state.secret_store = LazySecretStore()
    (
        app.state.capture,
        app.state.dream,
        app.state.dream_pipeline,
        app.state.dream_worker,
        app.state.dream_relay,
        app.state.role_router,
        deferred_resumes,
        app.state.score_pool,
        app.state.dream_readiness,
    ) = _build_capture(stores, config, app.state.configwrite, app.state.secret_store, neutral=neutral)
    app.state.segmenter = TurnSegmenter(app.state.capture)
    app.state.ingest_queue = IngestQueue(stores.meta)
    app.state.drain = queue_drain_fn(app.state.ingest_queue, app.state.capture)
    # Durable replay runs before the idle sweeper can observe the restored
    # segmenter state.
    if not neutral:
        recover_pending(app.state.ingest_queue, app.state.segmenter, app.state.drain)
    # B6 (W-C): the drain lane runs WritingPipeline.drain off the event loop on
    # one dedicated daemon thread. Per-lifespan (drains are recoverable-critical,
    # unlike the never-closed scan singleton); teardown stops it before the
    # stores close.
    app.state.drain_lane = DrainLane(scope=stores.claim_private)
    # Idle-session flush sweeper: the periodic durability net that drains
    # sessions whose open turn went idle past capture.idle_flush_sec (flush
    # semantics, no settle). The segmenter flush runs on the event loop; the
    # store drain rides the shared drain lane.
    if not neutral:
        app.state.idle_flush = IdleFlushSweeper(
            app.state.segmenter,
            app.state.capture,
            config,
            lane=app.state.drain_lane,
            drain_fn=app.state.drain,
        )
        app.state.idle_flush_task = asyncio.create_task(app.state.idle_flush.run_forever())
    # Dream chain thread (T1a): the capture/memory surface never blocks on a
    # dream. Started here so the worker consumes events from boot onward.
    if not neutral:
        app.state.dream_worker.start()
    # Deferred journaled recovery: the pipeline.run chain is enqueued as RESUME
    # jobs in order AFTER the worker starts, so the expensive reflect/merge runs
    # on the worker thread and the port binds fast. The scheduler waits for
    # these to drain before its first tick.
    if not neutral:
        for resume_pipeline, resume_snapshot in deferred_resumes:
            app.state.dream_worker.enqueue_resume(resume_pipeline, resume_snapshot)
    # Memory surface (T4): one retrieval engine whose track executor is shut
    # down in teardown, before the stores close.
    app.state.memory = MemoryService(stores, config, observability=app.state.observability, neutral=neutral)
    # Retention redesign one-time migration (design/09 §4.1): existing pin
    # chunks recompute their effective weight under the flashbulb λ from their
    # own reinforcement baseline — deterministic, idempotent, marker-gated.
    if not neutral:
        rebuild_pin_weights(stores, config)
    # Decay sweep (PRD-04 FR-4.1 / FR-4.4): the daemon-owned background loop
    # over the live config (λ / interval / enabled re-read each tick).
    if not neutral:
        app.state.decay = DecaySweeper(stores, config)
        app.state.decay_task = asyncio.create_task(app.state.decay.run_forever())
    # A2 dream schedule (FR-2.1 / FR-2.4): the score-pool trigger rules
    # (floor+idle / hard deadline) are re-read from the config each tick, so a
    # configwrite change hot-applies without a restart. The scheduler emits
    # through the worker forwarder so every trigger mutation stays on the
    # worker thread.
    if not neutral:
        scheduler_trigger = cast(DreamTrigger, _WorkerTriggerForwarder(app.state.dream_worker))
        app.state.scheduler = DreamScheduler(
            stores,
            config,
            trigger=scheduler_trigger,
            ready=app.state.dream_readiness.refresh,
            on_provider_ready=app.state.dream_worker.enqueue_release_deferred,
            resume_drain=app.state.dream_worker.resume_drained,
            # fire-time drain through the live pool: the persisted gauge files into
            # the lifetime ledger and the in-process gauge resets together, so a
            # later credit can never resurrect drained points
            drain=app.state.score_pool.drain,
        )
        # A2.5 T1 backoff wiring: the dream pipeline reports every attempt's outcome
        # (reflect/merge ok or error) back to the scheduler, so a failed dream
        # re-arms its fired fingerprint and re-fires on the exponential backoff. The
        # pipeline runs on the dream worker thread; the scheduler drains the report
        # on its next tick (event loop), so no trigger state is ever mutated inline.
        app.state.dream_pipeline.on_outcome = app.state.scheduler.report_outcome
        app.state.scheduler_task = asyncio.create_task(app.state.scheduler.run_forever())
    # Automatic compaction (design §2): the tick samples the cached shape and
    # hands the rewrite to its own thread, so neither boot nor a request ever
    # carries one. No claim scope: the rewrite touches the dataset and one file.
    if not neutral:
        maintenance_driver = stores.maintenance_driver
        if maintenance_driver is not None:
            app.state.maintenance_loop = MaintenanceLoop(maintenance_driver)
            app.state.maintenance_task = asyncio.create_task(app.state.maintenance_loop.run_forever())
    app.state.health = HealthSnapshot(
        started_at=time.perf_counter(),
        preset=config.preset,
        stores=_stores_payload(stores),
        migrations=_migrations_payload(stores),
        gate_ok=stores.report.ok,
        degradations=[_issue_payload(i) for i in stores.report.degradations],
        hard_missing=[_issue_payload(i) for i in stores.report.hard_missing],
    )
    if not neutral:
        write_endpoint(
            EndpointRecord(
                pid=os.getpid(),
                instance_id=app.state.instance_id,
                base_url=config.baseurl.rstrip("/"),
                started_at=time.time(),
            )
        )
    if stores.report.ok:
        logger.info("storage stack ready, all required capabilities present")
    else:
        for deg in stores.report.missing:
            logger.warning("degraded: %s - %s", deg.feature, deg.behavior)
    yield
    # The record goes last, after the stores close: it is the only witness that
    # a daemon may be writing here, and the attended verbs act on its absence.
    # Cancel the periodic loops before the stores close (lifecycle order); the
    # idle sweeper stops before the drain lane closes.
    logger.info("teardown: stop background loops")
    for task_name in ("decay_task", "scheduler_task", "idle_flush_task", "maintenance_task"):
        task = getattr(app.state, task_name, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    decay = getattr(app.state, "decay", None)
    if decay is not None:
        try:
            await asyncio.to_thread(decay.close, 2.0)
        except Exception:
            pass
    logger.info("teardown: close memory")
    # Off the loop: the flush and join are bounded but they are still waits, and
    # the listener must never queue behind them.
    await asyncio.to_thread(app.state.memory.close)
    # Stop the dream worker before the drain lane: its in-flight chain releases
    # the shared storage stack earlier, shrinking the drain-abandon risk (B6 W-C).
    # New event submissions stopped with the cancelled scheduler above.
    logger.info("teardown: stop dream worker")
    await app.state.dream_worker.stop()
    # QA-4: drain the capture lane BEFORE anything closes — restart mid-reply
    # must not lose the last exchange. Open turns close off the hot path, then
    # every buffered session drains into the stores they belong to; the drains
    # run on the drain lane thread and teardown waits for ALL of them (bounded)
    # before the stores close (B6 W-C).
    logger.info("teardown: drain capture lane")
    segmenter = getattr(app.state, "segmenter", None)
    capture = getattr(app.state, "capture", None)
    drain = getattr(app.state, "drain", None)
    lane = getattr(app.state, "drain_lane", None)
    if segmenter is not None and drain is not None and capture is not None:
        segmenter.flush_all()
        for session_id in capture.sessions():
            if lane is not None:
                lane.submit(drain, session_id)
            else:
                drain(session_id)
        if lane is not None:
            completed, failed, abandoned = await lane.stop()
            logger.info(
                "teardown: drain lane complete (%d drained, %d failed, %d abandoned)",
                completed,
                failed,
                abandoned,
            )
    logger.info("teardown: close stores")
    try:
        await stores.close()
    finally:
        if not neutral:
            clear_endpoint()
        logger.info("teardown: complete")
        if not neutral:
            _release_daemon_log_handler()


def _request_logging_middleware(app: Any, get_state: Callable[[], Any]) -> Any:
    """Pure-ASGI [logging] requests middleware (B2.12): one INFO line per
    request (method + path + status), paths only — never bodies. A plain
    ASGI wrapper, deliberately not BaseHTTPMiddleware: the extra task-group
    scheduling hops would reorder respond-then-run seams (/daemon/shutdown).
    Off by default; a single boolean read per request when off."""

    async def _entry(scope: Any, receive: Any, send: Any) -> None:
        config = getattr(get_state(), "config", None)
        if scope["type"] != "http" or config is None or not config.logging.requests:
            await app(scope, receive, send)
            return
        status = {"code": 0}

        async def _send(message: Any) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        await app(scope, receive, _send)
        logger.info("%s %s -> %d", scope["method"], scope["path"], status["code"])

    return _entry


def create_app(
    *,
    token_verifier: TokenVerifier | None = None,
    secret_store: SecretStore | None = None,
    neutral: bool = False,
) -> FastAPI:
    """Build the daemon app.

    ``token_verifier`` is the authorization seam: omitted, the local issuer's
    verifier (the credential file in the config home) guards the surface;
    passed explicitly, a different issuer's verifier guards it. The clients
    have no knowledge of which one is in play. ``secret_store`` is the shared
    key-custody seam: the write route and the role router both read the same
    instance from ``app.state``. Omitted, resolution stays lazy so boot callers
    never trigger the OS-keyring build probe.
    """
    app = FastAPI(title="MnemoSeed Local", version=__version__, lifespan=lifespan)
    app.state.neutral = neutral
    app.state.instance_id = str(uuid.uuid4())
    # Capture intake lives per-app state; F1 (StrippingPipeline) drains the
    # same pipeline instance the /ingest router hands turns to, on the
    # consumer side of the seam so the HTTP path stays O(1).
    app.state.capture = StrippingPipeline()
    app.state.segmenter = TurnSegmenter(app.state.capture)
    app.state.observability = Observability()
    app.state.token_verifier = token_verifier if token_verifier is not None else LocalFileTokenVerifier()
    app.state.secret_store = secret_store if secret_store is not None else LazySecretStore()
    # The console document set is enumerated at every boot (and here, so an app
    # whose lifespan never ran still answers only the enumerated documents).
    app.state.console_documents = console_documents()
    app.include_router(ingest_router)
    app.include_router(memory_router)
    app.include_router(configwrite_router)
    app.include_router(llm_router)
    app.include_router(secrets_router)
    # The loopback HTTP MCP transport: registered with the other routers, ahead
    # of the console mount below (Starlette matches in registration order, and
    # the mount would otherwise swallow /mcp).
    app.include_router(mcp_router)
    # B2.12 request-level observability ([logging] requests, default OFF).
    app.add_middleware(_request_logging_middleware, get_state=lambda: app.state)
    # The credential gate wraps the logging middleware: a refused request never
    # reaches the logger, so a 401 leaves no trace and a served one is still
    # logged as method + path + status only.
    app.add_middleware(auth_middleware, verifier=app.state.token_verifier, get_state=lambda: app.state)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        snap: HealthSnapshot = app.state.health
        stores: Stores = app.state.stores
        elapsed_ms = (time.perf_counter() - snap.started_at) * 1000.0
        readiness = getattr(app.state, "dream_readiness", None)
        return {
            "status": "ok",
            "instance_id": app.state.instance_id,
            "uptime_ms": round(elapsed_ms, 3),
            "preset": snap.preset,
            "stores": snap.stores,
            "migrations": snap.migrations,
            "gate": {
                "ok": snap.gate_ok,
                "degradations": snap.degradations,
                "hard_missing": snap.hard_missing,
            },
            "dream_route": readiness.status() if readiness is not None else None,
            # Served, not configured: the read path and the face that backs it,
            # plus the score coverage that says how many rows the ranking cannot
            # weigh.
            "recall": stores.recall_state,
            "score_coverage": stores.score_coverage,
            # The band this process serves and the identity state of the data it
            # serves it from: cached reads only, so asking costs a request and
            # never a build.
            "index": stores.index_state,
            # The cached compaction snapshot: this block is a cache read, so a
            # fragmented dataset costs the handler nothing to report it.
            "maintenance": _maintenance_payload(stores, getattr(app.state, "maintenance_loop", None)),
            "capabilities": _capabilities_payload(snap, readiness),
            "process_commit_mb": process_commit_mb(),
        }

    @app.get("/health")
    async def health() -> dict[str, Any]:
        stores: Stores = app.state.stores
        return {
            "status": "ok",
            "version": __version__,
            "preset": app.state.config.preset,
            "drivers": {
                "vector": stores.vector.info.name,
                "graph": stores.graph.info.name,
                "meta": stores.meta.info.name,
                "embed": stores.embed.info.name,
            },
        }

    @app.get("/api/v1/observability")
    async def observability_read() -> dict[str, Any]:
        """Since-boot activity counters for the doctor surface (B2.12)."""
        observability: Observability | None = getattr(app.state, "observability", None)
        if observability is None:
            return {
                "boot_started_at": 0.0,
                "capture_ingest_count": 0,
                "authenticated_actor_counts": {},
                "recall_injection_count": 0,
                "recall_injection_chars_total": 0,
                "recall_pending_served_count": 0,
                "process_commit_mb": None,
            }
        return observability.snapshot()

    @app.get("/api/v1/audit")
    async def audit_read(
        request: Request,
        actor: str | None = None,
        action: str | None = None,
        since: float | None = None,
        until: float | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Append-only audit read (who/what/when across every write surface)."""
        meta = app.state.stores.meta
        page = meta.audit_query(
            AuditFilter(actor=actor, action=action, since=since, until=until),
            Page(offset=max(0, offset), limit=max(1, min(500, limit))),
        )
        return {
            "items": [
                {
                    "id": entry.id,
                    "actor": entry.actor,
                    "action": entry.action,
                    "detail": entry.detail,
                    "at": entry.at,
                }
                for entry in page.items
            ],
            "total": page.total,
            "offset": page.offset,
            "limit": page.limit,
        }

    @app.get("/api/v1/profiles")
    async def profiles_list() -> dict[str, Any]:
        """Profile namespace rows (#109 lifecycle verbs; `default` is the
        implicit conventional namespace and needs no row)."""
        profiles = app.state.stores.meta.list_profiles()
        return {"profiles": [_profile_payload(profile) for profile in profiles]}

    @app.post("/api/v1/profiles", status_code=status.HTTP_201_CREATED)
    async def profile_create(req: ProfileCreateRequest, request: Request) -> dict[str, Any]:
        meta = app.state.stores.meta
        # insert-only guard: a duplicate landing inside the race window is
        # rejected here, never silently upserted over the existing row
        if not meta.create_profile(
            StoredProfile(profile_id=req.profile_id, display_name=req.display_name.strip())
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"profile {req.profile_id!r} already exists",
            )
        _audit_profile_write(request, "profile.create", {"profile_id": req.profile_id})
        return _profile_payload(meta.get_profile(req.profile_id))

    @app.post("/api/v1/profiles/archive")
    async def profile_archive(req: ProfileArchiveRequest, request: Request) -> dict[str, Any]:
        meta = app.state.stores.meta
        try:
            meta.archive_profile(req.profile_id, req.archived)
        except StorageError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        _audit_profile_write(
            request,
            "profile.archive",
            {"profile_id": req.profile_id, "archived": req.archived},
        )
        return _profile_payload(meta.get_profile(req.profile_id))

    @app.post("/daemon/shutdown")
    async def daemon_shutdown(request: Request) -> dict[str, Any]:
        """Intentional shutdown (B2.5): answer 200 first, then run the
        injected shutdown hook after the response is flushed. Only run_server
        injects the hook (it alone arms the watchdog), so a TestClient boot
        answers 503 with a clear message instead of a 500."""
        hook = getattr(request.app.state, "shutdown_hook", None)
        if hook is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="no shutdown hook: the daemon was not started via run_server",
            )
        actor = resolve_actor(request)
        try:
            request.app.state.stores.meta.audit_append(
                AuditEntry(actor=actor, action="daemon_shutdown", detail={}, at=time.time())
            )
        except Exception:  # pragma: no cover - journaling is best-effort
            logger.warning("daemon_shutdown audit failed; shutdown proceeds", exc_info=True)

        async def _run_hook() -> None:
            await asyncio.sleep(0)  # yield: the 200 response flushes first
            hook()

        asyncio.create_task(_run_hook())
        return {"ok": True, "status": "shutting_down"}

    # Mounted last: Starlette matches in registration order, so "/" must come
    # after every route or it would shadow /healthz, /memory/*, /api/v1/*.
    app.mount(
        "/",
        StaticFiles(directory=CONSOLE_STATIC_DIR, html=True),
        name="console",
    )

    return app


app = create_app()

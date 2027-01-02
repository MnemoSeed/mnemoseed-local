"""Daemon memory surface (PRD-03 T4): the /memory endpoints, A2 local trim.

Router + service seam over the retrieval engine and the storage ports
(NO identity/accounts/tokens in the local MVP — profile_id is explicit in
every request, never guessed, D5 isolation):

- POST /memory/recall       - CueExtractor -> HybridRetriever -> Assembler, with
                              envelope cues, top_k / budget overrides, the
                              honest-empty CoverageReport (FR-3.13), conflict
                              pairing / pending-consolidation / fresh-evidence
                              markers, and fire-and-forget usage events that both
                              count the hit (FR-3.7) and reinforce it (FR-4.2).
- POST /memory/remember     - explicit user pin; provenance asserts
                              ``asserted_by="user"`` with source
                              ``EXPLICIT_PIN_SOURCE``; identical re-pins reinforce
                              the existing chunk instead of duplicating it. With
                              ``capture=true`` the same service writes the
                              hook-less chat arm instead: source
                              ``CAPTURED_CHAT_SOURCE``, created by the request's
                              actor, and never superseding a stored pin.
- POST /memory/audit        - provenance + version chain + relevant audit rows.
- POST /memory/timeline     - per-node version replay, else profile-wide paging.
- POST /memory/export       - stable paged JSON dump including provenance.
- POST /memory/forget_this  - GDPR deletion (design/03 storage-layer erasure):
                              chunk rows are deleted, graph nodes are tombstoned
                              (version chain preserved), the audit trail records
                              exactly what was removed.
- POST /memory/supersede    - deliberate belief replacement: the superseded
                              node's current version closes through the version
                              chain and an explicit SUPERSEDES edge links the
                              successor; only this verb ever writes that edge.
- POST /memory/dream_once   - the /dream command HTTP surface (FR-2.8
                              manual-first): run exactly one manual dream cycle
                              and read the trigger's observability.
- POST /memory/reinforce    - B2.1 T3 consumption evidence: the hook attests
                              that an injected slice was cited by the assistant;
                              the Reinforcer applies its FR-4.2 rebound.

Determinism: no clocks except reading the live timestamp where the semantic
contract is timestamp-based (forget/deletion time, remember ``asserted_at``,
usage-event ``last_hit_at``); no randomness; no network.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self, cast

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

import mnemoseed_local.config as config_module
from mnemoseed_local.capture.stamper import ConsistencyVerdict, NearDuplicateChecker, WriteConfig
from mnemoseed_local.config import Config
from mnemoseed_local.daemon.actor import resolve_actor
from mnemoseed_local.daemon.observability import RECALL_FEEDBACK_KINDS, Observability, is_iso8601
from mnemoseed_local.decay import Reinforcer
from mnemoseed_local.decay.model import chunk_baseline
from mnemoseed_local.dream import DreamTrigger, TriggerStatus
from mnemoseed_local.hosts.common.fence import PROVENANCE_UNKNOWN, TIME_UNKNOWN
from mnemoseed_local.hosts.common.project_binding import (
    BindingError,
    bindings_path,
    contains_root,
    load_bindings,
    roots_for_profile,
)

if TYPE_CHECKING:
    from mnemoseed_local.daemon.app import DreamWorker
from mnemoseed_local.retrieve.activation import ShortTermActivation
from mnemoseed_local.retrieve.assemble import (
    AssembledContext,
    AssembledEntry,
    Assembler,
    EntryFlag,
)
from mnemoseed_local.retrieve.cues import CueExtractor
from mnemoseed_local.retrieve.hybrid import HybridConfig, HybridRetriever
from mnemoseed_local.retrieve.readview import RecallVectorView
from mnemoseed_local.retrieve.temporal import evaluate_temporal
from mnemoseed_local.schema.stamp import (
    EXPLICIT_PIN_SOURCE,
    ChunkStamp,
    CognitiveTier,
    Provenance,
    ProvenanceEvent,
)
from mnemoseed_local.schema.turn import ProfileRef
from mnemoseed_local.storage.drivers._time import iso8601_utc
from mnemoseed_local.storage.factory import Stores, WriterHandles
from mnemoseed_local.storage.ports import (
    AuditEntry,
    AuditFilter,
    ChunkFilter,
    ConsumptionEvent,
    ConsumptionEventKind,
    ConsumptionEvidenceKind,
    ConsumptionMethod,
    ConsumptionSource,
    DreamRunFilter,
    EvidenceKind,
    GraphFlag,
    GraphStore,
    NodeFilter,
    Page,
    RecallRule,
    RecallSurface,
    RulesBudgetBlock,
    SnapshotPinLost,
    VectorStore,
)
from mnemoseed_local.storage.score_store import ScoreUpdate

logger = logging.getLogger("mnemoseed_local.daemon.memory")

PAST_OBSERVATION_MARKER = "past_observation"


def _past_observation_fields(source: str | None, *times: str | None) -> dict[str, str]:
    """The marker chain served on every delivered memory item. Provenance is the
    real source; observation time walks the supplied candidates in priority
    order. Both degrade explicitly and emit a debug trace, never a bare null."""
    provenance = source if isinstance(source, str) and source else PROVENANCE_UNKNOWN
    observed = next((value for value in times if isinstance(value, str) and value), TIME_UNKNOWN)
    if provenance == PROVENANCE_UNKNOWN or observed == TIME_UNKNOWN:
        logger.debug("past-observation marker degraded: missing source or observation time")
    return {
        "memory_marker": PAST_OBSERVATION_MARKER,
        "memory_provenance": provenance,
        "memory_observed_at": observed,
    }


# Bounded index-residue rendering (design/09 §3.6): one line per dead-zone pin
# (weight below the rescue floor) — date + verbatim head slice of the stored
# text (never paraphrased: verbatim-channel red line), newest first, rows
# capped. Deterministic bounded scan, zero model calls; rendered on the MCP
# explicit recall response only, never on the T2 auto-injection surface.
RESIDUE_HEAD_CHARS = 80
_RESIDUE_ROW_CAP = 8
_RESIDUE_TTL_S = 60.0
_RESIDUE_SCAN_LIMIT = 2000

# B2.1 T2 (design/01 §4.6, PRD-B2.1): the mid-session auto-recall focal scan.
# NON_FOCAL_FLOOR mirrors the default focal floor: decay-healthy chunks the
# focal scan did NOT select are reported as the T4 weak-association probe
# (TA-4: weak associations are never injected — counted, never served).
# _MIN_SLICE_CHARS mirrors the T1 budget semantics (a boundary slice below it
# drops the whole item along with everything older).
NON_FOCAL_FLOOR = 0.4
_MIN_SLICE_CHARS = 200
_SCAN_PAGE_LIMIT = 50

# B2.1 T2 survivor reads: the floor is applied in process at current weights, so
# the readers walk the newest rows of their filtered set and stop as soon as
# they hold _SCAN_PAGE_LIMIT survivors. The page size widens after the first few
# reads so a long faded run costs a handful of scans instead of one per page.
# The walk is bounded by wall-clock time, never by rows: a walk of 4,000 rows
# cost 8.02 s (≈2.0 ms per row) on the fragmented corpus, and the /ingest ack
# awaits two of these walks inside a 30 s client budget. _SURVIVOR_SCAN_BUDGET_S
# bounds one walk at ≈750 rows, so the pair sits at ≈3 s. A row cap would add
# nothing: it drops rows in the fast case, where time is not the constraint.
_SCAN_WIDEN_AFTER = 4
_SURVIVOR_SCAN_BUDGET_S = 1.5

# Bounded per-session window scan: the exact first/latest over a session's
# rows. A scan that returns the limit may have missed older rows, so the
# consumer reports window_truncated (never a page-visible approximation).
SESSION_WINDOW_SCAN_LIMIT = 2000

# Bounded page for the session-resume walks (scoped matching, recovery): the
# ingested_at-desc listing is truncated at the same pragmatic guardrail the
# unscoped replay uses.
_RECENT_SCAN_LIMIT = 2000

#: Provenance source of a hook-less chat capture: the assistant transcribed a
#: statement the user made, so the entry is a capture and never a pin. Follows
#: the stamper's ``{host}-chat`` source convention; a chat surface is not a
#: HostId, so the label identifies the surface that wrote it.
CAPTURED_CHAT_SOURCE = "mcp-chat"


class MemoryNotFoundError(Exception):
    """The requested memory target does not exist for this profile."""


# ---------------------------------------------------------------- wire models

NonBlankText = Annotated[str, Field(min_length=1, pattern=r".*\S.*")]


@dataclass(frozen=True)
class _StandingCandidate:
    """One deterministic standing-rule match candidate for the event arm."""

    kind: str
    chunk_id: str
    ingested_at: float
    provenance_source: str | None
    specificity: int
    value: str


class RecallRequest(BaseModel):
    profile_id: ProfileRef
    query: NonBlankText
    # Envelope cues ride through as weak rerank context (FR-3.14), never as a
    # candidate filter.
    host: str | None = None
    project: str | None = None
    time_bucket: str | None = None
    top_k: int | None = Field(default=None, ge=1, le=100)
    budget: int | None = Field(default=None, ge=1)
    session_id: str | None = None


class RememberRequest(BaseModel):
    profile_id: ProfileRef
    text: NonBlankText
    rules: list[RecallRule] | None = None
    #: The hook-less chat arm: the same write service, stamped as a capture
    #: instead of the user's own pin. Absent keeps the pre-existing pin write.
    capture: bool = False


class AuditRequest(BaseModel):
    profile_id: ProfileRef
    node_id: str | None = None
    chunk_id: str | None = None

    @model_validator(mode="after")
    def _has_target(self) -> Self:
        if self.node_id is None and self.chunk_id is None:
            raise ValueError("audit requires a node_id or a chunk_id target")
        return self


class TimelineRequest(BaseModel):
    profile_id: ProfileRef
    node_id: str | None = None


class ExportRequest(BaseModel):
    profile_id: ProfileRef
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=500)


class AtlasRequest(BaseModel):
    profile_id: ProfileRef
    kind: Literal["chunks", "nodes", "both"] = "both"
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=500)


class ForgetRequest(BaseModel):
    profile_id: ProfileRef
    chunk_id: str | None = None
    node_id: str | None = None
    entity: str | None = None

    @model_validator(mode="after")
    def _has_target(self) -> Self:
        if self.chunk_id is None and self.node_id is None and self.entity is None:
            raise ValueError("forget_this requires a chunk_id, node_id, or entity target")
        return self


class SupersedeRequest(BaseModel):
    profile_id: ProfileRef
    superseded_node_id: str
    successor_node_id: str


class DreamRequest(BaseModel):
    """Request body for the /dream command surface (FR-2.8 manual-first)."""

    profile_id: ProfileRef


class ErrorEventsRequest(BaseModel):
    """Request body for POST /memory/error_events (B1 read route)."""

    profile_id: ProfileRef
    limit: int = Field(default=50, ge=0, le=200)
    offset: int = Field(default=0, ge=0)


class SessionRecentRequest(BaseModel):
    """Request body for POST /session/recent (B2 time-ordered resume).

    resume_query: raw current user prompt for scoped-resume anchor matching
        (max 500 chars); None means the original profile-global recency behavior.
    self_parent_id: the calling session's own parent id (None=root caller,
        string=child caller). Filters matched candidates to root sessions when
        the caller is a root (self_parent_id is None) so child/subagent sessions
        stay invisible to their orchestrator.
    caller_cwd: the caller's workspace directory, carried verbatim from the
        caller (never derived by the daemon). Present = the recovery contract:
        the project binding registry must verify the workspace (exact root or
        containment) before any history is selected; an unverified workspace
        never falls back to a broad replay. Absent = the legacy behaviors.
    """

    profile_id: ProfileRef
    sessions: int = Field(default=2, ge=1, le=5)
    per_session: int = Field(default=20, ge=1, le=100)
    exclude_session_id: str | None = None
    self_session_id: str | None = None
    resume_query: str | None = Field(default=None, max_length=500)
    self_parent_id: str | None = None
    caller_cwd: str | None = None


class SessionWindowsRequest(BaseModel):
    """Request body for POST /session/windows (B2 time-window surface)."""

    profile_id: ProfileRef
    sessions: int = Field(default=3, ge=1, le=10)


class HostCaptureEvidenceRequest(BaseModel):
    """Request body for POST /api/v1/host/capture-evidence (host status).

    ``host`` is the host adapter name the chunk attribution (``cues.host``)
    carries; the read is profile-scoped and never guesses across namespaces.
    """

    profile_id: ProfileRef
    host: str = Field(min_length=1, max_length=64)


class RecallPendingRequest(BaseModel):
    """Request body for POST /session/recall-pending (B2.1 T2 mid-session).

    ``seen_chunk_ids`` are the chunk ids the caller already holds (the T1
    session-start injection); the daemon merges them into its selection so a
    chunk the caller saw is never re-served (D2). The cap mirrors the hook's
    T1 tail size (16 ids).
    """

    profile_id: ProfileRef
    session_id: str
    seen_chunk_ids: list[str] = Field(default_factory=list, max_length=16)


class ReinforceRequest(BaseModel):
    """Request body for POST /memory/reinforce (B2.1 T3 consumption evidence).

    ``chunk_ids``/``node_ids`` are the exact store keys whose usage the hook's
    consumption guard attested; unknown ids are tolerated silently by the
    Reinforcer (concurrently purged targets never fail the caller).
    """

    profile_id: ProfileRef
    chunk_ids: list[str] = Field(default_factory=list, max_length=64)
    node_ids: list[str] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def _has_target(self) -> Self:
        if not self.chunk_ids and not self.node_ids:
            raise ValueError("reinforce requires at least one chunk_id or node_id target")
        return self


class RecallFeedbackRequest(BaseModel):
    """One-shot store-only recall miss signal."""

    profile_id: ProfileRef
    kind: str
    observed_at: str
    correlation_id: str | None = None

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        if value not in RECALL_FEEDBACK_KINDS:
            raise ValueError(f"unknown recall feedback kind: {value!r}")
        return value

    @field_validator("observed_at")
    @classmethod
    def _iso_observation(cls, value: str) -> str:
        if not is_iso8601(value):
            raise ValueError("observed_at must be ISO-8601")
        return value


class ConsumptionItem(BaseModel):
    """One evidence-pointer item on the additive consumption POST.

    Carries store keys, one-way digests, lengths and counts only; no reply,
    query or injected text. ``correlation_id`` is the per-chunk serve_id, with
    the envelope ``serve_id`` as a default for single-serve batches.
    """

    event_kind: ConsumptionEventKind
    evidence_kind: ConsumptionEvidenceKind
    evidence_id: NonBlankText
    method: ConsumptionMethod | None = None
    rank: int | None = None
    needle_len: int | None = None
    needle_hash: str | None = None
    observed_at: float | None = None
    correlation_id: str | None = None


class ConsumptionRequest(BaseModel):
    """Additive host POST carrying observed consumption evidence."""

    profile_id: ProfileRef
    host: NonBlankText
    session_id: str | None = None
    serve_id: str | None = None
    items: list[ConsumptionItem] = Field(default_factory=list, max_length=64)


# Scoped-resume anchor extraction (issue #187): bare kebab identifiers (at
# least 8 chars, OR 2+ hyphens, OR a digit), bare snake_case, backticked
# tokens, dotted paths, and path basenames — the stable identifiers a resuming
# session names in its first prompt. Pure and model-free: casefold-deduped,
# capped at RESUME_ANCHOR_CAP entries, never a model call.
_KEBAB_RE = re.compile(r"(?<![A-Za-z0-9-])([a-z][a-z0-9]*(?:-[a-z0-9]+)+)(?![A-Za-z0-9-])")
_SNAKE_RE = re.compile(r"(?<![A-Za-z0-9_])([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?![A-Za-z0-9_])")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_DOTTED_RE = re.compile(r"(?<![A-Za-z0-9.])([A-Za-z_][A-Za-z0-9_.]*)\.[A-Za-z0-9_]+(?![A-Za-z0-9.])")
_RESUME_ANCHOR_CAP = 8


def _kebab_anchor_qualifies(token: str) -> bool:
    if len(token) >= 8:
        return True
    if token.count("-") >= 2:
        return True
    return any(ch.isdigit() for ch in token)


def _extract_resume_anchors(text: str | None) -> list[str]:
    """Model-free anchor identifiers from a raw current user prompt.

    Repository/session identifiers are the stable cross-process handle a resume query
    names (a sibling repo or a child/subagent session share the same org CWD but
    never the same bare identifier). Returns casefold-deduped anchors, capped at
    ``_RESUME_ANCHOR_CAP``; a text with no recognizable identifier yields [].
    """
    if not text:
        return []
    seen: dict[str, None] = {}
    for token in _KEBAB_RE.findall(text):
        if _kebab_anchor_qualifies(token):
            seen[token.casefold()] = None
    for token in _SNAKE_RE.findall(text):
        seen[token.casefold()] = None
    for token in _BACKTICK_RE.findall(text):
        seen[token.strip("`").casefold()] = None
    for match in _DOTTED_RE.finditer(text):
        # Full dotted token (e.g. "main.py", not bare "main"): the bare
        # stem is too generic and substring-matches unrelated prose.
        seen[match.group(0).casefold()] = None
    for token in _BACKTICK_RE.findall(text):
        # path basenames of backticked paths, e.g. `fix/187-session-resume`
        base = token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        if base and base != token:
            seen[base.casefold()] = None
    return list(seen)[:_RESUME_ANCHOR_CAP]


def _discover_session_ids(
    chunks: Sequence[ChunkStamp],
    *,
    sessions: int,
    exclude_session_id: str | None = None,
) -> list[str]:
    """Newest-first distinct-session discovery over an ingested_at-desc page.

    First-seen order over the newest-first walk is recency order; the shared
    "?" group (chunks without a session label) is never excluded by an
    exact-match exclusion."""
    ids: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        if exclude_session_id is not None and chunk.provenance.session_id == exclude_session_id:
            continue
        session_id = chunk.provenance.session_id or "?"
        if session_id in seen:
            continue
        seen.add(session_id)
        ids.append(session_id)
        if len(ids) >= sessions:
            break
    return ids


@dataclass(frozen=True)
class SessionWindow:
    """Exact per-session chunk window from a bounded full scan.

    ``chunk_count`` is None for the shared "?" group, whose unlabeled rows are
    not addressable by a session-scoped scan — the honest unknown, never a
    fabricated zero."""

    session_id: str
    first: float | None
    latest: float | None
    chunk_count: int | None
    window_truncated: bool


def _scan_session_window(
    vector: VectorStore,
    *,
    profile_id: str,
    session_id: str,
) -> SessionWindow:
    """One bounded per-session scan: the true first/latest over the session's
    rows, or an empty window when the session holds no chunks."""
    if session_id == "?":
        return SessionWindow(session_id, None, None, None, False)
    page = vector.list_chunks(
        ChunkFilter(profile_id=profile_id, session_id=session_id),
        Page(offset=0, limit=SESSION_WINDOW_SCAN_LIMIT),
    )
    items = page.items
    if not items:
        return SessionWindow(session_id, None, None, 0, False)
    ordered = sorted(items, key=lambda chunk: chunk.ingested_at)
    return SessionWindow(
        session_id=session_id,
        first=ordered[0].ingested_at,
        latest=ordered[-1].ingested_at,
        chunk_count=len(items),
        window_truncated=page.total > SESSION_WINDOW_SCAN_LIMIT,
    )


# Cross-session contamination guard (served on /session/recent): agents
# resuming from this surface must not mistake another conversation's open
# work for their own todo list. Embedded IN the payload — not just tool docs —
# because it must reach every consumer that reads the tails.
_RECENT_SESSIONS_GUIDANCE = (
    "These tails may belong to OTHER conversations, not yours. A session with "
    "active=true is another conversation still in progress: do not adopt or "
    "continue its work in this session unless the user explicitly asks. For a "
    "dormant session (active=false), resume its work only when the user asks "
    "this session to continue THAT specific work, and prefer finishing the "
    "work already in flight here first."
)

#: The documented, non-guessing way to give a workspace a memory profile.
_BIND_STEP = (
    "bind the workspace without guessing: 'mnemoseed-local project bind "
    "--root <dir> --profile <existing-id>' (create the profile first with "
    "'mnemoseed-local profile create <id>' if needed)"
)

#: Only resume_query carries anchors; the other resume inputs never do.
_ANCHOR_STEP = (
    "put a repository or session identifier in resume_query; only that field produces "
    "anchors (kebab-case, snake_case, backticked tokens, dotted paths, path basenames)"
)


def _window_iso(window: SessionWindow) -> dict[str, str] | None:
    """ISO-8601 UTC rendering of an exact window; null when it has no chunks
    or a non-positive (epoch-leak) bound."""
    first = window.first
    if first is None or first <= 0:
        return None
    latest = window.latest
    if latest is None or latest <= 0:
        return None
    return {"first": iso8601_utc(first), "latest": iso8601_utc(latest)}


def _track_session_root(is_root: dict[str, bool | None], session_id: str, chunk: ChunkStamp) -> None:
    """One chunk's lineage vote: any parent-bearing chunk marks the session a
    child; a session with only parentless chunks is a root; an empty-string
    parent reads as unknown (never asserted either way)."""
    spid = getattr(chunk, "session_parent_id", None)
    if session_id not in is_root:
        is_root[session_id] = True if spid is None else (False if spid else None)
    elif spid is not None and is_root[session_id] is not False:
        is_root[session_id] = False


def _attach_window_facts(
    groups: list[dict[str, Any]],
    *,
    vector: VectorStore,
    profile_id: str,
    active_sessions: frozenset[str],
) -> None:
    """Attach each group's exact window, live-capture flag and staleness in
    place. A session still capturing is ANOTHER conversation in progress —
    surfacing the flag and staleness explicitly lets a resuming agent tell
    "someone else's open work" from "a conversation that ended"."""
    for group in groups:
        window = _scan_session_window(vector, profile_id=profile_id, session_id=group["session_id"])
        group["window"] = _window_iso(window)
        group["window_truncated"] = window.window_truncated
        group["active"] = group["session_id"] in active_sessions
        latest = window.latest
        group["seconds_since_last_activity"] = (
            max(0.0, time.time() - latest) if latest is not None and latest > 0 else None
        )


def _self_window_payload(
    vector: VectorStore,
    *,
    profile_id: str,
    self_session_id: str | None,
    active_sessions: frozenset[str],
) -> dict[str, Any] | None:
    """The caller-named session's exact window when it has chunks, else None."""
    if not self_session_id:
        return None
    window = _scan_session_window(vector, profile_id=profile_id, session_id=self_session_id)
    if window.first is None:
        return None
    return {
        "session_id": self_session_id,
        "window": _window_iso(window),
        "chunk_count": window.chunk_count,
        "active": self_session_id in active_sessions,
    }


def _anchor_named_roots(anchors: Sequence[str], roots: Sequence[Path]) -> list[Path]:
    """Bound roots whose directory basename an anchor literally names
    (casefolded) — the explicit-user-scope test: a repository name in the raw
    prompt selects the project when it matches exactly one bound root."""
    names = {anchor.casefold() for anchor in anchors}
    return [root for root in roots if Path(root).name.casefold() in names]


def _group_session_tails(
    chunks: list[ChunkStamp],
    *,
    per_session: int,
    sessions: int,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Group ingested_at-DESC chunks into per-session tails (B2 semantics).

    Newest session group first (first-seen order over the newest-first page is
    exactly recency order); each group's tail is its LAST ``per_session``
    chunks, listed ascending — the reading order. The endpoint never guesses
    which session is "closed": at most ``sessions`` groups come back and the
    caller recognizes its own current one as the still-growing newest group.
    ``exclude_session_id`` is a filter applied BEFORE grouping (the caller's
    own session must never be echoed back to it): the session cap counts
    SURVIVOR groups, and the shared "?" group (chunks without a session label)
    is never excluded."""
    session_ids = _discover_session_ids(chunks, sessions=sessions, exclude_session_id=exclude_session_id)
    by_session: dict[str, list[ChunkStamp]] = {session_id: [] for session_id in session_ids}
    for chunk in chunks:
        if exclude_session_id is not None and chunk.provenance.session_id == exclude_session_id:
            continue
        session_id = chunk.provenance.session_id or "?"
        if session_id not in by_session:
            continue  # a session beyond the cap; the discovery walk ordered the rest
        by_session[session_id].append(chunk)
    payload: list[dict[str, Any]] = []
    for session_id in session_ids:
        chunks_desc = by_session[session_id]
        tail = chunks_desc[:per_session]
        tail.reverse()  # ascending: the tail in reading order
        payload.append(
            {
                "session_id": session_id,
                "latest_at": chunks_desc[0].ingested_at,
                **_past_observation_fields(session_id, iso8601_utc(chunks_desc[0].ingested_at)),
                "chunks": [
                    {
                        "chunk_id": chunk.chunk_id,
                        "text": chunk.text,
                        "source": chunk.provenance.source,
                        "ingested_at": chunk.ingested_at,
                        "turn_start": chunk.turn_start,
                        "turn_end": chunk.turn_end,
                        "origin_agent": chunk.origin_agent,
                        "host": chunk.cues.host,
                        **_past_observation_fields(chunk.provenance.source, iso8601_utc(chunk.ingested_at)),
                    }
                    for chunk in tail
                ],
            }
        )
    return payload


# ---------------------------------------------------------------- service


@dataclass(frozen=True)
class RecallExplainCandidate:
    kind: str
    id: str
    score: float
    breakdown: dict[str, float]
    rescued: bool
    expired_window: bool
    selection_score: float | None


@dataclass(frozen=True)
class RecallExplain:
    profile_id: str
    query: str
    candidates: tuple[RecallExplainCandidate, ...]
    vector_hits: int
    graph_hits: int
    floor_dropped: int


class _NoWriteGraphStore:
    def __init__(self, graph: GraphStore) -> None:
        self._graph = graph

    def set_flags(self, nodes: Sequence[str], flags: Sequence[GraphFlag]) -> None:
        return None

    def set_read_conflict(self, node_a: str, node_b: str) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._graph, name)


class MemoryService:
    """Daemon-owned memory engine: leverages the retrieval + storage ports."""

    def __init__(
        self,
        stores: Stores,
        config: Config,
        observability: Observability | None = None,
        clock: Callable[[], float] = time.time,
        *,
        neutral: bool = False,
    ) -> None:
        self._stores = stores
        self._config = config
        self._observability = observability
        self._clock = clock
        self._neutral = neutral
        self._cues = CueExtractor()
        # design/09 §3.5: the rescue band thresholds ride the live config so a
        # calibration update reaches the retriever without code edits.
        self._retriever = HybridRetriever(
            HybridConfig(
                rescue_min_decay=config.recall.rescue_floor,
                rescue_cue_min=config.recall.rescue_cue_min,
            ),
            # The tracks read through handles their own threads claimed.
            scope=stores.claim_private,
        )
        self._assembler = Assembler()
        # prd-448: the recall path reads the vector store through the
        # lexical-shadow view (search-only enrichment under the copy
        # discipline); every other store consumer (assembler freshness probe,
        # capture, dream) keeps the raw store.
        self._recall_view = RecallVectorView(stores.vector, observability=observability)
        self._activation = ShortTermActivation.default(clock=clock)
        # FR-4.2 event side: retrieval usage becomes a reinforcement event
        # (baseline refresh + bounded rebound), the counterpart of the sweep.
        self._reinforcer = Reinforcer(stores)
        # B2.1 T2 pending-recall state: per-session parked selection + seen
        # set. The lock serializes the atomic serve=mark-seen against
        # concurrent pulls — MemoryService is shared by the async ingest lane
        # (focal scan in a worker thread) and the threadpool route handlers.
        self._pending_slots: dict[tuple[str, str], list[dict[str, str]]] = {}
        self._pending_non_focal: dict[tuple[str, str], int] = {}
        self._seen_chunk_ids: dict[tuple[str, str], set[str]] = {}
        # QA BLOCKER-2: per-key CONSUMED TOMBSTONE, distinct from the slot. A
        # serve pops the slot and sets the tombstone; a later pull (the retry
        # after a lost response) finds no slot but the tombstone and answers
        # slot_consumed:true with an empty selection — the hook clears its arm
        # on exactly that, so the retry loop cannot pull into the void forever.
        # Cleared on /session/end with the rest of the lifecycle state; new
        # scans may park fresh slots while it stands (slot and tombstone
        # coexist, a fresh serve returns items + slot_consumed:true).
        self._pending_consumed: dict[tuple[str, str], bool] = {}
        # NIT-5: per-session monotonic scan sequence + settlement epoch. A scan
        # captures both under the lock at start and only parks its selection on
        # write-back if neither changed — a stale scan can never overwrite a
        # newer scan's slot, and a scan started before /session/end can never
        # re-park a selection afterwards (the settle is terminal).
        self._scan_seq: dict[tuple[str, str], int] = {}
        self._session_epoch: dict[tuple[str, str], int] = {}
        self._pending_lock = threading.Lock()
        # B2.7: per-session daemon-side T2 char count (served items), reported
        # as ``rules_budget.budget_consumed`` — the hook only reads it.
        self._budget_consumed: dict[tuple[str, str], int] = {}
        # Consumption ledger: opaque per-serve correlation id, monotonic within
        # a process. The same id is echoed on the wire and written on served
        # rows so host-injected/consumed rows join back to the same serve.
        self._serve_seq = 0
        self._serve_lock = threading.Lock()
        # B1 provider-failure event arm: per-(profile, session) consumed event
        # ids. A live nomination arms exactly one serve; the serve marks the
        # event id consumed under the same lock, so an unresolved row can
        # never stay permanently armed. Cleared on /session/end with the
        # rest of the lifecycle state.
        self._provider_event_consumed: set[tuple[str, str, int]] = set()
        # B1 settled-session cutoff: /session/end records its timestamp per
        # (profile, session); rows observed at or before the settle never
        # re-arm (the ledger stays append-only — the arm reads around old
        # rows instead of deleting them). Bounded like the hook debounce.
        self._provider_event_settled: dict[tuple[str, str], float] = {}
        # Conversation visibility: per-session capture bookkeeping for
        # the stateless claude_code host. ``_capture_first`` is the once-per-
        # session compact latch; ``_capture_counts`` accumulates captures
        # since the last served count (verbose). Recorded on every capture
        # regardless of mode; consumption happens at pull time under the
        # current mode (off consumes nothing, so a later flip still fires).
        self._capture_first: dict[tuple[str, str], bool] = {}
        self._capture_counts: dict[tuple[str, str], int] = {}
        # Transcript-differential capture progress (PRD-272 §9.3): the
        # per-(profile, session, rollout) high watermark of rollout line ordinals.
        # Ingest-boundary dedup only — scoring/ranking/provenance never read it.
        self._transcript_ordinals: dict[tuple[str, str, str | None], int] = {}
        self._capture_lock = threading.Lock()
        # PRD-recall-latency-fix: bounded reinforcement queue; overflow drops
        # the oldest hit, close() flushes the remainder.
        self._reinforce_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=64)
        self._reinforce_dropped = 0
        self._reinforce_warned = False
        self._reinforce_closing = False
        self._reinforce_inflight = 0
        self._reinforce_state_lock = threading.Lock()
        self._reinforce_idle = threading.Event()
        self._reinforce_idle.set()
        self._reinforce_thread: threading.Thread | None = None
        if not neutral:
            self._reinforce_thread = threading.Thread(
                target=self._reinforce_loop, daemon=True, name="reinforce-worker"
            )
            self._reinforce_thread.start()
        # The residue scan costs ~1.26 s per recall on the real corpus
        # (eval/2026-11-28T04-18-07Z); a per-profile TTL cache keeps the block
        # fresh while recall stops paying the scan on every call.
        self._residue_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    @property
    def retriever(self) -> HybridRetriever:
        return self._retriever

    @property
    def neutral(self) -> bool:
        return self._neutral

    def close(self, *, flush_timeout: float = 15.0, join_timeout: float = 10.0) -> None:
        """Release the retrieval engine (T4 lifecycle fix): the daemon owns the
        HybridRetriever and shuts its track executor down on teardown so worker
        threads never outlive the process. Flushes the reinforcement queue
        first so pending usage writes land while the stores are still open.

        Both waits are bounded: a writer still inside a store call at the
        deadline is abandoned, never joined. It keeps the handles it claimed
        until it lets go of them itself, and its next store call is refused —
        no new operation starts on a torn-down pool.

        The sentinel goes through the same bounded queue as the hits, so the
        close makes room for it by dropping what is queued (counted as dropped)
        instead of waiting for the worker to consume one: a blocked put here
        would never return while that worker is parked mid-write.
        """
        self._reinforce_closing = True
        self._flush_reinforcement(timeout=flush_timeout)
        if self._reinforce_thread is not None:
            self._retire_reinforcement_worker()
            self._reinforce_thread.join(timeout=join_timeout)
        # Whatever raced the closing check (or outlived the join) is dropped and
        # counted, never waited for — and the sentinel is put back, so a worker
        # that unwedges later still has a way out and releases its own handles.
        self._drop_queued_reinforcements(keep_sentinel=True)
        self._retriever.close()

    def _retire_reinforcement_worker(self) -> None:
        """Put the worker's sentinel in without ever blocking on a full queue."""
        for _ in range(3):
            self._drop_queued_reinforcements()
            if self._queue_sentinel():
                return
        logger.warning("reinforcement worker never received its sentinel; abandoned")

    def _queue_sentinel(self) -> bool:
        """Put one sentinel in the queue if there is room; False when full."""
        try:
            self._reinforce_queue.put_nowait(None)
        except queue.Full:  # pragma: no cover - a racing enqueue refilled it
            return False
        return True

    def _drop_queued_reinforcements(self, *, keep_sentinel: bool = False) -> int:
        """Drop every queued hit, counting them; returns the count.

        ``keep_sentinel`` restores the worker's sentinel after the drain: a
        worker parked at the close takes it later and exits, which is what
        releases the handles it claimed.
        """
        dropped = 0
        sentinel = False
        while True:
            try:
                leftover = self._reinforce_queue.get_nowait()
            except queue.Empty:
                break
            if leftover is None:
                sentinel = True
            else:
                dropped += 1
        if dropped:
            with self._reinforce_state_lock:
                self._reinforce_dropped += dropped
        if sentinel and keep_sentinel and not self._queue_sentinel():
            logger.warning("reinforcement sentinel could not be restored; the worker stays abandoned")
        return dropped

    # ------------------------------------------------------------ recall

    def recall(
        self,
        *,
        profile_id: str,
        query: str,
        host: str | None = None,
        project: str | None = None,
        time_bucket: str | None = None,
        top_k: int | None = None,
        budget: int | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Full recall path: cues -> dual-track pool -> budgeted context."""
        extracted = self._cues.extract(query, host=host, project=project, time_bucket=time_bucket)
        recall_result = self._retriever.recall(
            query,
            extracted,
            profile_id=profile_id,
            vector_store=self._recall_view,
            graph_store=self._stores.graph,
            embedder=self._stores.embed,
            activation_snapshot=(self._activation.snapshot() if session_id is not None else None),
            session_id=session_id,
            # The reading instant feeds the temporal applicability tier on every
            # recall; short-term activation keeps its own session gate below.
            now=self._clock(),
            surface=RecallSurface.EXPLICIT,
        )
        assembler = self._assembler
        if top_k is not None or budget is not None:
            base = assembler.config
            assembler = Assembler(
                replace(
                    base,
                    top_k=top_k if top_k is not None else base.top_k,
                    budget_tokens=budget if budget is not None else base.budget_tokens,
                )
            )
        assemble_graph = cast(
            GraphStore,
            _NoWriteGraphStore(self._stores.graph) if self._neutral else self._stores.graph,
        )
        context = assembler.assemble(
            recall_result,
            profile_id=profile_id,
            meta_store=self._stores.meta,
            vector_store=self._stores.vector,
            graph_store=assemble_graph,
        )
        stamps: dict[str, Any] = {}
        if not self._neutral:
            stamps = {
                candidate.id: candidate.item
                for candidate in getattr(recall_result, "candidates", [])
                if candidate.kind == "chunk"
            }
        del recall_result
        self._record_hits(context, stamps=stamps, surface=RecallSurface.EXPLICIT)
        if session_id is not None:
            self._refresh_activation(context, profile_id=profile_id, session_id=session_id)
        serve_id = self._next_serve_id(profile_id, session_id)
        served_pairs = [
            (
                ConsumptionEvidenceKind.CHUNK if entry.kind == "chunk" else ConsumptionEvidenceKind.NODE,
                entry.id,
            )
            for entry in context.entries
        ]
        self._record_served(
            profile_id=profile_id,
            session_id=session_id,
            serve_id=serve_id,
            pairs=served_pairs,
            query_hash=hashlib.sha256(query.encode("utf-8")).hexdigest(),
        )
        payload = self._memory_payload(context, serve_id)
        # design/09 §3.6: dead-zone pins stay reachable as one-line residues on
        # the MCP explicit recall response (never on the T2 injection surface).
        payload["index_residue"] = self._index_residue(profile_id)
        return {"memory": payload}

    def explain(
        self,
        *,
        profile_id: str,
        query: str,
        host: str | None = None,
        project: str | None = None,
        time_bucket: str | None = None,
    ) -> RecallExplain:
        extracted = self._cues.extract(query, host=host, project=project, time_bucket=time_bucket)
        result = self._retriever.recall(
            query,
            extracted,
            profile_id=profile_id,
            vector_store=self._recall_view,
            graph_store=self._stores.graph,
            embedder=self._stores.embed,
            activation_snapshot=None,
            session_id=None,
            now=self._clock(),
            surface=RecallSurface.EXPLICIT,
        )
        candidates = tuple(
            RecallExplainCandidate(
                kind=candidate.kind,
                id=candidate.id,
                score=candidate.score,
                breakdown=asdict(candidate.breakdown),
                rescued=candidate.rescued,
                expired_window=candidate.expired_window,
                selection_score=candidate.selection_score,
            )
            for candidate in result.candidates
        )
        return RecallExplain(
            profile_id=profile_id,
            query=query,
            candidates=candidates,
            vector_hits=result.vector_hits,
            graph_hits=result.graph_hits,
            floor_dropped=result.floor_dropped,
        )

    def _refresh_activation(self, context: AssembledContext, *, profile_id: str, session_id: str) -> None:
        """Refresh only entries that survived final assembly."""
        try:
            for entry in context.entries:
                self._activation.refresh(
                    f"{entry.kind}:{entry.id}",
                    profile_id=profile_id,
                    session_id=session_id,
                )
        except Exception:
            logger.warning("activation refresh failed; recall proceeds", exc_info=True)

    def _record_hits(
        self,
        context: AssembledContext,
        stamps: dict[str, Any] | None = None,
        *,
        surface: RecallSurface = RecallSurface.ACTIVE,
    ) -> None:
        """FR-3.7 usage events + FR-4.2 reinforcement: fire-and-forget — the
        write is enqueued onto the background reinforcement worker so the
        recall wire never waits on storage (the synchronous write measured
        3,078 ms on the real corpus, eval/2026-11-28T04-18-07Z).

        Only items that made the context package are counted and reinforced (a
        hit means the recalled memory). The raw store write is best-effort by
        design: overflow drops the oldest queued hit (counted), worker errors
        are logged, and close() flushes the remainder. The Reinforcer
        additionally refreshes ``last_reinforced`` and rebounds ``decay_weight``
        (bounded at 1.0) for every above-floor hit — and for rescue-admitted
        pins (design/09 §3.2) and explicit-surface hits, whose hits are real
        consumption events despite sitting below the main floor. ``stamps``
        carries the recall-time ChunkStamps so the worker skips per-id point
        reads.
        """
        if self._neutral:
            return
        chunk_ids = [entry.id for entry in context.entries if entry.kind == "chunk"]
        node_ids = [entry.id for entry in context.entries if entry.kind == "graph"]
        rescued = [
            entry.id
            for entry in context.entries
            if entry.kind == "chunk" and EntryFlag.RESCUED in entry.flags
        ]
        if not chunk_ids and not node_ids:
            return
        self._enqueue_reinforce(chunk_ids, node_ids, rescued, stamps or {}, surface)

    def _enqueue_reinforce(
        self,
        chunk_ids: Sequence[str],
        node_ids: Sequence[str],
        rescued: Sequence[str],
        stamps: dict[str, Any],
        surface: RecallSurface = RecallSurface.ACTIVE,
    ) -> None:
        if self._reinforce_closing:
            with self._reinforce_state_lock:
                self._reinforce_dropped += 1
            logger.warning("reinforcement enqueue after close; dropped")
            return
        item = {
            "chunk_ids": list(chunk_ids),
            "node_ids": list(node_ids),
            "rescued": list(rescued),
            "stamps": stamps,
            "surface": surface,
        }
        try:
            self._reinforce_queue.put_nowait(item)
            return
        except queue.Full:
            pass
        with self._reinforce_state_lock:
            self._reinforce_dropped += 1
        try:
            self._reinforce_queue.get_nowait()
            with self._reinforce_state_lock:
                self._reinforce_dropped += 1
        except queue.Empty:  # pragma: no cover - raced drain
            pass
        try:
            self._reinforce_queue.put_nowait(item)
        except queue.Full:  # pragma: no cover - raced drain
            with self._reinforce_state_lock:
                self._reinforce_dropped += 1
        with self._reinforce_state_lock:
            warned = self._reinforce_warned
            if not warned:
                self._reinforce_warned = True
        if not warned:
            logger.warning("reinforcement queue overflow; dropping oldest hits (best-effort)")

    def _reinforce_loop(self) -> None:
        """Consume queued hits on handles this thread claimed for its own life.

        The claim is taken before the first write and released in ``finally``:
        a teardown thread can never close a handle this worker is writing on,
        and a write it is refused after that close releases the handle instead
        of landing in a torn-down pool.
        """
        handles = self._claim_writer_handles()
        try:
            while True:
                item = self._reinforce_queue.get()
                if item is None:
                    self._reinforce_queue.task_done()
                    return
                with self._reinforce_state_lock:
                    self._reinforce_inflight += 1
                self._reinforce_idle.clear()
                try:
                    self._reinforcer.record_hits(
                        item["chunk_ids"],
                        item["node_ids"],
                        rescued_chunk_ids=item["rescued"],
                        stamps=item.get("stamps"),
                        surface=item.get("surface", RecallSurface.ACTIVE),
                    )
                except Exception:  # pragma: no cover - usage accounting must not fail recall
                    logger.warning("reinforcement write failed; dropped", exc_info=True)
                finally:
                    with self._reinforce_state_lock:
                        self._reinforce_inflight -= 1
                        if self._reinforce_inflight == 0:
                            self._reinforce_idle.set()
                    self._reinforce_queue.task_done()
        finally:
            if handles is not None:
                handles.release()

    def _claim_writer_handles(self) -> WriterHandles | None:
        """Claim this worker's handles; ``None`` when the stores are already closed."""
        try:
            return self._stores.claim_private()
        except sqlite3.ProgrammingError:
            logger.warning("reinforcement worker stopped: the stores are closed")
            return None

    def _flush_reinforcement(self, timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._reinforce_queue.empty() and self._reinforce_idle.is_set():
                return True
            time.sleep(0.02)
        logger.warning(
            "reinforcement flush timed out; %d queued item(s) dropped",
            self._reinforce_queue.qsize(),
        )
        return False

    def _next_serve_id(self, profile_id: str, session_id: str | None) -> str:
        """Mint an opaque per-serve correlation id, monotonic within the boot."""
        with self._serve_lock:
            self._serve_seq += 1
            seq = self._serve_seq
        raw = f"{profile_id}|{session_id or ''}|{seq}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _record_served(
        self,
        *,
        profile_id: str,
        session_id: str | None,
        serve_id: str,
        pairs: Sequence[tuple[ConsumptionEvidenceKind, str]],
        query_hash: str | None = None,
    ) -> None:
        """Append one served row per assembled item; failures never fail recall."""
        if self._neutral:
            return
        try:
            for rank, (evidence_kind, evidence_id) in enumerate(pairs):
                appended = self._stores.meta.append_consumption_event(
                    ConsumptionEvent(
                        profile_id=profile_id,
                        correlation_id=serve_id,
                        event_kind=ConsumptionEventKind.SERVED,
                        evidence_kind=evidence_kind,
                        evidence_id=evidence_id,
                        source=ConsumptionSource.DAEMON,
                        observed_at=time.time(),
                        method=ConsumptionMethod.UNSPECIFIED,
                        rank=rank,
                        session_id=session_id,
                        query_hash=query_hash,
                    )
                )
                if appended and self._observability is not None:
                    self._observability.note_consumption_event(ConsumptionEventKind.SERVED.value)
        except Exception:
            logger.warning("consumption ledger write failed; recall proceeds", exc_info=True)

    def record_consumption(
        self,
        *,
        profile_id: str,
        host: str,
        session_id: str | None,
        items: Sequence[ConsumptionItem],
        serve_id: str | None = None,
    ) -> dict[str, Any]:
        """Append host-observed injection/consumption evidence, best effort."""
        accepted = 0
        for item in items:
            try:
                event = ConsumptionEvent(
                    profile_id=profile_id,
                    correlation_id=item.correlation_id or serve_id or "",
                    event_kind=item.event_kind,
                    evidence_kind=item.evidence_kind,
                    evidence_id=item.evidence_id,
                    source=ConsumptionSource.PLUGIN_HOOK,
                    observed_at=item.observed_at if item.observed_at is not None else time.time(),
                    method=item.method,
                    rank=item.rank,
                    needle_len=item.needle_len,
                    needle_hash=item.needle_hash,
                    session_id=session_id,
                )
                if self._stores.meta.append_consumption_event(event):
                    accepted += 1
                    if self._observability is not None:
                        self._observability.note_consumption_event(item.event_kind.value)
            except Exception:
                logger.warning("consumption event append failed", exc_info=True)
        return {"ok": True, "accepted": accepted}

    def _memory_payload(self, context: AssembledContext, serve_id: str | None = None) -> dict[str, Any]:
        coverage = context.coverage
        watermark = coverage.watermark
        return {
            "entries": [self._entry_payload(entry, serve_id) for entry in context.entries],
            "dropped_count": context.dropped_count,
            "budget_tokens": context.budget_tokens,
            "tokens_used": context.tokens_used,
            "coverage": {
                "vector_hits": coverage.vector_hits,
                "graph_hits": coverage.graph_hits,
                "pool_size": coverage.pool_size,
                "profile_chunks": coverage.profile_chunks,
                "watermark": (
                    {"start": watermark.start, "end": watermark.end} if watermark is not None else None
                ),
                "fresh_evidence_chunks": coverage.fresh_evidence_chunks,
                "pending_marked": coverage.pending_marked,
                "floor_dropped": coverage.floor_dropped,
                "dedup_collapsed": coverage.dedup_collapsed,
            },
        }

    @staticmethod
    def _entry_payload(entry: AssembledEntry, serve_id: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": entry.kind,
            "id": entry.id,
            "source": entry.source,
            "asserted_by": entry.asserted_by,
            "provenance_source": entry.provenance_source,
            "explicit_pin": entry.explicit_pin,
            "text": entry.text,
            "score": entry.score,
            "tokens": entry.tokens,
            "truncated": entry.truncated,
            "original_tokens": entry.original_tokens,
            "delivered_tokens": entry.delivered_tokens,
            "flags": [flag.value for flag in entry.flags],
            "conflict_group": entry.conflict_group,
            "recent_evidence": list(entry.recent_evidence),
            "session_id": entry.session_id,
            "ingested_at": iso8601_utc(entry.ingested_at) if entry.ingested_at is not None else None,
            "valid_from": iso8601_utc(entry.valid_from) if entry.valid_from is not None else None,
            "origin_agent": entry.origin_agent,
            "host": entry.host,
            "needs_reconcile": entry.needs_reconcile,
            **_past_observation_fields(
                entry.source,
                iso8601_utc(entry.valid_from) if entry.valid_from is not None else None,
                iso8601_utc(entry.ingested_at) if entry.ingested_at is not None else None,
            ),
        }
        if serve_id is not None:
            payload["serve_id"] = serve_id
        return payload

    def _index_residue(self, profile_id: str) -> dict[str, Any]:
        """The residue BLOCK for dead-zone flashbulb pins (design/09 §3.6):
        ``rows`` of date + verbatim head slice — a truncation, never a
        paraphrase or summary (verbatim-channel red line) — plus the honesty
        flag ``window_truncated`` (session-window precedent): True when the
        profile holds more chunks than the bounded newest-first scan covered,
        so silently invisible older residues stay detectable. Deterministic,
        zero model calls: the point is a Koriat-style feeling-of-knowing hook,
        not a served memory. The scan costs ~1.26 s per call on the real
        corpus, so the block is cached per profile behind a TTL; ``cached`` /
        ``cache_age_s`` disclose the staleness on the wire."""
        now = self._clock()
        cached = self._residue_cache.get(profile_id)
        if cached is not None and now < cached[0]:
            block_age = round(now - (cached[0] - _RESIDUE_TTL_S), 3)
            return {**cached[1], "cached": True, "cache_age_s": block_age}
        block = self._compute_index_residue(profile_id)
        self._residue_cache[profile_id] = (now + _RESIDUE_TTL_S, block)
        return {**block, "cached": False, "cache_age_s": 0.0}

    def _compute_index_residue(self, profile_id: str) -> dict[str, Any]:
        rescue_floor = self._retriever.config.rescue_min_decay
        page = self._stores.vector.list_chunks(
            ChunkFilter(profile_id=profile_id), Page(offset=0, limit=_RESIDUE_SCAN_LIMIT)
        )
        dead_pins = [
            chunk
            for chunk in page.items
            if chunk.provenance.source == EXPLICIT_PIN_SOURCE and chunk.decay_weight < rescue_floor
        ]
        dead_pins.sort(key=lambda chunk: (-chunk.ingested_at, chunk.chunk_id))
        return {
            "rows": [self._residue_row(chunk) for chunk in dead_pins[:_RESIDUE_ROW_CAP]],
            "window_truncated": page.total > _RESIDUE_SCAN_LIMIT,
        }

    @staticmethod
    def _residue_row(chunk: ChunkStamp) -> dict[str, Any]:
        date = iso8601_utc(chunk.ingested_at)
        head = chunk.text[:RESIDUE_HEAD_CHARS]
        return {
            "chunk_id": chunk.chunk_id,
            "date": date,
            "head": head,
            "line": f"[pin residue {date}] {head}",
        }

    # ------------------------------------------------------------ remember

    def remember(
        self,
        *,
        profile_id: str,
        text: str,
        actor: str = "console",
        rules: Sequence[RecallRule] | None = None,
        capture: bool = False,
    ) -> dict[str, Any]:
        """Write an explicit user pin, mirroring the StampWriter's dual-branch
        near-duplicate flow with the supersede-in-place revision branch
        (design/09 §3.3): a conflicting verdict flags needs_reconcile, an
        identical re-pin reinforces in place, and a same-topic re-pin with
        revised wording supersedes the stored text on the SAME chunk — never a
        second entry within the bands. Provenance is append-only; the
        explicit-pin source is never rewritten.
        ``capture`` is the hook-less chat arm of the same service: the entry is
        stamped as a capture (source ``CAPTURED_CHAT_SOURCE``, created by the
        request's actor) instead of the user's own pin, and supersede-in-place is
        closed to it — a transcription never rewrites a verbatim entry.
        B2.7: every branch persists the standing ``rules`` on the chunk
        (``rules_json``) — the driver merges them by identity on a re-upsert, so
        a near-duplicate re-pin never drops rules. Exact raw text under the
        profile resolves identity before the geometric probe, so a verbatim
        re-pin reinforces at any embedding drift."""
        self._residue_cache.pop(profile_id, None)
        now = time.time()
        rules_dicts = [rule.model_dump() for rule in rules] if rules else []
        vector = self._stores.vector
        exact = vector.find_exact_text(profile_id, text)
        if exact is not None:
            if NearDuplicateChecker().check(text, exact.text) is ConsistencyVerdict.CONFLICT:
                return self._flag_stored_conflict(exact, rules_dicts, profile_id=profile_id, actor=actor)
            return self._reinforce_stored_chunk(exact, rules_dicts, now, profile_id=profile_id, actor=actor)
        extracted = self._cues.extract(text)
        embedded = self._stores.embed.embed(text)
        config = WriteConfig()
        stamp = ChunkStamp(
            chunk_id=uuid.uuid4().hex,
            profile_id=profile_id,
            text=text,
            cognitive_tier=CognitiveTier.TIER_1,
            model_id="user",
            cues=extracted.cues,
            provenance=Provenance(
                asserted_by="user",
                session_id=None,
                source=CAPTURED_CHAT_SOURCE if capture else EXPLICIT_PIN_SOURCE,
                confidence=1.0,
                asserted_at=now,
                history=[ProvenanceEvent(action="created", actor=actor if capture else "user", at=now)],
            ),
            decay_weight=1.0,
            score=1.0,
            ingested_at=now,
            rules=rules_dicts,
        )
        band = vector.near_duplicate(embedded.dense, config.conflict_threshold, profile_id=profile_id)
        if not band:
            vector.upsert_chunk(stamp, embedded.dense, embedded.sparse)
            self._record_score(stamp, fresh=True)
            self._audit(
                profile_id, "remember", {"chunk_id": stamp.chunk_id, "profile_id": profile_id}, actor=actor
            )
            return {"outcome": "new_chunk", "chunk_id": stamp.chunk_id}
        hit = band[0]
        verdict = NearDuplicateChecker().check(stamp.text, hit.text)
        if verdict is ConsistencyVerdict.CONFLICT:
            return self._flag_stored_conflict(hit, rules_dicts, profile_id=profile_id, actor=actor)
        if hit.text == text:
            return self._reinforce_stored_chunk(hit, rules_dicts, now, profile_id=profile_id, actor=actor)
        if stamp.provenance.source != EXPLICIT_PIN_SOURCE or hit.provenance.source != EXPLICIT_PIN_SOURCE:
            # Supersede is flashbulb-class only, and symmetric: the branch is
            # open to an incoming pin hitting a stored pin, and to nothing else.
            # A re-worded pin landing near an ordinary capture chunk becomes a
            # fresh chunk rather than rewriting captured verbatim text, and a
            # captured write landing near a stored pin becomes a fresh chunk
            # rather than replacing the user's own wording.
            vector.upsert_chunk(stamp, embedded.dense, embedded.sparse)
            self._record_score(stamp, fresh=True)
            self._audit(
                profile_id, "remember", {"chunk_id": stamp.chunk_id, "profile_id": profile_id}, actor=actor
            )
            return {"outcome": "new_chunk", "chunk_id": stamp.chunk_id}
        # Supersede-in-place (design/09 §3.3): a same-topic re-pin with revised
        # wording replaces the stored verbatim text on the SAME chunk — never a
        # second entry for the topic. The replaced text survives verbatim in
        # the append-only provenance history (revision event), so the old
        # authority stays auditable while only the latest wording is searchable.
        history = [
            *hit.provenance.history,
            ProvenanceEvent(
                action="superseded",
                actor=actor,
                at=now,
                detail={"superseded_text": hit.text, "superseded_at": now},
            ),
        ]
        rebound = min(1.0, hit.decay_weight + config.reinforce_bonus)
        updated = hit.model_copy(
            update={
                "text": text,
                "cues": extracted.cues,
                "provenance": hit.provenance.model_copy(update={"history": history}),
                "decay_weight": rebound,
                "last_reinforced": now,
                "rules": rules_dicts,
            }
        )
        vector.upsert_chunk(updated, embedded.dense, embedded.sparse)
        self._record_score(updated)
        self._audit(
            profile_id,
            "remember",
            {
                "chunk_id": hit.chunk_id,
                "profile_id": profile_id,
                "outcome": "superseded",
                "superseded_text": hit.text,
            },
            actor=actor,
        )
        return {"outcome": "superseded", "chunk_id": hit.chunk_id}

    def _flag_stored_conflict(
        self,
        hit: ChunkStamp,
        rules_dicts: list[dict[str, Any]],
        *,
        profile_id: str,
        actor: str,
    ) -> dict[str, Any]:
        """A real statement contradiction is never silently overwritten: the
        stored text stands and the explicit adjudication flag goes up."""
        vector = self._stores.vector
        hit_emb = self._stores.embed.embed(hit.text)
        vector.upsert_chunk(
            hit.model_copy(update={"rules": rules_dicts}),
            hit_emb.dense,
            hit_emb.sparse,
        )
        vector.update_chunk_state([hit.chunk_id], needs_reconcile=True)
        self._audit(
            profile_id,
            "remember",
            {"chunk_id": hit.chunk_id, "profile_id": profile_id, "outcome": "needs_reconcile"},
            actor=actor,
        )
        return {"outcome": "needs_reconcile", "chunk_id": hit.chunk_id}

    def _reinforce_stored_chunk(
        self,
        hit: ChunkStamp,
        rules_dicts: list[dict[str, Any]],
        now: float,
        *,
        profile_id: str,
        actor: str,
    ) -> dict[str, Any]:
        """Identical wording is the strongest consistency evidence there is: the
        stored chunk rebounds in place at any band strength. Provenance stands
        untouched — reinforcement is never a text write."""
        vector = self._stores.vector
        rebound = min(1.0, hit.decay_weight + WriteConfig().reinforce_bonus)
        hit_emb = self._stores.embed.embed(hit.text)
        vector.upsert_chunk(
            hit.model_copy(update={"decay_weight": rebound, "last_reinforced": now, "rules": rules_dicts}),
            hit_emb.dense,
            hit_emb.sparse,
        )
        self._record_score(hit, decay_weight=rebound, last_reinforced=now)
        self._audit(
            profile_id,
            "remember",
            {"chunk_id": hit.chunk_id, "profile_id": profile_id, "outcome": "reinforced"},
            actor=actor,
        )
        return {"outcome": "reinforced", "chunk_id": hit.chunk_id}

    def _record_score(
        self,
        chunk: ChunkStamp,
        *,
        decay_weight: float | None = None,
        last_reinforced: float | None = None,
        fresh: bool = False,
    ) -> None:
        """Persist a written chunk's score state.

        A chunk with no score row reads as its never-reinforced default (the
        decay curve from its ingestion time), which drifts with the clock; the
        write that created or refreshed the chunk records the weight it wrote
        instead, so the row and the vector write agree. ``fresh`` marks a write
        that creates the chunk, so it can never overwrite an existing row.
        """
        update = ScoreUpdate(
            chunk_id=chunk.chunk_id,
            decay_weight=chunk.decay_weight if decay_weight is None else decay_weight,
            last_reinforced=(chunk_baseline(chunk) if last_reinforced is None else last_reinforced),
        )
        if fresh:
            self._stores.scores.record_new([update])
            return
        self._stores.scores.apply([update])

    # ------------------------------------------------------------ audit

    def audit(
        self,
        *,
        profile_id: str,
        node_id: str | None = None,
        chunk_id: str | None = None,
    ) -> dict[str, Any]:
        """Provenance + version chain for one target, plus relevant audit rows."""
        if chunk_id is not None:
            chunk = self._stores.vector.get_chunk(chunk_id)
            if chunk is None:
                raise MemoryNotFoundError(f"chunk {chunk_id!r} not found")
            return {
                "target": {"type": "chunk", "id": chunk_id},
                "provenance": chunk.provenance.model_dump(),
                "versions": [],
                "audit": self._relevant_audit(profile_id, chunk_id),
            }
        chain = self._stores.graph.versions(node_id) if node_id is not None else []
        if not chain:
            raise MemoryNotFoundError(f"node {node_id!r} not found")
        return {
            "target": {"type": "node", "id": node_id},
            "provenance": chain[-1].provenance.model_dump(),
            "versions": [version.model_dump() for version in chain],
            "audit": self._relevant_audit(profile_id, node_id if node_id is not None else "?"),
        }

    def _relevant_audit(self, profile_id: str, target_id: str) -> list[dict[str, Any]]:
        """Audit rows referencing ``target_id`` (client-side filter: the port's
        AuditFilter carries no target or profile dimension)."""
        page = self._stores.meta.audit_query(AuditFilter(), Page(offset=0, limit=200))
        relevant: list[dict[str, Any]] = []
        for entry in page.items:
            detail = entry.detail or {}
            if target_id not in self._audit_targets(detail):
                continue
            if profile_id not in (detail.get("profile_id") or (profile_id,)) and entry.actor != "capture":
                # Keep rows whose detail omits a profile (system-level) but drop
                # rows that name a different profile explicitly (D5 isolation).
                continue
            relevant.append(
                {
                    "actor": entry.actor,
                    "action": entry.action,
                    "detail": detail,
                    "at": entry.at,
                    "id": entry.id,
                }
            )
        return relevant

    @staticmethod
    def _audit_targets(detail: dict[str, Any]) -> tuple[str, ...]:
        targets: list[Any] = []
        for key in ("chunk_id", "node_id"):
            if detail.get(key):
                targets.append(detail[key])
        for key in ("chunks", "nodes"):
            values = detail.get(key)
            if isinstance(values, list):
                targets.extend(values)
        return tuple(str(target) for target in targets)

    # ------------------------------------------------------------ timeline

    def timeline(self, *, profile_id: str, node_id: str | None = None) -> dict[str, Any]:
        """Per-node version replay, else a profile-wide recent-first listing."""
        if node_id is not None:
            version_events = self._stores.graph.timeline(node_id)
            if not version_events:
                raise MemoryNotFoundError(f"node {node_id!r} not found")
            return {
                "events": [
                    {"when": event.when, "version": event.version, "summary": event.summary}
                    for event in version_events
                ]
            }
        chunk_page = self._stores.vector.list_chunks(
            ChunkFilter(profile_id=profile_id), Page(offset=0, limit=100)
        )
        node_page = self._stores.graph.list_nodes(
            NodeFilter(profile_id=profile_id), Page(offset=0, limit=100)
        )
        events: list[dict[str, Any]] = [
            {
                "when": chunk.ingested_at,
                "kind": "chunk",
                "id": chunk.chunk_id,
                "version": None,
                "summary": chunk.text,
            }
            for chunk in chunk_page.items
        ]
        for node in node_page.items:
            summary = node.props.get("statement")
            events.append(
                {
                    "when": node.updated_at,
                    "kind": "node",
                    "id": node.node_id,
                    "version": node.version,
                    "summary": summary if isinstance(summary, str) and summary else node.node_id,
                }
            )
        events.sort(key=lambda event: event["when"], reverse=True)
        return {"events": events}

    # ------------------------------------------------------------ session resume (B2)

    def session_recent(
        self,
        *,
        profile_id: str,
        per_session: int = 20,
        sessions: int = 2,
        exclude_session_id: str | None = None,
        self_session_id: str | None = None,
        active_sessions: frozenset[str] = frozenset(),
        resume_query: str | None = None,
        self_parent_id: str | None = None,
        caller_cwd: str | None = None,
    ) -> dict[str, Any]:
        """B2 time-ordered resume: the newest sessions' verbatim chunk tails.

        Read-only over the store's ingested_at-desc listing (lancedb driver
        guarantee); the page window is a pragmatic guardrail against very long
        sessions diluting the older group out of view. ``exclude_session_id``
        widens the page by one session's worth of chunks so the caller's own
        session can be filtered out without starving the survivor groups.
        Every group carries its exact per-session window; ``self_window`` is
        the caller-named session's window when it has chunks, else null.

        With ``caller_cwd`` the recovery contract applies first: the caller's
        workspace is verified against the project binding registry BEFORE any
        history is selected, the raw prompt stays the only user-intent input,
        and every failure is an explicit unresolved result. Without it the
        pre-recovery behaviors are unchanged: ``resume_query`` runs
        scoped-resume matching (anchors extracted from the query are matched
        against USER segments of profile chunks, filtered to root sessions),
        otherwise the original profile-global recency behavior applies."""
        if caller_cwd is not None:
            return self._session_recent_recovery(
                profile_id=profile_id,
                per_session=per_session,
                sessions=sessions,
                exclude_session_id=exclude_session_id,
                self_session_id=self_session_id,
                active_sessions=active_sessions,
                resume_query=resume_query,
                self_parent_id=self_parent_id,
                caller_cwd=caller_cwd,
            )
        if resume_query is not None:
            return self._session_recent_scoped(
                profile_id=profile_id,
                per_session=per_session,
                sessions=sessions,
                exclude_session_id=exclude_session_id,
                self_session_id=self_session_id,
                active_sessions=active_sessions,
                resume_query=resume_query,
                self_parent_id=self_parent_id,
            )
        # #187 mixed-version compat: a pre-#187 hook sends BOTH automatic-path
        # identity fields (self_session_id == exclude_session_id == current session)
        # with no resume_query. That is an automatic path — never silently fall back
        # to profile-global replay. Fail closed with explicit unresolved metadata;
        # direct diagnostics that carry at most one identity field keep the legacy
        # unscoped behavior below.
        if exclude_session_id is not None and self_session_id is not None:
            return self._unresolved(profile_id, "automatic-path identity fields without resume_query")
        limit = min(_RECENT_SCAN_LIMIT, (sessions + (1 if exclude_session_id else 0)) * per_session * 4)
        page = self._stores.vector.list_chunks(
            ChunkFilter(profile_id=profile_id), Page(offset=0, limit=limit)
        )
        groups = _group_session_tails(
            page.items,
            per_session=per_session,
            sessions=sessions,
            exclude_session_id=exclude_session_id,
        )
        _attach_window_facts(
            groups,
            vector=self._stores.vector,
            profile_id=profile_id,
            active_sessions=active_sessions,
        )
        self_window = _self_window_payload(
            self._stores.vector,
            profile_id=profile_id,
            self_session_id=self_session_id,
            active_sessions=active_sessions,
        )
        result: dict[str, Any] = {
            "profile_id": profile_id,
            "sessions": groups,
            "self_window": self_window,
            "guidance": _RECENT_SESSIONS_GUIDANCE,
            "selection": "unscoped",
            "selection_reason": "no resume_query",
            "visibility": self._visibility_mode_payload(),
        }
        rules_budget = self._build_rules_budget(
            profile_id=profile_id, session_id=self_session_id, per_session=per_session
        )
        if rules_budget is not None:
            result["rules_budget"] = rules_budget.model_dump()
        return result

    def host_capture_evidence(self, *, profile_id: str, host: str) -> dict[str, Any]:
        """The host status evidence read over the existing chunk store.

        Chunks list ingested_at-desc (the vector driver guarantee), so the
        first host-attributed hit is the newest and the scan only walks to
        exhaustion when no host-attributed chunk exists. Newer chunks from
        other sources never hide older evidence for the selected host.
        ``profile_last_persisted_at`` is the context that separates "this
        host never captured" from "the profile store is empty". Read-only;
        failures propagate so the caller reports an honest unknown instead
        of an empty store.
        """
        page_size = 500
        offset = 0
        host_newest: float | None = None
        profile_newest: float | None = None
        while True:
            page = self._stores.vector.list_chunks(
                ChunkFilter(profile_id=profile_id), Page(offset=offset, limit=page_size)
            )
            if not page.items:
                break
            if profile_newest is None:
                profile_newest = page.items[0].ingested_at
            host_newest = next((chunk.ingested_at for chunk in page.items if chunk.cues.host == host), None)
            if host_newest is not None or offset + page_size >= page.total:
                break
            offset += page_size
        return {
            "profile_id": profile_id,
            "host": host,
            "last_persisted_at": host_newest,
            "profile_last_persisted_at": profile_newest,
        }

    def _unresolved(self, profile_id: str, reason: str, *, next_step: str | None = None) -> dict[str, Any]:
        """The explicit no-context result: zero injectable tails plus the
        machine-readable reason a recovery consumer needs to react."""
        result: dict[str, Any] = {
            "profile_id": profile_id,
            "sessions": [],
            "self_window": None,
            "guidance": _RECENT_SESSIONS_GUIDANCE,
            "selection": "unresolved",
            "selection_reason": reason,
            "visibility": self._visibility_mode_payload(),
        }
        if next_step is not None:
            result["next_step"] = next_step
        return result

    def _session_recent_scoped(
        self,
        *,
        profile_id: str,
        per_session: int = 20,
        sessions: int = 2,
        exclude_session_id: str | None = None,
        self_session_id: str | None = None,
        active_sessions: frozenset[str] = frozenset(),
        resume_query: str | None,
        self_parent_id: str | None = None,
        no_anchor_context: str = "",
    ) -> dict[str, Any]:
        """Scoped-resume matching (issue #187): extract anchors, scan USER
        segments, filter to root sessions, return matched tails."""
        anchors = _extract_resume_anchors(resume_query)
        if not anchors:
            context = f"{no_anchor_context} and " if no_anchor_context else ""
            return self._unresolved(
                profile_id,
                f"{context}resume_query has no anchor identifier: resolution failed, "
                "not 'no relevant history'",
                next_step=f"{_ANCHOR_STEP}; or {_BIND_STEP}",
            )
        # Scan a bounded page for anchor hits in USER segments only
        page = self._stores.vector.list_chunks(
            ChunkFilter(profile_id=profile_id), Page(offset=0, limit=_RECENT_SCAN_LIMIT)
        )
        matched_ids: set[str] = set()
        is_root: dict[str, bool | None] = {}  # True=root, False=child, None=legacy unknown
        for chunk in page.items:
            sid = chunk.provenance.session_id
            if not sid:
                continue
            if exclude_session_id is not None and sid == exclude_session_id:
                continue
            if self_session_id is not None and sid == self_session_id:
                continue
            # Match USER segments only: the verbatim channel stores one
            # labelled line per present role, so only the user line may
            # anchor a resume (an assistant-side incidental mention must
            # never select its session).
            text = chunk.text
            user_lines = [
                line[len("user:") :].strip() for line in text.splitlines() if line.startswith("user:")
            ]
            if not user_lines:
                continue
            content_lower = "\n".join(user_lines).casefold()
            hit = any(anchor in content_lower for anchor in anchors)
            if hit:
                matched_ids.add(sid)
            _track_session_root(is_root, sid, chunk)
        # Filter to root sessions only (True), excluding legacy unknown (None)
        caller_is_root = self_parent_id is None
        filtered: set[str] = set()
        if caller_is_root:
            for sid in matched_ids:
                status = is_root.get(sid)
                if status is True:  # only confirmed root sessions
                    filtered.add(sid)
                # legacy unknown (None) excluded: no lineage data, cannot assert
                # the session is a root — the honest exclusion.
        else:
            # A child caller sees all matched sessions (no over-filtering)
            filtered = matched_ids
        if not filtered:
            return self._unresolved(profile_id, "no session matched")
        # Fetch tails for matched IDs; the grouping walk keeps recency
        # order and applies the session cap to survivors.
        match_chunks = [c for c in page.items if c.provenance.session_id in filtered]
        groups = _group_session_tails(
            match_chunks,
            per_session=per_session,
            sessions=sessions,
        )
        _attach_window_facts(
            groups,
            vector=self._stores.vector,
            profile_id=profile_id,
            active_sessions=active_sessions,
        )
        self_window = _self_window_payload(
            self._stores.vector,
            profile_id=profile_id,
            self_session_id=self_session_id,
            active_sessions=active_sessions,
        )
        return {
            "profile_id": profile_id,
            "sessions": groups,
            "self_window": self_window,
            "guidance": _RECENT_SESSIONS_GUIDANCE,
            "selection": "matched",
            "anchors": anchors,
            "visibility": self._visibility_mode_payload(),
        }

    def _session_recent_recovery(
        self,
        *,
        profile_id: str,
        per_session: int,
        sessions: int,
        exclude_session_id: str | None,
        self_session_id: str | None,
        active_sessions: frozenset[str],
        resume_query: str | None,
        self_parent_id: str | None,
        caller_cwd: str,
    ) -> dict[str, Any]:
        """Project-context recovery: the caller's workspace is verified against
        the project binding registry BEFORE any history is selected; the raw
        prompt is the only user-intent input and is never invented here.

        Resolution order: an explicit repository name in the prompt wins over
        the workspace hint when it names exactly one bound root of a shared
        profile; a verified exclusive bound root recovers its newest root
        conversation without needing a name; an unbound workspace keeps the
        documented anchor path (never a broad profile-global replay); every
        verification failure (unreadable registry, other profile's root,
        ambiguous shared workspace) is an explicit unresolved result. The
        query never leaves the requested profile's namespace."""
        if not caller_cwd.strip():
            return self._unresolved(profile_id, "caller workspace carries no directory")
        try:
            bindings = load_bindings(bindings_path(config_module.CONFIG_DIR))
        except BindingError as exc:
            return self._unresolved(profile_id, f"project binding registry is unreadable ({exc})")
        directory = Path(os.path.realpath(caller_cwd))
        bound_profiles = {
            entry.profile_id for entry in bindings if contains_root(Path(entry.project_root), directory)
        }
        if not bound_profiles:
            # No trusted binding: with a raw prompt the documented anchor path
            # still applies; without one there is no honest recovery input.
            if resume_query is None:
                return self._unresolved(
                    profile_id,
                    "caller workspace is not a bound project and no resume_query",
                    next_step=_BIND_STEP,
                )
            return self._anchor_recovery(
                profile_id=profile_id,
                per_session=per_session,
                sessions=sessions,
                exclude_session_id=exclude_session_id,
                self_session_id=self_session_id,
                active_sessions=active_sessions,
                resume_query=resume_query,
                self_parent_id=self_parent_id,
                reason="anchors from the raw prompt",
                no_anchor_context="caller workspace is not a bound project",
            )
        if bound_profiles != {profile_id}:
            shown = ", ".join(sorted(bound_profiles))
            return self._unresolved(
                profile_id,
                f"caller workspace {directory} belongs to project root(s) bound to "
                f"profile(s) {shown}, not the requested {profile_id!r}",
            )
        roots = roots_for_profile(bindings, profile_id)
        if len(roots) > 1:
            named = _anchor_named_roots(_extract_resume_anchors(resume_query), roots)
            if len(named) != 1:
                return self._unresolved(
                    profile_id,
                    f"ambiguous shared workspace: profile {profile_id!r} is bound to "
                    f"{len(roots)} project roots and the prompt names {len(named)} of them",
                )
            return self._anchor_recovery(
                profile_id=profile_id,
                per_session=per_session,
                sessions=sessions,
                exclude_session_id=exclude_session_id,
                self_session_id=self_session_id,
                active_sessions=active_sessions,
                resume_query=resume_query,
                self_parent_id=self_parent_id,
                reason="user scope named the project root",
            )
        anchors = _extract_resume_anchors(resume_query)
        if anchors:
            return self._anchor_recovery(
                profile_id=profile_id,
                per_session=per_session,
                sessions=sessions,
                exclude_session_id=exclude_session_id,
                self_session_id=self_session_id,
                active_sessions=active_sessions,
                resume_query=resume_query,
                self_parent_id=self_parent_id,
                reason="anchors from the raw prompt",
            )
        return self._session_recent_bound(
            profile_id=profile_id,
            per_session=per_session,
            exclude_session_id=exclude_session_id,
            self_session_id=self_session_id,
            active_sessions=active_sessions,
        )

    def _anchor_recovery(
        self,
        *,
        profile_id: str,
        per_session: int,
        sessions: int,
        exclude_session_id: str | None,
        self_session_id: str | None,
        active_sessions: frozenset[str],
        resume_query: str | None,
        self_parent_id: str | None,
        reason: str,
        no_anchor_context: str = "",
    ) -> dict[str, Any]:
        """The #187 anchor path under recovery dispatch: matched results carry
        the resolution reason so a consumer can tell how the project was
        selected; unresolved results stay explicit."""
        result = self._session_recent_scoped(
            profile_id=profile_id,
            per_session=per_session,
            sessions=sessions,
            exclude_session_id=exclude_session_id,
            self_session_id=self_session_id,
            active_sessions=active_sessions,
            resume_query=resume_query,
            self_parent_id=self_parent_id,
            no_anchor_context=no_anchor_context,
        )
        if result["selection"] == "matched":
            result["selection_reason"] = reason
        return result

    def _session_recent_bound(
        self,
        *,
        profile_id: str,
        per_session: int,
        exclude_session_id: str | None,
        self_session_id: str | None,
        active_sessions: frozenset[str],
    ) -> dict[str, Any]:
        """Binding-driven recovery: the newest confirmed ROOT session of the
        exclusively bound profile is the intended root conversation — one
        group, the recovery stops once the continuation point is served.
        A child caller recovers the same project conversation: the target is
        the project's root conversation, not the caller's own lineage."""
        page = self._stores.vector.list_chunks(
            ChunkFilter(profile_id=profile_id), Page(offset=0, limit=_RECENT_SCAN_LIMIT)
        )
        is_root: dict[str, bool | None] = {}
        for chunk in page.items:
            sid = chunk.provenance.session_id
            if not sid:
                continue
            if exclude_session_id is not None and sid == exclude_session_id:
                continue
            if self_session_id is not None and sid == self_session_id:
                continue
            _track_session_root(is_root, sid, chunk)
        chosen = next(
            (
                sid
                for chunk in page.items
                if (sid := chunk.provenance.session_id) is not None and is_root.get(sid) is True
            ),
            None,
        )
        if chosen is None:
            return self._unresolved(profile_id, "no confirmed root session in the bound project")
        groups = _group_session_tails(
            [c for c in page.items if c.provenance.session_id == chosen],
            per_session=per_session,
            sessions=1,
        )
        _attach_window_facts(
            groups,
            vector=self._stores.vector,
            profile_id=profile_id,
            active_sessions=active_sessions,
        )
        return {
            "profile_id": profile_id,
            "sessions": groups,
            "self_window": _self_window_payload(
                self._stores.vector,
                profile_id=profile_id,
                self_session_id=self_session_id,
                active_sessions=active_sessions,
            ),
            "guidance": _RECENT_SESSIONS_GUIDANCE,
            "selection": "matched",
            "selection_reason": "bound project recovery",
            "visibility": self._visibility_mode_payload(),
        }

    def _build_rules_budget(
        self,
        *,
        profile_id: str,
        session_id: str | None,
        per_session: int,
    ) -> RulesBudgetBlock | None:
        """B2.7 Scheme 3: aggregate the standing rules the caller's session may
        rely on. Only scope=session for THIS session + scope=profile + scope=
        global participate; another session's session-scoped rules never leak.
        Returns None when no applicable rule exists (absent semantics — the
        caller omits the ``rules_budget`` key)."""
        try:
            page = self._stores.vector.list_chunks(
                ChunkFilter(profile_id=profile_id, rules_not_null=True),
                Page(offset=0, limit=1000),
            )
        except Exception as exc:
            logger.warning("rules_budget list failed; degrading to absent", exc_info=True)
            logger.debug("rules_budget list failure", extra={"error": str(exc)})
            return None
        exclude: list[str] = []
        boost: dict[str, float] = {}
        seen_exclude: set[str] = set()
        found = False
        for chunk in page.items:
            for rule_dict in chunk.rules:
                try:
                    rule = RecallRule(**rule_dict)
                except ValidationError, TypeError, ValueError:
                    kind_label = rule_dict.get("kind", "<unknown>")
                    logger.warning("rules_budget skipping malformed/unknown-kind rule (kind=%s)", kind_label)
                    logger.debug("rules_budget malformed/unknown kind", extra={"kind": kind_label})
                    continue
                if not self._rule_in_scope(rule, session_id):
                    continue
                if rule.kind == "standing_rule":
                    # B2 S2: a procedural standing rule never rides the T1/T2
                    # semantic budget and does not set ``found`` — it serves
                    # only through the deterministic event arm.
                    continue
                found = True
                if rule.kind == "exclude_entities":
                    for excluded in rule.value if isinstance(rule.value, list) else []:
                        if excluded not in seen_exclude:
                            seen_exclude.add(excluded)
                            exclude.append(excluded)
                elif rule.kind == "entity_boost":
                    entity, coefficient = self._entity_boost_value(rule.value)
                    if entity is not None:
                        boost[entity] = max(boost.get(entity, 0.0), coefficient)
        if not found:
            return None
        budget_key = (profile_id, session_id if session_id is not None else "")
        return RulesBudgetBlock(
            auto_recall_focal_floor=self._config.capture.auto_recall_focal_floor,
            auto_recall_budget_chars=self._config.capture.auto_recall_budget_chars,
            exclude_entities=exclude,
            entity_boost=boost,
            time_window_turns=per_session,
            budget_consumed=self._budget_consumed.get(budget_key, 0),
        )

    @staticmethod
    def _rule_in_scope(rule: RecallRule, session_id: str | None) -> bool:
        if rule.scope != "session":
            return True
        return session_id is not None and rule.session_id == session_id

    @staticmethod
    def _entity_boost_value(value: float | str | list[str]) -> tuple[str | None, float]:
        """Decode an entity_boost rule's ``value`` (``[entity, coefficient]``)."""
        if isinstance(value, list) and len(value) >= 2:
            try:
                return str(value[0]), float(value[1])
            except TypeError, ValueError:
                return None, 0.0
        return None, 0.0

    def session_windows(
        self,
        *,
        profile_id: str,
        sessions: int = 3,
        active_sessions: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """The exact per-session time-window surface: each discovered session's
        true first/latest from a bounded full scan, its chunk count, the
        live-capture active flag, and the scan-limit truncation marker."""
        page = self._stores.vector.list_chunks(
            ChunkFilter(profile_id=profile_id), Page(offset=0, limit=SESSION_WINDOW_SCAN_LIMIT)
        )
        result: list[dict[str, Any]] = []
        for session_id in _discover_session_ids(page.items, sessions=sessions):
            window = _scan_session_window(self._stores.vector, profile_id=profile_id, session_id=session_id)
            result.append(
                {
                    "session_id": session_id,
                    "window": _window_iso(window),
                    "chunk_count": window.chunk_count,
                    "active": session_id in active_sessions,
                    "window_truncated": window.window_truncated,
                }
            )
        return {"profile_id": profile_id, "sessions": result}

    # ------------------------------------------------------------ B2.1 T2 mid-session recall

    def note_user_prompt(self, profile_id: str, session_id: str, text: str) -> None:
        """Run the embedding-free focal scan for one user prompt and park the
        budgeted selection as the session's pending slot (D1/D3/D4).

        Called from the /ingest handler BEFORE it answers 202 (ack-implies-
        ready): the pull that follows the ack finds the slot already filled.
        The scan reads the stores outside the lock (only the seen-set is
        snapshotted under it); the pull's serve=mark-seen is atomic under the
        lock and filters against the merged seen-set, so a stale scan can
        never resurrect a served item.
        """
        key = (profile_id, session_id)
        with self._pending_lock:
            seen = set(self._seen_chunk_ids.get(key, ()))
            seq = self._scan_seq.get(key, 0) + 1
            self._scan_seq[key] = seq
            epoch = self._session_epoch.get(key, 0)
        items, non_focal = self._focal_scan(profile_id, session_id, text, seen)
        with self._pending_lock:
            # NIT-5a: only the LAST scan to start may park — a scan that
            # captured its sequence before a newer scan wrote must not
            # overwrite the newer selection. NIT-5b: a settle bumps the epoch,
            # so a scan started before /session/end cannot re-park afterwards.
            if self._session_epoch.get(key, 0) != epoch:
                return
            if self._scan_seq.get(key, 0) != seq:
                return
            self._pending_slots[key] = items
            self._pending_non_focal[key] = non_focal

    def _focal_scan(
        self,
        profile_id: str,
        session_id: str,
        text: str,
        seen: set[str],
    ) -> tuple[list[dict[str, str]], int]:
        """Embedding-free focal selection (D3): cue entities anchor a metadata
        read over the vector and graph stores at the focal decay floor; the
        requesting session and the daemon-seen ids are excluded; the budget
        admits greedily by decay (tie newest-first: ingested_at ms desc, then
        turn_start desc) with the T1 slice semantics (D4). Candidates carrying
        an expired explicit validity window rank behind all others (PRD-281).
        Returns (items, non_focal_above_floor)."""
        entities = tuple(self._cues.extract(text).cues.entities)
        query_folded = {str.casefold(e) for e in entities}
        if not entities:
            # no entity anchor: nothing can be focal; the weak-association
            # probe still reports the decay-healthy population
            return [], self._non_focal_count(profile_id, session_id, query_folded, seen)
        floor = self._config.capture.auto_recall_focal_floor
        now = self._clock()
        survivors = self._survivor_page(ChunkFilter(profile_id=profile_id, entities=entities), floor)
        # expired-window tier, decay, recency-stamp, turn_start, kind, id,
        # text — the expired tier first (PRD-281), then greedily by decay desc
        # and newest-first (D4): stamp desc, then turn_start desc. The stamp is
        # quantized to millisecond precision: the graph driver persists
        # updated_at through an ISO8601 ms round-trip
        # (storage/drivers/_time.py), so a chunk ingested_at with sub-ms noise
        # and a node updated_at from the same instant only tie when compared
        # at the coarser (representable) precision. The turn_start third key
        # breaks the same-stamp tie in reading order; nodes carry the -1
        # sentinel (they have no turn window) so a chunk always precedes a
        # node on a full tie (chunks first).
        candidates: list[tuple[bool, float, float, int, str, str, str, str]] = []
        for chunk in survivors:
            if chunk.provenance.session_id == session_id:
                continue  # the requesting session never sees its own chunks
            if chunk.chunk_id in seen:
                continue  # daemon-seen ids are excluded at scan time
            stored = {str.casefold(e) for e in chunk.cues.entities}
            if not stored & query_folded:
                continue  # the casefold authority (mirror of the Freshness probe)
            candidates.append(
                (
                    evaluate_temporal(chunk.text, now).expired_window,
                    chunk.decay_weight,
                    round(chunk.ingested_at, 3),
                    chunk.turn_start if chunk.turn_start is not None else -1,
                    "chunk",
                    chunk.chunk_id,
                    chunk.text,
                    chunk.provenance.source,
                )
            )
        node_page = self._stores.graph.list_nodes(
            NodeFilter(profile_id=profile_id, entities=entities, min_decay=floor),
            Page(0, _SCAN_PAGE_LIMIT),
        )
        for node in node_page.items:
            statement = node.props.get("statement")
            if not isinstance(statement, str) or not statement:
                continue
            stored = {str.casefold(e) for e in node.entities}
            if not stored & query_folded:
                continue
            # Graph nodes keep their own bitemporal chain and stay outside the
            # chunk grammar's scope (PRD-281): the expired tier is chunk-only.
            # Sentinel -1: node has no turn_start. -1 and 0 are equivalent for
            # chunks-first (both ≤ any chunk turn_start ≥ 0); -1 is canonical.
            candidates.append(
                (
                    False,
                    node.decay_weight,
                    round(node.updated_at, 3),
                    -1,
                    "node",
                    node.node_id,
                    statement,
                    node.provenance.source,
                )
            )
        budget = self._config.capture.auto_recall_budget_chars
        items: list[dict[str, str]] = []
        remaining = budget
        for _expired, _decay, stamp, _turn_start, kind, candidate_id, text, source in sorted(
            candidates, key=lambda c: (c[0], -c[1], -c[2], -c[3])
        ):
            fields = _past_observation_fields(source, iso8601_utc(stamp))
            cost = len(text) + 1
            if cost <= remaining:
                items.append({"kind": kind, "id": candidate_id, "text": text, "source": source, **fields})
                remaining -= cost
                continue
            slice_budget = remaining - 2  # the "…" marker and the newline (T1)
            if slice_budget < _MIN_SLICE_CHARS:
                break  # the boundary item is dropped ALONG WITH everything older
            items.append(
                {
                    "kind": kind,
                    "id": candidate_id,
                    "text": "…" + text[-slice_budget:],
                    "source": source,
                    **fields,
                }
            )
            remaining = 0
            break
        return items, self._non_focal_count(profile_id, session_id, query_folded, seen)

    def _survivor_page(
        self,
        filter: ChunkFilter,
        floor: float,
        *,
        clock: Callable[[], float] | None = None,
    ) -> list[ChunkStamp]:
        """The newest survivors of a filtered read, at CURRENT weights.

        The decay floor is applied here rather than in the storage filter: the
        vector row's decay column is a frozen snapshot that never moves with a
        reinforcement, so filtering on it would both admit faded rows and hide
        reinforced ones.

        The walk reads the filtered set newest-first — ``ingested_at``
        descending, then ``chunk_id`` ascending, so rows sharing one timestamp
        page in one fixed order and the selection never depends on the page
        size — keeps the rows whose CURRENT weight clears ``floor``, and stops
        as soon as it holds ``_SCAN_PAGE_LIMIT`` survivors. The page size widens
        after ``_SCAN_WIDEN_AFTER`` reads.

        The bound is ``_SURVIVOR_SCAN_BUDGET_S`` of wall-clock time, checked
        after each page, so the walk may overrun by one page read. ``clock`` is
        that wall-clock source (monotonic by default). It is a lossy bound and
        this is exactly what it loses: a walk that expires returns the survivors
        it has already read, so every survivor below the rows it reached is
        DROPPED from this read — the result can be short of ``_SCAN_PAGE_LIMIT``,
        or empty, while qualifying rows exist further down. The walk logs what
        it dropped; no survivor among the rows it did read is ever dropped.

        Building a vector predicate out of the surviving id set instead is what
        made one read cost tens of seconds on a fragmented table (≈10.4k ids at
        the focal floor, one ``IN`` per id).
        """
        if filter.chunk_ids:
            raise ValueError("a survivor page never combines with an id restriction")
        elapsed_clock = clock if clock is not None else time.monotonic
        static = replace(filter, min_decay=0.0, pin_min_decay=None)
        survivors: list[ChunkStamp] = []
        offset = 0
        limit = _SCAN_PAGE_LIMIT
        reads = 0
        started = elapsed_clock()
        while len(survivors) < _SCAN_PAGE_LIMIT:
            batch = list(self._stores.vector.list_chunks(static, Page(offset, limit)).items)
            survivors.extend(chunk for chunk in batch if chunk.decay_weight >= floor)
            if len(batch) < limit:
                break
            offset += len(batch)
            reads += 1
            if reads >= _SCAN_WIDEN_AFTER:
                limit *= 2
            if elapsed_clock() - started >= _SURVIVOR_SCAN_BUDGET_S:
                logger.warning(
                    "survivor walk stopped at its %.1f s budget after %d rows with %d of %d "
                    "survivors below the decay floor %.2f: survivors past this point are dropped "
                    "from this read",
                    _SURVIVOR_SCAN_BUDGET_S,
                    offset,
                    len(survivors),
                    _SCAN_PAGE_LIMIT,
                    floor,
                )
                break
        return survivors[:_SCAN_PAGE_LIMIT]

    def _non_focal_count(
        self, profile_id: str, session_id: str, query_folded: set[str], seen: set[str]
    ) -> int:
        """The T4 weak-association probe: decay-healthy chunks (>= the
        NON_FOCAL_FLOOR) outside the requesting session that the focal scan
        did NOT select — the entity-blind / entity-miss population the
        mid-session recall can never serve. Nodes are excluded (consolidated
        graph entries are a different population); the probe is a bounded,
        per-scan observation, never a selection."""
        page = self._survivor_page(ChunkFilter(profile_id=profile_id), NON_FOCAL_FLOOR)
        floor = self._config.capture.auto_recall_focal_floor
        count = 0
        for chunk in page:
            if chunk.provenance.session_id == session_id:
                continue
            if chunk.chunk_id in seen:
                continue
            stored = {str.casefold(e) for e in chunk.cues.entities}
            if stored & query_folded and chunk.decay_weight >= floor:
                continue  # a focal candidate (selected or budget-dropped) is not "non-focal"
            count += 1
        return count

    # B1 provider-failure allowlist (mirrors ingest)
    _PROVIDER_ALLOWLIST = frozenset(
        {"quota", "rate_limit", "auth", "model_unavailable", "timeout", "overloaded", "other_provider"}
    )
    # B1 event-arm liveness window (seconds): a nomination older than this no
    # longer arms the serve, so an unresolved append-only row expires instead
    # of staying armed forever. Session-end and per-serve consumption clear
    # it sooner.
    _PROVIDER_EVENT_WINDOW_S = 1800.0

    def _live_provider_event(self, profile_id: str, session_id: str, now: float | None = None) -> Any | None:
        """Return the newest live PROVIDER_FAILURE nomination for this session.

        Scoped strictly to (profile_id, session_id) through the storage
        filter; armed only when the row carries an allowlist status, falls
        inside the liveness window, and has not been consumed by an earlier
        serve of the same session.
        """
        try:
            from mnemoseed_local.storage.ports import ErrorEventFilter, ErrorSignalType, Page

            at = time.time() if now is None else now
            page = self._stores.meta.query_error_events(
                ErrorEventFilter(
                    profile_id=profile_id,
                    session_id=session_id,
                    signal_type=ErrorSignalType.PROVIDER_FAILURE,
                ),
                Page(offset=0, limit=20),
            )
            settled_at = self._provider_event_settled.get((profile_id, session_id))
            # filter to allowlist status + liveness window + unconsumed +
            # post-settle only; newest id is last due to id asc order
            fresh = [
                e
                for e in page.items
                if e.status in self._PROVIDER_ALLOWLIST
                and e.observed_at is not None
                and 0 <= at - e.observed_at <= self._PROVIDER_EVENT_WINDOW_S
                and (settled_at is None or e.observed_at > settled_at)
                and (profile_id, session_id, e.id) not in self._provider_event_consumed
            ]
            if not fresh:
                return None
            # most recent = max id
            return max(fresh, key=lambda e: e.id or 0)
        except Exception:
            return None

    def _consume_provider_event(self, profile_id: str, session_id: str, event_id: int | None) -> None:
        """Mark one served nomination consumed so it never re-arms."""
        if event_id is None:
            return
        with self._pending_lock:
            self._provider_event_consumed.add((profile_id, session_id, event_id))

    def _select_standing_rule(
        self,
        *,
        profile_id: str,
        session_id: str,
        provider: str | None,
        model: str | None,
        status: str | None,
        retryable: int | None,
    ) -> dict[str, Any]:
        """Deterministically select the serving standing rule for a live event.

        Scoped strictly to the queried profile (no cross-profile channel); only
        permanent (ttl_turns == 0) standing rules participate. A malformed or
        non-matching payload is a no-match for that rule, never a crash or a
        false serve. A full tuple tie resolves fail-closed to a conflict, never
        a silent first-row pick.
        """
        try:
            page = self._stores.vector.list_chunks(
                ChunkFilter(profile_id=profile_id, rules_not_null=True),
                Page(offset=0, limit=1000),
            )
        except Exception:
            logger.warning("standing_rule selection list failed; degrading to no-rule", exc_info=True)
            return self._no_standing_disposition()
        candidates = self._candidate_standing_rules(
            page.items,
            session_id=session_id,
            provider=provider,
            model=model,
            status=status,
            retryable=retryable,
        )
        if not candidates:
            return self._no_standing_disposition()
        return self._pick_standing_winner(candidates)

    def _candidate_standing_rules(
        self,
        chunks: Sequence[ChunkStamp],
        *,
        session_id: str | None,
        provider: str | None,
        model: str | None,
        status: str | None,
        retryable: int | None,
    ) -> list[_StandingCandidate]:
        out: list[_StandingCandidate] = []
        for chunk in chunks:
            for rule_dict in chunk.rules:
                try:
                    rule = RecallRule(**rule_dict)
                except ValidationError, TypeError, ValueError:
                    continue
                if rule.kind != "standing_rule":
                    continue
                if rule.ttl_turns != 0:
                    continue
                if not self._rule_in_scope(rule, session_id):
                    continue
                payload = self._parse_standing_value(rule.value)
                if payload is None:
                    continue
                specificity = self._evaluate_standing_match(payload, provider, model, status, retryable)
                if specificity < 0:
                    continue
                provenance_source = chunk.provenance.source if chunk.provenance is not None else None
                out.append(
                    _StandingCandidate(
                        kind="standing_rule",
                        chunk_id=chunk.chunk_id,
                        ingested_at=chunk.ingested_at,
                        provenance_source=provenance_source,
                        specificity=specificity,
                        value=str(rule.value),
                    )
                )
        return out

    @staticmethod
    def _parse_standing_value(value: float | str | list[str]) -> dict[str, Any] | None:
        if not isinstance(value, str):
            return None
        try:
            parsed = json.loads(value)
        except ValueError, TypeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _evaluate_standing_match(
        payload: dict[str, Any],
        provider: str | None,
        model: str | None,
        status: str | None,
        retryable: int | None,
    ) -> int:
        """Return the candidate's specificity (>=0) if it matches, else -1."""
        match = payload.get("match")
        if not isinstance(match, dict):
            return -1
        if match.get("family") != "provider_error":
            return -1
        specificity = 0
        rule_provider = match.get("provider")
        if rule_provider is not None:
            if rule_provider != provider:
                return -1
            specificity += 1
        rule_model = match.get("model")
        if rule_model is not None:
            if rule_model != model:
                return -1
            specificity += 1
        rule_status = match.get("status")
        if rule_status is not None:
            if not isinstance(rule_status, list) or status not in rule_status:
                return -1
            specificity += 1
        rule_retryable = match.get("retryable")
        if rule_retryable is not None:
            # wildcard only via null; a non-null rule NEVER matches a NULL event.
            # bool is not a valid retryable bound (JSON true/false must not
            # alias 1/0): reject by exact int type, fail-closed.
            if retryable is None or type(rule_retryable) is not int or rule_retryable != retryable:
                return -1
            specificity += 1
        return specificity

    @staticmethod
    def _pick_standing_winner(candidates: list[_StandingCandidate]) -> dict[str, Any]:
        ordered = sorted(candidates, key=lambda c: (-c.specificity, -c.ingested_at, c.chunk_id))
        top = ordered[0]
        if len(ordered) > 1:
            second = ordered[1]
            if (
                second.specificity == top.specificity
                and second.ingested_at == top.ingested_at
                and second.chunk_id == top.chunk_id
            ):
                return {
                    "rule_served": False,
                    "unresolved": True,
                    "reason": "conflict",
                    "rule_advisory": None,
                    "matched_rule_source": None,
                    "matched_chunk_id": None,
                    "conflict_reason": f"ambiguous top tie: {top.chunk_id}, {second.chunk_id}",
                }
        return {
            "rule_served": True,
            "unresolved": False,
            "reason": None,
            "rule_advisory": top.value,
            "matched_rule_source": top.provenance_source,
            "matched_chunk_id": top.chunk_id,
            "conflict_reason": None,
        }

    @staticmethod
    def _no_standing_disposition() -> dict[str, Any]:
        return {
            "rule_served": False,
            "unresolved": True,
            "reason": "no-rule",
            "rule_advisory": None,
            "matched_rule_source": None,
            "matched_chunk_id": None,
            "conflict_reason": None,
        }

    # ------------------------------------------------------------ visibility

    def note_capture(self, profile_id: str, session_id: str) -> None:
        """Record one capture ingest for the session (the visibility latch).

        Called from the ingest route after the segmenter accepted the event.
        Recording is mode-independent: the latch waits through off and fires on
        the first pull under a rendering mode. The latch value stays in the map
        after firing (True -> False): once-per-session, never re-armed by a
        later capture in the same session.
        """
        with self._capture_lock:
            key = (profile_id, session_id)
            self._capture_counts[key] = self._capture_counts.get(key, 0) + 1
            if key not in self._capture_first:
                self._capture_first[key] = True

    def _capture_signal(self, profile_id: str, session_id: str) -> bool | int:
        """Consume and report the pending capture signal under the live mode.

        off -> False (nothing consumed, the latch stays armed); compact ->
        the once-per-session latch (true exactly once, the only consumption of
        the latch); verbose -> the capture count since the last served count
        (false when nothing new) — the count never touches the latch, so a
        later compact flip still fires the first-capture line. Keys are
        resolved by session_id like the pending slot, so a bound agent's
        effective-profile parking never orphans the signal.
        """
        mode = self._config.visibility.mode
        with self._capture_lock:
            exact = (profile_id, session_id)
            if mode == "off":
                return False
            key = exact
            if key not in self._capture_first and key not in self._capture_counts:
                for k in self._capture_first:
                    if k[1] == session_id:
                        key = k
                        break
            if mode == "verbose":
                count = self._capture_counts.pop(key, 0)
                return count if count > 0 else False
            if self._capture_first.get(key) is True:
                self._capture_first[key] = False
                return True
            return False

    def _visibility_payload(self, profile_id: str, session_id: str) -> dict[str, Any]:
        """The recall-pending visibility field: mode + consumed capture signal."""
        return {"mode": self._config.visibility.mode, "capture": self._capture_signal(profile_id, session_id)}

    def transcript_ordinal_dedupes(
        self, profile_id: str, session_id: str, ordinal: int, rollout_id: str | None = None
    ) -> bool:
        """True when the ordinal is at or below the session's high watermark:
        an ingest-boundary replay that must not segment again (PRD-272 §9.3)."""
        with self._capture_lock:
            stored = self._transcript_ordinals.get((profile_id, session_id, rollout_id))
            return stored is not None and ordinal <= stored

    def transcript_watermark(
        self, profile_id: str, session_id: str, rollout_id: str | None = None
    ) -> int | None:
        """The session's stored high watermark, None before the first ordinal."""
        with self._capture_lock:
            return self._transcript_ordinals.get((profile_id, session_id, rollout_id))

    def note_transcript_ordinal(
        self, profile_id: str, session_id: str, ordinal: int, rollout_id: str | None = None
    ) -> int:
        """Raise the session's high watermark to the max; returns the watermark
        after the update. The ingest route gates this on segmenter acceptance."""
        with self._capture_lock:
            key = (profile_id, session_id, rollout_id)
            stored = self._transcript_ordinals.get(key)
            updated = ordinal if stored is None else max(stored, ordinal)
            self._transcript_ordinals[key] = updated
            return updated

    def _visibility_mode_payload(self) -> dict[str, Any]:
        """The session/recent visibility field (mode only)."""
        return {"mode": self._config.visibility.mode}

    def recall_pending(self, profile_id: str, session_id: str, seen_chunk_ids: list[str]) -> dict[str, Any]:
        """Serve the pending slot (D6): the caller's seen ids (its T1-injected
        flat list, <=16) join the daemon's SERVED-ids set as the pull-time
        exclusion — the merged set selects the candidates; only a NON-EMPTY
        serve consumes the slot and persists the served ids (serve =
        mark-seen, the stale-scan safety net). An empty serve (everything
        excluded) leaves the slot untouched so a fresh pull can still consume
        it — D8's "empty pull keeps the flag armed" depends on exactly this.
        The whole exchange is atomic under the lock.

        ``budget_chars`` reports the daemon's effective item budget (the
        selection cap the hook must respect when re-checking the block).
        ``slot_consumed`` reports whether the slot is/was consumed: true for a
        serve that consumed it, and — via the consumed tombstone (QA
        BLOCKER-2) — true for a retry pull after an earlier serve, so the hook
        clears its arm instead of pulling an empty slot forever. NIT-4: the
        serve+mark is gated on ``enabled`` — a config-off pull consumes
        nothing and marks nothing, so a later flip-on still serves the parked
        selection. NIT-6: a pull for a session with no slot never materializes
        any lifecycle state."""
        key = (profile_id, session_id)
        enabled = self._config.capture.auto_recall
        budget = self._config.capture.auto_recall_budget_chars
        # B1 event flags — computed even when disabled (disabled => fired false)
        live = None
        if enabled:
            live = self._live_provider_event(profile_id, session_id)
        detector_fired = live is not None
        if not enabled:
            return {
                "enabled": False,
                "items": [],
                "non_focal_above_floor": 0,
                "budget_chars": budget,
                "slot_consumed": False,
                "detector_fired": False,
                "rule_served": False,
                "rule_count": 0,
                "unresolved": False,
                "provider": None,
                "model": None,
                "status": None,
                "reason": "disabled",
                "rule_advisory": None,
                "matched_rule_source": None,
                "matched_chunk_id": None,
                "conflict_reason": None,
                # the capture signal rides even a disabled pull — the
                # stateless hook renders it alone when nothing else is served.
                "visibility": self._visibility_payload(profile_id, session_id),
            }
        with self._pending_lock:
            # session-scoped sweep: pending is parked under effective profile
            # (bound agent → bound profile) while the hook pull carries the
            # wire profile_id. Like end_session, sweep by session_id so the
            # effective slot is found regardless of wire.
            actual_key = key
            slot = self._pending_slots.get(key)
            if slot is None:
                for k in self._pending_slots:
                    if k[1] == session_id:
                        actual_key = k
                        slot = self._pending_slots.get(k)
                        break
            # served set follows the actual pending slot when found
            served = self._seen_chunk_ids.get(actual_key if slot is not None else key)
            # fallback sweep for served when slot was swept
            if served is None and slot is not None and actual_key != key:
                served = self._seen_chunk_ids.get(actual_key)
            excluded = (served if served is not None else frozenset()) | set(seen_chunk_ids)
            # slot already resolved via sweep
            items = [item for item in slot if item["id"] not in excluded] if slot is not None else []
            if items:
                if served is None:
                    served = set()
                    self._seen_chunk_ids[actual_key] = served
                served.update(item["id"] for item in items)
                self._pending_slots.pop(actual_key, None)
                non_focal = self._pending_non_focal.pop(actual_key, 0)
                self._pending_consumed[actual_key] = True  # the serve leaves its tombstone
                # B2.7: accrue the daemon-side T2 char count (budget_consumed).
                served_chars = sum(len(item["text"]) + 1 for item in items)
                self._budget_consumed[actual_key] = self._budget_consumed.get(actual_key, 0) + served_chars
                # T2 observability: aggregate-only since-boot counters (no per-session
                # breakdown, no text, no ids — observation numbers only).
                if self._observability is not None:
                    self._observability.note_recall_injection(served_chars)
                slot_consumed = True
            elif slot is not None:
                # D6 empty serve: the slot survives so a fresh pull can still
                # consume it; nothing is marked, the tombstone is untouched.
                non_focal = self._pending_non_focal.get(actual_key, 0)
                slot_consumed = False
            else:
                # No slot: check tombstone with sweep as well
                tomb_key = key
                if key not in self._pending_consumed:
                    for k in self._pending_consumed:
                        if k[1] == session_id:
                            tomb_key = k
                            break
                non_focal = 0
                slot_consumed = self._pending_consumed.get(tomb_key, False)
        # B1 per-event flags: while a PROVIDER_FAILURE nomination is live,
        # return explicit unresolved when no typed rule exists; never vanished.
        rule_served = False
        rule_count = 0
        unresolved = False
        provider = None
        model = None
        status = None
        reason: str | None = None
        rule_advisory: str | None = None
        matched_rule_source: str | None = None
        matched_chunk_id: str | None = None
        conflict_reason: str | None = None
        if detector_fired and live is not None:
            provider = live.provider
            model = live.model
            status = live.status
            # B2: deterministically select a serving standing rule for this
            # live nomination; consume-once (B1) preserves the one-shot arm.
            selection = self._select_standing_rule(
                profile_id=profile_id,
                session_id=session_id,
                provider=live.provider,
                model=live.model,
                status=live.status,
                retryable=live.retryable,
            )
            rule_served = bool(selection["rule_served"])
            unresolved = bool(selection["unresolved"])
            reason = selection["reason"]
            rule_advisory = selection["rule_advisory"]
            matched_rule_source = selection["matched_rule_source"]
            matched_chunk_id = selection["matched_chunk_id"]
            conflict_reason = selection["conflict_reason"]
            rule_count = 1 if rule_served else 0
            self._consume_provider_event(profile_id, session_id, live.id)
        response_items = items
        if items:
            serve_id = self._next_serve_id(profile_id, session_id)
            response_items = [{**item, "serve_id": serve_id} for item in items]
            self._record_served(
                profile_id=profile_id,
                session_id=session_id,
                serve_id=serve_id,
                pairs=[
                    (
                        ConsumptionEvidenceKind.NODE
                        if str(item.get("kind")) in {"node", "graph"}
                        else ConsumptionEvidenceKind.CHUNK,
                        str(item.get("id", "")),
                    )
                    for item in items
                ],
            )
        return {
            "enabled": True,
            "items": response_items,
            "non_focal_above_floor": non_focal,
            "budget_chars": budget,
            "slot_consumed": slot_consumed,
            "detector_fired": detector_fired,
            "rule_served": rule_served,
            "rule_count": rule_count,
            "unresolved": unresolved,
            "provider": provider,
            "model": model,
            "status": status,
            "reason": reason,
            "rule_advisory": rule_advisory,
            "matched_rule_source": matched_rule_source,
            "matched_chunk_id": matched_chunk_id,
            "conflict_reason": conflict_reason,
            # the visibility field is additive (absent => off for the hook).
            "visibility": self._visibility_payload(profile_id, session_id),
        }

    def end_session(self, profile_id: str, session_id: str) -> None:
        """Drop a settled session's pending slot, probe count, seen-set and
        consumed tombstone (D6 + QA BLOCKER-2): /session/end is the terminal
        signal — a pull after the settle finds nothing to serve, the tombstone
        is gone, and the seen-set stops accumulating. The settlement epoch is
        bumped under the lock (NIT-5b): a scan started BEFORE the settle can
        never re-park a slot afterwards.

        Profile-bound routing (#130) parks pending slots under the effective
        profile, while the settle request carries the wire profile_id. To avoid
        orphan slots, the drop is by session_id — every profile key for that
        session is cleared and its epoch bumped.
        """
        key = (profile_id, session_id)
        with self._pending_lock:
            # exact key
            self._pending_slots.pop(key, None)
            self._pending_non_focal.pop(key, None)
            self._seen_chunk_ids.pop(key, None)
            self._pending_consumed.pop(key, None)
            self._budget_consumed.pop(key, None)
            self._scan_seq.pop(key, None)
            # the capture latch and count die with the session
            with self._capture_lock:
                self._capture_first.pop(key, None)
                self._capture_counts.pop(key, None)
                for k in [k for k in self._capture_first if k[1] == session_id and k != key]:
                    self._capture_first.pop(k, None)
                for k in [k for k in self._capture_counts if k[1] == session_id and k != key]:
                    self._capture_counts.pop(k, None)
                for ordinal_key in [k for k in self._transcript_ordinals if k[1] == session_id]:
                    self._transcript_ordinals.pop(ordinal_key, None)
            # B1: a settled session drops its consumed provider-event marks —
            # the arm never survives /session/end.
            for done in [k for k in self._provider_event_consumed if k[:2] == key or k[1] == session_id]:
                self._provider_event_consumed.discard(done)
            # B1: record the settle cutoff so pre-end rows never re-arm; a
            # later genuine error in the same session id still arms (its
            # observed_at is newer than the cutoff). Bounded: drop oldest.
            self._provider_event_settled[key] = time.time()
            if len(self._provider_event_settled) > 512:
                oldest = min(self._provider_event_settled, key=lambda k: self._provider_event_settled[k])
                del self._provider_event_settled[oldest]
            # orphan pending slots parked under the effective profile (bound
            # agent's wire vs effective mismatch) — sweep any other profile
            # keys for the same session_id
            for k in list(self._pending_slots.keys()):
                if k[1] == session_id and k != key:
                    self._pending_slots.pop(k, None)
            for k in list(self._pending_non_focal.keys()):
                if k[1] == session_id and k != key:
                    self._pending_non_focal.pop(k, None)
            for k in list(self._seen_chunk_ids.keys()):
                if k[1] == session_id and k != key:
                    self._seen_chunk_ids.pop(k, None)
            for k in list(self._pending_consumed.keys()):
                if k[1] == session_id and k != key:
                    self._pending_consumed.pop(k, None)
            for k in list(self._budget_consumed.keys()):
                if k[1] == session_id and k != key:
                    self._budget_consumed.pop(k, None)
            for k in list(self._scan_seq.keys()):
                if k[1] == session_id and k != key:
                    self._scan_seq.pop(k, None)
            # bump epoch for the exact key and any orphan keys
            self._session_epoch[key] = self._session_epoch.get(key, 0) + 1
            for k in list(self._session_epoch.keys()):
                if k[1] == session_id and k != key:
                    self._session_epoch[k] = self._session_epoch.get(k, 0) + 1

    # ------------------------------------------------------------ reinforce (B2.1 T3)

    def reinforce(
        self,
        *,
        profile_id: str,
        chunk_ids: list[str],
        node_ids: list[str],
    ) -> dict[str, Any]:
        """T3 consumption-evidence reinforcement (B2.1): apply the Reinforcer's
        FR-4.2 rebound to the attested chunk/node usage. Best-effort like the
        recall accounting path — a store fault must never fail the hook's
        fire-and-forget POST, and unknown ids are ignored silently.

        ``profile_id`` is deliberately NOT forwarded: target resolution is
        profile-agnostic by design (the ids are unguessable store keys and the
        usage is attested server-side by the hook's citation guard, so there
        is no cross-profile guessing surface to defend against)."""
        del profile_id  # the Reinforcer resolves targets store-side
        try:
            self._reinforcer.record_hits(chunk_ids, node_ids)
        except Exception:  # pragma: no cover - usage accounting must not fail the caller
            logger.warning("reinforce event write failed; consumption guard proceeds", exc_info=True)
        return {"status": "ok"}

    # ------------------------------------------------------------ export

    def export(self, *, profile_id: str, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """Stable paged profile dump including provenance (schema-tagged)."""
        chunk_page = self._stores.vector.list_chunks(
            ChunkFilter(profile_id=profile_id), Page(offset=offset, limit=limit)
        )
        node_page = self._stores.graph.list_nodes(
            NodeFilter(profile_id=profile_id), Page(offset=offset, limit=limit)
        )
        return {
            "schema": "mnemoseed.memory.export/1",
            "profile_id": profile_id,
            "chunks": [chunk.model_dump() for chunk in chunk_page.items],
            "nodes": [node.model_dump() for node in node_page.items],
            "paging": {
                "chunk_total": chunk_page.total,
                "node_total": node_page.total,
                "offset": offset,
                "limit": limit,
            },
        }

    # ------------------------------------------------------------ atlas (C-1)

    def atlas(
        self,
        *,
        profile_id: str,
        kind: str = "both",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Atlas listing + CHUNKS-ONLY PCA positions.

        Returns lightweight AtlasItem list with honest total and window-truncated
        flag. Positions are computed only over chunks via VectorStore.get_dense;
        nodes never participate in PCA. Algo is "pca" when window chunks with
        dense >=2 else "unavailable" with positions null. No sparse PCA, no
        client-side PCA.
        """
        # Honest totals: always count both stores to keep total = chunk_total + node_total.
        chunk_total = 0
        node_total = 0
        chunk_items: list[ChunkStamp] = []
        node_items: list[Any] = []
        if kind in ("both", "chunks"):
            chunk_page = self._stores.vector.list_chunks(
                ChunkFilter(profile_id=profile_id), Page(offset=offset, limit=limit)
            )
            chunk_total = chunk_page.total
            chunk_items = chunk_page.items
        else:
            # still need total for honest sum when kind != both? Use 0 for excluded kind
            # but fetch total via a counted query only if needed; keep cheap: query total only
            # when kind == nodes we already know node_total, chunk_total stays 0
            pass
        if kind in ("both", "nodes"):
            node_page = self._stores.graph.list_nodes(
                NodeFilter(profile_id=profile_id), Page(offset=offset, limit=limit)
            )
            node_total = node_page.total
            node_items = node_page.items
        if kind == "chunks":
            total = chunk_total
        elif kind == "nodes":
            total = node_total
        else:
            total = chunk_total + node_total

        # Build lightweight items
        items: list[dict[str, Any]] = []
        chunk_by_id: dict[str, ChunkStamp] = {}
        for chunk in chunk_items:
            chunk_by_id[chunk.chunk_id] = chunk
            items.append(
                {
                    "id": chunk.chunk_id,
                    "kind": "chunk",
                    "text_head": chunk.text[:120],
                    "decay_weight": chunk.decay_weight,
                    "is_explicit_pin": chunk.provenance.source == EXPLICIT_PIN_SOURCE,
                    "asserted_by": chunk.provenance.asserted_by,
                    "source": chunk.provenance.source,
                    "node_type": None,
                    "entities": list(chunk.cues.entities),
                    "ingested_at": chunk.ingested_at,
                    "valid_from": None,
                    "updated_at": None,
                    "flags": {
                        "consolidated": bool(chunk.consolidated),
                        "explicit_pin": chunk.provenance.source == EXPLICIT_PIN_SOURCE,
                        "needs_reconcile": bool(chunk.needs_reconcile),
                    },
                    "score": chunk.score,
                }
            )
        for node in node_items:
            statement = node.props.get("statement") if isinstance(node.props, dict) else None
            text_head = statement[:120] if isinstance(statement, str) else ""[:120]
            nt = node.node_type
            nt_val = nt.value if hasattr(nt, "value") else str(nt)
            items.append(
                {
                    "id": node.node_id,
                    "kind": "node",
                    "text_head": text_head,
                    "decay_weight": node.decay_weight,
                    "is_explicit_pin": False,
                    "node_type": nt_val,
                    "entities": list(node.entities),
                    "ingested_at": None,
                    "valid_from": node.valid_from,
                    "updated_at": node.updated_at,
                    "flags": {
                        "conflict": bool(getattr(node, "conflict_flag", False)),
                        "pending": bool(getattr(node, "pending_consolidation", False)),
                        "needs_reconcile": bool(getattr(node, "needs_reconcile", False)),
                        "peripheral_gaps": bool(getattr(node, "peripheral_gaps", False)),
                        "read_conflict": bool(getattr(node, "read_conflict_id", False)),
                    },
                    "confidence": getattr(node, "confidence", None),
                }
            )
        # When kind==both, sort combined by time desc for deterministic paging, then slice to limit if needed.
        if kind == "both":
            # Determine a time key: chunks ingested_at, nodes valid_from
            def _time_key(item: dict[str, Any]) -> float:
                if item["kind"] == "chunk":
                    return float(item["ingested_at"] or 0)
                return float(item["valid_from"] or 0)

            items.sort(key=_time_key, reverse=True)
            # Enforce unified limit: if per-type fetches gave up to 2*limit, trim to limit when offset==0
            if offset == 0 and len(items) > limit:
                items = items[:limit]
            # For offset>0 with unified paging, we'd need more fetched; keep honest truncation marker
            window_truncated = len(items) < total
        else:
            window_truncated = len(items) < total

        # Positions: CHUNKS-ONLY PCA via get_dense
        positions: dict[str, list[float]] | None = None
        algo: str = "unavailable"
        # Only chunks in the returned window participate; nodes omitted
        returned_chunk_ids = [item["id"] for item in items if item["kind"] == "chunk"]
        dense_map: dict[str, list[float]] = {}
        if returned_chunk_ids:
            try:
                dense_map = self._stores.vector.get_dense(returned_chunk_ids)  # type: ignore[attr-defined]
            except Exception:
                dense_map = {}
        if len(dense_map) >= 2:
            # Build matrix for PCA
            try:
                import numpy as np  # type: ignore[import-untyped]

                ordered_ids = list(dense_map.keys())
                vectors = [dense_map[cid] for cid in ordered_ids]
                mat = np.array(vectors, dtype=float)
                # Center columns
                mean = mat.mean(axis=0)
                centered = mat - mean
                # SVD
                _u, s, vt = np.linalg.svd(centered, full_matrices=False)
                # First PC projection: centered @ vt[0]
                if centered.shape[1] == 0 or s[0] == 0:
                    x_raw = np.zeros(len(ordered_ids))
                else:
                    # Use U * S for numerical stability; fallback to projection
                    try:
                        x_raw = _u[:, 0] * s[0]
                    except Exception:
                        x_raw = centered @ vt[0]
                # Normalize x to [-1,1]
                xmin = float(np.min(x_raw))
                xmax = float(np.max(x_raw))
                if xmax - xmin < 1e-9:
                    x_norm = np.zeros_like(x_raw)
                else:
                    x_norm = 2 * (x_raw - xmin) / (xmax - xmin) - 1
                # y normalized time (ingested_at) for those chunk ids
                times = [float(chunk_by_id[cid].ingested_at) for cid in ordered_ids]
                t_min = min(times)
                t_max = max(times)
                if t_max - t_min < 1e-9:
                    y_norm = [0.5] * len(ordered_ids)
                else:
                    y_norm = [(t - t_min) / (t_max - t_min) for t in times]
                positions = {}
                for idx, cid in enumerate(ordered_ids):
                    decay_w = float(chunk_by_id[cid].decay_weight)
                    z = 1.0 - decay_w
                    positions[cid] = [float(x_norm[idx]), float(y_norm[idx]), float(z)]
                algo = "pca"
            except Exception:
                positions = None
                algo = "unavailable"
        else:
            positions = None
            algo = "unavailable"

        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "window_truncated": window_truncated,
            "positions": positions,
            "algo": algo,
        }

    # ------------------------------------------------------------ forget_this

    def forget_this(
        self,
        *,
        profile_id: str,
        chunk_id: str | None = None,
        node_id: str | None = None,
        entity: str | None = None,
        actor: str = "console",
    ) -> dict[str, Any]:
        """GDPR deletion (design/03 storage-layer erasure). Chunks are physically
        deleted; graph nodes are tombstoned so their full version chains stay
        reachable through the store layer (versions / audit / timeline) while
        every current read stops seeing them."""
        removed_chunks: list[str] = []
        removed_nodes: list[str] = []
        if chunk_id is not None:
            if self._stores.vector.get_chunk(chunk_id) is None:
                raise MemoryNotFoundError(f"chunk {chunk_id!r} not found")
            self._stores.vector.delete_chunk(chunk_id)
            removed_chunks.append(chunk_id)
        if node_id is not None:
            if self._stores.graph.get_node(node_id) is None:
                raise MemoryNotFoundError(f"node {node_id!r} not found")
            self._stores.graph.tombstone(node_id, deleted_at=time.time())
            removed_nodes.append(node_id)
        if entity is not None:
            for chunk in self._stores.vector.list_chunks(
                ChunkFilter(profile_id=profile_id, entities=(entity,)), Page(offset=0, limit=1000)
            ).items:
                self._stores.vector.delete_chunk(chunk.chunk_id)
                removed_chunks.append(chunk.chunk_id)
            for node in self._stores.graph.list_nodes(
                NodeFilter(profile_id=profile_id, entities=(entity,)), Page(offset=0, limit=1000)
            ).items:
                self._stores.graph.tombstone(node.node_id, deleted_at=time.time())
                removed_nodes.append(node.node_id)
        self._audit(
            profile_id,
            "forget_this",
            {"chunks": removed_chunks, "nodes": removed_nodes, "profile_id": profile_id},
            actor=actor,
        )
        return {"removed": {"chunks": removed_chunks, "nodes": removed_nodes}}

    # ------------------------------------------------------------ supersede

    def supersede(
        self,
        *,
        profile_id: str,
        superseded_node_id: str,
        successor_node_id: str,
        actor: str = "console",
    ) -> dict[str, Any]:
        """Deliberate belief replacement between two existing current nodes:
        the superseded node's current revision closes and the SUPERSEDES edge
        to the successor lands as ONE store transaction (a failure rolls both
        back, never a half-superseded node). Red line: only this verb writes
        the edge — recall and scoring never supersede as a side effect. The
        audit row records a completed supersession only."""
        if superseded_node_id == successor_node_id:
            raise ValueError("a node cannot supersede itself")
        superseded = self._stores.graph.get_node(superseded_node_id)
        if superseded is None or superseded.profile_id != profile_id:
            raise MemoryNotFoundError(f"node {superseded_node_id!r} not found")
        successor = self._stores.graph.get_node(successor_node_id)
        if successor is None or successor.profile_id != profile_id:
            raise MemoryNotFoundError(f"node {successor_node_id!r} not found")
        closed_at = time.time()
        closed = self._stores.graph.supersede_link(
            superseded_node_id,
            successor_node_id,
            profile_id=profile_id,
            closed_at=closed_at,
        )
        if not closed:
            # The target lost its current revision between the check above and
            # the write (concurrent close): report it, never claim success.
            raise MemoryNotFoundError(f"node {superseded_node_id!r} has no current revision to close")
        self._audit(
            profile_id,
            "supersede",
            {
                "superseded_node_id": superseded_node_id,
                "successor_node_id": successor_node_id,
                "closed_at": closed_at,
                "profile_id": profile_id,
            },
            actor=actor,
        )
        return {"superseded": superseded_node_id, "successor": successor_node_id}

    # ------------------------------------------------------------ plumbing

    def _live_chunk_ids(self, profile_id: str, chunk_ids: Sequence[str]) -> set[str]:
        """Which of these chunk ids still exist in the vector store.

        ONE profile-scoped query for the whole batch: evidence-fate
        resolution stays a single round-trip per read page, never a per-id
        probe. Empty input short-circuits without touching the store.
        """
        ids = tuple(dict.fromkeys(chunk_ids))
        if not ids:
            return set()
        page = self._stores.vector.list_chunks(
            ChunkFilter(profile_id=profile_id, chunk_ids=ids), Page(offset=0, limit=len(ids))
        )
        return {chunk.chunk_id for chunk in page.items}

    def list_error_events(self, *, profile_id: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """Profile-scoped error_events read with evidence-fate resolution.

        The ledger is append-only, but purge/forget delete the chunk rows the
        pointers reference — so every CHUNK pointer resolves against the live
        store on READ and surfaces ``evidence_retired`` instead of dangling
        (ledger pointers share fate with their evidence). The ledger row
        itself is never rewritten.
        """
        from mnemoseed_local.storage.ports import ErrorEventFilter

        page = self._stores.meta.query_error_events(
            ErrorEventFilter(profile_id=profile_id), Page(offset=offset, limit=limit)
        )
        live_ids = self._live_chunk_ids(
            profile_id,
            [e.evidence_ptr.id for e in page.items if e.evidence_ptr.kind is EvidenceKind.CHUNK],
        )
        return {
            "profile_id": profile_id,
            "items": [
                {
                    "id": e.id,
                    "profile_id": e.profile_id,
                    "signal_type": e.signal_type.value,
                    "observed_at": e.observed_at,
                    "evidence_kind": e.evidence_ptr.kind.value,
                    "evidence_id": e.evidence_ptr.id,
                    "evidence_retired": (
                        None
                        if e.evidence_ptr.kind is not EvidenceKind.CHUNK
                        else e.evidence_ptr.id not in live_ids
                    ),
                    "session_id": e.session_id,
                    "turn_start": e.turn_range.start if e.turn_range else None,
                    "turn_end": e.turn_range.end if e.turn_range else None,
                    "detector_id": e.detector_id,
                    "eligibility_tag": e.eligibility_tag,
                    "composite_group_id": e.composite_group_id,
                    "provider": e.provider,
                    "model": e.model,
                    "status": e.status,
                    "reason": e.reason,
                    "retryable": e.retryable,
                }
                for e in page.items
            ],
            "total": page.total,
            "offset": page.offset,
            "limit": page.limit,
        }

    def recall_feedback(
        self,
        *,
        profile_id: str,
        kind: str,
        observed_at: str,
        actor: str,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Append one miss signal to the immutable audit ledger and nothing else."""
        self._stores.meta.audit_append(
            AuditEntry(
                actor=actor,
                action="recall_feedback",
                detail={"profile_id": profile_id, "kind": kind, "observed_at": observed_at},
                at=time.time(),
            )
        )
        attributed = bool(correlation_id)
        try:
            appended = self._stores.meta.append_consumption_event(
                ConsumptionEvent(
                    profile_id=profile_id,
                    correlation_id=correlation_id or "",
                    event_kind=ConsumptionEventKind.CONSUMED_EXPLICIT,
                    evidence_kind=ConsumptionEvidenceKind.CHUNK,
                    evidence_id=correlation_id or "",
                    source=ConsumptionSource.AGENT_TOOL,
                    observed_at=datetime.fromisoformat(observed_at.replace("Z", "+00:00")).timestamp(),
                    method=(
                        ConsumptionMethod.EXPLICIT_NOT_USEFUL
                        if attributed
                        else ConsumptionMethod.EXPLICIT_UNKNOWN
                    ),
                )
            )
            if appended and self._observability is not None:
                self._observability.note_consumption_event(ConsumptionEventKind.CONSUMED_EXPLICIT.value)
        except Exception:
            logger.warning("consumption feedback append failed", exc_info=True)
        return {"ok": True, "kind": kind, "observed_at": observed_at}

    def _audit(self, profile_id: str, action: str, detail: dict[str, Any], *, actor: str = "console") -> None:
        self._stores.meta.audit_append(AuditEntry(actor=actor, action=action, detail=detail, at=time.time()))


# ---------------------------------------------------------------- router

# A2 local trim: NO identity gate — the daemon is localhost-only by default and
# every route takes an explicit profile_id. Audit attribution comes from the
# X-MnemoSeed-Actor header (cli|console), default "console".
router = APIRouter()


def _route_404(exc: MemoryNotFoundError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/memory/recall")
def memory_recall(req: RecallRequest, request: Request) -> dict[str, Any]:
    service: MemoryService = request.app.state.memory
    try:
        return service.recall(
            profile_id=req.profile_id,
            query=req.query,
            host=req.host,
            project=req.project,
            time_bucket=req.time_bucket,
            top_k=req.top_k,
            budget=req.budget,
            session_id=req.session_id,
        )
    except SnapshotPinLost as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/memory/remember")
def memory_remember(req: RememberRequest, request: Request) -> dict[str, Any]:
    service: MemoryService = request.app.state.memory
    return service.remember(
        profile_id=req.profile_id,
        text=req.text,
        actor=resolve_actor(request),
        rules=req.rules,
        capture=req.capture,
    )


@router.post("/memory/audit")
def memory_audit(req: AuditRequest, request: Request) -> dict[str, Any]:
    service: MemoryService = request.app.state.memory
    try:
        return service.audit(profile_id=req.profile_id, node_id=req.node_id, chunk_id=req.chunk_id)
    except MemoryNotFoundError as exc:
        raise _route_404(exc) from exc


@router.post("/memory/timeline")
def memory_timeline(req: TimelineRequest, request: Request) -> dict[str, Any]:
    service: MemoryService = request.app.state.memory
    try:
        return service.timeline(profile_id=req.profile_id, node_id=req.node_id)
    except MemoryNotFoundError as exc:
        raise _route_404(exc) from exc


@router.post("/memory/export")
def memory_export(req: ExportRequest, request: Request) -> dict[str, Any]:
    service: MemoryService = request.app.state.memory
    return service.export(profile_id=req.profile_id, offset=req.offset, limit=req.limit)


@router.post("/memory/atlas")
def memory_atlas(req: AtlasRequest, request: Request) -> dict[str, Any]:
    service: MemoryService = request.app.state.memory
    return service.atlas(
        profile_id=req.profile_id,
        kind=req.kind,
        offset=req.offset,
        limit=req.limit,
    )


@router.post("/session/recent")
def session_recent(req: SessionRecentRequest, request: Request) -> dict[str, Any]:
    """B2 (PRD-B2): time-ordered session tails for the resume seam — the
    "continue where the last conversation ended" surface, verbatim chunks,
    newest session group first, tails ascending. ``exclude_session_id`` lets
    the session-start injection read skip the caller's own session.

    When ``resume_query`` is set, scoped-resume matching (issue #187) replaces
    the profile-global recency — only sessions whose USER segments contain
    extracted anchor identifiers are returned, filtered to root sessions when
    ``self_parent_id`` is None.

    With ``caller_cwd`` the recovery contract applies: the workspace is
    verified against the project binding registry first, the raw prompt and
    the caller scope stay separate inputs, and every ambiguity is an explicit
    unresolved result."""
    service: MemoryService = request.app.state.memory
    sessions = getattr(getattr(request.app.state, "capture", None), "sessions", None)
    active = frozenset(sessions()) if sessions is not None else frozenset()
    return service.session_recent(
        profile_id=req.profile_id,
        per_session=req.per_session,
        sessions=req.sessions,
        exclude_session_id=req.exclude_session_id,
        self_session_id=req.self_session_id,
        active_sessions=active,
        resume_query=req.resume_query,
        self_parent_id=req.self_parent_id,
        caller_cwd=req.caller_cwd,
    )


@router.post("/api/v1/host/capture-evidence")
def host_capture_evidence(req: HostCaptureEvidenceRequest, request: Request) -> dict[str, Any]:
    """The host status capture read: the newest persisted chunk attributed to
    the host within the profile's store, plus the profile's newest persisted
    chunk overall as context. Observational only — it changes nothing."""
    service: MemoryService = request.app.state.memory
    return service.host_capture_evidence(profile_id=req.profile_id, host=req.host)


@router.post("/session/windows")
def session_windows(req: SessionWindowsRequest, request: Request) -> dict[str, Any]:
    """Exact per-session chunk windows for the time-comparison surface: the
    daemon supplies the structure, the consumer decides which window a mtime
    belongs to."""
    service: MemoryService = request.app.state.memory
    sessions = getattr(getattr(request.app.state, "capture", None), "sessions", None)
    active = frozenset(sessions()) if sessions is not None else frozenset()
    return service.session_windows(profile_id=req.profile_id, sessions=req.sessions, active_sessions=active)


@router.post("/session/recall-pending")
def session_recall_pending(req: RecallPendingRequest, request: Request) -> dict[str, Any]:
    """B2.1 T2 (PRD-B2.1): the mid-session auto-recall pull — serve the focal
    selection parked by the session's most recent user prompt (ack-implies-
    ready), merging the caller's seen ids so chunks it already holds are
    never re-served."""
    service: MemoryService = request.app.state.memory
    return service.recall_pending(
        profile_id=req.profile_id,
        session_id=req.session_id,
        seen_chunk_ids=req.seen_chunk_ids,
    )


@router.post("/memory/reinforce")
def memory_reinforce(req: ReinforceRequest, request: Request) -> dict[str, Any]:
    """B2.1 T3 (PRD-B2.1): consumption-evidence reinforcement — the hook's
    consumption guard attests that an injected slice was actually cited by the
    assistant, and this endpoint turns that attestation into a real usage
    event (TA-6: being injected is not being used)."""
    service: MemoryService = request.app.state.memory
    return service.reinforce(
        profile_id=req.profile_id,
        chunk_ids=req.chunk_ids,
        node_ids=req.node_ids,
    )


@router.post("/memory/error_events")
def memory_error_events(req: ErrorEventsRequest, request: Request) -> dict[str, Any]:
    """B1 read route: profile-scoped error_events with evidence-fate resolution."""
    service: MemoryService = request.app.state.memory
    return service.list_error_events(profile_id=req.profile_id, limit=req.limit, offset=req.offset)


@router.post("/memory/consumption")
def memory_consumption(req: ConsumptionRequest, request: Request) -> dict[str, Any]:
    """Append host-observed consumption evidence; no ranking or retention effect."""
    service: MemoryService = request.app.state.memory
    return service.record_consumption(
        profile_id=req.profile_id,
        host=req.host,
        session_id=req.session_id,
        items=req.items,
        serve_id=req.serve_id,
    )


@router.post("/memory/recall_feedback")
def memory_recall_feedback(req: RecallFeedbackRequest, request: Request) -> dict[str, Any]:
    """Store-only one-shot recall miss signal; no ranking or retention effect."""
    service: MemoryService = request.app.state.memory
    return service.recall_feedback(
        profile_id=req.profile_id,
        kind=req.kind,
        observed_at=req.observed_at,
        actor=resolve_actor(request),
        correlation_id=req.correlation_id,
    )


@router.post("/memory/forget_this")
def memory_forget_this(req: ForgetRequest, request: Request) -> dict[str, Any]:
    service: MemoryService = request.app.state.memory
    try:
        return service.forget_this(
            profile_id=req.profile_id,
            chunk_id=req.chunk_id,
            node_id=req.node_id,
            entity=req.entity,
            actor=resolve_actor(request),
        )
    except MemoryNotFoundError as exc:
        raise _route_404(exc) from exc


@router.post("/memory/supersede")
def memory_supersede(req: SupersedeRequest, request: Request) -> dict[str, Any]:
    service: MemoryService = request.app.state.memory
    try:
        return service.supersede(
            profile_id=req.profile_id,
            superseded_node_id=req.superseded_node_id,
            successor_node_id=req.successor_node_id,
            actor=resolve_actor(request),
        )
    except MemoryNotFoundError as exc:
        raise _route_404(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


# ------------------------------------------------------------ /dream surface


def _trigger_payload(status: TriggerStatus) -> dict[str, Any]:
    """Serialized trigger observability (state, pending depths, ranges)."""
    last = status.last_event
    current = status.current_range
    return {
        "profile_id": status.profile_id,
        "state": status.state.value,
        "pending_queue": status.pending_queue,
        "pending_manual": status.pending_manual,
        "pending_provider": status.pending_provider,
        "last_event": (
            {
                "kind": last.kind.value,
                "profile_id": last.profile_id,
                "turn_range": {"start": last.turn_range.start, "end": last.turn_range.end},
                "fired_at": last.fired_at,
            }
            if last is not None
            else None
        ),
        "current_range": ({"start": current.start, "end": current.end} if current is not None else None),
    }


@router.post("/memory/dream_once")
async def memory_dream_once(req: DreamRequest, request: Request) -> dict[str, Any]:
    """One manual dream cycle (FR-2.8 ``dream --once``).

    The launch decision is made on the dream worker thread (the /memory surface
    must never block on the snapshot -> reflect -> merge chain); the handler
    awaits the worker's decision so the response keeps the same ``launched`` /
    ``state`` contract the synchronous path had.
    """
    worker: DreamWorker = request.app.state.dream_worker
    submission = await worker.submit_dream_once(req.profile_id)
    trigger: DreamTrigger = request.app.state.dream
    status = trigger.status(req.profile_id)
    payload = _trigger_payload(status)
    payload["launched"] = submission.launched
    if submission.reason is not None:
        payload["reason"] = submission.reason
    return payload


@router.post("/memory/dream_status")
async def memory_dream_status(req: DreamRequest, request: Request) -> dict[str, Any]:
    trigger: DreamTrigger = request.app.state.dream
    payload = _trigger_payload(trigger.status(req.profile_id))
    payload.update(_dream_data_status(request, req.profile_id))
    return payload


def _dream_data_status(request: Request, profile_id: str) -> dict[str, Any]:
    """The owner's data-status block: pending pool vs threshold, the digested
    watermark, and dream history (committed runs + failed extractions by
    class). Read-only over existing store surfaces; missing data renders
    honest zeros/nulls."""
    stores: Any = request.app.state.stores
    config: Any = request.app.state.config
    pool_state = stores.meta.pool_state(profile_id)
    watermark = (
        {"start": pool_state.watermark.start, "end": pool_state.watermark.end}
        if pool_state.watermark is not None
        else None
    )

    failed_counts: dict[str, int] = {}
    audit_offset = 0
    while True:
        page = stores.meta.audit_query(
            AuditFilter(action="dream_extract_failed"),
            Page(offset=audit_offset, limit=200),
        )
        for entry in page.items:
            detail = entry.detail if isinstance(entry.detail, dict) else {}
            failure_class = str(detail.get("failure_class") or "unknown")
            failed_counts[failure_class] = failed_counts.get(failure_class, 0) + 1
        audit_offset += len(page.items)
        if not page.items or audit_offset >= page.total:
            break

    runs_committed = 0
    last_commit_at: str | None = None
    runs_offset = 0
    while True:
        page = stores.meta.list_dream_runs(DreamRunFilter(), Page(offset=runs_offset, limit=200))
        for run in page.items:
            if run.finished_at is not None:
                runs_committed += 1
                stamp = iso8601_utc(run.finished_at)
                if last_commit_at is None or stamp > last_commit_at:
                    last_commit_at = stamp
        runs_offset += len(page.items)
        if not page.items or runs_offset >= page.total:
            break

    receipt_counts = stores.graph.count_reconciliation_receipts(profile_id=profile_id)
    deferred_count = stores.meta.count_reconciliation_deferred(profile_id=profile_id)
    reconcile = {
        "accepted": receipt_counts.get("accepted", 0),
        "rejected": receipt_counts.get("rejected", 0),
        "deferred": deferred_count,
        "unresolved": receipt_counts.get("unresolved", 0),
    }

    return {
        "pool": {
            "balance": pool_state.balance,
            "threshold": config.dream.floor_pool_points,
            "pending": pool_state.balance,
            "lifetime_filed": pool_state.filed_points_total,
        },
        "watermark": watermark,
        "history": {
            "committed_runs": runs_committed,
            "last_commit_at": last_commit_at,
            "extract_failures": dict(sorted(failed_counts.items())),
        },
        "reconcile": reconcile,
    }

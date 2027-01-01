"""Storage port interfaces, capability flags, and the startup gate.

The storage layer is ports-and-adapters: four port interfaces (VectorStore,
GraphStore, MetaStore, Embedder) with a fixed method surface (prd-08 appendix B),
a driver registry behind each port (named multi-instance per layer), and a
capability gate that runs against the resolved config at daemon boot.

Backends are not interchangeable: every driver honestly declares its capability
set, and missing capabilities produce explicit degradations or a refused startup
— never silent failures.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar, Literal, Protocol

from pydantic import BaseModel, Field

from mnemoseed_local.schema.graph import Edge, GraphNode, NodeType
from mnemoseed_local.schema.stamp import ChunkStamp

# ---------------------------------------------------------------- data types


class RecallRule(BaseModel):
    """One standing constraint attached to a chunk (B2.7 Scheme 2-lite).

    ``value``'s shape is decided by ``kind``: ``exclude_entities`` is a list of
    entity names, ``entity_boost`` is ``[entity, coefficient]`` (the single
    ``value`` slot carries both as strings), ``focal_floor``/``budget_chars``/
    ``time_window`` are numeric. ``ttl_turns`` decays daemon-side per turn
    (>0); 0 means permanent. ``scope`` selects the aggregation surface.
    """

    kind: Literal[
        "focal_floor", "budget_chars", "exclude_entities", "entity_boost", "time_window", "standing_rule"
    ]
    value: float | str | list[str]
    ttl_turns: int = 0
    scope: Literal["profile", "session", "global"] = "session"
    session_id: str | None = None


class RulesBudgetBlock(BaseModel):
    """The standing-constraint budget the daemon serves on /session/recent.

    The daemon is the only budget authority: the hook passes the block through
    verbatim (never interprets it). ``exclude_entities`` is the union of the
    matching rules; ``entity_boost`` takes the max coefficient per entity;
    ``budget_consumed`` is the daemon-side T2 char count at call time.
    """

    auto_recall_focal_floor: float
    auto_recall_budget_chars: int
    exclude_entities: list[str] = Field(default_factory=list)
    entity_boost: dict[str, float] = Field(default_factory=dict)
    time_window_turns: int | None = None
    budget_consumed: int = 0


@dataclass(frozen=True)
class SparseVector:
    """Structured sparse vector: parallel index/value pairs (never a dense array).

    The bge-m3 sparse output is ~250k dimensions with few non-zero entries.
    """

    indices: tuple[int, ...]
    values: tuple[float, ...]

    def __post_init__(self) -> None:
        if len(self.indices) != len(self.values):
            raise ValueError("sparse indices and values must be parallel")


@dataclass(frozen=True)
class Page:
    """Pagination cursor for filtered list reads."""

    offset: int = 0
    limit: int = 50


@dataclass(frozen=True)
class PageResult[T]:
    """One page of a filtered list read."""

    items: list[T]
    total: int
    offset: int
    limit: int


@dataclass(frozen=True)
class WeightUpdate:
    """Bulk vector-weight update (decay / reinforcement write-back)."""

    chunk_id: str
    decay_weight: float | None = None
    last_reinforced: float | None = None
    reinforce_count: int | None = None


class RecallSurface(StrEnum):
    """The recall surface a read or hit belongs to.

    ``ACTIVE`` is the restrained surface (candidate-pool floors keep faded
    memories out); ``EXPLICIT`` is the user-requested surface where decay only
    ranks and every stored chunk of the profile is admissible.
    """

    ACTIVE = "active"
    EXPLICIT = "explicit"


@dataclass(frozen=True)
class ChunkFilter:
    """Metadata filter for vector reads. profile_id is always explicit.

    ``entities_allow_missing`` is the recall-surface reading of the entity
    gate (D2): a chunk with NO stored entity cues is absence of evidence, not
    a contradiction, so it stays matchable. The default (strict exact-tag
    matching) governs listing/audit surfaces.
    """

    profile_id: str
    min_decay: float = 0.0
    # design/09 §3.5 route (b): when set BELOW ``min_decay``, explicit-pin
    # chunks floor at this value instead — the two-band rescue admission lives
    # in the storage prefilter itself, so sub-floor non-pin chunks never enter
    # the search window. Drivers without the pin flag treat it as absent.
    pin_min_decay: float | None = None
    ingested_after: float | None = None
    ingested_before: float | None = None
    session_id: str | None = None
    turn_start: int | None = None
    turn_end: int | None = None
    entities: tuple[str, ...] = ()
    # Restrict to these chunk ids (additive; read-side existence resolution).
    # Empty means unrestricted; drivers render one IN (...) clause so a caller
    # checks N ids in one query.
    chunk_ids: tuple[str, ...] = ()
    consolidated: bool | None = None
    needs_reconcile: bool | None = None  # console reconcile-queue filter (PRD-07)
    entities_allow_missing: bool = False
    rules_not_null: bool = False  # B2.7: only chunks carrying rules (rules_json IS NOT NULL)


@dataclass(frozen=True)
class StaticAdmission:
    """The admission half of a vector read: the columns the vector table carries.

    Every field mirrors the same-named :class:`ChunkFilter` field, so the two
    are a lossless pair for the admission surface: profile scope, ingestion and
    turn windows, session, entity cues, an explicit id set and the two flags.
    The score-derived bands are NOT here — they live in :class:`DynamicRank`.
    """

    profile_id: str
    ingested_after: float | None = None
    ingested_before: float | None = None
    session_id: str | None = None
    turn_start: int | None = None
    turn_end: int | None = None
    entities: tuple[str, ...] = ()
    chunk_ids: tuple[str, ...] = ()
    consolidated: bool | None = None
    needs_reconcile: bool | None = None
    entities_allow_missing: bool = False
    rules_not_null: bool = False

    @classmethod
    def from_filter(cls, filter: ChunkFilter) -> StaticAdmission:
        """The admission half of `filter` (its score bands are dropped)."""
        return cls(
            profile_id=filter.profile_id,
            ingested_after=filter.ingested_after,
            ingested_before=filter.ingested_before,
            session_id=filter.session_id,
            turn_start=filter.turn_start,
            turn_end=filter.turn_end,
            entities=filter.entities,
            chunk_ids=filter.chunk_ids,
            consolidated=filter.consolidated,
            needs_reconcile=filter.needs_reconcile,
            entities_allow_missing=filter.entities_allow_missing,
            rules_not_null=filter.rules_not_null,
        )

    def to_filter(self) -> ChunkFilter:
        """This admission as a filter carrying no score band."""
        return ChunkFilter(
            profile_id=self.profile_id,
            ingested_after=self.ingested_after,
            ingested_before=self.ingested_before,
            session_id=self.session_id,
            turn_start=self.turn_start,
            turn_end=self.turn_end,
            entities=self.entities,
            chunk_ids=self.chunk_ids,
            consolidated=self.consolidated,
            needs_reconcile=self.needs_reconcile,
            entities_allow_missing=self.entities_allow_missing,
            rules_not_null=self.rules_not_null,
        )


@dataclass(frozen=True)
class DynamicRank:
    """The ranking half of a vector read: the decay bands a row must clear.

    ``min_decay`` is the main candidate floor; ``pin_min_decay`` is the lower
    bound of the two-band admission (design/09 §3.5) and only binds below the
    main floor. Evaluation is per row against the CURRENT decay weight, so a
    caller must resolve the weight before asking — the vector row's own column
    is a frozen snapshot of it.
    """

    min_decay: float = 0.0
    pin_min_decay: float | None = None

    @classmethod
    def from_filter(cls, filter: ChunkFilter) -> DynamicRank:
        """The score-band half of `filter`."""
        return cls(min_decay=filter.min_decay, pin_min_decay=filter.pin_min_decay)

    @property
    def two_band(self) -> bool:
        """True when the pin band binds below the main floor."""
        return self.pin_min_decay is not None and self.pin_min_decay < self.min_decay

    def admits(self, decay_weight: float, *, explicit_pin: bool) -> bool:
        """Whether a row at `decay_weight` clears the bands (mirrors the SQL)."""
        if self.two_band:
            pin_band = explicit_pin and decay_weight >= float(self.pin_min_decay or 0.0)
            if self.min_decay > 0.0:
                return decay_weight >= self.min_decay or pin_band
            return pin_band
        if self.min_decay > 0.0:
            return decay_weight >= self.min_decay
        return True


@dataclass(frozen=True)
class SearchHit:
    """One hybrid-search result (similarity feeds downstream scoring)."""

    chunk: ChunkStamp
    similarity: float


@dataclass(frozen=True)
class NodeFilter:
    """Filter for graph reads. profile_id is always explicit."""

    profile_id: str
    node_type: NodeType | None = None
    entities: tuple[str, ...] = ()
    min_decay: float = 0.0
    has_read_conflict: bool = False  # S-A scanner page: current nodes with a live pointer


class EdgeKind(StrEnum):
    """Bulk edge-list kind vocabulary (prd-08 appendix B.2 v1.1)."""

    RELATION = "relation"
    COOCCURRENCE = "cooccurrence"


@dataclass(frozen=True)
class EdgeEntry:
    """One bulk edge-list item (prd-08 appendix B.2 ``list_edges``).

    ``kind`` collapses the rel vocabulary to the two document values:
    ``co_occurred`` is COOCCURRENCE, every other rel is RELATION.
    """

    edge_id: str
    src: str
    dst: str
    kind: EdgeKind
    weight: float
    created_at: float


@dataclass(frozen=True)
class EdgeFilter:
    """Filter for bulk edge reads (prd-08 appendix B.2 v1.1).

    profile_id is always explicit (D5 isolation). ``node_types`` / ``tier``
    restrict the edge's endpoints: both ends must be current nodes
    (valid_to IS NULL) whose type / cognitive_tier matches, so hiding a node
    type also hides every edge touching it. The current-revision endpoint
    restriction is ALWAYS applied — even with no type/tier filter, an edge
    whose endpoint is tombstoned or superseded never leaks. The time window
    and min_weight apply to the edge row itself (created_at / weight).
    """

    profile_id: str
    node_types: tuple[NodeType, ...] = ()
    created_after: float | None = None
    created_before: float | None = None
    tier: int | None = None
    min_weight: float = 0.0


@dataclass(frozen=True)
class GraphWeightUpdate:
    """One entry in a batch decay recompute."""

    node_id: str
    decay_weight: float


@dataclass(frozen=True)
class TimelineEvent:
    """One entry in a version-chain timeline playback."""

    when: float
    version: int
    summary: str


@dataclass(frozen=True)
class TurnRange:
    """Structured turn boundary (snapshot scoping, safe purge, pool events)."""

    start: int
    end: int


@dataclass(frozen=True)
class PoolState:
    """Score-pool split balances: the pending gauge and the lifetime ledger.

    ``balance`` is only the current pending gauge (points that can still
    trigger a dream); ``filed_points_total`` accumulates every fired point and
    never triggers again.
    """

    balance: float = 0.0
    watermark: TurnRange | None = None
    filed_points_total: float = 0.0


@dataclass(frozen=True)
class IngestStream:
    """The (profile, session, rollout) key both ingest watermarks share."""

    profile_id: str
    session_id: str
    rollout_id: str


@dataclass(frozen=True)
class IngestRecord:
    """One persisted ingest envelope and its caller attribution."""

    event_id: str
    profile_id: str
    session_id: str
    rollout_id: str
    ordinal: int
    kind: str
    payload: str
    actor: str
    host: str
    received_at: float

    @property
    def stream(self) -> IngestStream:
        return IngestStream(self.profile_id, self.session_id, self.rollout_id)


@dataclass(frozen=True)
class IngestAppliedEvent:
    """One replay-skip marker plus the points credited by its drain."""

    event_id: str
    ordinal: int
    points: float


@dataclass(frozen=True)
class PoolCreditOp:
    """A pool ledger mutation applied inside the applied-marker transaction."""

    kind: str
    profile_id: str
    balance: float
    turn_range: TurnRange


@dataclass(frozen=True)
class StoredProfile:
    """Profile record (identity namespace for D5 isolation)."""

    profile_id: str
    display_name: str = ""
    created_at: float = 0.0
    archived: bool = False


@dataclass(frozen=True)
class StoredUser:
    """Owner/user account row (PRD-06 FR-6.1a)."""

    user_id: str
    username: str
    password_hash: str = ""
    role: str = "owner"
    created_at: float = 0.0


@dataclass(frozen=True)
class Token:
    """Issued credential for a profile."""

    token_id: str
    profile_id: str
    scopes: Sequence[str] = ()
    issued_at: float = 0.0
    expires_at: float | None = None
    revoked: bool = False
    # One-shot bearer secret materialized only at issue time (PRD-06 FR-6.1b):
    # the value rides back to the caller exactly once and is never persisted —
    # only its sha256 digest lands in ``tokens.token_hash``. Every other read
    # path returns this field empty.
    token_secret: str = ""


@dataclass(frozen=True)
class AuditEntry:
    """One append-only audit record."""

    actor: str
    action: str
    detail: dict[str, Any] = field(default_factory=dict)
    at: float = 0.0
    id: int | None = None
    dedup_key: str | None = None


@dataclass(frozen=True)
class ReconciliationApplication:
    """Immutable terminal pair application input.

    ``loser_prior_version``/``loser_new_version`` are caller-captured
    conflict identity: they enter the replay input hash but never address
    the mutation — the receipt cites live-computed values instead.
    """

    nomination_id: str
    profile_id: str
    disposition: str
    reason_code: str
    canonical_kind: str
    composite_group_id: str
    evidence_event_ids: tuple[int, ...]
    verdict: str
    quality: str
    left_node_id: str
    left_version: int
    left_expected_peer_id: str
    right_node_id: str
    right_version: int
    right_expected_peer_id: str
    winner_node_id: str | None
    loser_node_id: str | None
    loser_prior_version: int | None
    loser_new_version: int | None
    applied_at: float


@dataclass(frozen=True)
class ReconciliationReceipt:
    """Immutable authority for one terminal graph application."""

    nomination_id: str
    profile_id: str
    disposition: str
    reason_code: str
    canonical_kind: str
    composite_group_id: str
    evidence_event_ids: tuple[int, ...]
    verdict: str
    quality: str
    left_node_id: str
    left_version: int
    left_expected_peer_id: str
    right_node_id: str
    right_version: int
    right_expected_peer_id: str
    winner_node_id: str | None
    loser_node_id: str | None
    loser_prior_version: int | None
    loser_new_version: int | None
    downweight_factor: float | None
    applied_at: float


@dataclass(frozen=True)
class ReconciliationAuditOutboxEntry:
    """One redacted terminal audit waiting for MetaStore delivery."""

    outbox_id: int
    nomination_id: str
    profile_id: str
    action: str
    detail: dict[str, Any]
    created_at: float


def reconciliation_audit_dedup_key(nomination_id: str, action: str) -> str:
    """Canonical dedup key for one repaired reconciliation audit."""
    return json.dumps([nomination_id, action], separators=(",", ":"))


class AttemptReservationOutcome(StrEnum):
    """Whether a durable attempt owns one unit of model budget."""

    RESERVED = "reserved"
    BUDGET_EXHAUSTED = "budget_exhausted"


@dataclass(frozen=True)
class AttemptReservation:
    """Immutable budget ownership for one nomination and dream run."""

    profile_id: str
    nomination_id: str
    dream_run_id: str
    attempt_ordinal: int
    reserved_at: float
    next_eligible_at: float


@dataclass(frozen=True)
class AttemptReservationResult:
    outcome: AttemptReservationOutcome
    reservation: AttemptReservation | None
    newly_reserved: bool


@dataclass(frozen=True)
class ReconciliationNominationCarrier:
    """Stored nomination identity and its frozen evidence membership."""

    nomination_id: str
    profile_id: str
    canonical_kind: str
    composite_group_id: str
    source_generation: int
    lo_node_id: str
    hi_node_id: str
    lo_version: int
    hi_version: int
    lo_expected_peer: str
    hi_expected_peer: str
    evidence_event_ids: tuple[int, ...]
    source_channels: tuple[str, ...]
    created_at: str


@dataclass(frozen=True)
class ReconciliationNominationPage:
    items: tuple[ReconciliationNominationCarrier, ...]
    next_cursor: str | None


def reconciliation_deferred_dedup_key(nomination_id: str, dream_run_id: str, action: str) -> str:
    """Canonical dedup key for one run's deferred audit."""
    return json.dumps([nomination_id, dream_run_id, action], separators=(",", ":"))


@dataclass(frozen=True)
class AuditFilter:
    """Filter for the counted, paginated audit read."""

    actor: str | None = None
    action: str | None = None
    since: float | None = None
    until: float | None = None


@dataclass(frozen=True)
class NominationRequest:
    """One atomic nomination request (S-A; read-conflict producer).

    Carries the pair as scanned (``node_a`` flagged ``node_b``); identity is
    canonicalized by ``derive_nomination_id``. ``source_generation`` and
    ``observed_at`` come from the scanner; wire identity never carries either
    as a threshold (design/12 §3.2).
    """

    profile_id: str
    canonical_kind: str
    node_a: str
    version_a: int
    expected_peer_a: str
    node_b: str
    version_b: int
    expected_peer_b: str
    source_generation: int
    observed_at: float
    evidence: tuple[EvidencePointer, ...] = ()
    source_channels: tuple[str, ...] = ()


@dataclass(frozen=True)
class NominationResult:
    """The typed append outcome (freeze F8)."""

    outcome: NominationOutcome
    nomination_id: str
    composite_group_id: str


class ErrorSignalType(StrEnum):
    """Error-signal family namespace (PRD-B2.13 E1, reserved and extensible).

    These are the registered signal-source families the A/B/composite/published
    derivation channels nominate into the ledger. Each family still carries the
    concrete ``detector_id`` per row (the nomination source); the family enum
    stays stable and is the schema-level discriminator the dream adjudication
    and the #123 reconciliation channel switch on. Values are reserved: a new
    family appends a member, never reuses an existing one.
    """

    USER_CORRECTION = "user_correction"  # A-type: deterministic user-prompt correction markers
    EVENT_OUTCOME = "event_outcome"  # B-type: exit codes, tracebacks, revert/edit chains
    COMPOSITE = "composite"  # composite signal: injected-but-unconsumed + later correction
    PUBLISHED = "published"  # published subset: needs_reconcile conflict events today
    PROVIDER_FAILURE = "provider_failure"  # B1 provider-error family


class EvidenceKind(StrEnum):
    """The referenced source surface of an evidence pointer.

    The ledger pointer names which store an evidence id lives in, so the
    dream/#123 adjudicator resolves the source without guessing. Converges with
    ``read_conflict_id`` (a node id pointer) and the capture ``needs_reconcile``
    flag: the pointer references a signal observed at a source, never a
    correctness verdict and never a rewrite.
    """

    CHUNK = "chunk"  # a verbatim chunk (vector store)
    SESSION = "session"  # a session (verbatim capture session)
    NODE = "node"  # a cortical node (graph store)


@dataclass(frozen=True)
class EvidencePointer:
    """One evidence pointer: the observed source a ledger nomination refers to.

    Single-pointer semantics shared by E2 dream adjudication and the issue #123
    reconciliation channel: ``kind`` names the surface (chunk/session/node) and
    ``id`` is the source's own identifier. Referencing only — never a
    correctness verdict, never a rewrite of the referenced item.
    """

    kind: EvidenceKind
    id: str


@dataclass(frozen=True)
class ErrorEvent:
    """One append-only error-event ledger row (PRD-B2.13 E1).

    ``profile_id`` is always present and never guessed (#109 isomorphism: every
    layer carries an explicit profile id). ``observed_at`` is a monotonic
    timestamp set at write time; the autoincrement ``id`` gives the stable
    append order. ``signal_type`` selects the reserved family namespace and
    ``evidence_ptr`` references the source without asserting correctness.
    ``detector_id`` names the concrete (deterministic) detector that nominated
    the row — NULL until detectors land (gated on #75); ``eligibility_tag``
    carries the R50 outcome-attribution mark (default ``mark-as-is``). A
    composite signal is one ledger ROW PER SOURCE: the rows share a
    deterministic ``composite_group_id`` (sha256 of
    profile|session|turn window|detected-at); single-source rows keep
    NULL. Rows are immutable: never mutated or deleted.
    """

    profile_id: str
    signal_type: ErrorSignalType
    observed_at: float
    evidence_ptr: EvidencePointer
    session_id: str | None = None
    turn_range: TurnRange | None = None
    detector_id: str | None = None
    eligibility_tag: str | None = None
    id: int | None = None
    provider: str | None = None
    model: str | None = None
    status: str | None = None
    reason: str | None = None
    retryable: int | None = None
    composite_group_id: str | None = None
    nomination_id: str | None = None  # explicit S-A linkage; NULL = unattributed


@dataclass(frozen=True)
class ErrorEventFilter:
    """Filter for the profile-scoped, paginated error-event read.

    ``profile_id`` is always explicit (D5 isolation, same contract as
    ChunkFilter/NodeFilter). ``signal_type`` restricts the family namespace;
    ``evidence_kind`` restricts the referenced source surface; ``session_id``
    restricts to one session (B1 serve arm is per-(profile, session)); the
    time window applies to ``observed_at``; ``composite_group_id`` restricts
    to the rows of one composite signal (verbatim match; legacy single-source
    rows carry NULL and match no group value).
    """

    profile_id: str
    signal_type: ErrorSignalType | None = None
    evidence_kind: EvidenceKind | None = None
    session_id: str | None = None
    since: float | None = None
    until: float | None = None
    composite_group_id: str | None = None


class ConsumptionEventKind(StrEnum):
    """Closed set of consumption-ledger event facts (no verdict)."""

    SERVED = "served"
    INJECTED = "injected"
    CONSUMED_ATTESTED = "consumed_attested"
    CONSUMED_EXPLICIT = "consumed_explicit"


class ConsumptionEvidenceKind(StrEnum):
    """The store surface a consumption evidence pointer names."""

    CHUNK = "chunk"
    NODE = "node"


class ConsumptionSource(StrEnum):
    """The producer that appended a consumption event."""

    DAEMON = "daemon"
    PLUGIN_HOOK = "plugin_hook"
    AGENT_TOOL = "agent_tool"


class ConsumptionMethod(StrEnum):
    """Closed set of evidence-collection methods; not a correctness verdict."""

    CITATION_SUBSTRING_V1 = "citation_substring_v1"
    EXPLICIT_NOT_USEFUL = "explicit_not_useful"
    EXPLICIT_UNKNOWN = "explicit_unknown"
    UNSPECIFIED = "unspecified"


@dataclass(frozen=True)
class ConsumptionEvent:
    """One append-only consumption-ledger row.

    ``profile_id`` is always explicit and never guessed. ``observed_at`` is a
    monotonic epoch set at write time; the autoincrement ``id`` gives the stable
    append order. ``correlation_id`` is the opaque serve_id that relates a
    served row to its injected/consumed rows across processes; an empty value
    means no attribution was available and the read side marks it ``weak``.
    Only store keys, one-way hashes, lengths and counts are carried — never
    reply text or natural-language query text.
    """

    profile_id: str
    correlation_id: str
    event_kind: ConsumptionEventKind
    evidence_kind: ConsumptionEvidenceKind
    evidence_id: str
    source: ConsumptionSource
    observed_at: float
    method: ConsumptionMethod | None = None
    rank: int | None = None
    needle_len: int | None = None
    needle_hash: str | None = None
    session_id: str | None = None
    query_hash: str | None = None
    dedup_key: str | None = None
    id: int | None = None


@dataclass(frozen=True)
class ConsumptionEventFilter:
    """Filter for the profile-scoped, paginated consumption-event read."""

    profile_id: str
    event_kind: ConsumptionEventKind | None = None
    evidence_kind: ConsumptionEvidenceKind | None = None
    session_id: str | None = None
    correlation_id: str | None = None
    since: float | None = None
    until: float | None = None


def derive_consumption_dedup_key(
    profile_id: str,
    correlation_id: str,
    event_kind: str,
    evidence_id: str,
    method: str | None,
) -> str:
    """Stable idempotency key over attribution fields, never over time."""
    raw = f"{profile_id}|{correlation_id}|{event_kind}|{evidence_id}|{method or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def consumption_status(events: Sequence[ConsumptionEvent]) -> str:
    """Derive a consumed status from evidence only; silence is ``unknown``."""
    for event in events:
        kind = getattr(event.event_kind, "value", event.event_kind)
        if kind == ConsumptionEventKind.CONSUMED_ATTESTED.value:
            return "consumed_attested"
        if kind == ConsumptionEventKind.CONSUMED_EXPLICIT.value:
            return "consumed_explicit"
    return "unknown"


def consumption_join(consumed: ConsumptionEvent, served: Sequence[ConsumptionEvent]) -> str:
    """``exact`` only when one served row shares the (serve_id, evidence_id)
    pair; an absent or ambiguous correlation is ``weak``."""
    correlation = consumed.correlation_id or ""
    if not correlation:
        return "weak"
    matches = [
        row for row in served if row.correlation_id == correlation and row.evidence_id == consumed.evidence_id
    ]
    return "exact" if len(matches) == 1 else "weak"


@dataclass(frozen=True)
class ConfigEntry:
    """One versioned config value."""

    key: str
    value: dict[str, Any]
    version: int
    updated_at: float


@dataclass(frozen=True)
class DreamRun:
    """Dream-engine run record (console panel + idempotent recovery)."""

    run_id: str = ""
    session_id: str | None = None
    turn_range: TurnRange | None = None
    model_id: str = ""
    started_at: float = 0.0
    finished_at: float | None = None
    tokens: int = 0
    cost: float = 0.0
    interrupted: bool = False
    dropped_count: int = 0


@dataclass(frozen=True)
class DreamRunFilter:
    """Filter for dream-run history reads."""

    session_id: str | None = None
    since: float | None = None
    until: float | None = None
    interrupted: bool | None = None


@dataclass(frozen=True)
class EmbeddingResult:
    """Embedder output; sparse is absent when the driver lacks the capability."""

    dense: Sequence[float]
    sparse: SparseVector | None = None


@dataclass(frozen=True)
class DriverInfo:
    """Driver identity and static capability declaration (registry entry)."""

    name: str
    capabilities: frozenset[Capability]
    description: str = ""


# ---------------------------------------------------------------- capabilities


class Capability(StrEnum):
    """Minimal declared capability set (prd-08 FR-8.6, frozen exact list).

    The list is extensible; the validation mechanism is what is frozen.
    """

    VECTOR_HYBRID_SEARCH = "vector.hybrid_search"
    VECTOR_METADATA_FILTER = "vector.metadata_filter"
    VECTOR_SNAPSHOT = "vector.snapshot"
    GRAPH_TRAVERSE_2HOP = "graph.traverse_2hop"
    GRAPH_VERSION_CHAIN = "graph.version_chain"
    GRAPH_COOCCURRENCE_EDGES = "graph.cooccurrence_edges"
    GRAPH_EDGE_LIST = "graph.edge_list"
    META_TRANSACTION = "meta.transaction"
    META_CONCURRENT_READERS = "meta.concurrent_readers"
    EMBED_LOCAL_INFERENCE = "embed.local_inference"
    EMBED_BATCH = "embed.batch"
    EMBED_SPARSE_OUTPUT = "embed.sparse_output"

    @property
    def layer(self) -> str:
        """Owning layer ("vector" / "graph" / "meta" / "embed")."""
        return self.value.split(".", 1)[0]


class ValidationSeverity(StrEnum):
    """Startup-gate severity from the prd-08 degradation table."""

    HARD = "hard"  # refuse startup, list the missing capabilities
    DEGRADE = "degrade"  # pass startup with an explicit logged warning


@dataclass(frozen=True)
class CapabilityPolicy:
    """How a missing capability behaves at the startup gate (appendix C)."""

    capability: Capability
    severity: ValidationSeverity
    feature: str
    behavior: str


@dataclass(frozen=True)
class CapabilityIssue:
    """One concrete gate finding, bound to a resolved driver instance."""

    capability: Capability
    severity: ValidationSeverity
    layer: str
    instance: str
    driver: str
    feature: str
    behavior: str


@dataclass
class ValidationReport:
    """Startup-gate result for the resolved storage stack."""

    ok: bool
    hard_missing: list[CapabilityIssue] = field(default_factory=list)
    degradations: list[CapabilityIssue] = field(default_factory=list)

    @property
    def missing(self) -> list[CapabilityIssue]:
        """Every gated issue, hard first — the daemon logs over this list."""
        return [*self.hard_missing, *self.degradations]


DEGRADATION_TABLE: tuple[CapabilityPolicy, ...] = (
    # hard requirements — refuse startup (appendix C)
    CapabilityPolicy(
        capability=Capability.META_TRANSACTION,
        severity=ValidationSeverity.HARD,
        feature="score pool and watermark atomicity",
        behavior="atomic pool_add / advance_watermark are a hard dependency; startup refused",
    ),
    CapabilityPolicy(
        capability=Capability.GRAPH_VERSION_CHAIN,
        severity=ValidationSeverity.HARD,
        feature="reconcile and as_of bi-temporal queries",
        behavior="version-chain replay and as_of are a hard dependency; startup refused",
    ),
    CapabilityPolicy(
        capability=Capability.VECTOR_METADATA_FILTER,
        severity=ValidationSeverity.HARD,
        feature="profile isolation and freshness guard",
        behavior="profile_id isolation and ingested_at filtering are a hard dependency; startup refused",
    ),
    # degradations — pass startup with an explicit warning (appendix C)
    CapabilityPolicy(
        capability=Capability.EMBED_SPARSE_OUTPUT,
        severity=ValidationSeverity.DEGRADE,
        feature="hybrid retrieval sparse path",
        behavior="no sparse vectors produced; retrieval degrades to dense-only with a quality warning",
    ),
    CapabilityPolicy(
        capability=Capability.VECTOR_HYBRID_SEARCH,
        severity=ValidationSeverity.DEGRADE,
        feature="hybrid retrieval",
        behavior="hybrid retrieval degrades to dense-only, retrieval quality warning",
    ),
    CapabilityPolicy(
        capability=Capability.VECTOR_SNAPSHOT,
        severity=ValidationSeverity.DEGRADE,
        feature="dream-engine snapshot isolation",
        behavior="dream snapshot degrades to turn-range logical isolation, isolation strength warning",
    ),
    CapabilityPolicy(
        capability=Capability.GRAPH_COOCCURRENCE_EDGES,
        severity=ValidationSeverity.DEGRADE,
        feature="rerank co-occurrence term",
        behavior="rerank drops the epsilon co-occurrence term, retrieval quality warning",
    ),
    CapabilityPolicy(
        capability=Capability.GRAPH_EDGE_LIST,
        severity=ValidationSeverity.DEGRADE,
        feature="console Graph View bulk edge list",
        behavior=(
            "console graph degrades to per-node edge fetching via traverse(), "
            "console-graph performance warning"
        ),
    ),
    CapabilityPolicy(
        capability=Capability.META_CONCURRENT_READERS,
        severity=ValidationSeverity.DEGRADE,
        feature="console concurrent reads",
        behavior="console reads serialize on a single reader, concurrency performance warning",
    ),
    CapabilityPolicy(
        capability=Capability.EMBED_BATCH,
        severity=ValidationSeverity.DEGRADE,
        feature="batch vectorization",
        behavior="embedding runs one text at a time, throughput warning",
    ),
)


# ---------------------------------------------------------------- errors


class StorageError(Exception):
    """Base storage-layer error."""


#: The stable token a lost snapshot pin reports at the HTTP boundary.
SNAPSHOT_UNAVAILABLE = "recall_snapshot_unavailable"


class SnapshotPinLost(StorageError):
    """The version a read was pinned at is gone and a re-pin did not land.

    A prune keeps the latest version and reclaims the ones behind it, so a read
    that pinned an older one can find it removed. The reader re-pins once; when
    that fails the loss is an answer of its own, never an empty page, because an
    empty page reads as "this profile holds nothing".
    """

    code = SNAPSHOT_UNAVAILABLE

    def __init__(self, reason: str) -> None:
        super().__init__(f"{SNAPSHOT_UNAVAILABLE}: {reason}")


class OwnerConflictError(StorageError):
    """A second owner account was attempted (FR-6.1a single-user hard limit).

    Raised by ``MetaStore.create_owner`` when the atomic check inside its
    transaction finds an owner already committed, or when a write constraint
    (users.username UNIQUE) rejects the insert -- never a bare IntegrityError.
    """


# ------------------------------------------------------- reconciliation nomination (S-A)

#: The closed canonical-kind vocabulary for footprinted reconciliation
#: nominations (freeze F1). ``PUBLISHED`` ledger rows are carriers, never
#: kinds; future kinds need an append-only contract review, never reuse.
CANONICAL_NOMINATION_KINDS: frozenset[str] = frozenset({"read_conflict", "vote_disagreement"})


class NominationOutcome(StrEnum):
    """Result of one atomic nomination append."""

    APPENDED = "appended"
    DUPLICATED = "duplicated"


class NominationRejectedError(ValueError):
    """A nomination request failed contract validation (never retried
    as-is)."""


class Disposition(StrEnum):
    """Terminal reconciliation outcome vocabulary (storage-owned).

    dream.adjudicate re-exports this type so pair decisions and stored
    receipts share one source of truth; the dependency runs dream to
    storage, never the reverse.
    """

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    DEFERRED = "deferred"
    UNRESOLVED = "unresolved"


class ReasonCode(StrEnum):
    """Closed reconciliation reason vocabulary (storage-owned, see Disposition)."""

    CONFLICT_CONFIRMED = "conflict_confirmed"
    NOT_CONFLICT_CONFIRMED = "not_conflict_confirmed"
    INSUFFICIENT = "insufficient"
    ENSEMBLE_OFF = "ensemble_off"
    UNEXPECTED_ENSEMBLE_MODE = "unexpected_ensemble_mode"
    IDENTITY_MISMATCH = "identity_mismatch"
    STALE_REVISION = "stale_revision"
    PROTECTED_ENDPOINT = "protected_endpoint"
    DECAY_WEIGHT_NOT_LOWERABLE = "decay_weight_not_lowerable"
    MISSING_ENDPOINT = "missing_endpoint"
    CLOSED_ENDPOINT = "closed_endpoint"
    TOMBSTONED_ENDPOINT = "tombstoned_endpoint"
    ABSENT_RESULT = "absent_result"
    SEAT_TIMEOUT = "seat_timeout"
    SEAT_UNAVAILABLE = "seat_unavailable"
    INVALID_TYPED_OUTPUT = "invalid_typed_output"
    COLLAPSE_UNRECOVERED = "collapse_unrecovered"
    SINGLE_SIDE = "single_side"
    SALVAGE = "salvage"
    POLARITY_DROP = "polarity_drop"
    CONFLICT_WITHOUT_DIRECTION = "conflict_without_direction"
    SEAT_DISAGREEMENT = "seat_disagreement"
    EMPTY_RESPONSE = "empty_response"
    DUPLICATE_RESPONSE = "duplicate_response"
    EXTRA_RESPONSE = "extra_response"
    BOTH_SUPPORTED_WITHOUT_VERDICT = "both_supported_without_explicit_not_conflict"
    LEGACY_DIAGNOSTIC_ONLY = "legacy_diagnostic_only"
    RETRY_EXHAUSTED = "retry_exhausted"


class ReceiptConflictError(StorageError):
    """A nomination ID was replayed with different immutable application input."""


def derive_nomination_id(
    canonical_kind: str,
    profile_id: str,
    node_a: str,
    version_a: int,
    node_b: str,
    version_b: int,
    source_generation: int,
) -> str:
    """Stable nominated identity (freeze F2): sha256 over the closed parts.

    The parts travel as one JSON array, never delimiter-joined, so values
    containing separator characters cannot collide across field boundaries.
    Order-canonicalized: ``(a, va, b, vb)`` and ``(b, vb, a, va)`` hash to the
    same id, so the reversed pair can never mint a second nomination (the
    double-downweight guard). Kind/profile/generation are identity members;
    wall clock never enters.
    """
    lo, hi = sorted([(node_a, int(version_a)), (node_b, int(version_b))])
    parts = [
        canonical_kind,
        profile_id,
        lo[0],
        str(lo[1]),
        hi[0],
        str(hi[1]),
        str(int(source_generation)),
    ]
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()


def derive_composite_group_id(nomination_id: str) -> str:
    """Group id for the two ledger rows of one nomination (freeze F3)."""
    return "nom-" + nomination_id[:16]


#: Exact provenance a read-conflict nomination must carry (freeze F9).
READ_CONFLICT_CHANNELS: tuple[str, ...] = ("read_conflict_flag",)


def check_nomination_endpoints(request: NominationRequest) -> None:
    """Endpoint ids are always explicit, never blank or missing."""
    for label, value in (
        ("node_a", request.node_a),
        ("node_b", request.node_b),
        ("expected_peer_a", request.expected_peer_a),
        ("expected_peer_b", request.expected_peer_b),
    ):
        if not (value or "").strip():
            raise NominationRejectedError(f"nomination {label} is required and never guessed")


def check_nomination_provenance(request: NominationRequest) -> None:
    """Freeze F9 provenance for producer-backed kinds (S-A: read_conflict only).

    A read-conflict request must carry exactly the scanner channel and exactly
    the two NODE pointers of its pair; anything else raises before any write.
    Reserved kinds without a producer gain their rule with their producer.
    """
    if request.canonical_kind != "read_conflict":
        return
    if tuple(request.source_channels) != READ_CONFLICT_CHANNELS:
        raise NominationRejectedError(
            f"read_conflict nominations carry exactly {list(READ_CONFLICT_CHANNELS)} as source_channels"
        )
    want = sorted(
        [
            (EvidenceKind.NODE.value, request.node_a),
            (EvidenceKind.NODE.value, request.node_b),
        ]
    )
    got = sorted([(pointer.kind.value, pointer.id) for pointer in request.evidence])
    if got != want:
        raise NominationRejectedError("read_conflict evidence must be exactly the pair NODE pointers")


class UnknownDriverError(StorageError):
    """A driver name that no registered driver provides."""

    def __init__(self, layer: str, driver: str, available: Sequence[str]) -> None:
        if available:
            message = f"unknown {layer} driver {driver!r} (available: {', '.join(available)})"
        else:
            message = f"unknown {layer} driver {driver!r} (no {layer} drivers registered)"
        super().__init__(message)


class CapabilityStartupError(StorageError):
    """The startup gate refused to boot because hard capabilities are missing."""

    def __init__(self, missing: Sequence[CapabilityIssue]) -> None:
        entries = [
            f"  - {issue.layer}.{issue.instance} driver {issue.driver!r} lacks "
            f"{issue.capability.value} ({issue.feature}): {issue.behavior}"
            for issue in missing
        ]
        super().__init__("storage capability gate failed; missing capabilities:\n" + "\n".join(entries))


# ---------------------------------------------------------------- ports


class VectorStore(Protocol):
    """Hippocampus: verbatim shard storage plus metadata-filtered search."""

    info: ClassVar[DriverInfo]

    def capabilities(self) -> frozenset[Capability]:
        raise NotImplementedError

    def upsert_chunk(
        self,
        chunk: ChunkStamp,
        dense: Sequence[float],
        sparse: SparseVector | None = None,
    ) -> None:
        raise NotImplementedError

    def upsert_chunks(
        self,
        entries: Sequence[tuple[ChunkStamp, Sequence[float], SparseVector | None]],
    ) -> None:
        """Bulk upsert of many chunks in one commit (B6 drain batch write).

        The capture drain can flush an entire session's new chunks in a single
        store commit instead of one lock/commit round-trip per turn. Each entry
        is ``(chunk, dense, sparse)`` mirroring ``upsert_chunk``.
        """
        raise NotImplementedError

    def get_chunk(self, chunk_id: str) -> ChunkStamp | None:
        raise NotImplementedError

    def find_exact_text(self, profile_id: str, text: str) -> ChunkStamp | None:
        """The chunk carrying exactly ``text`` within one profile (D5 isolation).

        Exact raw string equality only: no normalization, casefold or trimming.
        ``None`` when no row matches; historical duplicates sharing the text
        resolve to the deterministic representative with the lowest
        ``chunk_id``. The stamp is read under the same score/split rules as
        ``get_chunk``. The lookup scans the profile's rows unindexed.
        """
        raise NotImplementedError

    def delete_chunk(self, chunk_id: str) -> None:
        raise NotImplementedError

    def search(
        self,
        dense: Sequence[float],
        sparse: SparseVector | None,
        filter: ChunkFilter,
        top_k: int,
    ) -> list[SearchHit]:
        raise NotImplementedError

    def near_duplicate(self, vector: Sequence[float], threshold: float, profile_id: str) -> list[ChunkStamp]:
        """Near-duplicate probe within one profile (D5 isolation is explicit).

        ``profile_id`` scopes the probe to a single profile — same isolation
        contract as ChunkFilter. The capture path (FR-1.8) must never scan
        another profile's chunks when deciding reinforce/reconcile/new.
        """
        raise NotImplementedError

    def near_duplicate_ranked(
        self, vector: Sequence[float], threshold: float, profile_id: str
    ) -> list[tuple[ChunkStamp, float]]:
        """Near-duplicate probe returning ``(chunk, similarity)`` pairs.

        Same isolation contract as ``near_duplicate``; the pairs are sorted by
        similarity desc then chunk_id asc. The capture drain path (B6) probes
        once at the conflict threshold and partitions the result into the
        strong (>= reinforce) and band (>= conflict) near-duplicate sets,
        halving the ANN searches per turn on the drain hot path.
        """
        raise NotImplementedError

    def snapshot_read(self, filter: ChunkFilter) -> list[ChunkStamp]:
        raise NotImplementedError

    def mark_consolidated(self, chunk_ids: Sequence[str]) -> None:
        raise NotImplementedError

    def purge_range(self, session_id: str, turn_start: int, turn_end: int) -> int:
        raise NotImplementedError

    def update_weights(self, updates: Sequence[WeightUpdate]) -> None:
        raise NotImplementedError

    def update_chunk_state(
        self,
        chunk_ids: Sequence[str],
        hit_increment: int | None = None,
        needs_reconcile: bool | None = None,
    ) -> None:
        """Batch-write per-chunk usage counters and the reconcile flag.

        Port-level semantics so every vector driver behaves identically:

        - ``hit_increment`` is added verbatim to each chunk's ``hit_count``.
          Only a positive value also refreshes ``last_hit_at`` to the current
          time; zero touches nothing.
        - ``needs_reconcile`` sets (True) or clears (False) the flag.
        - Unknown ``chunk_id`` values are ignored silently (no error); callers
          may pass ids that were concurrently deleted (e.g. purged turns).
        - Passing neither argument updates nothing.

        Consumers: retrieval hit counting, and capture FR-1.8 where the
        0.85-0.9 near-duplicate band marks chunks needs_reconcile.
        """
        raise NotImplementedError

    def list_chunks(self, filter: ChunkFilter, page: Page) -> PageResult[ChunkStamp]:
        raise NotImplementedError

    def get_dense(self, chunk_ids: Sequence[str]) -> dict[str, list[float]]:
        """Batch dense-vector projection for Atlas PCA (CHUNKS-ONLY).

        Returns the dense vector per chunk id for the requested ids; missing ids
        are omitted silently. Only the ``vector_dense`` column is projected —
        sparse vectors never participate.
        """
        raise NotImplementedError

    def distinct_profile_ids(self) -> set[str]:
        """Every profile_id present in stored chunks (observational reads).

        Feeds the doctor's unknown-profile hygiene check (#110); drivers
        without a distinct scan leave the default (callers degrade quietly).
        """
        raise NotImplementedError


class GraphStore(Protocol):
    """Cortex: consolidated structured long-term memory with version chains."""

    info: ClassVar[DriverInfo]

    def capabilities(self) -> frozenset[Capability]:
        raise NotImplementedError

    def upsert_node(self, node: GraphNode) -> None:
        raise NotImplementedError

    def get_node(self, node_id: str) -> GraphNode | None:
        raise NotImplementedError

    def list_nodes(self, filter: NodeFilter, page: Page) -> PageResult[GraphNode]:
        raise NotImplementedError

    def add_edge(self, edge: Edge) -> None:
        raise NotImplementedError

    def bump_cooccurrence(self, node_a: str, node_b: str, profile_id: str) -> None:
        raise NotImplementedError

    def traverse(self, node_id: str, depth: int = 2, filter: NodeFilter | None = None) -> list[GraphNode]:
        raise NotImplementedError

    def find_same_predicate(self, subject: str, predicate: str, profile_id: str) -> list[GraphNode]:
        raise NotImplementedError

    def set_flags(self, nodes: Sequence[str], flags: Sequence[GraphFlag]) -> None:
        raise NotImplementedError

    def clear_flags(self, nodes: Sequence[str], flags: Sequence[GraphFlag]) -> None:
        raise NotImplementedError

    def set_read_conflict(self, node_a: str, node_b: str) -> None:
        """Raise the read-side conflict annotation between two in-effect nodes.

        Each node stores the other as its ``read_conflict_id`` evidence pointer.
        A read observation only — it never decides correctness, never rewrites a
        statement, and never touches ``provenance.confidence``; offline
        resolution consumes (and clears) the annotation later.

        A consumer must NEVER assume reciprocity: each pointer is the single
        latest observed peer for that node, and an overwrite on one side (e.g.
        ``b`` repointed to a third node) can leave the old peer's one-sided
        pointer orphaned. Orphan reparation is a tracked follow-up in the dream
        chain, not this call's job.
        """
        raise NotImplementedError

    def clear_read_conflict(self, node_id: str) -> None:
        """Clear this node's read-side conflict evidence pointer
        (``read_conflict_id`` = NULL). Addresses one side only; any peer's
        one-sided pointer to ``node_id`` is left for the tracked reparation.
        """
        raise NotImplementedError

    def apply_reconciliation(
        self,
        application: ReconciliationApplication,
        *,
        downweight_factor: float | None,
    ) -> ReconciliationReceipt:
        """Receipt identity is checked before mutable graph state. An
        identical receipt is authoritative and returned without graph
        mutation. A receipt with the same nomination ID but different
        immutable input raises ReceiptConflictError. Semantic endpoint
        failures become terminal unresolved receipts; infrastructure
        failures roll back and propagate.
        """
        raise NotImplementedError

    def get_reconciliation_receipt(
        self, *, profile_id: str, nomination_id: str
    ) -> ReconciliationReceipt | None:
        """Read the stored receipt without mutation or audit delivery."""
        raise NotImplementedError

    def pending_reconciliation_audits(self, limit: int) -> list[ReconciliationAuditOutboxEntry]:
        """Return at most ``limit`` undelivered redacted audits in stable order."""
        raise NotImplementedError

    def mark_reconciliation_audit_delivered(self, outbox_id: int, delivered_at: float) -> bool:
        """Transition one outbox row from pending to delivered only."""
        raise NotImplementedError

    def count_reconciliation_receipts(self, *, profile_id: str) -> dict[str, int]:
        """Terminal receipt tallies by disposition, profile-scoped (pure read)."""
        raise NotImplementedError

    def invalidate(self, node_id: str, valid_to: float) -> None:
        raise NotImplementedError

    def supersede_link(
        self,
        superseded_node_id: str,
        successor_node_id: str,
        *,
        profile_id: str,
        closed_at: float | None = None,
    ) -> bool:
        """Close the superseded node's current revision and insert the
        SUPERSEDES edge to ``successor_node_id`` as ONE atomic unit — the
        invalidation never lands without its link. Returns whether a revision
        was actually closed; False means nothing was written and the caller
        must not claim success (a concurrently closed target)."""
        raise NotImplementedError

    def tombstone(self, node_id: str, deleted_at: float | None = None) -> bool:
        """Delete a node for good (GDPR right-to-erasure, design/03 storage-layer erasure).

        The current revision is closed at ``deleted_at`` and a ``deleted``
        provenance event is appended to that revision's version-chain payload;
        nothing is physically removed, so the chain survives for audit and
        as_of historical replay while every current-revision read (get / list /
        traverse / future as_of) stops seeing the node. Returns False when the
        node has no current revision to tombstone.
        """
        raise NotImplementedError

    def append_version(self, node: GraphNode, *, invalidate_at: float | None = None) -> None:
        raise NotImplementedError

    def versions(self, node_id: str) -> list[GraphNode]:
        raise NotImplementedError

    def diff(self, version_a: str, version_b: str) -> dict[str, Any]:
        raise NotImplementedError

    def timeline(self, node_id: str) -> list[TimelineEvent]:
        raise NotImplementedError

    def as_of(self, timestamp: float, filter: NodeFilter) -> list[GraphNode]:
        raise NotImplementedError

    def batch_update_weights(self, updates: Sequence[GraphWeightUpdate]) -> None:
        raise NotImplementedError

    def query_intentions(self, status: IntentionStatus, due_before: float) -> list[GraphNode]:
        raise NotImplementedError

    def list_edges(self, filter: EdgeFilter, page: Page) -> PageResult[EdgeEntry]:
        """Bulk edge listing backing the console Graph View (v1.1 amendment).

        Filter fields: profile_id / endpoint node types / created time window /
        cognitive tier / min edge weight; paginated with a stable order
        (created_at desc, edge id asc). Each item returns edge id, endpoints,
        kind (relation | cooccurrence), weight, timestamps.
        """
        raise NotImplementedError


class MetaStore(Protocol):
    """Metadata: profiles, tokens, score pool, watermarks, config, audit."""

    info: ClassVar[DriverInfo]

    def capabilities(self) -> frozenset[Capability]:
        raise NotImplementedError

    def pool_add(self, profile_id: str, points: float, turn_range: TurnRange) -> None:
        raise NotImplementedError

    def pool_state(self, profile_id: str) -> PoolState:
        raise NotImplementedError

    def pool_credit(self, profile_id: str, balance: float, turn_range: TurnRange) -> None:
        """Set a profile's persisted pool row absolutely (balance + watermark).

        Used by the capture ScorePool after every state change, mirroring the
        in-process ledger into the per-profile table without touching the
        fired-event window.
        """
        raise NotImplementedError

    def pool_drain(self, profile_id: str, turn_range: TurnRange) -> float:
        """Atomically file a fired dream's points out of the pending gauge.

        One transaction moves the whole persisted balance into the lifetime
        ``filed_points_total`` ledger and resets the gauge to 0, so the same
        points can never trigger twice. The watermark columns are untouched.
        Returns the filed amount.
        """
        raise NotImplementedError

    def pool_states(self) -> dict[str, PoolState]:
        raise NotImplementedError

    def advance_watermark(self, profile_id: str, turn_range: TurnRange) -> None:
        raise NotImplementedError

    def ingest_record(self, record: IngestRecord) -> None:
        """Store the envelope and raise the seen watermark in one transaction."""
        raise NotImplementedError

    def ingest_seen(self, profile_id: str, session_id: str, rollout_id: str, ordinal: int) -> int:
        raise NotImplementedError

    def ingest_watermarks(self, stream: IngestStream) -> tuple[int, int]:
        """The stream's (seen, applied) ordinals, -1 before the first event."""
        raise NotImplementedError

    def ingest_pending(
        self,
        *,
        profile_id: str | None = None,
        session_id: str | None = None,
    ) -> tuple[IngestRecord, ...]:
        """Seen-but-unapplied envelopes in insertion order."""
        raise NotImplementedError

    def ingest_apply(
        self,
        *,
        stream: IngestStream,
        applications: Sequence[IngestAppliedEvent],
        credits: Sequence[PoolCreditOp],
        at: float,
    ) -> None:
        """Commit applied markers and pool credits in one meta transaction."""
        raise NotImplementedError

    def ingest_prune(self, *, keep: int) -> int:
        """Drop the oldest applied envelopes beyond ``keep``; return the count."""
        raise NotImplementedError

    def upsert_profile(self, profile: StoredProfile) -> None:
        raise NotImplementedError

    def create_profile(self, profile: StoredProfile) -> bool:
        """Insert-only profile creation (#109 lifecycle verbs).

        Unlike ``upsert_profile`` (rename semantics), an existing profile id
        is never overwritten: concurrent duplicate creates serialize inside
        one transaction and every loser returns False, so callers answer 409
        deterministically instead of racing a check-then-insert window.
        """
        raise NotImplementedError

    def get_profile(self, profile_id: str) -> StoredProfile | None:
        raise NotImplementedError

    def delete_profile(self, profile_id: str) -> None:
        raise NotImplementedError

    def list_profiles(self) -> list[StoredProfile]:
        raise NotImplementedError

    def archive_profile(self, profile_id: str, archived: bool) -> None:
        """Set the profile's archived flag (console FR-7.3 profile archive).

        Rename never touches the flag (upsert updates display_name only); the
        flag is an explicit archive/unarchive action.
        """
        raise NotImplementedError

    def issue_token(
        self,
        profile_id: str,
        scopes: Sequence[str],
        expires_at: float | None = None,
    ) -> Token:
        """Issue a fresh profile token; ``token_secret`` is set only here."""
        raise NotImplementedError

    def revoke_token(self, token_id: str) -> None:
        raise NotImplementedError

    def authenticate_token(self, secret: str) -> Token | None:
        """Resolve a bearer secret to its live token (revoked/expired => None).

        The secret is hashed and matched against ``tokens.token_hash``; the
        returned Token never carries ``token_secret``.
        """
        raise NotImplementedError

    # ------------------------------------------------------------ users (FR-6.1a)

    def create_user(self, user: StoredUser) -> None:
        raise NotImplementedError

    def create_owner(self, owner: StoredUser, profile: StoredProfile, audit: AuditEntry) -> None:
        """Create the single owner + default profile + audit in ONE transaction.

        FR-6.1a exact-once is enforced inside the transaction, never as a
        check-then-insert: concurrent setups serialize on the write lock
        (sqlite BEGIN IMMEDIATE; postgres advisory xact lock), re-read the owner
        count after the wait, and raise ``OwnerConflictError`` for every loser.
        The users ``username`` UNIQUE constraint is a final backstop -- any
        IntegrityError on the way in is translated to the same typed conflict,
        never a bare IntegrityError. All three writes commit together or none do.
        """
        raise NotImplementedError

    def get_user_by_username(self, username: str) -> StoredUser | None:
        raise NotImplementedError

    def count_users(self) -> int:
        raise NotImplementedError

    def list_users(self) -> list[StoredUser]:
        raise NotImplementedError

    def update_user_password(self, user_id: str, password_hash: str) -> None:
        raise NotImplementedError

    def get_config(self, key: str, version: int | None = None) -> ConfigEntry | None:
        raise NotImplementedError

    def set_config(self, key: str, value: dict[str, Any]) -> int:
        raise NotImplementedError

    def rollback_config(self, key: str, version: int) -> None:
        raise NotImplementedError

    def audit_append(self, entry: AuditEntry) -> None:
        raise NotImplementedError

    def count_reconciliation_deferred(self, *, profile_id: str) -> int:
        """Cumulative deferral events per (nomination × dream run), not a pending-
        nomination gauge.
        """
        raise NotImplementedError

    def audit_query(self, filter: AuditFilter, page: Page) -> PageResult[AuditEntry]:
        raise NotImplementedError

    # ----------------------------------------------- error-event ledger (PRD-B2.13 E1)

    def append_error_event(self, event: ErrorEvent) -> None:
        """Append one error-event ledger row (the E1 write seam).

        The write is deterministic: no model call, no feedback/correction API.
        ``observed_at`` is stamped at insert time and the row is immutable the
        moment it lands (append-only at the database level, like audit_log).
        The future signal pipeline calls this seam; no production signal source
        ships in E1 (concrete detectors are #75-gated).
        """
        raise NotImplementedError

    def query_error_events(self, filter: ErrorEventFilter, page: Page) -> PageResult[ErrorEvent]:
        """Profile-scoped, paginated read over appended error events.

        ``profile_id`` is always explicit (D5 isolation). Rows return in stable
        append order (id asc), ready for E2 dream adjudication and the issue
        #123 reconciliation channel to consume as evidence pointers.
        """
        raise NotImplementedError

    # ----------------------------------------- consumption-event ledger (S1)

    def append_consumption_event(self, event: ConsumptionEvent) -> bool:
        """Append one consumption-ledger row; a duplicate dedup key returns False."""
        raise NotImplementedError

    def query_consumption_events(
        self, filter: ConsumptionEventFilter, page: Page
    ) -> PageResult[ConsumptionEvent]:
        """Profile-scoped, paginated read in stable append order."""
        raise NotImplementedError

    def append_reconcile_nomination(self, request: NominationRequest) -> NominationResult:
        """Atomically materialize one named nomination (S-A).

        One BEGIN IMMEDIATE transaction writes the immutable carrier row plus
        the two NODE ledger rows that share its composite group. Dedup is
        decided by the carrier INSERT itself (conflict on ``nomination_id``
        inserts nothing and reports DUPLICATED); every other integrity fault
        re-raises, never a half-group and never a silent dedup. The accepted
        ``canonical_kind`` vocabulary is the closed set
        ``CANONICAL_NOMINATION_KINDS``; ``vote_disagreement`` is
        schema-reserved with no producer in this slice. Endpoint ids are
        validated non-blank and producer-backed kinds additionally pass
        ``check_nomination_provenance`` (freeze F9). Never
        a model call; runs on the dream worker only.
        """
        raise NotImplementedError

    def query_reconciliation_nominations(
        self, *, profile_id: str, limit: int, cursor: str | None = None
    ) -> ReconciliationNominationPage:
        """Bounded immutable snapshot scan; cursors are opaque and profile-bound."""
        raise NotImplementedError

    def read_reconciliation_evidence(
        self, *, profile_id: str, nomination_id: str
    ) -> tuple[ErrorEvent, ...] | None:
        """Read only frozen event IDs; corrupt membership raises StorageError."""
        raise NotImplementedError

    def reserve_attempt(
        self,
        *,
        profile_id: str,
        nomination_id: str,
        dream_run_id: str,
        attempt_limit: int,
        reserved_at: float,
        next_eligible_at: float,
    ) -> AttemptReservationResult:
        """Atomically replay or reserve budget; invalid or unset caps never mean unlimited."""
        raise NotImplementedError

    def list_reconciliation_attempts(
        self, *, profile_id: str, nomination_id: str
    ) -> tuple[AttemptReservation, ...]:
        """Return durable attempts in ordinal order within one profile."""
        raise NotImplementedError

    def record_dream_run(self, run: DreamRun) -> str:
        raise NotImplementedError

    def list_dream_runs(self, filter: DreamRunFilter, page: Page) -> PageResult[DreamRun]:
        raise NotImplementedError

    def update_dream_run_model(self, run_id: str, model_id: str) -> None:
        """F2: record the model pinned at reflect run start on an existing run.

        A dream run is registered at snapshot capture, before the route is
        resolved; the reflect boundary pins the model at run start and writes
        it back here. Unknown run ids are a silent no-op (the run is always
        registered first).
        """
        raise NotImplementedError

    def finish_dream_run(
        self,
        run_id: str,
        *,
        finished_at: float,
        tokens: int,
        cost: float,
        dropped_count: int,
    ) -> None:
        """The dream log surface: complete a run row with finish time, metered
        tokens and cost at merge commit. Unknown run ids are a silent no-op
        (same contract as update_dream_run_model)."""
        raise NotImplementedError

    def add_token_usage(self, profile_id: str, year_month: str, tokens: int) -> None:
        """FR-2.5b: atomically increment a profile's monthly dream-token counter."""
        raise NotImplementedError

    def token_usage(self, profile_id: str, year_month: str) -> int:
        """FR-2.5b: read a profile's monthly dream-token counter (0 when none)."""
        raise NotImplementedError

    def schema_version(self) -> int:
        raise NotImplementedError

    def migrate(self, target: int | None = None) -> int:
        raise NotImplementedError


class Embedder(Protocol):
    """Vectorization provider."""

    info: ClassVar[DriverInfo]
    dimension: int

    def capabilities(self) -> frozenset[Capability]:
        raise NotImplementedError

    def embed(self, text: str) -> EmbeddingResult:
        raise NotImplementedError

    def embed_batch(self, texts: Sequence[str]) -> list[EmbeddingResult]:
        raise NotImplementedError


class GraphFlag(StrEnum):
    """Updatable graph workflow flags (prd-08 appendix A.2)."""

    NEEDS_RECONCILE = "needs_reconcile"
    PENDING_CONSOLIDATION = "pending_consolidation"
    CONFLICT_GROUP = "conflict_group"
    PERIPHERAL_GAPS = "peripheral_gaps"


class IntentionStatus(StrEnum):
    """Prospective-memory node lifecycle."""

    PENDING = "pending"
    FIRED = "fired"
    CANCELLED = "cancelled"


# Any resolved driver instance is one of the four ports.
Store = VectorStore | GraphStore | MetaStore | Embedder


# ---------------------------------------------------------------- validation


def validate_capabilities(instances: Mapping[str, Mapping[str, Store]]) -> ValidationReport:
    """Run the appendix C gate over resolved driver instances.

    Only capabilities present in DEGRADATION_TABLE are gated; the remaining
    declared flags (graph.traverse_2hop, embed.local_inference) are not part of
    the startup criteria. HARD findings refuse startup, DEGRADE findings log a
    warning. No path is silent.
    """
    issues: list[CapabilityIssue] = []
    for layer, named in instances.items():
        for instance_name, store in named.items():
            declared = store.capabilities()
            for policy in DEGRADATION_TABLE:
                if policy.capability.layer != layer:
                    continue
                if policy.capability not in declared:
                    issues.append(
                        CapabilityIssue(
                            capability=policy.capability,
                            severity=policy.severity,
                            layer=layer,
                            instance=instance_name,
                            driver=store.info.name,
                            feature=policy.feature,
                            behavior=policy.behavior,
                        )
                    )
    hard = [i for i in issues if i.severity is ValidationSeverity.HARD]
    degradable = [i for i in issues if i.severity is ValidationSeverity.DEGRADE]
    return ValidationReport(ok=not hard, hard_missing=hard, degradations=degradable)

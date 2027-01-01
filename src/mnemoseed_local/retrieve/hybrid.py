"""Hybrid dual-track retrieval and fusion rerank (PRD-03 FR-3.3 / FR-3.4 / FR-3.14).

Two independent retrieval tracks produce one ranked candidate pool:

- Vector track (FR-3.3): semantic neighbors from the store, embedded through
  the ``Embedder`` port and floored at ``min_similarity``. The active surface
  also floors the candidate pool at ``min_decay`` and admits only unconsolidated
  chunks; the explicit surface uses ``explicit_filter`` so decay only ranks and
  consolidated originals stay admissible. Extracted entities feed the beta
  cue-overlap score, never a hard exclusion.
- Graph track (FR-3.3): entity-subgraph 2-hop traversal seeded from every node
  carrying any query cue entity; the pool is decay-floored at the candidate
  boundary and the track caps at ``graph_top_k`` decay-weighted entries. Seeds
  are not decay-filtered so a never-decay constraint reachable only through a
  decayed fact can still surface; sub-floor nodes never enter the pool.

The fusion rerank (FR-3.4) scores every candidate as
``alpha*semantic + beta*cue_overlap + gamma*decay_weight + delta*graph_centrality
+ short_term_activation + lambda*lexical_content``, with the ``ScoreBreakdown``
fields in the fixed order ``semantic, cue_overlap, decay_weight,
graph_centrality, cooccurrence, total, short_term_activation,
lexical_content``. Each component is normalized to [0, 1], so the weights
express relative importance and need not sum to 1. ``lexical_content`` is the
candidate-pool BM25 content term: the pool's own chunk texts are its
documents, the query's content terms are its terms, and the default
``weight_lexical_content`` of 0.0 leaves the ranking untouched. The epsilon
co-occurrence term is not in use: the port exposes no cheap edge read, the
breakdown field stays 0.0, and ``HybridRecall.cooccurrence_term`` reports the
omission.

The two tracks read independent stores and merge through an order-insensitive
stable sort, so their evaluation order cannot affect the result: ``recall``
issues them concurrently on a two-worker executor and the output is
byte-identical to the sequential reference ``_recall_sequential``. The temporal
applicability tier (PRD-281) is set inside the shared vector-track candidate
construction with ``now`` threaded to both paths the same way, so the
flagged order stays byte-identical too. The embedded
sqlite drivers keep one connection per thread, so parallel track reads never
share a handle. The executor is cached per retriever (threads spawn lazily on
the first recall) and runs on daemon threads never registered with the
interpreter's atexit join set (F2 根治), so a wedged track cannot hold the
process hostage and ``close`` abandons it after a bounded wait. Deterministic:
no clocks, no randomness, no network; ties break by (kind, id).

Situational weak cues (FR-3.14): extracted host/project/time_bucket never
filter candidates; they feed the beta term as a low-weight blended component
(entity 0.6 / tool 0.25 / context 0.15). Graph candidates carry only the entity
component of beta (GraphNode stores no situational fields) and a zero semantic
term; a chunk candidate's semantic term is the store similarity clamped to
[0, 1]. Entity overlap folds case and feeds only the beta term; stored entity
cues never exclude a chunk from the vector pool.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from mnemoseed_local.config import DEFAULT_RECALL_RESCUE_CUE_MIN, DEFAULT_RECALL_RESCUE_FLOOR
from mnemoseed_local.retrieve.activation import ActivationSnapshot
from mnemoseed_local.retrieve.cues import ExtractedCues, pool_lexical_content
from mnemoseed_local.retrieve.temporal import evaluate_temporal
from mnemoseed_local.schema.graph import GraphNode
from mnemoseed_local.schema.stamp import EXPLICIT_PIN_SOURCE, ChunkStamp, Cues
from mnemoseed_local.storage.ports import (
    ChunkFilter,
    Embedder,
    GraphStore,
    NodeFilter,
    Page,
    RecallSurface,
    VectorStore,
)
from mnemoseed_local.storage.vector_face import fusion_weights
from mnemoseed_local.util.daemon_executor import DaemonExecutor

# beta-internal component weights (FR-3.14: context stays a low-weight cue)
_BETA_ENTITY_WEIGHT = 0.6
_BETA_TOOL_WEIGHT = 0.25
_BETA_CONTEXT_WEIGHT = 0.15

_SEED_PAGE_LIMIT = 10_000

# F2 根治 (PRD-B2.3 append): the bounded close wait for a wedged track. Fits
# the teardown budget: 2s here + 5s dream stop + ~2s drains ≈ 9s worst case,
# under the watchdog's refused-grace kill margin.
RETRIEVER_CLOSE_TIMEOUT_S = 2.0


# ---------------------------------------------------------------- config


@dataclass(frozen=True)
class HybridConfig:
    """Tunable fusion weights and candidate-pool floors (FR-3.4).

    Defaults: alpha=1.0, beta=1.0, gamma=0.2, delta=0.5; candidate-pool decay
    floor 0.4 (design item 2: decay_weight < 0.4 never enters the pool);
    store-similarity floor 0.45 on ordinary vector hits (rescued pins bypass
    it); per-track pools capped at 24 unique candidates (at least 3x the
    delivered top_k=8) and graph 20; graph 1-hop degree centrality saturates
    at 8 neighbors. The rescue band (design/09 §3.5) admits flashbulb pins
    below the main floor when the cue match is strong enough.

    ``fusion_dense_weight`` and ``fusion_sparse_weight`` weight the store-level
    dense and sparse similarity terms (the sparse term carries the lexical
    signal; defaults 0.5/0.5 keep the frozen gated fusion). A zero sparse
    weight disables the sparse term and leaves the dense-only answer
    byte-identical; a zero dense weight removes the dense contribution and its
    floor gate.

    ``weight_lexical_content`` weights the candidate-pool BM25 content term
    appended last to the fused score; non-negative by convention, and a zero
    weight skips the term entirely so the ranking stays byte-identical.
    """

    weight_semantic: float = 1.0
    weight_cue_overlap: float = 1.0
    weight_decay: float = 0.2
    weight_centrality: float = 0.5
    weight_lexical_content: float = 0.0
    min_decay: float = 0.4
    min_similarity: float = 0.45
    rescue_min_decay: float = DEFAULT_RECALL_RESCUE_FLOOR
    rescue_cue_min: float = DEFAULT_RECALL_RESCUE_CUE_MIN
    vector_top_k: int = 24
    graph_top_k: int = 20
    centrality_saturation: int = 8
    fusion_dense_weight: float = 0.5
    fusion_sparse_weight: float = 0.5


# ---------------------------------------------------------------- output types


@dataclass(frozen=True)
class ScoreBreakdown:
    """Per-candidate fused-score components (transparency for debugging and
    the later top-k / dropped_count assembly). Field order is the fixed term
    order reported by the rule summary."""

    semantic: float
    cue_overlap: float
    decay_weight: float
    graph_centrality: float
    cooccurrence: float
    total: float
    short_term_activation: float = 0.0
    lexical_content: float = 0.0


@dataclass(frozen=True)
class Candidate:
    """One fused candidate: a chunk hit (kind="chunk") or graph node
    (kind="graph"). ``rescued`` marks a below-main-floor flashbulb pin that
    entered the pool through the cue-driven rescue band (design/09 §3.5).
    ``expired_window`` marks a chunk whose verbatim text parses to an explicit
    expiry instant at or before the reading instant (PRD-281): it demotes via
    the rank tier, never excludes."""

    kind: str
    id: str
    source: str
    item: ChunkStamp | GraphNode
    score: float
    breakdown: ScoreBreakdown
    rescued: bool = False
    expired_window: bool = False
    selection_score: float | None = None


@dataclass(frozen=True)
class HybridRecall:
    """Ranked fused union plus per-track accounting."""

    candidates: list[Candidate]
    vector_hits: int
    graph_hits: int
    cooccurrence_term: bool = False
    floor_dropped: int = 0


# ---------------------------------------------------------------- engine


class HybridRetriever:
    """Deterministic dual-track retrieval with fusion rerank."""

    def __init__(
        self,
        config: HybridConfig | None = None,
        *,
        close_timeout: float = RETRIEVER_CLOSE_TIMEOUT_S,
        scope: Callable[[], AbstractContextManager[Any]] | None = None,
    ) -> None:
        self._config = config if config is not None else HybridConfig()
        self._close_timeout = close_timeout
        # Cached two-worker executor: threads spawn lazily on the first recall
        # and stay for the retriever's lifetime (bounded sqlite handles) as
        # daemon threads — never registered with the interpreter's exit join.
        # The scope lets a track thread claim its own store handles, so a
        # teardown thread can never close one a track is reading through.
        self._executor = DaemonExecutor(max_workers=2, thread_name_prefix="mnemoseed-track", scope=scope)

    @property
    def config(self) -> HybridConfig:
        return self._config

    @staticmethod
    def explicit_filter(profile_id: str) -> ChunkFilter:
        """Admission filter for the explicit recall surface: profile scope
        only — no decay floor and no consolidation admission filter."""
        return ChunkFilter(profile_id=profile_id, consolidated=None)

    def close(self) -> None:
        """Release the track executor.

        The daemon owns the retriever lifecycle (T4): shutdown the cached
        two-worker executor on teardown so worker threads and their sqlite
        handles never outlive the process. Idempotent; ``recall`` after close
        raises the executor's RuntimeError instead of deadlocking. The wait is
        bounded at ``close_timeout`` — a wedged track is abandoned, not joined
        (F2 根治).
        """
        self._executor.close(timeout=self._close_timeout)

    def recall(
        self,
        query_text: str,
        cues: ExtractedCues,
        *,
        profile_id: str,
        vector_store: VectorStore,
        graph_store: GraphStore,
        embedder: Embedder,
        activation_snapshot: ActivationSnapshot | None = None,
        session_id: str | None = None,
        now: float | None = None,
        surface: RecallSurface = RecallSurface.ACTIVE,
    ) -> HybridRecall:
        """Rank the merged vector+graph pool; the two tracks run concurrently."""
        config = self._config
        query = cues.cues
        vector_future = self._executor.submit(
            self._vector_track,
            query_text,
            query,
            profile_id,
            vector_store,
            embedder,
            config,
            now,
            surface,
        )
        graph_future = self._executor.submit(
            self._graph_track,
            query,
            profile_id,
            graph_store,
            config,
        )
        vector_candidates, floor_dropped = vector_future.result()
        return _merge(
            vector_candidates,
            graph_future.result(),
            activation_snapshot=activation_snapshot,
            profile_id=profile_id,
            session_id=session_id,
            now=now,
            config=config,
            floor_dropped=floor_dropped,
            query_text=query_text,
        )

    def _recall_sequential(
        self,
        query_text: str,
        cues: ExtractedCues,
        *,
        profile_id: str,
        vector_store: VectorStore,
        graph_store: GraphStore,
        embedder: Embedder,
        now: float | None = None,
        surface: RecallSurface = RecallSurface.ACTIVE,
    ) -> HybridRecall:
        """Reference path: both tracks on the calling thread (T2 semantics).

        Kept for the byte-equivalence tests and as a deterministic fallback;
        ``recall`` runs exactly the same tracks on worker threads. ``now``
        threads into the same vector-track candidate construction so both paths
        set the temporal flags identically.
        """
        config = self._config
        query = cues.cues
        vector_candidates, floor_dropped = self._vector_track(
            query_text, query, profile_id, vector_store, embedder, config, now, surface
        )
        graph_candidates = self._graph_track(query, profile_id, graph_store, config)
        return _merge(
            vector_candidates,
            graph_candidates,
            config=config,
            floor_dropped=floor_dropped,
            query_text=query_text,
        )

    # ----------------------------------------------------------- vector track

    def _vector_track(
        self,
        query_text: str,
        query: Cues,
        profile_id: str,
        vector_store: VectorStore,
        embedder: Embedder,
        config: HybridConfig,
        now: float | None = None,
        surface: RecallSurface = RecallSurface.ACTIVE,
    ) -> tuple[list[Candidate], int]:
        embedding = embedder.embed(query_text)
        explicit = surface is RecallSurface.EXPLICIT
        sparse = embedding.sparse if config.fusion_sparse_weight > 0.0 else None
        with fusion_weights(config.fusion_dense_weight, config.fusion_sparse_weight):
            hits = vector_store.search(
                embedding.dense,
                sparse,
                self.explicit_filter(profile_id)
                if explicit
                else ChunkFilter(
                    profile_id=profile_id,
                    # Route (b) of design/09 §3.5: the two-band admission lives IN
                    # the storage prefilter via the additive pin-class flag —
                    # sub-floor rows must be explicit pins, so faded non-pin chunks
                    # never consume vector top-K slots. The joint pin-class +
                    # cue-match condition below stays as defense-in-depth.
                    min_decay=config.min_decay,
                    pin_min_decay=config.rescue_min_decay,
                    # Merged chunks are the fact's retained evidence scene, never
                    # fresh recall surface: the dream merge marks them consolidated
                    # (design/03 §4, same semantics as the Freshness Guard probe).
                    consolidated=False,
                ),
                config.vector_top_k,
            )
        candidates: list[Candidate] = []
        floor_dropped = 0
        for hit in hits:
            chunk = hit.chunk
            rescued = False
            if not explicit and chunk.decay_weight < config.min_decay:
                # Two-band admission (design/09 §3.5): below the main floor
                # only a flashbulb pin whose cue match clears the rescue
                # minimum enters the pool — encoding specificity (R4): strong
                # cues retrieve weak traces. Rank discipline is ENFORCED, not
                # emergent: _merge sorts every rescued candidate after all
                # normal candidates regardless of fused score, and the
                # assembler re-applies that discipline when it admits and
                # orders the serving surface.
                if chunk.provenance.source != EXPLICIT_PIN_SOURCE:
                    continue
                if _chunk_cue_overlap(query, chunk) < config.rescue_cue_min:
                    continue
                rescued = True
            if not rescued and float(hit.similarity) < config.min_similarity:
                floor_dropped += 1
                continue
            semantic = max(0.0, min(1.0, float(hit.similarity)))
            breakdown = _breakdown(
                semantic=semantic,
                cue_overlap=_chunk_cue_overlap(query, chunk),
                decay_weight=chunk.decay_weight,
                graph_centrality=0.0,
                config=config,
            )
            candidates.append(
                Candidate(
                    kind="chunk",
                    id=chunk.chunk_id,
                    source="vector",
                    item=chunk,
                    score=breakdown.total,
                    breakdown=breakdown,
                    rescued=rescued,
                    expired_window=evaluate_temporal(chunk.text, now).expired_window,
                )
            )
        return candidates, floor_dropped

    # ------------------------------------------------------------ graph track

    def _graph_track(
        self,
        query: Cues,
        profile_id: str,
        graph_store: GraphStore,
        config: HybridConfig,
    ) -> list[Candidate]:
        entities = tuple(query.entities)
        if not entities:
            return []
        seeds = self._seed_nodes(graph_store, profile_id, entities)
        seen: dict[str, GraphNode] = {}
        for seed in sorted(seeds, key=lambda node: node.node_id):
            for node in graph_store.traverse(
                seed.node_id,
                depth=2,
                filter=NodeFilter(profile_id=profile_id),
            ):
                if node.decay_weight >= config.min_decay:
                    seen[node.node_id] = node
        pool = sorted(seen.values(), key=lambda node: (-node.decay_weight, node.node_id))[
            : config.graph_top_k
        ]
        candidates: list[Candidate] = []
        for node in pool:
            breakdown = _breakdown(
                semantic=0.0,
                cue_overlap=_graph_cue_overlap(entities, node),
                decay_weight=node.decay_weight,
                graph_centrality=_graph_centrality(graph_store, profile_id, node, config),
                config=config,
            )
            candidates.append(
                Candidate(
                    kind="graph",
                    id=node.node_id,
                    source="graph",
                    item=node,
                    score=breakdown.total,
                    breakdown=breakdown,
                )
            )
        return candidates

    def _seed_nodes(
        self,
        graph_store: GraphStore,
        profile_id: str,
        entities: tuple[str, ...],
    ) -> list[GraphNode]:
        result = graph_store.list_nodes(
            NodeFilter(profile_id=profile_id, entities=entities),
            Page(offset=0, limit=_SEED_PAGE_LIMIT),
        )
        return list(result.items)


# ---------------------------------------------------------------- helpers


def _sort_key(candidate: Candidate) -> tuple[bool, bool, float, str, str]:
    """Rank order: candidates with an expired explicit validity window trail
    ALL others (PRD-281 D04 — an expired constraint holds no current-instruction
    priority over rescued pins, presumed currently valid), then rescued
    candidates trail normal ones (design/09 §3.5 enforced discipline — a
    cue-fished weak trace never displaces a healthy memory), then score
    descending, then a stable (kind, id) tie-break."""
    return (
        candidate.expired_window,
        candidate.rescued,
        -candidate.score,
        candidate.kind,
        candidate.id,
    )


def _merge(
    vector_candidates: Sequence[Candidate],
    graph_candidates: Sequence[Candidate],
    *,
    activation_snapshot: ActivationSnapshot | None = None,
    profile_id: str | None = None,
    session_id: str | None = None,
    now: float | None = None,
    config: HybridConfig | None = None,
    floor_dropped: int = 0,
    query_text: str | None = None,
) -> HybridRecall:
    """Fuse both track pools into one order-insensitive ranked recall.

    ``query_text`` supplies the query content terms of the candidate-pool
    lexical content term; a direct call that omits it leaves the candidates
    untouched, and freshly built track candidates carry a zero term.
    """
    active_config = config if config is not None else HybridConfig()
    merged_candidates = _apply_lexical_content(
        [*vector_candidates, *graph_candidates], active_config, query_text
    )
    if (
        activation_snapshot is not None
        and profile_id is not None
        and session_id is not None
        and now is not None
    ):
        merged_candidates = [
            _apply_activation(c, activation_snapshot, profile_id, session_id, now, active_config)
            for c in merged_candidates
        ]
    merged = sorted(merged_candidates, key=_sort_key)
    return HybridRecall(
        candidates=merged,
        vector_hits=len(vector_candidates),
        graph_hits=len(graph_candidates),
        floor_dropped=floor_dropped,
    )


def _chunk_document_text(candidate: Candidate) -> str | None:
    """The candidate's own text when it is a chunk document of the pool."""
    if candidate.kind != "chunk":
        return None
    text = getattr(candidate.item, "text", None)
    return text if isinstance(text, str) else None


def _apply_lexical_content(
    candidates: Sequence[Candidate],
    config: HybridConfig,
    query_text: str | None,
) -> list[Candidate]:
    """Rebuild chunk breakdowns with the candidate-pool lexical content term.

    A zero weight or a missing query returns the candidates untouched, so a
    freshly built track candidate carries a zero term; graph candidates and
    textless items are never documents and keep a zero term either way.
    """
    if config.weight_lexical_content == 0.0 or not query_text:
        return list(candidates)
    positions: list[int] = []
    documents: list[str] = []
    for position, candidate in enumerate(candidates):
        text = _chunk_document_text(candidate)
        if text is not None:
            positions.append(position)
            documents.append(text)
    scores = pool_lexical_content(documents, query_text)
    rebuilt = list(candidates)
    for position, lexical_content in zip(positions, scores, strict=True):
        candidate = rebuilt[position]
        rebuilt[position] = _rebuild_candidate(
            candidate,
            config,
            short_term_activation=candidate.breakdown.short_term_activation,
            lexical_content=lexical_content,
            selection_score=candidate.selection_score,
        )
    return rebuilt


def _apply_activation(
    candidate: Candidate,
    snapshot: ActivationSnapshot,
    profile_id: str,
    session_id: str,
    now: float,
    config: HybridConfig,
) -> Candidate:
    activation_rate = snapshot.boost(
        candidate.kind + ":" + candidate.id,
        profile_id=profile_id,
        session_id=session_id,
        now=now,
    )
    if activation_rate == 0.0:
        return candidate
    activation = candidate.score * activation_rate
    return _rebuild_candidate(
        candidate,
        config,
        short_term_activation=activation,
        lexical_content=candidate.breakdown.lexical_content,
        selection_score=candidate.score,
    )


def _rebuild_candidate(
    candidate: Candidate,
    config: HybridConfig,
    *,
    short_term_activation: float = 0.0,
    lexical_content: float = 0.0,
    selection_score: float | None = None,
) -> Candidate:
    """Recompute one candidate's breakdown and total from its score components."""
    breakdown = _breakdown(
        semantic=candidate.breakdown.semantic,
        cue_overlap=candidate.breakdown.cue_overlap,
        decay_weight=candidate.breakdown.decay_weight,
        graph_centrality=candidate.breakdown.graph_centrality,
        config=config,
        short_term_activation=short_term_activation,
        lexical_content=lexical_content,
    )
    return Candidate(
        **{
            **candidate.__dict__,
            "score": breakdown.total,
            "breakdown": breakdown,
            "selection_score": selection_score,
        }
    )


def _breakdown(
    *,
    semantic: float,
    cue_overlap: float,
    decay_weight: float,
    graph_centrality: float,
    config: HybridConfig,
    short_term_activation: float = 0.0,
    lexical_content: float = 0.0,
) -> ScoreBreakdown:
    total = (
        config.weight_semantic * semantic
        + config.weight_cue_overlap * cue_overlap
        + config.weight_decay * decay_weight
        + config.weight_centrality * graph_centrality
        + short_term_activation
        + config.weight_lexical_content * lexical_content
    )
    return ScoreBreakdown(
        semantic=semantic,
        cue_overlap=cue_overlap,
        decay_weight=decay_weight,
        graph_centrality=graph_centrality,
        cooccurrence=0.0,
        total=total,
        short_term_activation=short_term_activation,
        lexical_content=lexical_content,
    )


def _graph_centrality(
    graph_store: GraphStore,
    profile_id: str,
    node: GraphNode,
    config: HybridConfig,
) -> float:
    """Graph centrality proxy: 1-hop degree (port surface), saturated to [0, 1]."""
    hop1 = graph_store.traverse(node.node_id, depth=1, filter=NodeFilter(profile_id=profile_id))
    degree = max(0, len(hop1) - 1)
    return min(1.0, degree / max(1, config.centrality_saturation))


def _fold(value: str) -> str:
    return value.casefold()


def _ratio(query_items: Sequence[str], stored_items: Sequence[str]) -> float:
    if not query_items:
        return 0.0
    query = {_fold(item) for item in query_items}
    stored = {_fold(item) for item in stored_items}
    return len(query & stored) / len(query)


def _chunk_cue_overlap(query: Cues, chunk: ChunkStamp) -> float:
    entity = _ratio(query.entities, chunk.cues.entities)
    tool = _ratio(query.tools_used, chunk.cues.tools_used)
    context = _context_match(query, chunk.cues.host, chunk.cues.project, chunk.cues.time_bucket)
    return _BETA_ENTITY_WEIGHT * entity + _BETA_TOOL_WEIGHT * tool + _BETA_CONTEXT_WEIGHT * context


def _graph_cue_overlap(query_entities: tuple[str, ...], node: GraphNode) -> float:
    return _BETA_ENTITY_WEIGHT * _ratio(query_entities, node.entities)


def _context_match(
    query: Cues,
    host: str | None,
    project: str | None,
    time_bucket: str | None,
) -> float:
    present = 0
    matched = 0
    if query.host is not None:
        present += 1
        if query.host == host:
            matched += 1
    if query.project is not None:
        present += 1
        if query.project == project:
            matched += 1
    if query.time_bucket is not None:
        present += 1
        if query.time_bucket == time_bucket:
            matched += 1
    return matched / present if present else 0.0

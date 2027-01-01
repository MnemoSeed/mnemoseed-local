"""PRD-03 FR-3.3 / FR-3.4 / FR-3.14: dual-track retrieval + fusion rerank.

Behavioral contract over the real embedded drivers (LanceDB + sqlite-graph +
synthetic embedder), mirroring the retrieval-sequence-diagram: the vector track
returns semantic neighbors above a similarity and decay floor, with entity cues
contributing only to the beta score; the graph track returns the 2-hop
entity-subgraph; the fusion rerank produces one ranked union with a per-candidate
score breakdown. Determinism is contractual: no clocks, no randomness, no network.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from score_support import seed_score
from track_support import TrackRetrievers

from mnemoseed_local.retrieve import hybrid as hybrid_module
from mnemoseed_local.retrieve.activation import ActivationSnapshot, ShortTermActivation
from mnemoseed_local.retrieve.cues import ExtractedCues, Intent, extract_cues, pool_lexical_content
from mnemoseed_local.retrieve.hybrid import (
    Candidate,
    HybridConfig,
    HybridRecall,
    ScoreBreakdown,
    _breakdown,
    _merge,
)
from mnemoseed_local.schema.graph import Edge, GraphNode, NodeType, RelType
from mnemoseed_local.schema.stamp import EXPLICIT_PIN_SOURCE, ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.drivers.sqlite_graph import SqliteGraphDriver
from mnemoseed_local.storage.drivers.synthetic_embedder import SyntheticEmbedder
from mnemoseed_local.storage.ports import ChunkFilter, RecallSurface
from mnemoseed_local.storage.registry import GRAPH_DRIVERS, VECTOR_DRIVERS, register
from mnemoseed_local.storage.score_store import ScoreStore

_DIM = 64
_PROFILE = "alice"
_CUE_ENTITY_WEIGHT = 0.6  # beta-internal entity component (documented in hybrid.py)
# PRD-281 reading instant: the reported expiries (2026-09-08/09) lie weeks past it.
_NOW = datetime(2026, 10, 31, tzinfo=UTC).timestamp()


@dataclass
class _Stack:
    vector: LanceDbEmbeddedStore
    graph: SqliteGraphDriver
    embed: SyntheticEmbedder
    scores: ScoreStore
    retrievers: TrackRetrievers = field(default_factory=TrackRetrievers)


@pytest.fixture(autouse=True)
def _ensure_registered():
    if not VECTOR_DRIVERS.contains("lancedb_embedded"):
        register(VECTOR_DRIVERS)(LanceDbEmbeddedStore)
    if not GRAPH_DRIVERS.contains("sqlite_graph"):
        register(GRAPH_DRIVERS)(SqliteGraphDriver)
    yield


@pytest.fixture
def stack(tmp_path):
    scores = ScoreStore(tmp_path / "scores.db")
    vector = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    vector.attach_scores(scores)
    db = _Stack(
        vector=vector,
        graph=SqliteGraphDriver(path=tmp_path / "graph.db"),
        embed=SyntheticEmbedder(dimension=_DIM),
        scores=scores,
    )
    db.retrievers.bind_stores(db.graph, db.scores)
    yield db
    # The tracks go before the stores: a track thread still holding a handle
    # would meet a teardown that closes it from outside, and close_all proves
    # none survived the retrievers it just closed.
    db.retrievers.close_all()
    scores.close()
    asyncio.run(db.vector.close())
    asyncio.run(db.graph.close())


# ------------------------------------------------------------ builder helpers


def _chunk(
    chunk_id: str,
    text: str,
    *,
    decay: float = 1.0,
    host: str | None = None,
    project: str | None = None,
    time_bucket: str | None = None,
    entities: tuple[str, ...] = (),
    tools: tuple[str, ...] = (),
    consolidated: bool = False,
    profile: str = _PROFILE,
    source: str = "manual",
    ingested_at: float = 1.0,
) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=profile,
        text=text,
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        persona_id="p1",
        cues=Cues(
            project=project,
            host=host,
            tools_used=list(tools),
            time_bucket=time_bucket,
            entities=list(entities),
        ),
        provenance=Provenance(
            asserted_by="user" if source == EXPLICIT_PIN_SOURCE else "test-model",
            session_id=None if source == EXPLICIT_PIN_SOURCE else "s1",
            source=source,
            confidence=0.8,
            asserted_at=100.0,
        ),
        decay_weight=decay,
        score=0.5,
        consolidated=consolidated,
        ingested_at=ingested_at,
        turn_start=1,
        turn_end=2,
    )


def _write(stack: _Stack, stamp: ChunkStamp) -> None:
    result = stack.embed.embed(stamp.text)
    stack.vector.upsert_chunk(stamp, result.dense, result.sparse)
    seed_score(stack.scores, stamp)


def _write_sharing_embedding(stack: _Stack, stamp: ChunkStamp, source_text: str) -> None:
    """Write a chunk whose vector comes from `source_text`, not its own text."""
    result = stack.embed.embed(source_text)
    stack.vector.upsert_chunk(stamp, result.dense, result.sparse)
    seed_score(stack.scores, stamp)


def _props(node_type: NodeType) -> dict:
    if node_type is NodeType.PREFERENCE:
        return {
            "domain": "coding",
            "statement": "s",
            "valence": 0.5,
            "prior_width": 0.3,
            "trait_anchor": "a",
            "evidence_chain": [],
        }
    if node_type is NodeType.EPISODE:
        return {"summary": "s", "session_ref": "x"}
    if node_type is NodeType.HABIT:
        return {"statement": "h"}
    if node_type is NodeType.DECISION:
        return {"statement": "d"}
    if node_type is NodeType.CONSTRAINT:
        return {"rule": "r", "severity": "high"}
    return {}


def _node(
    node_id: str,
    node_type: NodeType,
    entities: tuple[str, ...],
    *,
    decay: float = 1.0,
    profile: str = _PROFILE,
) -> GraphNode:
    return GraphNode(
        node_id=node_id,
        profile_id=profile,
        node_type=node_type,
        entities=list(entities),
        props=_props(node_type),
        decay_weight=decay,
        confidence=0.7,
        provenance=Provenance(asserted_by="test-model", source="x", session_id="s1"),
        valid_from=100.0,
    )


def _edge(stack: _Stack, src: str, dst: str, *, profile: str = _PROFILE) -> None:
    stack.graph.add_edge(Edge(src=src, dst=dst, rel=RelType.HAS, profile_id=profile, created_at=1.0))


def _query_cues(
    entities: tuple[str, ...] = (),
    *,
    host: str | None = None,
    project: str | None = None,
    time_bucket: str | None = None,
    tools: tuple[str, ...] = (),
) -> ExtractedCues:
    return ExtractedCues(
        cues=Cues(
            entities=list(entities),
            host=host,
            project=project,
            time_bucket=time_bucket,
            tools_used=list(tools),
        ),
        intent=Intent.RECALL,
    )


def _recall(
    stack: _Stack,
    text: str,
    cues: ExtractedCues,
    config: HybridConfig | None = None,
    *,
    now: float | None = None,
) -> HybridRecall:
    effective = replace(config if config is not None else HybridConfig(), min_similarity=-1e9)
    return stack.retrievers.build(effective).recall(
        text,
        cues,
        profile_id=_PROFILE,
        vector_store=stack.vector,
        graph_store=stack.graph,
        embedder=stack.embed,
        now=now,
    )


def _recall_at_floor(
    stack: _Stack,
    text: str,
    cues: ExtractedCues,
    config: HybridConfig | None = None,
) -> HybridRecall:
    return stack.retrievers.build(config if config is not None else HybridConfig()).recall(
        text,
        cues,
        profile_id=_PROFILE,
        vector_store=stack.vector,
        graph_store=stack.graph,
        embedder=stack.embed,
    )


def _recall_explicit(
    stack: _Stack,
    text: str,
    cues: ExtractedCues,
    config: HybridConfig | None = None,
    *,
    now: float | None = None,
) -> HybridRecall:
    effective = replace(config if config is not None else HybridConfig(), min_similarity=-1e9)
    return stack.retrievers.build(effective).recall(
        text,
        cues,
        profile_id=_PROFILE,
        vector_store=stack.vector,
        graph_store=stack.graph,
        embedder=stack.embed,
        now=now,
        surface=RecallSurface.EXPLICIT,
    )


def _recall_explicit_at_floor(
    stack: _Stack,
    text: str,
    cues: ExtractedCues,
    config: HybridConfig | None = None,
) -> HybridRecall:
    return stack.retrievers.build(config if config is not None else HybridConfig()).recall(
        text,
        cues,
        profile_id=_PROFILE,
        vector_store=stack.vector,
        graph_store=stack.graph,
        embedder=stack.embed,
        surface=RecallSurface.EXPLICIT,
    )


def _chunk_candidates(result: HybridRecall) -> list[Candidate]:
    return [c for c in result.candidates if c.kind == "chunk"]


def _graph_candidates(result: HybridRecall) -> list[Candidate]:
    return [c for c in result.candidates if c.kind == "graph"]


# ------------------------------------------------------------ vector track


def test_vector_track_returns_semantic_neighbors_regardless_of_cue_entities(stack) -> None:
    _write(stack, _chunk("c_mem", "the LanceDb loader caches vectors", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_other", "the university library at noon", decay=0.9, entities=("University",)))
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _chunk_candidates(result)}
    assert "c_mem" in ids
    assert "c_other" in ids


def test_entity_mismatch_does_not_block_token_overlap(stack) -> None:
    _write(stack, _chunk("c_ent", "the LanceDb retrieval loader", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_noent", "the LanceDb retrieval loader too", decay=0.9, entities=("Cache",)))
    result = _recall(stack, "lancedb retrieval loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _chunk_candidates(result)}
    assert "c_ent" in ids
    assert "c_noent" in ids


def test_vector_track_keeps_chunks_missing_entity_cues(stack) -> None:
    """Chunks with no stored entity cues carry no entity evidence and stay
    matchable."""
    _write(stack, _chunk("c_untagged", "the LanceDb loader caches vectors", decay=0.9, entities=()))
    _write(stack, _chunk("c_tagged", "the LanceDb retrieval loader", decay=0.9, entities=("LanceDb",)))
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _chunk_candidates(result)}
    assert "c_untagged" in ids
    assert "c_tagged" in ids


def test_entity_mismatch_does_not_veto_vector_hit_at_floor(stack) -> None:
    """Stored cues disjoint from the query entities are a soft signal: a chunk
    whose similarity clears the floor is still served."""
    _write(stack, _chunk("needle", "lancedb loader", decay=0.9, entities=("Unrelated",)))
    result = _recall_at_floor(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert "needle" in {c.id for c in _chunk_candidates(result)}


def test_id_query_without_matching_cue_still_serves_chunk(stack) -> None:
    text = "PRD-387 hook-less capture remember"
    _write(stack, _chunk("needle", text, decay=0.9, entities=("Hookless",)))
    result = _recall_at_floor(stack, text, extract_cues(text))
    assert "needle" in {c.id for c in _chunk_candidates(result)}


def test_vector_track_excludes_decay_below_floor(stack) -> None:
    _write(stack, _chunk("c_high", "LanceDb loader high", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_low", "LanceDb loader low", decay=0.2, entities=("LanceDb",)))
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _chunk_candidates(result)}
    assert "c_high" in ids
    assert "c_low" not in ids


def test_explicit_filter_is_profile_scope_only(stack) -> None:
    """The explicit recall surface factory: profile scope, no decay band, no
    consolidation admission filter."""
    retriever = stack.retrievers.build()
    explicit = retriever.explicit_filter(_PROFILE)
    assert explicit == ChunkFilter(profile_id=_PROFILE, consolidated=None)
    assert explicit.min_decay == 0.0
    assert explicit.pin_min_decay is None
    assert explicit.consolidated is None


def test_explicit_surface_admits_low_decay_chunks(stack) -> None:
    _write(stack, _chunk("c_high", "LanceDb loader high", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_low", "LanceDb loader low", decay=0.02, entities=("LanceDb",)))
    result = _recall_explicit(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _chunk_candidates(result)}
    assert {"c_high", "c_low"} <= ids


def test_explicit_surface_skips_decay_floor_rescue_judgment(stack) -> None:
    """Below the main floor the explicit surface admits every candidate as a
    normal hit: the rescue-band judgment is skipped and ``rescued`` stays
    false, even for a pin that sits below the rescue floor."""
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.3)
    _write(
        stack,
        _chunk("pin", "LanceDb loader", decay=0.1, entities=("LanceDb",), source=EXPLICIT_PIN_SOURCE),
    )
    result = _recall_explicit(stack, "lancedb loader", _query_cues(("LanceDb",)), config=config)
    by_id = {c.id: c for c in _chunk_candidates(result)}
    assert "pin" in by_id
    assert by_id["pin"].rescued is False
    assert all(candidate.rescued is False for candidate in result.candidates)


def test_explicit_surface_rescue_does_not_bypass_similarity_floor(stack) -> None:
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.3)
    _write(
        stack,
        _chunk(
            "pin",
            "unrelated topic number one",
            decay=0.3,
            entities=("LanceDb",),
            source=EXPLICIT_PIN_SOURCE,
        ),
    )
    result = _recall_explicit_at_floor(stack, "lancedb loader", _query_cues(("LanceDb",)), config)
    assert _chunk_candidates(result) == []
    assert result.floor_dropped == 1


def test_explicit_surface_served_chunk_carries_no_rescued_flag(stack) -> None:
    from types import SimpleNamespace

    from mnemoseed_local.retrieve.assemble import Assembler, EntryFlag

    class _Meta:
        def pool_state(self, _profile_id: str) -> object:
            return SimpleNamespace(watermark=None)

    _write(
        stack,
        _chunk("pin", "LanceDb loader", decay=0.1, entities=("LanceDb",), source=EXPLICIT_PIN_SOURCE),
    )
    result = _recall_explicit(stack, "lancedb loader", _query_cues(("LanceDb",)))
    context = Assembler().assemble(
        result,
        profile_id=_PROFILE,
        meta_store=_Meta(),
        vector_store=stack.vector,
        graph_store=stack.graph,
    )
    entries = {entry.id: entry for entry in context.entries}
    assert "pin" in entries
    assert EntryFlag.RESCUED not in entries["pin"].flags
    assert entries["pin"].provenance_source == EXPLICIT_PIN_SOURCE


def test_explicit_surface_keeps_similarity_floor_and_honest_empty(stack) -> None:
    _write(
        stack,
        _chunk("noise", "unrelated topic number one", decay=0.05, entities=("LanceDb",), consolidated=True),
    )
    result = _recall_explicit_at_floor(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert result.candidates == []
    assert result.vector_hits == 0
    assert result.floor_dropped == 1


def test_explicit_surface_graph_track_keeps_min_decay_floor(stack) -> None:
    stack.graph.upsert_node(_node("lan", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    stack.graph.upsert_node(_node("weak", NodeType.EPISODE, (), decay=0.3))
    _edge(stack, "lan", "weak")
    result = _recall_explicit(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _graph_candidates(result)}
    assert "lan" in ids
    assert "weak" not in ids
    assert HybridConfig().min_decay == 0.4


# ---------------------------------------------------- cue-driven rescue band


def test_rescue_band_admits_pin_with_strong_cue_below_main_floor(stack) -> None:
    """design/09 §3.5 (cue-driven rescue): a flashbulb pin whose weight faded
    into the rescue band [rescue_floor, 0.4) still enters the pool when the
    query's cue match is strong — encoding specificity: strong cues retrieve
    weak traces. The candidate carries the rescued marker."""
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.3)
    _write(
        stack,
        _chunk("pin", "LanceDb loader", decay=0.3, entities=("LanceDb",), source=EXPLICIT_PIN_SOURCE),
    )
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)), config=config)
    rescued = [c for c in _chunk_candidates(result) if c.id == "pin"]
    assert len(rescued) == 1
    assert rescued[0].rescued is True


def test_rescue_band_never_admits_plain_chunks_below_main_floor(stack) -> None:
    """The relaxation is pin-class only: an ordinary chunk below the main floor
    stays excluded no matter how well the cue matches (status quo preserved)."""
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.3)
    _write(stack, _chunk("plain", "LanceDb loader", decay=0.3, entities=("LanceDb",)))
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)), config=config)
    assert _chunk_candidates(result) == []


def test_prefilter_expresses_relax_pins_only_in_storage(stack) -> None:
    """Route (b) prefilter (design/09 §3.5): the retriever hands the store a
    TWO-BAND window — main floor for everyone, relaxed floor for explicit pins
    only — so faded non-pin chunks are excluded at the storage layer and never
    consume vector top-K slots; the joint post-filter stays defense-in-depth."""
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.3)
    captured: list[ChunkFilter] = []

    class _SpyStore:
        def __init__(self, inner: LanceDbEmbeddedStore) -> None:
            self._inner = inner

        def search(self, dense, sparse, filter, top_k):  # noqa: A002 - port signature
            captured.append(filter)
            return self._inner.search(dense, sparse, filter, top_k)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    _write(stack, _chunk("faded", "LanceDb loader faded", decay=0.3, entities=("LanceDb",)))
    _write(
        stack,
        _chunk("aged", "LanceDb loader aged", decay=0.3, entities=("LanceDb",), source=EXPLICIT_PIN_SOURCE),
    )
    _write(stack, _chunk("healthy", "LanceDb loader healthy", decay=0.9, entities=("LanceDb",)))

    result = stack.retrievers.build(config).recall(
        "lancedb loader",
        _query_cues(("LanceDb",)),
        profile_id=_PROFILE,
        vector_store=_SpyStore(stack.vector),
        graph_store=stack.graph,
        embedder=stack.embed,
    )

    assert len(captured) == 1
    assert captured[0].min_decay == config.min_decay
    assert captured[0].pin_min_decay == config.rescue_min_decay
    # behavioral: the faded non-pin is gone while both legitimate rows survive
    by_id = {c.id: c for c in _chunk_candidates(result)}
    assert set(by_id) == {"aged", "healthy"}
    assert by_id["aged"].rescued is True
    assert by_id["healthy"].rescued is False


def test_rescue_band_requires_the_cue_minimum(stack) -> None:
    """Below the main floor a pin must clear the cue-match threshold: a partial
    entity overlap (one of two query entities stored) scores β_entity = 0.3 and
    is gated by a 0.4 minimum, admitted at 0.2."""
    partial_overlap = 0.6 * (1 / 2)  # beta-internal entity component, 1-of-2 query entities
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.4)
    _write(
        stack,
        _chunk("pin", "LanceDb loader", decay=0.3, entities=("LanceDb",), source=EXPLICIT_PIN_SOURCE),
    )
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb", "Cache")), config=config)
    assert [c.id for c in _chunk_candidates(result) if c.rescued] == []

    permissive = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=partial_overlap)
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb", "Cache")), config=permissive)
    assert [c.id for c in _chunk_candidates(result) if c.rescued] == ["pin"]


def test_below_rescue_floor_pin_stays_dead(stack) -> None:
    """The dead zone holds: below the rescue floor even a perfect-cue pin never
    enters the pool (it remains reachable only as index residue)."""
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.3)
    _write(
        stack,
        _chunk("deep", "LanceDb loader", decay=0.1, entities=("LanceDb",), source=EXPLICIT_PIN_SOURCE),
    )
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)), config=config)
    assert _chunk_candidates(result) == []


def test_rescued_candidate_never_ranks_above_a_normal_one(stack) -> None:
    """Enforced rank discipline (design/09 §3.5): a rescued candidate sorts
    after ALL normal candidates regardless of its fused score — being fished
    back must not let a weak trace displace decay-healthy memories."""
    from mnemoseed_local.retrieve.hybrid import _merge

    strong_rescued = Candidate(
        kind="chunk",
        id="rescued-high",
        source="vector",
        item=None,
        score=10.0,
        breakdown=ScoreBreakdown(
            semantic=1.0,
            cue_overlap=0.6,
            decay_weight=0.2,
            graph_centrality=0.0,
            cooccurrence=0.0,
            total=10.0,
        ),
        rescued=True,
    )
    modest_normal = Candidate(
        kind="chunk",
        id="normal-low",
        source="vector",
        item=None,
        score=1.0,
        breakdown=ScoreBreakdown(
            semantic=0.5,
            cue_overlap=0.6,
            decay_weight=0.9,
            graph_centrality=0.0,
            cooccurrence=0.0,
            total=1.0,
        ),
        rescued=False,
    )
    merged = _merge([strong_rescued], [modest_normal])

    assert [candidate.id for candidate in merged.candidates] == ["normal-low", "rescued-high"]


# ------------------------------------------------- expired-window tier (PRD-281)


def _rank_candidate(
    candidate_id: str,
    score: float,
    *,
    rescued: bool = False,
    expired_window: bool = False,
) -> Candidate:
    breakdown = ScoreBreakdown(
        semantic=score,
        cue_overlap=0.0,
        decay_weight=0.0,
        graph_centrality=0.0,
        cooccurrence=0.0,
        total=score,
    )
    return Candidate(
        kind="chunk",
        id=candidate_id,
        source="vector",
        item=None,
        score=score,
        breakdown=breakdown,
        rescued=rescued,
        expired_window=expired_window,
    )


def test_expired_window_ranks_after_all_fresh_candidates() -> None:
    """PRD-281 D04 tier: a candidate whose explicit expiry window has passed
    ranks behind EVERY candidate without an expired window, regardless of fused
    score (structural rank tier — not exclusion, not a score rewrite)."""
    expired_high = _rank_candidate("expired-high", score=10.0, expired_window=True)
    fresh_low = _rank_candidate("fresh-low", score=1.0)
    merged = _merge([expired_high], [fresh_low])
    assert [candidate.id for candidate in merged.candidates] == ["fresh-low", "expired-high"]


def test_rescued_pin_ranks_above_expired_window_candidate() -> None:
    """Revised rescue discipline (PRD-281 tier key freeze): rescued pins are
    presumed currently valid (owner flashbulbs), so an expired constraint must
    not rank above them — the expired tier precedes the rescue tier."""
    expired_high = _rank_candidate("expired-high", score=10.0, expired_window=True)
    rescued_low = _rank_candidate("rescued-low", score=1.0, rescued=True)
    merged = _merge([expired_high], [rescued_low])
    assert [candidate.id for candidate in merged.candidates] == ["rescued-low", "expired-high"]


def test_expired_rescued_ranks_last() -> None:
    """Full tier key pin (expired_window, rescued, -score, kind, id): only an
    expired-AND-rescued candidate trails the expired tier."""
    normal = _rank_candidate("normal", score=1.0)
    rescued = _rank_candidate("rescued", score=9.0, rescued=True)
    expired = _rank_candidate("expired", score=9.0, expired_window=True)
    expired_rescued = _rank_candidate("expired-rescued", score=9.0, rescued=True, expired_window=True)
    merged = _merge([expired_rescued, expired, rescued], [normal])
    assert [candidate.id for candidate in merged.candidates] == [
        "normal",
        "rescued",
        "expired",
        "expired-rescued",
    ]


def test_vector_track_flags_expired_window_from_chunk_text(stack) -> None:
    """The flag is set on the shared candidate-construction path from the chunk's
    verbatim text; without a reading clock it fails open (never fires)."""
    _write(stack, _chunk("c_exp", "use the shared ops runbook until 2026-09-08", entities=("Ops",)))
    _write(stack, _chunk("c_fresh", "the shared ops runbook lives in the wiki", entities=("Ops",)))

    result = _recall(stack, "ops runbook", _query_cues(("Ops",)), now=_NOW)
    by_id = {c.id: c for c in _chunk_candidates(result)}
    assert by_id["c_exp"].expired_window is True
    assert by_id["c_fresh"].expired_window is False
    assert _chunk_candidates(result)[-1].id == "c_exp"

    fail_open = _recall(stack, "ops runbook", _query_cues(("Ops",)))
    assert all(c.expired_window is False for c in _chunk_candidates(fail_open))


def test_expired_window_flag_ignores_ingested_at_and_decay(stack) -> None:
    """D04 age negative: the verdict reads only text + now — the same expiry
    marker at different ages and decays carries the same flag."""
    text = "use the shared ops runbook until 2026-09-08"
    _write(stack, _chunk("c_old", f"old copy. {text}", decay=0.9, ingested_at=1.0, entities=("Ops",)))
    _write(
        stack, _chunk("c_new", f"new copy. {text}", decay=0.5, ingested_at=_NOW - 86400, entities=("Ops",))
    )
    result = _recall(stack, "ops runbook", _query_cues(("Ops",)), now=_NOW)
    flags = {c.id: c.expired_window for c in _chunk_candidates(result)}
    assert flags["c_old"] is True
    assert flags["c_new"] is True


def test_active_surface_keeps_consolidated_and_decay_admission(stack) -> None:
    _write(
        stack,
        _chunk("c_merged", "LanceDb loader merged", decay=0.9, entities=("LanceDb",), consolidated=True),
    )
    _write(stack, _chunk("c_low", "LanceDb loader low", decay=0.02, entities=("LanceDb",)))
    _write(stack, _chunk("c_ok", "LanceDb loader ok", decay=0.9, entities=("LanceDb",)))
    active = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert {c.id for c in _chunk_candidates(active)} == {"c_ok"}
    explicit = _recall_explicit(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert {"c_ok", "c_merged", "c_low"} <= {c.id for c in _chunk_candidates(explicit)}


def test_explicit_surface_sequential_matches_concurrent(stack) -> None:
    _write(
        stack,
        _chunk("c_merged", "LanceDb loader", decay=0.02, entities=("LanceDb",), consolidated=True),
    )
    retriever = stack.retrievers.build(replace(HybridConfig(), min_similarity=-1e9))
    cues = _query_cues(("LanceDb",))
    concurrent = retriever.recall(
        "lancedb loader",
        cues,
        profile_id=_PROFILE,
        vector_store=stack.vector,
        graph_store=stack.graph,
        embedder=stack.embed,
        surface=RecallSurface.EXPLICIT,
    )
    sequential = retriever._recall_sequential(
        "lancedb loader",
        cues,
        profile_id=_PROFILE,
        vector_store=stack.vector,
        graph_store=stack.graph,
        embedder=stack.embed,
        surface=RecallSurface.EXPLICIT,
    )
    assert concurrent == sequential
    assert [c.id for c in _chunk_candidates(concurrent)] == ["c_merged"]


def test_explicit_surface_recalls_consolidated_originals(stack) -> None:
    """Consolidated originals stay recallable on the explicit surface: the
    merge marker is not an admission condition there."""
    _write(
        stack,
        _chunk("c_merged", "the LanceDb loader caches vectors", decay=0.9, entities=("LanceDb",)),
    )
    stack.vector.mark_consolidated(["c_merged"])
    _write(
        stack,
        _chunk("c_fresh", "the LanceDb loader caches vectors fresh", decay=0.9, entities=("LanceDb",)),
    )
    result = _recall_explicit(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _chunk_candidates(result)}
    assert {"c_merged", "c_fresh"} <= ids


def test_explicit_surface_serves_consolidated_chunk_and_graph_node_side_by_side(stack) -> None:
    """No cross-kind dedup on the explicit surface: the consolidated fact node
    and its verbatim original can both be served."""
    _write(
        stack,
        _chunk("c_digest", "prefers vim for edits", decay=0.9, entities=("LanceDb",)),
    )
    stack.vector.mark_consolidated(["c_digest"])
    stack.graph.upsert_node(_node("g_digest", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    result = _recall_explicit(stack, "prefers vim for edits", _query_cues(("LanceDb",)))
    ids = {c.id for c in result.candidates}
    assert {"g_digest", "c_digest"} <= ids


def test_explicit_surface_ranks_consolidated_and_plain_chunks_identically(stack) -> None:
    """``consolidated`` is not a ranking term or tie-break: identical-embedding
    pairs differing only in the merge marker keep the same breakdown and the
    stable (kind, id) order in both directions (plain lower id and consolidated
    lower id)."""
    for chunk_id, text in (
        ("chunk-a", "the LanceDb loader caches vectors alpha"),
        ("chunk-b", "the LanceDb loader caches vectors beta"),
        ("chunk-c", "the LanceDb loader caches vectors gamma"),
        ("chunk-d", "the LanceDb loader caches vectors delta"),
    ):
        _write_sharing_embedding(
            stack,
            _chunk(chunk_id, text, decay=0.9, entities=("LanceDb",)),
            "the LanceDb loader caches vectors",
        )
    stack.vector.mark_consolidated(["chunk-b", "chunk-c"])
    result = _recall_explicit(stack, "lancedb loader", _query_cues(("LanceDb",)))
    chunks = {c.id: c for c in _chunk_candidates(result)}
    assert all(chunks[chunk_id].breakdown == chunks["chunk-a"].breakdown for chunk_id in chunks)
    assert [c.id for c in _chunk_candidates(result)] == [
        "chunk-a",
        "chunk-b",
        "chunk-c",
        "chunk-d",
    ]


def test_vector_track_scopes_to_profile(stack) -> None:
    _write(stack, _chunk("alice_mem", "LanceDb loader", decay=0.9, entities=("LanceDb",)))
    _write(
        stack,
        _chunk("bob_mem", "LanceDb loader", decay=0.9, entities=("LanceDb",), profile="bob"),
    )
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _chunk_candidates(result)}
    assert "alice_mem" in ids
    assert "bob_mem" not in ids


def test_vector_track_caps_at_config_top_k(stack) -> None:
    for i in range(25):
        _write(
            stack,
            _chunk(f"cap-{i:02d}", f"LanceDb loader {i:02d}", decay=0.9, entities=("LanceDb",)),
        )
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert len(_chunk_candidates(result)) == HybridConfig().vector_top_k


# ------------------------------------------------------------ graph track


def test_graph_track_traverses_two_hops_with_decay_floor(stack) -> None:
    stack.graph.upsert_node(_node("lan", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    stack.graph.upsert_node(_node("mid", NodeType.EPISODE, ("cache",), decay=0.9))
    stack.graph.upsert_node(_node("deep", NodeType.HABIT, ("retrieval",), decay=0.9))
    stack.graph.upsert_node(_node("weak", NodeType.EPISODE, (), decay=0.3))
    _edge(stack, "lan", "mid")
    _edge(stack, "mid", "deep")
    _edge(stack, "mid", "weak")
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _graph_candidates(result)}
    assert {"lan", "mid", "deep"} <= ids
    assert "weak" not in ids


def test_graph_track_scopes_to_profile(stack) -> None:
    stack.graph.upsert_node(_node("a_lan", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    stack.graph.upsert_node(_node("b_lan", NodeType.PREFERENCE, ("LanceDb",), decay=0.9, profile="bob"))
    stack.graph.upsert_node(_node("b_guard", NodeType.EPISODE, (), decay=0.9, profile="bob"))
    _edge(stack, "b_lan", "b_guard", profile="bob")
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = {c.id for c in _graph_candidates(result)}
    assert "a_lan" in ids
    assert not {"b_lan", "b_guard"} & ids


def test_graph_track_empty_cue_entities_yields_no_candidates(stack) -> None:
    stack.graph.upsert_node(_node("lan", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    result = _recall(stack, "lancedb loader", _query_cues())
    assert result.graph_hits == 0
    assert _graph_candidates(result) == []


def test_unbackticked_id_query_seeds_matching_graph_node(stack) -> None:
    stack.graph.upsert_node(_node("PRD-387", NodeType.DECISION, ("PRD-387",), decay=0.9))
    text = "PRD-387 hookless surfaces"
    result = _recall(stack, text, extract_cues(text))
    assert "PRD-387" in {c.id for c in _graph_candidates(result)}


def test_graph_seeding_uses_extracted_entities(stack) -> None:
    stack.graph.upsert_node(_node("match", NodeType.DECISION, ("PRD-387",), decay=0.9))
    stack.graph.upsert_node(_node("other", NodeType.DECISION, ("OTHER-1",), decay=0.9))
    text = "PRD-387 hook-less capture remember"
    result = _recall(stack, text, extract_cues(text))
    ids = {c.id for c in _graph_candidates(result)}
    assert "match" in ids
    assert "other" not in ids


def test_graph_track_caps_at_config_top_k(stack) -> None:
    stack.graph.upsert_node(_node("hub", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    for i in range(24):
        stack.graph.upsert_node(_node(f"leaf-{i:02d}", NodeType.EPISODE, (), decay=0.9))
        _edge(stack, "hub", f"leaf-{i:02d}")
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert len(_graph_candidates(result)) == HybridConfig().graph_top_k


# ------------------------------------------------------------ fusion rerank


def test_merged_ranking_has_breakdown_per_candidate(stack) -> None:
    _write(stack, _chunk("c1", "the LanceDb loader", decay=0.9, host="cursor", entities=("LanceDb",)))
    stack.graph.upsert_node(_node("g1", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    stack.graph.upsert_node(_node("g2", NodeType.EPISODE, (), decay=0.9))
    _edge(stack, "g1", "g2")
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",), host="cursor"))
    candidates = result.candidates
    assert len(candidates) >= 3
    ranked = sorted(candidates, key=lambda c: (-c.score, c.kind, c.id))
    assert [c.id for c in candidates] == [c.id for c in ranked]
    for cand in candidates:
        assert cand.score == cand.breakdown.total
        assert isinstance(cand.breakdown, ScoreBreakdown)
    chunk_breakdown = next(c for c in candidates if c.kind == "chunk").breakdown
    assert chunk_breakdown.semantic > 0.0
    assert chunk_breakdown.graph_centrality == 0.0
    assert chunk_breakdown.cooccurrence == 0.0
    for cand in _graph_candidates(result):
        assert cand.breakdown.semantic == 0.0


def test_candidate_payload_and_kind(stack) -> None:
    _write(stack, _chunk("ck", "LanceDb loader", decay=0.9, entities=("LanceDb",)))
    stack.graph.upsert_node(_node("gn", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    for cand in _chunk_candidates(result):
        assert cand.source == "vector"
        assert isinstance(cand.item, ChunkStamp)
    for cand in _graph_candidates(result):
        assert cand.source == "graph"
        assert isinstance(cand.item, GraphNode)


def test_weights_reorder_union(stack) -> None:
    _write(stack, _chunk("the_chunk", "LanceDb retrieval loader", decay=0.9, entities=("LanceDb",)))
    stack.graph.upsert_node(_node("hub", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    stack.graph.upsert_node(_node("n1", NodeType.EPISODE, (), decay=0.5))
    stack.graph.upsert_node(_node("n2", NodeType.EPISODE, (), decay=0.5))
    _edge(stack, "hub", "n1")
    _edge(stack, "hub", "n2")
    decay_dominant = HybridConfig(
        weight_semantic=0.0,
        weight_cue_overlap=0.0,
        weight_decay=2.0,
        weight_centrality=2.0,
        centrality_saturation=2,
    )
    semantic_only = HybridConfig(
        weight_semantic=4.0,
        weight_cue_overlap=0.0,
        weight_decay=0.0,
        weight_centrality=0.0,
        centrality_saturation=2,
    )
    result_decay = _recall(stack, "lancedb retrieval loader", _query_cues(("LanceDb",)), decay_dominant)
    result_semantic = _recall(stack, "lancedb retrieval loader", _query_cues(("LanceDb",)), semantic_only)
    assert result_decay.candidates[0].kind == "graph"
    assert result_semantic.candidates[0].kind == "chunk"


def test_cooccurrence_term_not_in_use_flag(stack) -> None:
    _write(stack, _chunk("ck", "LanceDb loader", decay=0.9, entities=("LanceDb",)))
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert result.cooccurrence_term is False


# ------------------------------------------------------------ weak situational cues


def test_situational_context_match_raises_cue_overlap_bounded(stack) -> None:
    _write_sharing_embedding(
        stack,
        _chunk("c_none", "LanceDb loader config vim", decay=0.9, host="vim", entities=("LanceDb",)),
        "LanceDb loader config",
    )
    _write_sharing_embedding(
        stack,
        _chunk("c_match", "LanceDb loader config cursor", decay=0.9, host="cursor", entities=("LanceDb",)),
        "LanceDb loader config",
    )
    result = _recall(stack, "lancedb loader config", _query_cues(("LanceDb",), host="cursor"))
    match = next(c for c in _chunk_candidates(result) if c.id == "c_match")
    none = next(c for c in _chunk_candidates(result) if c.id == "c_none")
    delta = match.breakdown.cue_overlap - none.breakdown.cue_overlap
    assert delta > 0.0
    assert delta <= 0.2  # bounded, low-weight contribution
    assert result.candidates.index(match) < result.candidates.index(none)


def test_situational_context_never_hard_filters(stack) -> None:
    _write(stack, _chunk("c_only", "LanceDb loader", decay=0.9, host="vim", entities=("LanceDb",)))
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",), host="cursor"))
    assert any(c.id == "c_only" for c in _chunk_candidates(result))


def test_cue_overlap_blend_is_documented_shape(stack) -> None:
    _write(
        stack,
        _chunk("ck", "LanceDb loader", decay=0.9, host="cursor", entities=("LanceDb",), tools=("pytest",)),
    )
    result = _recall(
        stack,
        "lancedb loader",
        _query_cues(("LanceDb", "BgeM3"), host="cursor", tools=("pytest",)),
    )
    cand = next(c for c in _chunk_candidates(result) if c.id == "ck")
    # 0.6 * (1/2 entity) + 0.25 * (1/1 tool) + 0.15 * (1/1 host) == 0.7
    assert abs(cand.breakdown.cue_overlap - 0.7) < 1e-9


def test_tool_cue_overlap_activates_on_stored_tool_names(stack) -> None:
    """Option C repair: capture now fills chunk.cues.tools_used, so the stored
    side of the β_tool=0.25 overlap term is no longer always empty — a chunk
    carrying the queried tool name outranks an otherwise identical one."""
    _write_sharing_embedding(
        stack,
        _chunk("c_tool", "the LanceDb loader tool", decay=0.9, entities=("LanceDb",), tools=("bash",)),
        "the LanceDb loader",
    )
    _write_sharing_embedding(
        stack,
        _chunk("c_plain", "the LanceDb loader plain", decay=0.9, entities=("LanceDb",)),
        "the LanceDb loader",
    )
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",), tools=("bash",)))
    tool_chunk = next(c for c in _chunk_candidates(result) if c.id == "c_tool")
    plain_chunk = next(c for c in _chunk_candidates(result) if c.id == "c_plain")
    # 0.25 * (1/1 tool overlap) vs 0.25 * 0 for the tool-less chunk
    assert abs(tool_chunk.breakdown.cue_overlap - plain_chunk.breakdown.cue_overlap - 0.25) < 1e-9
    assert result.candidates.index(tool_chunk) < result.candidates.index(plain_chunk)


def test_tool_cue_overlap_fires_via_extract_cues_query_path(stack) -> None:
    """IMPORTANT-1 e2e: capture now filters stored tool names through
    _is_tool_name, so only query-matchable names persist. This walks the REAL
    query path — the tool name is extracted by extract_cues (not hand-built
    cues) — and proves the β_tool=0.25 overlap term fires on a matchable name
    (snake_case, backticked like a real query)."""
    _write_sharing_embedding(
        stack,
        _chunk("c_tool", "the LanceDb loader tool", decay=0.9, entities=("LanceDb",), tools=("run_tests",)),
        "the LanceDb loader",
    )
    _write_sharing_embedding(
        stack,
        _chunk("c_plain", "the LanceDb loader plain", decay=0.9, entities=("LanceDb",)),
        "the LanceDb loader",
    )
    query_text = "the `run_tests` loader for LanceDb"
    query = extract_cues(query_text)
    assert "run_tests" in query.cues.tools_used  # the real extractor sees the tool
    result = _recall(stack, query_text, query)
    tool_chunk = next(c for c in _chunk_candidates(result) if c.id == "c_tool")
    plain_chunk = next(c for c in _chunk_candidates(result) if c.id == "c_plain")
    # 0.25 * (1/1 tool overlap) vs 0.25 * 0 for the tool-less chunk
    assert abs(tool_chunk.breakdown.cue_overlap - plain_chunk.breakdown.cue_overlap - 0.25) < 1e-9
    assert result.candidates.index(tool_chunk) < result.candidates.index(plain_chunk)


def test_entity_overlap_is_casefolded(stack) -> None:
    # "BgeM3" stored vs "bgeM3" queried: the store prefilter passes via the
    # exact-cased "LanceDb", the overlap score folds case on both entities.
    _write(stack, _chunk("ck", "LanceDb loader", decay=0.9, entities=("LanceDb", "BgeM3")))
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb", "bgeM3")))
    cand = next(c for c in _chunk_candidates(result) if c.id == "ck")
    assert abs(cand.breakdown.cue_overlap - _CUE_ENTITY_WEIGHT) < 1e-9


# ------------------------------------------------------------ determinism


def test_identical_inputs_identical_output(stack) -> None:
    _write(stack, _chunk("c1", "LanceDb loader", decay=0.9, host="cursor", entities=("LanceDb",)))
    stack.graph.upsert_node(_node("g1", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    stack.graph.upsert_node(_node("g2", NodeType.EPISODE, (), decay=0.9))
    _edge(stack, "g1", "g2")
    cues = _query_cues(("LanceDb",), host="cursor")
    first = _recall(stack, "lancedb loader", cues)
    second = _recall(stack, "lancedb loader", cues)
    assert first == second
    assert [c.id for c in first.candidates] == [c.id for c in second.candidates]


def test_tie_break_by_stable_id(stack) -> None:
    _write_sharing_embedding(
        stack,
        _chunk("chunk-b", "LanceDb loader b", decay=0.9, entities=("LanceDb",)),
        "LanceDb loader",
    )
    _write_sharing_embedding(
        stack,
        _chunk("chunk-a", "LanceDb loader a", decay=0.9, entities=("LanceDb",)),
        "LanceDb loader",
    )
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    ids = [c.id for c in _chunk_candidates(result)]
    assert ids[0] == "chunk-a"
    assert ids[1] == "chunk-b"


# ------------------------------------------------------------ config surface


def test_default_config_documented_defaults() -> None:
    config = HybridConfig()
    assert config.vector_top_k == 24
    assert config.graph_top_k == 20
    assert config.min_decay == 0.4
    assert config.min_similarity == 0.45
    assert config.weight_semantic == 1.0
    assert config.weight_cue_overlap == 1.0
    assert config.weight_decay == 0.2
    assert config.weight_centrality == 0.5
    assert config.fusion_dense_weight == 0.5
    assert config.fusion_sparse_weight == 0.5
    assert config.centrality_saturation == 8


# ------------------------------------------------------------ similarity floor


def test_similarity_floor_drops_low_hits_and_counts_them(stack) -> None:
    _write(stack, _chunk("needle", "lancedb loader", entities=("LanceDb",)))
    for i in range(3):
        _write(stack, _chunk(f"noise-{i}", f"unrelated topic number {i}", entities=("LanceDb",)))
    result = _recall_at_floor(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert result.floor_dropped == 3
    assert result.vector_hits == 1
    assert [c.id for c in _chunk_candidates(result)] == ["needle"]


def test_empty_result_when_every_candidate_is_below_floor(stack) -> None:
    _write(stack, _chunk("noise-a", "unrelated topic number one", entities=("LanceDb",)))
    _write(stack, _chunk("noise-b", "unrelated topic number two", entities=("LanceDb",)))
    result = _recall_at_floor(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert result.candidates == []
    assert result.vector_hits == 0
    assert result.floor_dropped == 2


def test_needle_ranks_first_above_surviving_boilerplate(stack) -> None:
    _write(stack, _chunk("needle", "lancedb loader", entities=("LanceDb",)))
    _write(stack, _chunk("bp-a", "lancedb loader pipeline", entities=("LanceDb",)))
    _write(stack, _chunk("bp-b", "lancedb loader loader loader", entities=("LanceDb",)))
    _write(stack, _chunk("bp-c", "lancedb loader and more", entities=("LanceDb",)))
    result = _recall_at_floor(stack, "lancedb loader", _query_cues(("LanceDb",)))
    assert result.floor_dropped == 0
    assert [c.id for c in _chunk_candidates(result)][0] == "needle"


def test_rescued_pin_below_floor_is_still_admitted(stack) -> None:
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.3)
    _write(
        stack,
        _chunk(
            "pin", "unrelated topic number one", decay=0.3, entities=("LanceDb",), source=EXPLICIT_PIN_SOURCE
        ),
    )
    query_embedding = stack.embed.embed("lancedb loader")
    raw_hits = stack.vector.search(
        query_embedding.dense, query_embedding.sparse, ChunkFilter(profile_id=_PROFILE), 20
    )
    pin_hit = next(hit for hit in raw_hits if hit.chunk.chunk_id == "pin")
    assert pin_hit.similarity < config.min_similarity

    result = _recall_at_floor(stack, "lancedb loader", _query_cues(("LanceDb",)), config)
    pins = [c for c in _chunk_candidates(result) if c.id == "pin"]
    assert len(pins) == 1
    assert pins[0].rescued is True
    assert result.floor_dropped == 0


# ------------------------------------------------------- lexical content term

_COUNTED_STORE_CALLS = frozenset({"search", "get_chunk", "list_chunks"})


class _CountingVectorStore:
    """Vector store proxy counting the read calls a recall issues."""

    def __init__(self, inner: LanceDbEmbeddedStore) -> None:
        self._inner = inner
        self.calls: dict[str, int] = {}

    def __getattr__(self, item: str) -> Any:
        attribute = getattr(self._inner, item)
        if item not in _COUNTED_STORE_CALLS or not callable(attribute):
            return attribute

        def counted(*args: object, **kwargs: object) -> object:
            self.calls[item] = self.calls.get(item, 0) + 1
            return attribute(*args, **kwargs)

        return counted


def test_lexical_content_defaults_are_zero() -> None:
    assert HybridConfig().weight_lexical_content == 0.0
    assert ScoreBreakdown(0, 0, 0, 0, 0, 0).lexical_content == 0.0


def test_score_breakdown_fixed_order_ends_with_lexical_content() -> None:
    assert [item.name for item in fields(ScoreBreakdown)] == [
        "semantic",
        "cue_overlap",
        "decay_weight",
        "graph_centrality",
        "cooccurrence",
        "total",
        "short_term_activation",
        "lexical_content",
    ]
    positional = ScoreBreakdown(1.0, 2.0, 3.0, 4.0, 5.0, 6.0)
    assert positional.short_term_activation == 0.0
    assert positional.lexical_content == 0.0


def test_zero_weight_is_byte_identical_and_runs_no_lexical_work(stack, monkeypatch) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9))
    _write(stack, _chunk("c_b", "other", decay=0.9))
    cues = _query_cues()
    default = _recall(stack, "lancedb loader", cues)
    explicit_zero = _recall(stack, "lancedb loader", cues, HybridConfig(weight_lexical_content=0.0))

    assert default == explicit_zero
    assert all(candidate.breakdown.lexical_content == 0.0 for candidate in default.candidates)

    def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("lexical scoring must not run without a weight or a query")

    monkeypatch.setattr(hybrid_module, "pool_lexical_content", boom)
    assert _recall(stack, "lancedb loader", cues) == default
    weighted = HybridConfig(weight_lexical_content=5.0)
    assert _merge([], [], config=weighted) == _merge([], [])


def test_positive_weight_scores_the_pool_documents(stack, monkeypatch) -> None:
    original = hybrid_module.pool_lexical_content
    calls: list[tuple[tuple[str, ...], str]] = []

    def spy(documents, query):
        calls.append((tuple(documents), query))
        return original(documents, query)

    monkeypatch.setattr(hybrid_module, "pool_lexical_content", spy)
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9))
    _write(stack, _chunk("c_b", "other", decay=0.9))

    _recall(stack, "lancedb loader", _query_cues(), HybridConfig(weight_lexical_content=5.0))

    assert len(calls) == 1
    documents, query = calls[0]
    assert sorted(documents) == ["lancedb loader", "other"]
    assert query == "lancedb loader"


def test_lexical_content_scores_pool_text_and_flips_order_by_weight(stack) -> None:
    _write(stack, _chunk("z_lex", "lancedb loader", decay=0.9))
    _write(stack, _chunk("a_plain", "other", decay=0.9))
    cues = _query_cues()
    weighted = _recall(stack, "lancedb loader", cues, HybridConfig(weight_lexical_content=5.0))
    by_id = {candidate.id: candidate for candidate in weighted.candidates}

    assert by_id["z_lex"].breakdown.lexical_content == pytest.approx(0.5495, abs=1e-4)
    assert by_id["a_plain"].breakdown.lexical_content == 0.0
    assert weighted.candidates[0].id == "z_lex"

    zero_weights = HybridConfig(
        weight_semantic=0.0,
        weight_cue_overlap=0.0,
        weight_decay=0.0,
        weight_centrality=0.0,
    )
    off = _recall(stack, "lancedb loader", cues, zero_weights)
    on = _recall(stack, "lancedb loader", cues, replace(zero_weights, weight_lexical_content=5.0))
    assert [c.id for c in off.candidates] == ["a_plain", "z_lex"]
    assert [c.id for c in on.candidates] == ["z_lex", "a_plain"]


def test_lexical_content_total_arithmetic_at_weight_five(stack) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9, host="cursor", entities=("LanceDb",)))
    result = _recall(
        stack,
        "lancedb loader",
        _query_cues(("LanceDb",), host="cursor"),
        HybridConfig(weight_lexical_content=5.0),
    )
    candidate = next(c for c in result.candidates if c.id == "c_a")
    breakdown = candidate.breakdown

    assert breakdown.lexical_content > 0.0
    assert breakdown.total == pytest.approx(
        1.0 * breakdown.semantic
        + 1.0 * breakdown.cue_overlap
        + 0.2 * breakdown.decay_weight
        + 0.5 * breakdown.graph_centrality
        + breakdown.short_term_activation
        + 5.0 * breakdown.lexical_content
    )
    assert candidate.score == breakdown.total


def test_lexical_content_document_frequencies_come_from_the_candidate_pool(stack) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9))
    _write(stack, _chunk("c_b", "other", decay=0.9))
    for i in range(3):
        _write(stack, _chunk(f"c_merged_{i}", "lancedb loader", decay=0.9, consolidated=True))
    result = _recall(stack, "lancedb loader", _query_cues(), HybridConfig(weight_lexical_content=5.0))
    by_id = {candidate.id: candidate for candidate in _chunk_candidates(result)}

    assert set(by_id) == {"c_a", "c_b"}
    assert by_id["c_a"].breakdown.lexical_content == pytest.approx(0.5495, abs=1e-4)
    assert by_id["c_b"].breakdown.lexical_content == 0.0


def test_lexical_content_excludes_graph_candidates_from_the_pool(stack) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_b", "other", decay=0.9, entities=("LanceDb",)))
    stack.graph.upsert_node(_node("g1", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    stack.graph.upsert_node(_node("g2", NodeType.EPISODE, (), decay=0.9))
    _edge(stack, "g1", "g2")
    result = _recall(
        stack,
        "lancedb loader",
        _query_cues(("LanceDb",)),
        HybridConfig(weight_lexical_content=5.0),
    )
    graph = _graph_candidates(result)
    chunk = next(c for c in _chunk_candidates(result) if c.id == "c_a")

    assert graph
    assert all(candidate.breakdown.lexical_content == 0.0 for candidate in graph)
    assert chunk.breakdown.lexical_content == pytest.approx(0.5495, abs=1e-4)


def test_merge_without_query_text_leaves_the_term_zero(stack) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9))
    config = replace(HybridConfig(weight_lexical_content=5.0), min_similarity=-1e9)
    retriever = stack.retrievers.build(config)
    vector_candidates, floor_dropped = retriever._vector_track(
        "lancedb loader", _query_cues().cues, _PROFILE, stack.vector, stack.embed, config
    )

    merged = _merge(vector_candidates, [], config=config, floor_dropped=floor_dropped)

    assert merged.candidates
    assert all(candidate.breakdown.lexical_content == 0.0 for candidate in merged.candidates)
    assert [candidate.score for candidate in merged.candidates] == [
        candidate.breakdown.total for candidate in merged.candidates
    ]


def test_lexical_content_leaves_admission_unchanged(stack) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_b", "other", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_low", "lancedb loader", decay=0.02, entities=("LanceDb",)))
    _write(
        stack,
        _chunk("c_merged", "lancedb loader", decay=0.9, entities=("LanceDb",), consolidated=True),
    )
    stack.graph.upsert_node(_node("g1", NodeType.PREFERENCE, ("LanceDb",), decay=0.9))
    cues = _query_cues(("LanceDb",))
    off = _recall(stack, "lancedb loader", cues)
    on = _recall(stack, "lancedb loader", cues, HybridConfig(weight_lexical_content=5.0))
    ids_on = {candidate.id for candidate in on.candidates}

    assert sorted(candidate.id for candidate in off.candidates) == sorted(ids_on)
    assert len(on.candidates) == len(off.candidates)
    assert (on.vector_hits, on.graph_hits, on.floor_dropped) == (
        off.vector_hits,
        off.graph_hits,
        off.floor_dropped,
    )
    assert "c_low" not in ids_on
    assert "c_merged" not in ids_on


def test_lexical_content_never_outranks_the_rescue_tier(stack) -> None:
    config = HybridConfig(rescue_min_decay=0.25, rescue_cue_min=0.3, weight_lexical_content=5.0)
    _write(stack, _chunk("c_normal", "unrelated topic", decay=0.9, entities=("LanceDb",)))
    _write(
        stack,
        _chunk("c_rescued", "lancedb loader", decay=0.3, entities=("LanceDb",), source=EXPLICIT_PIN_SOURCE),
    )
    result = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)), config)
    ids = [candidate.id for candidate in _chunk_candidates(result)]
    rescued = next(c for c in result.candidates if c.id == "c_rescued")
    normal = next(c for c in result.candidates if c.id == "c_normal")

    assert ids == ["c_normal", "c_rescued"]
    assert rescued.rescued is True
    assert rescued.breakdown.lexical_content > normal.breakdown.lexical_content
    assert rescued.score > normal.score


def test_lexical_content_keeps_determinism_and_the_id_tie_break(stack) -> None:
    for chunk_id, text in (
        ("c-b", "lancedb loader"),
        ("c-a", "loader lancedb"),
        ("c-c", "lancedb_loader"),
    ):
        _write_sharing_embedding(stack, _chunk(chunk_id, text, decay=0.9), "lancedb loader")
    config = HybridConfig(weight_lexical_content=5.0)
    first = _recall(stack, "lancedb loader", _query_cues(), config)
    repeat = _recall(stack, "lancedb loader", _query_cues(), config)

    assert first == repeat
    assert [candidate.id for candidate in _chunk_candidates(first)] == ["c-a", "c-b", "c-c"]
    assert first.candidates[0].breakdown.lexical_content > 0.0


def test_lexical_content_adds_no_storage_read(stack) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_b", "other", decay=0.9, entities=("LanceDb",)))
    cues = _query_cues(("LanceDb",))
    counts: dict[float, dict[str, int]] = {}
    for weight in (0.0, 5.0):
        spy = _CountingVectorStore(stack.vector)
        retriever = stack.retrievers.build(
            replace(HybridConfig(weight_lexical_content=weight), min_similarity=-1e9)
        )
        retriever.recall(
            "lancedb loader",
            cues,
            profile_id=_PROFILE,
            vector_store=spy,
            graph_store=stack.graph,
            embedder=stack.embed,
        )
        counts[weight] = dict(spy.calls)

    assert counts[0.0] == counts[5.0]
    assert counts[0.0] == {"search": 1}


def test_lexical_content_pool_skips_chunk_candidates_without_text(stack) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9))
    config = replace(HybridConfig(weight_lexical_content=5.0), min_similarity=-1e9)
    retriever = stack.retrievers.build(config)
    vector_candidates, floor_dropped = retriever._vector_track(
        "lancedb loader", _query_cues().cues, _PROFILE, stack.vector, stack.embed, config
    )
    ghost_breakdown = _breakdown(
        semantic=0.0,
        cue_overlap=0.0,
        decay_weight=0.0,
        graph_centrality=0.0,
        config=config,
    )
    textless = [
        Candidate("chunk", "ghost-none", "vector", None, 0.0, ghost_breakdown),
        Candidate(
            "chunk", "ghost-node", "vector", _node("ghost", NodeType.PREFERENCE, ()), 0.0, ghost_breakdown
        ),
        Candidate(
            "chunk",
            "ghost-int",
            "vector",
            SimpleNamespace(text=42),
            0.0,
            ghost_breakdown,
        ),
    ]

    merged = _merge(
        [*vector_candidates, *textless],
        [],
        config=config,
        floor_dropped=floor_dropped,
        query_text="lancedb loader",
    )
    by_id = {candidate.id: candidate for candidate in merged.candidates}
    expected = pool_lexical_content(["lancedb loader"], "lancedb loader")[0]

    assert by_id["c_a"].breakdown.lexical_content == pytest.approx(expected)
    for ghost in ("ghost-none", "ghost-node", "ghost-int"):
        assert by_id[ghost].breakdown.lexical_content == 0.0


def test_activation_composes_with_the_lexical_content_pass(stack) -> None:
    _write(stack, _chunk("c_a", "lancedb loader", decay=0.9, entities=("LanceDb",)))
    _write(stack, _chunk("c_b", "other", decay=0.9, entities=("LanceDb",)))
    config = replace(HybridConfig(weight_lexical_content=5.0), min_similarity=-1e9)
    retriever = stack.retrievers.build(config)
    activation = ShortTermActivation(
        enabled=True,
        half_life=10.0,
        boost_value=2.0,
        capacity=8,
        clock=lambda: 100.0,
    )
    activation.refresh("chunk:c_a", profile_id=_PROFILE, session_id="s1", now=100.0)
    cues = _query_cues(("LanceDb",))

    def recall(snapshot: ActivationSnapshot | None) -> HybridRecall:
        return retriever.recall(
            "lancedb loader",
            cues,
            profile_id=_PROFILE,
            vector_store=stack.vector,
            graph_store=stack.graph,
            embedder=stack.embed,
            activation_snapshot=snapshot,
            session_id="s1",
            now=100.0,
        )

    off = next(candidate for candidate in recall(None).candidates if candidate.id == "c_a")
    on = next(candidate for candidate in recall(activation.snapshot()).candidates if candidate.id == "c_a")

    assert off.breakdown.lexical_content > 0.0
    assert on.breakdown.lexical_content == off.breakdown.lexical_content
    assert on.selection_score == off.score
    assert on.breakdown.short_term_activation == pytest.approx(off.score * 2.0)
    assert on.breakdown.total == pytest.approx(off.score + on.breakdown.short_term_activation)
    assert on.score == on.breakdown.total

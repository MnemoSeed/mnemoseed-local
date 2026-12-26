"""Gate-aware classification and relaxed windows on the legacy coverage funnel."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from mnemoseed_local.dream.delta import estimate_tokens
from mnemoseed_local.eval import recall_coverage as coverage
from mnemoseed_local.eval.corpus_baseline import Probe
from mnemoseed_local.eval.realcorpus_recall import neutral_app
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.retrieve.assemble import AssembleConfig
from mnemoseed_local.retrieve.hybrid import HybridConfig, HybridRetriever
from mnemoseed_local.schema.stamp import (
    EXPLICIT_PIN_SOURCE,
    ChunkStamp,
    CognitiveTier,
    Cues,
    Provenance,
    is_explicit_pin,
)
from mnemoseed_local.storage.ports import ChunkFilter, DynamicRank


def _chunk(
    chunk_id: str = "c1",
    *,
    decay: float = 1.0,
    consolidated: bool = False,
    pin: bool = False,
    text: str = "alpha beta gamma",
    entities: tuple[str, ...] = (),
    profile_id: str = "default",
) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=profile_id,
        text=text,
        cognitive_tier=CognitiveTier.TIER_2,
        model_id="test-model",
        cues=Cues(entities=list(entities)),
        provenance=Provenance(
            asserted_by="user",
            source=EXPLICIT_PIN_SOURCE if pin else "session",
            asserted_at=0.0,
            history=[],
        ),
        decay_weight=decay,
        consolidated=consolidated,
        ingested_at=0.0,
    )


class _Embedding:
    dense = (0.1, 0.2)
    sparse = None


class _Embed:
    def embed(self, _query: str) -> _Embedding:
        return _Embedding()


class _GateVectorStore:
    """A store that honours the admission and decay bands of the filter it gets."""

    def __init__(
        self,
        chunks: tuple[Any, ...] = (),
        *,
        similarity: float = 0.8,
        events: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self.chunks = {chunk.chunk_id: chunk for chunk in chunks if hasattr(chunk, "chunk_id")}
        self._pending = list(chunks)
        self.similarity = similarity
        self.events = events if events is not None else []

    def get_chunk(self, chunk_id: str) -> Any:
        self.events.append(("get_chunk", chunk_id))
        if chunk_id in self.chunks:
            return self.chunks[chunk_id]
        for chunk in self._pending:
            if getattr(chunk, "chunk_id", None) == chunk_id:
                return chunk
        return None

    def search(self, _dense: Any, _sparse: Any, chunk_filter: ChunkFilter, top_k: int) -> list[Any]:
        self.events.append(("search", chunk_filter, top_k))
        rank = DynamicRank.from_filter(chunk_filter)
        hits: list[Any] = []
        for chunk in self.chunks.values():
            if chunk_filter.consolidated is not None and chunk.consolidated != chunk_filter.consolidated:
                continue
            if not rank.admits(chunk.decay_weight, explicit_pin=is_explicit_pin(chunk.provenance.source)):
                continue
            hits.append(SimpleNamespace(chunk=chunk, similarity=self.similarity))
        return hits[:top_k]


class _CueExtractor:
    def __init__(self, cues: Cues) -> None:
        self._cues = cues

    def extract(self, _query: str, **_kwargs: Any) -> Any:
        return SimpleNamespace(cues=self._cues)


class _GateMemory:
    def __init__(
        self,
        *,
        hybrid: HybridConfig,
        assemble: AssembleConfig | None = None,
        cues: Cues | None = None,
    ) -> None:
        self.retriever = SimpleNamespace(config=hybrid, explicit_filter=HybridRetriever.explicit_filter)
        self._assembler = SimpleNamespace(config=assemble or AssembleConfig())
        self._cues = _CueExtractor(cues or Cues())
        self.flushes: list[float] = []

    def _flush_reinforcement(self, timeout: float = 15.0) -> bool:
        self.flushes.append(timeout)
        return True


class _Response:
    status_code = 200
    text = ""

    def __init__(self, memory: dict[str, Any]) -> None:
        self._memory = memory

    def json(self) -> dict[str, Any]:
        return {"memory": self._memory}


class _Client:
    def __init__(self, memory: dict[str, Any], events: list[tuple[Any, ...]]) -> None:
        self._memory = memory
        self._events = events
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, path: str, json: dict[str, Any]) -> _Response:
        self.calls.append((path, json))
        self._events.append(("recall", json["query"]))
        return _Response(self._memory)


def _wire_memory(entries: list[str], *, dropped_count: int = 0) -> dict[str, Any]:
    return {
        "entries": [{"kind": "chunk", "id": chunk_id, "score": 0.7, "text": "text"} for chunk_id in entries],
        "dropped_count": dropped_count,
        "budget_tokens": 800,
        "tokens_used": 100,
        "coverage": {
            "pool_size": 12,
            "vector_hits": 20,
            "graph_hits": 0,
            "floor_dropped": 0,
            "dedup_collapsed": 0,
        },
    }


def _probe(source_chunk_id: str = "c1") -> Probe:
    return Probe(
        probe_id="p1",
        family="paraphrase",
        source_chunk_id=source_chunk_id,
        query="q",
        host_band="h",
        recency_band="recent",
        source_excerpt="excerpt",
        content_token_hits=0,
    )


def _rig(
    *chunks: Any,
    hybrid: HybridConfig | None = None,
    assemble: AssembleConfig | None = None,
    cues: Cues | None = None,
    wire: dict[str, Any] | None = None,
    similarity: float = 0.8,
) -> SimpleNamespace:
    events: list[tuple[Any, ...]] = []
    vector = _GateVectorStore(chunks, similarity=similarity, events=events)
    memory = _GateMemory(hybrid=hybrid or HybridConfig(), assemble=assemble, cues=cues)
    client = _Client(wire or _wire_memory([]), events)
    return SimpleNamespace(
        client=client,
        state=SimpleNamespace(memory=memory, stores=SimpleNamespace(vector=vector, embed=_Embed())),
        events=events,
        vector=vector,
    )


def test_funnel_reads_live_target_facts_before_recall_and_records_them_without_gating() -> None:
    hybrid = HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2)
    rig = _rig(_chunk(decay=0.05, text="alpha beta gamma delta"), hybrid=hybrid)
    result = coverage._funnel(rig, _probe("c1"), coverage._SettleLog())

    assert rig.events[0] == ("get_chunk", "c1")
    assert rig.events[1] == ("recall", "q")
    assert result.target_decay_weight == pytest.approx(0.05)
    assert result.target_consolidated is False
    assert result.target_explicit_pin is False
    assert result.target_tokens == estimate_tokens("alpha beta gamma delta")
    assert result.consolidated_gated is False
    assert result.decay_gated is False
    assert result.gate_detail is None
    assert result.present_at_window is True
    assert result.relaxed_present_at_window is True
    assert result.relaxed_first_depth == "k"
    assert result.relaxed_depths[0].member_similarity == pytest.approx(0.8)
    assert result.fate == "BUDGET_KILLED"


def test_funnel_records_consolidated_facts_without_gating_on_explicit_filter() -> None:
    hybrid = HybridConfig()
    rig = _rig(_chunk(consolidated=True), hybrid=hybrid)
    result = coverage._funnel(rig, _probe("c1"), coverage._SettleLog())

    assert result.target_consolidated is True
    assert result.consolidated_gated is False
    assert result.decay_gated is False
    assert result.gate_detail is None
    assert result.present_at_window is True
    assert result.relaxed_present_at_window is True


def test_funnel_records_both_facts_without_gating_on_explicit_filter() -> None:
    hybrid = HybridConfig()
    rig = _rig(_chunk(decay=0.05, consolidated=True), hybrid=hybrid)
    result = coverage._funnel(rig, _probe("c1"), coverage._SettleLog())

    assert result.consolidated_gated is False
    assert result.decay_gated is False
    assert result.gate_detail is None
    assert result.target_decay_weight == pytest.approx(0.05)
    assert result.target_consolidated is True
    assert result.present_at_window is True


def test_funnel_pin_rescue_band_is_vacuous_on_explicit_filter() -> None:
    hybrid = HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2)
    rig = _rig(_chunk(decay=0.2, pin=True, entities=()), hybrid=hybrid)
    result = coverage._funnel(rig, _probe("c1"), coverage._SettleLog())

    assert result.target_explicit_pin is True
    assert result.decay_gated is False
    assert result.gate_detail is None
    assert result.present_at_window is True


def test_funnel_product_and_relaxed_window_filters_match_on_explicit_filter() -> None:
    hybrid = HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2, vector_top_k=20)
    rig = _rig(_chunk(decay=0.05), hybrid=hybrid)
    coverage._funnel(rig, _probe("c1"), coverage._SettleLog())

    product = ChunkFilter(profile_id="default", consolidated=None)
    relaxed = ChunkFilter(profile_id="default")
    searches = [event for event in rig.events if event[0] == "search"]
    assert [event[1] for event in searches] == [product] * 3 + [relaxed] * 3
    assert [event[2] for event in searches] == [20, 40, 80, 20, 40, 80]


def test_funnel_uses_live_retriever_config_not_defaults() -> None:
    live = HybridConfig(min_decay=0.1, rescue_min_decay=0.05, rescue_cue_min=0.2, vector_top_k=7)
    rig = _rig(_chunk(decay=0.2), hybrid=live)
    result = coverage._funnel(rig, _probe("c1"), coverage._SettleLog())

    assert result.target_decay_weight == pytest.approx(0.2)
    assert result.decay_gated is False
    assert result.gate_detail is None
    assert result.present_at_window is True
    assert result.window == 7
    product = ChunkFilter(profile_id="default", consolidated=None)
    searches = [event for event in rig.events if event[0] == "search"]
    assert [event[1] for event in searches][:3] == [product] * 3
    assert [event[2] for event in searches][:3] == [7, 14, 28]


def test_funnel_uses_live_assembler_top_k() -> None:
    hybrid = HybridConfig()
    rig = _rig(_chunk(), hybrid=hybrid, assemble=AssembleConfig(top_k=5))
    result = coverage._funnel(rig, _probe("c1"), coverage._SettleLog())
    assert result.top_k == 5


def test_funnel_refuses_a_rig_without_live_retriever_config() -> None:
    rig = _rig(_chunk(), hybrid=HybridConfig())
    rig.state.memory.retriever = SimpleNamespace()
    with pytest.raises(InvalidRun, match="retriever"):
        coverage._funnel(rig, _probe("c1"), coverage._SettleLog())


def test_funnel_refuses_a_rig_without_live_retriever_explicit_filter() -> None:
    rig = _rig(_chunk(), hybrid=HybridConfig())
    rig.state.memory.retriever = SimpleNamespace(config=HybridConfig())
    with pytest.raises(InvalidRun, match="retriever"):
        coverage._funnel(rig, _probe("c1"), coverage._SettleLog())


def test_funnel_refuses_a_rig_without_live_assembler_config() -> None:
    rig = _rig(_chunk(), hybrid=HybridConfig())
    rig.state.memory._assembler = SimpleNamespace()
    with pytest.raises(InvalidRun, match="assembler"):
        coverage._funnel(rig, _probe("c1"), coverage._SettleLog())


def test_store_filter_delegates_to_the_shared_product_filter() -> None:
    calls: list[str] = []
    config = HybridConfig(min_decay=0.3, rescue_min_decay=0.1)

    def factory(profile_id: str) -> ChunkFilter:
        calls.append(profile_id)
        return HybridRetriever.explicit_filter(profile_id)

    retriever = SimpleNamespace(config=config, explicit_filter=factory)
    assert coverage._store_filter(retriever) == neutral_app._product_filter("default", retriever)
    assert coverage._store_filter(retriever) == ChunkFilter(profile_id="default", consolidated=None)
    assert calls and set(calls) == {"default"}


def test_funnel_refuses_a_verified_target_it_cannot_parse() -> None:
    broken = SimpleNamespace(chunk_id="c1")
    hybrid = HybridConfig()
    rig = _rig(broken, hybrid=hybrid, wire=_wire_memory(["c1"]))
    with pytest.raises(InvalidRun, match="unresolved target facts"):
        coverage._funnel(rig, _probe("c1"), coverage._SettleLog())


def test_funnel_unresolved_target_leaves_gate_fields_empty() -> None:
    hybrid = HybridConfig()
    rig = _rig(hybrid=hybrid)
    result = coverage._funnel(rig, _probe("c1"), coverage._SettleLog())
    assert result.target_decay_weight is None
    assert result.target_consolidated is None
    assert result.target_explicit_pin is None
    assert result.target_tokens is None
    assert result.consolidated_gated is False
    assert result.decay_gated is False
    assert result.gate_detail is None
    assert result.fate != "CONSOLIDATED_GATED"
    assert result.fate != "DECAY_GATED"


def _guarded_explicit_filter(profile_id: str) -> ChunkFilter:
    return ChunkFilter(profile_id=profile_id, min_decay=0.4, pin_min_decay=0.15, consolidated=False)


def test_family_metrics_records_gate_relaxed_recovery() -> None:
    """A guarded filter stub keeps the funnel's gate-reporting bookkeeping
    covered; the product explicit filter itself carries no bands."""
    hybrid = HybridConfig()
    gated_rig = _rig(_chunk(decay=0.05), hybrid=hybrid)
    gated_rig.state.memory.retriever = SimpleNamespace(
        config=hybrid, explicit_filter=_guarded_explicit_filter
    )
    gated = coverage._funnel(gated_rig, _probe("c1"), coverage._SettleLog())
    plain_rig = _rig(_chunk("c2"), hybrid=hybrid)
    plain = coverage._funnel(plain_rig, _probe("c2"), coverage._SettleLog())

    metrics = coverage._family_metrics("paraphrase", [gated, plain])
    assert metrics["fates"]["DECAY_GATED"] == 1
    gate_relaxed = metrics["gate_relaxed"]
    assert gate_relaxed["gated_probes"] == 1
    assert gate_relaxed["gated_in_relaxed_k"] == 1
    assert gate_relaxed["relaxed_depth_curve"]["k"]["present"] == 2
    assert gate_relaxed["relaxed_k_by_fate"]["DECAY_GATED"] == 1

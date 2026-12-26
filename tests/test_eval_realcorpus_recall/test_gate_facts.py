"""Gate facts and window diagnostics read through the neutral surface."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from mnemoseed_local.dream.delta import estimate_tokens
from mnemoseed_local.eval.realcorpus_recall import neutral_app
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.neutral_app import explain_view_from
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


class _VectorStore:
    def __init__(self, *chunks: ChunkStamp) -> None:
        self.chunks = {chunk.chunk_id: chunk for chunk in chunks}
        self.events: list[tuple[Any, ...]] = []

    def get_chunk(self, chunk_id: str) -> ChunkStamp | None:
        self.events.append(("get_chunk", chunk_id))
        return self.chunks.get(chunk_id)

    def search(
        self,
        _dense: Any,
        _sparse: Any,
        chunk_filter: ChunkFilter,
        top_k: int,
    ) -> list[Any]:
        self.events.append(("search", chunk_filter, top_k))
        rank = DynamicRank.from_filter(chunk_filter)
        hits: list[Any] = []
        for chunk in self.chunks.values():
            if chunk_filter.consolidated is not None and chunk.consolidated != chunk_filter.consolidated:
                continue
            if not rank.admits(chunk.decay_weight, explicit_pin=is_explicit_pin(chunk.provenance.source)):
                continue
            hits.append(SimpleNamespace(chunk=chunk, similarity=0.8))
        return hits[:top_k]


class _CueExtractor:
    def __init__(self, cues: Cues) -> None:
        self._cues = cues

    def extract(self, _query: str, **_kwargs: Any) -> Any:
        return SimpleNamespace(cues=self._cues)


class _Memory:
    def __init__(self, *, hybrid: HybridConfig, assemble: AssembleConfig, query_cues: Cues) -> None:
        self.retriever = SimpleNamespace(config=hybrid, explicit_filter=HybridRetriever.explicit_filter)
        self._assembler = SimpleNamespace(config=assemble)
        self._cues = _CueExtractor(query_cues)


def _explain(query: str = "q", profile_id: str = "default") -> Any:
    return SimpleNamespace(
        profile_id=profile_id,
        query=query,
        candidates=(),
        vector_hits=0,
        graph_hits=0,
        floor_dropped=0,
    )


def _view(
    *chunks: ChunkStamp,
    hybrid: HybridConfig | None = None,
    assemble: AssembleConfig | None = None,
    query_cues: Cues | None = None,
    family_ids: tuple[str, ...] = ("c1",),
    window_multiples: tuple[int, ...] = (1, 2, 4),
) -> tuple[Any, _VectorStore, _Memory]:
    vector = _VectorStore(*chunks)
    stores = SimpleNamespace(vector=vector, embed=_Embed())
    memory = _Memory(
        hybrid=hybrid or HybridConfig(),
        assemble=assemble or AssembleConfig(),
        query_cues=query_cues or Cues(entities=["alpha"]),
    )
    view = explain_view_from(
        _explain(),
        memory=memory,
        stores=stores,
        family_ids=family_ids,
        window_multiples=window_multiples,
    )
    return view, vector, memory


def test_explain_view_reads_gate_facts_from_live_target() -> None:
    chunk = _chunk(decay=0.05, text="alpha beta gamma delta")
    view, vector, _memory = _view(
        chunk,
        hybrid=HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2),
        assemble=AssembleConfig(top_k=5, budget_tokens=900),
    )
    assert vector.events[0] == ("get_chunk", "c1")
    assert view.target_decay_weight == 0.05
    assert view.target_consolidated is False
    assert view.target_explicit_pin is False
    assert view.target_tokens == estimate_tokens("alpha beta gamma delta")
    assert view.consolidated_gated is False
    assert view.decay_gated is False
    assert view.gate_detail is None
    assert view.top_k == 5
    assert view.budget_tokens == 900
    assert view.min_decay == 0.4
    assert view.rescue_min_decay == 0.15
    assert view.rescue_cue_min == 0.2


def test_gate_facts_use_live_retriever_config_not_defaults() -> None:
    live = HybridConfig(min_decay=0.1, rescue_min_decay=0.05, rescue_cue_min=0.2)
    view, _vector, _memory = _view(_chunk(decay=0.2), hybrid=live)
    assert view.min_decay == live.min_decay != HybridConfig().min_decay
    assert view.decay_gated is False
    assert view.gate_detail is None


def test_explicit_product_filter_does_not_gate_consolidated_target() -> None:
    view, _vector, _memory = _view(_chunk(consolidated=True))
    assert view.consolidated_gated is False
    assert view.decay_gated is False
    assert view.gate_detail is None
    assert view.target_consolidated is True


def test_explicit_product_filter_records_both_facts_without_gating() -> None:
    view, _vector, _memory = _view(_chunk(decay=0.05, consolidated=True))
    assert view.consolidated_gated is False
    assert view.decay_gated is False
    assert view.gate_detail is None
    assert view.target_consolidated is True
    assert view.target_decay_weight == 0.05


def test_pin_below_main_floor_is_not_gated_on_explicit_product_filter() -> None:
    view, _vector, _memory = _view(
        _chunk(decay=0.2, pin=True, entities=()),
        hybrid=HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2),
        query_cues=Cues(entities=["alpha"]),
    )
    assert view.target_explicit_pin is True
    assert view.decay_gated is False
    assert view.gate_detail is None


def test_pin_below_main_floor_with_sufficient_cue_is_not_gated() -> None:
    view, _vector, _memory = _view(
        _chunk(decay=0.2, pin=True, entities=("alpha",)),
        hybrid=HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2),
        query_cues=Cues(entities=["alpha"]),
    )
    assert view.decay_gated is False
    assert view.gate_detail is None


def test_pin_below_rescue_floor_is_not_gated_on_explicit_product_filter() -> None:
    view, _vector, _memory = _view(
        _chunk(decay=0.1, pin=True, entities=("alpha",)),
        hybrid=HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2),
        query_cues=Cues(entities=["alpha"]),
    )
    assert view.decay_gated is False
    assert view.gate_detail is None


def test_decay_gate_detail_keeps_band_semantics_for_guarded_filters() -> None:
    rank = DynamicRank(min_decay=0.4, pin_min_decay=0.15)
    hybrid = HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2)
    plain = _chunk(decay=0.05)
    pin = _chunk(decay=0.2, pin=True, entities=())
    pin_with_cue = _chunk(decay=0.2, pin=True, entities=("alpha",))
    cues = Cues(entities=["alpha"])
    assert (
        neutral_app._decay_gate_detail(
            rank, weight=0.05, explicit_pin=False, cues=cues, target=plain, hybrid=hybrid
        )
        == "decay_below_floor"
    )
    assert (
        neutral_app._decay_gate_detail(
            rank, weight=0.2, explicit_pin=True, cues=cues, target=pin, hybrid=hybrid
        )
        == "rescue_cue_below_min"
    )
    assert (
        neutral_app._decay_gate_detail(
            rank, weight=0.2, explicit_pin=True, cues=cues, target=pin_with_cue, hybrid=hybrid
        )
        is None
    )


def test_unresolved_target_leaves_target_facts_empty() -> None:
    view, _vector, _memory = _view(_chunk("other"), family_ids=("c1",))
    assert view.target_decay_weight is None
    assert view.target_consolidated is None
    assert view.target_explicit_pin is None
    assert view.target_tokens is None
    assert view.consolidated_gated is False
    assert view.decay_gated is False
    assert view.gate_detail is None


def test_malformed_target_stamp_raises_unresolved_invalid_run() -> None:
    vector = SimpleNamespace(get_chunk=lambda _chunk_id: SimpleNamespace(chunk_id="c1"))
    stores = SimpleNamespace(vector=vector, embed=_Embed())
    memory = _Memory(
        hybrid=HybridConfig(),
        assemble=AssembleConfig(),
        query_cues=Cues(entities=["alpha"]),
    )
    with pytest.raises(InvalidRun, match="unresolved target facts"):
        explain_view_from(_explain(), memory=memory, stores=stores, family_ids=("c1",))


def test_target_text_read_error_raises_unresolved_invalid_run() -> None:
    bad = _chunk()
    object.__setattr__(bad, "text", 42)
    with pytest.raises(InvalidRun, match="unresolved target facts"):
        _view(bad)


def test_internal_estimate_tokens_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(_text: str) -> int:
        raise ValueError("token estimate failed")

    monkeypatch.setattr(neutral_app, "estimate_tokens", explode)
    with pytest.raises(ValueError, match="token estimate failed"):
        _view(_chunk())


def test_internal_config_mapping_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(_profile_id: str, _retriever: Any) -> ChunkFilter:
        raise ValueError("filter config failed")

    monkeypatch.setattr(neutral_app, "_product_filter", explode)
    with pytest.raises(ValueError, match="filter config failed"):
        _view(_chunk())


def test_product_filter_uses_the_live_explicit_filter_factory() -> None:
    calls: list[str] = []

    def factory(profile_id: str) -> ChunkFilter:
        calls.append(profile_id)
        return HybridRetriever.explicit_filter(profile_id)

    hybrid = HybridConfig()
    memory = _Memory(hybrid=hybrid, assemble=AssembleConfig(), query_cues=Cues(entities=["alpha"]))
    memory.retriever = SimpleNamespace(config=hybrid, explicit_filter=factory)
    stores = SimpleNamespace(vector=_VectorStore(_chunk()), embed=_Embed())
    explain_view_from(_explain(), memory=memory, stores=stores, family_ids=("c1",))
    assert calls and set(calls) == {"default"}
    assert neutral_app._product_filter("default", memory.retriever) == HybridRetriever.explicit_filter(
        "default"
    )
    assert neutral_app._product_filter("default", memory.retriever) == ChunkFilter(
        profile_id="default", consolidated=None
    )


def test_product_filter_refuses_retriever_without_explicit_filter() -> None:
    with pytest.raises(InvalidRun, match="explicit filter"):
        neutral_app._product_filter("default", SimpleNamespace())
    with pytest.raises(InvalidRun, match="explicit filter"):
        neutral_app._product_filter("default", SimpleNamespace(explicit_filter=object()))


def test_explain_view_refuses_memory_retriever_without_explicit_filter() -> None:
    hybrid = HybridConfig()
    memory = _Memory(hybrid=hybrid, assemble=AssembleConfig(), query_cues=Cues(entities=["alpha"]))
    memory.retriever = SimpleNamespace(config=hybrid)
    stores = SimpleNamespace(vector=_VectorStore(_chunk()), embed=_Embed())
    with pytest.raises(InvalidRun, match="explicit filter"):
        explain_view_from(_explain(), memory=memory, stores=stores, family_ids=("c1",))


def test_relaxed_windows_match_product_window_on_explicit_filter() -> None:
    hybrid = HybridConfig(min_decay=0.4, rescue_min_decay=0.15, rescue_cue_min=0.2, vector_top_k=20)
    view, vector, _memory = _view(
        _chunk(decay=0.05),
        hybrid=hybrid,
        window_multiples=(1, 2, 4),
    )
    assert all(window.present is True for window in view.windows)
    assert [window.label for window in view.relaxed_windows] == ["k", "2k", "4k"]
    assert [window.depth for window in view.relaxed_windows] == [20, 40, 80]
    assert [window.depth for window in view.windows] == [20, 40, 80]
    assert all(window.present is True for window in view.relaxed_windows)
    assert all(window.member_similarity == 0.8 for window in view.relaxed_windows)
    assert view.decay_gated is False
    product_filter = ChunkFilter(profile_id="default", consolidated=None)
    relaxed_filter = ChunkFilter(profile_id="default")
    filters = [event[1] for event in vector.events if event[0] == "search"]
    assert filters == [product_filter] * 3 + [relaxed_filter] * 3
    depths = [event[2] for event in vector.events if event[0] == "search"]
    assert depths == [20, 40, 80, 20, 40, 80]

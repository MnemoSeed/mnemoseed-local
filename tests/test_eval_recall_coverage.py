"""Oracles for the recall-coverage funnel instrument.

Every test here reads the module's helpers over synthetic records: the fate
ladder, the ANN window derivation, the depth curve and its recovery, the
family/aggregate roll-ups, the score summary, the run-start contract, the
copy-state refusal, the staging record, and the measurement of one probe
through the funnel on a stub rig. No daemon, no corpus copy, no stored
artifact, no port.
"""

from __future__ import annotations

import inspect
import json
import os
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.eval import recall_coverage as coverage
from mnemoseed_local.eval.corpus_baseline import Probe
from mnemoseed_local.eval.corpus_latency_profile import _clean_boot_artifacts
from mnemoseed_local.eval.recall_coverage import (
    _DISCLOSURES,
    _FATES,
    _LOSS_FATES,
    DepthMeasurement,
    FunnelResult,
    _above_floor,
    _aggregate_metrics,
    _classify_fate,
    _copy_state_marker,
    _depth_curve,
    _depth_recovery,
    _family_metrics,
    _hit_rate,
    _instrument_contract,
    _percentage,
    _probe_window,
    _require_coverage_counters,
    _require_directory,
    _require_unwritten_copy,
    _score_summary,
    _settle_reinforcement,
    _staging_record,
    _window_checks,
)
from mnemoseed_local.retrieve.assemble import AssembleConfig
from mnemoseed_local.retrieve.hybrid import HybridConfig, HybridRetriever

_TOP_K = 8


def _depths(
    present: tuple[bool, bool, bool],
    *,
    window: int = 20,
    edge: float = 0.2,
) -> tuple[DepthMeasurement, ...]:
    measured = []
    for label, step, found in zip(("k", "2k", "4k"), (1, 2, 4), present, strict=True):
        measured.append(
            DepthMeasurement(
                label=label,
                depth=window * step,
                returned=window * step,
                present=found,
                edge_score=edge,
            )
        )
    return tuple(measured)


def _probe(**overrides: object) -> FunnelResult:
    depths = overrides.pop("depths", _depths((True, True, True)))
    first_depth = overrides.pop("first_depth", "k")
    defaults: dict[str, object] = {
        "probe_id": "p1",
        "family": "paraphrase",
        "source_chunk_id": "c1",
        "query": "q",
        "host_band": "host",
        "recency_band": "recent",
        "source_excerpt": "excerpt",
        "content_token_hits": 0,
        "window": 20,
        "wire_pool_size": 12,
        "depths": depths,
        "first_depth": first_depth,
        "source_score": 0.7,
        "floor": 0.45,
        "above_floor": True,
        "present_at_window": True,
        "fate": "SERVED",
        "reason": "served",
        "served_rank": 1,
        "served_ids": ("c1",),
        "served_count": 1,
        "served_entries": 1,
        "top_k": _TOP_K,
        "floor_dropped": 0,
        "dedup_collapsed": 0,
        "tokens_used": 100,
        "dropped_count": 0,
        "budget_tokens": 800,
        "settled": True,
        "coverage": {},
    }
    defaults.update(overrides)
    defaults.setdefault(
        "cap_full_at_end",
        cast(int, defaults["served_entries"]) >= cast(int, defaults["top_k"]),
    )
    return FunnelResult(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------- fate ladder


def test_fate_served_beats_every_other_evidence() -> None:
    fate, reason = _classify_fate(
        served_rank=3,
        present_at_window=False,
        above_floor=False,
        floor_dropped=4,
        dedup_collapsed=2,
        dropped_count=2,
        served_entries=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("SERVED", "served")


def test_fate_pool_miss_when_absent_from_operative_window() -> None:
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=False,
        above_floor=None,
        floor_dropped=0,
        dedup_collapsed=0,
        dropped_count=0,
        served_entries=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("POOL_MISS", "window")


def test_fate_floor_killed_requires_a_recorded_floor_rejection() -> None:
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=False,
        floor_dropped=3,
        dedup_collapsed=0,
        dropped_count=0,
        served_entries=_TOP_K - 1,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("FLOOR_KILLED", "similarity-floor")


def test_fate_below_floor_without_a_rejection_does_not_claim_the_floor() -> None:
    """A sub-floor source the hybrid admitted anyway (a rescued pin) never
    reached the floor term, so the ladder falls through to the gate."""
    fate, _reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=False,
        floor_dropped=0,
        dedup_collapsed=0,
        dropped_count=0,
        served_entries=_TOP_K - 1,
        top_k=_TOP_K,
    )
    assert fate == "BUDGET_KILLED"


def test_fate_dedup_collapsed_claims_the_collapse_only_when_the_gate_rejected_nothing() -> None:
    """``_dedup_exact`` runs before ``_select``, so a collapse with an empty
    gate rejection count is a collapse the source cannot have survived."""
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=1,
        dropped_count=0,
        served_entries=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("DEDUP_COLLAPSED", "exact-duplicate")


def test_fate_a_collapse_alongside_gate_rejections_falls_through_to_the_gate() -> None:
    """A per-query collapse count says nothing about which source it removed:
    when the gate also rejected something, the source may have died there."""
    fate, _reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=6,
        dropped_count=6,
        served_entries=_TOP_K - 2,
        top_k=_TOP_K,
    )
    assert fate == "BUDGET_KILLED"


def test_fate_rank_capped_stays_reachable_when_a_collapse_also_fired() -> None:
    """The end-of-gate count is read whenever the collapse cannot be the sole
    cause, so a query with both events still reports the cap bucket."""
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=5,
        dropped_count=7,
        served_entries=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("RANK_CAPPED", "top-k-cap-or-budget")


def test_fate_rank_capped_when_every_slot_is_taken() -> None:
    """The bucket is the end-of-gate slot state, so its reason names both terms
    the wire cannot separate."""
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=0,
        dropped_count=2,
        served_entries=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("RANK_CAPPED", "top-k-cap-or-budget")


def test_fate_a_full_end_count_does_not_pin_the_term_that_refused_the_source() -> None:
    """Counts only grow, so the budget can refuse a source and cheaper
    candidates can refill the cap afterwards: the bucket reports the state it
    can read (full slots at the end of the gate) and never claims the cap did
    the refusing."""
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=0,
        dropped_count=3,
        served_entries=_TOP_K + 1,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("RANK_CAPPED", "top-k-cap-or-budget")
    assert "cap" in reason and "budget" in reason


def test_fate_budget_killed_when_the_gate_had_a_free_slot() -> None:
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=0,
        dropped_count=1,
        served_entries=_TOP_K - 1,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("BUDGET_KILLED", "token-budget")


def test_fate_ladder_is_exactly_the_documented_order() -> None:
    assert _FATES == (
        "SERVED",
        "CONSOLIDATED_GATED",
        "DECAY_GATED",
        "POOL_MISS",
        "FLOOR_KILLED",
        "DEDUP_COLLAPSED",
        "RANK_CAPPED",
        "BUDGET_KILLED",
    )
    assert _LOSS_FATES == (
        "CONSOLIDATED_GATED",
        "DECAY_GATED",
        "POOL_MISS",
        "FLOOR_KILLED",
        "DEDUP_COLLAPSED",
        "RANK_CAPPED",
        "BUDGET_KILLED",
    )


def _gate_call(**gate: object) -> tuple[str, str]:
    arguments: dict[str, object] = {
        "served_rank": None,
        "present_at_window": False,
        "above_floor": None,
        "floor_dropped": 0,
        "dedup_collapsed": 0,
        "dropped_count": 0,
        "served_entries": _TOP_K - 1,
        "top_k": _TOP_K,
    }
    arguments.update(gate)
    return _classify_fate(**arguments)  # type: ignore[arg-type]


def test_fate_consolidated_gated_precedes_decay_and_window() -> None:
    assert _gate_call(consolidated_gated=True, decay_gated=False) == (
        "CONSOLIDATED_GATED",
        "consolidated-gated",
    )
    assert _gate_call(consolidated_gated=True, decay_gated=True) == (
        "CONSOLIDATED_GATED",
        "consolidated-gated",
    )


def test_fate_decay_gated_distinguishes_decay_and_rescue_cue_reasons() -> None:
    assert _gate_call(decay_gated=True, gate_detail="decay_below_floor") == (
        "DECAY_GATED",
        "decay-below-floor",
    )
    assert _gate_call(decay_gated=True, gate_detail="rescue_cue_below_min") == (
        "DECAY_GATED",
        "rescue-cue-below-min",
    )
    assert _gate_call(decay_gated=True) == ("DECAY_GATED", "decay-below-floor")


def test_fate_served_beats_gate_flags() -> None:
    assert _gate_call(served_rank=1, consolidated_gated=True, decay_gated=True) == ("SERVED", "served")


def test_family_metrics_gate_tie_follows_ladder_order() -> None:
    results = [
        _probe(probe_id="a", fate="DECAY_GATED", served_rank=None, reason="decay-below-floor"),
        _probe(probe_id="b", fate="CONSOLIDATED_GATED", served_rank=None, reason="consolidated-gated"),
    ]
    metrics = _family_metrics("exact", results)
    assert metrics["verdict"]["dominant_loss"] == "CONSOLIDATED_GATED"


def test_cap_full_at_end_reads_the_one_top_k_evidence_the_wire_carries() -> None:
    assert coverage._cap_full_at_end(_TOP_K, _TOP_K) is True
    assert coverage._cap_full_at_end(_TOP_K + 2, _TOP_K) is True
    assert coverage._cap_full_at_end(_TOP_K - 1, _TOP_K) is False
    assert coverage._cap_full_at_end(0, _TOP_K) is False


def test_above_floor_is_inclusive_at_the_floor() -> None:
    assert _above_floor(0.45, 0.45) is True
    assert _above_floor(0.451, 0.45) is True
    assert _above_floor(0.449, 0.45) is False
    assert _above_floor(None, 0.45) is None


# ---------------------------------------------------------------- window


def test_probe_window_comes_from_the_hybrid_vector_top_k() -> None:
    assert _probe_window(HybridConfig()) == 24
    assert _probe_window(HybridConfig()) >= 3 * _TOP_K
    assert _probe_window(HybridConfig(vector_top_k=7)) == 7
    assert _probe_window(HybridConfig(vector_top_k=7)) != _TOP_K


def test_window_checks_record_the_wire_pool_separately_and_enforce_the_bound() -> None:
    results = [
        _probe(
            probe_id="p1",
            served_rank=None,
            fate="POOL_MISS",
            source_score=None,
            above_floor=None,
            wire_pool_size=12,
            coverage={"pool_size": 12, "vector_hits": 20, "graph_hits": 0},
        ),
        _probe(
            probe_id="p2",
            wire_pool_size=34,
            coverage={"pool_size": 34, "vector_hits": 20, "graph_hits": 20},
        ),
    ]
    checks = _window_checks(results, HybridConfig())
    assert checks["vector_top_k"] == 24
    assert checks["graph_top_k"] == 20
    assert checks["probes_checked"] == 2
    assert checks["max_wire_pool_size"] == 34
    assert checks["wire_pool_within_bound"] is True


def test_window_checks_refuses_a_fused_pool_beyond_the_ann_bound() -> None:
    over = [
        _probe(
            probe_id="pool_over",
            wire_pool_size=45,
            coverage={"pool_size": 45, "vector_hits": 24, "graph_hits": 20},
        ),
    ]
    with pytest.raises(RuntimeError, match="fused pool of 45"):
        _window_checks(over, HybridConfig())


def test_window_checks_refuses_vector_hits_beyond_the_vector_window() -> None:
    over = [
        _probe(
            probe_id="vector_over",
            wire_pool_size=25,
            coverage={"pool_size": 25, "vector_hits": 25, "graph_hits": 0},
        ),
    ]
    with pytest.raises(RuntimeError, match="25 vector hits"):
        _window_checks(over, HybridConfig())


# ---------------------------------------------------------------- settle


class _StubMemory:
    """A memory service shaped like the daemon's: the queue is drained by the
    private flush alone."""

    def __init__(self, drained: bool = True) -> None:
        self.calls: list[float] = []
        self.drained = drained
        self.retriever = SimpleNamespace(
            config=HybridConfig(), explicit_filter=HybridRetriever.explicit_filter
        )
        self._assembler = SimpleNamespace(config=AssembleConfig())

    def _flush_reinforcement(self, timeout: float = 15.0) -> bool:
        self.calls.append(timeout)
        return self.drained


def _stub_state(memory: object, vector: object, embedder: object) -> SimpleNamespace:
    return SimpleNamespace(
        memory=memory,
        stores=SimpleNamespace(vector=vector, embed=embedder),
    )


def test_the_memory_service_defines_the_flush_the_instrument_calls() -> None:
    """The instrument reads the service by attribute and calls it synchronously
    with that keyword, so the real class has to carry that exact shape: a
    renamed keyword raises at the first probe and a coroutine answers with an
    unawaited object that every probe would read as settled."""
    flush = getattr(MemoryService, coverage._FLUSH_ATTRIBUTE, None)
    assert callable(flush)
    assert not inspect.iscoroutinefunction(flush)
    inspect.signature(flush).bind(None, timeout=15.0)


def test_settle_reinforcement_reports_the_flushers_answer() -> None:
    memory = _StubMemory(drained=True)
    rig = SimpleNamespace(state=_stub_state(memory, None, None))
    assert _settle_reinforcement(rig) is True
    assert memory.calls == [15.0]
    memory.drained = False
    assert _settle_reinforcement(rig, timeout=3.0) is False
    assert memory.calls == [15.0, 3.0]


def test_settle_reinforcement_refuses_a_coroutine_flush() -> None:
    """An unawaited coroutine object is truthy, so a coroutine flush would
    record every probe as settled while the queue is still moving."""

    class _AsyncMemory:
        async def _flush_reinforcement(self, timeout: float = 15.0) -> bool:  # noqa: ASYNC109
            return True

    rig = SimpleNamespace(state=SimpleNamespace(memory=_AsyncMemory()))
    with pytest.raises(RuntimeError, match="synchronous"):
        _settle_reinforcement(rig)


def test_settle_reinforcement_refuses_a_service_without_the_flush() -> None:
    rig = SimpleNamespace(state=SimpleNamespace(memory=object()))
    with pytest.raises(RuntimeError, match="reinforcement"):
        _settle_reinforcement(rig)


def test_require_settled_refuses_a_run_whose_drain_timed_out() -> None:
    """A timed-out drain leaves membership measured against a moving store, so
    the run is refused rather than reported with a footnote."""
    coverage._require_settled({"flushes": 3, "timeouts": 0, "final_settle": True})
    with pytest.raises(RuntimeError, match="timed out"):
        coverage._require_settled({"flushes": 3, "timeouts": 1, "final_settle": False})


def test_settle_log_counts_the_flushes_it_performed() -> None:
    memory = _StubMemory(drained=True)
    rig = SimpleNamespace(state=_stub_state(memory, None, None))
    log = coverage._SettleLog()
    assert log.settle(rig) is True
    memory.drained = False
    assert log.settle(rig) is False
    assert log.record()["flushes"] == 2
    assert log.record()["timeouts"] == 1
    assert log.record()["final_settle"] is False


# ---------------------------------------------------------------- funnel measurement


class _StubHit:
    def __init__(self, chunk_id: str, similarity: float) -> None:
        self.chunk = SimpleNamespace(chunk_id=chunk_id)
        self.similarity = similarity


class _StubVectorStore:
    """A vector store over a fixed ranked list, sliced to the asked width."""

    def __init__(self, chunk_ids: Sequence[str], similarity: float = 0.7) -> None:
        self._hits = [_StubHit(chunk_id, similarity) for chunk_id in chunk_ids]
        self.depths: list[int] = []

    def get_chunk(self, chunk_id: str) -> None:
        return None

    def search(self, dense: object, sparse: object, store_filter: object, depth: int) -> list[_StubHit]:
        self.depths.append(depth)
        return self._hits[:depth]


class _StubEmbedder:
    def embed(self, query: str) -> SimpleNamespace:
        return SimpleNamespace(dense=[0.1, 0.2], sparse=None)


class _StubResponse:
    def __init__(self, memory: dict[str, Any]) -> None:
        self.status_code = 200
        self.text = ""
        self._memory = memory

    def json(self) -> dict[str, Any]:
        return {"memory": self._memory}


class _StubClient:
    def __init__(self, memory: dict[str, Any]) -> None:
        self.memory = memory
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, path: str, json: dict[str, Any]) -> _StubResponse:
        self.calls.append((path, json))
        return _StubResponse(self.memory)


def _stub_rig(memory: dict[str, Any], chunk_ids: Sequence[str], service: _StubMemory) -> SimpleNamespace:
    return SimpleNamespace(
        client=_StubClient(memory),
        state=_stub_state(service, _StubVectorStore(chunk_ids), _StubEmbedder()),
    )


def _wire_entry(kind: str, ident: str, **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": kind,
        "id": ident,
        "score": 0.7,
        "truncated": False,
        "original_tokens": 10,
        "delivered_tokens": 10,
        "tokens": 10,
    }
    entry.update(overrides)
    return entry


def _wire_memory(
    chunk_ids: Sequence[str],
    *,
    graph_entries: Sequence[str] = (),
    coverage_payload: dict[str, Any] | None = None,
    dropped_count: int = 0,
) -> dict[str, Any]:
    entries = [_wire_entry("chunk", chunk_id) for chunk_id in chunk_ids]
    entries += [_wire_entry("graph", entry_id) for entry_id in graph_entries]
    return {
        "entries": entries,
        "dropped_count": dropped_count,
        "budget_tokens": 800,
        "tokens_used": 100,
        "coverage": coverage_payload
        or {
            "pool_size": 12,
            "vector_hits": 20,
            "graph_hits": 0,
            "floor_dropped": 0,
            "dedup_collapsed": 0,
        },
    }


def _source_probe(source_chunk_id: str) -> Probe:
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


def test_funnel_measures_one_probe_on_a_stub_rig() -> None:
    """The measurement path end to end: wire recall, the drain, three direct
    ANN searches on the query's own embedding, and the ladder over both."""
    rig = _stub_rig(_wire_memory(["c1", "c2"]), [f"c{index}" for index in range(1, 31)], _StubMemory())
    log = coverage._SettleLog()
    result = coverage._funnel(rig, _source_probe("c25"), log)

    assert rig.client.calls == [("/memory/recall", {"profile_id": "default", "query": "q"})]
    assert result.window == 24
    assert [measure.depth for measure in result.depths] == [24, 48, 96]
    assert [measure.present for measure in result.depths] == [False, True, True]
    assert result.first_depth == "2k"
    assert result.served_rank is None
    assert result.fate == "POOL_MISS"
    assert result.present_at_window is False
    assert result.source_score == pytest.approx(0.7, abs=0.001)
    assert result.settled is True
    assert rig.state.memory.calls == [15.0]
    assert log.record()["flushes"] == 1


def test_funnel_counts_every_slot_kind_against_the_top_k_cap() -> None:
    """Slots of every kind fill the assembler's top_k: a chunk-only count
    below the cap is the hit rate's business, not the ladder's."""
    rig = _stub_rig(
        _wire_memory(["c1", "c2"], graph_entries=[f"g{index}" for index in range(1, 7)], dropped_count=2),
        [f"c{index}" for index in range(1, 31)],
        _StubMemory(),
    )
    result = coverage._funnel(rig, _source_probe("c5"), coverage._SettleLog())
    assert result.served_count == 2
    assert result.served_entries == 8
    assert result.cap_full_at_end is True
    assert result.fate == "RANK_CAPPED"


def test_funnel_records_an_open_cap_at_the_end_of_the_gate() -> None:
    """A gate that left slots free cannot have refused the source at the cap,
    and the record says so instead of leaving the reader to infer it."""
    rig = _stub_rig(_wire_memory(["c1", "c2"]), [f"c{index}" for index in range(1, 31)], _StubMemory())
    result = coverage._funnel(rig, _source_probe("c5"), coverage._SettleLog())
    assert result.served_entries == 2
    assert result.cap_full_at_end is False
    assert result.fate == "BUDGET_KILLED"


def test_funnel_refuses_a_probe_without_a_source_chunk() -> None:
    rig = _stub_rig(_wire_memory([]), [], _StubMemory())
    log = coverage._SettleLog()
    with pytest.raises(RuntimeError, match="no source chunk"):
        coverage._funnel(rig, _source_probe(None), log)
    assert log.record()["flushes"] == 0


@pytest.mark.parametrize(
    "missing",
    ["pool_size", "vector_hits", "graph_hits", "floor_dropped", "dedup_collapsed"],
)
def test_require_coverage_counters_refuses_a_payload_missing_any_term(missing: str) -> None:
    payload = {
        "pool_size": 12,
        "vector_hits": 20,
        "graph_hits": 0,
        "floor_dropped": 0,
        "dedup_collapsed": 0,
    }
    payload.pop(missing)
    with pytest.raises(RuntimeError, match=rf"fate evidence \['{missing}'\]"):
        _require_coverage_counters(payload)


@pytest.mark.parametrize("missing", ["dropped_count", "tokens_used", "budget_tokens"])
def test_require_gate_counters_refuses_a_payload_missing_any_term(missing: str) -> None:
    payload: dict[str, Any] = {"dropped_count": 0, "tokens_used": 100, "budget_tokens": 800}
    payload.pop(missing)
    with pytest.raises(RuntimeError, match=rf"fate evidence \['{missing}'\]"):
        coverage._require_gate_counters(payload)


def test_funnel_refuses_a_wire_that_drops_a_gate_counter() -> None:
    """The gate counters are load-bearing: a wire without them must refuse
    rather than raise a bare KeyError."""
    memory = _wire_memory(["c1", "c2"])
    del memory["budget_tokens"]
    rig = _stub_rig(memory, [f"c{index}" for index in range(1, 31)], _StubMemory())
    with pytest.raises(RuntimeError, match="budget_tokens"):
        coverage._funnel(rig, _source_probe("c5"), coverage._SettleLog())


def test_funnel_surfaces_truncation_counts_for_a_truncated_hit() -> None:
    memory = _wire_memory(["c1", "c2"])
    memory["entries"][0] = _wire_entry(
        "chunk", "c1", truncated=True, original_tokens=2000, delivered_tokens=800, tokens=800
    )
    rig = _stub_rig(memory, [f"c{index}" for index in range(1, 31)], _StubMemory())
    result = coverage._funnel(rig, _source_probe("c1"), coverage._SettleLog())
    assert result.truncated_entries == 1
    assert result.truncated_ratio == pytest.approx(0.5)
    assert result.hit_truncated is True


def test_funnel_hit_truncated_is_false_when_the_hit_is_untruncated() -> None:
    memory = _wire_memory(["c1", "c2"])
    memory["entries"][1] = _wire_entry(
        "chunk", "c2", truncated=True, original_tokens=2000, delivered_tokens=800, tokens=800
    )
    rig = _stub_rig(memory, [f"c{index}" for index in range(1, 31)], _StubMemory())
    result = coverage._funnel(rig, _source_probe("c1"), coverage._SettleLog())
    assert result.truncated_entries == 1
    assert result.truncated_ratio == pytest.approx(0.5)
    assert result.hit_truncated is False


def test_funnel_reports_no_truncation_for_an_untruncated_wire() -> None:
    rig = _stub_rig(_wire_memory(["c1", "c2"]), [f"c{index}" for index in range(1, 31)], _StubMemory())
    result = coverage._funnel(rig, _source_probe("c1"), coverage._SettleLog())
    assert result.truncated_entries == 0
    assert result.truncated_ratio == 0.0
    assert result.hit_truncated is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("truncated", 0),
        ("truncated", "false"),
        ("truncated", None),
        ("original_tokens", -1),
        ("delivered_tokens", "10"),
        ("tokens", -1),
    ],
)
def test_funnel_refuses_malformed_truncation_field(field: str, value: Any) -> None:
    memory = _wire_memory(["c1"])
    memory["entries"][0][field] = value
    rig = _stub_rig(memory, [f"c{index}" for index in range(1, 31)], _StubMemory())
    with pytest.raises(RuntimeError, match="wire recall entries invalid"):
        coverage._funnel(rig, _source_probe("c1"), coverage._SettleLog())


def test_funnel_refuses_missing_truncation_field() -> None:
    memory = _wire_memory(["c1"])
    del memory["entries"][0]["delivered_tokens"]
    rig = _stub_rig(memory, [f"c{index}" for index in range(1, 31)], _StubMemory())
    with pytest.raises(RuntimeError, match="wire recall entries invalid"):
        coverage._funnel(rig, _source_probe("c1"), coverage._SettleLog())


@pytest.mark.parametrize(
    "fields",
    [
        {"truncated": True, "original_tokens": 10, "delivered_tokens": 10, "tokens": 10},
        {"truncated": False, "original_tokens": 10, "delivered_tokens": 9, "tokens": 9},
        {"truncated": False, "original_tokens": 10, "delivered_tokens": 10, "tokens": 9},
    ],
)
def test_funnel_refuses_inconsistent_truncation_fields(fields: dict[str, Any]) -> None:
    memory = _wire_memory(["c1"])
    memory["entries"][0].update(fields)
    rig = _stub_rig(memory, [f"c{index}" for index in range(1, 31)], _StubMemory())
    with pytest.raises(RuntimeError, match="wire recall entries invalid"):
        coverage._funnel(rig, _source_probe("c1"), coverage._SettleLog())


def test_funnel_refuses_a_malformed_truncation_entry_after_the_first() -> None:
    memory = _wire_memory(["c1", "c2"])
    memory["entries"][1]["truncated"] = 0
    rig = _stub_rig(memory, [f"c{index}" for index in range(1, 31)], _StubMemory())
    with pytest.raises(RuntimeError, match=r"wire recall entries invalid: entry 2: "):
        coverage._funnel(rig, _source_probe("c1"), coverage._SettleLog())


def test_funnel_truncation_ratio_counts_every_served_entry_kind() -> None:
    memory = _wire_memory(["c1"], graph_entries=["g1", "g2"])
    memory["entries"][0] = _wire_entry(
        "chunk", "c1", truncated=True, original_tokens=2000, delivered_tokens=800, tokens=800
    )
    rig = _stub_rig(memory, [f"c{index}" for index in range(1, 31)], _StubMemory())
    result = coverage._funnel(rig, _source_probe("c1"), coverage._SettleLog())
    assert result.served_count == 1
    assert result.served_entries == 3
    assert result.truncated_entries == 1
    assert result.truncated_ratio == pytest.approx(1 / 3)


# ---------------------------------------------------------------- depth curve


def test_depth_curve_counts_each_window() -> None:
    results = [
        _probe(probe_id="a", depths=_depths((True, True, True))),
        _probe(probe_id="b", depths=_depths((False, True, True)), first_depth="2k"),
        _probe(probe_id="c", depths=_depths((False, False, True)), first_depth="4k"),
    ]
    curve = _depth_curve(results)
    assert list(curve) == ["k", "2k", "4k"]
    assert [curve[label]["present"] for label in ("k", "2k", "4k")] == [1, 2, 3]
    assert curve["k"]["rate"] == pytest.approx(1 / 3)
    assert curve["4k"]["median_depth"] == pytest.approx(80.0)


def test_depth_curve_skips_short_depth_records() -> None:
    results = [_probe(probe_id="short", depths=_depths((True, False, False))[:1])]
    curve = _depth_curve(results)
    assert curve["k"]["present"] == 1
    assert curve["2k"]["median_depth"] is None
    assert curve["4k"]["rate"] is None


def test_depth_recovery_attributes_only_the_first_deeper_window() -> None:
    """A source recovered at both 2k and 4k is counted once, under 2k."""
    results = [
        _probe(probe_id="both", depths=_depths((False, True, True)), first_depth="2k"),
        _probe(probe_id="deep", depths=_depths((False, False, True)), first_depth="4k"),
        _probe(probe_id="none", depths=_depths((False, False, False)), first_depth=None),
        _probe(probe_id="at_k", depths=_depths((True, True, True))),
    ]
    assert _depth_recovery(results) == {"2k": 1, "4k": 1}


def test_depth_recovery_skips_short_depth_records() -> None:
    results = [_probe(probe_id="short", depths=_depths((False, False, False))[:1])]
    assert _depth_recovery(results) == {"2k": 0, "4k": 0}


# ---------------------------------------------------------------- family metrics


def test_hit_rate_is_one_definition_for_family_and_aggregate() -> None:
    results = [
        _probe(probe_id="a", served_rank=1, fate="SERVED"),
        _probe(probe_id="b", served_rank=_TOP_K, fate="SERVED"),
        _probe(probe_id="c", served_rank=None, fate="BUDGET_KILLED"),
    ]
    metrics = _family_metrics("paraphrase", results)
    assert metrics["served_in_window"] == 2
    assert metrics["hit_rate_at_8"] == _hit_rate(2, 3)
    assert metrics["hit_rate_at_8"] == pytest.approx(2 / 3)
    assert metrics["hit_rate_at_8"] == metrics["fate_rates"]["SERVED"]


def test_family_metrics_verdict_ranks_the_full_loss_ladder() -> None:
    results = [
        _probe(probe_id="a", fate="DEDUP_COLLAPSED", served_rank=None, reason="exact-duplicate"),
        _probe(probe_id="b", fate="DEDUP_COLLAPSED", served_rank=None, reason="exact-duplicate"),
        _probe(probe_id="c", fate="RANK_CAPPED", served_rank=None, reason="top-k-cap-or-budget"),
        _probe(probe_id="d", fate="SERVED", served_rank=2),
    ]
    metrics = _family_metrics("exact", results)
    assert metrics["fates"] == {
        "SERVED": 1,
        "CONSOLIDATED_GATED": 0,
        "DECAY_GATED": 0,
        "POOL_MISS": 0,
        "FLOOR_KILLED": 0,
        "DEDUP_COLLAPSED": 2,
        "RANK_CAPPED": 1,
        "BUDGET_KILLED": 0,
    }
    assert metrics["verdict"]["dominant_loss"] == "DEDUP_COLLAPSED"
    assert metrics["verdict"]["loss_counts"]["RANK_CAPPED"] == 1
    assert set(metrics["verdict"]["loss_counts"]) == set(_LOSS_FATES)


def test_family_metrics_is_null_safe_for_an_empty_family() -> None:
    metrics = _family_metrics("paraphrase", [])
    assert metrics["probes"] == 0
    assert metrics["hit_rate_at_8"] is None
    assert metrics["verdict"]["dominant_loss"] is None
    assert metrics["ann_depth_curve"]["k"]["rate"] is None
    assert metrics["truncated_entries"] == 0
    assert metrics["truncated_probes"] == 0
    assert metrics["truncated_ratio"] is None
    assert metrics["truncated_probe_ratio"] is None
    assert metrics["truncated_hits"] == 0


def test_family_metrics_and_aggregate_surface_truncation_counts() -> None:
    metrics = _family_metrics(
        "paraphrase",
        [
            _probe(
                probe_id="a",
                served_rank=1,
                served_entries=2,
                truncated_entries=1,
                truncated_ratio=0.5,
                hit_truncated=True,
            ),
            _probe(probe_id="b", served_rank=None, fate="BUDGET_KILLED", served_entries=2),
        ],
    )
    assert metrics["served_entries"] == 4
    assert metrics["truncated_entries"] == 1
    assert metrics["truncated_probes"] == 1
    assert metrics["truncated_ratio"] == pytest.approx(0.25)
    assert metrics["truncated_probe_ratio"] == pytest.approx(0.5)
    assert metrics["truncated_hits"] == 1
    exact = _family_metrics(
        "exact",
        [
            _probe(
                probe_id="e",
                family="exact",
                served_entries=3,
                truncated_entries=2,
                truncated_ratio=2 / 3,
                hit_truncated=False,
            )
        ],
    )
    aggregate = _aggregate_metrics({"paraphrase": metrics, "exact": exact})
    assert aggregate["served_entries"] == 7
    assert aggregate["truncated_entries"] == 3
    assert aggregate["truncated_probes"] == 2
    assert aggregate["truncated_ratio"] == pytest.approx(3 / 7)
    assert aggregate["truncated_probe_ratio"] == pytest.approx(2 / 3)
    assert aggregate["truncated_hits"] == 1


def test_aggregate_metrics_ignores_non_source_families() -> None:
    """The disjoint family is planned for invariants but never measured, so it
    must never enter the run-level roll-up."""
    families = {
        "paraphrase": _family_metrics("paraphrase", [_probe(probe_id="p", fate="SERVED", served_rank=1)]),
        "exact": _family_metrics(
            "exact", [_probe(probe_id="e", family="exact", fate="BUDGET_KILLED", served_rank=None)]
        ),
        "disjoint": _family_metrics(
            "disjoint", [_probe(probe_id="d", family="disjoint", fate="SERVED", served_rank=1)]
        ),
    }
    aggregate = _aggregate_metrics(families)
    assert aggregate["probes"] == 2
    assert aggregate["fates"]["SERVED"] == 1
    assert aggregate["hit_rate_at_8"] == _hit_rate(1, 2)
    assert aggregate["dominant_loss_by_family"] == {"paraphrase": None, "exact": "BUDGET_KILLED"}
    assert "disjoint" not in aggregate["dominant_loss_by_family"]


# ---------------------------------------------------------------- summaries


def test_score_summary_reports_min_median_max() -> None:
    summary = _score_summary([0.2, 0.9, 0.5])
    assert summary == {"samples": 3, "min": 0.2, "median": 0.5, "max": 0.9}


def test_score_summary_of_an_empty_sample_is_all_none() -> None:
    assert _score_summary([]) == {"samples": 0, "min": None, "median": None, "max": None}


def test_percentage_of_an_empty_sample_is_none() -> None:
    assert _percentage(0, 0) is None
    assert _percentage(1, 4) == pytest.approx(0.25)


# ---------------------------------------------------------------- contract


def test_instrument_contract_pins_quotas_and_top_k() -> None:
    contract = _instrument_contract(HybridConfig())
    assert contract["probe_quotas"] == {"paraphrase": 30, "exact": 30, "disjoint": 30}
    assert contract["plan_probes"] == 90
    assert contract["served_window"] == contract["assemble_top_k"] == _TOP_K
    assert contract["budget_tokens"] > 0
    assert contract["vector_top_k"] == contract["window"] == 24


def test_instrument_contract_fails_loudly_when_a_quota_drifts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(coverage, "_PLAN_PROBES", 60)
    with pytest.raises(RuntimeError, match="probe quota"):
        _instrument_contract(HybridConfig())


def test_instrument_contract_fails_loudly_when_the_top_k_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coverage, "_TOP_K", 5)
    with pytest.raises(RuntimeError, match="top_k"):
        _instrument_contract(HybridConfig())


def test_instrument_contract_fails_loudly_when_a_source_family_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coverage, "_SOURCE_FAMILIES", ("paraphrase", "absent"))
    with pytest.raises(RuntimeError, match="source families"):
        _instrument_contract(HybridConfig())


def test_instrument_contract_fails_loudly_when_the_measured_window_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coverage, "_WINDOW", 21)
    with pytest.raises(RuntimeError, match="ann window drifted"):
        _instrument_contract(HybridConfig())


def test_instrument_contract_fails_loudly_when_the_hybrid_window_drifts() -> None:
    with pytest.raises(RuntimeError, match="ann window drifted"):
        _instrument_contract(HybridConfig(vector_top_k=7))


# ---------------------------------------------------------------- plan record


def test_the_plan_record_names_every_planned_family_the_run_never_measures() -> None:
    """The record states which planned family was skipped, computed from the
    families actually run rather than asserted as a constant."""
    plan = SimpleNamespace(
        quotas={"paraphrase": 30, "exact": 30, "disjoint": 30},
        selected={"paraphrase": 30, "exact": 30, "disjoint": 30},
    )
    record = coverage._plan_record(plan, ["paraphrase", "exact", "paraphrase"])
    assert record["not_run"] == ["disjoint"]
    assert record["run"] == 3
    assert record["quotas"] == plan.quotas
    assert record["selected"] == plan.selected
    assert coverage._plan_record(plan, list(coverage._FAMILIES))["not_run"] == []


# ---------------------------------------------------------------- module surface


def test_the_module_source_is_ascii() -> None:
    """The pin reads the file, not only the docstring object: an en dash in a
    comment is just as far outside the public surface's encoding."""
    assert coverage.__doc__ is not None
    source = Path(coverage.__file__).read_text(encoding="utf-8")
    assert source.isascii()


def test_the_module_docstring_states_the_collapse_attribution_rule() -> None:
    """The rule the ladder encodes is quoted on its surface, so a reader can
    check the buckets against the wire evidence without reading the code."""
    doc = coverage.__doc__ or ""
    assert "dedup_collapsed > 0" in doc
    assert "dropped_count == 0" in doc


def test_the_module_docstring_states_the_cap_bucket_is_an_end_state() -> None:
    """The count is read after the gate, so the bucket may name both terms it
    cannot separate; prose that names only the cap overclaims the wire."""
    doc = coverage.__doc__ or ""
    assert "the cap was full at the end of the gate" in doc
    assert "cap or by the token budget" in doc


def test_the_record_discloses_the_cap_direction_the_wire_cannot_prove() -> None:
    disclosed = [text for text in _DISCLOSURES if "cap" in text and "budget" in text]
    assert disclosed
    assert any("token cost" in text for text in disclosed)


# ---------------------------------------------------------------- home guards


def test_require_directory_refuses_a_missing_home(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="not a directory"):
        _require_directory(tmp_path / "absent")


def test_require_directory_accepts_an_existing_home(tmp_path: Path) -> None:
    _require_directory(tmp_path)


# ---------------------------------------------------------------- staging


def test_staging_record_distinguishes_staged_cached_and_downloaded(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    target = home / "models" / "bge-m3"
    target.mkdir(parents=True)

    staged = _staging_record(
        home,
        {"mode": "copied", "source": "C:/models", "files": [{"name": "model_quantized.onnx"}]},
    )
    assert staged["disposition"] == "staged"
    assert staged["mode"] == "copied"
    assert staged["source"] == "C:/models"

    (target / "model_quantized.onnx").write_bytes(b"weights")
    cached = _staging_record(home, {"mode": "download", "source": None, "files": []})
    assert cached["disposition"] == "cached"
    assert cached["embedder"]["artifacts"] == 1
    assert cached["embedder"]["version"].startswith("bge-m3@")

    empty = _staging_record(tmp_path / "other", {"mode": "download", "source": None, "files": []})
    assert empty["disposition"] == "downloaded"
    assert empty["embedder"]["version"] is None


def test_staging_records_the_artifact_names_with_the_identity(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    target = home / "models" / "bge-m3"
    target.mkdir(parents=True)
    (target / "model_quantized.onnx").write_bytes(b"weights")
    record = _staging_record(home, {"mode": "download", "source": None, "files": []})
    assert record["embedder"]["files"] == ["model_quantized.onnx"]
    assert record["embedder"]["artifacts"] == 1


def test_the_after_run_read_resolves_an_identity_the_download_path_had_not(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    staging = _staging_record(home, {"mode": "download", "source": None, "files": []})
    assert staging["embedder"]["version"] is None

    (home / "models" / "bge-m3").mkdir(parents=True)
    (home / "models" / "bge-m3" / "model_quantized.onnx").write_bytes(b"downloaded")
    after = coverage._staging_after_run(staging, home)
    assert after["after_run"]["embedder"]["version"].startswith("bge-m3@")
    assert after["after_run"]["embedder"]["files"] == ["model_quantized.onnx"]
    assert after["after_run"]["changed"] is False
    assert after["after_run"]["resolved"] is True


def test_the_after_run_read_flags_a_cache_that_moved_during_the_run(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    target = home / "models" / "bge-m3"
    target.mkdir(parents=True)
    (target / "model_quantized.onnx").write_bytes(b"weights")
    staging = _staging_record(home, {"mode": "download", "source": None, "files": []})

    (target / "model_quantized.onnx").write_bytes(b"other weights")
    after = coverage._staging_after_run(staging, home)
    assert after["after_run"]["changed"] is True
    assert after["after_run"]["resolved"] is True


def test_the_after_run_read_reuses_the_digest_of_an_unchanged_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-hashing a multi-gigabyte cache on the second read is the run's
    largest avoidable read; an artifact whose name, size and stamp still match
    the first read reuses that digest."""
    home = tmp_path / "corpus"
    target = home / "models" / "bge-m3"
    target.mkdir(parents=True)
    (target / "model_quantized.onnx").write_bytes(b"weights")
    staging = _staging_record(home, {"mode": "download", "source": None, "files": []})

    reads: list[str] = []

    def counting(path: Path) -> str:
        reads.append(path.name)
        return "0" * 64

    monkeypatch.setattr(coverage, "_sha256_file", counting)
    after = coverage._staging_after_run(staging, home)
    assert reads == []
    assert after["after_run"]["embedder"]["version"] == staging["embedder"]["version"]
    assert after["after_run"]["changed"] is False


def test_the_after_run_read_rehashes_an_artifact_rewritten_at_the_same_size(tmp_path: Path) -> None:
    """A same-size rewrite only moves the stamp, so the stamp is part of what
    the reuse compares."""
    home = tmp_path / "corpus"
    target = home / "models" / "bge-m3"
    target.mkdir(parents=True)
    artifact = target / "model_quantized.onnx"
    artifact.write_bytes(b"weights")
    staging = _staging_record(home, {"mode": "download", "source": None, "files": []})

    artifact.write_bytes(b"changed")
    stamp = artifact.stat()
    os.utime(artifact, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 10**9))
    after = coverage._staging_after_run(staging, home)
    assert artifact.stat().st_size == 7
    assert after["after_run"]["changed"] is True


# ---------------------------------------------------------------- boot artifacts


def test_the_cleaner_removes_the_default_tuple_and_only_custom_names(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    home.mkdir()
    (home / "secrets").mkdir()
    (home / "eval").mkdir()
    for name in ("daemon.log", "daemon.log.1", "daemon.coordination.lock"):
        (home / name).write_bytes(b"boot")
    (home / "meta.db").write_bytes(b"state")

    removed = _clean_boot_artifacts(home)
    assert removed == ["daemon.log", "daemon.log.1", "daemon.coordination.lock"]
    assert sorted(entry.name for entry in home.iterdir()) == ["eval", "meta.db", "secrets"]

    (home / "daemon.log").write_bytes(b"boot")
    (home / "daemon.log.1").write_bytes(b"boot")
    assert _clean_boot_artifacts(home, names=("daemon.log.1",)) == ["daemon.log.1"]
    assert (home / "daemon.log").is_file()


def test_the_cleaner_refuses_a_directory_bearing_a_boot_artifact_file_name(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    home.mkdir()
    (home / "daemon.log").mkdir()
    with pytest.raises(RuntimeError, match="a directory, not a boot artifact file"):
        _clean_boot_artifacts(home)
    assert (home / "daemon.log").is_dir()


# ---------------------------------------------------------------- copy state


def test_a_written_copy_is_refused_and_an_unwritten_one_accepted(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    (home / "models" / "bge-m3").mkdir(parents=True)
    for name in ("chunks.lance", "meta.db", "graph.db", "isolated.db"):
        (home / name).write_bytes(b"state")
    markers = tmp_path / "markers"

    first = _require_unwritten_copy(home, marker_root=markers)
    assert first["recorded"] is True
    assert first["digest"]
    assert first["matches_baseline"] is True

    again = _require_unwritten_copy(home, marker_root=markers)
    assert again["recorded"] is False
    assert again["matches_baseline"] is True

    (home / "meta.db").write_bytes(b"state written by a recall")
    with pytest.raises(RuntimeError, match="already been written"):
        _require_unwritten_copy(home, marker_root=markers)


def test_shared_manifest_guard_tolerates_the_score_store_and_sqlite_sidecars(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    (home / "models" / "bge-m3").mkdir(parents=True)
    names = (
        "chunks.lance",
        "meta.db",
        "graph.db",
        "isolated.db",
        "scores.db",
        "meta.db-wal",
        "graph.db-shm",
        "graph.db-wal",
        "scores.db-shm",
        "scores.db-wal",
    )
    for name in names:
        (home / name).write_bytes(b"state")
    coverage._require_manifest_root(home)

    (home / "foreign.db").write_bytes(b"foreign")
    with pytest.raises(RuntimeError, match="does not match the copy manifest"):
        coverage._require_manifest_root(home)


def test_shared_manifest_guard_refuses_a_missing_store(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    (home / "models" / "bge-m3").mkdir(parents=True)
    for name in ("chunks.lance", "meta.db", "isolated.db", "scores.db"):
        (home / name).write_bytes(b"state")
    with pytest.raises(RuntimeError, match=r"missing=\{.*'graph\.db'"):
        coverage._require_manifest_root(home)


def test_copy_state_marker_is_keyed_by_the_home_path(tmp_path: Path) -> None:
    markers = tmp_path / "markers"
    left = _copy_state_marker(tmp_path / "a", marker_root=markers)
    right = _copy_state_marker(tmp_path / "b", marker_root=markers)
    assert left != right
    assert left.parent == markers


# ---------------------------------------------------------------- report write


def _record(families: dict[str, dict[str, object]], probes: list[FunnelResult]) -> dict[str, object]:
    """A record with the shape ``run_coverage`` returns, built from the pure
    helpers so the renderer is exercised without a daemon."""
    config = HybridConfig()
    return {
        "generated_at": "2026-01-01T00-00-00Z",
        "home": "C:/tmp/corpus",
        "profile_id": "default",
        "seed": 20261127,
        "pre_clean": [],
        "copy_state": {"digest": "abc", "files": 5, "recorded": True},
        "contract": _instrument_contract(config),
        "model_staging": {
            "mode": "download",
            "disposition": "cached",
            "source": None,
            "on_disk_files": 3,
            "embedder": {
                "model": "bge-m3",
                "artifacts": 3,
                "files": ["model_quantized.onnx", "tokenizer.json"],
                "version": "bge-m3@deadbeef00000000",
            },
            "after_run": {
                "embedder": {
                    "model": "bge-m3",
                    "artifacts": 3,
                    "files": ["model_quantized.onnx", "tokenizer.json"],
                    "version": "bge-m3@deadbeef00000000",
                },
                "changed": False,
                "resolved": True,
            },
        },
        "corpus": {
            "total_chunks": 10,
            "total_chars": 100,
            "hosts": {"h": 10},
            "recency_bands": {"recent": 10},
        },
        "plan": {
            "requested": 90,
            "quotas": {"paraphrase": 30},
            "selected": 2,
            "not_run": ["disjoint"],
            "run": len(probes),
        },
        "method": {
            "served_window": _TOP_K,
            "depth_multipliers": [1, 2, 4],
            "candidate_window": "HybridConfig.vector_top_k",
            "window": HybridConfig().vector_top_k,
            "window_source": "HybridConfig.vector_top_k",
            "wire_pool": "per-probe wire_pool_size",
            "floor": 0.45,
            "fates": list(_FATES),
        },
        "windows": _window_checks(probes, config),
        "settle": {"flushes": 3, "timeouts": 0, "final_settle": True, "scope": "queue drained"},
        "verification": {
            "paraphrase_max_source_overlap": 0.1,
            "exact_min_token_hits": 4,
            "checked": 2,
        },
        "families": families,
        "aggregate": _aggregate_metrics(families),
        "probes": [asdict(probe) for probe in probes],
        "disclosures": list(_DISCLOSURES),
    }


def test_the_summary_renders_the_whole_record() -> None:
    probes = [
        _probe(probe_id="p1", family="paraphrase", served_rank=1, wire_pool_size=12),
        _probe(
            probe_id="p2",
            family="exact",
            fate="DEDUP_COLLAPSED",
            reason="exact-duplicate",
            served_rank=None,
            wire_pool_size=14,
        ),
    ]
    families = {
        "paraphrase": _family_metrics("paraphrase", [probes[0]]),
        "exact": _family_metrics("exact", [probes[1]]),
    }
    summary = coverage._render_markdown(_record(families, probes))
    assert "# Recall coverage record" in summary
    assert "disposition=cached" in summary
    assert "bge-m3@deadbeef00000000" in summary
    assert "digest=abc" in summary
    assert "dominant loss = DEDUP_COLLAPSED" in summary
    assert "| 2 | p2 | exact | 20 | DEDUP_COLLAPSED | exact-duplicate |" in summary


def test_the_summary_labels_a_planned_family_that_never_ran() -> None:
    probes = [
        _probe(probe_id="p1", family="paraphrase", served_rank=1, wire_pool_size=12),
        _probe(probe_id="p2", family="exact", served_rank=2, wire_pool_size=14),
    ]
    families = {
        "paraphrase": _family_metrics("paraphrase", [probes[0]]),
        "exact": _family_metrics("exact", [probes[1]]),
    }
    summary = coverage._render_markdown(_record(families, probes))
    assert "planned, not run: ['disjoint']" in summary


def test_the_summary_reports_the_embedder_the_run_wound_up_on() -> None:
    probes = [
        _probe(probe_id="p1", family="paraphrase", served_rank=1, wire_pool_size=12),
        _probe(probe_id="p2", family="exact", served_rank=2, wire_pool_size=14),
    ]
    families = {
        "paraphrase": _family_metrics("paraphrase", [probes[0]]),
        "exact": _family_metrics("exact", [probes[1]]),
    }
    summary = coverage._render_markdown(_record(families, probes))
    assert "embedder after run: version=bge-m3@deadbeef00000000" in summary
    assert "changed=False" in summary
    assert "resolved=True" in summary


def test_the_summary_reports_aggregate_and_family_truncation() -> None:
    probes = [
        _probe(
            probe_id="p1",
            served_rank=1,
            served_entries=2,
            truncated_entries=1,
            truncated_ratio=0.5,
            hit_truncated=True,
            wire_pool_size=12,
        ),
        _probe(probe_id="p2", family="exact", served_rank=2, wire_pool_size=14),
    ]
    families = {
        "paraphrase": _family_metrics("paraphrase", [probes[0]]),
        "exact": _family_metrics("exact", [probes[1]]),
    }
    summary = coverage._render_markdown(_record(families, probes))
    assert "- truncated_entries: 1" in summary
    assert "- truncated_probes: 1" in summary
    assert "- truncation: entries=1 ratio=0.5 probes=1 hit=1" in summary


def test_a_render_failure_leaves_no_json_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = {"generated_at": "2026-01-01T00-00-00Z"}

    def explode(_record: object) -> str:
        raise RuntimeError("render exploded")

    monkeypatch.setattr(coverage, "_render_markdown", explode)
    with pytest.raises(RuntimeError, match="render exploded"):
        coverage.write_report(record, tmp_path)
    assert list(tmp_path.glob("*.json")) == []
    assert list(tmp_path.glob("*.md")) == []


def test_write_report_writes_both_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = {"generated_at": "2026-01-01T00-00-00Z", "aggregate": {}}
    monkeypatch.setattr(coverage, "_render_markdown", lambda _record: "# summary\n")
    json_path, md_path = coverage.write_report(record, tmp_path)
    assert json_path.is_file() and md_path.is_file()
    assert md_path.read_text(encoding="utf-8") == "# summary\n"
    assert json.loads(json_path.read_text(encoding="utf-8"))["generated_at"] == "2026-01-01T00-00-00Z"

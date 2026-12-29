"""The corpus latency profile's store search follows the live explicit filter factory."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from mnemoseed_local.eval import corpus_latency_profile as profile
from mnemoseed_local.storage.ports import ChunkFilter


class _Embedding:
    dense = [0.1, 0.2]
    sparse = None


class _Embed:
    def embed(self, text: str) -> _Embedding:
        return _Embedding()


class _Vector:
    def __init__(self) -> None:
        self.filters: list[object] = []

    def search(self, dense: object, sparse: object, store_filter: object, top_k: int) -> list[object]:
        self.filters.append(store_filter)
        return []


class _Retriever:
    def __init__(self) -> None:
        self.profile_ids: list[str] = []
        self.store_filter = ChunkFilter(profile_id=profile._PROFILE_ID, min_decay=0.25)

    def explicit_filter(self, profile_id: str) -> ChunkFilter:
        self.profile_ids.append(profile_id)
        return self.store_filter


def _cue(query: str) -> object:
    return SimpleNamespace(cues=SimpleNamespace(entities=[]))


def _state(retriever: object | None, *, with_retriever: bool = True) -> SimpleNamespace:
    memory = SimpleNamespace(retriever=retriever) if with_retriever else SimpleNamespace()
    return SimpleNamespace(
        stores=SimpleNamespace(embed=_Embed(), vector=_Vector()),
        memory=memory,
    )


def test_stage_timings_uses_the_live_explicit_filter_factory(monkeypatch) -> None:
    retriever = _Retriever()
    state = _state(retriever)
    rig = SimpleNamespace(state=state)
    monkeypatch.setattr(profile, "_recall", lambda rig, query: {"memory": {}})

    profile._stage_timings(rig, "query", _cue)

    assert retriever.profile_ids == [profile._PROFILE_ID]
    assert state.stores.vector.filters
    assert all(store_filter is retriever.store_filter for store_filter in state.stores.vector.filters)


def test_stage_timings_falls_back_to_the_profile_filter_without_a_factory(monkeypatch) -> None:
    state = _state(SimpleNamespace())
    rig = SimpleNamespace(state=state)
    monkeypatch.setattr(profile, "_recall", lambda rig, query: {"memory": {}})

    profile._stage_timings(rig, "query", _cue)

    plain = ChunkFilter(profile_id=profile._PROFILE_ID)
    assert state.stores.vector.filters == [plain, plain]


def test_stage_timings_rejects_memory_without_a_retriever(monkeypatch) -> None:
    state = _state(None, with_retriever=False)
    rig = SimpleNamespace(state=state)
    monkeypatch.setattr(profile, "_recall", lambda rig, query: {"memory": {}})

    with pytest.raises(RuntimeError, match="retriever"):
        profile._stage_timings(rig, "query", _cue)


def test_explicit_filter_stage_reports_the_live_factory_surface() -> None:
    retriever = _Retriever()
    stage = profile._explicit_filter_stage(_state(retriever))

    assert stage.store_filter is retriever.store_filter
    assert "explicit_filter" in stage.surface
    assert "fallback" not in stage.surface


def test_explicit_filter_stage_discloses_the_fallback_surface() -> None:
    stage = profile._explicit_filter_stage(_state(SimpleNamespace()))

    assert stage.store_filter == ChunkFilter(profile_id=profile._PROFILE_ID)
    assert "fallback" in stage.surface
    assert "explicit_filter" in stage.surface


def test_render_markdown_reports_the_explicit_filter_surface() -> None:
    stats = {"samples": 1, "mean_ms": 10.0, "p50_ms": 10.0, "p95_ms": 10.0, "max_ms": 10.0}
    record = {
        "generated_at": "2026-01-01T00-00-00Z",
        "home": "home",
        "profile_id": profile._PROFILE_ID,
        "seed": profile._SEED,
        "probes_requested": profile._PROBES,
        "probes_run": 0,
        "family_selected": {},
        "total_chunks": 0,
        "repeats": profile._REPEATS,
        "warmup_passes": profile._WARMUP_PASSES,
        "vector_top_k": profile._VECTOR_TOP_K,
        "model_staging": {"mode": "copy", "source": None},
        "boot_artifacts_removed": [],
        "onnxruntime": {
            "driver": "driver",
            "session_loaded": True,
            "live_session_providers": [],
            "configured_providers": [],
            "intra_op_num_threads": 1,
            "enable_cpu_mem_arena": False,
            "dimension": 1024,
            "max_length": 8192,
        },
        "cue_surface": "mnemoseed_local.retrieve.cues.extract_cues",
        "explicit_filter_surface": "daemon state retriever explicit_filter (.explicit_filter)",
        "cold_start": {},
        "stages": {stage: stats for stage in profile._STAGES},
        "derived": {name: stats for name in profile._DERIVED},
        "decomposition": [],
        "verdict": {
            "dominant_stage": "wire",
            "dominant_mean_ms": 10.0,
            "dominant_share_of_wire": 1.0,
            "wire_mean_ms": 10.0,
            "wire_p50_ms": 10.0,
            "wire_p95_ms": 10.0,
            "additive_sum_ms": 10.0,
            "additive_residual_ms": 0.0,
            "statement": "wire dominates",
        },
        "probes": [],
        "disclosures": [],
    }

    markdown = profile._render_markdown(record)

    assert "- explicit filter surface: daemon state retriever explicit_filter (.explicit_filter)" in markdown

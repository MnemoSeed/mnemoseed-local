"""The corpus latency profile's explicit filter reporting and stage propagation."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from mnemoseed_local.eval import corpus_latency_profile as profile
from mnemoseed_local.storage.ports import ChunkFilter

_LIVE_SURFACE = "daemon state retriever explicit_filter (.explicit_filter)"
_NO_MEMORY_SURFACE = "fallback: plain ChunkFilter(profile_id) (daemon state exposes no memory)"
_NO_FACTORY_SURFACE = (
    "fallback: plain ChunkFilter(profile_id) (retriever exposes no callable explicit_filter)"
)
_RETRIEVER_ERROR = (
    "daemon state exposes memory without a retriever; cannot resolve the explicit recall filter surface"
)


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


def _state_with_memory(memory: object) -> SimpleNamespace:
    return SimpleNamespace(
        stores=SimpleNamespace(embed=_Embed(), vector=_Vector()),
        memory=memory,
    )


def _state_without_memory() -> SimpleNamespace:
    return SimpleNamespace(
        stores=SimpleNamespace(embed=_Embed(), vector=_Vector()),
    )


def _state(retriever: object | None) -> SimpleNamespace:
    return _state_with_memory(SimpleNamespace(retriever=retriever))


def _fake_runtime_profile() -> dict[str, object]:
    return {
        "driver": "test",
        "session_loaded": False,
        "live_session_providers": [],
        "configured_providers": [],
        "intra_op_num_threads": 1,
        "enable_cpu_mem_arena": False,
        "dimension": 1024,
        "max_length": 8192,
    }


class _FakeRig:
    def __init__(self, state: SimpleNamespace) -> None:
        self.state = state

    def __enter__(self) -> _FakeRig:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


_RETRIEVER_ERROR_MEMORIES = [
    pytest.param(SimpleNamespace(), id="retriever-absent"),
    pytest.param(SimpleNamespace(retriever=None), id="retriever-none"),
]


def test_stage_timings_requires_the_explicit_filter_stage() -> None:
    state = _state(_Retriever())
    rig = SimpleNamespace(state=state)
    supplied = profile.ExplicitFilterStage(
        surface="supplied stage",
        store_filter=ChunkFilter(profile_id=profile._PROFILE_ID, min_decay=0.5),
    )

    with pytest.raises(TypeError):
        profile._stage_timings(rig, "query", _cue)
    with pytest.raises(TypeError):
        profile._stage_timings(rig, "query", _cue, supplied)


def test_stage_timings_uses_the_live_explicit_filter_factory(monkeypatch) -> None:
    retriever = _Retriever()
    state = _state(retriever)
    rig = SimpleNamespace(state=state)
    explicit_filter = profile._explicit_filter_stage(state)
    monkeypatch.setattr(profile, "_recall", lambda rig, query: {"memory": {}})

    profile._stage_timings(rig, "query", _cue, explicit_filter=explicit_filter)

    filters = state.stores.vector.filters
    assert retriever.profile_ids == [profile._PROFILE_ID]
    assert len(filters) == 2
    assert filters[0] is retriever.store_filter
    assert filters[1] is retriever.store_filter


def test_stage_timings_falls_back_to_the_profile_filter_without_a_factory(monkeypatch) -> None:
    state = _state(SimpleNamespace())
    rig = SimpleNamespace(state=state)
    explicit_filter = profile._explicit_filter_stage(state)
    monkeypatch.setattr(profile, "_recall", lambda rig, query: {"memory": {}})

    profile._stage_timings(rig, "query", _cue, explicit_filter=explicit_filter)

    filters = state.stores.vector.filters
    assert len(filters) == 2
    assert filters[0] == ChunkFilter(profile_id=profile._PROFILE_ID)
    assert filters[0] is filters[1]


def test_stage_timings_uses_the_supplied_explicit_filter_stage(monkeypatch) -> None:
    retriever = _Retriever()
    state = _state(retriever)
    rig = SimpleNamespace(state=state)
    supplied = profile.ExplicitFilterStage(
        surface="supplied stage",
        store_filter=ChunkFilter(profile_id=profile._PROFILE_ID, min_decay=0.5),
    )
    monkeypatch.setattr(profile, "_recall", lambda rig, query: {"memory": {}})

    profile._stage_timings(rig, "query", _cue, explicit_filter=supplied)

    filters = state.stores.vector.filters
    assert retriever.profile_ids == []
    assert len(filters) == 2
    assert filters[0] is supplied.store_filter
    assert filters[1] is supplied.store_filter


@pytest.mark.parametrize("memory", _RETRIEVER_ERROR_MEMORIES)
def test_explicit_filter_stage_rejects_memory_without_a_retriever(memory) -> None:
    state = _state_with_memory(memory)

    with pytest.raises(RuntimeError) as excinfo:
        profile._explicit_filter_stage(state)

    assert str(excinfo.value) == _RETRIEVER_ERROR


def test_explicit_filter_stage_reports_the_live_factory_surface() -> None:
    retriever = _Retriever()
    stage = profile._explicit_filter_stage(_state(retriever))

    assert stage.surface == _LIVE_SURFACE
    assert stage.store_filter is retriever.store_filter
    assert retriever.profile_ids == [profile._PROFILE_ID]


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(_state_without_memory(), id="memory-absent"),
        pytest.param(_state_with_memory(None), id="memory-none"),
    ],
)
def test_explicit_filter_stage_discloses_the_no_memory_fallback(state) -> None:
    stage = profile._explicit_filter_stage(state)

    assert stage.surface == _NO_MEMORY_SURFACE
    assert stage.store_filter == ChunkFilter(profile_id=profile._PROFILE_ID)


@pytest.mark.parametrize(
    "memory",
    [
        pytest.param(
            SimpleNamespace(retriever=SimpleNamespace()),
            id="explicit-filter-absent",
        ),
        pytest.param(
            SimpleNamespace(retriever=SimpleNamespace(explicit_filter=None)),
            id="explicit-filter-none",
        ),
        pytest.param(
            SimpleNamespace(
                retriever=SimpleNamespace(explicit_filter=ChunkFilter(profile_id=profile._PROFILE_ID))
            ),
            id="explicit-filter-non-callable",
        ),
    ],
)
def test_explicit_filter_stage_discloses_the_no_factory_fallback(memory) -> None:
    stage = profile._explicit_filter_stage(_state_with_memory(memory))

    assert stage.surface == _NO_FACTORY_SURFACE
    assert stage.store_filter == ChunkFilter(profile_id=profile._PROFILE_ID)


def test_run_profile_reports_and_propagates_the_live_explicit_filter_stage(monkeypatch, tmp_path) -> None:
    home = tmp_path
    retriever = _Retriever()
    state = _state(retriever)
    planned_probes = [
        SimpleNamespace(probe_id="probe-1", family="family-a", query="first query"),
        SimpleNamespace(probe_id="probe-2", family="family-b", query="second query"),
    ]
    resolved_states: list[object] = []
    returned_stages: list[object] = []
    received_stages: list[object] = []
    real_explicit_filter_stage = profile._explicit_filter_stage

    def spy_explicit_filter_stage(resolved_state):
        resolved_states.append(resolved_state)
        resolved = real_explicit_filter_stage(resolved_state)
        returned_stages.append(resolved)
        return resolved

    def fake_stage_timings(rig, query, cue_fn, *, explicit_filter):
        received_stages.append(explicit_filter)
        timings = {stage_name: 1.0 for stage_name in profile._STAGES}
        timings.update(
            {
                "embed": 1.0,
                "search_dense": 1.0,
                "search_full": 2.0,
                "wire": 5.0,
                "cue_extract": 0.5,
            }
        )
        return timings

    def fake_plan(chunks, rng, cuts, *, probes):
        assert probes == profile._PROBES
        return SimpleNamespace(probes=planned_probes, selected={})

    monkeypatch.setattr(profile, "_require_copy_home", lambda home: None)
    monkeypatch.setattr(profile, "_clean_boot_artifacts", lambda home: [])
    monkeypatch.setattr(profile, "_require_manifest_root", lambda home: None)
    monkeypatch.setattr(profile, "_stage_models", lambda home: {"mode": "test", "source": None})
    monkeypatch.setattr(profile, "_config_toml", lambda home, url: "[test]\n")
    monkeypatch.setattr(profile, "_spare_loopback_port", lambda: 18080)
    monkeypatch.setattr(profile, "_home_scope", lambda home: nullcontext())
    monkeypatch.setattr(profile, "SweepRig", lambda home: _FakeRig(state))
    monkeypatch.setattr(profile, "_page_all", lambda store: [object()])
    monkeypatch.setattr(profile, "_chunk_epoch", lambda chunk: 0.0)
    monkeypatch.setattr(profile, "_recency_cuts", lambda epochs: ())
    monkeypatch.setattr(profile, "_plan_probes", fake_plan)
    monkeypatch.setattr(
        profile,
        "_cue_stage",
        lambda state: SimpleNamespace(surface="test cue surface", extract=_cue),
    )
    monkeypatch.setattr(profile, "_explicit_filter_stage", spy_explicit_filter_stage)
    monkeypatch.setattr(profile, "_stage_timings", fake_stage_timings)
    monkeypatch.setattr(profile, "_runtime_profile", lambda state: _fake_runtime_profile())

    record = profile.run_profile(home, seed=7)

    assert len(resolved_states) == 1
    assert resolved_states[0] is state
    assert len(returned_stages) == 1
    resolved_stage = returned_stages[0]
    assert resolved_stage.surface == _LIVE_SURFACE
    assert resolved_stage.store_filter is retriever.store_filter
    assert retriever.profile_ids == [profile._PROFILE_ID]
    assert len(received_stages) == 2 * (profile._WARMUP_PASSES + profile._REPEATS)
    assert all(received is resolved_stage for received in received_stages)
    assert record["explicit_filter_surface"] == resolved_stage.surface
    assert record["explicit_filter_surface"] == _LIVE_SURFACE
    round_tripped = json.loads(json.dumps(record))
    assert round_tripped["explicit_filter_surface"] == _LIVE_SURFACE
    markdown = profile._render_markdown(round_tripped)
    assert f"- explicit filter surface: {_LIVE_SURFACE}" in markdown

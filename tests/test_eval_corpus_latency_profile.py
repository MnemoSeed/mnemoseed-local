"""The corpus latency profile's store search follows the live explicit filter factory."""

from __future__ import annotations

from types import SimpleNamespace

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


def _state(retriever: object | None) -> SimpleNamespace:
    return SimpleNamespace(
        stores=SimpleNamespace(embed=_Embed(), vector=_Vector()),
        memory=SimpleNamespace(retriever=retriever),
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
    state = _state(None)
    rig = SimpleNamespace(state=state)
    monkeypatch.setattr(profile, "_recall", lambda rig, query: {"memory": {}})

    profile._stage_timings(rig, "query", _cue)

    plain = ChunkFilter(profile_id=profile._PROFILE_ID)
    assert state.stores.vector.filters == [plain, plain]

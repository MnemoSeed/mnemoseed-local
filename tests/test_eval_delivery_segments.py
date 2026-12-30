"""Delivery segment instrument: attribution, guards, wrappers, aggregation, CLI."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemoseed_local.eval import delivery_segments as ds
from mnemoseed_local.retrieve import assemble as assemble_module
from mnemoseed_local.retrieve import hybrid as hybrid_module
from mnemoseed_local.retrieve.assemble import Assembler
from mnemoseed_local.retrieve.cues import CueExtractor
from mnemoseed_local.retrieve.hybrid import HybridConfig
from mnemoseed_local.schema.stamp import (
    ChunkStamp,
    CognitiveTier,
    Cues,
    Provenance,
)
from mnemoseed_local.storage.ports import (
    ChunkFilter,
    ConsumptionEvidenceKind,
    PoolState,
    RecallSurface,
    SearchHit,
)

_ASSEMBLER_WRAPPED = (
    "assemble",
    "_dedup_exact",
    "_profile_chunk_count",
    "_select",
    "_probe",
    "_read_conflict_pairs",
    "_entry",
)
_HYBRID_WRAPPED = ("_merge", "_chunk_cue_overlap", "evaluate_temporal")


def _chunk(chunk_id: str, text: str) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id="default",
        text=text,
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["Alpha"], host="test-host"),
        provenance=Provenance(asserted_by="user", source="test"),
        decay_weight=0.9,
        ingested_at=1.0,
    )


class _FakeEmbedding:
    dense = [0.1, 0.2]
    sparse = None


class _FakeEmbed:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed(self, text: str) -> _FakeEmbedding:
        self.calls.append(text)
        return _FakeEmbedding()


class _FakeMeta:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    def pool_state(self, profile_id: str) -> PoolState:
        self.calls += 1
        if self.fail:
            raise RuntimeError("meta boom")
        return PoolState(watermark=None)


class _FakeGraph:
    def set_flags(self, nodes: object, flags: object) -> None:
        return None

    def set_read_conflict(self, node_a: str, node_b: str) -> None:
        return None


class _FakeDriver:
    def __init__(self) -> None:
        self._table = SimpleNamespace(version=7)

    def measure_maintenance(self) -> SimpleNamespace:
        return SimpleNamespace(
            live_fragments=3,
            live_deleted_rows=5,
            deleted_rows_all_files=9,
            live_bytes=1234,
        )


class _FakeVector:
    def __init__(self, *, total: int = 2) -> None:
        self.inner = _FakeDriver()
        self.total = total
        self.list_calls: list[tuple[ChunkFilter, object]] = []

    def list_chunks(self, store_filter: ChunkFilter, page: object) -> SimpleNamespace:
        self.list_calls.append((store_filter, page))
        offset = getattr(page, "offset", 0)
        limit = getattr(page, "limit", 1)
        return SimpleNamespace(items=[], total=self.total, offset=offset, limit=limit)

    def snapshot_read(self, store_filter: ChunkFilter) -> list[ChunkStamp]:
        return []


class _FakeView:
    def __init__(
        self,
        chunks: list[ChunkStamp],
        *,
        hit_count: int = 2,
        search_delay_s: float = 0.0,
        enrich_delay_s: float = 0.0,
    ) -> None:
        self.chunks = chunks
        self.hit_count = hit_count
        self.search_delay_s = search_delay_s
        self.enrich_delay_s = enrich_delay_s
        self.shadow_calls = 0
        self.search_calls = 0
        self.enriched_calls = 0

    def search(self, dense: object, sparse: object, store_filter: object, top_k: int) -> list[SearchHit]:
        del dense, sparse, store_filter, top_k
        self.search_calls += 1
        if self.search_delay_s > 0.0:
            time.sleep(self.search_delay_s)
        hits: list[SearchHit] = []
        for index in range(self.hit_count):
            chunk = self.chunks[index % len(self.chunks)]
            enriched = self._enriched(chunk)
            hits.append(SearchHit(chunk=enriched, similarity=0.9))
        return hits

    def _enriched(self, chunk: ChunkStamp) -> ChunkStamp:
        self.enriched_calls += 1
        if self.enrich_delay_s > 0.0:
            time.sleep(self.enrich_delay_s)
        CueExtractor().extract(chunk.text)
        self.shadow_calls += 1
        return chunk


class _FakeRetriever:
    def __init__(self, *, fail: bool = False, fail_vector: bool = False) -> None:
        self.config = HybridConfig()
        self.fail = fail
        self.fail_vector = fail_vector
        self.recall_calls = 0

    def recall(
        self,
        query_text: str,
        cues: object,
        *,
        profile_id: str,
        vector_store: object,
        graph_store: object,
        embedder: object,
        activation_snapshot: object = None,
        session_id: str | None = None,
        now: float | None = None,
        surface: object = None,
    ) -> object:
        del graph_store, activation_snapshot, session_id, surface
        self.recall_calls += 1
        if self.fail:
            raise RuntimeError("retriever boom")
        vector_candidates = self._vector_track(query_text, cues, profile_id, vector_store, embedder, now)
        graph_candidates = self._graph_track(cues, profile_id)
        return hybrid_module._merge(vector_candidates, graph_candidates, config=self.config)

    def _vector_track(
        self,
        query_text: str,
        cues: object,
        profile_id: str,
        vector_store: object,
        embedder: object,
        now: float | None,
    ) -> list[object]:
        if self.fail_vector:
            raise RuntimeError("vector track boom")
        embedding = embedder.embed(query_text)  # type: ignore[attr-defined]
        hits = vector_store.search(  # type: ignore[attr-defined]
            embedding.dense,
            embedding.sparse,
            ChunkFilter(profile_id=profile_id),
            self.config.vector_top_k,
        )
        query_cues = cues.cues if cues is not None else Cues()
        candidates: list[object] = []
        for hit in hits:
            chunk = hit.chunk
            overlap = hybrid_module._chunk_cue_overlap(query_cues, chunk)
            verdict = hybrid_module.evaluate_temporal(chunk.text, now)
            breakdown = hybrid_module.ScoreBreakdown(
                semantic=float(hit.similarity),
                cue_overlap=overlap,
                decay_weight=chunk.decay_weight,
                graph_centrality=0.0,
                cooccurrence=0.0,
                total=0.9,
            )
            candidates.append(
                hybrid_module.Candidate(
                    kind="chunk",
                    id=chunk.chunk_id,
                    source="vector",
                    item=chunk,
                    score=breakdown.total,
                    breakdown=breakdown,
                    expired_window=verdict.expired_window,
                )
            )
        return candidates

    def _graph_track(self, cues: object, profile_id: str) -> list[object]:
        return []


class _FakeService:
    def __init__(
        self,
        *,
        chunks: list[ChunkStamp] | None = None,
        residue_plan: list[bool] | None = None,
        residue_delay_s: float = 0.0,
        fail: str | None = None,
        skip_cue: bool = False,
        skip_residue: bool = False,
        hit_count: int = 2,
        search_delay_s: float = 0.0,
        enrich_delay_s: float = 0.0,
    ) -> None:
        self.chunks = (
            chunks
            if chunks is not None
            else [_chunk("c1", "alpha memory one"), _chunk("c2", "beta memory two")]
        )
        self._stores = SimpleNamespace(
            embed=_FakeEmbed(),
            meta=_FakeMeta(fail=(fail == "meta")),
            graph=_FakeGraph(),
            vector=_FakeVector(total=len(self.chunks)),
        )
        self._recall_view = _FakeView(
            self.chunks,
            hit_count=hit_count,
            search_delay_s=search_delay_s,
            enrich_delay_s=enrich_delay_s,
        )
        self._retriever = _FakeRetriever(fail=(fail == "retriever"), fail_vector=(fail == "vector_track"))
        self._assembler = Assembler()
        if fail == "cue":

            def _raise(*args: object, **kwargs: object) -> object:
                raise RuntimeError("cue boom")

            self._cues: object = SimpleNamespace(extract=_raise)
        else:
            self._cues = CueExtractor()
        self._residue_plan = list(residue_plan) if residue_plan is not None else [True]
        self._residue_index = 0
        self._residue_delay_s = residue_delay_s
        self._fail = fail
        self._skip_cue = skip_cue
        self._skip_residue = skip_residue
        self._serve_seq = 0
        self.recall_calls = 0
        self.record_hits_calls = 0
        self.record_served_calls = 0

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
    ) -> dict[str, object]:
        del top_k, budget
        self.recall_calls += 1
        if self._fail == "recall":
            raise RuntimeError("recall boom")
        if self._skip_cue:
            extracted = None
        else:
            extracted = self._cues.extract(  # type: ignore[attr-defined]
                query, host=host, project=project, time_bucket=time_bucket
            )
        recall_result = self._retriever.recall(
            query,
            extracted,
            profile_id=profile_id,
            vector_store=self._recall_view,
            graph_store=self._stores.graph,
            embedder=self._stores.embed,
            activation_snapshot=None,
            session_id=session_id,
            now=0.0,
            surface=RecallSurface.EXPLICIT,
        )
        context = self._assembler.assemble(
            recall_result,
            profile_id=profile_id,
            meta_store=self._stores.meta,
            vector_store=self._stores.vector,
            graph_store=self._stores.graph,
        )
        self._record_hits(context, surface=RecallSurface.EXPLICIT)
        serve_id = self._next_serve_id(profile_id, session_id)
        pairs = [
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
            pairs=pairs,
            query_hash="q",
        )
        payload: dict[str, object] = {
            "entries": [
                {"kind": entry.kind, "id": entry.id, "score": entry.score} for entry in context.entries
            ],
            "dropped_count": context.dropped_count,
            "budget_tokens": context.budget_tokens,
            "tokens_used": context.tokens_used,
        }
        if not self._skip_residue:
            payload["index_residue"] = self._index_residue(profile_id)
        return {"memory": payload}

    def _record_hits(self, context: object, **kwargs: object) -> None:
        self.record_hits_calls += 1
        if self._fail == "record_hits":
            raise RuntimeError("record_hits boom")

    def _record_served(self, **kwargs: object) -> None:
        self.record_served_calls += 1

    def _next_serve_id(self, profile_id: str, session_id: str | None) -> str:
        self._serve_seq += 1
        return f"serve-{self._serve_seq}"

    def _index_residue(self, profile_id: str) -> dict[str, object]:
        cached = self._residue_plan[min(self._residue_index, len(self._residue_plan) - 1)]
        self._residue_index += 1
        if self._fail == "index_residue":
            raise RuntimeError("index boom")
        if not cached and self._residue_delay_s > 0.0:
            time.sleep(self._residue_delay_s)
        return {"rows": [], "window_truncated": False, "cached": cached, "cache_age_s": 0.0}


def _measure(service: _FakeService, *, query: str = "query", probe_id: str = "p0") -> dict[str, object]:
    return ds.measure_recall(service, query, probe_id=probe_id, family="exact", repeat=0)


def _example_sample(
    *,
    probe_id: str = "p0",
    family: str = "exact",
    repeat: int | None = 0,
    residue_recomputed: bool = False,
    served_entries: int = 2,
    values: dict[str, float] | None = None,
) -> dict[str, object]:
    base = {name: 1.0 for name in ds.SEGMENTS}
    if values:
        base.update(values)
    return {
        "probe_id": probe_id,
        "family": family,
        "repeat": repeat,
        "route_ms": base["route_ms"],
        "served_entries": served_entries,
        "candidate_hits": 2,
        "cue_extract_calls": 1,
        "view_hits": 2,
        "hit_cue_overlap_calls": 2,
        "hit_temporal_calls": 2,
        "residue_recomputed": residue_recomputed,
        "segments_ms": base,
        "calls": {},
    }


def _wrapper_snapshot(service: _FakeService) -> dict[str, object]:
    def _ids(obj: object) -> dict[str, object]:
        payload = getattr(obj, "__dict__", None)
        if not isinstance(payload, dict):
            return {}
        result: dict[str, object] = {}
        for key, value in payload.items():
            result[str(key)] = type(value).__name__ if isinstance(value, (int, bool)) else id(value)
        return result

    return {
        "assembler": {name: id(Assembler.__dict__.get(name)) for name in _ASSEMBLER_WRAPPED},
        "hybrid": {name: id(getattr(hybrid_module, name)) for name in _HYBRID_WRAPPED},
        "assemble_estimate": id(assemble_module.estimate_tokens),
        "service": _ids(service),
        "cues": _ids(service._cues),
        "retriever": _ids(service._retriever),
        "view": _ids(service._recall_view),
        "embed": _ids(service._stores.embed),
        "meta": _ids(service._stores.meta),
    }


def test_module_docstring_names_sibling_instruments_and_ownership() -> None:
    doc = (ds.__doc__ or "").lower()
    for sibling in ("corpus_latency_profile", "latency_drilldown", "read_path_stages"):
        assert sibling in doc
    assert "12" in doc and "5" in doc
    assert "route-interior" in doc
    assert "reuse this one or stay slice-scoped" in doc
    assert "deliver" in doc


def test_segment_map_documents_nesting_and_exclusive_siblings() -> None:
    assert ds.ROUTE_SIBLINGS == (
        "cue_extract",
        "retrieve_total",
        "assemble_total",
        "record_hits",
        "record_served",
        "serve_id",
        "index_residue",
        "payload_rest",
    )
    assert ds.RETRIEVE_CHILDREN == ("vector_track", "graph_track", "merge")
    assert ds.CANDIDATE_SEGMENTS == ("view_shadow", "hit_cue_overlap", "hit_temporal", "embed_default")
    assert ds.ASSEMBLE_CORE_PARTS == (
        "assemble_pool_state",
        "assemble_dedup",
        "assemble_estimate",
        "assemble_select",
        "assemble_probe",
        "assemble_read_conflict",
        "assemble_entry",
    )
    assert len(ds.SEGMENTS) == len(set(ds.SEGMENTS))
    assert set(ds.SEGMENT_PARENTS) == set(ds.SEGMENTS)
    assert ds.SEGMENT_PARENTS["route_ms"] is None
    assert ds.SEGMENT_PARENTS["vector_track"] == "retrieve_total"
    assert ds.SEGMENT_PARENTS["graph_track"] == "retrieve_total"
    assert ds.SEGMENT_PARENTS["merge"] == "retrieve_total"
    assert ds.SEGMENT_PARENTS["view_shadow"] == "vector_track"
    assert ds.SEGMENT_PARENTS["assemble_profile_count"] == "assemble_total"
    assert ds.SEGMENT_PARENTS["assemble_core"] == "assemble_total"
    for part in ds.ASSEMBLE_CORE_PARTS:
        assert ds.SEGMENT_PARENTS[part] == "assemble_core"
    for name, parent in ds.SEGMENT_PARENTS.items():
        if name == "route_ms":
            continue
        assert parent in ds.SEGMENTS
    assert ds.EXCLUDED_FROM_COMPARISON == ("embed_default",)
    assert ds.FIXED_ASSEMBLE_SEGMENTS == ("assemble_profile_count",)


def test_measure_recall_attributes_route_interior_segments() -> None:
    service = _FakeService()

    sample = ds.measure_recall(service, "query", probe_id="p0", family="exact", repeat=0)

    segments = sample["segments_ms"]
    assert isinstance(segments, dict)
    assert set(segments) == set(ds.SEGMENTS)
    assert sample["cue_extract_calls"] == 1
    assert sample["view_hits"] == 2
    assert sample["served_entries"] == 2
    assert sample["candidate_hits"] == 2
    assert sample["hit_cue_overlap_calls"] == 2
    assert sample["hit_temporal_calls"] == 2
    assert sample["residue_recomputed"] is False
    calls = sample["calls"]
    assert isinstance(calls, dict)
    assert calls["cue_extract"] == 1
    assert calls["retrieve_total"] == 1
    assert calls["assemble_total"] == 1
    assert calls["view_shadow"] == 2
    assert calls["assemble_profile_count"] == 1
    assert calls["assemble_entry"] == 2
    assert calls["index_residue"] == 1
    assert segments["assemble_core"] == pytest.approx(
        segments["assemble_total"] - segments["assemble_profile_count"], abs=1e-9
    )
    other_siblings = sum(segments[name] for name in ds.ROUTE_SIBLINGS if name != "payload_rest")
    assert segments["payload_rest"] == pytest.approx(sample["route_ms"] - other_siblings, abs=1e-9)
    assert segments["route_ms"] >= segments["retrieve_total"] - 1e-6
    assert segments["route_ms"] >= segments["assemble_total"] - 1e-6
    assert segments["retrieve_total"] >= segments["vector_track"] - 1e-6
    assert segments["retrieve_total"] >= segments["merge"] - 1e-6


def test_cue_extract_excludes_shadow_extraction_and_self_checks() -> None:
    service = _FakeService()

    sample = ds.measure_recall(service, "query", probe_id="p0", family="exact", repeat=0)

    assert service._recall_view.shadow_calls >= 1
    assert service._recall_view.enriched_calls == 2
    assert sample["cue_extract_calls"] == 1
    assert sample["view_hits"] == 2
    calls = sample["calls"]
    assert isinstance(calls, dict)
    assert calls["cue_extract"] == 1
    assert calls["view_shadow"] == 2
    segments = sample["segments_ms"]
    assert isinstance(segments, dict)
    assert segments["view_shadow"] >= 0.0

    silent = _FakeService(skip_cue=True)
    with pytest.raises(RuntimeError, match="cue_extract self-check"):
        ds.measure_recall(silent, "query", probe_id="p0", family="exact", repeat=0)


def test_view_shadow_excludes_inner_search_time() -> None:
    service = _FakeService(search_delay_s=0.05)

    sample = ds.measure_recall(service, "query", probe_id="p0", family="exact", repeat=0)

    segments = sample["segments_ms"]
    assert segments["vector_track"] >= 40.0
    assert segments["view_shadow"] < segments["vector_track"] / 2
    assert segments["view_shadow"] < 20.0
    assert sample["view_hits"] == 2
    assert sample["calls"]["view_shadow"] == 2


def test_view_shadow_accumulates_per_hit_enriched_and_view_hits() -> None:
    service = _FakeService(hit_count=3, enrich_delay_s=0.01)

    sample = ds.measure_recall(service, "query", probe_id="p0", family="exact", repeat=0)

    segments = sample["segments_ms"]
    assert service._recall_view.enriched_calls == 3
    assert sample["view_hits"] == 3
    assert sample["calls"]["view_shadow"] == 3
    assert segments["view_shadow"] >= 20.0
    assert segments["route_ms"] >= segments["view_shadow"]


@pytest.mark.parametrize("fail", ["cue", "retriever", "vector_track", "meta", "record_hits", "index_residue"])
def test_wrappers_restore_on_exception(fail: str) -> None:
    service = _FakeService(fail=fail)
    before = _wrapper_snapshot(service)

    with pytest.raises(RuntimeError):
        ds.measure_recall(service, "query", probe_id="p0", family="exact", repeat=0)

    assert _wrapper_snapshot(service) == before
    assert "_enriched" not in service._recall_view.__dict__
    assert service._recall_view._enriched.__func__ is _FakeView._enriched


def test_residue_tagging_and_all_sample_aggregation() -> None:
    cached_sample = _measure(_FakeService(residue_plan=[True]))
    recomputed_sample = _measure(_FakeService(residue_plan=[False]))
    assert cached_sample["residue_recomputed"] is False
    assert recomputed_sample["residue_recomputed"] is True

    samples = [
        _example_sample(residue_recomputed=True, values={"index_residue": 100.0, "route_ms": 110.0}),
        _example_sample(residue_recomputed=True, values={"index_residue": 200.0, "route_ms": 210.0}),
        _example_sample(residue_recomputed=False, values={"index_residue": 10.0, "route_ms": 15.0}),
        _example_sample(residue_recomputed=False, values={"index_residue": 20.0, "route_ms": 25.0}),
        _example_sample(residue_recomputed=False, values={"index_residue": 30.0, "route_ms": 35.0}),
    ]

    aggregate = ds.aggregate_segments(samples)
    assert aggregate["index_residue"]["samples"] == 5
    assert aggregate["index_residue"]["p50_ms"] == 30.0
    assert aggregate["route_ms"]["samples"] == 5

    block = ds.residue_block(samples)
    assert block["judged_statistic"] == "all_samples_no_exclusion"
    assert block["all_samples"] == 5
    assert block["recomputed_samples"] == 2
    assert block["recompute_free_samples"] == 3
    free = block["recompute_free_segments"]
    assert free["index_residue"]["samples"] == 3
    assert free["index_residue"]["p50_ms"] == 20.0
    assert free["route_ms"]["p50_ms"] == 25.0
    assert free["index_residue"]["max_ms"] == 30.0


def test_aggregate_p50_p95_and_per_served() -> None:
    samples = [
        _example_sample(
            served_entries=served,
            values={
                "route_ms": route,
                "assemble_total": 10.0,
                "assemble_profile_count": 4.0,
                "assemble_core": 6.0,
            },
        )
        for route, served in zip(
            [10.0, 20.0, 30.0, 40.0, 50.0],
            [1, 1, 2, 2, 2],
            strict=True,
        )
    ]

    aggregate = ds.aggregate_segments(samples)
    route = aggregate["route_ms"]
    assert route["samples"] == 5
    assert route["p50_ms"] == 30.0
    assert route["p95_ms"] == 50.0
    assert route["mean_ms"] == 30.0
    assert route["max_ms"] == 50.0

    many = [_example_sample(values={"route_ms": float(value)}) for value in range(1, 21)]
    many_stats = ds.aggregate_segments(many)["route_ms"]
    assert many_stats["p50_ms"] == 11.0
    assert many_stats["p95_ms"] == 19.0

    per_served = ds.per_served_block(samples)
    assert per_served["served_entries"]["p50_ms"] == 2.0
    delivery = per_served["delivery_per_served_entry_ms"]
    assert delivery["samples"] == 5
    assert delivery["max_ms"] == 6.0
    ratio = per_served["segment_ratio"]["route_ms"]
    assert ratio["samples"] == 5
    assert ratio["p50_ms"] == 20.0


def _install_run_arm_fakes(
    monkeypatch: pytest.MonkeyPatch,
    service: _FakeService,
    *,
    queries: tuple[str, ...] = ("alpha", "beta"),
) -> None:
    state = SimpleNamespace(memory=service, stores=service._stores)

    class _FakeRig:
        def __init__(self, home: Path) -> None:
            self.home = home
            self.state = state

        def __enter__(self) -> _FakeRig:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    planned = [
        SimpleNamespace(probe_id=f"p{index}", family="exact", query=query, source_chunk_id=f"c{index + 1}")
        for index, query in enumerate(queries)
    ]

    def _fake_plan(chunks: list[ChunkStamp], rng: object, cuts: object, *, probes: int) -> SimpleNamespace:
        assert probes == len(planned)
        return SimpleNamespace(probes=planned, selected={})

    monkeypatch.setattr(ds, "_clean_boot_artifacts", lambda home: [])
    monkeypatch.setattr(ds, "_require_manifest_root", lambda home: None)
    monkeypatch.setattr(ds, "_stage_models", lambda home: {"mode": "test", "source": None})
    monkeypatch.setattr(ds, "_config_toml", lambda home, url: f'baseurl = "{url}"\n')
    monkeypatch.setattr(ds, "_home_scope", lambda home: nullcontext())
    monkeypatch.setattr(ds, "SweepRig", _FakeRig)
    monkeypatch.setattr(ds, "_page_all", lambda store: service.chunks)
    monkeypatch.setattr(ds, "_plan_probes", _fake_plan)
    monkeypatch.setattr(ds, "_spare_loopback_port", lambda: 18080)
    monkeypatch.setattr(
        ds,
        "load_block",
        lambda: {
            "timestamp": "2026-12-31T00:00:00Z",
            "concurrent_sessions": 1,
            "free_ram_bytes": 4096,
            "load_percentage": 12.5,
        },
    )
    monkeypatch.setattr(ds, "code_rev", lambda: "test-rev")
    monkeypatch.setattr(
        ds,
        "process_rss",
        lambda: {
            "supported": True,
            "peak_working_set_bytes": 111111,
            "private_bytes": 222222,
            "peak_private_bytes": 333333,
            "source": "test-probe",
        },
    )


def test_run_arm_schema_cold_start_embed_cache_and_residue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _FakeService(
        residue_plan=[True, False, False, True, True, True, True],
        residue_delay_s=0.02,
    )
    _install_run_arm_fakes(monkeypatch, service)
    home = tmp_path / "home"
    home.mkdir()

    record = ds.run_arm(home, arm="main", label="baseline-main", seed=7, probes=2, repeats=2)

    assert record["kind"] == "delivery-segments-arm"
    assert record["schema_version"] == 1
    assert record["arm"] == "main"
    assert record["label"] == "baseline-main"
    assert record["code_rev"] == "test-rev"
    assert record["harness_sha256"] == hashlib.sha256(Path(ds.__file__).read_bytes()).hexdigest()
    assert record["seed"] == 7
    assert record["probes"] == 2
    assert record["repeats"] == 2
    assert record["warmup_passes"] == 1
    assert isinstance(record["query_digest"], str) and len(record["query_digest"]) == 64
    assert record["config"] == {
        "top_k": 8,
        "budget_tokens": 800,
        "vector_top_k": 24,
        "min_decay": 0.4,
        "min_similarity": 0.45,
    }
    assert record["copy_shape"] == {
        "rows": 2,
        "table_version": 7,
        "live_fragments": 3,
        "tombstones_served": 5,
        "tombstones_all": 9,
        "live_bytes": 1234,
    }
    assert record["load"] == {
        "timestamp": "2026-12-31T00:00:00Z",
        "concurrent_sessions": 1,
        "free_ram_bytes": 4096,
        "load_percentage": 12.5,
    }
    assert record["rss"] == {
        "supported": True,
        "peak_working_set_bytes": 111111,
        "private_bytes": 222222,
        "peak_private_bytes": 333333,
        "source": "test-probe",
    }
    assert record["pristine"] is None
    embed_cache = record["embed_cache"]
    assert embed_cache["swapped"] is True
    assert embed_cache["queries"] == 2
    assert embed_cache["hits"] == 6
    assert embed_cache["misses"] == 0

    samples = record["samples"]
    assert len(samples) == 4
    assert [sample["probe_id"] for sample in samples] == ["p0", "p0", "p1", "p1"]
    assert [sample["repeat"] for sample in samples] == [0, 1, 0, 1]
    assert all(sample["repeat"] is not None for sample in samples)
    cold_start = record["cold_start"]
    assert cold_start is not None
    assert cold_start["probe_id"] == "p0"
    assert cold_start["repeat"] is None
    assert cold_start["residue_recomputed"] is False
    assert [sample["residue_recomputed"] for sample in samples] == [True, False, False, False]
    assert service.recall_calls == 6

    segments = record["segments"]
    assert set(segments) == set(ds.SEGMENTS)
    assert all(segments[name]["samples"] == 4 for name in ds.SEGMENTS)
    residue = record["residue"]
    assert residue["judged_statistic"] == "all_samples_no_exclusion"
    assert residue["all_samples"] == 4
    assert residue["recomputed_samples"] == 1
    assert residue["recompute_free_samples"] == 3
    free_segments = residue["recompute_free_segments"]
    assert free_segments["route_ms"]["samples"] == 3
    assert free_segments["index_residue"]["samples"] == 3
    assert segments["index_residue"]["max_ms"] > free_segments["index_residue"]["max_ms"]
    assert segments["index_residue"]["mean_ms"] > free_segments["index_residue"]["mean_ms"]
    disclosure_text = " ".join(record["disclosures"]).lower()
    assert "rss" in disclosure_text
    assert "peak private" in disclosure_text
    assert "current private" in disclosure_text
    assert "no http socket" in disclosure_text
    assert "temp" in disclosure_text
    assert record["disclosures"]
    assert isinstance(record["per_served"]["delivery_per_served_entry_ms"], dict)
    assert json.loads(json.dumps(record))["label"] == "baseline-main"

    embed = service._stores.embed
    assert "embed" not in vars(embed)
    embed.embed("after")
    assert embed.calls == ["alpha", "beta", "after"]
    config_text = (home / "config.toml").read_text(encoding="utf-8")
    assert ":18080" in config_text


def test_process_rss_probe_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    real = ds.process_rss()
    assert set(real) == {
        "supported",
        "peak_working_set_bytes",
        "private_bytes",
        "peak_private_bytes",
        "source",
    }
    assert isinstance(real["supported"], bool)
    assert real["peak_working_set_bytes"] is None or isinstance(real["peak_working_set_bytes"], int)
    assert real["private_bytes"] is None or isinstance(real["private_bytes"], int)
    assert real["peak_private_bytes"] is None or isinstance(real["peak_private_bytes"], int)
    assert real["source"] is None or isinstance(real["source"], str)
    if os.name == "nt" or sys.platform.startswith("linux"):
        expected_source = "windows_getprocessmemoryinfo" if os.name == "nt" else "linux_proc_status"
        assert real["supported"] is True
        assert isinstance(real["peak_working_set_bytes"], int) and real["peak_working_set_bytes"] > 0
        assert isinstance(real["private_bytes"], int) and real["private_bytes"] > 0
        assert real["source"] == expected_source

    monkeypatch.setattr(ds, "_rss_probe", lambda: ("windows_getprocessmemoryinfo", 1000, 2000, 3000))
    supported = ds.process_rss()
    assert supported == {
        "supported": True,
        "peak_working_set_bytes": 1000,
        "private_bytes": 2000,
        "peak_private_bytes": 3000,
        "source": "windows_getprocessmemoryinfo",
    }
    assert isinstance(supported["peak_working_set_bytes"], int)
    assert isinstance(supported["private_bytes"], int)
    assert isinstance(supported["peak_private_bytes"], int)

    monkeypatch.setattr(ds, "_rss_probe", lambda: (None, None, None, None))
    unsupported = ds.process_rss()
    assert unsupported == {
        "supported": False,
        "peak_working_set_bytes": None,
        "private_bytes": None,
        "peak_private_bytes": None,
        "source": None,
    }
    assert any("rss" in disclosure.lower() for disclosure in ds.DISCLOSURES)


def test_protocol_constants_pinned_and_default_arm_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert ds.SEED == 20261127
    assert ds.PROBES == 12
    assert ds.REPEATS == 5
    assert ds.WARMUP_PASSES == 1
    assert ds.PAIRS == 3

    service = _FakeService(residue_plan=[True])
    queries = tuple(f"q{index}" for index in range(12))
    _install_run_arm_fakes(monkeypatch, service, queries=queries)
    home = tmp_path / "home"
    home.mkdir()

    record = ds.run_arm(home, arm="main")

    assert record["probes"] == 12
    assert record["repeats"] == 5
    assert record["warmup_passes"] == 1
    assert record["warmup_recalls"] == 12
    assert len(record["samples"]) == 60
    assert service.recall_calls == 72
    assert record["segments"]["route_ms"]["samples"] == 60


def test_pristine_validation_preserves_working_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = _FakeService()
    _install_run_arm_fakes(monkeypatch, service)
    home = tmp_path / "home"
    home.mkdir()
    sentinel = home / "sentinel.txt"
    sentinel.write_text("keep", encoding="utf-8")
    missing = tmp_path / "missing-pristine"
    out_dir = tmp_path / "paired-out"

    with pytest.raises(RuntimeError, match="pristine"):
        ds.run_arm(home, arm="main", probes=1, repeats=1, pristine=missing)
    assert sentinel.read_text(encoding="utf-8") == "keep"

    with pytest.raises(RuntimeError, match="pristine"):
        ds.run_arm(home, arm="main", probes=1, repeats=1, pristine=home)
    assert sentinel.read_text(encoding="utf-8") == "keep"

    with pytest.raises(RuntimeError, match="pristine"):
        ds.run_paired(out_dir=out_dir, home=home, pristine=missing, pairs=1)
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert not out_dir.exists()

    with pytest.raises(RuntimeError, match="pristine"):
        ds.run_paired(out_dir=out_dir, home=home, pristine=home, pairs=1)
    assert sentinel.read_text(encoding="utf-8") == "keep"
    assert not out_dir.exists()


def test_cli_arm_writes_artifact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: list[dict[str, object]] = []
    record = {
        "kind": "delivery-segments-arm",
        "label": "baseline-main",
        "arm": "main",
        "samples": [],
    }

    def _fake_run_arm(home: Path, **kwargs: object) -> dict[str, object]:
        captured.append({"home": home, **kwargs})
        return dict(record)

    monkeypatch.setattr(ds, "run_arm", _fake_run_arm)
    out_dir = tmp_path / "artifacts"

    exit_code = ds.main(
        [
            "arm",
            "--home",
            str(tmp_path / "home"),
            "--out",
            str(out_dir),
            "--arm",
            "main",
            "--label",
            "baseline-main",
            "--seed",
            "7",
            "--probes",
            "2",
            "--repeats",
            "1",
        ]
    )

    assert exit_code == 0
    assert len(captured) == 1
    assert captured[0]["home"] == tmp_path / "home"
    assert captured[0]["arm"] == "main"
    assert captured[0]["label"] == "baseline-main"
    assert captured[0]["seed"] == 7
    assert captured[0]["probes"] == 2
    assert captured[0]["repeats"] == 1
    artifact = out_dir / "arm-baseline-main.json"
    assert artifact.is_file()
    assert json.loads(artifact.read_text(encoding="utf-8")) == record


def test_refuses_frozen_repo_eval_home_installed_runtime_and_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eval_trees = ds._repository_eval_trees()
    assert eval_trees
    eval_home = eval_trees[0] / "corpus-baseline-home"
    with pytest.raises(RuntimeError, match="eval tree"):
        ds.refuse_home(eval_home)
    with pytest.raises(RuntimeError, match="eval tree"):
        ds.refuse_home(eval_home / "nested")
    installed = Path.home() / ".mnemoseed-local"
    with pytest.raises(RuntimeError, match="installed runtime"):
        ds.refuse_home(installed)
    with pytest.raises(RuntimeError, match="installed runtime"):
        ds.refuse_home(installed / "nested")
    with pytest.raises(RuntimeError, match="installed runtime"):
        ds.refuse_source(installed)

    seen: list[Path] = []
    monkeypatch.setattr(ds, "_require_copy_home", lambda home: seen.append(home))
    assert ds.refuse_home(tmp_path) == tmp_path.resolve()
    assert seen == [tmp_path]

    assert ds.refuse_port(18080) == 18080
    with pytest.raises(RuntimeError, match="7788"):
        ds.refuse_port(ds.RESERVED_PORT)
    with pytest.raises(RuntimeError, match="7788"):
        ds._resolve_port(ds.RESERVED_PORT)

    ports = iter([7788, 18080])
    monkeypatch.setattr(ds, "_spare_loopback_port", lambda: next(ports))
    assert ds._spare_port() == 18080
    monkeypatch.setattr(ds, "_spare_loopback_port", lambda: 7788)
    with pytest.raises(RuntimeError, match="7788"):
        ds._spare_port()

    source_dir = tmp_path / "source"
    source_dir.mkdir()
    assert ds.refuse_source(source_dir) == source_dir.resolve()

    out_dir = tmp_path / "out"
    with pytest.raises(RuntimeError, match="eval tree"):
        ds.main(["arm", "--home", str(eval_home), "--out", str(out_dir)])
    with pytest.raises(RuntimeError, match="installed runtime"):
        ds.main(["arm", "--home", str(installed), "--out", str(out_dir)])
    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(RuntimeError, match="7788"):
        ds.main(["arm", "--home", str(home), "--out", str(out_dir), "--port", "7788"])
    assert not (home / "config.toml").exists()
    assert not out_dir.exists()

    with pytest.raises(SystemExit):
        ds.main(["arm", "--out", str(out_dir)])
    with pytest.raises(SystemExit):
        ds.main(["arm", "--home", str(home), "--source", str(source_dir), "--out", str(out_dir)])


def test_cli_arm_rejects_source_with_pristine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    called: list[Path] = []
    monkeypatch.setattr(ds, "_prepare_copy", lambda path: called.append(path))
    source = tmp_path / "source"
    source.mkdir()
    pristine = tmp_path / "pristine"
    pristine.mkdir()
    out_dir = tmp_path / "out"

    with pytest.raises(RuntimeError, match="pristine"):
        ds.main(
            [
                "arm",
                "--source",
                str(source),
                "--pristine",
                str(pristine),
                "--out",
                str(out_dir),
            ]
        )

    assert called == []
    assert not out_dir.exists()


def test_note_residue_ors_across_calls() -> None:
    collector = ds._Collector()
    ds._note_residue(collector, {"cached": False})
    ds._note_residue(collector, {"cached": True})
    assert collector.residue_recomputed is True

    clean = ds._Collector()
    ds._note_residue(clean, {"cached": True})
    ds._note_residue(clean, {"cached": True})
    assert clean.residue_recomputed is False


def test_residue_flag_across_calls_and_index_residue_self_check() -> None:
    service = _FakeService(residue_plan=[False, True, False])
    flags = [
        ds.measure_recall(service, "query", probe_id="p0", family="exact", repeat=0)["residue_recomputed"]
        for _ in range(3)
    ]
    assert flags == [True, False, True]

    silent = _FakeService(skip_residue=True)
    with pytest.raises(RuntimeError, match="index_residue self-check"):
        ds.measure_recall(silent, "query", probe_id="p0", family="exact", repeat=0)


def _synthetic_arm(
    *,
    label: str,
    arm: str,
    pair: int | None,
    route_values: list[float],
) -> dict[str, object]:
    samples = [
        _example_sample(values={"route_ms": value, "index_residue": value / 10.0}) for value in route_values
    ]
    return {
        "kind": "delivery-segments-arm",
        "schema_version": 1,
        "label": label,
        "arm": arm,
        "pair": pair,
        "code_rev": f"rev-{arm}",
        "harness_sha256": "harness-sha",
        "samples": samples,
    }


def test_paired_schedule_command_and_artifact_schema(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert ds.build_schedule(3) == [
        ("main", "branch"),
        ("branch", "main"),
        ("main", "branch"),
    ]
    assert ds.build_schedule(1) == [("main", "branch")]

    command = ds.build_arm_command(
        python="python",
        home=Path("C:/home"),
        pristine=Path("C:/pristine"),
        out=Path("C:/out"),
        arm="main",
        label="pair1-main",
        seed=7,
        probes=2,
        repeats=1,
        pair=1,
    )
    assert command[:4] == ["python", "-m", "mnemoseed_local.eval.delivery_segments", "arm"]
    options = {command[index]: command[index + 1] for index in range(4, len(command) - 1, 2)}
    assert options["--home"] == str(Path("C:/home"))
    assert options["--pristine"] == str(Path("C:/pristine"))
    assert options["--out"] == str(Path("C:/out"))
    assert options["--arm"] == "main"
    assert options["--label"] == "pair1-main"
    assert options["--seed"] == "7"
    assert options["--probes"] == "2"
    assert options["--repeats"] == "1"
    assert options["--pair"] == "1"

    out_dir = tmp_path / "paired-out"
    source = tmp_path / "source"
    source.mkdir()
    home = tmp_path / "work-home"
    home.mkdir()
    pristine = tmp_path / "pristine"
    pristine.mkdir()
    monkeypatch.setattr(
        ds,
        "_prepare_copy",
        lambda path: {
            "source_home": str(path),
            "home": str(home),
            "pristine": str(pristine),
            "file_count": 1,
            "total_bytes": 1,
            "elapsed_seconds": 0.0,
        },
    )

    def _fake_subprocess(command: list[str], *, tree: Path | None) -> None:
        del tree
        options = {command[index]: command[index + 1] for index in range(4, len(command) - 1, 2)}
        arm = options["--arm"]
        label = options["--label"]
        pair = int(options["--pair"]) if "--pair" in options else None
        route_values = [10.0, 20.0, 30.0] if arm == "main" else [12.0, 22.0, 32.0]
        record = _synthetic_arm(label=label, arm=arm, pair=pair, route_values=route_values)
        target = Path(options["--out"])
        target.mkdir(parents=True, exist_ok=True)
        (target / f"arm-{label}.json").write_text(json.dumps(record), encoding="utf-8")

    monkeypatch.setattr(ds, "_run_arm_subprocess", _fake_subprocess)

    paired = ds.run_paired(
        source=source,
        out_dir=out_dir,
        pairs=3,
        main_tree=tmp_path / "main-tree",
        branch_tree=tmp_path / "branch-tree",
        python="python",
        seed=7,
        probes=1,
        repeats=1,
    )

    assert paired["kind"] == "delivery-segments-paired"
    assert paired["schema_version"] == 1
    assert paired["schedule"] == [
        {"pair": 1, "order": ["main", "branch"]},
        {"pair": 2, "order": ["branch", "main"]},
        {"pair": 3, "order": ["main", "branch"]},
    ]
    labels = [arm["label"] for arm in paired["arms"]]
    assert labels == [
        "pair1-main",
        "pair1-branch",
        "pair2-branch",
        "pair2-main",
        "pair3-main",
        "pair3-branch",
        "same-session-main",
    ]
    assert paired["same_session_main"]["label"] == "same-session-main"
    assert (out_dir / "paired.json").is_file()
    summary_path = out_dir / "summary.json"
    assert summary_path.is_file()
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["kind"] == "delivery-segments-summary"
    assert summary["pairs"] == 3
    assert len(summary["per_pair"]) == 3
    assert summary["per_pair"][0]["segments"]["route_ms"]["main"]["p50_ms"] == 20.0
    assert summary["per_pair"][0]["segments"]["route_ms"]["branch"]["p50_ms"] == 22.0
    assert summary["per_pair"][0]["segments"]["route_ms"]["delta_p50_ms"] == 2.0
    assert "embed_default" in summary["excluded_from_comparison"]


def test_summarize_pairs_aggregation_and_cli_summary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    records = [
        _synthetic_arm(label="pair1-main", arm="main", pair=1, route_values=[10.0, 20.0, 30.0]),
        _synthetic_arm(label="pair1-branch", arm="branch", pair=1, route_values=[15.0, 25.0, 35.0]),
        _synthetic_arm(label="pair2-main", arm="main", pair=2, route_values=[12.0, 22.0, 32.0]),
        _synthetic_arm(label="pair2-branch", arm="branch", pair=2, route_values=[11.0, 21.0, 31.0]),
    ]

    summary = ds.summarize_arm_records(records)

    assert summary["kind"] == "delivery-segments-summary"
    assert summary["pairs"] == 2
    pair1 = summary["per_pair"][0]
    route1 = pair1["segments"]["route_ms"]
    assert route1["main"]["p50_ms"] == 20.0
    assert route1["main"]["p95_ms"] == 30.0
    assert route1["branch"]["p50_ms"] == 25.0
    assert route1["branch"]["p95_ms"] == 35.0
    assert route1["delta_p50_ms"] == 5.0
    assert route1["ratio_p50"] == pytest.approx(1.25)
    assert route1["delta_p95_ms"] == 5.0
    assert route1["ratio_p95"] == pytest.approx(35.0 / 30.0)
    pair2 = summary["per_pair"][1]
    assert pair2["segments"]["route_ms"]["delta_p50_ms"] == -1.0
    aggregate = summary["aggregate"]
    assert aggregate["main"]["route_ms"]["p50_ms"] == 20.0
    assert aggregate["branch"]["route_ms"]["p50_ms"] == 21.0
    pairs_agg = aggregate["pairs"]["route_ms"]
    assert pairs_agg["median_delta_p50_ms"] == 2.0
    assert pairs_agg["median_delta_p95_ms"] == 2.0
    assert summary["excluded_from_comparison"] == ["embed_default"]

    out_dir = tmp_path / "summary-out"
    out_dir.mkdir()
    for record in records:
        (out_dir / f"arm-{record['label']}.json").write_text(json.dumps(record), encoding="utf-8")
    assert ds.main(["summary", "--out", str(out_dir)]) == 0
    written = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert written["pairs"] == 2


def test_summarize_arm_records_rejects_duplicate_and_incomplete_pairs() -> None:
    main = _synthetic_arm(label="pair1-main", arm="main", pair=1, route_values=[10.0])
    duplicate = dict(main)
    duplicate["label"] = "pair1-main-again"
    with pytest.raises(RuntimeError, match="duplicate"):
        ds.summarize_arm_records([main, duplicate])
    with pytest.raises(RuntimeError, match="pair 1"):
        ds.summarize_arm_records([main])
    branch = _synthetic_arm(label="pair1-branch", arm="branch", pair=1, route_values=[12.0])
    extra = _synthetic_arm(label="pair1-extra", arm="extra", pair=1, route_values=[13.0])
    with pytest.raises(RuntimeError, match="pair 1"):
        ds.summarize_arm_records([main, branch, extra])
    auxiliary = _synthetic_arm(label="same-session-main", arm="main", pair=None, route_values=[11.0])
    summary = ds.summarize_arm_records([main, branch, auxiliary])
    assert summary["pairs"] == 1
    assert summary["auxiliary"][0]["label"] == "same-session-main"


def test_cli_paired_arg_mapping_and_no_same_session_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    home = tmp_path / "work-home"
    home.mkdir()
    pristine = tmp_path / "pristine"
    pristine.mkdir()
    out_dir = tmp_path / "paired-out"
    main_tree = tmp_path / "main-tree"
    branch_tree = tmp_path / "branch-tree"
    prepared: list[Path] = []
    runs: list[tuple[list[str], Path | None]] = []

    def _fake_prepare(path: Path) -> dict[str, object]:
        prepared.append(path)
        return {
            "source_home": str(path),
            "home": str(home),
            "pristine": str(pristine),
            "file_count": 1,
            "total_bytes": 1,
            "elapsed_seconds": 0.0,
        }

    def _fake_subprocess(command: list[str], *, tree: Path | None) -> None:
        runs.append((command, tree))
        options = {command[index]: command[index + 1] for index in range(4, len(command) - 1, 2)}
        label = options["--label"]
        arm = options["--arm"]
        pair = int(options["--pair"]) if "--pair" in options else None
        record = _synthetic_arm(label=label, arm=arm, pair=pair, route_values=[10.0, 20.0, 30.0])
        target = Path(options["--out"])
        target.mkdir(parents=True, exist_ok=True)
        (target / f"arm-{label}.json").write_text(json.dumps(record), encoding="utf-8")

    monkeypatch.setattr(ds, "_prepare_copy", _fake_prepare)
    monkeypatch.setattr(ds, "_run_arm_subprocess", _fake_subprocess)

    exit_code = ds.main(
        [
            "paired",
            "--source",
            str(source),
            "--out",
            str(out_dir),
            "--pairs",
            "1",
            "--main-tree",
            str(main_tree),
            "--branch-tree",
            str(branch_tree),
            "--python",
            "pybin",
            "--seed",
            "9",
            "--probes",
            "3",
            "--repeats",
            "2",
            "--no-same-session-main",
        ]
    )

    assert exit_code == 0
    assert prepared == [source]
    assert len(runs) == 2
    labels = []
    for command, tree in runs:
        options = {command[index]: command[index + 1] for index in range(4, len(command) - 1, 2)}
        labels.append(options["--label"])
        assert command[0] == "pybin"
        assert options["--arm"] in {"main", "branch"}
        assert options["--home"] == str(home)
        assert options["--pristine"] == str(pristine)
        assert options["--out"] == str(out_dir)
        assert options["--seed"] == "9"
        assert options["--probes"] == "3"
        assert options["--repeats"] == "2"
        assert options["--pair"] == "1"
        expected_tree = main_tree if options["--arm"] == "main" else branch_tree
        assert tree == expected_tree
    assert labels == ["pair1-main", "pair1-branch"]
    paired = json.loads((out_dir / "paired.json").read_text(encoding="utf-8"))
    assert paired["same_session_main"] is None
    assert paired["schedule"] == [{"pair": 1, "order": ["main", "branch"]}]
    assert paired["source"] == str(source)


def test_load_block_reports_the_documented_fields() -> None:
    block = ds.load_block()
    assert set(block) == {"timestamp", "concurrent_sessions", "free_ram_bytes", "load_percentage"}
    assert isinstance(block["timestamp"], str)
    assert block["concurrent_sessions"] is None or isinstance(block["concurrent_sessions"], int)
    assert block["free_ram_bytes"] is None or isinstance(block["free_ram_bytes"], int)
    assert block["load_percentage"] is None or isinstance(block["load_percentage"], (int, float))

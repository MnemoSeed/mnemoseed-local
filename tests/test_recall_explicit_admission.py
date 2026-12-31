"""PRD-593 S2: explicit recall admission through the daemon memory surface.

The explicit recall surface admits every stored chunk of the profile: decay is
a ranking term only and the consolidation marker is not an admission gate. The
active surfaces (focal pending scan) and the T3 reinforce endpoint keep their
floors, and explicit hits on sub-floor chunks rebound like any other hit.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from score_support import seed_score

from mnemoseed_local.config import Config, load_config
from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.schema.graph import GraphNode, NodeType
from mnemoseed_local.schema.stamp import (
    EXPLICIT_PIN_SOURCE,
    ChunkStamp,
    CognitiveTier,
    Cues,
    Provenance,
)
from mnemoseed_local.storage.drivers import lancedb_embedded, sqlite_graph, sqlite_meta
from mnemoseed_local.storage.drivers.synthetic_embedder import SyntheticEmbedder
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.ports import ChunkFilter, Page, StoredProfile
from mnemoseed_local.storage.registry import (
    EMBED_DRIVERS,
    GRAPH_DRIVERS,
    META_DRIVERS,
    VECTOR_DRIVERS,
    register,
)

_PROFILE = "default"
_EMBEDDER = SyntheticEmbedder(dimension=64)
_INGESTED_AT = 1_700_000_000.0
_QUERY = "LanternLedger keeps the nightly checkpoint vault at midnight"


@pytest.fixture(autouse=True)
def _ensure_real_drivers() -> None:
    for registry, cls in (
        (VECTOR_DRIVERS, lancedb_embedded.LanceDbEmbeddedStore),
        (GRAPH_DRIVERS, sqlite_graph.SqliteGraphDriver),
        (META_DRIVERS, sqlite_meta.SqliteMetaDriver),
        (EMBED_DRIVERS, SyntheticEmbedder),
    ):
        if not registry.contains(cls.info.name):
            register(registry)(cls)


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions = 64\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.graph.instances.isolated]\npath = "{(tmp_path / "isolated.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = 64\n'
        "[capture]\nauto_recall = true\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    return load_config(cfg)


@contextlib.contextmanager
def _memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    neutral: bool,
) -> Iterator[tuple[MemoryService, Stores, Config]]:
    config = _config(tmp_path, monkeypatch)
    stores = build_stores(config)
    stores.meta.upsert_profile(StoredProfile(profile_id=_PROFILE))
    service = MemoryService(stores, config, neutral=neutral)
    try:
        yield service, stores, config
    finally:
        service.close()
        asyncio.run(stores.close())


def _seed_chunk(
    stores: Stores,
    chunk_id: str,
    text: str,
    *,
    decay: float = 0.9,
    consolidated: bool = False,
    entities: tuple[str, ...] = (),
    source: str = "capture.session",
    session_id: str | None = "s1",
    turn: tuple[int, int] = (1, 2),
) -> str:
    embedding = _EMBEDDER.embed(text)
    stamp = ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=text,
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        cues=Cues(entities=list(entities)),
        provenance=Provenance(
            asserted_by="user" if source == EXPLICIT_PIN_SOURCE else "test-model",
            session_id=session_id,
            source=source,
            confidence=1.0,
        ),
        decay_weight=decay,
        last_reinforced=_INGESTED_AT,
        consolidated=False,
        ingested_at=_INGESTED_AT,
        turn_start=turn[0],
        turn_end=turn[1],
    )
    stores.vector.upsert_chunk(stamp, embedding.dense, embedding.sparse)
    seed_score(stores.scores, stamp)
    if consolidated:
        stores.vector.mark_consolidated([chunk_id])
    return chunk_id


def _seed_node(
    stores: Stores, node_id: str, statement: str, *, entities: tuple[str, ...], decay: float = 0.9
) -> str:
    node = GraphNode(
        node_id=node_id,
        profile_id=_PROFILE,
        node_type=NodeType.HABIT,
        entities=list(entities),
        props={"statement": statement},
        decay_weight=decay,
        confidence=0.9,
        provenance=Provenance(asserted_by="test-model", source="x", session_id="s1"),
        valid_from=100.0,
    )
    stores.graph.upsert_node(node)
    return node_id


def _served_ids(result: dict[str, object]) -> list[str]:
    memory = result["memory"]
    assert isinstance(memory, dict)
    entries = memory["entries"]
    assert isinstance(entries, list)
    return [entry["id"] for entry in entries]


def test_low_decay_consolidated_original_is_served_top_8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S2 fixture: a target at decay <= 0.05 AND consolidated stays recallable
    on the explicit surface when the query matches its text and overlaps its
    entity; decay ranks it, never gates it."""
    with _memory(tmp_path, monkeypatch, neutral=True) as (service, stores, _config_value):
        target = _seed_chunk(
            stores,
            "consolidated-low",
            _QUERY,
            decay=0.05,
            consolidated=True,
            entities=("LanternLedger",),
        )
        for index in range(9):
            _seed_chunk(
                stores,
                f"distractor-{index}",
                f"garden notes about soil and weather number {index}",
                decay=0.9,
            )
        assert stores.vector.get_chunk(target).consolidated is True
        assert stores.vector.get_chunk(target).decay_weight == pytest.approx(0.05)

        explain = service.explain(profile_id=_PROFILE, query=_QUERY)
        candidates = {candidate.id: candidate for candidate in explain.candidates}
        assert target in candidates
        assert candidates[target].rescued is False
        assert candidates[target].breakdown["decay_weight"] == pytest.approx(0.05)

        result = service.recall(profile_id=_PROFILE, query=_QUERY)
        entries = result["memory"]["entries"]
        ids = _served_ids(result)
        assert target in ids[:8]
        entry = next(item for item in entries if item["id"] == target)
        assert "rescued" not in entry["flags"]
        assert entry["provenance_source"] == "capture.session"


def test_explicit_low_decay_hit_rebounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A low-decay chunk served on the explicit surface refreshes its baseline
    and rebounds by the reinforcement bonus, not just usage counting."""
    with _memory(tmp_path, monkeypatch, neutral=False) as (service, stores, _config_value):
        target = _seed_chunk(stores, "low", _QUERY, decay=0.05, entities=("LanternLedger",))

        result = service.recall(profile_id=_PROFILE, query=_QUERY)
        service._flush_reinforcement()

        assert target in _served_ids(result)
        stored = stores.vector.get_chunk(target)
        assert stored.decay_weight == pytest.approx(0.15)
        assert stored.last_reinforced is not None
        assert stored.last_reinforced > _INGESTED_AT
        assert stored.last_reinforced == pytest.approx(time.time(), abs=60.0)
        score_row = stores.scores.get_many([target])[target]
        assert score_row.hit_count == 1


def test_t3_reinforce_keeps_the_floor_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The T3 consumption-evidence endpoint is not the explicit recall surface:
    a below-floor chunk counts usage but never rebounds there."""
    with _memory(tmp_path, monkeypatch, neutral=False) as (service, stores, _config_value):
        target = _seed_chunk(stores, "sunk", _QUERY, decay=0.05, entities=("LanternLedger",))

        assert service.reinforce(profile_id=_PROFILE, chunk_ids=[target], node_ids=[]) == {"status": "ok"}

        stored = stores.vector.get_chunk(target)
        assert stored.decay_weight == pytest.approx(0.05)
        assert stored.last_reinforced == pytest.approx(_INGESTED_AT)
        assert stores.scores.get_many([target])[target].hit_count == 1


def test_active_focal_surface_does_not_inject_low_decay_chunk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The T2 active surface keeps the focal floor: a decayed chunk never enters
    the waiting-slot selection while a decay-healthy sibling does; the default
    floors stay at their documented values."""
    with _memory(tmp_path, monkeypatch, neutral=False) as (service, stores, config):
        low = _seed_chunk(
            stores, "low-focal", "LanternLedger nightly checkpoint", decay=0.05, entities=("LanternLedger",)
        )
        healthy = _seed_chunk(
            stores, "healthy-focal", "LanternLedger keeps backups", decay=0.9, entities=("LanternLedger",)
        )
        assert config.capture.auto_recall_focal_floor == pytest.approx(0.5)
        assert config.capture.auto_recall_budget_chars == 2400
        assert service.retriever.config.min_decay == pytest.approx(0.4)
        assert service.retriever.config.min_similarity == pytest.approx(0.45)

        service.note_user_prompt(_PROFILE, "live-session", "what about LanternLedger?")
        pull = service.recall_pending(_PROFILE, "live-session", [])

        ids = [item["id"] for item in pull["items"]]
        assert healthy in ids
        assert low not in ids


def test_consolidated_reachability_sizing_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#576 sizing fixture: counts consolidated memories, including CJK prose,
    and classifies each as reachable through its original chunk, graph-only,
    or unreachable on the explicit recall surface. The fixture is reproducible
    run to run."""
    with _memory(tmp_path, monkeypatch, neutral=True) as (service, stores, _config_value):
        prose_text = "LanternLedger keeps the nightly checkpoint vault at midnight"
        low_text = "LanternLedger archives the weekly checkpoint manifest at dawn"
        cjk_text = "青灯账本在午夜保存每日检查点的保险库"
        cjk_unreachable_text = "花园笔记记录土壤与天气变化"
        cjk_unrelated_query = "火山岩石与河流地貌的地质变化"
        # Two merged memories whose prose matches their query: reachable through
        # the verbatim original even though both are consolidated.
        _seed_chunk(
            stores, "mem-prose", prose_text, decay=0.8, consolidated=True, entities=("LanternLedger",)
        )
        _seed_chunk(stores, "mem-low", low_text, decay=0.02, consolidated=True, entities=("LanternLedger",))
        # One merged memory whose prose is unrelated but whose graph node
        # carries the query entity: graph-only reachability.
        _seed_chunk(
            stores,
            "mem-graph-only",
            "Garden notes about weather and soil.",
            decay=0.8,
            consolidated=True,
        )
        _seed_node(stores, "node-graph-only", "LanternLedger checkpoint habit", entities=("LanternLedger",))
        # One merged memory with no matching prose, entity or graph path.
        _seed_chunk(
            stores,
            "mem-unreachable",
            "Garden notes about soil and rain.",
            decay=0.8,
            consolidated=True,
        )
        # CJK families: the exact Chinese query prose reaches its merged
        # original (similarity 1.0, no consolidated gate), while an unrelated
        # Chinese query leaves its merged original unreachable by query.
        _seed_chunk(stores, "mem-cjk-reachable", cjk_text, decay=0.8, consolidated=True)
        _seed_chunk(
            stores,
            "mem-cjk-unreachable",
            cjk_unreachable_text,
            decay=0.8,
            consolidated=True,
        )
        families = {
            "mem-prose": ("mem-prose", None, prose_text),
            "mem-low": ("mem-low", None, low_text),
            "mem-graph-only": ("mem-graph-only", "node-graph-only", "LanternLedger checkpoint"),
            "mem-unreachable": ("mem-unreachable", None, "completely unrelated question about rocks"),
            "mem-cjk-reachable": ("mem-cjk-reachable", None, cjk_text),
            "mem-cjk-unreachable": ("mem-cjk-unreachable", None, cjk_unrelated_query),
        }
        consolidated_rows = [
            chunk
            for chunk in stores.vector.list_chunks(
                ChunkFilter(profile_id=_PROFILE), Page(offset=0, limit=100)
            ).items
            if chunk.consolidated
        ]
        assert len(consolidated_rows) == len(families)

        def classify() -> dict[str, str]:
            outcomes: dict[str, str] = {}
            for memory_id, (chunk_id, node_id, query) in families.items():
                result = service.recall(profile_id=_PROFILE, query=query)
                memory = result["memory"]
                served = {entry["id"] for entry in memory["entries"]}
                if chunk_id in served:
                    outcomes[memory_id] = "reachable"
                elif node_id is not None and node_id in served:
                    outcomes[memory_id] = "graph_only"
                else:
                    outcomes[memory_id] = "unreachable"
            return outcomes

        first = classify()
        second = classify()
        assert first == second
        assert first == {
            "mem-prose": "reachable",
            "mem-low": "reachable",
            "mem-graph-only": "graph_only",
            "mem-unreachable": "unreachable",
            "mem-cjk-reachable": "reachable",
            "mem-cjk-unreachable": "unreachable",
        }
        assert set(first) == set(families)
        counts = {
            "total": len(families),
            "reachable": sum(1 for value in first.values() if value == "reachable"),
            "graph_only": sum(1 for value in first.values() if value == "graph_only"),
            "unreachable": sum(1 for value in first.values() if value == "unreachable"),
        }
        assert counts == {"total": 6, "reachable": 3, "graph_only": 1, "unreachable": 2}
        assert counts["reachable"] + counts["graph_only"] + counts["unreachable"] == counts["total"]

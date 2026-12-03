"""The wiring between the score store, the capture drain and the boot path.

The score store is only useful if something writes to it and something seeds it.
These oracles drive the real daemon: a drained turn must record its score row
without a second vector-table commit, a reinforcing drain must move the score
store while the vector table stands still, and the boot path must start the
seed.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import auth_support
import pytest
from fastapi.testclient import TestClient

from mnemoseed_local.config import load_config
from mnemoseed_local.schema.turn import HostId
from mnemoseed_local.storage.drivers import (
    bge_m3_onnx,
    lancedb_embedded,
    sqlite_graph,
    sqlite_meta,
    synthetic_embedder,
)
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.ports import ChunkFilter, Page
from mnemoseed_local.storage.registry import (
    EMBED_DRIVERS,
    GRAPH_DRIVERS,
    META_DRIVERS,
    VECTOR_DRIVERS,
    register,
)
from mnemoseed_local.storage.score_store import ScoreUpdate

PROFILE = "default"

_DRIVERS = (
    (VECTOR_DRIVERS, lancedb_embedded.LanceDbEmbeddedStore),
    (GRAPH_DRIVERS, sqlite_graph.SqliteGraphDriver),
    (META_DRIVERS, sqlite_meta.SqliteMetaDriver),
    (EMBED_DRIVERS, bge_m3_onnx.BgeM3OnnxEmbedder),
    (EMBED_DRIVERS, synthetic_embedder.SyntheticEmbedder),
)


@pytest.fixture(autouse=True)
def _ensure_registered() -> None:
    for registry, cls in _DRIVERS:
        if not registry.contains(cls.info.name):
            register(registry)(cls)
    yield


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions = 64\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.graph.instances.isolated]\npath = "{(tmp_path / "isolated.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = 64\n'
        "[dream.llm.dream]\n"
        'driver = "stub"\n'
        'model = "stub"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_PATH", cfg)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_DIR", tmp_path)
    monkeypatch.setattr("mnemoseed_local.dream.snapshot.CONFIG_DIR", tmp_path)
    return cfg


def _vector_cost(stores: Stores) -> dict[str, int]:
    """The vector table's on-disk cost: version, fragments, data files, bytes."""
    driver = stores.vector.inner
    stats = driver._table.stats()  # type: ignore[attr-defined]
    data_dir = Path(str(driver._uri)) / f"{driver.table_name}.lance" / "data"  # type: ignore[attr-defined]
    files = sorted(data_dir.glob("*.lance"))
    hint = json.loads((data_dir.parent / "_versions" / "latest_version_hint.json").read_text())
    return {
        "version": int(hint["version"]),
        "fragments": int(stats["fragment_stats"]["num_fragments"]),
        "data_files": len(files),
        "bytes": sum(path.stat().st_size for path in files),
    }


def _drain(client: TestClient, session_id: str, ts: float, text: str) -> None:
    response = client.post(
        "/ingest",
        json={
            "host": HostId.CLAUDE_CODE.value,
            "event": "user_prompt",
            "session_id": session_id,
            "profile_id": PROFILE,
            "ts": ts,
            "content": {"text": text},
        },
    )
    assert response.status_code == 202, response.text
    settled = client.post("/session/end", json={"session_id": session_id, "profile_id": PROFILE})
    assert settled.status_code == 200, settled.text


def _chunks(client: TestClient) -> list[Any]:
    return client.app.state.stores.vector.list_chunks(  # type: ignore[attr-defined]
        ChunkFilter(profile_id=PROFILE), Page(0, 50)
    ).items


def test_a_drained_turn_records_its_score_row_without_a_second_vector_commit(
    config_path: Path,
) -> None:
    """The captured chunk's score row is a SQLite write, not another Lance commit."""
    with auth_support.boot(config_path.parent) as client:
        stores = client.app.state.stores
        before = _vector_cost(stores)

        _drain(client, "sess-create", 1_000.0, "the deploy window is 02:00 UTC")

        after = _vector_cost(stores)
        chunks = _chunks(client)
        assert len(chunks) == 1
        chunk = chunks[0]
        row = stores.scores.get_many([chunk.chunk_id])[chunk.chunk_id]
        assert row.decay_weight == pytest.approx(1.0)
        assert row.last_reinforced == pytest.approx(chunk.ingested_at)
        # exactly one Lance commit — the chunk upsert; the score row added none
        assert after["version"] - before["version"] == 1
        assert after["data_files"] - before["data_files"] == 1
        assert after["fragments"] - before["fragments"] == 1
        assert after["bytes"] > before["bytes"]


def test_a_reinforcing_drain_moves_the_score_store_not_the_vector_table(
    config_path: Path,
) -> None:
    """A near-duplicate drain writes scores.db and leaves the vector table alone."""
    text = "the deploy window is 02:00 UTC"
    with auth_support.boot(config_path.parent) as client:
        stores = client.app.state.stores
        _drain(client, "sess-first", 1_000.0, text)
        chunk = _chunks(client)[0]
        # start below the ceiling so the capture rebound is observable
        stores.scores.apply(
            [
                ScoreUpdate(
                    chunk_id=chunk.chunk_id,
                    decay_weight=0.5,
                    last_reinforced=chunk.ingested_at,
                )
            ]
        )
        before = _vector_cost(stores)

        _drain(client, "sess-second", 2_000.0, text)

        after = _vector_cost(stores)
        rebound = stores.scores.get_many([chunk.chunk_id])[chunk.chunk_id]
        assert len(_chunks(client)) == 1
        assert after == before
        assert rebound.decay_weight == pytest.approx(0.6)
        assert rebound.last_reinforced > chunk.ingested_at


def test_the_boot_path_starts_the_score_seed(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seeding wire runs on boot; deleting it leaves the store unseeded."""
    calls: list[Stores] = []

    def recording(self: Stores) -> None:
        calls.append(self)
        return None

    monkeypatch.setattr(Stores, "start_score_seed", recording)

    with auth_support.boot(config_path.parent) as client:
        stores = client.app.state.stores
        assert calls == [stores]


def test_a_vector_layer_without_the_score_projection_warns_loudly(
    config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A driver that cannot project the score columns must not degrade silently."""
    monkeypatch.delattr(lancedb_embedded.LanceDbEmbeddedStore, "read_score_page", raising=False)

    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.factory"):
        stores = build_stores(load_config(config_path))

    assert "cannot project the score columns" in caplog.text
    assert stores.start_score_seed() is None

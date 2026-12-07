"""The stage instrument must name every step of the store seam and account for it.

The seam is one exact scan, but its cost is not one operation: admission, the
face ranking, the score join, the dynamic gate, hydration and fusion each read a
different store, and a decomposition that silently drops one of them publishes a
budget for a read path that does not exist. So the instrument names every stage,
the staged pass reproduces the production order step for step, and the stages
must add up to the measured ``search`` total within a small tolerance.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mnemoseed_local.config import RECALL_PATH_SPLIT, load_config
from mnemoseed_local.eval import read_path_stages as stages
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.factory import build_stores
from mnemoseed_local.storage.ports import ChunkFilter

_PROFILE = "alice"
_DIM = 8
_TOP_K = 20


def _stamp(chunk_id: str) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s1", source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=1.0,
    )


def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions={_DIM}\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = {_DIM}\n'
        f'[recall]\npath = "{RECALL_PATH_SPLIT}"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    stores = build_stores(load_config(cfg))
    driver = stores.vector.inner  # type: ignore[attr-defined]
    for index in range(6):
        vector = [0.0] * _DIM
        vector[index % _DIM] = 1.0
        driver.upsert_chunk(_stamp(f"c{index}"), vector, None)
    driver.select_recall_path(RECALL_PATH_SPLIT)
    return stores


def test_the_stages_name_every_step_and_sum_to_the_measured_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]
    chunk_filter = ChunkFilter(profile_id=_PROFILE, min_decay=0.4, pin_min_decay=0.15, consolidated=False)

    measured = driver.search(embedded.dense, embedded.sparse, chunk_filter, _TOP_K)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, chunk_filter, _TOP_K)

    assert set(staged.stages_ms) == set(stages.STAGES)
    assert list(staged.stages_ms) == list(stages.STAGES)
    assert [(hit.chunk.chunk_id, hit.similarity) for hit in staged.hits] == [
        (hit.chunk.chunk_id, hit.similarity) for hit in measured
    ]
    assert staged.within_tolerance(), staged.stages_ms


def test_the_report_declares_which_stage_dominates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stores = _boot(tmp_path, monkeypatch)
    record = stages.measure_stores(stores, rows=6, queries=3, repeats=1, probes=["body of c1"])

    assert record["dominant_stage"] in stages.STAGES
    assert set(record["stages"]) == set(stages.STAGES)
    assert record["sum_check"]["ok"] is True
    assert record["fidelity"]["mismatches"] == 0

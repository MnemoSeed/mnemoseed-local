"""The split read path refuses a store whose scores are only partly seeded.

Ranking on the score store cannot tell "never reinforced" from "row not copied
yet", so a partially seeded store would silently rank past the rows it cannot
weigh. That is a data-integrity state: it refuses, names itself, and says so
loudly — it never degrades into a narrower view.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from mnemoseed_local.config import Config, load_config
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.score_store import ScoreSeedIncompleteError, ScoreUpdate

_DIM = 8
_PROFILE = "alice"


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, path: str) -> Config:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions={_DIM}\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n'
        f'[recall]\npath = "{path}"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    return load_config(cfg)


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


@pytest.fixture
def seeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Stores, object]:
    """A store with four vector rows and a finished seed over them."""
    config = _config(tmp_path, monkeypatch, path="split")
    stores = build_stores(config)
    stamps = [_stamp(f"c{index}") for index in range(4)]
    for stamp in stamps:
        stores.vector.inner.upsert_chunk(stamp, [1.0] + [0.0] * (_DIM - 1), None)  # type: ignore[attr-defined]
    assert stores.score_source is not None
    stores.scores.seed(stores.score_source)
    assert stores.scores.seed_state == "complete"
    assert stores.scores.count() == 4
    return stores, stamps


def test_a_partially_seeded_store_refuses_the_split_path(
    seeded: tuple[Stores, object], caplog: pytest.LogCaptureFixture
) -> None:
    """Two of four rows scored: refusal, named, and logged at ERROR."""
    stores, _stamps = seeded
    # The state a crashed seed leaves behind: rows missing, flag never finished.
    stores.scores._conn().execute(  # noqa: SLF001 - fixture surgery
        "DELETE FROM chunk_score WHERE chunk_id IN ('c2', 'c3')"
    )
    stores.scores._conn().execute(  # noqa: SLF001 - fixture surgery
        "UPDATE score_meta SET value = 'running' WHERE key = 'seed_state'"
    )
    assert stores.scores.count() == 2
    assert stores.scores.seed_state == "running"

    with caplog.at_level(logging.ERROR, logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        with pytest.raises(ScoreSeedIncompleteError):
            stores.vector.inner.select_recall_path("split")  # type: ignore[attr-defined]

    assert any(record.levelno == logging.ERROR for record in caplog.records), "the refusal must be loud"


def test_the_boot_refuses_the_split_path_on_a_partial_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate is on the boot path too: a stack never silently serves split."""
    config = _config(tmp_path, monkeypatch, path="legacy")
    stores = build_stores(config)
    stamp = _stamp("c0")
    stores.vector.inner.upsert_chunk(stamp, [1.0] + [0.0] * (_DIM - 1), None)  # type: ignore[attr-defined]
    stores.scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=1.0, last_reinforced=1.0)])
    stores.scores._conn().execute(  # noqa: SLF001 - fixture surgery
        "INSERT INTO score_meta (key, value) VALUES ('seed_state', 'running') "
        "ON CONFLICT(key) DO UPDATE SET value = 'running'"
    )
    assert stores.scores.count() == 1 and stores.scores.seed_state == "running"

    with pytest.raises(ScoreSeedIncompleteError):
        build_stores(_config(tmp_path, monkeypatch, path="split"))


def test_a_complete_seed_engages_the_split_path(seeded: tuple[Stores, object]) -> None:
    stores, _stamps = seeded

    stores.vector.inner.select_recall_path("split")  # type: ignore[attr-defined]

    assert stores.recall_path == "split"
    assert stores.vector.inner.face is not None  # type: ignore[attr-defined]


def test_an_empty_store_engages_the_split_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing to rank past: a fresh home must not refuse its first boot."""
    config = _config(tmp_path, monkeypatch, path="split")
    stores = build_stores(config)
    assert stores.scores.count() == 0

    stores.vector.inner.select_recall_path("split")  # type: ignore[attr-defined]

    assert stores.recall_path == "split"


def test_a_rewritten_score_row_keeps_the_seed_gate_satisfied(seeded: tuple[Stores, object]) -> None:
    """The gate reads the flag, never a row count: rewrites must not close it."""
    stores, _stamps = seeded
    stores.scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=0.5, last_reinforced=1.0)])

    stores.vector.inner.select_recall_path("split")  # type: ignore[attr-defined]

    assert stores.recall_path == "split"


def test_the_refusal_names_the_recovery(seeded: tuple[Stores, object]) -> None:
    """A refusal an operator cannot act on is a wall, not a gate."""
    stores, _stamps = seeded
    stores.scores._conn().execute(  # noqa: SLF001 - fixture surgery
        "UPDATE score_meta SET value = 'running' WHERE key = 'seed_state'"
    )

    with pytest.raises(ScoreSeedIncompleteError) as refused:
        stores.vector.inner.select_recall_path("split")  # type: ignore[attr-defined]

    message = str(refused.value)
    assert 'boot once with [recall] path = "legacy"' in message
    assert 'path = "split" again' in message

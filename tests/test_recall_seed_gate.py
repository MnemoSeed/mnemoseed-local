"""The read path refuses a dataset whose score copy is only partly finished.

Ranking on the score store cannot tell "never reinforced" from "row not copied
yet", so a dataset that still carries its score columns and whose copy has not
finished would silently rank past the rows it cannot weigh. That is a
data-integrity state: it refuses, names itself, and says so loudly — it never
degrades into a narrower view.

A dataset that has been rebuilt has no columns left to copy: its score store is
the source of truth, missing rows resolve to their decay-curve default, and
nothing is pending, so nothing gates it.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from score_support import make_legacy_dataset

from mnemoseed_local.config import Config, load_config
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.factory import build_stores
from mnemoseed_local.storage.score_store import ScoreSeedIncompleteError, ScoreStore, ScoreUpdate

_DIM = 8
_PROFILE = "alice"


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, path: str = "split") -> Config:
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


def _legacy_home(tmp_path: Path, *, rows: int = 4) -> LanceDbEmbeddedStore:
    """A dataset of the previous release's shape, carrying `rows` scored rows."""
    uri = tmp_path / "chunks.lance"
    driver = LanceDbEmbeddedStore(uri=uri, dimensions=_DIM)
    for index in range(rows):
        driver.upsert_chunk(_stamp(f"c{index}"), [1.0] + [0.0] * (_DIM - 1), None)
    make_legacy_dataset(driver)
    for index in range(rows):
        driver._table.update(  # noqa: SLF001 - fixture surgery
            where=f"chunk_id = 'c{index}'",
            values={"decay_weight": 1.0, "last_reinforced": 1.0},
        )
    return LanceDbEmbeddedStore(uri=uri, dimensions=_DIM)


@pytest.fixture
def seeded(tmp_path: Path) -> tuple[ScoreStore, LanceDbEmbeddedStore]:
    """A legacy-shaped store with four vector rows and a finished copy over them."""
    legacy = _legacy_home(tmp_path)
    assert legacy.vector_schema_version == 1
    scores = ScoreStore(tmp_path / "scores.db")
    scores.seed(legacy)
    assert scores.seed_state == "complete"
    assert scores.count() == 4
    legacy.attach_scores(scores)
    return scores, legacy


def test_a_partially_copied_dataset_refuses_the_read_path(
    seeded: tuple[ScoreStore, LanceDbEmbeddedStore], caplog: pytest.LogCaptureFixture
) -> None:
    """Two of four rows scored: refusal, named, and logged at ERROR."""
    scores, legacy = seeded
    # The state a crashed copy leaves behind: rows missing, flag never finished.
    scores._conn().execute(  # noqa: SLF001 - fixture surgery
        "DELETE FROM chunk_score WHERE chunk_id IN ('c2', 'c3')"
    )
    scores._conn().execute(  # noqa: SLF001 - fixture surgery
        "UPDATE score_meta SET value = 'running' WHERE key = 'seed_state'"
    )
    assert scores.count() == 2
    assert scores.seed_state == "running"

    with caplog.at_level(logging.ERROR, logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        with pytest.raises(ScoreSeedIncompleteError):
            legacy.select_recall_path("split")

    assert any(record.levelno == logging.ERROR for record in caplog.records), "the refusal must be loud"


def test_the_boot_refuses_a_dataset_whose_copy_never_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate is on the boot path too: a stack never silently serves unscored rows."""
    legacy = _legacy_home(tmp_path, rows=1)
    scores = ScoreStore(tmp_path / "scores.db")
    try:
        scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=1.0, last_reinforced=1.0)])
        scores._conn().execute(  # noqa: SLF001 - fixture surgery
            "INSERT INTO score_meta (key, value) VALUES ('seed_state', 'running') "
            "ON CONFLICT(key) DO UPDATE SET value = 'running'"
        )
        assert scores.count() == 1 and scores.seed_state == "running"
    finally:
        scores.close()
    assert legacy.row_count == 1

    with pytest.raises(ScoreSeedIncompleteError):
        build_stores(_config(tmp_path, monkeypatch))


def test_a_finished_copy_engages_the_read_path(seeded: tuple[ScoreStore, LanceDbEmbeddedStore]) -> None:
    _scores, legacy = seeded

    legacy.select_recall_path("split")

    assert legacy.recall_path == "split"
    assert legacy.face is not None


def test_an_empty_dataset_engages_the_read_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing to rank past: a fresh home must not refuse its first boot."""
    config = _config(tmp_path, monkeypatch)
    stores = build_stores(config)
    assert stores.scores.count() == 0

    stores.vector.inner.select_recall_path("split")  # type: ignore[attr-defined]

    assert stores.recall_path == "split"


def test_a_rebuilt_dataset_never_waits_on_the_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A rebuilt dataset has no source left to copy, so no watermark gates it."""
    config = _config(tmp_path, monkeypatch)
    stores = build_stores(config)
    stamp = _stamp("c0")
    stores.vector.inner.upsert_chunk(  # type: ignore[attr-defined]
        stamp, [1.0] + [0.0] * (_DIM - 1), None
    )
    stores.scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=0.5, last_reinforced=1.0)])
    stores.scores._conn().execute(  # noqa: SLF001 - fixture surgery
        "INSERT INTO score_meta (key, value) VALUES ('seed_state', 'running') "
        "ON CONFLICT(key) DO UPDATE SET value = 'running'"
    )
    assert stores.scores.seed_state == "running"

    stores.vector.inner.select_recall_path("split")  # type: ignore[attr-defined]

    assert stores.recall_path == "split"


def test_a_rewritten_score_row_keeps_the_gate_satisfied(
    seeded: tuple[ScoreStore, LanceDbEmbeddedStore],
) -> None:
    """The gate reads the flag, never a row count: rewrites must not close it."""
    scores, legacy = seeded
    scores.apply([ScoreUpdate(chunk_id="c0", decay_weight=0.5, last_reinforced=1.0)])

    legacy.select_recall_path("split")

    assert legacy.recall_path == "split"


def test_the_refusal_names_the_migration(seeded: tuple[ScoreStore, LanceDbEmbeddedStore]) -> None:
    """A refusal an operator cannot act on is a wall, not a gate."""
    scores, legacy = seeded
    scores._conn().execute(  # noqa: SLF001 - fixture surgery
        "UPDATE score_meta SET value = 'running' WHERE key = 'seed_state'"
    )

    with pytest.raises(ScoreSeedIncompleteError) as refused:
        legacy.select_recall_path("split")

    message = str(refused.value)
    assert "mnemoseed-local migrate" in message
    assert "scores.db" in message

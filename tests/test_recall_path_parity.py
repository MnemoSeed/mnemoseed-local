"""Dual-path discipline: the read path is chosen once, recorded, and paired.

``[recall] path`` is a startup-scope, file-only switch. Three things must hold
while both paths exist: the boot reads it once and logs it, the status surface
reports it, and the recall layer serves the same result on either path.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from mnemoseed_local.config import load_config
from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.factory import build_stores
from mnemoseed_local.storage.ports import ChunkFilter

_PROFILE = "alice"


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


def _config(tmp_path: Path, *, path: str) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions=8\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n'
        f'[recall]\npath = "{path}"\n',
        encoding="utf-8",
    )
    return cfg


def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, path: str) -> tuple[object, MemoryService]:
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    config = load_config(_config(tmp_path, path=path))
    stores = build_stores(config)
    service = MemoryService(stores, config)
    return stores, service


def test_the_boot_logs_the_read_path_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="mnemoseed_local.storage.factory"):
        stores, _service = _boot(tmp_path, monkeypatch, path="split")

    lines = [record.message for record in caplog.records if "recall read path" in record.getMessage()]
    assert lines == ["recall read path: split"]
    assert stores.vector.inner.recall_path == "split"  # type: ignore[attr-defined]


def test_the_legacy_path_leaves_the_store_unwired_for_a_face(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores, _service = _boot(tmp_path, monkeypatch, path="legacy")
    driver = stores.vector.inner  # type: ignore[attr-defined]

    assert driver.recall_path == "legacy"
    assert driver.face is None


def test_the_driver_counts_its_face_builds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stores, _service = _boot(tmp_path, monkeypatch, path="split")
    driver = stores.vector.inner  # type: ignore[attr-defined]

    assert driver.face_rebuilds == 1


def test_both_paths_serve_the_same_recall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The parity suite's core: one corpus, one query set, both paths."""
    stores, service = _boot(tmp_path, monkeypatch, path="legacy")
    for text in (
        "we settled the AtlasDb indexing strategy after that long review",
        "the AtlasDb ingestion queue drops duplicate turns before draining",
        "lunch was noodles and a long walk afterwards",
        "the vector kernel split moves scores into their own store",
    ):
        service.remember(profile_id=_PROFILE, text=text)
    queries = (
        "AtlasDb indexing strategy",
        "vector kernel scores store",
        "ingestion queue duplicate turns",
    )
    legacy = [
        [entry["id"] for entry in service.recall(profile_id=_PROFILE, query=query)["memory"]["entries"]]
        for query in queries
    ]

    # The split path refuses a store whose seed flag is unfinished; the boot
    # seeding marks it, so this fixture does what a boot does.
    assert stores.score_source is not None
    stores.scores.seed(stores.score_source)
    stores.vector.inner.select_recall_path("split")  # type: ignore[attr-defined]
    split = [
        [entry["id"] for entry in service.recall(profile_id=_PROFILE, query=query)["memory"]["entries"]]
        for query in queries
    ]

    assert split == legacy


def test_the_status_surface_reports_the_read_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`mnemoseed-local status` reads /healthz, so the path must be on it."""
    import auth_support

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(home / "chunks.lance").as_posix()}"\ndimensions=8\n'
        f'[storage.graph]\npath = "{(home / "cortex.db").as_posix()}"\n'
        f'[storage.graph.instances.isolated]\npath = "{(home / "isolated.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(home / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n'
        '[dream.llm.dream]\ndriver = "stub"\nmodel = "stub"\n'
        '[recall]\npath = "split"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)

    with auth_support.boot(home) as client:
        health = client.get("/healthz")
        assert health.status_code == 200, health.text
        assert health.json()["recall"]["path"] == "split"
        assert health.json()["recall"]["face"]["state"] == "serving"


def test_a_split_whose_face_cannot_build_reports_the_served_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Status must never claim split while the direct scan is serving."""
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    def never_builds(self: object) -> object:
        raise RuntimeError("simulated face build failure")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_build_face", never_builds)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    config = load_config(_config(tmp_path, path="split"))
    stores = build_stores(config)

    assert config.recall.path == "split"
    assert stores.recall_path == "legacy"
    assert stores.vector.inner.recall_path == "legacy"  # type: ignore[attr-defined]


def test_a_failed_face_build_is_retried_on_the_read_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A downgrade lasts until the next read, never for the process's lifetime."""
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    clock = [1000.0]
    failures = [1]

    real_build = LanceDbEmbeddedStore._build_face

    def flaky(self):  # type: ignore[no-untyped-def]
        if failures[0] > 0:
            failures[0] -= 1
            raise RuntimeError("simulated transient build failure")
        return real_build(self)

    monkeypatch.setattr(LanceDbEmbeddedStore, "_build_face", flaky)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    config = load_config(_config(tmp_path, path="split"))
    stores = build_stores(config)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    clock[0] = driver._clock()  # anchor to the clock the failed build used
    driver._clock = lambda: clock[0]  # type: ignore[method-assign]
    driver.upsert_chunk(_stamp("c00"), [1.0] + [0.0] * 7, None)
    assert stores.recall_path == "legacy"

    clock[0] += 5.0
    hits = driver.search([1.0] + [0.0] * 7, None, ChunkFilter(profile_id=_PROFILE), 5)

    assert [hit.chunk.chunk_id for hit in hits] == ["c00"]
    assert stores.recall_path == "split"


def test_a_failed_build_backs_off_instead_of_retrying_every_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store that cannot build must not pay a rebuild attempt per read."""
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    clock = [1000.0]
    attempts = [0]

    def never_builds(self: object) -> object:
        attempts[0] += 1
        raise RuntimeError("simulated face build failure")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_build_face", never_builds)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    config = load_config(_config(tmp_path, path="split"))
    stores = build_stores(config)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    clock[0] = driver._clock()  # anchor to the clock the failed build used
    driver._clock = lambda: clock[0]  # type: ignore[method-assign]

    for _ in range(3):
        driver.search([1.0] + [0.0] * 7, None, ChunkFilter(profile_id=_PROFILE), 5)
        clock[0] += 0.2

    assert attempts[0] == 1, f"retried {attempts[0]} times within the backoff window"
    assert stores.recall_state["face"]["state"] == "degraded"
    assert stores.recall_state["face"]["retry_in_s"] > 0

    # The backoff expires and the next read tries again; the delay has doubled.
    clock[0] += 2.0
    driver.search([1.0] + [0.0] * 7, None, ChunkFilter(profile_id=_PROFILE), 5)
    assert attempts[0] == 2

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
from mnemoseed_local.storage.factory import build_stores

_PROFILE = "alice"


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
        assert health.json()["recall"] == {"path": "split"}

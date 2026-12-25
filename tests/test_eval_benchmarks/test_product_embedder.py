from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from bench_support import write_model_cache

from mnemoseed_local.eval.benchmarks import models
from mnemoseed_local.eval.benchmarks.errors import ModelCacheError
from mnemoseed_local.eval.realcorpus_recall.neutral import MODEL_FILE_NAMES


def _bge_module() -> Any:
    import mnemoseed_local.storage.drivers.bge_m3_onnx as bge

    return bge


def test_product_embedder_identity_pins_driver_tokenizer_and_tree(tmp_path: Path) -> None:
    model_dir = write_model_cache(tmp_path / "models")
    identity = models.product_embedder_identity(model_dir)
    tree = models.model_tree_sha256(model_dir)
    assert models.TOKENIZER_FILE == "tokenizer.json"
    assert identity.driver == "bge_m3_onnx"
    assert identity.pooling == "cls"
    assert identity.dtype == "float32"
    assert identity.truncation is True
    assert identity.max_length == 1024
    assert identity.task_prefix == ""
    assert identity.embedder_model_version == f"bge_m3_onnx@{tree[:16]}"
    tokenizer_sha = hashlib.sha256((model_dir / models.TOKENIZER_FILE).read_bytes()).hexdigest()
    assert identity.tokenizer_identity == f"sha256:{tokenizer_sha}"
    assert identity.to_dict()["embedder_model_version"] == identity.embedder_model_version


def test_build_product_embedder_rejects_missing_file_before_driver_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_dir = write_model_cache(tmp_path / "seeded")
    missing = MODEL_FILE_NAMES[0]
    (model_dir / missing).unlink()
    constructed: list[dict[str, Any]] = []

    class Boom:
        def __init__(self, **kwargs: Any) -> None:
            constructed.append(kwargs)
            raise AssertionError("driver must not be constructed when seeded files are missing")

    monkeypatch.setattr(_bge_module(), "BgeM3OnnxEmbedder", Boom)
    with pytest.raises(ModelCacheError, match=missing):
        models.build_product_embedder(model_dir)
    assert constructed == []


def test_build_product_embedder_construction_uses_seeded_dir_without_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_dir = write_model_cache(tmp_path / "seeded")
    calls: list[dict[str, Any]] = []

    class StubEmbedder:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(kwargs)

    def _no_network(*args: object, **kwargs: object) -> object:
        raise AssertionError("network access is forbidden during embedder construction")

    monkeypatch.setattr(_bge_module(), "BgeM3OnnxEmbedder", StubEmbedder)
    monkeypatch.setattr("httpx.get", _no_network)
    monkeypatch.setattr("httpx.stream", _no_network)
    embedder, identity = models.build_product_embedder(model_dir)
    assert isinstance(embedder, StubEmbedder)
    assert calls == [{"model_dir": model_dir, "max_length": 1024}]
    assert identity == models.product_embedder_identity(model_dir)


def test_product_provider_uses_seeded_model_dir_and_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_dir = write_model_cache(tmp_path / "seeded")
    calls: list[dict[str, Any]] = []

    class StubEmbedder:
        def __init__(self, **kwargs: Any) -> None:
            calls.append(kwargs)

    monkeypatch.setattr(_bge_module(), "BgeM3OnnxEmbedder", StubEmbedder)
    tree = models.model_tree_sha256(model_dir)
    seed = models.SeedReport(
        source_dir=tmp_path,
        model_dir=model_dir,
        model_tree_sha256=tree,
        embedder_model_version=f"bge_m3_onnx@{tree[:16]}",
        files=MODEL_FILE_NAMES,
    )
    embedder, identity = models.product_provider(SimpleNamespace(seed=seed))
    assert isinstance(embedder, StubEmbedder)
    assert calls == [{"model_dir": model_dir, "max_length": 1024}]
    assert identity.driver == "bge_m3_onnx"
    assert identity.embedder_model_version == seed.embedder_model_version
    assert identity.truncation is True


def test_product_identity_rejects_missing_tokenizer(tmp_path: Path) -> None:
    model_dir = write_model_cache(tmp_path / "seeded")
    (model_dir / "tokenizer.json").unlink()
    with pytest.raises(ModelCacheError, match="tokenizer"):
        models.product_embedder_identity(model_dir)

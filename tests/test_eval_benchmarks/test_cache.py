from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from bench_support import FakeEmbedder

from mnemoseed_local.eval.benchmarks.cache import EvalEmbeddingCache
from mnemoseed_local.eval.benchmarks.errors import CacheError


def _cache(tmp_path: Path, embedder: FakeEmbedder, **overrides: Any) -> EvalEmbeddingCache:
    params: dict[str, Any] = {
        "cache_dir": tmp_path / "embedding-cache",
        "embedder_model_version": "fake_embedder@0123456789abcdef",
        "driver": "fake_embedder",
        "pooling": "mean",
        "dtype": "float32",
        "tokenizer_identity": "fake-tokenizer-v1",
        "truncation": False,
        "max_length": 64,
        "task_prefix": "",
    }
    params.update(overrides)
    return EvalEmbeddingCache(embedder, **params)


def test_cache_miss_then_hit_matches_direct_embedding(tmp_path: Path) -> None:
    embedder = FakeEmbedder({"alpha": [0.1, 0.2, 0.3, 0.4]}, sparse=True)
    cache = _cache(tmp_path, embedder)
    direct = FakeEmbedder({"alpha": [0.1, 0.2, 0.3, 0.4]}, sparse=True).embed("alpha")

    first = cache.embed("alpha")
    assert first.dense == direct.dense
    assert first.sparse == direct.sparse
    assert len(embedder.calls) == 1
    assert cache.stats_snapshot()["misses"] == 1
    assert cache.stats_snapshot()["hits"] == 0

    second = cache.embed("alpha")
    assert second == first
    assert len(embedder.calls) == 1
    assert cache.stats_snapshot()["hits"] == 1

    reloaded = _cache(tmp_path, FakeEmbedder(strict_vectors=True))
    cached = reloaded.embed("alpha")
    assert cached == direct
    assert reloaded.stats_snapshot()["hits"] == 1


def test_batch_embeds_only_missing_unique_texts_and_preserves_order(tmp_path: Path) -> None:
    embedder = FakeEmbedder({"a": [1.0, 0.0, 0.0, 0.0], "b": [0.0, 1.0, 0.0, 0.0]}, sparse=True)
    cache = _cache(tmp_path, embedder)
    results = cache.embed_batch(["a", "b", "a"])
    assert [result.dense for result in results] == [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [1.0, 0.0, 0.0, 0.0],
    ]
    assert embedder.calls == [["a", "b"]]
    assert cache.stats_snapshot()["misses"] == 2
    assert cache.stats_snapshot()["hits"] == 1

    second = cache.embed_batch(["b", "a"])
    assert [result.dense for result in second] == [[0.0, 1.0, 0.0, 0.0], [1.0, 0.0, 0.0, 0.0]]
    assert len(embedder.calls) == 1
    assert cache.stats_snapshot()["hits"] == 3


def test_cache_key_changes_with_every_semantic_component(tmp_path: Path) -> None:
    base_embedder = FakeEmbedder()
    base = _cache(tmp_path, base_embedder)
    key = base.key_for("alpha")
    assert key != _cache(
        tmp_path, FakeEmbedder(), embedder_model_version="fake_embedder@fedcba9876543210"
    ).key_for("alpha")
    assert key != _cache(tmp_path, FakeEmbedder(), driver="other_driver").key_for("alpha")
    assert key != _cache(tmp_path, FakeEmbedder(), pooling="cls").key_for("alpha")
    assert key != _cache(tmp_path, FakeEmbedder(), dtype="float16").key_for("alpha")
    assert key != _cache(tmp_path, FakeEmbedder(), tokenizer_identity="other-tokenizer").key_for("alpha")
    assert key != _cache(tmp_path, FakeEmbedder(), truncation=True).key_for("alpha")
    assert key != _cache(tmp_path, FakeEmbedder(), max_length=512).key_for("alpha")
    assert key != base.key_for("alpha!")
    assert key == _cache(tmp_path, FakeEmbedder(), task_prefix="query: ").key_for("alpha")


def test_task_prefix_is_recorded_but_not_semantic(tmp_path: Path) -> None:
    plain = _cache(tmp_path, FakeEmbedder(), task_prefix="")
    prefixed = _cache(tmp_path, FakeEmbedder(), task_prefix="query: ")
    assert plain.key_for("alpha") == prefixed.key_for("alpha")
    assert prefixed.stats_snapshot()["task_prefix"] == "query: "
    assert plain.stats_snapshot()["task_prefix"] == ""


def test_cache_records_hold_no_business_state_or_raw_text(tmp_path: Path) -> None:
    embedder = FakeEmbedder()
    cache = _cache(tmp_path, embedder)
    cache.embed("secret raw text")
    files = list((tmp_path / "embedding-cache").rglob("*.json"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    record = json.loads(text)
    assert "secret raw text" not in text
    assert set(record) <= {"key", "key_parts", "embedding", "meta"}
    assert set(record["embedding"]) == {"dense", "sparse"}
    allowed_key_parts = {
        "embedder_model_version",
        "driver",
        "pooling",
        "dtype",
        "tokenizer_identity",
        "truncation",
        "normalized_text_sha256",
        "raw_text_sha256",
        "max_length",
    }
    assert set(record["key_parts"]) == allowed_key_parts
    for marker in ("profile", "profile_id", "session", "chunk", "query", "qid"):
        assert marker not in record["key_parts"]
        assert marker not in record["embedding"]


@pytest.mark.parametrize("field", ["key", "key_parts"])
def test_cache_record_key_or_parts_mismatch_raises_cache_error(tmp_path: Path, field: str) -> None:
    cache = _cache(tmp_path, FakeEmbedder())
    cache.embed("alpha")
    record_path = next((tmp_path / "embedding-cache").rglob("*.json"))
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if field == "key":
        record["key"] = "0" * 64
    else:
        record["key_parts"]["driver"] = "tampered-driver"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(CacheError, match="mismatch"):
        _cache(tmp_path, FakeEmbedder()).embed("alpha")


def test_cache_stats_reports_counts_and_timing_snapshot(tmp_path: Path) -> None:
    cache = _cache(tmp_path, FakeEmbedder())
    assert cache.stats_snapshot()["hits"] == 0
    cache.embed("one")
    cache.embed("one")
    cache.embed("two")
    stats = cache.stats_snapshot()
    assert stats["misses"] == 2
    assert stats["hits"] == 1
    assert stats["writes"] == 2
    assert stats["entries"] == 2
    assert stats["miss_ms"] >= 0.0
    assert stats["hit_ms"] >= 0.0
    assert stats["max_length"] == 64

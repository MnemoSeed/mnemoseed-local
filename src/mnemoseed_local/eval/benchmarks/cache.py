"""Evaluation-only embedding cache around the product embedder contract.

The cache stores one small JSON file per key under a two-character shard
directory. Hit accounting counts every requested text served without calling
the embedder, including repeated occurrences of a text inside the same batch;
misses count the unique uncached texts actually sent to the embedder.
"""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.benchmarks.errors import CacheError
from mnemoseed_local.eval.benchmarks.hashing import canonical_json, sha256_text
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, load_strict_json
from mnemoseed_local.eval.realcorpus_recall.normalize import text_sha256
from mnemoseed_local.storage.ports import EmbeddingResult, SparseVector
from mnemoseed_local.util.atomic_file import write_text_atomically

KEY_FIELDS = (
    "embedder_model_version",
    "driver",
    "pooling",
    "dtype",
    "tokenizer_identity",
    "truncation",
    "normalized_text_sha256",
    "raw_text_sha256",
    "max_length",
)


def _embedding_payload(result: EmbeddingResult) -> dict[str, Any]:
    dense = [float(value) for value in result.dense]
    sparse: dict[str, Any] | None = None
    if result.sparse is not None:
        sparse = {
            "indices": [int(index) for index in result.sparse.indices],
            "values": [float(value) for value in result.sparse.values],
        }
    return {"dense": dense, "sparse": sparse}


def _embedding_result(payload: object, key: str) -> EmbeddingResult:
    if not isinstance(payload, dict) or set(payload) != {"dense", "sparse"}:
        raise CacheError(f"cache record embedding malformed: {key}")
    dense = payload.get("dense")
    if not isinstance(dense, list) or not dense:
        raise CacheError(f"cache record dense vector malformed: {key}")
    values: list[float] = []
    for value in dense:
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(float(value)):
            raise CacheError(f"cache record dense value malformed: {key}")
        values.append(float(value))
    raw_sparse = payload.get("sparse")
    if raw_sparse is None:
        return EmbeddingResult(dense=values)
    if not isinstance(raw_sparse, dict) or set(raw_sparse) != {"indices", "values"}:
        raise CacheError(f"cache record sparse vector malformed: {key}")
    indices = raw_sparse.get("indices")
    sparse_values = raw_sparse.get("values")
    if not isinstance(indices, list) or not isinstance(sparse_values, list):
        raise CacheError(f"cache record sparse vector malformed: {key}")
    if len(indices) != len(sparse_values):
        raise CacheError(f"cache record sparse vector length mismatch: {key}")
    converted_indices: list[int] = []
    converted_values: list[float] = []
    for index, value in zip(indices, sparse_values, strict=True):
        if isinstance(index, bool) or not isinstance(index, int):
            raise CacheError(f"cache record sparse index malformed: {key}")
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(float(value)):
            raise CacheError(f"cache record sparse value malformed: {key}")
        converted_indices.append(index)
        converted_values.append(float(value))
    return EmbeddingResult(
        dense=values,
        sparse=SparseVector(indices=tuple(converted_indices), values=tuple(converted_values)),
    )


class EvalEmbeddingCache:
    """Cache keyed by model, driver, tokenizer, truncation, text hash, and max length."""

    def __init__(
        self,
        embedder: Any,
        *,
        cache_dir: Path,
        embedder_model_version: str,
        driver: str,
        pooling: str,
        dtype: str,
        tokenizer_identity: str,
        truncation: bool,
        max_length: int,
        task_prefix: str = "",
    ) -> None:
        self._embedder = embedder
        self._cache_dir = Path(cache_dir)
        self._embedder_model_version = embedder_model_version
        self._driver = driver
        self._pooling = pooling
        self._dtype = dtype
        self._tokenizer_identity = tokenizer_identity
        self._truncation = truncation
        self._max_length = max_length
        self._task_prefix = task_prefix
        self._hits = 0
        self._misses = 0
        self._writes = 0
        self._entries = 0
        self._hit_ms = 0.0
        self._miss_ms = 0.0

    def key_parts(self, text: str) -> dict[str, Any]:
        return {
            "embedder_model_version": self._embedder_model_version,
            "driver": self._driver,
            "pooling": self._pooling,
            "dtype": self._dtype,
            "tokenizer_identity": self._tokenizer_identity,
            "truncation": self._truncation,
            "normalized_text_sha256": text_sha256(text),
            "raw_text_sha256": sha256_text(text),
            "max_length": self._max_length,
        }

    def key_for(self, text: str) -> str:
        return sha256_text(canonical_json(self.key_parts(text)))

    def _record_path(self, key: str) -> Path:
        return self._cache_dir / key[:2] / f"{key}.json"

    def _read(self, key: str, parts: dict[str, Any]) -> EmbeddingResult | None:
        path = self._record_path(key)
        if not path.is_file():
            return None
        try:
            record = load_strict_json(path)
        except InvalidRun as exc:
            raise CacheError(f"cache record invalid: {path.name}: {exc}") from exc
        if not isinstance(record, dict) or set(record) != {"key", "key_parts", "embedding", "meta"}:
            raise CacheError(f"cache record malformed: {path.name}")
        if record.get("key") != key or record.get("key_parts") != parts:
            raise CacheError(f"cache record key mismatch: {path.name}")
        return _embedding_result(record.get("embedding"), key)

    def _write(self, key: str, parts: dict[str, Any], result: EmbeddingResult) -> None:
        record = {
            "key": key,
            "key_parts": parts,
            "embedding": _embedding_payload(result),
            "meta": {"task_prefix": self._task_prefix, "max_length": self._max_length},
        }
        try:
            write_text_atomically(
                self._record_path(key),
                canonical_json(record) + "\n",
            )
        except (OSError, ValueError, TypeError) as exc:
            raise CacheError(f"cannot write cache record: {exc}") from exc
        self._writes += 1
        self._entries += 1

    def embed(self, text: str) -> EmbeddingResult:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: Sequence[str]) -> list[EmbeddingResult]:
        sequence = list(texts)
        parts_by_key: dict[str, dict[str, Any]] = {}
        keys: list[str] = []
        for text in sequence:
            parts = self.key_parts(text)
            key = sha256_text(canonical_json(parts))
            parts_by_key[key] = parts
            keys.append(key)

        resolved: dict[str, EmbeddingResult] = {}
        missing: list[str] = []
        missing_texts: list[str] = []
        seen_missing: set[str] = set()
        hit_count = 0
        for key, text in zip(keys, sequence, strict=True):
            if key in resolved:
                hit_count += 1
                continue
            started = time.perf_counter()
            cached = self._read(key, parts_by_key[key])
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            if cached is not None:
                self._hit_ms += elapsed_ms
                resolved[key] = cached
                hit_count += 1
                continue
            if key in seen_missing:
                hit_count += 1
                continue
            seen_missing.add(key)
            missing.append(key)
            missing_texts.append(text)

        if missing_texts:
            started = time.perf_counter()
            outputs = list(self._embedder.embed_batch(missing_texts))
            missing_ms = (time.perf_counter() - started) * 1000.0
            self._miss_ms += missing_ms
            if len(outputs) != len(missing_texts):
                raise CacheError("embedder returned a mismatched batch length")
            self._misses += len(missing_texts)
            for key, output in zip(missing, outputs, strict=True):
                result = (
                    output
                    if isinstance(output, EmbeddingResult)
                    else _embedding_result(
                        {"dense": list(output.dense), "sparse": _sparse_payload(output)}, key
                    )
                )
                resolved[key] = result
                self._write(key, parts_by_key[key], result)

        self._hits += hit_count
        return [resolved[key] for key in keys]

    def stats_snapshot(self) -> dict[str, Any]:
        return {
            "hits": self._hits,
            "misses": self._misses,
            "writes": self._writes,
            "entries": self._entries,
            "miss_ms": self._miss_ms,
            "hit_ms": self._hit_ms,
            "max_length": self._max_length,
            "task_prefix": self._task_prefix,
            "embedder_model_version": self._embedder_model_version,
            "driver": self._driver,
            "pooling": self._pooling,
            "dtype": self._dtype,
            "tokenizer_identity": self._tokenizer_identity,
            "truncation": self._truncation,
        }


def _sparse_payload(output: Any) -> dict[str, Any] | None:
    sparse = getattr(output, "sparse", None)
    if sparse is None:
        return None
    return {
        "indices": [int(index) for index in sparse.indices],
        "values": [float(value) for value in sparse.values],
    }

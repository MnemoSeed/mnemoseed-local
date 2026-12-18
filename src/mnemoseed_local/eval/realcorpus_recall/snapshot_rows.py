from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import struct
from dataclasses import dataclass
from typing import Any

from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.score_digest import score_digest
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.version_gate import StorageMarker

_U32_MAX = (1 << 32) - 1
_U64_MAX = (1 << 64) - 1
_TABLE_NAME = "chunks"
_BATCH_SIZE = 512
_VECTOR_HEADER = b"MNEMOSEED-VECTORS/1\n"


@dataclass(frozen=True, slots=True)
class SnapshotRows:
    row_count: int
    vector_sha256: str
    score_sha256: str


def _strict_int(value: Any, name: str, lower: int, upper: int) -> int:
    if type(value) is not int:
        raise InvalidRun(f"{name} must be a strict integer")
    number: int = value
    if number < lower or number > upper:
        raise InvalidRun(f"{name} is out of range")
    return number


def _validate_marker(marker: StorageMarker) -> None:
    if not isinstance(marker, StorageMarker):
        raise InvalidRun("snapshot rows requires a storage marker")
    version = marker.vector_schema_version
    if type(version) is not int or version != 2:
        raise InvalidRun("snapshot rows requires a v2 storage marker")


def _verify_scores_connection(scores: sqlite3.Connection) -> None:
    if not isinstance(scores, sqlite3.Connection) or not scores.in_transaction:
        raise InvalidRun("snapshot rows requires an active SQLite transaction")

    def pragma_row(pragma: str, width: int, message: str) -> Any:
        rows = scores.execute(pragma).fetchall()
        if len(rows) != 1 or len(rows[0]) != width:
            raise InvalidRun(message)
        return rows[0]

    message = "snapshot rows requires a main-only in-memory database"
    entry = pragma_row("PRAGMA database_list", 3, message)
    if type(entry[0]) is not int or entry[0] != 0 or entry[1] != "main" or entry[2] != "":
        raise InvalidRun(message)
    message = "snapshot rows requires PRAGMA query_only=ON"
    flag = pragma_row("PRAGMA query_only", 1, message)[0]
    if type(flag) is not int or flag != 1:
        raise InvalidRun(message)
    message = "snapshot rows requires PRAGMA main.journal_mode=memory"
    mode = pragma_row("PRAGMA main.journal_mode", 1, message)[0]
    if type(mode) is not str or mode != "memory":
        raise InvalidRun(message)


def _validate_dense(dense: Any, dimensions: int) -> None:
    if type(dense) is not list or len(dense) != dimensions:
        raise InvalidRun("vector_dense must be a fixed-length list")
    for value in dense:
        if type(value) is not float or not math.isfinite(value):
            raise InvalidRun("vector_dense values must be finite")


def _validate_sparse(sparse: Any) -> None:
    if sparse is None:
        return
    if type(sparse) is not dict:
        raise InvalidRun("vector_sparse must be null or a struct")
    indices = sparse.get("indices")
    values = sparse.get("values")
    if type(indices) is not list or type(values) is not list or len(indices) != len(values):
        raise InvalidRun("vector_sparse must have paired lists")
    for index in indices:
        if type(index) is not int or index < 0:
            raise InvalidRun("vector_sparse indices must be nonnegative integers")
    for value in values:
        if type(value) is not float or not math.isfinite(value):
            raise InvalidRun("vector_sparse values must be finite")


def _normalize_value(value: Any) -> Any:
    if value is None or type(value) is bool or type(value) is int or type(value) is str:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise InvalidRun("non-finite numeric value in snapshot row")
        return 0.0 if value == 0.0 else value
    if type(value) is list:
        return [_normalize_value(item) for item in value]
    if type(value) is dict:
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise InvalidRun("snapshot row keys must be strings")
            normalized[key] = _normalize_value(item)
        return normalized
    raise InvalidRun("unsupported value in snapshot row")


def _hash_row(row: Any, dimensions: int) -> tuple[str, bytes]:
    if type(row) is not dict:
        raise InvalidRun("chunk row must be a mapping")
    chunk_id = row.get("chunk_id")
    if type(chunk_id) is not str or chunk_id == "":
        raise InvalidRun("chunk_id must be a nonempty string")
    try:
        chunk_id.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise InvalidRun("chunk_id must be valid UTF-8") from exc
    if type(row.get("text")) is not str:
        raise InvalidRun("text must be a string")
    _validate_dense(row.get("vector_dense"), dimensions)
    _validate_sparse(row.get("vector_sparse"))
    normalized = _normalize_value(row)
    payload = json.dumps(
        normalized,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return chunk_id, hashlib.sha256(payload).digest()


def _vector_sha256(row_hashes: dict[str, bytes], dimensions: int, count: int) -> str:
    digest = hashlib.sha256()
    digest.update(_VECTOR_HEADER)
    digest.update(struct.pack(">I", dimensions))
    digest.update(struct.pack(">Q", count))
    for chunk_id in sorted(row_hashes, key=lambda item: item.encode("utf-8")):
        digest.update(row_hashes[chunk_id])
    return digest.hexdigest()


def measure_snapshot_rows(
    table: Any,
    scores: sqlite3.Connection,
    *,
    marker: StorageMarker,
    dimensions: int,
) -> SnapshotRows:
    try:
        dims = _strict_int(dimensions, "dimensions", 1, _U32_MAX)
        _validate_marker(marker)
        _verify_scores_connection(scores)
        name = table.name
        if type(name) is not str or name != _TABLE_NAME:
            raise InvalidRun("snapshot rows requires a chunks table")
        start_version = _strict_int(table.version, "table version", 1, _U64_MAX)
        count = _strict_int(table.count_rows(), "row count", 1, _U64_MAX)
        expected = LanceDbEmbeddedStore.chunk_schema(dims)
        if not table.schema.equals(expected, check_metadata=True):
            raise InvalidRun("chunks table schema mismatch")
        row_hashes: dict[str, bytes] = {}
        total = 0
        batches = table.search().limit(None).to_batches(batch_size=_BATCH_SIZE)
        for batch in batches:
            if not batch.schema.equals(expected, check_metadata=True):
                raise InvalidRun("chunks batch schema mismatch")
            rows = batch.to_pylist()
            if type(rows) is not list:
                raise InvalidRun("chunks batch rows are invalid")
            total += len(rows)
            if total > count:
                raise InvalidRun("chunks row count mismatch")
            for row in rows:
                chunk_id, row_hash = _hash_row(row, dims)
                if chunk_id in row_hashes:
                    raise InvalidRun("duplicate chunk_id in chunks table")
                row_hashes[chunk_id] = row_hash
        end_version = _strict_int(table.version, "table version", 1, _U64_MAX)
        if end_version != start_version:
            raise InvalidRun("chunks table version changed during scan")
        if total != count or len(row_hashes) != count:
            raise InvalidRun("chunks row count mismatch")
        vector_sha256 = _vector_sha256(row_hashes, dims, count)
        score_sha256 = score_digest(scores, marker=marker, visible_ids=row_hashes.keys())
        return SnapshotRows(
            row_count=count,
            vector_sha256=vector_sha256,
            score_sha256=score_sha256,
        )
    except InvalidRun:
        raise
    except Exception as exc:
        raise InvalidRun("snapshot rows measurement failed") from exc

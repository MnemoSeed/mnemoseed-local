"""Compute the frozen v1 score digest from a trusted read-only score snapshot."""

import hashlib
import math
import sqlite3
import struct
from collections.abc import Iterable
from typing import Any

from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.storage.score_store import SCORE_FIELDS, SCORE_SCHEMA_VERSION, SCORE_SEED_COMPLETE
from mnemoseed_local.storage.version_gate import VECTOR_SCHEMA_SCORE_SPLIT, StorageMarker

_HEADER = b"MNEMOSEED-SCORE-DIGEST/1\n"
_REQUIRED_META = {"schema_version", "dataset_id", "dataset_id_paired_at"}
_ALLOWED_META = _REQUIRED_META | {"change_seq", "seed_state", "seeded_at", "seeded_rows"}
_SEED_KEYS = ("seed_state", "seeded_at", "seeded_rows")
_OBJECT_SQL = (
    "SELECT type, name FROM main.sqlite_schema "
    "WHERE name NOT GLOB 'sqlite_*' AND type IN ('table', 'view', 'trigger')"
)
_ROW_SQL = (
    "SELECT chunk_id, " + ", ".join(SCORE_FIELDS) + " FROM main.chunk_score ORDER BY chunk_id COLLATE BINARY"
)
_EXPECTED_OBJECTS = {("table", "chunk_score"), ("table", "score_meta")}
_CHUNK_XINFO: tuple[tuple[int, str, str, int, None, int, int], ...] = (
    (0, "chunk_id", "TEXT", 0, None, 1, 0),
    (1, "decay_weight", "REAL", 1, None, 0, 0),
    (2, "last_reinforced", "REAL", 1, None, 0, 0),
    (3, "hit_count", "INTEGER", 1, None, 0, 0),
    (4, "last_hit_at", "REAL", 0, None, 0, 0),
    (5, "reinforce_count", "INTEGER", 1, None, 0, 0),
)
_META_XINFO: tuple[tuple[int, str, str, int, None, int, int], ...] = (
    (0, "key", "TEXT", 0, None, 1, 0),
    (1, "value", "TEXT", 1, None, 0, 0),
)


def _fetch_rows(conn: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in conn.execute(sql).fetchall()]


def _verify_schema(conn: sqlite3.Connection) -> None:
    if _fetch_rows(conn, "PRAGMA main.encoding") != [("UTF-8",)]:
        raise InvalidRun("score database encoding is not UTF-8")
    objects = _fetch_rows(conn, _OBJECT_SQL)
    if len(objects) != len(_EXPECTED_OBJECTS) or frozenset(objects) != _EXPECTED_OBJECTS:
        raise InvalidRun("score database has unexpected schema objects")
    if _fetch_rows(conn, "PRAGMA main.table_xinfo('chunk_score')") != list(_CHUNK_XINFO):
        raise InvalidRun("chunk_score schema does not match v1")
    if _fetch_rows(conn, "PRAGMA main.table_xinfo('score_meta')") != list(_META_XINFO):
        raise InvalidRun("score_meta schema does not match v1")


def _finite_text(value: str) -> None:
    if not math.isfinite(float(value)):
        raise InvalidRun("score metadata timestamp is not finite")


def _id_text(value: object, *, require_nonblank: bool) -> str:
    if not isinstance(value, str):
        raise InvalidRun("score digest requires UTF-8 text ids")
    if not value or (require_nonblank and not value.strip()):
        raise InvalidRun("score digest requires nonempty ids")
    value.encode("utf-8")
    return value


def _collect_visible_ids(visible_ids: Iterable[str]) -> set[str]:
    if isinstance(visible_ids, str | bytes | bytearray):
        raise InvalidRun("visible_ids must be an iterable of strings")
    collected: set[str] = set()
    for value in visible_ids:
        chunk_id = _id_text(value, require_nonblank=False)
        if chunk_id in collected:
            raise InvalidRun("visible_ids contains duplicates")
        collected.add(chunk_id)
    if not collected:
        raise InvalidRun("visible_ids must not be empty")
    return collected


def _require_ascii_decimal(value: str) -> None:
    if not value or any(char < "0" or char > "9" for char in value):
        raise InvalidRun("score metadata integer is invalid")


def _validate_meta(conn: sqlite3.Connection, dataset_id: str) -> None:
    rows = _fetch_rows(conn, "SELECT key, value FROM main.score_meta")
    if any(len(row) != 2 or type(row[0]) is not str or type(row[1]) is not str for row in rows):
        raise InvalidRun("score_meta has invalid rows")
    meta: dict[str, str] = {row[0]: row[1] for row in rows}
    keys = set(meta)
    if len(meta) != len(rows) or not _REQUIRED_META <= keys or not keys <= _ALLOWED_META:
        raise InvalidRun("score_meta keys do not match v1")
    if meta["schema_version"] != str(SCORE_SCHEMA_VERSION):
        raise InvalidRun("score schema version is not supported")
    if meta["dataset_id"] != dataset_id:
        raise InvalidRun("score dataset id does not match marker")
    _finite_text(meta["dataset_id_paired_at"])
    if "change_seq" in meta:
        _require_ascii_decimal(meta["change_seq"])
    present_seed = [key for key in _SEED_KEYS if key in meta]
    if present_seed:
        if len(present_seed) != len(_SEED_KEYS) or meta["seed_state"] != SCORE_SEED_COMPLETE:
            raise InvalidRun("score seed metadata is incomplete")
        _finite_text(meta["seeded_at"])
        _require_ascii_decimal(meta["seeded_rows"])


def _score_real(value: object, *, low: float | None = None, high: float | None = None) -> float:
    if type(value) is not float or not math.isfinite(value):
        raise InvalidRun("score value is not a finite REAL")
    if (low is not None and value < low) or (high is not None and value > high):
        raise InvalidRun("score value is out of range")
    return 0.0 if value == 0.0 else value


def _score_count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise InvalidRun("score count is not a nonnegative INTEGER")
    return value


def _hash_rows(conn: sqlite3.Connection, dataset_id: str, visible: set[str]) -> str:
    dataset_bytes = dataset_id.encode("utf-8")
    digest = hashlib.sha256()
    digest.update(_HEADER + b"D" + struct.pack(">I", len(dataset_bytes)) + dataset_bytes)
    digest.update(b"N" + struct.pack(">Q", len(visible)))
    for raw_row in conn.execute(_ROW_SQL):
        row = tuple(raw_row)
        if len(row) != 6:
            raise InvalidRun("score row has an unexpected shape")
        chunk_id = _id_text(row[0], require_nonblank=False)
        if chunk_id not in visible:
            raise InvalidRun("score rows do not match visible ids")
        visible.remove(chunk_id)
        decay_weight = _score_real(row[1], low=0.0, high=1.0)
        last_reinforced = _score_real(row[2])
        hit_count = _score_count(row[3])
        last_hit_at = None if row[4] is None else _score_real(row[4])
        reinforce_count = _score_count(row[5])
        id_bytes = chunk_id.encode("utf-8")
        digest.update(b"R" + struct.pack(">I", len(id_bytes)) + id_bytes)
        digest.update(b"f" + struct.pack(">d", decay_weight))
        digest.update(b"f" + struct.pack(">d", last_reinforced))
        digest.update(b"i" + struct.pack(">Q", hit_count))
        if last_hit_at is None:
            digest.update(b"n")
        else:
            digest.update(b"t" + struct.pack(">d", last_hit_at))
        digest.update(b"i" + struct.pack(">Q", reinforce_count))
    if visible:
        raise InvalidRun("score rows are missing visible ids")
    return digest.hexdigest()


def score_digest(conn: sqlite3.Connection, *, marker: StorageMarker, visible_ids: Iterable[str]) -> str:
    try:
        if not isinstance(conn, sqlite3.Connection) or not conn.in_transaction:
            raise InvalidRun("score digest requires an active SQLite transaction")
        rows = _fetch_rows(conn, "PRAGMA query_only")
        if len(rows) != 1 or len(rows[0]) != 1 or rows[0][0] != 1 or type(rows[0][0]) is not int:
            raise InvalidRun("score digest requires PRAGMA query_only=ON")
        if not isinstance(marker, StorageMarker):
            raise InvalidRun("score digest requires a storage marker")
        if (
            type(marker.vector_schema_version) is not int
            or marker.vector_schema_version != VECTOR_SCHEMA_SCORE_SPLIT
        ):
            raise InvalidRun("storage marker is not a v2 score-split marker")
        if type(marker.written_at) not in (int, float) or not math.isfinite(marker.written_at):
            raise InvalidRun("storage marker written_at is not finite")
        dataset_id = _id_text(marker.dataset_id, require_nonblank=True)
        _verify_schema(conn)
        _validate_meta(conn, dataset_id)
        visible = _collect_visible_ids(visible_ids)
        return _hash_rows(conn, dataset_id, visible)
    except (sqlite3.Error, ValueError, TypeError, OverflowError, struct.error) as exc:
        raise InvalidRun("invalid score snapshot data") from exc

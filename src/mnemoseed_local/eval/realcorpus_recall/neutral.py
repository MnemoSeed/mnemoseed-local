"""Writable-state digest of an evaluation home."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import stat
import struct
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

DIGEST_SCHEMA = "MNEMOSEED-WRITABLE-STATE/1"
DIGEST_HEADER = b"MNEMOSEED-WRITABLE-STATE/1\n"
TABLE_HEADER = b"MNEMOSEED-TABLE-DIGEST/1\n"
EXCLUDED_SUFFIXES = ("-wal", "-shm", "-journal")
EXCLUDED_RELPATHS = ("daemon.log", "daemon.log.1", "secrets/daemon.credential.key")
COVERAGE_DESCRIPTOR: dict[str, object] = {
    "schema": "MNEMOSEED-WRITABLE-STATE/1",
    "root": "work-home",
    "order": "relative posix path, UTF-8 bytes",
    "line": {"dir": "Y", "file": "F", "sqlite": "D"},
    "file": "<tag><lp path><u64be size><32-byte sha256>",
    "sqlite": "<tag><lp path><32-byte table_digest>",
    "dir": "<tag><lp path>",
    "lp": "<u32be length><bytes>",
    "excluded_suffixes": ["-wal", "-shm", "-journal"],
    "excluded_relpaths": ["daemon.log", "daemon.log.1", "secrets/daemon.credential.key"],
}

_I64_MIN = -(2**63)
_I64_MAX = 2**63 - 1
_CONFIG_PATH_FIELDS = ("path", "uri", "model_dir")


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def coverage_sha256() -> str:
    return hashlib.sha256(_canonical_json(COVERAGE_DESCRIPTOR)).hexdigest()


def lp(value: str | bytes) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return struct.pack(">I", len(raw)) + raw


def encode_row(values: Sequence[object]) -> bytes:
    parts = [b"R", struct.pack(">I", len(values))]
    for value in values:
        if value is None:
            parts.append(b"n")
        elif isinstance(value, bool):
            parts.append(b"b\x01" if value else b"b\x00")
        elif isinstance(value, int):
            if not _I64_MIN <= value <= _I64_MAX:
                raise InvalidRun("integer out of signed 64-bit range")
            parts.append(b"i" + struct.pack(">q", value))
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise InvalidRun("non-finite float")
            parts.append(b"f" + struct.pack(">d", value))
        elif isinstance(value, str):
            parts.append(b"t" + lp(value))
        elif isinstance(value, bytes):
            parts.append(b"x" + lp(value))
        else:
            raise InvalidRun(f"unsupported value type: {type(value).__name__}")
    return b"".join(parts)


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def table_digest(conn: sqlite3.Connection) -> str:
    try:
        query_only = conn.execute("PRAGMA query_only").fetchone()
        if query_only is None or int(query_only[0]) != 1:
            raise InvalidRun("table digest requires PRAGMA query_only == 1")
        schema_rows = conn.execute(
            "SELECT type, name, coalesce(sql, '') FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        digest = hashlib.sha256(TABLE_HEADER)
        for kind, name, sql in schema_rows:
            digest.update(b"O" + lp(str(kind)) + lp(str(name)) + lp(str(sql)))
        for kind, name, _sql in schema_rows:
            if kind != "table":
                continue
            quoted = _quote_identifier(str(name))
            columns = [str(row[1]) for row in conn.execute(f"PRAGMA table_info({quoted})").fetchall()]
            rows = sorted(
                encode_row(tuple(row)) for row in conn.execute(f"SELECT * FROM {quoted}").fetchall()
            )
            block = b"".join(struct.pack(">I", len(row)) + row for row in rows)
            digest.update(b"T" + lp(str(name)) + lp(",".join(columns)) + hashlib.sha256(block).digest())
        return digest.hexdigest()
    except sqlite3.Error as exc:
        raise InvalidRun(f"sqlite error: {exc}") from exc


@dataclass(frozen=True)
class DigestReport:
    schema: str
    digest: str
    coverage_sha256: str
    entries: tuple[tuple[str, str], ...]
    excluded: tuple[str, ...]

    def diff(self, other: DigestReport) -> tuple[tuple[str, str, str], ...]:
        mine = dict(self.entries)
        theirs = dict(other.entries)
        changed: list[tuple[str, str, str]] = []
        for rel in sorted(set(mine) | set(theirs), key=lambda item: item.encode("utf-8")):
            left = mine.get(rel, "<absent>")
            right = theirs.get(rel, "<absent>")
            if left != right:
                changed.append((rel, left, right))
        return tuple(changed)


def _resolve_in_home(value: str, home: Path, field: str) -> None:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = home / candidate
    resolved_child = os.path.normcase(os.path.abspath(os.fspath(candidate)))
    resolved_home = os.path.normcase(os.path.abspath(os.fspath(home)))
    try:
        inside = os.path.commonpath((resolved_child, resolved_home)) == resolved_home
    except ValueError:
        inside = False
    if not inside:
        raise InvalidRun(f"{field} outside work home")


def _check_config_containment(home: Path) -> None:
    config = home / "config.toml"
    if not config.exists():
        return
    try:
        raw: dict[str, Any] = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InvalidRun(f"invalid config: {exc}") from exc
    storage = raw.get("storage")
    if not isinstance(storage, dict):
        return
    for layer in storage.values():
        if not isinstance(layer, dict):
            continue
        tables: list[dict[str, Any]] = [layer]
        instances = layer.get("instances")
        if isinstance(instances, dict):
            tables.extend(entry for entry in instances.values() if isinstance(entry, dict))
        for table in tables:
            for field in _CONFIG_PATH_FIELDS:
                value = table.get(field)
                if isinstance(value, str) and value:
                    _resolve_in_home(value, home, field)


def _sqlite_path_digest(path: Path) -> str:
    sidecars = (Path(f"{path}-shm"), Path(f"{path}-wal"))
    existed = [sidecar for sidecar in sidecars if sidecar.exists()]
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise InvalidRun(f"cannot open {path.name}: {exc}") from exc
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return table_digest(conn)
    except sqlite3.Error as exc:
        raise InvalidRun(f"sqlite error in {path.name}: {exc}") from exc
    finally:
        conn.close()
        for sidecar in sidecars:
            if sidecar not in existed and sidecar.exists():
                try:
                    sidecar.unlink()
                except OSError:
                    pass


def _is_excluded(rel: str) -> bool:
    return rel.endswith(EXCLUDED_SUFFIXES) or rel in EXCLUDED_RELPATHS


def writable_state_digest(home: Path) -> DigestReport:
    root = Path(home)
    _check_config_containment(root)
    lines: list[tuple[bytes, bytes]] = []
    entries: list[tuple[str, str]] = []
    excluded: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            path = base / name
            rel = path.relative_to(root).as_posix()
            if _is_excluded(rel):
                excluded.append(rel)
                continue
            try:
                info = os.lstat(path)
            except OSError as exc:
                raise InvalidRun(f"cannot stat {rel}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise InvalidRun(f"symlink entry: {rel}")
            if stat.S_ISDIR(info.st_mode):
                lines.append((rel.encode("utf-8"), _line("Y", rel)))
                entries.append((rel, "dir"))
            elif stat.S_ISREG(info.st_mode):
                if rel.endswith(".db"):
                    table_hex = _sqlite_path_digest(path)
                    lines.append(
                        (
                            rel.encode("utf-8"),
                            _line("D", rel, bytes.fromhex(table_hex)),
                        )
                    )
                    entries.append((rel, table_hex))
                else:
                    data = path.read_bytes()
                    file_hex = hashlib.sha256(data).hexdigest()
                    lines.append(
                        (
                            rel.encode("utf-8"),
                            _line("F", rel, struct.pack(">Q", len(data)) + bytes.fromhex(file_hex)),
                        )
                    )
                    entries.append((rel, file_hex))
            else:
                raise InvalidRun(f"non-regular entry: {rel}")
        dirnames[:] = [
            name for name in dirnames if not _is_excluded((base / name).relative_to(root).as_posix())
        ]
    lines.sort(key=lambda item: item[0])
    entries.sort(key=lambda item: item[0].encode("utf-8"))
    excluded.sort(key=lambda item: item.encode("utf-8"))
    coverage = coverage_sha256()
    body = DIGEST_HEADER + coverage.encode("ascii") + b"".join(line for _, line in lines)
    return DigestReport(
        schema=DIGEST_SCHEMA,
        digest=hashlib.sha256(body).hexdigest(),
        coverage_sha256=coverage,
        entries=tuple(entries),
        excluded=tuple(excluded),
    )


def _line(tag: str, rel: str, payload: bytes = b"") -> bytes:
    return tag.encode("ascii") + lp(rel) + payload

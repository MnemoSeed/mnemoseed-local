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

from mnemoseed_local.decay.rebuild import PIN_REBUILD_MARKER_KEY as PIN_MARKER_KEY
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


# ------------------------------------------------------------ readiness gate


def _driver_basenames() -> tuple[str, str, str]:
    from mnemoseed_local.storage.drivers import bge_m3_onnx

    return (
        Path(bge_m3_onnx._ENCODER_MODEL).name,
        Path(bge_m3_onnx._ENCODER_TOKENIZER).name,
        Path(bge_m3_onnx._SPARSE_PROJECTION).name,
    )


MODEL_FILE_NAMES: tuple[str, str, str] = _driver_basenames()
_LOOP_STATE_NAMES = (
    "decay",
    "decay_task",
    "scheduler",
    "scheduler_task",
    "idle_flush",
    "idle_flush_task",
    "maintenance_loop",
    "maintenance_task",
)
_VECTOR_SCHEMA_SCORE_SPLIT = 2
_SEED_COMPLETE = "complete"
READINESS_REMEDIATION = (
    "copy the tree to a scratch work home, boot the default daemon once on the scratch copy "
    "and stop it cleanly, re-run the readiness check, then take digest A on the repaired copy"
)
_REMEDIATION = READINESS_REMEDIATION


@dataclass(frozen=True)
class ReadyReport:
    checks: tuple[str, ...]
    model_driver: str


def _refuse(check: str, detail: str) -> InvalidRun:
    return InvalidRun(f"neutral readiness: {check}: {detail} — {_REMEDIATION}")


def _model_file_complete(dest: Path) -> bool:
    try:
        info = os.lstat(dest)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        return False
    partial = dest.with_name(dest.name + ".partial")
    complete = dest.with_name(dest.name + ".complete")
    if complete.exists():
        try:
            return complete.read_text(encoding="utf-8").strip() == str(dest.stat().st_size)
        except OSError:
            return False
    return not partial.exists()


def _model_files_complete(model_dir: Path) -> bool:
    return all(_model_file_complete(model_dir / name) for name in MODEL_FILE_NAMES)


def _layer_params(config: Any, layer: str) -> dict[str, Any]:
    instances = config.layer_instances(layer)
    spec = instances.get("main") if isinstance(instances, dict) else None
    params = getattr(spec, "params", None)
    if not isinstance(params, dict):
        raise InvalidRun(f"neutral readiness: config: {layer} layer has no main instance parameters")
    return params


def _vector_uri(config: Any) -> Path:
    value = _layer_params(config, "vector").get("uri")
    if value is None:
        from mnemoseed_local import config as config_module

        return config_module.CONFIG_DIR / "chunks.lance"
    if not isinstance(value, str | os.PathLike):
        raise InvalidRun("neutral readiness: config: vector uri is not a path")
    return Path(os.path.expanduser(str(value)))


def _model_dir(config: Any) -> Path:
    value = _layer_params(config, "embed").get("model_dir")
    if value is None:
        from mnemoseed_local import config as config_module

        return config_module.CONFIG_DIR / "models" / "bge-m3"
    if not isinstance(value, str | os.PathLike):
        raise InvalidRun("neutral readiness: config: embed model_dir is not a path")
    return Path(os.path.expanduser(str(value)))


def _check_r1(app_state: Any) -> None:
    if getattr(app_state, "neutral", None) is not True:
        raise _refuse("R1 mode", "app.state.neutral is not True")
    memory = getattr(app_state, "memory", None)
    if getattr(memory, "neutral", None) is not True:
        raise _refuse("R1 memory", "app.state.memory.neutral is not True")
    present = [name for name in _LOOP_STATE_NAMES if getattr(app_state, name, None) is not None]
    if present:
        raise _refuse("R1 loops", f"loop state present: {', '.join(present)}")
    worker = getattr(app_state, "dream_worker", None)
    if getattr(worker, "started", True) is not False:
        raise _refuse("R1 dream worker", "dream_worker.started is not False")
    stores = getattr(app_state, "stores", None)
    score_store = getattr(stores, "score_store", None)
    if score_store is None:
        raise _refuse("R1 score store", "stores.score_store is absent")
    _check_score_tables(score_store)
    info = getattr(getattr(stores, "embed", None), "info", None)
    if getattr(info, "name", None) == "bge_m3_onnx":
        config = getattr(app_state, "config", None)
        if config is None:
            raise _refuse("R1 model files", "app.state.config is absent")
        model_dir = _model_dir(config)
        if not _model_files_complete(model_dir):
            raise _refuse("R1 model files", f"bge_m3_onnx model files incomplete in {model_dir}")


def _check_score_tables(score_store: Any) -> None:
    path = getattr(score_store, "path", None)
    if path is None:
        raise _refuse("R1 score store", "stores.score_store exposes no path")
    _check_score_tables_path(Path(path))


def _check_r2(app_state: Any) -> None:
    stores = app_state.stores
    seed_state = getattr(stores.score_store, "seed_state", None)
    if seed_state != _SEED_COMPLETE:
        raise _refuse("R2 seed_state", f"seed_state is {seed_state!r}")
    config = getattr(app_state, "config", None)
    if config is None:
        raise _refuse("R2 marker", "app.state.config is absent")
    from mnemoseed_local.storage.version_gate import read_marker

    marker = read_marker(_vector_uri(config))
    if marker is None:
        raise _refuse("R2 marker", "the storage marker is absent")
    if marker.vector_schema_version != _VECTOR_SCHEMA_SCORE_SPLIT:
        raise _refuse("R2 marker", f"vector_schema_version is {marker.vector_schema_version}")
    dataset_id = stores.score_store.dataset_id()
    if dataset_id is None:
        raise _refuse("R2 pairing", "scores.db carries no dataset_id")
    if dataset_id != marker.dataset_id:
        raise _refuse("R2 pairing", "scores.db dataset_id differs from the marker's")


def _check_r3(app_state: Any) -> None:
    if app_state.stores.meta.get_config(PIN_MARKER_KEY) is None:
        raise _refuse("R3 pin rebuild", f"{PIN_MARKER_KEY} is absent")


def _check_r4(app_state: Any) -> None:
    pending = app_state.stores.meta.ingest_pending()
    if tuple(pending) != ():
        raise _refuse("R4 ingest", f"{len(tuple(pending))} pending ingest rows")


def assert_neutral_ready(app_state: Any) -> ReadyReport:
    _check_r1(app_state)
    _check_r2(app_state)
    _check_r3(app_state)
    _check_r4(app_state)
    return ReadyReport(
        checks=("R1", "R2", "R3", "R4"),
        model_driver=str(getattr(app_state.stores.embed.info, "name", "")),
    )


# ---------------------------------------------------------------- replay proof


@dataclass(frozen=True)
class ProofReport:
    schema: str
    digest_a: str
    digest_b: str
    coverage_sha256: str
    probes: int
    equal: bool
    changed: tuple[tuple[str, str, str], ...]


PROOF_SCHEMA = "mnemoseed.neutral-proof/1"


def run_replay_proof(
    home: Path,
    probes: Sequence[tuple[str, str]],
    *,
    credential: str | None = None,
) -> ProofReport:
    from mnemoseed_local.eval.realcorpus_recall import neutral_app

    resolved = Path(home)
    with neutral_app.open_neutral_app(resolved, credential=credential):
        pass
    digest_a = writable_state_digest(resolved)
    with neutral_app.open_neutral_app(resolved, credential=credential) as surface:
        for profile_id, query in probes:
            surface.explain(profile_id=profile_id, query=query, family_ids=())
            surface.recall(profile_id=profile_id, query=query)
    digest_b = writable_state_digest(resolved)
    return ProofReport(
        schema=PROOF_SCHEMA,
        digest_a=digest_a.digest,
        digest_b=digest_b.digest,
        coverage_sha256=digest_a.coverage_sha256,
        probes=len(probes),
        equal=digest_a.digest == digest_b.digest,
        changed=digest_a.diff(digest_b),
    )


def _check_score_tables_path(path: Path) -> None:
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise _refuse("R1 score store", f"cannot open {path.name}: {exc}") from exc
    try:
        names = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('chunk_score', 'score_meta')"
            ).fetchall()
        }
    except sqlite3.Error as exc:
        raise _refuse("R1 score store", f"cannot read {path.name}: {exc}") from exc
    finally:
        conn.close()
    missing = {"chunk_score", "score_meta"} - names
    if missing:
        raise _refuse("R1 score store", f"{path.name} lacks {', '.join(sorted(missing))}")


def _score_meta_value(path: Path, key: str, check: str) -> str | None:
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise _refuse(check, f"cannot open {path.name}: {exc}") from exc
    try:
        row = conn.execute("SELECT value FROM score_meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.Error as exc:
        raise _refuse(check, f"cannot read {path.name}: {exc}") from exc
    finally:
        conn.close()
    if row is None:
        return None
    value = row[0]
    return value if isinstance(value, str) else str(value)


def _check_pairing_path(path: Path, marker_dataset_id: str) -> None:
    dataset_id = _score_meta_value(path, "dataset_id", "R2 pairing")
    if not dataset_id:
        raise _refuse("R2 pairing", "scores.db carries no dataset_id")
    if dataset_id != marker_dataset_id:
        raise _refuse("R2 pairing", "scores.db dataset_id differs from the marker's")


def preflight_neutral_readiness(config_path: Path) -> None:
    """Read-only startup preflight before product startup can write."""
    from mnemoseed_local.config import ConfigError, load_config
    from mnemoseed_local.storage.factory import score_db_path
    from mnemoseed_local.storage.version_gate import StorageVersionError, read_marker

    path = Path(config_path)
    try:
        config = load_config(path)
    except (ConfigError, OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise _refuse("R1 config", f"cannot load {path.name}: {exc}") from exc
    try:
        score_path = Path(score_db_path(config))
    except (InvalidRun, OSError, ValueError) as exc:
        raise _refuse("R1 score store", str(exc)) from exc
    _check_score_tables_path(score_path)
    seed_state = _score_meta_value(score_path, "seed_state", "R2 seed_state")
    if seed_state != _SEED_COMPLETE:
        raise _refuse("R2 seed_state", f"seed_state is {seed_state!r}")
    try:
        marker = read_marker(_vector_uri(config))
    except (StorageVersionError, InvalidRun, OSError, ValueError) as exc:
        raise _refuse("R2 marker", str(exc)) from exc
    if marker is None:
        raise _refuse("R2 marker", "the storage marker is absent")
    if marker.vector_schema_version != _VECTOR_SCHEMA_SCORE_SPLIT:
        raise _refuse("R2 marker", f"vector_schema_version is {marker.vector_schema_version}")
    _check_pairing_path(score_path, marker.dataset_id)

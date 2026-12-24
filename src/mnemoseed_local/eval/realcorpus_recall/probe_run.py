"""Runner and CLI for the real-corpus recall evaluation."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx

from mnemoseed_local import config as config_module
from mnemoseed_local.eval.realcorpus_recall import (
    corpus,
    funnel,
    guards,
    isolation,
    manifest,
    neutral,
    neutral_app,
    probes,
    runledger,
    semantic_digest,
    stats,
)
from mnemoseed_local.eval.realcorpus_recall.guards import GuardReport, run_guards
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.probes import ProbeSet, validate_buckets
from mnemoseed_local.eval.realcorpus_recall.stats import ClaimVerdict
from mnemoseed_local.storage.ports import Embedder
from mnemoseed_local.storage.version_gate import read_marker

SUBCOMMANDS = (
    "init-ledger",
    "verify-ledger",
    "publish",
    "guard",
    "funnel",
    "diagnose-order",
    "calibrate",
    "claim",
)
WATCHED_ROOTS = (
    "src/mnemoseed_local",
    "pyproject.toml",
    "uv.lock",
    "docs/zh/eval/realcorpus-recall",
)
CONFIG_PROJECTION_RELPATH = "docs/zh/eval/realcorpus-recall/config-projection.toml"
PROJECTION_KEYS = (
    ("preset",),
    ("recall", "path"),
    ("recall", "rescue_cue_min"),
    ("recall", "rescue_floor"),
    ("storage", "embed", "driver"),
    ("storage", "embed", "dimension"),
    ("storage", "embed", "max_length"),
    ("storage", "vector", "driver"),
    ("storage", "vector", "dimensions"),
)
DEFAULT_PROFILE_ID = "default"
_INACTIVE_MECHANISM: dict[str, object] = {"constants": {}, "module": None, "module_sha256": None}
_LEDGER_FIELDS = tuple(
    field.name
    for field in dataclasses.fields(runledger.LedgerRow)
    if field.name not in {"seq", "utc", "prev_sha256", "row_sha256"}
)
_MISSING = object()
_WITNESS_DATE_SHAPE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True)
class HomeSample:
    home: Path
    config_file_sha256: str
    work_home_state_sha256: str


def read_projection() -> bytes:
    path = runledger.repo_root() / CONFIG_PROJECTION_RELPATH
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise InvalidRun(f"projection is unreadable: {exc}") from exc
    if not data:
        raise InvalidRun("projection is empty")
    return data


def _flatten(table: Mapping[str, object], prefix: tuple[str, ...] = ()) -> dict[tuple[str, ...], object]:
    flat: dict[tuple[str, ...], object] = {}
    for key, value in table.items():
        path = (*prefix, str(key))
        if isinstance(value, dict):
            flat.update(_flatten(cast(Mapping[str, object], value), path))
        else:
            flat[path] = value
    return flat


def _lookup(table: Mapping[str, object], path: tuple[str, ...]) -> object:
    current: object = table
    for part in path:
        if not isinstance(current, Mapping) or part not in current:
            return _MISSING
        current = cast(Mapping[str, object], current)[part]
    return current


def _projection_values(projection_bytes: bytes) -> dict[tuple[str, ...], object]:
    try:
        parsed = tomllib.loads(projection_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InvalidRun(f"invalid projection TOML: {exc}") from exc
    flat = _flatten(cast(Mapping[str, object], parsed))
    for key in flat:
        if key not in PROJECTION_KEYS:
            raise InvalidRun(f"projection mismatch: {'.'.join(key)}")
    for key in PROJECTION_KEYS:
        if key not in flat:
            raise InvalidRun(f"projection mismatch: {'.'.join(key)}")
    return flat


def _set_nested(table: dict[str, object], parts: Sequence[str], value: object) -> None:
    current = table
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = cast(dict[str, object], child)
    current[parts[-1]] = value


def _settings_overlay(meta_path: Path) -> dict[str, object]:
    uri = meta_path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise InvalidRun(f"cannot open settings DB: {exc}") from exc
    try:
        rows = connection.execute("SELECT key, value, version FROM config").fetchall()
    except sqlite3.Error as exc:
        raise InvalidRun(f"cannot read settings DB: {exc}") from exc
    finally:
        connection.close()
    latest: dict[str, tuple[int, object]] = {}
    for raw_key, raw_value, version in rows:
        if not isinstance(raw_key, str) or not isinstance(version, int):
            continue
        try:
            value = json.loads(str(raw_value))
        except ValueError as exc:
            raise InvalidRun(f"invalid settings DB value for {raw_key}: {exc}") from exc
        if raw_key not in latest or version > latest[raw_key][0]:
            latest[raw_key] = (version, value)
    overlay: dict[str, object] = {}
    for key, (_version, value) in latest.items():
        if isinstance(value, dict) and "value" in value:
            overlay[key] = cast(dict[str, object], value)["value"]
    return overlay


def effective_config(home: Path) -> Mapping[str, object]:
    home_path = Path(home)
    config_path = home_path / "config.toml"
    try:
        parsed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InvalidRun(f"cannot read config.toml: {exc}") from exc
    raw: dict[str, object] = dict(cast(Mapping[str, object], parsed))
    meta_path = home_path / "meta.db"
    if meta_path.exists():
        from mnemoseed_local.configwrite.service import CONFIG_KEY_REGISTRY

        overlay = _settings_overlay(meta_path)
        for key, value in overlay.items():
            if key in CONFIG_KEY_REGISTRY:
                _set_nested(raw, key.split("."), value)
    return raw


def verify_projection(home: Path, projection_bytes: bytes) -> None:
    expected = _projection_values(projection_bytes)
    effective = effective_config(home)
    for key in PROJECTION_KEYS:
        dotted = ".".join(key)
        actual = _lookup(effective, key)
        want = expected[key]
        if actual is _MISSING:
            raise InvalidRun(f"projection mismatch: {dotted}")
        if isinstance(actual, bool) != isinstance(want, bool) or actual != want:
            raise InvalidRun(f"projection mismatch: {dotted}")


def sample_home(home: Path) -> tuple[str, str]:
    home_path = Path(home)
    try:
        data = (home_path / "config.toml").read_bytes()
    except OSError as exc:
        raise InvalidRun(f"cannot read config.toml: {exc}") from exc
    return hashlib.sha256(data).hexdigest(), neutral.writable_state_digest(home_path).digest


def _storage_param(raw: Mapping[str, object], layer: str, field: str) -> object:
    storage = raw.get("storage")
    if not isinstance(storage, Mapping):
        return None
    layer_table = cast(Mapping[str, object], storage).get(layer)
    if not isinstance(layer_table, Mapping):
        return None
    direct = cast(Mapping[str, object], layer_table).get(field)
    if direct is not None:
        return direct
    instances = cast(Mapping[str, object], layer_table).get("instances")
    if isinstance(instances, Mapping):
        main = cast(Mapping[str, object], instances).get(manifest.DEFAULT_INSTANCE)
        if isinstance(main, Mapping):
            return cast(Mapping[str, object], main).get(field)
    return None


def _resolve_copy_path(copy: Path, value: object, default: Path) -> Path:
    if isinstance(value, str) and value:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = copy / candidate
        return candidate
    return default


def _vector_uri(copy: Path, raw: Mapping[str, object]) -> Path:
    value = _storage_param(raw, "vector", "uri")
    if value is None:
        value = _storage_param(raw, "vector", "path")
    return _resolve_copy_path(copy, value, copy / "chunks.lance")


def _model_dir(copy: Path, raw: Mapping[str, object]) -> Path:
    value = _storage_param(raw, "embed", "model_dir")
    return _resolve_copy_path(copy, value, copy / "models" / "bge-m3")


def _model_files(copy: Path, raw: Mapping[str, object]) -> dict[str, bytes]:
    model_dir = _model_dir(copy, raw)
    files: dict[str, bytes] = {}
    for name in neutral.MODEL_FILE_NAMES:
        path = model_dir / name
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise InvalidRun(f"model file unreadable: {name}") from exc
        if not data:
            raise InvalidRun(f"model file empty: {name}")
        files[name] = data
    return files


def build_embedder(snapshot_copy: Path) -> Embedder:
    copy = Path(snapshot_copy)
    raw = effective_config(copy)
    embed_table: Mapping[str, object] = {}
    storage = raw.get("storage")
    if isinstance(storage, Mapping):
        embed_value = cast(Mapping[str, object], storage).get("embed")
        if isinstance(embed_value, Mapping):
            embed_table = cast(Mapping[str, object], embed_value)
    driver = embed_table.get("driver")
    params: dict[str, Any] = {
        str(key): value for key, value in embed_table.items() if key not in {"driver", "instances"}
    }
    instances = embed_table.get("instances")
    if isinstance(instances, Mapping):
        main = cast(Mapping[str, object], instances).get(manifest.DEFAULT_INSTANCE)
        if isinstance(main, Mapping):
            main_map = cast(Mapping[str, object], main)
            if main_map.get("driver") is not None:
                driver = main_map.get("driver")
            for key, value in main_map.items():
                if key != "driver":
                    params[str(key)] = value
    if driver is None:
        preset = raw.get("preset", config_module.DEFAULT_PRESET)
        if isinstance(preset, str) and preset in config_module.PRESETS:
            driver = config_module.PRESETS[preset].get("embed")
    if not isinstance(driver, str) or not driver:
        raise InvalidRun("embedder driver is missing")
    model_dir = _model_dir(copy, raw)
    params["model_dir"] = str(model_dir)
    dimension = params.get("dimension")
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
        raise InvalidRun("embedder dimension is missing")
    max_length = params.get("max_length")
    if max_length is not None and (
        isinstance(max_length, bool) or not isinstance(max_length, int) or max_length <= 0
    ):
        raise InvalidRun("embedder max_length is invalid")
    if driver == "bge_m3_onnx":
        if max_length is None:
            raise InvalidRun("embedder max_length is missing")
        _model_files(copy, raw)
    import mnemoseed_local.storage.drivers  # noqa: F401 - registers built-in drivers
    from mnemoseed_local.storage.registry import EMBED_DRIVERS

    if not EMBED_DRIVERS.contains(driver):
        raise InvalidRun(f"embedder driver is unsupported: {driver}")
    try:
        built = EMBED_DRIVERS.build(driver, params)
    except Exception as exc:  # noqa: BLE001 - driver construction errors are refused
        raise InvalidRun(f"cannot build embedder: {exc}") from exc
    return cast(Embedder, built)


def measure_snapshot(snapshot_copy: Path, *, projection_bytes: bytes) -> dict[str, object]:
    copy = Path(snapshot_copy)
    raw = effective_config(copy)
    vector_uri = _vector_uri(copy, raw)
    scores_path = vector_uri.parent / "scores.db"
    model_files = _model_files(copy, raw)
    marker = read_marker(vector_uri)
    if marker is None:
        raise InvalidRun("storage marker is missing")
    try:
        import lancedb

        table = lancedb.connect(str(vector_uri)).open_table("chunks")
    except Exception as exc:  # noqa: BLE001 - driver errors are refused
        raise InvalidRun(f"cannot open chunks table: {exc}") from exc
    try:
        source = sqlite3.connect(scores_path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise InvalidRun(f"cannot open scores.db: {exc}") from exc
    try:
        memory = sqlite3.connect(":memory:")
        try:
            source.backup(memory)
            memory.execute("PRAGMA query_only=ON")
            memory.execute("BEGIN")
            digest = semantic_digest.semantic_digest(
                table=table,
                scores=memory,
                marker=marker,
                config_toml=projection_bytes,
                model_files=model_files,
            )
        finally:
            memory.close()
    finally:
        source.close()
    corpus_manifest = manifest.compute_corpus_manifest(copy)
    return {
        "corpus_manifest_sha256": corpus_manifest.corpus_manifest_sha256,
        "config_sha256": digest.config_sha256,
        "embedder_model_version": corpus_manifest.embedder_model_version,
        "row_count": digest.row_count,
        "vector_sha256": digest.vector_sha256,
        "score_sha256": digest.score_sha256,
        "model_sha256": digest.model_sha256,
        "semantic_root_sha256": digest.root_sha256,
    }


def _snapshot_facts(snapshot_copy: Path, snapshot: Mapping[str, object]) -> guards.SnapshotFacts:
    copy = Path(snapshot_copy)
    raw = effective_config(copy)
    vector_uri = _vector_uri(copy, raw)
    try:
        import lancedb

        table = lancedb.connect(str(vector_uri)).open_table("chunks")
        rows = table.to_arrow().to_pylist()
    except Exception as exc:  # noqa: BLE001 - driver errors are refused
        raise InvalidRun(f"cannot read chunks table: {exc}") from exc
    chunks: dict[str, guards.SnapshotChunk] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        chunk_id = str(row["chunk_id"])
        chunks[chunk_id] = guards.SnapshotChunk(
            chunk_id=chunk_id,
            session_id=cast(str | None, row.get("session_id")),
            turn_start=int(row.get("turn_start") or 0),
            turn_end=int(row.get("turn_end") or 0),
            document_id=None,
            text=str(row.get("text", "")),
        )
    return guards.SnapshotFacts(
        chunks=chunks,
        row_count=cast(int, snapshot["row_count"]),
        vector_sha256=cast(str, snapshot["vector_sha256"]),
        score_sha256=cast(str, snapshot["score_sha256"]),
        corpus_manifest_sha256=cast(str, snapshot["corpus_manifest_sha256"]),
        config_sha256=cast(str, snapshot["config_sha256"]),
        model_sha256=cast(str, snapshot["model_sha256"]),
        semantic_root_sha256=cast(str, snapshot["semantic_root_sha256"]),
        embedder_model_version=cast(str, snapshot["embedder_model_version"]),
    )


def boot_independent_identity(
    snapshot_copy: Path, *, probe_set: ProbeSet, projection_bytes: bytes
) -> dict[str, object]:
    snapshot = measure_snapshot(snapshot_copy, projection_bytes=projection_bytes)
    return {
        "snapshot": snapshot,
        "baseline_sha256": corpus.directory_digest(Path(snapshot_copy)),
        "tested_code_revision": manifest.tested_code_revision(),
        "retrieval_surface_sha256": runledger.retrieval_surface_sha256(runledger.repo_root()),
        "rules_sha256": probes.rules_sha256(probe_set),
        "config_sha256": snapshot["config_sha256"],
        "mechanism": dict(_INACTIVE_MECHANISM),
    }


def _flat_identity(identity: Mapping[str, object], calibration_row_sha256: str) -> dict[str, object]:
    flat: dict[str, object] = {}
    for key, value in identity.items():
        if key == "mechanism":
            continue
        flat[key] = value
    mechanism = identity["mechanism"]
    if not isinstance(mechanism, Mapping):
        raise InvalidRun("mechanism must be a mapping")
    mechanism_map = cast(Mapping[str, object], mechanism)
    flat["mechanism.constants"] = mechanism_map.get("constants")
    flat["mechanism.module_sha256"] = mechanism_map.get("module_sha256")
    flat["calibration_row_sha256"] = calibration_row_sha256
    return flat


def _parse_porcelain_paths(root: Path, records: list[str]) -> set[str]:
    paths: set[str] = set()
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4:
            continue
        status = record[:2]
        raw = record[3:]
        candidates = [raw]
        if ("R" in status or "C" in status) and index < len(records):
            candidates.append(records[index])
            index += 1
        for candidate in candidates:
            _collect_porcelain_path(root, candidate, status, paths)
    return paths


def _collect_porcelain_path(root: Path, raw: str, status: str, paths: set[str]) -> None:
    trimmed = raw.rstrip("/")
    local = root / trimmed
    if status == "!!" and (raw.endswith("/") or local.is_dir()):
        if not local.is_dir():
            return
        for current, _dirs, files in os.walk(local):
            for name in files:
                rel = (Path(current) / name).relative_to(root).as_posix()
                paths.add(rel)
        return
    rel = trimmed.replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    if rel:
        paths.add(rel)


def _is_watched_path(rel: str) -> bool:
    parts = rel.split("/")
    if "__pycache__" in parts:
        return False
    if rel.endswith(".pyc"):
        return False
    return any(rel == root or rel.startswith(root + "/") for root in WATCHED_ROOTS)


def worktree_dirty_paths(root: Path) -> tuple[str, ...]:
    root_path = Path(root)
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root_path),
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignored=matching",
            ],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise InvalidRun(f"git status failed: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise InvalidRun(f"git status failed: {detail or result.returncode}")
    text = result.stdout.decode("utf-8", errors="surrogateescape")
    records = text.split("\0")
    if records and records[-1] == "":
        records.pop()
    candidates = _parse_porcelain_paths(root_path, records)
    watched = {path for path in candidates if _is_watched_path(path)}
    return tuple(sorted(watched))


def _temp_root(raw: str | None) -> Path:
    return Path(raw).absolute() if raw else corpus.default_temp_root().absolute()


def _load_probe_set(path: Path, expected_phase: str) -> ProbeSet:
    anchor = runledger.repo_root() / probes.DEFAULT_ANCHOR_PATH
    return probes.load_probe_set(Path(path), expected_phase=expected_phase, anchor=anchor)


def _verify_pin(pin_path: Path, snapshot_copy: Path) -> None:
    expected = manifest.read_manifest(Path(pin_path))
    actual = manifest.compute_corpus_manifest(Path(snapshot_copy))
    manifest.verify_manifest(actual, expected)


def _resolve_identity(
    *, pin_path: Path, snapshot_copy: Path, probe_set: ProbeSet
) -> tuple[dict[str, object], bytes]:
    projection_bytes = read_projection()
    _verify_pin(pin_path, snapshot_copy)
    identity = boot_independent_identity(
        snapshot_copy, probe_set=probe_set, projection_bytes=projection_bytes
    )
    return identity, projection_bytes


def _empty_row() -> dict[str, object]:
    return {name: None for name in _LEDGER_FIELDS}


def _identity_row_fields(row: dict[str, object], identity: Mapping[str, object]) -> None:
    row["snapshot"] = identity["snapshot"]
    row["baseline_sha256"] = identity["baseline_sha256"]
    row["tested_code_revision"] = identity["tested_code_revision"]
    row["retrieval_surface_sha256"] = identity["retrieval_surface_sha256"]
    row["rules_sha256"] = identity["rules_sha256"]
    row["config_sha256"] = identity["config_sha256"]


def _row(
    *,
    phase: str,
    status: str,
    run_id: str,
    attempt_id: str,
    identity: Mapping[str, object],
    probe_set_digest: str,
    probe_set_phase: str,
) -> dict[str, object]:
    row = _empty_row()
    row["schema"] = runledger.ROW_SCHEMA
    row["run_id"] = run_id
    row["attempt_id"] = attempt_id
    row["phase"] = phase
    row["status"] = status
    row["probe_set_digest"] = probe_set_digest
    row["probe_set_phase"] = probe_set_phase
    _identity_row_fields(row, identity)
    return row


def _guard_params(*sets: ProbeSet) -> guards.GuardParams:
    return guards.GuardParams.from_probe_sets(
        tuple(sets),
        custody_repo_root=runledger.repo_root(),
        stop_entities_path=runledger.repo_root() / guards.DEFAULT_STOP_ENTITIES_PATH,
    )


def _run_guard_pass(
    *,
    snapshot_copy: Path,
    identity: Mapping[str, object],
    sets: tuple[ProbeSet, ...],
) -> GuardReport:
    snapshot = cast(Mapping[str, object], identity["snapshot"])
    facts = _snapshot_facts(snapshot_copy, snapshot)
    embedder = build_embedder(snapshot_copy)
    return run_guards(sets, snapshot=facts, params=_guard_params(*sets), embedder=embedder)


def _failing_guards(report: GuardReport) -> list[str]:
    failing = [result.guard for result in report.results if result.passed is not True]
    if report.verdict != "pass" and not failing:
        failing.append(report.verdict)
    return failing


def _parse_date_value(value: str) -> str:
    if _WITNESS_DATE_SHAPE.fullmatch(value) is None:
        raise InvalidRun(f"witness date is not a calendar date: {value}")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise InvalidRun(f"witness date is not a calendar date: {value}") from exc
    return value


def _judge_dict(verdict: ClaimVerdict) -> dict[str, object]:
    return {
        "hits": verdict.hits,
        "n": verdict.n,
        "misses": verdict.misses,
        "lower": verdict.lower,
        "passes": verdict.passes,
        "target": verdict.target,
    }


def _outcome_dict(verdict: ClaimVerdict) -> dict[str, object]:
    return {
        "hits": verdict.hits,
        "n": verdict.n,
        "misses": verdict.misses,
        "lower": verdict.lower,
        "passes": verdict.passes,
    }


def _ledger_rows_loose() -> list[dict[str, Any]]:
    path = runledger.canonical_ledger_path(runledger.repo_root())
    try:
        data = path.read_bytes()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in data.split(b"\n"):
        if not line:
            continue
        try:
            parsed = json.loads(line.decode("utf-8"))
        except UnicodeDecodeError, ValueError:
            continue
        if isinstance(parsed, dict):
            rows.append(cast(dict[str, Any], parsed))
    return rows


def _report_carries_judge(run_id: object) -> bool:
    if not isinstance(run_id, str):
        return False
    path = runledger.canonical_ledger_path(runledger.repo_root()).parent / "reports" / f"{run_id}.json"
    if not path.exists():
        return False
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, ValueError:
        return True
    return not isinstance(parsed, dict) or isinstance(parsed.get("judge"), dict)


def _run_spends_digest(run_id: str, rows: Sequence[Mapping[str, Any]]) -> bool:
    if _report_carries_judge(run_id):
        return True
    run_rows = [row for row in rows if row.get("run_id") == run_id]
    if any(row.get("phase") == "judge" for row in run_rows):
        return any(
            row.get("phase") == "judge" and row.get("status") == "finished" for row in run_rows
        ) or any(row.get("phase") == "guard" and row.get("status") == "finished" for row in run_rows)
    return False


def _find_spent_run(probe_set_digest: str, candidate_run_id: str) -> tuple[str, str] | None:
    rows = _ledger_rows_loose()
    candidates = [row for row in rows if row.get("probe_set_digest") == probe_set_digest]
    offending: list[tuple[int, str]] = []
    for row in candidates:
        run_id = row.get("run_id")
        if not isinstance(run_id, str) or run_id == candidate_run_id:
            continue
        if not _run_spends_digest(run_id, rows):
            continue
        offending.append((int(row.get("seq") or 0), run_id))
    if not offending:
        return None
    offending.sort(key=lambda item: item[0])
    chosen = offending[-1][1]
    report = runledger.canonical_ledger_path(runledger.repo_root()).parent / "reports" / f"{chosen}.json"
    return chosen, str(report) if report.exists() else "absent"


def _claim_precheck_refusal(probe_set_digest: str, run_id: str, message: str) -> int:
    print(f"claim refused: {message}; nothing written", file=sys.stderr)
    if message.startswith("rule 5:"):
        spent = _find_spent_run(probe_set_digest, run_id)
        if spent is not None:
            spent_run, report_ref = spent
            print(
                f"judge digest {probe_set_digest} spent under O-26: run {spent_run}; report {report_ref}",
                file=sys.stderr,
            )
    return 1


def _mechanism_for_row() -> dict[str, object]:
    return dict(_INACTIVE_MECHANISM)


def _handle_claim_refusal(
    *,
    message: str,
    row: dict[str, object],
    report_path: Path,
    judge_digest: str,
) -> int:
    print(
        f"claim refused: {message}; report {report_path}; judge digest {judge_digest} spent under O-26",
        file=sys.stderr,
    )
    refusal_row = dict(row)
    refusal_row["outcome"] = None
    refusal_row["refusal"] = message
    try:
        runledger.append_row(refusal_row)
    except InvalidRun, OSError:
        print(
            f"claim refused: {message}; report {report_path}; "
            f"judge digest {judge_digest} spent under O-26; refusal row not appended",
            file=sys.stderr,
        )
    return 1


def _handle_claim_abort(*, report_path: Path, judge_digest: str) -> int:
    print(
        f"claim aborted; report {report_path}; judge digest {judge_digest} spent under O-26",
        file=sys.stderr,
    )
    return 1


def warm_replay_home(
    snapshot_copy: Path, temp_root: Path, *, index: int, projection_bytes: bytes
) -> HomeSample:
    home = neutral_app.restore_work_home(snapshot_copy, temp_root, index=index)
    warm = neutral_app.warm_up_home(home)
    config_file_sha256, work_home_state_sha256 = sample_home(home)
    if work_home_state_sha256 != warm.digest_a.digest:
        raise InvalidRun(f"replay homes disagree: work_home_state_sha256 in {Path(home).name}")
    verify_projection(home, projection_bytes)
    return HomeSample(
        home=Path(home),
        config_file_sha256=config_file_sha256,
        work_home_state_sha256=work_home_state_sha256,
    )


def prepare_replay_homes(
    snapshot_copy: Path,
    temp_root: Path,
    *,
    projection_bytes: bytes,
    calibration_row: Mapping[str, object],
    count: int = 3,
) -> tuple[HomeSample, ...]:
    samples = tuple(
        warm_replay_home(
            snapshot_copy,
            temp_root,
            index=index,
            projection_bytes=projection_bytes,
        )
        for index in range(count)
    )
    expected_config = calibration_row.get("config_file_sha256")
    expected_state = calibration_row.get("work_home_state_sha256")
    for index, sample in enumerate(samples):
        if sample.config_file_sha256 != expected_config:
            raise InvalidRun(f"replay homes disagree: config_file_sha256 in replay-{index}")
        if sample.work_home_state_sha256 != expected_state:
            raise InvalidRun(f"replay homes disagree: work_home_state_sha256 in replay-{index}")
    return samples


def _probe_request(probe: Any) -> Any:
    return neutral_app.ProbeRequest(
        qid=probe.qid,
        profile_id=DEFAULT_PROFILE_ID,
        query=probe.cue,
        family_ids=tuple(member.chunk_id for member in probe.family),
        family_hashes=tuple(member.normalized_text_sha256 for member in probe.family),
    )


def _probe_requests(judge_set: ProbeSet, guard_report: GuardReport) -> list[Any]:
    verified = guard_report.computed_presence
    requests: list[Any] = []
    for probe in judge_set.entries:
        if probe.kind == "honest_empty" or probe.stratum == "self_cue":
            continue
        if verified.get(probe.qid) is not True:
            continue
        requests.append(_probe_request(probe))
    return requests


def run_cold_replays(
    homes: Sequence[HomeSample],
    *,
    judge_set: ProbeSet,
    tune_set: ProbeSet,
    guard_report: GuardReport,
    denominator: int,
    projection_bytes: bytes,
) -> ClaimVerdict:
    if judge_set.phase != "judge":
        raise InvalidRun("claim requires the judge probe set")
    if tune_set.phase != "tune":
        raise InvalidRun("claim requires the tune probe set")
    requests = _probe_requests(judge_set, guard_report)
    if len(requests) != denominator:
        raise InvalidRun("primary bucket size does not match the denominator")
    outcomes_per_home: list[tuple[Any, ...]] = []
    for sample in homes:
        pass_ = neutral_app.serve_probe_pass(sample.home, requests)
        if pass_.digest_b.digest != sample.work_home_state_sha256:
            raise InvalidRun(f"replay digest drift in {sample.home}")
        outcomes_per_home.append(
            tuple(
                (
                    outcome.qid,
                    outcome.hit,
                    outcome.rank,
                    outcome.tokens_used,
                    outcome.served_ids,
                )
                for outcome in pass_.outcomes
            )
        )
    if outcomes_per_home and any(outcomes != outcomes_per_home[0] for outcomes in outcomes_per_home[1:]):
        raise InvalidRun("cold replays disagree across homes")
    first = outcomes_per_home[0] if outcomes_per_home else ()
    hits = sum(1 for outcome in first if outcome[1])
    return stats.claim_verdict(hits, denominator)


def _claim_identity_and_sets(
    args: argparse.Namespace,
) -> tuple[ProbeSet, ProbeSet, dict[str, object], bytes]:
    judge_set = _load_probe_set(Path(args.probe_set), "judge")
    tune_set = _load_probe_set(Path(args.compare), "tune")
    identity, projection_bytes = _resolve_identity(
        pin_path=Path(args.pin), snapshot_copy=Path(args.snapshot), probe_set=judge_set
    )
    return judge_set, tune_set, identity, projection_bytes


def cmd_claim(args: argparse.Namespace) -> int:
    witness_name = args.witness
    if not isinstance(witness_name, str) or not witness_name.strip():
        raise InvalidRun("witness must be non-blank")
    witness_date = (
        _parse_date_value(args.witness_date)
        if args.witness_date is not None
        else datetime.now(UTC).date().isoformat()
    )
    if args.partition != "judge":
        raise InvalidRun("claim requires partition judge")
    dirty = worktree_dirty_paths(runledger.repo_root())
    if dirty:
        raise InvalidRun("worktree is dirty: " + ", ".join(dirty))
    temp_root = _temp_root(args.temp_root)
    snapshot_copy = Path(args.snapshot)
    isolation.validate_temp_root(temp_root, snapshot_copy)
    judge_set, tune_set, identity, projection_bytes = _claim_identity_and_sets(args)
    judge_digest = judge_set.frozen_sha256
    try:
        calibration_row = runledger.latest_calibration_row()
    except InvalidRun as exc:
        print(f"claim refused: {exc}; nothing written", file=sys.stderr)
        return 1
    run_id, attempt_id = runledger.open_run(command="claim", phase="judge", probe_set_digest=judge_digest)
    flat = _flat_identity(identity, calibration_row.row_sha256)
    try:
        runledger.claim_precheck(judge_digest, run_id=run_id, identity=flat)
    except InvalidRun as exc:
        return _claim_precheck_refusal(judge_digest, run_id, str(exc))
    started = _row(
        phase="judge",
        status="started",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=judge_digest,
        probe_set_phase="judge",
    )
    runledger.append_row(started)
    guard_report = _run_guard_pass(
        snapshot_copy=snapshot_copy,
        identity=identity,
        sets=(judge_set, tune_set),
    )
    failing = _failing_guards(guard_report)
    if failing:
        print("guards failed: " + ", ".join(failing), file=sys.stderr)
        return 1
    denominator = validate_buckets(judge_set, verified=guard_report.computed_presence).primary
    homes = prepare_replay_homes(
        snapshot_copy,
        temp_root,
        projection_bytes=projection_bytes,
        calibration_row=asdict(calibration_row),
    )
    verdict = run_cold_replays(
        homes,
        judge_set=judge_set,
        tune_set=tune_set,
        guard_report=guard_report,
        denominator=denominator,
        projection_bytes=projection_bytes,
    )
    report_path, report_sha = runledger.write_report(
        run_id, {"guard": guard_report.to_dict(), "judge": _judge_dict(verdict)}
    )
    guard_finished = _row(
        phase="guard",
        status="finished",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=judge_digest,
        probe_set_phase="judge",
    )
    guard_finished["compared_probe_set_digest"] = tune_set.frozen_sha256
    guard_finished["report_sha256"] = report_sha
    guard_finished["guard_report_sha256"] = report_sha
    try:
        runledger.append_row(guard_finished)
    except InvalidRun, OSError:
        return _handle_claim_abort(report_path=report_path, judge_digest=judge_digest)
    judge_finished = _row(
        phase="judge",
        status="finished",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=judge_digest,
        probe_set_phase="judge",
    )
    judge_finished["mechanism"] = _mechanism_for_row()
    judge_finished["calibration_row_sha256"] = calibration_row.row_sha256
    judge_finished["guard_report_sha256"] = report_sha
    judge_finished["outcome"] = _outcome_dict(verdict)
    judge_finished["report_sha256"] = report_sha
    judge_finished["witness"] = {"name": witness_name, "date": witness_date}
    judge_finished["config_file_sha256"] = homes[0].config_file_sha256
    judge_finished["work_home_state_sha256"] = homes[0].work_home_state_sha256
    try:
        runledger.claim_allowed(judge_finished)
    except InvalidRun as exc:
        return _handle_claim_refusal(
            message=str(exc),
            row=judge_finished,
            report_path=report_path,
            judge_digest=judge_digest,
        )
    try:
        runledger.append_row(judge_finished)
    except InvalidRun, OSError:
        return _handle_claim_abort(report_path=report_path, judge_digest=judge_digest)
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    dirty = worktree_dirty_paths(runledger.repo_root())
    if dirty:
        raise InvalidRun("worktree is dirty: " + ", ".join(dirty))
    partition = args.partition
    if partition not in ("tune", "judge"):
        raise InvalidRun("partition must be tune or judge")
    primary = _load_probe_set(Path(args.probe_set), partition)
    other_phase = "judge" if partition == "tune" else "tune"
    compared = _load_probe_set(Path(args.compare), other_phase)
    snapshot_copy = Path(args.snapshot)
    identity, _projection_bytes = _resolve_identity(
        pin_path=Path(args.pin), snapshot_copy=snapshot_copy, probe_set=primary
    )
    run_id, attempt_id = runledger.open_run(
        command="guard", phase="guard", probe_set_digest=primary.frozen_sha256
    )
    started = _row(
        phase="guard",
        status="started",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=primary.frozen_sha256,
        probe_set_phase=partition,
    )
    runledger.append_row(started)
    report = _run_guard_pass(
        snapshot_copy=snapshot_copy,
        identity=identity,
        sets=(primary, compared),
    )
    report_path, report_sha = runledger.write_report(run_id, {"guard": report.to_dict()})
    finished = _row(
        phase="guard",
        status="finished",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=primary.frozen_sha256,
        probe_set_phase=partition,
    )
    finished["compared_probe_set_digest"] = compared.frozen_sha256
    finished["report_sha256"] = report_sha
    finished["guard_report_sha256"] = report_sha
    runledger.append_row(finished)
    print(f"guard report written: {report_path}")
    return 0


def cmd_funnel(args: argparse.Namespace) -> int:
    if args.partition == "judge":
        raise InvalidRun("funnel refuses partition judge")
    dirty = worktree_dirty_paths(runledger.repo_root())
    if dirty:
        raise InvalidRun("worktree is dirty: " + ", ".join(dirty))
    temp_root = _temp_root(args.temp_root)
    snapshot_copy = Path(args.snapshot)
    isolation.validate_temp_root(temp_root, snapshot_copy)
    tune_set = _load_probe_set(Path(args.probe_set), args.partition)
    identity, _projection_bytes = _resolve_identity(
        pin_path=Path(args.pin), snapshot_copy=snapshot_copy, probe_set=tune_set
    )
    run_id, attempt_id = runledger.open_run(
        command="funnel", phase="funnel", probe_set_digest=tune_set.frozen_sha256
    )
    started = _row(
        phase="funnel",
        status="started",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=tune_set.frozen_sha256,
        probe_set_phase=tune_set.phase,
    )
    runledger.append_row(started)
    home = neutral_app.restore_work_home(snapshot_copy, temp_root, index=0)
    with neutral_app.open_neutral_app(home) as surface:
        before = sample_home(home)
        report = funnel.run_funnel(surface, tune_set, config=funnel.FunnelConfig())
    after = sample_home(home)
    if before[0] != after[0]:
        raise InvalidRun("funnel home sample drift: config_file_sha256")
    if before[1] != after[1]:
        raise InvalidRun("funnel home sample drift: work_home_state_sha256")
    report_path, report_sha = runledger.write_report(run_id, {"funnel": report.to_dict()})
    finished = _row(
        phase="funnel",
        status="finished",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=tune_set.frozen_sha256,
        probe_set_phase=tune_set.phase,
    )
    finished["config_file_sha256"] = before[0]
    finished["work_home_state_sha256"] = before[1]
    finished["report_sha256"] = report_sha
    runledger.append_row(finished)
    print(f"funnel report written: {report_path}")
    return 0


def cmd_diagnose_order(args: argparse.Namespace) -> int:
    if args.partition == "judge":
        raise InvalidRun("diagnose-order refuses partition judge")
    dirty = worktree_dirty_paths(runledger.repo_root())
    if dirty:
        raise InvalidRun("worktree is dirty: " + ", ".join(dirty))
    temp_root = _temp_root(args.temp_root)
    snapshot_copy = Path(args.snapshot)
    isolation.validate_temp_root(temp_root, snapshot_copy)
    tune_set = _load_probe_set(Path(args.probe_set), args.partition)
    identity, _projection_bytes = _resolve_identity(
        pin_path=Path(args.pin), snapshot_copy=snapshot_copy, probe_set=tune_set
    )
    run_id, attempt_id = runledger.open_run(
        command="diagnose-order",
        phase="diagnostic_sequential",
        probe_set_digest=tune_set.frozen_sha256,
    )
    started = _row(
        phase="diagnostic_sequential",
        status="started",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=tune_set.frozen_sha256,
        probe_set_phase=tune_set.phase,
    )
    runledger.append_row(started)
    home = neutral_app.restore_work_home(snapshot_copy, temp_root, index=0)
    neutral_app.warm_up_home(home)
    requests = [
        _probe_request(probe)
        for probe in tune_set.entries
        if probe.kind in {"positive", "miss_seed"} and probe.family
    ]
    forward = neutral_app.serve_probe_pass(home, requests)
    reverse = neutral_app.serve_probe_pass(home, list(reversed(requests)))
    reverse_hits = {outcome.qid: outcome.hit for outcome in reverse.outcomes}
    flips = sorted(
        outcome.qid
        for outcome in forward.outcomes
        if reverse_hits.get(outcome.qid) is not None and reverse_hits[outcome.qid] != outcome.hit
    )
    payload = {
        "diagnostic_sequential": {
            "probe_set_digest": tune_set.frozen_sha256,
            "probe_set_phase": tune_set.phase,
            "order": [probe.qid for probe in requests],
            "flips": flips,
            "forward": [
                {"qid": outcome.qid, "hit": outcome.hit, "rank": outcome.rank} for outcome in forward.outcomes
            ],
        }
    }
    report_path, report_sha = runledger.write_report(run_id, payload)
    finished = _row(
        phase="diagnostic_sequential",
        status="finished",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=tune_set.frozen_sha256,
        probe_set_phase=tune_set.phase,
    )
    finished["report_sha256"] = report_sha
    runledger.append_row(finished)
    print(f"diagnose-order report written: {report_path}")
    return 0


def _funnel_predecessor(tune_digest: str, identity: Mapping[str, object]) -> dict[str, Any]:
    rows = _ledger_rows_loose()
    funnels = [
        row
        for row in rows
        if row.get("phase") == "funnel"
        and row.get("status") == "finished"
        and row.get("probe_set_digest") == tune_digest
    ]
    if not funnels:
        raise InvalidRun("calibrate requires a finished funnel row on the tune digest")
    predecessor = max(funnels, key=lambda row: int(row.get("seq") or 0))
    run_id = cast(str, predecessor["run_id"])
    report_path = runledger.canonical_ledger_path(runledger.repo_root()).parent / "reports" / f"{run_id}.json"
    try:
        report_bytes = report_path.read_bytes()
    except OSError as exc:
        raise InvalidRun(f"calibrate predecessor report is unreadable: {exc}") from exc
    if hashlib.sha256(report_bytes).hexdigest() != predecessor.get("report_sha256"):
        raise InvalidRun("calibrate predecessor report sha256 mismatch")
    try:
        report = json.loads(report_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise InvalidRun(f"calibrate predecessor report is invalid JSON: {exc}") from exc
    if not isinstance(report, dict):
        raise InvalidRun("calibrate predecessor report is not an object")
    section = report.get("funnel")
    if not isinstance(section, dict):
        raise InvalidRun("calibrate predecessor report has no funnel section")
    if section.get("probe_set_digest") != tune_digest:
        raise InvalidRun("calibrate predecessor report probe_set_digest mismatch")
    if section.get("stop_rule") != "continue":
        raise InvalidRun("calibrate predecessor stop_rule is not continue")
    for key in (
        "snapshot",
        "baseline_sha256",
        "retrieval_surface_sha256",
        "tested_code_revision",
        "rules_sha256",
        "config_sha256",
    ):
        if predecessor.get(key) != identity[key]:
            raise InvalidRun(f"calibrate predecessor identity mismatch: {key}")
    predecessor_mechanism = predecessor.get("mechanism")
    current_mechanism = cast(Mapping[str, object], identity["mechanism"])
    if predecessor_mechanism is None:
        pre_map: Mapping[str, object] = _INACTIVE_MECHANISM
    elif isinstance(predecessor_mechanism, Mapping):
        pre_map = cast(Mapping[str, object], predecessor_mechanism)
    else:
        raise InvalidRun("calibrate predecessor mechanism is malformed")
    if pre_map.get("constants") != current_mechanism.get("constants"):
        raise InvalidRun("calibrate predecessor mechanism.constants mismatch")
    if pre_map.get("module_sha256") != current_mechanism.get("module_sha256"):
        raise InvalidRun("calibrate predecessor mechanism.module_sha256 mismatch")
    return predecessor


def cmd_calibrate(args: argparse.Namespace) -> int:
    if args.partition == "judge":
        raise InvalidRun("calibrate refuses partition judge")
    dirty = worktree_dirty_paths(runledger.repo_root())
    if dirty:
        raise InvalidRun("worktree is dirty: " + ", ".join(dirty))
    temp_root = _temp_root(args.temp_root)
    snapshot_copy = Path(args.snapshot)
    isolation.validate_temp_root(temp_root, snapshot_copy)
    tune_set = _load_probe_set(Path(args.probe_set), args.partition)
    identity, projection_bytes = _resolve_identity(
        pin_path=Path(args.pin), snapshot_copy=snapshot_copy, probe_set=tune_set
    )
    tune_digest = tune_set.frozen_sha256
    predecessor = _funnel_predecessor(tune_digest, identity)
    run_id, attempt_id = runledger.open_run(
        command="calibrate", phase="calibration", probe_set_digest=tune_digest
    )
    started = _row(
        phase="calibration",
        status="started",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=tune_digest,
        probe_set_phase=tune_set.phase,
    )
    started["mechanism"] = _mechanism_for_row()
    runledger.append_row(started)
    home = neutral_app.restore_work_home(snapshot_copy, temp_root, index=0)
    neutral_app.warm_up_home(home)
    config_file_sha256, work_home_state_sha256 = sample_home(home)
    verify_projection(home, projection_bytes)
    if config_file_sha256 != predecessor.get("config_file_sha256"):
        raise InvalidRun("calibration home sample disagrees: config_file_sha256")
    if work_home_state_sha256 != predecessor.get("work_home_state_sha256"):
        raise InvalidRun("calibration home sample disagrees: work_home_state_sha256")
    predecessor_report = predecessor.get("report_sha256")
    payload = {
        "calibration": {
            "probe_set_digest": tune_digest,
            "probe_set_phase": tune_set.phase,
            "cited_report_sha256": predecessor_report,
            "stop_rule": "continue",
            "identity": {
                key: identity[key]
                for key in (
                    "snapshot",
                    "baseline_sha256",
                    "tested_code_revision",
                    "retrieval_surface_sha256",
                    "rules_sha256",
                    "config_sha256",
                )
            },
        }
    }
    report_path, report_sha = runledger.write_report(run_id, payload)
    finished = _row(
        phase="calibration",
        status="finished",
        run_id=run_id,
        attempt_id=attempt_id,
        identity=identity,
        probe_set_digest=tune_digest,
        probe_set_phase=tune_set.phase,
    )
    finished["mechanism"] = _mechanism_for_row()
    finished["config_file_sha256"] = config_file_sha256
    finished["work_home_state_sha256"] = work_home_state_sha256
    finished["report_sha256"] = report_sha
    finished["cited_report_sha256"] = predecessor_report
    runledger.append_row(finished)
    print(f"calibration report written: {report_path}")
    return 0


def cmd_init_ledger(args: argparse.Namespace) -> int:
    report = runledger.init_ledger(signer=args.signer)
    print(f"ledger head_seq={report.head_seq}")
    return 0


def cmd_verify_ledger(args: argparse.Namespace) -> int:
    chain = runledger.verify_chain()
    head_seq, _head_sha = runledger.check_published_prefix()
    print(f"ledger verified: rows={chain.rows} head_seq={chain.head_seq} published_head_seq={head_seq}")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    report = runledger.publish_prefix(published_by=args.published_by, published_at=args.published_at)
    print(f"published head_seq={report.head_seq}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mnemoseed_local.eval.realcorpus_recall.probe_run")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init-ledger", help="create or seed the live run ledger")
    init.add_argument("--signer", default=None)

    sub.add_parser("verify-ledger", help="verify the live ledger and published prefix")

    publish = sub.add_parser("publish", help="publish the live ledger prefix")
    publish.add_argument("--published-by", required=True)
    publish.add_argument("--published-at", default=None)

    def data_parser(name: str, help_text: str) -> argparse.ArgumentParser:
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--pin", required=True)
        command.add_argument("--snapshot", required=True)
        command.add_argument("--probe-set", dest="probe_set", required=True)
        command.add_argument("--partition", required=True, choices=("tune", "judge"))
        return command

    guard = data_parser("guard", "run the guard pass")
    guard.add_argument("--compare", required=True)

    for name, help_text in (
        ("funnel", "run the funnel diagnostic on the tune set"),
        ("diagnose-order", "run the sequential order diagnostic"),
        ("calibrate", "record the calibration row"),
    ):
        command = data_parser(name, help_text)
        command.add_argument("--temp-root", dest="temp_root", default=None)

    claim = data_parser("claim", "run the judge claim")
    claim.add_argument("--compare", required=True)
    claim.add_argument("--witness", required=True)
    claim.add_argument("--witness-date", dest="witness_date", default=None)
    claim.add_argument("--temp-root", dest="temp_root", default=None)
    return parser


_HANDLERS = {
    "init-ledger": cmd_init_ledger,
    "verify-ledger": cmd_verify_ledger,
    "publish": cmd_publish,
    "guard": cmd_guard,
    "funnel": cmd_funnel,
    "diagnose-order": cmd_diagnose_order,
    "calibrate": cmd_calibrate,
    "claim": cmd_claim,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        handler = _HANDLERS[args.command]
        return handler(args)
    except (InvalidRun, OSError, ValueError, httpx.HTTPError) as exc:
        message = str(exc) or type(exc).__name__
        print(f"error: {message.splitlines()[0]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

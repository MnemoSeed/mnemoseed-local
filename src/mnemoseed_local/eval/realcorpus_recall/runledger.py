"""Run ledger for the real-corpus recall evaluation."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, cast

from mnemoseed_local.eval.realcorpus_recall import isolation, manifest
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

LEDGER_DIRNAME = "462-eval-ledger"
LEDGER_FILENAME = "run-ledger.jsonl"
COMMITTED_RELPATH = "docs/zh/eval/realcorpus-recall/run-ledger"
SNAPSHOT_FILENAME = "snapshot.jsonl"
CUSTODY_FILENAME = "custody.json"
COMMITTED_RELPATHS = (COMMITTED_RELPATH + "/snapshot.jsonl", COMMITTED_RELPATH + "/custody.json")
FROZEN_RELPATHS = (
    "docs/zh/eval/realcorpus-recall/corpus_manifest.sha256",
    "docs/zh/eval/realcorpus-recall/queries-v1.json",
)
PROTECTED_RELPATHS = COMMITTED_RELPATHS + FROZEN_RELPATHS
ROW_SCHEMA = "mnemoseed.run-ledger-row/1"
CUSTODY_SCHEMA = "mnemoseed.run-ledger-custody/1"
PHASES = ("genesis", "guard", "funnel", "tune", "calibration", "judge", "diagnostic_sequential")
GENESIS_PREV = "0" * 64

_LOWER_HEX = frozenset("0123456789abcdef")
_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_REFUSAL_RE = re.compile(r"^rule [1-8]: \S")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SNAPSHOT_KEYS = (
    "corpus_manifest_sha256",
    "config_sha256",
    "embedder_model_version",
    "row_count",
    "vector_sha256",
    "score_sha256",
    "model_sha256",
    "semantic_root_sha256",
)
_OUTCOME_KEYS = ("hits", "n", "misses", "lower", "passes")
_CUSTODY_KEYS = frozenset(
    {"schema", "genesis_row_sha256", "head_seq", "head_row_sha256", "published_by", "published_at"}
)
_FIELDS = (
    "schema",
    "seq",
    "utc",
    "run_id",
    "attempt_id",
    "phase",
    "status",
    "probe_set_digest",
    "probe_set_phase",
    "compared_probe_set_digest",
    "snapshot",
    "baseline_sha256",
    "tested_code_revision",
    "retrieval_surface_sha256",
    "rules_sha256",
    "config_sha256",
    "config_file_sha256",
    "work_home_state_sha256",
    "mechanism",
    "calibration_row_sha256",
    "guard_report_sha256",
    "outcome",
    "refusal",
    "report_sha256",
    "cited_report_sha256",
    "witness",
    "signer",
    "date",
    "prev_sha256",
    "row_sha256",
)
_GENERATED_FIELDS = ("seq", "utc", "prev_sha256", "row_sha256")
_APPENDABLE_FIELDS = tuple(name for name in _FIELDS if name not in _GENERATED_FIELDS)
_COMMAND_PHASES = {
    "claim": "judge",
    "guard": "guard",
    "funnel": "funnel",
    "diagnose-order": "diagnostic_sequential",
    "calibrate": "calibration",
}
_IDENTITY_KEYS = frozenset(
    {
        "calibration_row_sha256",
        "retrieval_surface_sha256",
        "tested_code_revision",
        "rules_sha256",
        "config_sha256",
        "snapshot",
        "baseline_sha256",
        "mechanism.constants",
        "mechanism.module_sha256",
    }
)


@dataclass(frozen=True)
class LedgerRow:
    schema: str
    seq: int
    utc: str
    run_id: str
    attempt_id: str
    phase: str
    status: str
    probe_set_digest: str | None
    probe_set_phase: str | None
    compared_probe_set_digest: str | None
    snapshot: dict[str, object] | None
    baseline_sha256: str | None
    tested_code_revision: str
    retrieval_surface_sha256: str
    rules_sha256: str | None
    config_sha256: str | None
    config_file_sha256: str | None
    work_home_state_sha256: str | None
    mechanism: dict[str, object] | None
    calibration_row_sha256: str | None
    guard_report_sha256: str | None
    outcome: dict[str, object] | None
    refusal: str | None
    report_sha256: str | None
    cited_report_sha256: str | None
    witness: dict[str, object] | None
    signer: str | None
    date: str | None
    prev_sha256: str
    row_sha256: str


@dataclass(frozen=True)
class ChainReport:
    rows: int
    head_seq: int
    head_row_sha256: str
    genesis_row_sha256: str


@dataclass(frozen=True)
class PublishReport:
    head_seq: int
    head_row_sha256: str
    genesis_row_sha256: str
    snapshot_sha256: str


def repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def canonical_ledger_path(root: Path) -> Path:
    return root.parent / "runs" / LEDGER_DIRNAME / LEDGER_FILENAME


def committed_ledger_dir() -> Path:
    return repo_root() / COMMITTED_RELPATH


def _ledger_dir() -> Path:
    return canonical_ledger_path(repo_root()).parent


def _validated_ledger_path() -> Path:
    path = canonical_ledger_path(repo_root())
    isolation._validate_spelling(path)
    if isolation._same_or_within(path, repo_root()):
        raise InvalidRun("ledger path lies inside the repository")
    for live in isolation._live_roots():
        if isolation._same_or_within(path, live):
            raise InvalidRun("ledger path lies inside a live home")
    protected = [repo_root() / relative for relative in PROTECTED_RELPATHS]
    isolation.validate_output(path, repo_root(), protected)
    return path


def ledger_path() -> Path:
    path = _validated_ledger_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InvalidRun(f"cannot create ledger directory: {exc}") from exc
    return path


def _open_ledger(path: Path) -> Path:
    expected = canonical_ledger_path(repo_root())
    if isolation._norm_path(path) != isolation._norm_path(expected):
        raise InvalidRun("ledger path is not canonical")
    return ledger_path()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_bytes(payload: object) -> bytes:
    try:
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise InvalidRun(f"cannot serialize canonical JSON: {exc}") from exc


def canonical_row(row: Mapping[str, object]) -> bytes:
    payload = {key: value for key, value in row.items() if key != "row_sha256"}
    return _canonical_json_bytes(payload)


def row_sha256(row: Mapping[str, object]) -> str:
    return _sha256_hex(canonical_row(row))


def _line_bytes(row: Mapping[str, object]) -> bytes:
    return _canonical_json_bytes(dict(row)) + b"\n"


def _custody_bytes(payload: Mapping[str, object]) -> bytes:
    return _canonical_json_bytes(dict(payload)) + b"\n"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _utc_today() -> str:
    return datetime.now(UTC).date().isoformat()


def _reject_duplicate_keys(pairs: list[tuple[Any, Any]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if not isinstance(key, str):
            raise InvalidRun("JSON object key must be a string")
        if key in result:
            raise InvalidRun(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(token: str) -> NoReturn:
    raise InvalidRun(f"non-finite JSON constant: {token}")


def _reject_nonfinite(value: object) -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidRun("non-finite JSON number")
    elif isinstance(value, dict):
        for item in value.values():
            _reject_nonfinite(item)
    elif isinstance(value, list):
        for item in value:
            _reject_nonfinite(item)


def _strict_loads(text: str) -> object:
    try:
        value: object = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except InvalidRun:
        raise
    except (ValueError, RecursionError) as exc:
        raise InvalidRun(f"invalid JSON: {exc}") from exc
    _reject_nonfinite(value)
    return value


def _try_parse_strict_object(data: bytes) -> dict[str, Any] | None:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        value = _strict_loads(text)
    except InvalidRun:
        return None
    if not isinstance(value, dict):
        return None
    return cast(dict[str, Any], value)


def _require_hex(value: object, length: int, label: str) -> str:
    if not isinstance(value, str) or len(value) != length or any(char not in _LOWER_HEX for char in value):
        raise InvalidRun(f"{label} must be {length} lowercase hex")
    return value


def _require_null(value: object, label: str) -> None:
    if value is not None:
        raise InvalidRun(f"{label} must be null")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_date(value: object) -> bool:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_utc(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    return parsed.utcoffset() == timedelta(0)


def _validate_snapshot(value: object) -> None:
    if not isinstance(value, dict):
        raise InvalidRun("snapshot must be an object")
    if set(value) != set(_SNAPSHOT_KEYS):
        raise InvalidRun("snapshot must carry exactly the eight fields")
    for key in _SNAPSHOT_KEYS:
        item = value[key]
        if key == "row_count":
            if not _is_int(item) or item < 0:
                raise InvalidRun("snapshot.row_count must be a non-negative int")
        elif not isinstance(item, str):
            raise InvalidRun(f"snapshot.{key} must be a string")


def _validate_mechanism(value: object) -> None:
    if not isinstance(value, dict):
        raise InvalidRun("mechanism must be an object")
    if set(value) != {"constants", "module", "module_sha256"}:
        raise InvalidRun("mechanism must carry exactly constants, module and module_sha256")
    module = value["module"]
    if module is not None and not isinstance(module, str):
        raise InvalidRun("mechanism.module must be a string or null")
    if not isinstance(value["constants"], dict):
        raise InvalidRun("mechanism.constants must be an object")
    module_sha = value["module_sha256"]
    if module_sha is not None:
        _require_hex(module_sha, 64, "mechanism.module_sha256")


def _validate_outcome(value: object) -> None:
    if not isinstance(value, dict):
        raise InvalidRun("outcome must be an object")
    if set(value) != set(_OUTCOME_KEYS):
        raise InvalidRun("outcome must carry exactly hits, n, misses, lower and passes")
    hits = value["hits"]
    total = value["n"]
    misses = value["misses"]
    lower = value["lower"]
    passes = value["passes"]
    if not _is_int(hits) or not _is_int(total) or not _is_int(misses):
        raise InvalidRun("outcome counts must be ints")
    hits_count = cast(int, hits)
    total_count = cast(int, total)
    misses_count = cast(int, misses)
    if not isinstance(lower, float) or not math.isfinite(lower):
        raise InvalidRun("outcome.lower must be a finite float")
    if not isinstance(passes, bool):
        raise InvalidRun("outcome.passes must be a bool")
    if total_count <= 0:
        raise InvalidRun("outcome.n must be positive")
    if hits_count < 0 or hits_count > total_count:
        raise InvalidRun("outcome.hits out of range")
    if hits_count + misses_count != total_count:
        raise InvalidRun("outcome hits and misses must sum to n")


def _validate_witness(value: object) -> None:
    if not isinstance(value, dict):
        raise InvalidRun("witness must be an object")
    if set(value) != {"name", "date"}:
        raise InvalidRun("witness must carry exactly name and date")
    if not isinstance(value["name"], str):
        raise InvalidRun("witness name must be a string")
    if not _is_date(value["date"]):
        raise InvalidRun("witness date must be a YYYY-MM-DD calendar date")


def _validate_custody(obj: Mapping[str, object]) -> None:
    if set(obj) != _CUSTODY_KEYS:
        raise InvalidRun("custody must carry exactly the six fields")
    if obj["schema"] != CUSTODY_SCHEMA:
        raise InvalidRun("custody schema mismatch")
    _require_hex(obj["genesis_row_sha256"], 64, "genesis_row_sha256")
    _require_hex(obj["head_row_sha256"], 64, "head_row_sha256")
    head_seq = obj["head_seq"]
    if not _is_int(head_seq) or cast(int, head_seq) < 1:
        raise InvalidRun("custody head_seq must be a positive int")
    published_by = obj["published_by"]
    if not isinstance(published_by, str) or not published_by.strip():
        raise InvalidRun("custody published_by must be non-blank")
    if not _is_date(obj["published_at"]):
        raise InvalidRun("custody published_at must be a YYYY-MM-DD calendar date")


def _parse_custody_bytes(data: bytes, label: str) -> dict[str, Any]:
    if data.startswith(b"\xef\xbb\xbf"):
        raise InvalidRun(f"{label}: BOM present")
    if b"\r" in data:
        raise InvalidRun(f"{label}: CR present")
    if not data.endswith(b"\n"):
        raise InvalidRun(f"{label}: missing final newline")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidRun(f"{label}: invalid UTF-8") from exc
    parsed = _strict_loads(text)
    if not isinstance(parsed, dict):
        raise InvalidRun(f"{label}: not an object")
    obj = cast(dict[str, Any], parsed)
    if _custody_bytes(obj) != data:
        raise InvalidRun(f"{label}: non-canonical bytes")
    _validate_custody(obj)
    return obj


def validate_row(row: Mapping[str, object]) -> LedgerRow:
    keys = set(row.keys())
    if keys != set(_FIELDS):
        missing = sorted(set(_FIELDS) - keys)
        extra = sorted(keys - set(_FIELDS))
        raise InvalidRun(f"row key mismatch: missing={missing} extra={extra}")
    if row["schema"] != ROW_SCHEMA:
        raise InvalidRun("row schema mismatch")
    seq = row["seq"]
    if not _is_int(seq) or cast(int, seq) < 1:
        raise InvalidRun("seq must be a positive int")
    if not _is_utc(row["utc"]):
        raise InvalidRun("utc must be an ISO-8601 UTC timestamp")
    _require_hex(row["run_id"], 32, "run_id")
    _require_hex(row["attempt_id"], 32, "attempt_id")
    phase_value = row["phase"]
    if not isinstance(phase_value, str) or phase_value not in PHASES:
        raise InvalidRun("phase is not a known phase")
    status_value = row["status"]
    if status_value not in ("started", "finished"):
        raise InvalidRun("status must be started or finished")
    status = cast(str, status_value)
    phase = phase_value
    if phase == "genesis" and status != "finished":
        raise InvalidRun("genesis rows are always finished")
    finished = status == "finished"
    _require_hex(row["tested_code_revision"], 40, "tested_code_revision")
    _require_hex(row["retrieval_surface_sha256"], 64, "retrieval_surface_sha256")
    _require_hex(row["prev_sha256"], 64, "prev_sha256")
    stored_sha = _require_hex(row["row_sha256"], 64, "row_sha256")
    if stored_sha != row_sha256(row):
        raise InvalidRun("row_sha256 does not recompute")

    if phase == "genesis":
        for key in (
            "probe_set_digest",
            "probe_set_phase",
            "compared_probe_set_digest",
            "snapshot",
            "baseline_sha256",
            "rules_sha256",
            "config_sha256",
            "config_file_sha256",
            "work_home_state_sha256",
            "mechanism",
            "calibration_row_sha256",
            "guard_report_sha256",
            "outcome",
            "refusal",
            "report_sha256",
            "cited_report_sha256",
            "witness",
        ):
            _require_null(row[key], key)
        signer = row["signer"]
        if not isinstance(signer, str) or not signer.strip():
            raise InvalidRun("signer must be a non-blank string")
        if not _is_date(row["date"]):
            raise InvalidRun("date must be a YYYY-MM-DD calendar date")
        return LedgerRow(**cast(dict[str, Any], dict(row)))

    _require_hex(row["probe_set_digest"], 64, "probe_set_digest")
    probe_set_phase = row["probe_set_phase"]
    if phase == "guard":
        if probe_set_phase not in ("tune", "judge"):
            raise InvalidRun("guard probe_set_phase must be tune or judge")
    else:
        expected_probe_phase = "judge" if phase == "judge" else "tune"
        if probe_set_phase != expected_probe_phase:
            raise InvalidRun("probe_set_phase does not match phase")
    _validate_snapshot(row["snapshot"])
    _require_hex(row["baseline_sha256"], 64, "baseline_sha256")
    _require_hex(row["rules_sha256"], 64, "rules_sha256")
    _require_hex(row["config_sha256"], 64, "config_sha256")
    _require_null(row["signer"], "signer")
    _require_null(row["date"], "date")

    home_finished = finished and phase in {"funnel", "calibration", "judge"}
    for key in ("config_file_sha256", "work_home_state_sha256"):
        if home_finished:
            _require_hex(row[key], 64, key)
        else:
            _require_null(row[key], key)

    if phase == "guard":
        for key in (
            "mechanism",
            "calibration_row_sha256",
            "outcome",
            "refusal",
            "cited_report_sha256",
            "witness",
        ):
            _require_null(row[key], key)
        if finished:
            _require_hex(row["compared_probe_set_digest"], 64, "compared_probe_set_digest")
            report_sha = _require_hex(row["report_sha256"], 64, "report_sha256")
            guard_sha = _require_hex(row["guard_report_sha256"], 64, "guard_report_sha256")
            if guard_sha != report_sha:
                raise InvalidRun("guard_report_sha256 must equal report_sha256 on a finished guard row")
        else:
            _require_null(row["compared_probe_set_digest"], "compared_probe_set_digest")
            _require_null(row["guard_report_sha256"], "guard_report_sha256")
            _require_null(row["report_sha256"], "report_sha256")
    elif phase in {"funnel", "tune", "diagnostic_sequential"}:
        for key in (
            "compared_probe_set_digest",
            "mechanism",
            "calibration_row_sha256",
            "guard_report_sha256",
            "outcome",
            "refusal",
            "cited_report_sha256",
            "witness",
        ):
            _require_null(row[key], key)
        if finished:
            _require_hex(row["report_sha256"], 64, "report_sha256")
        else:
            _require_null(row["report_sha256"], "report_sha256")
    elif phase == "calibration":
        for key in (
            "compared_probe_set_digest",
            "calibration_row_sha256",
            "guard_report_sha256",
            "outcome",
            "refusal",
            "witness",
        ):
            _require_null(row[key], key)
        _validate_mechanism(row["mechanism"])
        if finished:
            _require_hex(row["report_sha256"], 64, "report_sha256")
            _require_hex(row["cited_report_sha256"], 64, "cited_report_sha256")
        else:
            _require_null(row["report_sha256"], "report_sha256")
            _require_null(row["cited_report_sha256"], "cited_report_sha256")
    else:
        _require_null(row["compared_probe_set_digest"], "compared_probe_set_digest")
        _require_null(row["cited_report_sha256"], "cited_report_sha256")
        if finished:
            _require_hex(row["report_sha256"], 64, "report_sha256")
            _require_hex(row["guard_report_sha256"], 64, "guard_report_sha256")
            _validate_mechanism(row["mechanism"])
            _require_hex(row["calibration_row_sha256"], 64, "calibration_row_sha256")
            _validate_witness(row["witness"])
            outcome = row["outcome"]
            refusal = row["refusal"]
            if (outcome is None) == (refusal is None):
                raise InvalidRun("judge finished row requires exactly one of outcome and refusal")
            if outcome is not None:
                _validate_outcome(outcome)
            else:
                if not isinstance(refusal, str) or not _REFUSAL_RE.match(refusal):
                    raise InvalidRun("refusal must begin with rule <n>: followed by text")
        else:
            for key in (
                "report_sha256",
                "guard_report_sha256",
                "mechanism",
                "calibration_row_sha256",
                "witness",
            ):
                _require_null(row[key], key)
            _require_null(row["outcome"], "outcome")
            _require_null(row["refusal"], "refusal")
    return LedgerRow(**cast(dict[str, Any], dict(row)))


def _parse_chain(data: bytes, label: str) -> list[dict[str, Any]]:
    if data.startswith(b"\xef\xbb\xbf"):
        raise InvalidRun(f"{label}: BOM present")
    if b"\r" in data:
        raise InvalidRun(f"{label}: CR present")
    if not data.endswith(b"\n"):
        raise InvalidRun(f"{label}: missing final newline")
    pieces = data.split(b"\n")
    lines = pieces[:-1]
    if not lines:
        raise InvalidRun(f"{label}: empty ledger")
    rows: list[dict[str, Any]] = []
    previous: str | None = None
    for index, raw_line in enumerate(lines, 1):
        if raw_line == b"":
            raise InvalidRun(f"{label}: blank line")
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidRun(f"{label}: invalid UTF-8") from exc
        parsed = _strict_loads(text)
        if not isinstance(parsed, dict):
            raise InvalidRun(f"{label}: row is not an object")
        row = cast(dict[str, Any], parsed)
        if _line_bytes(row) != raw_line + b"\n":
            raise InvalidRun(f"{label}: non-canonical row bytes")
        validated = validate_row(row)
        if validated.seq != index:
            raise InvalidRun(f"{label}: seq is not contiguous from 1")
        if index == 1:
            if validated.phase != "genesis" or validated.prev_sha256 != GENESIS_PREV:
                raise InvalidRun(f"{label}: row 1 is not a genesis row")
        elif validated.phase == "genesis":
            raise InvalidRun(f"{label}: genesis row beyond seq 1")
        elif validated.prev_sha256 != previous:
            raise InvalidRun(f"{label}: prev_sha256 does not chain")
        rows.append(row)
        previous = validated.row_sha256
    return rows


def _read_live() -> tuple[bytes, list[dict[str, Any]]]:
    path = _validated_ledger_path()
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise InvalidRun(f"ledger is missing or unreadable: {exc}") from exc
    rows = _parse_chain(data, "ledger")
    return data, rows


def _chain_report(rows: list[dict[str, Any]]) -> ChainReport:
    head = rows[-1]
    genesis = rows[0]
    return ChainReport(
        rows=len(rows),
        head_seq=cast(int, head["seq"]),
        head_row_sha256=cast(str, head["row_sha256"]),
        genesis_row_sha256=cast(str, genesis["row_sha256"]),
    )


def verify_chain() -> ChainReport:
    _data, rows = _read_live()
    return _chain_report(rows)


def _published_prefix(live_data: bytes, live_rows: list[dict[str, Any]]) -> tuple[int, str]:
    committed = committed_ledger_dir()
    snapshot_path = committed / SNAPSHOT_FILENAME
    custody_path = committed / CUSTODY_FILENAME
    _check_committed_path(snapshot_path)
    try:
        snapshot_bytes = snapshot_path.read_bytes()
    except OSError as exc:
        raise InvalidRun(f"committed snapshot is missing or unreadable: {exc}") from exc
    snapshot_rows = _parse_chain(snapshot_bytes, "committed snapshot")
    _check_committed_path(custody_path)
    try:
        custody_data = custody_path.read_bytes()
    except OSError as exc:
        raise InvalidRun(f"committed custody is missing or unreadable: {exc}") from exc
    custody = _parse_custody_bytes(custody_data, "committed custody")
    first = snapshot_rows[0]
    last = snapshot_rows[-1]
    if custody["genesis_row_sha256"] != first["row_sha256"]:
        raise InvalidRun("custody genesis_row_sha256 does not match the committed snapshot")
    if custody["head_seq"] != last["seq"]:
        raise InvalidRun("custody head_seq does not match the committed snapshot")
    if custody["head_row_sha256"] != last["row_sha256"]:
        raise InvalidRun("custody head_row_sha256 does not match the committed snapshot")
    if not live_data.startswith(snapshot_bytes):
        raise InvalidRun("committed snapshot is not a byte-identical prefix of the live ledger")
    head_seq = cast(int, custody["head_seq"])
    if len(live_rows) < head_seq:
        raise InvalidRun("live ledger is shorter than the committed head")
    return head_seq, cast(str, custody["head_row_sha256"])


def check_published_prefix() -> tuple[int, str]:
    try:
        data, rows = _read_live()
        return _published_prefix(data, rows)
    except InvalidRun as exc:
        message = str(exc)
        if message.startswith("rule "):
            raise
        raise InvalidRun(f"rule 2: {message}") from exc


def _write_append(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o644)
    try:
        size = os.fstat(fd).st_size
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise OSError("short write")
            os.fsync(fd)
        except OSError as write_exc:
            try:
                os.ftruncate(fd, size)
            except OSError as rollback_exc:
                raise OSError(f"{write_exc}; rollback failed: {rollback_exc}") from rollback_exc
            raise
    finally:
        os.close(fd)


def append_row(row: Mapping[str, object]) -> str:
    path = _open_ledger(canonical_ledger_path(repo_root()))
    for key in ("seq", "prev_sha256", "row_sha256"):
        if key in row:
            raise InvalidRun(f"row must not supply {key}")
    phase = row.get("phase")
    try:
        exists = path.exists()
    except OSError as exc:
        raise InvalidRun(f"cannot inspect ledger: {exc}") from exc
    if phase == "genesis":
        if exists:
            raise InvalidRun("genesis row refused: ledger already exists")
        seq = 1
        prev = GENESIS_PREV
    else:
        if not exists:
            raise InvalidRun("ledger does not exist")
        report = verify_chain()
        seq = report.head_seq + 1
        prev = report.head_row_sha256
    built = dict(row)
    built["utc"] = _utc_now()
    built["seq"] = seq
    built["prev_sha256"] = prev
    if built.get("phase") == "genesis" and seq != 1:
        raise InvalidRun("genesis row must be seq 1")
    built["row_sha256"] = row_sha256(built)
    validate_row(built)
    line = _line_bytes(built)
    try:
        _write_append(path, line)
    except OSError as exc:
        raise InvalidRun(f"ledger append failed: {exc}") from exc
    return cast(str, built["row_sha256"])


def _atomic_write(path: Path, data: bytes) -> None:
    temp_name: str | None = None
    try:
        fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            offset = 0
            while offset < len(data):
                written = os.write(fd, data[offset:])
                if written <= 0:
                    raise OSError("short write")
                offset += written
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp_name, path)
        temp_name = None
    except OSError as exc:
        raise InvalidRun(f"cannot write {path.name}: {exc}") from exc
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def write_report(run_id: str, payload: Mapping[str, object]) -> tuple[Path, str]:
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise InvalidRun("run_id must be 32 lowercase hex")
    if not isinstance(payload, Mapping):
        raise InvalidRun("report payload must be a mapping")
    data = _canonical_json_bytes(dict(payload)) + b"\n"
    reports = _check_reports_dir()
    ledger = _open_ledger(canonical_ledger_path(repo_root()))
    if reports is None:
        reports = ledger.parent / "reports"
        try:
            reports.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InvalidRun(f"cannot create reports directory: {exc}") from exc
    path = reports / f"{run_id}.json"
    _atomic_write(path, data)
    return path, _sha256_hex(data)


def _check_reports_dir() -> Path | None:
    reports = _ledger_dir() / "reports"
    isolation._validate_spelling(reports)
    isolation._assert_no_links_above(reports)
    state = isolation._lstat_optional(reports)
    if state is None:
        return None
    if isolation._is_reparse(state) or not stat.S_ISDIR(state.st_mode):
        raise InvalidRun("reports directory is not a regular directory")
    return reports


def _read_report(run_id: str, prefix: str, *, missing_ok: bool) -> bytes | None:
    reports = _check_reports_dir()
    if reports is None:
        if missing_ok:
            return None
        raise InvalidRun(f"{prefix}: reports directory is missing")
    path = reports / f"{run_id}.json"
    isolation._validate_spelling(path)
    state = isolation._lstat_optional(path)
    if state is None:
        if missing_ok:
            return None
        raise InvalidRun(f"{prefix}: report is missing")
    if isolation._is_reparse(state):
        raise InvalidRun(f"{prefix}: report is a link")
    if not stat.S_ISREG(state.st_mode):
        raise InvalidRun(f"{prefix}: report is not a regular file")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise InvalidRun(f"{prefix}: report is unreadable: {exc}") from exc


def _report_carries_judge(run_id: str) -> bool:
    data = _read_report(run_id, "report", missing_ok=True)
    if data is None:
        return False
    obj = _try_parse_strict_object(data)
    if obj is None:
        return True
    return isinstance(obj.get("judge"), dict)


def _run_has_finished(rows: list[dict[str, Any]], run_id: str) -> bool:
    return any(item["run_id"] == run_id and item["status"] == "finished" for item in rows)


def _run_has_judge_row(rows: list[dict[str, Any]], run_id: str) -> bool:
    return any(item["run_id"] == run_id and item["phase"] == "judge" for item in rows)


def _run_is_open(rows: list[dict[str, Any]], run_id: str) -> bool:
    if _run_has_finished(rows, run_id):
        return False
    return not _report_carries_judge(run_id)


def open_run(*, command: str, phase: str, probe_set_digest: str | None) -> tuple[str, str]:
    expected = _COMMAND_PHASES.get(command)
    if expected is None:
        raise InvalidRun(f"unknown command: {command}")
    if phase != expected:
        raise InvalidRun("command and phase disagree")
    _data, rows = _read_live()
    candidates = [
        item
        for item in rows
        if item["phase"] == phase
        and item["probe_set_digest"] == probe_set_digest
        and item["status"] == "started"
    ]
    candidates.sort(key=lambda item: cast(int, item["seq"]), reverse=True)
    attempt_id = uuid.uuid4().hex
    for item in candidates:
        run_id = cast(str, item["run_id"])
        if _run_is_open(rows, run_id):
            return run_id, attempt_id
    return uuid.uuid4().hex, attempt_id


def latest_calibration_row() -> LedgerRow:
    _data, rows = _read_live()
    finished = [item for item in rows if item["phase"] == "calibration" and item["status"] == "finished"]
    if not finished:
        raise InvalidRun("rule 4: no finished calibration row")
    anchor = max(finished, key=lambda item: cast(int, item["seq"]))
    return validate_row(anchor)


def _rule_chain_rows() -> tuple[bytes, list[dict[str, Any]]]:
    try:
        return _read_live()
    except InvalidRun as exc:
        message = str(exc)
        if message.startswith("rule "):
            raise
        raise InvalidRun(f"rule 1: {message}") from exc


def _rule_published(live_data: bytes, rows: list[dict[str, Any]]) -> tuple[int, str]:
    try:
        return _published_prefix(live_data, rows)
    except InvalidRun as exc:
        message = str(exc)
        if message.startswith("rule "):
            raise
        raise InvalidRun(f"rule 2: {message}") from exc


def _check_rule3(rows: list[dict[str, Any]], head_seq: int, candidate_run_id: str) -> None:
    for item in rows:
        if item["phase"] != "judge" or item["status"] != "finished":
            continue
        run_id = cast(str, item["run_id"])
        if run_id == candidate_run_id:
            raise InvalidRun("rule 3: run already has a finished judge row")
        if cast(int, item["seq"]) > head_seq:
            raise InvalidRun("rule 3: unpublished finished judge row of another run")


def _check_rule5(rows: list[dict[str, Any]], candidate_run_id: str, probe_set_digest: object) -> None:
    for item in rows:
        if item["probe_set_digest"] != probe_set_digest:
            continue
        run_id = cast(str, item["run_id"])
        if run_id == candidate_run_id:
            continue
        phase = item["phase"]
        status = item["status"]
        if phase == "guard" and not _run_has_judge_row(rows, run_id) and not _report_carries_judge(run_id):
            continue
        if phase == "judge" and status == "started" and _run_is_open(rows, run_id):
            continue
        raise InvalidRun(f"rule 5: judge digest is spent by run {run_id} ({phase}/{status})")


def _recomputed_surface() -> str:
    try:
        return retrieval_surface_sha256(repo_root())
    except InvalidRun as exc:
        raise InvalidRun(f"rule 4: {exc}") from exc


def _calibration_anchor(rows: list[dict[str, Any]], calibration_sha: object) -> dict[str, Any]:
    calibration_rows = [item for item in rows if item["phase"] == "calibration"]
    finished = [item for item in calibration_rows if item["status"] == "finished"]
    if not finished:
        raise InvalidRun("rule 4: no finished calibration row")
    anchor = max(finished, key=lambda item: cast(int, item["seq"]))
    if calibration_sha != anchor["row_sha256"]:
        raise InvalidRun("rule 4: calibration_row_sha256 does not cite the latest finished calibration row")
    anchor_seq = cast(int, anchor["seq"])
    if any(cast(int, item["seq"]) > anchor_seq for item in calibration_rows):
        raise InvalidRun("rule 4: a calibration row later than the cited calibration row exists")
    return anchor


def _compare_snapshot(candidate: object, anchor: object) -> None:
    if not isinstance(candidate, dict) or not isinstance(anchor, dict):
        raise InvalidRun("rule 4: snapshot differs from the calibration row")
    for key in _SNAPSHOT_KEYS:
        if candidate.get(key) != anchor.get(key):
            raise InvalidRun(f"rule 4: snapshot.{key} differs from the calibration row")


def _row_rule4(rows: list[dict[str, Any]], row: Mapping[str, object]) -> None:
    anchor = _calibration_anchor(rows, row.get("calibration_row_sha256"))
    surface = _recomputed_surface()
    if row.get("retrieval_surface_sha256") != surface:
        raise InvalidRun("rule 4: retrieval_surface_sha256 differs from the recomputed value")
    for key in (
        "retrieval_surface_sha256",
        "tested_code_revision",
        "rules_sha256",
        "config_sha256",
        "config_file_sha256",
        "work_home_state_sha256",
        "baseline_sha256",
    ):
        if row.get(key) != anchor[key]:
            raise InvalidRun(f"rule 4: {key} differs from the calibration row")
    _compare_snapshot(row.get("snapshot"), anchor["snapshot"])
    mechanism = row.get("mechanism")
    anchor_mechanism = anchor["mechanism"]
    if not isinstance(mechanism, dict) or not isinstance(anchor_mechanism, dict):
        raise InvalidRun("rule 4: mechanism differs from the calibration row")
    if mechanism.get("constants") != anchor_mechanism.get("constants"):
        raise InvalidRun("rule 4: mechanism.constants differs from the calibration row")
    if mechanism.get("module_sha256") != anchor_mechanism.get("module_sha256"):
        raise InvalidRun("rule 4: mechanism.module_sha256 differs from the calibration row")


def _precheck_rule4(rows: list[dict[str, Any]], identity: Mapping[str, object]) -> None:
    anchor = _calibration_anchor(rows, identity.get("calibration_row_sha256"))
    surface = _recomputed_surface()
    if identity.get("retrieval_surface_sha256") != surface:
        raise InvalidRun("rule 4: retrieval_surface_sha256 differs from the recomputed value")
    for key in (
        "retrieval_surface_sha256",
        "tested_code_revision",
        "rules_sha256",
        "config_sha256",
        "baseline_sha256",
    ):
        if identity.get(key) != anchor[key]:
            raise InvalidRun(f"rule 4: {key} differs from the calibration row")
    _compare_snapshot(identity.get("snapshot"), anchor["snapshot"])
    anchor_mechanism = anchor["mechanism"]
    if not isinstance(anchor_mechanism, dict):
        raise InvalidRun("rule 4: calibration mechanism is malformed")
    if identity.get("mechanism.constants") != anchor_mechanism.get("constants"):
        raise InvalidRun("rule 4: mechanism.constants differs from the calibration row")
    if identity.get("mechanism.module_sha256") != anchor_mechanism.get("module_sha256"):
        raise InvalidRun("rule 4: mechanism.module_sha256 differs from the calibration row")


def _rule6(rows: list[dict[str, Any]], row: Mapping[str, object]) -> None:
    run_id = row.get("run_id")
    if not isinstance(run_id, str):
        raise InvalidRun("rule 6: candidate row has no run_id")
    digest = row.get("probe_set_digest")
    guard_sha = row.get("guard_report_sha256")
    matches = [
        item
        for item in rows
        if item["phase"] == "guard"
        and item["status"] == "finished"
        and item["run_id"] == run_id
        and item["probe_set_digest"] == digest
        and item["compared_probe_set_digest"] is not None
        and item["report_sha256"] == guard_sha
    ]
    if not matches:
        raise InvalidRun("rule 6: no same-run guard finished row matches the candidate guard report")
    guard_row = max(matches, key=lambda item: cast(int, item["seq"]))
    report_sha = cast(str, guard_row["report_sha256"])
    data = _read_report(run_id, "rule 6", missing_ok=False)
    if data is None:
        raise InvalidRun("rule 6: guard report is missing")
    if _sha256_hex(data) != report_sha:
        raise InvalidRun("rule 6: guard report sha256 does not match the guard row")
    obj = _try_parse_strict_object(data)
    if obj is None:
        raise InvalidRun("rule 6: guard report is not a strict JSON object")
    guard = obj.get("guard")
    if not isinstance(guard, dict):
        raise InvalidRun("rule 6: guard report has no guard object")
    if guard.get("verdict") != "pass":
        raise InvalidRun("rule 6: guard report verdict is not pass")
    results = guard.get("results")
    if not isinstance(results, list):
        raise InvalidRun("rule 6: guard report results is not a list")
    if not results:
        raise InvalidRun("rule 6: guard report results is empty")
    for item in results:
        if not isinstance(item, dict) or item.get("passed") is not True:
            raise InvalidRun("rule 6: not every guard result passed")


def _rule7(row: Mapping[str, object]) -> None:
    witness = row.get("witness")
    if not isinstance(witness, dict):
        raise InvalidRun("rule 7: witness is missing")
    name = witness.get("name")
    date_value = witness.get("date")
    if not isinstance(name, str) or not name.strip():
        raise InvalidRun("rule 7: witness name is blank")
    if not _is_date(date_value):
        raise InvalidRun("rule 7: witness date is not a calendar date")


def _rule8(row: Mapping[str, object]) -> None:
    run_id = row.get("run_id")
    if not isinstance(run_id, str):
        raise InvalidRun("rule 8: candidate row has no run_id")
    data = _read_report(run_id, "rule 8", missing_ok=False)
    if data is None:
        raise InvalidRun("rule 8: judge report is missing")
    report_sha = row.get("report_sha256")
    if not isinstance(report_sha, str) or _sha256_hex(data) != report_sha:
        raise InvalidRun("rule 8: judge report sha256 does not match the row")
    obj = _try_parse_strict_object(data)
    if obj is None:
        raise InvalidRun("rule 8: judge report is not a strict JSON object")
    judge = obj.get("judge")
    if not isinstance(judge, dict):
        raise InvalidRun("rule 8: judge report has no judge object")
    outcome = row.get("outcome")
    try:
        _validate_outcome(outcome)
    except InvalidRun as exc:
        raise InvalidRun(f"rule 8: {exc}") from exc
    outcome_map = cast(dict[str, Any], outcome)
    for key in _OUTCOME_KEYS:
        if key not in judge:
            raise InvalidRun(f"rule 8: judge report lacks {key}")
        report_value = judge[key]
        outcome_value = outcome_map[key]
        if report_value != outcome_value or type(report_value) is not type(outcome_value):
            raise InvalidRun(f"rule 8: judge report {key} does not match the outcome")


def claim_allowed(row: Mapping[str, object]) -> None:
    if not isinstance(row, Mapping):
        raise InvalidRun("row must be a mapping")
    data, rows = _rule_chain_rows()
    head_seq, _head_sha = _rule_published(data, rows)
    candidate_run = row.get("run_id")
    if not isinstance(candidate_run, str):
        raise InvalidRun("rule 3: candidate row has no run_id")
    _check_rule3(rows, head_seq, candidate_run)
    _row_rule4(rows, row)
    _check_rule5(rows, candidate_run, row.get("probe_set_digest"))
    _rule6(rows, row)
    _rule7(row)
    _rule8(row)


def claim_precheck(probe_set_digest: str, *, run_id: str, identity: Mapping[str, object]) -> None:
    if not isinstance(identity, Mapping) or set(identity.keys()) != _IDENTITY_KEYS:
        raise InvalidRun("identity must be a flat mapping with exactly nine keys")
    data, rows = _rule_chain_rows()
    head_seq, _head_sha = _rule_published(data, rows)
    _check_rule3(rows, head_seq, run_id)
    _precheck_rule4(rows, identity)
    _check_rule5(rows, run_id, probe_set_digest)


def _genesis_row(*, signer: str, date_value: str) -> dict[str, object]:
    revision = manifest.tested_code_revision()
    _require_hex(revision, 40, "tested_code_revision")
    row: dict[str, object] = {name: None for name in _APPENDABLE_FIELDS}
    row["schema"] = ROW_SCHEMA
    row["run_id"] = uuid.uuid4().hex
    row["attempt_id"] = uuid.uuid4().hex
    row["phase"] = "genesis"
    row["status"] = "finished"
    row["tested_code_revision"] = revision
    row["retrieval_surface_sha256"] = retrieval_surface_sha256(repo_root())
    row["signer"] = signer
    row["date"] = date_value
    return row


def init_ledger(*, signer: str | None = None, date: str | None = None) -> ChainReport:
    path = _open_ledger(canonical_ledger_path(repo_root()))
    try:
        exists = path.exists()
    except OSError as exc:
        raise InvalidRun(f"cannot inspect ledger: {exc}") from exc
    committed = committed_ledger_dir()
    snapshot_path = committed / SNAPSHOT_FILENAME
    _check_committed_path(snapshot_path)
    if exists:
        report = verify_chain()
        snapshot_state = isolation._lstat_optional(snapshot_path)
        if snapshot_state is not None:
            try:
                snapshot_bytes = snapshot_path.read_bytes()
            except OSError as exc:
                raise InvalidRun(f"committed snapshot is unreadable: {exc}") from exc
            _parse_chain(snapshot_bytes, "committed snapshot")
            data, _rows = _read_live()
            if not data.startswith(snapshot_bytes):
                raise InvalidRun("committed snapshot is not a prefix of the live ledger")
        return report
    snapshot_state = isolation._lstat_optional(snapshot_path)
    if snapshot_state is not None:
        try:
            snapshot_bytes = snapshot_path.read_bytes()
        except OSError as exc:
            raise InvalidRun(f"committed snapshot is unreadable: {exc}") from exc
        _parse_chain(snapshot_bytes, "committed snapshot")
        _atomic_write(path, snapshot_bytes)
        return verify_chain()
    if signer is None or not isinstance(signer, str) or not signer.strip():
        raise InvalidRun("signer is required to create a genesis row")
    date_value = _utc_today() if date is None else date
    if not _is_date(date_value):
        raise InvalidRun("date must be a YYYY-MM-DD calendar date")
    append_row(_genesis_row(signer=signer, date_value=cast(str, date_value)))
    return verify_chain()


def _check_committed_path(path: Path) -> None:
    isolation._validate_spelling(path)
    isolation._assert_no_links_above(path)
    state = isolation._lstat_optional(path)
    if state is None:
        return
    if isolation._is_reparse(state):
        raise InvalidRun("committed path is a link")
    if not stat.S_ISREG(state.st_mode):
        raise InvalidRun("committed path is not a regular file")
    if state.st_nlink > 1:
        raise InvalidRun("committed path is a hardlink")


def publish_prefix(published_by: str, published_at: str | None = None) -> PublishReport:
    if not isinstance(published_by, str) or not published_by.strip():
        raise InvalidRun("published_by must be non-blank")
    date_value = _utc_today() if published_at is None else published_at
    if not _is_date(date_value):
        raise InvalidRun("published_at must be a YYYY-MM-DD calendar date")
    data, rows = _read_live()
    committed = committed_ledger_dir()
    snapshot_path = committed / SNAPSHOT_FILENAME
    custody_path = committed / CUSTODY_FILENAME
    _check_committed_path(snapshot_path)
    _check_committed_path(custody_path)
    snapshot_state = isolation._lstat_optional(snapshot_path)
    custody_state = isolation._lstat_optional(custody_path)
    committed_head = 0
    snapshot_rows: list[dict[str, Any]] | None = None
    prior_snapshot: bytes | None = None
    if snapshot_state is not None:
        try:
            snapshot_bytes = snapshot_path.read_bytes()
        except OSError as exc:
            raise InvalidRun(f"committed snapshot is unreadable: {exc}") from exc
        snapshot_rows = _parse_chain(snapshot_bytes, "committed snapshot")
        if not data.startswith(snapshot_bytes):
            raise InvalidRun("committed snapshot is not a byte-identical prefix of the live ledger")
        committed_head = cast(int, snapshot_rows[-1]["seq"])
        prior_snapshot = snapshot_bytes
    if custody_state is not None:
        if snapshot_rows is None:
            raise InvalidRun("committed custody exists without a committed snapshot")
        try:
            custody_data = custody_path.read_bytes()
        except OSError as exc:
            raise InvalidRun(f"committed custody is unreadable: {exc}") from exc
        custody = _parse_custody_bytes(custody_data, "committed custody")
        if (
            custody["genesis_row_sha256"] != snapshot_rows[0]["row_sha256"]
            or custody["head_seq"] != snapshot_rows[-1]["seq"]
            or custody["head_row_sha256"] != snapshot_rows[-1]["row_sha256"]
        ):
            raise InvalidRun("committed custody does not match the committed snapshot")
    live_head = cast(int, rows[-1]["seq"])
    if live_head <= committed_head:
        raise InvalidRun("live ledger has no row beyond the committed head")
    try:
        committed.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InvalidRun(f"cannot create committed ledger directory: {exc}") from exc
    custody_payload: dict[str, object] = {
        "schema": CUSTODY_SCHEMA,
        "genesis_row_sha256": rows[0]["row_sha256"],
        "head_seq": live_head,
        "head_row_sha256": rows[-1]["row_sha256"],
        "published_by": published_by,
        "published_at": date_value,
    }
    custody_bytes = _custody_bytes(custody_payload)
    _atomic_write(snapshot_path, data)
    try:
        _atomic_write(custody_path, custody_bytes)
    except (InvalidRun, OSError) as exc:
        try:
            if prior_snapshot is None:
                snapshot_path.unlink()
            else:
                _atomic_write(snapshot_path, prior_snapshot)
        except (InvalidRun, OSError) as rollback_exc:
            raise InvalidRun(f"{exc}; snapshot rollback failed: {rollback_exc}") from rollback_exc
        raise
    return PublishReport(
        head_seq=live_head,
        head_row_sha256=cast(str, rows[-1]["row_sha256"]),
        genesis_row_sha256=cast(str, rows[0]["row_sha256"]),
        snapshot_sha256=_sha256_hex(data),
    )


def retrieval_surface_sha256(repo_root: Path) -> str:
    root = Path(repo_root)
    entries: list[tuple[str, Path]] = []
    base = root / "src" / "mnemoseed_local"
    base_state = isolation._lstat_optional(base)
    if base_state is not None:
        if isolation._is_reparse(base_state) or not stat.S_ISDIR(base_state.st_mode):
            raise InvalidRun("product tree is not a regular directory")

        def _on_error(exc: OSError) -> NoReturn:
            raise InvalidRun(f"surface walk failed: {exc}")

        for current, dirs, files in os.walk(base, topdown=True, followlinks=False, onerror=_on_error):
            cur = Path(current)
            kept: list[str] = []
            for name in dirs:
                child = cur / name
                relative = child.relative_to(root).as_posix()
                if name == "__pycache__" or relative == "src/mnemoseed_local/eval":
                    continue
                child_state = isolation._lstat_optional(child)
                if child_state is None:
                    raise InvalidRun("surface directory vanished")
                if isolation._is_reparse(child_state):
                    raise InvalidRun("link in surface")
                if not stat.S_ISDIR(child_state.st_mode):
                    raise InvalidRun("non-directory in surface")
                kept.append(name)
            dirs[:] = kept
            for name in files:
                child = cur / name
                relative = child.relative_to(root).as_posix()
                child_state = isolation._lstat_optional(child)
                if child_state is None:
                    raise InvalidRun("surface file vanished")
                if isolation._is_reparse(child_state):
                    raise InvalidRun("link in surface")
                if not stat.S_ISREG(child_state.st_mode):
                    raise InvalidRun("non-regular file in surface")
                if name.endswith(".pyc") or "__pycache__" in Path(relative).parts:
                    continue
                entries.append((relative, child))
    for name in ("pyproject.toml", "uv.lock"):
        path = root / name
        state = isolation._lstat_optional(path)
        if state is None:
            continue
        if isolation._is_reparse(state):
            raise InvalidRun("link in surface")
        if not stat.S_ISREG(state.st_mode):
            raise InvalidRun("non-regular root file in surface")
        entries.append((name, path))
    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    digest.update(b"MNEMOSEED-SURFACE/2\n")
    for relative, path in entries:
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise InvalidRun(f"cannot read surface file {relative}: {exc}") from exc
        digest.update(f"{relative}\0{_sha256_hex(data)}\n".encode())
    return digest.hexdigest()

import hashlib
import json
import math
import sqlite3
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from mnemoseed_local.config import (
    DEFAULT_PRESET,
    PRESETS,
    RECALL_PATH_SPLIT,
)
from mnemoseed_local.config import (
    DEFAULT_RECALL_RESCUE_CUE_MIN as _DEFAULT_CUE_MIN,
)
from mnemoseed_local.config import (
    DEFAULT_RECALL_RESCUE_FLOOR as _DEFAULT_FLOOR,
)
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.snapshot_rows import measure_snapshot_rows
from mnemoseed_local.storage.version_gate import StorageMarker

_DEFAULT_DIMENSION = _DEFAULT_MAX_LENGTH = 1024
_EMBED_DRIVER, _VECTOR_DRIVER = PRESETS[DEFAULT_PRESET]["embed"], PRESETS[DEFAULT_PRESET]["vector"]
_MODEL_NAMES = ("model_quantized.onnx", "sparse_linear.pt", "tokenizer.json")


@dataclass(frozen=True, slots=True)
class SemanticDigest:
    row_count: int
    vector_sha256: str
    score_sha256: str
    config_sha256: str
    model_sha256: str
    root_sha256: str
    authority: str = "diagnostic"


def _table(value: object, where: str, allowed: tuple[str, ...]) -> dict[str, object]:
    if not isinstance(value, dict):
        raise InvalidRun(f"{where} must be a table")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str) or key not in allowed:
            raise InvalidRun(f"unknown config key: {where}.{key}")
        result[key] = item
    return result


def _fixed(value: object, expected: str, name: str) -> str:
    if not isinstance(value, str) or value != expected:
        raise InvalidRun(f"{name} must be {expected!r}")
    return value


def _threshold(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRun(f"{name} must be a number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise InvalidRun(f"{name} must be finite") from exc
    if not math.isfinite(number) or not 0.0 < number <= 1.0:
        raise InvalidRun(f"{name} must be in (0, 1]")
    return number


def _positive_u32(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidRun(f"{name} must be an integer")
    if not 0 < value <= 0xFFFFFFFF:
        raise InvalidRun(f"{name} must be a positive u32")
    return value


def _config_digest(config_toml: bytes) -> tuple[str, bytes, int]:
    if not isinstance(config_toml, bytes):
        raise InvalidRun("config_toml must be bytes")
    if config_toml.startswith(b"\xef\xbb\xbf"):
        raise InvalidRun("config_toml must not contain a BOM")
    try:
        parsed = tomllib.loads(config_toml.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise InvalidRun(f"invalid config TOML: {exc}") from exc
    root = _table(parsed, "config", ("preset", "recall", "storage"))
    preset = _fixed(root.get("preset", DEFAULT_PRESET), DEFAULT_PRESET, "preset")
    recall = _table(root.get("recall", {}), "recall", ("path", "rescue_cue_min", "rescue_floor"))
    path = _fixed(recall.get("path", RECALL_PATH_SPLIT), RECALL_PATH_SPLIT, "recall.path")
    cue_min = _threshold(recall.get("rescue_cue_min", _DEFAULT_CUE_MIN), "recall.rescue_cue_min")
    floor = _threshold(recall.get("rescue_floor", _DEFAULT_FLOOR), "recall.rescue_floor")
    storage = _table(root.get("storage", {}), "storage", ("embed", "vector"))
    embed = _table(storage.get("embed", {}), "storage.embed", ("dimension", "driver", "max_length"))
    embed_dimension = _positive_u32(embed.get("dimension", _DEFAULT_DIMENSION), "storage.embed.dimension")
    embed_driver = _fixed(embed.get("driver", _EMBED_DRIVER), _EMBED_DRIVER, "storage.embed.driver")
    max_length = _positive_u32(embed.get("max_length", _DEFAULT_MAX_LENGTH), "storage.embed.max_length")
    vector = _table(storage.get("vector", {}), "storage.vector", ("dimensions", "driver"))
    vector_dims = _positive_u32(vector.get("dimensions", _DEFAULT_DIMENSION), "storage.vector.dimensions")
    vector_driver = _fixed(vector.get("driver", _VECTOR_DRIVER), _VECTOR_DRIVER, "storage.vector.driver")
    if embed_dimension != vector_dims:
        raise InvalidRun("storage.embed.dimension and storage.vector.dimensions must match")
    effective: dict[str, object] = {
        "preset": preset,
        "recall": {"path": path, "rescue_cue_min": cue_min, "rescue_floor": floor},
        "storage": {
            "embed": {"dimension": embed_dimension, "driver": embed_driver, "max_length": max_length},
            "vector": {"dimensions": vector_dims, "driver": vector_driver},
        },
    }
    data = json.dumps(effective, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    raw = hashlib.sha256(data.encode("utf-8")).digest()
    return raw.hex(), raw, embed_dimension


def _model_digest(model_files: Mapping[str, bytes]) -> tuple[str, bytes]:
    if not isinstance(model_files, Mapping):
        raise InvalidRun("model_files must be a mapping")
    payloads: dict[str, bytes] = {}
    for name, data in model_files.items():
        if type(name) is not str or name not in _MODEL_NAMES:
            raise InvalidRun(f"unexpected model file: {name!r}")
        if name in payloads:
            raise InvalidRun(f"duplicate model file: {name}")
        if type(data) is not bytes or not data:
            raise InvalidRun(f"model file {name} must be non-empty bytes")
        payloads[name] = data
    if len(payloads) != len(_MODEL_NAMES):
        raise InvalidRun("model files must be exactly: " + ", ".join(_MODEL_NAMES))
    state = hashlib.sha256(b"MNEMOSEED-MODELS/1\n")
    for name in sorted(payloads):
        state.update(name.encode("ascii") + b"\0" + hashlib.sha256(payloads[name]).digest())
    raw = state.digest()
    return raw.hex(), raw


def semantic_digest(
    *,
    table: Any,
    scores: sqlite3.Connection,
    marker: StorageMarker,
    config_toml: bytes,
    model_files: Mapping[str, bytes],
) -> SemanticDigest:
    try:
        config_sha256, config_raw, dimension = _config_digest(config_toml)
        model_sha256, model_raw = _model_digest(model_files)
        snapshot = measure_snapshot_rows(table, scores, marker=marker, dimensions=dimension)
        state = hashlib.sha256(b"MNEMOSEED-SEMANTIC/1\n")
        state.update(snapshot.row_count.to_bytes(8, "big"))
        state.update(bytes.fromhex(snapshot.vector_sha256))
        state.update(bytes.fromhex(snapshot.score_sha256))
        state.update(config_raw)
        state.update(model_raw)
        return SemanticDigest(
            snapshot.row_count,
            snapshot.vector_sha256,
            snapshot.score_sha256,
            config_sha256,
            model_sha256,
            state.hexdigest(),
        )
    except InvalidRun:
        raise
    except Exception as exc:
        raise InvalidRun("semantic digest failed") from exc

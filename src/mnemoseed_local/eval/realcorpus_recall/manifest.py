"""Provenance pins for the real-corpus recall evaluation surface."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from mnemoseed_local.config import DEFAULT_INSTANCE, DEFAULT_PRESET, PRESETS

MANIFEST_FILENAME = "corpus_manifest.sha256"
_MANIFEST_KEYS = frozenset(
    {"corpus_manifest_sha256", "config_sha256", "embedder_model_version", "code_revision"}
)


class InvalidRun(Exception):
    """A run whose pinned inputs drifted; never a PASS or a FAIL."""


@dataclass(frozen=True)
class CorpusManifest:
    corpus_manifest_sha256: str
    config_sha256: str
    embedder_model_version: str
    code_revision: str

    def to_dict(self) -> dict[str, str]:
        return {
            "corpus_manifest_sha256": self.corpus_manifest_sha256,
            "config_sha256": self.config_sha256,
            "embedder_model_version": self.embedder_model_version,
            "code_revision": self.code_revision,
        }

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> CorpusManifest:
        return cls(**data)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_sha256(value: str) -> bool:
    return len(value) == 64 and all(char in "0123456789abcdefABCDEF" for char in value)


def _reject_duplicate_json_keys(pairs: list[tuple[Any, Any]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if not isinstance(key, str):
            raise InvalidRun("JSON object key must be a string")
        if key in result:
            raise InvalidRun(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> NoReturn:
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


def load_strict_json(path: Path) -> object:
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidRun(f"invalid UTF-8 in {path}") from exc
    try:
        decoded: object = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except ValueError as exc:
        raise InvalidRun(f"invalid JSON in {path}: {exc}") from exc
    _reject_nonfinite(decoded)
    return decoded


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def corpus_digest(root: Path) -> str:
    """Content hash over every file, keyed by relative path and size."""
    entries = sorted(p for p in root.rglob("*") if p.is_file())
    aggregate = hashlib.sha256()
    for path in entries:
        relative = path.relative_to(root).as_posix()
        aggregate.update(relative.encode("utf-8"))
        aggregate.update(b"\0")
        aggregate.update(str(path.stat().st_size).encode("ascii"))
        aggregate.update(b"\0")
        aggregate.update(_sha256_file(path).encode("ascii"))
        aggregate.update(b"\n")
    return aggregate.hexdigest()


def _optional_table(parent: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = parent.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise InvalidRun(f"invalid config table: {key}")
    return value


def _optional_driver(table: Mapping[str, object], label: str) -> str | None:
    value = table.get("driver")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise InvalidRun(f"invalid driver: {label}")
    return value


def _resolve_embedder_driver(config: Mapping[str, object]) -> str:
    preset = config.get("preset", DEFAULT_PRESET)
    if not isinstance(preset, str) or preset not in PRESETS:
        raise InvalidRun("invalid config preset")
    storage = _optional_table(config, "storage")
    embed = _optional_table(storage, "embed")
    instances = _optional_table(embed, "instances")
    main_driver = _optional_driver(_optional_table(instances, DEFAULT_INSTANCE), "main driver")
    if main_driver is not None:
        return main_driver
    layer_driver = _optional_driver(embed, "layer driver")
    if layer_driver is not None:
        return layer_driver
    preset_driver = PRESETS[preset].get("embed")
    if preset_driver is None:
        raise InvalidRun("embedder driver is required")
    return preset_driver


def _embedder_version(root: Path) -> str:
    config = root / "config.toml"
    driver = _resolve_embedder_driver({})
    if config.exists():
        try:
            document: Mapping[str, object] = tomllib.loads(config.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise InvalidRun(f"invalid config.toml: {exc}") from exc
        driver = _resolve_embedder_driver(document)
    models = root / "models"
    model_part = corpus_digest(models)[:16] if models.is_dir() else "none"
    return f"{driver}@{model_part}"


def tested_code_revision() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            check=True,
        )
    except OSError, subprocess.SubprocessError:
        return "unknown"
    revision = result.stdout.strip()
    return revision or "unknown"


def _code_revision() -> str:
    return tested_code_revision()


def compute_corpus_manifest(
    root: Path,
    *,
    code_revision: str | None = None,
    embedder_version: str | None = None,
) -> CorpusManifest:
    config = root / "config.toml"
    return CorpusManifest(
        corpus_manifest_sha256=corpus_digest(root),
        config_sha256=_sha256_file(config) if config.exists() else "",
        embedder_model_version=embedder_version or _embedder_version(root),
        code_revision=code_revision if code_revision is not None else _code_revision(),
    )


def _decode_manifest(data: object) -> CorpusManifest:
    if not isinstance(data, dict) or set(data) != _MANIFEST_KEYS:
        raise InvalidRun("malformed corpus manifest")
    manifest_fields: dict[str, str] = {}
    for key in _MANIFEST_KEYS:
        value = data.get(key)
        if not isinstance(value, str):
            raise InvalidRun(f"invalid corpus manifest field: {key}")
        manifest_fields[key] = value
    if not is_sha256(manifest_fields["corpus_manifest_sha256"]):
        raise InvalidRun("invalid corpus_manifest_sha256")
    config_sha = manifest_fields["config_sha256"]
    if config_sha and not is_sha256(config_sha):
        raise InvalidRun("invalid config_sha256")
    if not manifest_fields["embedder_model_version"] or not manifest_fields["code_revision"]:
        raise InvalidRun("invalid corpus manifest provenance")
    return CorpusManifest.from_dict(manifest_fields)


def write_manifest(manifest: CorpusManifest, path: Path) -> None:
    payload = json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n"
    with path.open("x", encoding="utf-8") as handle:
        handle.write(payload)


def read_manifest(path: Path) -> CorpusManifest:
    return _decode_manifest(load_strict_json(path))


def verify_manifest(actual: CorpusManifest, expected: CorpusManifest) -> None:
    if actual != expected:
        raise InvalidRun("corpus manifest drift")

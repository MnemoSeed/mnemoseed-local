"""Dataset manifest verification and split selection for external benchmarks."""

from __future__ import annotations

import hashlib
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

from mnemoseed_local.eval.benchmarks.errors import (
    DatasetError,
    DatasetRefused,
    DatasetVerificationError,
)
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, load_strict_json

MANIFEST_SCHEMA = "mnemoseed.bench-datasets/1"
DEFAULT_MANIFEST_PATH = Path(__file__).with_name("datasets.lock.json")
DEFAULT_DATASET_ID = "longmemeval"
SPLIT_NAMES = ("dev", "clean-held-out", "held-out", "full")
CONTAMINATED_HELD_OUT_IDS = frozenset({"d6233ab6", "4dfccbf8", "ceb54acb"})
SPLIT_KEYS = frozenset({"dev", "held_out", "seed", "dev_size"})
MANIFEST_KEYS = frozenset({"schema", "datasets"})
DATASET_KEYS = frozenset(
    {
        "id",
        "url",
        "repo",
        "file",
        "revision",
        "bytes",
        "sha256",
        "license",
        "access_date",
        "pinned",
        "split_file",
        "split_sha256",
        "split_source",
    }
)

_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_sha256(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _require_str(mapping: Mapping[str, Any], key: str, label: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        raise DatasetError(f"{label}: {key} must be a non-empty string")
    return value


def _optional_str(mapping: Mapping[str, Any], key: str, label: str) -> str | None:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise DatasetError(f"{label}: {key} must be null or a non-empty string")
    return value


def _split_parts(value: str) -> tuple[str, ...]:
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise DatasetError("split_file must be relative")
    parts: list[str] = []
    for part in normalized.split("/"):
        if part in ("", ".") or part == ".." or ":" in part:
            raise DatasetError("split_file must stay inside the manifest directory")
        parts.append(part)
    if not parts:
        raise DatasetError("split_file must not be empty")
    return tuple(parts)


@dataclass(frozen=True)
class DatasetPin:
    dataset_id: str
    url: str
    repo: str
    file: str
    revision: str | None
    bytes: int | None
    sha256: str | None
    license: str | None
    access_date: str | None
    pinned: bool
    split_file: str
    split_sha256: str
    split_source: str

    def require_pinned(self) -> None:
        if not self.pinned:
            raise DatasetRefused(f"dataset entry {self.dataset_id} is not pinned; acquisition required")


@dataclass(frozen=True)
class DatasetManifest:
    schema: str
    pins: Mapping[str, DatasetPin]
    path: Path

    def pin(self, dataset_id: str) -> DatasetPin:
        pin = self.pins.get(dataset_id)
        if pin is None:
            raise DatasetError(f"unknown dataset entry: {dataset_id}")
        return pin


@dataclass(frozen=True)
class SplitCatalog:
    dev: tuple[str, ...]
    held_out: tuple[str, ...]
    seed: int
    dev_size: int


@dataclass(frozen=True)
class VerifiedDataset:
    pin: DatasetPin
    path: Path
    sha256: str
    bytes: int
    split: SplitCatalog
    split_path: Path
    split_sha256: str


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _decode_pin(raw: object, label: str) -> DatasetPin:
    if not isinstance(raw, dict):
        raise DatasetError(f"{label}: entry must be an object")
    if set(raw) != DATASET_KEYS:
        raise DatasetError(f"{label}: malformed dataset entry keys")
    dataset_id = _require_str(raw, "id", label)
    label = f"dataset {dataset_id}"
    url = _require_str(raw, "url", label)
    repo = _require_str(raw, "repo", label)
    file_name = _require_str(raw, "file", label)
    pinned = raw.get("pinned")
    if not isinstance(pinned, bool):
        raise DatasetError(f"{label}: pinned must be a boolean")
    split_file = _require_str(raw, "split_file", label)
    _split_parts(split_file)
    split_sha256 = raw.get("split_sha256")
    if not _is_sha256(split_sha256):
        raise DatasetError(f"{label}: split_sha256 must be a lowercase sha256")
    split_source = _require_str(raw, "split_source", label)
    revision = _optional_str(raw, "revision", label)
    license_name = _optional_str(raw, "license", label)
    access_date = _optional_str(raw, "access_date", label)
    raw_bytes = raw.get("bytes")
    raw_sha = raw.get("sha256")
    if pinned:
        if revision is None or license_name is None or access_date is None:
            raise DatasetError(f"{label}: pinned entry requires revision, license, and access_date")
        if not _is_int(raw_bytes) or raw_bytes <= 0:
            raise DatasetError(f"{label}: bytes must be a positive integer")
        if not _is_sha256(raw_sha):
            raise DatasetError(f"{label}: sha256 must be a lowercase sha256")
    else:
        if raw_bytes is not None:
            raise DatasetError(f"{label}: unpinned entry must not carry bytes")
        if raw_sha is not None:
            raise DatasetError(f"{label}: unpinned entry must not carry sha256")
    return DatasetPin(
        dataset_id=dataset_id,
        url=url,
        repo=repo,
        file=file_name,
        revision=revision,
        bytes=raw_bytes if _is_int(raw_bytes) else None,
        sha256=raw_sha if isinstance(raw_sha, str) else None,
        license=license_name,
        access_date=access_date,
        pinned=pinned,
        split_file=split_file,
        split_sha256=str(split_sha256),
        split_source=split_source,
    )


def load_manifest(path: Path = DEFAULT_MANIFEST_PATH) -> DatasetManifest:
    manifest_path = Path(path)
    try:
        info = manifest_path.stat()
    except OSError as exc:
        raise DatasetError(f"manifest missing: {manifest_path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise DatasetError(f"manifest is not a regular file: {manifest_path}")
    try:
        document = load_strict_json(manifest_path)
    except InvalidRun as exc:
        raise DatasetError(f"invalid manifest: {exc}") from exc
    if not isinstance(document, dict) or set(document) != MANIFEST_KEYS:
        raise DatasetError("manifest schema: top-level keys must be schema and datasets")
    if document.get("schema") != MANIFEST_SCHEMA:
        raise DatasetError(f"manifest schema: expected {MANIFEST_SCHEMA}")
    raw_datasets = document.get("datasets")
    if not isinstance(raw_datasets, list) or not raw_datasets:
        raise DatasetError("manifest schema: datasets must be a non-empty list")
    pins: dict[str, DatasetPin] = {}
    for index, raw in enumerate(raw_datasets):
        pin = _decode_pin(raw, f"datasets[{index}]")
        if pin.dataset_id in pins:
            raise DatasetError(f"duplicate dataset id: {pin.dataset_id}")
        pins[pin.dataset_id] = pin
    return DatasetManifest(schema=MANIFEST_SCHEMA, pins=pins, path=manifest_path)


def _decode_split(raw: object) -> SplitCatalog:
    if not isinstance(raw, dict) or set(raw) != SPLIT_KEYS:
        raise DatasetError("split file: malformed keys")
    dev = _decode_id_list(raw.get("dev"), "dev")
    held_out = _decode_id_list(raw.get("held_out"), "held_out")
    if set(dev) & set(held_out):
        raise DatasetError("split file: dev and held_out overlap")
    seed = raw.get("seed")
    dev_size = raw.get("dev_size")
    if not _is_int(seed) or not _is_int(dev_size):
        raise DatasetError("split file: seed and dev_size must be integers")
    if dev_size != len(dev):
        raise DatasetError("split file: dev_size does not match dev length")
    return SplitCatalog(dev=dev, held_out=held_out, seed=int(seed), dev_size=int(dev_size))


def _decode_id_list(raw: object, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise DatasetError(f"split file: {label} must be a list")
    values: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            raise DatasetError(f"split file: {label} entries must be non-empty strings")
        values.append(item)
    if len(values) != len(set(values)):
        raise DatasetError(f"split file: {label} contains duplicate ids")
    return tuple(values)


def load_split_catalog(
    pin: DatasetPin,
    manifest_dir: Path,
) -> tuple[SplitCatalog, Path, str]:
    split_path = Path(manifest_dir).joinpath(*_split_parts(pin.split_file))
    try:
        info = split_path.stat()
    except OSError as exc:
        raise DatasetError(f"split file missing: {split_path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise DatasetError(f"split file is not a regular file: {split_path}")
    digest = sha256_file(split_path)
    if digest != pin.split_sha256:
        raise DatasetError(f"split_sha256 mismatch for {pin.dataset_id}")
    try:
        document = load_strict_json(split_path)
    except InvalidRun as exc:
        raise DatasetError(f"invalid split file: {exc}") from exc
    catalog = _decode_split(document)
    return catalog, split_path, digest


def verify_dataset(
    dataset_id: str,
    dataset_path: Path,
    *,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
) -> VerifiedDataset:
    manifest = load_manifest(manifest_path)
    pin = manifest.pin(dataset_id)
    pin.require_pinned()
    catalog, split_path, split_sha256 = load_split_catalog(pin, manifest.path.parent)
    path = Path(dataset_path)
    try:
        info = path.stat()
    except OSError as exc:
        raise DatasetVerificationError(f"dataset file missing: {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise DatasetVerificationError(f"dataset path is not a regular file: {path}")
    actual_sha = sha256_file(path)
    if info.st_size != pin.bytes:
        raise DatasetVerificationError(
            f"dataset bytes mismatch for {dataset_id}: expected {pin.bytes}, got {info.st_size}"
        )
    if actual_sha != pin.sha256:
        raise DatasetVerificationError(f"dataset sha256 mismatch for {dataset_id}")
    return VerifiedDataset(
        pin=pin,
        path=path,
        sha256=actual_sha,
        bytes=info.st_size,
        split=catalog,
        split_path=split_path,
        split_sha256=split_sha256,
    )


def verify_manifest_entry(
    dataset_id: str,
    *,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
) -> tuple[DatasetPin, Path, str]:
    manifest = load_manifest(manifest_path)
    pin = manifest.pin(dataset_id)
    _, split_path, split_sha256 = load_split_catalog(pin, manifest.path.parent)
    pin.require_pinned()
    return pin, split_path, split_sha256


def clean_held_out_ids(catalog: SplitCatalog) -> tuple[str, ...]:
    return tuple(qid for qid in catalog.held_out if qid not in CONTAMINATED_HELD_OUT_IDS)


def select_split(split: str, qids: Sequence[str], catalog: SplitCatalog) -> tuple[str, ...]:
    if split == "full":
        return tuple(qids)
    selected: frozenset[str]
    if split == "dev":
        selected = frozenset(catalog.dev)
    elif split == "held-out":
        selected = frozenset(catalog.held_out)
    elif split == "clean-held-out":
        selected = frozenset(clean_held_out_ids(catalog))
    else:
        raise DatasetError(f"unknown split: {split}")
    return tuple(qid for qid in qids if qid in selected)

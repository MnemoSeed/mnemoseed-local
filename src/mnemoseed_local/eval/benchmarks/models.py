"""Local model seeding and embedder identity for benchmark runs."""

from __future__ import annotations

import hashlib
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.benchmarks.errors import ModelCacheError
from mnemoseed_local.eval.realcorpus_recall.isolation import validate_source
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, corpus_digest
from mnemoseed_local.eval.realcorpus_recall.neutral import MODEL_FILE_NAMES

BGE_M3_DRIVER = "bge_m3_onnx"
BGE_M3_POOLING = "cls"
BGE_M3_DTYPE = "float32"
BGE_M3_MAX_LENGTH = 1024
TOKENIZER_FILE = MODEL_FILE_NAMES[1]


@dataclass(frozen=True)
class SeedReport:
    source_dir: Path
    model_dir: Path
    model_tree_sha256: str
    embedder_model_version: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class EmbedderIdentity:
    embedder_model_version: str
    driver: str
    pooling: str
    dtype: str
    tokenizer_identity: str
    truncation: bool
    max_length: int
    task_prefix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "embedder_model_version": self.embedder_model_version,
            "driver": self.driver,
            "pooling": self.pooling,
            "dtype": self.dtype,
            "tokenizer_identity": self.tokenizer_identity,
            "truncation": self.truncation,
            "max_length": self.max_length,
            "task_prefix": self.task_prefix,
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def model_tree_sha256(model_dir: Path) -> str:
    directory = Path(model_dir)
    if not directory.is_dir():
        raise ModelCacheError(f"model directory missing: {directory}")
    return corpus_digest(directory)


def embedder_model_version(model_dir: Path, driver: str = BGE_M3_DRIVER) -> str:
    return f"{driver}@{model_tree_sha256(model_dir)[:16]}"


def _missing_model_files(source_dir: Path) -> list[str]:
    missing: list[str] = []
    for filename in MODEL_FILE_NAMES:
        candidate = source_dir / filename
        try:
            info = candidate.stat()
        except OSError:
            missing.append(filename)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            missing.append(filename)
    return missing


def seed_model_files(source_dir: Path, model_dir: Path) -> SeedReport:
    """Copy the required product model files from an explicit cache into a temp home."""
    source = Path(source_dir)
    if not source.is_dir():
        raise ModelCacheError(f"model cache directory missing: {source}")
    try:
        validate_source(source)
    except InvalidRun as exc:
        raise ModelCacheError(f"invalid model cache directory: {exc}") from exc
    missing = _missing_model_files(source)
    if missing:
        raise ModelCacheError(f"model cache missing required files: {', '.join(missing)}")
    target = Path(model_dir)
    try:
        target.mkdir(parents=True, exist_ok=True)
        for filename in MODEL_FILE_NAMES:
            destination = target / filename
            shutil.copyfile(source / filename, destination)
            if _sha256_file(destination) != _sha256_file(source / filename):
                raise ModelCacheError(f"model file copy mismatch: {filename}")
    except OSError as exc:
        raise ModelCacheError(f"cannot seed model files into {target}: {exc}") from exc
    tree = model_tree_sha256(target)
    return SeedReport(
        source_dir=source,
        model_dir=target,
        model_tree_sha256=tree,
        embedder_model_version=f"{BGE_M3_DRIVER}@{tree[:16]}",
        files=MODEL_FILE_NAMES,
    )


def tokenizer_identity(model_dir: Path) -> str:
    tokenizer = Path(model_dir) / TOKENIZER_FILE
    if not tokenizer.is_file():
        raise ModelCacheError(f"tokenizer file missing: {tokenizer}")
    return f"sha256:{_sha256_file(tokenizer)}"


def product_embedder_identity(model_dir: Path, *, tree_sha256: str | None = None) -> EmbedderIdentity:
    tree = tree_sha256 if tree_sha256 is not None else model_tree_sha256(model_dir)
    return EmbedderIdentity(
        embedder_model_version=f"{BGE_M3_DRIVER}@{tree[:16]}",
        driver=BGE_M3_DRIVER,
        pooling=BGE_M3_POOLING,
        dtype=BGE_M3_DTYPE,
        tokenizer_identity=tokenizer_identity(model_dir),
        truncation=True,
        max_length=BGE_M3_MAX_LENGTH,
        task_prefix="",
    )


def build_product_embedder(model_dir: Path) -> tuple[Any, EmbedderIdentity]:
    """Construct the product bge-m3 embedder over already-seeded files, never downloading."""
    directory = Path(model_dir)
    missing = _missing_model_files(directory)
    if missing:
        raise ModelCacheError(f"seeded model directory missing files: {', '.join(missing)}")
    from mnemoseed_local.storage.drivers.bge_m3_onnx import BgeM3OnnxEmbedder

    embedder = BgeM3OnnxEmbedder(model_dir=directory, max_length=BGE_M3_MAX_LENGTH)
    return embedder, product_embedder_identity(directory)


def product_provider(home: Any) -> tuple[Any, EmbedderIdentity]:
    seed: SeedReport = home.seed
    return build_product_embedder(seed.model_dir)

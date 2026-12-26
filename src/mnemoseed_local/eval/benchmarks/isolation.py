"""Temp-home lifecycle and boundary validation for benchmark runs."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from mnemoseed_local.eval.benchmarks.errors import IsolationError, ModelCacheError
from mnemoseed_local.eval.benchmarks.models import SeedReport, seed_model_files
from mnemoseed_local.eval.realcorpus_recall.isolation import (
    allocate_spare_port,
    assert_port_is_spare,
    pin_home_in_config,
    validate_output,
    validate_temp_root,
)
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

__all__ = [
    "BenchHome",
    "IsolationError",
    "ModelCacheError",
    "allocate_bench_port",
    "assert_bench_port",
    "benchmark_home",
    "default_live_home",
    "pin_bench_config",
    "validate_bench_output",
    "validate_bench_temp_root",
]


def default_live_home() -> Path:
    return Path.home() / ".mnemoseed-local"


def allocate_bench_port() -> int:
    try:
        return allocate_spare_port()
    except InvalidRun as exc:
        raise IsolationError(str(exc)) from exc


def assert_bench_port(port: int) -> None:
    try:
        assert_port_is_spare(port)
    except InvalidRun as exc:
        raise IsolationError(str(exc)) from exc


def validate_bench_temp_root(root: Path, *, live_home: Path | None = None) -> None:
    source = live_home if live_home is not None else default_live_home()
    try:
        validate_temp_root(Path(root), source)
    except InvalidRun as exc:
        raise IsolationError(str(exc)) from exc


def validate_bench_output(
    out: Path,
    *,
    live_home: Path | None = None,
    protected: Sequence[Path] = (),
) -> None:
    source = live_home if live_home is not None else default_live_home()
    try:
        validate_output(Path(out), source, protected)
    except InvalidRun as exc:
        raise IsolationError(str(exc)) from exc


def pin_bench_config(home: Path, *, live_home: Path | None = None, allow_relative: bool = False) -> None:
    source = live_home if live_home is not None else default_live_home()
    try:
        pin_home_in_config(Path(home), live_home=source, allow_relative=allow_relative)
    except InvalidRun as exc:
        raise IsolationError(str(exc)) from exc


@dataclass(frozen=True)
class BenchHome:
    root: Path
    path: Path
    model_dir: Path
    port: int
    seed: SeedReport
    config_path: Path


@contextmanager
def benchmark_home(
    *,
    temp_root: Path,
    model_cache_dir: Path,
    live_home: Path | None = None,
    spare_port: int | None = None,
) -> Iterator[BenchHome]:
    live = live_home if live_home is not None else default_live_home()
    root_parent = Path(temp_root)
    validate_bench_temp_root(root_parent, live_home=live)
    if spare_port is None:
        port = allocate_bench_port()
    else:
        assert_bench_port(spare_port)
        port = spare_port
    root_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bench-", dir=root_parent) as scratch:
        root = Path(scratch)
        home = root / "home"
        home.mkdir(parents=True, exist_ok=True)
        model_dir = home / "models" / "bge-m3"
        seed = seed_model_files(Path(model_cache_dir), model_dir)
        config_path = home / "config.toml"
        config_path.write_text(
            'preset = "embedded"\n'
            f'baseurl = "http://127.0.0.1:{port}"\n'
            "[storage.embed]\n"
            f'model_dir = "{model_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        pin_bench_config(home, live_home=live)
        yield BenchHome(
            root=root,
            path=home,
            model_dir=model_dir,
            port=port,
            seed=seed,
            config_path=config_path,
        )

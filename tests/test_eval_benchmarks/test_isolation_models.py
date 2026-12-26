from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from bench_support import write_model_cache

from mnemoseed_local.eval.benchmarks import isolation, models
from mnemoseed_local.eval.realcorpus_recall.isolation import RESERVED_PORTS
from mnemoseed_local.eval.realcorpus_recall.neutral import MODEL_FILE_NAMES


def _live_tree(live: Path) -> dict[str, str]:
    live.mkdir(parents=True, exist_ok=True)
    (live / "sentinel.txt").write_text("live-state", encoding="utf-8")
    (live / "models").mkdir(parents=True, exist_ok=True)
    (live / "models" / "live.bin").write_bytes(b"live-model")
    return _snapshot(live)


def _snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_benchmark_home_lifecycle_seeds_models_and_cleans_up(tmp_path: Path) -> None:
    live = tmp_path / "live"
    before = _live_tree(live)
    cache = write_model_cache(tmp_path / "model-cache")
    source_before = _snapshot(cache)
    temp_root = tmp_path / "temp"

    with isolation.benchmark_home(temp_root=temp_root, model_cache_dir=cache, live_home=live) as home:
        assert home.path.is_dir()
        assert home.path.is_relative_to(temp_root)
        assert home.path != live and not home.path.is_relative_to(live)
        assert home.model_dir == home.path / "models" / "bge-m3"
        assert sorted(path.name for path in home.model_dir.iterdir()) == sorted(MODEL_FILE_NAMES)
        assert home.config_path.is_file()
        config_text = home.config_path.read_text(encoding="utf-8")
        assert str(home.path).replace("\\", "/") in config_text
        assert str(live) not in config_text
        assert home.port not in RESERVED_PORTS
        assert home.seed.embedder_model_version == (f"bge_m3_onnx@{home.seed.model_tree_sha256[:16]}")
        expected_tree = models.model_tree_sha256(home.model_dir)
        assert home.seed.model_tree_sha256 == expected_tree
        held = home.path

    assert not held.exists()
    assert _snapshot(live) == before
    assert _snapshot(cache) == source_before


def test_benchmark_home_refuses_temp_root_inside_live_home(tmp_path: Path) -> None:
    live = tmp_path / "live"
    before = _live_tree(live)
    cache = write_model_cache(tmp_path / "model-cache")
    with pytest.raises(isolation.IsolationError):
        with isolation.benchmark_home(temp_root=live / "scratch", model_cache_dir=cache, live_home=live):
            pass
    assert _snapshot(live) == before
    assert not (live / "scratch").exists()


def test_benchmark_home_refuses_env_live_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    live = tmp_path / "env-live"
    live.mkdir()
    monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(live))
    cache = write_model_cache(tmp_path / "model-cache")
    with pytest.raises(isolation.IsolationError):
        with isolation.benchmark_home(temp_root=live / "inner", model_cache_dir=cache):
            pass


def test_model_cache_is_required_and_fail_closed(tmp_path: Path) -> None:
    missing = tmp_path / "missing-cache"
    with pytest.raises(models.ModelCacheError, match="model cache"):
        with isolation.benchmark_home(
            temp_root=tmp_path / "temp", model_cache_dir=missing, live_home=tmp_path / "live"
        ):
            pass
    assert not missing.exists()

    partial = write_model_cache(tmp_path / "partial-cache")
    (partial / MODEL_FILE_NAMES[1]).unlink()
    with pytest.raises(models.ModelCacheError, match=MODEL_FILE_NAMES[1]):
        with isolation.benchmark_home(
            temp_root=tmp_path / "temp", model_cache_dir=partial, live_home=tmp_path / "live"
        ):
            pass


def test_model_seeding_fails_closed_for_empty_file_and_never_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = write_model_cache(tmp_path / "model-cache")
    (cache / MODEL_FILE_NAMES[0]).write_bytes(b"")
    target = tmp_path / "home" / "models" / "bge-m3"

    def _no_network(*args: object, **kwargs: object) -> object:
        raise AssertionError("network access is forbidden")

    monkeypatch.setattr("httpx.get", _no_network)
    monkeypatch.setattr("httpx.stream", _no_network)
    with pytest.raises(models.ModelCacheError, match=MODEL_FILE_NAMES[0]):
        models.seed_model_files(cache, target)


def test_model_tree_hash_changes_with_content_and_is_stable(tmp_path: Path) -> None:
    first = write_model_cache(tmp_path / "one")
    second = write_model_cache(tmp_path / "two")
    assert models.model_tree_sha256(first) == models.model_tree_sha256(second)
    (second / MODEL_FILE_NAMES[2]).write_bytes(b"mutated")
    assert models.model_tree_sha256(first) != models.model_tree_sha256(second)
    assert models.embedder_model_version(first).startswith("bge_m3_onnx@")
    assert len(models.embedder_model_version(first).split("@", 1)[1]) == 16


def test_model_cache_inside_live_home_is_read_only_source(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir()
    cache = write_model_cache(live / "model-cache")
    before = _snapshot(cache)
    with isolation.benchmark_home(temp_root=tmp_path / "temp", model_cache_dir=cache, live_home=live) as home:
        assert home.model_dir.is_relative_to(tmp_path / "temp")
        assert home.model_dir != cache
    assert _snapshot(cache) == before


@pytest.mark.parametrize("port", list(RESERVED_PORTS))
def test_spare_port_wrapper_rejects_reserved_ports(port: int) -> None:
    with pytest.raises(isolation.IsolationError):
        isolation.assert_bench_port(port)


def test_spare_port_wrapper_allocates_non_reserved_port() -> None:
    port = isolation.allocate_bench_port()
    assert 1024 < port < 65536
    assert port not in RESERVED_PORTS
    isolation.assert_bench_port(port)


def test_output_validation_rejects_live_home_and_protected_paths(tmp_path: Path) -> None:
    live = tmp_path / "live"
    _live_tree(live)
    protected = tmp_path / "manifest.json"
    protected.write_text("{}", encoding="utf-8")
    with pytest.raises(isolation.IsolationError):
        isolation.validate_bench_output(live / "out.jsonl", live_home=live, protected=())
    with pytest.raises(isolation.IsolationError):
        isolation.validate_bench_output(protected, live_home=live, protected=(protected,))
    isolation.validate_bench_output(tmp_path / "out.jsonl", live_home=live, protected=(protected,))


def test_pin_bench_config_rebinds_live_alias_inside_temp_home(tmp_path: Path) -> None:
    live = tmp_path / "live"
    _live_tree(live)
    home = tmp_path / "work"
    (home / "models" / "bge-m3").mkdir(parents=True)
    (home / "config.toml").write_text(
        'preset = "embedded"\n'
        "[storage.graph.instances.isolated]\n"
        f'path = "{(live / "isolated.db").as_posix()}"\n',
        encoding="utf-8",
    )
    live_before = _snapshot(live)
    isolation.pin_bench_config(home, live_home=live)
    text = (home / "config.toml").read_text(encoding="utf-8")
    assert str(home).replace("\\", "/") in text
    assert str(live) not in text
    assert _snapshot(live) == live_before


def test_pin_bench_config_requires_allow_relative_for_relative_layer_paths(tmp_path: Path) -> None:
    live = tmp_path / "live"
    _live_tree(live)
    home = tmp_path / "work"
    home.mkdir(parents=True)
    (home / "config.toml").write_text(
        'preset = "embedded"\n[storage.vector]\nuri = "chunks.lance"\n',
        encoding="utf-8",
    )
    with pytest.raises(isolation.IsolationError, match="relative"):
        isolation.pin_bench_config(home, live_home=live)
    isolation.pin_bench_config(home, live_home=live, allow_relative=True)
    assert 'uri = "chunks.lance"' in (home / "config.toml").read_text(encoding="utf-8")

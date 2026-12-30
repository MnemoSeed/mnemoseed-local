"""An isolated home probe for tests asserting a call leaves home state untouched.

HOME, USERPROFILE and Path.home point at one temp home, while the product home
(MNEMOSEED_LOCAL_HOME, config.CONFIG_DIR and config.CONFIG_PATH) points at a
distinct temp directory so the override is discriminated from the default
fallback. Both live under one temp scope root that is snapshotted recursively
(relative path to directory marker or file sha256), so a write to either tree
or a content change is named on failure.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest


def probe_home_untouched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: ModuleType,
    probe: Callable[[], object],
) -> None:
    """Run probe against pinned temp home trees and assert both are unchanged."""
    scope = tmp_path / "scope"
    home = scope / "home"
    config_dir = scope / "live-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(config_dir))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(config, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(config, "CONFIG_PATH", config_dir / "config.toml")
    temp_root = tmp_path.resolve()
    default_dir = Path.home() / ".mnemoseed-local"
    assert Path.home() == home
    assert Path.home().resolve().is_relative_to(temp_root)
    assert config.CONFIG_DIR == config_dir
    assert config.CONFIG_DIR != default_dir
    assert config_dir.resolve().is_relative_to(temp_root)
    assert config.CONFIG_PATH == config_dir / "config.toml"
    assert config.CONFIG_PATH.resolve().is_relative_to(temp_root)
    assert config.live_home_dir() == config.CONFIG_DIR
    assert config.live_home_dir() != default_dir
    sentinel = _seed_home_sentinel(config_dir)
    assert sentinel.is_file() and sentinel.stat().st_size > 0
    assert sentinel.resolve().is_relative_to(temp_root)
    before = _snapshot_tree(scope)
    assert "live-home/sentinel.txt" in before
    assert "live-home/sentinel-dir" in before
    probe()
    after = _snapshot_tree(scope)
    _assert_tree_unchanged(before, after)


def _seed_home_sentinel(config_dir: Path) -> Path:
    """Create a sentinel file and directory inside the pinned config home."""
    config_dir.mkdir(parents=True, exist_ok=True)
    sentinel = config_dir / "sentinel.txt"
    sentinel.write_text("sentinel\n", encoding="utf-8")
    (config_dir / "sentinel-dir").mkdir(exist_ok=True)
    return sentinel


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Map each relative path under root to a directory marker or a file sha256."""
    if not root.exists():
        return {}
    entries: dict[str, str] = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        entries[rel] = "<dir>" if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
    return entries


def _assert_tree_unchanged(before: dict[str, str], after: dict[str, str]) -> None:
    """Fail with added, removed and changed entries when two snapshots differ."""
    if before == after:
        return
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(rel for rel in set(before) & set(after) if before[rel] != after[rel])
    raise AssertionError(f"tree changed: added={added} removed={removed} changed={changed}")

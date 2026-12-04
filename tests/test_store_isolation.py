"""No test may build its stores outside the test's own temp home.

The factory resolves a layer's storage from the config: a ``uri`` when the layer
has one, and the config home when it does not. A test config written without a
``uri`` therefore creates the vector directory and its sibling score database in
whatever home the process resolved — which, in a suite that never pins it, is the
installed runtime. Pinning that home only works if the resolution happens when a
store is built, never when a module is imported, so both are pinned here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import mnemoseed_local.config as config_module
from mnemoseed_local.config import Config
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.factory import score_db_path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TESTS = _REPO_ROOT / "tests"

#: A layer that carries its own store location, in a TOML string or a params dict.
_NAMED_STORE = re.compile(r'uri\s*[=:]\s*["\{(]|"uri"\s*:')


def test_a_default_uri_config_resolves_under_the_pinned_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a ``uri`` the layer falls back to the config home — read live."""
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_module, "CONFIG_PATH", tmp_path / "config.toml")

    config = Config(preset="embedded")
    spec = config.layer_instances("vector")["main"]

    assert not spec.params.get("uri"), "this guard is about the default-uri case"
    assert score_db_path(config).resolve().is_relative_to(tmp_path.resolve())

    driver = LanceDbEmbeddedStore(dimensions=8)
    assert Path(driver._uri).resolve().is_relative_to(tmp_path.resolve())  # noqa: SLF001


def _modules_that_build_stores() -> list[Path]:
    found: list[Path] = []
    for path in sorted(_TESTS.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "build_stores(" in line and "def _fake_build_stores" not in line:
                found.append(path)
                break
    return found


def _is_isolated(text: str) -> bool:
    """A module is isolated when it pins the home, names its stores, or reads a
    config it was handed (a rig-written file, never the process default)."""
    pins_home = "CONFIG_DIR" in text or "isolated_home" in text
    reads_explicit_config = bool(re.search(r"load_config\(\s*[^)\s]", text))
    return pins_home or reads_explicit_config or bool(_NAMED_STORE.search(text))


def test_every_module_that_builds_stores_is_isolated() -> None:
    """The class this pins: a store built with no home pinned and no uri."""
    offenders = []
    for path in _modules_that_build_stores():
        text = path.read_text(encoding="utf-8", errors="replace")
        if not _is_isolated(text):
            offenders.append(str(path.relative_to(_REPO_ROOT)))

    assert offenders == [], (
        "these modules build stores without pinning the config home or naming a uri: " + ", ".join(offenders)
    )

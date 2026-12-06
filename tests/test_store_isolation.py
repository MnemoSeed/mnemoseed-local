"""No module may bind the config home at import, and no test may build its
stores outside the test's own temp home.

The factory resolves a layer's storage from the config: a ``uri`` when the layer
has one, and the config home when it does not. A test config written without a
``uri`` therefore creates the vector directory and its sibling score database in
whatever home the process resolved — which, in a suite that never pins it, is the
installed runtime. Pinning that home only works if the resolution happens when a
store is built, never when a module is imported, so both are pinned here: once by
building every defaulting driver under a pinned home, and once statically, over
every module of the package, because a module-level ``CONFIG_DIR`` binding is
exactly the import-time copy that no pin can reach.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import mnemoseed_local.config as config_module
from mnemoseed_local.config import Config
from mnemoseed_local.storage.drivers.bge_m3_onnx import BgeM3OnnxEmbedder
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.drivers.sqlite_graph import SqliteGraphDriver
from mnemoseed_local.storage.drivers.sqlite_meta import SqliteMetaDriver
from mnemoseed_local.storage.factory import score_db_path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TESTS = _REPO_ROOT / "tests"
_PACKAGE = _REPO_ROOT / "src" / "mnemoseed_local"

#: The one module that owns the home: it defines the bindings every other
#: module must read live.
_HOME_DEFINER = _PACKAGE / "config.py"

#: Paths of the resolved config home. A module-level binding of either freezes
#: the home at import, so a home pinned later never reaches the driver.
_HOME_NAMES = frozenset({"CONFIG_DIR", "CONFIG_PATH"})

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


def test_every_defaulting_driver_resolves_the_home_when_it_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same class for the remaining drivers: a pinned home reaches all three.

    Each of these defaults to a path under the config home when the layer names
    none, so each must read the home at construction. A driver that copied it at
    import keeps writing to the home the process started with.
    """
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)

    meta = SqliteMetaDriver()
    graph = SqliteGraphDriver()
    embedder = BgeM3OnnxEmbedder()

    assert Path(meta._path).resolve().is_relative_to(tmp_path.resolve())  # noqa: SLF001
    assert Path(graph._path).resolve().is_relative_to(tmp_path.resolve())  # noqa: SLF001
    assert embedder.model_path.resolve().is_relative_to(tmp_path.resolve())


def _module_level_home_names(tree: ast.Module) -> list[tuple[int, str]]:
    """Module-scope statements that bind a home Path (import or assignment).

    An import is flagged whether it binds the home as itself or under another
    alias: either way the value is frozen at import and no later pin reaches it.
    """
    found: list[tuple[int, str]] = []
    for node in tree.body:
        bound: list[str] = []
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound.extend(part for part in (alias.name, alias.asname) if part)
        elif isinstance(node, ast.Import):
            bound = [alias.asname or alias.name for alias in node.names]
        elif isinstance(node, ast.Assign):
            bound = [target.id for target in node.targets if isinstance(target, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bound = [node.target.id]
        found.extend((node.lineno, name) for name in dict.fromkeys(bound) if name in _HOME_NAMES)
    return found


def test_no_module_binds_the_config_home_at_import() -> None:
    """The mechanism: a module-level home copy cannot follow a pinned home.

    The behavioural pin above only covers drivers a test constructs; this one
    covers every module of the package, so a module that copies the home at
    import fails here even if nothing in the suite exercises it. Only
    module-body statements are read: a call-time import inside a function is the
    fix, not the defect.
    """
    offenders: list[str] = []
    sources = sorted(path for path in _PACKAGE.rglob("*.py") if path != _HOME_DEFINER)
    assert sources, "the package sources must be where this guard looks"
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(
            f"{path.relative_to(_REPO_ROOT)}:{lineno} binds {name}"
            for lineno, name in _module_level_home_names(tree)
        )

    assert offenders == [], (
        "these modules copy the config home at import, so a pinned home never reaches "
        "them: " + ", ".join(offenders)
    )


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

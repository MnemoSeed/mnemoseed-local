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
from collections.abc import Iterator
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

#: Module-level blocks whose bodies are still module scope: a binding inside one
#: is made at import exactly like a binding in the module body itself.
_BLOCK_BODIES: tuple[type[ast.stmt], ...] = (
    ast.If,
    ast.Try,
    ast.TryStar,
    ast.With,
    ast.AsyncWith,
    ast.For,
    ast.AsyncFor,
    ast.While,
)

#: The same blocks spelled as source, for the shapes the walk must descend into.
_BLOCK_SHAPES = {
    "if": "if True:\n    {}\n",
    "try": "try:\n    {}\nexcept ImportError:\n    pass\n",
    "try_handler": "try:\n    pass\nexcept ImportError:\n    {}\n",
    "try_else": "try:\n    pass\nexcept ImportError:\n    pass\nelse:\n    {}\n",
    "try_finally": "try:\n    pass\nexcept ImportError:\n    pass\nfinally:\n    {}\n",
    "with": "with open(__file__):\n    {}\n",
    "for": "for _ in ():\n    {}\n",
    "while": "while False:\n    {}\n",
}

#: The home import every block shape carries.
_HOME_IMPORT = "from mnemoseed_local.config import CONFIG_DIR"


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


def _nested_module_bodies(node: ast.stmt) -> list[list[ast.stmt]]:
    """The statement lists of a module-level block, each still module scope."""
    if not isinstance(node, _BLOCK_BODIES):
        return []
    if isinstance(node, (ast.Try, ast.TryStar)):
        return [node.body, node.orelse, node.finalbody, *(handler.body for handler in node.handlers)]
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return [node.body]
    return [node.body, node.orelse]


def _module_scope_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Every statement a module executes at import, block bodies included.

    Function, class, and lambda bodies are never descended into: they run when
    they are called, which is the fix rather than the defect.
    """
    for node in body:
        yield node
        for nested in _nested_module_bodies(node):
            yield from _module_scope_statements(nested)


def _bound_home_names(node: ast.stmt) -> list[str]:
    """The names a module-scope statement binds that hold a home Path."""
    if isinstance(node, ast.ImportFrom):
        names = [part for alias in node.names for part in (alias.name, alias.asname) if part]
    elif isinstance(node, ast.Import):
        names = [alias.asname or alias.name for alias in node.names]
    elif isinstance(node, (ast.Assign, ast.AnnAssign)):
        names = [node.value.attr] if isinstance(node.value, ast.Attribute) else []
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names.extend(target.id for target in targets if isinstance(target, ast.Name))
    else:
        return []
    return [name for name in dict.fromkeys(names) if name in _HOME_NAMES]


def _module_level_home_names(tree: ast.Module) -> list[tuple[int, str]]:
    """Module-scope statements that bind a home Path (import or assignment).

    An import is flagged whether it binds the home as itself or under another
    alias, and an assignment whose value is the home's attribute is the same
    import-time copy spelled the long way: either way the value is frozen at
    import and no later pin reaches it.
    """
    return [
        (node.lineno, name)
        for node in _module_scope_statements(tree.body)
        for name in _bound_home_names(node)
    ]


@pytest.mark.parametrize("shape", sorted(_BLOCK_SHAPES))
def test_the_guard_descends_into_a_block_body(shape: str) -> None:
    """A block body is module scope: a binding inside one is made at import."""

    found = _module_level_home_names(ast.parse(_BLOCK_SHAPES[shape].format(_HOME_IMPORT)))

    assert [name for _, name in found] == ["CONFIG_DIR"], found


def test_the_guard_reads_a_home_attribute_bound_at_module_level() -> None:
    """``_HOME = config_module.CONFIG_DIR`` is the import-time copy as an attribute."""
    source = "_HOME = config_module.CONFIG_DIR\n_OTHER: Path = config_module.CONFIG_PATH\n"

    assert _module_level_home_names(ast.parse(source)) == [(1, "CONFIG_DIR"), (2, "CONFIG_PATH")]


def test_the_guard_leaves_a_call_time_import_and_a_function_body_alone() -> None:
    """A function body runs when it is called, so neither shape freezes the home."""
    source = (
        "def build() -> None:\n"
        "    from mnemoseed_local.config import CONFIG_DIR\n"
        "    print(CONFIG_DIR)\n"
        "\n"
        "class Holder:\n"
        "    CONFIG_PATH = None\n"
        "\n"
        "build = lambda: CONFIG_PATH\n"
    )

    assert _module_level_home_names(ast.parse(source)) == []


def test_the_guard_reads_an_aliased_home_import() -> None:
    """The imported identity and its alias both freeze the home at import."""
    source = (
        "from mnemoseed_local.config import CONFIG_DIR as home_dir\n"
        "import mnemoseed_local.config as CONFIG_PATH\n"
    )

    assert _module_level_home_names(ast.parse(source)) == [(1, "CONFIG_DIR"), (2, "CONFIG_PATH")]


def test_no_module_binds_the_config_home_at_import() -> None:
    """The mechanism: a module-level home copy cannot follow a pinned home.

    The behavioural pin above only covers drivers a test constructs; this one
    covers every module of the package, so a module that copies the home at
    import fails here even if nothing in the suite exercises it. Only
    module-scope statements are read: a call-time import inside a function is the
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

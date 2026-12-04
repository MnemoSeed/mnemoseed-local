"""The read-path harness must measure the home it is given, and nothing else.

The config module resolves its home at *import* time, so a harness that sets the
environment after importing it measures — and seeds — the installed runtime
instead of the corpus copy it was pointed at. That failure mode published
numbers about the wrong corpus and wrote into a directory development never
touches, so it is pinned here at both ends: the resolution, and the guard that
refuses a store outside the given home.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

import mnemoseed_local.config as config_module
from mnemoseed_local.eval import read_path_parity as parity

_VECTOR_TEMPLATE = """preset = "embedded"
[storage.vector]
uri = "{uri}"
dimensions = 8
[storage.graph]
path = "{base}/graph.db"
[storage.meta]
path = "{base}/meta.db"
[storage.embed]
driver = "synthetic"
dimension = 8
"""


@pytest.fixture(autouse=True)
def _restore_config_home(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The harness pins process-wide config state; no test may leak it.

    A leaked home points every later test (and every child process) at a temp
    directory that no longer exists.
    """
    monkeypatch.setattr(config_module, "CONFIG_DIR", config_module.CONFIG_DIR)
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_module.CONFIG_PATH)
    environment = os.environ.get("MNEMOSEED_LOCAL_HOME")
    yield
    if environment is None:
        os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
    else:
        os.environ["MNEMOSEED_LOCAL_HOME"] = environment


def _home(base: Path, *, uri: Path) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "config.toml").write_text(
        _VECTOR_TEMPLATE.format(uri=uri.as_posix(), base=base.as_posix()), encoding="utf-8"
    )
    return base


def test_the_harness_loads_the_given_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path / "home", uri=tmp_path / "home" / "chunks.lance")
    # Snapshot the process-wide resolution so this test cannot leak it.
    monkeypatch.setattr(config_module, "CONFIG_DIR", config_module.CONFIG_DIR)
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_module.CONFIG_PATH)

    config = parity.load_home_config(home)

    spec = config.layer_instances("vector")["main"]
    assert Path(spec.params["uri"]).resolve().is_relative_to(home.resolve())
    assert config_module.CONFIG_PATH == home / "config.toml"
    assert config_module.CONFIG_DIR == home


def test_the_isolation_guard_refuses_a_store_outside_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path / "home", uri=tmp_path / "elsewhere" / "chunks.lance")
    monkeypatch.setattr(config_module, "CONFIG_DIR", config_module.CONFIG_DIR)
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_module.CONFIG_PATH)
    config = parity.load_home_config(home)

    with pytest.raises(RuntimeError, match="outside the given home"):
        parity.require_isolated(config, home)


def test_a_resolution_that_ignores_the_home_aborts_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defect this pins: a loader that resolves somewhere else.

    ``--home`` is only honoured if the loader reads it; the guard has to catch
    the case where it silently resolved another home, before anything is
    measured or seeded.
    """
    home = _home(tmp_path / "home", uri=tmp_path / "home" / "chunks.lance")
    decoy = _home(tmp_path / "installed", uri=tmp_path / "installed" / "chunks.lance")
    decoy_config = config_module.load_config(decoy / "config.toml")
    monkeypatch.setattr(config_module, "load_config", lambda *args, **kwargs: decoy_config)

    with pytest.raises(RuntimeError, match="outside the given home"):
        parity.run(home, queries=1, repeats=1)


def test_a_run_leaves_the_process_home_as_it_found_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A harness is a guest: pinning the home must not outlive the run."""
    home = _home(tmp_path / "home", uri=tmp_path / "home" / "chunks.lance")
    decoy = _home(tmp_path / "installed", uri=tmp_path / "installed" / "chunks.lance")
    decoy_config = config_module.load_config(decoy / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", decoy)
    monkeypatch.setattr(config_module, "CONFIG_PATH", decoy / "config.toml")
    monkeypatch.setattr(config_module, "load_config", lambda *args, **kwargs: decoy_config)

    with pytest.raises(RuntimeError):
        parity.run(home, queries=1, repeats=1)

    assert config_module.CONFIG_DIR == decoy
    assert config_module.CONFIG_PATH == decoy / "config.toml"

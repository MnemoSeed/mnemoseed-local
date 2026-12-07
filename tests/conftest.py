"""Session-wide isolation: the hermetic home, the reserved-port report, the
sweeper drain, and the reload guard.

``MNEMOSEED_LOCAL_HOME`` is the documented way to point a run at a spare home,
and the process reads it once, when ``mnemoseed_local.config`` is imported. A
session that inherited the variable therefore started on a home the per-test
redirect below deliberately leaves alone, so every test that expects its own
home instead saw the operator's spare one and failed about a change it did not
make. The session now owns the variable: ``pytest_configure`` takes it out
before collection (re-resolving the config module if it is already imported),
``pytest_unconfigure`` hands it back, and the terminal summary names the value
it took. What that guarantees is narrow: an operator's override cannot leak
into a test's home, and a test that pins nothing keeps the per-test temp home
below. Keeping the installed runtime out of reach is the per-test pins' work,
not this hook's.

Nothing here intercepts a socket. The reserved ports are watched by a static
scan of the test sources (``test_port_isolation``); the session precondition
measures them once and reports what it found, so a developer who is running the
daemon is told about it rather than blocked; and a test daemon that refused its
orderly teardown is accounted for by the session sweeper at the end.

The reload guard is armed before any test module is imported, so a test that
reloads a module defining an exception fails where the reload is written instead
of failing unrelated files later in the session.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import reload_guard
import session_sweeper
from _live_home import (
    clear_live_home,
    remember_live_home,
    restore_live_home,
    summary_line,
    taken_live_home,
)
from _ports import reserved_port_occupancy

reload_guard.activate()

logger = logging.getLogger("mnemoseed_local.tests.isolation")


def pytest_configure(config: pytest.Config) -> None:
    """Make the process hermetic before any test module resolves the home."""
    remember_live_home(clear_live_home())


def pytest_unconfigure(config: pytest.Config) -> None:
    """Leave the caller's environment as it was found."""
    restore_live_home()


@pytest.fixture(autouse=True)
def _isolate_hook_outbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the hook outbox off the real config home when a test does not pin one.

    A host test that scripts a failed POST now spools a turn; without this the
    line lands in the installed runtime's home and a later test's flush replays
    it. The home and the config file it resolves are pinned together, so an
    unpinned test reaches the installed runtime through neither path. Tests that
    pin CONFIG_DIR themselves override this cleanly.
    """
    from mnemoseed_local import config as _config

    if _config.CONFIG_DIR == Path.home() / ".mnemoseed-local":
        home = tmp_path / ".mnemoseed-local"
        monkeypatch.setattr(_config, "CONFIG_DIR", home)
        monkeypatch.setattr(_config, "CONFIG_PATH", home / "config.toml")


@pytest.fixture
def no_similarity_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests of other contracts from the vector similarity floor.

    Synthetic-embedder chunks whose text differs from the query score below
    the production floor, so retrieval tests unrelated to ranking opt out.
    """
    from mnemoseed_local.daemon import memory as memory_mod

    real_retriever = memory_mod.HybridRetriever

    def build(config: Any = None, **kwargs: Any) -> Any:
        cfg = config if config is not None else memory_mod.HybridConfig()
        return real_retriever(replace(cfg, min_similarity=-1e9), **kwargs)

    monkeypatch.setattr(memory_mod, "HybridRetriever", build)


_OCCUPANCY_AT_SESSION_START: dict[int, bool] = {}


@pytest.fixture(autouse=True, scope="session")
def reserved_port_report() -> Iterator[dict[int, bool]]:
    """Report the reserved ports' occupancy once per session, and refuse nothing.

    Occupancy is a fact about the host, not a defect in the suite: no test binds
    or dials a reserved port, so the session runs the same either way and only
    says what it saw.
    """
    occupancy = reserved_port_occupancy()
    _OCCUPANCY_AT_SESSION_START.clear()
    _OCCUPANCY_AT_SESSION_START.update(occupancy)
    for port in sorted(occupancy):
        logger.info("reserved port %d: %s", port, "occupied" if occupancy[port] else "free")
    yield occupancy


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Print the session's reports where the developer running the suite sees them."""
    for port in sorted(_OCCUPANCY_AT_SESSION_START):
        state = "occupied" if _OCCUPANCY_AT_SESSION_START[port] else "free"
        terminalreporter.write_line(f"reserved port {port}: {state}")
    line = summary_line(taken_live_home())
    if line is not None:
        terminalreporter.write_line(line)


@pytest.fixture(autouse=True, scope="session")
def session_sweep() -> Iterator[None]:
    """The session sweeper is the only authorized cleanup for a leftover daemon."""
    yield
    session_sweeper.sweep()

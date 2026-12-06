"""The documented isolation variable must never turn the suite red or silent.

``MNEMOSEED_LOCAL_HOME`` is the documented way to point a run at a spare home.
A suite whose own per-test redirect only fires while the home is still the
default reads that habit as a defect: the process resolves the override at
import, every test that then expects its own home sees the override instead,
and an operator following the documentation gets failures about their change.

The session therefore owns the variable: it is removed before collection, so
every test starts from the default home the per-test pin expects, the run says
which value it removed, and the variable is handed back when the session ends.
These oracles pin that: the step itself, the one summary line it owes the
caller, and a real child run under the variable that must stay green.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from _live_home import clear_live_home, summary_line, taken_live_home

import mnemoseed_local.config as config_module

TESTS = Path(__file__).resolve().parent
REPO_ROOT = TESTS.parent

#: A cheap node that resolves the config home through the session, so an
#: externally set variable is the whole difference between green and red.
AFFECTED_NODE = "tests/test_prd409_endpoint_plugin.py::test_plugin_sends_no_authorization_on_stale_instance"

#: The file that pins the summary hook's exact lines. It must run beside the
#: node above: the extra line the session owes only exists when a caller set a
#: home, so a no-variable run cannot see a collision between the two reports.
SUMMARY_ORACLE = "tests/test_session_precondition_report.py"


def test_the_session_clears_the_live_home_and_the_config_module_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session step: the variable goes and a loaded module re-resolves."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    spare = tmp_path / "spare-home"
    monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(spare))
    monkeypatch.setattr(config_module, "CONFIG_DIR", spare)
    monkeypatch.setattr(config_module, "CONFIG_PATH", spare / "config.toml")
    session_record = taken_live_home()

    previous = clear_live_home()

    assert previous == str(spare), "the session must report what it took out"
    assert "MNEMOSEED_LOCAL_HOME" not in os.environ
    assert config_module.CONFIG_DIR == tmp_path / "user" / ".mnemoseed-local"
    assert config_module.CONFIG_PATH == tmp_path / "user" / ".mnemoseed-local" / "config.toml"
    assert taken_live_home() == session_record, "a direct step never rewrites the session's record"


def test_the_summary_names_the_removed_value_and_nothing_else(tmp_path: Path) -> None:
    """A caller who set a home is told it went; a caller who did not hears nothing."""
    spare = tmp_path / "spare-home"

    assert summary_line(str(spare)) == (
        f"MNEMOSEED_LOCAL_HOME={spare} removed for this session; the per-test pins own the home"
    )
    assert summary_line(None) is None, "nothing was removed, so there is nothing to report"
    assert summary_line("  ") is None, "a blank override never reached a home"


def test_a_child_run_with_the_isolation_variable_set_stays_green(tmp_path: Path) -> None:
    """The documented habit, exercised for real: the affected node and the
    summary oracle together, with a home set by the caller."""
    spare = tmp_path / "spare-home"
    spare.mkdir()
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            AFFECTED_NODE,
            SUMMARY_ORACLE,
            "-q",
            "--no-header",
            "-p",
            "no:cacheprovider",
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "MNEMOSEED_LOCAL_HOME": str(spare)},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    report = completed.stdout + completed.stderr

    assert completed.returncode == 0, report
    assert summary_line(str(spare)) in report, report

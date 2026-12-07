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

import ast
import os
import subprocess
import sys
from pathlib import Path

import _live_home
import pytest
from _live_home import clear_live_home, restore_live_home, summary_line, taken_live_home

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

#: The two test surfaces that own the session record: its definition and the
#: hook that writes it.
_RECORD_OWNERS = frozenset({TESTS / "conftest.py", TESTS / "_live_home.py"})

#: The one call that rewrites the operator-facing summary line.
_RECORD_SETTER = "remember_live_home"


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


def test_restoring_the_home_twice_keeps_the_value_the_first_call_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hand-back is a step the session takes once, not a toggle."""
    spare = str(tmp_path / "spare-home")
    monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(tmp_path / "stale-home"))
    monkeypatch.setattr(_live_home, "_taken", spare)

    restore_live_home()
    handed_back = os.environ["MNEMOSEED_LOCAL_HOME"]
    restore_live_home()

    assert handed_back == spare
    assert os.environ["MNEMOSEED_LOCAL_HOME"] == handed_back


def test_restoring_the_home_rebinds_the_config_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hand-back restores the environment and the binding together."""
    spare = str(tmp_path / "spare-home")
    stale = tmp_path / "default-home"
    monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(tmp_path / "stale-home"))
    monkeypatch.setattr(_live_home, "_taken", spare)
    monkeypatch.setattr(config_module, "CONFIG_DIR", stale)
    monkeypatch.setattr(config_module, "CONFIG_PATH", stale / "config.toml")

    restore_live_home()

    assert os.environ["MNEMOSEED_LOCAL_HOME"] == spare
    assert config_module.CONFIG_DIR == Path(spare)
    assert config_module.CONFIG_PATH == Path(spare) / "config.toml"


def test_restoring_without_a_record_leaves_the_environment_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that took nothing out leaves the variable and the binding alone."""
    external = str(tmp_path / "external-home")
    pinned = tmp_path / "pinned-home"
    monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", external)
    monkeypatch.setattr(_live_home, "_taken", None)
    monkeypatch.setattr(config_module, "CONFIG_DIR", pinned)
    monkeypatch.setattr(config_module, "CONFIG_PATH", pinned / "config.toml")

    restore_live_home()

    assert os.environ["MNEMOSEED_LOCAL_HOME"] == external
    assert taken_live_home() is None
    assert config_module.CONFIG_DIR == pinned
    assert config_module.CONFIG_PATH == pinned / "config.toml"


def test_an_unpinned_test_sees_both_resolved_home_paths_under_the_temp_root(
    tmp_path: Path,
) -> None:
    """The session-wide pin covers the config file as well as the directory."""
    home = tmp_path / ".mnemoseed-local"

    assert config_module.CONFIG_DIR == home
    assert config_module.CONFIG_PATH == home / "config.toml"


def _called_name(func: ast.expr) -> str:
    """The identifier a call names, whether it is spelled through a module or not."""
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _record_writes(path: Path) -> list[int]:
    """The lines of a source file that call the session record's setter."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _called_name(node.func) == _RECORD_SETTER
    ]


def test_only_the_session_hook_writes_the_record() -> None:
    """The record feeds one operator-facing line, so it has a single writer."""
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{lineno}"
        for path in sorted(TESTS.rglob("*.py"))
        if path not in _RECORD_OWNERS
        for lineno in _record_writes(path)
    ]

    assert offenders == [], offenders


def test_the_record_scan_reports_a_test_that_writes_it(tmp_path: Path) -> None:
    """The scan's teeth: one call in a test file is reported with its line."""
    source = 'def test_poison() -> None:\n    remember_live_home("POISON")\n'
    (tmp_path / "poison.py").write_text(source, encoding="utf-8")

    assert _record_writes(tmp_path / "poison.py") == [2]

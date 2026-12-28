"""Oracles for boot-artifact naming and copied-home manifest classification.

The cleaner removes only files a daemon boot writes and never an entry outside
the named home, the manifest check accepts a booted copy while refusing foreign
or incomplete ones, and the default names follow daemon_state at call time.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from mnemoseed_local import daemon_state
from mnemoseed_local.eval import bridge_sweep, corpus_baseline
from mnemoseed_local.eval.corpus_latency_profile import _clean_boot_artifacts

_MANIFEST_CHECKS: tuple[Callable[[Path], None], ...] = (
    corpus_baseline._require_manifest_root,
    bridge_sweep._require_manifest_root,
)
_MANIFEST_CHECK_IDS = ("corpus", "sweep")

_FOREIGN_ENTRIES: tuple[tuple[str, bool], ...] = (
    ("notes.txt", False),
    ("cache", True),
    ("logs", True),
    ("tmp", True),
)


def _booted_copy(root: Path) -> Path:
    home = root / "corpus"
    (home / "models" / "bge-m3").mkdir(parents=True)
    for name in ("chunks.lance", "meta.db", "graph.db", "isolated.db"):
        (home / name).write_bytes(b"state")
    for name in (
        "config.toml",
        "endpoint.json",
        "daemon.log",
        "daemon.log.1",
        "daemon.coordination.lock",
    ):
        (home / name).write_bytes(b"boot")
    (home / "secrets").mkdir()
    (home / "eval").mkdir()
    (home / "secrets" / "store.db").write_bytes(b"cred")
    (home / "eval" / "report.json").write_text("{}")
    return home


def test_default_cleaner_leaves_secrets_intact(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    home.mkdir()
    (home / "secrets").mkdir()
    (home / "secrets" / "store.db").write_bytes(b"cred")
    (home / "daemon.log").write_bytes(b"boot")

    assert _clean_boot_artifacts(home) == ["daemon.log"]
    assert (home / "secrets" / "store.db").read_bytes() == b"cred"


def test_default_cleaner_leaves_eval_intact(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    home.mkdir()
    (home / "eval").mkdir()
    (home / "eval" / "report.json").write_text("{}")
    (home / "daemon.log").write_bytes(b"boot")

    assert _clean_boot_artifacts(home) == ["daemon.log"]
    assert (home / "eval" / "report.json").read_text() == "{}"


def test_manifest_check_accepts_a_booted_copy(tmp_path: Path) -> None:
    corpus_baseline._require_manifest_root(_booted_copy(tmp_path))


def test_sweep_manifest_check_accepts_a_booted_copy(tmp_path: Path) -> None:
    bridge_sweep._require_manifest_root(_booted_copy(tmp_path))


@pytest.mark.parametrize("check", _MANIFEST_CHECKS, ids=_MANIFEST_CHECK_IDS)
def test_manifest_check_accepts_a_migrated_home_with_score_store_sidecars(
    check: Callable[[Path], None], tmp_path: Path
) -> None:
    home = _booted_copy(tmp_path)
    for name in (
        "scores.db",
        "meta.db-wal",
        "meta.db-shm",
        "graph.db-wal",
        "graph.db-shm",
        "graph.db-journal",
        "isolated.db-wal",
        "isolated.db-shm",
        "scores.db-wal",
        "scores.db-shm",
        "scores.db-journal",
    ):
        (home / name).write_bytes(b"state")

    check(home)


@pytest.mark.parametrize("check", _MANIFEST_CHECKS, ids=_MANIFEST_CHECK_IDS)
@pytest.mark.parametrize(
    "name",
    (
        "scores.db.bak",
        "scores.db-wal.tmp",
        "foreign.db-wal",
        "foreign.db-shm",
        "chunks.lance-wal",
        "models-journal",
    ),
)
def test_manifest_check_rejects_an_undeclared_score_store_artifact(
    check: Callable[[Path], None], name: str, tmp_path: Path
) -> None:
    home = _booted_copy(tmp_path)
    (home / "scores.db").write_bytes(b"state")
    (home / name).write_bytes(b"state")

    with pytest.raises(RuntimeError, match="unexpected"):
        check(home)


def test_boot_tolerated_entries_are_closed() -> None:
    """The tolerated set is exactly the four boot-written entries plus the three
    transient files: a wider set would let contamination through the check."""
    assert bridge_sweep._boot_tolerated_entries() == frozenset(
        {
            "config.toml",
            "endpoint.json",
            "secrets",
            "eval",
            "daemon.log",
            "daemon.log.1",
            "daemon.coordination.lock",
        }
    )


def test_score_tolerated_entries_are_closed() -> None:
    """The score-store tolerated set is the score store plus the three SQLite
    sidecars of each store file: a wider set would let contamination through."""
    assert bridge_sweep._score_tolerated_entries() == frozenset(
        {
            "scores.db",
            "meta.db-wal",
            "meta.db-shm",
            "meta.db-journal",
            "graph.db-wal",
            "graph.db-shm",
            "graph.db-journal",
            "isolated.db-wal",
            "isolated.db-shm",
            "isolated.db-journal",
            "scores.db-wal",
            "scores.db-shm",
            "scores.db-journal",
        }
    )


def test_transient_boot_files_are_pinned() -> None:
    """The transient tuple is pinned by order and contents: the set comparison
    above would absorb a name that another literal already covers."""
    assert daemon_state.transient_boot_files() == (
        "daemon.log",
        "daemon.log.1",
        "daemon.coordination.lock",
    )


def test_boot_tolerated_entries_follow_daemon_state_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tolerated set derives from daemon_state at call time rather than
    restating the transient names as literals."""
    monkeypatch.setattr(daemon_state, "DAEMON_LOG_NAME", "patched-daemon.log")

    tolerated = bridge_sweep._boot_tolerated_entries()

    assert "patched-daemon.log" in tolerated
    assert "daemon.log" not in tolerated


@pytest.mark.parametrize("check", _MANIFEST_CHECKS, ids=_MANIFEST_CHECK_IDS)
@pytest.mark.parametrize(("name", "is_dir"), _FOREIGN_ENTRIES)
def test_manifest_check_still_rejects_a_foreign_entry(
    check: Callable[[Path], None], name: str, is_dir: bool, tmp_path: Path
) -> None:
    home = _booted_copy(tmp_path)
    if is_dir:
        (home / name).mkdir()
    else:
        (home / name).write_text("note")

    with pytest.raises(RuntimeError, match="unexpected"):
        check(home)


@pytest.mark.parametrize("check", _MANIFEST_CHECKS, ids=_MANIFEST_CHECK_IDS)
def test_manifest_check_rejects_a_missing_store_entry(check: Callable[[Path], None], tmp_path: Path) -> None:
    home = _booted_copy(tmp_path)
    (home / "meta.db").unlink()

    with pytest.raises(RuntimeError, match="missing"):
        check(home)


def test_default_cleaner_follows_daemon_state_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daemon_state, "DAEMON_LOG_NAME", "patched.log")
    home = tmp_path / "corpus"
    home.mkdir()
    (home / "patched.log").write_bytes(b"boot")
    (home / "daemon.log").write_bytes(b"boot")

    assert _clean_boot_artifacts(home) == ["patched.log"]
    assert (home / "daemon.log").is_file()


def test_default_names_only_cover_files_with_a_product_writer(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    home.mkdir()
    for name in (
        "daemon.log",
        "daemon.log.1",
        "daemon.coordination.lock",
        "daemon.err.log",
        "daemon.out.log",
    ):
        (home / name).write_bytes(b"boot")

    assert _clean_boot_artifacts(home) == [
        "daemon.log",
        "daemon.log.1",
        "daemon.coordination.lock",
    ]


def test_cleaner_refuses_an_undeclared_directory(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    home.mkdir()
    (home / "daemon.log").mkdir()

    with pytest.raises(RuntimeError, match="a directory, not a boot artifact file"):
        _clean_boot_artifacts(home)
    assert (home / "daemon.log").is_dir()


def test_cleaner_refuses_an_entry_outside_the_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bystander = tmp_path / "outside.txt"
    bystander.write_text("bystander")

    with pytest.raises(RuntimeError, match="not a direct child"):
        _clean_boot_artifacts(home, names=("../outside.txt",))

    assert bystander.read_text() == "bystander"


def test_cleaner_refuses_a_symlink_out_of_the_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bystander = tmp_path / "outside.txt"
    bystander.write_text("bystander")
    try:
        os.symlink(bystander, home / "link.txt")
    except OSError as error:
        pytest.skip(f"symlink creation unavailable on this host: {error}")

    with pytest.raises(RuntimeError, match="not a direct child"):
        _clean_boot_artifacts(home, names=("link.txt",))

    assert bystander.read_text() == "bystander"

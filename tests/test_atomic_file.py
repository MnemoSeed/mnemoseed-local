"""The atomic write helper: one rename, and a rename a reader made transient.

Every record the product keeps beside its data (the dataset's version stamp, the
maintenance snapshot) lands through this helper. On Windows a reader holding the
target open makes the rename fail with ``PermissionError`` even though the hold
is momentary, so the helper retries the rename instead of turning a completed
operation into an error, and it never leaves the temporary file behind.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mnemoseed_local.util import atomic_file


def _leftovers(directory: Path) -> list[str]:
    return [entry.name for entry in directory.iterdir() if entry.name.startswith(".")]


def test_a_write_replaces_the_target_in_one_rename(tmp_path: Path) -> None:
    target = tmp_path / "record.json"
    target.write_text('{"old": true}\n', encoding="utf-8")

    atomic_file.write_text_atomically(target, '{"new": true}\n')

    assert target.read_text(encoding="utf-8") == '{"new": true}\n'
    assert _leftovers(tmp_path) == [], "the temporary file must not survive the write"


def test_a_rename_a_reader_holds_open_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "record.json"
    real_replace = atomic_file._replace_once  # noqa: SLF001 - the rename seam
    failures = {"left": 3}

    def held(temporary: str, path: Path) -> None:
        if failures["left"]:
            failures["left"] -= 1
            raise PermissionError("the target is open in another process")
        real_replace(temporary, path)

    monkeypatch.setattr(atomic_file, "_replace_once", held)

    atomic_file.write_text_atomically(target, "written\n")

    assert failures["left"] == 0
    assert target.read_text(encoding="utf-8") == "written\n"
    assert _leftovers(tmp_path) == []


def test_a_rename_that_never_lands_raises_and_leaves_no_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "record.json"

    def never(temporary: str, path: Path) -> None:
        raise PermissionError("the target is held open")

    monkeypatch.setattr(atomic_file, "_replace_once", never)

    with pytest.raises(PermissionError):
        atomic_file.write_text_atomically(target, "never written\n")

    assert not target.exists()
    assert _leftovers(tmp_path) == [], "a failed write must not leave a partial record"

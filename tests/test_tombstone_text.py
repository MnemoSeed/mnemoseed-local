import pytest

from mnemoseed_local import cli
from mnemoseed_local.eval import read_path_stages as stages
from mnemoseed_local.storage.maintenance import MaintenanceMeasure
from mnemoseed_local.util.tombstones import format_tombstones


@pytest.mark.parametrize(
    ("served", "all_files", "noun", "expected"),
    [
        (3, 3, "", "3 in served fragments"),
        (3, 5, "", "3 in served fragments (5 in all deletion files on disk)"),
        (None, 5, "", "unknown in served fragments (5 in all deletion files on disk)"),
        (5, None, "", "5 in served fragments"),
        (None, None, "", "unknown in served fragments"),
        (0, 0, "", "0 in served fragments"),
        (0, 2, "", "0 in served fragments (2 in all deletion files on disk)"),
        (1234, 1234, "", "1,234 in served fragments"),
        (2, 2, "tombstone(s)", "2 tombstone(s) in served fragments"),
        (2, 4, "tombstone(s)", "2 tombstone(s) in served fragments (4 in all deletion files on disk)"),
    ],
)
def test_format_tombstones_scalars(
    served: int | None, all_files: int | None, noun: str, expected: str
) -> None:
    assert format_tombstones(served, all_files, noun=noun) == expected


@pytest.mark.parametrize(
    ("served", "all_files", "noun", "expected"),
    [
        ((3, 2), (3, 2), "", "3 -> 2 in served fragments"),
        ((3, 2), (3, 0), "", "3 -> 2 in served fragments (3 -> 0 in all deletion files on disk)"),
        ((0, 0), (5, None), "", "0 -> 0 in served fragments"),
        ((0, 0), (None, 5), "", "0 -> 0 in served fragments"),
        ((None, 5), (5, 2), "", "unknown -> 5 in served fragments (5 -> 2 in all deletion files on disk)"),
        ((3, 2), (None, 8), "", "3 -> 2 in served fragments"),
        ((1234, 5678), (1234, 5678), "", "1,234 -> 5,678 in served fragments"),
        ((2, 4), (2, 4), "tombstone(s)", "2 -> 4 tombstone(s) in served fragments"),
    ],
)
def test_format_tombstones_pairs(
    served: tuple[int | None, int | None],
    all_files: tuple[int | None, int | None],
    noun: str,
    expected: str,
) -> None:
    assert format_tombstones(served, all_files, noun=noun) == expected


@pytest.mark.parametrize(
    ("served", "all_files", "expected"),
    [
        (None, None, "unknown"),
        (None, 0, "unknown in served fragments (0 in all deletion files on disk)"),
        (0, None, "0 in served fragments"),
    ],
)
def test_cli_tombstone_text(served: int | None, all_files: int | None, expected: str) -> None:
    assert cli._tombstone_text(served, all_files) == expected


def _measure(live: int | None, wider: int | None) -> MaintenanceMeasure:
    return MaintenanceMeasure(live_deleted_rows=live, deleted_rows_all_files=wider)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ((3, 3), (3, 3), "3 -> 3 in served fragments"),
        ((3, 3), (3, 0), "3 -> 3 in served fragments (3 -> 0 in all deletion files on disk)"),
        ((3, 1000), (3, 2000), "3 -> 3 in served fragments (1,000 -> 2,000 in all deletion files on disk)"),
        ((3, 3), (3, None), "3 -> 3 in served fragments"),
        ((None, 5), (3, 2), "unknown -> 3 in served fragments (5 -> 2 in all deletion files on disk)"),
        ((1234, 1234), (5678, 5678), "1,234 -> 5,678 in served fragments"),
    ],
)
def test_cli_tombstone_pair(
    before: tuple[int | None, int | None],
    after: tuple[int | None, int | None],
    expected: str,
) -> None:
    assert cli._tombstone_pair(_measure(*before), _measure(*after)) == expected


@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        ({}, "unknown tombstone(s) in served fragments"),
        ({"tombstones": 12, "tombstones_all_files": 12}, "12 tombstone(s) in served fragments"),
        ({"tombstones": "1234"}, "1,234 tombstone(s) in served fragments"),
        ({"tombstones_served": None, "tombstones": 12}, "unknown tombstone(s) in served fragments"),
        ({"tombstones_served": 0, "tombstones": 12}, "0 tombstone(s) in served fragments"),
        (
            {"tombstones_served": 3, "tombstones_all_files": 0},
            "3 tombstone(s) in served fragments (0 in all deletion files on disk)",
        ),
    ],
)
def test_stages_tombstone_text(shape: dict[str, int | str | None], expected: str) -> None:
    assert stages._tombstone_text(shape) == expected

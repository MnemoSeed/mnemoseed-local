"""The dataset's storage version: which shape the vector table has.

Two shapes exist for the same dataset. ``legacy`` is a chunk row that still
carries the five mutable score columns (``decay_weight``, ``last_reinforced``,
``hit_count``, ``last_hit_at``, ``reinforce_count``) as a frozen copy. ``score
split`` is the same row without them: their current state lives in the score
store, and the row is 36 bytes lighter per chunk.

The marker records which shape a dataset has, and the driver refuses a dataset
whose recorded shape and actual columns disagree — a half-migrated store is
never silently served and never silently written. It is written once when a
dataset is created and once more by the migration that rebuilds it, so it is off
every write path: it costs no commit and produces no fragment.

The pre-migration binary needs no marker to refuse a rebuilt dataset: its write
payload still names the removed columns and the engine rejects it. The marker
makes that state explicit and named for the code that knows about it, and gives
the dataset a fresh identity when its shape changes.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from mnemoseed_local.storage.ports import StorageError

__all__ = [
    "STORAGE_MARKER_NAME",
    "VECTOR_SCHEMA_LEGACY",
    "VECTOR_SCHEMA_SCORE_SPLIT",
    "StorageMarker",
    "StorageVersionError",
    "marker_path",
    "read_marker",
    "stamp_dataset",
    "write_marker",
]

#: The marker sits inside the vector database directory it describes, so moving
#: the dataset moves its version record with it.
STORAGE_MARKER_NAME = "dataset.storage.json"

#: The dataset carries the five score columns on every chunk row.
VECTOR_SCHEMA_LEGACY = 1

#: The dataset has been rebuilt without them; the score store is their home.
VECTOR_SCHEMA_SCORE_SPLIT = 2

MARKER_FIELDS = ("vector_schema_version", "dataset_id", "written_at")


class StorageVersionError(StorageError):
    """A dataset's recorded shape and its actual columns disagree."""


@dataclass(frozen=True)
class StorageMarker:
    """The recorded shape identity of one dataset."""

    vector_schema_version: int
    dataset_id: str
    written_at: float


def marker_path(vector_uri: str | os.PathLike[str]) -> Path:
    """Where the version record of the dataset at `vector_uri` lives."""
    return Path(vector_uri) / STORAGE_MARKER_NAME


def read_marker(vector_uri: str | os.PathLike[str]) -> StorageMarker | None:
    """The dataset's recorded shape; ``None`` for a dataset that predates one.

    A marker that exists but cannot be read is not "no marker": an unreadable
    record leaves the shape unknown, and guessing either way is the silent
    failure this gate exists to prevent.
    """
    path = marker_path(vector_uri)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StorageVersionError(f"{path} is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise StorageVersionError(f"{path} does not hold a version record")
    version = payload.get("vector_schema_version")
    dataset_id = payload.get("dataset_id")
    if not isinstance(version, int) or not isinstance(dataset_id, str) or not dataset_id:
        raise StorageVersionError(f"{path} is missing its vector_schema_version/dataset_id")
    written_at = payload.get("written_at")
    return StorageMarker(
        vector_schema_version=version,
        dataset_id=dataset_id,
        written_at=float(written_at) if isinstance(written_at, (int, float)) else 0.0,
    )


def write_marker(
    vector_uri: str | os.PathLike[str],
    *,
    vector_schema_version: int,
    dataset_id: str | None = None,
    clock: Callable[[], float] | None = None,
) -> StorageMarker:
    """Write the dataset's version record, replacing it atomically.

    The record goes to a temporary file first and is renamed into place: two
    writers of it (a create racing a migration) must never leave half a record.
    """
    now = (clock if clock is not None else time.time)()
    marker = StorageMarker(
        vector_schema_version=vector_schema_version,
        dataset_id=dataset_id if dataset_id else uuid.uuid4().hex,
        written_at=now,
    )
    path = marker_path(vector_uri)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "vector_schema_version": marker.vector_schema_version,
        "dataset_id": marker.dataset_id,
        "written_at": marker.written_at,
    }
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return marker


def stamp_dataset(
    vector_uri: str | os.PathLike[str], *, clock: Callable[[], float] | None = None
) -> StorageMarker:
    """Give a rebuilt dataset the identity of the shape it now has."""
    return write_marker(vector_uri, vector_schema_version=VECTOR_SCHEMA_SCORE_SPLIT, clock=clock)

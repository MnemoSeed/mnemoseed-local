"""The dataset's maintenance snapshot: what the compaction last saw and did.

Compaction is a physical-layout operation, so the numbers that say whether it is
due (fragments, version depth, live bytes, tombstones) are only readable by
walking the dataset's own metadata. That walk is expensive on a fragmented home
(184.9 ms at 1,661 fragments), and the request path cannot pay it: the snapshot
is measured by the maintenance path and cached as one atomic JSON beside the
dataset's version record, and every reader — ``/healthz``, the CLI — serves the
cache.

A cached snapshot is an observation, never a verdict: a field this machine has
never read is ``None``, and a cache that cannot be read is the same as one that
was never written. Nothing here decides whether a compaction may run.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from mnemoseed_local.util.atomic_file import write_text_atomically

__all__ = [
    "BLOCKED_DUE_MANUAL",
    "MAINTENANCE_STATE_NAME",
    "DeletionScopes",
    "MaintenanceMeasure",
    "MaintenanceResult",
    "MaintenanceState",
    "MaintenanceStatus",
    "MaintenanceSurface",
    "blocked_reason",
    "maintenance_path",
    "read_maintenance_state",
    "write_maintenance_state",
]

logger = logging.getLogger(__name__)

#: The snapshot sits beside the dataset's version record, inside the dataset
#: directory, so moving the dataset moves its maintenance record with it.
MAINTENANCE_STATE_NAME = "dataset.maintenance.json"

#: The reason a call left the dataset alone: the store was mid-write, the engine
#: offers no compaction, or the shape is past what the automatic path may spend.
BLOCKED_BUSY = "busy"
BLOCKED_NOT_SUPPORTED = "not_supported"
BLOCKED_DUE_MANUAL = "maintenance_due_manual"


class MaintenanceStatus(StrEnum):
    """How a maintenance call ended."""

    DONE = "done"
    BUSY = "busy"
    UNSUPPORTED = "unsupported"
    #: The automatic path measured the shape and left the rewrite to the verb.
    MANUAL = "manual"


@dataclass(frozen=True)
class DeletionScopes:
    """Rows in the dataset's deletion files, under the two scopes a record publishes.

    A deletion file is written against one fragment and outlives it: a
    compaction rewrites the fragment and leaves the file on disk until a prune
    removes the version that owned it. So the files describe more than the
    served dataset does, and a tombstone figure means nothing without the scope
    it counted. Each field is ``None`` when that scope could not be read.
    """

    #: Rows deleted in fragments the served version still serves a row from.
    served: int | None = None
    #: Rows in every deletion file the dataset directory holds.
    all_files: int | None = None


@dataclass(frozen=True)
class MaintenanceMeasure:
    """The numbers one measurement reads from the dataset."""

    live_fragments: int | None = None
    retained_versions: int | None = None
    live_bytes: int | None = None
    live_deleted_rows: int | None = None
    deleted_rows_all_files: int | None = None

    def observed(self) -> dict[str, int]:
        """The fields this measurement actually read, for merging into a cache."""
        return {name: value for name, value in asdict(self).items() if value is not None}


@dataclass(frozen=True)
class MaintenanceState:
    """The cached compaction snapshot: the dataset's shape and its last compact."""

    live_fragments: int | None = None
    retained_versions: int | None = None
    live_bytes: int | None = None
    #: Rows deleted in fragments the dataset still serves, and the rows in every
    #: deletion file the directory holds — the second is larger once anything has
    #: been compacted without pruning, so each figure carries its scope. Only the
    #: full measurement walks them, so a cheap tick leaves the last count in place
    #: and ``tombstones_at`` says when it was read.
    live_deleted_rows: int | None = None
    deleted_rows_all_files: int | None = None
    tombstones_at: float | None = None
    last_compact_at: float | None = None
    last_compact_s: float | None = None
    fragments_before: int | None = None
    fragments_after: int | None = None
    #: The last call that reclaimed the versions behind the latest one: the
    #: depth it found and the depth it left. A compaction alone leaves them as
    #: they were.
    versions_before: int | None = None
    versions_after: int | None = None
    reclaimed_versions: int | None = None
    pruned_at: float | None = None
    blocked_reason: str | None = None
    updated_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> MaintenanceState:
        """The snapshot a cache file holds; a field it cannot carry reads as unknown."""

        def count(name: str) -> int | None:
            value = _number(payload.get(name))
            return None if value is None else int(value)

        def at(name: str) -> float | None:
            return _number(payload.get(name))

        reason = payload.get("blocked_reason")
        return cls(
            live_fragments=count("live_fragments"),
            retained_versions=count("retained_versions"),
            live_bytes=count("live_bytes"),
            live_deleted_rows=count("live_deleted_rows"),
            deleted_rows_all_files=count("deleted_rows_all_files"),
            tombstones_at=at("tombstones_at"),
            last_compact_at=at("last_compact_at"),
            last_compact_s=at("last_compact_s"),
            fragments_before=count("fragments_before"),
            fragments_after=count("fragments_after"),
            versions_before=count("versions_before"),
            versions_after=count("versions_after"),
            reclaimed_versions=count("reclaimed_versions"),
            pruned_at=at("pruned_at"),
            blocked_reason=reason if isinstance(reason, str) else None,
            updated_at=at("updated_at"),
        )


@dataclass(frozen=True)
class MaintenanceResult:
    """What a maintenance call did, and the dataset as it left it.

    ``before`` and ``after`` are the two readings this call took itself. The
    cached ``state`` is a merge across calls — a field this call could not read
    keeps whatever the last one measured — so a log that pairs the two sides of
    a rewrite reads them from here, never from the snapshot.
    """

    status: MaintenanceStatus
    state: MaintenanceState
    before: MaintenanceMeasure | None = field(default=None)
    after: MaintenanceMeasure | None = field(default=None)
    #: False when the snapshot could not be written; the call still did its work.
    cached: bool = True


@runtime_checkable
class MaintenanceSurface(Protocol):
    """What a driver offers the maintenance paths, and nothing more.

    The loop calls all three, so a driver that offers only some of them is
    rejected where the loop is built instead of failing on every tick.
    """

    def measure_maintenance(self, *, shape_only: bool = False) -> MaintenanceMeasure: ...

    def note_maintenance(
        self, measure: MaintenanceMeasure, *, outcome: MaintenanceStatus | None = None
    ) -> MaintenanceState: ...

    def maintain(self, prune: bool = False, *, lock_timeout_s: float | None = None) -> MaintenanceResult: ...


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def maintenance_path(vector_uri: str | os.PathLike[str]) -> Path:
    """Where the maintenance snapshot of the dataset at `vector_uri` lives."""
    return Path(vector_uri) / MAINTENANCE_STATE_NAME


def blocked_reason(status: MaintenanceStatus) -> str | None:
    """What the snapshot records about a call that left the dataset alone.

    A call that compacted records nothing: the line describes the last call that
    could not, so the next successful one is what clears it.
    """
    if status is MaintenanceStatus.DONE:
        return None
    if status is MaintenanceStatus.UNSUPPORTED:
        return BLOCKED_NOT_SUPPORTED
    if status is MaintenanceStatus.MANUAL:
        return BLOCKED_DUE_MANUAL
    return BLOCKED_BUSY


def read_maintenance_state(vector_uri: str | os.PathLike[str]) -> MaintenanceState | None:
    """The cached snapshot, or ``None`` when nothing valid is cached.

    An unreadable cache is not an error to report upward: it is a measurement
    nobody can serve yet, and the next refresh replaces it. Refusing a health
    read over it would turn a diagnostic into an outage.
    """
    path = maintenance_path(vector_uri)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.debug("maintenance snapshot at %s is unreadable: %s", path, exc)
        return None
    if not isinstance(payload, dict):
        logger.debug("maintenance snapshot at %s does not hold a record", path)
        return None
    return MaintenanceState.from_dict(payload)


def write_maintenance_state(vector_uri: str | os.PathLike[str], state: MaintenanceState) -> MaintenanceState:
    """Replace the cached snapshot atomically; returns what was written."""
    write_text_atomically(maintenance_path(vector_uri), json.dumps(state.as_dict(), indent=2) + "\n")
    return state

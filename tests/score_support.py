"""Score-store seeding for tests that write a chunk with an explicit weight.

The score store is the single source a stamp read resolves its decay state
from, so a fixture that seeds a chunk with a specific ``decay_weight`` /
``last_reinforced`` must record that state too — otherwise the read resolves
the never-reinforced default instead of what the fixture wrote.

A dataset created by this release carries no score columns at all; the
pre-migration shape they lived on is buildable here, because the migration that
removes them is one-way and its suite has to start from the shape it removes.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa

from mnemoseed_local.schema.stamp import ChunkStamp
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import SparseVector
from mnemoseed_local.storage.score_store import ScoreStore, score_updates_for
from mnemoseed_local.storage.version_gate import STORAGE_MARKER_NAME

#: The five score columns every dataset carried until the migration rebuilt it,
#: with the type the pre-migration release wrote them as.
LEGACY_SCORE_COLUMNS: tuple[tuple[str, pa.DataType], ...] = (
    ("decay_weight", pa.float32()),
    ("last_reinforced", pa.float64()),
    ("hit_count", pa.int64()),
    ("last_hit_at", pa.float64()),
    ("reinforce_count", pa.int64()),
)


def seed_scores(scores: ScoreStore, stamps: Sequence[ChunkStamp]) -> None:
    """Record the score state each seeded chunk carries."""
    scores.apply(score_updates_for(stamps))


def seed_score(scores: ScoreStore, stamp: ChunkStamp) -> None:
    """One-chunk form of :func:`seed_scores`."""
    seed_scores(scores, [stamp])


def legacy_schema(driver: LanceDbEmbeddedStore) -> pa.Schema:
    """The row shape the pre-migration release created, from a live driver."""
    fields: list[Any] = list(driver._schema())
    fields.extend(pa.field(name, column_type) for name, column_type in LEGACY_SCORE_COLUMNS)
    return pa.schema(fields)


def legacy_row(
    driver: LanceDbEmbeddedStore,
    chunk: ChunkStamp,
    dense: Sequence[float],
    sparse: SparseVector | None = None,
) -> dict[str, Any]:
    """One row as the pre-migration release wrote it: scores on the row too."""
    row: dict[str, Any] = dict(driver._to_row(chunk, dense, sparse))
    baseline = chunk.last_reinforced if chunk.last_reinforced is not None else chunk.ingested_at
    row.update(
        {
            "decay_weight": float(chunk.decay_weight),
            "last_reinforced": float(baseline),
            "hit_count": 0,
            "last_hit_at": None,
            "reinforce_count": 0,
        }
    )
    return row


def make_legacy_dataset(driver: LanceDbEmbeddedStore) -> None:
    """Give a just-created dataset the shape the pre-migration release wrote.

    The five score columns come back as nullable fields on every row and the
    storage marker goes away: a dataset of that era has no record of its shape,
    which is exactly the state the driver has to recognise as legacy. The
    caller reopens the dataset afterwards; this driver's own view of the shape
    is the one it was built with.
    """
    for name, column_type in LEGACY_SCORE_COLUMNS:
        driver._add_nullable_column(name, column_type)
    (Path(driver.uri) / STORAGE_MARKER_NAME).unlink(missing_ok=True)

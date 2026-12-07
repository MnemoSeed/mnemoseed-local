"""The fragmented dataset fixture: the shape ingest leaves behind.

One commit per batch is one fragment, and a delete inside a batch leaves a
tombstone instead of dropping the fragment whole, so a home built here carries
both of the costs compaction removes. The size is a parameter because the
attended and automatic paths are exercised at different shapes.
"""

from __future__ import annotations

from pathlib import Path

import score_support

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter
from mnemoseed_local.storage.score_store import ScoreStore

DIM = 8
PROFILE = "alice"
QUERY = [1.0] + [0.0] * (DIM - 1)
#: The default fragmented fixture: one commit per batch makes one fragment.
BATCHES = 20
PER_BATCH = 10
ROWS = BATCHES * PER_BATCH
#: Every tenth chunk is deleted, so the deletion lands inside one fragment.
DELETED_EVERY = 10


def stamp(index: int) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=f"c{index:04d}",
        profile_id=PROFILE,
        text=f"body of chunk {index}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s1", source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=1.0,
    )


def dense(index: int) -> list[float]:
    vector = [0.0] * DIM
    vector[index % DIM] = 1.0
    return vector


def open_store(root: Path, clock: object = None) -> tuple[LanceDbEmbeddedStore, ScoreStore]:
    store = LanceDbEmbeddedStore(uri=root / "chunks.lance", dimensions=DIM, clock=clock)
    scores = ScoreStore(root / "scores.db")
    store.attach_scores(scores)
    return store, scores


def live_rows(
    *, batches: int = BATCHES, per_batch: int = PER_BATCH, deleted_every: int = DELETED_EVERY
) -> int:
    rows = batches * per_batch
    return rows - len(range(0, rows, deleted_every))


def fragment(
    root: Path,
    clock: object = None,
    *,
    batches: int = BATCHES,
    per_batch: int = PER_BATCH,
    deleted_every: int = DELETED_EVERY,
) -> tuple[LanceDbEmbeddedStore, ScoreStore]:
    """A home shaped like ingest leaves it: many fragments and tombstones."""
    store, scores = open_store(root, clock)
    rows = batches * per_batch
    stamps = [stamp(index) for index in range(rows)]
    for batch in range(batches):
        members = stamps[batch * per_batch : (batch + 1) * per_batch]
        store.upsert_chunks([(chunk, dense(int(chunk.chunk_id[1:])), None) for chunk in members])
    score_support.seed_scores(scores, stamps)
    for index in range(0, rows, deleted_every):
        store.delete_chunk(f"c{index:04d}")
    store.select_recall_path("split")
    return store, scores


def search(store: LanceDbEmbeddedStore, *, top_k: int = 20) -> list[tuple[str, float, str]]:
    hits = store.search(QUERY, None, ChunkFilter(profile_id=PROFILE), top_k)
    return [(hit.chunk.chunk_id, hit.similarity, hit.chunk.text) for hit in hits]


def ids(store: LanceDbEmbeddedStore) -> list[str]:
    return sorted(chunk.chunk_id for chunk in store.snapshot_read(ChunkFilter(profile_id=PROFILE)))


def rows(store: LanceDbEmbeddedStore) -> dict[str, str]:
    """Every stored chunk's text, keyed by id: the content the rows must keep."""
    return {chunk.chunk_id: chunk.text for chunk in store.snapshot_read(ChunkFilter(profile_id=PROFILE))}

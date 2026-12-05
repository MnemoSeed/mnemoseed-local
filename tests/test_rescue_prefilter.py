"""Route (b) rescue prefilter (design/09 §3.5): the pin-class flag on the row.

An additive pin-class flag in the vector-track metadata lets a read tell a
sub-floor explicit pin from a faded ordinary chunk without reading provenance
for every row. The band itself is a ranking rule and lives in ``DynamicRank``
(``test_read_path_split``); the storage scan carries no decay band at all, so
these tests pin the flag's write and the refusal a band in a storage filter now
gets.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mnemoseed_local.schema.stamp import (
    EXPLICIT_PIN_SOURCE,
    ChunkStamp,
    CognitiveTier,
    Cues,
    Provenance,
)
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.drivers.synthetic_embedder import SyntheticEmbedder
from mnemoseed_local.storage.ports import Capability, ChunkFilter, Page, StorageError
from mnemoseed_local.storage.score_store import ScoreStore

_DIM = 64
_PROFILE = "p1"


@pytest.fixture
def store(tmp_path: Path) -> LanceDbEmbeddedStore:
    driver = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    driver.attach_scores(ScoreStore(tmp_path / "scores.db"))
    return driver


def _stamp(chunk_id: str, text: str, *, source: str, decay: float) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=text,
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="user" if source == EXPLICIT_PIN_SOURCE else "capture",
            session_id=None if source == EXPLICIT_PIN_SOURCE else "s1",
            source=source,
            confidence=1.0,
        ),
        decay_weight=decay,
    )


def _seed(store: LanceDbEmbeddedStore, stamp: ChunkStamp) -> None:
    embedding = SyntheticEmbedder(dimension=_DIM).embed(stamp.text)
    store.upsert_chunk(stamp, embedding.dense, embedding.sparse)


def test_metadata_view_carries_the_pin_flag() -> None:
    """The documented flat metadata view exposes the additive flag so every
    driver can materialize it."""
    pin = _stamp("pin", "pin body", source=EXPLICIT_PIN_SOURCE, decay=1.0)
    plain = _stamp("plain", "plain body", source="capture.session", decay=1.0)

    assert pin.metadata_filter_view()["explicit_pin"] is True
    assert plain.metadata_filter_view()["explicit_pin"] is False


def test_the_row_carries_the_pin_class_the_flag_is_derived_from(store) -> None:
    """The stored flag is what a face row resolves; provenance is its source."""
    _seed(store, _stamp("pin", "AtlasDb keeps the export warm", source=EXPLICIT_PIN_SOURCE, decay=1.0))
    _seed(store, _stamp("plain", "AtlasDb fades like any capture", source="capture.session", decay=1.0))

    rows = {row["chunk_id"]: row for row in store._table.search().to_list()}

    assert rows["pin"]["explicit_pin"] is True
    assert rows["plain"]["explicit_pin"] is False


def test_a_decay_band_in_a_storage_filter_refuses(store) -> None:
    """The band is a ranking rule; silently widening the scan is not an option.

    The current weight lives in the score store, so a storage filter has no
    column to evaluate it against — an ignored floor would admit exactly the
    rows the caller excluded.
    """
    with pytest.raises(StorageError, match="decay band"):
        store.list_chunks(ChunkFilter(profile_id=_PROFILE, min_decay=0.4), Page(offset=0, limit=10))

    with pytest.raises(StorageError, match="decay band"):
        store.snapshot_read(ChunkFilter(profile_id=_PROFILE, min_decay=0.4, pin_min_decay=0.15))


def test_a_band_free_storage_filter_still_scans(store) -> None:
    """The same reader without a band is unaffected."""
    _seed(store, _stamp("plain", "AtlasDb fades like any capture", source="capture.session", decay=1.0))

    page = store.list_chunks(ChunkFilter(profile_id=_PROFILE, min_decay=0.0), Page(offset=0, limit=10))

    assert [chunk.chunk_id for chunk in page.items] == ["plain"]


def test_capability_surface_unchanged(store) -> None:
    assert Capability.VECTOR_METADATA_FILTER in store.capabilities()

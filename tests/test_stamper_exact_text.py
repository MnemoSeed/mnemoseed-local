"""Exact-text identity on the capture write path.

Identical assembled text under the same profile reinforces one chunk even when
its embeddings drift below the near-duplicate thresholds. Exact raw equality
only: profile scope, case, punctuation and whitespace stay distinct.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_stamper import ALICE, BOB, PROFILE, SESSION, _Clock, _scored

from mnemoseed_local.capture.pipeline import WritingPipeline
from mnemoseed_local.capture.stamper import StampWriter, WriteContext, WriteOutcomeKind
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter, EmbeddingResult, Page
from mnemoseed_local.storage.score_store import ScoreStore

_DIM = 8
_DRIFT_COSINE = 0.55


class _DriftingEmbedder:
    """Maps a repeated text to two vectors whose cosine is ``_DRIFT_COSINE``."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed(self, text: str) -> EmbeddingResult:
        self.calls.append(text)
        occurrence = self.calls.count(text) - 1
        if occurrence == 0:
            vector = [1.0, 0.0] + [0.0] * (_DIM - 2)
        else:
            angle = math.acos(_DRIFT_COSINE)
            vector = [math.cos(angle), math.sin(angle)] + [0.0] * (_DIM - 2)
        return EmbeddingResult(dense=tuple(vector), sparse=None)


class _DistinctEmbedder:
    """Maps every distinct raw text to its own orthogonal axis."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self._axes: dict[str, int] = {}

    def embed(self, text: str) -> EmbeddingResult:
        self.calls.append(text)
        axis = self._axes.setdefault(text, len(self._axes))
        vector = [0.0] * _DIM
        vector[axis % _DIM] = 1.0
        return EmbeddingResult(dense=tuple(vector), sparse=None)


@pytest.fixture
def real_stack(tmp_path: Path) -> Iterator[tuple[LanceDbEmbeddedStore, ScoreStore]]:
    scores = ScoreStore(tmp_path / "scores.db")
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    store.attach_scores(scores)
    try:
        yield store, scores
    finally:
        scores.close()


def test_identical_text_across_two_drains_reinforces_despite_vector_drift(
    real_stack: tuple[LanceDbEmbeddedStore, ScoreStore],
) -> None:
    store, scores = real_stack
    clock = _Clock()
    embedder = _DriftingEmbedder()
    writer = StampWriter(store, embedder=embedder, clock=clock, scores=scores)
    pipe = WritingPipeline(store, writer=writer, clock=clock)
    ctx_text = "以后都用 pnpm"

    pipe.submit_turn(_scored(ctx_text).turn)
    first = pipe.drain(SESSION)
    pipe.submit_turn(_scored(ctx_text).turn)
    second = pipe.drain(SESSION)

    assert [outcome.kind for outcome in first] == [WriteOutcomeKind.NEW_CHUNK]
    assert [outcome.kind for outcome in second] == [WriteOutcomeKind.REINFORCED]
    assert second[0].chunk_id == first[0].chunk_id
    assert embedder.calls == [f"user: {ctx_text}"]
    page = store.list_chunks(ChunkFilter(profile_id=PROFILE), Page(limit=10))
    assert page.total == 1
    assert [chunk.chunk_id for chunk in page.items] == [first[0].chunk_id]
    assert page.items[0].text == f"user: {ctx_text}"


def test_exact_text_lookup_is_profile_scoped(
    real_stack: tuple[LanceDbEmbeddedStore, ScoreStore],
) -> None:
    store, scores = real_stack
    writer = StampWriter(store, embedder=_DistinctEmbedder(), clock=_Clock(), scores=scores)
    alice_ctx = WriteContext(profile_id=ALICE)
    bob_ctx = WriteContext(profile_id=BOB)

    alice_first = writer.write(_scored("以后都用 pnpm", profile=ALICE), alice_ctx)
    alice_second = writer.write(_scored("以后都用 pnpm", profile=ALICE), alice_ctx)
    bob = writer.write(_scored("以后都用 pnpm", profile=BOB), bob_ctx)

    assert alice_first.kind is WriteOutcomeKind.NEW_CHUNK
    assert alice_second.kind is WriteOutcomeKind.REINFORCED
    assert alice_second.chunk_id == alice_first.chunk_id
    assert bob.kind is WriteOutcomeKind.NEW_CHUNK
    assert bob.chunk_id != alice_first.chunk_id
    bob_rows = store.list_chunks(ChunkFilter(profile_id=BOB), Page(limit=10))
    assert [chunk.chunk_id for chunk in bob_rows.items] == [bob.chunk_id]
    alice_rows = store.list_chunks(ChunkFilter(profile_id=ALICE), Page(limit=10))
    assert [chunk.chunk_id for chunk in alice_rows.items] == [alice_first.chunk_id]


def test_case_punctuation_and_whitespace_variants_write_new_chunks(
    real_stack: tuple[LanceDbEmbeddedStore, ScoreStore],
) -> None:
    store, scores = real_stack
    writer = StampWriter(store, embedder=_DistinctEmbedder(), clock=_Clock(), scores=scores)
    ctx = WriteContext(profile_id=PROFILE)
    texts = [
        "Hello, 世界!",
        "hello, 世界!",
        "Hello 世界",
        "Hello,  世界!",
        " Hello, 世界! ",
    ]

    outcomes = [writer.write(_scored(text), ctx) for text in texts]

    assert [outcome.kind for outcome in outcomes] == [WriteOutcomeKind.NEW_CHUNK] * len(texts)
    assert len({outcome.chunk_id for outcome in outcomes}) == len(texts)
    page = store.list_chunks(ChunkFilter(profile_id=PROFILE), Page(limit=20))
    assert page.total == len(texts)


def test_write_many_identical_items_still_collapse_to_one_row(
    real_stack: tuple[LanceDbEmbeddedStore, ScoreStore],
) -> None:
    store, scores = real_stack
    writer = StampWriter(store, embedder=_DistinctEmbedder(), clock=_Clock(), scores=scores)
    ctx = WriteContext(profile_id=PROFILE)
    items = [(_scored("以后都用 pnpm"), ctx), (_scored("以后都用 pnpm"), ctx)]

    outcomes = writer.write_many(items)

    assert [outcome.kind for outcome in outcomes] == [WriteOutcomeKind.NEW_CHUNK]
    assert store.list_chunks(ChunkFilter(profile_id=PROFILE), Page(limit=10)).total == 1

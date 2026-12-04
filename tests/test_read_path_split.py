"""The split recall read path: six ordered steps, byte-comparable to legacy.

The order is the contract (storage kernel v2 §3.3, v3 R2): static admission on
the vector table, exact cosine over that id set, a left join of the current
scores, the dynamic gate over the FULL admission set, a DENSE truncation to the
candidate window, then sparse fusion inside that window and a top-k slice.

Each test below pins one of those steps through the public ``search`` surface,
and the parity tests pin that the two paths agree on the same corpus.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from score_support import seed_scores

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter, SparseVector, StaticAdmission
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate

_DIM = 16
_PROFILE = "alice"
_QUERY = [1.0] + [0.0] * (_DIM - 1)


def _vector(cosine: float) -> list[float]:
    """A unit vector whose cosine to the query is exactly `cosine`."""
    rest = math.sqrt(max(0.0, 1.0 - cosine * cosine))
    return [cosine, rest] + [0.0] * (_DIM - 2)


def _stamp(
    chunk_id: str,
    *,
    decay: float = 1.0,
    source: str = "capture.session",
    session_id: str | None = "s1",
    ingested_at: float = 1.0,
) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture",
            session_id=session_id,
            source=source,
            confidence=1.0,
        ),
        decay_weight=decay,
        ingested_at=ingested_at,
    )


class _Stack:
    """One store plus its score rows, with both read paths reachable."""

    def __init__(self, path: Path) -> None:
        self.store = LanceDbEmbeddedStore(uri=path, dimensions=_DIM)
        self.scores = ScoreStore(path.parent / "scores.db")

    def write(self, chunk_id: str, cosine: float, *, decay: float = 1.0, **kwargs: Any) -> None:
        stamp = _stamp(chunk_id, decay=decay, **kwargs)
        self.store.upsert_chunk(stamp, _vector(cosine), None)
        seed_scores(self.scores, [stamp])

    def select(self, path: str) -> None:
        self.store.attach_scores(self.scores)
        if path == "split":
            # The split path refuses a store whose score seed is unfinished.
            self.scores.seed(self.store)
        self.store.select_recall_path(path)

    def search(
        self,
        *,
        min_decay: float = 0.0,
        pin_min_decay: float | None = None,
        top_k: int = 5,
        sparse: SparseVector | None = None,
    ) -> list[Any]:
        return self.store.search(
            _QUERY,
            sparse,
            ChunkFilter(
                profile_id=_PROFILE,
                min_decay=min_decay,
                pin_min_decay=pin_min_decay,
                consolidated=False,
            ),
            top_k,
        )


@pytest.fixture
def stack(tmp_path: Path) -> _Stack:
    return _Stack(tmp_path / "chunks.lance")


def _ids(hits: list[Any]) -> list[str]:
    return [hit.chunk.chunk_id for hit in hits]


# --------------------------------------------------------------- parity


def test_the_two_paths_agree_on_the_same_corpus(stack: _Stack) -> None:
    for index in range(30):
        stack.write(f"c{index:02d}", 0.9 - index * 0.02)
    stack.select("legacy")
    legacy = stack.search()
    stack.select("split")
    split = stack.search()

    assert _ids(split) == _ids(legacy)
    assert [round(hit.similarity, 6) for hit in split] == [round(hit.similarity, 6) for hit in legacy]


def test_the_two_paths_agree_with_a_floor_and_a_pin_band(stack: _Stack) -> None:
    from mnemoseed_local.schema.stamp import EXPLICIT_PIN_SOURCE

    for index in range(10):
        stack.write(f"hot{index}", 0.8 - index * 0.01)
    for index in range(10):
        stack.write(f"cold{index}", 0.9 - index * 0.01, decay=0.2)
    for index in range(3):
        stack.write(
            f"pin{index}",
            0.85 - index * 0.01,
            decay=0.2,
            source=EXPLICIT_PIN_SOURCE,
            session_id=None,
        )
    stack.select("legacy")
    legacy = stack.search(min_decay=0.5, pin_min_decay=0.15, top_k=10)
    stack.select("split")
    split = stack.search(min_decay=0.5, pin_min_decay=0.15, top_k=10)

    assert _ids(split) == _ids(legacy)
    served = set(_ids(split))
    assert len(served) == 10
    assert not any(chunk_id.startswith("cold") for chunk_id in served)
    assert {"pin0", "pin1", "pin2"} <= served


# ------------------------------------------- the gate precedes truncation


def test_the_gate_applies_to_the_full_admission_set_before_truncation(stack: _Stack) -> None:
    """Sub-floor rows must never consume the candidate window.

    Eighty near-identical sub-floor rows outrank the three admitted rows on
    dense similarity, and the candidate window for ``top_k=3`` holds 53 rows, so
    an implementation that truncates first and gates after returns nothing.
    """
    for index in range(80):
        stack.write(f"faded{index:02d}", 0.99 - index * 0.001, decay=0.1)
    for index in range(3):
        stack.write(f"warm{index}", 0.5 - index * 0.01, decay=0.9)

    stack.select("split")
    hits = stack.search(min_decay=0.4, top_k=3)

    assert _ids(hits) == ["warm0", "warm1", "warm2"]


def test_a_rescued_pin_enters_through_the_band_and_a_plain_row_does_not(stack: _Stack) -> None:
    from mnemoseed_local.schema.stamp import EXPLICIT_PIN_SOURCE

    stack.write("plain", 0.9, decay=0.2)
    stack.write("pin", 0.8, decay=0.2, source=EXPLICIT_PIN_SOURCE, session_id=None)
    stack.write("warm", 0.1, decay=0.9)

    stack.select("split")
    hits = stack.search(min_decay=0.5, pin_min_decay=0.15, top_k=5)

    assert _ids(hits) == ["pin", "warm"]


# ------------------------------------------------- truncation is by dense


def test_truncation_uses_dense_similarity_not_the_fused_score(stack: _Stack) -> None:
    """A sparse-heavy row outside the dense window never enters the result.

    Thirty rows carry a perfect sparse match (the fused score would lift them
    above every dense-strong row) while ranking below the candidate window on
    dense similarity. Truncating by the fused score instead of by dense would
    surface them; the legacy window cannot.
    """
    query_sparse = SparseVector(indices=(7,), values=(1.0,))
    for index in range(70):
        stamp = _stamp(f"dense{index:02d}")
        stack.store.upsert_chunk(stamp, _vector(0.45 - index * 0.003), SparseVector((9,), (1.0,)))
        seed_scores(stack.scores, [stamp])
    for index in range(30):
        stamp = _stamp(f"sparse{index:02d}")
        stack.store.upsert_chunk(stamp, _vector(0.05), SparseVector((7,), (1.0,)))
        seed_scores(stack.scores, [stamp])

    stack.select("legacy")
    legacy = stack.search(top_k=5, sparse=query_sparse)
    stack.select("split")
    split = stack.search(top_k=5, sparse=query_sparse)

    assert _ids(split) == _ids(legacy)
    assert not any(chunk_id.startswith("sparse") for chunk_id in _ids(split))


# ------------------------------------------------------- the score join


class _RecordingScores:
    """Counts how many score reads one search issues."""

    def __init__(self, inner: ScoreStore) -> None:
        self.inner = inner
        self.reads: list[int] = []

    def get_many(self, chunk_ids: Any) -> Any:
        ids = list(chunk_ids)
        self.reads.append(len(ids))
        return self.inner.get_many(ids)

    def delete_scores(self, chunk_ids: Any) -> None:
        self.inner.delete_scores(list(chunk_ids))

    @property
    def seed_state(self) -> str | None:
        return self.inner.seed_state


def test_the_score_join_is_one_batched_read_not_one_per_row(stack: _Stack) -> None:
    for index in range(40):
        stack.write(f"c{index:02d}", 0.9 - index * 0.01)
    recorder = _RecordingScores(stack.scores)
    stack.store.attach_scores(recorder)
    stack.scores.seed(stack.store)
    stack.store.select_recall_path("split")

    stack.search(top_k=5)

    assert recorder.reads == [40]


def test_a_missing_score_row_resolves_the_default_instead_of_dropping_the_row(stack: _Stack) -> None:
    """A row with no score row keeps its decay-curve default (never a silent drop)."""
    stack.write("scored", 0.4)
    stack.store.upsert_chunk(_stamp("unscored", ingested_at=0.0), _vector(0.9), None)
    stack.select("split")

    hits = stack.search(min_decay=0.0, top_k=5)

    assert _ids(hits)[0] == "unscored"


def test_the_score_join_reads_the_current_weight_not_the_vector_column(stack: _Stack) -> None:
    """A reinforced row must clear a floor its frozen vector column does not."""
    stack.write("stale", 0.9, decay=0.1)
    stack.scores.apply([ScoreUpdate(chunk_id="stale", decay_weight=0.9, last_reinforced=1.0)])
    stack.select("split")

    hits = stack.search(min_decay=0.4, top_k=5)

    assert _ids(hits) == ["stale"]


def test_the_candidate_window_is_wider_than_the_served_top_k(stack: _Stack) -> None:
    """A row that dense-ranks outside top_k can still be served through fusion.

    ``candidate_k = max(top_k*4, top_k+50)`` is what allows the sparse leg to
    lift a row the dense order alone would have cut. Collapsing the window to
    ``top_k`` in either path drops it, so this pins the constant on both.
    """
    query_sparse = SparseVector(indices=(7,), values=(1.0,))
    for index in range(60):
        stamp = _stamp(f"dense{index:02d}")
        stack.store.upsert_chunk(stamp, _vector(0.9 - index * 0.01), SparseVector((9,), (1.0,)))
        seed_scores(stack.scores, [stamp])
    # Dense rank 41 of 61: inside the 55-row candidate window, outside top_k,
    # and its perfect sparse match makes it the best fused row.
    stamp = _stamp("lifted")
    stack.store.upsert_chunk(stamp, _vector(0.5), query_sparse)
    seed_scores(stack.scores, [stamp])

    stack.select("legacy")
    legacy = stack.search(top_k=5, sparse=query_sparse)
    stack.select("split")
    split = stack.search(top_k=5, sparse=query_sparse)

    assert "lifted" in _ids(split)
    assert _ids(split) == _ids(legacy)


def test_the_admission_scan_pages_in_a_deterministic_order(stack: _Stack, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A page boundary has no "next page" without an order.

    Rows are inserted newest-id-last-ish (descending), and the page size is
    forced small, so an unordered scan pages by insertion order: the ids come
    back unsorted and a boundary could then skip or repeat a row.
    """
    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module

    for index in reversed(range(30)):
        stack.write(f"c{index:02d}", 0.5)
    monkeypatch.setattr(driver_module, "_SCAN_PAGE", 7)

    ids = stack.store._admitted_ids(StaticAdmission(profile_id=_PROFILE))  # noqa: SLF001

    assert len(ids) == 30
    assert ids == sorted(ids)


def test_equal_fused_scores_order_by_chunk_id_on_both_paths(stack: _Stack) -> None:
    """The tie-break is what makes the order reproducible across engines.

    Two rows with the same vector and the same (absent) sparse leg score
    identically; inserted newest-id-last, so any order that follows insertion
    returns them the other way round.
    """
    for chunk_id in ("tie-b", "tie-a"):
        stack.store.upsert_chunk(_stamp(chunk_id), _vector(0.5), None)
        seed_scores(stack.scores, [_stamp(chunk_id)])

    for path in ("legacy", "split"):
        stack.select(path)
        hits = stack.search(top_k=2)
        assert _ids(hits) == ["tie-a", "tie-b"], f"{path} did not tie-break by chunk id"
        assert hits[0].similarity == hits[1].similarity

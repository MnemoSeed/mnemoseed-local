"""Pre-truncation content dedup in the vector read path.

Step 5 of ``_split_search`` collapses content-identical copies (by normalized
text hash) before the dense truncation, so a duplicate never consumes a
candidate-window slot. The lookahead scan is bounded and reports exhaustion, the
text it needs comes from a text-only projection, and a dedup failure falls back
to the previous dense window instead of changing the answer silently.
"""

from __future__ import annotations

import math
import statistics
import time
from pathlib import Path
from typing import Any

import pytest
from score_support import seed_scores

from mnemoseed_local.retrieve import textnorm
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter, SparseVector
from mnemoseed_local.storage.score_store import ScoreStore
from mnemoseed_local.util.process_memory import process_commit_mb

_DIM = 16
_PROFILE = "alice"
_QUERY = [1.0] + [0.0] * (_DIM - 1)

#: Fixture bounds for the search latency and RSS probe.
_PERF_ROWS = 1200
_PERF_READS = 15
_PERF_LATENCY_BUDGET_MS = 200.0
_PERF_RSS_BUDGET_MB = 128.0


def _vector(cosine: float) -> list[float]:
    """A unit vector whose cosine to the query is exactly `cosine`."""
    rest = math.sqrt(max(0.0, 1.0 - cosine * cosine))
    return [cosine, rest] + [0.0] * (_DIM - 2)


def _stamp(chunk_id: str, *, text: str | None = None, decay: float = 1.0) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=text if text is not None else f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture",
            session_id="s1",
            source="capture.session",
            confidence=1.0,
        ),
        decay_weight=decay,
        ingested_at=1.0,
    )


class _Stack:
    """One store plus its score rows, read through the exact scan."""

    def __init__(self, path: Path) -> None:
        self.store = LanceDbEmbeddedStore(uri=path, dimensions=_DIM)
        self.scores = ScoreStore(path.parent / "scores.db")

    def write(
        self,
        chunk_id: str,
        cosine: float,
        *,
        text: str | None = None,
        sparse: SparseVector | None = None,
        decay: float = 1.0,
    ) -> None:
        stamp = _stamp(chunk_id, text=text, decay=decay)
        self.store.upsert_chunk(stamp, _vector(cosine), sparse)
        seed_scores(self.scores, [stamp])

    def write_many(self, entries: list[tuple[str, float, str, SparseVector | None]]) -> None:
        stamps: list[ChunkStamp] = []
        rows: list[tuple[ChunkStamp, list[float], SparseVector | None]] = []
        for chunk_id, cosine, text, sparse in entries:
            stamp = _stamp(chunk_id, text=text)
            stamps.append(stamp)
            rows.append((stamp, _vector(cosine), sparse))
        self.store.upsert_chunks(rows)
        seed_scores(self.scores, stamps)

    def select(self) -> None:
        self.store.attach_scores(self.scores)
        self.store.select_recall_path("split")

    def search(self, *, top_k: int = 5, sparse: SparseVector | None = None) -> list[Any]:
        return self.store.search(
            _QUERY,
            sparse,
            ChunkFilter(profile_id=_PROFILE, consolidated=False),
            top_k,
        )


@pytest.fixture
def stack(tmp_path: Path) -> _Stack:
    return _Stack(tmp_path / "chunks.lance")


def _ids(hits: list[Any]) -> list[str]:
    return [hit.chunk.chunk_id for hit in hits]


# ------------------------------------------------------- the window is kept


def test_duplicates_do_not_crowd_the_candidate_window(stack: _Stack) -> None:
    """Sixty content copies outrank the three unique rows; dedup lets them in."""
    for index in range(60):
        stack.write(f"dup{index:02d}", 0.9 - index * 0.001, text="same body")
    for index in range(3):
        stack.write(f"u{index}", 0.7 - index * 0.01, text=f"unique body {index}")
    stack.select()

    before = driver_module.dedup_collapsed()
    hits = stack.search(top_k=5)

    assert _ids(hits) == ["dup00", "u0", "u1", "u2"]
    assert driver_module.dedup_collapsed() == before + 59


def test_the_best_ranked_copy_is_the_representative(stack: _Stack) -> None:
    """Normalized-equal texts collapse onto the dense-best row, not the byte first."""
    stack.write("best", 0.9, text="Alpha, beta!")
    stack.write("worst", 0.4, text="  alpha beta ")
    stack.select()

    hits = stack.search(top_k=2)

    assert _ids(hits) == ["best"]


def test_tied_copies_keep_the_smaller_chunk_id(stack: _Stack) -> None:
    """Equal similarity resolves by chunk id, so the representative is deterministic."""
    stack.write("tie-b", 0.5, text="same text")
    stack.write("tie-a", 0.5, text="same text")
    stack.select()

    first = stack.search(top_k=2)
    second = stack.search(top_k=2)

    assert _ids(first) == ["tie-a"]
    assert _ids(second) == ["tie-a"]


# ---------------------------------------------------------- bounded lookahead


def test_lookahead_cap_truncates_the_scan_and_reports_exhaustion(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window that only duplicates can fill stops at the cap and says so.

    ``top_k=1`` gives a 51-row window and a 256-row cap. Two hundred fifty-six
    copies sit ahead of one sparse-lifted unique row; the capped scan never
    reaches it, and the exhaustion counter names the truncation.
    """
    entries: list[tuple[str, float, str, SparseVector | None]] = [
        (f"dup{index:03d}", 0.5, "same body", None) for index in range(256)
    ]
    lifted_sparse = SparseVector((7,), (1.0,))
    entries.append(("lifted", 0.2, "unique body", lifted_sparse))
    stack.write_many(entries)
    stack.select()
    query_sparse = SparseVector((7,), (1.0,))

    before_exhausted = driver_module.dedup_lookahead_exhausted()
    before_collapsed = driver_module.dedup_collapsed()
    capped = stack.search(top_k=1, sparse=query_sparse)

    assert _ids(capped) == ["dup000"]
    assert driver_module.dedup_lookahead_exhausted() == before_exhausted + 1
    assert driver_module.dedup_collapsed() == before_collapsed + 255

    monkeypatch.setattr(driver_module, "_DEDUP_LOOKAHEAD_FLOOR", 2048)
    before_exhausted = driver_module.dedup_lookahead_exhausted()
    widened = stack.search(top_k=1, sparse=query_sparse)

    assert _ids(widened) == ["lifted"]
    assert driver_module.dedup_lookahead_exhausted() == before_exhausted


def test_a_window_filled_before_the_cap_is_not_reported_as_exhausted(stack: _Stack) -> None:
    stack.write("a", 0.9, text="first")
    stack.write("b", 0.8, text="second")
    stack.select()

    before = driver_module.dedup_lookahead_exhausted()
    hits = stack.search(top_k=1)

    assert _ids(hits) == ["a"]
    assert driver_module.dedup_lookahead_exhausted() == before


def test_lookahead_exhaustion_warns_once_but_counts_every_read(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(driver_module, "_dedup_exhausted_warned", False)
    entries: list[tuple[str, float, str, SparseVector | None]] = [
        (f"d{index:03d}", 0.5, "same body", None) for index in range(256)
    ]
    stack.write_many(entries)
    stack.select()
    before = driver_module.dedup_lookahead_exhausted()

    with caplog.at_level("WARNING", logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        first = stack.search(top_k=1)
        second = stack.search(top_k=1)

    assert _ids(first) == _ids(second) == ["d000"]
    assert driver_module.dedup_lookahead_exhausted() == before + 2
    warnings = [record for record in caplog.records if "content dedup lookahead exhausted" in record.message]
    assert len(warnings) == 1


# ------------------------------------------------------------ text projection


class _QuerySpy:
    """Records each table query's projection columns, filter and row keys."""

    def __init__(
        self,
        inner: Any,
        calls: list[dict[str, Any]],
        columns: list[str] | None = None,
        where: str | None = None,
    ) -> None:
        self._inner = inner
        self._calls = calls
        self._columns = columns
        self._where = where

    def select(self, columns: Any) -> _QuerySpy:
        selected = [str(name) for name in columns]
        return _QuerySpy(self._inner.select(selected), self._calls, selected, self._where)

    def where(self, clause: str) -> _QuerySpy:
        return _QuerySpy(self._inner.where(clause), self._calls, self._columns, clause)

    def limit(self, value: int) -> _QuerySpy:
        return _QuerySpy(self._inner.limit(value), self._calls, self._columns, self._where)

    def to_list(self) -> list[dict[str, Any]]:
        rows = self._inner.to_list()
        keys = tuple(rows[0].keys()) if rows else ()
        self._calls.append({"columns": self._columns, "where": self._where, "keys": keys})
        return rows

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _TableSpy:
    """Forwards the table surface, returning a recording query from ``search``."""

    def __init__(self, inner: Any, calls: list[dict[str, Any]]) -> None:
        self._inner = inner
        self._calls = calls

    def search(self, *args: Any, **kwargs: Any) -> _QuerySpy:
        return _QuerySpy(self._inner.search(*args, **kwargs), self._calls)

    def take_row_ids(self, row_ids: list[int]) -> _QuerySpy:
        return _QuerySpy(self._inner.take_row_ids(row_ids), self._calls)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_dedup_reads_a_text_only_projection_and_hydrates_only_the_window(stack: _Stack) -> None:
    for index in range(60):
        stack.write(f"d{index:02d}", 0.9 - index * 0.001, text="same body")
    for index in range(3):
        stack.write(f"u{index}", 0.7 - index * 0.01, text=f"unique body {index}")
    stack.select()
    calls: list[dict[str, Any]] = []
    stack.store._table = _TableSpy(stack.store._table, calls)

    hits = stack.search(top_k=5)

    assert _ids(hits) == ["d00", "u0", "u1", "u2"]
    projection = [call for call in calls if call["columns"] == ["chunk_id", "text"]]
    full = [call for call in calls if call["columns"] is None]
    assert projection, "the dedup lookahead needs a text projection"
    assert all(call["keys"] == ("chunk_id", "text") for call in projection)
    assert all("vector_dense" not in (call["columns"] or []) for call in calls)
    assert len(full) == 1
    assert "d00" in full[0]["where"] and "u0" in full[0]["where"]
    assert "d01" not in full[0]["where"]


def test_the_row_address_cache_follows_a_rewritten_chunk(stack: _Stack) -> None:
    stack.write("a", 0.9, text="same body")
    stack.write("b", 0.8, text="same body")
    stack.select()
    assert _ids(stack.search(top_k=2)) == ["a"]

    stack.write("a", 0.9, text="different body")
    hits = stack.search(top_k=2)

    assert _ids(hits) == ["a", "b"]


# ------------------------------------------------------------- band vs scan


def test_band_and_projection_scan_agree_on_duplicate_content(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(40):
        stack.write(f"dup{index:02d}", 0.9 - index * 0.001, text="same body")
    for index in range(3):
        stack.write(f"u{index}", 0.7 - index * 0.01, text=f"unique body {index}")
    stack.select()

    banded = stack.search(top_k=5)
    monkeypatch.setattr(LanceDbEmbeddedStore, "_band_covers", lambda self, admission: False)
    scanned = stack.search(top_k=5)

    assert [(hit.chunk.chunk_id, hit.similarity) for hit in banded] == [
        (hit.chunk.chunk_id, hit.similarity) for hit in scanned
    ]
    assert banded == scanned


# ----------------------------------------------------------------- failures


def _duplicate_fixture(stack: _Stack) -> None:
    for index in range(60):
        stack.write(f"dup{index:02d}", 0.9 - index * 0.001, text="same body")
    for index in range(3):
        stack.write(f"u{index}", 0.5 - index * 0.01, text=f"unique body {index}")
    stack.select()


def test_a_projection_failure_falls_open_to_the_dense_window(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _duplicate_fixture(stack)

    def failing(*args: Any, **kwargs: Any) -> dict[str, str]:
        raise RuntimeError("simulated projection failure")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_text_projection", failing)
    before = driver_module.dedup_failures()

    with caplog.at_level("ERROR", logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        hits = stack.search(top_k=5)

    assert _ids(hits) == ["dup00", "dup01", "dup02", "dup03", "dup04"]
    assert driver_module.dedup_failures() == before + 1
    assert any("content dedup failed" in record.message for record in caplog.records)


def test_a_late_hash_failure_discards_partial_dedup_state(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    _duplicate_fixture(stack)
    real = textnorm.text_sha256
    calls = {"count": 0}

    def failing(text: str) -> str:
        calls["count"] += 1
        if calls["count"] > 1:
            raise RuntimeError("simulated late hash failure")
        return real(text)

    monkeypatch.setattr(textnorm, "text_sha256", failing)
    before = driver_module.dedup_failures()

    hits = stack.search(top_k=5)

    assert calls["count"] == 2
    assert _ids(hits) == ["dup00", "dup01", "dup02", "dup03", "dup04"]
    assert driver_module.dedup_failures() == before + 1


def test_a_hash_failure_falls_open_to_the_dense_window(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    _duplicate_fixture(stack)

    def failing(text: str) -> str:
        raise RuntimeError("simulated hash failure")

    monkeypatch.setattr(textnorm, "text_sha256", failing)
    before = driver_module.dedup_failures()

    hits = stack.search(top_k=5)

    assert _ids(hits) == ["dup00", "dup01", "dup02", "dup03", "dup04"]
    assert driver_module.dedup_failures() == before + 1


# ------------------------------------------------------------------- schema


def test_the_chunks_schema_carries_no_dedup_column(stack: _Stack) -> None:
    stack.write("a", 0.9, text="first")
    stack.select()
    stack.search(top_k=1)

    assert stack.store._table.schema.names == [
        field.name for field in LanceDbEmbeddedStore.chunk_schema(_DIM)
    ]


# -------------------------------------------------------------- performance


def test_dedup_search_stays_within_the_fixture_latency_and_rss_budget(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(_PERF_ROWS):
        group = index % 5
        entries.append((f"p{index:04d}", 0.9 - (index % 200) * 0.001, f"shared content {group}", None))
    stack.write_many(entries)
    stack.select()
    stack.search(top_k=8)  # warm the face and the plan

    rss_before = process_commit_mb()
    timings: list[float] = []
    for _ in range(_PERF_READS):
        started = time.perf_counter()
        hits = stack.search(top_k=8)
        timings.append((time.perf_counter() - started) * 1000.0)
    rss_after = process_commit_mb()

    assert _ids(hits) == [f"p{group:04d}" for group in range(5)]
    p50 = statistics.median(timings)
    assert p50 <= _PERF_LATENCY_BUDGET_MS
    if rss_before is not None and rss_after is not None:
        assert rss_after - rss_before <= _PERF_RSS_BUDGET_MB

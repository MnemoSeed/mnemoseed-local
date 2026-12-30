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
    """Normalized-equal texts collapse onto the dense-best row, not the id-first or byte-first."""
    stack.write("z-best", 0.9, text="Alpha, beta!")
    stack.write("a-worst", 0.4, text="  alpha beta ")
    stack.select()

    hits = stack.search(top_k=2)

    assert _ids(hits) == ["z-best"]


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


def test_the_sparse_arm_recovers_the_lifted_row_past_the_dense_lookahead_cap(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lexical match survives dense duplicate crowding and the lookahead cap.

    ``top_k=1`` gives a 51-row dense window and a 256-row lookahead cap. Two
    hundred fifty-six copies sit ahead of one sparse-lifted unique row; the
    dense walk cannot reach it and names its exhaustion, while the sparse arm's
    own ranking puts the lexical row first and serves it.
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
    hits = stack.search(top_k=1, sparse=query_sparse)

    assert _ids(hits) == ["lifted"]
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


def test_exactly_cap_rows_is_not_a_truncated_walk(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = [
        (f"d{index:03d}", 0.5, "same body", None) for index in range(256)
    ]
    stack.write_many(entries)
    stack.select()
    before = driver_module.dedup_lookahead_exhausted()

    hits = stack.search(top_k=1)

    assert _ids(hits) == ["d000"]
    assert driver_module.dedup_lookahead_exhausted() == before


def test_lookahead_exhaustion_warns_once_but_counts_every_read(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(driver_module, "_dedup_exhausted_warned", False)
    entries: list[tuple[str, float, str, SparseVector | None]] = [
        (f"d{index:03d}", 0.5, "same body", None) for index in range(257)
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


def test_the_candidate_window_boundary_is_crossed_by_the_sparse_union(
    stack: _Stack,
) -> None:
    """The dense window keeps its boundary, and the sparse arm unions past it.

    Fifty-two unique dense rows fill the ``top_k=2`` window ahead of two
    sparse-matched rows. The lexical arm brings both lifted rows into the union
    before fusion, so both are served; dense-only still cuts the second one.
    """
    query_sparse = SparseVector((7,), (1.0,))
    disjoint = SparseVector((9,), (1.0,))
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(54):
        entries.append((f"r{index:02d}", 0.9 - index * 0.002, f"unique body {index}", disjoint))
    entries[51] = ("lifted-inside", entries[51][1], "lifted inside", query_sparse)
    entries[52] = ("lifted-outside", entries[52][1], "lifted outside", query_sparse)
    stack.write_many(entries)
    stack.select()

    hits = stack.search(top_k=2, sparse=query_sparse)
    dense_only = stack.search(top_k=2, sparse=None)

    assert _ids(hits) == ["lifted-inside", "lifted-outside"]
    assert _ids(dense_only) == ["r00", "r01"]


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
        return _QuerySpy(
            self._inner.take_row_ids(row_ids),
            self._calls,
            where=f"take_row_ids:{len(row_ids)}",
        )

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
    stack.write("a", 0.9, text="first body")
    stack.write("b", 0.8, text="target body")
    stack.select()
    assert _ids(stack.search(top_k=2)) == ["a", "b"]

    before = driver_module.dedup_collapsed()
    before_shortfalls = driver_module.dedup_shortfalls()
    stack.write("a", 0.9, text="target body")
    hits = stack.search(top_k=2)

    assert _ids(hits) == ["a"]
    assert driver_module.dedup_collapsed() == before + 1
    assert driver_module.dedup_shortfalls() == before_shortfalls


def test_a_projection_shortfall_is_counted_logged_and_keeps_the_row_unique(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(driver_module, "_dedup_shortfall_warned", False)
    stack.write("d0", 0.9, text="same body")
    stack.write("d1", 0.8, text="same body")
    stack.write("u0", 0.7, text="unique body")
    stack.select()
    stack.search(top_k=2)

    real = LanceDbEmbeddedStore._row_ids

    def stale(self: LanceDbEmbeddedStore) -> dict[str, int]:
        mapping = dict(real(self))
        mapping["d1"] = mapping["d0"]
        return mapping

    monkeypatch.setattr(LanceDbEmbeddedStore, "_row_ids", stale)
    before = driver_module.dedup_shortfalls()

    with caplog.at_level("WARNING", logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        hits = stack.search(top_k=2)

    assert _ids(hits) == ["d0", "d1"]
    assert driver_module.dedup_shortfalls() == before + 1
    assert any("projection missed 1 of 3 rows" in record.message for record in caplog.records)


def test_a_projection_shortfall_warns_once_and_logs_later_reads_at_debug(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(driver_module, "_dedup_shortfall_warned", False)
    stack.write("d0", 0.9, text="same body")
    stack.write("d1", 0.8, text="same body")
    stack.write("u0", 0.7, text="unique body")
    stack.select()
    stack.search(top_k=2)

    real = LanceDbEmbeddedStore._row_ids

    def stale(self: LanceDbEmbeddedStore) -> dict[str, int]:
        mapping = dict(real(self))
        mapping["d1"] = mapping["d0"]
        return mapping

    monkeypatch.setattr(LanceDbEmbeddedStore, "_row_ids", stale)
    before = driver_module.dedup_shortfalls()

    with caplog.at_level("DEBUG", logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        first = stack.search(top_k=2)
        second = stack.search(top_k=2)

    assert _ids(first) == _ids(second) == ["d0", "d1"]
    assert driver_module.dedup_shortfalls() == before + 2
    missed = [record for record in caplog.records if "content dedup projection missed" in record.message]
    warnings = [record for record in missed if record.levelname == "WARNING"]
    debugs = [record for record in missed if record.levelname == "DEBUG"]
    assert len(warnings) == 1
    assert len(debugs) == 1
    assert [record.levelname for record in missed] == ["WARNING", "DEBUG"]


def test_a_text_less_row_stays_a_unique_candidate(stack: _Stack) -> None:
    first = _stamp("null-a", text="placeholder")
    second = _stamp("null-b", text="placeholder")
    for stamp, cosine in ((first, 0.9), (second, 0.8)):
        row = stack.store._to_row(stamp, _vector(cosine), None)
        row["text"] = None
        stack.store._table.merge_insert("chunk_id").when_not_matched_insert_all().execute([row])
    seed_scores(stack.scores, [first, second])
    stack.select()
    before = driver_module.dedup_shortfalls()

    hits = stack.search(top_k=2)

    assert _ids(hits) == ["null-a", "null-b"]
    assert driver_module.dedup_shortfalls() == before


def test_an_oversized_table_falls_back_to_the_filtered_row_address_lookup(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(60):
        stack.write(f"d{index:02d}", 0.9 - index * 0.001, text="same body")
    stack.write("u0", 0.7, text="unique body")
    stack.select()
    monkeypatch.setattr(driver_module, "_ROW_ID_CACHE_LIMIT", 5)
    calls: list[dict[str, Any]] = []
    stack.store._table = _TableSpy(stack.store._table, calls)
    before = driver_module.dedup_shortfalls()

    hits = stack.search(top_k=2)

    assert _ids(hits) == ["d00", "u0"]
    assert driver_module.dedup_shortfalls() == before
    rowid_lookup = [call for call in calls if call["columns"] == ["chunk_id", "_rowid"]]
    projection = [call for call in calls if call["columns"] == ["chunk_id", "text"]]
    assert rowid_lookup and projection
    assert all(call["keys"] == ("chunk_id", "_rowid") for call in rowid_lookup[:1])
    assert all(call["keys"] == ("chunk_id", "text") for call in projection)
    assert all("vector_dense" not in (call["columns"] or []) for call in calls)


def test_the_row_address_cache_limit_is_derived_from_the_byte_budget() -> None:
    assert (
        driver_module._ROW_ID_CACHE_LIMIT
        == driver_module._ROW_ID_CACHE_BYTES // driver_module._ROW_ID_MAP_BYTES_PER_ROW
    )


def test_projection_batches_stop_when_the_window_fills(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = [
        (f"z{index:03d}", 0.9 - index * 0.001, f"unique body {index}", None) for index in range(130)
    ]
    stack.write_many(entries)
    stack.select()
    calls: list[dict[str, Any]] = []
    stack.store._table = _TableSpy(stack.store._table, calls)

    hits = stack.search(top_k=1)

    assert _ids(hits) == ["z000"]
    projection = [call for call in calls if call["columns"] == ["chunk_id", "text"]]
    assert len(projection) == 1
    assert projection[0]["where"] == "take_row_ids:102"


def test_projection_batches_walk_past_duplicates_until_admitted_ends(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = [
        (f"z{index:03d}", 0.5, "same body", None) for index in range(150)
    ]
    stack.write_many(entries)
    stack.select()
    calls: list[dict[str, Any]] = []
    stack.store._table = _TableSpy(stack.store._table, calls)
    before = driver_module.dedup_collapsed()

    hits = stack.search(top_k=1)

    assert _ids(hits) == ["z000"]
    assert driver_module.dedup_collapsed() == before + 149
    projection = [call for call in calls if call["columns"] == ["chunk_id", "text"]]
    assert [call["where"] for call in projection] == ["take_row_ids:102", "take_row_ids:48"]


def test_repeated_reads_do_not_reread_the_dataset_marker(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack.write("a", 0.9, text="first")
    stack.select()
    stack.search(top_k=1)
    calls = {"count": 0}
    real = LanceDbEmbeddedStore._marker_dataset_id

    def spy(self: LanceDbEmbeddedStore) -> str | None:
        calls["count"] += 1
        return real(self)

    monkeypatch.setattr(LanceDbEmbeddedStore, "_marker_dataset_id", spy)
    stack.search(top_k=1)
    stack.search(top_k=1)
    assert calls["count"] == 0

    stack.write("b", 0.8, text="second")
    stack.search(top_k=2)
    stack.search(top_k=2)
    assert calls["count"] == 1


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

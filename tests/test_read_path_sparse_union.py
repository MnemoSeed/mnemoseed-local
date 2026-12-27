"""Face-internal sparse CSR lexical candidate union in the vector read path.

The sparse lexical arm ranks the full dynamic-gated
admission set from the face's in-memory CSR view of the stored sparse vectors,
takes its own deduplicated candidate window, and unions it with the dense
candidate window before fusion and truncation. The union is always on, fusion
weights are configurable through HybridConfig, a zero weight leaves the other
term's answer byte-identical, and a sparse failure falls open to the previous
dense-window answer with a named counter and log line.
"""

from __future__ import annotations

import hashlib
import math
import re
import statistics
import time
from pathlib import Path
from typing import Any

import numpy
import pytest
from score_support import seed_scores

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module
from mnemoseed_local.storage.drivers.lancedb_embedded import (
    LanceDbEmbeddedStore,
    _fused_similarity,
    _weighted_similarity,
)
from mnemoseed_local.storage.ports import ChunkFilter, SparseVector
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate
from mnemoseed_local.storage.vector_face import (
    FaceRow,
    VectorFace,
    _sparse_row_norms,
    fusion_weights,
)
from mnemoseed_local.util.process_memory import process_commit_mb

_DIM = 16
_PROFILE = "alice"
_QUERY = [1.0] + [0.0] * (_DIM - 1)

_PERF_ROWS = 1200
_PERF_READS = 15
_PERF_LATENCY_BUDGET_MS = 500.0
_PERF_RSS_BUDGET_MB = 128.0


def _vector(cosine: float) -> list[float]:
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
        self.path = path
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

    def reopen(self) -> _Stack:
        other = _Stack(self.path)
        other.select()
        return other

    def search(
        self,
        *,
        top_k: int = 5,
        sparse: SparseVector | None = None,
        min_decay: float = 0.0,
    ) -> list[Any]:
        return self.store.search(
            _QUERY,
            sparse,
            ChunkFilter(profile_id=_PROFILE, min_decay=min_decay, consolidated=False),
            top_k,
        )


@pytest.fixture
def stack(tmp_path: Path) -> _Stack:
    return _Stack(tmp_path / "chunks.lance")


def _ids(hits: list[Any]) -> list[str]:
    return [hit.chunk.chunk_id for hit in hits]


def _signature(hits: list[Any]) -> list[tuple[dict[str, Any], float]]:
    return [(hit.chunk.model_dump(mode="json"), hit.similarity) for hit in hits]


_QUERY_SPARSE = SparseVector((7,), (1.0,))
_DISJOINT_SPARSE = SparseVector((9,), (1.0,))


def _dense_plus_lifted(stack: _Stack, *, dense_rows: int = 70) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(dense_rows):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    entries.append(("lifted", 0.05, "exact identifier outside the window", _QUERY_SPARSE))
    stack.write_many(entries)
    stack.select()


def _sparse_row_norms_for(rows: list[list[float]]) -> numpy.ndarray:
    values = numpy.asarray([value for row in rows for value in row], dtype=numpy.float32)
    row_lengths = numpy.asarray([len(row) for row in rows], dtype=numpy.int64)
    return _sparse_row_norms(values, row_lengths)


@pytest.mark.parametrize(
    "rows",
    [
        [[3.0, 4.0], []],
        [[], [], [3.0, 4.0], [], [0.0, 0.0], [], [6.0, 8.0], [1.0], [], []],
        [[], [], []],
        [[], [3.0, 4.0], [], []],
    ],
)
def test_sparse_row_norms_handles_empty_and_zero_rows_with_sparse_page(
    rows: list[list[float]],
) -> None:
    norms = _sparse_row_norms_for(rows)
    assert norms.dtype == numpy.float32
    expected: list[float] = []
    for row in rows:
        norm = float(numpy.linalg.norm(row)) if row else 0.0
        expected.append(norm if norm > 0.0 else 1.0)
    numpy.testing.assert_allclose(norms, expected, rtol=1e-6, atol=1e-6)


def test_sparse_page_union_prefers_exact_over_partial_at_top_k(
    stack: _Stack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    query = SparseVector((1, 2), (3.0, 4.0))
    partial_sparse = SparseVector((1, 2), (3.0, 3.0))
    entries: list[tuple[str, float, str, SparseVector | None]] = [
        (f"a{index:02d}", 0.88, f"filler body {index:02d}", query) for index in range(23)
    ]
    entries.extend(
        [
            ("exact", 0.6, "unique exact identifier", query),
            ("partial", 0.6, "unique partial identifier", partial_sparse),
            ("z", 0.05, "unrelated body", None),
        ]
    )
    stack.write_many(entries)
    stack.select()
    hits24 = stack.search(top_k=24, sparse=query)
    hits25 = stack.search(top_k=25, sparse=query)
    ids24 = _ids(hits24)
    ids25 = _ids(hits25)
    assert "exact" in ids24
    assert "partial" not in ids24
    assert ids24 == ids25[:24]
    exact_index = ids25.index("exact")
    partial_index = ids25.index("partial")
    assert exact_index < partial_index
    assert hits25[exact_index].similarity > hits25[partial_index].similarity
    monkeypatch.setattr(driver_module, "_SPARSE_FACE_PAGE", 25)
    paged = stack.reopen()
    for expected, actual in (
        (hits24, paged.search(top_k=24, sparse=query)),
        (hits25, paged.search(top_k=25, sparse=query)),
    ):
        assert _ids(actual) == _ids(expected)
        assert [hit.similarity for hit in actual] == pytest.approx(
            [hit.similarity for hit in expected], rel=1e-6, abs=1e-6
        )


# --------------------------------------------------- lexical union


def test_exact_identifier_outside_the_dense_window_is_recalled_by_the_lexical_path(
    stack: _Stack,
) -> None:
    _dense_plus_lifted(stack)

    dense_only = stack.search(top_k=5)
    assert "lifted" not in _ids(dense_only)

    before_added = driver_module.sparse_union_added()
    hits = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert _ids(hits)[0] == "lifted"
    assert driver_module.sparse_union_added() > before_added


def test_sparse_arm_only_admits_rows_that_cleared_the_dynamic_gate(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    entries.append(("faded", 0.05, "faded exact identifier", _QUERY_SPARSE))
    entries.append(("warm", 0.04, "warm exact identifier", _QUERY_SPARSE))
    stack.write_many(entries)
    stack.scores.apply([ScoreUpdate(chunk_id="faded", decay_weight=0.1, last_reinforced=1.0)])
    stack.select()

    hits = stack.search(top_k=5, sparse=_QUERY_SPARSE, min_decay=0.4)
    served = _ids(hits)

    assert "faded" not in served
    assert "warm" in served


def test_sparse_arm_respects_the_pin_rescue_band(stack: _Stack) -> None:
    from mnemoseed_local.schema.stamp import EXPLICIT_PIN_SOURCE

    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    stack.write_many(entries)
    pin = _stamp("pin", text="pinned identifier", decay=0.2)
    pin = pin.model_copy(
        update={
            "provenance": pin.provenance.model_copy(update={"source": EXPLICIT_PIN_SOURCE}),
        }
    )
    stack.store.upsert_chunk(pin, _vector(0.05), _QUERY_SPARSE)
    seed_scores(stack.scores, [pin])
    stack.select()

    hits = stack.store.search(
        _QUERY,
        _QUERY_SPARSE,
        ChunkFilter(profile_id=_PROFILE, min_decay=0.5, pin_min_decay=0.15),
        5,
    )
    assert _ids(hits)[0] == "pin"


def test_band_and_projection_scan_agree_with_sparse_union(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    entries.append(("lifted", 0.05, "lifted identifier", _QUERY_SPARSE))
    entries.append(("dup-a", 0.8, "same content", SparseVector((7, 8), (0.5, 0.5))))
    entries.append(("dup-b", 0.7, "  SAME content ", SparseVector((7, 8), (0.5, 0.5))))
    stack.write_many(entries)
    stack.select()

    banded = stack.search(top_k=5, sparse=_QUERY_SPARSE)
    monkeypatch.setattr(LanceDbEmbeddedStore, "_band_covers", lambda self, admission: False)
    scanned = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert banded == scanned
    assert _signature(banded) == _signature(scanned)


# ------------------------------------------------------ weights and residue


def test_sparse_weight_zero_is_byte_identical_to_sparse_disabled(stack: _Stack) -> None:
    _dense_plus_lifted(stack)

    dense_only = stack.search(top_k=5)
    with fusion_weights(0.5, 0.0):
        zeroed = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert _signature(zeroed) == _signature(dense_only)
    assert "lifted" not in _ids(zeroed)


def test_dense_weight_zero_removes_the_dense_contribution_and_keeps_sparse_bytes(
    stack: _Stack,
) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = [
        ("sparse-a", 0.9, "sparse a", _QUERY_SPARSE),
        ("sparse-b", 0.2, "sparse b", _QUERY_SPARSE),
        ("zero", 0.95, "no lexical match", _DISJOINT_SPARSE),
        ("dense-only", 0.8, "dense only", _DISJOINT_SPARSE),
    ]
    stack.write_many(entries)
    stack.select()

    with fusion_weights(0.0, 0.5):
        hits = stack.search(top_k=4, sparse=_QUERY_SPARSE)

    by_id = {hit.chunk.chunk_id: hit.similarity for hit in hits}
    assert by_id["sparse-a"] == pytest.approx(0.5, abs=1e-12)
    assert by_id["sparse-b"] == pytest.approx(0.5, abs=1e-12)
    assert by_id["sparse-a"] == by_id["sparse-b"]
    assert by_id["dense-only"] == 0.0
    assert by_id["zero"] == 0.0


def test_weighted_similarity_matches_the_frozen_default_and_zero_edges() -> None:
    for dense, sparse in ((0.8, 0.2), (0.4, 0.9), (0.5, 0.0), (0.0, 0.0), (1.0, 1.0)):
        assert _weighted_similarity(dense, sparse, 0.5, 0.5) == _fused_similarity(dense, sparse)
    assert _weighted_similarity(0.8, None, 0.5, 0.5) == 0.8
    assert _weighted_similarity(0.8, 0.5, 0.5, 0.0) == 0.8
    assert _weighted_similarity(0.8, 0.0, 0.0, 0.4) == 0.0
    assert _weighted_similarity(0.8, 0.5, 0.0, 0.4) == pytest.approx(0.2, abs=1e-12)


# ------------------------------------------- mixed script lexical tokenizer


_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RUN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]*")


def _lexical_tokens(text: str) -> list[str]:
    """Deterministic mixed-script lexical tokens for the sparse id space."""
    tokens: list[str] = []
    for match in _WORD_RUN.finditer(text):
        tokens.append("w:" + match.group(0).casefold())
    for run in _CJK_RUN.findall(text):
        tokens.extend("c:" + char for char in run)
        tokens.extend("b:" + run[index : index + 2] for index in range(len(run) - 1))
    return sorted(set(tokens))


def _sparse_for_text(text: str, *, capacity: int = 65_536) -> SparseVector:
    weights: dict[int, float] = {}
    for token in _lexical_tokens(text):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % capacity
        weights[index] = max(weights.get(index, 0.0), 1.0)
    indices = tuple(sorted(weights))
    return SparseVector(indices=indices, values=tuple(weights[index] for index in indices))


@pytest.mark.parametrize(
    "query",
    [
        "数据库索引失败",
        "cache_key",
        "prd-577-s5",
        "数据库 cache_key prd-577-s5",
    ],
)
def test_mixed_cjk_english_code_queries_reach_the_lexical_path(stack: _Stack, query: str) -> None:
    target_text = "数据库 cache_key 索引失败 prd-577-s5"
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append(
            (
                f"dense{index:02d}",
                0.2 - index * 0.001,
                f"unrelated body {index}",
                _sparse_for_text(f"other identifier {index}"),
            )
        )
    entries.append(("mixed", 0.03, target_text, _sparse_for_text(target_text)))
    stack.write_many(entries)
    stack.select()
    query_sparse = _sparse_for_text(query)

    assert query_sparse.indices
    hits = stack.search(top_k=5, sparse=query_sparse)

    assert _ids(hits)[0] == "mixed"


# ----------------------------------------------------------- dedup ordering


def test_sparse_window_dedups_content_before_its_truncation(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    for index in range(60):
        entries.append((f"dup{index:02d}", 0.02, "same sparse content", _QUERY_SPARSE))
    entries.append(("zz-target", 0.01, "unique sparse target", _QUERY_SPARSE))
    stack.write_many(entries)
    stack.select()
    before = driver_module.dedup_collapsed()

    hits = stack.search(top_k=2, sparse=_QUERY_SPARSE)

    assert "zz-target" in _ids(hits)
    assert driver_module.dedup_collapsed() > before


def test_duplicate_content_keeps_the_higher_fused_representative(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.2 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    entries.append(("dense-rep", 0.9, "shared normalized content", _DISJOINT_SPARSE))
    entries.append(("sparse-rep", 0.05, "Shared normalized content!", _QUERY_SPARSE))
    stack.write_many(entries)
    stack.select()

    hits = stack.search(top_k=2, sparse=_QUERY_SPARSE)
    ids = _ids(hits)

    assert "sparse-rep" in ids
    assert "dense-rep" not in ids


# --------------------------------------------------------- determinism/reopen


def test_sparse_union_is_deterministic_across_reads_and_face_reopen(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    entries.append(("lifted", 0.05, "lifted identifier", _QUERY_SPARSE))
    entries.append(("lifted-b", 0.05, "another identifier", _QUERY_SPARSE))
    stack.write_many(entries)
    stack.select()

    first = stack.search(top_k=5, sparse=_QUERY_SPARSE)
    second = stack.search(top_k=5, sparse=_QUERY_SPARSE)
    assert _signature(first) == _signature(second)

    reopened = stack.reopen()
    third = reopened.search(top_k=5, sparse=_QUERY_SPARSE)
    assert _signature(first) == _signature(third)


def test_incremental_writes_updates_and_deletes_keep_the_sparse_view_in_step(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    stack.write_many(entries)
    stack.select()
    rebuilds = stack.store.face_rebuilds

    stack.write("late", 0.05, text="late identifier", sparse=_QUERY_SPARSE)
    hits = stack.search(top_k=5, sparse=_QUERY_SPARSE)
    assert _ids(hits)[0] == "late"
    assert stack.store.face_rebuilds == rebuilds

    stack.write("late", 0.05, text="late identifier", sparse=_DISJOINT_SPARSE)
    rewritten = stack.search(top_k=5, sparse=_QUERY_SPARSE)
    assert "late" not in _ids(rewritten)
    assert stack.store.face_rebuilds == rebuilds

    stack.store.delete_chunk("late")
    deleted = stack.search(top_k=5, sparse=_QUERY_SPARSE)
    assert "late" not in _ids(deleted)


def test_the_sparse_view_compacts_live_rows_without_changing_its_cosines() -> None:
    face = VectorFace(dimensions=4)
    rows = [
        FaceRow(
            chunk_id=f"c{i}",
            explicit_pin=False,
            source="s",
            confidence=1.0,
            ingested_at=1.0,
            consolidated=False,
            profile_id=_PROFILE,
        )
        for i in range(10)
    ]
    sparse = [SparseVector((1, 2), (0.5, 0.5)) for _ in rows]
    face.load(
        list(
            zip(
                rows,
                [numpy.asarray([1.0, 0.0, 0.0, 0.0], dtype=numpy.float32) for _ in rows],
                strict=True,
            )
        ),
        sparse=sparse,
    )
    before = face.sparse_similarities([row.chunk_id for row in rows], SparseVector((1, 2), (0.5, 0.5)))

    for _index in range(80):
        rewrite = FaceRow(
            chunk_id="c0",
            explicit_pin=False,
            source="s",
            confidence=1.0,
            ingested_at=1.0,
            consolidated=False,
            profile_id=_PROFILE,
        )
        face.add(
            [(rewrite, numpy.asarray([1.0, 0.0, 0.0, 0.0], dtype=numpy.float32))],
            sparse=[SparseVector((2,), (1.0,))],
        )
    face.discard(["c5"])

    after = face.sparse_similarities([row.chunk_id for row in rows], SparseVector((1, 2), (0.5, 0.5)))
    for chunk_id, score in before.items():
        if chunk_id in ("c0", "c5"):
            continue
        assert after[chunk_id] == pytest.approx(score, abs=1e-6)
    assert face.sparse_bytes > 0


# ------------------------------------------------------------ failure branch


def test_sparse_union_failure_falls_open_to_the_previous_window_answer(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _dense_plus_lifted(stack)
    dense_only = stack.search(top_k=5)

    def failing(*args: Any, **kwargs: Any) -> numpy.ndarray:
        raise RuntimeError("simulated sparse failure")

    monkeypatch.setattr(VectorFace, "sparse_score_vector", failing)
    before = driver_module.sparse_union_failures()

    with caplog.at_level("ERROR", logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        hits = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert _ids(hits) == [f"dense{index:02d}" for index in range(5)]
    assert "lifted" not in _ids(hits)
    assert hits[0].similarity == pytest.approx(_fused_similarity(dense_only[0].similarity, 0.0), abs=1e-12)
    assert driver_module.sparse_union_failures() == before + 1
    assert any("sparse lexical union failed" in record.message for record in caplog.records)


def _raising_sparse_scores(self: VectorFace, query: Any) -> numpy.ndarray:
    raise RuntimeError("simulated sparse failure")


def test_sparse_failure_is_identical_on_both_band_branches(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dense_plus_lifted(stack)
    monkeypatch.setattr(VectorFace, "sparse_score_vector", _raising_sparse_scores)
    before = driver_module.sparse_union_failures()

    banded = stack.search(top_k=5, sparse=_QUERY_SPARSE)
    monkeypatch.setattr(LanceDbEmbeddedStore, "_band_covers", lambda self, admission: False)
    scanned = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert _signature(banded) == _signature(scanned)
    assert driver_module.sparse_union_failures() == before + 2


def test_a_sparse_dedup_projection_failure_falls_open(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _dense_plus_lifted(stack, dense_rows=200)
    real = LanceDbEmbeddedStore._text_projection
    calls = {"count": 0}

    def failing_after_dense(self: LanceDbEmbeddedStore, chunk_ids: Any) -> dict[str, str | None]:
        calls["count"] += 1
        if calls["count"] > 1:
            raise RuntimeError("simulated sparse projection failure")
        return real(self, chunk_ids)

    monkeypatch.setattr(LanceDbEmbeddedStore, "_text_projection", failing_after_dense)
    before = driver_module.sparse_union_failures()

    with caplog.at_level("ERROR", logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        hits = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert "lifted" not in _ids(hits)
    assert _ids(hits) == [f"dense{index:02d}" for index in range(5)]
    assert driver_module.sparse_union_failures() == before + 1


def test_an_empty_sparse_query_matches_the_window_answer_without_failure(stack: _Stack) -> None:
    _dense_plus_lifted(stack)
    before = driver_module.sparse_union_failures()

    hits = stack.search(top_k=5, sparse=SparseVector((), ()))

    expected = stack.search(top_k=5, sparse=SparseVector((11,), (1.0,)))
    assert _ids(hits) == _ids(expected) == [f"dense{index:02d}" for index in range(5)]
    assert [hit.similarity for hit in hits] == [hit.similarity for hit in expected]
    assert driver_module.sparse_union_failures() == before


def test_sparse_none_does_not_touch_the_sparse_union_counters(stack: _Stack) -> None:
    _dense_plus_lifted(stack)
    before_failures = driver_module.sparse_union_failures()
    before_added = driver_module.sparse_union_added()

    hits = stack.search(top_k=5)

    assert len(hits) == 5
    assert driver_module.sparse_union_failures() == before_failures
    assert driver_module.sparse_union_added() == before_added


# ----------------------------------------------------------- face view itself


def test_face_sparse_view_prices_its_arrays_and_scores_cosines() -> None:
    face = VectorFace(dimensions=4)
    rows = [
        FaceRow(
            chunk_id="a",
            explicit_pin=False,
            source="s",
            confidence=1.0,
            ingested_at=1.0,
            consolidated=False,
            profile_id=_PROFILE,
        ),
        FaceRow(
            chunk_id="b",
            explicit_pin=False,
            source="s",
            confidence=1.0,
            ingested_at=1.0,
            consolidated=False,
            profile_id=_PROFILE,
        ),
        FaceRow(
            chunk_id="empty",
            explicit_pin=False,
            source="s",
            confidence=1.0,
            ingested_at=1.0,
            consolidated=False,
            profile_id=_PROFILE,
        ),
    ]
    vectors = [numpy.asarray([1.0, 0.0, 0.0, 0.0], dtype=numpy.float32)] * 3
    sparse = [SparseVector((1, 2), (1.0, 0.0)), SparseVector((1,), (1.0,)), SparseVector((), ())]
    face.load(list(zip(rows, vectors, strict=True)), sparse=sparse)

    scores = face.sparse_similarities(["a", "b", "empty"], SparseVector((1,), (1.0,)))

    assert scores["a"] == pytest.approx(1.0, abs=1e-6)
    assert scores["b"] == pytest.approx(1.0, abs=1e-6)
    assert scores["empty"] == 0.0
    assert face.sparse_bytes == (
        face._sparse_indptr.nbytes
        + face._sparse_indices.nbytes
        + face._sparse_data.nbytes
        + face._sparse_norms.nbytes
        + face._sparse_col_offsets.nbytes
        + face._sparse_post_rows.nbytes
        + face._sparse_post_values.nbytes
    )


def test_a_foreign_write_rebuilds_the_sparse_face_view(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    stack.write_many(entries)
    stack.select()

    other = LanceDbEmbeddedStore(uri=stack.path, dimensions=_DIM)
    other.attach_scores(stack.scores)
    stamp = _stamp("foreign", text="foreign lexical identifier")
    other.upsert_chunk(stamp, _vector(0.05), _QUERY_SPARSE)
    seed_scores(stack.scores, [stamp])

    clock = {"now": 1000.0}
    stack.store._clock = lambda: clock["now"]  # type: ignore[method-assign]
    stack.store._face_checked_at = 0.0
    clock["now"] += 5.0
    hits = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert _ids(hits)[0] == "foreign"


# --------------------------------------------------------------- performance


def test_sparse_union_search_stays_within_the_fixture_latency_and_rss_budget(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(_PERF_ROWS):
        sparse = SparseVector((index % 97,), (1.0,)) if index % 3 else _QUERY_SPARSE
        entries.append((f"p{index:04d}", 0.9 - (index % 200) * 0.001, f"body {index}", sparse))
    entries.append(("needle", 0.01, "needle body", _QUERY_SPARSE))
    stack.write_many(entries)
    stack.select()
    stack.search(top_k=8, sparse=_QUERY_SPARSE)

    rss_before = process_commit_mb()
    timings: list[float] = []
    hits: list[Any] = []
    for _ in range(_PERF_READS):
        started = time.perf_counter()
        hits = stack.search(top_k=8, sparse=_QUERY_SPARSE)
        timings.append((time.perf_counter() - started) * 1000.0)
    rss_after = process_commit_mb()

    assert len(hits) == 8
    p50 = statistics.median(timings)
    assert p50 <= _PERF_LATENCY_BUDGET_MS
    if rss_before is not None and rss_after is not None:
        assert rss_after - rss_before <= _PERF_RSS_BUDGET_MB


# --------------------------------------------------------- hybrid integration


def _hybrid_stack(tmp_path: Path) -> tuple[Any, Any, Any, Any, Any]:
    from track_support import TrackRetrievers

    from mnemoseed_local.storage.drivers.sqlite_graph import SqliteGraphDriver
    from mnemoseed_local.storage.drivers.synthetic_embedder import SyntheticEmbedder

    scores = ScoreStore(tmp_path / "scores.db")
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=64)
    store.attach_scores(scores)
    graph = SqliteGraphDriver(path=tmp_path / "graph.db")
    embedder = SyntheticEmbedder(dimension=64)
    retrievers = TrackRetrievers()
    retrievers.bind_stores(graph, scores)
    return store, scores, graph, embedder, retrievers


def test_hybrid_retriever_serves_the_lexical_arm_outside_the_dense_window(
    tmp_path: Path,
) -> None:
    from mnemoseed_local.retrieve.cues import extract_cues
    from mnemoseed_local.retrieve.hybrid import HybridConfig

    store, scores, graph, embedder, retrievers = _hybrid_stack(tmp_path)
    query = "lancedb loader"
    query_embedding = embedder.embed(query)
    dense_query = query_embedding.dense
    orthogonal = numpy.asarray(
        [-dense_query[1], dense_query[0], *([0.0] * (len(dense_query) - 2))], dtype=numpy.float32
    )
    orthogonal_norm = float(numpy.linalg.norm(orthogonal)) or 1.0
    orthogonal = [float(value / orthogonal_norm) for value in orthogonal]
    entries: list[tuple[ChunkStamp, list[float], SparseVector | None]] = []
    stamps: list[ChunkStamp] = []
    for index in range(60):
        stamp = _stamp(f"d{index:02d}", text=f"distractor body {index}")
        entries.append((stamp, list(dense_query), embedder.embed(f"zzz unrelated {index}").sparse))
        stamps.append(stamp)
    target = _stamp("000-target", text="exact identifier outside the window")
    entries.append((target, orthogonal, query_embedding.sparse))
    stamps.append(target)
    store.upsert_chunks(entries)
    seed_scores(scores, stamps)
    store.select_recall_path("split")

    config = HybridConfig(vector_top_k=5)
    retriever = retrievers.build(config)
    try:
        result = retriever.recall(
            query,
            extract_cues(query),
            profile_id=_PROFILE,
            vector_store=store,
            graph_store=graph,
            embedder=embedder,
        )
    finally:
        retriever.close()
        scores.close()
    chunk_ids = [candidate.id for candidate in result.candidates if candidate.kind == "chunk"]
    assert "000-target" in chunk_ids


def test_sparse_weight_zero_in_hybrid_config_is_byte_identical_to_sparse_none(
    tmp_path: Path,
) -> None:
    from mnemoseed_local.retrieve.cues import extract_cues
    from mnemoseed_local.retrieve.hybrid import HybridConfig
    from mnemoseed_local.storage.ports import EmbeddingResult

    store, scores, graph, embedder, retrievers = _hybrid_stack(tmp_path)
    stamps = [
        _stamp("a", text="lancedb loader alpha"),
        _stamp("b", text="lancedb loader beta"),
        _stamp("c", text="unrelated gamma"),
    ]
    rows: list[tuple[ChunkStamp, list[float], SparseVector | None]] = []
    for stamp in stamps:
        embedding = embedder.embed(stamp.text)
        rows.append((stamp, [float(v) for v in embedding.dense], embedding.sparse))
    store.upsert_chunks(rows)
    seed_scores(scores, stamps)
    store.select_recall_path("split")

    class _DenseOnlyEmbedder:
        def embed(self, text: str) -> EmbeddingResult:
            embedding = embedder.embed(text)
            return EmbeddingResult(dense=embedding.dense, sparse=None)

    query = "lancedb loader"
    cues = extract_cues(query)
    zero = retrievers.build(HybridConfig(fusion_sparse_weight=0.0))
    reset = retrievers.build(HybridConfig())
    try:
        zero_result = zero.recall(
            query, cues, profile_id=_PROFILE, vector_store=store, graph_store=graph, embedder=embedder
        )
        reset_result = reset.recall(
            query,
            cues,
            profile_id=_PROFILE,
            vector_store=store,
            graph_store=graph,
            embedder=_DenseOnlyEmbedder(),
        )
    finally:
        zero.close()
        reset.close()
        scores.close()
    zero_signature = [
        (
            candidate.kind,
            candidate.id,
            candidate.score,
            candidate.breakdown,
            candidate.rescued,
            candidate.expired_window,
        )
        for candidate in zero_result.candidates
    ]
    reset_signature = [
        (
            candidate.kind,
            candidate.id,
            candidate.score,
            candidate.breakdown,
            candidate.rescued,
            candidate.expired_window,
        )
        for candidate in reset_result.candidates
    ]
    assert zero_signature == reset_signature


def test_sparse_unioned_candidates_keep_the_freshness_ordering(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from mnemoseed_local.retrieve.cues import extract_cues
    from mnemoseed_local.retrieve.hybrid import HybridConfig

    store, scores, graph, embedder, retrievers = _hybrid_stack(tmp_path)
    query = "lancedb loader"
    embedding = embedder.embed(query)
    expired = _stamp("expired", text="lancedb loader until 2026-09-08T23:59:00Z")
    fresh = _stamp("fresh", text="lancedb loader fresh note")
    rows = [
        (expired, [float(v) for v in embedding.dense], embedding.sparse),
        (fresh, [float(v) * 0.6 for v in embedding.dense], embedding.sparse),
    ]
    store.upsert_chunks(rows)
    seed_scores(scores, [expired, fresh])
    store.select_recall_path("split")
    now = datetime(2026, 10, 31, tzinfo=UTC).timestamp()
    config = HybridConfig(vector_top_k=5, min_similarity=-1e9)
    retriever = retrievers.build(config)
    try:
        result = retriever.recall(
            query,
            extract_cues(query),
            profile_id=_PROFILE,
            vector_store=store,
            graph_store=graph,
            embedder=embedder,
            now=now,
        )
    finally:
        retriever.close()
        scores.close()
    chunks = [candidate for candidate in result.candidates if candidate.kind == "chunk"]
    by_id = {candidate.id: candidate for candidate in chunks}
    assert by_id["expired"].expired_window is True
    assert by_id["fresh"].expired_window is False
    assert chunks[0].id == "fresh"
    assert chunks[-1].id == "expired"


# ------------------------------------------------- snapshot binding / oracles


def test_compaction_between_rank_and_union_keeps_each_rows_sparse_score(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(59):
        entries.append((f"d{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    entries.append(("z-target", 0.02, "target lexical identifier", _QUERY_SPARSE))
    stack.write_many(entries)
    stack.select()
    for _ in range(10):
        stack.write("d00", 0.9, text="dense body 0", sparse=_DISJOINT_SPARSE)
    face = stack.store.face
    assert face is not None
    old_target_slot = face._index["z-target"]
    real_projection = LanceDbEmbeddedStore._text_projection
    compactions = {"count": 0}

    def compacting(self: LanceDbEmbeddedStore, chunk_ids: Any) -> dict[str, str | None]:
        result = real_projection(self, chunk_ids)
        if compactions["count"] == 0:
            compactions["count"] += 1
            with face._lock:
                face._compact()
        return result

    monkeypatch.setattr(LanceDbEmbeddedStore, "_text_projection", compacting)
    before_failures = driver_module.sparse_union_failures()

    with caplog.at_level("ERROR", logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        hits = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert compactions["count"] == 1
    assert face._index["z-target"] != old_target_slot
    assert _ids(hits)[0] == "z-target"
    assert hits[0].similarity == pytest.approx(0.51, abs=1e-6)
    assert driver_module.sparse_union_failures() == before_failures
    assert not any("sparse lexical union failed" in record.message for record in caplog.records)


def test_a_sparse_snapshot_failure_falls_open_to_the_window_answer(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _dense_plus_lifted(stack)
    dense_only = stack.search(top_k=5)

    def failing(*args: Any, **kwargs: Any) -> tuple[list[Any], numpy.ndarray]:
        raise RuntimeError("simulated snapshot failure")

    monkeypatch.setattr(VectorFace, "rank_with_slots_and_sparse", failing)
    before = driver_module.sparse_union_failures()

    with caplog.at_level("ERROR", logger="mnemoseed_local.storage.drivers.lancedb_embedded"):
        hits = stack.search(top_k=5, sparse=_QUERY_SPARSE)

    assert _ids(hits) == [f"dense{index:02d}" for index in range(5)]
    assert "lifted" not in _ids(hits)
    assert hits[0].similarity == pytest.approx(_fused_similarity(dense_only[0].similarity, 0.0), abs=1e-12)
    assert driver_module.sparse_union_failures() == before + 1
    assert any("sparse lexical union failed" in record.message for record in caplog.records)


def test_compaction_as_the_last_mutation_rebuilds_the_sparse_postings() -> None:
    face = VectorFace(dimensions=4)
    names = ["c0", "c1", "c2", "c3", "c4"]
    rows = [
        FaceRow(
            chunk_id=name,
            explicit_pin=False,
            source="s",
            confidence=1.0,
            ingested_at=1.0,
            consolidated=False,
            profile_id=_PROFILE,
        )
        for name in names
    ]
    sparse = [
        SparseVector((2,), (1.0,)),
        SparseVector((1,), (1.0,)),
        SparseVector((3,), (1.0,)),
        SparseVector((4,), (1.0,)),
        SparseVector((5,), (1.0,)),
    ]
    vectors = [numpy.asarray([1.0, 0.0, 0.0, 0.0], dtype=numpy.float32) for _ in names]
    face.load(list(zip(rows, vectors, strict=True)), sparse=sparse)
    for _ in range(3):
        face.add(
            [(rows[0], vectors[0])],
            sparse=[SparseVector((2,), (1.0,))],
        )
    face.discard(["c4"])
    # Clean postings before compaction so a missing invalidation is observable.
    before = face.sparse_similarities(["c1"], SparseVector((1,), (1.0,)))
    assert before["c1"] == pytest.approx(1.0, abs=1e-6)
    slots_before = dict(face._index)
    with face._lock:
        face._compact()
    assert face._index != slots_before

    after = face.sparse_similarities(names, SparseVector((1,), (1.0,)))

    assert after["c1"] == pytest.approx(1.0, abs=1e-6)
    assert after["c0"] == 0.0
    assert after["c2"] == 0.0
    assert after["c3"] == 0.0
    assert "c4" not in after


def test_union_equal_scores_break_ties_by_chunk_id_deterministically(stack: _Stack) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(60):
        entries.append((f"d{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    for index in range(10):
        cosine = 0.4 if index % 2 == 0 else 0.4
        entries.append((f"tie-{index:02d}", cosine, f"tie body {index}", None))
    entries.append(("tie-a", 0.4, "tie body a", None))
    entries.append(("tie-b", 0.4, "tie body b", None))
    stack.write_many(entries)
    stack.select()

    first = stack.search(top_k=6, sparse=_QUERY_SPARSE)
    second = stack.search(top_k=6, sparse=_QUERY_SPARSE)
    reopened = stack.reopen().search(top_k=6, sparse=_QUERY_SPARSE)

    tied = [hit for hit in first if hit.chunk.chunk_id.startswith("tie-")]
    assert [hit.chunk.chunk_id for hit in tied] == sorted(hit.chunk.chunk_id for hit in tied)
    assert _signature(first) == _signature(second) == _signature(reopened)


def test_sparse_lookahead_cap_bounds_the_window_and_reports_exhaustion(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        entries.append((f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE))
    for index in range(200):
        entries.append((f"a{index:03d}", 0.01, "duplicate sparse content", _QUERY_SPARSE))
    entries.append(("zz-target", 0.02, "target sparse content", _QUERY_SPARSE))
    stack.write_many(entries)
    stack.select()
    exhausted_before = driver_module.dedup_lookahead_exhausted()

    capped = stack.search(top_k=2, sparse=_QUERY_SPARSE)

    assert "zz-target" not in _ids(capped)
    assert driver_module.dedup_lookahead_exhausted() == exhausted_before + 1

    monkeypatch.setattr(driver_module, "_SPARSE_DEDUP_LOOKAHEAD_FLOOR", 1024)
    widened_before = driver_module.dedup_lookahead_exhausted()
    widened = stack.search(top_k=2, sparse=_QUERY_SPARSE)

    assert "zz-target" in _ids(widened)
    assert driver_module.dedup_lookahead_exhausted() == widened_before


def test_exact_identifier_recovery_outside_the_dense_window_is_complete(stack: _Stack) -> None:
    dense_entries: list[tuple[str, float, str, SparseVector | None]] = []
    for index in range(70):
        dense_entries.append(
            (f"dense{index:02d}", 0.9 - index * 0.001, f"dense body {index}", _DISJOINT_SPARSE)
        )
    identifiers = [f"IDENT-S5-{index:02d}X" for index in range(12)]
    for index, identifier in enumerate(identifiers):
        dense_entries.append(
            (
                f"target{index:02d}",
                0.05 + index * 0.001,
                f"row {index} {identifier}",
                SparseVector((100 + index,), (1.0,)),
            )
        )
    stack.write_many(dense_entries)
    stack.select()

    dense_recovered = 0
    sparse_recovered = 0
    for index, _identifier in enumerate(identifiers):
        query_sparse = SparseVector((100 + index,), (1.0,))
        dense_hits = stack.search(top_k=5, sparse=None)
        sparse_hits = stack.search(top_k=5, sparse=query_sparse)
        if any(hit.chunk.chunk_id == f"target{index:02d}" for hit in dense_hits):
            dense_recovered += 1
        if _ids(sparse_hits) and _ids(sparse_hits)[0] == f"target{index:02d}":
            sparse_recovered += 1

    assert dense_recovered == 0
    assert sparse_recovered == len(identifiers)


def test_the_face_freshness_tripwire_does_not_consult_the_dataset_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = _Stack(tmp_path / "chunks.lance")
    stack.write("a", 0.9, text="alpha")
    stack.select()
    driver = stack.store
    face = driver._current_face()
    clock = {"now": 1000.0}
    driver._clock = lambda: clock["now"]  # type: ignore[method-assign]
    driver._face_checked_at = 0.0
    clock["now"] += 5.0

    def marker_never_read(self: LanceDbEmbeddedStore) -> str | None:
        raise AssertionError("the face freshness tripwire must not read the dataset marker")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_marker_dataset_id", marker_never_read)
    assert driver._current_face() is face
    assert driver.face_rebuilds == 1


def test_hybrid_non_default_fusion_weights_reach_the_store_and_change_the_order(
    tmp_path: Path,
) -> None:
    from mnemoseed_local.retrieve.cues import extract_cues
    from mnemoseed_local.retrieve.hybrid import HybridConfig
    from mnemoseed_local.storage.ports import EmbeddingResult

    store, scores, graph, embedder, retrievers = _hybrid_stack(tmp_path)
    query = "lancedb loader"
    query_embedding = embedder.embed(query)
    dense_query = numpy.asarray(query_embedding.dense, dtype=numpy.float32)
    orthogonal = numpy.asarray(
        [-dense_query[1], dense_query[0], *([0.0] * (len(dense_query) - 2))], dtype=numpy.float32
    )
    orthogonal_norm = float(numpy.linalg.norm(orthogonal)) or 1.0
    orthogonal = [float(value / orthogonal_norm) for value in orthogonal]
    dense_row = _stamp("dense-row", text="dense only row")
    sparse_row = _stamp("sparse-row", text="sparse only row")
    store.upsert_chunks(
        [
            (dense_row, [float(value) for value in dense_query], SparseVector((9,), (1.0,))),
            (sparse_row, orthogonal, SparseVector((7,), (1.0,))),
        ]
    )
    seed_scores(scores, [dense_row, sparse_row])
    store.select_recall_path("split")

    class _QueryEmbedder:
        def embed(self, text: str) -> EmbeddingResult:
            return EmbeddingResult(dense=[float(v) for v in dense_query], sparse=SparseVector((7,), (1.0,)))

    cues = extract_cues(query)
    dense_dominant = HybridConfig(
        vector_top_k=5,
        min_similarity=-1e9,
        fusion_dense_weight=1.0,
        fusion_sparse_weight=0.0,
    )
    sparse_dominant = HybridConfig(
        vector_top_k=5,
        min_similarity=-1e9,
        fusion_dense_weight=0.0,
        fusion_sparse_weight=1.0,
    )
    dense_retriever = retrievers.build(dense_dominant)
    sparse_retriever = retrievers.build(sparse_dominant)
    try:
        dense_result = dense_retriever.recall(
            query,
            cues,
            profile_id=_PROFILE,
            vector_store=store,
            graph_store=graph,
            embedder=_QueryEmbedder(),
        )
        sparse_result = sparse_retriever.recall(
            query,
            cues,
            profile_id=_PROFILE,
            vector_store=store,
            graph_store=graph,
            embedder=_QueryEmbedder(),
        )
    finally:
        dense_retriever.close()
        sparse_retriever.close()
        scores.close()
    dense_chunks = [c for c in dense_result.candidates if c.kind == "chunk"]
    sparse_chunks = [c for c in sparse_result.candidates if c.kind == "chunk"]
    assert dense_chunks[0].id == "dense-row"
    assert dense_chunks[0].breakdown.semantic == pytest.approx(1.0, abs=1e-6)
    assert sparse_chunks[0].id == "sparse-row"
    assert sparse_chunks[0].breakdown.semantic == pytest.approx(1.0, abs=1e-6)
    assert dense_result.candidates[0].id != sparse_result.candidates[0].id

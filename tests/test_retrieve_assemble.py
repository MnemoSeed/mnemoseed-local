"""PRD-03 FR-3.5 / FR-3.6 / FR-3.8 / FR-3.13: context assembly.

Behavioral contract over the real embedded drivers (LanceDB + sqlite-graph +
sqlite-meta + synthetic embedder): the budget gate admits in rank order, serves
an over-budget entry as a deterministic clipped prefix when the remaining
budget clears the delivery floor, skips entries whose clip would fall below the
floor for later shorter candidates, and reports every rejection through
dropped_count; conflict-flagged graph candidates are admitted as atomic groups
with ranked floor reservation and whole-group drop when the floors do not fit;
the Freshness Guard demotes graph candidates whose cortex conclusions have
unconsolidated contradicting chunks (newer than the pool watermark) and attaches
truncated evidence; zero qualifying candidates yield an honest empty result with
a coverage report. Determinism is contractual: identical inputs produce
identical packages.
"""

from __future__ import annotations

import asyncio
import types
from dataclasses import dataclass, field, replace

import pytest
from score_support import seed_score
from track_support import TrackRetrievers

from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.dream import delta as delta_module
from mnemoseed_local.dream.delta import estimate_tokens
from mnemoseed_local.retrieve import assemble as assemble_module
from mnemoseed_local.retrieve.assemble import (
    TRUNCATION_MARKER,
    AssembleConfig,
    AssembledContext,
    AssembledEntry,
    Assembler,
    CoverageReport,
    EntryFlag,
    _clip_text,
)
from mnemoseed_local.retrieve.cues import ExtractedCues, Intent
from mnemoseed_local.retrieve.hybrid import (
    Candidate,
    HybridConfig,
    HybridRecall,
    ScoreBreakdown,
)
from mnemoseed_local.retrieve.readview import ScoreReader
from mnemoseed_local.schema.graph import Edge, GraphNode, NodeType, RelType
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.drivers.sqlite_graph import SqliteGraphDriver
from mnemoseed_local.storage.drivers.sqlite_meta import SqliteMetaDriver
from mnemoseed_local.storage.drivers.synthetic_embedder import SyntheticEmbedder
from mnemoseed_local.storage.ports import ChunkFilter, Page, TurnRange
from mnemoseed_local.storage.registry import GRAPH_DRIVERS, META_DRIVERS, VECTOR_DRIVERS, register
from mnemoseed_local.storage.score_store import ScoreStore

_DIM = 64
_PROFILE = "alice"


@dataclass
class _Stack:
    vector: LanceDbEmbeddedStore
    graph: SqliteGraphDriver
    meta: SqliteMetaDriver
    embed: SyntheticEmbedder
    scores: ScoreStore
    retrievers: TrackRetrievers = field(default_factory=TrackRetrievers)


@pytest.fixture(autouse=True)
def _ensure_registered():
    if not VECTOR_DRIVERS.contains("lancedb_embedded"):
        register(VECTOR_DRIVERS)(LanceDbEmbeddedStore)
    if not GRAPH_DRIVERS.contains("sqlite_graph"):
        register(GRAPH_DRIVERS)(SqliteGraphDriver)
    if not META_DRIVERS.contains("sqlite_meta"):
        register(META_DRIVERS)(SqliteMetaDriver)
    yield


@pytest.fixture
def stack(tmp_path):
    scores = ScoreStore(tmp_path / "scores.db")
    vector = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    vector.attach_scores(scores)
    db = _Stack(
        vector=vector,
        graph=SqliteGraphDriver(path=tmp_path / "graph.db"),
        meta=SqliteMetaDriver(path=tmp_path / "meta.db"),
        embed=SyntheticEmbedder(dimension=_DIM),
        scores=scores,
    )
    db.retrievers.bind_stores(db.graph, db.scores)
    yield db
    # The tracks go before the stores: a track thread still holding a handle
    # would meet a teardown that closes it from outside, and close_all proves
    # none survived the retrievers it just closed.
    db.retrievers.close_all()
    scores.close()
    asyncio.run(db.vector.close())
    asyncio.run(db.graph.close())
    asyncio.run(db.meta.close())


# ------------------------------------------------------------ builder helpers


def _chunk(
    chunk_id: str,
    text: str,
    *,
    decay: float = 1.0,
    turn_start: int = 1,
    turn_end: int = 2,
    ingested_at: float = 1.0,
    entities: tuple[str, ...] = (),
    profile: str = _PROFILE,
    consolidated: bool = False,
    session_id: str | None = "s1",
) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=profile,
        text=text,
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        persona_id="p1",
        cues=Cues(entities=list(entities)),
        provenance=Provenance(
            asserted_by="test-model",
            session_id=session_id,
            source="manual",
            confidence=0.8,
            asserted_at=100.0,
        ),
        decay_weight=decay,
        score=0.5,
        consolidated=consolidated,
        ingested_at=ingested_at,
        turn_start=turn_start,
        turn_end=turn_end,
    )


def _write(stack: _Stack, stamp: ChunkStamp) -> None:
    result = stack.embed.embed(stamp.text)
    stack.vector.upsert_chunk(stamp, result.dense, result.sparse)
    seed_score(stack.scores, stamp)


def _props(node_type: NodeType, statement: str | None = None) -> dict:
    if node_type is NodeType.PREFERENCE:
        return {
            "domain": "coding",
            "statement": statement or "s",
            "valence": 0.5,
            "prior_width": 0.3,
            "trait_anchor": "a",
            "evidence_chain": [],
        }
    if node_type is NodeType.EPISODE:
        return {"summary": statement or "s", "session_ref": "x"}
    if node_type is NodeType.HABIT:
        return {"statement": statement or "h"}
    if node_type is NodeType.DECISION:
        return {"statement": statement or "d"}
    return {}


def _node(
    node_id: str,
    node_type: NodeType = NodeType.PREFERENCE,
    entities: tuple[str, ...] = (),
    *,
    decay: float = 1.0,
    statement: str | None = None,
    conflict_flag: bool = False,
    conflict_group: str | None = None,
    pending_consolidation: bool = False,
    profile: str = _PROFILE,
) -> GraphNode:
    return GraphNode(
        node_id=node_id,
        profile_id=profile,
        node_type=node_type,
        entities=list(entities),
        props=_props(node_type, statement),
        decay_weight=decay,
        confidence=0.7,
        conflict_flag=conflict_flag,
        conflict_group=conflict_group,
        pending_consolidation=pending_consolidation,
        provenance=Provenance(asserted_by="test-model", source="x", session_id="s1"),
        valid_from=100.0,
    )


def _edge(stack: _Stack, src: str, dst: str, *, profile: str = _PROFILE) -> None:
    stack.graph.add_edge(Edge(src=src, dst=dst, rel=RelType.HAS, profile_id=profile, created_at=1.0))


def _query_cues(entities: tuple[str, ...] = ()) -> ExtractedCues:
    return ExtractedCues(
        cues=Cues(entities=list(entities)),
        intent=Intent.RECALL,
    )


def _recall(
    stack: _Stack,
    text: str,
    cues: ExtractedCues,
    config: HybridConfig | None = None,
) -> HybridRecall:
    effective = replace(config if config is not None else HybridConfig(), min_similarity=-1e9)
    return stack.retrievers.build(effective).recall(
        text,
        cues,
        profile_id=_PROFILE,
        vector_store=stack.vector,
        graph_store=stack.graph,
        embedder=stack.embed,
    )


def _assemble(
    stack: _Stack,
    recall: HybridRecall,
    config: AssembleConfig | None = None,
) -> AssembledContext:
    return Assembler(config).assemble(
        recall,
        profile_id=_PROFILE,
        meta_store=stack.meta,
        vector_store=stack.vector,
        graph_store=stack.graph,
    )


# ------------------------------------------------------------ budget gate


def test_budget_gate_exact_boundary_admits_and_drops_tail(stack) -> None:
    # Fully deterministic ranking: three same-score graph candidates, id order.
    text_a = "alpha bravo charlie delta"
    text_b = "echo foxtrot golf hotel india"
    text_c = "juliet kilo lima mike november"
    for node_id, text in (("g_a", text_a), ("g_b", text_b), ("g_c", text_c)):
        stack.graph.upsert_node(_node(node_id, statement=text, entities=("LanceDb",)))
    budget = estimate_tokens(text_a) + estimate_tokens(text_b)  # exact boundary
    result = _assemble(
        stack,
        _recall(stack, "editor memory", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=3, budget_tokens=budget),
    )
    assert [entry.id for entry in result.entries] == ["g_a", "g_b"]
    assert result.tokens_used == budget
    assert result.dropped_count == 1
    assert result.coverage.pool_size == 3


def test_budget_gate_drops_sixth_candidate(stack) -> None:
    # Six distinct texts with one score: id tie-break + 6th-drop, not score tie-break.
    # Explicit depth: the drop mechanics are pinned at top_k=5, decoupled from
    # the shipped default (depth 8).
    candidates = [_pool_candidate(f"c{i}", f"distinct loader text {i}", score=1.0) for i in range(6)]
    recall = HybridRecall(candidates=candidates, vector_hits=6, graph_hits=0)
    result = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=800))
    assert [entry.id for entry in result.entries] == [f"c{i}" for i in range(5)]
    assert result.dropped_count == 1
    assert result.coverage.pool_size == 6


def test_default_assembly_depth_is_eight() -> None:
    """The shipped assembly depth (prd-448 R-2): eight served entries at the
    unchanged 800-token budget and the 32-token minimum delivery floor."""
    assert AssembleConfig().top_k == 8
    assert AssembleConfig().budget_tokens == 800
    assert AssembleConfig().min_entry_tokens == 32


@pytest.mark.parametrize("value", [0, -1])
def test_min_entry_tokens_must_be_positive(value: int) -> None:
    with pytest.raises(ValueError, match="min_entry_tokens"):
        AssembleConfig(min_entry_tokens=value)


def test_budget_gate_reports_dropped_count_never_silent(stack) -> None:
    _write(stack, _chunk("c_fit", "LanceDb loader", entities=("LanceDb",)))
    _write(stack, _chunk("c_other", "LanceDb loader again", entities=("LanceDb",)))
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=1, budget_tokens=800),
    )
    assert len(result.entries) == 1
    assert result.dropped_count == 1


def test_budget_estimator_counts_cjk_characters_tokens(stack) -> None:
    # 100 CJK chars estimate to 100 tokens under the reused estimator; a naive
    # len//4 inline surrogate would round them to 25 and serve the second entry
    # unclipped. Distinct CJK texts keep this a budget probe, not a dedup probe.
    _write(stack, _chunk("c_a", "梦" * 100, entities=("LanceDb",)))
    _write(stack, _chunk("c_b", "想" * 100, entities=("LanceDb",)))
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=2, budget_tokens=150),
    )
    assert [entry.id for entry in result.entries] == ["c_a", "c_b"]
    first, second = result.entries
    assert first.truncated is False
    assert first.delivered_tokens == 100
    assert second.truncated is True
    assert second.original_tokens == 100
    assert second.delivered_tokens == 50
    assert second.tokens == 50
    assert second.text.endswith(TRUNCATION_MARKER)
    assert result.tokens_used == 150
    assert result.dropped_count == 0
    assert result.coverage.pool_size == 2


# ------------------------------------------------- delivery truncation


def _reference_clip(text: str, budget: int) -> tuple[str, int, bool]:
    original = estimate_tokens(text)
    if original <= budget:
        return text, original, False
    low = 0
    high = len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle] + TRUNCATION_MARKER) <= budget:
            low = middle
        else:
            high = middle - 1
    delivered = text[:low] + TRUNCATION_MARKER
    return delivered, estimate_tokens(delivered), True


_CJK_RANGE_BOUNDARIES = (
    "\u3400",
    "\u4dbf",
    "\u4e00",
    "\u9fff",
    "\u3040",
    "\u309f",
    "\u30a0",
    "\u30ff",
    "\uac00",
    "\ud7af",
    "\u33ff",
    "\u4dc0",
    "\u4dff",
    "\ua000",
    "\u303f",
    "\u3100",
    "\ud7b0",
)


def test_clip_text_matches_reference_binary_search_over_estimate_tokens() -> None:
    texts = (
        "",
        "a",
        "abc",
        "abc梦",
        "a" * 19,
        "a" * 20,
        "a" * 19 + "梦",
        "梦" * 5,
        "梦" * 6,
        "梦" * 20,
        "a" * 100,
        "abc梦" * 20,
        "😀" * 9,
        "a😀b梦" * 15,
        "混合 mixed text 123 " * 12,
        "".join(_CJK_RANGE_BOUNDARIES),
        "".join(_CJK_RANGE_BOUNDARIES) * 3,
        "\u33ff" + "a" * 4 + "\u3400\u3400" + "😀",
    )
    base_budgets = (1, 2, 3, 4, 5, 7, 10, 16, 32, 64)
    for text in texts:
        full = estimate_tokens(text)
        budgets = set(base_budgets)
        budgets.update({max(1, full - 1), max(1, full), full + 1})
        for budget in sorted(budgets):
            expected = _reference_clip(text, budget)
            assert _clip_text(text, budget) == expected, (text[:20], budget)
            assert _clip_text(text, budget, full) == expected, (text[:20], budget)
            assert expected[1] == estimate_tokens(expected[0])


def test_clip_text_boundary_oracles_for_bisect_and_none_branch() -> None:
    assert _clip_text("abc梦", 1) == ("abc…", 1, True)
    assert _clip_text("abc梦", 1, estimate_tokens("abc梦")) == ("abc…", 1, True)

    exact_fit = "a" * 20  # len(text) == 4 * budget and estimate_tokens(text) == budget
    assert len(exact_fit) == 4 * 5
    assert estimate_tokens(exact_fit) == 5
    assert _clip_text(exact_fit, 5) == (exact_fit, 5, False)
    assert _clip_text(exact_fit, 5, estimate_tokens(exact_fit)) == (exact_fit, 5, False)
    assert _clip_text(exact_fit, 5) == _reference_clip(exact_fit, 5)

    exact_fit_cjk = "梦" * 5
    assert _clip_text(exact_fit_cjk, 5) == (exact_fit_cjk, 5, False)
    assert _clip_text(exact_fit_cjk, 5, estimate_tokens(exact_fit_cjk)) == (
        exact_fit_cjk,
        5,
        False,
    )

    long_text = "a" * 100  # len(text) > 4 * budget
    assert len(long_text) > 4 * 5
    expected_long = ("a" * 19 + TRUNCATION_MARKER, 5, True)
    assert _clip_text(long_text, 5) == expected_long
    assert _clip_text(long_text, 5, estimate_tokens(long_text)) == expected_long
    assert _reference_clip(long_text, 5) == expected_long


_LONG_ASCII = "long memory " * 100  # 1200 non-CJK chars -> 300 tokens
_LONG_CJK = "记忆片段" * 50  # 200 CJK chars -> 200 tokens
_LONG_MIXED = "混合 mixed 123 " * 20  # 260 chars, 40 CJK -> 95 tokens


def test_clip_text_and_estimate_tokens_golden_for_long_ascii_cjk_mixed() -> None:
    assert estimate_tokens(_LONG_ASCII) == 300
    assert estimate_tokens(_LONG_CJK) == 200
    assert estimate_tokens(_LONG_MIXED) == 95
    assert _clip_text(_LONG_ASCII, 120) == (_LONG_ASCII[:479] + TRUNCATION_MARKER, 120, True)
    assert _clip_text(_LONG_ASCII, 40) == (_LONG_ASCII[:159] + TRUNCATION_MARKER, 40, True)
    assert _clip_text(_LONG_CJK, 120) == (_LONG_CJK[:119] + TRUNCATION_MARKER, 120, True)
    assert _clip_text(_LONG_CJK, 40) == (_LONG_CJK[:39] + TRUNCATION_MARKER, 40, True)
    assert _clip_text(_LONG_MIXED, 120) == (_LONG_MIXED, 95, False)
    assert _clip_text(_LONG_MIXED, 40) == (_LONG_MIXED[:105] + TRUNCATION_MARKER, 40, True)
    for text in (_LONG_ASCII, _LONG_CJK, _LONG_MIXED):
        full = estimate_tokens(text)
        budgets = (1, 2, 3, 4, 5, 7, 10, 16, 32, 64, 120, full - 1, full, full + 1)
        for budget in budgets:
            expected = _reference_clip(text, budget)
            assert _clip_text(text, budget) == expected, (text[:20], budget)
            assert _clip_text(text, budget, full) == expected, (text[:20], budget)


def test_assemble_uses_the_shared_compiled_cjk_regex() -> None:
    assert assemble_module._CJK_RE is delta_module.CJK_RE
    assert assemble_module._MARKER_CJK == len(delta_module.CJK_RE.findall(TRUNCATION_MARKER))
    assert assemble_module._MARKER_CJK == 0
    assert assemble_module._MARKER_OTHER == len(TRUNCATION_MARKER) == 1


def test_assemble_module_body_compiles_no_cjk_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util
    import re as re_module
    import sys

    compiled: list[str] = []
    real_compile = re_module.compile

    def spy(pattern: str, *args: object, **kwargs: object) -> object:
        compiled.append(pattern)
        return real_compile(pattern, *args, **kwargs)  # type: ignore[arg-type]

    def cjk_patterns() -> list[str]:
        return [pattern for pattern in compiled if re_module.search(pattern, "梦")]

    spec = importlib.util.spec_from_file_location("_assemble_probe", assemble_module.__file__)
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "_assemble_probe", probe)
    monkeypatch.setattr(re_module, "compile", spy)
    spec.loader.exec_module(probe)
    assert probe._CJK_RE is delta_module.CJK_RE
    assert cjk_patterns() == []

    compiled.clear()
    clipped, tokens, truncated = assemble_module._clip_text("a" * 500 + "梦", 40)
    assert (clipped, tokens, truncated) == ("a" * 159 + TRUNCATION_MARKER, 40, True)
    assert cjk_patterns() == []


def test_long_entry_is_truncated_and_served_with_provenance_and_wire_fields(stack) -> None:
    text = "long memory " * 100  # 300 tokens
    _write(stack, _chunk("c_long", text, entities=("LanceDb",), session_id="sess-7", ingested_at=42.0))
    recall = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    config = AssembleConfig(top_k=3, budget_tokens=120)

    result = _assemble(stack, recall, config)

    assert [entry.id for entry in result.entries] == ["c_long"]
    entry = result.entries[0]
    assert entry.kind == "chunk"
    assert entry.truncated is True
    assert entry.original_tokens == estimate_tokens(text)
    assert entry.delivered_tokens == entry.tokens
    assert entry.delivered_tokens <= 120
    assert entry.text.endswith(TRUNCATION_MARKER)
    prefix = entry.text[: -len(TRUNCATION_MARKER)]
    assert text.startswith(prefix)
    assert estimate_tokens(entry.text) == entry.delivered_tokens
    assert estimate_tokens(text[: len(prefix) + 1] + TRUNCATION_MARKER) > 120  # longest prefix
    assert result.tokens_used == entry.delivered_tokens
    assert result.dropped_count == 0
    assert entry.session_id == "sess-7"
    assert entry.ingested_at == 42.0
    stored = stack.vector.get_chunk("c_long")
    assert stored is not None and stored.text == text

    wire_entry = MemoryService._entry_payload(entry)
    assert wire_entry["truncated"] is True
    assert wire_entry["original_tokens"] == estimate_tokens(text)
    assert wire_entry["delivered_tokens"] == entry.delivered_tokens
    assert wire_entry["id"] == "c_long"
    assert wire_entry["kind"] == "chunk"
    assert wire_entry["session_id"] == "sess-7"
    wire = object.__new__(MemoryService)._memory_payload(result)
    assert wire["entries"][0]["truncated"] is True
    assert wire["entries"][0]["original_tokens"] == estimate_tokens(text)

    assert _assemble(stack, recall, config) == result


def test_golden_long_ascii_payload_original_delivered_and_truncation(stack) -> None:
    _write(stack, _chunk("c_long_ascii", _LONG_ASCII, entities=("LanceDb",), session_id="sess-ascii"))
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=3, budget_tokens=120),
    )
    assert [entry.id for entry in result.entries] == ["c_long_ascii"]
    entry = result.entries[0]
    assert entry.original_tokens == 300
    assert entry.delivered_tokens == entry.tokens == 120
    assert entry.truncated is True
    assert entry.text == _LONG_ASCII[:479] + TRUNCATION_MARKER
    assert result.tokens_used == 120
    assert result.dropped_count == 0
    wire_entry = MemoryService._entry_payload(entry)
    assert wire_entry["original_tokens"] == 300
    assert wire_entry["delivered_tokens"] == 120
    assert wire_entry["truncated"] is True


def test_golden_long_cjk_payload_original_delivered_and_truncation(stack) -> None:
    _write(stack, _chunk("c_long_cjk", _LONG_CJK, entities=("LanceDb",), session_id="sess-cjk"))
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=3, budget_tokens=120),
    )
    assert [entry.id for entry in result.entries] == ["c_long_cjk"]
    entry = result.entries[0]
    assert entry.original_tokens == 200
    assert entry.delivered_tokens == entry.tokens == 120
    assert entry.truncated is True
    assert entry.text == _LONG_CJK[:119] + TRUNCATION_MARKER
    assert result.tokens_used == 120
    assert result.dropped_count == 0
    wire_entry = MemoryService._entry_payload(entry)
    assert wire_entry["original_tokens"] == 200
    assert wire_entry["delivered_tokens"] == 120
    assert wire_entry["truncated"] is True


def test_truncated_prefix_stays_on_multibyte_character_boundary(stack) -> None:
    text = "梦😀" * 60  # mixed 3-byte and 4-byte UTF-8 characters
    _write(stack, _chunk("c_mb", text, entities=("LanceDb",)))
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=2, budget_tokens=40),
    )
    assert [entry.id for entry in result.entries] == ["c_mb"]
    entry = result.entries[0]
    assert entry.truncated is True
    assert entry.original_tokens == estimate_tokens(text)
    assert entry.delivered_tokens <= 40
    assert entry.text.endswith(TRUNCATION_MARKER)
    prefix = entry.text[: -len(TRUNCATION_MARKER)]
    assert text.startswith(prefix)
    assert len(prefix.encode("utf-8")) > len(prefix)
    assert prefix.encode("utf-8").decode("utf-8") == prefix
    assert "\ufffd" not in entry.text
    assert entry.delivered_tokens == estimate_tokens(entry.text)


def test_min_entry_tokens_skips_below_floor_clip_and_serves_later_shorter_entry(stack) -> None:
    short_first = _pool_candidate("c_short_first", "s" * 100, score=3.0)  # 25 tokens
    long = _pool_candidate("c_long", "l" * 400, score=2.0)  # 100 tokens
    short_later = _pool_candidate("c_short_later", "t" * 40, score=1.0)  # 10 tokens
    recall = HybridRecall(candidates=[short_first, long, short_later], vector_hits=3, graph_hits=0)

    result = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=35))

    assert [entry.id for entry in result.entries] == ["c_short_first", "c_short_later"]
    assert result.entries[0].truncated is False
    assert result.entries[0].original_tokens == 25
    assert result.entries[0].delivered_tokens == 25
    assert result.entries[1].truncated is False
    assert result.entries[1].original_tokens == 10
    assert result.entries[1].delivered_tokens == 10
    assert result.tokens_used == 35
    assert result.dropped_count == 1


def test_entry_truncation_below_floor_is_dropped_and_counted(stack) -> None:
    long = _pool_candidate("c_long", "q" * 400, score=1.0)
    recall = HybridRecall(candidates=[long], vector_hits=1, graph_hits=0)

    dropped = _assemble(stack, recall, AssembleConfig(top_k=2, budget_tokens=20))
    assert dropped.entries == ()
    assert dropped.dropped_count == 1

    served = _assemble(
        stack,
        recall,
        AssembleConfig(top_k=2, budget_tokens=20, min_entry_tokens=16),
    )
    assert [entry.id for entry in served.entries] == ["c_long"]
    assert served.entries[0].truncated is True
    assert served.entries[0].original_tokens == 100
    assert served.entries[0].delivered_tokens <= 20
    assert served.dropped_count == 0


def test_untruncated_entry_reports_truncated_false_and_equal_token_fields(stack) -> None:
    candidate = _pool_candidate("c_short", "short text", score=1.0)
    result = _assemble(
        stack,
        HybridRecall(candidates=[candidate], vector_hits=1, graph_hits=0),
        AssembleConfig(top_k=2, budget_tokens=100),
    )
    entry = result.entries[0]
    assert entry.truncated is False
    assert entry.original_tokens == entry.delivered_tokens == entry.tokens == estimate_tokens("short text")
    wire_entry = MemoryService._entry_payload(entry)
    assert wire_entry["truncated"] is False
    assert wire_entry["original_tokens"] == wire_entry["delivered_tokens"] == estimate_tokens("short text")


def test_dedup_precedes_sorting_and_truncation(stack) -> None:
    long_text = "z" * 400
    candidates = [
        _pool_candidate("low", long_text, score=0.5),
        _pool_candidate("high", long_text, score=2.0),
    ]
    recall = HybridRecall(candidates=candidates, vector_hits=2, graph_hits=0)

    result = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=60))

    assert [entry.id for entry in result.entries] == ["high"]
    entry = result.entries[0]
    assert EntryFlag.DEDUP_REPRESENTATIVE in entry.flags
    assert entry.dedup_of == ("low",)
    assert entry.truncated is True
    assert entry.original_tokens == 100
    assert entry.delivered_tokens <= 60
    assert result.coverage.dedup_collapsed == 1
    assert result.dropped_count == 0


def test_conflict_group_reserves_minimum_then_allocates_remainder_in_ranked_order(stack) -> None:
    candidates = [
        _graph_candidate("g_p1", "a" * 400, score=1.0, conflict_flag=True, conflict_group="cg"),
        _graph_candidate("g_p2", "b" * 400, score=1.0, conflict_flag=True, conflict_group="cg"),
    ]
    recall = HybridRecall(candidates=candidates, vector_hits=0, graph_hits=2)

    result = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=180))

    entries = {entry.id: entry for entry in result.entries}
    assert set(entries) == {"g_p1", "g_p2"}
    for entry in entries.values():
        assert EntryFlag.CONFLICT_PAIR in entry.flags
        assert entry.conflict_group == "cg"
        assert entry.original_tokens == 100
    assert entries["g_p1"].truncated is False
    assert entries["g_p1"].delivered_tokens == 100
    assert entries["g_p2"].truncated is True
    assert entries["g_p2"].delivered_tokens == 80
    assert result.tokens_used == 180
    assert result.dropped_count == 0


def test_conflict_group_drops_whole_group_when_minimum_floor_uncovered(stack) -> None:
    candidates = [
        _graph_candidate("g_p1", "a" * 400, score=1.0, conflict_flag=True, conflict_group="cg"),
        _graph_candidate("g_p2", "b" * 400, score=1.0, conflict_flag=True, conflict_group="cg"),
    ]
    recall = HybridRecall(candidates=candidates, vector_hits=0, graph_hits=2)

    dropped = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=63))
    assert dropped.entries == ()
    assert dropped.dropped_count == 2
    assert dropped.tokens_used <= dropped.budget_tokens

    floored = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=64))
    assert sorted(entry.id for entry in floored.entries) == ["g_p1", "g_p2"]
    assert all(entry.truncated and entry.delivered_tokens == 32 for entry in floored.entries)
    assert floored.tokens_used == 64
    assert floored.tokens_used <= floored.budget_tokens
    assert floored.dropped_count == 0


def test_conflict_group_rank_follows_score_not_id_order(stack) -> None:
    candidates = [
        _graph_candidate("g_a", "a" * 400, score=1.0, conflict_flag=True, conflict_group="cg"),
        _graph_candidate("g_z", "z" * 400, score=2.0, conflict_flag=True, conflict_group="cg"),
    ]
    recall = HybridRecall(candidates=candidates, vector_hits=0, graph_hits=2)

    result = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=180))

    entries = {entry.id: entry for entry in result.entries}
    assert set(entries) == {"g_a", "g_z"}
    assert entries["g_z"].original_tokens == 100
    assert entries["g_z"].delivered_tokens == 100
    assert entries["g_z"].truncated is False
    assert entries["g_a"].original_tokens == 100
    assert entries["g_a"].delivered_tokens == 80
    assert entries["g_a"].truncated is True
    assert result.tokens_used == 180
    assert result.tokens_used <= result.budget_tokens
    assert result.dropped_count == 0


def test_conflict_group_three_members_slack_flows_by_rank(stack) -> None:
    candidates = [
        _graph_candidate("g_a", "a" * 400, score=1.0, conflict_flag=True, conflict_group="cg"),
        _graph_candidate("g_m", "m" * 400, score=2.0, conflict_flag=True, conflict_group="cg"),
        _graph_candidate("g_z", "z" * 80, score=3.0, conflict_flag=True, conflict_group="cg"),
    ]
    recall = HybridRecall(candidates=candidates, vector_hits=0, graph_hits=3)

    result = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=180))

    entries = {entry.id: entry for entry in result.entries}
    assert set(entries) == {"g_a", "g_m", "g_z"}
    assert (entries["g_z"].original_tokens, entries["g_z"].delivered_tokens) == (20, 20)
    assert entries["g_z"].truncated is False
    assert (entries["g_m"].original_tokens, entries["g_m"].delivered_tokens) == (100, 100)
    assert entries["g_m"].truncated is False
    assert (entries["g_a"].original_tokens, entries["g_a"].delivered_tokens) == (100, 60)
    assert entries["g_a"].truncated is True
    assert result.tokens_used == 180
    assert result.tokens_used <= result.budget_tokens
    assert result.dropped_count == 0


def test_conflict_short_pair_between_full_sum_and_floor_product_served_whole(stack) -> None:
    candidates = [
        _graph_candidate(
            "g_p1", "alpha bravo charlie delta", score=1.0, conflict_flag=True, conflict_group="cg"
        ),
        _graph_candidate(
            "g_p2",
            "echo foxtrot golf hotel india",
            score=1.0,
            conflict_flag=True,
            conflict_group="cg",
        ),
    ]
    recall = HybridRecall(candidates=candidates, vector_hits=0, graph_hits=2)
    budget = 20  # between sum(full costs)=15 and floor*members=64

    result = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=budget))

    entries = {entry.id: entry for entry in result.entries}
    assert set(entries) == {"g_p1", "g_p2"}
    assert (entries["g_p1"].original_tokens, entries["g_p1"].delivered_tokens) == (7, 7)
    assert entries["g_p1"].truncated is False
    assert (entries["g_p2"].original_tokens, entries["g_p2"].delivered_tokens) == (8, 8)
    assert entries["g_p2"].truncated is False
    assert all(EntryFlag.CONFLICT_PAIR in entry.flags for entry in entries.values())
    assert result.tokens_used == 15
    assert result.tokens_used <= result.budget_tokens
    assert result.dropped_count == 0


def test_conflict_group_then_candidate_post_clip_accounting(stack) -> None:
    short_pair = [
        _graph_candidate(
            "g_p1", "alpha bravo charlie delta", score=2.0, conflict_flag=True, conflict_group="cg"
        ),
        _graph_candidate(
            "g_p2",
            "echo foxtrot golf hotel india",
            score=1.9,
            conflict_flag=True,
            conflict_group="cg",
        ),
        _graph_candidate("g_next", "n" * 40, score=1.0),
    ]
    short_result = _assemble(
        stack,
        HybridRecall(candidates=short_pair, vector_hits=0, graph_hits=3),
        AssembleConfig(top_k=5, budget_tokens=40),
    )
    short_entries = {entry.id: entry for entry in short_result.entries}
    assert set(short_entries) == {"g_p1", "g_p2", "g_next"}
    assert (short_entries["g_p1"].delivered_tokens, short_entries["g_p2"].delivered_tokens) == (7, 8)
    assert short_entries["g_next"].delivered_tokens == 10
    assert short_result.tokens_used == 25
    assert short_result.tokens_used <= short_result.budget_tokens
    assert short_result.dropped_count == 0

    long_pair = [
        _graph_candidate("g_p1", "a" * 400, score=2.0, conflict_flag=True, conflict_group="cg"),
        _graph_candidate("g_p2", "b" * 400, score=1.9, conflict_flag=True, conflict_group="cg"),
        _graph_candidate("g_next", "n" * 40, score=1.0),
    ]
    clipped_result = _assemble(
        stack,
        HybridRecall(candidates=long_pair, vector_hits=0, graph_hits=3),
        AssembleConfig(top_k=5, budget_tokens=150),
    )
    clipped_entries = {entry.id: entry for entry in clipped_result.entries}
    assert set(clipped_entries) == {"g_p1", "g_p2"}
    assert clipped_entries["g_p1"].delivered_tokens == 100
    assert clipped_entries["g_p1"].truncated is False
    assert clipped_entries["g_p2"].delivered_tokens == 50
    assert clipped_entries["g_p2"].truncated is True
    assert clipped_result.tokens_used == 150
    assert clipped_result.tokens_used <= clipped_result.budget_tokens
    assert clipped_result.dropped_count == 1


def test_freshness_reselection_recomputes_clipped_costs(stack) -> None:
    stack.meta.advance_watermark(_PROFILE, TurnRange(start=0, end=5))
    stack.graph.upsert_node(_node("g_main", statement="m" * 400, entities=("LanceDb",), decay=0.9))
    stack.graph.upsert_node(_node("g_alt", statement="n" * 400, entities=("Editor",)))
    for i in range(8):
        stack.graph.upsert_node(_node(f"g_n{i}", NodeType.EPISODE, (), statement=f"neighbor fact {i}"))
        _edge(stack, "g_alt", f"g_n{i}")
    _edge(stack, "g_main", "g_alt")
    _fresh_chunk(stack)

    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=1, budget_tokens=70),
    )

    assert [entry.id for entry in result.entries] == ["g_alt"]
    entry = result.entries[0]
    assert entry.truncated is True
    assert entry.original_tokens == 100
    assert entry.delivered_tokens <= 70
    assert result.tokens_used == entry.delivered_tokens
    assert result.coverage.pending_marked == 1
    assert stack.graph.get_node("g_main").pending_consolidation is True


# ------------------------------------------------------------ exact-content dedup


def test_exact_content_dedup_frees_budget_for_distinct_target(stack) -> None:
    dedup_text = "d" * 692  # 173 tokens under the reused estimator
    target_text = "t" * 800  # 200 tokens
    candidates = [_pool_candidate(f"d{i}", dedup_text, score=1.2968) for i in range(1, 5)]
    candidates.append(_pool_candidate("target", target_text, score=0.5))
    recall = HybridRecall(candidates=candidates, vector_hits=5, graph_hits=0)

    result = _assemble(stack, recall, AssembleConfig(top_k=5, budget_tokens=800))

    ids = [entry.id for entry in result.entries]
    assert "target" in ids  # killer: the distinct item must surface before budget is spent
    assert [item for item in ids if item in {"d1", "d2", "d3", "d4"}] == ["d1"]
    assert result.tokens_used == 373
    assert result.coverage.dedup_collapsed == 3
    assert result.coverage.pool_size == 5  # pre-collapse candidate count
    assert result.dropped_count == 0
    representative = next(entry for entry in result.entries if entry.id == "d1")
    assert EntryFlag.DEDUP_REPRESENTATIVE in representative.flags
    assert representative.dedup_of == ("d2", "d3", "d4")
    assert representative.text == dedup_text
    wire_entry = MemoryService._entry_payload(representative)
    assert "dedup_of" not in wire_entry
    wire = object.__new__(MemoryService)._memory_payload(result)
    assert wire["coverage"]["dedup_collapsed"] == 3
    assert "dedup_of" not in repr(wire)


def test_dedup_keeps_highest_rank_representative(stack) -> None:
    text = "r" * 40
    candidates = [
        _pool_candidate("low", text, score=0.5),
        _pool_candidate("high", text, score=2.0),
        _pool_candidate("mid", text, score=1.0),
    ]
    recall = HybridRecall(candidates=candidates, vector_hits=3, graph_hits=0)

    result = _assemble(stack, recall)

    assert [entry.id for entry in result.entries] == ["high"]
    assert result.entries[0].dedup_of == ("mid", "low")
    assert result.coverage.dedup_collapsed == 2


# ------------------------------------------------------------ conflict pairing


def _conflict_nodes(stack: _Stack, group: str) -> None:
    stack.graph.upsert_node(
        _node(
            "g_p1", statement="prefers vim", entities=("LanceDb",), conflict_flag=True, conflict_group=group
        )
    )
    stack.graph.upsert_node(
        _node(
            "g_p2", statement="prefers emacs", entities=("LanceDb",), conflict_flag=True, conflict_group=group
        )
    )


def test_conflict_pair_returns_both_sides_marked(stack) -> None:
    _conflict_nodes(stack, "cg-vs-editor")
    result = _assemble(stack, _recall(stack, "editor memory", _query_cues(("LanceDb",))))
    entries = {entry.id: entry for entry in result.entries}
    assert set(entries) == {"g_p1", "g_p2"}
    for entry in entries.values():
        assert EntryFlag.CONFLICT_PAIR in entry.flags
        assert entry.conflict_group == "cg-vs-editor"
    assert result.dropped_count == 0


def test_conflict_pair_not_fitting_marks_omitted_sibling(stack) -> None:
    stack.graph.upsert_node(
        _node(
            "g_a",
            statement="alpha bravo charlie delta",
            entities=("LanceDb",),
            conflict_flag=True,
            conflict_group="cg-x",
        )
    )
    stack.graph.upsert_node(
        _node(
            "g_b",
            statement="echo foxtrot golf hotel india",
            entities=("LanceDb",),
            conflict_flag=True,
            conflict_group="cg-x",
        )
    )
    result = _assemble(
        stack,
        _recall(stack, "editor memory", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=1, budget_tokens=800),
    )
    assert [entry.id for entry in result.entries] == ["g_a"]
    entry = result.entries[0]
    assert EntryFlag.CONFLICT_OMITTED in entry.flags
    assert entry.conflict_group == "cg-x"
    assert result.dropped_count == 1  # the sibling is dropped, never silently


def test_conflict_pair_not_fitting_at_all_drops_whole_group(stack) -> None:
    stack.graph.upsert_node(
        _node(
            "g_a",
            statement="alpha bravo charlie delta",
            entities=("LanceDb",),
            conflict_flag=True,
            conflict_group="cg-x",
        )
    )
    stack.graph.upsert_node(
        _node(
            "g_b",
            statement="echo foxtrot golf hotel india",
            entities=("LanceDb",),
            conflict_flag=True,
            conflict_group="cg-x",
        )
    )
    tiny = estimate_tokens("alpha bravo charlie delta") // 2  # not even one member fits
    result = _assemble(
        stack,
        _recall(stack, "editor memory", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=5, budget_tokens=tiny),
    )
    assert result.entries == ()
    assert result.dropped_count == 2


def test_conflict_lone_survivor_marks_omitted_not_pair(stack) -> None:
    # Only one side shares the query cue, so the sibling never reaches the
    # pool; the survivor must not claim a pair that was never returned.
    stack.graph.upsert_node(
        _node(
            "g_win", statement="prefers vim", entities=("LanceDb",), conflict_flag=True, conflict_group="cg-x"
        )
    )
    stack.graph.upsert_node(
        _node(
            "g_lost",
            statement="prefers emacs",
            entities=("UnrelatedThing",),
            conflict_flag=True,
            conflict_group="cg-x",
        )
    )
    result = _assemble(stack, _recall(stack, "editor memory", _query_cues(("LanceDb",))))
    assert [entry.id for entry in result.entries] == ["g_win"]
    entry = result.entries[0]
    assert entry.conflict_group == "cg-x"
    assert EntryFlag.CONFLICT_OMITTED in entry.flags
    assert EntryFlag.CONFLICT_PAIR not in entry.flags
    assert result.dropped_count == 0  # the absent sibling is not a dropped drop


# ------------------------------------------------------------ freshness guard


def _freshness_stack(stack: _Stack) -> None:
    """graph-scores are fully deterministic: g_main holds the top slot until
    the guard demotes it below g_alt; f_new is the only fresh fragment."""
    stack.meta.advance_watermark(_PROFILE, TurnRange(start=0, end=5))
    stack.graph.upsert_node(
        _node("g_main", statement="alpha bravo charlie delta", entities=("LanceDb",), decay=0.9)
    )
    stack.graph.upsert_node(_node("g_alt", statement="prefers stable editor config", entities=("Editor",)))
    for i in range(8):
        stack.graph.upsert_node(_node(f"g_n{i}", NodeType.EPISODE, (), statement=f"neighbor fact {i}"))
        _edge(stack, "g_alt", f"g_n{i}")
    _edge(stack, "g_main", "g_alt")


def _fresh_chunk(stack: _Stack, chunk_id: str = "f_new") -> None:
    _write(
        stack,
        _chunk(
            chunk_id,
            "recently switched to emacs and never looked back",
            decay=0.3,
            turn_start=9,
            turn_end=10,
            ingested_at=50.0,
            entities=("LanceDb",),
        ),
    )


def test_freshness_demotion_changes_membership(stack) -> None:
    _freshness_stack(stack)
    before = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=1, budget_tokens=800),
    )
    assert [entry.id for entry in before.entries] == ["g_main"]  # cortex node holds the top slot
    _fresh_chunk(stack)
    after = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=1, budget_tokens=800),
    )
    assert [entry.id for entry in after.entries] == ["g_alt"]  # demotion dropped it out of the cut
    assert stack.graph.get_node("g_main").pending_consolidation is True
    assert stack.graph.get_node("g_alt").pending_consolidation is False
    assert after.coverage.pending_marked == 1
    assert after.coverage.fresh_evidence_chunks >= 1
    assert after.dropped_count == after.coverage.pool_size - 1


def test_freshness_marks_pending_with_demoted_score_and_evidence(stack) -> None:
    _freshness_stack(stack)
    _fresh_chunk(stack)
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=5, budget_tokens=800),
    )
    entry = next(entry for entry in result.entries if entry.id == "g_main")
    assert EntryFlag.PENDING_CONSOLIDATION in entry.flags
    assert EntryFlag.FRESH_EVIDENCE in entry.flags
    assert entry.recent_evidence == ("recently switched to emacs and never looked back",)
    assert entry.score == pytest.approx(0.8 * 0.8425, abs=1e-9)
    assert stack.graph.get_node("g_main").pending_consolidation is True


def test_freshness_evidence_capped_and_truncated(stack) -> None:
    _freshness_stack(stack)
    for i, ingested in enumerate((50.0, 40.0, 30.0)):
        _write(
            stack,
            _chunk(
                f"f{i}",
                "sample fresh fragment text for consolidation passage " * 4,
                decay=0.3,
                turn_start=9 + i,
                turn_end=10 + i,
                ingested_at=ingested,
                entities=("LanceDb",),
            ),
        )
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=5, budget_tokens=800, evidence_cap=2, evidence_max_chars=20),
    )
    entry = next(entry for entry in result.entries if entry.id == "g_main")
    assert len(entry.recent_evidence) == 2
    assert all(len(snippet) == 20 for snippet in entry.recent_evidence)
    assert result.coverage.fresh_evidence_chunks == 3


def test_freshness_fragment_count_deduped_across_rerun_passes(stack) -> None:
    # Three same-entity graph candidates force the cut to rerun (each pass
    # demotes the next candidate); the one fresh fragment must count once.
    stack.meta.advance_watermark(_PROFILE, TurnRange(start=0, end=5))
    for suffix in ("x1", "x2", "x3"):
        stack.graph.upsert_node(
            _node(f"g_{suffix}", statement=f"prefers config {suffix}", entities=("LanceDb",))
        )
    _fresh_chunk(stack)
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=2, budget_tokens=800),
    )
    assert result.coverage.fresh_evidence_chunks == 1
    assert result.coverage.pending_marked == 3
    assert result.coverage.pool_size == 3


def test_freshness_probe_excludes_consolidated_chunks(stack) -> None:
    """design/03 §4 + QA defect 1: the Freshness Guard probe targets
    UNconsolidated fragments — a chunk the dream merge marked consolidated must
    not re-surface as 'fresh unconsolidated evidence' (pending_consolidation
    marking / recent_evidence attachment), even though its turn range is past
    the watermark."""
    stack.meta.advance_watermark(_PROFILE, TurnRange(start=0, end=5))
    stack.graph.upsert_node(
        _node("g_cons", statement="prefers vim for edits", entities=("LanceDb",), decay=0.9)
    )
    _write(
        stack,
        _chunk(
            "c_cons",
            "digested fragment the dream already folded into the graph",
            decay=0.5,
            turn_start=9,
            turn_end=10,
            ingested_at=50.0,
            entities=("LanceDb",),
            consolidated=True,
        ),
    )
    result = _assemble(stack, _recall(stack, "lancedb loader", _query_cues(("LanceDb",))))
    assert result.coverage.fresh_evidence_chunks == 0  # never fresh evidence again
    assert result.coverage.pending_marked == 0
    assert stack.graph.get_node("g_cons").pending_consolidation is False
    entry = next(entry for entry in result.entries if entry.id == "g_cons")
    assert EntryFlag.PENDING_CONSOLIDATION not in entry.flags
    assert EntryFlag.FRESH_EVIDENCE not in entry.flags
    assert entry.recent_evidence == ()


def test_pre_existing_pending_flag_surfaces_without_probe(stack) -> None:
    stack.meta.advance_watermark(_PROFILE, TurnRange(start=0, end=5))
    stack.graph.upsert_node(
        _node("g_busy", statement="prefers vim", entities=("LanceDb",), pending_consolidation=True)
    )
    result = _assemble(stack, _recall(stack, "lancedb loader", _query_cues(("LanceDb",))))
    entry = next(entry for entry in result.entries if entry.id == "g_busy")
    assert EntryFlag.PENDING_CONSOLIDATION in entry.flags


# ------------------------------------------------------------ rank discipline


def _pool_candidate(
    chunk_id: str,
    text: str,
    *,
    score: float,
    rescued: bool = False,
    expired_window: bool = False,
) -> Candidate:
    breakdown = ScoreBreakdown(
        semantic=score,
        cue_overlap=0.0,
        decay_weight=0.0,
        graph_centrality=0.0,
        cooccurrence=0.0,
        total=score,
    )
    return Candidate(
        kind="chunk",
        id=chunk_id,
        source="vector",
        item=_chunk(chunk_id, text),
        score=score,
        breakdown=breakdown,
        rescued=rescued,
        expired_window=expired_window,
    )


def _graph_candidate(
    node_id: str,
    statement: str,
    *,
    score: float,
    conflict_flag: bool = False,
    conflict_group: str | None = None,
) -> Candidate:
    breakdown = ScoreBreakdown(
        semantic=0.0,
        cue_overlap=0.0,
        decay_weight=0.0,
        graph_centrality=0.0,
        cooccurrence=0.0,
        total=score,
    )
    return Candidate(
        kind="graph",
        id=node_id,
        source="graph",
        item=_node(
            node_id,
            statement=statement,
            entities=("LanceDb",),
            conflict_flag=conflict_flag,
            conflict_group=conflict_group,
        ),
        score=score,
        breakdown=breakdown,
    )


def test_rank_discipline_surfaces_in_served_order(stack) -> None:
    """design/09 §3.5 at the serving surface: the assembler re-applies the
    retriever's rank discipline, so a rescued candidate with the highest fused
    score still renders after lower-scored normal candidates."""
    strong_rescued = _pool_candidate("c_rescued", "rescued pin text", score=2.0, rescued=True)
    modest_normal = _pool_candidate("c_normal", "normal memory text", score=1.0)
    recall = HybridRecall(candidates=[strong_rescued, modest_normal], vector_hits=2, graph_hits=0)

    result = _assemble(stack, recall)

    ids = [entry.id for entry in result.entries]
    assert ids == ["c_normal", "c_rescued"]
    assert EntryFlag.RESCUED in result.entries[1].flags
    assert result.entries[1].score == pytest.approx(2.0)


def test_top_k_truncation_never_drops_normal_for_rescued(stack) -> None:
    """Truncation inherits discipline: with a single slot the normal candidate
    keeps it and the higher-scoring rescued one is the honest drop."""
    strong_rescued = _pool_candidate("c_rescued", "rescued pin text", score=2.0, rescued=True)
    modest_normal = _pool_candidate("c_normal", "normal memory text", score=1.0)
    recall = HybridRecall(candidates=[strong_rescued, modest_normal], vector_hits=2, graph_hits=0)

    result = _assemble(stack, recall, AssembleConfig(top_k=1))

    assert [entry.id for entry in result.entries] == ["c_normal"]
    assert result.dropped_count == 1


# ------------------------------------------------- expired-window tier (PRD-281)


def test_expired_window_ranks_last_at_the_serving_surface(stack) -> None:
    """PRD-281 D04 tier at the serving surface: an expired-window candidate
    renders after every candidate without an expired window, regardless of its
    fused score — admission and rendering order both inherit the tier."""
    expired_high = _pool_candidate("c_expired", "expired constraint text", score=3.0, expired_window=True)
    fresh_low = _pool_candidate("c_fresh", "fresh memory text", score=1.0)
    recall = HybridRecall(candidates=[expired_high, fresh_low], vector_hits=2, graph_hits=0)

    result = _assemble(stack, recall)

    assert [entry.id for entry in result.entries] == ["c_fresh", "c_expired"]


def test_expired_window_truncation_drops_expired_first(stack) -> None:
    """Truncation inherits the tier: with a single slot the fresh candidate
    keeps it and the higher-scoring expired one is the honest drop."""
    expired_high = _pool_candidate("c_expired", "expired constraint text", score=3.0, expired_window=True)
    fresh_low = _pool_candidate("c_fresh", "fresh memory text", score=1.0)
    recall = HybridRecall(candidates=[expired_high, fresh_low], vector_hits=2, graph_hits=0)

    result = _assemble(stack, recall, AssembleConfig(top_k=1))

    assert [entry.id for entry in result.entries] == ["c_fresh"]
    assert result.dropped_count == 1


def test_revised_rescue_discipline_with_expired_window(stack) -> None:
    """Revised rescue discipline (PRD-281 tier key freeze): admission order is
    (expired_window, rescued, ...) — non-rescued fresh first, then rescued pins
    (presumed currently valid), then expired constraints, expired-rescued last."""
    normal = _pool_candidate("c_normal", "normal memory text", score=1.0)
    rescued = _pool_candidate("c_rescued", "rescued pin text", score=9.0, rescued=True)
    expired = _pool_candidate("c_expired", "expired constraint text", score=9.0, expired_window=True)
    expired_rescued = _pool_candidate(
        "c_expired_rescued", "expired pin text", score=9.0, rescued=True, expired_window=True
    )
    recall = HybridRecall(candidates=[expired_rescued, expired, rescued, normal], vector_hits=4, graph_hits=0)

    result = _assemble(stack, recall)

    assert [entry.id for entry in result.entries] == [
        "c_normal",
        "c_rescued",
        "c_expired",
        "c_expired_rescued",
    ]


# ------------------------------------------------------------ honest empty


def test_honest_empty_reports_coverage(stack) -> None:
    result = _assemble(stack, _recall(stack, "nothing here", _query_cues(("Nope",))))
    assert result.entries == ()
    assert result.dropped_count == 0
    assert result.tokens_used == 0
    assert isinstance(result.coverage, CoverageReport)
    assert result.coverage.pool_size == 0
    assert result.coverage.vector_hits == 0
    assert result.coverage.graph_hits == 0
    assert result.coverage.profile_chunks == 0
    assert result.coverage.watermark is None
    assert result.coverage.floor_dropped == 0


def test_floor_dropped_is_reported_in_coverage(stack) -> None:
    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0, floor_dropped=7)
    result = _assemble(stack, recall)
    assert result.entries == ()
    assert result.dropped_count == 0
    assert result.tokens_used == 0
    assert result.budget_tokens == 800
    assert result.coverage.vector_hits == 0
    assert result.coverage.floor_dropped == 7


def test_honest_empty_when_everything_dropped(stack) -> None:
    _write(stack, _chunk("c_big", "x" * 400, entities=("LanceDb",)))
    result = _assemble(
        stack,
        _recall(stack, "lancedb loader", _query_cues(("LanceDb",))),
        AssembleConfig(top_k=5, budget_tokens=10),
    )
    assert result.entries == ()
    assert result.dropped_count == 1
    assert result.coverage.pool_size == 1


def _coverage_count(
    stack: _Stack,
    profile: str,
    recall: HybridRecall,
    *,
    vector_store: object | None = None,
) -> int:
    assembled = Assembler().assemble(
        recall,
        profile_id=profile,
        meta_store=stack.meta,
        vector_store=stack.vector if vector_store is None else vector_store,
        graph_store=stack.graph,
    )
    return assembled.coverage.profile_chunks


def test_profile_chunk_count_matches_profile_foreign_empty_and_after_insert(stack) -> None:
    _write(stack, _chunk("c_a1", "first alice fragment"))
    _write(stack, _chunk("c_a2", "second alice fragment"))
    _write(stack, _chunk("c_b1", "only bob fragment", profile="bob"))
    alice = ChunkFilter(profile_id=_PROFILE)
    bob = ChunkFilter(profile_id="bob")
    carol = ChunkFilter(profile_id="carol")

    listing_before = stack.vector.list_chunks(alice, Page(0, 10))
    assert stack.vector.count_chunks(alice) == 2
    assert stack.vector.count_chunks(bob) == 1
    assert stack.vector.count_chunks(carol) == 0
    assert stack.vector.list_chunks(alice, Page(0, 10)).total == listing_before.total == 2
    assert stack.vector.list_chunks(bob, Page(0, 10)).total == 1

    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0)
    assert _coverage_count(stack, _PROFILE, recall) == 2
    assert _coverage_count(stack, "bob", recall) == 1
    assert _coverage_count(stack, "carol", recall) == 0

    _write(stack, _chunk("c_a3", "third alice fragment"))
    assert stack.vector.count_chunks(alice) == 3
    assert stack.vector.count_chunks(bob) == 1
    assert _coverage_count(stack, _PROFILE, recall) == 3
    assert _coverage_count(stack, "bob", recall) == 1
    assert stack.vector.list_chunks(alice, Page(0, 10)).total == 3


def _forbid(*args, **kwargs):
    raise AssertionError("profile count must not materialize a page")


def test_profile_chunk_count_skips_page_materialization(stack, monkeypatch) -> None:
    _write(stack, _chunk("c_a1", "first stored fragment"))
    _write(stack, _chunk("c_a2", "second stored fragment"))
    _write(stack, _chunk("c_b1", "foreign stored fragment", profile="bob"))
    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0)
    monkeypatch.setattr(stack.vector, "list_chunks", _forbid)
    monkeypatch.setattr(stack.vector, "_stamps", _forbid)
    monkeypatch.setattr(stack.vector._table, "search", _forbid)

    assert _coverage_count(stack, _PROFILE, recall) == 2
    assert _coverage_count(stack, "carol", recall) == 0


_MISSING = object()


class _LegacyVectorStore:
    info = LanceDbEmbeddedStore.info

    def __init__(self, total: int, count_chunks_attr: object = _MISSING) -> None:
        self.total = total
        self.calls: list[tuple[ChunkFilter, Page]] = []
        if count_chunks_attr is not _MISSING:
            self.count_chunks = count_chunks_attr

    def list_chunks(self, chunk_filter: ChunkFilter, page: Page) -> types.SimpleNamespace:
        self.calls.append((chunk_filter, page))
        return types.SimpleNamespace(total=self.total, items=[], offset=page.offset, limit=page.limit)


class _CountingVectorStore:
    """A driver-like inner store advertising the optional exact-count capability."""

    info = LanceDbEmbeddedStore.info

    def __init__(self, total: int, *, error: Exception | None = None) -> None:
        self.total = total
        self.error = error
        self.count_filters: list[ChunkFilter] = []

    def count_chunks(self, chunk_filter: ChunkFilter) -> int:
        self.count_filters.append(chunk_filter)
        if self.error is not None:
            raise self.error
        return self.total

    def list_chunks(self, chunk_filter, page):
        raise AssertionError("profile count must stand in for listing")


def test_profile_chunk_count_legacy_store_probes_single_row_page(stack) -> None:
    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0)
    for legacy in (
        _LegacyVectorStore(total=4),
        _LegacyVectorStore(total=4, count_chunks_attr=None),
    ):
        assert _coverage_count(stack, _PROFILE, recall, vector_store=legacy) == 4
        assert len(legacy.calls) == 1
        chunk_filter, page = legacy.calls[0]
        assert chunk_filter.profile_id == _PROFILE
        assert page == Page(0, 1)


def test_profile_chunk_count_failure_propagates_without_fallback(stack, monkeypatch) -> None:
    def _failing_count(*args, **kwargs):
        raise RuntimeError("profile count failed")

    def _unexpected_listing(*args, **kwargs):
        raise AssertionError("list_chunks must not stand in for a failing count")

    monkeypatch.setattr(stack.vector, "count_chunks", _failing_count, raising=False)
    monkeypatch.setattr(stack.vector, "list_chunks", _unexpected_listing)
    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0)

    with pytest.raises(RuntimeError, match="profile count failed"):
        _coverage_count(stack, _PROFILE, recall)


def test_profile_chunk_count_legacy_listing_failure_propagates(stack) -> None:
    class _FailingLegacyStore:
        def list_chunks(self, chunk_filter, page):
            raise RuntimeError("legacy listing failed")

    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0)

    with pytest.raises(RuntimeError, match="legacy listing failed"):
        _coverage_count(stack, _PROFILE, recall, vector_store=_FailingLegacyStore())


def test_profile_chunk_count_reaches_inner_count_through_the_score_seam(stack, monkeypatch) -> None:
    inner = _CountingVectorStore(5)
    reader = ScoreReader(inner, stack.scores)
    monkeypatch.setattr(reader, "list_chunks", _forbid)
    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0)

    assert _coverage_count(stack, _PROFILE, recall, vector_store=reader) == 5
    assert inner.count_filters == [ChunkFilter(profile_id=_PROFILE)]


def test_profile_chunk_count_falls_back_through_the_score_seam_when_inner_cannot_count(stack) -> None:
    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0)
    for legacy in (
        _LegacyVectorStore(total=4),
        _LegacyVectorStore(total=4, count_chunks_attr=None),
        _LegacyVectorStore(total=4, count_chunks_attr=9),
    ):
        reader = ScoreReader(legacy, stack.scores)
        assert _coverage_count(stack, _PROFILE, recall, vector_store=reader) == 4
        assert legacy.calls == [(ChunkFilter(profile_id=_PROFILE), Page(0, 1))]


def test_profile_chunk_count_inner_failure_propagates_through_the_score_seam(stack, monkeypatch) -> None:
    inner = _CountingVectorStore(5, error=RuntimeError("inner count failed"))
    reader = ScoreReader(inner, stack.scores)
    monkeypatch.setattr(reader, "list_chunks", _forbid)
    recall = HybridRecall(candidates=[], vector_hits=0, graph_hits=0)

    with pytest.raises(RuntimeError, match="inner count failed"):
        _coverage_count(stack, _PROFILE, recall, vector_store=reader)
    assert inner.count_filters == [ChunkFilter(profile_id=_PROFILE)]


# ------------------------------------------------------------ determinism


def test_identical_inputs_identical_package(stack) -> None:
    _conflict_nodes(stack, "cg-vs-editor")
    _freshness_stack(stack)
    recall = _recall(stack, "lancedb loader", _query_cues(("LanceDb",)))
    first = _assemble(stack, recall)
    second = _assemble(stack, recall)
    assert first == second
    assert [entry.id for entry in first.entries] == [entry.id for entry in second.entries]


# ------------------------------------------------------------ entry provenance


def test_chunk_entries_carry_verbatim_session_and_ingested_at(stack) -> None:
    _write(stack, _chunk("c_src", "session provenance fact", session_id="sess-9", ingested_at=42.0))
    result = _assemble(stack, _recall(stack, "session provenance", _query_cues(("LanceDb",))))
    entry = next(entry for entry in result.entries if entry.kind == "chunk")
    assert entry.session_id == "sess-9"
    assert entry.ingested_at == 42.0
    assert entry.valid_from is None


def test_graph_entries_carry_null_session_provenance_with_valid_from(stack) -> None:
    """Graph nodes aggregate many sessions: their source attribution stays the
    honest null instead of borrowing the node's updated_at as an ingest time,
    while the version chain's assertion-time valid_from is served as a fact."""
    stack.graph.upsert_node(_node("g_src", statement="graph conclusion", entities=("LanceDb",)))
    stored = stack.graph.get_node("g_src")
    assert stored is not None
    result = _assemble(stack, _recall(stack, "graph conclusion", _query_cues(("LanceDb",))))
    entry = next(entry for entry in result.entries if entry.kind == "graph")
    assert entry.session_id is None
    assert entry.ingested_at is None
    assert entry.valid_from == pytest.approx(stored.valid_from)


def test_assembled_entry_defaults_provenance_to_null() -> None:
    entry = AssembledEntry(kind="chunk", id="c", source="s", text="t", score=1.0, tokens=1, flags=())
    assert entry.session_id is None
    assert entry.ingested_at is None
    assert entry.valid_from is None
    assert entry.asserted_by is None
    assert entry.needs_reconcile is False


def test_chunk_entries_carry_asserted_by_and_needs_reconcile(stack) -> None:
    """R2 provenance-trust: a chunk entry surfaces who asserted it and the
    storage needs_reconcile flag (additive provenance on the assembled entry)."""
    cid = "c_prov"
    _write(stack, _chunk(cid, "reconcile provenance fact", entities=("LanceDb",), session_id="sess-9"))
    stack.vector.update_chunk_state([cid], needs_reconcile=True)
    result = _assemble(stack, _recall(stack, "reconcile provenance fact", _query_cues(("LanceDb",))))
    entry = next(entry for entry in result.entries if entry.kind == "chunk" and entry.id == cid)
    assert entry.asserted_by == "test-model"
    assert entry.needs_reconcile is True


# ------------------------------------------------------------ read-side conflict flag


def _read_conflict_nodes(
    stack: _Stack,
    a_id: str,
    a_statement: str,
    b_id: str,
    b_statement: str,
    *,
    entity: str = "LanceDb",
) -> None:
    stack.graph.upsert_node(_node(a_id, statement=a_statement, entities=(entity,)))
    stack.graph.upsert_node(_node(b_id, statement=b_statement, entities=(entity,)))


def test_read_conflict_flags_pair_as_reciprocal_evidence_pointers(stack) -> None:
    _read_conflict_nodes(
        stack,
        "rc_a",
        "Alice was born in berlin",
        "rc_b",
        "Alice was born in paris",
    )
    result = _assemble(stack, _recall(stack, "alice birthplace", _query_cues(("LanceDb",))))
    entries = {entry.id: entry for entry in result.entries}
    assert set(entries) == {"rc_a", "rc_b"}
    for entry in entries.values():
        assert EntryFlag.READ_CONFLICT in entry.flags
    ga, gb = stack.graph.get_node("rc_a"), stack.graph.get_node("rc_b")
    assert ga is not None and gb is not None
    assert ga.read_conflict_id == "rc_b"
    assert gb.read_conflict_id == "rc_a"


def test_read_conflict_raises_without_mutating_confidence_or_text(stack) -> None:
    _read_conflict_nodes(
        stack,
        "rc_a",
        "Alice was born in berlin",
        "rc_b",
        "Alice was born in paris",
    )
    before_a = stack.graph.get_node("rc_a")
    before_b = stack.graph.get_node("rc_b")
    assert before_a is not None and before_b is not None
    pre_conf_a = before_a.confidence
    pre_conf_b = before_b.confidence
    pre_text_a = before_a.props["statement"]
    pre_text_b = before_b.props["statement"]

    _assemble(stack, _recall(stack, "alice birthplace", _query_cues(("LanceDb",))))

    after_a = stack.graph.get_node("rc_a")
    after_b = stack.graph.get_node("rc_b")
    assert after_a is not None and after_b is not None
    assert after_a.confidence == pre_conf_a
    assert after_b.confidence == pre_conf_b
    assert after_a.props["statement"] == pre_text_a
    assert after_b.props["statement"] == pre_text_b


def test_read_conflict_under_flags_ambiguous_or_identical_statements(stack) -> None:
    # Dissimilar facts about the same entity are complementary, not a
    # contradiction: below the frame-similarity floor, no flag.
    _read_conflict_nodes(
        stack,
        "rc_c",
        "Alice is a software engineer",
        "rc_d",
        "Alice enjoys classical opera",
    )
    result = _assemble(stack, _recall(stack, "alice profile", _query_cues(("LanceDb",))))
    assert not any(EntryFlag.READ_CONFLICT in entry.flags for entry in result.entries)
    assert stack.graph.get_node("rc_c").read_conflict_id is None
    assert stack.graph.get_node("rc_d").read_conflict_id is None

    # Identical statements agree (a near-duplicate, not a contradiction): no flag.
    _read_conflict_nodes(
        stack,
        "rc_e",
        "Alice pronouns are they them",
        "rc_f",
        "Alice pronouns are they them",
    )
    result = _assemble(stack, _recall(stack, "alice pronouns", _query_cues(("LanceDb",))))
    assert not any(EntryFlag.READ_CONFLICT in entry.flags for entry in result.entries)
    assert stack.graph.get_node("rc_e").read_conflict_id is None
    assert stack.graph.get_node("rc_f").read_conflict_id is None


# ------------------------------------------------- read-conflict boundary families
#
# The QA-flagged regions: near-identical agreements (tense, typo, date-update)
# must NEVER be flagged even though character similarity is high; divergent
# opposite assertions (city/year/name, explicit negation) MUST be flagged even
# when they share a wording frame. The detector keys on token divergence, not on
# raw character overlap.

_NEAR_AGREEMENT = [
    # (id, statement_a, statement_b, entity) — the shared subject is the entity.
    ("na_tense", "Alice lives in Rome", "Alice lived in Rome", "Alice"),
    ("na_typo", "Alice moved to Paris in 2019", "Alice mosved to Paris in 2019", "Alice"),
    ("na_date", "Alice was born in 1985", "Alice was born in 1987", "Alice"),
]

_DIVERGENT_OPPOSITE = [
    # (id, statement_a, statement_b, entity) — the shared subject is the entity.
    (
        "dv_city",
        "Alice grew up in London, England",
        "Alice grew up in Paris, France",
        "Alice",
    ),
    (
        "dv_year",
        "Bob was born in 1985",
        "Bob was born in 2001",
        "Bob",
    ),
    (
        "dv_name",
        "Carol's current name is Carol Smith",
        "Carol's current name is Carol Jones",
        "Carol",
    ),
    (
        "dv_negation",
        "Dana enjoys classical opera",
        "Dana does not enjoy classical opera",
        "Dana",
    ),
]


def test_read_conflict_near_agreement_family_never_flags(stack) -> None:
    for node_id, text_a, text_b, entity in _NEAR_AGREEMENT:
        a_id, b_id = f"{node_id}_a", f"{node_id}_b"
        _read_conflict_nodes(stack, a_id, text_a, b_id, text_b, entity=entity)
        result = _assemble(stack, _recall(stack, "alice fact", _query_cues((entity,))))
        entries = {entry.id: entry for entry in result.entries}
        assert {a_id, b_id} <= set(entries), (text_a, text_b)
        for entry in entries.values():
            assert EntryFlag.READ_CONFLICT not in entry.flags, (text_a, text_b)
        _assert_unflagged(stack, a_id)
        _assert_unflagged(stack, b_id)


def test_read_conflict_divergent_opposite_family_flags(stack) -> None:
    for node_id, text_a, text_b, entity in _DIVERGENT_OPPOSITE:
        a_id, b_id = f"{node_id}_a", f"{node_id}_b"
        _read_conflict_nodes(stack, a_id, text_a, b_id, text_b, entity=entity)
        result = _assemble(stack, _recall(stack, "alice fact", _query_cues((entity,))))
        entries = {entry.id: entry for entry in result.entries}
        assert {a_id, b_id} <= set(entries), (text_a, text_b)
        for entry in entries.values():
            assert EntryFlag.READ_CONFLICT in entry.flags, (text_a, text_b)
        _assert_reciprocal(stack, a_id, b_id)


def test_read_conflict_year_divergence_flags_with_subject_entity(stack) -> None:
    # Regression: when the shared subject (Alice) is registered as the node's
    # entity, the divergent value pair must still flag — the subject mention
    # stays in the frame comparison, so "born" + "Alice" form the shared frame
    # and 1985/2001 read as a same-frame value divergence.
    _read_conflict_nodes(
        stack,
        "rdv_a",
        "Alice was born in 1985",
        "rdv_b",
        "Alice was born in 2001",
        entity="Alice",
    )
    result = _assemble(stack, _recall(stack, "alice fact", _query_cues(("Alice",))))
    entries = {entry.id: entry for entry in result.entries}
    assert {"rdv_a", "rdv_b"} <= set(entries)
    for entry in entries.values():
        assert EntryFlag.READ_CONFLICT in entry.flags
    _assert_reciprocal(stack, "rdv_a", "rdv_b")


def test_read_conflict_contrast_is_mutation_sensitive(stack) -> None:
    # The SAME one-token edit: a char-similar (tense/typo) variant must NOT flag,
    # a char-distinct divergent value variant MUST. Proves the detector keys on
    # lexical divergence, not on pair membership or a similarity band.
    _read_conflict_nodes(
        stack,
        "ct_a",
        "Alice lives in Rome",
        "ct_b",
        "Alice lived in Rome",
        entity="CueContrast",
    )
    result = _assemble(stack, _recall(stack, "alice fact", _query_cues(("CueContrast",))))
    assert {e.id for e in result.entries} >= {"ct_a", "ct_b"}
    assert not any(EntryFlag.READ_CONFLICT in e.flags for e in result.entries)

    _read_conflict_nodes(
        stack,
        "cv_a",
        "Alice lives in Rome",
        "cv_b",
        "Alice lives in Paris",
        entity="CueContrast2",
    )
    result = _assemble(stack, _recall(stack, "alice fact", _query_cues(("CueContrast2",))))
    assert {e.id for e in result.entries} >= {"cv_a", "cv_b"}
    for entry in result.entries:
        if entry.id in {"cv_a", "cv_b"}:
            assert EntryFlag.READ_CONFLICT in entry.flags
    _assert_reciprocal(stack, "cv_a", "cv_b")


def test_read_conflict_stopword_entity_subject_force_kept_flags(stack) -> None:
    # Regression: an entity that collides with a STOPWORD (e.g. "Will") is a real
    # subject mention; it must stay in the content surface. Dropping it would
    # collapse a same-frame value divergence ("lives in Rome"/"lives in Paris")
    # down to a single bare predicate token and hide the contradiction.
    _read_conflict_nodes(
        stack,
        "sw_a",
        "Will lives in Rome",
        "sw_b",
        "Will lives in Paris",
        entity="Will",
    )
    result = _assemble(stack, _recall(stack, "will location", _query_cues(("Will",))))
    entries = {entry.id: entry for entry in result.entries}
    assert {"sw_a", "sw_b"} <= set(entries)
    for entry in entries.values():
        assert EntryFlag.READ_CONFLICT in entry.flags
    _assert_reciprocal(stack, "sw_a", "sw_b")


def test_read_conflict_stopword_entity_near_agreement_never_flags(stack) -> None:
    # A stopword-colliding subject must not turn tense/typo/date corrections
    # into contradictions once it is force-kept in the frame.
    cases = [
        ("sw_na", "Will lives in Rome", "Will lived in Rome"),
        ("sw_ty", "Will moved to Paris in 2019", "Will mosved to Paris in 2019"),
        ("sw_dt", "Will was born in 1985", "Will was born in 1987"),
    ]
    for prefix, text_a, text_b in cases:
        a_id, b_id = f"{prefix}_a", f"{prefix}_b"
        _read_conflict_nodes(stack, a_id, text_a, b_id, text_b, entity="Will")
        result = _assemble(stack, _recall(stack, "will fact", _query_cues(("Will",))))
        entries = {entry.id: entry for entry in result.entries}
        assert {a_id, b_id} <= set(entries), (text_a, text_b)
        assert not any(EntryFlag.READ_CONFLICT in entry.flags for entry in result.entries), (text_a, text_b)
        _assert_unflagged(stack, a_id)
        _assert_unflagged(stack, b_id)


def test_read_conflict_stopword_entity_complementary_never_flags(stack) -> None:
    # A lone shared subject mention stays complementary even when it names a
    # stopword: only the subject is force-kept, other stopwords still drop.
    _read_conflict_nodes(
        stack,
        "sw_c_a",
        "Will is a software engineer",
        "sw_c_b",
        "Will enjoys classical opera",
        entity="Will",
    )
    result = _assemble(stack, _recall(stack, "will profile", _query_cues(("Will",))))
    assert not any(EntryFlag.READ_CONFLICT in entry.flags for entry in result.entries)
    _assert_unflagged(stack, "sw_c_a")
    _assert_unflagged(stack, "sw_c_b")


def _assert_unflagged(stack: _Stack, node_id: str) -> None:
    node = stack.graph.get_node(node_id)
    assert node is not None and node.read_conflict_id is None, node_id


def _assert_reciprocal(stack: _Stack, a_id: str, b_id: str) -> None:
    a, b = stack.graph.get_node(a_id), stack.graph.get_node(b_id)
    assert a is not None and b is not None
    assert a.read_conflict_id == b_id, a_id
    assert b.read_conflict_id == a_id, b_id

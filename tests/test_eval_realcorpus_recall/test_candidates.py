"""Cross-turn candidate generation and overlap covariates."""

from __future__ import annotations

import pytest

from mnemoseed_local.eval.realcorpus_recall import candidates
from mnemoseed_local.eval.realcorpus_recall.candidates import (
    MAX_CUE_CHARS,
    ChunkView,
    CrossTurnCandidate,
    entity_set,
    enumerate_cross_turn_candidates,
    extract_user_prompt,
    overlap_covariate,
    validate_candidate_order,
)
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun


def _rule8_chunks() -> list[ChunkView]:
    return [
        ChunkView("a1", "s1", 0, 0, "user: zeta alpha\nassistant: ok"),
        ChunkView("b2", "s1", 2, 2, "user: omega beta gamma\nassistant: ok"),
        ChunkView("c3", "s1", 4, 4, "user: zeta alpha omega beta\nassistant: ok"),
    ]


def _ids(candidates_: list[CrossTurnCandidate]) -> list[tuple[str, str]]:
    return [(c.target_chunk_id, c.cue_chunk_id) for c in candidates_]


def test_enumeration_is_identity_order() -> None:
    got = enumerate_cross_turn_candidates(_rule8_chunks())
    expected = [("a1", "b2"), ("a1", "c3"), ("b2", "c3")]
    assert _ids(got) == expected
    assert all(c.status == "selected" for c in got)
    assert [c.cue_text for c in got] == ["omega beta gamma", "zeta alpha omega beta", "zeta alpha omega beta"]
    assert all(c.qid == "" for c in got)


def test_overlap_ordered_list_rejected() -> None:
    chunks = _rule8_chunks()
    overlap_ordered = [
        CrossTurnCandidate(
            target_chunk_id="a1", cue_chunk_id="c3", cue_text="zeta alpha omega beta", status="selected"
        ),
        CrossTurnCandidate(
            target_chunk_id="b2", cue_chunk_id="c3", cue_text="zeta alpha omega beta", status="selected"
        ),
        CrossTurnCandidate(
            target_chunk_id="a1", cue_chunk_id="b2", cue_text="omega beta gamma", status="selected"
        ),
    ]
    with pytest.raises(InvalidRun):
        validate_candidate_order(overlap_ordered, chunks)


def test_overlap_filter_not_applied() -> None:
    chunks = _rule8_chunks()
    overlap_filtered = [
        CrossTurnCandidate(
            target_chunk_id="a1", cue_chunk_id="c3", cue_text="zeta alpha omega beta", status="selected"
        ),
        CrossTurnCandidate(
            target_chunk_id="b2", cue_chunk_id="c3", cue_text="zeta alpha omega beta", status="selected"
        ),
    ]
    with pytest.raises(InvalidRun):
        validate_candidate_order(overlap_filtered, chunks)


def test_validate_candidate_order_accepts_mandated_and_ignores_qid() -> None:
    chunks = _rule8_chunks()
    got = enumerate_cross_turn_candidates(chunks)
    stamped = [
        CrossTurnCandidate(
            qid=f"Q-{index}",
            target_chunk_id=c.target_chunk_id,
            cue_chunk_id=c.cue_chunk_id,
            cue_text=c.cue_text,
            status=c.status,
        )
        for index, c in enumerate(got)
    ]
    assert validate_candidate_order(stamped, chunks) is None


def test_validate_candidate_order_rejects_text_drift() -> None:
    chunks = _rule8_chunks()
    got = enumerate_cross_turn_candidates(chunks)
    got[0] = CrossTurnCandidate(
        target_chunk_id=got[0].target_chunk_id,
        cue_chunk_id=got[0].cue_chunk_id,
        cue_text="paraphrased",
        status=got[0].status,
    )
    with pytest.raises(InvalidRun):
        validate_candidate_order(got, chunks)


def test_adjacent_excluded_by_default() -> None:
    chunks = [
        ChunkView("c3", "s1", 4, 4, "user: first prompt\nassistant: ok"),
        ChunkView("c4", "s1", 5, 5, "user: second prompt\nassistant: ok"),
    ]
    got = enumerate_cross_turn_candidates(chunks)
    ids = _ids(got)
    assert ("c3", "c4") not in ids


def test_adjacent_included_when_requested() -> None:
    chunks = [
        ChunkView("c3", "s1", 4, 4, "user: first prompt\nassistant: ok"),
        ChunkView("c4", "s1", 5, 5, "user: second prompt\nassistant: ok"),
    ]
    got = enumerate_cross_turn_candidates(chunks, exclude_adjacent=False)
    assert ("c3", "c4") in _ids(got)
    validate_candidate_order(got, chunks, exclude_adjacent=False)


def test_assistant_only_chunk_skipped() -> None:
    chunks = [
        ChunkView("a1", "s1", 0, 0, "user: first prompt\nassistant: ok"),
        ChunkView("x2", "s1", 2, 2, "assistant: ok"),
        ChunkView("y3", "s1", 4, 4, "user: third prompt\nassistant: ok"),
    ]
    got = enumerate_cross_turn_candidates(chunks)
    assert not any(c.cue_chunk_id == "x2" for c in got)
    assert any(c.target_chunk_id == "x2" for c in got)


def test_over_long_cue_marked_truncated() -> None:
    long_prompt = "x" * 2001
    exact_prompt = "y" * 2000
    chunks = [
        ChunkView("t1", "s1", 0, 0, "user: target prompt\nassistant: ok"),
        ChunkView("c2", "s1", 2, 2, f"user: {long_prompt}\nassistant: ok"),
        ChunkView("d3", "s1", 4, 4, f"user: {exact_prompt}\nassistant: ok"),
    ]
    got = enumerate_cross_turn_candidates(chunks)
    long_c = next(c for c in got if c.cue_chunk_id == "c2" and c.target_chunk_id == "t1")
    exact_c = next(c for c in got if c.cue_chunk_id == "d3" and c.target_chunk_id == "t1")
    assert long_c.status == "truncated" and len(long_c.cue_text) == 2001
    assert exact_c.status == "selected" and len(exact_c.cue_text) == 2000
    assert MAX_CUE_CHARS == 2000


def test_folded_turn_gap_handling() -> None:
    chunks = [
        ChunkView("t3", "s1", 3, 3, "user: earlier prompt\nassistant: ok"),
        ChunkView("c4", "s1", 4, 4, "user: adjacent prompt\nassistant: ok"),
        ChunkView("c5", "s1", 5, 5, "user: folded gap prompt\nassistant: ok"),
    ]
    ids = _ids(enumerate_cross_turn_candidates(chunks))
    assert ("t3", "c5") in ids
    assert ("t3", "c4") not in ids


def test_entity_set_extracts_backticked_ascii_identifier() -> None:
    assert entity_set("please fix `generate_notes` now") == frozenset({"generate_notes"})
    assert entity_set("请修改 `generate_notes` 函数") == frozenset({"请修改", "generate_notes", "函数"})


def test_entity_set_uses_nfkc_entity_text() -> None:
    assert entity_set("`Ｇｅｎｅｒａｔｅ_Ｎｏｔｅｓ`") == frozenset({"Generate_Notes"})
    assert entity_set("") == frozenset()


def test_extract_user_prompt_rules() -> None:
    assert extract_user_prompt("user: hello\nassistant: hi") == "hello"
    assert extract_user_prompt("user: hello") == "hello"
    assert extract_user_prompt("assistant: hi") is None
    assert extract_user_prompt("user: a\nassistant: b\nassistant: c") == "a"


def test_overlap_covariate_values() -> None:
    chunks = {c.chunk_id: c for c in _rule8_chunks()}
    got = enumerate_cross_turn_candidates(_rule8_chunks())
    values = {}
    for c in got:
        key = (c.target_chunk_id, c.cue_chunk_id)
        values[key] = overlap_covariate(
            c.cue_text,
            chunks[c.target_chunk_id].text,
            entity_set(c.cue_text),
            entity_set(chunks[c.target_chunk_id].text),
        )
    assert values[("a1", "b2")] == {
        "cue_in_target": False,
        "char5_jaccard": pytest.approx(0.0, abs=1e-12),
        "entity_overlap": 0.0,
    }
    assert values[("a1", "c3")]["char5_jaccard"] == pytest.approx(0.172414, abs=1e-6)
    assert values[("b2", "c3")]["char5_jaccard"] == pytest.approx(0.147059, abs=1e-6)
    assert all(v["cue_in_target"] is False for v in values.values())
    assert all(v["entity_overlap"] == 0.0 for v in values.values())


def test_overlap_covariate_cue_in_target_and_empty_entities() -> None:
    assert (
        overlap_covariate("zeta alpha", "user: zeta alpha\nassistant: ok", set(), set())["cue_in_target"]
        is True
    )
    assert overlap_covariate("  ", "user: zeta\nassistant: ok", set(), set())["cue_in_target"] is False
    assert overlap_covariate("a", "b", [], [])["entity_overlap"] == 0.0
    assert overlap_covariate("a", "b", ["x"], [])["entity_overlap"] == 0.0
    assert overlap_covariate("a", "b", ["x"], ["x"])["entity_overlap"] == 1.0
    assert overlap_covariate("a", "b", ["x", "y"], ["y"])["entity_overlap"] == 0.5


def test_enumeration_and_validation_never_call_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("overlap_covariate must not be called")

    monkeypatch.setattr(candidates, "overlap_covariate", _boom)
    chunks = _rule8_chunks()
    got = enumerate_cross_turn_candidates(chunks)
    assert validate_candidate_order(got, chunks) is None

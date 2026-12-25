from __future__ import annotations

import json
from pathlib import Path

import pytest
from bench_support import FakeEmbedder, make_entry

from mnemoseed_local.eval.benchmarks import longmemeval
from mnemoseed_local.eval.benchmarks.cache import EvalEmbeddingCache
from mnemoseed_local.eval.benchmarks.errors import DatasetError
from mnemoseed_local.eval.benchmarks.metrics import score_retrieval


def test_parse_entries_validates_longmemeval_shape(tmp_path: Path) -> None:
    entry = make_entry(
        "cc06de0d",
        "where is alpha",
        [("s1", [("user", "alpha"), ("assistant", "ok")])],
        ["s1"],
    )
    path = tmp_path / "data.json"
    path.write_text(json.dumps([entry]), encoding="utf-8")
    parsed = longmemeval.load_entries(path)
    assert len(parsed) == 1
    assert parsed[0].qid == "cc06de0d"
    assert parsed[0].question == "where is alpha"
    assert parsed[0].question_type == "single-session-user"
    assert parsed[0].answer_session_ids == ("s1",)
    assert parsed[0].session_ids == ("s1",)

    bad = dict(entry)
    bad["haystack_session_ids"] = ["s1", "s2"]
    path.write_text(json.dumps([bad]), encoding="utf-8")
    with pytest.raises(DatasetError):
        longmemeval.load_entries(path)

    path.write_text("{}", encoding="utf-8")
    with pytest.raises(DatasetError):
        longmemeval.load_entries(path)

    path.write_text("[", encoding="utf-8")
    with pytest.raises(DatasetError):
        longmemeval.load_entries(path)


def test_build_session_corpus_joins_user_turns_and_drops_sessions_without_user_turns() -> None:
    entry = make_entry(
        "q1",
        "q",
        [
            ("s1", [("user", "first user turn"), ("assistant", "reply"), ("user", "second user turn")]),
            ("s2", [("assistant", "only assistant")]),
            ("s3", [("system", "system turn")]),
            ("s4", [("user", "other user turn")]),
        ],
        ["s1"],
    )
    parsed = longmemeval.parse_entries([entry])[0]
    corpus = longmemeval.build_session_corpus(parsed)
    assert [doc.session_id for doc in corpus] == ["s1", "s4"]
    assert corpus[0].text == "first user turn\nsecond user turn"
    assert corpus[1].text == "other user turn"


def test_retrieve_r1_uses_candidate_depth_fifty_and_reports_scores() -> None:
    sessions = []
    vectors: dict[str, list[float]] = {"find the needle": [1.0, 0.0]}
    for index in range(60):
        text = f"doc number {index}"
        sessions.append((f"s{index:02d}", [("user", text)]))
        vectors[text] = [float(60 - index), 1.0]
    entry = make_entry("q1", "find the needle", sessions, ["s55"])
    parsed = longmemeval.parse_entries([entry])[0]
    embedder = FakeEmbedder(vectors, strict_vectors=True)

    result = longmemeval.retrieve_r1(parsed, embedder, candidate_depth=50)
    assert len(result.served_ids) == 50
    assert result.corpus_size == 60
    assert result.candidate_depth == 50
    assert result.dropped_sessions == 0
    assert result.served_ids[0] == "s00"
    assert "s55" not in result.served_ids
    assert len(result.scores) == 50
    assert result.scores == tuple(sorted(result.scores, reverse=True))
    scores = score_retrieval(result.served_ids, parsed.answer_session_ids)
    assert scores["session_recall_any@5"] == 0.0
    assert scores["session_recall_any@10"] == 0.0
    assert scores["binary_ndcg@10"] == 0.0


def test_retrieve_r1_scores_ranked_answer_and_abs_as_ordinary() -> None:
    entry = make_entry(
        "6456829e_abs",
        "where",
        [
            ("s1", [("user", "noise")]),
            ("s2", [("user", "answer")]),
            ("s3", [("user", "more noise")]),
        ],
        ["s2"],
    )
    parsed = longmemeval.parse_entries([entry])[0]
    embedder = FakeEmbedder(
        {"where": [1.0, 0.0], "noise": [1.0, 0.0], "answer": [0.8, 0.6], "more noise": [0.0, 1.0]},
        strict_vectors=True,
    )
    result = longmemeval.retrieve_r1(parsed, embedder)
    assert result.served_ids == ("s1", "s2", "s3")
    assert result.hit_rank == 2
    scores = score_retrieval(result.served_ids, parsed.answer_session_ids)
    assert scores["session_recall_any@5"] == 1.0
    assert scores["binary_ndcg@10"] == pytest.approx(1.0 / 1.584962500721156)


def test_retrieve_r1_preserves_mixed_case_session_text_and_query(tmp_path: Path) -> None:
    entry = make_entry(
        "Mixed_Case_Q",
        "Where Is Alpha?",
        [
            (
                "s1",
                [
                    ("user", "Alpha Is HERE"),
                    ("assistant", "ignored reply"),
                    ("user", "Second User Turn"),
                ],
            ),
            ("s2", [("user", "Beta NOISE")]),
        ],
        ["s1"],
    )
    parsed = longmemeval.parse_entries([entry])[0]
    corpus = longmemeval.build_session_corpus(parsed)
    assert corpus[0].text == "Alpha Is HERE\nSecond User Turn"
    assert corpus[1].text == "Beta NOISE"
    embedder = FakeEmbedder(
        {
            "Where Is Alpha?": [1.0, 0.0],
            "Alpha Is HERE\nSecond User Turn": [1.0, 0.0],
            "Beta NOISE": [0.0, 1.0],
        },
        strict_vectors=True,
    )
    cache = EvalEmbeddingCache(
        embedder,
        cache_dir=tmp_path / "cache",
        embedder_model_version="fake@0123456789abcdef",
        driver="fake",
        pooling="mean",
        dtype="float32",
        tokenizer_identity="fake-tokenizer",
        truncation=False,
        max_length=64,
    )
    result = longmemeval.retrieve_r1(parsed, cache)
    assert result.served_ids == ("s1", "s2")
    assert "Where Is Alpha?" in embedder.texts_seen()
    assert "Alpha Is HERE\nSecond User Turn" in embedder.texts_seen()
    assert "where is alpha?" not in embedder.texts_seen()


def test_retrieve_r1_is_fresh_per_question() -> None:
    first = make_entry(
        "q1",
        "first query",
        [("shared-id", [("user", "first doc")]), ("only-first", [("user", "noise one")])],
        ["shared-id"],
    )
    second = make_entry(
        "q2",
        "second query",
        [("shared-id", [("user", "second doc")]), ("only-second", [("user", "noise two")])],
        ["shared-id"],
    )
    parsed = longmemeval.parse_entries([first, second])
    embedder = FakeEmbedder(
        {
            "first query": [1.0, 0.0],
            "second query": [1.0, 0.0],
            "first doc": [1.0, 0.0],
            "noise one": [0.0, 1.0],
            "second doc": [1.0, 0.0],
            "noise two": [0.0, 1.0],
        },
        strict_vectors=True,
    )
    one = longmemeval.retrieve_r1(parsed[0], embedder)
    two = longmemeval.retrieve_r1(parsed[1], embedder)
    assert one.served_ids == ("shared-id", "only-first")
    assert two.served_ids == ("shared-id", "only-second")
    assert "only-first" not in two.served_ids
    assert "only-second" not in one.served_ids

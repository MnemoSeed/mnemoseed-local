from __future__ import annotations

import math

import pytest

from mnemoseed_local.eval.benchmarks import metrics


def test_session_recall_any_checks_any_answer_id_in_top_k() -> None:
    served = ["noise-1", "answer-a", "noise-2", "answer-b"]
    assert metrics.session_recall_any(served, ["answer-a"], 5) == 1.0
    assert metrics.session_recall_any(served, ["answer-b"], 5) == 1.0
    assert metrics.session_recall_any(served, ["answer-b"], 2) == 0.0
    assert metrics.session_recall_any(served, ["answer-b"], 4) == 1.0
    assert metrics.session_recall_any(served, ["missing"], 5) == 0.0
    assert metrics.session_recall_any(served, ["answer-b", "missing"], 4) == 1.0
    assert metrics.session_recall_any(served, [], 5) == 0.0
    assert metrics.session_recall_any([], ["answer-a"], 5) == 0.0


def test_binary_ndcg_matches_binary_gain_formula() -> None:
    served = ["noise", "answer", "noise-2", "noise-3"]
    assert metrics.binary_ndcg(["answer", "noise"], ["answer"], 10) == pytest.approx(1.0)
    assert metrics.binary_ndcg(served, ["answer"], 10) == pytest.approx(1.0 / math.log2(3))
    assert metrics.binary_ndcg(served, ["answer"], 1) == pytest.approx(0.0)
    assert metrics.binary_ndcg(["noise"], ["answer"], 10) == 0.0
    assert metrics.binary_ndcg(served, [], 10) == 0.0


def test_binary_ndcg_handles_multiple_answers_like_reference() -> None:
    served = ["a", "noise", "b", "noise-2"]
    expected_two_hits = (1.0 + 1.0 / math.log2(4)) / (1.0 + 1.0 / math.log2(3))
    assert metrics.binary_ndcg(served, ["a", "b"], 10) == pytest.approx(expected_two_hits)
    only_one = (1.0 / math.log2(4)) / 1.0
    assert metrics.binary_ndcg(served, ["b", "missing"], 10) == pytest.approx(only_one)
    both_at_front = ["b", "a", "noise"]
    assert metrics.binary_ndcg(both_at_front, ["a", "b"], 10) == pytest.approx(1.0)


def test_abs_question_is_scored_as_ordinary_retrieval() -> None:
    served = ["noise", "abs-answer"]
    normal = metrics.score_retrieval(served, ["abs-answer"])
    assert metrics.score_retrieval(served, ["abs-answer"]) == normal
    assert normal["session_recall_any@5"] == 1.0
    assert normal["session_recall_any@10"] == 1.0
    assert normal["binary_ndcg@10"] == pytest.approx(1.0 / math.log2(3))


def test_score_retrieval_reports_reference_metric_keys() -> None:
    scores = metrics.score_retrieval(["answer", "noise"], ["answer"])
    assert scores == {
        "session_recall_any@5": 1.0,
        "session_recall_any@10": 1.0,
        "binary_ndcg@10": 1.0,
    }

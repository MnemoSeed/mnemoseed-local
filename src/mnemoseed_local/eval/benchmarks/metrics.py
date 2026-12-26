"""Reference retrieval metrics for external memory benchmarks."""

from __future__ import annotations

import math
from collections.abc import Sequence

DEFAULT_KS = (5, 10)
NDCG_K = 10
DEFAULT_METRICS = ("session_recall_any@5", "session_recall_any@10", "binary_ndcg@10")
EVIDENCE_METRIC_PREFIX = "evidence_fraction@"


def _dcg(relevances: Sequence[float]) -> float:
    score = 0.0
    for index, relevance in enumerate(relevances):
        score += relevance / math.log2(index + 2)
    return score


def session_recall_any(served_ids: Sequence[str], answer_session_ids: Sequence[str], k: int) -> float:
    if k <= 0:
        return 0.0
    answers = frozenset(answer_session_ids)
    top = set(served_ids[:k])
    return 1.0 if answers & top else 0.0


def binary_ndcg(served_ids: Sequence[str], answer_session_ids: Sequence[str], k: int) -> float:
    if k <= 0:
        return 0.0
    answers = frozenset(answer_session_ids)
    relevances = [1.0 if session_id in answers else 0.0 for session_id in served_ids[:k]]
    ideal = sorted(relevances, reverse=True)
    idcg = _dcg(ideal)
    if idcg == 0.0:
        return 0.0
    return _dcg(relevances) / idcg


def score_retrieval(
    served_ids: Sequence[str],
    answer_session_ids: Sequence[str],
    *,
    ks: Sequence[int] = DEFAULT_KS,
    ndcg_k: int = NDCG_K,
) -> dict[str, float]:
    scores = {f"session_recall_any@{k}": session_recall_any(served_ids, answer_session_ids, k) for k in ks}
    scores[f"binary_ndcg@{ndcg_k}"] = binary_ndcg(served_ids, answer_session_ids, ndcg_k)
    return scores


def evidence_metric_name(top_k: int) -> str:
    return f"{EVIDENCE_METRIC_PREFIX}{top_k}"


def evidence_fraction(served_ids: Sequence[str], evidence_ids: Sequence[str]) -> float:
    """Fraction of unique evidence ids retrieved; empty evidence counts 1.0."""
    evidence = frozenset(evidence_ids)
    if not evidence:
        return 1.0
    served = frozenset(served_ids)
    found = sum(1 for evidence_id in evidence if evidence_id in served)
    return found / len(evidence)

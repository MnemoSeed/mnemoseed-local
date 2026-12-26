"""S5 eval mirrors follow the product candidate-width default instead of a literal."""

from __future__ import annotations

from mnemoseed_local.eval import corpus_latency_profile, read_path_parity, read_path_stages
from mnemoseed_local.retrieve.hybrid import HybridConfig


def test_read_path_parity_top_k_comes_from_the_hybrid_config() -> None:
    assert HybridConfig().vector_top_k == 24
    assert read_path_parity._TOP_K == HybridConfig().vector_top_k


def test_read_path_stages_top_k_comes_from_the_hybrid_config() -> None:
    assert read_path_stages._TOP_K == HybridConfig().vector_top_k


def test_corpus_latency_profile_vector_top_k_comes_from_the_hybrid_config() -> None:
    assert corpus_latency_profile._VECTOR_TOP_K == HybridConfig().vector_top_k

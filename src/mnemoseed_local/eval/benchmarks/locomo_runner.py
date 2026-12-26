"""LoCoMo Mode R R1 protocol arm runner."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from mnemoseed_local.eval.benchmarks import locomo, runner
from mnemoseed_local.eval.benchmarks.datasets import VerifiedDataset, select_split
from mnemoseed_local.eval.benchmarks.errors import BenchmarkError, DatasetError, UnsupportedBenchmarkError
from mnemoseed_local.eval.benchmarks.metrics import evidence_metric_name
from mnemoseed_local.eval.benchmarks.models import EmbedderIdentity
from mnemoseed_local.eval.benchmarks.runner import EmbedderProvider, RunRequest


def requested_granularity(request: RunRequest) -> str:
    granularity = request.granularity or locomo.HEADLINE_GRANULARITY
    locomo.validate_granularity(granularity)
    return granularity


def requested_top_k(request: RunRequest) -> int:
    top_k = request.top_k if request.top_k is not None else locomo.HEADLINE_TOP_K
    if top_k < 1:
        raise BenchmarkError("top_k must be a positive integer")
    return top_k


class LocomoR1Adapter:
    benchmark = "locomo"
    reference_protocol = locomo.REFERENCE_PROTOCOL
    reference_embedder = locomo.REFERENCE_EMBEDDER
    verify_double_pass = True
    now_basis = runner.NOW_BASIS_R1

    def validate(self, request: RunRequest) -> None:
        if request.benchmark != self.benchmark:
            raise UnsupportedBenchmarkError(f"unsupported benchmark: {request.benchmark}")
        if request.arm != "r1":
            raise UnsupportedBenchmarkError(f"unsupported arm: {request.arm}")
        if request.split == "clean-held-out":
            raise DatasetError(
                "LoCoMo has no clean-held-out split; contamination caveat applies to LongMemEval only"
            )
        if request.split not in locomo.SPLIT_NAMES:
            raise DatasetError(f"unknown split: {request.split}")
        requested_granularity(request)
        requested_top_k(request)

    def select(self, verified: VerifiedDataset, request: RunRequest) -> tuple[runner.R1Question, ...]:
        samples = locomo.load_samples(verified.path)
        questions = locomo.all_questions(samples)
        selected_qids = select_split(request.split, [question.qid for question in questions], verified.split)
        selected = frozenset(selected_qids)
        samples_by_id = {sample.sample_id: sample for sample in samples}
        granularity = requested_granularity(request)
        return tuple(
            runner.R1Question(
                qid=question.qid,
                question=question.question,
                unit=samples_by_id[question.sample_id],
                native=question,
                item_static={
                    "sample_id": question.sample_id,
                    "category": question.category,
                    "granularity": granularity,
                    "evidence_ids": list(question.evidence),
                },
            )
            for question in questions
            if question.qid in selected
        )

    def retrieve(self, question: runner.R1Question, embedder: Any, request: RunRequest) -> runner.R1Retrieval:
        retrieval = locomo.retrieve_r1(
            question.unit,
            question.native,
            embedder,
            granularity=requested_granularity(request),
            top_k=requested_top_k(request),
        )
        return runner.R1Retrieval(
            served_ids=retrieval.served_ids,
            scores=retrieval.scores,
            corpus_size=retrieval.corpus_size,
            dropped_sessions=0,
            hit_rank=retrieval.hit_rank,
        )

    def metrics_for(
        self, question: runner.R1Question, retrieval: runner.R1Retrieval, request: RunRequest
    ) -> tuple[int | None, dict[str, float]]:
        return locomo.score_question(
            question.native,
            retrieval.served_ids,
            granularity=requested_granularity(request),
            top_k=requested_top_k(request),
        )

    def metric_keys(self, request: RunRequest) -> tuple[str, ...]:
        return (evidence_metric_name(requested_top_k(request)),)

    def retrieval_params(
        self,
        identity: EmbedderIdentity,
        request: RunRequest,
        questions: Sequence[runner.R1Question],
    ) -> dict[str, Any]:
        granularity = requested_granularity(request)
        top_k = requested_top_k(request)
        return {
            "granularity": granularity,
            "top_k": top_k,
            "candidate_depth": top_k,
            "non_headline": top_k != locomo.HEADLINE_TOP_K,
            "reference_top_k_aligned": top_k == locomo.HEADLINE_TOP_K,
            "budget": None,
            "floor": None,
            "similarity": runner.SIMILARITY_R1,
            "pooling": identity.pooling,
            "max_length": identity.max_length,
            "metric": locomo.metric_disclosure(top_k),
            "reference_headline": locomo.reference_headline(),
            "split_caveat": locomo.split_caveat(),
            "empty_evidence": locomo.empty_evidence_disclosure([question.native for question in questions]),
            "determinism_double_pass": self.verify_double_pass,
            "non_headline_semantics": locomo.NON_HEADLINE_SEMANTICS,
        }

    def per_category_of(self) -> Callable[[Mapping[str, Any]], str] | None:
        return lambda item: f"category-{item['category']}"


def run_locomo_retrieval(
    request: RunRequest,
    *,
    embedder_provider: EmbedderProvider | None = None,
) -> dict[str, Any]:
    return runner.run_retrieval_with_adapter(
        request,
        LocomoR1Adapter(),
        embedder_provider=embedder_provider,
    )

"""Mode R R1 protocol arm engine with resume support and result envelopes."""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from mnemoseed_local.eval.benchmarks import cost, envelope, journal, longmemeval, schema, telemetry
from mnemoseed_local.eval.benchmarks.cache import EvalEmbeddingCache
from mnemoseed_local.eval.benchmarks.datasets import (
    DEFAULT_MANIFEST_PATH,
    SPLIT_NAMES,
    VerifiedDataset,
    select_split,
    verify_dataset,
)
from mnemoseed_local.eval.benchmarks.errors import (
    BenchmarkError,
    DatasetError,
    ModelCacheError,
    UnsupportedBenchmarkError,
)
from mnemoseed_local.eval.benchmarks.hashing import canonical_json, sha256_text
from mnemoseed_local.eval.benchmarks.isolation import (
    BenchHome,
    benchmark_home,
    default_live_home,
    validate_bench_output,
    validate_bench_temp_root,
)
from mnemoseed_local.eval.benchmarks.metrics import (
    DEFAULT_KS,
    DEFAULT_METRICS,
    NDCG_K,
    score_retrieval,
)
from mnemoseed_local.eval.benchmarks.models import EmbedderIdentity, product_provider
from mnemoseed_local.eval.realcorpus_recall.manifest import tested_code_revision

CANDIDATE_DEPTH = longmemeval.CANDIDATE_DEPTH
NOW_BASIS_R1 = "not_applicable"
SIMILARITY_R1 = "cosine_exact"

EmbedderProvider = Callable[[BenchHome], tuple[Any, EmbedderIdentity]]


class ModelCacheRequest(Protocol):
    @property
    def model_cache_dir(self) -> Path | None: ...


@dataclass(frozen=True)
class RunRequest:
    dataset_path: Path
    out_path: Path
    manifest_path: Path = DEFAULT_MANIFEST_PATH
    benchmark: str = "longmemeval"
    mode: str = "retrieval"
    arm: str = "r1"
    split: str = "dev"
    limit: int | None = None
    resume: bool = False
    temp_root: Path | None = None
    model_cache_dir: Path | None = None
    cache_dir: Path | None = None
    live_home: Path | None = None
    code_revision: str | None = None
    matched_k: int = 10
    granularity: str | None = None
    top_k: int | None = None


@dataclass(frozen=True)
class R1Question:
    qid: str
    question: str
    unit: Any
    native: Any
    item_static: Mapping[str, Any]


@dataclass(frozen=True)
class R1Retrieval:
    served_ids: tuple[str, ...]
    scores: tuple[float, ...]
    corpus_size: int
    dropped_sessions: int
    hit_rank: int | None


class RetrievalAdapter(Protocol):
    benchmark: str
    reference_protocol: str
    reference_embedder: str
    verify_double_pass: bool
    now_basis: str

    def validate(self, request: RunRequest) -> None: ...

    def select(self, verified: VerifiedDataset, request: RunRequest) -> tuple[R1Question, ...]: ...

    def retrieve(self, question: R1Question, embedder: Any, request: RunRequest) -> R1Retrieval: ...

    def metrics_for(
        self, question: R1Question, retrieval: R1Retrieval, request: RunRequest
    ) -> tuple[int | None, dict[str, float]]: ...

    def metric_keys(self, request: RunRequest) -> tuple[str, ...]: ...

    def retrieval_params(
        self,
        identity: EmbedderIdentity,
        request: RunRequest,
        questions: Sequence[R1Question],
    ) -> dict[str, Any]: ...

    def per_category_of(self) -> Callable[[Mapping[str, Any]], str] | None: ...


def default_temp_root() -> Path:
    value = os.environ.get("MNEMOSEED_BENCH_TEMP", "").strip()
    if value:
        return Path(value)
    return Path(tempfile.gettempdir()) / "mnemoseed-benchmarks" / "temp"


def default_cache_root() -> Path:
    value = os.environ.get("MNEMOSEED_BENCH_CACHE", "").strip()
    if value:
        return Path(value)
    return Path(tempfile.gettempdir()) / "mnemoseed-benchmarks"


def resolve_model_cache(request: ModelCacheRequest) -> Path:
    if request.model_cache_dir is not None:
        return Path(request.model_cache_dir)
    value = os.environ.get("MNEMOSEED_BENCH_MODEL_CACHE", "").strip()
    if value:
        return Path(value)
    raise ModelCacheError(
        "explicit model cache directory required via --model-cache or MNEMOSEED_BENCH_MODEL_CACHE"
    )


def _validate_common_request(request: RunRequest) -> None:
    if request.mode != "retrieval":
        raise UnsupportedBenchmarkError(f"unsupported mode: {request.mode}")
    if request.limit is not None and request.limit < 1:
        raise BenchmarkError("limit must be a positive integer")
    if request.code_revision is not None and not request.code_revision.strip():
        raise BenchmarkError("code_revision must be non-empty when provided")


def _longmemeval_retrieval_params(identity: EmbedderIdentity) -> dict[str, Any]:
    return {
        "granularity": "session",
        "top_k": list(DEFAULT_KS),
        "ndcg_k": NDCG_K,
        "candidate_depth": CANDIDATE_DEPTH,
        "budget": None,
        "floor": None,
        "similarity": SIMILARITY_R1,
        "pooling": identity.pooling,
        "max_length": identity.max_length,
    }


class _LongMemEvalR1Adapter:
    benchmark = "longmemeval"
    reference_protocol = longmemeval.REFERENCE_PROTOCOL
    reference_embedder = longmemeval.REFERENCE_EMBEDDER
    verify_double_pass = False
    now_basis = NOW_BASIS_R1

    def validate(self, request: RunRequest) -> None:
        if request.benchmark != self.benchmark:
            raise UnsupportedBenchmarkError(f"unsupported benchmark: {request.benchmark}")
        if request.arm != "r1":
            raise UnsupportedBenchmarkError(f"unsupported arm: {request.arm}")
        if request.split not in SPLIT_NAMES:
            raise DatasetError(f"unknown split: {request.split}")
        if request.granularity is not None:
            raise UnsupportedBenchmarkError("granularity override applies to LoCoMo arms only")
        if request.top_k is not None:
            raise UnsupportedBenchmarkError("top_k override applies to LoCoMo arms only")

    def select(self, verified: VerifiedDataset, request: RunRequest) -> tuple[R1Question, ...]:
        entries = longmemeval.load_entries(verified.path)
        selected_qids = select_split(request.split, [entry.qid for entry in entries], verified.split)
        selected = frozenset(selected_qids)
        return tuple(
            R1Question(
                qid=entry.qid,
                question=entry.question,
                unit=entry,
                native=entry,
                item_static={
                    "question_type": entry.question_type,
                    "answer_session_ids": list(entry.answer_session_ids),
                },
            )
            for entry in entries
            if entry.qid in selected
        )

    def retrieve(self, question: R1Question, embedder: Any, request: RunRequest) -> R1Retrieval:
        retrieval = longmemeval.retrieve_r1(question.unit, embedder, candidate_depth=CANDIDATE_DEPTH)
        return R1Retrieval(
            served_ids=retrieval.served_ids,
            scores=retrieval.scores,
            corpus_size=retrieval.corpus_size,
            dropped_sessions=retrieval.dropped_sessions,
            hit_rank=retrieval.hit_rank,
        )

    def metrics_for(
        self, question: R1Question, retrieval: R1Retrieval, request: RunRequest
    ) -> tuple[int | None, dict[str, float]]:
        answers = question.item_static["answer_session_ids"]
        scores = score_retrieval(
            retrieval.served_ids,
            list(answers),
            ks=DEFAULT_KS,
            ndcg_k=NDCG_K,
        )
        return retrieval.hit_rank, scores

    def metric_keys(self, request: RunRequest) -> tuple[str, ...]:
        return DEFAULT_METRICS

    def retrieval_params(
        self,
        identity: EmbedderIdentity,
        request: RunRequest,
        questions: Sequence[R1Question],
    ) -> dict[str, Any]:
        return _longmemeval_retrieval_params(identity)

    def per_category_of(self) -> Callable[[Mapping[str, Any]], str] | None:
        return None


def _config_digest(
    *,
    request: RunRequest,
    adapter: RetrievalAdapter,
    dataset_id: str,
    dataset_revision: str,
    dataset_sha256: str,
    split_sha256: str,
    identity: EmbedderIdentity,
    retrieval_params: Mapping[str, Any],
    code_revision: str,
) -> str:
    payload = {
        "benchmark": request.benchmark,
        "mode": request.mode,
        "arm": request.arm,
        "dataset": dataset_id,
        "dataset_revision": dataset_revision,
        "dataset_sha256": dataset_sha256,
        "split": request.split,
        "split_sha256": split_sha256,
        "code_revision": code_revision,
        "embedder_model_version": identity.embedder_model_version,
        "embedding_identity": envelope.embedding_identity_dict(identity),
        "fusion_weights_digest": None,
        "retrieval_params": dict(retrieval_params),
        "reference_protocol": adapter.reference_protocol,
        "reference_embedder": adapter.reference_embedder,
        "now_basis": adapter.now_basis,
        "harness_version": schema.HARNESS_VERSION,
    }
    return sha256_text(canonical_json(payload))


def _item_from_retrieval(
    question: R1Question,
    retrieval: R1Retrieval,
    hit_rank: int | None,
    scores: Mapping[str, float],
    latency_ms: float,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "qid": question.qid,
        "served_ids": list(retrieval.served_ids),
        "hit_rank": hit_rank,
        "metrics": dict(scores),
        "corpus_size": retrieval.corpus_size,
        "dropped_sessions": retrieval.dropped_sessions,
        "fallback_matches": 0,
        "latency_ms": latency_ms,
        "judge": None,
        "tokens_used": None,
        "floor_dropped": 0,
        "returned_count": len(retrieval.served_ids),
    }
    item.update(question.item_static)
    return item


def _double_pass_digest(
    adapter: RetrievalAdapter,
    questions: Sequence[R1Question],
    first_items: Sequence[Mapping[str, Any]],
    embedder: Any,
    request: RunRequest,
) -> str:
    """Recompute pending retrievals directly on the provider embedder and compare digests."""
    second_items: list[dict[str, Any]] = []
    for question in questions:
        retrieval = adapter.retrieve(question, embedder, request)
        hit_rank, scores = adapter.metrics_for(question, retrieval, request)
        second_items.append(_item_from_retrieval(question, retrieval, hit_rank, scores, 0.0))
    first = schema.determinism_digest(first_items)
    second = schema.determinism_digest(second_items)
    if first != second:
        raise BenchmarkError(f"R1 double-pass digest mismatch: {first} != {second}")
    return second


def run_retrieval_with_adapter(
    request: RunRequest,
    adapter: RetrievalAdapter,
    *,
    embedder_provider: EmbedderProvider | None = None,
) -> dict[str, Any]:
    run_started = time.perf_counter()
    _validate_common_request(request)
    adapter.validate(request)
    provider = product_provider if embedder_provider is None else embedder_provider
    live_home = request.live_home if request.live_home is not None else default_live_home()
    temp_root = request.temp_root if request.temp_root is not None else default_temp_root()
    cache_root = (
        Path(request.cache_dir) if request.cache_dir is not None else default_cache_root() / "embeddings"
    )
    model_cache = resolve_model_cache(request)
    out_path = Path(request.out_path)
    manifest_path = Path(request.manifest_path)
    dataset_path = Path(request.dataset_path)

    validate_bench_output(
        out_path,
        live_home=live_home,
        protected=(manifest_path, dataset_path),
    )
    if out_path.exists():
        if not request.resume and out_path.stat().st_size > 0:
            raise BenchmarkError(f"output exists; pass --resume to append: {out_path}")
    verified = verify_dataset(request.benchmark, dataset_path, manifest_path=manifest_path)
    questions = adapter.select(verified, request)
    if request.limit is not None:
        questions = questions[: request.limit]
    if not questions:
        raise DatasetError(f"split {request.split} selects no questions")
    selected_qids = [question.qid for question in questions]
    sample_digest = journal.sample_digest(selected_qids)
    validate_bench_temp_root(temp_root, live_home=live_home)
    validate_bench_temp_root(cache_root, live_home=live_home)
    revision = verified.pin.revision
    dataset_sha = verified.pin.sha256
    license_name = verified.pin.license
    if revision is None or dataset_sha is None or license_name is None:
        raise DatasetError("verified dataset entry lacks pinned provenance fields")
    code_revision = request.code_revision if request.code_revision is not None else tested_code_revision()

    with benchmark_home(
        temp_root=temp_root,
        model_cache_dir=model_cache,
        live_home=live_home,
    ) as home:
        raw_embedder, identity = provider(home)
        cache = EvalEmbeddingCache(
            raw_embedder,
            cache_dir=cache_root,
            embedder_model_version=identity.embedder_model_version,
            driver=identity.driver,
            pooling=identity.pooling,
            dtype=identity.dtype,
            tokenizer_identity=identity.tokenizer_identity,
            truncation=identity.truncation,
            max_length=identity.max_length,
            task_prefix=identity.task_prefix,
        )
        retrieval_params = adapter.retrieval_params(identity, request, questions)
        metric_keys = adapter.metric_keys(request)
        config_digest = _config_digest(
            request=request,
            adapter=adapter,
            dataset_id=verified.pin.dataset_id,
            dataset_revision=revision,
            dataset_sha256=dataset_sha,
            split_sha256=verified.split_sha256,
            identity=identity,
            retrieval_params=retrieval_params,
            code_revision=code_revision,
        )
        resumed = (
            journal.resume_items(out_path, config_digest=config_digest, selected_qids=selected_qids)
            if request.resume
            else {}
        )
        run_id = uuid.uuid4().hex
        items: list[dict[str, Any]] = []
        new_latencies: list[float] = []
        pending_questions: list[R1Question] = []
        pending_items: list[dict[str, Any]] = []
        failure: Exception | None = None
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("a", encoding="utf-8", newline="\n") as handle:
            try:
                for question in questions:
                    prior = resumed.get(question.qid)
                    if prior is not None:
                        items.append(prior)
                        continue
                    started = time.perf_counter()
                    retrieval = adapter.retrieve(question, cache, request)
                    latency_ms = (time.perf_counter() - started) * 1000.0
                    hit_rank, scores = adapter.metrics_for(question, retrieval, request)
                    item = _item_from_retrieval(question, retrieval, hit_rank, scores, latency_ms)
                    items.append(item)
                    new_latencies.append(latency_ms)
                    pending_questions.append(question)
                    pending_items.append(item)
                    journal.append_line(
                        handle,
                        {
                            "record": "item",
                            "config_digest": config_digest,
                            "run_id": run_id,
                            "timestamp": telemetry.utc_now_iso(),
                            "item": item,
                        },
                    )
                if adapter.verify_double_pass and pending_questions:
                    _double_pass_digest(adapter, pending_questions, pending_items, raw_embedder, request)
            except Exception as exc:
                failure = exc
            status = "partial" if failure is not None else "complete"
            cache_stats = cache.stats_snapshot()
            cost_rows = cost.build_cost_rows(
                cold_cache_build_ms=float(cache_stats["miss_ms"]),
                cold_cache_misses=int(cache_stats["misses"]),
                warm_r1_ms=sum(new_latencies),
                warm_items=len(new_latencies),
            )
            result = envelope.build_result(
                request=request,
                run_id=run_id,
                dataset_id=verified.pin.dataset_id,
                dataset_revision=revision,
                dataset_sha256=dataset_sha,
                license_name=license_name,
                split_sha256=verified.split_sha256,
                config_digest=config_digest,
                identity=identity,
                retrieval_params=retrieval_params,
                now_basis=adapter.now_basis,
                sample_digest=sample_digest,
                items=items,
                cache_stats=cache_stats,
                latency_ms=(time.perf_counter() - run_started) * 1000.0,
                rss_mb=telemetry.current_rss_mb(),
                cost_rows=cost_rows,
                status=status,
                code_revision=code_revision,
                reference_protocol=adapter.reference_protocol,
                reference_embedder=adapter.reference_embedder,
                metric_keys=metric_keys,
                per_category_of=adapter.per_category_of(),
            )
            schema.validate_result(result)
            journal.append_line(handle, result)
        if failure is not None:
            raise BenchmarkError(f"run incomplete: {failure}") from failure
        return result


def run_retrieval(
    request: RunRequest,
    *,
    embedder_provider: EmbedderProvider | None = None,
) -> dict[str, Any]:
    return run_retrieval_with_adapter(
        request,
        _LongMemEvalR1Adapter(),
        embedder_provider=embedder_provider,
    )

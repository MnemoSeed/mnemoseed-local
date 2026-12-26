"""LongMemEval Mode R R1 runner with resume support and result envelopes."""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.benchmarks import cost, envelope, journal, longmemeval, schema, telemetry
from mnemoseed_local.eval.benchmarks.cache import EvalEmbeddingCache
from mnemoseed_local.eval.benchmarks.datasets import (
    DEFAULT_MANIFEST_PATH,
    SPLIT_NAMES,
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
    NDCG_K,
    score_retrieval,
)
from mnemoseed_local.eval.benchmarks.models import EmbedderIdentity, product_provider
from mnemoseed_local.eval.realcorpus_recall.manifest import tested_code_revision

CANDIDATE_DEPTH = longmemeval.CANDIDATE_DEPTH
NOW_BASIS_R1 = "not_applicable"
SIMILARITY_R1 = "cosine_exact"

EmbedderProvider = Callable[[BenchHome], tuple[Any, EmbedderIdentity]]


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


def resolve_model_cache(request: RunRequest) -> Path:
    if request.model_cache_dir is not None:
        return Path(request.model_cache_dir)
    value = os.environ.get("MNEMOSEED_BENCH_MODEL_CACHE", "").strip()
    if value:
        return Path(value)
    raise ModelCacheError(
        "explicit model cache directory required via --model-cache or MNEMOSEED_BENCH_MODEL_CACHE"
    )


def _validate_request(request: RunRequest) -> None:
    if request.benchmark != "longmemeval":
        raise UnsupportedBenchmarkError(f"unsupported benchmark: {request.benchmark}")
    if request.mode != "retrieval":
        raise UnsupportedBenchmarkError(f"unsupported mode: {request.mode}")
    if request.arm != "r1":
        raise UnsupportedBenchmarkError(f"unsupported arm: {request.arm}")
    if request.split not in SPLIT_NAMES:
        raise DatasetError(f"unknown split: {request.split}")
    if request.limit is not None and request.limit < 1:
        raise BenchmarkError("limit must be a positive integer")
    if request.code_revision is not None and not request.code_revision.strip():
        raise BenchmarkError("code_revision must be non-empty when provided")


def _retrieval_params(identity: EmbedderIdentity) -> dict[str, Any]:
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


def _config_digest(
    *,
    request: RunRequest,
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
        "reference_protocol": longmemeval.REFERENCE_PROTOCOL,
        "reference_embedder": longmemeval.REFERENCE_EMBEDDER,
        "now_basis": NOW_BASIS_R1,
        "harness_version": schema.HARNESS_VERSION,
    }
    return sha256_text(canonical_json(payload))


def _item_from_retrieval(
    entry: longmemeval.LongMemEvalEntry,
    retrieval: longmemeval.R1Retrieval,
    latency_ms: float,
) -> dict[str, Any]:
    scores = score_retrieval(
        retrieval.served_ids,
        entry.answer_session_ids,
        ks=DEFAULT_KS,
        ndcg_k=NDCG_K,
    )
    return {
        "qid": entry.qid,
        "question_type": entry.question_type,
        "answer_session_ids": list(entry.answer_session_ids),
        "served_ids": list(retrieval.served_ids),
        "hit_rank": retrieval.hit_rank,
        "metrics": scores,
        "corpus_size": retrieval.corpus_size,
        "dropped_sessions": retrieval.dropped_sessions,
        "latency_ms": latency_ms,
        "judge": None,
        "tokens_used": None,
        "floor_dropped": 0,
        "returned_count": len(retrieval.served_ids),
    }


def run_retrieval(
    request: RunRequest,
    *,
    embedder_provider: EmbedderProvider | None = None,
) -> dict[str, Any]:
    run_started = time.perf_counter()
    _validate_request(request)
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
    entries = longmemeval.load_entries(verified.path)
    selected_qids = select_split(request.split, [entry.qid for entry in entries], verified.split)
    if request.limit is not None:
        selected_qids = selected_qids[: request.limit]
    if not selected_qids:
        raise DatasetError(f"split {request.split} selects no questions")
    entries_by_qid = {entry.qid: entry for entry in entries}
    selected_entries = [entries_by_qid[qid] for qid in selected_qids]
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
        retrieval_params = _retrieval_params(identity)
        config_digest = _config_digest(
            request=request,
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
        failure: Exception | None = None
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("a", encoding="utf-8", newline="\n") as handle:
            try:
                for entry in selected_entries:
                    prior = resumed.get(entry.qid)
                    if prior is not None:
                        items.append(prior)
                        continue
                    started = time.perf_counter()
                    retrieval = longmemeval.retrieve_r1(entry, cache, candidate_depth=CANDIDATE_DEPTH)
                    latency_ms = (time.perf_counter() - started) * 1000.0
                    item = _item_from_retrieval(entry, retrieval, latency_ms)
                    items.append(item)
                    new_latencies.append(latency_ms)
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
                now_basis=NOW_BASIS_R1,
                sample_digest=sample_digest,
                items=items,
                cache_stats=cache_stats,
                latency_ms=(time.perf_counter() - run_started) * 1000.0,
                rss_mb=telemetry.current_rss_mb(),
                cost_rows=cost_rows,
                status=status,
                code_revision=code_revision,
            )
            schema.validate_result(result)
            journal.append_line(handle, result)
        if failure is not None:
            raise BenchmarkError(f"run incomplete: {failure}") from failure
        return result

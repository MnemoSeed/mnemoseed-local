"""Shared result envelope, aggregation, and measurement helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from mnemoseed_local.eval.benchmarks import longmemeval, schema, telemetry
from mnemoseed_local.eval.benchmarks.metrics import DEFAULT_METRICS
from mnemoseed_local.eval.benchmarks.models import EmbedderIdentity

if TYPE_CHECKING:
    from mnemoseed_local.eval.benchmarks.runner import RunRequest


def mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def cell(items: Sequence[Mapping[str, Any]], metric_keys: Sequence[str] = DEFAULT_METRICS) -> dict[str, Any]:
    count = len(items)
    returned = [int(item["returned_count"]) for item in items]
    token_values = [item.get("tokens_used") for item in items]
    measured_tokens = [int(value) for value in token_values if value is not None]
    cell_doc: dict[str, Any] = {
        "n": count,
        "empty_response_rate": (sum(1 for value in returned if value == 0) / count if count else 0.0),
        "floor_dropped": sum(int(item["floor_dropped"]) for item in items),
        "fallback_matches": sum(int(item["fallback_matches"]) for item in items),
        "tokens_used": sum(measured_tokens) if measured_tokens else None,
        "returned_count_mean": (sum(returned) / count if count else 0.0),
    }
    for metric_name in metric_keys:
        if count == 0:
            cell_doc[metric_name] = None
        else:
            cell_doc[metric_name] = mean([float(item["metrics"][metric_name]) for item in items])
    return cell_doc


def aggregates(
    items: Sequence[Mapping[str, Any]],
    *,
    metric_keys: Sequence[str] = DEFAULT_METRICS,
    per_category_of: Callable[[Mapping[str, Any]], str] | None = None,
) -> dict[str, Any]:
    by_type: dict[str, list[Mapping[str, Any]]] = {}
    by_category: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        if "question_type" in item:
            by_type.setdefault(str(item["question_type"]), []).append(item)
        if per_category_of is not None:
            by_category.setdefault(per_category_of(item), []).append(item)
    return {
        "overall": cell(items, metric_keys),
        "per_type": {key: cell(group, metric_keys) for key, group in sorted(by_type.items())},
        "per_category": {key: cell(group, metric_keys) for key, group in sorted(by_category.items())},
    }


def embedding_identity_dict(identity: EmbedderIdentity) -> dict[str, Any]:
    return identity.to_dict()


def build_result(
    *,
    request: RunRequest,
    run_id: str,
    dataset_id: str,
    dataset_revision: str,
    dataset_sha256: str,
    license_name: str,
    split_sha256: str,
    config_digest: str,
    identity: EmbedderIdentity,
    retrieval_params: Mapping[str, Any],
    now_basis: str,
    sample_digest: str,
    items: list[dict[str, Any]],
    cache_stats: Mapping[str, Any],
    latency_ms: float,
    rss_mb: float | None,
    cost_rows: list[dict[str, Any]],
    status: str,
    code_revision: str,
    fusion_weights_digest: str | None = None,
    determinism_restores: list[dict[str, Any]] | None = None,
    reference_protocol: str | None = None,
    reference_embedder: str | None = None,
    metric_keys: Sequence[str] = DEFAULT_METRICS,
    per_category_of: Callable[[Mapping[str, Any]], str] | None = None,
) -> dict[str, Any]:
    return {
        "schema": schema.RESULT_SCHEMA,
        "run_id": run_id,
        "timestamp": telemetry.utc_now_iso(),
        "benchmark": request.benchmark,
        "dataset": dataset_id,
        "dataset_revision": dataset_revision,
        "dataset_sha256": dataset_sha256,
        "license": license_name,
        "split": request.split,
        "split_sha256": split_sha256,
        "mode": request.mode,
        "arm": request.arm,
        "code_revision": code_revision,
        "harness_version": schema.HARNESS_VERSION,
        "status": status,
        "config_digest": config_digest,
        "embedder_model_version": identity.embedder_model_version,
        "fusion_weights_digest": fusion_weights_digest,
        "retrieval_params": dict(retrieval_params),
        "embedding_identity": embedding_identity_dict(identity),
        "reference_protocol": reference_protocol or longmemeval.REFERENCE_PROTOCOL,
        "reference_embedder": reference_embedder or longmemeval.REFERENCE_EMBEDDER,
        "now_basis": now_basis,
        "answerer_model": None,
        "judge_model": None,
        "prompt_version": None,
        "cache_stats": dict(cache_stats),
        "latency_ms": latency_ms,
        "rss_mb": rss_mb,
        "limit": request.limit,
        "sample_digest": sample_digest,
        "non_claimable": request.limit is not None or status == "partial",
        "n": len(items),
        "aggregates": aggregates(items, metric_keys=metric_keys, per_category_of=per_category_of),
        "items": items,
        "determinism_digest": schema.determinism_digest(items),
        "determinism_restores": determinism_restores,
        "cost_model": cost_rows,
    }

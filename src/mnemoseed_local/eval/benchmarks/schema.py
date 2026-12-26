"""Result schema v1 for external memory benchmark runs."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn, TypeGuard

from mnemoseed_local.eval.benchmarks.cost import COST_PHASES
from mnemoseed_local.eval.benchmarks.datasets import SPLIT_NAMES
from mnemoseed_local.eval.benchmarks.errors import ResultSchemaError
from mnemoseed_local.eval.benchmarks.hashing import canonical_json, sha256_text
from mnemoseed_local.eval.benchmarks.locomo import CATEGORY_IDS, GRANULARITIES
from mnemoseed_local.eval.benchmarks.metrics import DEFAULT_METRICS, evidence_metric_name

RESULT_SCHEMA = "mnemoseed.bench-result/1"
HARNESS_VERSION = "1"
STATUS_VALUES = frozenset({"complete", "partial"})
MODE_VALUES = frozenset({"retrieval", "qa"})
COST_STATUS_VALUES = frozenset({"measured", "skipped", "not_measured"})

_TOP_KEYS = frozenset(
    {
        "schema",
        "run_id",
        "timestamp",
        "benchmark",
        "dataset",
        "dataset_revision",
        "dataset_sha256",
        "license",
        "split",
        "split_sha256",
        "mode",
        "arm",
        "code_revision",
        "harness_version",
        "status",
        "config_digest",
        "embedder_model_version",
        "fusion_weights_digest",
        "retrieval_params",
        "embedding_identity",
        "reference_protocol",
        "reference_embedder",
        "now_basis",
        "answerer_model",
        "judge_model",
        "prompt_version",
        "cache_stats",
        "latency_ms",
        "rss_mb",
        "limit",
        "sample_digest",
        "non_claimable",
        "n",
        "aggregates",
        "items",
        "determinism_digest",
        "determinism_restores",
        "cost_model",
    }
)
_COMMON_ITEM_KEYS = frozenset(
    {
        "qid",
        "served_ids",
        "hit_rank",
        "metrics",
        "corpus_size",
        "dropped_sessions",
        "fallback_matches",
        "latency_ms",
        "judge",
        "tokens_used",
        "floor_dropped",
        "returned_count",
    }
)
_ITEM_KEYS = _COMMON_ITEM_KEYS | {"question_type", "answer_session_ids"}
_LOCOMO_ITEM_KEYS = _COMMON_ITEM_KEYS | {"sample_id", "category", "granularity", "evidence_ids"}
_IDENTITY_KEYS = frozenset(
    {
        "embedder_model_version",
        "driver",
        "pooling",
        "dtype",
        "tokenizer_identity",
        "truncation",
        "max_length",
        "task_prefix",
    }
)
_AGGREGATE_KEYS = frozenset({"overall", "per_type", "per_category"})
_CELL_BASE_KEYS = frozenset(
    {
        "n",
        "empty_response_rate",
        "floor_dropped",
        "fallback_matches",
        "tokens_used",
        "returned_count_mean",
    }
)
_COST_ROW_KEYS = frozenset({"phase", "status", "elapsed_ms", "detail"})
_RESTORE_KEYS = frozenset({"restore", "digest", "state_digest"})
_TWO_RESTORE_ARMS = frozenset({"r2-default", "r2-matched-k"})
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _fail(message: str) -> NoReturn:
    raise ResultSchemaError(message)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(float(value))


def _is_sha(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _check_finite(value: object, label: str) -> None:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(f"{label}: non-finite number")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                _fail(f"{label}: non-string object key")
            _check_finite(item, f"{label}.{key}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _check_finite(item, f"{label}[{index}]")
        return
    _fail(f"{label}: unsupported JSON value")


def determinism_digest(items: Sequence[Mapping[str, Any]]) -> str:
    projection: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        try:
            qid = item["qid"]
            served_ids = list(item["served_ids"])
            hit_rank = item.get("hit_rank")
            metrics = item["metrics"]
        except (KeyError, TypeError) as exc:
            _fail(f"items[{index}]: missing determinism fields")
            raise AssertionError from exc
        if not isinstance(metrics, Mapping):
            _fail(f"items[{index}]: metrics must be an object")
        projection.append(
            {
                "qid": qid,
                "served_ids": served_ids,
                "hit_rank": hit_rank,
                "metrics": {key: metrics[key] for key in sorted(metrics)},
            }
        )
    return sha256_text(canonical_json(projection))


def _require_str(mapping: Mapping[str, Any], key: str, label: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        _fail(f"{label}.{key} must be a non-empty string")
    return value


def _check_str_list(value: object, label: str) -> None:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        _fail(f"{label} must be a string list")


def _metric_keys_for(document: Mapping[str, Any]) -> tuple[str, ...]:
    if document.get("benchmark") == "locomo":
        params = document.get("retrieval_params")
        top_k = params.get("top_k") if isinstance(params, dict) else None
        if not _is_int(top_k) or top_k < 1:
            _fail("locomo retrieval_params.top_k must be a positive integer")
        expected = evidence_metric_name(top_k)
        metric = params.get("metric") if isinstance(params, dict) else None
        if not isinstance(metric, dict) or metric.get("name") != expected:
            _fail("locomo retrieval_params.metric.name must equal the evidence metric for top_k")
        return (expected,)
    return DEFAULT_METRICS


def _item_keys_for(benchmark: object) -> frozenset[str]:
    if benchmark == "locomo":
        return _LOCOMO_ITEM_KEYS
    return _ITEM_KEYS


def _check_metric_map(metrics: object, label: str, metric_keys: Sequence[str] = DEFAULT_METRICS) -> None:
    if not isinstance(metrics, dict):
        _fail(f"{label} must be an object")
    if set(metrics) != set(metric_keys):
        _fail(f"{label} keys mismatch")
    for metric_name in metric_keys:
        value = metrics[metric_name]
        if not _is_number(value) or not 0.0 <= float(value) <= 1.0:
            _fail(f"{label}.{metric_name} must be a number in [0, 1]")


def _validate_cell(cell: object, label: str, metric_keys: Sequence[str] = DEFAULT_METRICS) -> None:
    expected_keys = _CELL_BASE_KEYS | set(metric_keys)
    if not isinstance(cell, dict) or set(cell) != expected_keys:
        _fail(f"{label} keys mismatch")
    count = cell.get("n")
    if not _is_int(count) or count < 0:
        _fail(f"{label}.n must be a non-negative integer")
    rate = cell.get("empty_response_rate")
    if not _is_number(rate) or not 0.0 <= float(rate) <= 1.0:
        _fail(f"{label}.empty_response_rate must be a number in [0, 1]")
    dropped = cell.get("floor_dropped")
    if not _is_int(dropped) or dropped < 0:
        _fail(f"{label}.floor_dropped must be a non-negative integer")
    fallback = cell.get("fallback_matches")
    if not _is_int(fallback) or fallback < 0:
        _fail(f"{label}.fallback_matches must be a non-negative integer")
    tokens = cell.get("tokens_used")
    if tokens is not None and (not _is_int(tokens) or tokens < 0):
        _fail(f"{label}.tokens_used must be null or a non-negative integer")
    returned_mean = cell.get("returned_count_mean")
    if not _is_number(returned_mean) or returned_mean < 0.0:
        _fail(f"{label}.returned_count_mean must be a non-negative number")
    for metric_name in metric_keys:
        value = cell.get(metric_name)
        if count == 0:
            if value is not None:
                _fail(f"{label}.{metric_name} must be null for an empty cell")
            continue
        if not _is_number(value) or not 0.0 <= float(value) <= 1.0:
            _fail(f"{label}.{metric_name} must be a number in [0, 1]")


def _validate_aggregates(
    aggregates: object,
    item_count: int,
    metric_keys: Sequence[str] = DEFAULT_METRICS,
) -> None:
    if not isinstance(aggregates, dict) or set(aggregates) != _AGGREGATE_KEYS:
        _fail("aggregates keys mismatch")
    overall = aggregates.get("overall")
    _validate_cell(overall, "aggregates.overall", metric_keys)
    assert isinstance(overall, dict)
    if overall["n"] != item_count:
        _fail("aggregates.overall.n must equal item count")
    for axis in ("per_type", "per_category"):
        cells = aggregates.get(axis)
        if not isinstance(cells, dict):
            _fail(f"aggregates.{axis} must be an object")
        for key, cell in cells.items():
            if not isinstance(key, str) or not key:
                _fail(f"aggregates.{axis} keys must be non-empty strings")
            _validate_cell(cell, f"aggregates.{axis}.{key}", metric_keys)
        if cells and sum(cell["n"] for cell in cells.values()) != item_count:
            _fail(f"aggregates.{axis} cell counts must sum to item count")


def _validate_locomo_item(item: Mapping[str, Any], label: str) -> None:
    _require_str(item, "sample_id", label)
    category = item.get("category")
    if not _is_int(category) or category not in CATEGORY_IDS:
        _fail(f"{label}.category must be a LoCoMo category id")
    if item.get("granularity") not in GRANULARITIES:
        _fail(f"{label}.granularity must be a LoCoMo granularity")
    _check_str_list(item.get("evidence_ids"), f"{label}.evidence_ids")


def _validate_item(
    item: object,
    index: int,
    *,
    metric_keys: Sequence[str] = DEFAULT_METRICS,
    benchmark: object = "longmemeval",
) -> None:
    label = f"items[{index}]"
    if not isinstance(item, dict) or set(item) != _item_keys_for(benchmark):
        _fail(f"{label} keys mismatch")
    _require_str(item, "qid", label)
    if benchmark == "locomo":
        _validate_locomo_item(item, label)
    else:
        _require_str(item, "question_type", label)
        _check_str_list(item.get("answer_session_ids"), f"{label}.answer_session_ids")
    _check_str_list(item.get("served_ids"), f"{label}.served_ids")
    hit_rank = item.get("hit_rank")
    if hit_rank is not None:
        if not _is_int(hit_rank) or hit_rank < 1 or hit_rank > len(item["served_ids"]):
            _fail(f"{label}.hit_rank must be null or an in-range rank")
    _check_metric_map(item.get("metrics"), f"{label}.metrics", metric_keys)
    corpus_size = item.get("corpus_size")
    if not _is_int(corpus_size) or corpus_size < len(item["served_ids"]):
        _fail(f"{label}.corpus_size must cover served ids")
    dropped = item.get("dropped_sessions")
    if not _is_int(dropped) or dropped < 0:
        _fail(f"{label}.dropped_sessions must be a non-negative integer")
    fallback = item.get("fallback_matches")
    if not _is_int(fallback) or fallback < 0:
        _fail(f"{label}.fallback_matches must be a non-negative integer")
    latency = item.get("latency_ms")
    if not _is_number(latency) or latency < 0.0:
        _fail(f"{label}.latency_ms must be a non-negative number")
    tokens = item.get("tokens_used")
    if tokens is not None and (not _is_int(tokens) or tokens < 0):
        _fail(f"{label}.tokens_used must be null or a non-negative integer")
    floor_dropped = item.get("floor_dropped")
    if not _is_int(floor_dropped) or floor_dropped < 0:
        _fail(f"{label}.floor_dropped must be a non-negative integer")
    returned = item.get("returned_count")
    if not _is_int(returned) or returned < 0 or returned != len(item["served_ids"]):
        _fail(f"{label}.returned_count must equal the served id count")
    judge = item.get("judge")
    if judge is not None and not isinstance(judge, dict):
        _fail(f"{label}.judge must be null or an object")


def _validate_identity(identity: object) -> None:
    if not isinstance(identity, dict) or set(identity) != _IDENTITY_KEYS:
        _fail("embedding_identity keys mismatch")
    for key in ("embedder_model_version", "driver", "pooling", "dtype", "tokenizer_identity"):
        _require_str(identity, key, "embedding_identity")
    if not isinstance(identity.get("truncation"), bool):
        _fail("embedding_identity.truncation must be a boolean")
    max_length = identity.get("max_length")
    if not _is_int(max_length) or max_length <= 0:
        _fail("embedding_identity.max_length must be a positive integer")
    if not isinstance(identity.get("task_prefix"), str):
        _fail("embedding_identity.task_prefix must be a string")


def _validate_determinism_restores(restores: object, expected: str) -> None:
    if restores is None:
        return
    if not isinstance(restores, list):
        _fail("determinism_restores must be null or a list")
    seen: set[int] = set()
    for index, entry in enumerate(restores):
        label = f"determinism_restores[{index}]"
        if not isinstance(entry, dict) or set(entry) != _RESTORE_KEYS:
            _fail(f"{label} keys mismatch")
        number = entry.get("restore")
        if not _is_int(number) or number not in (1, 2):
            _fail(f"{label}.restore must be 1 or 2")
        if number in seen:
            _fail(f"{label}.restore must be unique")
        seen.add(number)
        if not _is_sha(entry.get("digest")):
            _fail(f"{label}.digest must be a lowercase sha256")
        if entry["digest"] != expected:
            _fail(f"{label}.digest must equal determinism_digest")
        if not _is_sha(entry.get("state_digest")):
            _fail(f"{label}.state_digest must be a lowercase sha256")


def _validate_cost_model(rows: object) -> None:
    if not isinstance(rows, list) or len(rows) != len(COST_PHASES):
        _fail("cost_model must contain three rows")
    for index, row in enumerate(rows):
        label = f"cost_model[{index}]"
        if not isinstance(row, dict) or set(row) != _COST_ROW_KEYS:
            _fail(f"{label} keys mismatch")
        if row.get("phase") != COST_PHASES[index]:
            _fail(f"{label}.phase mismatch")
        if row.get("status") not in COST_STATUS_VALUES:
            _fail(f"{label}.status invalid")
        elapsed = row.get("elapsed_ms")
        if elapsed is not None and (not _is_number(elapsed) or elapsed < 0.0):
            _fail(f"{label}.elapsed_ms must be null or non-negative")
        if row.get("status") == "measured" and elapsed is None:
            _fail(f"{label}.elapsed_ms is required for a measured row")
        if not isinstance(row.get("detail"), str):
            _fail(f"{label}.detail must be a string")


def validate_result(document: object) -> None:
    if not isinstance(document, dict):
        _fail("result document must be an object")
    if set(document) != _TOP_KEYS:
        _fail("result top-level keys mismatch")
    _check_finite(document, "result")
    if document.get("schema") != RESULT_SCHEMA:
        _fail(f"schema must be {RESULT_SCHEMA}")
    for key in (
        "run_id",
        "timestamp",
        "benchmark",
        "dataset",
        "dataset_revision",
        "license",
        "code_revision",
        "harness_version",
        "embedder_model_version",
        "reference_protocol",
        "reference_embedder",
        "now_basis",
    ):
        _require_str(document, key, "result")
    if document.get("split") not in SPLIT_NAMES:
        _fail("split is not a named split")
    for key in ("dataset_sha256", "split_sha256", "config_digest", "sample_digest", "determinism_digest"):
        if not _is_sha(document.get(key)):
            _fail(f"{key} must be a lowercase sha256")
    if document.get("mode") not in MODE_VALUES:
        _fail("mode invalid")
    _require_str(document, "arm", "result")
    if document.get("status") not in STATUS_VALUES:
        _fail("status invalid")
    fusion = document.get("fusion_weights_digest")
    if fusion is not None and not _is_sha(fusion):
        _fail("fusion_weights_digest must be null or a sha256")
    if not isinstance(document.get("retrieval_params"), dict):
        _fail("retrieval_params must be an object")
    metric_keys = _metric_keys_for(document)
    benchmark = document.get("benchmark")
    _validate_identity(document.get("embedding_identity"))
    identity = document["embedding_identity"]
    assert isinstance(identity, dict)
    if identity["embedder_model_version"] != document["embedder_model_version"]:
        _fail("embedding_identity embedder_model_version mismatch")
    for key in ("answerer_model", "judge_model", "prompt_version"):
        value = document.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            _fail(f"{key} must be null or a non-empty string")
    cache_stats = document.get("cache_stats")
    if not isinstance(cache_stats, dict):
        _fail("cache_stats must be an object")
    for key in ("hits", "misses", "writes", "entries"):
        value = cache_stats.get(key)
        if not _is_int(value) or value < 0:
            _fail(f"cache_stats.{key} must be a non-negative integer")
    latency = document.get("latency_ms")
    if not _is_number(latency) or latency < 0.0:
        _fail("latency_ms must be a non-negative number")
    rss = document.get("rss_mb")
    if rss is not None and (not _is_number(rss) or rss < 0.0):
        _fail("rss_mb must be null or a non-negative number")
    limit = document.get("limit")
    if limit is not None and (not _is_int(limit) or limit < 1):
        _fail("limit must be null or a positive integer")
    if not isinstance(document.get("non_claimable"), bool):
        _fail("non_claimable must be a boolean")
    items = document.get("items")
    if not isinstance(items, list):
        _fail("items must be a list")
    for index, item in enumerate(items):
        _validate_item(item, index, metric_keys=metric_keys, benchmark=benchmark)
    qids = [item["qid"] for item in items]
    if len(qids) != len(set(qids)):
        _fail("items contain duplicate qid values")
    count = document.get("n")
    if not _is_int(count) or count < 0 or count != len(items):
        _fail("n must equal item count")
    _validate_aggregates(document.get("aggregates"), len(items), metric_keys)
    if document.get("determinism_digest") != determinism_digest(items):
        _fail("determinism digest mismatch")
    restores = document.get("determinism_restores")
    _validate_determinism_restores(restores, str(document["determinism_digest"]))
    if document.get("arm") in _TWO_RESTORE_ARMS and document.get("status") == "complete":
        if restores is None or len(restores) != 2:
            _fail("complete product-arm runs require two determinism restores")
    _validate_cost_model(document.get("cost_model"))


def serialize_result(document: Mapping[str, Any]) -> str:
    validate_result(document)
    try:
        return canonical_json(dict(document))
    except (TypeError, ValueError) as exc:
        raise ResultSchemaError(f"result is not serializable: {exc}") from exc

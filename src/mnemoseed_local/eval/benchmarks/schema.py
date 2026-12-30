"""Result schema v1 for external memory benchmark runs."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn, TypeGuard
from urllib.parse import urlparse

from mnemoseed_local.eval.benchmarks import qa_prompts as _qa_prompts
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
                "fallback_matches": item.get("fallback_matches"),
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
    if document.get("mode") == "qa":
        _validate_qa_result(document)
        return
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


_QA_TOP_KEYS = _TOP_KEYS | frozenset(
    {
        "answerer_config",
        "judge_config",
        "judge_prompt",
        "judge_prompts",
        "prompt_identity",
        "judge_caveat",
        "judge_mode",
        "cutoffs",
        "requested_cutoffs",
        "cutoff_deviations",
        "budget",
        "predictions_digest",
        "evaluated_answers_digest",
        "predictions_path",
        "stage",
        "comparability",
        "non_product",
        "qa_protocol",
        "tokens_used",
    }
)
_QA_BASE_ITEM_KEYS = frozenset(
    {
        "qid",
        "served_ids",
        "hit_rank",
        "metrics",
        "cutoffs",
        "answers",
        "tokens_used",
        "latency_ms",
        "returned_count",
        "empty_response",
        "floor_dropped",
        "judge_prompt_key",
    }
)
_QA_LONGMEMEVAL_ITEM_KEYS = _QA_BASE_ITEM_KEYS | {"question_type", "answer_session_ids"}
_QA_LOCOMO_ITEM_KEYS = _QA_BASE_ITEM_KEYS | {"sample_id", "category", "granularity", "evidence_ids"}
_QA_ANSWER_KEYS = frozenset({"predicted_answer", "judge", "tokens_used", "latency_ms"})
_QA_JUDGE_KEYS = frozenset({"verdict", "raw", "reason"})
_QA_PROMPT_KEYS = frozenset({"name", "version", "source", "sha256"})
_QA_ROLE_CONFIG_KEYS = frozenset(
    {
        "provider",
        "base_url",
        "model",
        "temperature",
        "max_tokens",
        "seed",
        "key_ref",
        "key_ref_kind",
        "prompt",
    }
)
_QA_BUDGET_KEYS = frozenset(
    {
        "max_budget_usd",
        "approver",
        "estimated_cost_usd",
        "spent_cost_usd",
        "currency",
        "answerer_price_per_mtok",
        "judge_price_per_mtok",
        "enforced",
        "llm_calls",
        "prompt_tokens",
        "completion_tokens",
    }
)
_QA_DEVIATION_KEYS = frozenset({"cutoff", "action", "reason"})
_QA_AGGREGATE_KEYS = frozenset({"overall", "per_type", "per_category", "per_cutoff"})
_QA_PER_CUTOFF_KEYS = frozenset({"n", "accuracy", "correct", "wrong", "unjudged"})
_QA_CELL_BASE_KEYS = frozenset(
    {"n", "tokens_used", "empty_response_rate", "floor_dropped", "returned_count_mean"}
)
_QA_STAGE_VALUES = frozenset({"predict", "evaluate", "full"})
_QA_COMPARABILITY_VALUES = frozenset({"primary", "mem0-comparable"})
_QA_JUDGE_MODES = frozenset({"answerer+judge", "retrieval-judge"})
_QA_VERDICTS = frozenset({"CORRECT", "WRONG"})
_QA_ARMS = frozenset({"qa-product", "qa-protocol", "qa-mem0-comparable"})
_QA_KEY_REF = re.compile(r"^env:[A-Za-z_][A-Za-z0-9_]*$")
_QA_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
PRODUCT_RECALL_TOP_K_LIMIT = 100


def qa_evaluated_answers_digest(items: Sequence[Mapping[str, Any]]) -> str:
    projection: list[dict[str, Any]] = []
    for item in items:
        answers = item.get("answers")
        if not isinstance(answers, Mapping):
            _fail("items answers must be an object for evaluated answers digest")
        projected_answers: dict[str, Any] = {}
        for key in sorted(answers):
            entry = answers[key]
            if not isinstance(entry, Mapping):
                _fail("item answer entry must be an object")
            judge = entry.get("judge")
            if judge is not None and not isinstance(judge, Mapping):
                _fail("item judge entry must be null or an object")
            projected_answers[str(key)] = {
                "predicted_answer": entry.get("predicted_answer"),
                "judge": (
                    None
                    if judge is None
                    else {
                        "verdict": judge.get("verdict"),
                        "raw": judge.get("raw"),
                        "reason": judge.get("reason"),
                    }
                ),
            }
        projection.append({"qid": item.get("qid"), "answers": projected_answers})
    return sha256_text(canonical_json(projection))


def _validate_prompt_identity(identity: object, label: str) -> None:
    if not isinstance(identity, dict) or set(identity) != _QA_PROMPT_KEYS:
        _fail(f"{label} keys mismatch")
    for key in ("name", "version", "source"):
        _require_str(identity, key, label)
    if not _is_sha(identity.get("sha256")):
        _fail(f"{label}.sha256 must be a lowercase sha256")


def _validate_role_config(config: object, label: str) -> None:
    if not isinstance(config, dict) or set(config) != _QA_ROLE_CONFIG_KEYS:
        _fail(f"{label} keys mismatch")
    for key in ("provider", "base_url", "model", "key_ref"):
        _require_str(config, key, label)
    if config.get("key_ref_kind") != "env":
        _fail(f"{label}.key_ref_kind must be env")
    if _QA_KEY_REF.fullmatch(str(config["key_ref"])) is None:
        _fail(f"{label}.key_ref must match env:NAME")
    parsed = urlparse(str(config["base_url"]))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        _fail(f"{label}.base_url must be an explicit http(s) URL")
    if parsed.scheme == "http" and parsed.hostname not in _QA_LOOPBACK_HOSTS:
        _fail(f"{label}.base_url must use https for non-loopback hosts")
    temperature = config.get("temperature")
    if not _is_number(temperature) or float(temperature) < 0.0:
        _fail(f"{label}.temperature must be a non-negative number")
    max_tokens = config.get("max_tokens")
    if not _is_int(max_tokens) or max_tokens < 1:
        _fail(f"{label}.max_tokens must be a positive integer")
    seed = config.get("seed")
    if not _is_int(seed):
        _fail(f"{label}.seed must be an integer")
    _validate_prompt_identity(config.get("prompt"), f"{label}.prompt")


def _validate_price(value: object, label: str) -> None:
    if not isinstance(value, dict) or set(value) != {"input", "output"}:
        _fail(f"{label} keys mismatch")
    for key in ("input", "output"):
        amount = value.get(key)
        if not _is_number(amount) or float(amount) < 0.0:
            _fail(f"{label}.{key} must be a non-negative number")


def _cutoffs_list(value: object, label: str) -> list[int]:
    if not isinstance(value, list) or not value:
        _fail(f"{label} must be a non-empty list")
    for item in value:
        if not _is_int(item) or item < 1:
            _fail(f"{label} entries must be positive integers")
    if value != sorted(set(value)):
        _fail(f"{label} must be sorted and unique")
    return list(value)


def _validate_qa_budget(budget: object) -> None:
    if not isinstance(budget, dict) or set(budget) != _QA_BUDGET_KEYS:
        _fail("budget keys mismatch")
    max_budget = budget.get("max_budget_usd")
    if not _is_number(max_budget) or float(max_budget) <= 0.0:
        _fail("budget.max_budget_usd must be a positive number")
    spent = budget.get("spent_cost_usd")
    if not _is_number(spent) or float(spent) < 0.0:
        _fail("budget.spent_cost_usd must be a non-negative number")
    if float(spent) > float(max_budget) + 1e-9:
        _fail("budget.spent_cost_usd must not exceed max_budget_usd")
    estimated = budget.get("estimated_cost_usd")
    if not _is_number(estimated) or float(estimated) < 0.0:
        _fail("budget.estimated_cost_usd must be a non-negative number")
    if float(estimated) > float(max_budget) + 1e-9:
        _fail("budget.estimated_cost_usd must not exceed max_budget_usd")
    _require_str(budget, "approver", "budget")
    if budget.get("currency") != "USD":
        _fail("budget.currency must be USD")
    if budget.get("enforced") is not True:
        _fail("budget.enforced must be true")
    for key in ("llm_calls", "prompt_tokens", "completion_tokens"):
        value = budget.get(key)
        if not _is_int(value) or value < 0:
            _fail(f"budget.{key} must be a non-negative integer")
    _validate_price(budget.get("answerer_price_per_mtok"), "budget.answerer_price_per_mtok")
    _validate_price(budget.get("judge_price_per_mtok"), "budget.judge_price_per_mtok")


def _qa_metric_name(cutoff: int) -> str:
    return f"accuracy@{cutoff}"


def _validate_qa_item(
    item: object,
    index: int,
    *,
    benchmark: object,
    cutoffs: Sequence[int],
    stage: object,
    family: str,
) -> None:
    label = f"items[{index}]"
    expected = _QA_LOCOMO_ITEM_KEYS if benchmark == "locomo" else _QA_LONGMEMEVAL_ITEM_KEYS
    if not isinstance(item, dict) or set(item) != expected:
        _fail(f"{label} keys mismatch")
    _require_str(item, "qid", label)
    if benchmark == "locomo":
        _require_str(item, "sample_id", label)
        category = item.get("category")
        if not _is_int(category) or category not in CATEGORY_IDS:
            _fail(f"{label}.category must be a LoCoMo category id")
        if item.get("granularity") not in GRANULARITIES:
            _fail(f"{label}.granularity must be a LoCoMo granularity")
        _check_str_list(item.get("evidence_ids"), f"{label}.evidence_ids")
    else:
        _require_str(item, "question_type", label)
        _check_str_list(item.get("answer_session_ids"), f"{label}.answer_session_ids")
    _check_str_list(item.get("served_ids"), f"{label}.served_ids")
    empty_response = item.get("empty_response")
    if not isinstance(empty_response, bool):
        _fail(f"{label}.empty_response must be a boolean")
    if empty_response != (len(item["served_ids"]) == 0):
        _fail(f"{label}.empty_response must match an empty served_ids list")
    floor_dropped = item.get("floor_dropped")
    if not _is_int(floor_dropped) or floor_dropped < 0:
        _fail(f"{label}.floor_dropped must be a non-negative integer")
    expected_key_raw = item.get("judge_prompt_key")
    if not isinstance(expected_key_raw, str) or not expected_key_raw:
        _fail(f"{label}.judge_prompt_key must be a non-empty string")
    try:
        expected_key = _qa_prompts.judge_prompt_key(
            str(benchmark),
            family,
            question_type=str(item["question_type"]) if benchmark != "locomo" else None,
            abstention=benchmark != "locomo" and "_abs" in str(item["qid"]),
        )
    except Exception as exc:
        _fail(f"{label}.judge_prompt_key cannot be derived: {exc}")
        raise AssertionError from exc
    if item.get("judge_prompt_key") != expected_key:
        _fail(f"{label}.judge_prompt_key must equal {expected_key}")
    hit_rank = item.get("hit_rank")
    if hit_rank is not None:
        if not _is_int(hit_rank) or hit_rank < 1 or hit_rank > len(item["served_ids"]):
            _fail(f"{label}.hit_rank must be null or an in-range rank")
    if item.get("cutoffs") != list(cutoffs):
        _fail(f"{label}.cutoffs must equal result cutoffs")
    metric_keys = tuple(_qa_metric_name(cutoff) for cutoff in cutoffs)
    metrics = item.get("metrics")
    if not isinstance(metrics, dict) or set(metrics) != set(metric_keys):
        _fail(f"{label}.metrics keys mismatch")
    answers = item.get("answers")
    expected_answer_keys = {str(cutoff) for cutoff in cutoffs}
    if not isinstance(answers, dict) or set(answers) != expected_answer_keys:
        _fail(f"{label}.answers keys mismatch")
    for cutoff in cutoffs:
        key = str(cutoff)
        answer = answers[key]
        answer_label = f"{label}.answers[{key}]"
        if not isinstance(answer, dict) or set(answer) != _QA_ANSWER_KEYS:
            _fail(f"{answer_label} keys mismatch")
        predicted = answer.get("predicted_answer")
        if predicted is not None and not isinstance(predicted, str):
            _fail(f"{answer_label}.predicted_answer must be null or a string")
        judge = answer.get("judge")
        metric_value = metrics[_qa_metric_name(cutoff)]
        if judge is not None:
            if not isinstance(judge, dict) or set(judge) != _QA_JUDGE_KEYS:
                _fail(f"{answer_label}.judge keys mismatch")
            verdict = judge.get("verdict")
            if verdict not in _QA_VERDICTS:
                _fail(f"{answer_label}.judge.verdict must be CORRECT or WRONG")
            if not isinstance(judge.get("raw"), str) or not judge["raw"]:
                _fail(f"{answer_label}.judge.raw must be a non-empty string")
            if not isinstance(judge.get("reason"), str):
                _fail(f"{answer_label}.judge.reason must be a string")
            expected_metric = 1.0 if verdict == "CORRECT" else 0.0
            if not _is_number(metric_value) or float(metric_value) != expected_metric:
                _fail(f"{label}.metrics.{_qa_metric_name(cutoff)} disagrees with judge verdict")
        else:
            if metric_value is not None:
                _fail(f"{label}.metrics.{_qa_metric_name(cutoff)} must be null without a judge")
        if stage == "predict" and judge is not None:
            _fail(f"{answer_label} must not carry a judge during predict-only")
        if stage in {"full", "evaluate"} and judge is None:
            _fail(f"{answer_label} requires a judge verdict for stage {stage}")
        answer_tokens = answer.get("tokens_used")
        if not _is_int(answer_tokens) or answer_tokens < 0:
            _fail(f"{answer_label}.tokens_used must be a non-negative integer")
        answer_latency = answer.get("latency_ms")
        if not _is_number(answer_latency) or answer_latency < 0.0:
            _fail(f"{answer_label}.latency_ms must be a non-negative number")
    for metric_name in metric_keys:
        value = metrics[metric_name]
        if value is not None and (not _is_number(value) or not 0.0 <= float(value) <= 1.0):
            _fail(f"{label}.metrics.{metric_name} must be null or a number in [0, 1]")
    tokens = item.get("tokens_used")
    if not _is_int(tokens) or tokens < 0:
        _fail(f"{label}.tokens_used must be a non-negative integer")
    latency = item.get("latency_ms")
    if not _is_number(latency) or latency < 0.0:
        _fail(f"{label}.latency_ms must be a non-negative number")
    returned = item.get("returned_count")
    if not _is_int(returned) or returned != len(item["served_ids"]):
        _fail(f"{label}.returned_count must equal the served id count")


def _validate_qa_cell(cell: object, label: str, metric_keys: Sequence[str]) -> None:
    expected = _QA_CELL_BASE_KEYS | set(metric_keys)
    if not isinstance(cell, dict) or set(cell) != expected:
        _fail(f"{label} keys mismatch")
    count = cell.get("n")
    if not _is_int(count) or count < 0:
        _fail(f"{label}.n must be a non-negative integer")
    tokens = cell.get("tokens_used")
    if tokens is not None and (not _is_int(tokens) or tokens < 0):
        _fail(f"{label}.tokens_used must be null or a non-negative integer")
    rate = cell.get("empty_response_rate")
    if not _is_number(rate) or not 0.0 <= float(rate) <= 1.0:
        _fail(f"{label}.empty_response_rate must be a number in [0, 1]")
    dropped = cell.get("floor_dropped")
    if not _is_int(dropped) or dropped < 0:
        _fail(f"{label}.floor_dropped must be a non-negative integer")
    returned_mean = cell.get("returned_count_mean")
    if not _is_number(returned_mean) or returned_mean < 0.0:
        _fail(f"{label}.returned_count_mean must be a non-negative number")
    for metric_name in metric_keys:
        value = cell.get(metric_name)
        if value is not None and (not _is_number(value) or not 0.0 <= float(value) <= 1.0):
            _fail(f"{label}.{metric_name} must be null or a number in [0, 1]")


def _expected_qa_cell(items: Sequence[Mapping[str, Any]], metric_keys: Sequence[str]) -> dict[str, Any]:
    count = len(items)
    cell: dict[str, Any] = {
        "n": count,
        "tokens_used": sum(int(item["tokens_used"]) for item in items) if count else None,
        "empty_response_rate": (
            sum(1.0 for item in items if item["empty_response"]) / count if count else 0.0
        ),
        "floor_dropped": sum(int(item["floor_dropped"]) for item in items),
        "returned_count_mean": (sum(int(item["returned_count"]) for item in items) / count if count else 0.0),
    }
    for metric_name in metric_keys:
        values = [
            float(item["metrics"][metric_name])
            for item in items
            if item["metrics"].get(metric_name) is not None
        ]
        cell[metric_name] = (sum(values) / len(values)) if values else None
    return cell


def _assert_qa_cell_matches(cell: Mapping[str, Any], expected: Mapping[str, Any], label: str) -> None:
    for key, value in expected.items():
        actual = cell.get(key)
        if isinstance(value, float) or isinstance(actual, float):
            if actual is None or value is None or abs(float(actual) - float(value)) > 1e-9:
                _fail(f"{label}.{key} disagrees with items")
        elif actual != value:
            _fail(f"{label}.{key} disagrees with items")


def _validate_qa_aggregates(
    aggregates: object,
    items: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
) -> None:
    if not isinstance(aggregates, dict) or set(aggregates) != _QA_AGGREGATE_KEYS:
        _fail("aggregates keys mismatch")
    metric_keys = tuple(_qa_metric_name(cutoff) for cutoff in cutoffs)
    overall = aggregates.get("overall")
    _validate_qa_cell(overall, "aggregates.overall", metric_keys)
    assert isinstance(overall, dict)
    if overall["n"] != len(items):
        _fail("aggregates.overall.n must equal item count")
    _assert_qa_cell_matches(overall, _expected_qa_cell(items, metric_keys), "aggregates.overall")
    per_cutoff = aggregates.get("per_cutoff")
    if not isinstance(per_cutoff, dict) or set(per_cutoff) != {str(cutoff) for cutoff in cutoffs}:
        _fail("aggregates.per_cutoff keys mismatch")
    for cutoff in cutoffs:
        key = str(cutoff)
        cell = per_cutoff[key]
        label = f"aggregates.per_cutoff.{key}"
        if not isinstance(cell, dict) or set(cell) != _QA_PER_CUTOFF_KEYS:
            _fail(f"{label} keys mismatch")
        for field_name in ("n", "correct", "wrong", "unjudged"):
            value = cell.get(field_name)
            if not _is_int(value) or value < 0:
                _fail(f"{label}.{field_name} must be a non-negative integer")
        if cell["n"] != len(items):
            _fail(f"{label}.n must equal item count")
        if cell["correct"] + cell["wrong"] + cell["unjudged"] != cell["n"]:
            _fail(f"{label} counts must sum to n")
        metric_name = _qa_metric_name(cutoff)
        values = [item["metrics"].get(metric_name) for item in items]
        correct = sum(1 for value in values if value == 1.0)
        wrong = sum(1 for value in values if value == 0.0)
        unjudged = sum(1 for value in values if value is None)
        if (correct, wrong, unjudged) != (cell["correct"], cell["wrong"], cell["unjudged"]):
            _fail(f"{label} counts disagree with items")
        accuracy = cell.get("accuracy")
        if unjudged == cell["n"]:
            if accuracy is not None:
                _fail(f"{label}.accuracy must be null when all items are unjudged")
        else:
            expected = correct / (cell["n"] - unjudged)
            if not _is_number(accuracy) or abs(float(accuracy) - expected) > 1e-9:
                _fail(f"{label}.accuracy must equal judged accuracy")
    group_axes = {
        "per_type": (lambda item: str(item["question_type"]) if "question_type" in item else None),
        "per_category": (lambda item: f"category-{item['category']}" if "category" in item else None),
    }
    for axis, key_of in group_axes.items():
        cells = aggregates.get(axis)
        if not isinstance(cells, dict):
            _fail(f"aggregates.{axis} must be an object")
        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for item in items:
            group_key = key_of(item)
            if group_key is not None:
                grouped.setdefault(group_key, []).append(item)
        if set(cells) != set(grouped):
            _fail(f"aggregates.{axis} keys must match item groups")
        for key, cell in cells.items():
            if not isinstance(key, str) or not key:
                _fail(f"aggregates.{axis} keys must be non-empty strings")
            label = f"aggregates.{axis}.{key}"
            _validate_qa_cell(cell, label, metric_keys)
            assert isinstance(cell, dict)
            _assert_qa_cell_matches(cell, _expected_qa_cell(grouped[key], metric_keys), label)


def _validate_qa_result(document: dict[str, Any]) -> None:
    if set(document) != _QA_TOP_KEYS:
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
        "answerer_model",
        "judge_model",
        "prompt_version",
        "judge_caveat",
        "predictions_path",
    ):
        _require_str(document, key, "result")
    benchmark = document.get("benchmark")
    if benchmark not in {"longmemeval", "locomo"}:
        _fail("qa benchmark must be longmemeval or locomo")
    if document.get("split") not in SPLIT_NAMES:
        _fail("split is not a named split")
    for key in (
        "dataset_sha256",
        "split_sha256",
        "config_digest",
        "sample_digest",
        "determinism_digest",
        "predictions_digest",
        "evaluated_answers_digest",
    ):
        if not _is_sha(document.get(key)):
            _fail(f"{key} must be a lowercase sha256")
    if document.get("mode") != "qa":
        _fail("qa mode must be qa")
    _require_str(document, "arm", "result")
    if document.get("status") not in STATUS_VALUES:
        _fail("status invalid")
    fusion = document.get("fusion_weights_digest")
    if fusion is not None and not _is_sha(fusion):
        _fail("fusion_weights_digest must be null or a sha256")
    if not isinstance(document.get("retrieval_params"), dict):
        _fail("retrieval_params must be an object")
    _validate_identity(document.get("embedding_identity"))
    identity = document["embedding_identity"]
    assert isinstance(identity, dict)
    if identity["embedder_model_version"] != document["embedder_model_version"]:
        _fail("embedding_identity embedder_model_version mismatch")
    _validate_role_config(document.get("answerer_config"), "answerer_config")
    _validate_role_config(document.get("judge_config"), "judge_config")
    answerer_config = document["answerer_config"]
    judge_config = document["judge_config"]
    assert isinstance(answerer_config, dict) and isinstance(judge_config, dict)
    if answerer_config["model"] != document["answerer_model"]:
        _fail("answerer_model must match answerer_config.model")
    if judge_config["model"] != document["judge_model"]:
        _fail("judge_model must match judge_config.model")
    _validate_prompt_identity(document.get("judge_prompt"), "judge_prompt")
    _validate_prompt_identity(document.get("prompt_identity"), "prompt_identity")
    judge_prompt = document["judge_prompt"]
    prompt_identity = document["prompt_identity"]
    assert isinstance(judge_prompt, dict) and isinstance(prompt_identity, dict)
    if judge_prompt != prompt_identity:
        _fail("prompt_identity must equal judge_prompt")
    arm = document["arm"]
    if arm not in _QA_ARMS:
        _fail("arm is not a Mode Q arm")
    non_product = document.get("non_product")
    if not isinstance(non_product, bool):
        _fail("non_product must be a boolean")
    if arm == "qa-product" and non_product:
        _fail("qa-product arm requires non_product=false")
    if arm != "qa-product" and not non_product:
        _fail(f"{arm} arm requires non_product=true")
    comparability = document.get("comparability")
    if comparability not in _QA_COMPARABILITY_VALUES:
        _fail("comparability invalid")
    if arm == "qa-mem0-comparable" and comparability != "mem0-comparable":
        _fail("qa-mem0-comparable arm requires comparability=mem0-comparable")
    if comparability == "mem0-comparable" and arm != "qa-mem0-comparable":
        _fail("comparability=mem0-comparable requires the qa-mem0-comparable arm")
    if benchmark != "longmemeval" and comparability != "primary":
        _fail("mem0-comparable rows apply to LongMemEval only")
    family = (
        "structured"
        if benchmark == "locomo"
        else ("mem0-equivalent" if comparability == "mem0-comparable" else "official")
    )
    judge_prompts = document.get("judge_prompts")
    if not isinstance(judge_prompts, dict) or not judge_prompts:
        _fail("judge_prompts must be a non-empty object")
    for key, identity in judge_prompts.items():
        if not isinstance(key, str) or not key:
            _fail("judge_prompts keys must be non-empty strings")
        _validate_prompt_identity(identity, f"judge_prompts.{key}")
        try:
            canonical = _qa_prompts.identity_for_prompt_key(str(benchmark), family, key)
        except Exception as exc:
            _fail(f"judge_prompts.{key} is not a valid prompt key for {benchmark}/{family}: {exc}")
            raise AssertionError from exc
        if identity != canonical:
            _fail(f"judge_prompts.{key} must equal the canonical prompt identity")
    composite = _qa_prompts.composite_prompt_identity(str(benchmark), family=family, identities=judge_prompts)
    if judge_prompt != composite:
        _fail("judge_prompt must equal the composite identity of judge_prompts")
    if document["prompt_version"] != f"{judge_prompt['name']}@{judge_prompt['version']}":
        _fail("prompt_version must identify the judge prompt")
    if family == "mem0-equivalent" and judge_prompt["name"] != _qa_prompts.LONGMEMEVAL_MEM0_NAME:
        _fail("mem0-comparable rows must record the own-reimplementation prompt identity")
    if document.get("judge_mode") not in _QA_JUDGE_MODES:
        _fail("judge_mode invalid")
    caveat = document.get("judge_caveat")
    assert isinstance(caveat, str)
    if "43.67%" not in caveat or "86.33%" not in caveat:
        _fail("judge_caveat must disclose LoCoMo judge validity caveats (43.67% vs 86.33%)")
    cutoffs = _cutoffs_list(document.get("cutoffs"), "cutoffs")
    requested = _cutoffs_list(document.get("requested_cutoffs"), "requested_cutoffs")
    if not set(cutoffs).issubset(set(requested)):
        _fail("cutoffs must be a subset of requested_cutoffs")
    deviations = document.get("cutoff_deviations")
    if not isinstance(deviations, list):
        _fail("cutoff_deviations must be a list")
    deviated: list[int] = []
    for index, entry in enumerate(deviations):
        label = f"cutoff_deviations[{index}]"
        if not isinstance(entry, dict) or set(entry) != _QA_DEVIATION_KEYS:
            _fail(f"{label} keys mismatch")
        cutoff = entry.get("cutoff")
        if not _is_int(cutoff) or cutoff not in requested:
            _fail(f"{label}.cutoff must be a requested cutoff")
        if entry.get("action") not in {"omitted", "clamped"}:
            _fail(f"{label}.action invalid")
        if not isinstance(entry.get("reason"), str) or not entry["reason"]:
            _fail(f"{label}.reason must be a non-empty string")
        deviated.append(cutoff)
    missing_requested = [cutoff for cutoff in requested if cutoff not in cutoffs]
    for cutoff in missing_requested:
        if cutoff not in deviated:
            _fail(f"cutoff {cutoff} was dropped without an explicit deviation record")
    retrieval_params = document["retrieval_params"]
    assert isinstance(retrieval_params, dict)
    top_k = retrieval_params.get("top_k")
    if not _is_int(top_k) or top_k < 1:
        _fail("retrieval_params.top_k must be a positive integer")
    if max(cutoffs) > top_k:
        _fail("cutoffs must not exceed retrieval_params.top_k")
    if not non_product and top_k > PRODUCT_RECALL_TOP_K_LIMIT:
        _fail("product-arm retrieval_params.top_k must not exceed the product recall cap of 100")
    if retrieval_params.get("non_product") is not non_product:
        _fail("retrieval_params.non_product must equal non_product")
    if retrieval_params.get("effective_top_k") != top_k:
        _fail("retrieval_params.effective_top_k must equal retrieval_params.top_k")
    requested_top_k = retrieval_params.get("requested_top_k")
    if not _is_int(requested_top_k) or requested_top_k < top_k:
        _fail("retrieval_params.requested_top_k must be an integer >= top_k")
    expected_limit = None if non_product else PRODUCT_RECALL_TOP_K_LIMIT
    if retrieval_params.get("top_k_limit") != expected_limit:
        _fail("retrieval_params.top_k_limit must match the arm product cap")
    if retrieval_params.get("cutoffs") != list(cutoffs):
        _fail("retrieval_params.cutoffs must equal cutoffs")
    if retrieval_params.get("requested_cutoffs") != list(requested):
        _fail("retrieval_params.requested_cutoffs must equal requested_cutoffs")
    if retrieval_params.get("cutoff_deviations") != deviations:
        _fail("retrieval_params.cutoff_deviations must equal cutoff_deviations")
    top_k_deviation = retrieval_params.get("top_k_deviation")
    if requested_top_k != top_k:
        expected_deviation_keys = {"field", "requested", "effective", "reason"}
        if not isinstance(top_k_deviation, dict) or set(top_k_deviation) != expected_deviation_keys:
            _fail("retrieval_params.top_k_deviation is required when top_k is clamped")
        if (
            top_k_deviation.get("field") != "top_k"
            or top_k_deviation.get("requested") != requested_top_k
            or top_k_deviation.get("effective") != top_k
            or not isinstance(top_k_deviation.get("reason"), str)
            or not top_k_deviation["reason"]
        ):
            _fail("retrieval_params.top_k_deviation does not describe the clamp")
    elif top_k_deviation is not None:
        _fail("retrieval_params.top_k_deviation must be null when top_k is not clamped")
    if missing_requested and not deviations:
        _fail("omitted cutoffs require explicit cutoff_deviations")
    if document.get("stage") not in _QA_STAGE_VALUES:
        _fail("stage invalid")
    total_tokens = document.get("tokens_used")
    if not _is_int(total_tokens) or total_tokens < 0:
        _fail("tokens_used must be a non-negative integer")
    if not isinstance(document.get("qa_protocol"), dict):
        _fail("qa_protocol must be an object")
    _validate_qa_budget(document.get("budget"))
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
    non_claimable = document.get("non_claimable")
    if not isinstance(non_claimable, bool):
        _fail("non_claimable must be a boolean")
    if limit is not None and not non_claimable:
        _fail("limit requires non_claimable=true")
    items = document.get("items")
    if not isinstance(items, list):
        _fail("items must be a list")
    stage = document.get("stage")
    for index, item in enumerate(items):
        _validate_qa_item(item, index, benchmark=benchmark, cutoffs=cutoffs, stage=stage, family=family)
    qids = [item["qid"] for item in items]
    if len(qids) != len(set(qids)):
        _fail("items contain duplicate qid values")
    used_prompt_keys = {str(item["judge_prompt_key"]) for item in items}
    if used_prompt_keys != set(judge_prompts):
        _fail("judge_prompts keys must equal the judge_prompt_key values used by items")
    count = document.get("n")
    if not _is_int(count) or count < 0 or count != len(items):
        _fail("n must equal item count")
    _validate_qa_aggregates(document.get("aggregates"), items, cutoffs)
    if document.get("determinism_digest") != determinism_digest(items):
        _fail("determinism digest mismatch")
    if document.get("evaluated_answers_digest") != qa_evaluated_answers_digest(items):
        _fail("evaluated answers digest mismatch")
    _validate_determinism_restores(document.get("determinism_restores"), str(document["determinism_digest"]))
    _validate_cost_model(document.get("cost_model"))


def serialize_result(document: Mapping[str, Any]) -> str:
    validate_result(document)
    try:
        return canonical_json(dict(document))
    except (TypeError, ValueError) as exc:
        raise ResultSchemaError(f"result is not serializable: {exc}") from exc

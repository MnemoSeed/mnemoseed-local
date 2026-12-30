from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import pytest
from bench_support import run_fake

from mnemoseed_local.eval.benchmarks import schema
from mnemoseed_local.eval.benchmarks.errors import ResultSchemaError


def _result(tmp_path: Path) -> dict[str, Any]:
    return run_fake(tmp_path, split="dev", limit=None).result


def test_result_contains_all_contract_fields(tmp_path: Path) -> None:
    result = _result(tmp_path)
    required = {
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
    assert set(result) == required
    assert result["schema"] == "mnemoseed.bench-result/1"
    assert result["benchmark"] == "longmemeval"
    assert result["mode"] == "retrieval"
    assert result["arm"] == "r1"
    assert result["status"] == "complete"
    assert result["answerer_model"] is None
    assert result["judge_model"] is None
    assert result["prompt_version"] is None
    assert result["fusion_weights_digest"] is None
    assert result["now_basis"]
    assert result["determinism_restores"] is None
    assert result["latency_ms"] >= 0.0
    assert result["rss_mb"] is None or result["rss_mb"] >= 0.0
    assert result["reference_protocol"] == "mempalace-raw-session@81c20ee"
    assert result["reference_embedder"] == "chroma-default/all-MiniLM-L6-v2"
    assert result["embedder_model_version"].startswith("fake_embedder@")
    assert len(result["cost_model"]) == 3


def test_validate_result_accepts_unknown_rss(tmp_path: Path) -> None:
    doc = _result(tmp_path)
    doc["rss_mb"] = None
    schema.validate_result(doc)


def test_result_serialize_roundtrip_and_validation(tmp_path: Path) -> None:
    result = _result(tmp_path)
    schema.validate_result(result)
    serialized = schema.serialize_result(result)
    assert json.loads(serialized) == result
    assert "\n" not in serialized
    schema.validate_result(json.loads(serialized))


@pytest.mark.parametrize(
    "mutation",
    [
        lambda doc: doc.pop("config_digest"),
        lambda doc: doc.__setitem__("schema", "other/1"),
        lambda doc: doc.__setitem__("status", "unknown"),
        lambda doc: doc.__setitem__("mode", "chat"),
        lambda doc: doc.__setitem__("split", "bogus"),
        lambda doc: doc.__setitem__("n", doc["n"] + 1),
        lambda doc: doc.__setitem__("latency_ms", float("nan")),
        lambda doc: doc.__setitem__("dataset_sha256", "short"),
        lambda doc: doc.__setitem__("determinism_digest", "0" * 64),
        lambda doc: doc["aggregates"]["overall"].pop("n"),
        lambda doc: doc["aggregates"]["overall"].__setitem__("n", 99),
        lambda doc: doc["items"][0].pop("qid"),
        lambda doc: doc["items"][0].__setitem__("served_ids", "not-a-list"),
        lambda doc: doc["items"][0]["metrics"].__setitem__("session_recall_any@5", 2.0),
        lambda doc: doc.__setitem__("cost_model", doc["cost_model"][:2]),
        lambda doc: doc.__setitem__("unknown_field", True),
    ],
)
def test_validate_result_rejects_invalid_documents(tmp_path: Path, mutation: Any) -> None:
    doc = _result(tmp_path)
    mutated = copy.deepcopy(doc)
    mutation(mutated)
    with pytest.raises(ResultSchemaError):
        schema.validate_result(mutated)


def test_serialize_rejects_non_finite_values(tmp_path: Path) -> None:
    doc = _result(tmp_path)
    doc["latency_ms"] = math.inf
    with pytest.raises(ResultSchemaError):
        schema.serialize_result(doc)


def test_validate_result_rejects_mismatched_determinism_digest(tmp_path: Path) -> None:
    doc = _result(tmp_path)
    doc["determinism_digest"] = "f" * 64
    with pytest.raises(ResultSchemaError, match="determinism"):
        schema.validate_result(doc)


def test_determinism_digest_covers_qid_served_ids_ranks_metrics_and_fallback_matches(
    tmp_path: Path,
) -> None:
    result = _result(tmp_path)
    items = copy.deepcopy(result["items"])
    baseline = schema.determinism_digest(items)
    assert baseline == result["determinism_digest"]

    noisy = copy.deepcopy(items)
    noisy[0]["latency_ms"] = 999.0
    noisy[0]["run_id"] = "other-run"
    noisy[0]["timestamp"] = "1999-01-01T00:00:00Z"
    noisy[0]["rss_mb"] = 123.0
    assert schema.determinism_digest(noisy) == baseline

    changed_ids = copy.deepcopy(items)
    changed_ids[0]["served_ids"] = list(reversed(changed_ids[0]["served_ids"]))
    assert schema.determinism_digest(changed_ids) != baseline

    changed_rank = copy.deepcopy(items)
    changed_rank[0]["hit_rank"] = 9
    assert schema.determinism_digest(changed_rank) != baseline

    changed_metric = copy.deepcopy(items)
    changed_metric[0]["metrics"]["binary_ndcg@10"] = 0.123
    assert schema.determinism_digest(changed_metric) != baseline

    changed_qid = copy.deepcopy(items)
    changed_qid[0]["qid"] = "other"
    assert schema.determinism_digest(changed_qid) != baseline

    changed_fallback = copy.deepcopy(items)
    changed_fallback[0]["fallback_matches"] = int(changed_fallback[0]["fallback_matches"]) + 1
    assert schema.determinism_digest(changed_fallback) != baseline


def test_r1_items_and_cells_report_tokens_floor_and_returned_counters(tmp_path: Path) -> None:
    result = _result(tmp_path)
    for item in result["items"]:
        assert item["tokens_used"] is None
        assert item["floor_dropped"] == 0
        assert item["returned_count"] == len(item["served_ids"])
        assert item["fallback_matches"] == 0
    overall = result["aggregates"]["overall"]
    assert overall["tokens_used"] is None
    assert overall["fallback_matches"] == 0
    expected_mean = sum(item["returned_count"] for item in result["items"]) / result["n"]
    assert overall["returned_count_mean"] == pytest.approx(expected_mean)


def test_validate_result_validates_present_determinism_restores(tmp_path: Path) -> None:
    doc = _result(tmp_path)
    digest = doc["determinism_digest"]
    doc["determinism_restores"] = [
        {"restore": 1, "digest": digest, "state_digest": "b" * 64},
        {"restore": 2, "digest": digest, "state_digest": "b" * 64},
    ]
    schema.validate_result(doc)

    bad_entries = [
        [{"restore": 1, "digest": digest}],
        [{"restore": 0, "digest": digest, "state_digest": "b" * 64}],
        [{"restore": 3, "digest": digest, "state_digest": "b" * 64}],
        [
            {"restore": 1, "digest": digest, "state_digest": "b" * 64},
            {"restore": 3, "digest": digest, "state_digest": "b" * 64},
        ],
        [{"restore": 1, "digest": "short", "state_digest": "b" * 64}],
        [{"restore": 1, "digest": "c" * 64, "state_digest": "b" * 64}],
        [{"restore": 1, "digest": digest, "state_digest": "b" * 64, "extra": True}],
        [
            {"restore": 1, "digest": digest, "state_digest": "b" * 64},
            {"restore": 1, "digest": digest, "state_digest": "b" * 64},
        ],
    ]
    for value in bad_entries:
        mutated = copy.deepcopy(doc)
        mutated["determinism_restores"] = value
        with pytest.raises(ResultSchemaError):
            schema.validate_result(mutated)


def test_validate_result_rejects_measured_cost_row_without_elapsed_ms(tmp_path: Path) -> None:
    doc = _result(tmp_path)
    schema.validate_result(doc)
    mutated = copy.deepcopy(doc)
    mutated["cost_model"][2]["status"] = "measured"
    mutated["cost_model"][2]["elapsed_ms"] = None
    with pytest.raises(ResultSchemaError, match="elapsed_ms"):
        schema.validate_result(mutated)

    skipped = copy.deepcopy(doc)
    skipped["cost_model"][2]["status"] = "skipped"
    skipped["cost_model"][2]["elapsed_ms"] = None
    schema.validate_result(skipped)

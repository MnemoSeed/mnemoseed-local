"""Result journal reading and summaries for benchmark runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.benchmarks.errors import BenchmarkError
from mnemoseed_local.eval.benchmarks.schema import RESULT_SCHEMA, validate_result


def read_records(path: Path) -> list[dict[str, Any]]:
    results_path = Path(path)
    try:
        text = results_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BenchmarkError(f"cannot read results file: {exc}") from exc
    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            decoded = json.loads(line)
        except ValueError as exc:
            raise BenchmarkError(f"invalid results line {line_number}: {exc}") from exc
        if not isinstance(decoded, dict):
            raise BenchmarkError(f"invalid results line {line_number}: object required")
        records.append(decoded)
    return records


def latest_result(path: Path) -> dict[str, Any]:
    records = read_records(path)
    for record in reversed(records):
        if record.get("schema") == RESULT_SCHEMA:
            validate_result(record)
            return record
    raise BenchmarkError("results file contains no bench-result record")


def summarize_results(path: Path) -> dict[str, Any]:
    result = latest_result(path)
    return {
        "schema": result["schema"],
        "run_id": result["run_id"],
        "timestamp": result["timestamp"],
        "benchmark": result["benchmark"],
        "dataset": result["dataset"],
        "dataset_revision": result["dataset_revision"],
        "dataset_sha256": result["dataset_sha256"],
        "license": result["license"],
        "split": result["split"],
        "split_sha256": result["split_sha256"],
        "mode": result["mode"],
        "arm": result["arm"],
        "code_revision": result["code_revision"],
        "harness_version": result["harness_version"],
        "status": result["status"],
        "config_digest": result["config_digest"],
        "embedder_model_version": result["embedder_model_version"],
        "retrieval_params": result["retrieval_params"],
        "reference_protocol": result["reference_protocol"],
        "reference_embedder": result["reference_embedder"],
        "now_basis": result["now_basis"],
        "cache_stats": result["cache_stats"],
        "latency_ms": result["latency_ms"],
        "rss_mb": result["rss_mb"],
        "limit": result["limit"],
        "sample_digest": result["sample_digest"],
        "non_claimable": result["non_claimable"],
        "n": result["n"],
        "aggregates": result["aggregates"],
        "determinism_digest": result["determinism_digest"],
        "determinism_restores": result["determinism_restores"],
        "cost_model": result["cost_model"],
    }

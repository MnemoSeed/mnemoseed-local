"""Warm smoke measurement for the LongMemEval R2 product arm on a fake fixture.

Reporting-only: prints measured wall-clock, ingest cost row, RSS, and the
pre-registered budget comparison. Never touches real LongMemEval data, the live
home, or a reserved port.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_support import (  # noqa: E402
    product_embed_override,
    r2_entries,
    r2_split,
    r2_vectors,
    read_jsonl,
    write_manifest,
    write_model_cache,
)

from mnemoseed_local.eval.benchmarks import product_arm, runner, schema  # noqa: E402
from mnemoseed_local.eval.realcorpus_recall.manifest import tested_code_revision  # noqa: E402

PRE_REGISTERED_BUDGET = {
    "fixture": "fake LongMemEval dev split n=2; deterministic fixture embedder; fake model cache",
    "warm_r2_default_total_s": 60.0,
    "warm_r2_matched_k_total_s": 60.0,
    "both_arms_total_s": 120.0,
    "r2_ingest_cost_row_s": 30.0,
    "rss_mb_ceiling": 2048.0,
}


def _run_arm(
    base: Path,
    *,
    arm: str,
    matched_k: int,
) -> dict[str, Any]:
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=r2_entries(), split=r2_split())
    override = product_embed_override(r2_vectors())
    out = base / f"{arm}.jsonl"
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        split="dev",
        arm=arm,
        matched_k=matched_k,
        code_revision=tested_code_revision(),
    )
    started = time.perf_counter()
    result = product_arm.run_product(request, embed_override=override)
    wall_s = time.perf_counter() - started
    schema.validate_result(result)
    ingest_row = result["cost_model"][2]
    overall = result["aggregates"]["overall"]
    return {
        "arm": arm,
        "matched_k": matched_k if arm == product_arm.ARM_R2_MATCHED_K else None,
        "n": result["n"],
        "code_revision": result["code_revision"],
        "wall_s": round(wall_s, 3),
        "ingest_cost_row_s": (
            round(float(ingest_row["elapsed_ms"]) / 1000.0, 3)
            if ingest_row["elapsed_ms"] is not None
            else None
        ),
        "ingest_cost_status": ingest_row["status"],
        "rss_mb": result["rss_mb"],
        "empty_response_rate": overall["empty_response_rate"],
        "floor_dropped": overall["floor_dropped"],
        "tokens_used": overall["tokens_used"],
        "returned_count_mean": overall["returned_count_mean"],
        "metrics": {
            key: overall[key] for key in ("session_recall_any@5", "session_recall_any@10", "binary_ndcg@10")
        },
        "determinism_digest": result["determinism_digest"],
        "restores": result["determinism_restores"],
        "out": str(out),
        "journal_lines": len(read_jsonl(out)),
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="r2-smoke-") as scratch:
        root = Path(scratch)
        default = _run_arm(root / "default", arm=product_arm.ARM_R2_DEFAULT, matched_k=10)
        matched = _run_arm(root / "matched", arm=product_arm.ARM_R2_MATCHED_K, matched_k=10)
    total_s = round(default["wall_s"] + matched["wall_s"], 3)
    checks = {
        "warm_r2_default_total_s": default["wall_s"] <= PRE_REGISTERED_BUDGET["warm_r2_default_total_s"],
        "warm_r2_matched_k_total_s": matched["wall_s"] <= PRE_REGISTERED_BUDGET["warm_r2_matched_k_total_s"],
        "both_arms_total_s": total_s <= PRE_REGISTERED_BUDGET["both_arms_total_s"],
        "r2_ingest_cost_row_s": all(
            (row["ingest_cost_row_s"] or 0.0) <= PRE_REGISTERED_BUDGET["r2_ingest_cost_row_s"]
            for row in (default, matched)
        ),
        "rss_mb_ceiling": all(
            row["rss_mb"] is None or row["rss_mb"] <= PRE_REGISTERED_BUDGET["rss_mb_ceiling"]
            for row in (default, matched)
        ),
    }
    report = {
        "pre_registered_budget": PRE_REGISTERED_BUDGET,
        "measured": {"default": default, "matched_k": matched, "both_arms_total_s": total_s},
        "within_budget": checks,
        "all_within_budget": all(checks.values()),
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

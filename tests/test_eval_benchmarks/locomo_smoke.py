"""Warm smoke measurement for the LoCoMo Mode R arms on a fake fixture.

Reporting-only: prints measured wall-clock, cost rows, RSS, and the pre-registered
budget comparison. Never touches real LoCoMo data, the live home, or a reserved port.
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
    FakeEmbedder,
    locomo_product_sample,
    locomo_product_split,
    locomo_product_vectors,
    locomo_r1_sample,
    locomo_r1_split,
    locomo_r1_vectors,
    make_provider,
    product_embed_override,
    read_jsonl,
    write_manifest,
    write_model_cache,
)

from mnemoseed_local.eval.benchmarks import (  # noqa: E402
    locomo_product,
    locomo_runner,
    metrics,
    product_arm,
    runner,
    schema,
)

PRE_REGISTERED_BUDGET = {
    "fixture": "fake LoCoMo dev split n=4 (1 conversation, 4 qa); deterministic fixture embedder; "
    "fake model cache; reporting-only, non-claimable",
    "warm_r1_session_total_s": 30.0,
    "warm_r1_dialog_total_s": 30.0,
    "warm_r2_default_total_s": 60.0,
    "warm_r2_matched_k_total_s": 60.0,
    "all_arms_total_s": 180.0,
    "r2_ingest_cost_row_s": 30.0,
    "rss_mb_ceiling": 2048.0,
}


def _overall_summary(result: dict[str, Any], metric_name: str) -> dict[str, Any]:
    overall = result["aggregates"]["overall"]
    return {
        "n": result["n"],
        metric_name: overall[metric_name],
        "empty_response_rate": overall["empty_response_rate"],
        "floor_dropped": overall["floor_dropped"],
        "tokens_used": overall["tokens_used"],
        "returned_count_mean": overall["returned_count_mean"],
    }


def _base_report(result: dict[str, Any], out: Path, wall_s: float) -> dict[str, Any]:
    schema.validate_result(result)
    metric_keys = [
        key for key in result["aggregates"]["overall"] if key.startswith(metrics.EVIDENCE_METRIC_PREFIX)
    ]
    assert len(metric_keys) == 1
    return {
        "n": result["n"],
        "wall_s": round(wall_s, 3),
        "rss_mb": result["rss_mb"],
        "sample_digest": result["sample_digest"],
        "determinism_digest": result["determinism_digest"],
        "non_claimable": result["non_claimable"],
        "cost_model": [
            {
                "phase": row["phase"],
                "status": row["status"],
                "elapsed_ms": row["elapsed_ms"],
            }
            for row in result["cost_model"]
        ],
        "aggregates": _overall_summary(result, metric_keys[0]),
        "out": str(out),
        "journal_lines": len(read_jsonl(out)),
    }


def _run_r1(base: Path, *, granularity: str) -> dict[str, Any]:
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[locomo_r1_sample()],
        split=locomo_r1_split(),
    )
    embedder = FakeEmbedder(locomo_r1_vectors(), strict_vectors=True)
    out = base / f"r1-{granularity}.jsonl"
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        cache_dir=base / "cache",
        benchmark="locomo",
        arm="r1",
        granularity=granularity,
        split="dev",
        code_revision="locomo-smoke",
    )
    started = time.perf_counter()
    result = locomo_runner.run_locomo_retrieval(request, embedder_provider=make_provider(embedder))
    wall_s = time.perf_counter() - started
    report = _base_report(result, out, wall_s)
    report.update(
        {
            "arm": "r1",
            "granularity": granularity,
            "top_k": result["retrieval_params"]["top_k"],
        }
    )
    return report


def _run_r2(base: Path, *, arm: str, matched_k: int) -> dict[str, Any]:
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[locomo_product_sample()],
        split=locomo_product_split(),
    )
    override = product_embed_override(locomo_product_vectors())
    out = base / f"{arm}.jsonl"
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        benchmark="locomo",
        arm=arm,
        matched_k=matched_k,
        split="dev",
        code_revision="locomo-smoke",
    )
    started = time.perf_counter()
    result = locomo_product.run_locomo_product(request, embed_override=override)
    wall_s = time.perf_counter() - started
    report = _base_report(result, out, wall_s)
    report.update(
        {
            "arm": arm,
            "granularity": result["retrieval_params"]["granularity"],
            "top_k": result["retrieval_params"]["top_k"],
            "matched_k": matched_k if arm == product_arm.ARM_R2_MATCHED_K else None,
        }
    )
    return report


def smoke_report(root: Path) -> dict[str, Any]:
    r1_session = _run_r1(root / "r1-session", granularity="session")
    r1_dialog = _run_r1(root / "r1-dialog", granularity="dialog")
    r2_default = _run_r2(root / "r2-default", arm=product_arm.ARM_R2_DEFAULT, matched_k=10)
    r2_matched = _run_r2(root / "r2-matched", arm=product_arm.ARM_R2_MATCHED_K, matched_k=10)
    arms = {
        "r1_session": r1_session,
        "r1_dialog": r1_dialog,
        "r2_default": r2_default,
        "r2_matched_k": r2_matched,
    }
    total_s = round(sum(arm["wall_s"] for arm in arms.values()), 3)
    checks = {
        "warm_r1_session_total_s": r1_session["wall_s"] <= PRE_REGISTERED_BUDGET["warm_r1_session_total_s"],
        "warm_r1_dialog_total_s": r1_dialog["wall_s"] <= PRE_REGISTERED_BUDGET["warm_r1_dialog_total_s"],
        "warm_r2_default_total_s": r2_default["wall_s"] <= PRE_REGISTERED_BUDGET["warm_r2_default_total_s"],
        "warm_r2_matched_k_total_s": r2_matched["wall_s"]
        <= PRE_REGISTERED_BUDGET["warm_r2_matched_k_total_s"],
        "all_arms_total_s": total_s <= PRE_REGISTERED_BUDGET["all_arms_total_s"],
        "r2_ingest_cost_row_s": all(
            (row["cost_model"][2]["elapsed_ms"] or 0.0)
            <= PRE_REGISTERED_BUDGET["r2_ingest_cost_row_s"] * 1000.0
            for row in (r2_default, r2_matched)
        ),
        "rss_mb_ceiling": all(
            arm["rss_mb"] is None or arm["rss_mb"] <= PRE_REGISTERED_BUDGET["rss_mb_ceiling"]
            for arm in arms.values()
        ),
    }
    return {
        "pre_registered_budget": PRE_REGISTERED_BUDGET,
        "measured": {**arms, "all_arms_total_s": total_s},
        "within_budget": checks,
        "all_within_budget": all(checks.values()),
        "claimable": False,
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="locomo-smoke-") as scratch:
        report = smoke_report(Path(scratch))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

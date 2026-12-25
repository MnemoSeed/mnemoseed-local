"""Cost-model rows reported for benchmark runs."""

from __future__ import annotations

from typing import Any

COST_PHASES = (
    "cold_cache_build",
    "warm_r1",
    "r2_ingest_seeded_model_uncached_embeddings",
)


def build_cost_rows(
    *,
    cold_cache_build_ms: float,
    cold_cache_misses: int,
    warm_r1_ms: float,
    warm_items: int,
) -> list[dict[str, Any]]:
    cold_status = "measured" if cold_cache_misses > 0 else "skipped"
    warm_status = "measured" if warm_items > 0 else "skipped"
    return [
        {
            "phase": COST_PHASES[0],
            "status": cold_status,
            "elapsed_ms": max(float(cold_cache_build_ms), 0.0) if cold_status == "measured" else 0.0,
            "detail": f"{cold_cache_misses} cache misses embedded",
        },
        {
            "phase": COST_PHASES[1],
            "status": warm_status,
            "elapsed_ms": max(float(warm_r1_ms), 0.0) if warm_status == "measured" else 0.0,
            "detail": f"{warm_items} questions retrieved",
        },
        {
            "phase": COST_PHASES[2],
            "status": "not_measured",
            "elapsed_ms": None,
            "detail": "requires the product ingest arm",
        },
    ]

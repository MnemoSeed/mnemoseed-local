"""Cost-model rows reported for benchmark runs.

Three rows are always emitted:

- ``cold_cache_build`` measures the wall time spent inside cache-miss embedder
  calls, over the small-file per-key JSON embedding cache layout.
- ``warm_r1`` measures the wall time of newly computed question retrievals
  (query embedding plus exact cosine ranking), not cache-read IO alone.
- ``r2_ingest_seeded_model_uncached_embeddings`` measures the product ingest
  phase (events plus session settlement over the seeded embedder with no
  embedding cache).
"""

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
    r2_ingest_ms: float | None = None,
    r2_ingest_detail: str | None = None,
) -> list[dict[str, Any]]:
    cold_status = "measured" if cold_cache_misses > 0 else "skipped"
    warm_status = "measured" if warm_items > 0 else "skipped"
    if r2_ingest_ms is None:
        r2_row: dict[str, Any] = {
            "phase": COST_PHASES[2],
            "status": "not_measured",
            "elapsed_ms": None,
            "detail": "requires the product ingest arm",
        }
    else:
        r2_row = {
            "phase": COST_PHASES[2],
            "status": "measured",
            "elapsed_ms": max(float(r2_ingest_ms), 0.0),
            "detail": r2_ingest_detail or "product ingest; seeded embedder, uncached embeddings",
        }
    return [
        {
            "phase": COST_PHASES[0],
            "status": cold_status,
            "elapsed_ms": max(float(cold_cache_build_ms), 0.0) if cold_status == "measured" else 0.0,
            "detail": f"{cold_cache_misses} unique uncached embeddings; embedder call wall time",
        },
        {
            "phase": COST_PHASES[1],
            "status": warm_status,
            "elapsed_ms": max(float(warm_r1_ms), 0.0) if warm_status == "measured" else 0.0,
            "detail": f"{warm_items} question retrievals; wall time incl. query embedding and ranking",
        },
        r2_row,
    ]

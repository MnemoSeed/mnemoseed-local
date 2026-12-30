"""Frozen product recall clock and shared ingest/recall clock basis helpers."""

from __future__ import annotations

from collections.abc import Sequence

FIXED_NOW_EPOCH = 1704067200.0


def combine_clock_basis(bases: Sequence[str], *, dated: str) -> str:
    values = set(bases)
    if not values or values == {"fixed_run_clock"}:
        return "fixed_run_clock"
    if values == {dated}:
        return dated
    return f"{dated}_or_fixed_run_clock"

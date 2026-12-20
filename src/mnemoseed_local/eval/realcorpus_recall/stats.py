"""Clopper-Pearson claim statistics for the judge outcome."""

from __future__ import annotations

import math
from dataclasses import dataclass

CLAIM_ALPHA = 0.05
CLAIM_TARGET = 0.95
MIN_N_TABLE = {0: 59, 1: 93, 2: 124, 3: 153}

_BRACKET = 1e-12
_MAX_ITERATIONS = 200


@dataclass(frozen=True)
class ClaimVerdict:
    hits: int
    n: int
    misses: int
    lower: float
    target: float
    passes: bool


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_alpha(alpha: float) -> None:
    if isinstance(alpha, bool) or not isinstance(alpha, int | float):
        raise ValueError("alpha must be a number")
    if not math.isfinite(alpha) or not 0.0 < alpha < 1.0:
        raise ValueError("alpha must lie in (0, 1)")


def _tail_probability(hits: int, n: int, lower: float) -> float:
    return math.fsum(math.comb(n, k) * (lower**k) * ((1.0 - lower) ** (n - k)) for k in range(hits, n + 1))


def clopper_pearson_lower(hits: int, n: int, alpha: float = CLAIM_ALPHA) -> float:
    if not _is_int(hits) or not _is_int(n):
        raise ValueError("hits and n must be integers")
    if n < 1 or hits < 0 or hits > n:
        raise ValueError("require n >= 1 and 0 <= hits <= n")
    _check_alpha(alpha)
    if hits == 0:
        return 0.0
    if hits == n:
        return float(alpha ** (1.0 / n))
    lo, hi = 0.0, 1.0
    for _ in range(_MAX_ITERATIONS):
        mid = (lo + hi) / 2.0
        if _tail_probability(hits, n, mid) < alpha:
            lo = mid
        else:
            hi = mid
        if hi - lo < _BRACKET:
            break
    return (lo + hi) / 2.0


def min_n_for_misses(misses: int, alpha: float = CLAIM_ALPHA, target: float = CLAIM_TARGET) -> int:
    if not _is_int(misses) or misses < 0:
        raise ValueError("misses must be a non-negative integer")
    _check_alpha(alpha)
    if isinstance(target, bool) or not isinstance(target, int | float):
        raise ValueError("target must be a number")
    if not math.isfinite(target) or not 0.0 < target < 1.0:
        raise ValueError("target must lie in (0, 1)")
    n = max(1, misses)
    while clopper_pearson_lower(n - misses, n, alpha) < target:
        n += 1
    return n


def claim_verdict(hits: int, n: int) -> ClaimVerdict:
    lower = clopper_pearson_lower(hits, n)
    return ClaimVerdict(
        hits=hits,
        n=n,
        misses=n - hits,
        lower=lower,
        target=CLAIM_TARGET,
        passes=lower >= CLAIM_TARGET,
    )

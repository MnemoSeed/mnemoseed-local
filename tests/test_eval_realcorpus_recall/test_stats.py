"""Clopper-Pearson claim statistics for the judge outcome."""

from __future__ import annotations

import math

import pytest

from mnemoseed_local.eval.realcorpus_recall.stats import (
    CLAIM_ALPHA,
    CLAIM_TARGET,
    MIN_N_TABLE,
    ClaimVerdict,
    claim_verdict,
    clopper_pearson_lower,
    min_n_for_misses,
)


def test_zero_hits_is_zero() -> None:
    assert clopper_pearson_lower(0, 10) == 0.0
    assert clopper_pearson_lower(0, 59) == 0.0


def test_all_hits_closed_form() -> None:
    for n in (59, 93, 124, 153):
        assert clopper_pearson_lower(n, n) == pytest.approx(0.05 ** (1 / n), abs=1e-9)
    assert clopper_pearson_lower(93, 93) == pytest.approx(0.968301111009, abs=1e-9)


def test_one_miss_at_93_claims() -> None:
    v = claim_verdict(92, 93)
    assert isinstance(v, ClaimVerdict)
    assert v.lower == pytest.approx(0.950006021612, abs=1e-9)
    assert v.hits == 92 and v.n == 93
    assert v.misses == 1 and v.target == 0.95 and v.passes is True


def test_three_misses_boundary() -> None:
    upper = claim_verdict(150, 153)
    assert upper.lower == pytest.approx(0.950104969621, abs=1e-9)
    assert upper.passes is True
    lower = claim_verdict(149, 152)
    assert lower.lower == pytest.approx(0.949781862699, abs=1e-9)
    assert lower.passes is False


def test_min_n_table_exact() -> None:
    tails = [0.048494525249, 0.049975795243, 0.049529777679, 0.049444798043]
    assert MIN_N_TABLE == {0: 59, 1: 93, 2: 124, 3: 153}
    for m, n in MIN_N_TABLE.items():
        assert min_n_for_misses(m) == n
        assert clopper_pearson_lower(n - m, n) >= 0.95
        assert clopper_pearson_lower(n - 1 - m, n - 1) < 0.95
        tail = math.fsum(math.comb(n, k) * 0.05**k * 0.95 ** (n - k) for k in range(m + 1))
        assert tail == pytest.approx(tails[m], abs=1e-9)


def test_invalid_arguments_raise() -> None:
    for hits, n in ((0, 0), (1, 0), (-1, 5), (6, 5)):
        with pytest.raises(ValueError):
            clopper_pearson_lower(hits, n)
    for alpha in (0.0, 1.0, -0.5):
        with pytest.raises(ValueError):
            clopper_pearson_lower(5, 10, alpha)
    with pytest.raises(ValueError):
        clopper_pearson_lower(True, 5)
    with pytest.raises(ValueError):
        clopper_pearson_lower(1, True)
    with pytest.raises(ValueError):
        clopper_pearson_lower(1.0, 5)
    with pytest.raises(ValueError):
        clopper_pearson_lower(0, 5, True)


def test_pinned_known_answers() -> None:
    assert clopper_pearson_lower(59, 59) == pytest.approx(0.950492390112, abs=1e-9)
    assert clopper_pearson_lower(58, 59) == pytest.approx(0.922102078481, abs=1e-9)
    assert clopper_pearson_lower(122, 124) == pytest.approx(0.950099828772, abs=1e-9)
    assert clopper_pearson_lower(1, 93) == pytest.approx(0.000551388729, abs=1e-9)


def test_claim_constants_and_extra_misses() -> None:
    assert CLAIM_ALPHA == 0.05
    assert CLAIM_TARGET == 0.95
    assert min_n_for_misses(4) > MIN_N_TABLE[3]
    with pytest.raises(ValueError):
        min_n_for_misses(-1)
    with pytest.raises(ValueError):
        min_n_for_misses(True)
    with pytest.raises(ValueError):
        claim_verdict(4, 3)

"""The admission/ranking split of a vector read (K2, storage kernel v2 §3.3).

``StaticAdmission`` carries the columns the vector table owns and
``DynamicRank`` carries the score bands a row must clear, so the read path can
evaluate the bands against CURRENT weights instead of the frozen vector column.
The mapping is a lossless pair over ``ChunkFilter``: no field may be dropped,
and the band evaluation must mirror the SQL the legacy path renders.
"""

from __future__ import annotations

import pytest

from mnemoseed_local.storage.ports import ChunkFilter, DynamicRank, StaticAdmission

_FILTER = ChunkFilter(
    profile_id="alice",
    min_decay=0.4,
    pin_min_decay=0.15,
    ingested_after=10.0,
    ingested_before=20.0,
    session_id="s1",
    turn_start=1,
    turn_end=9,
    entities=("AtlasDb",),
    chunk_ids=("c1", "c2"),
    consolidated=False,
    needs_reconcile=True,
    entities_allow_missing=True,
    rules_not_null=True,
)


def test_static_admission_carries_every_admission_field() -> None:
    admission = StaticAdmission.from_filter(_FILTER)

    assert admission.profile_id == "alice"
    assert admission.ingested_after == 10.0
    assert admission.ingested_before == 20.0
    assert admission.session_id == "s1"
    assert (admission.turn_start, admission.turn_end) == (1, 9)
    assert admission.entities == ("AtlasDb",)
    assert admission.chunk_ids == ("c1", "c2")
    assert admission.consolidated is False
    assert admission.needs_reconcile is True
    assert admission.entities_allow_missing is True
    assert admission.rules_not_null is True


def test_static_admission_renders_a_filter_without_a_score_band() -> None:
    """The admission half must never smuggle a band into the storage filter."""

    admitted = StaticAdmission.from_filter(_FILTER).to_filter()

    assert admitted.min_decay == 0.0
    assert admitted.pin_min_decay is None
    assert admitted == ChunkFilter(
        profile_id="alice",
        ingested_after=10.0,
        ingested_before=20.0,
        session_id="s1",
        turn_start=1,
        turn_end=9,
        entities=("AtlasDb",),
        chunk_ids=("c1", "c2"),
        consolidated=False,
        needs_reconcile=True,
        entities_allow_missing=True,
        rules_not_null=True,
    )


def test_dynamic_rank_keeps_both_bands() -> None:
    rank = DynamicRank.from_filter(_FILTER)

    assert rank.min_decay == 0.4
    assert rank.pin_min_decay == 0.15
    assert rank.two_band is True


@pytest.mark.parametrize(
    ("decay", "pin", "expected"),
    [
        (0.40, False, True),
        (0.39, False, False),
        (0.39, True, True),  # inside the pin band, the flag is what admits it
        (0.20, True, True),  # rescued by the pin band
        (0.20, False, False),
        (0.14, True, False),
        (1.00, True, True),
    ],
)
def test_the_two_band_gate_mirrors_the_storage_predicate(decay: float, pin: bool, expected: bool) -> None:
    rank = DynamicRank(min_decay=0.4, pin_min_decay=0.15)

    assert rank.admits(decay, explicit_pin=pin) is expected


def test_a_pin_band_at_or_above_the_main_floor_binds_nothing() -> None:
    """The band only exists BELOW the main floor: the legacy SQL drops it too."""

    rank = DynamicRank(min_decay=0.4, pin_min_decay=0.4)

    assert rank.two_band is False
    assert rank.admits(0.39, explicit_pin=True) is False
    assert rank.admits(0.41, explicit_pin=False) is True


def test_a_zero_floor_renders_no_band_at_all() -> None:
    """A band is only a band below the main floor — the SQL has no other shape."""

    rank = DynamicRank(min_decay=0.0, pin_min_decay=0.2)

    assert rank.two_band is False
    assert rank.admits(0.1, explicit_pin=False) is True


def test_no_band_admits_every_row() -> None:
    rank = DynamicRank()

    assert rank.admits(0.0, explicit_pin=False) is True

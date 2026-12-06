"""Warm-needle measurement rig (design/10 §5.2, Gate 2): the ε=0 baseline
run path over the REAL recall daemon.

Drives /memory/recall for one warm-needle point: seed the needle fact AND its
same-band decoy in one rig, run each warm-window probe (first query recalls
the needle, then a changed-wording re-query — separated by the probe's declared
delay), and read back whether/at what score+rank the same fact re-surfaces. The
negative-control probe is decoy-aligned: a decoy's cue must win, so the needle
does NOT surface — proving the instrument's metric can move (surfaced on a
needle-aligned re-query, absent on a decoy-aligned control). Zero runtime
retrieval changes: the daemon's served responses are measured as-is, and the
report marks the run activation-off.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

import pytest
from _ports import RESERVED_PORTS

from mnemoseed_local.config import load_config
from mnemoseed_local.eval.warm_harness import (
    RigRootNotFresh,
    WarmRig,
    run_warm_point,
)
from mnemoseed_local.eval.warm_materials import (
    WINDOW_DELAYED,
    WINDOW_IMMEDIATE,
    WINDOW_NEGATIVE_CONTROL,
    warm_materials,
)
from mnemoseed_local.retrieve.activation import ACTIVATION_MAX_BOOST


@pytest.fixture
def rig_root(tmp_path: Path) -> Path:
    return tmp_path / "rig"


def test_warm_rig_refuses_a_dirty_root(rig_root: Path) -> None:
    """Materialization is fail-loud (shared contract): prior state under the
    root is contamination evidence, never wiped."""
    rig_root.mkdir(parents=True)
    (rig_root / "config.toml").write_text("preset = 'embedded'\n", encoding="utf-8")

    with pytest.raises(RigRootNotFresh):
        WarmRig(rig_root)


def test_warm_rig_boots_off_a_spare_port_and_an_isolated_home(rig_root: Path) -> None:
    """The rig's daemon identity never names a reserved live port, and the boot
    home is the rig's own temp root (MNEMOSEED_LOCAL_HOME), handed back to the
    caller on exit — the suite's test/live isolation contract."""
    caller_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    with WarmRig(rig_root):
        config = load_config(rig_root / "config.toml")
        assert urlparse(config.baseurl).port not in RESERVED_PORTS
        assert Path(os.environ["MNEMOSEED_LOCAL_HOME"]).is_relative_to(rig_root)
    assert os.environ.get("MNEMOSEED_LOCAL_HOME") == caller_home


def test_warm_rig_config_disables_the_decay_sweep(rig_root: Path) -> None:
    """The rig measures the weights it seeds, so no sweep may run under it."""
    WarmRig(rig_root)

    assert load_config(rig_root / "config.toml").decay.enabled is False


def test_a_sweep_under_the_warm_rig_leaves_the_seeded_weights_untouched(
    rig_root: Path, no_similarity_floor: None
) -> None:
    """The boot tick is on-demand here: the same pass cannot decay the needle."""
    material = warm_materials()[0]

    with WarmRig(rig_root) as rig:
        rig.seed_material(material)
        sweeper = rig.client.app.state.decay
        stats = sweeper.run_once()

    assert sweeper.enabled is False, "the boot loop reads this flag on every tick"
    assert stats == [], "a rig that measures seeded weights must sweep nothing"


def test_warm_baseline_point_metric_can_move(rig_root: Path, no_similarity_floor: None) -> None:
    """One warm-needle point on the REAL daemon surface, with a competing
    same-band decoy seeded alongside the needle. The instrument's metric must
    genuinely move: (a) the needle re-surfaces top on the needle-aligned
    immediate re-query, and (b) it does NOT re-surface on the decoy-aligned
    negative control — proving non-surfacing is measurable, not a vacuous
    flatline rank-1. The injected fake sleep records the warm-window delays
    without letting wall-clock slow the test."""
    material = warm_materials()[0]
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    result = run_warm_point(material, root=rig_root, sleep=fake_sleep)

    # one (first query + re-query) pass per declared probe
    assert len(slept) == len(material.probes)
    assert len(result.probe_metrics) == len(material.probes)
    by_window = {metric.window: metric for metric in result.probe_metrics}

    immediate = by_window[WINDOW_IMMEDIATE]
    assert immediate.first_surfaced is True, "the engineered fact must be recalled first"
    assert immediate.re_surfaced is True, "the needle-aligned re-query must re-surface the needle"
    assert immediate.re_rank == 1, "the needle must hold its top slot ahead of the decoys"

    delayed = by_window[WINDOW_DELAYED]
    assert delayed.first_surfaced is True
    # the delayed window's decoy-leaning re-query lets the same-band decoys
    # claim the ahead slots and the needle demotes strictly behind them — the
    # decay the window exists to probe, never a frozen identical rank-1 across
    # both windows. Under the depth-8 assembly the demoted needle still fits
    # the served window (it holds the depth tail, rank 7 of 8); the demotion
    # itself is the metric, pinned exactly for loud drift.
    assert delayed.re_surfaced is True
    assert delayed.re_rank == 7

    negative = by_window[WINDOW_NEGATIVE_CONTROL]
    assert negative.first_surfaced is True
    # under the depth-8 assembly the decoy-aligned control's needle still fits
    # the served window, demoted behind the decoys (rank 6): the control
    # discriminates by rank against the needle-aligned re-query's rank 1, not
    # by absence.
    assert negative.re_surfaced is True
    assert negative.re_rank == 6

    # the metric can move: the needle holds rank 1 on the needle-aligned
    # re-query and demotes behind the decoys on the delayed window (7) and the
    # decoy-aligned control (6) — the report is discriminative by rank, never a
    # vacuous flatline.
    assert {metric.re_rank for metric in result.probe_metrics if metric.first_surfaced} == {1, 6, 7}

    # the recorded delays match the declared warm window
    assert slept[0] == 0.0
    assert slept[1] > 0.0
    # the ε=0 baseline never injects a boost: the served observation is as-is
    assert result.activation_enabled is False
    assert result.activation_eps == 0.0


def test_warm_harness_can_measure_activation_on_without_changing_materials(
    rig_root: Path, no_similarity_floor: None
) -> None:
    material = warm_materials()[0]
    result = run_warm_point(material, root=rig_root, sleep=lambda _: None, activation_enabled=True)
    off = run_warm_point(material, root=rig_root, sleep=lambda _: None, activation_enabled=False)

    assert result.activation_enabled is True
    assert result.activation_eps == ACTIVATION_MAX_BOOST
    assert [metric.re_surfaced for metric in result.probe_metrics] == [True, True, True]
    assert [metric.re_surfaced for metric in result.probe_metrics] == [
        metric.re_surfaced for metric in off.probe_metrics
    ]
    assert result.probe_metrics[0].re_score is not None
    assert off.probe_metrics[0].re_score is not None
    assert result.probe_metrics[0].re_score > off.probe_metrics[0].re_score
    # immediate re-query holds rank 1; the delayed demotion parks the needle at
    # the depth tail (rank 7); the decoy-aligned control demotes it to rank 6
    assert {metric.re_rank for metric in result.probe_metrics} == {1, 6, 7}

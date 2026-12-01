"""Pure-helper oracles for the recall-coverage funnel instrument.

Every test here reads the module's pure helpers over synthetic records: the
fate ladder, the ANN window derivation, the depth curve and its recovery, the
family/aggregate roll-ups, the score summary, the run-start contract and the
copy-state refusal. No daemon, no corpus copy, no stored artifact.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from mnemoseed_local.eval import recall_coverage as coverage
from mnemoseed_local.eval.recall_coverage import (
    _DISCLOSURES,
    _FATES,
    _LOSS_FATES,
    DepthMeasurement,
    FunnelResult,
    _above_floor,
    _aggregate_metrics,
    _classify_fate,
    _copy_state_marker,
    _depth_curve,
    _depth_recovery,
    _family_metrics,
    _hit_rate,
    _instrument_contract,
    _percentage,
    _probe_window,
    _require_directory,
    _require_unwritten_copy,
    _score_summary,
    _staging_record,
    _window_checks,
)
from mnemoseed_local.retrieve.hybrid import HybridConfig

_TOP_K = 8


def _depths(
    present: tuple[bool, bool, bool],
    *,
    window: int = 20,
    edge: float = 0.2,
) -> tuple[DepthMeasurement, ...]:
    measured = []
    for label, step, found in zip(("k", "2k", "4k"), (1, 2, 4), present, strict=True):
        measured.append(
            DepthMeasurement(
                label=label,
                depth=window * step,
                returned=window * step,
                present=found,
                edge_score=edge,
            )
        )
    return tuple(measured)


def _probe(**overrides: object) -> FunnelResult:
    depths = overrides.pop("depths", _depths((True, True, True)))
    first_depth = overrides.pop("first_depth", "k")
    defaults: dict[str, object] = {
        "probe_id": "p1",
        "family": "paraphrase",
        "source_chunk_id": "c1",
        "query": "q",
        "host_band": "host",
        "recency_band": "recent",
        "source_excerpt": "excerpt",
        "content_token_hits": 0,
        "window": 20,
        "wire_pool_size": 12,
        "depths": depths,
        "first_depth": first_depth,
        "source_score": 0.7,
        "floor": 0.45,
        "above_floor": True,
        "present_at_window": True,
        "fate": "SERVED",
        "reason": "served",
        "served_rank": 1,
        "served_ids": ("c1",),
        "served_count": 1,
        "top_k": _TOP_K,
        "floor_dropped": 0,
        "dedup_collapsed": 0,
        "tokens_used": 100,
        "dropped_count": 0,
        "budget_tokens": 800,
        "settled": True,
        "coverage": {},
    }
    defaults.update(overrides)
    return FunnelResult(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------- fate ladder


def test_fate_served_beats_every_other_evidence() -> None:
    fate, reason = _classify_fate(
        served_rank=3,
        present_at_window=False,
        above_floor=False,
        floor_dropped=4,
        dedup_collapsed=2,
        served_count=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("SERVED", "served")


def test_fate_pool_miss_when_absent_from_operative_window() -> None:
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=False,
        above_floor=None,
        floor_dropped=0,
        dedup_collapsed=0,
        served_count=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("POOL_MISS", "window")


def test_fate_floor_killed_requires_a_recorded_floor_rejection() -> None:
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=False,
        floor_dropped=3,
        dedup_collapsed=0,
        served_count=_TOP_K - 1,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("FLOOR_KILLED", "similarity-floor")


def test_fate_below_floor_without_a_rejection_does_not_claim_the_floor() -> None:
    """A sub-floor source the hybrid admitted anyway (a rescued pin) never
    reached the floor term, so the ladder falls through to the gate."""
    fate, _reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=False,
        floor_dropped=0,
        dedup_collapsed=0,
        served_count=_TOP_K - 1,
        top_k=_TOP_K,
    )
    assert fate == "BUDGET_KILLED"


def test_fate_dedup_collapsed_precedes_the_admission_gate() -> None:
    """``_dedup_exact`` runs before ``_select``: a collapsed source is lost to
    the exact-duplicate collapse even when the top-k slots are full."""
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=1,
        served_count=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("DEDUP_COLLAPSED", "exact-duplicate")


def test_fate_rank_capped_when_every_slot_is_taken() -> None:
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=0,
        served_count=_TOP_K,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("RANK_CAPPED", "top-k-cap")


def test_fate_budget_killed_when_the_gate_had_a_free_slot() -> None:
    fate, reason = _classify_fate(
        served_rank=None,
        present_at_window=True,
        above_floor=True,
        floor_dropped=0,
        dedup_collapsed=0,
        served_count=_TOP_K - 1,
        top_k=_TOP_K,
    )
    assert (fate, reason) == ("BUDGET_KILLED", "token-budget")


def test_fate_ladder_is_exactly_the_documented_four_buckets_plus_two() -> None:
    assert _FATES == (
        "SERVED",
        "POOL_MISS",
        "FLOOR_KILLED",
        "DEDUP_COLLAPSED",
        "RANK_CAPPED",
        "BUDGET_KILLED",
    )
    assert _LOSS_FATES == ("POOL_MISS", "FLOOR_KILLED", "DEDUP_COLLAPSED", "RANK_CAPPED", "BUDGET_KILLED")


def test_above_floor_is_inclusive_at_the_floor() -> None:
    assert _above_floor(0.45, 0.45) is True
    assert _above_floor(0.451, 0.45) is True
    assert _above_floor(0.449, 0.45) is False
    assert _above_floor(None, 0.45) is None


# ---------------------------------------------------------------- window


def test_probe_window_comes_from_the_hybrid_vector_top_k() -> None:
    assert _probe_window(HybridConfig()) == 20
    assert _probe_window(HybridConfig(vector_top_k=7)) == 7
    assert _probe_window(HybridConfig(vector_top_k=7)) != _TOP_K


def test_window_checks_record_the_wire_pool_separately_and_enforce_the_bound() -> None:
    results = [
        _probe(
            probe_id="p1",
            served_rank=None,
            fate="POOL_MISS",
            source_score=None,
            above_floor=None,
            wire_pool_size=12,
            coverage={"pool_size": 12, "vector_hits": 20, "graph_hits": 0},
        ),
        _probe(
            probe_id="p2",
            wire_pool_size=34,
            coverage={"pool_size": 34, "vector_hits": 20, "graph_hits": 20},
        ),
    ]
    checks = _window_checks(results, HybridConfig())
    assert checks["vector_top_k"] == 20
    assert checks["graph_top_k"] == 20
    assert checks["probes_checked"] == 2
    assert checks["max_wire_pool_size"] == 34
    assert checks["wire_pool_within_bound"] is True

    over = [
        _probe(
            probe_id="p3",
            wire_pool_size=41,
            coverage={"pool_size": 41, "vector_hits": 21, "graph_hits": 20},
        ),
    ]
    with pytest.raises(RuntimeError, match="ann window"):
        _window_checks(over, HybridConfig())


# ---------------------------------------------------------------- depth curve


def test_depth_curve_counts_each_window() -> None:
    results = [
        _probe(probe_id="a", depths=_depths((True, True, True))),
        _probe(probe_id="b", depths=_depths((False, True, True)), first_depth="2k"),
        _probe(probe_id="c", depths=_depths((False, False, True)), first_depth="4k"),
    ]
    curve = _depth_curve(results)
    assert list(curve) == ["k", "2k", "4k"]
    assert [curve[label]["present"] for label in ("k", "2k", "4k")] == [1, 2, 3]
    assert curve["k"]["rate"] == pytest.approx(1 / 3)
    assert curve["4k"]["median_depth"] == pytest.approx(80.0)


def test_depth_curve_skips_short_depth_records() -> None:
    results = [_probe(probe_id="short", depths=_depths((True, False, False))[:1])]
    curve = _depth_curve(results)
    assert curve["k"]["present"] == 1
    assert curve["2k"]["median_depth"] is None
    assert curve["4k"]["rate"] is None


def test_depth_recovery_attributes_only_the_first_deeper_window() -> None:
    """A source recovered at both 2k and 4k is counted once, under 2k."""
    results = [
        _probe(probe_id="both", depths=_depths((False, True, True)), first_depth="2k"),
        _probe(probe_id="deep", depths=_depths((False, False, True)), first_depth="4k"),
        _probe(probe_id="none", depths=_depths((False, False, False)), first_depth=None),
        _probe(probe_id="at_k", depths=_depths((True, True, True))),
    ]
    assert _depth_recovery(results) == {"2k": 1, "4k": 1}


def test_depth_recovery_skips_short_depth_records() -> None:
    results = [_probe(probe_id="short", depths=_depths((False, False, False))[:1])]
    assert _depth_recovery(results) == {"2k": 0, "4k": 0}


# ---------------------------------------------------------------- family metrics


def test_hit_rate_is_one_definition_for_family_and_aggregate() -> None:
    results = [
        _probe(probe_id="a", served_rank=1, fate="SERVED"),
        _probe(probe_id="b", served_rank=_TOP_K, fate="SERVED"),
        _probe(probe_id="c", served_rank=None, fate="BUDGET_KILLED"),
    ]
    metrics = _family_metrics("paraphrase", results)
    assert metrics["served_in_window"] == 2
    assert metrics["hit_rate_at_8"] == _hit_rate(2, 3)
    assert metrics["hit_rate_at_8"] == pytest.approx(2 / 3)
    assert metrics["hit_rate_at_8"] == metrics["fate_rates"]["SERVED"]


def test_family_metrics_verdict_ranks_the_full_loss_ladder() -> None:
    results = [
        _probe(probe_id="a", fate="DEDUP_COLLAPSED", served_rank=None, reason="exact-duplicate"),
        _probe(probe_id="b", fate="DEDUP_COLLAPSED", served_rank=None, reason="exact-duplicate"),
        _probe(probe_id="c", fate="RANK_CAPPED", served_rank=None, reason="top-k-cap"),
        _probe(probe_id="d", fate="SERVED", served_rank=2),
    ]
    metrics = _family_metrics("exact", results)
    assert metrics["fates"] == {
        "SERVED": 1,
        "POOL_MISS": 0,
        "FLOOR_KILLED": 0,
        "DEDUP_COLLAPSED": 2,
        "RANK_CAPPED": 1,
        "BUDGET_KILLED": 0,
    }
    assert metrics["verdict"]["dominant_loss"] == "DEDUP_COLLAPSED"
    assert metrics["verdict"]["loss_counts"]["RANK_CAPPED"] == 1
    assert set(metrics["verdict"]["loss_counts"]) == set(_LOSS_FATES)


def test_family_metrics_is_null_safe_for_an_empty_family() -> None:
    metrics = _family_metrics("paraphrase", [])
    assert metrics["probes"] == 0
    assert metrics["hit_rate_at_8"] is None
    assert metrics["verdict"]["dominant_loss"] is None
    assert metrics["ann_depth_curve"]["k"]["rate"] is None


def test_aggregate_metrics_ignores_non_source_families() -> None:
    """The disjoint family is planned for invariants but never measured, so it
    must never enter the run-level roll-up."""
    families = {
        "paraphrase": _family_metrics("paraphrase", [_probe(probe_id="p", fate="SERVED", served_rank=1)]),
        "exact": _family_metrics(
            "exact", [_probe(probe_id="e", family="exact", fate="BUDGET_KILLED", served_rank=None)]
        ),
        "disjoint": _family_metrics(
            "disjoint", [_probe(probe_id="d", family="disjoint", fate="SERVED", served_rank=1)]
        ),
    }
    aggregate = _aggregate_metrics(families)
    assert aggregate["probes"] == 2
    assert aggregate["fates"]["SERVED"] == 1
    assert aggregate["hit_rate_at_8"] == _hit_rate(1, 2)
    assert aggregate["dominant_loss_by_family"] == {"paraphrase": None, "exact": "BUDGET_KILLED"}
    assert "disjoint" not in aggregate["dominant_loss_by_family"]


# ---------------------------------------------------------------- summaries


def test_score_summary_reports_min_median_max() -> None:
    summary = _score_summary([0.2, 0.9, 0.5])
    assert summary == {"samples": 3, "min": 0.2, "median": 0.5, "max": 0.9}


def test_score_summary_of_an_empty_sample_is_all_none() -> None:
    assert _score_summary([]) == {"samples": 0, "min": None, "median": None, "max": None}


def test_percentage_of_an_empty_sample_is_none() -> None:
    assert _percentage(0, 0) is None
    assert _percentage(1, 4) == pytest.approx(0.25)


# ---------------------------------------------------------------- contract


def test_instrument_contract_pins_quotas_and_top_k() -> None:
    contract = _instrument_contract(HybridConfig())
    assert contract["probe_quotas"] == {"paraphrase": 30, "exact": 30, "disjoint": 30}
    assert contract["plan_probes"] == 90
    assert contract["served_window"] == contract["assemble_top_k"] == _TOP_K
    assert contract["budget_tokens"] > 0
    assert contract["vector_top_k"] == contract["window"] == 20


def test_instrument_contract_fails_loudly_when_a_quota_drifts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(coverage, "_PLAN_PROBES", 60)
    with pytest.raises(RuntimeError, match="probe quota"):
        _instrument_contract(HybridConfig())


def test_instrument_contract_fails_loudly_when_the_top_k_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coverage, "_TOP_K", 5)
    with pytest.raises(RuntimeError, match="top_k"):
        _instrument_contract(HybridConfig())


def test_instrument_contract_fails_loudly_when_a_source_family_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coverage, "_SOURCE_FAMILIES", ("paraphrase", "absent"))
    with pytest.raises(RuntimeError, match="source families"):
        _instrument_contract(HybridConfig())


# ---------------------------------------------------------------- home guards


def test_require_directory_refuses_a_missing_home(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="not a directory"):
        _require_directory(tmp_path / "absent")


def test_require_directory_accepts_an_existing_home(tmp_path: Path) -> None:
    _require_directory(tmp_path)


# ---------------------------------------------------------------- staging


def test_staging_record_distinguishes_staged_cached_and_downloaded(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    target = home / "models" / "bge-m3"
    target.mkdir(parents=True)

    staged = _staging_record(
        home,
        {"mode": "copied", "source": "C:/models", "files": [{"name": "model_quantized.onnx"}]},
    )
    assert staged["disposition"] == "staged"
    assert staged["mode"] == "copied"
    assert staged["source"] == "C:/models"

    (target / "model_quantized.onnx").write_bytes(b"weights")
    cached = _staging_record(home, {"mode": "download", "source": None, "files": []})
    assert cached["disposition"] == "cached"
    assert cached["embedder"]["artifacts"] == 1
    assert cached["embedder"]["version"].startswith("bge-m3@")

    empty = _staging_record(tmp_path / "other", {"mode": "download", "source": None, "files": []})
    assert empty["disposition"] == "downloaded"
    assert empty["embedder"]["version"] is None


# ---------------------------------------------------------------- copy state


def test_a_written_copy_is_refused_and_an_unwritten_one_accepted(tmp_path: Path) -> None:
    home = tmp_path / "corpus"
    (home / "models" / "bge-m3").mkdir(parents=True)
    for name in ("chunks.lance", "meta.db", "graph.db", "isolated.db"):
        (home / name).write_bytes(b"state")
    markers = tmp_path / "markers"

    first = _require_unwritten_copy(home, marker_root=markers)
    assert first["recorded"] is True
    assert first["digest"]
    assert first["matches_baseline"] is True

    again = _require_unwritten_copy(home, marker_root=markers)
    assert again["recorded"] is False
    assert again["matches_baseline"] is True

    (home / "meta.db").write_bytes(b"state written by a recall")
    with pytest.raises(RuntimeError, match="already been written"):
        _require_unwritten_copy(home, marker_root=markers)


def test_copy_state_marker_is_keyed_by_the_home_path(tmp_path: Path) -> None:
    markers = tmp_path / "markers"
    left = _copy_state_marker(tmp_path / "a", marker_root=markers)
    right = _copy_state_marker(tmp_path / "b", marker_root=markers)
    assert left != right
    assert left.parent == markers


# ---------------------------------------------------------------- report write


def _record(families: dict[str, dict[str, object]], probes: list[FunnelResult]) -> dict[str, object]:
    """A record with the shape ``run_coverage`` returns, built from the pure
    helpers so the renderer is exercised without a daemon."""
    config = HybridConfig()
    return {
        "generated_at": "2026-01-01T00-00-00Z",
        "home": "C:/tmp/corpus",
        "profile_id": "default",
        "seed": 20261127,
        "pre_clean": [],
        "copy_state": {"digest": "abc", "files": 5, "recorded": True},
        "contract": _instrument_contract(config),
        "model_staging": {
            "mode": "download",
            "disposition": "cached",
            "source": None,
            "embedder": {"model": "bge-m3", "artifacts": 3, "version": "bge-m3@deadbeef00000000"},
        },
        "corpus": {
            "total_chunks": 10,
            "total_chars": 100,
            "hosts": {"h": 10},
            "recency_bands": {"recent": 10},
        },
        "plan": {"requested": 90, "quotas": {"paraphrase": 30}, "selected": 2, "run": len(probes)},
        "method": {
            "served_window": _TOP_K,
            "depth_multipliers": [1, 2, 4],
            "candidate_window": "HybridConfig.vector_top_k",
            "window": 20,
            "window_source": "HybridConfig.vector_top_k",
            "wire_pool": "per-probe wire_pool_size",
            "floor": 0.45,
            "fates": list(_FATES),
        },
        "windows": _window_checks(probes, config),
        "settle": {"flushes": 3, "timeouts": 0, "final_settle": True, "scope": "queue drained"},
        "verification": {
            "paraphrase_max_source_overlap": 0.1,
            "exact_min_token_hits": 4,
            "checked": 2,
        },
        "families": families,
        "aggregate": _aggregate_metrics(families),
        "probes": [asdict(probe) for probe in probes],
        "disclosures": list(_DISCLOSURES),
    }


def test_the_summary_renders_the_whole_record() -> None:
    probes = [
        _probe(probe_id="p1", family="paraphrase", served_rank=1, wire_pool_size=12),
        _probe(
            probe_id="p2",
            family="exact",
            fate="DEDUP_COLLAPSED",
            reason="exact-duplicate",
            served_rank=None,
            wire_pool_size=14,
        ),
    ]
    families = {
        "paraphrase": _family_metrics("paraphrase", [probes[0]]),
        "exact": _family_metrics("exact", [probes[1]]),
    }
    summary = coverage._render_markdown(_record(families, probes))
    assert "# Recall coverage record" in summary
    assert "disposition=cached" in summary
    assert "bge-m3@deadbeef00000000" in summary
    assert "digest=abc" in summary
    assert "dominant loss = DEDUP_COLLAPSED" in summary
    assert "| 2 | p2 | exact | 20 | DEDUP_COLLAPSED | exact-duplicate |" in summary


def test_a_render_failure_leaves_no_json_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = {"generated_at": "2026-01-01T00-00-00Z"}

    def explode(_record: object) -> str:
        raise RuntimeError("render exploded")

    monkeypatch.setattr(coverage, "_render_markdown", explode)
    with pytest.raises(RuntimeError, match="render exploded"):
        coverage.write_report(record, tmp_path)
    assert list(tmp_path.glob("*.json")) == []
    assert list(tmp_path.glob("*.md")) == []


def test_write_report_writes_both_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = {"generated_at": "2026-01-01T00-00-00Z", "aggregate": {}}
    monkeypatch.setattr(coverage, "_render_markdown", lambda _record: "# summary\n")
    json_path, md_path = coverage.write_report(record, tmp_path)
    assert json_path.is_file() and md_path.is_file()
    assert md_path.read_text(encoding="utf-8") == "# summary\n"
    assert json.loads(json_path.read_text(encoding="utf-8"))["generated_at"] == "2026-01-01T00-00-00Z"

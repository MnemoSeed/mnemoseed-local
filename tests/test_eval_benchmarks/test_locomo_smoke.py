from __future__ import annotations

from pathlib import Path

from locomo_smoke import PRE_REGISTERED_BUDGET, smoke_report


def test_smoke_pre_registers_budget_and_reports_all_locomo_arms(tmp_path: Path) -> None:
    assert PRE_REGISTERED_BUDGET["warm_r1_session_total_s"] > 0
    assert PRE_REGISTERED_BUDGET["warm_r1_dialog_total_s"] > 0
    assert PRE_REGISTERED_BUDGET["warm_r2_default_total_s"] > 0
    assert PRE_REGISTERED_BUDGET["warm_r2_matched_k_total_s"] > 0
    assert PRE_REGISTERED_BUDGET["all_arms_total_s"] >= 0
    assert PRE_REGISTERED_BUDGET["r2_ingest_cost_row_s"] > 0
    assert PRE_REGISTERED_BUDGET["rss_mb_ceiling"] > 0

    report = smoke_report(tmp_path)
    measured = report["measured"]
    assert set(measured) == {
        "r1_session",
        "r1_dialog",
        "r2_default",
        "r2_matched_k",
        "all_arms_total_s",
    }
    assert report["claimable"] is False
    for key in ("r1_session", "r1_dialog", "r2_default", "r2_matched_k"):
        arm = measured[key]
        assert arm["n"] == 4
        assert arm["wall_s"] >= 0.0
        assert len(arm["sample_digest"]) == 64
        assert len(arm["determinism_digest"]) == 64
        assert arm["non_claimable"] is False
        assert len(arm["cost_model"]) == 3
        assert arm["journal_lines"] >= 5
        metric_name = next(
            name
            for name in arm["aggregates"]
            if isinstance(name, str) and name.startswith("evidence_fraction@")
        )
        assert arm["aggregates"][metric_name] is not None
    assert measured["r1_session"]["granularity"] == "session"
    assert measured["r1_dialog"]["granularity"] == "dialog"
    assert measured["r2_default"]["top_k"] == 8
    assert measured["r2_matched_k"]["top_k"] == 10
    assert measured["r1_session"]["aggregates"]["evidence_fraction@10"] == 0.875
    assert measured["r1_dialog"]["aggregates"]["evidence_fraction@10"] == 0.625
    assert measured["r2_default"]["aggregates"]["evidence_fraction@8"] == 0.75
    assert measured["r1_session"]["determinism_digest"] != measured["r1_dialog"]["determinism_digest"]
    assert report["within_budget"]["all_arms_total_s"] is True
    assert report["all_within_budget"] is True

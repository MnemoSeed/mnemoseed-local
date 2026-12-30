from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from bench_support import (
    PRODUCT_STATE,
    leave_item_journal_lines,
    locomo_matched_k_sample,
    locomo_matched_k_vectors,
    locomo_product_sample,
    locomo_product_split,
    locomo_product_vectors,
    make_locomo_qa,
    make_locomo_sample,
    product_embed_override,
    read_jsonl,
    run_locomo_product_fake,
    write_manifest,
    write_model_cache,
)

from mnemoseed_local.eval.benchmarks import cli, locomo, locomo_product, product_arm, runner, schema
from mnemoseed_local.eval.benchmarks.errors import (
    BenchmarkError,
    DatasetError,
    DatasetRefused,
    DatasetVerificationError,
    ResultSchemaError,
    UnsupportedBenchmarkError,
)


def _single_split(qid: str) -> dict[str, Any]:
    return {"dev": [qid], "held_out": ["other-qid"], "seed": 0, "dev_size": 1}


def test_ingest_payloads_use_session_epochs_roles_and_namespaced_sessions() -> None:
    sample = locomo.parse_samples([locomo_product_sample()])[0]
    profile_id = locomo_product.profile_id_for_sample("conv-p1")
    assert profile_id == locomo_product.profile_id_for_sample("conv-p1")
    assert profile_id != locomo_product.profile_id_for_sample("conv-p2")
    assert len(profile_id) > 8

    payloads = locomo_product.ingest_payloads(sample, profile_id)
    assert len(payloads.events) == 5
    assert len(payloads.session_ends) == 4
    assert payloads.ingested_sessions == ("session_1", "session_2", "session_3", "session_4")
    assert payloads.dropped_sessions == 0
    assert payloads.skipped_turns == 0
    assert payloads.ts_basis == "session_date"
    first, second = payloads.events[0], payloads.events[1]
    assert first["event"] == "user_prompt"
    assert second["event"] == "assistant_message"
    assert first["content"] == {"text": "Alice: alpha evidence"}
    assert second["content"] == {"text": "Bob: alpha support"}
    assert first["session_id"] == f"{profile_id}/session_1"
    assert first["profile_id"] == profile_id
    assert first["ts"] == locomo.parse_locomo_timestamp("1:56 pm on 8 May, 2023")
    assert payloads.events[2]["session_id"] == f"{profile_id}/session_2"
    assert payloads.events[2]["ts"] == locomo.parse_locomo_timestamp("10:00 am on 9 May, 2023")
    assert payloads.session_ends[0] == {
        "session_id": f"{profile_id}/session_1",
        "profile_id": profile_id,
        "ts": locomo.parse_locomo_timestamp("1:56 pm on 8 May, 2023"),
    }

    undated = make_locomo_sample(
        "conv-undated",
        [("not a date", [("Alice", "D1:1", "undated line")])],
        [make_locomo_qa("q", ["D1:1"])],
    )
    parsed = locomo.parse_samples([undated])[0]
    fallback = locomo_product.ingest_payloads(parsed, profile_id)
    assert fallback.ts_basis == "fixed_run_clock"
    assert fallback.events[0]["ts"] == product_arm.FIXED_NOW_EPOCH


def test_locomo_ingest_payloads_empty_sample_falls_back_to_fixed_run_clock() -> None:
    empty = locomo.LocomoSample(
        sample_id="conv-empty",
        speaker_a="Alice",
        speaker_b="Bob",
        sessions=(),
        questions=(),
    )
    payloads = locomo.ingest_payloads(empty, locomo_product.profile_id_for_sample("conv-empty"))
    assert payloads.events == ()
    assert payloads.session_ends == ()
    assert payloads.ts_basis == "fixed_run_clock"

    mixed = make_locomo_sample(
        "conv-mixed",
        [
            ("1:56 pm on 8 May, 2023", [("Alice", "D1:1", "dated line")]),
            ("not a date", [("Alice", "D2:1", "undated line")]),
        ],
        [make_locomo_qa("q", ["D1:1"])],
    )
    parsed = locomo.parse_samples([mixed])[0]
    mixed_payloads = locomo.ingest_payloads(parsed, locomo_product.profile_id_for_sample("conv-mixed"))
    assert mixed_payloads.ts_basis == "session_date_or_fixed_run_clock"
    assert mixed_payloads.events[0]["ts"] == locomo.parse_locomo_timestamp("1:56 pm on 8 May, 2023")
    assert mixed_payloads.events[1]["ts"] == product_arm.FIXED_NOW_EPOCH


def test_map_served_marks_graph_duplicate_unmapped_and_uses_hash_fallback() -> None:
    sample = locomo.parse_samples([locomo_product_sample()])[0]
    profile_id = locomo_product.profile_id_for_sample("conv-p1")
    chunk_alpha = "user: Alice: alpha evidence\nassistant: Bob: alpha support"
    chunk_beta = "user: Alice: beta noise"
    entries = [
        product_arm.ProductEntry(kind="graph", id="g1", text="graph text"),
        product_arm.ProductEntry(kind="chunk", id="c1", text=chunk_alpha),
        product_arm.ProductEntry(kind="chunk", id="c2", text=chunk_beta),
        product_arm.ProductEntry(kind="chunk", id="c3", text="user: Alice: beta noise"),
        product_arm.ProductEntry(kind="chunk", id="c4", text="unknown chunk text"),
    ]
    provenance = {
        "g1": None,
        "c1": f"{profile_id}/session_1",
        "c2": f"{profile_id}/session_2",
        "c3": f"{profile_id}/session_2",
        "c4": "foreign-profile/session_1",
    }
    mapped = locomo_product.map_served(
        sample,
        entries,
        profile_id=profile_id,
        granularity="session",
        provenance_lookup=lambda chunk_id: provenance.get(chunk_id),
    )
    assert mapped.served_ids == (
        "noise::graph::1",
        "session_1",
        "session_2",
        "noise::duplicate::4",
        "noise::unmapped::5",
    )
    assert mapped.noise_entries == 3
    assert mapped.fallback_matches == 0

    fallback = locomo_product.map_served(
        sample,
        [
            product_arm.ProductEntry(kind="chunk", id="x1", text=chunk_alpha),
            product_arm.ProductEntry(kind="chunk", id="x2", text=chunk_beta),
        ],
        profile_id=profile_id,
        granularity="session",
        provenance_lookup=lambda chunk_id: None,
    )
    assert fallback.served_ids == ("session_1", "session_2")
    assert fallback.fallback_matches == 2
    assert fallback.noise_entries == 0

    foreign_with_matching_text = locomo_product.map_served(
        sample,
        [product_arm.ProductEntry(kind="chunk", id="x3", text=chunk_beta)],
        profile_id=profile_id,
        granularity="session",
        provenance_lookup=lambda chunk_id: "other-profile/session_2",
    )
    assert foreign_with_matching_text.served_ids == ("noise::unmapped::1",)

    bare_with_matching_text = locomo_product.map_served(
        sample,
        [product_arm.ProductEntry(kind="chunk", id="x4", text=chunk_beta)],
        profile_id=profile_id,
        granularity="session",
        provenance_lookup=lambda chunk_id: "session_2",
    )
    assert bare_with_matching_text.served_ids == ("noise::unmapped::1",)
    assert bare_with_matching_text.fallback_matches == 0
    assert bare_with_matching_text.noise_entries == 1

    dialog = locomo_product.map_served(
        sample,
        [
            product_arm.ProductEntry(kind="chunk", id="d1", text=chunk_alpha),
            product_arm.ProductEntry(kind="chunk", id="d2", text=chunk_beta),
        ],
        profile_id=profile_id,
        granularity="dialog",
        provenance_lookup=lambda chunk_id: (
            f"{profile_id}/session_1" if chunk_id == "d1" else f"{profile_id}/session_2"
        ),
    )
    assert dialog.served_ids == ("noise::unmapped::1", "D2:1")


def test_r2_default_end_to_end_reports_ingest_mapping_metrics_and_restores(tmp_path: Path) -> None:
    run = run_locomo_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a")
    result = run.result
    schema.validate_result(result)
    assert result["benchmark"] == "locomo"
    assert result["mode"] == "retrieval"
    assert result["arm"] == "r2-default"
    assert result["status"] == "complete"
    assert result["n"] == 4
    assert result["non_claimable"] is False
    assert result["dataset"] == "locomo"
    assert result["reference_protocol"] == "mempalace-raw-locomo@81c20ee"
    assert result["reference_embedder"] == "chroma-default/all-MiniLM-L6-v2"
    assert result["now_basis"] == "fixed_run_clock"
    assert isinstance(result["fusion_weights_digest"], str)
    assert len(result["fusion_weights_digest"]) == 64

    params = result["retrieval_params"]
    assert params["granularity"] == "session"
    assert params["sub_arm"] == "r2-default"
    assert params["top_k"] == 8
    assert params["budget"] == 800
    assert params["budget_constraining"] is True
    assert params["matched_k"] is None
    assert params["min_similarity"] == pytest.approx(0.45)
    assert params["similarity"] == "product_hybrid"
    assert params["now_fixed_epoch"] == product_arm.FIXED_NOW_EPOCH
    assert params["non_headline"] is False
    assert params["reference_top_k_aligned"] is False
    assert params["metric"]["name"] == "evidence_fraction@8"
    assert "empty evidence" in params["metric"]["formula"]
    assert params["reference_headline"] == {
        "metric": "evidence_fraction@10",
        "granularity": "session",
        "top_k": 10,
        "value": 0.6029,
        "n": 1986,
    }
    assert params["empty_evidence"] == {
        "policy": "empty evidence counts 1.0",
        "count": 1,
        "qids": ["conv-p1:q2"],
    }
    assert "no reference dev/held-out split" in params["split_caveat"]
    assert params["profiles"] == {"unit": "per_conversation", "count": 1}
    hit_mapping = params["hit_mapping"]
    assert hit_mapping["kinds"] == ["chunk"]
    assert hit_mapping["noise_kinds"] == ["graph"]
    assert hit_mapping["provenance_source"] == "chunk_provenance_session_id"
    assert hit_mapping["fallback"] == "normalized_text_sha256"
    assert hit_mapping["provenance_accepts"] == "namespaced_session_id_only"
    assert hit_mapping["session_id_namespace"] == "per_conversation_profile_prefix"
    assert hit_mapping["noise_prefix"] == "noise::"
    assert hit_mapping["dialog_mapping"] == "single_dialog_text_hash"
    assert "R2 flags only r2-matched-k" in hit_mapping["non_headline_semantics"]
    assert "R2 flags only r2-matched-k" in params["split_caveat"]

    ingest = params["ingest"]
    assert ingest["adapter_version"] == locomo_product.INGEST_ADAPTER_VERSION
    assert ingest["events"] == 5
    assert ingest["sessions"] == 4
    assert ingest["chunk_count"] == 4
    assert ingest["dropped_sessions"] == 0
    assert ingest["skipped_turns"] == 0
    assert ingest["ts_basis"] == "session_date"
    assert ingest["config"]["dream_auto_trigger"] is False
    assert ingest["config"]["capture_auto_recall"] is False
    assert ingest["config"]["decay_enabled"] is False

    items = {item["qid"]: item for item in result["items"]}
    assert list(items) == ["conv-p1:q0", "conv-p1:q1", "conv-p1:q2", "conv-p1:q3"]
    alpha = items["conv-p1:q0"]
    assert alpha["served_ids"] == ["session_1", "session_2", "session_3"]
    assert alpha["hit_rank"] == 1
    assert alpha["metrics"] == {"evidence_fraction@8": 1.0}
    assert alpha["sample_id"] == "conv-p1"
    assert alpha["category"] == 1
    assert alpha["granularity"] == "session"
    assert alpha["evidence_ids"] == ["D1:1"]
    assert alpha["corpus_size"] == 4
    assert alpha["floor_dropped"] == 1
    assert alpha["returned_count"] == 3
    assert alpha["fallback_matches"] == 0
    assert alpha["tokens_used"] is not None and alpha["tokens_used"] > 0
    assert alpha["judge"] is None
    beta = items["conv-p1:q1"]
    assert beta["served_ids"] == ["session_1", "session_2", "session_3"]
    assert beta["hit_rank"] == 2
    assert beta["metrics"] == {"evidence_fraction@8": 1.0}
    empty = items["conv-p1:q2"]
    assert empty["evidence_ids"] == []
    assert empty["hit_rank"] is None
    assert empty["metrics"] == {"evidence_fraction@8": 1.0}
    missing = items["conv-p1:q3"]
    assert missing["evidence_ids"] == ["D9:1"]
    assert missing["hit_rank"] is None
    assert missing["metrics"] == {"evidence_fraction@8": 0.0}

    overall = result["aggregates"]["overall"]
    assert overall["n"] == 4
    assert overall["evidence_fraction@8"] == pytest.approx(0.75)
    assert overall["empty_response_rate"] == 0.0
    assert overall["floor_dropped"] == 4
    assert overall["fallback_matches"] == 0
    assert overall["tokens_used"] == sum(int(item["tokens_used"]) for item in result["items"])
    assert overall["returned_count_mean"] == pytest.approx(3.0)
    per_category = result["aggregates"]["per_category"]
    assert sorted(per_category) == ["category-1", "category-2", "category-3", "category-4"]
    assert per_category["category-1"]["evidence_fraction@8"] == 1.0
    assert per_category["category-2"]["evidence_fraction@8"] == 1.0
    assert per_category["category-3"]["evidence_fraction@8"] == 1.0
    assert per_category["category-4"]["n"] == 1
    assert per_category["category-4"]["evidence_fraction@8"] == 0.0
    assert result["aggregates"]["per_type"] == {}

    restores = result["determinism_restores"]
    assert isinstance(restores, list) and len(restores) == 2
    assert [entry["restore"] for entry in restores] == [1, 2]
    assert restores[0]["digest"] == result["determinism_digest"]
    assert restores[1]["digest"] == result["determinism_digest"]
    assert restores[0]["state_digest"] == restores[1]["state_digest"]
    assert result["determinism_digest"] == schema.determinism_digest(result["items"])

    assert result["cache_stats"]["hits"] == 0 and result["cache_stats"]["misses"] == 0
    rows = result["cost_model"]
    assert rows[0]["status"] == "skipped"
    assert rows[1]["status"] == "skipped"
    assert rows[2]["status"] == "measured"
    assert "5 events, 4 chunks" in rows[2]["detail"]
    assert rows[2]["detail"].startswith("cumulative 5 events, 4 chunks; this-run ingest ")
    this_run_ms = rows[2]["detail"].split("this-run ingest ", 1)[1].split(" ms;", 1)[0]
    assert float(this_run_ms) >= 0.0
    assert locomo_product.INGEST_ADAPTER_VERSION in rows[2]["detail"]

    written = read_jsonl(run.out)
    result_lines = [line for line in written if line.get("schema") == schema.RESULT_SCHEMA]
    assert result_lines[-1] == result


def test_r2_locomo_crash_journal_multi_question_unit_resumes_with_fresh_counts(
    tmp_path: Path,
) -> None:
    base = tmp_path / "locomo-crash-journal"
    model_cache = write_model_cache(base / "model-cache")
    sample_a = locomo_product_sample()
    sample_b = make_locomo_sample(
        "conv-p2",
        [("10:00 am on 9 May, 2023", [("Alice", "D1:1", "omega answer")])],
        [make_locomo_qa("where is omega", ["D1:1"], category=1)],
    )
    split_doc = {
        "dev": [
            "conv-p1:q0",
            "conv-p1:q1",
            "conv-p1:q2",
            "conv-p1:q3",
            "conv-p2:q0",
        ],
        "held_out": ["conv-other:q0"],
        "seed": 0,
        "dev_size": 5,
    }
    vectors = {
        **locomo_product_vectors(),
        "where is omega": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: omega answer": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    }
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[sample_a, sample_b],
        split=split_doc,
    )
    out = base / "out.jsonl"
    failing_override = product_embed_override(vectors, fail_on="where is omega")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        benchmark="locomo",
        split="dev",
        arm="r2-default",
        code_revision="rev-c",
    )
    with pytest.raises(BenchmarkError, match="incomplete"):
        locomo_product.run_locomo_product(request, embed_override=failing_override)
    item_lines = leave_item_journal_lines(out)
    assert [line["item"]["qid"] for line in item_lines] == [
        "conv-p1:q0",
        "conv-p1:q1",
        "conv-p1:q2",
        "conv-p1:q3",
    ]
    assert {line["unit_key"] for line in item_lines} == {"conv-p1"}
    assert all("unit_counts" in line for line in item_lines)

    PRODUCT_STATE.fail_on = None
    resumed = locomo_product.run_locomo_product(
        runner.RunRequest(
            dataset_path=fixture.dataset_path,
            out_path=out,
            manifest_path=fixture.manifest_path,
            temp_root=base / "temp-resume",
            model_cache_dir=model_cache,
            benchmark="locomo",
            split="dev",
            arm="r2-default",
            code_revision="rev-c",
            resume=True,
        ),
        embed_override=failing_override,
    )
    schema.validate_result(resumed)
    assert resumed["status"] == "complete"
    assert resumed["n"] == 5
    fresh = run_locomo_product_fake(
        base / "fresh",
        samples=[sample_a, sample_b],
        split_doc=split_doc,
        vectors=vectors,
        split="dev",
        arm="r2-default",
        code_revision="rev-c",
    ).result
    resumed_ingest = resumed["retrieval_params"]["ingest"]
    fresh_ingest = fresh["retrieval_params"]["ingest"]
    assert resumed_ingest["resumed_qids"] == [
        "conv-p1:q0",
        "conv-p1:q1",
        "conv-p1:q2",
        "conv-p1:q3",
    ]
    assert resumed_ingest["per_unit"] == fresh_ingest["per_unit"]
    for field in ("events", "sessions", "chunk_count", "dropped_sessions", "skipped_turns", "ts_basis"):
        assert resumed_ingest[field] == fresh_ingest[field]
    assert resumed["determinism_digest"] == fresh["determinism_digest"]
    assert resumed["aggregates"] == fresh["aggregates"]


def test_r2_dialog_granularity_text_hash_mapping_and_merged_chunk_noise(tmp_path: Path) -> None:
    result = run_locomo_product_fake(
        tmp_path,
        split="dev",
        arm="r2-default",
        granularity="dialog",
        code_revision="rev-d",
    ).result
    schema.validate_result(result)
    params = result["retrieval_params"]
    assert params["granularity"] == "dialog"
    assert params["metric"]["name"] == "evidence_fraction@8"
    assert params["hit_mapping"]["dialog_mapping"] == "single_dialog_text_hash"
    items = {item["qid"]: item for item in result["items"]}
    alpha = items["conv-p1:q0"]
    assert alpha["served_ids"] == ["noise::unmapped::1", "D2:1", "D3:1"]
    assert alpha["hit_rank"] is None
    assert alpha["metrics"] == {"evidence_fraction@8": 0.0}
    assert alpha["granularity"] == "dialog"
    assert alpha["evidence_ids"] == ["D1:1"]
    beta = items["conv-p1:q1"]
    assert beta["served_ids"] == ["noise::unmapped::1", "D2:1", "D3:1"]
    assert beta["hit_rank"] == 2
    assert beta["metrics"] == {"evidence_fraction@8": 1.0}
    assert items["conv-p1:q2"]["metrics"] == {"evidence_fraction@8": 1.0}
    assert items["conv-p1:q3"]["metrics"] == {"evidence_fraction@8": 0.0}
    assert result["aggregates"]["overall"]["evidence_fraction@8"] == pytest.approx(0.5)

    session = run_locomo_product_fake(
        tmp_path / "session",
        split="dev",
        arm="r2-default",
        granularity="session",
        code_revision="rev-d",
    ).result
    assert result["config_digest"] != session["config_digest"]
    assert result["determinism_digest"] != session["determinism_digest"]


def test_r2_matched_k_arms_stay_separate_and_flag_non_headline_parameters(tmp_path: Path) -> None:
    sample = locomo_matched_k_sample()
    override = product_embed_override(locomo_matched_k_vectors(), dimension=13)
    split_doc = _single_split("conv-mk:q0")

    default = run_locomo_product_fake(
        tmp_path / "default",
        samples=[sample],
        split_doc=split_doc,
        embed_override=override,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    ).result
    matched10 = run_locomo_product_fake(
        tmp_path / "matched-10",
        samples=[sample],
        split_doc=split_doc,
        embed_override=override,
        split="dev",
        arm="r2-matched-k",
        matched_k=10,
        code_revision="rev-a",
    ).result
    matched50 = run_locomo_product_fake(
        tmp_path / "matched-50",
        samples=[sample],
        split_doc=split_doc,
        embed_override=override,
        split="dev",
        arm="r2-matched-k",
        matched_k=50,
        code_revision="rev-a",
    ).result
    for result in (default, matched10, matched50):
        schema.validate_result(result)

    assert default["arm"] == "r2-default"
    assert default["retrieval_params"]["top_k"] == 8
    assert default["retrieval_params"]["budget"] == 800
    assert default["retrieval_params"]["non_headline"] is False
    assert default["retrieval_params"]["reference_top_k_aligned"] is False
    assert default["items"][0]["returned_count"] == 8
    assert default["items"][0]["hit_rank"] is None
    assert default["items"][0]["metrics"] == {"evidence_fraction@8": 0.0}

    assert matched10["arm"] == "r2-matched-k"
    assert matched10["retrieval_params"]["top_k"] == 10
    assert matched10["retrieval_params"]["budget"] == product_arm.MATCHED_K_BUDGET
    assert matched10["retrieval_params"]["non_headline"] is False
    assert matched10["retrieval_params"]["reference_top_k_aligned"] is True
    assert matched10["items"][0]["returned_count"] == 10
    assert matched10["items"][0]["hit_rank"] == 10
    assert matched10["items"][0]["metrics"] == {"evidence_fraction@10": 1.0}

    assert matched50["arm"] == "r2-matched-k"
    assert matched50["retrieval_params"]["top_k"] == 50
    assert matched50["retrieval_params"]["non_headline"] is True
    assert matched50["retrieval_params"]["reference_top_k_aligned"] is False
    assert matched50["items"][0]["returned_count"] == 12
    assert matched50["items"][0]["hit_rank"] == 10
    assert matched50["items"][0]["metrics"] == {"evidence_fraction@50": 1.0}

    assert len({default["config_digest"], matched10["config_digest"], matched50["config_digest"]}) == 3
    with pytest.raises(BenchmarkError):
        run_locomo_product_fake(
            tmp_path / "bad-k",
            samples=[sample],
            split_doc=split_doc,
            embed_override=override,
            split="dev",
            arm="r2-matched-k",
            matched_k=8,
            code_revision="rev-a",
        )
    assert not (tmp_path / "bad-k" / "out.jsonl").exists()


def test_r2_cross_profile_non_leakage_between_conversations(tmp_path: Path) -> None:
    sample_a = make_locomo_sample(
        "conv-a",
        [("1:56 pm on 8 May, 2023", [("Alice", "D1:1", "alpha secret")])],
        [make_locomo_qa("find alpha", ["D1:1"], category=1)],
    )
    sample_b = make_locomo_sample(
        "conv-b",
        [("1:56 pm on 8 May, 2023", [("Alice", "D1:1", "omega secret")])],
        [make_locomo_qa("find omega", ["D1:1"], category=1)],
    )
    vector = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    vectors = {
        "find alpha": vector,
        "find omega": vector,
        "user: Alice: alpha secret": vector,
        "user: Alice: omega secret": vector,
    }
    split_doc = {
        "dev": ["conv-a:q0", "conv-b:q0"],
        "held_out": ["conv-other:q0"],
        "seed": 0,
        "dev_size": 2,
    }
    result = run_locomo_product_fake(
        tmp_path,
        samples=[sample_a, sample_b],
        split_doc=split_doc,
        vectors=vectors,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    ).result
    schema.validate_result(result)
    items = {item["qid"]: item for item in result["items"]}
    assert list(items) == ["conv-a:q0", "conv-b:q0"]
    for item in items.values():
        assert item["served_ids"] == ["session_1"]
        assert item["metrics"] == {"evidence_fraction@8": 1.0}
        assert item["hit_rank"] == 1
        assert item["returned_count"] == 1
        assert not any(str(served).startswith("noise::") for served in item["served_ids"])
    params = result["retrieval_params"]
    assert params["profiles"] == {"unit": "per_conversation", "count": 2}
    assert params["ingest"]["sessions"] == 2
    assert params["ingest"]["chunk_count"] == 2
    assert params["empty_evidence"]["count"] == 0
    assert params["empty_evidence"]["qids"] == []


def test_r2_resume_config_mismatch_and_double_run_determinism(tmp_path: Path) -> None:
    first = run_locomo_product_fake(
        tmp_path / "a", split="dev", arm="r2-default", code_revision="rev-a"
    ).result
    second = run_locomo_product_fake(
        tmp_path / "b", split="dev", arm="r2-default", code_revision="rev-a"
    ).result
    assert first["determinism_digest"] == second["determinism_digest"]
    assert first["aggregates"] == second["aggregates"]
    assert first["config_digest"] == second["config_digest"]
    assert first["run_id"] != second["run_id"]
    assert first["timestamp"] != second["timestamp"]

    base = tmp_path / "resume"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[locomo_product_sample()],
        split=locomo_product_split(),
    )
    out = base / "out.jsonl"
    failing_override = product_embed_override(locomo_product_vectors(), fail_on="where is beta")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        benchmark="locomo",
        split="dev",
        arm="r2-default",
        code_revision="rev-r",
    )
    with pytest.raises(BenchmarkError, match="incomplete"):
        locomo_product.run_locomo_product(request, embed_override=failing_override)
    partial = read_jsonl(out)[-1]
    schema.validate_result(partial)
    assert partial["status"] == "partial"
    assert partial["non_claimable"] is True
    assert partial["n"] == 1
    assert [item["qid"] for item in partial["items"]] == ["conv-p1:q0"]
    prefix = out.read_text(encoding="utf-8")

    PRODUCT_STATE.fail_on = None
    PRODUCT_STATE.calls = []
    resumed = locomo_product.run_locomo_product(
        runner.RunRequest(
            dataset_path=fixture.dataset_path,
            out_path=out,
            manifest_path=fixture.manifest_path,
            temp_root=base / "temp-resume",
            model_cache_dir=model_cache,
            benchmark="locomo",
            split="dev",
            arm="r2-default",
            code_revision="rev-r",
            resume=True,
        ),
        embed_override=failing_override,
    )
    assert out.read_text(encoding="utf-8").startswith(prefix)
    assert resumed["status"] == "complete"
    assert resumed["n"] == 4
    assert resumed["determinism_digest"] == first["determinism_digest"]
    assert resumed["aggregates"] == first["aggregates"]
    assert "where is alpha" not in PRODUCT_STATE.calls
    assert "where is beta" in PRODUCT_STATE.calls
    fresh = run_locomo_product_fake(
        base / "fresh", split="dev", arm="r2-default", code_revision="rev-r"
    ).result
    assert resumed["determinism_digest"] == fresh["determinism_digest"]
    schema.validate_result(resumed)
    assert read_jsonl(out)[-1] == resumed

    existing = out.read_text(encoding="utf-8")
    with pytest.raises(BenchmarkError, match="config"):
        locomo_product.run_locomo_product(
            runner.RunRequest(
                dataset_path=fixture.dataset_path,
                out_path=out,
                manifest_path=fixture.manifest_path,
                temp_root=base / "temp-other",
                model_cache_dir=model_cache,
                benchmark="locomo",
                split="dev",
                arm="r2-default",
                granularity="dialog",
                code_revision="rev-r",
                resume=True,
            ),
            embed_override=product_embed_override(locomo_product_vectors()),
        )
    assert out.read_text(encoding="utf-8") == existing
    with pytest.raises(BenchmarkError, match="resume"):
        locomo_product.run_locomo_product(
            runner.RunRequest(
                dataset_path=fixture.dataset_path,
                out_path=out,
                manifest_path=fixture.manifest_path,
                temp_root=base / "temp-noresume",
                model_cache_dir=model_cache,
                benchmark="locomo",
                split="dev",
                arm="r2-default",
                code_revision="rev-r",
            ),
            embed_override=product_embed_override(locomo_product_vectors()),
        )


def test_r2_refuses_unsupported_requests_tamper_and_protects_live_home(tmp_path: Path) -> None:
    cases: list[tuple[dict[str, Any], type[Exception], str]] = [
        ({"arm": "r2-unknown"}, UnsupportedBenchmarkError, "unsupported arm"),
        ({"arm": "r2-default", "split": "bogus"}, DatasetError, "unknown split"),
        ({"arm": "r2-default", "split": "clean-held-out"}, DatasetError, "clean-held-out"),
        ({"arm": "r2-default", "granularity": "rooms"}, DatasetError, "granularity"),
        ({"arm": "r2-default", "limit": 0}, BenchmarkError, "limit must be a positive integer"),
        ({"arm": "r2-default", "code_revision": "   "}, BenchmarkError, "code_revision"),
        (
            {"arm": "r2-default", "cache_dir": tmp_path / "cache"},
            BenchmarkError,
            "evaluation embedding cache",
        ),
        ({"arm": "r2-default", "top_k": 10}, BenchmarkError, "--matched-k"),
    ]
    for index, (case, expected, match) in enumerate(cases):
        out = tmp_path / f"case-{index}" / "out.jsonl"
        with pytest.raises(expected, match=match):
            run_locomo_product_fake(tmp_path / f"case-{index}", out_path=out, **case)
        assert not out.exists()
    with pytest.raises(BenchmarkError, match="--matched-k"):
        run_locomo_product_fake(tmp_path / "topk-message", arm="r2-default", top_k=10)

    base = tmp_path / "tamper"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[locomo_product_sample()],
        split=locomo_product_split(),
    )
    tampered = fixture.dataset_path.read_bytes().replace(b"conv-p1", b"conv-pX", 1)
    fixture.dataset_path.write_bytes(tampered)
    PRODUCT_STATE.calls = []
    override = product_embed_override(locomo_product_vectors())
    PRODUCT_STATE.calls = []
    out = base / "out.jsonl"
    with pytest.raises(DatasetVerificationError, match="sha256"):
        locomo_product.run_locomo_product(
            runner.RunRequest(
                dataset_path=fixture.dataset_path,
                out_path=out,
                manifest_path=fixture.manifest_path,
                temp_root=base / "temp",
                model_cache_dir=model_cache,
                benchmark="locomo",
                split="dev",
                arm="r2-default",
                code_revision="rev-a",
            ),
            embed_override=override,
        )
    assert not out.exists()
    assert PRODUCT_STATE.calls == []

    live = tmp_path / "live"
    live.mkdir()
    (live / "sentinel.txt").write_text("live", encoding="utf-8")
    before = sorted(path.name for path in live.iterdir())
    live_result = run_locomo_product_fake(tmp_path / "live-run", split="dev", live_home=live).result
    assert live_result["status"] == "complete"
    assert sorted(path.name for path in live.iterdir()) == before


def test_r2_unpinned_manifest_refuses_with_acquisition_hint(tmp_path: Path) -> None:
    manifest = {
        "schema": "mnemoseed.bench-datasets/1",
        "datasets": [
            {
                "id": "locomo",
                "url": "https://example.invalid/locomo10.json",
                "repo": "snap-research/locomo",
                "file": "data/locomo10.json",
                "revision": None,
                "bytes": None,
                "sha256": None,
                "license": None,
                "access_date": None,
                "pinned": False,
                "split_file": "splits/locomo-smoke.json",
                "split_sha256": "0" * 64,
                "split_source": "fixture",
            }
        ],
    }
    import json

    manifest_path = tmp_path / "datasets.lock.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    dataset_path = tmp_path / "locomo10.json"
    dataset_path.write_text("[]", encoding="utf-8")
    with pytest.raises(DatasetRefused, match="acquisition required"):
        locomo_product.run_locomo_product(
            runner.RunRequest(
                dataset_path=dataset_path,
                out_path=tmp_path / "out.jsonl",
                manifest_path=manifest_path,
                temp_root=tmp_path / "temp",
                model_cache_dir=write_model_cache(tmp_path / "model-cache"),
                benchmark="locomo",
                split="dev",
                arm="r2-default",
                code_revision="rev-a",
            ),
            embed_override=product_embed_override(locomo_product_vectors()),
        )
    assert not (tmp_path / "out.jsonl").exists()


def test_r2_cli_wires_locomo_arms_granularity_and_summary(tmp_path: Path) -> None:
    base = tmp_path / "cli"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[locomo_product_sample()],
        split=locomo_product_split(),
    )
    out = base / "r2.jsonl"
    code = cli.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--mode",
            "retrieval",
            "--arm",
            "r2-default",
            "--granularity",
            "session",
            "--split",
            "dev",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--out",
            str(out),
            "--temp-root",
            str(base / "temp"),
            "--model-cache",
            str(model_cache),
            "--code-revision",
            "rev-cli",
        ],
        embed_override=product_embed_override(locomo_product_vectors()),
    )
    assert code == 0
    result = read_jsonl(out)[-1]
    schema.validate_result(result)
    assert result["benchmark"] == "locomo"
    assert result["arm"] == "r2-default"
    assert result["retrieval_params"]["granularity"] == "session"
    assert result["code_revision"] == "rev-cli"

    matched_out = base / "matched.jsonl"
    matched_code = cli.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--mode",
            "retrieval",
            "--arm",
            "r2-matched-k",
            "--matched-k",
            "10",
            "--split",
            "dev",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--out",
            str(matched_out),
            "--temp-root",
            str(base / "temp-matched"),
            "--model-cache",
            str(model_cache),
            "--code-revision",
            "rev-cli",
        ],
        embed_override=product_embed_override(locomo_product_vectors()),
    )
    assert matched_code == 0
    matched = read_jsonl(matched_out)[-1]
    schema.validate_result(matched)
    assert matched["arm"] == "r2-matched-k"
    assert matched["retrieval_params"]["top_k"] == 10
    assert matched["retrieval_params"]["reference_top_k_aligned"] is True
    assert matched["retrieval_params"]["budget"] == product_arm.MATCHED_K_BUDGET
    assert cli.main(["summarize", "--results", str(out)]) == 0

    bad_arm = cli.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--arm",
            "r2-unknown",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--out",
            str(base / "bad.jsonl"),
            "--temp-root",
            str(base / "temp-bad"),
            "--model-cache",
            str(model_cache),
        ],
        embed_override=product_embed_override(locomo_product_vectors()),
    )
    assert bad_arm == 1
    assert not (base / "bad.jsonl").exists()


def test_r2_empty_response_floor_and_limit_flag(tmp_path: Path) -> None:
    sample = make_locomo_sample(
        "conv-empty",
        [("1:56 pm on 8 May, 2023", [("Alice", "D1:1", "alpha line")])],
        [make_locomo_qa("no matching text", ["D1:1"], category=1)],
    )
    vectors = {
        "no matching text": [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: alpha line": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    }
    result = run_locomo_product_fake(
        tmp_path,
        samples=[sample],
        split_doc=_single_split("conv-empty:q0"),
        vectors=vectors,
        split="dev",
        arm="r2-default",
        limit=1,
        code_revision="rev-e",
    ).result
    schema.validate_result(result)
    assert result["non_claimable"] is True
    assert result["limit"] == 1
    item = result["items"][0]
    assert item["served_ids"] == []
    assert item["returned_count"] == 0
    assert item["hit_rank"] is None
    assert item["metrics"] == {"evidence_fraction@8": 0.0}
    assert item["floor_dropped"] == 1
    overall = result["aggregates"]["overall"]
    assert overall["n"] == 1
    assert overall["empty_response_rate"] == 1.0
    assert overall["floor_dropped"] == 1
    assert overall["returned_count_mean"] == 0.0
    assert overall["evidence_fraction@8"] == 0.0


def test_r2_question_date_clock_override_and_now_basis() -> None:
    dated = locomo.parse_samples(
        [
            make_locomo_sample(
                "conv-clock",
                [("1:56 pm on 8 May, 2023", [("Alice", "D1:1", "clock line")])],
                [
                    {
                        "question": "when",
                        "answer": "synthetic",
                        "category": 1,
                        "evidence": ["D1:1"],
                        "question_date": "2023/05/20 (Sat) 02:21",
                    }
                ],
            )
        ]
    )[0]
    question = dated.questions[0]
    epoch, basis = locomo_product.question_recall_clock(question)
    assert basis == "question_date"
    assert epoch == locomo.parse_locomo_timestamp("2023/05/20 (Sat) 02:21")
    assert locomo_product.now_basis_for([question]) == "question_date"
    undated = locomo.parse_samples([locomo_product_sample()])[0].questions[0]
    assert locomo_product.question_recall_clock(undated) == (
        product_arm.FIXED_NOW_EPOCH,
        "fixed_run_clock",
    )
    assert locomo_product.now_basis_for([question, undated]) == "question_date_or_fixed_run_clock"
    assert locomo_product.now_basis_for([undated]) == "fixed_run_clock"
    assert locomo_product.now_basis_for([]) == "fixed_run_clock"


def test_locomo_schema_rejects_locomo_product_mutations(tmp_path: Path) -> None:
    result = run_locomo_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-s").result
    mutations: list[Any] = [
        lambda doc: doc["retrieval_params"].__setitem__("top_k", 10),
        lambda doc: doc["retrieval_params"]["metric"].__setitem__("name", "evidence_fraction@10"),
        lambda doc: doc["retrieval_params"].__setitem__("metric", {"formula": "tampered"}),
        lambda doc: doc["items"][0].__setitem__("granularity", "rooms"),
        lambda doc: doc["items"][0].__setitem__("category", 9),
        lambda doc: doc["items"][0]["metrics"].__setitem__("evidence_fraction@8", -0.1),
        lambda doc: doc["items"][0].pop("sample_id"),
        lambda doc: doc["determinism_restores"].__setitem__(1, dict(doc["determinism_restores"][0])),
        lambda doc: doc.__setitem__("determinism_restores", None),
        lambda doc: doc["aggregates"]["per_category"]["category-1"].__setitem__("n", 9),
    ]
    for mutate in mutations:
        broken = copy.deepcopy(result)
        mutate(broken)
        with pytest.raises(ResultSchemaError):
            schema.validate_result(broken)

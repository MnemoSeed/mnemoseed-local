from __future__ import annotations

import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from bench_support import (
    PRODUCT_STATE,
    leave_item_journal_lines,
    make_entry,
    product_embed_override,
    r2_entries,
    r2_split,
    r2_vectors,
    read_jsonl,
    run_product_fake,
    write_manifest,
    write_model_cache,
)

from mnemoseed_local.eval.benchmarks import cli, product_arm, runner, schema
from mnemoseed_local.eval.benchmarks.errors import (
    BenchmarkError,
    DatasetError,
    DatasetVerificationError,
    IsolationError,
    ModelCacheError,
    ResultSchemaError,
    UnsupportedBenchmarkError,
)


def _single_split(qid: str) -> dict[str, Any]:
    return {"dev": [qid], "held_out": ["other-qid"], "seed": 42, "dev_size": 1}


def test_r2_default_end_to_end_reports_metrics_mapping_tokens_cost_and_restores(
    tmp_path: Path,
) -> None:
    run = run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a")
    result = run.result
    schema.validate_result(result)
    assert result["benchmark"] == "longmemeval"
    assert result["mode"] == "retrieval"
    assert result["arm"] == "r2-default"
    assert result["status"] == "complete"
    assert result["non_claimable"] is False
    assert result["n"] == 2
    assert result["code_revision"] == "rev-a"
    assert result["dataset_sha256"] == run.fixture.entry["sha256"]
    assert result["split_sha256"] == run.fixture.entry["split_sha256"]
    assert result["now_basis"] == "question_date"
    assert result["embedding_identity"]["driver"] == "bench_fake_product_embedder"
    assert result["embedder_model_version"] == result["embedding_identity"]["embedder_model_version"]
    assert isinstance(result["fusion_weights_digest"], str)
    assert len(result["fusion_weights_digest"]) == 64
    assert result["reference_protocol"] == "mempalace-raw-session@81c20ee"
    assert result["reference_embedder"] == "chroma-default/all-MiniLM-L6-v2"

    params = result["retrieval_params"]
    assert params["sub_arm"] == "r2-default"
    assert params["top_k"] == 8
    assert params["budget"] == 800
    assert params["min_similarity"] == pytest.approx(0.45)
    assert params["similarity"] == "product_hybrid"
    assert params["now_fixed_epoch"] == product_arm.FIXED_NOW_EPOCH
    assert params["hit_mapping"]["kinds"] == ["chunk"]
    assert params["hit_mapping"]["provenance_source"] == "chunk_provenance_session_id"
    assert params["hit_mapping"]["provenance_accepts"] == "namespaced_session_id_only"
    assert params["hit_mapping"]["fallback"] == "normalized_text_sha256"

    ingest = params["ingest"]
    assert ingest["adapter_version"] == product_arm.INGEST_ADAPTER_VERSION
    assert ingest["chunk_count"] == 7
    assert ingest["events"] == 8
    assert ingest["sessions"] == 7
    assert ingest["dropped_sessions"] == 0
    assert ingest["ts_basis"] == "session_date"
    assert ingest["config"]["dream_auto_trigger"] is False
    assert ingest["config"]["capture_auto_recall"] is False
    assert ingest["config"]["decay_enabled"] is False

    items = {item["qid"]: item for item in result["items"]}
    assert list(items) == ["cc06de0d", "f9e8c073"]
    alpha = items["cc06de0d"]
    assert alpha["served_ids"] == ["s1"]
    assert alpha["hit_rank"] == 1
    assert alpha["returned_count"] == 1
    assert alpha["floor_dropped"] == 2
    assert alpha["tokens_used"] is not None and alpha["tokens_used"] > 0
    assert alpha["corpus_size"] == 3
    assert alpha["dropped_sessions"] == 0
    assert alpha["answer_session_ids"] == ["s1"]
    assert alpha["question_type"] == "single-session-user"
    assert alpha["metrics"] == {
        "session_recall_any@5": 1.0,
        "session_recall_any@10": 1.0,
        "binary_ndcg@10": 1.0,
    }
    assert alpha["judge"] is None

    gamma = items["f9e8c073"]
    assert gamma["served_ids"] == ["g1", "g3", "g2"]
    assert gamma["hit_rank"] == 2
    assert gamma["returned_count"] == 3
    assert gamma["floor_dropped"] == 1
    assert gamma["tokens_used"] is not None and gamma["tokens_used"] > 0
    assert gamma["corpus_size"] == 4
    assert gamma["metrics"]["session_recall_any@5"] == 1.0
    assert gamma["metrics"]["session_recall_any@10"] == 1.0
    assert gamma["metrics"]["binary_ndcg@10"] == pytest.approx(1.0 / math.log2(3))

    assert set(alpha["served_ids"]).isdisjoint({"g1", "g2", "g3", "g4"})
    assert set(gamma["served_ids"]).isdisjoint({"s1", "s2", "s3"})

    overall = result["aggregates"]["overall"]
    assert overall["n"] == 2
    assert overall["empty_response_rate"] == 0.0
    assert overall["floor_dropped"] == 3
    assert overall["tokens_used"] == alpha["tokens_used"] + gamma["tokens_used"]
    assert overall["returned_count_mean"] == pytest.approx(2.0)
    assert overall["session_recall_any@5"] == 1.0
    assert overall["session_recall_any@10"] == 1.0
    assert overall["binary_ndcg@10"] == pytest.approx((1.0 + 1.0 / math.log2(3)) / 2)
    per_type = result["aggregates"]["per_type"]
    assert per_type["single-session-user"]["n"] == 1
    assert per_type["single-session-user"]["floor_dropped"] == 2
    assert per_type["multi-session"]["n"] == 1
    assert per_type["multi-session"]["floor_dropped"] == 1
    assert per_type["multi-session"]["returned_count_mean"] == pytest.approx(3.0)
    assert result["aggregates"]["per_category"] == {}

    rows = result["cost_model"]
    assert [row["phase"] for row in rows] == [
        "cold_cache_build",
        "warm_r1",
        "r2_ingest_seeded_model_uncached_embeddings",
    ]
    assert rows[0]["status"] == "skipped"
    assert rows[1]["status"] == "skipped"
    assert rows[2]["status"] == "measured"
    assert rows[2]["elapsed_ms"] is not None and rows[2]["elapsed_ms"] >= 0.0
    assert product_arm.INGEST_ADAPTER_VERSION in rows[2]["detail"]
    assert "7" in rows[2]["detail"]

    restores = result["determinism_restores"]
    assert isinstance(restores, list) and len(restores) == 2
    assert [entry["restore"] for entry in restores] == [1, 2]
    assert restores[0]["digest"] == result["determinism_digest"]
    assert restores[1]["digest"] == result["determinism_digest"]
    assert restores[0]["state_digest"] == restores[1]["state_digest"]
    assert result["determinism_digest"] == schema.determinism_digest(result["items"])
    assert result["cache_stats"]["hits"] == 0 and result["cache_stats"]["misses"] == 0

    written = read_jsonl(run.out)
    result_lines = [line for line in written if line.get("schema") == schema.RESULT_SCHEMA]
    assert result_lines[-1] == result
    assert all(line.get("record") == "item" for line in written if "schema" not in line)


def test_r2_matched_k_arms_apply_separate_top_k_and_never_merge_columns(tmp_path: Path) -> None:
    sims = [round(0.80 - 0.03 * index, 2) for index in range(12)]
    sessions: list[tuple[str, list[tuple[str, str]]]] = []
    vectors: dict[str, list[float]] = {"find the item": [1.0, *([0.0] * 12)]}
    for index, sim in enumerate(sims):
        sid = f"s{index:02d}"
        text = f"item {index}"
        sessions.append((sid, [("user", text)]))
        vector = [0.0] * 13
        vector[0] = sim
        vector[index + 1] = math.sqrt(1.0 - sim * sim)
        vectors[f"user: {text}"] = vector
    entry = make_entry(
        "mk",
        "find the item",
        sessions,
        ["s05"],
        question_type="single-session-user",
        question_date="2023/05/20 (Sat) 02:21",
        dates=["2023/05/10 (Wed) 10:00"] * len(sessions),
    )

    override = product_embed_override(vectors, dimension=13)

    default = run_product_fake(
        tmp_path / "default",
        entries=[entry],
        split_doc=_single_split("mk"),
        embed_override=override,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    ).result
    matched10 = run_product_fake(
        tmp_path / "matched-10",
        entries=[entry],
        split_doc=_single_split("mk"),
        embed_override=override,
        split="dev",
        arm="r2-matched-k",
        matched_k=10,
        code_revision="rev-a",
    ).result
    matched50 = run_product_fake(
        tmp_path / "matched-50",
        entries=[entry],
        split_doc=_single_split("mk"),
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
    assert default["items"][0]["returned_count"] == 8
    assert len(default["items"][0]["served_ids"]) == 8
    assert default["items"][0]["hit_rank"] == 6

    assert matched10["arm"] == "r2-matched-k"
    assert matched10["retrieval_params"]["top_k"] == 10
    assert matched10["retrieval_params"]["budget"] == product_arm.MATCHED_K_BUDGET
    assert matched10["items"][0]["returned_count"] == 10
    assert matched10["items"][0]["hit_rank"] == 6

    assert matched50["arm"] == "r2-matched-k"
    assert matched50["retrieval_params"]["top_k"] == 50
    assert matched50["retrieval_params"]["budget"] == product_arm.MATCHED_K_BUDGET
    assert matched50["items"][0]["returned_count"] == 12
    assert matched50["items"][0]["hit_rank"] == 6
    assert matched50["items"][0]["metrics"]["session_recall_any@10"] == 1.0

    assert len({default["config_digest"], matched10["config_digest"], matched50["config_digest"]}) == 3
    assert matched10["config_digest"] != matched50["config_digest"]

    with pytest.raises(BenchmarkError):
        run_product_fake(
            tmp_path / "bad-k",
            entries=[entry],
            split_doc=_single_split("mk"),
            embed_override=override,
            split="dev",
            arm="r2-matched-k",
            matched_k=8,
            code_revision="rev-a",
        )
    assert not (tmp_path / "bad-k" / "out.jsonl").exists()


def test_r2_question_date_clock_is_injected_into_recall(tmp_path: Path) -> None:
    entry = make_entry(
        "clock",
        "find alpha",
        [
            ("x1", [("user", "alpha answer available until 2024-01-01")]),
            ("x2", [("user", "alpha answer plain")]),
        ],
        ["x1"],
        question_type="single-session-user",
        question_date="2023/05/20 (Sat) 02:21",
        dates=["2023/05/10 (Wed) 10:00", "2023/05/11 (Thu) 10:00"],
    )
    vectors = {
        "find alpha": [1.0, 0.0, 0.0],
        "user: alpha answer available until 2024-01-01": [0.8, 0.6, 0.0],
        "user: alpha answer plain": [0.7, 0.0, 0.7141428429],
    }
    result = run_product_fake(
        tmp_path,
        entries=[entry],
        split_doc=_single_split("clock"),
        embed_override=product_embed_override(vectors, dimension=3),
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    ).result
    schema.validate_result(result)
    item = result["items"][0]
    assert item["hit_rank"] == 1
    assert item["served_ids"] == ["x1", "x2"]
    assert result["now_basis"] == "question_date"

    raw = make_entry(
        "no-date",
        "find alpha",
        [("x1", [("user", "alpha answer plain")])],
        ["x1"],
        dates=["2023/05/10 (Wed) 10:00"],
    )
    raw.pop("question_date")
    fallback = run_product_fake(
        tmp_path / "fixed",
        entries=[raw],
        split_doc=_single_split("no-date"),
        embed_override=product_embed_override(
            {"find alpha": [1.0, 0.0, 0.0], "user: alpha answer plain": [1.0, 0.0, 0.0]},
            dimension=3,
        ),
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    ).result
    assert fallback["now_basis"] == "fixed_run_clock"
    assert fallback["retrieval_params"]["now_fixed_epoch"] == product_arm.FIXED_NOW_EPOCH


def test_r2_question_date_clock_is_applied_per_entry_across_restores(tmp_path: Path) -> None:
    sessions: list[tuple[str, list[tuple[str, str]]]] = [
        ("x1", [("user", "alpha answer available until 2024-01-01")]),
        ("x2", [("user", "alpha answer plain")]),
    ]
    dates = ["2023/05/10 (Wed) 10:00", "2023/05/11 (Thu) 10:00"]
    early = make_entry(
        "clock-early",
        "find alpha",
        sessions,
        ["x1"],
        question_type="single-session-user",
        question_date="2023/05/20 (Sat) 02:21",
        dates=dates,
    )
    late = make_entry(
        "clock-late",
        "find alpha",
        sessions,
        ["x1"],
        question_type="single-session-user",
        question_date="2024/06/01 (Sat) 10:00",
        dates=dates,
    )
    vectors = {
        "find alpha": [1.0, 0.0, 0.0],
        "user: alpha answer available until 2024-01-01": [0.8, 0.6, 0.0],
        "user: alpha answer plain": [0.7, 0.0, 0.7141428429],
    }
    result = run_product_fake(
        tmp_path,
        entries=[early, late],
        split_doc={
            "dev": ["clock-early", "clock-late"],
            "held_out": ["other-qid"],
            "seed": 42,
            "dev_size": 2,
        },
        embed_override=product_embed_override(vectors, dimension=3),
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    ).result
    schema.validate_result(result)
    items = {item["qid"]: item for item in result["items"]}
    assert list(items) == ["clock-early", "clock-late"]
    assert items["clock-early"]["served_ids"] == ["x1", "x2"]
    assert items["clock-early"]["hit_rank"] == 1
    assert items["clock-late"]["served_ids"] == ["x2", "x1"]
    assert items["clock-late"]["hit_rank"] == 2
    assert result["now_basis"] == "question_date"


def test_r2_two_fresh_runs_have_equal_determinism_digest(tmp_path: Path) -> None:
    first = run_product_fake(tmp_path / "a", split="dev", arm="r2-default", code_revision="rev-a").result
    second = run_product_fake(tmp_path / "b", split="dev", arm="r2-default", code_revision="rev-a").result
    assert first["determinism_digest"] == second["determinism_digest"]
    assert first["aggregates"] == second["aggregates"]
    assert first["config_digest"] == second["config_digest"]
    assert first["run_id"] != second["run_id"]
    assert first["timestamp"] != second["timestamp"]


def test_r2_crash_journal_item_lines_resume_to_fresh_ingest_counts(tmp_path: Path) -> None:
    base = tmp_path / "crash-journal"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=r2_entries(), split=r2_split())
    out = base / "out.jsonl"
    failing_override = product_embed_override(r2_vectors(), fail_on="where is gamma")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    )
    with pytest.raises(BenchmarkError, match="incomplete"):
        product_arm.run_product(request, embed_override=failing_override)
    item_lines = leave_item_journal_lines(out)
    assert [line["item"]["qid"] for line in item_lines] == ["cc06de0d"]
    assert all("unit_counts" in line for line in item_lines)

    PRODUCT_STATE.fail_on = None
    resumed = product_arm.run_product(
        runner.RunRequest(
            dataset_path=fixture.dataset_path,
            out_path=out,
            manifest_path=fixture.manifest_path,
            temp_root=base / "temp-resume",
            model_cache_dir=model_cache,
            split="dev",
            arm="r2-default",
            code_revision="rev-a",
            resume=True,
        ),
        embed_override=failing_override,
    )
    schema.validate_result(resumed)
    assert resumed["status"] == "complete"
    assert resumed["n"] == 2
    fresh = run_product_fake(base / "fresh", split="dev", arm="r2-default", code_revision="rev-a").result
    resumed_ingest = resumed["retrieval_params"]["ingest"]
    fresh_ingest = fresh["retrieval_params"]["ingest"]
    assert resumed_ingest["resumed_qids"] == ["cc06de0d"]
    assert resumed_ingest["per_unit"] == fresh_ingest["per_unit"]
    for field in ("events", "sessions", "chunk_count", "dropped_sessions", "skipped_turns", "ts_basis"):
        assert resumed_ingest[field] == fresh_ingest[field]
    assert resumed["determinism_digest"] == fresh["determinism_digest"]
    assert resumed["aggregates"] == fresh["aggregates"]
    detail = resumed["cost_model"][2]["detail"]
    assert detail.startswith("cumulative 8 events, 7 chunks; this-run ingest ")


def test_r2_resume_rejects_item_journal_without_unit_counts(tmp_path: Path) -> None:
    base = tmp_path / "legacy-item-journal"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=r2_entries(), split=r2_split())
    out = base / "out.jsonl"
    failing_override = product_embed_override(r2_vectors(), fail_on="where is gamma")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    )
    with pytest.raises(BenchmarkError, match="incomplete"):
        product_arm.run_product(request, embed_override=failing_override)
    legacy_lines = leave_item_journal_lines(out)
    out.write_text(
        "".join(
            json.dumps({k: v for k, v in line.items() if k != "unit_counts"}) + "\n" for line in legacy_lines
        ),
        encoding="utf-8",
    )

    PRODUCT_STATE.fail_on = None
    with pytest.raises(BenchmarkError, match="cc06de0d"):
        product_arm.run_product(
            runner.RunRequest(
                dataset_path=fixture.dataset_path,
                out_path=out,
                manifest_path=fixture.manifest_path,
                temp_root=base / "temp-legacy",
                model_cache_dir=model_cache,
                split="dev",
                arm="r2-default",
                code_revision="rev-a",
                resume=True,
            ),
            embed_override=failing_override,
        )
    result_lines = [line for line in read_jsonl(out) if line.get("schema") == schema.RESULT_SCHEMA]
    assert all(line.get("status") != "complete" for line in result_lines)


def test_r2_resume_after_partial_recall_failure_completes_with_equal_digest(tmp_path: Path) -> None:
    base = tmp_path / "suite"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=r2_entries(), split=r2_split())
    out = base / "out.jsonl"
    temp_root = base / "temp"
    failing_override = product_embed_override(r2_vectors(), fail_on="where is gamma")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=temp_root,
        model_cache_dir=model_cache,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    )
    with pytest.raises(BenchmarkError, match="incomplete"):
        product_arm.run_product(request, embed_override=failing_override)
    lines = read_jsonl(out)
    result_lines = [line for line in lines if line.get("schema") == schema.RESULT_SCHEMA]
    assert len(result_lines) == 1
    partial = result_lines[0]
    schema.validate_result(partial)
    assert partial["status"] == "partial"
    assert partial["non_claimable"] is True
    assert partial["n"] == 1
    assert [item["qid"] for item in partial["items"]] == ["cc06de0d"]
    prefix = out.read_text(encoding="utf-8")

    PRODUCT_STATE.fail_on = None
    PRODUCT_STATE.calls = []
    resumed_request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=temp_root,
        model_cache_dir=model_cache,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
        resume=True,
    )
    resumed = product_arm.run_product(resumed_request, embed_override=failing_override)
    assert out.read_text(encoding="utf-8").startswith(prefix)
    assert resumed["status"] == "complete"
    assert resumed["non_claimable"] is False
    assert resumed["n"] == 2
    assert [item["qid"] for item in resumed["items"]] == ["cc06de0d", "f9e8c073"]
    assert "user: alpha answer\nassistant: alpha noted" not in PRODUCT_STATE.calls
    assert "user: gamma answer" in PRODUCT_STATE.calls
    restores = resumed["determinism_restores"]
    assert isinstance(restores, list) and len(restores) == 2
    assert restores[0]["digest"] == resumed["determinism_digest"]
    assert restores[1]["digest"] == resumed["determinism_digest"]
    assert read_jsonl(out)[-1] == resumed

    fresh = run_product_fake(base / "fresh", split="dev", arm="r2-default", code_revision="rev-a").result
    assert resumed["determinism_digest"] == fresh["determinism_digest"]
    assert resumed["aggregates"] == fresh["aggregates"]
    schema.validate_result(resumed)

    resumed_ingest = resumed["retrieval_params"]["ingest"]
    fresh_ingest = fresh["retrieval_params"]["ingest"]
    assert resumed_ingest["resumed_qids"] == ["cc06de0d"]
    assert fresh_ingest["resumed_qids"] == []
    assert set(resumed_ingest["per_unit"]) == {"cc06de0d", "f9e8c073"}
    assert resumed_ingest["per_unit"] == fresh_ingest["per_unit"]
    for field in ("events", "sessions", "chunk_count", "dropped_sessions", "skipped_turns", "ts_basis"):
        assert resumed_ingest[field] == fresh_ingest[field]


def test_r2_resume_with_all_items_present_verifies_and_completes(tmp_path: Path) -> None:
    base = tmp_path / "all-present"
    model_cache = write_model_cache(base / "model-cache")
    entries = [
        make_entry(
            "only",
            "where is alpha",
            [("s1", [("user", "alpha answer")])],
            ["s1"],
            question_date="2023/05/20 (Sat) 02:21",
        )
    ]
    vectors = {"where is alpha": [1.0, 0.0, 0.0], "user: alpha answer": [1.0, 0.0, 0.0]}
    override = product_embed_override(vectors, dimension=3)
    fixture = write_manifest(base / "workspace", entries=entries, split=_single_split("only"))
    out = base / "out.jsonl"
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    )
    first = product_arm.run_product(request, embed_override=override)
    assert first["status"] == "complete"
    resumed = product_arm.run_product(
        runner.RunRequest(
            dataset_path=fixture.dataset_path,
            out_path=out,
            manifest_path=fixture.manifest_path,
            temp_root=base / "temp-2",
            model_cache_dir=model_cache,
            split="dev",
            arm="r2-default",
            code_revision="rev-a",
            resume=True,
        ),
        embed_override=override,
    )
    assert resumed["status"] == "complete"
    assert resumed["determinism_digest"] == first["determinism_digest"]
    assert resumed["n"] == 1
    assert [item["qid"] for item in resumed["items"]] == ["only"]
    restores = resumed["determinism_restores"]
    assert isinstance(restores, list) and len(restores) == 2
    assert restores[0]["digest"] == resumed["determinism_digest"]


def test_r2_resume_refuses_config_mismatch_and_existing_output(tmp_path: Path) -> None:
    run = run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a")
    existing = run.out.read_text(encoding="utf-8")
    with pytest.raises(BenchmarkError, match="resume"):
        run_product_fake(
            tmp_path,
            split="dev",
            arm="r2-default",
            code_revision="rev-a",
            out_path=run.out,
            temp_root=tmp_path / "temp-2",
        )
    assert run.out.read_text(encoding="utf-8") == existing

    with pytest.raises(BenchmarkError, match="config"):
        run_product_fake(
            tmp_path,
            split="dev",
            arm="r2-matched-k",
            code_revision="rev-a",
            out_path=run.out,
            temp_root=tmp_path / "temp-3",
            resume=True,
            model_cache_dir=run.model_cache,
        )
    assert run.out.read_text(encoding="utf-8") == existing


def test_r2_ingest_failure_writes_partial_result_and_resume_completes(tmp_path: Path) -> None:
    base = tmp_path / "ingest-fail"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=r2_entries(), split=r2_split())
    out = base / "out.jsonl"
    failing = product_embed_override(r2_vectors(), fail_on="gamma answer")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    )
    import os

    import mnemoseed_local.config as config_module

    env_before = os.environ.get("MNEMOSEED_LOCAL_HOME")
    dir_before = config_module.CONFIG_DIR
    cwd_before = os.getcwd()
    with pytest.raises(BenchmarkError, match="incomplete"):
        product_arm.run_product(request, embed_override=failing)
    assert os.environ.get("MNEMOSEED_LOCAL_HOME") == env_before
    assert config_module.CONFIG_DIR == dir_before
    assert os.getcwd() == cwd_before
    partial = read_jsonl(out)[-1]
    schema.validate_result(partial)
    assert partial["status"] == "partial"
    assert partial["n"] == 0
    assert partial["non_claimable"] is True

    PRODUCT_STATE.fail_on = None
    resumed = product_arm.run_product(
        runner.RunRequest(
            dataset_path=fixture.dataset_path,
            out_path=out,
            manifest_path=fixture.manifest_path,
            temp_root=base / "temp-resume",
            model_cache_dir=model_cache,
            split="dev",
            arm="r2-default",
            code_revision="rev-a",
            resume=True,
        ),
        embed_override=failing,
    )
    assert resumed["status"] == "complete"
    assert resumed["n"] == 2


def test_r2_run_refuses_unsupported_requests_before_writing_output(tmp_path: Path) -> None:
    cases: list[tuple[dict[str, Any], type[Exception], str]] = [
        ({"benchmark": "locomo", "arm": "r2-default"}, UnsupportedBenchmarkError, "unsupported benchmark"),
        ({"mode": "qa", "arm": "r2-default"}, UnsupportedBenchmarkError, "unsupported mode"),
        ({"arm": "r2-unknown"}, UnsupportedBenchmarkError, "unsupported arm"),
        ({"arm": "r2-default", "split": "bogus"}, DatasetError, "unknown split"),
        ({"arm": "r2-default", "limit": 0}, BenchmarkError, "limit must be a positive integer"),
        ({"arm": "r2-default", "code_revision": "   "}, BenchmarkError, "code_revision"),
        (
            {"arm": "r2-default", "cache_dir": tmp_path / "cache"},
            BenchmarkError,
            "evaluation embedding cache",
        ),
    ]
    for index, (case, expected, match) in enumerate(cases):
        out = tmp_path / f"case-{index}" / "out.jsonl"
        with pytest.raises(expected, match=match):
            run_product_fake(tmp_path / f"case-{index}", out_path=out, **case)
        assert not out.exists()


def test_r2_run_rejects_tampered_dataset_and_missing_model_cache_fail_closed(tmp_path: Path) -> None:
    base = tmp_path / "tamper"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=r2_entries(), split=r2_split())
    original = fixture.dataset_path.read_bytes()
    tampered = original.replace(b"single-session-user", b"single-session-USER", 1)
    assert tampered != original and len(tampered) == len(original)
    fixture.dataset_path.write_bytes(tampered)
    out = base / "out.jsonl"
    PRODUCT_STATE.calls = []
    override = product_embed_override(r2_vectors())
    PRODUCT_STATE.calls = []
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        split="dev",
        arm="r2-default",
        code_revision="rev-a",
    )
    with pytest.raises(DatasetVerificationError, match="sha256"):
        product_arm.run_product(request, embed_override=override)
    assert not out.exists()
    assert PRODUCT_STATE.calls == []

    missing_base = tmp_path / "missing-cache"
    missing_fixture = write_manifest(missing_base / "workspace", entries=r2_entries(), split=r2_split())
    missing_out = missing_base / "out.jsonl"
    with pytest.raises(ModelCacheError):
        product_arm.run_product(
            runner.RunRequest(
                dataset_path=missing_fixture.dataset_path,
                out_path=missing_out,
                manifest_path=missing_fixture.manifest_path,
                temp_root=missing_base / "temp",
                model_cache_dir=missing_base / "absent-cache",
                split="dev",
                arm="r2-default",
                code_revision="rev-a",
            ),
            embed_override=override,
        )
    assert not missing_out.exists()
    assert PRODUCT_STATE.calls == []


def test_r2_run_never_touches_live_home_or_output_inside_it(tmp_path: Path) -> None:
    base = tmp_path / "live-run"
    live = base / "live"
    live.mkdir(parents=True)
    (live / "sentinel.txt").write_text("live-state", encoding="utf-8")
    (live / "meta.db").write_bytes(b"live-db")
    before = sorted(
        (path.relative_to(live).as_posix(), path.read_bytes()) for path in live.rglob("*") if path.is_file()
    )
    result = run_product_fake(base / "run", split="dev", live_home=live, arm="r2-default").result
    assert result["status"] == "complete"
    after = sorted(
        (path.relative_to(live).as_posix(), path.read_bytes()) for path in live.rglob("*") if path.is_file()
    )
    assert after == before

    out = live / "out.jsonl"
    with pytest.raises(IsolationError):
        run_product_fake(
            base / "live-out",
            split="dev",
            live_home=live,
            arm="r2-default",
            out_path=out,
            temp_root=base / "temp-live-out",
        )
    assert not out.exists()
    assert (
        sorted(
            (path.relative_to(live).as_posix(), path.read_bytes())
            for path in live.rglob("*")
            if path.is_file()
        )
        == before
    )


def test_r2_run_rejects_output_aliasing_dataset_or_manifest(tmp_path: Path) -> None:
    for target in ("dataset", "manifest"):
        base = tmp_path / f"alias-{target}"
        model_cache = write_model_cache(base / "model-cache")
        fixture = write_manifest(base / "workspace", entries=r2_entries(), split=r2_split())
        out = fixture.dataset_path if target == "dataset" else fixture.manifest_path
        before = out.read_bytes()
        override = product_embed_override(r2_vectors())
        with pytest.raises(IsolationError):
            product_arm.run_product(
                runner.RunRequest(
                    dataset_path=fixture.dataset_path,
                    out_path=out,
                    manifest_path=fixture.manifest_path,
                    temp_root=base / "temp",
                    model_cache_dir=model_cache,
                    split="dev",
                    arm="r2-default",
                    code_revision="rev-a",
                ),
                embed_override=override,
            )
        assert out.read_bytes() == before


def test_r2_run_restores_process_environment_after_completion(tmp_path: Path) -> None:
    import os

    import mnemoseed_local.config as config_module

    home_before = config_module.CONFIG_DIR
    path_before = config_module.CONFIG_PATH
    env_before = os.environ.get("MNEMOSEED_LOCAL_HOME")
    cwd_before = os.getcwd()
    result = run_product_fake(tmp_path, split="dev", arm="r2-default").result
    assert result["status"] == "complete"
    assert config_module.CONFIG_DIR == home_before
    assert config_module.CONFIG_PATH == path_before
    assert os.environ.get("MNEMOSEED_LOCAL_HOME") == env_before
    assert os.getcwd() == cwd_before


def test_r2_restores_are_two_independent_copies_of_the_ingest_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    real_restore = product_arm.restore_work_home
    marker = "restore-marker.txt"

    def spy(snapshot_copy: Path, temp_root: Path, *, index: int) -> Path:
        target = real_restore(snapshot_copy, temp_root, index=index)
        calls.append({"source": snapshot_copy, "temp_root": temp_root, "index": index, "target": target})
        if index == 1:
            (target / marker).write_text("first", encoding="utf-8")
        else:
            assert not (target / marker).exists()
        return target

    monkeypatch.setattr(product_arm, "restore_work_home", spy)
    result = run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a").result
    assert result["status"] == "complete"
    assert [call["index"] for call in calls] == [1, 2]
    sources = {call["source"] for call in calls}
    assert len(sources) == 1
    snapshot = sources.pop()
    assert snapshot.name == "home"
    assert snapshot.parent.name == "work"
    assert [call["target"].name for call in calls] == ["replay-1", "replay-2"]
    assert len({call["target"] for call in calls}) == 2
    assert all(call["target"] != snapshot for call in calls)
    assert all(call["target"].parent == calls[0]["temp_root"] for call in calls)
    assert (
        result["determinism_restores"][0]["state_digest"] != result["determinism_restores"][1]["state_digest"]
    )


def test_r2_neutral_surface_guard_fires_on_state_writing_recall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open_app = product_arm._open_app

    @contextmanager
    def writing_open_app(home: Path, *, neutral: bool) -> Iterator[tuple[Any, Any]]:
        with real_open_app(home, neutral=neutral) as (app, client):
            if not neutral:
                yield app, client
                return

            class WritingClient:
                def post(self, path: str, json: Any = None) -> Any:
                    (Path(home) / "recall-stray.txt").write_text("stray", encoding="utf-8")
                    return client.post(path, json=json)

            yield app, WritingClient()

    monkeypatch.setattr(product_arm, "_open_app", writing_open_app)
    with pytest.raises(BenchmarkError, match="neutral recall mutated the restored home"):
        run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a")
    result_lines = [
        line for line in read_jsonl(tmp_path / "out.jsonl") if line.get("schema") == schema.RESULT_SCHEMA
    ]
    assert len(result_lines) == 1
    assert result_lines[0]["status"] == "partial"
    assert result_lines[0]["non_claimable"] is True


def test_r2_recall_refuses_non_neutral_surface(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_open_app = product_arm._open_app

    @contextmanager
    def non_neutral_open_app(home: Path, *, neutral: bool) -> Iterator[tuple[Any, Any]]:
        with real_open_app(home, neutral=neutral) as (app, client):
            if neutral:
                app.state.neutral = False
            yield app, client

    monkeypatch.setattr(product_arm, "_open_app", non_neutral_open_app)
    with pytest.raises(BenchmarkError, match="neutral surface"):
        run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a")


def test_r2_fallback_matches_are_reported_per_item_and_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(product_arm, "provenance_session_id", lambda app, chunk_id: None)
    result = run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a").result
    schema.validate_result(result)
    items = {item["qid"]: item for item in result["items"]}
    assert items["cc06de0d"]["served_ids"] == ["s1"]
    assert items["cc06de0d"]["fallback_matches"] == 1
    assert items["f9e8c073"]["served_ids"] == ["g1", "g3", "g2"]
    assert items["f9e8c073"]["fallback_matches"] == 3
    assert result["aggregates"]["overall"]["fallback_matches"] == 4
    per_type = result["aggregates"]["per_type"]
    assert per_type["single-session-user"]["fallback_matches"] == 1
    assert per_type["multi-session"]["fallback_matches"] == 3


def test_r2_digest_mismatch_partial_failure_preserves_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_recall_pass = product_arm._recall_pass

    def perturbed_recall_pass(**kwargs: Any) -> product_arm._RestorePass:
        result = real_recall_pass(**kwargs)
        if kwargs["restore_index"] != 2:
            return result
        altered: list[dict[str, Any]] = []
        for item in result.items:
            changed = dict(item)
            changed["served_ids"] = list(reversed(list(changed["served_ids"])))
            changed["returned_count"] = len(changed["served_ids"])
            changed["hit_rank"] = None
            altered.append(changed)
        return product_arm._RestorePass(
            restore=result.restore, items=tuple(altered), state_digest=result.state_digest
        )

    monkeypatch.setattr(product_arm, "_recall_pass", perturbed_recall_pass)
    with pytest.raises(BenchmarkError, match="restore digest mismatch"):
        run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a")
    result_lines = [
        line for line in read_jsonl(tmp_path / "out.jsonl") if line.get("schema") == schema.RESULT_SCHEMA
    ]
    assert len(result_lines) == 1
    partial = result_lines[0]
    schema.validate_result(partial)
    assert partial["status"] == "partial"
    assert partial["non_claimable"] is True
    restores = partial["determinism_restores"]
    assert isinstance(restores, list) and len(restores) == 1
    assert restores[0]["restore"] == 1
    assert restores[0]["digest"] == partial["determinism_digest"]


def test_r2_pin_home_invalid_run_is_wrapped_as_isolation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemoseed_local.eval.benchmarks import isolation as bench_isolation
    from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise InvalidRun("pinned home refused")

    monkeypatch.setattr(bench_isolation, "pin_home_in_config", refuse)
    with pytest.raises(IsolationError, match="pinned home refused"):
        run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a")
    assert not (tmp_path / "out.jsonl").exists()


def test_r2_cli_wires_arms_dataset_verification_and_summary(tmp_path: Path) -> None:
    base = tmp_path / "cli"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=r2_entries(), split=r2_split())
    out = base / "r2.jsonl"
    override = product_embed_override(r2_vectors())
    code = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "retrieval",
            "--arm",
            "r2-default",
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
        embed_override=override,
    )
    assert code == 0
    result = read_jsonl(out)[-1]
    schema.validate_result(result)
    assert result["arm"] == "r2-default"
    assert result["code_revision"] == "rev-cli"
    assert result["status"] == "complete"

    matched_out = base / "matched.jsonl"
    matched_code = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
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
        embed_override=product_embed_override(r2_vectors()),
    )
    assert matched_code == 0
    matched = read_jsonl(matched_out)[-1]
    schema.validate_result(matched)
    assert matched["arm"] == "r2-matched-k"
    assert matched["retrieval_params"]["top_k"] == 10
    assert matched["retrieval_params"]["budget"] == product_arm.MATCHED_K_BUDGET

    assert cli.main(["summarize", "--results", str(out)]) == 0

    tampered = base / "tampered.json"
    tampered.write_bytes(b"changed")
    bad_out = base / "bad.jsonl"
    assert (
        cli.main(
            [
                "run",
                "--arm",
                "r2-default",
                "--dataset-path",
                str(tampered),
                "--manifest",
                str(fixture.manifest_path),
                "--out",
                str(bad_out),
                "--temp-root",
                str(base / "temp-bad"),
                "--model-cache",
                str(model_cache),
            ],
            embed_override=product_embed_override(r2_vectors()),
        )
        == 1
    )
    assert not bad_out.exists()

    bad_k = cli.main(
        [
            "run",
            "--arm",
            "r2-matched-k",
            "--matched-k",
            "8",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--out",
            str(base / "bad-k.jsonl"),
            "--temp-root",
            str(base / "temp-bad-k"),
            "--model-cache",
            str(model_cache),
        ],
        embed_override=product_embed_override(r2_vectors()),
    )
    assert bad_k == 1
    assert not (base / "bad-k.jsonl").exists()

    cache_rejected = cli.main(
        [
            "run",
            "--arm",
            "r2-default",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--out",
            str(base / "bad-cache.jsonl"),
            "--temp-root",
            str(base / "temp-bad-cache"),
            "--model-cache",
            str(model_cache),
            "--cache-dir",
            str(base / "cache"),
        ],
        embed_override=product_embed_override(r2_vectors()),
    )
    assert cache_rejected == 1
    assert not (base / "bad-cache.jsonl").exists()


def test_r2_cost_row_is_measured_with_product_ingest_detail() -> None:
    from mnemoseed_local.eval.benchmarks import cost

    rows = cost.build_cost_rows(
        cold_cache_build_ms=0.0,
        cold_cache_misses=0,
        warm_r1_ms=0.0,
        warm_items=0,
        r2_ingest_ms=12.5,
        r2_ingest_detail="8 events, 7 chunks; product ingest",
    )
    assert rows[0]["status"] == "skipped"
    assert rows[1]["status"] == "skipped"
    assert rows[2] == {
        "phase": "r2_ingest_seeded_model_uncached_embeddings",
        "status": "measured",
        "elapsed_ms": 12.5,
        "detail": "8 events, 7 chunks; product ingest",
    }


def test_r2_schema_rejects_corrupt_restores_and_counts(tmp_path: Path) -> None:
    result = run_product_fake(tmp_path, split="dev", arm="r2-default", code_revision="rev-a").result
    import copy

    mutations: list[Any] = [
        lambda doc: doc["determinism_restores"][0].__setitem__("digest", "short"),
        lambda doc: doc["determinism_restores"][0].__setitem__("digest", "c" * 64),
        lambda doc: doc["determinism_restores"][0].__setitem__("restore", 0),
        lambda doc: doc["determinism_restores"][0].__setitem__("restore", 3),
        lambda doc: doc["determinism_restores"][0].pop("state_digest"),
        lambda doc: doc["determinism_restores"].append(dict(doc["determinism_restores"][0])),
        lambda doc: doc.__setitem__("determinism_restores", doc["determinism_restores"][:1]),
        lambda doc: doc.__setitem__("determinism_restores", None),
        lambda doc: doc["items"][0].__setitem__("tokens_used", -1),
        lambda doc: doc["items"][0].__setitem__("floor_dropped", -1),
        lambda doc: doc["items"][0].__setitem__("returned_count", 99),
        lambda doc: doc["aggregates"]["overall"].__setitem__("returned_count_mean", -1.0),
        lambda doc: doc["aggregates"]["overall"].__setitem__("tokens_used", -5),
        lambda doc: doc["determinism_restores"].__setitem__(0, "not-an-object"),
        lambda doc: doc["items"][0].__setitem__("fallback_matches", -1),
        lambda doc: doc["items"][0].pop("fallback_matches"),
        lambda doc: doc["aggregates"]["overall"].__setitem__("fallback_matches", -1),
        lambda doc: doc["cost_model"][2].__setitem__("elapsed_ms", None),
    ]
    for mutate in mutations:
        broken = copy.deepcopy(result)
        mutate(broken)
        with pytest.raises(ResultSchemaError):
            schema.validate_result(broken)

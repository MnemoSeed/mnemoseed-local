from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from bench_support import (
    FakeEmbedder,
    e2e_entries,
    e2e_split,
    e2e_vectors,
    make_entry,
    make_provider,
    read_jsonl,
    run_fake,
    write_manifest,
    write_model_cache,
)

from mnemoseed_local.eval.benchmarks import cli, report, runner, schema
from mnemoseed_local.eval.benchmarks.errors import (
    BenchmarkError,
    DatasetError,
    DatasetVerificationError,
    IsolationError,
    ModelCacheError,
)


def test_fake_dataset_end_to_end_deterministic_metrics(tmp_path: Path) -> None:
    run = run_fake(tmp_path, split="dev")
    result = run.result
    assert result["n"] == 2
    assert result["split"] == "dev"
    assert result["status"] == "complete"
    assert result["non_claimable"] is False
    assert result["limit"] is None
    assert result["dataset_sha256"] == run.fixture.entry["sha256"]
    assert result["dataset_revision"] == "rev-test"
    assert result["license"] == "MIT"
    assert result["split_sha256"] == run.fixture.entry["split_sha256"]
    assert result["code_revision"]
    assert result["harness_version"] == schema.HARNESS_VERSION
    assert result["retrieval_params"]["granularity"] == "session"
    assert result["retrieval_params"]["candidate_depth"] == 50
    assert result["retrieval_params"]["top_k"] == [5, 10]
    assert result["retrieval_params"]["similarity"] == "cosine_exact"
    assert result["reference_protocol"] == "mempalace-raw-session@81c20ee"
    assert result["reference_embedder"] == "chroma-default/all-MiniLM-L6-v2"
    assert result["embedding_identity"]["driver"] == "fake_embedder"
    assert result["embedding_identity"]["max_length"] == 64
    assert result["cache_stats"]["misses"] >= 2
    assert result["determinism_restores"] is None
    assert [row["phase"] for row in result["cost_model"]] == [
        "cold_cache_build",
        "warm_r1",
        "r2_ingest_seeded_model_uncached_embeddings",
    ]
    assert result["cost_model"][2]["status"] == "not_measured"
    assert result["cost_model"][2]["elapsed_ms"] is None

    items = {item["qid"]: item for item in result["items"]}
    assert list(items) == ["cc06de0d", "f9e8c073"]
    alpha = items["cc06de0d"]
    assert alpha["served_ids"] == ["s1", "s2"]
    assert alpha["hit_rank"] == 1
    assert alpha["question_type"] == "single-session-user"
    assert alpha["corpus_size"] == 2
    assert alpha["dropped_sessions"] == 1
    assert alpha["metrics"] == {
        "session_recall_any@5": 1.0,
        "session_recall_any@10": 1.0,
        "binary_ndcg@10": 1.0,
    }
    gamma = items["f9e8c073"]
    assert gamma["served_ids"] == ["g1", "g2", "g3", "g4", "g5"]
    assert gamma["hit_rank"] == 3
    assert gamma["metrics"]["session_recall_any@5"] == 1.0
    assert gamma["metrics"]["binary_ndcg@10"] == pytest.approx(0.5)

    overall = result["aggregates"]["overall"]
    assert overall["n"] == 2
    assert overall["session_recall_any@5"] == 1.0
    assert overall["session_recall_any@10"] == 1.0
    assert overall["binary_ndcg@10"] == pytest.approx(0.75)
    assert overall["empty_response_rate"] == 0.0
    assert overall["floor_dropped"] == 0
    per_type = result["aggregates"]["per_type"]
    assert set(per_type) == {"single-session-user", "multi-session"}
    assert per_type["single-session-user"]["n"] == 1
    assert per_type["multi-session"]["n"] == 1
    assert result["aggregates"]["per_category"] == {}
    schema.validate_result(result)
    assert schema.serialize_result(result) in run.out.read_text(encoding="utf-8")

    written = read_jsonl(run.out)
    result_lines = [line for line in written if line.get("schema") == schema.RESULT_SCHEMA]
    assert result_lines[-1] == result
    assert all(line.get("record") == "item" for line in written if "schema" not in line)


def test_full_split_reports_abs_question_and_aggregates(tmp_path: Path) -> None:
    result = run_fake(tmp_path, split="full").result
    assert result["n"] == 4
    items = {item["qid"]: item for item in result["items"]}
    assert "6456829e_abs" in items
    assert items["6456829e_abs"]["hit_rank"] == 1
    delta = items["b320f3f8"]
    assert delta["hit_rank"] == 6
    assert delta["metrics"]["session_recall_any@5"] == 0.0
    assert delta["metrics"]["session_recall_any@10"] == 1.0
    assert delta["metrics"]["binary_ndcg@10"] == pytest.approx(1.0 / math.log2(7))
    overall = result["aggregates"]["overall"]
    assert overall["n"] == 4
    assert overall["session_recall_any@5"] == pytest.approx(3 / 4)
    assert overall["session_recall_any@10"] == 1.0
    expected_ndcg = (1.0 + 0.5 + 1.0 / math.log2(7) + 1.0) / 4
    assert overall["binary_ndcg@10"] == pytest.approx(expected_ndcg)
    per_type = result["aggregates"]["per_type"]
    assert per_type["temporal-reasoning"]["n"] == 1
    assert per_type["single-session-preference"]["n"] == 1


def test_clean_held_out_excludes_contaminated_questions(tmp_path: Path) -> None:
    entries = [
        make_entry("d6233ab6", "where is alpha", [("s1", [("user", "alpha is here")])], ["s1"]),
        make_entry("gpt4_15e38248", "where is gamma", [("g1", [("user", "gamma answer")])], ["g1"]),
    ]
    split_doc = {
        "dev": ["cc06de0d"],
        "held_out": ["d6233ab6", "gpt4_15e38248"],
        "seed": 42,
        "dev_size": 1,
    }
    vectors = {
        "where is alpha": [1.0, 0.0, 0.0],
        "alpha is here": [1.0, 0.0, 0.0],
        "where is gamma": [1.0, 0.0, 0.0],
        "gamma answer": [1.0, 0.0, 0.0],
    }
    clean = run_fake(
        tmp_path / "clean",
        entries=entries,
        vectors=vectors,
        split_doc=split_doc,
        split="clean-held-out",
    ).result
    assert clean["n"] == 1
    assert [item["qid"] for item in clean["items"]] == ["gpt4_15e38248"]
    assert clean["split"] == "clean-held-out"
    held = run_fake(
        tmp_path / "held",
        entries=entries,
        vectors=vectors,
        split_doc=split_doc,
        split="held-out",
    ).result
    assert [item["qid"] for item in held["items"]] == ["d6233ab6", "gpt4_15e38248"]


def test_limit_records_n_sample_digest_and_non_claimable(tmp_path: Path) -> None:
    first = run_fake(tmp_path / "one", split="full", limit=2).result
    assert first["limit"] == 2
    assert first["n"] == 2
    assert first["non_claimable"] is True
    assert len(first["sample_digest"]) == 64
    assert [item["qid"] for item in first["items"]] == ["cc06de0d", "f9e8c073"]

    second = run_fake(tmp_path / "two", split="full", limit=2, cache_dir=tmp_path / "two" / "cache").result
    assert second["sample_digest"] == first["sample_digest"]
    assert second["determinism_digest"] == first["determinism_digest"]
    assert second["run_id"] != first["run_id"]
    assert second["timestamp"] != first["timestamp"]

    other = run_fake(tmp_path / "three", split="full", limit=3).result
    assert other["sample_digest"] != first["sample_digest"]


def test_double_run_produces_equal_determinism_digest(tmp_path: Path) -> None:
    first = run_fake(tmp_path / "a", split="full").result
    second = run_fake(tmp_path / "b", split="full").result
    assert first["determinism_digest"] == second["determinism_digest"]
    assert first["aggregates"] == second["aggregates"]
    assert first["config_digest"] == second["config_digest"]
    assert first["run_id"] != second["run_id"]


def test_resume_is_append_only_and_completes_identical_digest(tmp_path: Path) -> None:
    base = tmp_path / "suite"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=e2e_entries(), split=e2e_split())
    out = base / "out.jsonl"
    cache_dir = base / "cache"
    temp_root = base / "temp"
    failing = FakeEmbedder(e2e_vectors(), strict_vectors=True, fail_on="gamma answer")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=temp_root,
        model_cache_dir=model_cache,
        cache_dir=cache_dir,
        split="dev",
    )
    with pytest.raises(BenchmarkError, match="incomplete"):
        runner.run_retrieval(request, embedder_provider=make_provider(failing))
    partial_lines = read_jsonl(out)
    result_lines = [line for line in partial_lines if line.get("schema") == schema.RESULT_SCHEMA]
    assert len(result_lines) == 1
    partial = result_lines[0]
    schema.validate_result(partial)
    assert partial["status"] == "partial"
    assert partial["n"] == 1
    assert [item["qid"] for item in partial["items"]] == ["cc06de0d"]
    assert partial["non_claimable"] is True
    prefix = out.read_text(encoding="utf-8")

    working = FakeEmbedder(e2e_vectors(), strict_vectors=True)
    resumed_request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=temp_root,
        model_cache_dir=model_cache,
        cache_dir=cache_dir,
        split="dev",
        resume=True,
    )
    resumed = runner.run_retrieval(resumed_request, embedder_provider=make_provider(working))
    assert out.read_text(encoding="utf-8").startswith(prefix)
    assert resumed["status"] == "complete"
    assert resumed["n"] == 2
    assert [item["qid"] for item in resumed["items"]] == ["cc06de0d", "f9e8c073"]
    assert "alpha is here" not in working.texts_seen()
    assert "gamma answer" in working.texts_seen()

    fresh = run_fake(base / "fresh", split="dev").result
    assert resumed["determinism_digest"] == fresh["determinism_digest"]
    assert resumed["aggregates"] == fresh["aggregates"]
    schema.validate_result(resumed)
    assert read_jsonl(out)[-1] == resumed


def test_resume_refuses_config_mismatch_and_existing_output_without_resume(tmp_path: Path) -> None:
    run = run_fake(tmp_path, split="dev")
    existing = run.out.read_text(encoding="utf-8")
    with pytest.raises(BenchmarkError, match="resume"):
        run_fake(
            tmp_path,
            split="dev",
            out_path=run.out,
            cache_dir=tmp_path / "cache-2",
            temp_root=tmp_path / "temp-2",
        )
    assert run.out.read_text(encoding="utf-8") == existing

    other_split = tmp_path / "other"
    other_entries = [
        make_entry("cc06de0d", "where is alpha", [("s1", [("user", "alpha is here")])], ["s1"]),
        make_entry(
            "gpt4_15e38248",
            "where is delta",
            [("d1", [("user", "delta answer")])],
            ["d1"],
            question_type="temporal-reasoning",
        ),
    ]
    other_vectors = {
        "where is alpha": [1.0, 0.0, 0.0],
        "alpha is here": [1.0, 0.0, 0.0],
        "where is delta": [1.0, 0.0],
        "delta answer": [1.0, 0.0],
    }
    with pytest.raises(BenchmarkError, match="config"):
        run_fake(
            other_split,
            entries=other_entries,
            vectors=other_vectors,
            split_doc={
                "dev": ["cc06de0d"],
                "held_out": ["gpt4_15e38248"],
                "seed": 42,
                "dev_size": 1,
            },
            split="held-out",
            out_path=run.out,
            resume=True,
            cache_dir=tmp_path / "cache-3",
            temp_root=tmp_path / "temp-3",
            model_cache_dir=run.model_cache,
        )
    assert run.out.read_text(encoding="utf-8") == existing


def test_unsupported_benchmark_mode_and_arm_are_refused(tmp_path: Path) -> None:
    with pytest.raises(BenchmarkError):
        run_fake(tmp_path / "a", split="dev", benchmark="locomo")
    with pytest.raises(BenchmarkError):
        run_fake(tmp_path / "b", split="dev", mode="qa")
    with pytest.raises(BenchmarkError):
        run_fake(tmp_path / "c", split="dev", arm="r2-default")


def test_missing_model_cache_fails_closed_before_provider(tmp_path: Path) -> None:
    called: list[Any] = []

    def _provider(home: Any) -> Any:
        called.append(home)
        raise AssertionError("provider must not run without seeded models")

    with pytest.raises(ModelCacheError):
        run_fake(
            tmp_path,
            split="dev",
            model_cache_dir=tmp_path / "absent-model-cache",
            embedder_provider=_provider,
        )
    assert called == []


def test_live_home_is_never_written_by_a_run(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir()
    (live / "sentinel.txt").write_text("live", encoding="utf-8")
    before = sorted(
        (path.relative_to(live).as_posix(), path.read_bytes()) for path in live.rglob("*") if path.is_file()
    )
    result = run_fake(tmp_path / "run", split="dev", live_home=live).result
    assert result["status"] == "complete"
    after = sorted(
        (path.relative_to(live).as_posix(), path.read_bytes()) for path in live.rglob("*") if path.is_file()
    )
    assert after == before


def test_cli_run_verify_summarize_with_injected_embedder(tmp_path: Path) -> None:
    base = tmp_path / "cli"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=e2e_entries(), split=e2e_split())
    out = base / "result.jsonl"
    embedder = FakeEmbedder(e2e_vectors(), strict_vectors=True)
    code = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "retrieval",
            "--arm",
            "r1",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--split",
            "dev",
            "--limit",
            "2",
            "--out",
            str(out),
            "--temp-root",
            str(base / "temp"),
            "--model-cache",
            str(model_cache),
            "--cache-dir",
            str(base / "cache"),
            "--code-revision",
            "rev-cli",
        ],
        embedder_provider=make_provider(embedder),
    )
    assert code == 0
    written = read_jsonl(out)
    result = written[-1]
    schema.validate_result(result)
    assert result["non_claimable"] is True
    assert result["n"] == 2
    assert result["code_revision"] == "rev-cli"

    verify_code = cli.main(
        [
            "verify-dataset",
            "--manifest",
            str(fixture.manifest_path),
            "--dataset",
            "longmemeval",
            "--dataset-path",
            str(fixture.dataset_path),
        ]
    )
    assert verify_code == 0

    code = cli.main(["summarize", "--results", str(out)])
    assert code == 0

    tampered = base / "tampered.json"
    tampered.write_bytes(b"changed")
    bad_code = cli.main(
        [
            "verify-dataset",
            "--manifest",
            str(fixture.manifest_path),
            "--dataset-path",
            str(tampered),
        ]
    )
    assert bad_code == 1

    unpinned_code = cli.main(["verify-dataset", "--dataset", "longmemeval"])
    assert unpinned_code == 1

    bad_summary = cli.main(["summarize", "--results", str(base / "missing.jsonl")])
    assert bad_summary == 1

    qa_code = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "qa",
            "--arm",
            "r1",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--out",
            str(base / "qa.jsonl"),
        ]
    )
    assert qa_code == 1


def test_run_rejects_tampered_dataset_bytes_and_writes_nothing(tmp_path: Path) -> None:
    base = tmp_path / "tamper"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=e2e_entries(), split=e2e_split())
    out = base / "out.jsonl"
    original = fixture.dataset_path.read_bytes()
    tampered = original.replace(b"single-session-user", b"single-session-USER", 1)
    assert tampered != original and len(tampered) == len(original)
    fixture.dataset_path.write_bytes(tampered)
    assert len(fixture.dataset_path.read_bytes()) == len(original)
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        cache_dir=base / "cache",
        split="dev",
        code_revision="rev-a",
    )
    embedder = FakeEmbedder(e2e_vectors(), strict_vectors=True)
    with pytest.raises(DatasetVerificationError, match="sha256"):
        runner.run_retrieval(request, embedder_provider=make_provider(embedder))
    assert not out.exists()
    assert embedder.calls == []


def test_run_rejects_output_inside_live_home_and_writes_nothing(tmp_path: Path) -> None:
    base = tmp_path / "live-out"
    live = base / "live"
    live.mkdir(parents=True)
    (live / "sentinel.txt").write_text("live", encoding="utf-8")
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=e2e_entries(), split=e2e_split())
    out = live / "out.jsonl"
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        cache_dir=base / "cache",
        split="dev",
        live_home=live,
        code_revision="rev-a",
    )
    with pytest.raises(IsolationError):
        runner.run_retrieval(
            request, embedder_provider=make_provider(FakeEmbedder(e2e_vectors(), strict_vectors=True))
        )
    assert not out.exists()
    assert sorted(path.name for path in live.iterdir()) == ["sentinel.txt"]


@pytest.mark.parametrize("target", ["dataset", "manifest"])
def test_run_rejects_output_aliasing_dataset_or_manifest(tmp_path: Path, target: str) -> None:
    base = tmp_path / f"alias-{target}"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=e2e_entries(), split=e2e_split())
    out = fixture.dataset_path if target == "dataset" else fixture.manifest_path
    before = out.read_bytes()
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        cache_dir=base / "cache",
        split="dev",
        code_revision="rev-a",
    )
    with pytest.raises(IsolationError):
        runner.run_retrieval(
            request, embedder_provider=make_provider(FakeEmbedder(e2e_vectors(), strict_vectors=True))
        )
    assert out.read_bytes() == before


def test_run_rejects_split_referencing_absent_dataset_id(tmp_path: Path) -> None:
    entries = [make_entry("cc06de0d", "where is alpha", [("s1", [("user", "alpha is here")])], ["s1"])]
    vectors = {"where is alpha": [1.0, 0.0, 0.0], "alpha is here": [1.0, 0.0, 0.0]}
    split_doc = {
        "dev": ["cc06de0d", "f9e8c073"],
        "held_out": ["gpt4_15e38248"],
        "seed": 42,
        "dev_size": 2,
    }
    with pytest.raises(DatasetError, match="absent"):
        run_fake(
            tmp_path / "missing-split-id",
            entries=entries,
            vectors=vectors,
            split_doc=split_doc,
            split="dev",
        )


def test_resume_rejects_item_only_journal_with_other_config(tmp_path: Path) -> None:
    base = tmp_path / "item-only"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=e2e_entries(), split=e2e_split())
    out = base / "out.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    item_line = '{"record":"item","config_digest":"' + "0" * 64 + '","item":{"qid":"cc06de0d"}}\n'
    out.write_text(item_line, encoding="utf-8")
    before = out.read_text(encoding="utf-8")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        cache_dir=base / "cache",
        split="dev",
        resume=True,
        code_revision="rev-a",
    )
    with pytest.raises(BenchmarkError, match="config"):
        runner.run_retrieval(
            request, embedder_provider=make_provider(FakeEmbedder(e2e_vectors(), strict_vectors=True))
        )
    assert out.read_text(encoding="utf-8") == before


def test_resume_rejects_code_revision_change_but_same_revision_completes(tmp_path: Path) -> None:
    base = tmp_path / "probe-a"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=e2e_entries(), split=e2e_split())
    out = base / "out.jsonl"
    cache_dir = base / "cache"
    temp_root = base / "temp"
    failing = FakeEmbedder(e2e_vectors(), strict_vectors=True, fail_on="gamma answer")
    partial_request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=temp_root,
        model_cache_dir=model_cache,
        cache_dir=cache_dir,
        split="dev",
        code_revision="rev-a",
    )
    with pytest.raises(BenchmarkError, match="incomplete"):
        runner.run_retrieval(partial_request, embedder_provider=make_provider(failing))
    before = out.read_text(encoding="utf-8")
    partial_result = read_jsonl(out)[-1]
    assert partial_result["code_revision"] == "rev-a"
    assert partial_result["status"] == "partial"

    bumped_request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=temp_root,
        model_cache_dir=model_cache,
        cache_dir=cache_dir,
        split="dev",
        resume=True,
        code_revision="rev-b",
    )
    with pytest.raises(BenchmarkError, match="config"):
        runner.run_retrieval(
            bumped_request,
            embedder_provider=make_provider(FakeEmbedder(e2e_vectors(), strict_vectors=True)),
        )
    assert out.read_text(encoding="utf-8") == before

    resumed = runner.run_retrieval(
        partial_request.__class__(
            dataset_path=fixture.dataset_path,
            out_path=out,
            manifest_path=fixture.manifest_path,
            temp_root=temp_root,
            model_cache_dir=model_cache,
            cache_dir=cache_dir,
            split="dev",
            resume=True,
            code_revision="rev-a",
        ),
        embedder_provider=make_provider(FakeEmbedder(e2e_vectors(), strict_vectors=True)),
    )
    assert resumed["status"] == "complete"
    assert resumed["code_revision"] == "rev-a"
    assert resumed["n"] == 2
    assert read_jsonl(out)[-1] == resumed


def test_summarize_results_passes_through_reference_fields(tmp_path: Path) -> None:
    run = run_fake(tmp_path, split="dev")
    summary = report.summarize_results(run.out)
    assert summary["reference_protocol"] == run.result["reference_protocol"]
    assert summary["reference_embedder"] == run.result["reference_embedder"]
    assert summary["reference_protocol"] == "mempalace-raw-session@81c20ee"
    assert summary["reference_embedder"] == "chroma-default/all-MiniLM-L6-v2"
    assert summary["config_digest"] == run.result["config_digest"]
    assert summary["determinism_digest"] == run.result["determinism_digest"]


@pytest.mark.parametrize("bad_code_revision", ["", "   ", "\t\n"])
def test_run_rejects_blank_code_revision_before_creating_output(
    tmp_path: Path, bad_code_revision: str
) -> None:
    base = tmp_path / "blank-revision"
    out = base / "out.jsonl"
    with pytest.raises(BenchmarkError, match="code_revision"):
        run_fake(base, split="dev", out_path=out, code_revision=bad_code_revision)
    assert not out.exists()


def test_cli_rejects_empty_code_revision_before_creating_output(tmp_path: Path) -> None:
    base = tmp_path / "cli-blank"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(base / "workspace", entries=e2e_entries(), split=e2e_split())
    out = base / "out.jsonl"
    code = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "retrieval",
            "--arm",
            "r1",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--split",
            "dev",
            "--out",
            str(out),
            "--temp-root",
            str(base / "temp"),
            "--model-cache",
            str(model_cache),
            "--cache-dir",
            str(base / "cache"),
            "--code-revision",
            "",
        ],
        embedder_provider=make_provider(FakeEmbedder(e2e_vectors(), strict_vectors=True)),
    )
    assert code == 1
    assert not out.exists()

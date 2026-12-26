from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from bench_support import (
    FakeEmbedder,
    locomo_r1_sample,
    locomo_r1_split,
    locomo_r1_vectors,
    make_locomo_qa,
    make_locomo_sample,
    make_provider,
    read_jsonl,
    run_locomo_r1_fake,
    write_manifest,
    write_model_cache,
)

from mnemoseed_local.eval.benchmarks import cli, datasets, locomo, metrics, schema
from mnemoseed_local.eval.benchmarks.errors import (
    BenchmarkError,
    DatasetError,
    DatasetRefused,
    DatasetVerificationError,
    ResultSchemaError,
)


def test_evidence_fraction_scores_partial_credit_dedupes_and_empty_is_one() -> None:
    assert metrics.evidence_metric_name(10) == "evidence_fraction@10"
    assert metrics.evidence_fraction(["a", "b", "c"], ["a"]) == 1.0
    assert metrics.evidence_fraction(["a", "b", "c"], ["a", "z"]) == 0.5
    assert metrics.evidence_fraction(["a", "b", "c"], ["a", "a", "z"]) == 0.5
    assert metrics.evidence_fraction(["a", "b", "c"], ["z", "y"]) == 0.0
    assert metrics.evidence_fraction(["a", "b", "c"], []) == 1.0
    assert metrics.evidence_fraction([], []) == 1.0
    assert metrics.evidence_fraction([], ["a"]) == 0.0
    assert metrics.evidence_fraction(["noise::unmapped::1"], ["a"]) == 0.0


def test_reference_evidence_grammar_keeps_compound_atom_and_first_session() -> None:
    assert locomo.evidence_dialog_ids(["D8:6; D9:17", "D2:1"]) == frozenset({"D8:6; D9:17", "D2:1"})
    assert locomo.evidence_session_ids(["D8:6; D9:17", "D2:1", "D2:3", "bogus"]) == frozenset(
        {"session_8", "session_2"}
    )
    assert locomo.evidence_session_ids([]) == frozenset()
    assert locomo.evidence_dialog_ids([]) == frozenset()
    question = locomo.parse_samples([locomo_r1_sample()])[0].questions[3]
    assert locomo.evidence_for_granularity(question.evidence, "session") == frozenset({"session_1"})
    assert locomo.evidence_for_granularity(question.evidence, "dialog") == frozenset({"D1:1; D2:1"})
    with pytest.raises(DatasetError):
        locomo.evidence_for_granularity(question.evidence, "rooms")


def test_parse_locomo_timestamp_handles_reference_and_iso_forms() -> None:
    epoch = locomo.parse_locomo_timestamp("1:56 pm on 8 May, 2023")
    assert epoch == 1683554160.0
    assert locomo.parse_locomo_timestamp("12:00 am on 1 January, 2024") == 1704067200.0
    assert locomo.parse_locomo_timestamp("2023-05-08T13:56:00Z") == 1683554160.0
    assert locomo.parse_locomo_timestamp("not a date") is None
    assert locomo.parse_locomo_timestamp("") is None
    assert locomo.parse_locomo_timestamp(None) is None


def test_parse_samples_validates_locomo_shape() -> None:
    samples = locomo.parse_samples([locomo_r1_sample()])
    assert len(samples) == 1
    sample = samples[0]
    assert sample.sample_id == "conv-t1"
    assert sample.speaker_a == "Alice"
    assert [session.session_id for session in sample.sessions] == ["session_1", "session_2", "session_3"]
    assert [dialogue.dia_id for dialogue in sample.sessions[0].dialogs] == ["D1:1", "D1:2"]
    assert [question.qid for question in sample.questions] == [
        "conv-t1:q0",
        "conv-t1:q1",
        "conv-t1:q2",
        "conv-t1:q3",
    ]
    assert [question.category for question in sample.questions] == [1, 4, 3, 2]
    assert sample.questions[2].evidence == ()
    assert sample.questions[3].evidence == ("D1:1; D2:1",)
    assert sample.sessions[0].date_epoch == 1683554160.0

    base = locomo_r1_sample()
    bad_cases: list[Any] = []
    for mutate in (
        lambda doc: doc[0].__setitem__("sample_id", ""),
        lambda doc: doc[0]["qa"][0].__setitem__("category", 6),
        lambda doc: doc[0]["qa"][0].__setitem__("category", "x"),
        lambda doc: doc[0]["qa"][0].pop("question"),
        lambda doc: doc[0]["qa"][0].__setitem__("evidence", "D1:1"),
        lambda doc: doc[0]["qa"][0].__setitem__("evidence", [""]),
        lambda doc: doc[0]["conversation"]["session_1"][0].pop("dia_id"),
        lambda doc: doc[0]["conversation"]["session_1"][0].__setitem__("speaker", ""),
        lambda doc: doc[0]["conversation"].__setitem__("session_2", []),
        lambda doc: doc[0]["conversation"]["session_1"][1].__setitem__("dia_id", "D1:1"),
        lambda doc: doc[0].__setitem__("conversation", {}),
        lambda doc: doc.__setitem__(0, "not-an-object"),
    ):
        broken = copy.deepcopy([base])
        mutate(broken)
        bad_cases.append(broken)
    for broken in bad_cases:
        with pytest.raises(DatasetError):
            locomo.parse_samples(broken)
    duplicate = copy.deepcopy([base])
    duplicate.append(copy.deepcopy(base))
    with pytest.raises(DatasetError, match="duplicate"):
        locomo.parse_samples(duplicate)
    with pytest.raises(DatasetError):
        locomo.parse_samples({})


def test_corpora_match_reference_text_format_and_ids() -> None:
    sample = locomo.parse_samples([locomo_r1_sample()])[0]
    session_docs = locomo.session_corpus(sample)
    assert [doc_id for doc_id, _ in session_docs] == ["session_1", "session_2", "session_3"]
    assert session_docs[0][1] == 'Alice said, "alpha session line"\nBob said, "beta reply"'
    assert session_docs[2][1] == 'Alice said, "epsilon session line"'
    dialog_docs = locomo.dialog_corpus(sample)
    assert [doc_id for doc_id, _ in dialog_docs] == ["D1:1", "D1:2", "D2:1", "D2:2", "D3:1"]
    assert dialog_docs[0][1] == 'Alice said, "alpha session line"'
    assert dialog_docs[1][1] == 'Bob said, "beta reply"'


def test_r1_retrieval_pins_headline_top_k_and_truncates_evidence() -> None:
    sessions = [
        (
            "10:00 am on 9 May, 2023",
            [("Alice", f"D{index + 1}:1", f"doc number {index}")],
        )
        for index in range(12)
    ]
    qa = [
        make_locomo_qa("find the needle", ["D11:1", "D12:1"], category=1),
        make_locomo_qa("nothing there", ["D99:1"], category=2),
    ]
    sample = locomo.parse_samples([make_locomo_sample("conv-many", sessions, qa)])[0]
    vectors: dict[str, list[float]] = {"find the needle": [1.0, 0.0], "nothing there": [1.0, 0.0]}
    for index in range(12):
        vectors[f'Alice said, "doc number {index}"'] = [float(12 - index), 1.0]
    embedder = FakeEmbedder(vectors, strict_vectors=True)

    result = locomo.retrieve_r1(sample, sample.questions[0], embedder)
    assert result.qid == "conv-many:q0"
    assert len(result.served_ids) == 10
    assert result.corpus_size == 12
    assert result.served_ids[0] == "session_1"
    assert result.served_ids[-1] == "session_10"
    assert "session_11" not in result.served_ids
    assert "session_12" not in result.served_ids
    hit_rank, scores = locomo.score_question(
        sample.questions[0], result.served_ids, granularity="session", top_k=locomo.HEADLINE_TOP_K
    )
    assert hit_rank is None
    assert scores == {"evidence_fraction@10": 0.0}

    shallow = locomo.retrieve_r1(sample, sample.questions[0], embedder, top_k=11)
    assert len(shallow.served_ids) == 11
    assert shallow.served_ids[-1] == "session_11"
    hit_rank, scores = locomo.score_question(
        sample.questions[0], shallow.served_ids, granularity="session", top_k=11
    )
    assert hit_rank == 11
    assert scores == {"evidence_fraction@11": 0.5}

    missing = locomo.retrieve_r1(sample, sample.questions[1], embedder)
    hit_rank, scores = locomo.score_question(
        sample.questions[1], missing.served_ids, granularity="session", top_k=locomo.HEADLINE_TOP_K
    )
    assert hit_rank is None
    assert scores == {"evidence_fraction@10": 0.0}
    with pytest.raises(DatasetError):
        locomo.retrieve_r1(sample, sample.questions[0], embedder, granularity="rooms")


def test_r1_session_end_to_end_reports_fraction_categories_caveats_and_schema(tmp_path: Path) -> None:
    run = run_locomo_r1_fake(tmp_path, split="dev", code_revision="rev-l1")
    result = run.result
    schema.validate_result(result)
    assert result["benchmark"] == "locomo"
    assert result["dataset"] == "locomo"
    assert result["mode"] == "retrieval"
    assert result["arm"] == "r1"
    assert result["status"] == "complete"
    assert result["n"] == 4
    assert result["non_claimable"] is False
    assert result["code_revision"] == "rev-l1"
    assert result["reference_protocol"] == "mempalace-raw-locomo@81c20ee"
    assert result["reference_embedder"] == "chroma-default/all-MiniLM-L6-v2"
    assert result["now_basis"] == "not_applicable"
    assert result["determinism_restores"] is None

    params = result["retrieval_params"]
    assert params["granularity"] == "session"
    assert params["top_k"] == 10
    assert params["candidate_depth"] == 10
    assert params["non_headline"] is False
    assert params["similarity"] == "cosine_exact"
    assert params["determinism_double_pass"] is True
    assert params["metric"]["name"] == "evidence_fraction@10"
    assert "R2 flags only r2-matched-k" in params["non_headline_semantics"]
    assert "R2 flags only r2-matched-k" in params["split_caveat"]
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
        "qids": ["conv-t1:q2"],
    }
    assert "no reference dev/held-out split" in params["split_caveat"]

    items = result["items"]
    assert [item["qid"] for item in items] == ["conv-t1:q0", "conv-t1:q1", "conv-t1:q2", "conv-t1:q3"]
    by_qid = {item["qid"]: item for item in items}
    assert by_qid["conv-t1:q0"]["sample_id"] == "conv-t1"
    assert by_qid["conv-t1:q0"]["category"] == 1
    assert by_qid["conv-t1:q0"]["granularity"] == "session"
    assert by_qid["conv-t1:q0"]["evidence_ids"] == ["D1:1"]
    assert by_qid["conv-t1:q0"]["served_ids"] == ["session_1", "session_2", "session_3"]
    assert by_qid["conv-t1:q0"]["hit_rank"] == 1
    assert by_qid["conv-t1:q0"]["metrics"] == {"evidence_fraction@10": 1.0}
    assert by_qid["conv-t1:q0"]["corpus_size"] == 3
    assert by_qid["conv-t1:q0"]["tokens_used"] is None
    assert by_qid["conv-t1:q0"]["floor_dropped"] == 0
    assert by_qid["conv-t1:q0"]["returned_count"] == 3

    assert by_qid["conv-t1:q1"]["evidence_ids"] == ["D2:1", "D9:1"]
    assert by_qid["conv-t1:q1"]["metrics"] == {"evidence_fraction@10": 0.5}
    assert by_qid["conv-t1:q1"]["hit_rank"] == 1
    assert by_qid["conv-t1:q1"]["served_ids"][0] == "session_2"

    assert by_qid["conv-t1:q2"]["evidence_ids"] == []
    assert by_qid["conv-t1:q2"]["hit_rank"] is None
    assert by_qid["conv-t1:q2"]["metrics"] == {"evidence_fraction@10": 1.0}

    assert by_qid["conv-t1:q3"]["evidence_ids"] == ["D1:1; D2:1"]
    assert by_qid["conv-t1:q3"]["served_ids"] == ["session_3", "session_1", "session_2"]
    assert by_qid["conv-t1:q3"]["metrics"] == {"evidence_fraction@10": 1.0}
    assert by_qid["conv-t1:q3"]["hit_rank"] == 2

    aggregates = result["aggregates"]
    overall = aggregates["overall"]
    assert overall["n"] == 4
    assert overall["evidence_fraction@10"] == pytest.approx(0.875)
    assert overall["empty_response_rate"] == 0.0
    assert overall["floor_dropped"] == 0
    assert overall["tokens_used"] is None
    assert overall["returned_count_mean"] == pytest.approx(3.0)
    assert aggregates["per_type"] == {}
    per_category = aggregates["per_category"]
    assert sorted(per_category) == ["category-1", "category-2", "category-3", "category-4"]
    assert per_category["category-1"]["n"] == 1
    assert per_category["category-1"]["evidence_fraction@10"] == 1.0
    assert per_category["category-2"]["evidence_fraction@10"] == 1.0
    assert per_category["category-3"]["evidence_fraction@10"] == 1.0
    assert per_category["category-4"]["n"] == 1
    assert per_category["category-4"]["evidence_fraction@10"] == pytest.approx(0.5)
    assert sum(cell["n"] for cell in per_category.values()) == 4

    rows = result["cost_model"]
    assert [row["phase"] for row in rows] == [
        "cold_cache_build",
        "warm_r1",
        "r2_ingest_seeded_model_uncached_embeddings",
    ]
    assert rows[0]["status"] == "measured"
    assert rows[1]["status"] == "measured"
    assert rows[2]["status"] == "not_measured"

    written = read_jsonl(run.out)
    result_lines = [line for line in written if line.get("schema") == schema.RESULT_SCHEMA]
    assert result_lines[-1] == result
    assert all(line.get("record") == "item" for line in written if "schema" not in line)


def test_r1_dialog_granularity_keeps_reference_atom_semantics(tmp_path: Path) -> None:
    result = run_locomo_r1_fake(tmp_path, split="dev", granularity="dialog", code_revision="rev-d").result
    schema.validate_result(result)
    params = result["retrieval_params"]
    assert params["granularity"] == "dialog"
    assert params["top_k"] == 10
    assert params["metric"]["name"] == "evidence_fraction@10"
    assert params["reference_headline"]["granularity"] == "session"
    by_qid = {item["qid"]: item for item in result["items"]}
    assert by_qid["conv-t1:q0"]["served_ids"] == ["D1:1", "D1:2", "D2:2", "D2:1", "D3:1"]
    assert by_qid["conv-t1:q0"]["metrics"] == {"evidence_fraction@10": 1.0}
    assert by_qid["conv-t1:q1"]["metrics"] == {"evidence_fraction@10": 0.5}
    assert by_qid["conv-t1:q1"]["hit_rank"] == 1
    assert by_qid["conv-t1:q2"]["metrics"] == {"evidence_fraction@10": 1.0}
    assert by_qid["conv-t1:q3"]["served_ids"][0] == "D3:1"
    assert by_qid["conv-t1:q3"]["hit_rank"] is None
    assert by_qid["conv-t1:q3"]["metrics"] == {"evidence_fraction@10": 0.0}
    assert by_qid["conv-t1:q3"]["evidence_ids"] == ["D1:1; D2:1"]
    overall = result["aggregates"]["overall"]
    assert overall["evidence_fraction@10"] == pytest.approx(0.625)
    per_category = result["aggregates"]["per_category"]
    assert per_category["category-2"]["evidence_fraction@10"] == 0.0
    assert per_category["category-4"]["evidence_fraction@10"] == pytest.approx(0.5)

    session = run_locomo_r1_fake(tmp_path / "session", split="dev").result
    assert result["config_digest"] != session["config_digest"]
    assert result["determinism_digest"] != session["determinism_digest"]


def test_r1_top_k_override_is_flagged_non_headline_and_limit_non_claimable(tmp_path: Path) -> None:
    limited = run_locomo_r1_fake(tmp_path / "limit", split="dev", limit=2, code_revision="rev-a").result
    assert limited["n"] == 2
    assert limited["limit"] == 2
    assert limited["non_claimable"] is True
    assert len(limited["sample_digest"]) == 64
    assert [item["qid"] for item in limited["items"]] == ["conv-t1:q0", "conv-t1:q1"]
    assert limited["retrieval_params"]["non_headline"] is False

    shallow = run_locomo_r1_fake(tmp_path / "shallow", split="dev", top_k=1, code_revision="rev-a").result
    schema.validate_result(shallow)
    params = shallow["retrieval_params"]
    assert params["top_k"] == 1
    assert params["candidate_depth"] == 1
    assert params["non_headline"] is True
    assert params["metric"]["name"] == "evidence_fraction@1"
    by_qid = {item["qid"]: item for item in shallow["items"]}
    assert by_qid["conv-t1:q1"]["served_ids"] == ["session_2"]
    assert by_qid["conv-t1:q1"]["metrics"] == {"evidence_fraction@1": 0.5}
    assert by_qid["conv-t1:q0"]["metrics"] == {"evidence_fraction@1": 1.0}
    assert shallow["config_digest"] != limited["config_digest"]
    assert all(row["phase"] for row in shallow["cost_model"])


def test_r1_double_run_resume_and_tamper_fail_closed(tmp_path: Path) -> None:
    first = run_locomo_r1_fake(tmp_path / "a", split="dev", code_revision="rev-a").result
    second = run_locomo_r1_fake(tmp_path / "b", split="dev", code_revision="rev-a").result
    assert first["determinism_digest"] == second["determinism_digest"]
    assert first["aggregates"] == second["aggregates"]
    assert first["config_digest"] == second["config_digest"]
    assert first["run_id"] != second["run_id"]

    base = tmp_path / "resume"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[locomo_r1_sample()],
        split=locomo_r1_split(),
    )
    out = base / "out.jsonl"
    from mnemoseed_local.eval.benchmarks import locomo_runner, runner

    failing = FakeEmbedder(locomo_r1_vectors(), strict_vectors=True, fail_on="no evidence question")
    partial_request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        cache_dir=base / "cache",
        benchmark="locomo",
        split="dev",
        code_revision="rev-r",
    )
    with pytest.raises(BenchmarkError, match="incomplete"):
        locomo_runner.run_locomo_retrieval(partial_request, embedder_provider=make_provider(failing))
    partial = read_jsonl(out)[-1]
    schema.validate_result(partial)
    assert partial["status"] == "partial"
    assert partial["non_claimable"] is True
    assert [item["qid"] for item in partial["items"]] == ["conv-t1:q0", "conv-t1:q1"]
    prefix = out.read_text(encoding="utf-8")

    working = FakeEmbedder(locomo_r1_vectors(), strict_vectors=True)
    resumed = locomo_runner.run_locomo_retrieval(
        runner.RunRequest(
            dataset_path=fixture.dataset_path,
            out_path=out,
            manifest_path=fixture.manifest_path,
            temp_root=base / "temp-2",
            model_cache_dir=model_cache,
            cache_dir=base / "cache",
            benchmark="locomo",
            split="dev",
            code_revision="rev-r",
            resume=True,
        ),
        embedder_provider=make_provider(working),
    )
    assert out.read_text(encoding="utf-8").startswith(prefix)
    assert resumed["status"] == "complete"
    assert resumed["n"] == 4
    assert resumed["determinism_digest"] == first["determinism_digest"]
    assert "find alpha" not in working.texts_seen()

    tampered = base / "tampered.json"
    tampered.write_bytes(fixture.dataset_path.read_bytes().replace(b"conv-t1", b"conv-tX", 1))
    bad_out = base / "bad.jsonl"
    with pytest.raises(DatasetVerificationError, match="sha256"):
        locomo_runner.run_locomo_retrieval(
            runner.RunRequest(
                dataset_path=tampered,
                out_path=bad_out,
                manifest_path=fixture.manifest_path,
                temp_root=base / "temp-bad",
                model_cache_dir=model_cache,
                cache_dir=base / "cache-bad",
                benchmark="locomo",
                split="dev",
                code_revision="rev-r",
            ),
            embedder_provider=make_provider(FakeEmbedder(locomo_r1_vectors(), strict_vectors=True)),
        )
    assert not bad_out.exists()


def test_r1_rejects_unknown_split_and_missing_split_ids(tmp_path: Path) -> None:
    with pytest.raises(DatasetError, match="clean-held-out"):
        run_locomo_r1_fake(tmp_path / "clean", split="clean-held-out")
    bad_split = {
        "dev": ["conv-t1:q0", "conv-t9:q0"],
        "held_out": ["conv-t2:q0"],
        "seed": 0,
        "dev_size": 2,
    }
    with pytest.raises(DatasetError, match="absent"):
        run_locomo_r1_fake(tmp_path / "missing", split="dev", split_doc=bad_split)
    empty_split = {"dev": [], "held_out": ["conv-t2:q0"], "seed": 0, "dev_size": 0}
    with pytest.raises(DatasetError):
        run_locomo_r1_fake(tmp_path / "empty", split="dev", split_doc=empty_split)


class SecondPassPerturbingEmbedder(FakeEmbedder):
    def __init__(
        self,
        vectors: dict[str, list[float]],
        *,
        trigger_text: str,
        perturbed: list[float],
    ) -> None:
        super().__init__(vectors, strict_vectors=True)
        self._trigger_text = trigger_text
        self._perturbed = perturbed
        self.trigger_calls = 0

    def _vector(self, text: str) -> list[float]:
        if text == self._trigger_text:
            self.trigger_calls += 1
            if self.trigger_calls >= 2:
                return list(self._perturbed)
        return super()._vector(text)


def test_r1_double_pass_detects_second_pass_score_drift(tmp_path: Path) -> None:
    from mnemoseed_local.eval.benchmarks import locomo_runner, runner

    base = tmp_path / "drift"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[locomo_r1_sample()],
        split=locomo_r1_split(),
    )
    out = base / "out.jsonl"
    embedder = SecondPassPerturbingEmbedder(
        locomo_r1_vectors(),
        trigger_text="find alpha",
        perturbed=[0.0, 1.0, 0.0],
    )
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=out,
        manifest_path=fixture.manifest_path,
        temp_root=base / "temp",
        model_cache_dir=model_cache,
        cache_dir=base / "cache",
        benchmark="locomo",
        split="dev",
        code_revision="rev-dp",
    )
    with pytest.raises(BenchmarkError, match="R1 double-pass digest mismatch"):
        locomo_runner.run_locomo_retrieval(request, embedder_provider=make_provider(embedder))
    assert embedder.trigger_calls == 2
    assert embedder.texts_seen().count("find alpha") == 2
    assert len(embedder.calls) == 13
    assert len(embedder.texts_seen()) == 23
    partial = read_jsonl(out)[-1]
    schema.validate_result(partial)
    assert partial["status"] == "partial"
    assert partial["non_claimable"] is True
    assert partial["n"] == 4

    clean = run_locomo_r1_fake(base / "clean", split="dev", code_revision="rev-dp").result
    assert clean["retrieval_params"]["determinism_double_pass"] is True
    assert clean["status"] == "complete"


def test_packaged_locomo_manifest_is_refused_and_split_is_pinned() -> None:
    manifest = datasets.load_manifest()
    pin = manifest.pin("locomo")
    assert pin.pinned is False
    assert pin.sha256 is None
    assert pin.bytes is None
    assert pin.revision is None
    assert pin.license is None
    assert pin.file == "data/locomo10.json"
    assert pin.repo == "snap-research/locomo"
    split_path = datasets.DEFAULT_MANIFEST_PATH.parent / pin.split_file
    assert split_path.is_file()
    raw_split = split_path.read_bytes()
    assert b"\r" not in raw_split
    assert datasets.sha256_file(split_path) == pin.split_sha256
    assert "mzm-mempalace@81c20ee" in pin.split_source
    assert "locomo10.json" not in raw_split.decode("utf-8")

    # existing longmemeval entry remains intact alongside locomo
    assert manifest.pin("longmemeval").pinned is False

    catalog, _, _ = datasets.load_split_catalog(pin, manifest.path.parent)
    assert catalog.seed == 0
    assert catalog.dev_size == 199
    assert len(catalog.dev) == 199
    assert catalog.dev[0] == "conv-26:q0"
    assert catalog.dev[-1] == "conv-26:q198"
    assert len(catalog.held_out) == 1787
    assert set(catalog.dev) & set(catalog.held_out) == set()
    assert catalog.held_out[0] == "conv-30:q0"
    assert catalog.held_out[-1] == "conv-50:q203"
    assert len(set(catalog.dev) | set(catalog.held_out)) == 1986
    with pytest.raises(DatasetRefused, match="acquisition required"):
        datasets.verify_dataset("locomo", split_path)


def test_locomo_schema_rejects_invalid_documents(tmp_path: Path) -> None:
    result = run_locomo_r1_fake(tmp_path, split="dev", code_revision="rev-s").result
    mutations: list[Any] = [
        lambda doc: doc["items"][0].__setitem__(
            "metrics", {"session_recall_any@5": 1.0, "session_recall_any@10": 1.0, "binary_ndcg@10": 1.0}
        ),
        lambda doc: doc["items"][0]["metrics"].__setitem__("evidence_fraction@10", 1.5),
        lambda doc: doc["items"][0].__setitem__("metrics", {"evidence_fraction@8": 1.0}),
        lambda doc: doc["retrieval_params"].__setitem__("top_k", 50),
        lambda doc: doc["retrieval_params"]["metric"].__setitem__("name", "evidence_fraction@50"),
        lambda doc: doc["retrieval_params"].pop("metric"),
        lambda doc: doc["retrieval_params"].__setitem__("metric", "evidence_fraction@10"),
        lambda doc: doc["items"][0].__setitem__("category", 0),
        lambda doc: doc["items"][0].__setitem__("category", 6),
        lambda doc: doc["items"][0].__setitem__("category", True),
        lambda doc: doc["items"][0].__setitem__("granularity", "rooms"),
        lambda doc: doc["items"][0].__setitem__("sample_id", ""),
        lambda doc: doc["items"][0].__setitem__("evidence_ids", "D1:1"),
        lambda doc: doc["items"][0].__setitem__("question_type", "category-1"),
        lambda doc: doc["items"][0].pop("evidence_ids"),
        lambda doc: doc["aggregates"]["per_category"].pop("category-4"),
        lambda doc: doc["aggregates"]["per_category"]["category-1"].__setitem__("n", 2),
        lambda doc: doc["aggregates"]["overall"].__setitem__("evidence_fraction@10", 2.0),
    ]
    for mutate in mutations:
        broken = copy.deepcopy(result)
        mutate(broken)
        with pytest.raises(ResultSchemaError):
            schema.validate_result(broken)

    empty_ok = copy.deepcopy(result)
    schema.validate_result(empty_ok)


def test_cli_runs_locomo_arms_splits_and_refuses_unpinned_verify(tmp_path: Path) -> None:
    base = tmp_path / "cli"
    model_cache = write_model_cache(base / "model-cache")
    fixture = write_manifest(
        base / "workspace",
        dataset_id="locomo",
        entries=[locomo_r1_sample()],
        split=locomo_r1_split(),
    )
    out = base / "r1.jsonl"
    code = cli.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--mode",
            "retrieval",
            "--arm",
            "r1",
            "--granularity",
            "dialog",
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
            "--cache-dir",
            str(base / "cache"),
            "--code-revision",
            "rev-cli",
        ],
        embedder_provider=make_provider(FakeEmbedder(locomo_r1_vectors(), strict_vectors=True)),
    )
    assert code == 0
    result = read_jsonl(out)[-1]
    schema.validate_result(result)
    assert result["benchmark"] == "locomo"
    assert result["retrieval_params"]["granularity"] == "dialog"
    assert result["code_revision"] == "rev-cli"

    shallow_out = base / "shallow.jsonl"
    shallow_code = cli.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--arm",
            "r1",
            "--top-k",
            "2",
            "--split",
            "dev",
            "--dataset-path",
            str(fixture.dataset_path),
            "--manifest",
            str(fixture.manifest_path),
            "--out",
            str(shallow_out),
            "--temp-root",
            str(base / "temp-k"),
            "--model-cache",
            str(model_cache),
            "--cache-dir",
            str(base / "cache-k"),
            "--code-revision",
            "rev-cli",
        ],
        embedder_provider=make_provider(FakeEmbedder(locomo_r1_vectors(), strict_vectors=True)),
    )
    assert shallow_code == 0
    shallow = read_jsonl(shallow_out)[-1]
    schema.validate_result(shallow)
    assert shallow["retrieval_params"]["top_k"] == 2
    assert shallow["retrieval_params"]["non_headline"] is True

    bad_granularity = cli.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--arm",
            "r1",
            "--granularity",
            "rooms",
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
        embedder_provider=make_provider(FakeEmbedder(locomo_r1_vectors(), strict_vectors=True)),
    )
    assert bad_granularity == 1
    assert not (base / "bad.jsonl").exists()

    assert cli.main(["verify-dataset", "--dataset", "locomo"]) == 1


def test_locomo_r1_never_touches_live_home(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir()
    (live / "sentinel.txt").write_text("live", encoding="utf-8")
    before = sorted(path.name for path in live.iterdir())
    result = run_locomo_r1_fake(tmp_path / "run", split="dev", live_home=live).result
    assert result["status"] == "complete"
    assert sorted(path.name for path in live.iterdir()) == before


def test_locomo_roundtrip_fixture_counts_stay_consistent() -> None:
    sample = locomo.parse_samples([locomo_r1_sample()])[0]
    assert len(sample.sessions) == 3
    assert sum(len(session.dialogs) for session in sample.sessions) == 5
    raw = json.loads(json.dumps([locomo_r1_sample()], ensure_ascii=False))
    assert locomo.parse_samples(raw)[0].questions[0].question == "find alpha"

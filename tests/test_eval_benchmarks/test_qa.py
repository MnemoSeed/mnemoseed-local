from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from bench_support import (
    PRODUCT_STATE,
    locomo_product_sample,
    locomo_product_split,
    locomo_product_vectors,
    make_entry,
    make_locomo_qa,
    make_locomo_sample,
    product_embed_override,
    r2_entries,
    r2_split,
    r2_vectors,
    read_jsonl,
    write_manifest,
    write_model_cache,
)

from mnemoseed_local.eval.benchmarks import cli, qa, qa_llm, qa_prompts, schema
from mnemoseed_local.eval.benchmarks.errors import BenchmarkError, ResultSchemaError

QA_KEY_ENV = "MNEMOSEED_QA_TEST_KEY"


class FakeLlm:
    def __init__(self, handler: Any = None, *, usage: tuple[int, int] = (1, 1)) -> None:
        self.handler = handler
        self.usage = usage
        self.calls: list[Any] = []

    def complete(self, call: Any) -> Any:
        self.calls.append(call)
        if callable(self.handler):
            text = self.handler(call)
        elif self.handler is not None:
            text = self.handler
        elif call.purpose == "judge":
            text = (
                '{"label": "CORRECT", "reason": "matches"}'
                if "CORRECT" in call.messages[-1]["content"]
                else "yes"
            )
        else:
            text = "synthetic answer"
        return qa_llm.LlmResponse(
            text=text,
            prompt_tokens=self.usage[0],
            completion_tokens=self.usage[1],
        )


def _answerer_judge_handler(call: Any) -> str:
    if call.purpose == "answerer":
        return "synthetic answer"
    if "CORRECT" in call.messages[-1]["content"]:
        return '{"label": "CORRECT", "reason": "answer matches gold"}'
    return "yes"


def make_qa_request(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    from mnemoseed_local.eval.benchmarks.qa import QaRequest

    benchmark = overrides.pop("benchmark", "longmemeval")
    model_cache = overrides.pop("model_cache_dir", write_model_cache(tmp_path / "model-cache"))
    if benchmark == "locomo":
        entries = overrides.pop("samples", None) or [locomo_product_sample()]
        split_doc = overrides.pop("split_doc", None) or locomo_product_split()
    else:
        entries = overrides.pop("entries", None) or r2_entries()
        split_doc = overrides.pop("split_doc", None) or r2_split()
    fixture = write_manifest(
        overrides.pop("workspace", tmp_path / "workspace"),
        dataset_id=benchmark,
        entries=entries,
        split=split_doc,
    )
    defaults: dict[str, Any] = {
        "provider": "fake-provider",
        "base_url": "http://127.0.0.1:9/v1",
        "api_key_ref": f"env:{QA_KEY_ENV}",
        "answerer_model": "fake-answerer",
        "judge_model": "fake-judge",
        "max_budget": 1000.0,
        "approver": "test-approver",
        "answerer_price": "1:2",
        "judge_price": "1:2",
        "max_tokens": 64,
    }
    defaults.update(overrides)
    request = QaRequest(
        dataset_path=fixture.dataset_path,
        out_path=overrides.pop("out_path", tmp_path / "qa.jsonl"),
        manifest_path=fixture.manifest_path,
        temp_root=overrides.pop("temp_root", tmp_path / "temp"),
        model_cache_dir=model_cache,
        benchmark=benchmark,
        **{key: value for key, value in defaults.items() if key not in {"out_path", "temp_root"}},
    )
    return SimpleNamespace(
        request=request,
        fixture=fixture,
        model_cache=model_cache,
        out=request.out_path,
    )


def run_qa_fake(
    tmp_path: Path,
    *,
    benchmark: str = "longmemeval",
    answerer: Any = None,
    judge: Any = None,
    vectors: dict[str, list[float]] | None = None,
    **overrides: Any,
) -> SimpleNamespace:
    dimension = overrides.pop("embed_dimension", 8)
    ns = make_qa_request(tmp_path, benchmark=benchmark, **overrides)
    if benchmark == "locomo":
        used_vectors = vectors if vectors is not None else locomo_product_vectors()
    else:
        used_vectors = vectors if vectors is not None else r2_vectors()
    override = product_embed_override(used_vectors, dimension=dimension)
    answerer_client = answerer or FakeLlm(_answerer_judge_handler)
    judge_client = judge or FakeLlm(_answerer_judge_handler)
    result = qa.run_qa(
        ns.request,
        embed_override=override,
        answerer_client=answerer_client,
        judge_client=judge_client,
    )
    return SimpleNamespace(
        result=result,
        out=ns.request.out_path,
        request=ns.request,
        fixture=ns.fixture,
        answerer=answerer_client,
        judge=judge_client,
        override=override,
    )


def test_qa_refuses_without_explicit_provider_model_budget_credentials(tmp_path: Path) -> None:
    ns = make_qa_request(tmp_path)
    base = ns.request
    from dataclasses import replace

    mutations = {
        "provider": None,
        "base_url": None,
        "answerer_model": None,
        "judge_model": None,
        "api_key_ref": None,
        "max_budget": None,
        "approver": None,
        "answerer_price": None,
        "judge_price": None,
    }
    for field, value in mutations.items():
        request = replace(base, **{field: value})
        with pytest.raises(BenchmarkError):
            qa.run_qa(
                request,
                answerer_client=FakeLlm(_answerer_judge_handler),
                judge_client=FakeLlm(_answerer_judge_handler),
            )
    for bad_ref in ("sk-raw-secret", "plain-value", "env:", "file:/tmp/key"):
        with pytest.raises(BenchmarkError, match="api_key_ref|key"):
            qa.run_qa(
                replace(base, api_key_ref=bad_ref),
                answerer_client=FakeLlm(_answerer_judge_handler),
                judge_client=FakeLlm(_answerer_judge_handler),
            )
    with pytest.raises(BenchmarkError, match="budget"):
        qa.run_qa(
            replace(base, max_budget=0.0),
            answerer_client=FakeLlm(_answerer_judge_handler),
            judge_client=FakeLlm(_answerer_judge_handler),
        )


def test_qa_default_client_requires_named_env_key_and_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ns = make_qa_request(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-used")
    monkeypatch.delenv(QA_KEY_ENV, raising=False)
    with pytest.raises(BenchmarkError, match="not set"):
        qa.run_qa(ns.request)
    assert not ns.out.exists()


def test_qa_product_longmemeval_answerer_judge_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(QA_KEY_ENV, "super-secret-key-value")
    run = run_qa_fake(tmp_path)
    result = run.result
    schema.validate_result(result)
    assert result["mode"] == "qa"
    assert result["benchmark"] == "longmemeval"
    assert result["arm"] == "qa-product"
    assert result["answerer_model"] == "fake-answerer"
    assert result["judge_model"] == "fake-judge"
    assert result["prompt_version"]
    assert result["answerer_config"]["key_ref"] == f"env:{QA_KEY_ENV}"
    assert result["judge_config"]["key_ref"] == f"env:{QA_KEY_ENV}"
    assert result["budget"]["approver"] == "test-approver"
    assert result["budget"]["max_budget_usd"] == 1000.0
    assert result["budget"]["spent_cost_usd"] <= result["budget"]["max_budget_usd"]
    assert result["cutoffs"] == [10, 20, 50]
    assert result["requested_cutoffs"] == [10, 20, 50, 200]
    deviations = result["cutoff_deviations"]
    assert any(entry["cutoff"] == 200 and entry["action"] == "omitted" for entry in deviations)
    assert result["non_product"] is False
    assert result["retrieval_params"]["effective_top_k"] == 100
    assert result["retrieval_params"]["requested_top_k"] == 200
    assert "43.67%" in result["judge_caveat"]
    assert "86.33%" in result["judge_caveat"]
    assert result["judge_prompt"]["name"] == "longmemeval-official-yesno"
    assert len(result["judge_prompt"]["sha256"]) == 64
    assert len(result["answerer_config"]["prompt"]["sha256"]) == 64
    assert len(result["prompt_identity"]["sha256"]) == 64
    assert result["prompt_identity"]["sha256"] == result["judge_prompt"]["sha256"]
    schema.validate_result(result)
    for item in result["items"]:
        assert set(item["answers"]) == {"10", "20", "50"}
        for cutoff_result in item["answers"].values():
            assert cutoff_result["predicted_answer"] == "synthetic answer"
            assert cutoff_result["judge"]["verdict"] == "CORRECT"
            assert cutoff_result["judge"]["raw"]
            assert cutoff_result["judge"]["reason"]
        assert item["metrics"]["accuracy@10"] == 1.0
    assert result["aggregates"]["overall"]["accuracy@10"] == 1.0
    assert set(result["aggregates"]["per_cutoff"]) == {"10", "20", "50"}
    assert result["aggregates"]["per_cutoff"]["10"]["accuracy"] == 1.0
    assert set(result["aggregates"]["per_type"]) == {
        "single-session-user",
        "multi-session",
        "temporal-reasoning",
        "single-session-preference",
    }
    assert result["tokens_used"] > 0
    assert result["latency_ms"] >= 0.0
    assert result["rss_mb"] is None or result["rss_mb"] >= 0.0
    serialized = json.dumps(result, sort_keys=True)
    assert "super-secret-key-value" not in serialized
    assert "super-secret-key-value" not in run.out.read_text(encoding="utf-8")
    assert result["qa_protocol"]["isolation_unit"] == "per_question"
    assert result["qa_protocol"]["chunking"]["message_pair_size"] == 2


def test_qa_longmemeval_default_stratified_sample_30_and_all_questions(tmp_path: Path) -> None:
    types = [
        "single-session-user",
        "single-session-assistant",
        "multi-session",
        "temporal-reasoning",
        "knowledge-update",
        "single-session-preference",
    ]
    entries = []
    vectors: dict[str, list[float]] = {}
    index = 0
    for type_name in types:
        for offset in range(6):
            qid = f"{type_name}-{offset}"
            question = f"question {qid}"
            text = f"answer text {qid}"
            entries.append(
                make_entry(
                    qid,
                    question,
                    [(f"s{qid}", [("user", text), ("assistant", "ok")])],
                    [f"s{qid}"],
                    question_type=type_name,
                )
            )
            vectors[question] = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            vectors[f"user: {text}\nassistant: ok"] = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            index += 1
    first = run_qa_fake(tmp_path / "default", entries=entries, vectors=vectors)
    second = run_qa_fake(tmp_path / "default2", entries=entries, vectors=vectors)
    assert first.result["n"] == 30
    assert second.result["n"] == 30
    qids = [item["qid"] for item in first.result["items"]]
    assert qids == [item["qid"] for item in second.result["items"]]
    assert first.result["sample_digest"] == second.result["sample_digest"]
    per_type = first.result["aggregates"]["per_type"]
    assert all(cell["n"] == 5 for cell in per_type.values())
    assert first.result["qa_protocol"]["sampling"]["per_type"] == 5
    assert first.result["qa_protocol"]["sampling"]["seed"] == 42
    all_run = run_qa_fake(tmp_path / "all", entries=entries, vectors=vectors, all_questions=True)
    assert all_run.result["n"] == 36
    assert all_run.result["qa_protocol"]["sampling"]["all_questions"] is True


def test_qa_retrieval_judge_skips_answerer_and_evaluate_only_rejudges(tmp_path: Path) -> None:
    answerer = FakeLlm(_answerer_judge_handler)
    judge = FakeLlm(_answerer_judge_handler)
    run = run_qa_fake(
        tmp_path / "predict",
        answerer=answerer,
        judge=judge,
        judge_mode="retrieval-judge",
        predict_only=True,
    )
    result = run.result
    assert result["stage"] == "predict"
    assert result["judge_mode"] == "retrieval-judge"
    assert answerer.calls == []
    assert judge.calls == []
    for item in result["items"]:
        for cutoff_result in item["answers"].values():
            assert cutoff_result["predicted_answer"] is None
            assert cutoff_result["judge"] is None
        assert all(value is None for value in item["metrics"].values())
    predictions_path = Path(result["predictions_path"])
    assert predictions_path.is_file()
    predictions_doc = json.loads(predictions_path.read_text(encoding="utf-8"))
    assert predictions_doc["schema"] == "mnemoseed.qa-predictions/1"
    assert predictions_doc["digest"] == result["predictions_digest"]

    from dataclasses import replace

    eval_judge = FakeLlm(_answerer_judge_handler)
    eval_answerer = FakeLlm(_answerer_judge_handler)
    PRODUCT_STATE.calls = []
    evaluate_request = replace(
        run.request,
        evaluate_only=True,
        predict_only=False,
        predictions_path=predictions_path,
        out_path=tmp_path / "evaluate.jsonl",
        model_cache_dir=None,
    )
    evaluated = qa.run_qa(
        evaluate_request,
        embed_override=product_embed_override(r2_vectors(), fail_on="__never__"),
        answerer_client=eval_answerer,
        judge_client=eval_judge,
    )
    assert evaluated["stage"] == "evaluate"
    assert eval_answerer.calls == []
    assert len(eval_judge.calls) == 4 * 3
    assert PRODUCT_STATE.calls == []
    for item in evaluated["items"]:
        for cutoff_result in item["answers"].values():
            assert cutoff_result["predicted_answer"] is None
            assert cutoff_result["judge"]["verdict"] == "CORRECT"
        assert item["metrics"]["accuracy@10"] == 1.0
    schema.validate_result(evaluated)


def test_qa_predict_then_evaluate_answerer_judge_from_stored_retrieval(tmp_path: Path) -> None:
    answerer = FakeLlm(_answerer_judge_handler)
    judge = FakeLlm(_answerer_judge_handler)
    run = run_qa_fake(
        tmp_path,
        answerer=answerer,
        judge=judge,
        predict_only=True,
    )
    result = run.result
    assert result["stage"] == "predict"
    assert len(answerer.calls) == 4 * 3
    assert judge.calls == []
    assert result["predictions_digest"]
    for item in result["items"]:
        for cutoff_result in item["answers"].values():
            assert cutoff_result["predicted_answer"] == "synthetic answer"
            assert cutoff_result["judge"] is None
        assert all(value is None for value in item["metrics"].values())
    assert all(
        value is None for key, value in result["aggregates"]["overall"].items() if key.startswith("accuracy@")
    )

    from dataclasses import replace

    eval_answerer = FakeLlm(_answerer_judge_handler)
    eval_judge = FakeLlm(_answerer_judge_handler)
    PRODUCT_STATE.calls = []
    evaluate_request = replace(
        run.request,
        evaluate_only=True,
        predict_only=False,
        out_path=run.out,
        model_cache_dir=None,
    )
    evaluated = qa.run_qa(
        evaluate_request,
        embed_override=product_embed_override(r2_vectors(), fail_on="__never__"),
        answerer_client=eval_answerer,
        judge_client=eval_judge,
    )
    assert evaluated["stage"] == "evaluate"
    assert len(eval_answerer.calls) == 4 * 3
    assert len(eval_judge.calls) == 4 * 3
    assert PRODUCT_STATE.calls == []
    assert evaluated["predictions_digest"] == result["predictions_digest"]
    assert evaluated["aggregates"]["overall"]["accuracy@10"] == 1.0
    schema.validate_result(evaluated)
    assert read_jsonl(run.out)[-1]["stage"] == "evaluate"


def test_qa_evaluate_only_refuses_digest_mismatch_for_every_identity_dimension(tmp_path: Path) -> None:
    run = run_qa_fake(tmp_path, predict_only=True)
    predictions_path = Path(run.result["predictions_path"])
    base = run.request

    from dataclasses import replace

    dimension_mutations = {
        "code": {"code_revision": "different-code-revision"},
        "top_k": {"top_k": 50},
        "cutoffs": {"top_k_cutoffs": (10, 20, 50)},
        "model": {"answerer_model": "other-answerer"},
        "judge_model": {"judge_model": "other-judge"},
        "temperature": {"temperature": 0.5},
        "max_tokens": {"max_tokens": 32},
    }
    for label, mutation in dimension_mutations.items():
        request = replace(
            base,
            evaluate_only=True,
            predict_only=False,
            predictions_path=predictions_path,
            out_path=tmp_path / f"out-{label}.jsonl",
            model_cache_dir=None,
            **mutation,
        )
        client = FakeLlm(_answerer_judge_handler)
        with pytest.raises(BenchmarkError, match="digest mismatch|mismatch"):
            qa.run_qa(request, answerer_client=client, judge_client=FakeLlm(_answerer_judge_handler))
        assert client.calls == []

    other_dataset = tmp_path / "other-data"
    other = make_qa_request(
        other_dataset,
        entries=[
            make_entry(
                "other-qid",
                "other question",
                [("o1", [("user", "other text")])],
                ["o1"],
            )
        ],
    )
    request = replace(
        base,
        dataset_path=other.fixture.dataset_path,
        manifest_path=other.fixture.manifest_path,
        evaluate_only=True,
        predict_only=False,
        predictions_path=predictions_path,
        out_path=tmp_path / "out-dataset.jsonl",
        model_cache_dir=None,
    )
    with pytest.raises(BenchmarkError, match="digest mismatch|mismatch"):
        qa.run_qa(
            request,
            answerer_client=FakeLlm(_answerer_judge_handler),
            judge_client=FakeLlm(_answerer_judge_handler),
        )

    doc = json.loads(predictions_path.read_text(encoding="utf-8"))
    doc["questions"][0]["contexts"][0]["text"] = "tampered context"
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(doc), encoding="utf-8")
    request = replace(
        base,
        evaluate_only=True,
        predict_only=False,
        predictions_path=tampered,
        out_path=tmp_path / "out-tampered.jsonl",
        model_cache_dir=None,
    )
    with pytest.raises(BenchmarkError, match="digest mismatch|mismatch"):
        qa.run_qa(
            request,
            answerer_client=FakeLlm(_answerer_judge_handler),
            judge_client=FakeLlm(_answerer_judge_handler),
        )


def test_qa_preflight_estimate_and_max_budget_enforced(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    ns = make_qa_request(tmp_path / "low")
    request = replace(ns.request, max_budget=1e-9)
    answerer = FakeLlm(_answerer_judge_handler)
    judge = FakeLlm(_answerer_judge_handler)
    with pytest.raises(BenchmarkError, match="budget"):
        qa.run_qa(
            request,
            embed_override=product_embed_override(r2_vectors()),
            answerer_client=answerer,
            judge_client=judge,
        )
    output = capsys.readouterr().out
    assert "qa_preflight" in output
    assert "estimated" in output
    assert answerer.calls == []
    assert judge.calls == []
    assert not ns.request.out_path.exists()

    ns_ok = make_qa_request(tmp_path / "ok")
    ok = qa.run_qa(
        ns_ok.request,
        embed_override=product_embed_override(r2_vectors()),
        answerer_client=FakeLlm(_answerer_judge_handler),
        judge_client=FakeLlm(_answerer_judge_handler),
    )
    assert ok["budget"]["estimated_cost_usd"] >= 0.0
    assert ok["budget"]["spent_cost_usd"] <= ok["budget"]["max_budget_usd"]
    assert ok["budget"]["enforced"] is True
    output = capsys.readouterr().out
    assert "qa_preflight" in output
    assert any("estimated_cost_usd" in line for line in output.splitlines())


def test_qa_missing_price_fails_closed(tmp_path: Path) -> None:
    from dataclasses import replace

    ns = make_qa_request(tmp_path)
    request = replace(ns.request, answerer_price=None)
    client = FakeLlm(_answerer_judge_handler)
    with pytest.raises(BenchmarkError, match="price|cost"):
        qa.run_qa(
            request,
            embed_override=product_embed_override(r2_vectors()),
            answerer_client=client,
            judge_client=FakeLlm(_answerer_judge_handler),
        )
    assert client.calls == []


def test_qa_product_cutoff_200_deviation_versus_protocol_arm(tmp_path: Path) -> None:
    product_run = run_qa_fake(tmp_path / "product")
    result = product_run.result
    assert result["cutoffs"] == [10, 20, 50]
    assert result["requested_cutoffs"] == [10, 20, 50, 200]
    deviations = result["cutoff_deviations"]
    assert len(deviations) == 1
    assert deviations[0]["cutoff"] == 200
    assert deviations[0]["action"] == "omitted"
    assert "100" in deviations[0]["reason"]
    assert result["retrieval_params"]["top_k_limit"] == 100

    protocol_run = run_qa_fake(tmp_path / "protocol", arm="qa-protocol")
    protocol = protocol_run.result
    assert protocol["arm"] == "qa-protocol"
    assert protocol["non_product"] is True
    assert protocol["cutoffs"] == [10, 20, 50, 200]
    assert protocol["cutoff_deviations"] == []
    assert protocol["retrieval_params"]["effective_top_k"] == 200
    assert set(protocol["items"][0]["answers"]) == {"10", "20", "50", "200"}
    schema.validate_result(protocol)


def test_qa_locomo_categories_chunking_speaker_timestamp_and_evidence_switch(tmp_path: Path) -> None:
    sample = make_locomo_sample(
        "conv-qa",
        [
            (
                "1:56 pm on 8 May, 2023",
                [
                    ("Alice", "D1:1", "alpha evidence"),
                    ("Bob", "D1:2", "beta reply"),
                ],
            ),
            (
                "10:00 am on 9 May, 2023",
                [("Alice", "D2:1", "gamma evidence")],
            ),
        ],
        [
            make_locomo_qa("where is alpha", ["D1:1"], category=1),
            make_locomo_qa("what did bob say", ["D1:2"], category=2),
            make_locomo_qa("when did gamma happen", ["D2:1"], category=3),
            make_locomo_qa("open domain question", [], category=4),
            make_locomo_qa("adversarial question", ["D2:1"], category=5),
        ],
    )
    vectors = {
        "where is alpha": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "what did bob say": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "when did gamma happen": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "open domain question": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: alpha evidence": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "assistant: Bob: beta reply": [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: gamma evidence": [0.6, 0.0, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0],
    }
    judge_without = FakeLlm(_answerer_judge_handler)
    run = run_qa_fake(
        tmp_path / "c1",
        benchmark="locomo",
        samples=[sample],
        vectors=vectors,
        judge=judge_without,
    )
    result = run.result
    assert result["benchmark"] == "locomo"
    assert result["cutoffs"] == [10, 20, 50]
    assert result["requested_cutoffs"] == [10, 20, 50, 200]
    assert result["n"] == 4
    assert {item["category"] for item in result["items"]} == {1, 2, 3, 4}
    assert set(result["aggregates"]["per_category"]) == {
        "category-1",
        "category-2",
        "category-3",
        "category-4",
    }
    protocol = result["qa_protocol"]
    assert protocol["isolation_unit"] == "per_conversation"
    assert protocol["chunking"]["chunk_size"] == 1
    assert protocol["chunking"]["content"] == "Speaker: text"
    assert protocol["chunking"]["role_mapping"] == "speaker_a->user"
    assert protocol["with_evidence"] is False
    ingest = protocol["ingest"]
    assert ingest["events"] == 3
    assert ingest["chunk_count"] == 3
    assert ingest["ts_basis"] == "session_date"
    assert set(ingest["ingest_ts"]) == {"2023-05-08T13:56:00+00:00", "2023-05-09T10:00:00+00:00"}

    judge_prompts = [call.messages[-1]["content"] for call in judge_without.calls]
    assert judge_prompts
    assert all("D1:1" not in prompt for prompt in judge_prompts)
    assert all("D2:1" not in prompt for prompt in judge_prompts)
    assert result["judge_prompt"]["name"] == "locomo-structured-judge"
    assert "43.67%" in result["judge_caveat"]
    assert "86.33%" in result["judge_caveat"]

    judge_with = FakeLlm(_answerer_judge_handler)
    with_run = run_qa_fake(
        tmp_path / "c2",
        benchmark="locomo",
        samples=[sample],
        vectors=vectors,
        judge=judge_with,
        with_evidence=True,
    )
    assert with_run.result["qa_protocol"]["with_evidence"] is True
    with_prompts = [call.messages[-1]["content"] for call in judge_with.calls]
    assert any("D1:1" in prompt for prompt in with_prompts)
    assert any("D2:1" in prompt for prompt in with_prompts)

    judge_cat5 = FakeLlm(_answerer_judge_handler)
    all_cats = run_qa_fake(
        tmp_path / "c3",
        benchmark="locomo",
        samples=[sample],
        vectors=vectors,
        judge=judge_cat5,
        categories=(1, 2, 3, 4, 5),
    )
    assert all_cats.result["n"] == 5
    assert {item["category"] for item in all_cats.result["items"]} == {1, 2, 3, 4, 5}


def test_qa_judge_prompt_parsing_and_mem0_comparable_guard(tmp_path: Path) -> None:
    official = qa_prompts.prompt_identity("longmemeval", family="official")
    structured = qa_prompts.prompt_identity("locomo", family="structured")
    mem0 = qa_prompts.prompt_identity("longmemeval", family="mem0-equivalent")
    for identity in (official, structured, mem0):
        assert set(identity) == {"name", "version", "source", "sha256"}
        assert len(identity["sha256"]) == 64
    assert len({official["sha256"], structured["sha256"], mem0["sha256"]}) == 3

    verdict = qa_prompts.parse_judge_output("official", "yes")
    assert verdict.verdict == "CORRECT"
    assert qa_prompts.parse_judge_output("official", "no").verdict == "WRONG"
    structured_verdict = qa_prompts.parse_judge_output(
        "structured", '{"label": "WRONG", "reason": "missing detail"}'
    )
    assert structured_verdict.verdict == "WRONG"
    assert structured_verdict.reason == "missing detail"
    with pytest.raises(BenchmarkError):
        qa_prompts.parse_judge_output("structured", "yes")

    from dataclasses import replace

    ns = make_qa_request(tmp_path / "guard")
    with pytest.raises(BenchmarkError, match="mem0|comparable"):
        qa.run_qa(
            replace(ns.request, judge_prompt="mem0-equivalent"),
            embed_override=product_embed_override(r2_vectors()),
            answerer_client=FakeLlm(_answerer_judge_handler),
            judge_client=FakeLlm(_answerer_judge_handler),
        )

    comparable = run_qa_fake(tmp_path / "mem0", arm="qa-mem0-comparable")
    assert comparable.result["arm"] == "qa-mem0-comparable"
    assert comparable.result["comparability"] == "mem0-comparable"
    assert comparable.result["judge_prompt"]["name"] == mem0["name"]
    assert comparable.result["judge_prompt"]["sha256"] == mem0["sha256"]
    assert comparable.result["non_product"] is True
    schema.validate_result(comparable.result)


def test_qa_schema_validation_rejects_tampered_qa_results(tmp_path: Path) -> None:
    run = run_qa_fake(tmp_path)
    result = run.result
    schema.validate_result(result)
    assert json.loads(schema.serialize_result(result)) == result

    import copy

    def mutation(doc: dict[str, Any], fn: Any) -> None:
        fn(doc)
        with pytest.raises(ResultSchemaError):
            schema.validate_result(doc)

    mutation(copy.deepcopy(result), lambda d: d.pop("judge_caveat"))
    mutation(copy.deepcopy(result), lambda d: d.__setitem__("predictions_digest", "short"))
    mutation(copy.deepcopy(result), lambda d: d["budget"].__setitem__("spent_cost_usd", 2000.0))
    mutation(copy.deepcopy(result), lambda d: d.__setitem__("judge_caveat", "no caveat"))
    mutation(copy.deepcopy(result), lambda d: d["cutoff_deviations"].clear())
    mutation(copy.deepcopy(result), lambda d: d.__setitem__("cutoffs", [10, 20, 50, 200]))
    mutation(
        copy.deepcopy(result),
        lambda d: d["items"][0]["answers"]["10"]["judge"].__setitem__("verdict", "MAYBE"),
    )
    mutation(
        copy.deepcopy(result),
        lambda d: d["items"][0]["metrics"].__setitem__("accuracy@10", 0.5),
    )
    mutation(copy.deepcopy(result), lambda d: d["items"][0]["answers"]["10"].__setitem__("judge", None))
    mutation(copy.deepcopy(result), lambda d: d["items"][1].__setitem__("qid", d["items"][0]["qid"]))
    mutation(copy.deepcopy(result), lambda d: d["aggregates"]["overall"].__setitem__("n", 99))
    mutation(copy.deepcopy(result), lambda d: d.__setitem__("stage", "bogus"))
    mutation(
        copy.deepcopy(result), lambda d: d["aggregates"]["per_cutoff"]["10"].__setitem__("accuracy", 0.5)
    )


def test_qa_no_network_httpx_blocked_and_fake_llm_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network access is forbidden in benchmark tests")

    monkeypatch.setattr(httpx, "Client", _blocked)
    monkeypatch.setattr(httpx, "post", _blocked)
    monkeypatch.setattr(httpx, "request", _blocked)
    run = run_qa_fake(tmp_path, predict_only=True)
    assert run.result["mode"] == "qa"
    assert len(run.answerer.calls) > 0


def test_qa_cli_defaults_arm_refuses_without_provider_and_runs_with_injected_clients(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ns = make_qa_request(tmp_path)
    code = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "qa",
            "--dataset-path",
            str(ns.fixture.dataset_path),
            "--manifest",
            str(ns.fixture.manifest_path),
            "--out",
            str(ns.out),
            "--temp-root",
            str(tmp_path / "temp"),
            "--model-cache",
            str(ns.model_cache),
        ]
    )
    assert code == 1
    assert not ns.out.exists()
    assert "provider" in capsys.readouterr().err

    ns_ok = make_qa_request(
        tmp_path / "cli-ok",
        provider="fake-provider",
        base_url="http://127.0.0.1:9/v1",
        api_key_ref=f"env:{QA_KEY_ENV}",
        answerer_model="fake-answerer",
        judge_model="fake-judge",
        max_budget=1000.0,
        approver="cli-approver",
        answerer_price="1:2",
        judge_price="1:2",
    )
    answerer = FakeLlm(_answerer_judge_handler)
    judge = FakeLlm(_answerer_judge_handler)
    code = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "qa",
            "--provider",
            "fake-provider",
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--api-key-ref",
            f"env:{QA_KEY_ENV}",
            "--answerer-model",
            "fake-answerer",
            "--judge-model",
            "fake-judge",
            "--max-budget",
            "1000",
            "--approver",
            "cli-approver",
            "--answerer-price",
            "1:2",
            "--judge-price",
            "1:2",
            "--dataset-path",
            str(ns_ok.fixture.dataset_path),
            "--manifest",
            str(ns_ok.fixture.manifest_path),
            "--out",
            str(ns_ok.out),
            "--temp-root",
            str(tmp_path / "cli-ok" / "temp"),
            "--model-cache",
            str(ns_ok.model_cache),
        ],
        embed_override=product_embed_override(r2_vectors()),
        qa_clients={"answerer": answerer, "judge": judge},
    )
    assert code == 0
    written = read_jsonl(ns_ok.out)
    result = written[-1]
    assert result["mode"] == "qa"
    assert result["arm"] == "qa-product"
    schema.validate_result(result)

    bad_arm = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "qa",
            "--arm",
            "r1",
            "--dataset-path",
            str(ns_ok.fixture.dataset_path),
            "--manifest",
            str(ns_ok.fixture.manifest_path),
            "--out",
            str(tmp_path / "cli-ok" / "bad.jsonl"),
        ]
    )
    assert bad_arm == 1


def test_qa_ledger_doc_discloses_mode_q_format_and_judge_caveats() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / "docs" / "zh" / "eval" / "benchmarks" / "RESULTS.md").read_text(encoding="utf-8")
    assert "Mode Q" in text
    assert "43.67%" in text
    assert "86.33%" in text
    assert "4 UTF-8 字节" in text
    assert "该 4 字节/token 只是假设" in text
    assert "preflight 不是端到端严格 fail-closed 上界" in text
    assert "调用后守卫只比较累计实际成本与 `max_budget`" in text
    assert "不校验单次上报 usage 是否超出预留最坏值" in text
    for field in ("approver", "budget", "answerer_model", "judge_model", "prompt", "caveat"):
        assert field in text
    assert "cutoff" in text


def test_qa_official_prompt_templates_per_type_abstention_and_parse(tmp_path: Path) -> None:
    from mnemoseed_local.eval.benchmarks.hashing import sha256_text

    templates = qa_prompts.LONGMEMEVAL_OFFICIAL_TEMPLATES
    default_template = templates["default"]
    assert "contains all the intermediate steps" in default_template
    assert "off-by-one" not in default_template
    assert "Rubric:" not in default_template
    assert "updated answer is the required answer" not in default_template
    temporal = templates["temporal-reasoning"]
    assert "do not penalize off-by-one errors" in temporal
    assert "predicting 19 days when the answer is 18" in temporal
    knowledge = templates["knowledge-update"]
    assert "updated answer is the required answer" in knowledge
    assert "off-by-one" not in knowledge
    preference = templates["single-session-preference"]
    assert "Rubric: {}" in preference
    assert "rubric for desired personalized response" in preference
    abstention = templates["abstention"]
    assert "unanswerable question, an explanation" in abstention
    assert "Explanation: {}" in abstention
    assert len({templates[key] for key in templates}) == len(templates)

    for question_type in (
        "single-session-user",
        "single-session-assistant",
        "multi-session",
    ):
        identity = qa_prompts.prompt_identity("longmemeval", family="official", question_type=question_type)
        assert identity["sha256"] == sha256_text(default_template)
        assert identity["version"].endswith(":default")
        assert identity["source"].startswith("xiaowu0162/LongMemEval")
        assert "commit not pinned" in identity["source"]
        assert "exact" not in identity["source"].lower()
    assert (
        qa_prompts.judge_template("longmemeval", "official", question_type="temporal-reasoning") == temporal
    )
    assert qa_prompts.judge_template("longmemeval", "official", question_type="knowledge-update") == knowledge
    assert (
        qa_prompts.judge_template("longmemeval", "official", question_type="single-session-preference")
        == preference
    )
    assert qa_prompts.judge_template("longmemeval", "official", abstention=True) == abstention
    identities = {
        qa_prompts.prompt_identity("longmemeval", family="official", question_type=question_type)["sha256"]
        for question_type in (
            "single-session-user",
            "temporal-reasoning",
            "knowledge-update",
            "single-session-preference",
        )
    }
    identities.add(qa_prompts.prompt_identity("longmemeval", family="official", abstention=True)["sha256"])
    assert len(identities) == 5

    assert qa_prompts.parse_judge_output("official", "yes").verdict == "CORRECT"
    assert qa_prompts.parse_judge_output("official", "no").verdict == "WRONG"
    assert qa_prompts.parse_judge_output("official", "The answer is not yes").verdict == "CORRECT"
    assert qa_prompts.parse_judge_output("official", "I cannot tell").verdict == "WRONG"
    with pytest.raises(BenchmarkError):
        qa_prompts.parse_judge_output("official", "")

    entries = []
    vectors: dict[str, list[float]] = {}
    one_hot = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    type_specs = [
        ("single-session-user", "q-user", "user question", "user answer"),
        ("single-session-assistant", "q-assistant", "assistant question", "assistant answer"),
        ("multi-session", "q-multi", "multi question", "multi answer"),
        ("temporal-reasoning", "q-temporal", "temporal question", "18 days"),
        ("knowledge-update", "q-knowledge", "knowledge question", "updated answer"),
        ("single-session-preference", "q-preference", "preference question", "preference rubric"),
        ("single-session-user", "q_abs_1", "unanswerable question", "unable to answer explanation"),
    ]
    for question_type, qid, question, answer in type_specs:
        text = f"memory for {qid}"
        entry = make_entry(
            qid,
            question,
            [(f"s-{qid}", [("user", text), ("assistant", "ok")])],
            [f"s-{qid}"],
            question_type=question_type,
        )
        entry["answer"] = answer
        entries.append(entry)
        vectors[question] = one_hot
        vectors[f"user: {text}\nassistant: ok"] = one_hot
    run = run_qa_fake(tmp_path, entries=entries, vectors=vectors)
    result = run.result
    assert result["qa_protocol"]["judge_prompts"] == result["judge_prompts"]
    assert set(result["judge_prompts"]) == {
        "default",
        "temporal-reasoning",
        "knowledge-update",
        "single-session-preference",
        "abstention",
    }
    for key, identity in result["judge_prompts"].items():
        assert identity == qa_prompts.identity_for_prompt_key("longmemeval", "official", key)
        expected_key = "default" if key == "default" else key
        assert expected_key in {
            "default",
            "temporal-reasoning",
            "knowledge-update",
            "single-session-preference",
            "abstention",
        }
    assert result["judge_prompt"]["version"].endswith(":per_type")
    assert result["qa_protocol"]["judge_prompt_parse_rule"].startswith("official:")
    items = {item["qid"]: item for item in result["items"]}
    assert items["q-user"]["judge_prompt_key"] == "default"
    assert items["q-assistant"]["judge_prompt_key"] == "default"
    assert items["q-multi"]["judge_prompt_key"] == "default"
    assert items["q-temporal"]["judge_prompt_key"] == "temporal-reasoning"
    assert items["q-knowledge"]["judge_prompt_key"] == "knowledge-update"
    assert items["q-preference"]["judge_prompt_key"] == "single-session-preference"
    assert items["q_abs_1"]["judge_prompt_key"] == "abstention"

    prompts = [call.messages[0]["content"] for call in run.judge.calls]
    for question_type, qid, question, answer in type_specs:
        template = qa_prompts.judge_template(
            "longmemeval",
            "official",
            question_type=question_type,
            abstention="_abs" in qid,
        )
        expected_prompt = template.format(question, answer, "synthetic answer")
        assert expected_prompt in prompts


def test_qa_budget_prompt_upper_bound_cjk_and_code() -> None:
    cjk = "汉字测试" * 25
    ascii_prompt = "a" * 400
    assert (
        qa_llm.prompt_token_upper_bound([{"role": "user", "content": cjk}])
        >= len(cjk.encode("utf-8")) + qa_llm.PROMPT_OVERHEAD_TOKENS
    )
    assert qa_llm.prompt_token_upper_bound([{"role": "user", "content": ascii_prompt}]) >= len(
        ascii_prompt.encode("utf-8")
    )
    assert qa_llm.prompt_token_upper_bound([{"role": "user", "content": ascii_prompt}]) > (
        len(ascii_prompt) // 4
    )
    code = "def f(x):\n    return {'k': [1, 2, 3]}  # 注释\n"
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": code},
    ]
    expected_bytes = (
        sum(
            len(message["content"].encode("utf-8"))
            + len(message["role"].encode("utf-8"))
            + qa_llm.PER_MESSAGE_OVERHEAD_TOKENS
            for message in messages
        )
        + qa_llm.PROMPT_OVERHEAD_TOKENS
    )
    assert qa_llm.prompt_token_upper_bound(messages) >= expected_bytes
    assert qa_llm.prompt_token_upper_bound(messages) > sum(len(m["content"]) for m in messages) // 4
    assert qa_llm.PER_MESSAGE_OVERHEAD_TOKENS == 16
    assert qa_llm.PROMPT_OVERHEAD_TOKENS == 16
    assert qa_llm.prompt_token_upper_bound([{"role": "user", "content": "abc"}]) == 16 + 3 + 4 + 16
    two_messages = [
        {"role": "system", "content": "ab"},
        {"role": "user", "content": "汉字"},
    ]
    assert qa_llm.prompt_token_upper_bound(two_messages) == (
        16 + (len(b"ab") + len(b"system") + 16) + (len("汉字".encode()) + len(b"user") + 16)
    )
    assert qa_llm.COMPLETION_UTF8_BYTES_BOUND_PER_TOKEN == 4
    assert qa_llm.completion_utf8_bytes_reserve(10) == 40
    assert qa_llm.completion_utf8_bytes_reserve(10) >= 10


def test_qa_preflight_cjk_budget_uses_byte_upper_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    from mnemoseed_local.eval.benchmarks import product_arm
    from mnemoseed_local.eval.benchmarks.longmemeval import SessionInput, Turn

    cjk_question = "问题" * 50
    cjk_text = "记忆" * 50
    cjk_answer = "答案" * 50
    entry = make_entry("q-cjk", cjk_question, [("s1", [("user", cjk_text)])], ["s1"])
    entry["answer"] = cjk_answer
    chunk_text = product_arm._product_chunk_texts(
        SessionInput(session_id="s1", turns=(Turn(role="user", content=cjk_text),))
    )[0]
    vectors = {
        cjk_question: [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        chunk_text: [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    }
    ns = make_qa_request(
        tmp_path,
        entries=[entry],
        top_k=10,
        top_k_cutoffs=(10,),
        max_tokens=10,
        answerer_price="1:1",
        judge_price="1:1",
    )
    answerer_prompt = qa_prompts.build_answerer_messages(cjk_question, chunk_text)[0]["content"]
    judge_prompt = qa_prompts.build_judge_messages(
        "longmemeval",
        "official",
        question=cjk_question,
        answer=cjk_answer,
        response="",
        question_type="single-session-user",
    )[0]["content"]
    legacy_tokens = (len(answerer_prompt) + 3) // 4 + (len(judge_prompt) + 3) // 4 + 10
    legacy_cost = legacy_tokens * 1.0 / 1_000_000.0 + 10 * 2 / 1_000_000.0
    new_answerer_input = qa_llm.prompt_token_upper_bound(
        qa_prompts.build_answerer_messages(cjk_question, chunk_text)
    )
    new_judge_input = qa_llm.prompt_token_upper_bound(
        qa_prompts.build_judge_messages(
            "longmemeval",
            "official",
            question=cjk_question,
            answer=cjk_answer,
            response="",
            question_type="single-session-user",
        )
    ) + qa_llm.completion_utf8_bytes_reserve(10)
    new_cost = ((new_answerer_input + 10) + (new_judge_input + 10)) * 1.0 / 1_000_000.0
    assert legacy_cost < new_cost
    budget = (legacy_cost + new_cost) / 2.0
    request = replace(ns.request, max_budget=budget)
    client_answerer = FakeLlm(_answerer_judge_handler)
    client_judge = FakeLlm(_answerer_judge_handler)
    with pytest.raises(BenchmarkError, match="budget"):
        qa.run_qa(
            request,
            embed_override=product_embed_override(vectors),
            answerer_client=client_answerer,
            judge_client=client_judge,
        )
    assert client_answerer.calls == []
    assert client_judge.calls == []
    assert not ns.out.exists()
    assert "qa_preflight" in capsys.readouterr().out


def test_qa_plan_calls_judge_input_includes_completion_reserve() -> None:
    from dataclasses import replace

    assert qa_llm.COMPLETION_UTF8_BYTES_BOUND_PER_TOKEN == 4
    assert qa_llm.completion_utf8_bytes_reserve(10) == 40
    request = SimpleNamespace(
        benchmark="longmemeval",
        judge_mode="answerer+judge",
        with_evidence=False,
    )
    question = qa.QaQuestion(
        qid="q-plan",
        question="where is alpha",
        answer="alpha answer",
        profile_id="qa-profile",
        unit_key="q-plan",
        clock=0.0,
        item_static={},
        question_type="single-session-user",
    )
    selection = qa.QaSelection(
        questions=(question,),
        units=(),
        sampling={},
        now_basis="fixed_run_clock",
    )
    retrievals = {"q-plan": qa.QaRetrieval(served_ids=("chunk-1",), contexts=("user: alpha marker",))}
    prompt_identity = {"name": "p", "version": "1", "source": "s", "sha256": "a" * 64}
    answerer_config = qa_llm.RoleConfig(
        role="answerer",
        provider="fake",
        base_url="https://example.invalid/v1",
        model="answerer",
        api_key_ref="env:QA_KEY",
        temperature=0.0,
        max_tokens=7,
        price=qa_llm.Price(input_per_mtok=1.0, output_per_mtok=0.0),
        prompt_identity=prompt_identity,
        seed=1,
    )
    judge_config = qa_llm.RoleConfig(
        role="judge",
        provider="fake",
        base_url="https://example.invalid/v1",
        model="judge",
        api_key_ref="env:QA_KEY",
        temperature=0.0,
        max_tokens=64,
        price=qa_llm.Price(input_per_mtok=3.0, output_per_mtok=0.0),
        prompt_identity=prompt_identity,
        seed=1,
    )
    total, planned = qa._plan_calls(
        request,
        selection,
        retrievals,
        (10,),
        {"answerer": answerer_config, "judge": judge_config},
        "official",
        do_answerer=True,
        do_judge=True,
    )
    assert planned == 2
    answerer_upper = qa_llm.prompt_token_upper_bound(
        qa_prompts.build_answerer_messages("where is alpha", "user: alpha marker")
    )
    judge_messages = qa_prompts.build_judge_messages(
        "longmemeval",
        "official",
        question="where is alpha",
        answer="alpha answer",
        response="",
        question_type="single-session-user",
    )
    answerer_reserve = qa_llm.completion_utf8_bytes_reserve(answerer_config.max_tokens)
    judge_upper_with_reserve = qa_llm.prompt_token_upper_bound(judge_messages) + answerer_reserve
    assert total == pytest.approx(
        qa_llm.planned_call_cost(answerer_config, answerer_upper)
        + qa_llm.planned_call_cost(judge_config, judge_upper_with_reserve)
    )
    assert total > (
        qa_llm.planned_call_cost(answerer_config, answerer_upper)
        + qa_llm.planned_call_cost(judge_config, qa_llm.prompt_token_upper_bound(judge_messages))
    )

    larger_answerer = replace(answerer_config, max_tokens=9)
    larger_total, larger_planned = qa._plan_calls(
        request,
        selection,
        retrievals,
        (10,),
        {"answerer": larger_answerer, "judge": judge_config},
        "official",
        do_answerer=True,
        do_judge=True,
    )
    assert larger_planned == 2
    assert qa_llm.planned_call_cost(larger_answerer, answerer_upper) == pytest.approx(
        qa_llm.planned_call_cost(answerer_config, answerer_upper)
    )
    reserve_delta = qa_llm.completion_utf8_bytes_reserve(9) - answerer_reserve
    assert reserve_delta > 0
    judge_input_unit_cost = judge_config.price.input_per_mtok / 1_000_000.0
    assert (larger_total - total) / judge_input_unit_cost == pytest.approx(reserve_delta)

    retrieval_request = SimpleNamespace(
        benchmark="longmemeval",
        judge_mode="retrieval-judge",
        with_evidence=False,
    )
    retrieval_total, retrieval_planned = qa._plan_calls(
        retrieval_request,
        selection,
        retrievals,
        (10,),
        {"answerer": answerer_config, "judge": judge_config},
        "official",
        do_answerer=False,
        do_judge=True,
    )
    retrieval_judge_messages = qa_prompts.build_judge_messages(
        "longmemeval",
        "official",
        question="where is alpha",
        answer="alpha answer",
        response="user: alpha marker",
        question_type="single-session-user",
    )
    retrieval_judge_upper = qa_llm.prompt_token_upper_bound(retrieval_judge_messages)
    assert retrieval_planned == 1
    assert retrieval_total == pytest.approx(qa_llm.planned_call_cost(judge_config, retrieval_judge_upper))
    assert retrieval_total < qa_llm.planned_call_cost(judge_config, retrieval_judge_upper + answerer_reserve)


def test_qa_in_call_budget_guards_pre_and_post(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from mnemoseed_local.eval.benchmarks.qa_llm import (
        CallRuntime,
        LlmResponse,
        Price,
        RoleConfig,
        prompt_token_upper_bound,
        worst_call_cost,
    )

    class ScriptedLlm:
        def __init__(self, responses: list[tuple[int, int]]) -> None:
            self.responses = responses
            self.calls: list[Any] = []

        def complete(self, call: Any) -> Any:
            self.calls.append(call)
            prompt_tokens, completion_tokens = self.responses[len(self.calls) - 1]
            return LlmResponse(text="ok", prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)

    def config(role: str) -> RoleConfig:
        return RoleConfig(
            role=role,
            provider="fake",
            base_url="https://example.invalid/v1",
            model="m",
            api_key_ref="env:KEY",
            temperature=0.0,
            max_tokens=1,
            price=Price(input_per_mtok=1.0, output_per_mtok=0.0),
            prompt_identity={"name": "n", "version": "1", "source": "s", "sha256": "a" * 64},
            seed=1,
        )

    messages = [{"role": "user", "content": "x" * 100}]
    worst_tokens = prompt_token_upper_bound(messages)
    worst_cost = worst_call_cost(config("answerer"), messages)
    assert worst_cost > 0.0
    # Pre-call guard: first call finishes within budget, but leaves less than worst-case for call 2.
    pre_budget = worst_cost * 1.5
    first_actual_tokens = int(worst_tokens * 1.2)
    pre_client = ScriptedLlm([(first_actual_tokens, 1), (1, 1)])
    runtime = CallRuntime(
        answerer=config("answerer"),
        judge=config("judge"),
        clients={"answerer": pre_client, "judge": ScriptedLlm([(1, 1)])},
        max_budget=pre_budget,
    )
    runtime.call("answerer", messages)
    assert runtime.spent_cost <= pre_budget
    with pytest.raises(BenchmarkError, match="max_budget exceeded before"):
        runtime.call("answerer", messages)
    assert len(pre_client.calls) == 1

    # Post-call guard: provider reports usage beyond the reserved worst case.
    post_budget = worst_cost * 1.5
    post_client = ScriptedLlm([(worst_tokens * 2, 1)])
    post_runtime = CallRuntime(
        answerer=config("answerer"),
        judge=config("judge"),
        clients={"answerer": post_client, "judge": ScriptedLlm([(1, 1)])},
        max_budget=post_budget,
    )
    with pytest.raises(BenchmarkError, match="max_budget exceeded"):
        post_runtime.call("answerer", messages)
    assert len(post_client.calls) == 1

    # Cumulative post-call guard: each call stays below max_budget, their sum does not.
    cumulative_price = Price(input_per_mtok=1_000_000.0, output_per_mtok=0.0)
    cumulative_config = replace(config("answerer"), price=cumulative_price)
    cumulative_worst = worst_call_cost(cumulative_config, messages)
    cumulative_budget = cumulative_worst * 2.25
    per_call_tokens = int(worst_tokens * 1.2)
    per_call_cost = cumulative_price.cost(per_call_tokens, 0)
    assert per_call_cost < cumulative_budget
    assert per_call_cost * 2.0 > cumulative_budget
    assert cumulative_budget - per_call_cost >= cumulative_worst
    cumulative_client = ScriptedLlm([(per_call_tokens, 0), (per_call_tokens, 0)])
    cumulative_runtime = CallRuntime(
        answerer=cumulative_config,
        judge=config("judge"),
        clients={"answerer": cumulative_client, "judge": ScriptedLlm([(0, 0)])},
        max_budget=cumulative_budget,
    )
    cumulative_runtime.call("answerer", messages)
    with pytest.raises(BenchmarkError, match="max_budget exceeded by answerer"):
        cumulative_runtime.call("answerer", messages)
    assert len(cumulative_client.calls) == 2
    assert cumulative_runtime.spent_cost == pytest.approx(per_call_cost * 2.0)

    # E2E post-call guard: no output or predictions file is written and no further call occurs.
    ns = make_qa_request(tmp_path / "e2e-post", answerer_price="1:0", judge_price="1:0")
    answerer = FakeLlm(_answerer_judge_handler, usage=(2_000_000, 0))
    judge = FakeLlm(_answerer_judge_handler)
    with pytest.raises(BenchmarkError, match="max_budget exceeded"):
        qa.run_qa(
            replace(ns.request, max_budget=1.0),
            embed_override=product_embed_override(r2_vectors()),
            answerer_client=answerer,
            judge_client=judge,
        )
    assert len(answerer.calls) == 1
    assert judge.calls == []
    assert not ns.out.exists()
    predictions_path = ns.out.with_name(f"{ns.out.name}.predictions.json")
    assert not predictions_path.exists()

    # E2E pre-call guard after a passing preflight.
    ns_pre = make_qa_request(tmp_path / "e2e-pre", answerer_price="1:0", judge_price="1:0")
    answerer_pre = FakeLlm(_answerer_judge_handler)
    judge_pre = FakeLlm(_answerer_judge_handler)
    monkeypatch.setattr(qa, "_plan_calls", lambda *args, **kwargs: (0.0, 1))
    with pytest.raises(BenchmarkError, match="max_budget exceeded before"):
        qa.run_qa(
            replace(ns_pre.request, max_budget=1e-9),
            embed_override=product_embed_override(r2_vectors()),
            answerer_client=answerer_pre,
            judge_client=judge_pre,
        )
    assert answerer_pre.calls == []
    assert judge_pre.calls == []
    assert not ns_pre.out.exists()
    assert not ns_pre.out.with_name(f"{ns_pre.out.name}.predictions.json").exists()


def test_qa_ingest_events_longmemeval_two_messages_per_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections import Counter

    from mnemoseed_local.eval.benchmarks import product_arm

    captured: list[tuple[str, dict[str, Any]]] = []
    original = product_arm._post_json

    def capturing(client: Any, path: str, payload: Any, *, expected: int) -> Any:
        captured.append((path, dict(payload)))
        return original(client, path, payload, expected=expected)

    monkeypatch.setattr(product_arm, "_post_json", capturing)
    entry = make_entry(
        "q-pairs",
        "where is alpha",
        [
            (
                "s1",
                [
                    ("user", "u1"),
                    ("assistant", "a1"),
                    ("user", "u2"),
                    ("assistant", "a2"),
                ],
            ),
            ("s2", [("user", "u3"), ("assistant", "a3")]),
        ],
        ["s1"],
        dates=["2023/05/10 (Wed) 10:00", "2023/05/11 (Thu) 11:00"],
    )
    one = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    two = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    three = [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    vectors = {
        "where is alpha": one,
        "user: u1\nassistant: a1": one,
        "user: u2\nassistant: a2": two,
        "user: u3\nassistant: a3": three,
    }
    run = run_qa_fake(tmp_path, entries=[entry], vectors=vectors, top_k=10, top_k_cutoffs=(10,))
    ingest = [payload for path, payload in captured if path == "/ingest"]
    ends = [payload for path, payload in captured if path == "/session/end"]
    assert [payload["content"]["text"] for payload in ingest] == ["u1", "a1", "u2", "a2", "u3", "a3"]
    assert [payload["event"] for payload in ingest] == [
        "user_prompt",
        "assistant_message",
        "user_prompt",
        "assistant_message",
        "user_prompt",
        "assistant_message",
    ]
    counts = Counter(payload["session_id"] for payload in ingest)
    assert sorted(counts.values()) == [2, 2, 2]
    assert len(ends) == 3
    assert {end["session_id"] for end in ends} == set(counts)
    first_ts = sorted({payload["ts"] for payload in ingest})
    assert len(first_ts) == 2
    assert all(payload["session_id"].startswith(payload["profile_id"] + "/") for payload in ingest)
    record = run.result["qa_protocol"]["ingest"]
    assert record["events"] == 6
    assert record["ingest_sessions"] == 3
    assert record["chunk_count"] == 3
    assert record["message_pairs"] == 3
    assert record["chunking"]["message_pair_size"] == 2
    assert record["chunking"]["observed_pair_sizes"] == [2]
    assert run.result["qa_protocol"]["chunking"]["observed_pair_sizes"] == [2]


def test_qa_ingest_events_locomo_speaker_prefix_role_timestamp_and_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from mnemoseed_local.eval.benchmarks import product_arm
    from mnemoseed_local.eval.benchmarks import qa as qa_module

    captured: list[tuple[str, dict[str, Any]]] = []
    original = product_arm._post_json

    def capturing(client: Any, path: str, payload: Any, *, expected: int) -> Any:
        captured.append((path, dict(payload)))
        return original(client, path, payload, expected=expected)

    monkeypatch.setattr(product_arm, "_post_json", capturing)
    sample = make_locomo_sample(
        "conv-ingest",
        [
            ("1:56 pm on 8 May, 2023", [("Alice", "D1:1", "alpha evidence"), ("Bob", "D1:2", "beta reply")]),
            ("10:00 am on 9 May, 2023", [("Alice", "D2:1", "gamma evidence")]),
        ],
        [make_locomo_qa("where is alpha", ["D1:1"], category=1)],
    )
    vectors = {
        "where is alpha": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: alpha evidence": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "assistant: Bob: beta reply": [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: gamma evidence": [0.6, 0.0, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0],
    }
    run = run_qa_fake(
        tmp_path,
        benchmark="locomo",
        samples=[sample],
        vectors=vectors,
        top_k=10,
        top_k_cutoffs=(10,),
    )
    ingest = [payload for path, payload in captured if path == "/ingest"]
    ends = [payload for path, payload in captured if path == "/session/end"]
    assert len(ingest) == 3
    assert len(ends) == 3
    assert [payload["content"]["text"] for payload in ingest] == [
        "Alice: alpha evidence",
        "Bob: beta reply",
        "Alice: gamma evidence",
    ]
    assert [payload["event"] for payload in ingest] == [
        "user_prompt",
        "assistant_message",
        "user_prompt",
    ]
    session_ts = {
        "Alice: alpha evidence": datetime(2023, 5, 8, 13, 56, tzinfo=UTC).timestamp(),
        "Bob: beta reply": datetime(2023, 5, 8, 13, 56, tzinfo=UTC).timestamp(),
        "Alice: gamma evidence": datetime(2023, 5, 9, 10, 0, tzinfo=UTC).timestamp(),
    }
    for payload in ingest:
        assert payload["ts"] == session_ts[payload["content"]["text"]]
        assert payload["session_id"].startswith(payload["profile_id"] + "/")
    assert {end["session_id"] for end in ends} == {payload["session_id"] for payload in ingest}
    for end, payload in zip(ends, ingest, strict=True):
        assert end["ts"] == payload["ts"]
        assert end["profile_id"] == payload["profile_id"]
    record = run.result["qa_protocol"]["ingest"]
    assert record["events"] == 3
    assert record["chunk_count"] == 3
    assert record["ingest_sessions"] == 3
    assert record["chunking"]["chunk_size"] == 1
    assert record["chunking"]["observed_events_per_chunk"] == [1]
    assert record["chunking"]["content_prefixed"] is True
    assert run.result["qa_protocol"]["chunking"]["content"] == "Speaker: text"
    assert run.result["qa_protocol"]["chunking"]["role_mapping"] == "speaker_a->user"
    predictions_doc = json.loads(Path(run.result["predictions_path"]).read_text(encoding="utf-8"))
    contexts = [entry["text"] for entry in predictions_doc["questions"][0]["contexts"]]
    assert len(contexts) == 3
    for text in contexts:
        assert "Alice: " in text or "Bob: " in text
    assert any("Alice: alpha evidence" in text for text in contexts)
    assert any("Bob: beta reply" in text for text in contexts)
    assert qa_module.QA_DEFAULT_CATEGORIES == (1, 2, 3, 4)


def test_qa_locomo_chunking_flags_blank_speaker_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from mnemoseed_local.eval.benchmarks import locomo

    doc = make_locomo_sample(
        "conv-blank-speaker",
        [
            (
                "1:56 pm on 8 May, 2023",
                [
                    ("Alice", "D1:1", "alpha evidence"),
                    ("placeholder", "D1:2", "unnamed line"),
                ],
            )
        ],
        [make_locomo_qa("where is alpha", ["D1:1"], category=1)],
    )
    parsed = locomo.parse_samples([doc])[0]
    session = parsed.sessions[0]
    dialogs = tuple(
        replace(dialog, speaker="") if dialog.dia_id == "D1:2" else dialog for dialog in session.dialogs
    )
    sample = replace(parsed, sessions=(replace(session, dialogs=dialogs),))
    assert doc["conversation"]["session_1"][1]["speaker"] == "placeholder"
    assert next(dialog for dialog in session.dialogs if dialog.dia_id == "D1:2").speaker == "placeholder"
    assert next(dialog for dialog in sample.sessions[0].dialogs if dialog.dia_id == "D1:2").speaker == ""
    monkeypatch.setattr(locomo, "load_samples", lambda _path: (sample,))
    run = run_qa_fake(
        tmp_path,
        benchmark="locomo",
        samples=[doc],
        top_k=10,
        top_k_cutoffs=(10,),
    )
    chunking = run.result["qa_protocol"]["chunking"]
    assert chunking["content_prefixed"] is False
    assert chunking["content"] == "invalid-speaker-label"
    assert run.result["qa_protocol"]["ingest"]["chunking"]["content_prefixed"] is False
    assert run.result["qa_protocol"]["ingest"]["chunking"]["content"] == "invalid-speaker-label"


def test_qa_locomo_chunking_flags_padded_speaker_label(tmp_path: Path) -> None:
    sample = make_locomo_sample(
        "conv-padded-speaker",
        [
            (
                "1:56 pm on 8 May, 2023",
                [
                    ("Alice", "D1:1", "alpha evidence"),
                    (" Alice ", "D1:2", "padded line"),
                ],
            )
        ],
        [make_locomo_qa("where is alpha", ["D1:1"], category=1)],
    )
    run = run_qa_fake(
        tmp_path,
        benchmark="locomo",
        samples=[sample],
        top_k=10,
        top_k_cutoffs=(10,),
    )
    chunking = run.result["qa_protocol"]["chunking"]
    assert chunking["content_prefixed"] is False
    assert chunking["content"] == "invalid-speaker-label"
    assert run.result["qa_protocol"]["ingest"]["chunking"]["content_prefixed"] is False
    assert run.result["qa_protocol"]["ingest"]["chunking"]["content"] == "invalid-speaker-label"


def test_qa_cutoff_context_slicing_10_20_50_200_and_wrong_verdict(tmp_path: Path) -> None:
    from mnemoseed_local.eval.benchmarks import product_arm
    from mnemoseed_local.eval.benchmarks.longmemeval import SessionInput, Turn

    sessions = [(f"s{i:02d}", [("user", f"needle {i:02d}")]) for i in range(55)]
    entry = make_entry("q-slice", "find the needle", sessions, ["s00"])
    dimension = 64
    query = [0.0] * dimension
    query[0] = 1.0
    vectors: dict[str, list[float]] = {"find the needle": query}
    for i in range(55):
        sim = 0.90 - 0.012 * i
        residual = (1.0 - sim * sim) ** 0.5
        vector = [0.0] * dimension
        vector[0] = sim
        vector[i + 1] = residual
        chunk_text = product_arm._product_chunk_texts(
            SessionInput(
                session_id=f"s{i:02d}",
                turns=(Turn(role="user", content=f"needle {i:02d}"),),
            )
        )[0]
        vectors[chunk_text] = vector
    answerer = FakeLlm(_answerer_judge_handler)
    judge = FakeLlm(_answerer_judge_handler)
    run = run_qa_fake(
        tmp_path / "slicing",
        entries=[entry],
        vectors=vectors,
        embed_dimension=dimension,
        arm="qa-protocol",
        answerer=answerer,
        judge=judge,
    )
    assert run.result["cutoffs"] == [10, 20, 50, 200]
    prompts = [call.messages[0]["content"] for call in answerer.calls]
    assert len(prompts) == 4
    contexts = ["\n\n".join(f"user: needle {i:02d}" for i in range(count)) for count in (10, 20, 50, 55)]
    for prompt, (cutoff, context) in zip(prompts, zip((10, 20, 50, 200), contexts, strict=True), strict=True):
        expected = qa_prompts.build_answerer_messages("find the needle", context)[0]["content"]
        assert prompt == expected
        if cutoff < 55:
            assert f"user: needle {cutoff:02d}" not in prompt
        if cutoff == 200:
            assert "user: needle 54" in prompt
    assert len(set(prompts)) == 4

    judge_retrieval = FakeLlm(_answerer_judge_handler)
    answerer_retrieval = FakeLlm(_answerer_judge_handler)
    retrieval_run = run_qa_fake(
        tmp_path / "retrieval-slicing",
        entries=[entry],
        vectors=vectors,
        embed_dimension=dimension,
        arm="qa-protocol",
        judge_mode="retrieval-judge",
        answerer=answerer_retrieval,
        judge=judge_retrieval,
    )
    assert answerer_retrieval.calls == []
    judge_prompts = [call.messages[0]["content"] for call in judge_retrieval.calls]
    assert len(judge_prompts) == 4
    for prompt, (cutoff, context) in zip(
        judge_prompts, zip((10, 20, 50, 200), contexts, strict=True), strict=True
    ):
        expected = qa_prompts.build_judge_messages(
            "longmemeval",
            "official",
            question="find the needle",
            answer="synthetic answer",
            response=context,
            question_type="single-session-user",
        )[0]["content"]
        assert prompt == expected
        if cutoff < 55:
            assert f"user: needle {cutoff:02d}" not in prompt
    assert len(set(judge_prompts)) == 4
    schema.validate_result(retrieval_run.result)


def test_qa_wrong_verdict_e2e_aggregates(tmp_path: Path) -> None:
    entries = [
        make_entry("q-alpha", "where is alpha", [("s1", [("user", "alpha marker")])], ["s1"]),
        make_entry("q-beta", "where is beta", [("s2", [("user", "beta marker")])], ["s2"]),
    ]
    one = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    vectors = {
        "where is alpha": one,
        "user: alpha marker": one,
        "where is beta": one,
        "user: beta marker": one,
    }

    def judge_handler(call: Any) -> str:
        if call.purpose == "answerer":
            return "synthetic answer"
        return "no" if "where is alpha" in call.messages[0]["content"] else "yes"

    judge = FakeLlm(judge_handler)
    run = run_qa_fake(tmp_path, entries=entries, vectors=vectors, judge=judge, top_k_cutoffs=(10,))
    result = run.result
    items = {item["qid"]: item for item in result["items"]}
    assert items["q-alpha"]["metrics"]["accuracy@10"] == 0.0
    assert items["q-alpha"]["answers"]["10"]["judge"]["verdict"] == "WRONG"
    assert items["q-beta"]["metrics"]["accuracy@10"] == 1.0
    assert items["q-beta"]["answers"]["10"]["judge"]["verdict"] == "CORRECT"
    overall = result["aggregates"]["overall"]
    assert overall["accuracy@10"] == 0.5
    cutoff = result["aggregates"]["per_cutoff"]["10"]
    assert cutoff == {"n": 2, "accuracy": 0.5, "correct": 1, "wrong": 1, "unjudged": 0}


def test_qa_per_question_and_per_conversation_isolation_no_cross_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemoseed_local.eval.benchmarks import product_arm

    captured: list[tuple[str, dict[str, Any]]] = []
    original = product_arm._post_json

    def capturing(client: Any, path: str, payload: Any, *, expected: int) -> Any:
        captured.append((path, dict(payload)))
        return original(client, path, payload, expected=expected)

    monkeypatch.setattr(product_arm, "_post_json", capturing)
    cross = [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    reverse_cross = [0.6, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    entries = [
        make_entry("q1", "question one", [("s1", [("user", "alpha_marker")])], ["s1"]),
        make_entry("q2", "question two", [("s2", [("user", "beta_marker")])], ["s2"]),
    ]
    vectors = {
        "question one": cross,
        "user: alpha_marker": cross,
        "question two": reverse_cross,
        "user: beta_marker": reverse_cross,
    }
    run = run_qa_fake(
        tmp_path / "lme-isolation",
        entries=entries,
        vectors=vectors,
        top_k=10,
        top_k_cutoffs=(10,),
    )
    result = run.result
    profiles = result["qa_protocol"]["profiles"]
    assert profiles["count"] == 2
    assert len(set(profiles["ids"])) == 2
    ingest_events = [payload for path, payload in captured if path == "/ingest"]
    assert len({payload["profile_id"] for payload in ingest_events}) == 2
    prompts = [call.messages[0]["content"] for call in run.answerer.calls]
    one_prompts = [prompt for prompt in prompts if "question one" in prompt]
    two_prompts = [prompt for prompt in prompts if "question two" in prompt]
    assert one_prompts and two_prompts
    assert all("alpha_marker" in prompt and "beta_marker" not in prompt for prompt in one_prompts)
    assert all("beta_marker" in prompt and "alpha_marker" not in prompt for prompt in two_prompts)
    predictions_doc = json.loads(Path(result["predictions_path"]).read_text(encoding="utf-8"))
    contexts_by_qid = {
        entry["qid"]: [context["text"] for context in entry["contexts"]]
        for entry in predictions_doc["questions"]
    }
    assert all("beta_marker" not in text for text in contexts_by_qid["q1"])
    assert all("alpha_marker" not in text for text in contexts_by_qid["q2"])

    captured.clear()
    samples = [
        make_locomo_sample(
            "conv-a",
            [("1:56 pm on 8 May, 2023", [("Alice", "D1:1", "alpha_sample_marker")])],
            [make_locomo_qa("locomo question one", ["D1:1"], category=1)],
        ),
        make_locomo_sample(
            "conv-b",
            [("1:56 pm on 8 May, 2023", [("Alice", "D1:1", "beta_sample_marker")])],
            [make_locomo_qa("locomo question two", ["D1:1"], category=1)],
        ),
    ]
    locomo_vectors = {
        "locomo question one": cross,
        "user: Alice: alpha_sample_marker": cross,
        "locomo question two": reverse_cross,
        "user: Alice: beta_sample_marker": reverse_cross,
    }
    locomo_run = run_qa_fake(
        tmp_path / "locomo-isolation",
        benchmark="locomo",
        samples=samples,
        vectors=locomo_vectors,
        top_k=10,
        top_k_cutoffs=(10,),
    )
    locomo = locomo_run.result
    assert locomo["qa_protocol"]["isolation_unit"] == "per_conversation"
    assert locomo["qa_protocol"]["profiles"]["count"] == 2
    assert len(set(locomo["qa_protocol"]["profiles"]["ids"])) == 2
    locomo_events = [payload for path, payload in captured if path == "/ingest"]
    assert len({payload["profile_id"] for payload in locomo_events}) == 2
    locomo_prompts = [call.messages[0]["content"] for call in locomo_run.answerer.calls]
    first = [prompt for prompt in locomo_prompts if "locomo question one" in prompt]
    second = [prompt for prompt in locomo_prompts if "locomo question two" in prompt]
    assert first and second
    assert all("alpha_sample_marker" in prompt and "beta_sample_marker" not in prompt for prompt in first)
    assert all("beta_sample_marker" in prompt and "alpha_sample_marker" not in prompt for prompt in second)
    locomo_doc = json.loads(Path(locomo["predictions_path"]).read_text(encoding="utf-8"))
    contexts = {
        entry["qid"]: [context["text"] for context in entry["contexts"]] for entry in locomo_doc["questions"]
    }
    assert all("beta_sample_marker" not in text for text in contexts["conv-a:q0"])
    assert all("alpha_sample_marker" not in text for text in contexts["conv-b:q0"])


def test_qa_evaluate_only_digest_refusal_every_config_dimension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    base = run_qa_fake(tmp_path / "lme-base", predict_only=True)
    predictions_path = Path(base.result["predictions_path"])
    lme_changes: dict[str, dict[str, Any]] = {
        "provider": {"provider": "other-provider"},
        "base_url": {"base_url": "https://other.example/v1"},
        "arm": {"arm": "qa-protocol"},
        "judge_mode": {"judge_mode": "retrieval-judge"},
        "temperature": {"temperature": 0.5},
        "max_tokens": {"max_tokens": 32},
        "per_type": {"per_type": 4},
        "seed": {"seed": 7},
        "all_questions": {"all_questions": True},
        "code_revision": {"code_revision": "different-code"},
        "top_k": {"top_k": 50},
        "cutoffs": {"top_k_cutoffs": (10, 20, 50)},
        "answerer_model": {"answerer_model": "other-answerer"},
        "judge_model": {"judge_model": "other-judge"},
    }
    for label, change in lme_changes.items():
        request = replace(
            base.request,
            evaluate_only=True,
            predict_only=False,
            predictions_path=predictions_path,
            out_path=tmp_path / f"eval-lme-{label}.jsonl",
            model_cache_dir=None,
            **change,
        )
        client = FakeLlm(_answerer_judge_handler)
        with pytest.raises(BenchmarkError, match="digest mismatch|mismatch"):
            qa.run_qa(request, answerer_client=client, judge_client=FakeLlm(_answerer_judge_handler))
        assert client.calls == []
        assert not (tmp_path / f"eval-lme-{label}.jsonl").exists()

    base_locomo = run_qa_fake(tmp_path / "loco-base", benchmark="locomo", predict_only=True)
    locomo_predictions = Path(base_locomo.result["predictions_path"])
    locomo_changes: dict[str, dict[str, Any]] = {
        "with_evidence": {"with_evidence": True},
        "categories": {"categories": (1, 2, 3)},
        "arm": {"arm": "qa-protocol"},
        "judge_mode": {"judge_mode": "retrieval-judge"},
        "provider": {"provider": "other-provider"},
        "base_url": {"base_url": "https://other.example/v1"},
        "per_type": {"per_type": 1},
        "seed": {"seed": 7},
        "code_revision": {"code_revision": "different-code"},
        "top_k": {"top_k": 50},
        "cutoffs": {"top_k_cutoffs": (10, 20)},
        "answerer_model": {"answerer_model": "other-answerer"},
        "judge_model": {"judge_model": "other-judge"},
    }
    for label, change in locomo_changes.items():
        request = replace(
            base_locomo.request,
            evaluate_only=True,
            predict_only=False,
            predictions_path=locomo_predictions,
            out_path=tmp_path / f"eval-loco-{label}.jsonl",
            model_cache_dir=None,
            **change,
        )
        client = FakeLlm(_answerer_judge_handler)
        with pytest.raises(BenchmarkError, match="digest mismatch|mismatch"):
            qa.run_qa(request, answerer_client=client, judge_client=FakeLlm(_answerer_judge_handler))
        assert client.calls == []

    def prompt_change_evaluate() -> None:
        monkeypatch.setitem(
            qa_prompts.LONGMEMEVAL_OFFICIAL_TEMPLATES,
            "default",
            "changed official template {} {} {}",
        )
        request = replace(
            base.request,
            evaluate_only=True,
            predict_only=False,
            predictions_path=predictions_path,
            out_path=tmp_path / "eval-lme-prompt.jsonl",
            model_cache_dir=None,
        )
        client = FakeLlm(_answerer_judge_handler)
        with pytest.raises(BenchmarkError, match="digest mismatch|mismatch"):
            qa.run_qa(request, answerer_client=client, judge_client=FakeLlm(_answerer_judge_handler))
        assert client.calls == []

    prompt_change_evaluate()


def test_qa_evaluate_only_verifies_digest_before_api_key_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    base = run_qa_fake(tmp_path / "predict-base", predict_only=True)
    predictions_path = Path(base.result["predictions_path"])
    monkeypatch.delenv(QA_KEY_ENV, raising=False)
    mismatched = replace(
        base.request,
        evaluate_only=True,
        predict_only=False,
        predictions_path=predictions_path,
        out_path=tmp_path / "eval-mismatch.jsonl",
        answerer_model="other-answerer",
        model_cache_dir=None,
    )
    with pytest.raises(BenchmarkError, match="digest mismatch"):
        qa.run_qa(mismatched)
    matching = replace(
        base.request,
        evaluate_only=True,
        predict_only=False,
        predictions_path=predictions_path,
        out_path=tmp_path / "eval-matching.jsonl",
        model_cache_dir=None,
    )
    with pytest.raises(BenchmarkError, match="not set"):
        qa.run_qa(matching)


def test_qa_evaluate_only_records_stored_and_regenerated_answer_digests(tmp_path: Path) -> None:
    from dataclasses import replace

    def predict_answerer(call: Any) -> str:
        return "stored prediction answer" if call.purpose == "answerer" else "yes"

    first_answerer = FakeLlm(predict_answerer)
    first_judge = FakeLlm(predict_answerer)
    predict_run = run_qa_fake(
        tmp_path,
        answerer=first_answerer,
        judge=first_judge,
        predict_only=True,
    )
    predicted = predict_run.result
    predictions_path = Path(predicted["predictions_path"])
    stored_bytes = predictions_path.read_bytes()
    stored_answers = json.loads(stored_bytes.decode("utf-8"))["questions"][0]["answers"]["10"][
        "predicted_answer"
    ]
    assert stored_answers == "stored prediction answer"
    assert predicted["evaluated_answers_digest"] == schema.qa_evaluated_answers_digest(predicted["items"])
    assert predicted["predictions_digest"] != predicted["evaluated_answers_digest"]

    def evaluate_answerer(call: Any) -> str:
        return "regenerated evaluate answer"

    def evaluate_judge(call: Any) -> str:
        return "yes"

    evaluate_answerer_client = FakeLlm(evaluate_answerer)
    evaluate_judge_client = FakeLlm(evaluate_judge)
    evaluate_request = replace(
        predict_run.request,
        evaluate_only=True,
        predict_only=False,
        predictions_path=predictions_path,
        out_path=tmp_path / "evaluated.jsonl",
        model_cache_dir=None,
    )
    evaluated = qa.run_qa(
        evaluate_request,
        answerer_client=evaluate_answerer_client,
        judge_client=evaluate_judge_client,
    )
    assert predictions_path.read_bytes() == stored_bytes
    assert evaluated["predictions_digest"] == predicted["predictions_digest"]
    assert evaluated["stage"] == "evaluate"
    for item in evaluated["items"]:
        assert item["answers"]["10"]["predicted_answer"] == "regenerated evaluate answer"
    assert evaluated["evaluated_answers_digest"] == schema.qa_evaluated_answers_digest(evaluated["items"])
    assert evaluated["evaluated_answers_digest"] != evaluated["predictions_digest"]
    assert evaluated["evaluated_answers_digest"] != predicted["evaluated_answers_digest"]
    assert "stored predictions artifact digest" in evaluated["qa_protocol"]["digests"]["predictions_digest"]
    schema.validate_result(evaluated)


def test_qa_schema_cross_field_invariants(tmp_path: Path) -> None:
    import copy

    result = run_qa_fake(tmp_path).result
    schema.validate_result(result)

    def rejects(mutator: Any) -> None:
        doc = copy.deepcopy(result)
        mutator(doc)
        with pytest.raises(ResultSchemaError):
            schema.validate_result(doc)

    rejects(lambda d: d.__setitem__("arm", "bogus"))
    rejects(lambda d: d.__setitem__("non_product", True))
    rejects(lambda d: d["retrieval_params"].__setitem__("non_product", True))
    rejects(lambda d: d["retrieval_params"].__setitem__("top_k", 200))
    rejects(lambda d: d["retrieval_params"].__setitem__("effective_top_k", 50))
    rejects(lambda d: d["retrieval_params"].__setitem__("requested_top_k", 50))
    rejects(lambda d: d["retrieval_params"].__setitem__("top_k_limit", None))
    rejects(lambda d: d["retrieval_params"].__setitem__("top_k_deviation", None))
    rejects(lambda d: d["retrieval_params"]["top_k_deviation"].__setitem__("reason", ""))
    rejects(lambda d: d["retrieval_params"].__setitem__("cutoff_deviations", []))
    rejects(lambda d: d["retrieval_params"].__setitem__("cutoffs", [10, 20]))
    rejects(lambda d: d.__setitem__("comparability", "mem0-comparable"))
    rejects(lambda d: d.__setitem__("arm", "qa-mem0-comparable"))
    rejects(lambda d: d["answerer_config"].__setitem__("key_ref", "raw-key"))
    rejects(lambda d: d["answerer_config"].__setitem__("key_ref", "env:bad-name"))
    rejects(lambda d: d["answerer_config"].__setitem__("key_ref_kind", "file"))
    rejects(lambda d: d["judge_config"].__setitem__("base_url", "http://remote.example/v1"))
    rejects(lambda d: d.__setitem__("limit", 1))
    rejects(lambda d: d["budget"].__setitem__("estimated_cost_usd", 2000.0))
    rejects(lambda d: d["budget"].__setitem__("spent_cost_usd", 2000.0))
    rejects(lambda d: d["items"][0].__setitem__("empty_response", True))
    rejects(lambda d: d["items"][0].__setitem__("floor_dropped", -1))
    rejects(lambda d: d["items"][0].__setitem__("judge_prompt_key", "abstention"))
    rejects(lambda d: d["aggregates"]["overall"].__setitem__("empty_response_rate", 1.0))
    rejects(lambda d: d["aggregates"]["overall"].__setitem__("floor_dropped", 99))
    rejects(lambda d: d["aggregates"]["overall"].__setitem__("returned_count_mean", 999.0))
    rejects(
        lambda d: d["aggregates"]["per_type"].__setitem__("dummy", copy.deepcopy(d["aggregates"]["overall"]))
    )
    rejects(lambda d: d.__setitem__("evaluated_answers_digest", "0" * 64))
    rejects(lambda d: d["judge_prompts"]["temporal-reasoning"].__setitem__("sha256", "0" * 64))
    rejects(
        lambda d: d["judge_prompts"].__setitem__("abstention", copy.deepcopy(d["judge_prompts"]["default"]))
    )
    rejects(lambda d: d["judge_prompts"]["abstention"].__setitem__("version", "wrong"))
    rejects(lambda d: d["judge_prompts"].pop("default"))
    rejects(lambda d: d["judge_prompt"].__setitem__("sha256", "0" * 64))


def test_qa_http_llm_client_and_api_key_success_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    monkeypatch.setenv("MNEMOSEED_QA_TEST_KEY", "secret-value")
    assert qa_llm.resolve_api_key("env:MNEMOSEED_QA_TEST_KEY") == "secret-value"
    monkeypatch.delenv("MNEMOSEED_QA_TEST_KEY")
    with pytest.raises(BenchmarkError, match="not set"):
        qa_llm.resolve_api_key("env:MNEMOSEED_QA_TEST_KEY")
    with pytest.raises(BenchmarkError):
        qa_llm.resolve_api_key("raw-secret")

    captured: dict[str, Any] = {}

    class FakeResponse:
        def __init__(self, body: Any, status_error: bool = False) -> None:
            self.body = body
            self.status_error = status_error

        def raise_for_status(self) -> None:
            if self.status_error:
                raise RuntimeError("http 500")

        def json(self) -> Any:
            return self.body

    def fake_post(url: str, *, json: Any, headers: Any, timeout: Any) -> Any:
        captured.update({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return FakeResponse(
            {
                "choices": [{"message": {"content": "yes"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    client = qa_llm.HttpLlmClient(base_url="https://api.example.invalid/v1/", api_key="explicit-key")
    call = qa_llm.LlmCall(
        purpose="judge",
        model="judge-model",
        messages=({"role": "user", "content": "hello"},),
        temperature=0.25,
        max_tokens=10,
        seed=7,
    )
    response = client.complete(call)
    assert captured["url"] == "https://api.example.invalid/v1/chat/completions"
    assert captured["headers"] == {"Authorization": "Bearer explicit-key"}
    assert captured["json"] == {
        "model": "judge-model",
        "messages": [{"role": "user", "content": "hello"}],
        "temperature": 0.25,
        "max_tokens": 10,
        "seed": 7,
    }
    assert response == qa_llm.LlmResponse(text="yes", prompt_tokens=12, completion_tokens=3)

    def response_with(body: Any, *, status_error: bool = False) -> Any:
        return lambda *args, **kwargs: FakeResponse(body, status_error=status_error)

    monkeypatch.setattr(httpx, "post", response_with({"choices": [{"message": {"content": "yes"}}]}))
    with pytest.raises(BenchmarkError, match="usage"):
        client.complete(call)
    monkeypatch.setattr(
        httpx,
        "post",
        response_with({"choices": [{"message": {"content": "yes"}}], "usage": {"prompt_tokens": 1}}),
    )
    with pytest.raises(BenchmarkError, match="usage"):
        client.complete(call)
    monkeypatch.setattr(
        httpx,
        "post",
        response_with({"usage": {"prompt_tokens": 1, "completion_tokens": 1}}),
    )
    with pytest.raises(BenchmarkError, match="choices"):
        client.complete(call)
    monkeypatch.setattr(
        httpx,
        "post",
        response_with(
            {
                "choices": [{"message": {"content": "yes"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
            status_error=True,
        ),
    )
    with pytest.raises(BenchmarkError, match="LLM provider call failed"):
        client.complete(call)


def test_qa_empty_retrieval_and_aggregates_empty_floor_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemoseed_local.eval.benchmarks import product_arm

    captured: list[tuple[str, dict[str, Any]]] = []
    original = product_arm._post_json

    def capturing(client: Any, path: str, payload: Any, *, expected: int) -> Any:
        captured.append((path, dict(payload)))
        return original(client, path, payload, expected=expected)

    monkeypatch.setattr(product_arm, "_post_json", capturing)
    entries = [
        make_entry("q-hit", "matched question", [("s1", [("user", "matched marker")])], ["s1"]),
        make_entry("q-empty", "empty question", [("s2", [("user", "empty marker")])], ["s2"]),
    ]
    hit_vec = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    orth_vec = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    vectors = {
        "matched question": hit_vec,
        "user: matched marker": hit_vec,
        "empty question": orth_vec,
        "user: empty marker": hit_vec,
    }
    answerer = FakeLlm(_answerer_judge_handler)
    run = run_qa_fake(
        tmp_path,
        entries=entries,
        vectors=vectors,
        top_k=10,
        top_k_cutoffs=(10,),
        answerer=answerer,
    )
    result = run.result
    items = {item["qid"]: item for item in result["items"]}
    assert items["q-hit"]["empty_response"] is False
    assert items["q-empty"]["empty_response"] is True
    assert items["q-empty"]["served_ids"] == []
    assert items["q-empty"]["floor_dropped"] >= 0
    overall = result["aggregates"]["overall"]
    assert overall["empty_response_rate"] == 0.5
    assert overall["floor_dropped"] == sum(item["floor_dropped"] for item in result["items"])
    assert overall["returned_count_mean"] == 1.0 / 2.0
    assert set(overall) >= {
        "n",
        "tokens_used",
        "empty_response_rate",
        "floor_dropped",
        "returned_count_mean",
        "accuracy@10",
    }
    per_type = result["aggregates"]["per_type"]
    for cell in per_type.values():
        assert "empty_response_rate" in cell
        assert "floor_dropped" in cell
    empty_prompts = [
        call.messages[0]["content"]
        for call in answerer.calls
        if "empty question" in call.messages[0]["content"]
    ]
    assert empty_prompts
    assert all("(no retrieved context)" in prompt for prompt in empty_prompts)
    assert all("matched marker" not in prompt and "empty marker" not in prompt for prompt in empty_prompts)
    schema.validate_result(result)


def test_qa_cli_categories_default_split_rejection_and_qa_clients_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dataclasses import replace

    parser = cli.build_parser()
    args = parser.parse_args(["run", "--dataset-path", "data.json", "--out", "out.jsonl"])
    expected_categories = ",".join(str(value) for value in qa.QA_DEFAULT_CATEGORIES)
    assert args.categories == expected_categories
    assert cli._parse_categories(args.categories) == qa.QA_DEFAULT_CATEGORIES
    assert args.split is None
    ns = make_qa_request(tmp_path)
    with pytest.raises(BenchmarkError, match="split"):
        qa.run_qa(
            replace(ns.request, split="dev"),
            answerer_client=FakeLlm(_answerer_judge_handler),
            judge_client=FakeLlm(_answerer_judge_handler),
        )
    code = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "qa",
            "--provider",
            "fake-provider",
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--api-key-ref",
            f"env:{QA_KEY_ENV}",
            "--answerer-model",
            "fake-answerer",
            "--judge-model",
            "fake-judge",
            "--max-budget",
            "1000",
            "--approver",
            "test-approver",
            "--answerer-price",
            "1:2",
            "--judge-price",
            "1:2",
            "--split",
            "dev",
            "--dataset-path",
            str(ns.fixture.dataset_path),
            "--manifest",
            str(ns.fixture.manifest_path),
            "--out",
            str(tmp_path / "split-out.jsonl"),
        ]
    )
    assert code == 1
    assert "split" in capsys.readouterr().err

    bad_clients = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "qa",
            "--provider",
            "fake-provider",
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--api-key-ref",
            f"env:{QA_KEY_ENV}",
            "--answerer-model",
            "fake-answerer",
            "--judge-model",
            "fake-judge",
            "--max-budget",
            "1000",
            "--approver",
            "test-approver",
            "--answerer-price",
            "1:2",
            "--judge-price",
            "1:2",
            "--dataset-path",
            str(ns.fixture.dataset_path),
            "--manifest",
            str(ns.fixture.manifest_path),
            "--out",
            str(tmp_path / "clients-out.jsonl"),
        ],
        qa_clients=["not-a-dict"],
    )
    assert bad_clients == 1
    assert "qa_clients" in capsys.readouterr().err

    unknown_role = cli.main(
        [
            "run",
            "--benchmark",
            "longmemeval",
            "--mode",
            "qa",
            "--provider",
            "fake-provider",
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--api-key-ref",
            f"env:{QA_KEY_ENV}",
            "--answerer-model",
            "fake-answerer",
            "--judge-model",
            "fake-judge",
            "--max-budget",
            "1000",
            "--approver",
            "test-approver",
            "--answerer-price",
            "1:2",
            "--judge-price",
            "1:2",
            "--dataset-path",
            str(ns.fixture.dataset_path),
            "--manifest",
            str(ns.fixture.manifest_path),
            "--out",
            str(tmp_path / "clients2-out.jsonl"),
        ],
        qa_clients={"other": FakeLlm(_answerer_judge_handler)},
    )
    assert unknown_role == 1
    assert "qa_clients" in capsys.readouterr().err

    remote_http = replace(ns.request, base_url="http://remote.example/v1")
    with pytest.raises(BenchmarkError, match="base_url"):
        qa.run_qa(
            remote_http,
            answerer_client=FakeLlm(_answerer_judge_handler),
            judge_client=FakeLlm(_answerer_judge_handler),
        )
    qa._validate_explicit_runtime(replace(ns.request, base_url="https://remote.example/v1"))

"""Mode Q: optional end-to-end QA accuracy for LongMemEval and LoCoMo."""

from __future__ import annotations

import json
import math
import random
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mnemoseed_local.eval.benchmarks import (
    cost,
    journal,
    locomo,
    locomo_product,
    longmemeval,
    product_arm,
    qa_llm,
    qa_prompts,
    schema,
    telemetry,
)
from mnemoseed_local.eval.benchmarks.clock import FIXED_NOW_EPOCH
from mnemoseed_local.eval.benchmarks.datasets import (
    DEFAULT_MANIFEST_PATH,
    VerifiedDataset,
    verify_dataset,
)
from mnemoseed_local.eval.benchmarks.errors import (
    BenchmarkError,
    DatasetError,
    UnsupportedBenchmarkError,
)
from mnemoseed_local.eval.benchmarks.hashing import canonical_json, sha256_text
from mnemoseed_local.eval.benchmarks.isolation import (
    allocate_bench_port,
    assert_bench_port,
    default_live_home,
    pin_bench_config,
    validate_bench_output,
    validate_bench_temp_root,
)
from mnemoseed_local.eval.benchmarks.models import EmbedderIdentity, seed_model_files
from mnemoseed_local.eval.benchmarks.runner import default_temp_root, resolve_model_cache
from mnemoseed_local.eval.realcorpus_recall.manifest import tested_code_revision
from mnemoseed_local.eval.realcorpus_recall.neutral import writable_state_digest
from mnemoseed_local.storage.ports import ChunkFilter

QA_ARM_PRODUCT = "qa-product"
QA_ARM_PROTOCOL = "qa-protocol"
QA_ARM_MEM0_COMPARABLE = "qa-mem0-comparable"
QA_ARMS = (QA_ARM_PRODUCT, QA_ARM_PROTOCOL, QA_ARM_MEM0_COMPARABLE)
QA_DEFAULT_TOP_K = 200
QA_DEFAULT_CUTOFFS = (10, 20, 50, 200)
PRODUCT_RECALL_TOP_K_LIMIT = schema.PRODUCT_RECALL_TOP_K_LIMIT
QA_DEFAULT_PER_TYPE = 5
QA_DEFAULT_SEED = 42
QA_DEFAULT_CATEGORIES = (1, 2, 3, 4)
PREDICTIONS_SCHEMA = "mnemoseed.qa-predictions/1"
REFERENCE_PROTOCOL_QA = {
    "longmemeval": "mem0-qa-longmemeval@4b61c5d",
    "locomo": "mem0-qa-locomo@4b61c5d",
}
REFERENCE_EMBEDDER_QA = "not_applicable_mode_q"
JUDGE_MODES = ("answerer+judge", "retrieval-judge")


@dataclass(frozen=True)
class QaRequest:
    dataset_path: Path
    out_path: Path
    manifest_path: Path = DEFAULT_MANIFEST_PATH
    benchmark: str = "longmemeval"
    arm: str = QA_ARM_PRODUCT
    split: str = "full"
    limit: int | None = None
    temp_root: Path | None = None
    model_cache_dir: Path | None = None
    live_home: Path | None = None
    code_revision: str | None = None
    provider: str | None = None
    base_url: str | None = None
    api_key_ref: str | None = None
    answerer_model: str | None = None
    judge_model: str | None = None
    temperature: float = 0.0
    max_tokens: int = 512
    max_budget: float | None = None
    approver: str | None = None
    answerer_price: str | None = None
    judge_price: str | None = None
    top_k: int | None = None
    top_k_cutoffs: tuple[int, ...] | None = None
    predict_only: bool = False
    evaluate_only: bool = False
    predictions_path: Path | None = None
    judge_mode: str = "answerer+judge"
    judge_prompt: str | None = None
    per_type: int = QA_DEFAULT_PER_TYPE
    seed: int = QA_DEFAULT_SEED
    all_questions: bool = False
    categories: tuple[int, ...] = QA_DEFAULT_CATEGORIES
    with_evidence: bool = False


@dataclass(frozen=True)
class QaIngestUnit:
    unit_key: str
    profile_id: str
    events: tuple[dict[str, Any], ...]
    session_ends: tuple[dict[str, Any], ...]
    message_pairs: int
    source_sessions: int
    timestamps: tuple[float, ...]
    ts_basis: str
    chunking: Mapping[str, Any]


@dataclass(frozen=True)
class QaQuestion:
    qid: str
    question: str
    answer: str
    profile_id: str
    unit_key: str
    clock: float
    item_static: Mapping[str, Any]
    evidence: tuple[str, ...] = ()
    question_type: str | None = None
    abstention: bool = False


@dataclass(frozen=True)
class QaSelection:
    questions: tuple[QaQuestion, ...]
    units: tuple[QaIngestUnit, ...]
    sampling: dict[str, Any]
    now_basis: str


@dataclass(frozen=True)
class QaRetrieval:
    served_ids: tuple[str, ...]
    contexts: tuple[str, ...]
    floor_dropped: int = 0
    tokens_used: int | None = None


@dataclass(frozen=True)
class QaRetrievalRun:
    retrievals: dict[str, QaRetrieval]
    ingest_record: dict[str, Any]
    identity: EmbedderIdentity
    fusion_weights_digest: str | None
    now_basis: str


@dataclass(frozen=True)
class _Plan:
    requested_top_k: int
    effective_top_k: int
    non_product: bool
    top_k_deviation: dict[str, Any] | None
    requested_cutoffs: tuple[int, ...]
    cutoffs: tuple[int, ...]
    cutoff_deviations: list[dict[str, Any]]
    judge_family: str
    comparability: str


def _require_explicit_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BenchmarkError(f"explicit {label} is required for Mode Q")
    return value


def _require_number(value: Any, label: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise BenchmarkError(f"explicit {label} is required for Mode Q")
    number = float(value)
    if positive and number <= 0.0:
        raise BenchmarkError(f"explicit {label} must be positive for Mode Q")
    return number


def _normalize_cutoffs(value: Sequence[int] | str | None) -> tuple[int, ...]:
    if value is None:
        return QA_DEFAULT_CUTOFFS
    raw_items: list[Any]
    if isinstance(value, str):
        raw_items = [part for part in value.split(",") if part.strip()]
        try:
            raw_items = [int(str(part).strip()) for part in raw_items]
        except ValueError as exc:
            raise BenchmarkError("top_k_cutoffs must be a comma-separated list of integers") from exc
    else:
        raw_items = list(value)
    if not raw_items:
        raise BenchmarkError("top_k_cutoffs must be a non-empty list")
    seen: set[int] = set()
    for item in raw_items:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise BenchmarkError("top_k_cutoffs entries must be positive integers")
        if item in seen:
            raise BenchmarkError(f"duplicate cutoff: {item}")
        seen.add(item)
    return tuple(sorted(seen))


def _request_categories(request: QaRequest) -> tuple[int, ...]:
    raw: Any = request.categories
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(",") if part.strip()]
        try:
            raw = [int(part) for part in parts]
        except ValueError as exc:
            raise BenchmarkError("categories must be LoCoMo category ids") from exc
    return tuple(raw)


def _plan_request(request: QaRequest) -> _Plan:
    if request.benchmark not in REFERENCE_PROTOCOL_QA:
        raise UnsupportedBenchmarkError(f"unsupported benchmark: {request.benchmark}")
    if request.arm not in QA_ARMS:
        raise UnsupportedBenchmarkError(f"unsupported QA arm: {request.arm}")
    if request.arm == QA_ARM_MEM0_COMPARABLE and request.benchmark != "longmemeval":
        raise UnsupportedBenchmarkError(
            "qa-mem0-comparable rows require LongMemEval; LoCoMo uses the structured judge"
        )
    if request.predict_only and request.evaluate_only:
        raise BenchmarkError("--predict-only and --evaluate-only are mutually exclusive")
    if request.split != "full":
        raise BenchmarkError(
            "Mode Q evaluates the full dataset sample; split != 'full' is not supported "
            "(use --per-type/--seed/--all-questions or --categories)"
        )
    if request.limit is not None and (isinstance(request.limit, bool) or request.limit < 1):
        raise BenchmarkError("limit must be a positive integer")
    if request.code_revision is not None and not request.code_revision.strip():
        raise BenchmarkError("code_revision must be non-empty when provided")
    if isinstance(request.temperature, bool) or not math.isfinite(float(request.temperature)):
        raise BenchmarkError("temperature must be finite")
    if float(request.temperature) < 0.0:
        raise BenchmarkError("temperature must be non-negative")
    if isinstance(request.max_tokens, bool) or request.max_tokens < 1:
        raise BenchmarkError("max_tokens must be a positive integer")
    if isinstance(request.per_type, bool) or request.per_type < 1:
        raise BenchmarkError("per_type must be a positive integer")
    if isinstance(request.seed, bool) or not isinstance(request.seed, int):
        raise BenchmarkError("seed must be an integer")
    if request.judge_mode not in JUDGE_MODES:
        raise UnsupportedBenchmarkError(f"unsupported judge mode: {request.judge_mode}")
    if request.with_evidence and request.benchmark != "locomo":
        raise UnsupportedBenchmarkError("with_evidence applies to LoCoMo only")
    if request.benchmark == "locomo":
        if request.all_questions:
            raise UnsupportedBenchmarkError(
                "all_questions applies to LongMemEval only; select LoCoMo categories explicitly"
            )
        raw_categories: Any = _request_categories(request)
        categories = tuple(raw_categories)
        if not categories:
            raise BenchmarkError("categories must be non-empty")
        for category in categories:
            if isinstance(category, bool) or category not in locomo.CATEGORY_IDS:
                raise BenchmarkError(f"invalid LoCoMo category: {category}")
        if len(set(categories)) != len(categories):
            raise BenchmarkError("categories must be unique")
    requested_top_k = request.top_k if request.top_k is not None else QA_DEFAULT_TOP_K
    if isinstance(requested_top_k, bool) or not isinstance(requested_top_k, int) or requested_top_k < 1:
        raise BenchmarkError("top_k must be a positive integer")
    non_product = request.arm != QA_ARM_PRODUCT
    if non_product:
        effective_top_k = requested_top_k
        top_k_deviation: dict[str, Any] | None = None
    else:
        effective_top_k = min(requested_top_k, PRODUCT_RECALL_TOP_K_LIMIT)
        top_k_deviation = (
            None
            if effective_top_k == requested_top_k
            else {
                "field": "top_k",
                "requested": requested_top_k,
                "effective": effective_top_k,
                "reason": (
                    f"requested top_k {requested_top_k} clamped to product POST /memory/recall "
                    f"top_k cap {PRODUCT_RECALL_TOP_K_LIMIT}"
                ),
            }
        )
    requested_cutoffs = _normalize_cutoffs(request.top_k_cutoffs)
    cutoffs: list[int] = []
    deviations: list[dict[str, Any]] = []
    for cutoff in requested_cutoffs:
        if cutoff <= effective_top_k:
            cutoffs.append(cutoff)
            continue
        if not non_product and cutoff > PRODUCT_RECALL_TOP_K_LIMIT:
            reason = (
                f"requested cutoff {cutoff} omitted: product POST /memory/recall top_k cap is "
                f"{PRODUCT_RECALL_TOP_K_LIMIT}; use --arm qa-protocol (store-level, non-product) "
                f"for cutoffs above {PRODUCT_RECALL_TOP_K_LIMIT}"
            )
        else:
            reason = f"requested cutoff {cutoff} omitted: exceeds effective top_k={effective_top_k}"
        deviations.append({"cutoff": cutoff, "action": "omitted", "reason": reason})
    if not cutoffs:
        raise BenchmarkError("no requested cutoff fits within the effective top_k")
    if request.benchmark == "locomo":
        if request.judge_prompt not in (None, "structured"):
            raise UnsupportedBenchmarkError("LoCoMo uses the structured judge prompt only")
        family = "structured"
        comparability = "primary"
    elif request.arm == QA_ARM_MEM0_COMPARABLE:
        if request.judge_prompt not in (None, "mem0-equivalent"):
            raise BenchmarkError(
                "mem0-equivalent prompt is required for Mem0-comparable rows; choose qa-protocol "
                "with the official prompt for primary rows"
            )
        family = "mem0-equivalent"
        comparability = "mem0-comparable"
    else:
        if request.judge_prompt == "mem0-equivalent":
            raise BenchmarkError(
                "the Mem0-equivalent prompt is reserved for Mem0-comparable rows (--arm qa-mem0-comparable)"
            )
        if request.judge_prompt not in (None, "official"):
            raise UnsupportedBenchmarkError(f"unsupported judge prompt: {request.judge_prompt}")
        family = "official"
        comparability = "primary"
    return _Plan(
        requested_top_k=requested_top_k,
        effective_top_k=effective_top_k,
        non_product=non_product,
        top_k_deviation=top_k_deviation,
        requested_cutoffs=requested_cutoffs,
        cutoffs=tuple(cutoffs),
        cutoff_deviations=deviations,
        judge_family=family,
        comparability=comparability,
    )


def _validate_explicit_runtime(request: QaRequest) -> None:
    _require_explicit_str(request.provider, "provider")
    base_url = _require_explicit_str(request.base_url, "base_url")
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise BenchmarkError("base_url must be an explicit http(s) URL")
    if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise BenchmarkError("base_url must use https for non-loopback hosts")
    qa_llm.validate_key_ref(request.api_key_ref)
    _require_explicit_str(request.answerer_model, "answerer_model")
    _require_explicit_str(request.judge_model, "judge_model")
    _require_explicit_str(request.approver, "approver")
    _require_number(request.max_budget, "max_budget", positive=True)
    qa_llm.parse_price(request.answerer_price, label="answerer")
    qa_llm.parse_price(request.judge_price, label="judge")


def _role_configs(
    request: QaRequest,
    *,
    plan: _Plan,
    judge_identity: Mapping[str, Any],
    answerer_identity: Mapping[str, Any],
) -> dict[str, qa_llm.RoleConfig]:
    _validate_explicit_runtime(request)
    assert request.provider is not None
    assert request.base_url is not None
    assert request.api_key_ref is not None
    assert request.answerer_model is not None
    assert request.judge_model is not None
    assert request.max_budget is not None
    answerer_price = qa_llm.parse_price(request.answerer_price, label="answerer")
    judge_price = qa_llm.parse_price(request.judge_price, label="judge")
    del plan
    return {
        "answerer": qa_llm.RoleConfig(
            role="answerer",
            provider=request.provider,
            base_url=request.base_url,
            model=request.answerer_model,
            api_key_ref=request.api_key_ref,
            temperature=float(request.temperature),
            max_tokens=int(request.max_tokens),
            price=answerer_price,
            prompt_identity=dict(answerer_identity),
            seed=request.seed,
        ),
        "judge": qa_llm.RoleConfig(
            role="judge",
            provider=request.provider,
            base_url=request.base_url,
            model=request.judge_model,
            api_key_ref=request.api_key_ref,
            temperature=float(request.temperature),
            max_tokens=int(request.max_tokens),
            price=judge_price,
            prompt_identity=dict(judge_identity),
            seed=request.seed,
        ),
    }


def _resolve_clients(
    configs: Mapping[str, qa_llm.RoleConfig],
    answerer_client: Any,
    judge_client: Any,
) -> dict[str, Any]:
    clients: dict[str, Any] = {}
    injected = {"answerer": answerer_client, "judge": judge_client}
    for role in ("answerer", "judge"):
        client = injected[role]
        if client is not None:
            clients[role] = client
            continue
        config = configs[role]
        key = qa_llm.resolve_api_key(config.api_key_ref)
        clients[role] = qa_llm.HttpLlmClient(base_url=config.base_url, api_key=key)
    return clients


def _stratified_entries(
    entries: Sequence[longmemeval.LongMemEvalEntry],
    *,
    per_type: int,
    seed: int,
) -> list[longmemeval.LongMemEvalEntry]:
    groups: dict[str, list[longmemeval.LongMemEvalEntry]] = {}
    for entry in entries:
        groups.setdefault(entry.question_type, []).append(entry)
    rng = random.Random(seed)
    chosen: set[str] = set()
    for question_type in sorted(groups):
        pool = groups[question_type]
        count = min(per_type, len(pool))
        for index in rng.sample(range(len(pool)), k=count):
            chosen.add(pool[index].qid)
    return [entry for entry in entries if entry.qid in chosen]


def _events_per_session(events: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in events:
        session_id = str(event.get("session_id", ""))
        counts[session_id] = counts.get(session_id, 0) + 1
    return counts


def _longmemeval_unit(entry: longmemeval.LongMemEvalEntry, profile_id: str) -> QaIngestUnit:
    events: list[dict[str, Any]] = []
    session_ends: list[dict[str, Any]] = []
    timestamps: list[float] = []
    bases: list[str] = []
    message_pairs = 0
    for session in entry.sessions:
        epoch = longmemeval.parse_benchmark_timestamp(session.date)
        if epoch is None:
            epoch = FIXED_NOW_EPOCH
            bases.append("fixed_run_clock")
        else:
            bases.append("session_date")
        timestamps.append(epoch)
        turns = [turn for turn in session.turns if turn.role in {"user", "assistant"}]
        pair_index = 0
        for pair_start in range(0, len(turns), 2):
            pair = turns[pair_start : pair_start + 2]
            pair_session = f"{profile_id}/{session.session_id}/p{pair_index}"
            pair_index += 1
            message_pairs += 1
            for turn in pair:
                kind = "user_prompt" if turn.role == "user" else "assistant_message"
                events.append(
                    {
                        "host": "generic",
                        "event": kind,
                        "session_id": pair_session,
                        "profile_id": profile_id,
                        "ts": epoch,
                        "content": {"text": turn.content},
                    }
                )
            session_ends.append({"session_id": pair_session, "profile_id": profile_id, "ts": epoch})
    counts = _events_per_session(events)
    observed_sizes = sorted(set(counts.values()))
    pair_size = max(observed_sizes) if observed_sizes else 0
    chunking = {
        "chunk_size": pair_size,
        "message_pair_size": pair_size,
        "observed_pair_sizes": observed_sizes,
        "rule": "ingest 2 messages per pair",
        "content": "raw turn text",
    }
    return QaIngestUnit(
        unit_key=entry.qid,
        profile_id=profile_id,
        events=tuple(events),
        session_ends=tuple(session_ends),
        message_pairs=message_pairs,
        source_sessions=len(entry.sessions),
        timestamps=tuple(timestamps),
        ts_basis=product_arm._combine_basis(bases),
        chunking=chunking,
    )


def _locomo_unit(sample: locomo.LocomoSample, profile_id: str) -> QaIngestUnit:
    events: list[dict[str, Any]] = []
    session_ends: list[dict[str, Any]] = []
    timestamps: list[float] = []
    bases: list[str] = []
    content_ok = True
    role_ok = True
    speaker_a_seen = False
    for session in sample.sessions:
        if session.date_epoch is None:
            epoch = FIXED_NOW_EPOCH
            bases.append("fixed_run_clock")
        else:
            epoch = session.date_epoch
            bases.append("session_date")
        timestamps.append(epoch)
        for dialog in session.dialogs:
            dialog_session = f"{profile_id}/{session.session_id}/{dialog.dia_id.replace(':', '-')}"
            is_speaker_a = dialog.speaker == sample.speaker_a
            speaker_a_seen = speaker_a_seen or is_speaker_a
            kind = "user_prompt" if is_speaker_a else "assistant_message"
            text = f"{dialog.speaker}: {dialog.text}"
            if not text.startswith(f"{dialog.speaker}: ") or text != f"{dialog.speaker}: {dialog.text}":
                content_ok = False
            expected_kind = "user_prompt" if is_speaker_a else "assistant_message"
            if kind != expected_kind:
                role_ok = False
            events.append(
                {
                    "host": "generic",
                    "event": kind,
                    "session_id": dialog_session,
                    "profile_id": profile_id,
                    "ts": epoch,
                    "content": {"text": text},
                }
            )
            session_ends.append({"session_id": dialog_session, "profile_id": profile_id, "ts": epoch})
    counts = _events_per_session(events)
    observed_sizes = sorted(set(counts.values()))
    chunk_size = max(observed_sizes) if observed_sizes else 0
    chunking = {
        "chunk_size": chunk_size,
        "content": "Speaker: text" if content_ok else "unprefixed",
        "role_mapping": "speaker_a->user" if role_ok and speaker_a_seen else "mismatch",
        "observed_events_per_chunk": observed_sizes,
        "content_prefixed": content_ok,
    }
    return QaIngestUnit(
        unit_key=sample.sample_id,
        profile_id=profile_id,
        events=tuple(events),
        session_ends=tuple(session_ends),
        message_pairs=0,
        source_sessions=len(sample.sessions),
        timestamps=tuple(timestamps),
        ts_basis=product_arm._combine_basis(bases),
        chunking=chunking,
    )


def _select_longmemeval(request: QaRequest, verified: VerifiedDataset) -> QaSelection:
    entries = longmemeval.load_entries(verified.path)
    if request.all_questions:
        selected = list(entries)
    else:
        selected = _stratified_entries(entries, per_type=request.per_type, seed=request.seed)
    if request.limit is not None:
        selected = selected[: request.limit]
    if not selected:
        raise DatasetError("QA sampling selected no LongMemEval questions")
    questions: list[QaQuestion] = []
    units: list[QaIngestUnit] = []
    bases: list[str] = []
    type_counts: dict[str, int] = {}
    for entry in selected:
        profile_id = f"qa-lme-{sha256_text(entry.qid)[:24]}"
        clock, basis = product_arm.entry_recall_clock(entry)
        bases.append(basis)
        type_counts[entry.question_type] = type_counts.get(entry.question_type, 0) + 1
        units.append(_longmemeval_unit(entry, profile_id))
        questions.append(
            QaQuestion(
                qid=entry.qid,
                question=entry.question,
                answer=entry.answer,
                profile_id=profile_id,
                unit_key=entry.qid,
                clock=clock,
                item_static={
                    "question_type": entry.question_type,
                    "answer_session_ids": list(entry.answer_session_ids),
                },
                question_type=entry.question_type,
                abstention="_abs" in entry.qid,
            )
        )
    sampling = {
        "strategy": "all_questions" if request.all_questions else "stratified_per_type",
        "per_type": request.per_type,
        "seed": request.seed,
        "all_questions": request.all_questions,
        "counts": type_counts,
    }
    return QaSelection(
        questions=tuple(questions),
        units=tuple(units),
        sampling=sampling,
        now_basis=product_arm._combine_clock_basis(bases, dated="question_date"),
    )


def _select_locomo(request: QaRequest, verified: VerifiedDataset) -> QaSelection:
    samples = locomo.load_samples(verified.path)
    categories = set(_request_categories(request))
    questions: list[QaQuestion] = []
    bases: list[str] = []
    active_samples: set[str] = set()
    by_sample: dict[str, locomo.LocomoSample] = {sample.sample_id: sample for sample in samples}
    selected_questions = [
        question for question in locomo.all_questions(samples) if question.category in categories
    ]
    if request.limit is not None:
        selected_questions = selected_questions[: request.limit]
    if not selected_questions:
        raise DatasetError(f"categories {sorted(categories)} select no LoCoMo questions")
    for question in selected_questions:
        profile_id = f"qa-loco-{sha256_text(question.sample_id)[:24]}"
        clock, basis = locomo_product.question_recall_clock(question)
        bases.append(basis)
        active_samples.add(question.sample_id)
        questions.append(
            QaQuestion(
                qid=question.qid,
                question=question.question,
                answer=question.answer,
                profile_id=profile_id,
                unit_key=question.sample_id,
                clock=clock,
                item_static={
                    "sample_id": question.sample_id,
                    "category": question.category,
                    "granularity": "dialog",
                    "evidence_ids": list(question.evidence),
                },
                evidence=question.evidence,
            )
        )
    units = [
        _locomo_unit(by_sample[sample.sample_id], f"qa-loco-{sha256_text(sample.sample_id)[:24]}")
        for sample in samples
        if sample.sample_id in active_samples
    ]
    per_category: dict[str, int] = {}
    for item in questions:
        key = f"category-{item.item_static['category']}"
        per_category[key] = per_category.get(key, 0) + 1
    sampling = {
        "strategy": "categories",
        "categories": sorted(categories),
        "per_category": per_category,
    }
    return QaSelection(
        questions=tuple(questions),
        units=tuple(units),
        sampling=sampling,
        now_basis=product_arm._combine_clock_basis(bases, dated="question_date"),
    )


def _select_questions(request: QaRequest, verified: VerifiedDataset) -> QaSelection:
    if request.benchmark == "locomo":
        return _select_locomo(request, verified)
    return _select_longmemeval(request, verified)


def _config_payload(
    request: QaRequest,
    *,
    plan: _Plan,
    dataset_id: str,
    dataset_revision: str,
    dataset_sha256: str,
    split_sha256: str,
    code_revision: str,
    judge_identity: Mapping[str, Any],
    judge_prompts: Mapping[str, Mapping[str, Any]],
    answerer_identity: Mapping[str, Any],
    selection: QaSelection,
    sample_digest: str,
) -> dict[str, Any]:
    return {
        "benchmark": request.benchmark,
        "mode": "qa",
        "arm": request.arm,
        "dataset": dataset_id,
        "dataset_revision": dataset_revision,
        "dataset_sha256": dataset_sha256,
        "split": "full",
        "split_sha256": split_sha256,
        "code_revision": code_revision,
        "provider": request.provider,
        "base_url": request.base_url,
        "answerer_model": request.answerer_model,
        "judge_model": request.judge_model,
        "temperature": float(request.temperature),
        "max_tokens": int(request.max_tokens),
        "seed": request.seed,
        "per_type": request.per_type,
        "all_questions": request.all_questions,
        "categories": list(_request_categories(request)) if request.benchmark == "locomo" else None,
        "with_evidence": request.with_evidence,
        "judge_mode": request.judge_mode,
        "judge_prompt": dict(judge_identity),
        "judge_prompts": {key: dict(identity) for key, identity in sorted(judge_prompts.items())},
        "answerer_prompt": dict(answerer_identity),
        "requested_top_k": plan.requested_top_k,
        "effective_top_k": plan.effective_top_k,
        "requested_cutoffs": list(plan.requested_cutoffs),
        "cutoffs": list(plan.cutoffs),
        "cutoff_deviations": list(plan.cutoff_deviations),
        "comparability": plan.comparability,
        "sample_digest": sample_digest,
        "sampling": dict(selection.sampling),
        "harness_version": schema.HARNESS_VERSION,
    }


def _basis(
    *,
    payload: Mapping[str, Any],
    config_digest: str,
    judge_identity: Mapping[str, Any],
    judge_prompts: Mapping[str, Mapping[str, Any]],
    answerer_identity: Mapping[str, Any],
) -> dict[str, Any]:
    basis = dict(payload)
    basis.update(
        {
            "config_digest": config_digest,
            "judge_prompt_sha256": judge_identity["sha256"],
            "judge_prompts_sha256": {
                key: identity["sha256"] for key, identity in sorted(judge_prompts.items())
            },
            "answerer_prompt_sha256": answerer_identity["sha256"],
        }
    )
    return basis


def _ingest_units(
    home: Path,
    units: Sequence[QaIngestUnit],
    *,
    identity: EmbedderIdentity,
    benchmark: str,
) -> dict[str, Any]:
    events_sent = 0
    chunks_created = 0
    ingest_sessions = 0
    per_unit: dict[str, dict[str, int]] = {}
    flags: dict[str, Any] = {}
    started = time.perf_counter()
    with product_arm._open_app(home, neutral=False) as (app, client):
        flags = product_arm._assert_ingest_config(app, identity)
        for unit in units:
            unit_events = 0
            unit_chunks = 0
            for event in unit.events:
                body = product_arm._post_json(client, "/ingest", event, expected=202)
                if body.get("status") != "accepted":
                    raise BenchmarkError(f"/ingest returned unexpected status for {unit.unit_key}")
                events_sent += 1
                unit_events += 1
            for end in unit.session_ends:
                body = product_arm._post_json(client, "/session/end", end, expected=200)
                if body.get("status") != "settled":
                    raise BenchmarkError(f"/session/end returned unexpected status for {unit.unit_key}")
                new_chunk = body.get("new_chunk")
                if isinstance(new_chunk, bool) or not isinstance(new_chunk, int) or new_chunk < 0:
                    raise BenchmarkError(f"/session/end returned malformed new_chunk for {unit.unit_key}")
                unit_chunks += new_chunk
                chunks_created += new_chunk
                ingest_sessions += 1
            per_unit[unit.unit_key] = {"events": unit_events, "chunk_count": unit_chunks}
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    timestamps = sorted({stamp for unit in units for stamp in unit.timestamps})
    ingest_ts = [datetime.fromtimestamp(stamp, tz=UTC).isoformat() for stamp in timestamps]
    adapter_version = "longmemeval-qa-ingest/1" if benchmark == "longmemeval" else "locomo-qa-ingest/1"
    chunking_record = _derive_chunking(benchmark, units)
    return {
        "adapter_version": adapter_version,
        "events": events_sent,
        "message_pairs": sum(unit.message_pairs for unit in units),
        "sessions": sum(unit.source_sessions for unit in units),
        "ingest_sessions": ingest_sessions,
        "chunk_count": chunks_created,
        "chunking": chunking_record,
        "ts_basis": product_arm._combine_basis([unit.ts_basis for unit in units]),
        "ingest_ts": ingest_ts,
        "elapsed_ms": elapsed_ms,
        "config": flags,
        "isolation_unit": "per_question" if benchmark == "longmemeval" else "per_conversation",
        "per_unit": per_unit,
    }


def _derive_chunking(benchmark: str, units: Sequence[QaIngestUnit]) -> dict[str, Any]:
    observed_sizes: set[int] = set()
    for unit in units:
        sizes = unit.chunking.get("observed_pair_sizes")
        if sizes is None:
            sizes = unit.chunking.get("observed_events_per_chunk")
        if isinstance(sizes, list):
            observed_sizes.update(int(value) for value in sizes)
    sorted_sizes = sorted(observed_sizes)
    if benchmark == "locomo":
        content_ok = bool(units) and all(unit.chunking.get("content_prefixed") is True for unit in units)
        role_ok = bool(units) and all(
            unit.chunking.get("role_mapping") == "speaker_a->user" for unit in units
        )
        return {
            "chunk_size": max(sorted_sizes) if sorted_sizes else 0,
            "content": "Speaker: text" if content_ok else "unprefixed",
            "role_mapping": "speaker_a->user" if role_ok else "mismatch",
            "observed_events_per_chunk": sorted_sizes,
            "content_prefixed": content_ok,
        }
    return {
        "chunk_size": max(sorted_sizes) if sorted_sizes else 0,
        "message_pair_size": max(sorted_sizes) if sorted_sizes else 0,
        "observed_pair_sizes": sorted_sizes,
        "rule": "ingest 2 messages per pair",
        "content": "raw turn text",
    }


def _retrieve(
    request: QaRequest,
    *,
    plan: _Plan,
    selection: QaSelection,
    embed_override: Any,
) -> QaRetrievalRun:
    temp_root = request.temp_root if request.temp_root is not None else default_temp_root()
    live_home = request.live_home if request.live_home is not None else default_live_home()
    model_cache = resolve_model_cache(request)
    validate_bench_temp_root(temp_root, live_home=live_home)
    live = live_home
    temp_root.mkdir(parents=True, exist_ok=True)
    retrievals: dict[str, QaRetrieval] = {}
    with tempfile.TemporaryDirectory(prefix="qa-", dir=temp_root) as scratch:
        scratch_root = Path(scratch)
        work_home = scratch_root / "work" / "home"
        work_home.mkdir(parents=True)
        model_dir = work_home / "models" / "bge-m3"
        seed = seed_model_files(model_cache, model_dir)
        identity, embed_section, vector_dimensions = product_arm._embed_settings(
            model_dir, tree_sha256=seed.model_tree_sha256, embed_override=embed_override
        )
        port = allocate_bench_port()
        assert_bench_port(port)
        product_arm._write_config(
            work_home,
            port=port,
            embed_section=embed_section,
            vector_dimensions=vector_dimensions,
        )
        pin_bench_config(work_home, live_home=live, allow_relative=True)
        ingest_record = _ingest_units(
            work_home, selection.units, identity=identity, benchmark=request.benchmark
        )
        if plan.non_product:
            with product_arm._open_app(work_home, neutral=True) as (app, client):
                del client
                before = writable_state_digest(work_home).digest
                for question in selection.questions:
                    embedding = app.state.stores.embed.embed(question.question)
                    hits = app.state.stores.vector.search(
                        list(embedding.dense),
                        embedding.sparse,
                        ChunkFilter(profile_id=question.profile_id),
                        plan.effective_top_k,
                    )
                    chosen = list(hits)[: plan.effective_top_k]
                    retrievals[question.qid] = QaRetrieval(
                        served_ids=tuple(hit.chunk.chunk_id for hit in chosen),
                        contexts=tuple(hit.chunk.text for hit in chosen),
                        floor_dropped=0,
                        tokens_used=None,
                    )
                after = writable_state_digest(work_home).digest
                product_arm.require_neutral_state_unchanged(before, after)
            fusion_digest: str | None = None
        else:
            _payload, fusion_digest = product_arm._product_hybrid_snapshot()
            with product_arm._open_app(work_home, neutral=True) as (app, client):
                if (
                    getattr(app.state, "neutral", None) is not True
                    or getattr(app.state.memory, "neutral", None) is not True
                ):
                    raise BenchmarkError("QA recall must run on the neutral surface")
                before = writable_state_digest(work_home).digest
                for question in selection.questions:
                    app.state.memory._clock = lambda value=question.clock: value
                    payload = {
                        "profile_id": question.profile_id,
                        "query": question.question,
                        "session_id": None,
                        "top_k": plan.effective_top_k,
                        "budget": product_arm.MATCHED_K_BUDGET,
                    }
                    body = product_arm._post_json(client, "/memory/recall", payload, expected=200)
                    parsed = product_arm.parse_recall_payload(body)
                    chunks = [entry for entry in parsed.entries if entry.kind == "chunk"][
                        : plan.effective_top_k
                    ]
                    retrievals[question.qid] = QaRetrieval(
                        served_ids=tuple(entry.id for entry in chunks),
                        contexts=tuple(entry.text for entry in chunks),
                        floor_dropped=parsed.floor_dropped,
                        tokens_used=parsed.tokens_used,
                    )
                after = writable_state_digest(work_home).digest
                product_arm.require_neutral_state_unchanged(before, after)
        return QaRetrievalRun(
            retrievals=retrievals,
            ingest_record=ingest_record,
            identity=identity,
            fusion_weights_digest=fusion_digest,
            now_basis=selection.now_basis,
        )


def _predictions_digest(document: Mapping[str, Any]) -> str:
    payload = {
        "schema": document.get("schema"),
        "basis": document.get("basis"),
        "retrieval_identity": document.get("retrieval_identity"),
        "questions": document.get("questions"),
    }
    return sha256_text(canonical_json(payload))


def _default_predictions_path(out_path: Path) -> Path:
    return out_path.with_name(f"{out_path.name}.predictions.json")


def _resolve_evaluate_predictions_path(request: QaRequest, out_path: Path) -> Path:
    if request.predictions_path is not None:
        return Path(request.predictions_path)
    if out_path.exists() and out_path.stat().st_size > 0:
        records = journal.read_jsonl(out_path)
        for record in reversed(records):
            if record.get("schema") == schema.RESULT_SCHEMA and record.get("mode") == "qa":
                stored = record.get("predictions_path")
                if isinstance(stored, str) and stored:
                    return Path(stored)
    raise BenchmarkError("evaluate-only requires --predictions or an existing prediction result at --out")


def _load_predictions(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BenchmarkError(f"cannot read predictions artifact: {exc}") from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise BenchmarkError(f"invalid predictions artifact JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise BenchmarkError("predictions artifact must be a JSON object")
    if document.get("schema") != PREDICTIONS_SCHEMA:
        raise BenchmarkError(f"predictions artifact schema must be {PREDICTIONS_SCHEMA}")
    if not isinstance(document.get("basis"), dict):
        raise BenchmarkError("predictions artifact basis must be an object")
    if not isinstance(document.get("retrieval_identity"), dict):
        raise BenchmarkError("predictions artifact retrieval_identity must be an object")
    if not isinstance(document.get("questions"), list):
        raise BenchmarkError("predictions artifact questions must be a list")
    if document.get("digest") != _predictions_digest(document):
        raise BenchmarkError("predictions digest mismatch: artifact contents do not match digest")
    return document


def _verify_predictions(
    document: Mapping[str, Any],
    *,
    expected_basis: Mapping[str, Any],
    expected_qids: Sequence[str],
) -> None:
    basis = document.get("basis")
    if not isinstance(basis, dict):
        raise BenchmarkError("predictions digest mismatch: missing basis")
    missing = sorted(set(expected_basis) - set(basis))
    extra = sorted(set(basis) - set(expected_basis))
    if missing or extra:
        raise BenchmarkError(
            f"predictions digest mismatch: basis keys differ (missing={missing}, extra={extra})"
        )
    for key in sorted(expected_basis):
        if basis.get(key) != expected_basis[key]:
            raise BenchmarkError(f"predictions digest mismatch: {key} differs")
    questions = document.get("questions")
    if not isinstance(questions, list):
        raise BenchmarkError("predictions digest mismatch: questions list missing")
    artifact_qids = [entry.get("qid") if isinstance(entry, dict) else None for entry in questions]
    if artifact_qids != list(expected_qids):
        raise BenchmarkError("predictions digest mismatch: sampled qids differ")


def _retrievals_from_predictions(
    document: Mapping[str, Any], selection: QaSelection
) -> dict[str, QaRetrieval]:
    questions = document.get("questions")
    if not isinstance(questions, list):
        raise BenchmarkError("predictions artifact questions missing")
    by_qid: dict[str, dict[str, Any]] = {}
    for entry in questions:
        if not isinstance(entry, dict) or not isinstance(entry.get("qid"), str):
            raise BenchmarkError("predictions artifact contains malformed question entries")
        by_qid[entry["qid"]] = entry
    result: dict[str, QaRetrieval] = {}
    for question in selection.questions:
        entry = by_qid.get(question.qid)
        if entry is None:
            raise BenchmarkError(f"predictions artifact is missing question {question.qid}")
        served_ids = entry.get("served_ids")
        contexts_raw = entry.get("contexts")
        if not isinstance(served_ids, list) or not all(isinstance(item, str) and item for item in served_ids):
            raise BenchmarkError(f"predictions artifact served_ids invalid for {question.qid}")
        if not isinstance(contexts_raw, list):
            raise BenchmarkError(f"predictions artifact contexts invalid for {question.qid}")
        contexts: list[str] = []
        for raw in contexts_raw:
            if not isinstance(raw, dict) or set(raw) != {"chunk_id", "text"}:
                raise BenchmarkError(f"predictions artifact context entry malformed for {question.qid}")
            if not isinstance(raw.get("chunk_id"), str) or not isinstance(raw.get("text"), str):
                raise BenchmarkError(f"predictions artifact context entry malformed for {question.qid}")
            contexts.append(raw["text"])
        if len(contexts) != len(served_ids):
            raise BenchmarkError(f"predictions artifact context count mismatch for {question.qid}")
        if [raw["chunk_id"] for raw in contexts_raw] != served_ids:
            raise BenchmarkError(f"predictions artifact chunk ids mismatch for {question.qid}")
        retrieval = entry.get("retrieval")
        if not isinstance(retrieval, dict) or set(retrieval) != {
            "floor_dropped",
            "tokens_used",
        }:
            raise BenchmarkError(f"predictions artifact retrieval metadata malformed for {question.qid}")
        floor_dropped = retrieval.get("floor_dropped")
        if not isinstance(floor_dropped, int) or isinstance(floor_dropped, bool) or floor_dropped < 0:
            raise BenchmarkError(f"predictions artifact floor_dropped invalid for {question.qid}")
        retrieval_tokens = retrieval.get("tokens_used")
        if retrieval_tokens is not None:
            if (
                not isinstance(retrieval_tokens, int)
                or isinstance(retrieval_tokens, bool)
                or retrieval_tokens < 0
            ):
                raise BenchmarkError(f"predictions artifact retrieval tokens invalid for {question.qid}")
        result[question.qid] = QaRetrieval(
            served_ids=tuple(served_ids),
            contexts=tuple(contexts),
            floor_dropped=floor_dropped,
            tokens_used=retrieval_tokens,
        )
    return result


def _context_for(retrieval: QaRetrieval, cutoff: int) -> str:
    return "\n\n".join(retrieval.contexts[:cutoff])


def _plan_calls(
    request: QaRequest,
    selection: QaSelection,
    retrievals: Mapping[str, QaRetrieval],
    cutoffs: Sequence[int],
    configs: Mapping[str, qa_llm.RoleConfig],
    family: str,
    *,
    do_answerer: bool,
    do_judge: bool,
) -> tuple[float, int]:
    total = 0.0
    planned = 0
    answer_bytes_bound = configs["answerer"].max_tokens * qa_llm.COMPLETION_UTF8_BYTES_BOUND_PER_TOKEN
    for question in selection.questions:
        retrieval = retrievals[question.qid]
        for cutoff in cutoffs:
            context_text = _context_for(retrieval, cutoff)
            if do_answerer:
                messages = qa_prompts.build_answerer_messages(question.question, context_text)
                input_upper = qa_llm.prompt_token_upper_bound(messages)
                total += qa_llm.planned_call_cost(configs["answerer"], input_upper)
                planned += 1
            if do_judge:
                response_text = context_text if request.judge_mode == "retrieval-judge" else ""
                messages = qa_prompts.build_judge_messages(
                    request.benchmark,
                    family,
                    question=question.question,
                    answer=question.answer,
                    response=response_text,
                    evidence=question.evidence,
                    with_evidence=request.with_evidence,
                    question_type=question.question_type,
                    abstention=question.abstention,
                )
                input_upper = qa_llm.prompt_token_upper_bound(messages)
                if request.judge_mode != "retrieval-judge":
                    input_upper += answer_bytes_bound
                total += qa_llm.planned_call_cost(configs["judge"], input_upper)
                planned += 1
    return total, planned


def _evaluate_items(
    request: QaRequest,
    selection: QaSelection,
    retrievals: Mapping[str, QaRetrieval],
    cutoffs: Sequence[int],
    family: str,
    runtime: qa_llm.CallRuntime,
    *,
    do_answerer: bool,
    do_judge: bool,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for question in selection.questions:
        retrieval = retrievals[question.qid]
        prompt_key = qa_prompts.judge_prompt_key(
            request.benchmark,
            family,
            question_type=question.question_type,
            abstention=question.abstention,
        )
        metrics: dict[str, float | None] = {}
        answers: dict[str, Any] = {}
        item_tokens = 0
        item_latency = 0.0
        for cutoff in cutoffs:
            context_text = _context_for(retrieval, cutoff)
            predicted_answer: str | None = None
            answer_tokens = 0
            answer_latency = 0.0
            if do_answerer:
                messages = qa_prompts.build_answerer_messages(question.question, context_text)
                response, latency = runtime.call("answerer", messages)
                predicted_answer = response.text.strip()
                answer_tokens += response.prompt_tokens + response.completion_tokens
                answer_latency += latency
            judge_doc: dict[str, str] | None = None
            if do_judge:
                response_text = (
                    context_text if request.judge_mode == "retrieval-judge" else (predicted_answer or "")
                )
                messages = qa_prompts.build_judge_messages(
                    request.benchmark,
                    family,
                    question=question.question,
                    answer=question.answer,
                    response=response_text,
                    evidence=question.evidence,
                    with_evidence=request.with_evidence,
                    question_type=question.question_type,
                    abstention=question.abstention,
                )
                response, latency = runtime.call("judge", messages)
                parse_family = "structured" if request.benchmark == "locomo" else family
                parsed = qa_prompts.parse_judge_output(parse_family, response.text)
                judge_doc = {"verdict": parsed.verdict, "raw": parsed.raw, "reason": parsed.reason}
                answer_tokens += response.prompt_tokens + response.completion_tokens
                answer_latency += latency
            metric_name = f"accuracy@{cutoff}"
            if judge_doc is None:
                metrics[metric_name] = None
            else:
                metrics[metric_name] = 1.0 if judge_doc["verdict"] == "CORRECT" else 0.0
            answers[str(cutoff)] = {
                "predicted_answer": predicted_answer,
                "judge": judge_doc,
                "tokens_used": answer_tokens,
                "latency_ms": answer_latency,
            }
            item_tokens += answer_tokens
            item_latency += answer_latency
        item: dict[str, Any] = {
            "qid": question.qid,
            "served_ids": list(retrieval.served_ids),
            "hit_rank": None,
            "metrics": metrics,
            "cutoffs": list(cutoffs),
            "answers": answers,
            "tokens_used": item_tokens,
            "latency_ms": item_latency,
            "returned_count": len(retrieval.served_ids),
            "empty_response": len(retrieval.served_ids) == 0,
            "floor_dropped": int(retrieval.floor_dropped),
            "judge_prompt_key": prompt_key,
        }
        item.update(question.item_static)
        items.append(item)
    return items


def _qa_cell(items: Sequence[Mapping[str, Any]], metric_keys: Sequence[str]) -> dict[str, Any]:
    count = len(items)
    cell: dict[str, Any] = {
        "n": count,
        "tokens_used": sum(int(item["tokens_used"]) for item in items) if count else None,
        "empty_response_rate": (
            sum(1.0 for item in items if item["empty_response"]) / count if count else 0.0
        ),
        "floor_dropped": sum(int(item["floor_dropped"]) for item in items),
        "returned_count_mean": (sum(int(item["returned_count"]) for item in items) / count if count else 0.0),
    }
    for metric_name in metric_keys:
        values = [
            float(item["metrics"][metric_name])
            for item in items
            if item["metrics"].get(metric_name) is not None
        ]
        cell[metric_name] = (sum(values) / len(values)) if values else None
    return cell


def _qa_aggregates(
    items: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
    *,
    benchmark: str,
) -> dict[str, Any]:
    metric_keys = tuple(f"accuracy@{cutoff}" for cutoff in cutoffs)
    by_type: dict[str, list[Mapping[str, Any]]] = {}
    by_category: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        if "question_type" in item:
            by_type.setdefault(str(item["question_type"]), []).append(item)
        if benchmark == "locomo" and "category" in item:
            by_category.setdefault(f"category-{item['category']}", []).append(item)
    per_cutoff: dict[str, Any] = {}
    for cutoff in cutoffs:
        metric_name = f"accuracy@{cutoff}"
        values = [item["metrics"].get(metric_name) for item in items]
        correct = sum(1 for value in values if value == 1.0)
        wrong = sum(1 for value in values if value == 0.0)
        unjudged = sum(1 for value in values if value is None)
        judged = correct + wrong
        per_cutoff[str(cutoff)] = {
            "n": len(items),
            "accuracy": (correct / judged) if judged else None,
            "correct": correct,
            "wrong": wrong,
            "unjudged": unjudged,
        }
    return {
        "overall": _qa_cell(items, metric_keys),
        "per_type": {key: _qa_cell(group, metric_keys) for key, group in sorted(by_type.items())},
        "per_category": {key: _qa_cell(group, metric_keys) for key, group in sorted(by_category.items())},
        "per_cutoff": per_cutoff,
    }


def _build_predictions_document(
    *,
    basis: Mapping[str, Any],
    retrieval_identity: Mapping[str, Any],
    selection: QaSelection,
    retrievals: Mapping[str, QaRetrieval],
    items: Sequence[Mapping[str, Any]],
    cutoffs: Sequence[int],
) -> dict[str, Any]:
    items_by_qid = {str(item["qid"]): item for item in items}
    questions: list[dict[str, Any]] = []
    for question in selection.questions:
        retrieval = retrievals[question.qid]
        item = items_by_qid[question.qid]
        if len(retrieval.served_ids) != len(retrieval.contexts):
            raise BenchmarkError(f"retrieval context mismatch for {question.qid}")
        answers = {
            str(cutoff): {
                "predicted_answer": item["answers"][str(cutoff)]["predicted_answer"],
            }
            for cutoff in cutoffs
        }
        questions.append(
            {
                "qid": question.qid,
                "served_ids": list(retrieval.served_ids),
                "contexts": [
                    {"chunk_id": chunk_id, "text": text}
                    for chunk_id, text in zip(retrieval.served_ids, retrieval.contexts, strict=True)
                ],
                "retrieval": {
                    "floor_dropped": retrieval.floor_dropped,
                    "tokens_used": retrieval.tokens_used,
                },
                "answers": answers,
            }
        )
    document: dict[str, Any] = {
        "schema": PREDICTIONS_SCHEMA,
        "basis": dict(basis),
        "retrieval_identity": dict(retrieval_identity),
        "questions": questions,
    }
    document["digest"] = _predictions_digest(document)
    return document


def _build_result(
    *,
    request: QaRequest,
    plan: _Plan,
    selection: QaSelection,
    items: list[dict[str, Any]],
    cutoffs: Sequence[int],
    configs: Mapping[str, qa_llm.RoleConfig],
    judge_identity: Mapping[str, Any],
    judge_prompts: Mapping[str, Mapping[str, Any]],
    config_digest: str,
    sample_digest: str,
    code_revision: str,
    verified: VerifiedDataset,
    dataset_revision: str,
    dataset_sha256: str,
    license_name: str,
    retrieval_identity: Mapping[str, Any],
    stage: str,
    ingest_record: dict[str, Any] | None,
    predictions_path: Path,
    predictions_digest: str,
    preflight_cost: float,
    runtime: qa_llm.CallRuntime,
    started_perf: float,
) -> dict[str, Any]:
    assert request.max_budget is not None
    assert request.approver is not None
    metric_cutoffs = list(cutoffs)
    aggregates = _qa_aggregates(items, metric_cutoffs, benchmark=request.benchmark)
    embedding_identity = dict(retrieval_identity["embedding_identity"])
    embedder_version = str(retrieval_identity["embedder_model_version"])
    isolation_unit = "per_conversation" if request.benchmark == "locomo" else "per_question"
    profile_ids = sorted({question.profile_id for question in selection.questions})
    profile_count = len(profile_ids)
    ingest = ingest_record
    if ingest is None:
        stored_chunking = retrieval_identity.get("chunking")
        ingest_summary: dict[str, Any] = {
            "adapter_version": None,
            "events": 0,
            "chunk_count": 0,
            "ts_basis": retrieval_identity.get("now_basis"),
            "status": "stored_retrieval_reused",
            "chunking": stored_chunking if isinstance(stored_chunking, dict) else {},
        }
        ingest_ms: float | None = None
    else:
        ingest_summary = dict(ingest)
        raw_ms = ingest.get("elapsed_ms")
        ingest_ms = float(raw_ms) if isinstance(raw_ms, int | float) else None
    raw_chunking = ingest_summary.get("chunking")
    chunking_summary: dict[str, Any] = dict(raw_chunking) if isinstance(raw_chunking, dict) else {}
    retrieval_params: dict[str, Any] = {
        "top_k": plan.effective_top_k,
        "effective_top_k": plan.effective_top_k,
        "requested_top_k": plan.requested_top_k,
        "top_k_limit": None if plan.non_product else PRODUCT_RECALL_TOP_K_LIMIT,
        "top_k_deviation": plan.top_k_deviation,
        "cutoffs": metric_cutoffs,
        "requested_cutoffs": list(plan.requested_cutoffs),
        "cutoff_deviations": list(plan.cutoff_deviations),
        "granularity": "dialog" if request.benchmark == "locomo" else "chunk_session_mapped",
        "similarity": "vector_store_search" if plan.non_product else "product_hybrid",
        "non_product": plan.non_product,
        "isolation_unit": isolation_unit,
        "profiles": {"unit": isolation_unit, "count": profile_count, "ids": profile_ids},
        "judge_mode": request.judge_mode,
        "judge_prompt_family": plan.judge_family,
        "comparability": plan.comparability,
        "with_evidence": request.with_evidence,
        "ingest": ingest_summary,
        "sampling": dict(selection.sampling),
    }
    qa_protocol: dict[str, Any] = {
        "benchmark": request.benchmark,
        "isolation_unit": isolation_unit,
        "profiles": {"unit": isolation_unit, "count": profile_count, "ids": profile_ids},
        "chunking": chunking_summary,
        "sampling": dict(selection.sampling),
        "with_evidence": request.with_evidence,
        "evidence_policy": (
            "evidence ids enter the judge prompt only with --with-evidence"
            if request.benchmark == "locomo"
            else "not_applicable"
        ),
        "judge_mode": request.judge_mode,
        "judge_prompt_family": plan.judge_family,
        "judge_prompt_parse_rule": qa_prompts.parse_judge_rule(plan.judge_family),
        "judge_prompts": {key: dict(identity) for key, identity in sorted(judge_prompts.items())},
        "ingest": ingest_summary,
        "digests": {
            "predictions_digest": "stored predictions artifact digest",
            "evaluated_answers_digest": (
                "digest over this result's recorded predicted answers and judge raw/reason/verdict"
            ),
        },
    }
    budget = {
        "max_budget_usd": float(request.max_budget),
        "approver": request.approver,
        "estimated_cost_usd": float(preflight_cost),
        "spent_cost_usd": float(runtime.spent_cost),
        "currency": "USD",
        "answerer_price_per_mtok": configs["answerer"].price.to_dict(),
        "judge_price_per_mtok": configs["judge"].price.to_dict(),
        "enforced": True,
        "llm_calls": runtime.calls,
        "prompt_tokens": runtime.prompt_tokens,
        "completion_tokens": runtime.completion_tokens,
    }
    cost_detail = (
        f"{ingest_summary.get('events', 0)} events, {ingest_summary.get('chunk_count', 0)} chunks; "
        f"QA ingest; adapter {ingest_summary.get('adapter_version')}"
    )
    cost_rows = cost.build_cost_rows(
        cold_cache_build_ms=0.0,
        cold_cache_misses=0,
        warm_r1_ms=0.0,
        warm_items=0,
        r2_ingest_ms=ingest_ms,
        r2_ingest_detail=cost_detail,
    )
    prompt_version = qa_prompts.prompt_version(judge_identity)
    return {
        "schema": schema.RESULT_SCHEMA,
        "run_id": uuid.uuid4().hex,
        "timestamp": telemetry.utc_now_iso(),
        "benchmark": request.benchmark,
        "dataset": verified.pin.dataset_id,
        "dataset_revision": dataset_revision,
        "dataset_sha256": dataset_sha256,
        "license": license_name,
        "split": "full",
        "split_sha256": verified.split_sha256,
        "mode": "qa",
        "arm": request.arm,
        "code_revision": code_revision,
        "harness_version": schema.HARNESS_VERSION,
        "status": "complete",
        "config_digest": config_digest,
        "embedder_model_version": embedder_version,
        "fusion_weights_digest": retrieval_identity.get("fusion_weights_digest"),
        "retrieval_params": retrieval_params,
        "embedding_identity": embedding_identity,
        "reference_protocol": str(retrieval_identity["reference_protocol"]),
        "reference_embedder": str(retrieval_identity["reference_embedder"]),
        "now_basis": str(retrieval_identity["now_basis"]),
        "answerer_model": request.answerer_model,
        "judge_model": request.judge_model,
        "prompt_version": prompt_version,
        "cache_stats": {"hits": 0, "misses": 0, "writes": 0, "entries": 0},
        "latency_ms": (time.perf_counter() - started_perf) * 1000.0,
        "rss_mb": telemetry.current_rss_mb(),
        "limit": request.limit,
        "sample_digest": sample_digest,
        "non_claimable": request.limit is not None,
        "n": len(items),
        "aggregates": aggregates,
        "items": items,
        "determinism_digest": schema.determinism_digest(items),
        "evaluated_answers_digest": schema.qa_evaluated_answers_digest(items),
        "determinism_restores": None,
        "cost_model": cost_rows,
        "answerer_config": configs["answerer"].identity_dict(),
        "judge_config": configs["judge"].identity_dict(),
        "judge_prompt": dict(judge_identity),
        "judge_prompts": {key: dict(identity) for key, identity in sorted(judge_prompts.items())},
        "prompt_identity": dict(judge_identity),
        "judge_caveat": qa_prompts.judge_caveat(
            benchmark=request.benchmark, judge_model=str(request.judge_model)
        ),
        "judge_mode": request.judge_mode,
        "cutoffs": metric_cutoffs,
        "requested_cutoffs": list(plan.requested_cutoffs),
        "cutoff_deviations": list(plan.cutoff_deviations),
        "budget": budget,
        "predictions_digest": predictions_digest,
        "predictions_path": str(predictions_path),
        "stage": stage,
        "comparability": plan.comparability,
        "non_product": plan.non_product,
        "qa_protocol": qa_protocol,
        "tokens_used": runtime.prompt_tokens + runtime.completion_tokens,
    }


def run_qa(
    request: QaRequest,
    *,
    embed_override: Any = None,
    answerer_client: Any = None,
    judge_client: Any = None,
) -> dict[str, Any]:
    started_perf = time.perf_counter()
    plan = _plan_request(request)
    _validate_explicit_runtime(request)
    answerer_identity = qa_prompts.answerer_prompt_identity()
    live_home = request.live_home if request.live_home is not None else default_live_home()
    out_path = Path(request.out_path)
    manifest_path = Path(request.manifest_path)
    dataset_path = Path(request.dataset_path)
    validate_bench_output(out_path, live_home=live_home, protected=(manifest_path, dataset_path))
    if not request.evaluate_only and out_path.exists() and out_path.stat().st_size > 0:
        raise BenchmarkError(f"output exists; pass a fresh --out: {out_path}")
    verified = verify_dataset(request.benchmark, dataset_path, manifest_path=manifest_path)
    pin = verified.pin
    revision = pin.revision
    dataset_sha = pin.sha256
    license_name = pin.license
    if revision is None or dataset_sha is None or license_name is None:
        raise DatasetError("verified dataset entry lacks pinned provenance fields")
    code_revision = request.code_revision if request.code_revision is not None else tested_code_revision()
    selection = _select_questions(request, verified)
    judge_prompts = qa_prompts.prompt_identities(
        request.benchmark,
        family=plan.judge_family,
        questions=[(question.question_type, question.abstention) for question in selection.questions],
    )
    judge_identity = qa_prompts.composite_prompt_identity(
        request.benchmark, family=plan.judge_family, identities=judge_prompts
    )
    configs = _role_configs(
        request,
        plan=plan,
        judge_identity=judge_identity,
        answerer_identity=answerer_identity,
    )
    clients = _resolve_clients(configs, answerer_client, judge_client)
    selected_qids = [question.qid for question in selection.questions]
    sample_digest_value = journal.sample_digest(selected_qids)
    payload = _config_payload(
        request,
        plan=plan,
        dataset_id=pin.dataset_id,
        dataset_revision=revision,
        dataset_sha256=dataset_sha,
        split_sha256=verified.split_sha256,
        code_revision=code_revision,
        judge_identity=judge_identity,
        judge_prompts=judge_prompts,
        answerer_identity=answerer_identity,
        selection=selection,
        sample_digest=sample_digest_value,
    )
    config_digest = sha256_text(canonical_json(payload))
    basis = _basis(
        payload=payload,
        config_digest=config_digest,
        judge_identity=judge_identity,
        judge_prompts=judge_prompts,
        answerer_identity=answerer_identity,
    )
    reference_protocol = REFERENCE_PROTOCOL_QA[request.benchmark]
    if request.evaluate_only:
        predictions_path = _resolve_evaluate_predictions_path(request, out_path)
        validate_bench_output(
            predictions_path,
            live_home=live_home,
            protected=(manifest_path, dataset_path, out_path),
        )
        predictions_doc = _load_predictions(predictions_path)
        _verify_predictions(
            predictions_doc,
            expected_basis=basis,
            expected_qids=selected_qids,
        )
        retrieval_identity = predictions_doc["retrieval_identity"]
        retrievals = _retrievals_from_predictions(predictions_doc, selection)
        ingest_record: dict[str, Any] | None = None
        stage = "evaluate"
        predictions_digest = str(predictions_doc["digest"])
    else:
        predictions_path = (
            Path(request.predictions_path)
            if request.predictions_path is not None
            else _default_predictions_path(out_path)
        )
        validate_bench_output(
            predictions_path,
            live_home=live_home,
            protected=(manifest_path, dataset_path, out_path),
        )
        if predictions_path.exists() and predictions_path.stat().st_size > 0:
            raise BenchmarkError(f"predictions file exists; pass a fresh --out: {predictions_path}")
        retrieval_run = _retrieve(request, plan=plan, selection=selection, embed_override=embed_override)
        retrievals = retrieval_run.retrievals
        ingest_record = retrieval_run.ingest_record
        retrieval_identity = {
            "embedder_model_version": retrieval_run.identity.embedder_model_version,
            "embedding_identity": retrieval_run.identity.to_dict(),
            "fusion_weights_digest": retrieval_run.fusion_weights_digest,
            "now_basis": retrieval_run.now_basis,
            "reference_protocol": reference_protocol,
            "reference_embedder": REFERENCE_EMBEDDER_QA,
            "chunking": dict(retrieval_run.ingest_record.get("chunking", {})),
        }
        stage = "predict" if request.predict_only else "full"
    do_answerer = request.judge_mode == "answerer+judge"
    do_judge = stage != "predict"
    preflight_cost, planned_calls = _plan_calls(
        request,
        selection,
        retrievals,
        plan.cutoffs,
        configs,
        plan.judge_family,
        do_answerer=do_answerer,
        do_judge=do_judge,
    )
    assert request.max_budget is not None
    assert request.approver is not None
    report = qa_llm.preflight_report(
        estimated_cost_usd=preflight_cost,
        max_budget_usd=float(request.max_budget),
        approver=request.approver,
        answerer_model=str(request.answerer_model),
        judge_model=str(request.judge_model),
        planned_calls=planned_calls,
    )
    print(json.dumps(report, sort_keys=True))
    if preflight_cost > float(request.max_budget) + 1e-9:
        raise BenchmarkError(
            f"preflight cost estimate {preflight_cost:.6f} USD exceeds max_budget "
            f"{float(request.max_budget):.6f} USD; refusing before any LLM call"
        )
    runtime = qa_llm.CallRuntime(
        answerer=configs["answerer"],
        judge=configs["judge"],
        clients=clients,
        max_budget=float(request.max_budget),
    )
    items = _evaluate_items(
        request,
        selection,
        retrievals,
        plan.cutoffs,
        plan.judge_family,
        runtime,
        do_answerer=do_answerer,
        do_judge=do_judge,
    )
    if not request.evaluate_only:
        artifact = _build_predictions_document(
            basis=basis,
            retrieval_identity=retrieval_identity,
            selection=selection,
            retrievals=retrievals,
            items=items,
            cutoffs=plan.cutoffs,
        )
        predictions_path.parent.mkdir(parents=True, exist_ok=True)
        predictions_path.write_text(canonical_json(artifact) + "\n", encoding="utf-8")
        predictions_digest = str(artifact["digest"])
    else:
        predictions_digest = str(predictions_doc["digest"])
    result = _build_result(
        request=request,
        plan=plan,
        selection=selection,
        items=items,
        cutoffs=plan.cutoffs,
        configs=configs,
        judge_identity=judge_identity,
        judge_prompts=judge_prompts,
        config_digest=config_digest,
        sample_digest=sample_digest_value,
        code_revision=code_revision,
        verified=verified,
        dataset_revision=revision,
        dataset_sha256=dataset_sha,
        license_name=license_name,
        retrieval_identity=retrieval_identity,
        stage=stage,
        ingest_record=ingest_record,
        predictions_path=predictions_path,
        predictions_digest=predictions_digest,
        preflight_cost=preflight_cost,
        runtime=runtime,
        started_perf=started_perf,
    )
    schema.validate_result(result)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8", newline="\n") as handle:
        journal.append_line(handle, result)
    return result

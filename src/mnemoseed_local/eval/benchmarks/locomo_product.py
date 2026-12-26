"""LoCoMo Mode R R2 product arm over per-conversation isolated profiles."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from mnemoseed_local.eval.benchmarks import locomo, longmemeval, product_arm, runner
from mnemoseed_local.eval.benchmarks.clock import FIXED_NOW_EPOCH
from mnemoseed_local.eval.benchmarks.datasets import VerifiedDataset, select_split
from mnemoseed_local.eval.benchmarks.errors import BenchmarkError, DatasetError, UnsupportedBenchmarkError
from mnemoseed_local.eval.benchmarks.hashing import sha256_text
from mnemoseed_local.eval.benchmarks.metrics import evidence_metric_name
from mnemoseed_local.eval.benchmarks.product_arm import (
    MappedServed,
    ProductEntry,
    ProductSelection,
    ProductTask,
)
from mnemoseed_local.eval.realcorpus_recall.normalize import text_sha256

INGEST_ADAPTER_VERSION = "locomo-product-ingest/1"
_LOCOMO_PROFILE_PREFIX = "locomo-r2-"


def profile_id_for_sample(sample_id: str) -> str:
    return f"{_LOCOMO_PROFILE_PREFIX}{sha256_text(sample_id)[:24]}"


def ingest_payloads(sample: locomo.LocomoSample, profile_id: str) -> locomo.LocomoIngestPayloads:
    return locomo.ingest_payloads(sample, profile_id)


def _session_turns(sample: locomo.LocomoSample, session: locomo.LocomoSession) -> longmemeval.SessionInput:
    return longmemeval.SessionInput(
        session_id=session.session_id,
        turns=tuple(
            longmemeval.Turn(
                role="user" if locomo.event_kind(sample, dialog.speaker) == "user_prompt" else "assistant",
                content=f"{dialog.speaker}: {dialog.text}",
            )
            for dialog in session.dialogs
        ),
        date=session.date,
    )


def _session_hash_index(sample: locomo.LocomoSample) -> dict[str, str]:
    candidates: dict[str, set[str]] = {}
    for session, (_, session_text) in zip(sample.sessions, locomo.session_corpus(sample), strict=True):
        texts: set[str] = {session_text}
        for dialog in session.dialogs:
            role = "user" if locomo.event_kind(sample, dialog.speaker) == "user_prompt" else "assistant"
            content = f"{dialog.speaker}: {dialog.text}"
            texts.add(content)
            texts.add(locomo.dialog_line(dialog))
            texts.add(f"{role}: {content}")
        texts.update(product_arm._product_chunk_texts(_session_turns(sample, session)))
        for text in texts:
            if not text:
                continue
            candidates.setdefault(text_sha256(text), set()).add(session.session_id)
    return {digest: next(iter(sessions)) for digest, sessions in candidates.items() if len(sessions) == 1}


def _dialog_hash_index(sample: locomo.LocomoSample) -> dict[str, str]:
    candidates: dict[str, set[str]] = {}
    for session in sample.sessions:
        for dialog in session.dialogs:
            role = "user" if locomo.event_kind(sample, dialog.speaker) == "user_prompt" else "assistant"
            content = f"{dialog.speaker}: {dialog.text}"
            for text in (content, locomo.dialog_line(dialog), f"{role}: {content}"):
                candidates.setdefault(text_sha256(text), set()).add(dialog.dia_id)
    return {digest: next(iter(ids)) for digest, ids in candidates.items() if len(ids) == 1}


def _resolve_provenance(
    raw_session_id: str | None,
    session_ids: frozenset[str],
    prefix: str,
) -> tuple[bool, str | None]:
    if not isinstance(raw_session_id, str) or not raw_session_id:
        return False, None
    if not raw_session_id.startswith(prefix):
        return True, None
    candidate = raw_session_id[len(prefix) :]
    return True, candidate if candidate in session_ids else None


def map_served(
    sample: locomo.LocomoSample,
    entries: Sequence[ProductEntry],
    *,
    profile_id: str,
    granularity: str,
    provenance_lookup: Callable[[str], str | None],
) -> MappedServed:
    locomo.validate_granularity(granularity)
    prefix = f"{profile_id}/"
    session_ids = frozenset(sample.session_ids)
    session_index = _session_hash_index(sample) if granularity == "session" else {}
    dialog_index = _dialog_hash_index(sample) if granularity == "dialog" else {}
    served: list[str] = []
    seen: set[str] = set()
    fallback_matches = 0
    noise_entries = 0
    for rank, product_entry in enumerate(entries, start=1):
        if product_entry.kind != "chunk":
            served.append(f"{product_arm.NOISE_PREFIX}{product_entry.kind}::{rank}")
            noise_entries += 1
            continue
        has_provenance, provenance_session = _resolve_provenance(
            provenance_lookup(product_entry.id), session_ids, prefix
        )
        if granularity == "session":
            if has_provenance:
                mapped_id = provenance_session
            else:
                mapped_id = session_index.get(text_sha256(product_entry.text))
                if mapped_id is not None:
                    fallback_matches += 1
        else:
            if has_provenance and provenance_session is None:
                mapped_id = None
            else:
                mapped_id = dialog_index.get(text_sha256(product_entry.text))
                if mapped_id is not None and not has_provenance:
                    fallback_matches += 1
        if mapped_id is None:
            served.append(f"{product_arm.NOISE_PREFIX}unmapped::{rank}")
            noise_entries += 1
            continue
        if mapped_id in seen:
            served.append(f"{product_arm.NOISE_PREFIX}duplicate::{rank}")
            noise_entries += 1
            continue
        seen.add(mapped_id)
        served.append(mapped_id)
    return MappedServed(
        served_ids=tuple(served),
        fallback_matches=fallback_matches,
        noise_entries=noise_entries,
    )


def question_recall_clock(question: locomo.LocomoQuestion) -> tuple[float, str]:
    epoch = locomo.parse_locomo_timestamp(question.question_date)
    if epoch is None:
        return FIXED_NOW_EPOCH, "fixed_run_clock"
    return epoch, "question_date"


def now_basis_for(questions: Sequence[locomo.LocomoQuestion]) -> str:
    bases = {question_recall_clock(question)[1] for question in questions}
    if bases == {"fixed_run_clock"}:
        return "fixed_run_clock"
    if "fixed_run_clock" in bases:
        return "question_date_or_fixed_run_clock"
    return "question_date"


class LocomoProductAdapter:
    benchmark = "locomo"
    reference_protocol = locomo.REFERENCE_PROTOCOL
    reference_embedder = locomo.REFERENCE_EMBEDDER
    ingest_adapter_version = INGEST_ADAPTER_VERSION

    def validate(self, request: runner.RunRequest) -> None:
        if request.benchmark != self.benchmark:
            raise UnsupportedBenchmarkError(f"unsupported benchmark: {request.benchmark}")
        if request.arm not in product_arm.R2_ARMS:
            raise UnsupportedBenchmarkError(f"unsupported arm: {request.arm}")
        if request.split == "clean-held-out":
            raise DatasetError(
                "LoCoMo has no clean-held-out split; contamination caveat applies to LongMemEval only"
            )
        if request.split not in locomo.SPLIT_NAMES:
            raise DatasetError(f"unknown split: {request.split}")
        if request.cache_dir is not None:
            raise BenchmarkError("R2 product arm does not use the evaluation embedding cache")
        if request.top_k is not None:
            raise BenchmarkError(
                "top_k override is not accepted on R2 arms; pin k via --matched-k on r2-matched-k"
            )
        requested_granularity(request)
        product_arm._matched_k_value(request)

    def select(self, verified: VerifiedDataset, request: runner.RunRequest) -> ProductSelection:
        samples = locomo.load_samples(verified.path)
        questions = locomo.all_questions(samples)
        selected_qids = select_split(request.split, [question.qid for question in questions], verified.split)
        if not selected_qids:
            raise DatasetError(f"split {request.split} selects no questions")
        selected = frozenset(selected_qids)
        granularity = requested_granularity(request)
        samples_by_id = {sample.sample_id: sample for sample in samples}
        selected_questions = [question for question in questions if question.qid in selected]
        active_samples = {question.sample_id for question in selected_questions}
        units: list[product_arm.IngestUnit] = []
        for sample in samples:
            if sample.sample_id not in active_samples:
                continue
            profile_id = profile_id_for_sample(sample.sample_id)
            payloads = locomo.ingest_payloads(sample, profile_id)
            units.append(
                product_arm.IngestUnit(
                    unit_key=sample.sample_id,
                    profile_id=profile_id,
                    events=payloads.events,
                    session_ends=payloads.session_ends,
                    sessions=len(payloads.ingested_sessions),
                    dropped_sessions=payloads.dropped_sessions,
                    skipped_turns=payloads.skipped_turns,
                    ts_basis=payloads.ts_basis,
                )
            )
        tasks: list[ProductTask] = []
        for question in selected_questions:
            sample = samples_by_id[question.sample_id]
            profile_id = profile_id_for_sample(sample.sample_id)
            clock, _basis = question_recall_clock(question)
            tasks.append(
                ProductTask(
                    unit_key=sample.sample_id,
                    qid=question.qid,
                    question=question.question,
                    profile_id=profile_id,
                    clock=clock,
                    native=sample,
                    item_static={
                        "sample_id": question.sample_id,
                        "category": question.category,
                        "granularity": granularity,
                        "evidence_ids": list(question.evidence),
                    },
                )
            )
        return ProductSelection(
            units=tuple(units),
            tasks=tuple(tasks),
            now_basis=now_basis_for(selected_questions),
        )

    def retrieval_params(
        self,
        request: runner.RunRequest,
        tasks: Sequence[ProductTask],
        hybrid_payload: Mapping[str, Any],
        fusion_digest: str,
    ) -> dict[str, Any]:
        granularity = requested_granularity(request)
        top_k, budget, matched_k = product_arm._arm_k_values(request)
        empty_qids = [task.qid for task in tasks if not task.item_static["evidence_ids"]]
        profiles = len({task.profile_id for task in tasks})
        return {
            "granularity": granularity,
            **product_arm._shared_retrieval_params(
                request,
                hybrid_payload,
                fusion_digest=fusion_digest,
                top_k=top_k,
                budget=budget,
                matched_k=matched_k,
            ),
            "non_headline": request.arm == product_arm.ARM_R2_MATCHED_K
            and request.matched_k != locomo.HEADLINE_TOP_K,
            "reference_top_k_aligned": top_k == locomo.HEADLINE_TOP_K,
            "metric": locomo.metric_disclosure(top_k),
            "reference_headline": locomo.reference_headline(),
            "split_caveat": locomo.split_caveat(),
            "empty_evidence": {
                "policy": "empty evidence counts 1.0",
                "count": len(empty_qids),
                "qids": empty_qids,
            },
            "profiles": {"unit": "per_conversation", "count": profiles},
            "hit_mapping": {
                "kinds": ["chunk"],
                "noise_kinds": ["graph"],
                "provenance_source": "chunk_provenance_session_id",
                "provenance_accepts": "namespaced_session_id_only",
                "fallback": "normalized_text_sha256",
                "duplicates": "first_rank_kept_later_ranks_marked_noise",
                "session_id_namespace": "per_conversation_profile_prefix",
                "noise_prefix": product_arm.NOISE_PREFIX,
                "dialog_mapping": "single_dialog_text_hash",
                "non_headline_semantics": locomo.NON_HEADLINE_SEMANTICS,
            },
            "ingest": {"adapter_version": INGEST_ADAPTER_VERSION},
        }

    def metric_keys(self, request: runner.RunRequest) -> tuple[str, ...]:
        return (evidence_metric_name(top_k_for(request)),)

    def map_served(
        self,
        app: Any,
        task: ProductTask,
        entries: Sequence[ProductEntry],
        request: runner.RunRequest,
    ) -> MappedServed:
        return map_served(
            task.native,
            entries,
            profile_id=task.profile_id,
            granularity=requested_granularity(request),
            provenance_lookup=lambda chunk_id: product_arm.provenance_session_id(app, chunk_id),
        )

    def score(
        self,
        task: ProductTask,
        served_ids: Sequence[str],
        request: runner.RunRequest,
    ) -> tuple[int | None, dict[str, float]]:
        return locomo.score_evidence(
            list(task.item_static["evidence_ids"]),
            served_ids,
            granularity=requested_granularity(request),
            top_k=top_k_for(request),
        )

    def per_category_of(self) -> Callable[[Mapping[str, Any]], str] | None:
        return lambda item: f"category-{item['category']}"


def requested_granularity(request: runner.RunRequest) -> str:
    granularity = request.granularity or locomo.HEADLINE_GRANULARITY
    locomo.validate_granularity(granularity)
    return granularity


def top_k_for(request: runner.RunRequest) -> int:
    top_k, _budget, _matched_k = product_arm._arm_k_values(request)
    return top_k


def run_locomo_product(
    request: runner.RunRequest,
    *,
    embed_override: product_arm.EmbedOverride | None = None,
) -> dict[str, Any]:
    return product_arm.run_product_engine(request, LocomoProductAdapter(), embed_override=embed_override)

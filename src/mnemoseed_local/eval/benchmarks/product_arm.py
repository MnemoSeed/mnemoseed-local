"""LongMemEval Mode R R2 product arm: isolated home, ingest, snapshot, neutral recall."""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from fastapi.testclient import TestClient

from mnemoseed_local import config as config_module
from mnemoseed_local.credential import issue_credential, read_credential_at
from mnemoseed_local.daemon.app import create_app
from mnemoseed_local.eval.benchmarks import cost, envelope, journal, longmemeval, schema, telemetry
from mnemoseed_local.eval.benchmarks.clock import FIXED_NOW_EPOCH, combine_clock_basis
from mnemoseed_local.eval.benchmarks.datasets import (
    SPLIT_NAMES,
    VerifiedDataset,
    select_split,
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
from mnemoseed_local.eval.benchmarks.metrics import (
    DEFAULT_KS,
    DEFAULT_METRICS,
    NDCG_K,
    score_retrieval,
)
from mnemoseed_local.eval.benchmarks.models import (
    EmbedderIdentity,
    product_embedder_identity,
    seed_model_files,
)
from mnemoseed_local.eval.benchmarks.runner import RunRequest, default_temp_root, resolve_model_cache
from mnemoseed_local.eval.realcorpus_recall.manifest import tested_code_revision
from mnemoseed_local.eval.realcorpus_recall.neutral import writable_state_digest
from mnemoseed_local.eval.realcorpus_recall.neutral_app import restore_work_home
from mnemoseed_local.eval.realcorpus_recall.normalize import text_sha256
from mnemoseed_local.rest_client import credential_headers

ARM_R2_DEFAULT = "r2-default"
ARM_R2_MATCHED_K = "r2-matched-k"
R2_ARMS = (ARM_R2_DEFAULT, ARM_R2_MATCHED_K)
DEFAULT_TOP_K = 8
DEFAULT_BUDGET = 800
MATCHED_K_VALUES = (10, 50)
MATCHED_K_BUDGET = 100_000
INGEST_ADAPTER_VERSION = "longmemeval-product-ingest/1"
NOISE_PREFIX = "noise::"
PROFILE_PREFIX = "r2q-"
EMBED_SECTION = 'driver = "bge_m3_onnx"\nmodel_dir = "models/bge-m3"\n'
EMBED_VECTOR_DIMENSIONS = 1024  # bge-m3 dense width


@dataclass(frozen=True)
class EmbedOverride:
    section: str
    identity: EmbedderIdentity
    vector_dimensions: int = EMBED_VECTOR_DIMENSIONS


@dataclass(frozen=True)
class IngestPayloads:
    events: tuple[dict[str, Any], ...]
    session_ends: tuple[dict[str, Any], ...]
    ingested_sessions: tuple[str, ...]
    dropped_sessions: int
    skipped_turns: int
    ts_basis: str


@dataclass(frozen=True)
class ProductEntry:
    kind: str
    id: str
    text: str


@dataclass(frozen=True)
class RecallPayload:
    entries: tuple[ProductEntry, ...]
    tokens_used: int
    floor_dropped: int
    budget_tokens: int | None
    dropped_count: int


@dataclass(frozen=True)
class MappedServed:
    served_ids: tuple[str, ...]
    fallback_matches: int
    noise_entries: int


@dataclass(frozen=True)
class _EntryIngest:
    chunk_count: int
    dropped_sessions: int
    events: int = 0
    sessions: int = 0
    skipped_turns: int = 0


@dataclass(frozen=True)
class _RestorePass:
    restore: int
    items: tuple[dict[str, Any], ...]
    state_digest: str


@dataclass(frozen=True)
class IngestUnit:
    unit_key: str
    profile_id: str
    events: tuple[dict[str, Any], ...]
    session_ends: tuple[dict[str, Any], ...]
    sessions: int
    dropped_sessions: int
    skipped_turns: int
    ts_basis: str


@dataclass(frozen=True)
class ProductTask:
    unit_key: str
    qid: str
    question: str
    profile_id: str
    clock: float
    native: Any
    item_static: Mapping[str, Any]


@dataclass(frozen=True)
class ProductSelection:
    units: tuple[IngestUnit, ...]
    tasks: tuple[ProductTask, ...]
    now_basis: str


class ProductAdapter(Protocol):
    benchmark: str
    reference_protocol: str
    reference_embedder: str
    ingest_adapter_version: str

    def validate(self, request: RunRequest) -> None: ...

    def select(self, verified: VerifiedDataset, request: RunRequest) -> ProductSelection: ...

    def retrieval_params(
        self,
        request: RunRequest,
        tasks: Sequence[ProductTask],
        hybrid_payload: Mapping[str, Any],
        fusion_digest: str,
    ) -> dict[str, Any]: ...

    def metric_keys(self, request: RunRequest) -> tuple[str, ...]: ...

    def map_served(
        self,
        app: Any,
        task: ProductTask,
        entries: Sequence[ProductEntry],
        request: RunRequest,
    ) -> MappedServed: ...

    def score(
        self,
        task: ProductTask,
        served_ids: Sequence[str],
        request: RunRequest,
    ) -> tuple[int | None, dict[str, float]]: ...

    def per_category_of(self) -> Callable[[Mapping[str, Any]], str] | None: ...


def profile_id_for_key(key: str) -> str:
    return f"{PROFILE_PREFIX}{sha256_text(key)[:24]}"


def profile_id_for_qid(qid: str) -> str:
    return profile_id_for_key(qid)


def ingest_session_id(profile_id: str, session_id: str) -> str:
    return f"{profile_id}/{session_id}"


def _combine_clock_basis(bases: Sequence[str], *, dated: str) -> str:
    return combine_clock_basis(bases, dated=dated)


def _combine_basis(bases: Sequence[str]) -> str:
    return combine_clock_basis(bases, dated="session_date")


def ingest_payloads(entry: longmemeval.LongMemEvalEntry, profile_id: str) -> IngestPayloads:
    events: list[dict[str, Any]] = []
    session_ends: list[dict[str, Any]] = []
    ingested_sessions: list[str] = []
    skipped_turns = 0
    bases: list[str] = []
    for session in entry.sessions:
        namespaced = ingest_session_id(profile_id, session.session_id)
        epoch = longmemeval.parse_benchmark_timestamp(session.date)
        if epoch is None:
            epoch = FIXED_NOW_EPOCH
            bases.append("fixed_run_clock")
        else:
            bases.append("session_date")
        session_events: list[dict[str, Any]] = []
        for turn in session.turns:
            if turn.role == "user":
                kind = "user_prompt"
            elif turn.role == "assistant":
                kind = "assistant_message"
            else:
                skipped_turns += 1
                continue
            session_events.append(
                {
                    "host": "generic",
                    "event": kind,
                    "session_id": namespaced,
                    "profile_id": profile_id,
                    "ts": epoch,
                    "content": {"text": turn.content},
                }
            )
        if not session_events:
            continue
        events.extend(session_events)
        ingested_sessions.append(session.session_id)
        session_ends.append({"session_id": namespaced, "profile_id": profile_id, "ts": epoch})
    return IngestPayloads(
        events=tuple(events),
        session_ends=tuple(session_ends),
        ingested_sessions=tuple(ingested_sessions),
        dropped_sessions=len(entry.sessions) - len(ingested_sessions),
        skipped_turns=skipped_turns,
        ts_basis=_combine_basis(bases),
    )


def entry_recall_clock(entry: longmemeval.LongMemEvalEntry) -> tuple[float, str]:
    epoch = longmemeval.parse_benchmark_timestamp(entry.question_date)
    if epoch is None:
        return FIXED_NOW_EPOCH, "fixed_run_clock"
    return epoch, "question_date"


def now_basis_for(entries: Sequence[longmemeval.LongMemEvalEntry]) -> str:
    bases = [entry_recall_clock(entry)[1] for entry in entries]
    return _combine_clock_basis(bases, dated="question_date")


def recall_payload(
    arm: str,
    *,
    profile_id: str,
    query: str,
    matched_k: int = 10,
) -> dict[str, Any]:
    if arm == ARM_R2_DEFAULT:
        return {"profile_id": profile_id, "query": query, "session_id": None}
    if arm == ARM_R2_MATCHED_K:
        if matched_k not in MATCHED_K_VALUES:
            allowed = ", ".join(str(value) for value in MATCHED_K_VALUES)
            raise BenchmarkError(f"matched_k must be one of {allowed}")
        return {
            "profile_id": profile_id,
            "query": query,
            "session_id": None,
            "top_k": matched_k,
            "budget": MATCHED_K_BUDGET,
        }
    raise UnsupportedBenchmarkError(f"unsupported arm: {arm}")


def _require_count(value: object, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise BenchmarkError(f"recall payload: {label} must be an integer >= {minimum}")
    return value


def parse_recall_payload(body: object) -> RecallPayload:
    if not isinstance(body, dict):
        raise BenchmarkError("recall payload must be an object")
    memory = body.get("memory")
    if not isinstance(memory, dict):
        raise BenchmarkError("recall payload: memory object required")
    raw_entries = memory.get("entries")
    if not isinstance(raw_entries, list):
        raise BenchmarkError("recall payload: entries list required")
    entries: list[ProductEntry] = []
    for index, raw in enumerate(raw_entries):
        if not isinstance(raw, dict):
            raise BenchmarkError(f"recall payload: entries[{index}] must be an object")
        kind = raw.get("kind")
        entry_id = raw.get("id")
        if not isinstance(kind, str) or not kind:
            raise BenchmarkError(f"recall payload: entries[{index}].kind invalid")
        if not isinstance(entry_id, str) or not entry_id:
            raise BenchmarkError(f"recall payload: entries[{index}].id invalid")
        text = raw.get("text", "")
        if not isinstance(text, str):
            raise BenchmarkError(f"recall payload: entries[{index}].text invalid")
        if kind == "chunk" and "text" not in raw:
            raise BenchmarkError(f"recall payload: entries[{index}] chunk text missing")
        entries.append(ProductEntry(kind=kind, id=entry_id, text=text))
    tokens_used = _require_count(memory.get("tokens_used"), "tokens_used")
    coverage = memory.get("coverage")
    if not isinstance(coverage, dict):
        raise BenchmarkError("recall payload: coverage object required")
    floor_dropped = _require_count(coverage.get("floor_dropped"), "floor_dropped")
    raw_budget = memory.get("budget_tokens")
    budget = None if raw_budget is None else _require_count(raw_budget, "budget_tokens", minimum=1)
    dropped_count = _require_count(memory.get("dropped_count", 0), "dropped_count")
    return RecallPayload(
        entries=tuple(entries),
        tokens_used=tokens_used,
        floor_dropped=floor_dropped,
        budget_tokens=budget,
        dropped_count=dropped_count,
    )


def _product_chunk_texts(session: longmemeval.SessionInput) -> tuple[str, ...]:
    groups: list[tuple[bool, list[str], list[str]]] = []
    anchored = True
    users: list[str] = []
    assistants: list[str] = []
    open_group = False
    for turn in session.turns:
        if turn.role == "user":
            if open_group:
                groups.append((anchored, users, assistants))
            anchored, users, assistants, open_group = True, [turn.content], [], True
        elif turn.role == "assistant":
            if not open_group or (assistants and not anchored):
                if open_group:
                    groups.append((anchored, users, assistants))
                anchored, users, assistants, open_group = False, [], [turn.content], True
            else:
                assistants.append(turn.content)
    if open_group:
        groups.append((anchored, users, assistants))
    texts: list[str] = []
    for _anchored, group_users, group_assistants in groups:
        parts: list[str] = []
        if group_users:
            parts.append("user: " + " ".join(group_users))
        if group_assistants:
            parts.append("assistant: " + " ".join(group_assistants))
        if parts:
            texts.append("\n".join(parts))
    return tuple(texts)


def _session_text_hash_index(entry: longmemeval.LongMemEvalEntry) -> dict[str, str]:
    candidates: dict[str, set[str]] = {}
    for session in entry.sessions:
        texts: set[str] = set()
        user_turns = [turn.content for turn in session.turns if turn.role == "user"]
        if user_turns:
            texts.add("\n".join(user_turns))
        texts.update(turn.content for turn in session.turns)
        texts.update(_product_chunk_texts(session))
        for text in texts:
            candidates.setdefault(text_sha256(text), set()).add(session.session_id)
    return {digest: next(iter(sessions)) for digest, sessions in candidates.items() if len(sessions) == 1}


def _resolve_provenance_session(
    raw_session_id: str | None,
    entry_sessions: frozenset[str],
    prefix: str,
) -> tuple[bool, str | None]:
    if not isinstance(raw_session_id, str) or not raw_session_id:
        return False, None
    if not raw_session_id.startswith(prefix):
        return True, None
    candidate = raw_session_id[len(prefix) :]
    return True, candidate if candidate in entry_sessions else None


def map_served_sessions(
    entry: longmemeval.LongMemEvalEntry,
    entries: Sequence[ProductEntry],
    *,
    profile_id: str,
    provenance_lookup: Callable[[str], str | None],
) -> MappedServed:
    entry_sessions = frozenset(entry.session_ids)
    prefix = f"{profile_id}/"
    hash_index = _session_text_hash_index(entry)
    served: list[str] = []
    seen: set[str] = set()
    fallback_matches = 0
    noise_entries = 0
    for rank, product_entry in enumerate(entries, start=1):
        if product_entry.kind != "chunk":
            served.append(f"{NOISE_PREFIX}{product_entry.kind}::{rank}")
            noise_entries += 1
            continue
        has_provenance, session_id = _resolve_provenance_session(
            provenance_lookup(product_entry.id), entry_sessions, prefix
        )
        if not has_provenance:
            fallback = hash_index.get(text_sha256(product_entry.text))
            if fallback is not None:
                session_id = fallback
                fallback_matches += 1
        if session_id is None:
            served.append(f"{NOISE_PREFIX}unmapped::{rank}")
            noise_entries += 1
            continue
        if session_id in seen:
            served.append(f"{NOISE_PREFIX}duplicate::{rank}")
            noise_entries += 1
            continue
        seen.add(session_id)
        served.append(session_id)
    return MappedServed(
        served_ids=tuple(served),
        fallback_matches=fallback_matches,
        noise_entries=noise_entries,
    )


def require_equal_digests(left: str, right: str, *, label: str = "restore") -> None:
    if left != right:
        raise BenchmarkError(f"{label} digest mismatch: {left} != {right}")


def require_neutral_state_unchanged(before: str, after: str) -> None:
    if before != after:
        raise BenchmarkError(f"neutral recall mutated the restored home: {before} != {after}")


@contextmanager
def _pinned_home(home: Path) -> Iterator[None]:
    resolved = Path(home).resolve()
    previous_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    previous_cwd = os.getcwd()
    previous_dir = config_module.CONFIG_DIR
    previous_path = config_module.CONFIG_PATH
    changed_cwd = False
    try:
        os.environ["MNEMOSEED_LOCAL_HOME"] = str(resolved)
        os.chdir(resolved)
        changed_cwd = True
        config_module.CONFIG_DIR = resolved
        config_module.CONFIG_PATH = resolved / "config.toml"
        yield
    finally:
        config_module.CONFIG_DIR = previous_dir
        config_module.CONFIG_PATH = previous_path
        if previous_home is None:
            os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
        else:
            os.environ["MNEMOSEED_LOCAL_HOME"] = previous_home
        if changed_cwd:
            os.chdir(previous_cwd)


def _release_daemon_log(home: Path) -> None:
    import logging

    target = logging.getLogger("mnemoseed_local")
    resolved = Path(home).resolve()
    for handler in list(target.handlers):
        filename = getattr(handler, "baseFilename", None)
        if filename is None:
            continue
        try:
            inside = Path(filename).resolve().is_relative_to(resolved)
        except OSError, ValueError:
            continue
        if inside:
            target.removeHandler(handler)
            handler.close()


@contextmanager
def _open_app(home: Path, *, neutral: bool) -> Iterator[tuple[Any, TestClient]]:
    resolved = Path(home).resolve()
    with _pinned_home(resolved):
        token = issue_credential() if not neutral else read_credential_at(resolved)
        app = create_app(neutral=neutral)
        client = TestClient(app, headers=credential_headers(token))
        try:
            with client:
                yield app, client
        finally:
            client.close()
            if not neutral:
                _release_daemon_log(resolved)


def _embed_settings(
    model_dir: Path,
    *,
    tree_sha256: str,
    embed_override: EmbedOverride | None,
) -> tuple[EmbedderIdentity, str, int]:
    if embed_override is not None:
        return embed_override.identity, embed_override.section, embed_override.vector_dimensions
    identity = product_embedder_identity(model_dir, tree_sha256=tree_sha256)
    return identity, EMBED_SECTION, EMBED_VECTOR_DIMENSIONS


def _write_config(
    home: Path,
    *,
    port: int,
    embed_section: str,
    vector_dimensions: int,
) -> None:
    text = (
        'preset = "embedded"\n'
        f'baseurl = "http://127.0.0.1:{port}"\n'
        "[storage.vector]\n"
        'uri = "chunks.lance"\n'
        f"dimensions = {vector_dimensions}\n"
        "[storage.graph]\n"
        'path = "graph.db"\n'
        "[storage.graph.instances.isolated]\n"
        'driver = "sqlite_graph"\n'
        'path = "isolated.db"\n'
        "[storage.meta]\n"
        'path = "meta.db"\n'
        "[storage.embed]\n"
        f"{embed_section.rstrip()}\n"
        "[dream]\n"
        "auto_trigger = false\n"
        "floor_pool_points = 1000000\n"
        "idle_min_sec = 86400\n"
        "[dream.llm.dream]\n"
        'driver = "stub"\n'
        'model = "stub"\n'
        "[decay]\n"
        "enabled = false\n"
        "[capture]\n"
        "auto_recall = false\n"
        "idle_flush_sec = 600\n"
    )
    (home / "config.toml").write_text(text, encoding="utf-8")


def _hybrid_payload(hybrid: Any) -> dict[str, Any]:
    return {
        "weight_semantic": float(hybrid.weight_semantic),
        "weight_cue_overlap": float(hybrid.weight_cue_overlap),
        "weight_decay": float(hybrid.weight_decay),
        "weight_centrality": float(hybrid.weight_centrality),
        "weight_lexical_content": float(hybrid.weight_lexical_content),
        "min_decay": float(hybrid.min_decay),
        "min_similarity": float(hybrid.min_similarity),
        "rescue_min_decay": float(hybrid.rescue_min_decay),
        "rescue_cue_min": float(hybrid.rescue_cue_min),
        "vector_top_k": int(hybrid.vector_top_k),
        "graph_top_k": int(hybrid.graph_top_k),
        "centrality_saturation": int(hybrid.centrality_saturation),
    }


def _product_hybrid_snapshot() -> tuple[dict[str, Any], str]:
    from mnemoseed_local.config import DEFAULT_RECALL_RESCUE_CUE_MIN, DEFAULT_RECALL_RESCUE_FLOOR
    from mnemoseed_local.retrieve.hybrid import HybridConfig

    hybrid = HybridConfig(
        rescue_min_decay=DEFAULT_RECALL_RESCUE_FLOOR,
        rescue_cue_min=DEFAULT_RECALL_RESCUE_CUE_MIN,
    )
    payload = _hybrid_payload(hybrid)
    return payload, sha256_text(canonical_json(payload))


def _arm_k_values(request: RunRequest) -> tuple[int, int, int | None]:
    if request.arm == ARM_R2_MATCHED_K:
        return request.matched_k, MATCHED_K_BUDGET, request.matched_k
    return DEFAULT_TOP_K, DEFAULT_BUDGET, None


def _matched_k_value(request: RunRequest) -> int:
    if request.arm == ARM_R2_MATCHED_K and request.matched_k not in MATCHED_K_VALUES:
        allowed = ", ".join(str(value) for value in MATCHED_K_VALUES)
        raise BenchmarkError(f"matched_k must be one of {allowed}")
    return request.matched_k


def _shared_retrieval_params(
    request: RunRequest,
    hybrid_payload: Mapping[str, Any],
    *,
    fusion_digest: str,
    top_k: int,
    budget: int,
    matched_k: int | None,
) -> dict[str, Any]:
    return {
        "sub_arm": request.arm,
        "top_k": top_k,
        "budget": budget,
        "budget_constraining": request.arm == ARM_R2_DEFAULT,
        "matched_k": matched_k,
        "floor": hybrid_payload["min_similarity"],
        "min_similarity": hybrid_payload["min_similarity"],
        "min_decay": hybrid_payload["min_decay"],
        "rescue_min_decay": hybrid_payload["rescue_min_decay"],
        "rescue_cue_min": hybrid_payload["rescue_cue_min"],
        "vector_top_k": hybrid_payload["vector_top_k"],
        "graph_top_k": hybrid_payload["graph_top_k"],
        "similarity": "product_hybrid",
        "fusion_weights_digest": fusion_digest,
        "now_fixed_epoch": FIXED_NOW_EPOCH,
    }


_LONGMEMEVAL_HIT_MAPPING = {
    "kinds": ["chunk"],
    "noise_kinds": ["graph"],
    "provenance_source": "chunk_provenance_session_id",
    "provenance_accepts": "namespaced_session_id_only",
    "fallback": "normalized_text_sha256",
    "duplicates": "first_rank_kept_later_ranks_marked_noise",
    "session_id_namespace": "per_question_profile_prefix",
    "noise_prefix": NOISE_PREFIX,
}


class LongMemEvalProductAdapter:
    benchmark = "longmemeval"
    reference_protocol = longmemeval.REFERENCE_PROTOCOL
    reference_embedder = longmemeval.REFERENCE_EMBEDDER
    ingest_adapter_version = INGEST_ADAPTER_VERSION

    def validate(self, request: RunRequest) -> None:
        if request.benchmark != self.benchmark:
            raise UnsupportedBenchmarkError(f"unsupported benchmark: {request.benchmark}")
        if request.arm not in R2_ARMS:
            raise UnsupportedBenchmarkError(f"unsupported arm: {request.arm}")
        if request.split not in SPLIT_NAMES:
            raise DatasetError(f"unknown split: {request.split}")
        if request.cache_dir is not None:
            raise BenchmarkError("R2 product arm does not use the evaluation embedding cache")
        if request.granularity is not None:
            raise UnsupportedBenchmarkError("granularity override applies to LoCoMo arms only")
        if request.top_k is not None:
            raise BenchmarkError("top_k override applies to LoCoMo arms only")
        _matched_k_value(request)

    def select(self, verified: VerifiedDataset, request: RunRequest) -> ProductSelection:
        entries = longmemeval.load_entries(verified.path)
        selected_qids = select_split(request.split, [entry.qid for entry in entries], verified.split)
        if not selected_qids:
            raise DatasetError(f"split {request.split} selects no questions")
        entries_by_qid = {entry.qid: entry for entry in entries}
        selected_entries = [entries_by_qid[qid] for qid in selected_qids]
        units: list[IngestUnit] = []
        tasks: list[ProductTask] = []
        for entry in selected_entries:
            profile_id = profile_id_for_qid(entry.qid)
            payloads = ingest_payloads(entry, profile_id)
            units.append(
                IngestUnit(
                    unit_key=entry.qid,
                    profile_id=profile_id,
                    events=payloads.events,
                    session_ends=payloads.session_ends,
                    sessions=len(payloads.ingested_sessions),
                    dropped_sessions=payloads.dropped_sessions,
                    skipped_turns=payloads.skipped_turns,
                    ts_basis=payloads.ts_basis,
                )
            )
            clock, _basis = entry_recall_clock(entry)
            tasks.append(
                ProductTask(
                    unit_key=entry.qid,
                    qid=entry.qid,
                    question=entry.question,
                    profile_id=profile_id,
                    clock=clock,
                    native=entry,
                    item_static={
                        "question_type": entry.question_type,
                        "answer_session_ids": list(entry.answer_session_ids),
                    },
                )
            )
        return ProductSelection(
            units=tuple(units),
            tasks=tuple(tasks),
            now_basis=now_basis_for(selected_entries),
        )

    def retrieval_params(
        self,
        request: RunRequest,
        tasks: Sequence[ProductTask],
        hybrid_payload: Mapping[str, Any],
        fusion_digest: str,
    ) -> dict[str, Any]:
        top_k, budget, matched_k = _arm_k_values(request)
        return {
            "granularity": "chunk_session_mapped",
            **_shared_retrieval_params(
                request,
                hybrid_payload,
                fusion_digest=fusion_digest,
                top_k=top_k,
                budget=budget,
                matched_k=matched_k,
            ),
            "hit_mapping": dict(_LONGMEMEVAL_HIT_MAPPING),
            "ingest": {"adapter_version": INGEST_ADAPTER_VERSION},
        }

    def metric_keys(self, request: RunRequest) -> tuple[str, ...]:
        return DEFAULT_METRICS

    def map_served(
        self,
        app: Any,
        task: ProductTask,
        entries: Sequence[ProductEntry],
        request: RunRequest,
    ) -> MappedServed:
        return map_served_sessions(
            task.native,
            entries,
            profile_id=task.profile_id,
            provenance_lookup=lambda chunk_id: provenance_session_id(app, chunk_id),
        )

    def score(
        self,
        task: ProductTask,
        served_ids: Sequence[str],
        request: RunRequest,
    ) -> tuple[int | None, dict[str, float]]:
        answers = list(task.item_static["answer_session_ids"])
        answer_set = frozenset(answers)
        hit_rank = next(
            (rank for rank, session_id in enumerate(served_ids, start=1) if session_id in answer_set),
            None,
        )
        return hit_rank, score_retrieval(served_ids, answers, ks=DEFAULT_KS, ndcg_k=NDCG_K)

    def per_category_of(self) -> Callable[[Mapping[str, Any]], str] | None:
        return None


def _config_digest(
    *,
    request: RunRequest,
    adapter: ProductAdapter,
    dataset_id: str,
    dataset_revision: str,
    dataset_sha256: str,
    split_sha256: str,
    identity: EmbedderIdentity,
    retrieval_params: Mapping[str, Any],
    code_revision: str,
    now_basis: str,
    fusion_digest: str,
) -> str:
    payload = {
        "benchmark": request.benchmark,
        "mode": request.mode,
        "arm": request.arm,
        "matched_k": request.matched_k if request.arm == ARM_R2_MATCHED_K else None,
        "dataset": dataset_id,
        "dataset_revision": dataset_revision,
        "dataset_sha256": dataset_sha256,
        "split": request.split,
        "split_sha256": split_sha256,
        "code_revision": code_revision,
        "embedder_model_version": identity.embedder_model_version,
        "embedding_identity": envelope.embedding_identity_dict(identity),
        "fusion_weights_digest": fusion_digest,
        "retrieval_params": dict(retrieval_params),
        "reference_protocol": adapter.reference_protocol,
        "reference_embedder": adapter.reference_embedder,
        "now_basis": now_basis,
        "now_fixed_epoch": FIXED_NOW_EPOCH,
        "harness_version": schema.HARNESS_VERSION,
    }
    return sha256_text(canonical_json(payload))


_UNIT_COUNT_FIELDS = ("events", "sessions", "chunk_count", "dropped_sessions", "skipped_turns")


def _entry_counts(entry: _EntryIngest) -> dict[str, int]:
    return {
        "events": entry.events,
        "sessions": entry.sessions,
        "chunk_count": entry.chunk_count,
        "dropped_sessions": entry.dropped_sessions,
        "skipped_turns": entry.skipped_turns,
    }


def _parse_unit_counts(value: object) -> dict[str, int] | None:
    if not isinstance(value, Mapping):
        return None
    parsed: dict[str, int] = {}
    for field in _UNIT_COUNT_FIELDS:
        raw = value.get(field)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return None
        parsed[field] = raw
    return parsed


def _empty_ingest_record(adapter: ProductAdapter) -> dict[str, Any]:
    return {
        "adapter_version": adapter.ingest_adapter_version,
        "events": 0,
        "sessions": 0,
        "chunk_count": 0,
        "dropped_sessions": 0,
        "skipped_turns": 0,
        "ts_basis": "session_date",
        "elapsed_ms": None,
        "config": {},
        "per_unit": {},
        "resumed_qids": [],
    }


def _post_json(client: TestClient, path: str, payload: Mapping[str, Any], *, expected: int) -> dict[str, Any]:
    try:
        response = client.post(path, json=dict(payload))
    except Exception as exc:
        raise BenchmarkError(f"{path} request failed: {exc}") from exc
    if response.status_code != expected:
        detail = response.text[:200]
        raise BenchmarkError(f"{path} returned status {response.status_code}: {detail}")
    try:
        body = response.json()
    except ValueError as exc:
        raise BenchmarkError(f"{path} returned malformed JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise BenchmarkError(f"{path} returned a non-object body")
    return body


def _assert_ingest_config(app: Any, identity: EmbedderIdentity) -> dict[str, Any]:
    config_obj = app.state.config
    flags = {
        "preset": str(config_obj.preset),
        "dream_auto_trigger": bool(config_obj.dream.auto_trigger),
        "capture_auto_recall": bool(config_obj.capture.auto_recall),
        "decay_enabled": bool(config_obj.decay.enabled),
        "embed_driver": str(app.state.stores.embed.info.name),
    }
    if flags["dream_auto_trigger"] or flags["capture_auto_recall"]:
        raise BenchmarkError("interactive capture and dream loops must be disabled for R2 ingest")
    if flags["embed_driver"] != identity.driver:
        raise BenchmarkError(
            f"product embedder {flags['embed_driver']!r} differs from recorded {identity.driver!r}"
        )
    parsed = urlparse(str(config_obj.baseurl))
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise BenchmarkError(f"benchmark home baseurl must be loopback: {config_obj.baseurl}")
    if parsed.port is not None:
        assert_bench_port(parsed.port)
    return flags


def _ingest_units(
    home: Path,
    units: Sequence[IngestUnit],
    *,
    identity: EmbedderIdentity,
    adapter: ProductAdapter,
) -> tuple[dict[str, Any], dict[str, _EntryIngest]]:
    per_unit: dict[str, _EntryIngest] = {}
    events_sent = 0
    sessions_ingested = 0
    chunks_created = 0
    dropped_total = 0
    skipped_total = 0
    bases: list[str] = []
    flags: dict[str, Any] = {}
    started = time.perf_counter()
    with _open_app(home, neutral=False) as (app, client):
        flags = _assert_ingest_config(app, identity)
        for unit in units:
            bases.append(unit.ts_basis)
            unit_events = 0
            for event in unit.events:
                body = _post_json(client, "/ingest", event, expected=202)
                if body.get("status") != "accepted":
                    raise BenchmarkError(f"/ingest returned unexpected status for {unit.unit_key}")
                events_sent += 1
                unit_events += 1
            unit_chunks = 0
            for end in unit.session_ends:
                body = _post_json(client, "/session/end", end, expected=200)
                if body.get("status") != "settled":
                    raise BenchmarkError(f"/session/end returned unexpected status for {unit.unit_key}")
                new_chunk = body.get("new_chunk")
                if isinstance(new_chunk, bool) or not isinstance(new_chunk, int) or new_chunk < 0:
                    raise BenchmarkError(f"/session/end returned malformed new_chunk for {unit.unit_key}")
                unit_chunks += new_chunk
            sessions_ingested += unit.sessions
            chunks_created += unit_chunks
            dropped_total += unit.dropped_sessions
            skipped_total += unit.skipped_turns
            per_unit[unit.unit_key] = _EntryIngest(
                chunk_count=unit_chunks,
                dropped_sessions=unit.dropped_sessions,
                events=unit_events,
                sessions=unit.sessions,
                skipped_turns=unit.skipped_turns,
            )
    elapsed = (time.perf_counter() - started) * 1000.0
    record = {
        "adapter_version": adapter.ingest_adapter_version,
        "events": events_sent,
        "sessions": sessions_ingested,
        "chunk_count": chunks_created,
        "dropped_sessions": dropped_total,
        "skipped_turns": skipped_total,
        "ts_basis": _combine_basis(bases),
        "elapsed_ms": elapsed,
        "config": flags,
        "per_unit": {unit.unit_key: _entry_counts(per_unit[unit.unit_key]) for unit in units},
        "resumed_qids": [],
    }
    return record, per_unit


def _resumed_unit_counts(
    path: Path,
    *,
    config_digest: str,
    units: Sequence[IngestUnit],
) -> dict[str, dict[str, int]]:
    if not path.exists() or path.stat().st_size == 0:
        return {}
    selected = {unit.unit_key for unit in units}
    result_counts: dict[str, dict[str, int]] = {}
    item_counts: dict[str, dict[str, int]] = {}
    for record in journal.read_jsonl(path):
        if record.get("config_digest") != config_digest:
            continue
        if record.get("record") == "item":
            unit_key = record.get("unit_key")
            parsed = _parse_unit_counts(record.get("unit_counts"))
            if isinstance(unit_key, str) and unit_key in selected and parsed is not None:
                item_counts[unit_key] = parsed
            continue
        if record.get("schema") != schema.RESULT_SCHEMA:
            continue
        params = record.get("retrieval_params")
        ingest = params.get("ingest") if isinstance(params, dict) else None
        per_unit = ingest.get("per_unit") if isinstance(ingest, dict) else None
        if not isinstance(per_unit, dict):
            continue
        for key, value in per_unit.items():
            if not isinstance(key, str) or key not in selected:
                continue
            parsed = _parse_unit_counts(value)
            if parsed is not None:
                result_counts[key] = parsed
    counts = dict(item_counts)
    counts.update(result_counts)
    return counts


def _merge_ingest_record(
    record: Mapping[str, Any],
    *,
    prior_unit_counts: Mapping[str, Mapping[str, int]],
    units: Sequence[IngestUnit],
    resumed_unit_keys: frozenset[str],
    resumed_qids: Sequence[str],
    require_complete: bool = True,
) -> dict[str, Any]:
    raw_per_unit = record.get("per_unit")
    per_unit: dict[str, dict[str, int]] = {}
    if isinstance(raw_per_unit, Mapping):
        for key, value in raw_per_unit.items():
            if isinstance(key, str) and isinstance(value, Mapping):
                per_unit[key] = {field: int(value.get(field, 0)) for field in _UNIT_COUNT_FIELDS}
    for unit in units:
        if unit.unit_key in per_unit:
            continue
        if unit.unit_key in resumed_unit_keys and unit.unit_key in prior_unit_counts:
            per_unit[unit.unit_key] = dict(prior_unit_counts[unit.unit_key])
        elif require_complete and unit.unit_key in resumed_unit_keys:
            raise BenchmarkError(f"resumed unit {unit.unit_key} has no recorded ingest counts")
    merged = dict(record)
    merged["per_unit"] = per_unit
    for field in _UNIT_COUNT_FIELDS:
        merged[field] = sum(entry.get(field, 0) for entry in per_unit.values())
    merged["ts_basis"] = _combine_basis([unit.ts_basis for unit in units])
    merged["resumed_qids"] = list(resumed_qids)
    return merged


def provenance_session_id(app: Any, chunk_id: str) -> str | None:
    stamp = app.state.stores.vector.get_chunk(chunk_id)
    if stamp is None:
        return None
    session_id = stamp.provenance.session_id
    return session_id if isinstance(session_id, str) and session_id else None


def _recall_pass(
    *,
    home: Path,
    tasks: Sequence[ProductTask],
    unit_ingest: Mapping[str, _EntryIngest],
    adapter: ProductAdapter,
    request: RunRequest,
    fusion_digest: str,
    restore_index: int,
    on_item: Callable[[dict[str, Any], str, _EntryIngest], None] | None,
) -> _RestorePass:
    items: list[dict[str, Any]] = []
    with _open_app(home, neutral=True) as (app, client):
        if (
            getattr(app.state, "neutral", None) is not True
            or getattr(app.state.memory, "neutral", None) is not True
        ):
            raise BenchmarkError("recall must run on the neutral surface")
        actual_fusion = sha256_text(canonical_json(_hybrid_payload(app.state.memory.retriever.config)))
        if actual_fusion != fusion_digest:
            raise BenchmarkError("product retrieval weights differ from the recorded fusion digest")
        before = writable_state_digest(home).digest
        for task in tasks:
            app.state.memory._clock = lambda value=task.clock: value
            payload = recall_payload(
                request.arm,
                profile_id=task.profile_id,
                query=task.question,
                matched_k=request.matched_k,
            )
            started = time.perf_counter()
            body = _post_json(client, "/memory/recall", payload, expected=200)
            latency_ms = (time.perf_counter() - started) * 1000.0
            parsed = parse_recall_payload(body)
            mapped = adapter.map_served(app, task, parsed.entries, request)
            hit_rank, metrics = adapter.score(task, mapped.served_ids, request)
            ingest = unit_ingest.get(task.unit_key, _EntryIngest(chunk_count=0, dropped_sessions=0))
            item: dict[str, Any] = {
                "qid": task.qid,
                "served_ids": list(mapped.served_ids),
                "hit_rank": hit_rank,
                "metrics": metrics,
                "corpus_size": max(ingest.chunk_count, len(mapped.served_ids)),
                "dropped_sessions": ingest.dropped_sessions,
                "fallback_matches": mapped.fallback_matches,
                "latency_ms": latency_ms,
                "judge": None,
                "tokens_used": parsed.tokens_used,
                "floor_dropped": parsed.floor_dropped,
                "returned_count": len(mapped.served_ids),
            }
            item.update(task.item_static)
            items.append(item)
            if on_item is not None:
                on_item(item, task.unit_key, ingest)
        after = writable_state_digest(home).digest
        require_neutral_state_unchanged(before, after)
    return _RestorePass(restore=restore_index, items=tuple(items), state_digest=after)


def _item_projection(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "qid": item["qid"],
        "served_ids": list(item["served_ids"]),
        "hit_rank": item.get("hit_rank"),
        "metrics": dict(item["metrics"]),
    }


def _combined_items(
    tasks: Sequence[ProductTask],
    resumed: Mapping[str, dict[str, Any]],
    pass_items: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_qid = {str(item["qid"]): dict(item) for item in pass_items}
    combined: list[dict[str, Any]] = []
    for task in tasks:
        if task.qid in by_qid:
            combined.append(by_qid[task.qid])
        elif task.qid in resumed:
            combined.append(resumed[task.qid])
        else:
            raise BenchmarkError(f"restore pass omitted item {task.qid}")
    return combined


def run_product_engine(
    request: RunRequest,
    adapter: ProductAdapter,
    *,
    embed_override: EmbedOverride | None = None,
) -> dict[str, Any]:
    run_started = time.perf_counter()
    if request.mode != "retrieval":
        raise UnsupportedBenchmarkError(f"unsupported mode: {request.mode}")
    if request.limit is not None and request.limit < 1:
        raise BenchmarkError("limit must be a positive integer")
    if request.code_revision is not None and not request.code_revision.strip():
        raise BenchmarkError("code_revision must be non-empty when provided")
    adapter.validate(request)
    live_home = request.live_home if request.live_home is not None else default_live_home()
    temp_root = request.temp_root if request.temp_root is not None else default_temp_root()
    model_cache = resolve_model_cache(request)
    out_path = Path(request.out_path)
    manifest_path = Path(request.manifest_path)
    dataset_path = Path(request.dataset_path)
    validate_bench_output(out_path, live_home=live_home, protected=(manifest_path, dataset_path))
    if out_path.exists() and not request.resume and out_path.stat().st_size > 0:
        raise BenchmarkError(f"output exists; pass --resume to append: {out_path}")
    verified = verify_dataset(request.benchmark, dataset_path, manifest_path=manifest_path)
    selection = adapter.select(verified, request)
    selected_tasks = list(selection.tasks)
    if request.limit is not None:
        selected_tasks = selected_tasks[: request.limit]
    if not selected_tasks:
        raise DatasetError(f"split {request.split} selects no questions")
    selected_qids = [task.qid for task in selected_tasks]
    sample_digest = journal.sample_digest(selected_qids)
    selected_unit_keys = {task.unit_key for task in selected_tasks}
    units = [unit for unit in selection.units if unit.unit_key in selected_unit_keys]
    validate_bench_temp_root(temp_root, live_home=live_home)
    temp_root.mkdir(parents=True, exist_ok=True)
    revision = verified.pin.revision
    dataset_sha = verified.pin.sha256
    license_name = verified.pin.license
    if revision is None or dataset_sha is None or license_name is None:
        raise DatasetError("verified dataset entry lacks pinned provenance fields")
    code_revision = request.code_revision if request.code_revision is not None else tested_code_revision()
    now_basis = selection.now_basis
    hybrid_payload, fusion_digest = _product_hybrid_snapshot()
    params = adapter.retrieval_params(request, selected_tasks, hybrid_payload, fusion_digest)
    metric_keys = adapter.metric_keys(request)

    with tempfile.TemporaryDirectory(prefix="r2-", dir=temp_root) as scratch:
        scratch_root = Path(scratch)
        work_home = scratch_root / "work" / "home"
        work_home.mkdir(parents=True)
        model_dir = work_home / "models" / "bge-m3"
        seed = seed_model_files(model_cache, model_dir)
        identity, embed_section, vector_dimensions = _embed_settings(
            model_dir, tree_sha256=seed.model_tree_sha256, embed_override=embed_override
        )
        port = allocate_bench_port()
        assert_bench_port(port)
        _write_config(
            work_home,
            port=port,
            embed_section=embed_section,
            vector_dimensions=vector_dimensions,
        )
        pin_bench_config(work_home, live_home=live_home, allow_relative=True)
        config_digest = _config_digest(
            request=request,
            adapter=adapter,
            dataset_id=verified.pin.dataset_id,
            dataset_revision=revision,
            dataset_sha256=dataset_sha,
            split_sha256=verified.split_sha256,
            identity=identity,
            retrieval_params=params,
            code_revision=code_revision,
            now_basis=now_basis,
            fusion_digest=fusion_digest,
        )
        resumed = (
            journal.resume_items(out_path, config_digest=config_digest, selected_qids=selected_qids)
            if request.resume
            else {}
        )
        resumed_qids = [qid for qid in selected_qids if qid in resumed]
        resumed_unit_keys = frozenset(task.unit_key for task in selected_tasks if task.qid in resumed)
        prior_unit_counts = (
            _resumed_unit_counts(out_path, config_digest=config_digest, units=units)
            if request.resume and resumed
            else {}
        )
        pending_tasks = [task for task in selected_tasks if task.qid not in resumed]
        verification_only = not pending_tasks
        work_tasks = selected_tasks if verification_only else pending_tasks
        work_unit_keys = {task.unit_key for task in work_tasks}
        work_units = [unit for unit in units if unit.unit_key in work_unit_keys]
        items_by_qid: dict[str, dict[str, Any]] = {
            qid: resumed[qid] for qid in selected_qids if qid in resumed
        }
        ingest_record = _merge_ingest_record(
            _empty_ingest_record(adapter),
            prior_unit_counts=prior_unit_counts,
            units=units,
            resumed_unit_keys=resumed_unit_keys,
            resumed_qids=resumed_qids,
            require_complete=False,
        )
        restores_done: list[dict[str, Any]] = []
        failure: Exception | None = None
        run_id = uuid.uuid4().hex
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("a", encoding="utf-8", newline="\n") as handle:

            def _on_item(item: dict[str, Any], unit_key: str, unit_ingest: _EntryIngest) -> None:
                items_by_qid[str(item["qid"])] = item
                journal.append_line(
                    handle,
                    {
                        "record": "item",
                        "config_digest": config_digest,
                        "run_id": run_id,
                        "timestamp": telemetry.utc_now_iso(),
                        "unit_key": unit_key,
                        "unit_counts": _entry_counts(unit_ingest),
                        "item": item,
                    },
                )

            try:
                fresh_record, unit_ingest = _ingest_units(
                    work_home, work_units, identity=identity, adapter=adapter
                )
                ingest_record = _merge_ingest_record(
                    fresh_record,
                    prior_unit_counts=prior_unit_counts,
                    units=units,
                    resumed_unit_keys=resumed_unit_keys,
                    resumed_qids=resumed_qids,
                )
                restore_root = scratch_root / "restores"
                pass1_items: list[dict[str, Any]] | None = None
                for restore_index in (1, 2):
                    restored = restore_work_home(work_home, restore_root, index=restore_index)
                    restore_pass = _recall_pass(
                        home=restored,
                        tasks=work_tasks,
                        unit_ingest=unit_ingest,
                        adapter=adapter,
                        request=request,
                        fusion_digest=fusion_digest,
                        restore_index=restore_index,
                        on_item=_on_item if restore_index == 1 and not verification_only else None,
                    )
                    combined = _combined_items(selected_tasks, resumed, restore_pass.items)
                    restores_done.append(
                        {
                            "restore": restore_index,
                            "digest": schema.determinism_digest(combined),
                            "state_digest": restore_pass.state_digest,
                        }
                    )
                    if restore_index == 1:
                        pass1_items = combined
                        if not verification_only:
                            for item in restore_pass.items:
                                items_by_qid[str(item["qid"])] = item
                assert pass1_items is not None
                require_equal_digests(restores_done[0]["digest"], restores_done[1]["digest"], label="restore")
                if verification_only:
                    for task in selected_tasks:
                        computed = next(item for item in pass1_items if item["qid"] == task.qid)
                        if _item_projection(computed) != _item_projection(resumed[task.qid]):
                            raise BenchmarkError(
                                f"resumed item for {task.qid} disagrees with the restore replay"
                            )
                    items_by_qid = {qid: resumed[qid] for qid in selected_qids}
                else:
                    items_by_qid = {str(item["qid"]): item for item in pass1_items}
            except Exception as exc:
                failure = exc
            status = "partial" if failure is not None else "complete"
            items = [items_by_qid[qid] for qid in selected_qids if qid in items_by_qid]
            final_digest = schema.determinism_digest(items)
            if status == "complete":
                require_equal_digests(restores_done[0]["digest"], final_digest, label="restore")
                restores_for_result = restores_done
            else:
                restores_for_result = [entry for entry in restores_done if entry["digest"] == final_digest]
            result_params = {**params, "ingest": ingest_record}
            ingest_ms = ingest_record.get("elapsed_ms")
            elapsed_detail = f"{ingest_ms:.1f} ms" if isinstance(ingest_ms, int | float) else "not measured"
            detail = (
                f"cumulative {ingest_record['events']} events, {ingest_record['chunk_count']} chunks; "
                f"this-run ingest {elapsed_detail}; "
                f"{identity.driver} seeded, uncached product embeddings; "
                f"adapter {adapter.ingest_adapter_version}"
            )
            cost_rows = cost.build_cost_rows(
                cold_cache_build_ms=0.0,
                cold_cache_misses=0,
                warm_r1_ms=0.0,
                warm_items=0,
                r2_ingest_ms=ingest_ms if isinstance(ingest_ms, int | float) else None,
                r2_ingest_detail=detail,
            )
            result = envelope.build_result(
                request=request,
                run_id=run_id,
                dataset_id=verified.pin.dataset_id,
                dataset_revision=revision,
                dataset_sha256=dataset_sha,
                license_name=license_name,
                split_sha256=verified.split_sha256,
                config_digest=config_digest,
                identity=identity,
                retrieval_params=result_params,
                now_basis=now_basis,
                sample_digest=sample_digest,
                items=items,
                cache_stats={"hits": 0, "misses": 0, "writes": 0, "entries": 0, "mode": "disabled"},
                latency_ms=(time.perf_counter() - run_started) * 1000.0,
                rss_mb=telemetry.current_rss_mb(),
                cost_rows=cost_rows,
                status=status,
                code_revision=code_revision,
                fusion_weights_digest=fusion_digest,
                determinism_restores=restores_for_result or None,
                reference_protocol=adapter.reference_protocol,
                reference_embedder=adapter.reference_embedder,
                metric_keys=metric_keys,
                per_category_of=adapter.per_category_of(),
            )
            schema.validate_result(result)
            journal.append_line(handle, result)
        if failure is not None:
            raise BenchmarkError(f"run incomplete: {failure}") from failure
        return result


def run_product(
    request: RunRequest,
    *,
    embed_override: EmbedOverride | None = None,
) -> dict[str, Any]:
    return run_product_engine(request, LongMemEvalProductAdapter(), embed_override=embed_override)

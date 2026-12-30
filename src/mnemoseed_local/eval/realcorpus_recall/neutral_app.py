"""Evaluation-only neutral app: factory, in-process surface and replay proof steps."""

from __future__ import annotations

import os
import shutil
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mnemoseed_local import config as config_module
from mnemoseed_local.credential import read_credential_at, read_credential_or_none
from mnemoseed_local.daemon.app import create_app
from mnemoseed_local.dream.delta import estimate_tokens
from mnemoseed_local.eval.realcorpus_recall import isolation
from mnemoseed_local.eval.realcorpus_recall.funnel import (
    ExplainView,
    FunnelCandidate,
    WindowHit,
)
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.neutral import (
    DigestReport,
    assert_neutral_ready,
    preflight_neutral_readiness,
    writable_state_digest,
)
from mnemoseed_local.eval.realcorpus_recall.normalize import text_sha256
from mnemoseed_local.eval.realcorpus_recall.replay import validate_truncation_entries
from mnemoseed_local.rest_client import credential_headers
from mnemoseed_local.retrieve.hybrid import _chunk_cue_overlap
from mnemoseed_local.schema.stamp import ChunkStamp, is_explicit_pin
from mnemoseed_local.storage.ports import ChunkFilter, DynamicRank, StaticAdmission

ASGI_TARGET = "mnemoseed_local.eval.realcorpus_recall.neutral_app:create"
HEALTH_TIMEOUT_S = 120.0


def create() -> FastAPI:
    app = create_app(neutral=True)
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def neutral_lifespan(scope: Any) -> AsyncIterator[Any]:
        preflight_neutral_readiness(config_module.CONFIG_PATH)
        async with inner(scope) as state:
            app.state.neutral_readiness = assert_neutral_ready(app.state)
            yield state

    app.router.lifespan_context = neutral_lifespan
    return app


def _retriever(memory: Any) -> Any:
    retriever = getattr(memory, "retriever", None)
    if retriever is None:
        raise InvalidRun("neutral surface: the memory exposes no retriever")
    if not callable(getattr(retriever, "explicit_filter", None)):
        raise InvalidRun("neutral surface: the retriever exposes no explicit filter")
    return retriever


def _hybrid_config(memory: Any) -> Any:
    config = getattr(_retriever(memory), "config", None)
    if config is None:
        raise InvalidRun("neutral surface: the retriever exposes no config")
    return config


def _product_filter(profile_id: str, retriever: Any) -> ChunkFilter:
    """The vector track's admission filter: the product-side explicit recall
    surface factory."""
    factory = getattr(retriever, "explicit_filter", None)
    if not callable(factory):
        raise InvalidRun("neutral surface: the retriever exposes no explicit filter")
    return cast(ChunkFilter, factory(profile_id))


def _scan_windows(
    *,
    stores: Any,
    embedding: Any,
    chunk_filter: ChunkFilter,
    families: set[str],
    window_multiples: tuple[int, ...],
    vector_top_k: int,
) -> tuple[WindowHit, ...]:
    hits: list[WindowHit] = []
    for multiple in window_multiples:
        depth = multiple * vector_top_k
        results = stores.vector.search(list(embedding.dense), embedding.sparse, chunk_filter, depth)
        matching = [hit for hit in results if getattr(hit.chunk, "chunk_id", None) in families]
        similarity = max((float(hit.similarity) for hit in matching), default=None)
        hits.append(
            WindowHit(
                label="k" if multiple == 1 else f"{multiple}k",
                depth=depth,
                returned=len(results),
                present=bool(matching),
                member_similarity=similarity,
                edge_score=float(results[-1].similarity) if results else None,
            )
        )
    return tuple(hits)


def _window_hits(
    *,
    stores: Any,
    hybrid: Any,
    retriever: Any,
    profile_id: str,
    query: str,
    family_ids: Sequence[str],
    window_multiples: tuple[int, ...],
) -> tuple[tuple[WindowHit, ...], tuple[WindowHit, ...]]:
    families = set(family_ids)
    embedding = stores.embed.embed(query)
    product = _scan_windows(
        stores=stores,
        embedding=embedding,
        chunk_filter=_product_filter(profile_id, retriever),
        families=families,
        window_multiples=window_multiples,
        vector_top_k=hybrid.vector_top_k,
    )
    relaxed = _scan_windows(
        stores=stores,
        embedding=embedding,
        chunk_filter=ChunkFilter(profile_id=profile_id),
        families=families,
        window_multiples=window_multiples,
        vector_top_k=hybrid.vector_top_k,
    )
    return product, relaxed


@dataclass(frozen=True)
class _TargetGate:
    target_decay_weight: float | None = None
    target_consolidated: bool | None = None
    target_explicit_pin: bool | None = None
    target_tokens: int | None = None
    consolidated_gated: bool = False
    decay_gated: bool = False
    gate_detail: str | None = None


def _resolve_target(stores: Any, family_ids: Sequence[str]) -> ChunkStamp | None:
    for chunk_id in family_ids:
        chunk = cast(ChunkStamp | None, stores.vector.get_chunk(chunk_id))
        if chunk is not None:
            return chunk
    return None


def _target_stamp_facts(target: ChunkStamp, family_ids: Sequence[str]) -> tuple[float, bool, bool, str]:
    try:
        weight = float(target.decay_weight)
        consolidated = bool(target.consolidated)
        explicit_pin = is_explicit_pin(target.provenance.source)
        text = target.text
        if not isinstance(text, str):
            raise TypeError("target text is not a string")
    except (AttributeError, TypeError, ValueError) as exc:
        raise InvalidRun(f"unresolved target facts: {family_ids[0] if family_ids else ''}: {exc}") from exc
    return weight, consolidated, explicit_pin, text


def _decay_gate_detail(
    rank: DynamicRank,
    *,
    weight: float,
    explicit_pin: bool,
    cues: Any,
    target: ChunkStamp,
    hybrid: Any,
) -> str | None:
    if not rank.admits(weight, explicit_pin=explicit_pin):
        return "decay_below_floor"
    if weight < rank.min_decay and _chunk_cue_overlap(cues, target) < hybrid.rescue_cue_min:
        return "rescue_cue_below_min"
    return None


def _target_gate(
    *,
    memory: Any,
    stores: Any,
    hybrid: Any,
    retriever: Any,
    profile_id: str,
    query: str,
    family_ids: Sequence[str],
) -> _TargetGate:
    target = _resolve_target(stores, family_ids)
    if target is None:
        return _TargetGate()
    weight, target_consolidated, explicit_pin, text = _target_stamp_facts(target, family_ids)
    product_filter = _product_filter(profile_id, retriever)
    admission = StaticAdmission.from_filter(product_filter)
    rank = DynamicRank.from_filter(product_filter)
    consolidated = admission.consolidated is not None and target_consolidated != admission.consolidated
    cues = memory._cues.extract(query).cues
    decay_detail = _decay_gate_detail(
        rank,
        weight=weight,
        explicit_pin=explicit_pin,
        cues=cues,
        target=target,
        hybrid=hybrid,
    )
    gate_detail: str | None
    if consolidated and decay_detail is not None:
        gate_detail = f"consolidated+{decay_detail}"
    elif consolidated:
        gate_detail = "consolidated"
    else:
        gate_detail = decay_detail
    return _TargetGate(
        target_decay_weight=weight,
        target_consolidated=target_consolidated,
        target_explicit_pin=explicit_pin,
        target_tokens=estimate_tokens(text),
        consolidated_gated=consolidated,
        decay_gated=decay_detail is not None,
        gate_detail=gate_detail,
    )


def explain_view_from(
    explain: Any,
    *,
    memory: Any,
    stores: Any,
    family_ids: Sequence[str],
    window_multiples: tuple[int, ...] = (1, 2, 4),
) -> ExplainView:
    """Project one explain payload onto the funnel view. The recorded decay
    floors and rescue settings are informational: the explicit recall surface
    this view describes applies none of them."""
    hybrid = _hybrid_config(memory)
    retriever = _retriever(memory)
    assembler_config = memory._assembler.config
    profile_id = str(explain.profile_id)
    query = str(explain.query)
    gate = _target_gate(
        memory=memory,
        stores=stores,
        hybrid=hybrid,
        retriever=retriever,
        profile_id=profile_id,
        query=query,
        family_ids=family_ids,
    )
    candidates = tuple(
        FunnelCandidate(
            rank=index + 1,
            kind=str(candidate.kind),
            id=str(candidate.id),
            score=float(candidate.score),
            breakdown=dict(candidate.breakdown),
            rescued=bool(candidate.rescued),
            expired_window=bool(candidate.expired_window),
            selection_score=candidate.selection_score,
        )
        for index, candidate in enumerate(explain.candidates)
    )
    windows, relaxed_windows = _window_hits(
        stores=stores,
        hybrid=hybrid,
        retriever=retriever,
        profile_id=profile_id,
        query=query,
        family_ids=family_ids,
        window_multiples=window_multiples,
    )
    return ExplainView(
        profile_id=profile_id,
        query=query,
        candidates=candidates,
        windows=windows,
        relaxed_windows=relaxed_windows,
        window_multiples=tuple(window_multiples),
        vector_hits=int(explain.vector_hits),
        graph_hits=int(explain.graph_hits),
        floor_dropped=int(explain.floor_dropped),
        top_k=int(assembler_config.top_k),
        budget_tokens=int(assembler_config.budget_tokens),
        vector_top_k=int(hybrid.vector_top_k),
        min_similarity=float(hybrid.min_similarity),
        min_decay=float(hybrid.min_decay),
        rescue_min_decay=float(hybrid.rescue_min_decay),
        rescue_cue_min=float(hybrid.rescue_cue_min),
        target_decay_weight=gate.target_decay_weight,
        target_consolidated=gate.target_consolidated,
        target_explicit_pin=gate.target_explicit_pin,
        target_tokens=gate.target_tokens,
        consolidated_gated=gate.consolidated_gated,
        decay_gated=gate.decay_gated,
        gate_detail=gate.gate_detail,
    )


class InProcessSurface:
    neutral = True

    def __init__(
        self,
        app: FastAPI,
        client: TestClient,
        *,
        window_multiples: tuple[int, ...] = (1, 2, 4),
    ) -> None:
        self._app = app
        self._client = client
        self._window_multiples = window_multiples

    def explain(self, *, profile_id: str, query: str, family_ids: Sequence[str]) -> ExplainView:
        memory = self._app.state.memory
        return explain_view_from(
            memory.explain(profile_id=profile_id, query=query),
            memory=memory,
            stores=self._app.state.stores,
            family_ids=family_ids,
            window_multiples=self._window_multiples,
        )

    def recall(self, *, profile_id: str, query: str) -> dict[str, Any]:
        response = self._client.post("/memory/recall", json={"profile_id": profile_id, "query": query})
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        return body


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


@contextmanager
def open_neutral_app(home: Path, *, credential: str | None = None) -> Iterator[InProcessSurface]:
    resolved = Path(home).resolve()
    with _pinned_home(resolved):
        initial = credential if credential is not None else (read_credential_or_none() or "")
        app = create()
        client = TestClient(app, headers=credential_headers(initial))
        try:
            with client:
                token = credential if credential is not None else read_credential_at(resolved)
                client.headers.update(credential_headers(token))
                yield InProcessSurface(app, client)
        finally:
            client.close()


@dataclass(frozen=True)
class ProbeRequest:
    qid: str
    profile_id: str
    query: str
    family_ids: tuple[str, ...]
    family_hashes: tuple[str, ...]


@dataclass(frozen=True)
class WarmupResult:
    home: Path
    healthy: bool
    healthz: dict[str, Any]
    digest_a: DigestReport


@dataclass(frozen=True)
class ProbeOutcome:
    qid: str
    hit: bool
    rank: int | None
    tokens_used: int
    served_ids: tuple[str, ...]
    truncated_entries: int = 0
    truncated_ratio: float = 0.0
    hit_truncated: bool = False


@dataclass(frozen=True)
class ProbePass:
    """One probe pass's outcomes, digest and truncation aggregates; the replay
    proof consumes only the outcomes and the digest."""

    outcomes: tuple[ProbeOutcome, ...]
    digest_b: DigestReport
    truncated_entries: int = 0
    truncated_probes: int = 0
    truncated_ratio: float = 0.0
    truncated_probe_ratio: float = 0.0
    truncated_hits: int = 0


@dataclass(frozen=True)
class HomeReplay:
    home: Path
    healthy: bool
    healthz: dict[str, Any]
    digest_a: DigestReport
    digest_b: DigestReport
    equal: bool
    changed: tuple[tuple[str, str, str], ...]
    hits: int
    rank: int | None
    tokens_used: int
    baseline_sha256: str
    probes: tuple[ProbeOutcome, ...]


def restore_work_home(snapshot_copy: Path, temp_root: Path, *, index: int) -> Path:
    isolation.validate_temp_root(temp_root, snapshot_copy)
    isolation.validate_source(snapshot_copy)
    target = Path(temp_root) / f"replay-{index}"
    if target.exists():
        raise InvalidRun(f"replay home exists: {target}")
    try:
        shutil.copytree(snapshot_copy, target, copy_function=shutil.copy2)
    except OSError as exc:
        raise InvalidRun(f"cannot restore replay home: {exc}") from exc
    isolation.pin_home_in_config(target, live_home=snapshot_copy, allow_relative=True)
    return target


def _exit_detail(code: int) -> str:
    return f"daemon exited with exit code {code}"


def _refusal(prefix: str, home: Path, stderr_path: Path, detail: str = "") -> InvalidRun:
    tail = isolation.bounded_stderr_tail(stderr_path, secret=isolation.home_credential(home))
    source = tail or detail.strip()
    if source.startswith(prefix):
        return InvalidRun(source)
    return InvalidRun(f"{prefix}: {source}" if source else prefix)


def clean_stop(handle: isolation.DaemonHandle) -> None:
    isolation.stop_daemon(handle, graceful=True)


def _healthz(handle: isolation.DaemonHandle) -> dict[str, Any]:
    import httpx

    try:
        response = httpx.get(f"{handle.base_url}/healthz", timeout=5.0)
    except httpx.HTTPError as exc:
        raise InvalidRun(f"neutral healthz failed: {exc}") from exc
    if response.status_code != 200:
        raise InvalidRun(f"neutral healthz status {response.status_code}")
    try:
        body: Any = response.json()
    except ValueError as exc:
        raise InvalidRun(f"neutral healthz: malformed JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise InvalidRun("neutral healthz: response is not an object")
    return body


def warm_up_home(home: Path, *, timeout_s: float = HEALTH_TIMEOUT_S, port: int | None = None) -> WarmupResult:
    resolved = Path(home)
    chosen = port if port is not None else isolation.allocate_spare_port()
    isolation.assert_port_is_spare(chosen)
    stderr_path = resolved.parent / f"warmup-{chosen}.stderr.log"
    try:
        handle = isolation.launch_daemon(
            resolved,
            chosen,
            app_target=ASGI_TARGET,
            factory=True,
            new_process_group=True,
            stderr_path=stderr_path,
            timeout_s=timeout_s,
            neutral_factory=True,
        )
    except InvalidRun as exc:
        raise _refusal("neutral warm-up refused", resolved, stderr_path, str(exc)) from exc
    try:
        exit_code = handle.process.poll()
        if exit_code is not None:
            raise _refusal("neutral warm-up refused", resolved, stderr_path, _exit_detail(exit_code))
        healthz = _healthz(handle)
    finally:
        clean_stop(handle)
    return WarmupResult(
        home=resolved,
        healthy=True,
        healthz=healthz,
        digest_a=writable_state_digest(resolved),
    )


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidRun(f"neutral recall: malformed {label}")
    return value


def _parse_recall_body(body: Any) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(body, dict):
        raise InvalidRun("neutral recall: malformed response body")
    memory = body.get("memory")
    if not isinstance(memory, dict):
        raise InvalidRun("neutral recall: malformed memory object")
    entries = memory.get("entries")
    if not isinstance(entries, list):
        raise InvalidRun("neutral recall: malformed entries list")
    tokens = memory.get("tokens_used")
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        raise InvalidRun("neutral recall: malformed tokens_used")
    parsed: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise InvalidRun("neutral recall: malformed entry")
        _require_text(entry.get("kind"), "entry kind")
        _require_text(entry.get("id"), "entry id")
        if "text" in entry:
            if not isinstance(entry["text"], str):
                raise InvalidRun("neutral recall: malformed entry text")
        elif entry.get("kind") == "chunk":
            raise InvalidRun("neutral recall: malformed entry text")
        parsed.append(entry)
    try:
        validate_truncation_entries(entries)
    except ValueError as exc:
        raise InvalidRun(f"neutral recall: malformed entry truncation: {exc}") from exc
    return parsed, tokens


def _first_family_rank(
    entries: Sequence[Any], family_ids: Sequence[str], family_hashes: Sequence[str]
) -> int | None:
    ids = set(family_ids)
    hashes = set(family_hashes)
    for index, entry in enumerate(entries, start=1):
        if entry.get("kind") != "chunk":
            continue
        if entry.get("id") in ids:
            return index
        if text_sha256(str(entry.get("text", ""))) in hashes:
            return index
    return None


def serve_probe_pass(
    home: Path,
    probes: Sequence[ProbeRequest],
    *,
    timeout_s: float = HEALTH_TIMEOUT_S,
) -> ProbePass:
    resolved = Path(home)
    port = isolation.allocate_spare_port()
    stderr_path = resolved.parent / f"serve-{port}.stderr.log"
    try:
        handle = isolation.launch_daemon(
            resolved,
            port,
            app_target=ASGI_TARGET,
            factory=True,
            new_process_group=True,
            stderr_path=stderr_path,
            timeout_s=timeout_s,
            neutral_factory=True,
        )
    except InvalidRun as exc:
        raise _refusal("neutral probe pass refused", resolved, stderr_path, str(exc)) from exc
    outcomes: list[ProbeOutcome] = []
    served_entries = 0
    truncated_entries = 0
    truncated_probes = 0
    truncated_hits = 0
    try:
        headers = credential_headers(read_credential_at(resolved))
        exit_code = handle.process.poll()
        if exit_code is not None:
            raise _refusal("neutral probe pass refused", resolved, stderr_path, _exit_detail(exit_code))
        _healthz(handle)
        import httpx

        with httpx.Client(base_url=handle.base_url, headers=headers, timeout=timeout_s) as client:
            for probe in probes:
                response = client.post(
                    "/memory/recall", json={"profile_id": probe.profile_id, "query": probe.query}
                )
                if response.status_code != 200:
                    raise InvalidRun(f"recall status {response.status_code} for {probe.qid}")
                try:
                    body: Any = response.json()
                except ValueError as exc:
                    raise InvalidRun(f"neutral recall: malformed JSON for {probe.qid}") from exc
                entries, tokens_used = _parse_recall_body(body)
                rank = _first_family_rank(entries, probe.family_ids, probe.family_hashes)
                truncated = sum(1 for entry in entries if entry["truncated"])
                hit_truncated = rank is not None and bool(entries[rank - 1]["truncated"])
                served_entries += len(entries)
                truncated_entries += truncated
                truncated_probes += 1 if truncated else 0
                truncated_hits += 1 if hit_truncated else 0
                outcomes.append(
                    ProbeOutcome(
                        qid=probe.qid,
                        hit=rank is not None,
                        rank=rank,
                        tokens_used=tokens_used,
                        served_ids=tuple(str(entry.get("id")) for entry in entries),
                        truncated_entries=truncated,
                        truncated_ratio=truncated / len(entries) if entries else 0.0,
                        hit_truncated=hit_truncated,
                    )
                )
    finally:
        clean_stop(handle)
    return ProbePass(
        outcomes=tuple(outcomes),
        digest_b=writable_state_digest(resolved),
        truncated_entries=truncated_entries,
        truncated_probes=truncated_probes,
        truncated_ratio=truncated_entries / served_entries if served_entries else 0.0,
        truncated_probe_ratio=truncated_probes / len(outcomes) if outcomes else 0.0,
        truncated_hits=truncated_hits,
    )


def replay_home(
    snapshot_copy: Path,
    temp_root: Path,
    *,
    index: int,
    probes: Sequence[ProbeRequest],
    baseline_sha256: str,
) -> HomeReplay:
    home = restore_work_home(snapshot_copy, temp_root, index=index)
    warm = warm_up_home(home)
    served = serve_probe_pass(home, probes)
    ranks = [outcome.rank for outcome in served.outcomes if outcome.rank is not None]
    return HomeReplay(
        home=home,
        healthy=warm.healthy,
        healthz=warm.healthz,
        digest_a=warm.digest_a,
        digest_b=served.digest_b,
        equal=warm.digest_a.digest == served.digest_b.digest,
        changed=warm.digest_a.diff(served.digest_b),
        hits=sum(1 for outcome in served.outcomes if outcome.hit),
        rank=min(ranks) if ranks else None,
        tokens_used=sum(outcome.tokens_used for outcome in served.outcomes),
        baseline_sha256=baseline_sha256,
        probes=served.outcomes,
    )

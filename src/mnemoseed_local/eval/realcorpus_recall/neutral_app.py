"""Evaluation-only neutral app: factory, in-process surface and replay proof steps."""

from __future__ import annotations

import os
import shutil
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mnemoseed_local import config as config_module
from mnemoseed_local.credential import read_credential_at, read_credential_or_none
from mnemoseed_local.daemon.app import create_app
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
from mnemoseed_local.rest_client import credential_headers
from mnemoseed_local.storage.ports import ChunkFilter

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


def _hybrid_config(memory: Any) -> Any:
    retriever = getattr(memory, "retriever", None)
    config = getattr(retriever, "config", None)
    if config is None:
        raise InvalidRun("neutral surface: the retriever exposes no config")
    return config


def _window_hits(
    *,
    stores: Any,
    memory: Any,
    profile_id: str,
    query: str,
    family_ids: Sequence[str],
    window_multiples: tuple[int, ...],
) -> tuple[WindowHit, ...]:
    hybrid = _hybrid_config(memory)
    families = set(family_ids)
    embedding = stores.embed.embed(query)
    profile_filter = ChunkFilter(
        profile_id=profile_id,
        min_decay=hybrid.min_decay,
        pin_min_decay=hybrid.rescue_min_decay,
        consolidated=False,
    )
    hits: list[WindowHit] = []
    for multiple in window_multiples:
        depth = multiple * hybrid.vector_top_k
        results = stores.vector.search(list(embedding.dense), embedding.sparse, profile_filter, depth)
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


def explain_view_from(
    explain: Any,
    *,
    memory: Any,
    stores: Any,
    family_ids: Sequence[str],
    window_multiples: tuple[int, ...] = (1, 2, 4),
) -> ExplainView:
    hybrid = _hybrid_config(memory)
    assembler_config = memory._assembler.config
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
    return ExplainView(
        profile_id=str(explain.profile_id),
        query=str(explain.query),
        candidates=candidates,
        windows=_window_hits(
            stores=stores,
            memory=memory,
            profile_id=str(explain.profile_id),
            query=str(explain.query),
            family_ids=family_ids,
            window_multiples=window_multiples,
        ),
        window_multiples=tuple(window_multiples),
        vector_hits=int(explain.vector_hits),
        graph_hits=int(explain.graph_hits),
        floor_dropped=int(explain.floor_dropped),
        top_k=int(assembler_config.top_k),
        budget_tokens=int(assembler_config.budget_tokens),
        vector_top_k=int(hybrid.vector_top_k),
        min_similarity=float(hybrid.min_similarity),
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


@dataclass(frozen=True)
class ProbePass:
    outcomes: tuple[ProbeOutcome, ...]
    digest_b: DigestReport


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
                outcomes.append(
                    ProbeOutcome(
                        qid=probe.qid,
                        hit=rank is not None,
                        rank=rank,
                        tokens_used=tokens_used,
                        served_ids=tuple(str(entry.get("id")) for entry in entries),
                    )
                )
    finally:
        clean_stop(handle)
    return ProbePass(outcomes=tuple(outcomes), digest_b=writable_state_digest(resolved))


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

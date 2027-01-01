"""Neutral constructor behaviour of the daemon memory service and app boot."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import sqlite3
import sys
import threading
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from unittest import mock

import auth_support
import pytest
from fastapi.testclient import TestClient

import mnemoseed_local.daemon.app as app_module
from mnemoseed_local import config as config_module
from mnemoseed_local.config import Config, load_config
from mnemoseed_local.credential import credential_path
from mnemoseed_local.daemon.app import create_app
from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.eval.realcorpus_recall.neutral import DigestReport, writable_state_digest
from mnemoseed_local.retrieve.cues import CueExtractor
from mnemoseed_local.retrieve.readview import RecallVectorView
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.ports import GraphFlag, RecallSurface


def _load_neutral_fixture() -> Any:
    name = "p1_neutral_fixture"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / "test_eval_realcorpus_recall" / "neutral_fixture.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


FIXTURE = _load_neutral_fixture()
FIXED_CLOCK: float = FIXTURE.FIXED_CLOCK
FIXED_CREDENTIAL: str = FIXTURE.FIXED_CREDENTIAL
FIXED_INSTANCE_ID: str = FIXTURE.FIXED_INSTANCE_ID
FIXED_PID: int = FIXTURE.FIXED_PID
GOLDEN_QUERY: str = FIXTURE.GOLDEN_QUERY
PROFILE: str = FIXTURE.PROFILE
GOLDEN_PATH = (
    Path(__file__).resolve().parent / "test_eval_realcorpus_recall" / "golden" / "offstate-golden-v1.json"
)


@contextlib.contextmanager
def _pinned_home(home: Path) -> Iterator[None]:
    previous_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    previous_cwd = os.getcwd()
    previous_dir = config_module.CONFIG_DIR
    previous_path = config_module.CONFIG_PATH
    os.environ["MNEMOSEED_LOCAL_HOME"] = str(home)
    os.chdir(home)
    config_module.CONFIG_DIR = home
    config_module.CONFIG_PATH = home / "config.toml"
    try:
        yield
    finally:
        os.chdir(previous_cwd)
        config_module.CONFIG_DIR = previous_dir
        config_module.CONFIG_PATH = previous_path
        if previous_home is None:
            os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
        else:
            os.environ["MNEMOSEED_LOCAL_HOME"] = previous_home


@contextlib.contextmanager
def _frozen_environment(home: Path, *, clock: float = FIXED_CLOCK) -> Iterator[None]:
    with (
        _pinned_home(home),
        mock.patch("time.time", lambda: clock),
        mock.patch("os.getpid", lambda: FIXED_PID),
    ):
        yield


def _build_home(tmp_path: Path, *, options: Any = None) -> Path:
    if options is None:
        return FIXTURE.build_fixture_home(tmp_path / "fixture")
    return FIXTURE.build_fixture_home(tmp_path / "fixture", options=options)


@contextlib.contextmanager
def _open_app(
    home: Path, *, neutral: bool | None, clock: float = FIXED_CLOCK
) -> Iterator[tuple[Any, TestClient]]:
    with _frozen_environment(home, clock=clock):
        app = create_app() if neutral is None else create_app(neutral=neutral)
        app.state.instance_id = FIXED_INSTANCE_ID
        client = TestClient(app, headers=auth_support.credential_headers(FIXED_CREDENTIAL))
        try:
            with client:
                app.state.memory._clock = lambda: clock
                yield app, client
        finally:
            client.close()


@contextlib.contextmanager
def _memory_service(
    home: Path, *, neutral: bool | None, clock: float = FIXED_CLOCK
) -> Iterator[tuple[MemoryService, Stores]]:
    with _pinned_home(home):
        config = load_config(home / "config.toml")
        stores = build_stores(config)
        service: MemoryService | None = None
        try:
            if neutral is None:
                service = MemoryService(stores, config, clock=lambda: clock)
            else:
                service = MemoryService(stores, config, clock=lambda: clock, neutral=neutral)
            yield service, stores
        finally:
            if service is not None:
                service.close()
            asyncio.run(stores.close())


@dataclass(frozen=True)
class _Capture:
    body: dict[str, Any]
    digest: DigestReport


def _canon(body: object) -> bytes:
    return json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _canon_app(app: Any) -> str:
    routes = sorted(
        (getattr(route, "path", ""), tuple(sorted(getattr(route, "methods", ()) or ())))
        for route in app.routes
    )
    return json.dumps(
        {"neutral": app.state.neutral, "routes": routes},
        sort_keys=True,
        separators=(",", ":"),
        default=list,
    )


def _capture(home: Path, *, neutral: bool | None, clock: float = FIXED_CLOCK) -> _Capture:
    with _open_app(home, neutral=neutral, clock=clock) as (_app, client):
        response = client.post("/memory/recall", json={"profile_id": PROFILE, "query": GOLDEN_QUERY})
        response.raise_for_status()
        body = dict(response.json())
    return _Capture(body=body, digest=writable_state_digest(home))


def test_neutral_recall_writes_nothing(tmp_path: Path) -> None:
    home = _build_home(tmp_path)
    with _memory_service(home, neutral=True) as (service, _stores):
        before = writable_state_digest(home)
        body = service.recall(profile_id=PROFILE, query=GOLDEN_QUERY)
    after = writable_state_digest(home)
    assert [entry["id"] for entry in body["memory"]["entries"]] == ["golden-target", "golden-node"]
    assert after.digest == before.digest


def test_default_recall_still_writes(tmp_path: Path) -> None:
    home = _build_home(tmp_path)
    with _memory_service(home, neutral=None) as (service, _stores):
        assert any(thread.name == "reinforce-worker" for thread in threading.enumerate())
        before = writable_state_digest(home)
        body = service.recall(profile_id=PROFILE, query=GOLDEN_QUERY)
    after = writable_state_digest(home)
    assert [entry["id"] for entry in body["memory"]["entries"]] == ["golden-target", "golden-node"]
    assert after.digest != before.digest


def test_default_equals_absent_arg(tmp_path: Path) -> None:
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    fixture = _build_home(tmp_path)
    default_home = FIXTURE.fresh_copy(fixture, tmp_path / "default")
    false_home = FIXTURE.fresh_copy(fixture, tmp_path / "false")
    with _pinned_home(default_home):
        assert _canon_app(create_app()) == _canon_app(create_app(neutral=False))
    default_capture = _capture(default_home, neutral=None)
    false_capture = _capture(false_home, neutral=False)
    assert _canon(default_capture.body) == _canon(false_capture.body)
    assert _canon(default_capture.body) == golden["payload"].encode("utf-8")
    assert _canon(false_capture.body) == golden["payload"].encode("utf-8")
    assert default_capture.digest.digest == false_capture.digest.digest == golden["writable_state_digest"]
    assert default_capture.digest.coverage_sha256 == golden["coverage_sha256"]


def test_neutral_boot_starts_no_background_tasks(tmp_path: Path) -> None:
    home = _build_home(tmp_path)
    before_threads = {thread.ident for thread in threading.enumerate() if thread.name == "reinforce-worker"}
    with _open_app(home, neutral=True) as (app, _client):
        assert app.state.neutral is True
        assert app.state.memory.neutral is True
        for name in (
            "idle_flush",
            "idle_flush_task",
            "decay",
            "decay_task",
            "scheduler",
            "scheduler_task",
            "maintenance_loop",
            "maintenance_task",
        ):
            assert getattr(app.state, name, None) is None, name
        assert app.state.dream_worker.started is False
        after_threads = {
            thread.ident for thread in threading.enumerate() if thread.name == "reinforce-worker"
        }
        assert after_threads == before_threads


def test_neutral_skips_boot_writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _build_home(tmp_path)
    seed_calls: list[str] = []
    rebuild_calls: list[str] = []
    recover_calls: list[str] = []
    endpoint_calls: list[str] = []

    def spy_seed(self: Stores) -> None:
        seed_calls.append("start_score_seed")

    def spy_rebuild(stores: Stores, config: Config) -> None:
        rebuild_calls.append("rebuild_pin_weights")

    def spy_recover(*args: Any, **kwargs: Any) -> None:
        recover_calls.append("recover_pending")

    def spy_write(record: Any) -> None:
        endpoint_calls.append("write_endpoint")

    def spy_clear() -> None:
        endpoint_calls.append("clear_endpoint")

    monkeypatch.setattr(Stores, "start_score_seed", spy_seed)
    monkeypatch.setattr(app_module, "rebuild_pin_weights", spy_rebuild)
    monkeypatch.setattr(app_module, "recover_pending", spy_recover)
    monkeypatch.setattr(app_module, "write_endpoint", spy_write)
    monkeypatch.setattr(app_module, "clear_endpoint", spy_clear)

    with _open_app(home, neutral=True):
        pass

    assert not (home / "endpoint.json").exists()
    assert not (home / "daemon.log").exists()
    assert seed_calls == []
    assert rebuild_calls == []
    assert recover_calls == []
    assert endpoint_calls == []
    assert not any(
        getattr(handler, "name", None) == "daemon.log"
        for handler in logging.getLogger("mnemoseed_local").handlers
    )


def test_neutral_boot_skips_enqueue_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    options = FIXTURE.FixtureOptions(journal_snapshot=True)
    neutral_home = _build_home(tmp_path / "neutral", options=options)
    default_home = FIXTURE.fresh_copy(neutral_home, tmp_path / "default")
    assert list((neutral_home / "dreams").glob("*.json"))
    calls: list[str] = []
    original = app_module.DreamWorker.enqueue_resume

    def spy(self: Any, pipeline: Any, snapshot: Any) -> Any:
        calls.append(snapshot.snapshot_id)
        return original(self, pipeline, snapshot)

    monkeypatch.setattr(app_module.DreamWorker, "enqueue_resume", spy)

    with _open_app(neutral_home, neutral=True):
        pass
    assert calls == []

    with _open_app(default_home, neutral=False):
        pass
    assert calls == ["golden-snapshot"]


def test_neutral_keeps_credential_and_configwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _build_home(tmp_path)
    cred = credential_path(home)
    cred.unlink()
    reconcile_calls: list[str] = []
    original = app_module.ConfigWriteService.reconcile_boot

    def spy_reconcile(self: Any) -> Any:
        reconcile_calls.append("reconcile_boot")
        return original(self)

    monkeypatch.setattr(app_module.ConfigWriteService, "reconcile_boot", spy_reconcile)

    with _open_app(home, neutral=True):
        pass

    assert cred.is_file()
    assert reconcile_calls == ["reconcile_boot"]
    conn = sqlite3.connect(f"file:{home / 'meta.db'}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT COUNT(*) FROM config WHERE key = 'capture.idle_flush_sec'").fetchall()
    finally:
        conn.close()
    assert rows and rows[0][0] >= 1


def test_explain_matches_recall_inputs(tmp_path: Path) -> None:
    home = _build_home(tmp_path)
    with _memory_service(home, neutral=True) as (service, stores):
        explain = service.explain(profile_id=PROFILE, query=GOLDEN_QUERY)
        extracted = CueExtractor().extract(GOLDEN_QUERY)
        hybrid = service.retriever.recall(
            GOLDEN_QUERY,
            extracted,
            profile_id=PROFILE,
            vector_store=RecallVectorView(stores.vector),
            graph_store=stores.graph,
            embedder=stores.embed,
            activation_snapshot=None,
            session_id=None,
            now=FIXED_CLOCK,
            surface=RecallSurface.EXPLICIT,
        )
        assert explain.candidates
        assert [candidate.id for candidate in explain.candidates] == [
            candidate.id for candidate in hybrid.candidates
        ]
        assert (explain.vector_hits, explain.graph_hits, explain.floor_dropped) == (
            hybrid.vector_hits,
            hybrid.graph_hits,
            hybrid.floor_dropped,
        )
        assert explain.profile_id == PROFILE
        assert explain.query == GOLDEN_QUERY
        for explained, candidate in zip(explain.candidates, hybrid.candidates, strict=True):
            assert explained.kind == candidate.kind
            assert explained.score == candidate.score
            assert explained.breakdown == asdict(candidate.breakdown)
            assert explained.rescued == candidate.rescued
            assert explained.expired_window == candidate.expired_window
            assert explained.selection_score == candidate.selection_score
    conn = sqlite3.connect(f"file:{home / 'meta.db'}?mode=ro", uri=True)
    try:
        count = conn.execute("SELECT COUNT(*) FROM consumption_events").fetchone()
    finally:
        conn.close()
    assert count == (0,)


def test_explain_breakdown_carries_lexical_content(tmp_path: Path) -> None:
    home = _build_home(tmp_path)
    with _memory_service(home, neutral=True) as (service, _stores):
        explain = service.explain(profile_id=PROFILE, query=GOLDEN_QUERY)
        assert explain.candidates
        for candidate in explain.candidates:
            assert list(candidate.breakdown) == [
                "semantic",
                "cue_overlap",
                "decay_weight",
                "graph_centrality",
                "cooccurrence",
                "total",
                "short_term_activation",
                "lexical_content",
            ]
            assert candidate.breakdown["lexical_content"] == 0.0


def test_explain_forwards_context_and_retriever_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _build_home(tmp_path)
    host = "build-host-7"
    project = "mnemoseed-local"
    time_bucket = "2026-12"
    extract_calls: list[dict[str, Any]] = []
    extracted_results: dict[tuple[str, Any], Any] = {}
    recall_calls: list[dict[str, Any]] = []
    original_extract = CueExtractor.extract

    def spy_extract(self: CueExtractor, text: str, **kwargs: Any) -> Any:
        extract_calls.append({"text": text, **kwargs})
        result = original_extract(self, text, **kwargs)
        extracted_results[(text, kwargs.get("host"))] = result
        return result

    monkeypatch.setattr(CueExtractor, "extract", spy_extract)
    with _memory_service(home, neutral=True) as (service, stores):
        original_recall = service.retriever.recall

        def spy_recall(query: str, cues: Any, **kwargs: Any) -> Any:
            recall_calls.append({"query": query, "cues": cues, **kwargs})
            return original_recall(query, cues, **kwargs)

        monkeypatch.setattr(service.retriever, "recall", spy_recall)
        explain = service.explain(
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            host=host,
            project=project,
            time_bucket=time_bucket,
        )
        assert explain.profile_id == PROFILE
        assert explain.query == GOLDEN_QUERY
    assert [
        call
        for call in extract_calls
        if call["text"] == GOLDEN_QUERY and any(k in call for k in ("host", "project", "time_bucket"))
    ] == [
        {
            "text": GOLDEN_QUERY,
            "host": host,
            "project": project,
            "time_bucket": time_bucket,
        }
    ]
    assert len(recall_calls) == 1
    call = recall_calls[0]
    assert call["query"] == GOLDEN_QUERY
    assert call["cues"] == extracted_results[(GOLDEN_QUERY, host)]
    assert call["profile_id"] == PROFILE
    assert isinstance(call["vector_store"], RecallVectorView)
    assert call["graph_store"] is stores.graph
    assert call["embedder"] is stores.embed
    assert call["activation_snapshot"] is None
    assert call["session_id"] is None
    assert call["now"] == FIXED_CLOCK


def test_explain_writes_nothing(tmp_path: Path) -> None:
    home = _build_home(tmp_path)
    with _memory_service(home, neutral=True) as (service, _stores):
        before = writable_state_digest(home)
        explain = service.explain(profile_id=PROFILE, query=GOLDEN_QUERY)
    after = writable_state_digest(home)
    assert "golden-target" in [candidate.id for candidate in explain.candidates]
    assert after.digest == before.digest


def test_memory_neutral_property(tmp_path: Path) -> None:
    home = _build_home(tmp_path)
    with _pinned_home(home):
        config = load_config(home / "config.toml")
        stores = build_stores(config)
        neutral_service: MemoryService | None = None
        default_service: MemoryService | None = None
        try:
            before_threads = {
                thread.ident for thread in threading.enumerate() if thread.name == "reinforce-worker"
            }
            neutral_service = MemoryService(stores, config, neutral=True)
            after_threads = {
                thread.ident for thread in threading.enumerate() if thread.name == "reinforce-worker"
            }
            assert neutral_service.neutral is True
            assert after_threads == before_threads
            default_service = MemoryService(stores, config)
            assert default_service.neutral is False
            assert any(thread.name == "reinforce-worker" for thread in threading.enumerate())
        finally:
            if neutral_service is not None:
                neutral_service.close()
            if default_service is not None:
                default_service.close()
            asyncio.run(stores.close())


def _audit_details(home: Path, action: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{home / 'meta.db'}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT detail FROM audit_log WHERE action = ? ORDER BY id", (action,)).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]


def test_neutral_boot_suppresses_startup_role_audit_and_stays_stable(tmp_path: Path) -> None:
    home = _build_home(tmp_path)
    cred = credential_path(home)
    cred_before = cred.read_bytes()
    with _open_app(home, neutral=True) as (app, _client):
        assert app.state.role_router.roles() == ("dream",)
        assert app.state.role_router.resolve("dream").info.name == "stub"
        assert app.state.dream_readiness.refresh() is True
        readiness = app.state.dream_readiness.status()
        assert readiness["driver"] == "stub" and readiness["model"] == "stub"
    assert _audit_details(home, "llm_role_configured") == []
    assert len(_audit_details(home, "config_import")) == 1
    assert cred.read_bytes() == cred_before
    settle = writable_state_digest(home)
    with _open_app(home, neutral=True) as (app, _client):
        assert app.state.role_router.resolve("dream").info.name == "stub"
    after = writable_state_digest(home)
    assert after.digest == settle.digest
    assert _audit_details(home, "llm_role_configured") == []
    assert len(_audit_details(home, "config_import")) == 1
    assert cred.read_bytes() == cred_before
    conn = sqlite3.connect(f"file:{home / 'meta.db'}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT COUNT(*) FROM config WHERE key = 'capture.idle_flush_sec'").fetchall()
    finally:
        conn.close()
    assert rows and rows[0][0] >= 1


def test_default_boot_audits_role_configured_and_matches_neutral_resolution(
    tmp_path: Path,
) -> None:
    fixture = _build_home(tmp_path)
    homes = {
        "default": (FIXTURE.fresh_copy(fixture, tmp_path / "default"), None),
        "explicit_false": (FIXTURE.fresh_copy(fixture, tmp_path / "false"), False),
        "neutral": (FIXTURE.fresh_copy(fixture, tmp_path / "neutral"), True),
    }
    observations: dict[str, tuple[Any, Any, bool, dict[str, Any]]] = {}
    for name, (home, neutral) in homes.items():
        with _open_app(home, neutral=neutral) as (app, _client):
            driver = app.state.role_router.resolve("dream")
            ready = app.state.dream_readiness.refresh()
            status = app.state.dream_readiness.status()
            observations[name] = (
                driver.info,
                driver.check(),
                ready,
                {key: status[key] for key in ("ready", "driver", "model", "detail")},
            )
    assert observations["neutral"] == observations["default"] == observations["explicit_false"]
    for name in ("default", "explicit_false"):
        details = _audit_details(homes[name][0], "llm_role_configured")
        assert details and any(detail.get("role") == "dream" for detail in details)
    assert _audit_details(homes["neutral"][0], "llm_role_configured") == []
    assert observations["neutral"][2] is True


def test_no_write_graph_proxy_is_transparent(tmp_path: Path) -> None:
    from mnemoseed_local.daemon.memory import _NoWriteGraphStore

    home = _build_home(tmp_path)
    with _pinned_home(home):
        config = load_config(home / "config.toml")
        stores = build_stores(config)
        try:
            graph = stores.graph
            proxy = _NoWriteGraphStore(graph)
            assert proxy.get_node("golden-node") is not None
            assert proxy.get_node("golden-node") == graph.get_node("golden-node")
            before = writable_state_digest(home)
            proxy.set_flags(["golden-node"], [GraphFlag.PENDING_CONSOLIDATION])
            proxy.set_read_conflict("golden-node", "golden-other")
            after = writable_state_digest(home)
            assert after.digest == before.digest
        finally:
            asyncio.run(stores.close())
    conn = sqlite3.connect(f"file:{home / 'graph.db'}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT pending_consolidation FROM nodes WHERE node_id = 'golden-node'"
        ).fetchall()
    finally:
        conn.close()
    assert rows and rows[0][0] == 0

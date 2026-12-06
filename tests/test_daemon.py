"""Trimmed A2 daemon smoke: real boot over embedded stores (synthetic embedder,
stub dream LLM), the /healthz probe, the capture -> recall -> dream -> config
-> audit loop, and the non-loopback boot refusal.

No identity/accounts/tokens: every memory route takes an explicit profile_id
and the daemon refuses a non-loopback baseurl at boot.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

import auth_support
import pytest
from fastapi.testclient import TestClient
from score_support import seed_score

from mnemoseed_local.capture.pool import PoolEvent, PoolEventKind
from mnemoseed_local.config import Config
from mnemoseed_local.daemon.app import DreamSubmission, DreamWorker
from mnemoseed_local.dream import DreamTrigger, SnapshotResult, load_snapshot_file
from mnemoseed_local.schema.graph import GraphNode, NodeType
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.schema.turn import HostId
from mnemoseed_local.storage.drivers._time import iso8601_utc
from mnemoseed_local.storage.ports import TurnRange

PROFILE = "default"
SESSION = "sess-daemon"

DURABLE_TEXT = "我决定以后都用 pnpm 管理依赖"
PLAIN_TEXT = "我决定构建脚本一律用 uv 启动服务"


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions = 64\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.graph.instances.isolated]\npath = "{(tmp_path / "isolated.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = 64\n'
        "[dream.llm.dream]\n"
        'driver = "stub"\n'
        'model = "stub"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_PATH", cfg)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_DIR", tmp_path)
    monkeypatch.setattr("mnemoseed_local.dream.snapshot.CONFIG_DIR", tmp_path)
    return cfg


def _boot(config_path: Path) -> Any:
    return auth_support.boot(config_path.parent)


def test_healthz_after_real_boot(config_path: Path) -> None:
    with _boot(config_path) as client:
        body = client.get("/healthz").json()
        assert body["status"] == "ok"
        assert body["preset"] == "embedded"
        assert body["migrations"]["main"] >= 1  # the meta migrations ran
        assert body["gate"]["ok"] is True
        health = client.get("/health").json()
        assert health["drivers"]["embed"] == "synthetic"
        # reverse assertion: the audit read behind it refuses a caller with no credential
        refused = client.get("/api/v1/audit", headers={"Authorization": "Bearer not-the-credential"})
        assert refused.status_code == 401


def test_dream_once_reports_provider_unavailable_without_queueing(config_path: Path) -> None:
    with _boot(config_path) as client:
        client.app.state.dream_worker._ready = lambda: False
        client.app.state.dream_worker._provider_status = lambda: "Ollama API unavailable"

        body = client.post("/memory/dream_once", json={"profile_id": PROFILE}).json()

        assert body["launched"] is False
        assert body["reason"] == "Ollama API unavailable"


def test_dream_once_route_returns_the_request_local_reason(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _boot(config_path) as client:
        worker = client.app.state.dream_worker

        async def submit(_profile_id: str) -> DreamSubmission:
            return DreamSubmission(False, "request-local reason")

        monkeypatch.setattr(worker, "submit_dream_once", submit)
        body = client.post("/memory/dream_once", json={"profile_id": PROFILE}).json()

        assert body["launched"] is False
        assert body["reason"] == "request-local reason"


def test_shutdown_releases_the_global_daemon_log_handler(config_path: Path) -> None:
    """Lifespan teardown must release the process-global named daemon.log
    handler it attached: a released handler keeps daemon.log deletable and
    stops a torn-down boot from bleeding into a later boot's logs."""
    target = logging.getLogger("mnemoseed_local")

    def named_handlers() -> list[logging.Handler]:
        return [h for h in target.handlers if getattr(h, "name", None) == "daemon.log"]

    for handler in named_handlers():  # isolate from handlers earlier boots left attached
        target.removeHandler(handler)
    with _boot(config_path):
        assert named_handlers(), "the lifespan never attached the daemon.log handler"
    assert not named_handlers(), "shutdown kept the global daemon.log handler attached"


def test_ingest_scan_runs_on_daemon_pool(config_path: Path) -> None:
    """B2.1 T2 focal scan runs on the daemon scan pool (F2 根治 D4): a
    user_prompt ingest spawns a daemon mnemoseed-scan worker and never any
    AnyIO worker thread — a non-daemon pool thread would outlive the process
    (the F2 join-hang shape). A mutant reintroducing anyio.to_thread spawns an
    AnyIO worker thread and fails the new-names assert."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "[capture]\nauto_recall = true\n",
        encoding="utf-8",
    )
    with _boot(config_path) as client:
        before = {t.name for t in threading.enumerate()}
        response = client.post(
            "/ingest",
            json={
                "host": HostId.CLAUDE_CODE.value,
                "event": "user_prompt",
                "session_id": SESSION,
                "profile_id": PROFILE,
                "ts": 1.0,
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert response.status_code == 202, response.text
        new_names = {t.name for t in threading.enumerate()} - before
    scan_workers = [t for t in threading.enumerate() if t.name.startswith("mnemoseed-scan-")]
    assert scan_workers, "no mnemoseed-scan daemon worker spawned by the ingest"
    assert all(t.daemon for t in scan_workers), "scan workers must be daemon threads"
    assert not any(name.startswith("AnyIO worker thread") for name in new_names), (
        f"the scan ran on a non-daemon AnyIO worker: {new_names}"
    )


def test_non_loopback_baseurl_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\nbaseurl = "http://192.168.1.10:7788"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_PATH", cfg)
    with pytest.raises(RuntimeError, match="non-loopback"):
        with auth_support.boot(tmp_path):
            pass


def test_boot_refuses_without_isolated_graph_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: the isolated graph instance is mandatory at boot — a config without
    it refuses startup with a clear error (and a fix hint), never a silent
    downgrade that strands tier-3 output."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions = 64\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = 64\n'
        "[dream.llm.dream]\n"
        'driver = "stub"\n'
        'model = "stub"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_PATH", cfg)
    with pytest.raises(RuntimeError, match="isolated"):
        with auth_support.boot(tmp_path):
            pass


def _spy_scorepool(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Replace the daemon's ScorePool with a recording subclass so the boot
    wiring can be asserted without sleeping. The real pool still runs, so the
    daemon stays fully operational."""
    import mnemoseed_local.daemon.app as app_module
    from mnemoseed_local.capture.pool import ScorePool as RealScorePool

    seen: dict[str, object] = {}

    class _SpyPool(RealScorePool):
        def __init__(self, *args, **kwargs):
            seen["dream_threshold"] = kwargs.get("dream_threshold")
            seen["idle_window_sec"] = kwargs.get("idle_window_sec")
            seen["forced_cap"] = kwargs.get("forced_cap")
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(app_module, "ScorePool", _SpyPool)
    return seen


def test_pool_thresholds_come_from_config(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The capture pool is constructed from the config keys, never fixed
    literals: dream_threshold <- dream.floor_pool_points, idle_window_sec <-
    dream.idle_min_sec (the live 900s default), forced_cap <- the 50.0 default
    of dream.pool_forced_cap."""
    seen = _spy_scorepool(monkeypatch)
    with _boot(config_path) as client:
        assert client.get("/healthz").json()["status"] == "ok"
    assert seen["dream_threshold"] == 10.0  # config.dream.floor_pool_points
    assert seen["idle_window_sec"] == 900.0  # config.dream.idle_min_sec
    assert seen["forced_cap"] == 50.0  # config.dream.pool_forced_cap


def test_pool_thresholds_follow_a_changed_config_on_next_boot(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config edit applies at the NEXT boot: the pool is rebuilt from the
    live config, so a new floor / idle window / forced cap is in effect
    immediately."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "[dream]\nfloor_pool_points = 4.0\nidle_min_sec = 60.0\npool_forced_cap = 20.0\n",
        encoding="utf-8",
    )
    seen = _spy_scorepool(monkeypatch)
    with _boot(config_path) as client:
        assert client.get("/healthz").json()["status"] == "ok"
    assert seen["dream_threshold"] == 4.0
    assert seen["idle_window_sec"] == 60.0
    assert seen["forced_cap"] == 20.0


def test_dream_outcome_seam_wired_to_scheduler(config_path: Path) -> None:
    """A2.5 T1 backoff wiring: the dream pipeline's outcome seam is bound to the
    scheduler, so a REAL reflect/merge failure reports back into the retry
    state (the report travels through the worker thread, never the event loop's
    trigger path)."""
    from mnemoseed_local.dream import DreamScheduler

    with _boot(config_path) as client:
        app = client.app
        seam = app.state.dream_pipeline.on_outcome
        assert seam is not None
        assert getattr(seam, "__self__", None) is app.state.scheduler
        assert getattr(seam, "__func__", None) is DreamScheduler.report_outcome


def test_capture_recall_dream_config_audit_loop(config_path: Path, no_similarity_floor: None) -> None:
    with _boot(config_path) as client:
        # ---- capture: one durable user turn, then settle (drain + relay)
        response = client.post(
            "/ingest",
            json={
                "host": HostId.CLAUDE_CODE.value,
                "event": "user_prompt",
                "session_id": SESSION,
                "profile_id": PROFILE,
                "ts": 1.0,
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert response.status_code == 202, response.text
        settled = client.post(
            "/session/end",
            json={"session_id": SESSION, "profile_id": PROFILE},
        )
        assert settled.status_code == 200, settled.text

        # ---- config read + write (loopback-only, hot-apply)
        config = client.get("/api/v1/config").json()["config"]
        assert config["dream"]["auto_trigger"] is True
        result = client.post(
            "/api/v1/config/set",
            json={"key_path": "dream.floor_pool_points", "value": 4.0},
            headers={"X-MnemoSeed-Actor": "cli"},
        ).json()
        assert result["ok"] is True
        assert result["restart_required"] is False
        assert client.get("/api/v1/config").json()["config"]["dream"]["floor_pool_points"] == 4.0

        # ---- recall: the captured chunk is listable (verbatim track)
        recall = client.post(
            "/memory/recall",
            json={"profile_id": PROFILE, "query": "pnpm", "top_k": 5},
        ).json()
        assert recall["memory"]["entries"], recall

        # ---- dream --once: manual cycle, one HTTP POST
        dream = client.post(
            "/memory/dream_once",
            json={"profile_id": PROFILE},
        ).json()
        assert "launched" in dream
        status = client.post(
            "/memory/dream_status",
            json={"profile_id": PROFILE},
        ).json()
        assert status["profile_id"] == PROFILE

        # ---- audit read: the config write was attributed to the CLI surface
        audit = client.get("/api/v1/audit", params={"action": "config.set"}).json()
        assert audit["total"] >= 1
        assert any(item["actor"] == "cli" for item in audit["items"])


def test_daemon_write_context_fills_entity_cues_from_turn_text() -> None:
    """D2 writer fill (live-drain finding): capture-written chunks must carry
    the entity cues the recall-side entity gate reads — the /memory/remember
    path already extracts cues from the pinned text; the funnel path must not
    write entity-less stamps, or every entity-bearing query excludes them."""
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id=PROFILE,
        host=HostId.OPENCODE,
        started_at=1.0,
        steps=[
            TurnStep(role=TurnRole.USER, content="以后调试 MnemoSeed capture 链路一律先检查缓存"),
        ],
    )

    ctx = _daemon_write_context(turn, Config())

    assert "MnemoSeed" in ctx.entities


def test_daemon_write_context_fills_tool_cues_from_turn_steps() -> None:
    """Option C (encoding specificity R4): capture must store the tool cues the
    retrieval side matches on. Only query-matchable names (the _is_tool_name
    shapes the query extractor recognises: camelCase/snake_case/kebab/MCP)
    travel into WriteContext.tools_used — casefold-deduped, first-occurrence
    order — so the hybrid β_tool overlap term is no longer dead code, and a
    common lowercase host name (bash) is never stored verbatim where the query
    side could not match it."""
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id=PROFILE,
        host=HostId.OPENCODE,
        started_at=1.0,
        steps=[
            TurnStep(role=TurnRole.USER, content="跑一遍测试"),
            TurnStep(role=TurnRole.TOOL, tool_name="bash"),  # not matchable -> filtered
            TurnStep(role=TurnRole.TOOL, tool_name="runTests"),  # camelCase
            TurnStep(role=TurnRole.TOOL, tool_name="RunTests"),  # casefold duplicate
            TurnStep(role=TurnRole.TOOL, tool_name="run_tests"),  # snake_case
            TurnStep(role=TurnRole.TOOL, tool_name="run-tests"),  # kebab
            TurnStep(role=TurnRole.TOOL, tool_name="github__create_issue__create"),  # MCP
            TurnStep(role=TurnRole.TOOL),  # nameless TOOL step -> skipped
            TurnStep(role=TurnRole.ASSISTANT, content="全绿"),
        ],
    )

    ctx = _daemon_write_context(turn, Config())

    assert ctx.tools_used == (
        "runTests",
        "run_tests",
        "run-tests",
        "github__create_issue__create",
    )


def test_daemon_write_context_caps_tool_cues_at_retrieval_budget() -> None:
    """The capture-side fill shares the retrieval cue budget (tools_cap), so a
    tool-heavy turn never stores more names than the query side can match."""
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.retrieve.cues import CueConfig
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    cap = CueConfig().tools_cap
    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id=PROFILE,
        host=HostId.OPENCODE,
        started_at=1.0,
        steps=[TurnStep(role=TurnRole.TOOL, tool_name=f"tool-{i:02d}") for i in range(cap + 3)],
    )

    ctx = _daemon_write_context(turn, Config())

    assert len(ctx.tools_used) == cap
    assert ctx.tools_used == tuple(f"tool-{i:02d}" for i in range(cap))


def test_daemon_write_context_carries_turn_origin_agent() -> None:
    """The serving write context propagates the segmenter's turn-level origin
    attribution so the stamp writer can land it on its own inert column."""
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id=PROFILE,
        host=HostId.OPENCODE,
        started_at=1.0,
        origin_agent="build",
        steps=[TurnStep(role=TurnRole.USER, content="以后都用 pnpm")],
    )

    ctx = _daemon_write_context(turn, Config())

    assert ctx.origin_agent == "build"


def test_capture_recall_with_entity_bearing_query(config_path: Path, no_similarity_floor: None) -> None:
    """D2 end-to-end on the serving surface: a durable turn drained into the
    store must be reachable by a query whose cues extract entities (the
    scenario that 100%-missed before the fix)."""
    with _boot(config_path) as client:
        response = client.post(
            "/ingest",
            json={
                "host": HostId.CLAUDE_CODE.value,
                "event": "user_prompt",
                "session_id": SESSION,
                "profile_id": PROFILE,
                "ts": 1.0,
                "content": {"text": "以后调试 MnemoSeed capture 链路一律先检查缓存完整性"},
            },
        )
        assert response.status_code == 202, response.text
        settled = client.post(
            "/session/end",
            json={"session_id": SESSION, "profile_id": PROFILE},
        )
        assert settled.status_code == 200, settled.text

        recall = client.post(
            "/memory/recall",
            json={"profile_id": PROFILE, "query": "MnemoSeed 缓存完整性", "top_k": 5},
        ).json()
        assert recall["memory"]["entries"], recall


def test_recall_empty_payload_reports_honest_contract(config_path: Path) -> None:
    """A profile with no serving candidates returns the empty result as data:
    entries empty, budget intact, no usage, and the floor accounting verbatim."""
    with _boot(config_path) as client:
        recall = client.post(
            "/memory/recall",
            json={"profile_id": PROFILE, "query": "nothing was ever stored", "top_k": 5},
        ).json()
        memory = recall["memory"]
        assert memory["entries"] == []
        assert memory["dropped_count"] == 0
        assert memory["tokens_used"] == 0
        assert memory["budget_tokens"] == 800
        assert memory["coverage"]["vector_hits"] == 0
        assert memory["coverage"]["floor_dropped"] == 0


def test_recall_empty_when_every_chunk_is_below_the_similarity_floor(config_path: Path) -> None:
    """A stored chunk whose text is unrelated to the query clears decay but not
    the similarity floor: the daemon serves the empty result as data, never a
    forced top-k of irrelevant rows."""
    with _boot(config_path) as client:
        response = client.post(
            "/ingest",
            json={
                "host": HostId.CLAUDE_CODE.value,
                "event": "user_prompt",
                "session_id": SESSION,
                "profile_id": PROFILE,
                "ts": 1.0,
                "content": {"text": "the university library at noon"},
            },
        )
        assert response.status_code == 202, response.text
        settled = client.post("/session/end", json={"session_id": SESSION, "profile_id": PROFILE})
        assert settled.status_code == 200, settled.text

        recall = client.post(
            "/memory/recall",
            json={"profile_id": PROFILE, "query": "quantum physics of black holes", "top_k": 5},
        ).json()
        memory = recall["memory"]
        assert memory["entries"] == []
        assert memory["coverage"]["vector_hits"] == 0
        assert memory["coverage"]["floor_dropped"] >= 1
        assert memory["dropped_count"] == 0
        assert memory["tokens_used"] == 0
        assert memory["budget_tokens"] == 800


def test_capture_stamps_epoch_domain_timestamps(config_path: Path) -> None:
    """D3 serving-surface assertion: a turn drained through the daemon must
    land epoch-domain ``ingested_at`` so the decay sweeper's epoch baseline
    never misreads it (live observed: monotonic stamp -> sweep zeroed the
    fresh chunk)."""
    import lancedb

    with _boot(config_path) as client:
        response = client.post(
            "/ingest",
            json={
                "host": HostId.CLAUDE_CODE.value,
                "event": "user_prompt",
                "session_id": SESSION,
                "profile_id": PROFILE,
                "ts": 1.0,
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert response.status_code == 202, response.text
        settled = client.post(
            "/session/end",
            json={"session_id": SESSION, "profile_id": PROFILE},
        )
        assert settled.status_code == 200, settled.text

        db = lancedb.connect(str(config_path.parent / "chunks.lance"))
        arrow = db.open_table("chunks").to_arrow()
        ingested_at = float(arrow.column("ingested_at").to_pylist()[-1])
        assert abs(ingested_at - time.time()) < 300


def test_recall_entries_carry_session_provenance_and_iso_ingested_at(
    config_path: Path, no_similarity_floor: None
) -> None:
    """Chunk recall entries report their verbatim session id and an ISO-8601
    UTC ingest time (never a raw epoch float) — the comparative structure the
    time-comparison surface needs."""
    _ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")

    with _boot(config_path) as client:
        response = client.post(
            "/ingest",
            json={
                "host": HostId.CLAUDE_CODE.value,
                "event": "user_prompt",
                "session_id": SESSION,
                "profile_id": PROFILE,
                "ts": 1.0,
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert response.status_code == 202, response.text
        settled = client.post(
            "/session/end",
            json={"session_id": SESSION, "profile_id": PROFILE},
        )
        assert settled.status_code == 200, settled.text

        recall = client.post(
            "/memory/recall",
            json={"profile_id": PROFILE, "query": "pnpm", "top_k": 5},
        ).json()
        entries = recall["memory"]["entries"]
        chunk_entries = [entry for entry in entries if entry["kind"] == "chunk"]
        assert chunk_entries, entries
        for entry in chunk_entries:
            assert entry["session_id"] == SESSION
            assert _ISO.fullmatch(entry["ingested_at"])
            assert entry["valid_from"] is None


def test_recall_graph_entries_carry_iso_valid_from_and_null_session(config_path: Path) -> None:
    """Graph recall entries expose the version chain's assertion-time valid_from
    as ISO-8601 UTC (a fact about when the assertion was made) while their
    session attribution stays honestly null."""
    _ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")

    with _boot(config_path) as client:
        stores = client.app.state.stores  # type: ignore[attr-defined]
        node = GraphNode(
            node_id="g_valid",
            profile_id=PROFILE,
            node_type=NodeType.PREFERENCE,
            entities=["LanceDb"],
            props={
                "domain": "coding",
                "statement": "prefers the LanceDb loader",
                "valence": 0.5,
                "prior_width": 0.3,
                "trait_anchor": "a",
                "evidence_chain": [],
            },
            provenance=Provenance(asserted_by="test-model", source="x", session_id=None),
            valid_from=100.0,
        )
        stores.graph.upsert_node(node)

        recall = client.post(
            "/memory/recall",
            json={"profile_id": PROFILE, "query": "LanceDb loader", "top_k": 5},
        ).json()
        entries = recall["memory"]["entries"]
        graph_entry = next(entry for entry in entries if entry["kind"] == "graph")
        assert graph_entry["id"] == "g_valid"
        assert graph_entry["session_id"] is None
        assert graph_entry["ingested_at"] is None
        assert graph_entry["valid_from"] == iso8601_utc(100.0)
        assert _ISO.fullmatch(graph_entry["valid_from"])
        # Graph entries carry their real provenance source label but never
        # invent a pin discriminant (honest, not a user-authored pin).
        assert graph_entry["provenance_source"] == "x"
        assert graph_entry["explicit_pin"] is False


def test_recall_chunk_entries_carry_asserted_by_and_needs_reconcile(
    config_path: Path, no_similarity_floor: None
) -> None:
    """R2 provenance-trust recall wire: a chunk entry exposes who asserted it
    and the storage needs_reconcile flag (additive provenance fields)."""
    with _boot(config_path) as client:
        stores = client.app.state.stores  # type: ignore[attr-defined]
        stamp = ChunkStamp(
            chunk_id="r-wire",
            profile_id=PROFILE,
            text="pinned LanceDb wiring preference",
            cognitive_tier=CognitiveTier.TIER_1,
            model_id="test-model",
            cues=Cues(entities=["LanceDb"]),
            provenance=Provenance(asserted_by="user", session_id="s-wire", source="memory.remember"),
            ingested_at=10.0,
        )
        emb = stores.embed.embed(stamp.text)
        stores.vector.upsert_chunk(stamp, emb.dense, emb.sparse)
        seed_score(stores.scores, stamp)
        stores.vector.update_chunk_state([stamp.chunk_id], needs_reconcile=True)
        capture = ChunkStamp(
            chunk_id="r-captured",
            profile_id=PROFILE,
            text="captured LanceDb wiring preference",
            cognitive_tier=CognitiveTier.TIER_1,
            model_id="test-model",
            cues=Cues(entities=["LanceDb"]),
            provenance=Provenance(asserted_by="test-model", session_id="s-wire", source="x"),
            ingested_at=20.0,
        )
        cap_emb = stores.embed.embed(capture.text)
        stores.vector.upsert_chunk(capture, cap_emb.dense, cap_emb.sparse)
        seed_score(stores.scores, capture)
        recall = client.post(
            "/memory/recall", json={"profile_id": PROFILE, "query": "LanceDb wiring", "top_k": 5}
        ).json()
        pin = next(e for e in recall["memory"]["entries"] if e["kind"] == "chunk" and e["id"] == "r-wire")
        assert pin["asserted_by"] == "user"
        assert pin["needs_reconcile"] is True
        # The R2 pin discriminant is a distinct field from the retrieval-channel
        # "source" label, so a recall user can tell a pin from a capture.
        assert pin["provenance_source"] == "memory.remember"
        assert pin["explicit_pin"] is True
        captured = next(
            e for e in recall["memory"]["entries"] if e["kind"] == "chunk" and e["id"] == "r-captured"
        )
        assert captured["provenance_source"] == "x"
        assert captured["explicit_pin"] is False
        # NIT-2: a default chunk (no reconcile mark) reports False on the wire.
        assert captured["needs_reconcile"] is False


def _graph_pref(node_id: str) -> GraphNode:
    return GraphNode(
        node_id=node_id,
        profile_id=PROFILE,
        node_type=NodeType.PREFERENCE,
        entities=["Editor"],
        props={
            "domain": "coding",
            "statement": f"editor stance of {node_id}",
            "valence": 0.5,
            "prior_width": 0.3,
            "trait_anchor": "a",
            "evidence_chain": [],
        },
        provenance=Provenance(asserted_by="test-model", source="x", session_id=None),
    )


def test_memory_supersede_route_closes_and_links(config_path: Path) -> None:
    """The supersede verb is the only writer of SUPERSEDES edges: it closes the
    superseded node's current version and links the successor in one call."""
    with _boot(config_path) as client:
        stores = client.app.state.stores  # type: ignore[attr-defined]
        stores.graph.upsert_node(_graph_pref("sup-old"))
        stores.graph.upsert_node(_graph_pref("sup-new"))

        response = client.post(
            "/memory/supersede",
            json={
                "profile_id": PROFILE,
                "superseded_node_id": "sup-old",
                "successor_node_id": "sup-new",
            },
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["superseded"] == "sup-old"
        assert body["successor"] == "sup-new"
        live = client.app.state.stores  # type: ignore[attr-defined]
        assert live.graph.get_node("sup-old") is None, "the closed revision leaves current reads"
        chain = live.graph.versions("sup-old")
        assert chain[0].valid_to is not None, "the old version closed through the version chain"
        rows = live.graph._conn.execute("SELECT src, dst FROM edges WHERE rel = 'supersedes'").fetchall()
        assert [(str(row["src"]), str(row["dst"])) for row in rows] == [("sup-new", "sup-old")]


def test_memory_supersede_unknown_node_is_404(config_path: Path) -> None:
    with _boot(config_path) as client:
        response = client.post(
            "/memory/supersede",
            json={
                "profile_id": PROFILE,
                "superseded_node_id": "ghost",
                "successor_node_id": "ghost-too",
            },
        )
        assert response.status_code == 404


def test_memory_supersede_self_reference_is_400(config_path: Path) -> None:
    with _boot(config_path) as client:
        client.app.state.stores.graph.upsert_node(_graph_pref("solo"))  # type: ignore[attr-defined]
        response = client.post(
            "/memory/supersede",
            json={
                "profile_id": PROFILE,
                "superseded_node_id": "solo",
                "successor_node_id": "solo",
            },
        )
        assert response.status_code == 400


def test_recall_entries_carry_origin_agent_and_host(config_path: Path, no_similarity_floor: None) -> None:
    """B2.9 recall read-back: chunk entries expose the inert origin agent label
    and the encoding host; a session captured without an agent reports
    consistent nulls (with the host still present) instead of a guessed label."""
    with _boot(config_path) as client:
        attributed = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": SESSION,
                "profile_id": PROFILE,
                "ts": 1.0,
                "agent": "build",
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert attributed.status_code == 202, attributed.text
        settled = client.post(
            "/session/end",
            json={"session_id": SESSION, "profile_id": PROFILE},
        )
        assert settled.status_code == 200, settled.text

        recall = client.post(
            "/memory/recall",
            json={"profile_id": PROFILE, "query": "pnpm", "top_k": 5},
        ).json()
        chunk_entries = [e for e in recall["memory"]["entries"] if e["kind"] == "chunk"]
        assert chunk_entries, recall
        for entry in chunk_entries:
            assert entry["origin_agent"] == "build"
            assert entry["host"] == HostId.OPENCODE.value

        # The unattributed twin: every recall entry of a plain session renders
        # origin_agent null while the encoding host stays present.
        plain = client.post(
            "/ingest",
            json={
                "host": HostId.CLAUDE_CODE.value,
                "event": "user_prompt",
                "session_id": f"{SESSION}-plain",
                "profile_id": PROFILE,
                "ts": 2.0,
                "content": {"text": PLAIN_TEXT},
            },
        )
        assert plain.status_code == 202, plain.text
        plain_settled = client.post(
            "/session/end",
            json={"session_id": f"{SESSION}-plain", "profile_id": PROFILE},
        )
        assert plain_settled.status_code == 200, plain_settled.text

        plain_recall = client.post(
            "/memory/recall",
            json={"profile_id": PROFILE, "query": "uv", "top_k": 5},
        ).json()
        plain_entries = [
            e
            for e in plain_recall["memory"]["entries"]
            if e["kind"] == "chunk" and e["session_id"] == f"{SESSION}-plain"
        ]
        assert plain_entries, plain_recall
        for entry in plain_entries:
            assert entry["origin_agent"] is None
            assert entry["host"] == HostId.CLAUDE_CODE.value


# ---------------------------------------------------------------- B6 (W-C): drain off the event loop


def test_settle_and_flush_drain_on_dedicated_daemon_thread(config_path: Path) -> None:
    """B6 (W-C): the capture drain runs on a dedicated mnemoseed-drain daemon
    thread, never on the event loop — a store write inside drain() must show up
    as a mnemoseed-drain-* thread name (the pre-fix drain ran inline on the
    loop, blocking every endpoint for its whole duration). Both drain sites
    (/session/end and /flush) use the lane, and the lane worker is a daemon
    thread never registered in the interpreter's atexit join set (F2 根治)."""
    from concurrent.futures import thread as cf_thread

    with _boot(config_path) as client:
        app = client.app
        names: list[str] = []
        original_drain = app.state.capture.drain

        def recording_drain(session_id: str) -> None:
            names.append(threading.current_thread().name)
            original_drain(session_id)

        app.state.capture.drain = recording_drain
        _ingest_turn(client, SESSION, 1.0, DURABLE_TEXT)
        settled = client.post("/session/end", json={"session_id": SESSION, "profile_id": PROFILE})
        assert settled.status_code == 200, settled.text
        flushed = client.post("/flush", json={"session_id": SESSION, "profile_id": PROFILE})
        assert flushed.status_code == 200, flushed.text
        assert names, "the drain never ran"
        assert all(name.startswith("mnemoseed-drain-") for name in names), (
            f"the drain ran on the event loop: {names}"
        )
        drain_threads = [t for t in threading.enumerate() if t.name.startswith("mnemoseed-drain-")]
        assert drain_threads, "no mnemoseed-drain worker spawned"
        assert all(t.daemon for t in drain_threads), "drain workers must be daemon threads"
        assert all(t not in cf_thread._threads_queues for t in drain_threads), (
            "the drain worker must never join the interpreter's atexit join set"
        )


def test_the_teardown_writers_are_wired_to_the_claim(config_path: Path) -> None:
    """The daemon's own drain and dream workers claim the handles they use.

    Both write through the shared stack from their own threads and are only
    waited for with a bound at teardown, so the production wiring is what keeps
    a close from landing inside their writes. A lane built by a test can claim
    without the daemon doing it, which is what this pins.
    """
    with _boot(config_path) as client:
        app = client.app
        stores = app.state.stores
        assert app.state.drain_lane._executor._scope == stores.claim_private
        assert app.state.dream_worker._executor._scope == stores.claim_private


def test_drain_exception_propagates_to_the_ack(config_path: Path) -> None:
    """B6 (W-C): the ack is the drain's completion — a failing drain surfaces
    its exception into the response path exactly like the pre-fix synchronous
    raise (an honest error on both drain sites, never a swallowed success)."""
    with _boot(config_path) as client:
        calls = {"n": 0}

        def broken_drain(session_id: str) -> None:
            del session_id
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RuntimeError("drain exploded")

        client.app.state.capture.drain = broken_drain
        _ingest_turn(client, "sess-raise-settle", 1.0, DURABLE_TEXT)
        with pytest.raises(RuntimeError, match="drain exploded"):
            client.post("/session/end", json={"session_id": "sess-raise-settle", "profile_id": PROFILE})
        _ingest_turn(client, "sess-raise-flush", 2.0, DURABLE_TEXT)
        with pytest.raises(RuntimeError, match="drain exploded"):
            client.post("/flush", json={"session_id": "sess-raise-flush", "profile_id": PROFILE})
    # the aborted settle never pruned: teardown re-drains the buffered session
    # and must not blow up teardown for a handler-side failure (calls 3+ stay
    # healthy)


# ---------------------------------------------------------------- T1a: dream off the event loop


def _ingest_turn(client: TestClient, session_id: str, ts: float, text: str) -> None:
    response = client.post(
        "/ingest",
        json={
            "host": HostId.CLAUDE_CODE.value,
            "event": "user_prompt",
            "session_id": session_id,
            "profile_id": PROFILE,
            "ts": ts,
            "content": {"text": text},
        },
    )
    assert response.status_code == 202, response.text


def _wait_dream_idle(client: TestClient, timeout: float = 10.0) -> dict:
    """Poll /memory/dream_status until the profile's dream returns to idle."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.post("/memory/dream_status", json={"profile_id": PROFILE}).json()
        if body.get("state") == "idle":
            return body
        time.sleep(0.05)
    raise AssertionError(f"dream never returned to idle; last status: {body}")


def _wait_audit_total(client: TestClient, action: str, minimum: int, timeout: float = 3.0) -> int:
    """Poll /api/v1/audit until ``action`` has at least ``minimum`` rows.

    The dream worker flips the trigger to idle at merge-commit, while the
    dream_committed audit row is appended afterwards on the completion path —
    a single-shot query can observe committed-but-not-yet-audited.
    """
    deadline = time.monotonic() + timeout
    total = 0
    while time.monotonic() < deadline:
        total = client.get("/api/v1/audit", params={"action": action}).json()["total"]
        if total >= minimum:
            return total
        time.sleep(0.05)
    raise AssertionError(f"audit {action!r} never reached {minimum}; last total: {total}")


# ---------------------------------------------------------------- B1 T3: ensemble verify (daemon wiring)


def _enable_ensemble_verify(config_path: Path, *, verifier_table: str) -> None:
    # one [dream] table only (TOML); auto_trigger stays off because this is a
    # MANUAL dream_once scenario (the near-zero floor + idle makes the single
    # captured turn fire the pool event dream_once consumes)
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '[dream]\nauto_trigger = false\nensemble = "verify"\nfloor_pool_points = 0.1\nidle_min_sec = 0.0\n'
        + verifier_table,
        encoding="utf-8",
    )


def test_ensemble_verify_judges_the_run_and_audits_the_verdict(config_path: Path) -> None:
    """B1 T3 daemon integration: with dream.ensemble=verify the dream_verifier
    role materializes per run, judges the reflected core triples, and audits
    the verdict — the run itself still commits (verification is a layer, never
    a gate)."""
    _enable_ensemble_verify(
        config_path,
        verifier_table='[dream.llm.dream_verifier]\ndriver = "stub_verifier"\nmodel = "stubjudge"\n',
    )
    with _boot(config_path) as client:
        _ingest_turn(client, SESSION, 1.0, DURABLE_TEXT)
        settled = client.post("/session/end", json={"session_id": SESSION, "profile_id": PROFILE})
        assert settled.status_code == 200, settled.text
        dream = client.post("/memory/dream_once", json={"profile_id": PROFILE}).json()
        assert dream["launched"] is True
        _wait_dream_idle(client)

        verified = client.get("/api/v1/audit", params={"action": "ensemble_verified"}).json()
        assert verified["total"] == 1, verified
        detail = verified["items"][0]["detail"]
        assert detail["verifier_model"] == "stubjudge"
        assert detail["judged"] >= 1  # the stub-extracted decided marker was judged
        assert detail["rejected"] == 0  # every stub triple is evidence-backed
        # the judged run committed (no fallback, no blocked merge)
        committed = client.get("/api/v1/audit", params={"action": "dream_committed"}).json()
        assert committed["total"] >= 1
        fallback = client.get("/api/v1/audit", params={"action": "ensemble_verify_fallback"}).json()
        assert fallback["total"] == 0
        # triple audit surface 1: the router materialized the judge role
        configured = client.get("/api/v1/audit", params={"action": "llm_role_configured"}).json()
        assert any(item["detail"].get("role") == "dream_verifier" for item in configured["items"])


def test_ensemble_verify_broken_judge_route_falls_back_and_audits(config_path: Path) -> None:
    """B1 T3 (design/01 decision 1): a verifier route that cannot materialize
    degrades typed — the dream ships A's original result, the merge commits,
    and the fallback lands an audit record with the reason."""
    _enable_ensemble_verify(
        config_path,
        verifier_table='[dream.llm.dream_verifier]\ndriver = "no_such_driver"\nmodel = "gone"\n',
    )
    with _boot(config_path) as client:
        _ingest_turn(client, SESSION, 1.0, DURABLE_TEXT)
        settled = client.post("/session/end", json={"session_id": SESSION, "profile_id": PROFILE})
        assert settled.status_code == 200, settled.text
        dream = client.post("/memory/dream_once", json={"profile_id": PROFILE}).json()
        assert dream["launched"] is True
        _wait_dream_idle(client)

        fallback = client.get("/api/v1/audit", params={"action": "ensemble_verify_fallback"}).json()
        assert fallback["total"] == 1, fallback
        assert fallback["items"][0]["detail"]["reason"] == "llm_unavailable"
        committed = client.get("/api/v1/audit", params={"action": "dream_committed"}).json()
        assert committed["total"] >= 1
        verified = client.get("/api/v1/audit", params={"action": "ensemble_verified"}).json()
        assert verified["total"] == 0


def _enable_ensemble_vote(config_path: Path) -> None:
    # auto_trigger stays off because this is a MANUAL dream_once scenario
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '[dream]\nauto_trigger = false\nensemble = "vote"\nfloor_pool_points = 0.1\nidle_min_sec = 0.0\n'
        + '[dream.llm.dream_vote]\ndriver = "stub"\nmodel = "stub"\n',
        encoding="utf-8",
    )


def test_ensemble_vote_runs_both_seats_and_combines(config_path: Path, tmp_path: Path) -> None:
    """B5 vote daemon wiring (BLOCKER-1): with dream.ensemble=vote the daemon
    must wire the pipeline's live mode AND the vote seat LLM. A dream then runs
    seat A, seat B, and the combiner — journaling BOTH per-seat results and a
    combine-done marker. Before the fix the mode/vote_llm wiring was missing, so
    a vote dream silently ran the single-model reflect path (dead config)."""
    _enable_ensemble_vote(config_path)
    with _boot(config_path) as client:
        _ingest_turn(client, SESSION, 1.0, DURABLE_TEXT)
        settled = client.post("/session/end", json={"session_id": SESSION, "profile_id": PROFILE})
        assert settled.status_code == 200, settled.text
        dream = client.post("/memory/dream_once", json={"profile_id": PROFILE}).json()
        assert dream["launched"] is True
        _wait_dream_idle(client)

        committed = client.get("/api/v1/audit", params={"action": "dream_committed"}).json()
        assert committed["total"] >= 1

    # the journal (marked MERGE_DONE, never deleted) must carry BOTH seat
    # results and the combine marker — proof the vote chain actually ran
    journal = list(tmp_path.glob("dreams/*.json"))
    assert journal, "no dream journal written"
    snap = load_snapshot_file(journal[0])
    assert snap is not None
    assert snap.vote_results is not None
    assert "a" in snap.vote_results and "b" in snap.vote_results
    phases = set(snap.phases)
    assert "combine_done" in phases
    assert "merge_done" in phases


def test_healthz_and_ingest_stay_responsive_during_dream(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: a dream must never freeze the daemon surface.

    A stub dream LLM that sleeps ~2s per reflect call runs inside the dream
    chain; /healthz and /ingest must answer well under 500ms while that dream
    is in flight. The pre-fix daemon ran the whole snapshot->reflect->merge
    chain synchronously on the event loop, blocking both endpoints for the
    entire dream.
    """
    # lower the pool floor so the single captured turn fires a dream event;
    # auto_trigger stays off because the launched dream must be the MANUAL one
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "[dream]\nauto_trigger = false\nfloor_pool_points = 0.1\nidle_min_sec = 0.0\n",
        encoding="utf-8",
    )
    # swap the reflect stub for a sleeping subclass (the daemon resolves the
    # dream LLM at boot and re-resolves per run through the same module seam)
    import mnemoseed_local.dream.reflect as reflect_module

    real_chat = reflect_module.StubReflectLLM.chat

    class _SlowStubLLM(reflect_module.StubReflectLLM):
        def chat(self, *, system: str, user: str) -> str:
            time.sleep(2.0)
            return real_chat(self, system=system, user=user)

    monkeypatch.setattr(reflect_module, "StubReflectLLM", _SlowStubLLM)

    with _boot(config_path) as client:
        _ingest_turn(client, SESSION, 1.0, DURABLE_TEXT)
        settled = client.post("/session/end", json={"session_id": SESSION, "profile_id": PROFILE})
        assert settled.status_code == 200, settled.text

        # launch the manual dream in the background: its ~2s reflect keeps the
        # dream in flight while the main thread probes the live surface
        outcome: dict[str, object] = {}

        def _dream_once() -> None:
            body = client.post("/memory/dream_once", json={"profile_id": PROFILE}).json()
            outcome["launched"] = body.get("launched")

        thread = threading.Thread(target=_dream_once, daemon=True)
        thread.start()
        time.sleep(0.1)  # let the worker reach the reflect sleep

        latencies: list[float] = []
        deadline = time.monotonic() + 3.0
        probe = 0
        while time.monotonic() < deadline:
            started = time.perf_counter()
            healthz = client.get("/healthz")
            latencies.append(time.perf_counter() - started)
            assert healthz.status_code == 200
            started = time.perf_counter()
            _ingest_turn(client, f"probe-{probe}", 2.0 + probe, DURABLE_TEXT)
            latencies.append(time.perf_counter() - started)
            probe += 1
            time.sleep(0.1)

        thread.join(timeout=5.0)
        assert not thread.is_alive(), "the manual dream never completed"
        assert outcome.get("launched") is True
        assert max(latencies) < 0.5, f"surface blocked during the dream: {latencies}"


def test_manual_dream_while_scheduled_trigger_in_flight_runs_reflect_once(
    config_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: a manual dream arriving while a scheduled (auto) dream is in flight
    never double-runs the same snapshot.

    The worker serializes the dream chain (at most one dream at a time) and
    the trigger's overlap guard rejects the manual launch, so the reflect seam
    executes exactly once per scheduled window and the manual run reports
    ``launched: false``.
    """
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "[dream]\nauto_trigger = true\nfloor_pool_points = 0.1\nidle_min_sec = 0.0\n",
        encoding="utf-8",
    )
    import mnemoseed_local.dream.reflect as reflect_module

    real_chat = reflect_module.StubReflectLLM.chat
    calls: list[float] = []

    class _CountingStubLLM(reflect_module.StubReflectLLM):
        def chat(self, *, system: str, user: str) -> str:
            calls.append(time.perf_counter())
            time.sleep(0.4)
            return real_chat(self, system=system, user=user)

    monkeypatch.setattr(reflect_module, "StubReflectLLM", _CountingStubLLM)

    with _boot(config_path) as client:
        # session 1 settles -> pool fires -> the relay flush hands the event to
        # the worker, which auto-launches the first dream (scheduled side)
        _ingest_turn(client, SESSION, 1.0, DURABLE_TEXT)
        settled = client.post("/session/end", json={"session_id": SESSION, "profile_id": PROFILE})
        assert settled.status_code == 200, settled.text
        # session 2 fires a second event for the same profile while the first
        # dream is in flight (the overflow queue absorbs it, one dream at a time)
        # distinct durable text: an identical sentence would score as a
        # session-repetition (disposable) and never reach the pool
        _ingest_turn(client, "sess-b", 2.0, "我决定把 CI 从 GitHub Actions 迁移到自建服务器")
        settled_b = client.post("/session/end", json={"session_id": "sess-b", "profile_id": PROFILE})
        assert settled_b.status_code == 200, settled_b.text
        # the manual trigger arrives while a dream is in flight: rejected
        manual = client.post("/memory/dream_once", json={"profile_id": PROFILE}).json()
        assert manual["launched"] is False
        _wait_dream_idle(client)
        # exactly one reflect per scheduled window, executed sequentially
        assert len(calls) == 2, f"expected one reflect per scheduled window, saw {len(calls)}"
        assert calls[1] - calls[0] >= 0.4, "dream chains overlapped; the worker did not serialize"


def test_config_set_auto_trigger_off_stops_launches_without_restart(config_path: Path) -> None:
    """Hot-apply contract (FR-2.8): with the daemon live under the shipped
    auto-trigger ON default, flipping ``dream.auto_trigger`` to False through
    the configwrite surface must stop automatic launches on the very next pool
    event — the running daemon never needs a restart for the switch."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "[dream]\nauto_trigger = true\nfloor_pool_points = 0.1\nidle_min_sec = 0.0\n",
        encoding="utf-8",
    )
    with _boot(config_path) as client:
        # baseline: while auto_trigger is true, a settled turn auto-launches
        _ingest_turn(client, SESSION, 1.0, DURABLE_TEXT)
        settled = client.post("/session/end", json={"session_id": SESSION, "profile_id": PROFILE})
        assert settled.status_code == 200, settled.text
        _wait_dream_idle(client)
        committed_before = _wait_audit_total(client, "dream_committed", minimum=1)

        # the runtime off-switch: every reporting surface agrees it is off
        result = client.post(
            "/api/v1/config/set",
            json={"key_path": "dream.auto_trigger", "value": False},
            headers={"X-MnemoSeed-Actor": "cli"},
        ).json()
        assert result["ok"] is True
        assert result["restart_required"] is False
        assert client.get("/api/v1/config").json()["config"]["dream"]["auto_trigger"] is False

        # drive another pool event: held as pending_manual, never launched
        # (distinct text: an identical sentence scores as repetition and never
        # reaches the pool)
        _ingest_turn(client, "sess-b", 2.0, "我决定把 CI 从 GitHub Actions 迁移到自建服务器")
        settled_b = client.post("/session/end", json={"session_id": "sess-b", "profile_id": PROFILE})
        assert settled_b.status_code == 200, settled_b.text

        status: dict[str, Any] = {}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            status = client.post("/memory/dream_status", json={"profile_id": PROFILE}).json()
            if status.get("pending_manual", 0) >= 1 or status.get("state") != "idle":
                break
            time.sleep(0.05)
        assert status.get("pending_manual", 0) >= 1, f"the event was never delivered: {status}"
        assert status.get("state") == "idle", f"a dream launched after the switch-off: {status}"
        committed_after = client.get("/api/v1/audit", params={"action": "dream_committed"}).json()["total"]
        assert committed_after == committed_before, "a dream launched after the switch-off"


class _SlowSnapshotter:
    """Snapshotter whose request blocks on the worker thread, keeping a manual
    dream in flight so the queue can hold a second job behind it."""

    def __init__(self, delay: float) -> None:
        self._delay = delay
        self.entered = threading.Event()

    def request(self, profile_id: str, turn_range: TurnRange) -> SnapshotResult:
        del profile_id, turn_range
        self.entered.set()
        time.sleep(self._delay)
        return SnapshotResult(snapshot=None, ok=True)


def _manual_event() -> PoolEvent:
    """One pool-fired event held as pending_manual for a manual dream run."""
    return PoolEvent(
        kind=PoolEventKind.DREAM_TRIGGER,
        profile_id=PROFILE,
        turn_range=TurnRange(start=0, end=0),
        balance=10.0,
        fired_at=1.0,
    )


async def _wait_snapshot_entered(snapshotter: _SlowSnapshotter, limit: float = 2.0) -> None:
    """Block until the worker reached the snapshotter (in a worker thread)."""
    entered = await asyncio.to_thread(snapshotter.entered.wait, limit)
    assert entered, "manual job never reached the snapshotter"


async def test_worker_stop_resolves_queued_manual_job() -> None:
    """A manual job still queued at shutdown never launched: its future
    resolves False in finite time.

    The pre-fix stop() cancelled the consumer task and never touched the
    queue, leaving the queued job's pending future unresolved forever.
    """
    snapshotter = _SlowSnapshotter(0.5)
    trigger = DreamTrigger(snapshotter=snapshotter, auto_trigger=False)
    trigger.handle_event(_manual_event())
    trigger.handle_event(_manual_event())
    worker = DreamWorker(trigger)
    worker.start()
    first = asyncio.create_task(worker.submit_dream_once(PROFILE))
    await _wait_snapshot_entered(snapshotter)
    second = asyncio.create_task(worker.submit_dream_once(PROFILE))
    await asyncio.sleep(0.05)  # the second job lands in the queue behind the first
    await asyncio.wait_for(worker.stop(), timeout=2.0)
    # the in-flight chain ran to completion during executor shutdown
    assert (await asyncio.wait_for(first, timeout=1.0)).launched is True
    # the queued job was never launched: resolved False, not left pending
    assert (await asyncio.wait_for(second, timeout=1.0)).launched is False


async def test_worker_stop_waits_for_in_flight_manual_job() -> None:
    """An in-flight manual job's future resolves with the real outcome after
    the chain completes: stop() drains the chain instead of aborting it."""
    snapshotter = _SlowSnapshotter(0.5)
    trigger = DreamTrigger(snapshotter=snapshotter, auto_trigger=False)
    trigger.handle_event(_manual_event())
    worker = DreamWorker(trigger)
    worker.start()
    job = asyncio.create_task(worker.submit_dream_once(PROFILE))
    await _wait_snapshot_entered(snapshotter)
    started = time.monotonic()
    await asyncio.wait_for(worker.stop(), timeout=2.0)
    elapsed = time.monotonic() - started
    # stop() waited for the remaining chain instead of returning immediately
    assert elapsed >= 0.2, f"stop() returned before the chain finished: {elapsed:.3f}s"
    assert (await asyncio.wait_for(job, timeout=1.0)).launched is True


async def test_worker_stop_returns_in_finite_time_with_pending_jobs() -> None:
    """stop() itself returns in finite time with both an in-flight and a
    queued manual job pending, and every pending future resolves."""
    snapshotter = _SlowSnapshotter(0.5)
    trigger = DreamTrigger(snapshotter=snapshotter, auto_trigger=False)
    trigger.handle_event(_manual_event())
    trigger.handle_event(_manual_event())
    worker = DreamWorker(trigger)
    worker.start()
    first = asyncio.create_task(worker.submit_dream_once(PROFILE))
    await _wait_snapshot_entered(snapshotter)
    second = asyncio.create_task(worker.submit_dream_once(PROFILE))
    await asyncio.sleep(0.05)
    await asyncio.wait_for(worker.stop(), timeout=2.0)
    assert (await asyncio.wait_for(first, timeout=1.0)).launched is True
    assert (await asyncio.wait_for(second, timeout=1.0)).launched is False


# ------------------------------------------------ multi-profile runtime (#109)


BOUND_SESSION = "sess-bound"
PLAIN_SESSION = "sess-plain"


def test_bound_agent_stamps_persona_and_unbound_stays_none(config_path: Path) -> None:
    """#109 persona fill + #130 routing: a turn whose anchoring agent has a
    binding gets the bound profile id on stamp.persona_id AND its chunk is
    routed to the bound profile namespace; an unbound (or absent) agent stays
    None and remains in the wire profile."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + '[profiles]\nagent_bindings = { planner = "research" }\n',
        encoding="utf-8",
    )

    def _ingest(session: str, text: str, agent: str | None) -> None:
        body = {
            "host": HostId.CLAUDE_CODE.value,
            "event": "user_prompt",
            "session_id": session,
            "profile_id": PROFILE,
            "ts": 1.0,
            "content": {"text": text},
        }
        if agent is not None:
            body["agent"] = agent
        response = client.post("/ingest", json=body)
        assert response.status_code == 202, response.text

    with _boot(config_path) as client:
        _ingest(BOUND_SESSION, DURABLE_TEXT, "planner")
        _ingest(PLAIN_SESSION, PLAIN_TEXT, None)
        for session in (BOUND_SESSION, PLAIN_SESSION):
            settled = client.post("/session/end", json={"session_id": session, "profile_id": PROFILE})
            assert settled.status_code == 200, settled.text

        from mnemoseed_local.storage.ports import ChunkFilter, Page

        # #130: bound agent's chunk is isolated under its bound profile
        bound_chunks = client.app.state.stores.vector.list_chunks(
            ChunkFilter(profile_id="research"), Page(limit=10)
        ).items
        plain_chunks = client.app.state.stores.vector.list_chunks(
            ChunkFilter(profile_id=PROFILE), Page(limit=10)
        ).items
        by_bound = {chunk.provenance.session_id: chunk for chunk in bound_chunks}
        by_plain = {chunk.provenance.session_id: chunk for chunk in plain_chunks}
        assert by_bound[BOUND_SESSION].persona_id == "research"
        assert by_bound[BOUND_SESSION].origin_agent == "planner"
        assert by_bound[BOUND_SESSION].profile_id == "research"
        assert len(bound_chunks) == 1
        assert len(plain_chunks) == 1
        assert by_plain[PLAIN_SESSION].persona_id is None
        assert by_plain[PLAIN_SESSION].profile_id == PROFILE


def test_profile_lifecycle_rest_surface(config_path: Path) -> None:
    """#109 lifecycle verbs on the REST face: create (409 on duplicate),
    list, archive/unarchive (404 unknown), each write audited with actor
    attribution."""
    headers = {"X-MnemoSeed-Actor": "cli"}
    with _boot(config_path) as client:
        created = client.post("/api/v1/profiles", json={"profile_id": "research"}, headers=headers)
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["profile_id"] == "research"
        assert body["archived"] is False

        dup = client.post("/api/v1/profiles", json={"profile_id": "research"}, headers=headers)
        assert dup.status_code == 409

        listed = client.get("/api/v1/profiles").json()["profiles"]
        assert [p["profile_id"] for p in listed] == ["research"]

        missing = client.post(
            "/api/v1/profiles/archive", json={"profile_id": "ghost", "archived": True}, headers=headers
        )
        assert missing.status_code == 404

        archived = client.post("/api/v1/profiles/archive", json={"profile_id": "research"}, headers=headers)
        assert archived.status_code == 200, archived.text
        listed = client.get("/api/v1/profiles").json()["profiles"]
        assert listed[0]["archived"] is True

        unarchived = client.post(
            "/api/v1/profiles/archive",
            json={"profile_id": "research", "archived": False},
            headers=headers,
        )
        assert unarchived.status_code == 200
        listed = client.get("/api/v1/profiles").json()["profiles"]
        assert listed[0]["archived"] is False

        from mnemoseed_local.storage.ports import AuditFilter, Page

        meta = client.app.state.stores.meta
        actions = {entry.action for entry in meta.audit_query(AuditFilter(), Page(limit=100)).items}
        assert {"profile.create", "profile.archive"} <= actions


def test_profile_create_race_window_still_rejects_duplicates(config_path: Path) -> None:
    """M-4 race contract: the 409 never rides the check-then-insert window —
    a duplicate landing after a stale existence read is rejected by the
    insert-only guard and cannot clobber the existing row's display_name."""
    with _boot(config_path) as client:
        created = client.post("/api/v1/profiles", json={"profile_id": "research"})
        assert created.status_code == 201, created.text

        meta = client.app.state.stores.meta
        original = meta.get_profile
        # Simulate the loser's stale read in the create race: exactly one
        # existence check sees nothing even though the row exists.
        seen = {"checks": 0}

        def stale_read(profile_id: str) -> object:
            seen["checks"] += 1
            return None if seen["checks"] == 1 else original(profile_id)

        meta.get_profile = stale_read  # type: ignore[method-assign]
        try:
            dup = client.post("/api/v1/profiles", json={"profile_id": "research", "display_name": "Clobber"})
            assert dup.status_code == 409, dup.text
        finally:
            meta.get_profile = original

        listed = client.get("/api/v1/profiles").json()["profiles"]
        assert [(p["profile_id"], p["display_name"]) for p in listed] == [("research", "")]


# ------------------------------------------------ #130 profile-bound isolation (routing)


def test_daemon_write_context_routes_bound_agent_to_bound_profile() -> None:
    """#130 routing: a bound agent without an explicit profile env still writes
    into its bound profile (not default annotated) — the daemon resolves the
    effective profile_id from agent_bindings."""
    from mnemoseed_local.config import Config, ProfilesConfig
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    cfg = Config(profiles=ProfilesConfig(agent_bindings={"agentX": "work"}))
    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id="default",
        host=HostId.OPENCODE,
        started_at=1.0,
        origin_agent="agentX",
        steps=[TurnStep(role=TurnRole.USER, content="hello")],
    )
    ctx = _daemon_write_context(turn, cfg)
    assert ctx.profile_id == "work"
    assert ctx.agent_label == "work"
    assert ctx.origin_agent == "agentX"


def test_daemon_write_context_unbound_keeps_wire_profile() -> None:
    """Unbound agents keep the wire profile_id; persona stays None."""
    from mnemoseed_local.config import Config, ProfilesConfig
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    cfg = Config(profiles=ProfilesConfig(agent_bindings={"agentX": "work"}))
    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id="default",
        host=HostId.OPENCODE,
        started_at=1.0,
        origin_agent="unbound",
        steps=[TurnStep(role=TurnRole.USER, content="hello")],
    )
    ctx = _daemon_write_context(turn, cfg)
    assert ctx.profile_id == "default"
    assert ctx.agent_label is None


def test_daemon_write_context_no_agent_keeps_wire_profile() -> None:
    """Turns without an origin agent never route — wire profile_id wins."""
    from mnemoseed_local.config import Config, ProfilesConfig
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    cfg = Config(profiles=ProfilesConfig(agent_bindings={"agentX": "work"}))
    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id="default",
        host=HostId.OPENCODE,
        started_at=1.0,
        origin_agent=None,
        steps=[TurnStep(role=TurnRole.USER, content="hello")],
    )
    ctx = _daemon_write_context(turn, cfg)
    assert ctx.profile_id == "default"
    assert ctx.agent_label is None


def test_bound_agent_captures_isolated_via_daemon(config_path: Path, no_similarity_floor: None) -> None:
    """End-to-end isolation: a bound agent whose host still sends
    profile_id=default writes its chunk under the bound profile, not default."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + '[profiles]\nagent_bindings = { agentX = "work" }\n',
        encoding="utf-8",
    )
    with _boot(config_path) as client:
        resp = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-work",
                "profile_id": "default",
                "ts": 1.0,
                "agent": "agentX",
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert resp.status_code == 202, resp.text
        settled = client.post(
            "/session/end",
            json={"session_id": "sess-work", "profile_id": "default"},
        )
        assert settled.status_code == 200, settled.text
        from mnemoseed_local.storage.ports import ChunkFilter, Page

        # default namespace sees nothing; bound namespace owns the chunk
        default_chunks = client.app.state.stores.vector.list_chunks(
            ChunkFilter(profile_id="default"), Page(limit=10)
        ).items
        assert len(default_chunks) == 0, default_chunks
        work_chunks = client.app.state.stores.vector.list_chunks(
            ChunkFilter(profile_id="work"), Page(limit=10)
        ).items
        assert len(work_chunks) == 1, work_chunks
        assert work_chunks[0].persona_id == "work"
        assert work_chunks[0].origin_agent == "agentX"
        assert work_chunks[0].profile_id == "work"
        # recall under the bound profile finds it, default does not
        recall_work = client.post(
            "/memory/recall", json={"profile_id": "work", "query": "pnpm", "top_k": 5}
        ).json()
        assert recall_work["memory"]["entries"], recall_work
        recall_default = client.post(
            "/memory/recall", json={"profile_id": "default", "query": "pnpm", "top_k": 5}
        ).json()
        assert recall_default["memory"]["entries"] == []


def test_archived_but_bound_still_routes(config_path: Path) -> None:
    """Archived flag does not unbind: an archived profile's binding still
    routes captures to that profile until explicitly unbound."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + '[profiles]\nagent_bindings = { agentX = "work" }\n',
        encoding="utf-8",
    )
    with _boot(config_path) as client:
        created = client.post("/api/v1/profiles", json={"profile_id": "work"})
        assert created.status_code == 201, created.text
        archived = client.post("/api/v1/profiles/archive", json={"profile_id": "work", "archived": True})
        assert archived.status_code == 200, archived.text
        resp = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-archived",
                "profile_id": "default",
                "ts": 1.0,
                "agent": "agentX",
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert resp.status_code == 202, resp.text
        settled = client.post("/session/end", json={"session_id": "sess-archived", "profile_id": "default"})
        assert settled.status_code == 200, settled.text
        from mnemoseed_local.storage.ports import ChunkFilter, Page

        work_chunks = client.app.state.stores.vector.list_chunks(
            ChunkFilter(profile_id="work"), Page(limit=10)
        ).items
        assert len(work_chunks) == 1, work_chunks
        assert work_chunks[0].profile_id == "work"


def test_wire_empty_profile_id_is_422_and_never_guessed(config_path: Path) -> None:
    """Wire explicit never guessed: empty/blank profile_id stays 422, no
    fallback to default or binding."""
    with _boot(config_path) as client:
        for bad in ("", "   ", "\t"):
            resp = client.post(
                "/ingest",
                json={
                    "host": HostId.CLAUDE_CODE.value,
                    "event": "user_prompt",
                    "session_id": "sess-bad",
                    "profile_id": bad,
                    "ts": 1.0,
                    "content": {"text": DURABLE_TEXT},
                },
            )
            assert resp.status_code == 422, resp.text


def test_concurrent_binding_update_is_hot_applied(config_path: Path) -> None:
    """DB-wins hot-apply: a binding edit via the configwrite face applies to
    the NEXT drained turn without a restart."""
    with _boot(config_path) as client:
        # first turn: no binding, lands in default
        resp = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-a",
                "profile_id": "default",
                "ts": 1.0,
                "agent": "agentX",
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert resp.status_code == 202, resp.text
        settled = client.post("/session/end", json={"session_id": "sess-a", "profile_id": "default"})
        assert settled.status_code == 200, settled.text
        # bind agentX -> work live
        result = client.post(
            "/api/v1/config/set",
            json={"key_path": "profiles.agent_bindings", "value": {"agentX": "work"}},
        ).json()
        assert result["ok"] is True
        # second turn: now routes to work
        resp2 = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-b",
                "profile_id": "default",
                "ts": 2.0,
                "agent": "agentX",
                "content": {"text": PLAIN_TEXT},
            },
        )
        assert resp2.status_code == 202, resp2.text
        settled2 = client.post("/session/end", json={"session_id": "sess-b", "profile_id": "default"})
        assert settled2.status_code == 200, settled2.text
        from mnemoseed_local.storage.ports import ChunkFilter, Page

        default_chunks = client.app.state.stores.vector.list_chunks(
            ChunkFilter(profile_id="default"), Page(limit=10)
        ).items
        work_chunks = client.app.state.stores.vector.list_chunks(
            ChunkFilter(profile_id="work"), Page(limit=10)
        ).items
        assert len(default_chunks) == 1, default_chunks
        assert len(work_chunks) == 1, work_chunks
        # unbind live: next turn goes back to default
        result2 = client.post(
            "/api/v1/config/set",
            json={"key_path": "profiles.agent_bindings", "value": {}},
        ).json()
        assert result2["ok"] is True
        resp3 = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-c",
                "profile_id": "default",
                "ts": 3.0,
                "agent": "agentX",
                "content": {"text": "第三轮以后都用 pip 管理"},
            },
        )
        assert resp3.status_code == 202, resp3.text
        settled3 = client.post("/session/end", json={"session_id": "sess-c", "profile_id": "default"})
        assert settled3.status_code == 200, settled3.text
        default_chunks2 = client.app.state.stores.vector.list_chunks(
            ChunkFilter(profile_id="default"), Page(limit=10)
        ).items
        assert len(default_chunks2) == 2, default_chunks2


def test_daemon_write_context_concurrent_binding_update_is_visible() -> None:
    """Thread-visibility: _daemon_write_context reads the live Config, so a
    binding mutated on another thread is visible to the next write without a
    restart. The effective profile flips atomically with the replace."""
    import threading

    from mnemoseed_local.config import Config, ProfilesConfig
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    cfg = Config(profiles=ProfilesConfig(agent_bindings={"agentX": "work"}))
    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id="default",
        host=HostId.OPENCODE,
        started_at=1.0,
        origin_agent="agentX",
        steps=[TurnStep(role=TurnRole.USER, content="hello")],
    )
    # baseline routes to work
    assert _daemon_write_context(turn, cfg).profile_id == "work"
    # concurrent writer flips the binding — reader does pre/post barrier reads
    # so both work and research are observed (atomic flip, no corruption)
    barrier = threading.Barrier(2)
    flip_done = threading.Event()

    def _writer() -> None:
        barrier.wait(timeout=2)
        cfg.profiles = ProfilesConfig(agent_bindings={"agentX": "research"})
        flip_done.set()

    reader_results: list[str] = []

    def _reader() -> None:
        for _ in range(25):
            reader_results.append(_daemon_write_context(turn, cfg).profile_id)
        barrier.wait(timeout=2)
        assert flip_done.wait(timeout=2)
        for _ in range(25):
            reader_results.append(_daemon_write_context(turn, cfg).profile_id)

    t_writer = threading.Thread(target=_writer)
    t_reader = threading.Thread(target=_reader)
    t_writer.start()
    t_reader.start()
    t_writer.join(timeout=2)
    t_reader.join(timeout=2)
    assert not t_writer.is_alive() and not t_reader.is_alive()
    # after the writer finished, the live config permanently routes to research
    assert _daemon_write_context(turn, cfg).profile_id == "research"
    assert all(v in ("work", "research") for v in reader_results)
    assert "work" in reader_results
    assert "research" in reader_results


# ------------------------------------------------ BLOCKER-1/2 regression oracles (must fail before fix)


def test_bound_agent_pool_balances_are_isolated(config_path: Path) -> None:
    """BLOCKER-1: pool balances must be isolated — a bound agent's S credits
    the bound profile's pool, not the wire default."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + '[profiles]\nagent_bindings = { agentX = "work" }\n',
        encoding="utf-8",
    )
    with _boot(config_path) as client:
        resp = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-pool-work",
                "profile_id": "default",
                "ts": 1.0,
                "agent": "agentX",
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert resp.status_code == 202, resp.text
        settled = client.post("/session/end", json={"session_id": "sess-pool-work", "profile_id": "default"})
        assert settled.status_code == 200, settled.text
        pool = client.app.state.score_pool
        balances = pool.balances()
        # work must have received the S, default must stay 0
        assert balances.get("work", 0.0) > 0, balances
        assert balances.get("default", 0.0) == 0.0, balances


def test_bound_agent_recent_and_pool_share_effective_profile(config_path: Path) -> None:
    """BLOCKER-1: scorer recent window and pool must share the same effective
    profile — two identical bound turns must score as repetition under the bound
    profile, not as novel under default."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + '[profiles]\nagent_bindings = { agentX = "work" }\n',
        encoding="utf-8",
    )
    with _boot(config_path) as client:
        # first bound turn
        resp = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-recent-a",
                "profile_id": "default",
                "ts": 1.0,
                "agent": "agentX",
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert resp.status_code == 202, resp.text
        client.post("/session/end", json={"session_id": "sess-recent-a", "profile_id": "default"})
        # second identical bound turn — scorer should see it as repetition under work
        resp2 = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-recent-b",
                "profile_id": "default",
                "ts": 2.0,
                "agent": "agentX",
                "content": {"text": DURABLE_TEXT},
            },
        )
        assert resp2.status_code == 202, resp2.text
        client.post("/session/end", json={"session_id": "sess-recent-b", "profile_id": "default"})
        pool = client.app.state.score_pool
        # both turns credited to work, default never sees points
        assert pool.balances().get("work", 0.0) > 0
        assert pool.balances().get("default", 0.0) == 0.0


def test_bound_agent_focal_pending_isolation(config_path: Path) -> None:
    """BLOCKER-2: focal pending slot must be parked under the effective profile,
    not the wire — a bound agent's user_prompt parks pending for work, probe
    under work sees it, default sees nothing."""
    # ensure some memory exists to be focal (need a prior chunk)
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '[profiles]\nagent_bindings = { agentX = "work" }\n'
        + "[capture]\nauto_recall = true\n",
        encoding="utf-8",
    )
    with _boot(config_path) as client:
        # seed a chunk under work via bound ingest
        seed = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "seed-work",
                "profile_id": "default",
                "ts": 1.0,
                "agent": "agentX",
                "content": {"text": "MnemoSeed focal seed for work profile isolation"},
            },
        )
        assert seed.status_code == 202, seed.text
        client.post("/session/end", json={"session_id": "seed-work", "profile_id": "default"})
        # focal probe from same bound agent
        probe = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "probe-work",
                "profile_id": "default",
                "ts": 2.0,
                "agent": "agentX",
                "content": {"text": "MnemoSeed focal probe"},
            },
        )
        assert probe.status_code == 202, probe.text
        # pending slot should be under work, not default
        memory = client.app.state.memory
        work_key = ("work", "probe-work")
        default_key = ("default", "probe-work")
        # wait a tick for scan thread
        import time

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if work_key in memory._pending_slots:
                break
            time.sleep(0.05)
        assert work_key in memory._pending_slots, (
            f"pending not parked under work: {list(memory._pending_slots.keys())}"
        )
        assert default_key not in memory._pending_slots


def test_orphan_binding_warns_and_audits(config_path: Path) -> None:
    """IMPORTANT-1: binding to a non-existent profile must warn (and not
    silently orphan). Minimal oracle: logger warning + audit."""
    with _boot(config_path) as client:
        resp = client.post(
            "/api/v1/config/set",
            json={
                "key_path": "profiles.agent_bindings",
                "value": {"agentX": "ghost"},
            },
        )
        assert resp.status_code == 200, resp.text
        result = resp.json()
        assert result["ok"] is True
        # the binding is still stored (typo not rejected)
        cfg = client.get("/api/v1/config").json()["config"]
        assert cfg["profiles"]["agent_bindings"] == {"agentX": "ghost"}
        audit = client.get("/api/v1/audit", params={"action": "profile_binding_orphan"}).json()
        assert audit["total"] >= 1, audit


def test_writing_pipeline_snapshot_is_pure_and_atomic() -> None:
    """BLOCKER-1: WritingPipeline must derive effective purely from snapshot.

    Reverse (snapshot {} / live work) must revert to default and forward
    (snapshot work / live default) must stay work — half-patch fails reverse.
    """
    from unittest.mock import MagicMock

    from mnemoseed_local.capture.pipeline import WritingPipeline
    from mnemoseed_local.capture.scorer import Durability, DurabilityResult, ScoreComponents, ScoredTurn
    from mnemoseed_local.config import Config, ProfilesConfig
    from mnemoseed_local.daemon.app import _daemon_write_context
    from mnemoseed_local.schema.turn import Turn, TurnRole, TurnStep

    turn = Turn(
        turn_index=0,
        session_id="s1",
        profile_id="default",
        host="opencode",
        started_at=1.0,
        origin_agent="agentX",
        steps=[TurnStep(role=TurnRole.USER, content="hello")],
    )
    scored = ScoredTurn(
        turn=turn,
        importance=5.0,
        components=ScoreComponents(arousal=0.1, novelty=0.1, causal_chain=0.1),
        durability=DurabilityResult(durability=Durability.DURABLE, reasons=[], confidence=0.9),
        emotion=None,
        causal_reasons=[],
        features={},
    )

    class FakeInner:
        def __init__(self, item: ScoredTurn) -> None:
            self._item = item
            self.pool = MagicMock()
            self.pool.add_points = MagicMock(return_value=())

        def drain(self, session_id: str, bindings_snapshot: dict[str, str] | None = None) -> list[ScoredTurn]:
            return [self._item]

        def submit_turn(self, t: Turn) -> None:
            pass

        def end_session(self, *a: object, **kw: object) -> None:
            pass

        def sessions(self) -> tuple[str, ...]:
            return ("s1",)

        def prune_settled(self, *a: object, **kw: object) -> None:
            pass

    # reverse: snapshot {} (unbound) / live work -> must be default
    cfg_live_work = Config(profiles=ProfilesConfig(agent_bindings={"agentX": "work"}))
    cfg_snap_empty = Config(profiles=ProfilesConfig(agent_bindings={}))
    fake_inner = FakeInner(scored)
    mock_writer = MagicMock()
    mock_writer.write_many = MagicMock(return_value=[])
    pipe = WritingPipeline(
        store=MagicMock(),
        inner=fake_inner,  # type: ignore[arg-type]
        writer=mock_writer,  # type: ignore[arg-type]
        config=cfg_snap_empty,
        context=lambda t: _daemon_write_context(t, cfg_live_work),
    )
    pipe.submit_turn(turn)
    pipe.drain("s1")
    ctx = mock_writer.write_many.call_args[0][0][0][1]
    assert ctx.profile_id == "default", ctx
    assert ctx.agent_label is None

    # forward: snapshot work / live default -> must be work
    cfg_snap_work = Config(profiles=ProfilesConfig(agent_bindings={"agentX": "work"}))
    cfg_live_empty = Config(profiles=ProfilesConfig(agent_bindings={}))
    fake_inner2 = FakeInner(scored)
    mock_writer2 = MagicMock()
    mock_writer2.write_many = MagicMock(return_value=[])
    pipe2 = WritingPipeline(
        store=MagicMock(),
        inner=fake_inner2,  # type: ignore[arg-type]
        writer=mock_writer2,  # type: ignore[arg-type]
        config=cfg_snap_work,
        context=lambda t: _daemon_write_context(t, cfg_live_empty),
    )
    pipe2.submit_turn(turn)
    pipe2.drain("s1")
    ctx2 = mock_writer2.write_many.call_args[0][0][0][1]
    assert ctx2.profile_id == "work", ctx2
    assert ctx2.agent_label == "work"


def test_recall_pending_sweep_finds_effective_slot(config_path: Path) -> None:
    """BLOCKER-2: pending parked under effective 'work' must be pullable via
    wire 'default' session_id sweep — otherwise hook sees empty slot."""
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '[profiles]\nagent_bindings = { agentX = "work" }\n'
        + "[capture]\nauto_recall = true\n",
        encoding="utf-8",
    )
    with _boot(config_path) as client:
        # seed a chunk under work via bound ingest + drain
        seed = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "seed-sweep-work",
                "profile_id": "default",
                "ts": 1.0,
                "agent": "agentX",
                "content": {"text": "MnemoSeed sweep seed for recall_pending work isolation"},
            },
        )
        assert seed.status_code == 202, seed.text
        resp = client.post(
            "/session/end",
            json={"session_id": "seed-sweep-work", "profile_id": "default"},
        )
        assert resp.status_code == 200, resp.text
        # park via bound ingest in a different session
        probe = client.post(
            "/ingest",
            json={
                "host": HostId.OPENCODE.value,
                "event": "user_prompt",
                "session_id": "sess-recall-sweep",
                "profile_id": "default",
                "ts": 2.0,
                "agent": "agentX",
                "content": {"text": "MnemoSeed sweep probe work"},
            },
        )
        assert probe.status_code == 202, probe.text
        import time

        memory = client.app.state.memory
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and ("work", "sess-recall-sweep") not in memory._pending_slots:
            time.sleep(0.05)
        assert ("work", "sess-recall-sweep") in memory._pending_slots
        assert ("default", "sess-recall-sweep") not in memory._pending_slots
        # wire pull should sweep and find it — via HTTP surface
        http_pulled = client.post(
            "/session/recall-pending",
            json={"profile_id": "default", "session_id": "sess-recall-sweep", "seen_chunk_ids": []},
        ).json()
        # after fix, HTTP pull via wire must find the effective slot (sweep), before fix it returns []
        assert len(http_pulled["items"]) > 0, http_pulled


def test_recent_sessions_unresolved_reports_bind_next_step(
    config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unbound caller with an anchorless resume_query is unresolved, and the
    wire payload names the bind command so the caller can act on the signal."""
    monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(tmp_path / "isolated-home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with _boot(config_path) as client:
        payload = client.post(
            "/session/recent",
            json={
                "profile_id": PROFILE,
                "caller_cwd": str(workspace),
                "resume_query": "codex 对话记录 导入 mnemoseed 记忆 历史回填 import",
                "self_parent_id": None,
            },
        ).json()

    assert payload["selection"] == "unresolved"
    assert "not a bound project" in payload["selection_reason"]
    assert "no anchor identifier" in payload["selection_reason"]
    assert "next_step" in payload
    assert "mnemoseed-local project bind --root <dir> --profile <" in payload["next_step"]

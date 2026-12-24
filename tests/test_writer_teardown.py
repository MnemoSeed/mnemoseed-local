"""A bounded-abandon writer owns the sqlite handles it writes through.

Every long-lived writer thread claims its own handle per sqlite pool, holds it
for the thread's life and releases it itself, so a teardown thread can never
close a handle the writer is executing on. ``close()`` therefore guarantees
that no store operation *starts* after it returns — never that none completes:
a write already in flight on the writer's own handle may still land, all or
nothing under WAL.

Oracle discipline: handshakes are ``threading.Event`` barriers, never sleeps.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import memory_support
import pytest
from track_support import BARRIER_TIMEOUT_S, HeldHandlePort

from mnemoseed_local.config import Config, load_config
from mnemoseed_local.daemon.app import DrainLane, DreamWorker
from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.decay.sweeper import DecaySweeper
from mnemoseed_local.dream import DreamTrigger
from mnemoseed_local.retrieve.cues import ExtractedCues, Intent
from mnemoseed_local.retrieve.hybrid import HybridConfig, HybridRetriever
from mnemoseed_local.schema.graph import GraphNode, NodeType
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.factory import Stores, build_stores, claim_writer_handles
from mnemoseed_local.storage.ports import StoredProfile
from mnemoseed_local.storage.score_store import ScoreUpdate

_PROFILE = "alice"
_BARRIER_TIMEOUT = BARRIER_TIMEOUT_S
_NO_FLOOR = HybridConfig(min_similarity=-1e9)
#: A bounded close lands under flush + join; the slack is for the scheduling
#: between the two, never for a wait.
_CLOSE_BOUND_S = 2.0


# ------------------------------------------------------------------ fixtures


def _config(tmp_path: Path) -> Config:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions = 64\n'
        f'[storage.graph]\npath = "{(tmp_path / "graph.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = 64\n',
        encoding="utf-8",
    )
    return load_config(cfg)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    return _config(tmp_path)


@pytest.fixture
def stores(config: Config) -> Iterator[Stores]:
    built = build_stores(config)
    yield built
    asyncio.run(built.close())
    built.scores.close()


# ------------------------------------------------------------------- helpers


def _registries(stores: Stores) -> dict[str, set[int]]:
    """Every handle each sqlite pool still has to close.

    Owner handles are not tracked, so a writer that owns its handles leaves
    these untouched; one pooled handle on a writer thread shows up here as one
    handle a teardown would close from outside.
    """
    pools = {
        "graph": stores.graph._pool,
        "meta": stores.meta._pool,
        "scores": stores.scores._conns,
    }
    return {name: {id(conn) for conn in pool._open} for name, pool in pools.items()}


def _new_handles(before: dict[str, set[int]], after: dict[str, set[int]]) -> dict[str, set[int]]:
    """Handles a pool started tracking in between: one per writer that did not claim."""
    return {name: after[name] - before.get(name, set()) for name in after}


def _count(db: Path, table: str) -> int:
    """Row count read straight from the file, independent of any store object."""
    raw = sqlite3.connect(db)
    try:
        return int(raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        raw.close()


def _probe_write(stores: Stores, chunk_id: str = "probe") -> None:
    """One store write, the shape every writer's call makes."""
    stores.scores.apply([ScoreUpdate(chunk_id=chunk_id, decay_weight=0.5, last_reinforced=1.0)])


def _stale_node(node_id: str) -> GraphNode:
    """A node whose baseline is far older than one sweep interval."""
    return GraphNode(
        node_id=node_id,
        profile_id=_PROFILE,
        node_type=NodeType.PREFERENCE,
        entities=["probe"],
        props={
            "domain": "coding",
            "statement": "probe statement",
            "valence": 0.5,
            "prior_width": 0.3,
            "trait_anchor": "a",
            "evidence_chain": [],
        },
        decay_weight=1.0,
        confidence=0.7,
        provenance=Provenance(asserted_by="test-model", source="qa", session_id="s1"),
        valid_from=100.0,
        last_reinforced=100.0,
    )


def _chunk(chunk_id: str, text: str) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=text,
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        persona_id="p1",
        cues=Cues(entities=["probe"]),
        provenance=Provenance(asserted_by="test-model", session_id="s1", source="qa", asserted_at=1.0),
        decay_weight=0.9,
        score=0.5,
        consolidated=False,
        ingested_at=1.0,
        turn_start=1,
        turn_end=2,
    )


def _seed_chunk(stores: Stores, stamp: ChunkStamp) -> None:
    embedded = stores.embed.embed(stamp.text)
    stores.vector.upsert_chunk(stamp, embedded.dense, embedded.sparse)
    stores.scores.record_new([ScoreUpdate(chunk_id=stamp.chunk_id, decay_weight=0.9, last_reinforced=1.0)])


# --------------------------------------------- S1/S2: the claim surface


def test_a_claim_opens_one_private_handle_per_sqlite_pool(stores: Stores) -> None:
    """The claim surface is uniform: every sqlite pool the stack owns."""
    before = _registries(stores)
    with stores.claim_private():
        _probe_write(stores)
        assert not any(_new_handles(before, _registries(stores)).values()), (
            "a claimed handle was tracked by its pool"
        )
    assert not any(_new_handles(before, _registries(stores)).values())


def test_a_refused_claim_releases_what_it_already_claimed(stores: Stores) -> None:
    """A claim that fails half way must not leave a handle nobody releases.

    The claim covers every pool in turn: a later pool that refuses (it is
    already closed) unwinds the ones already claimed, so the thread cannot be
    left owning a handle that no owner will ever release.
    """

    class _ClosedStore:
        def claim_thread(self) -> None:
            raise sqlite3.ProgrammingError("cannot operate on a closed database")

        def release_thread_claim(self) -> None:  # pragma: no cover - nothing claimed here
            raise AssertionError("a store that refused the claim was asked to release it")

    pool = stores.graph._pool
    assert pool.get() in pool._open

    with pytest.raises(sqlite3.ProgrammingError):
        claim_writer_handles([stores.graph, _ClosedStore()])

    # The graph pool's thread is not left claiming: its next read is a pooled
    # handle again, which is only true if the half claim was released.
    assert pool.get() in pool._open


def test_a_closed_pool_refuses_a_claiming_writer(stores: Stores) -> None:
    """A close is a gate for writers too: their next store call raises."""
    outcome: dict[str, str] = {}
    entered = threading.Event()
    release = threading.Event()

    def writer() -> None:
        with stores.claim_private():
            _probe_write(stores, "claimed-before-close")
            entered.set()
            assert release.wait(_BARRIER_TIMEOUT)
            try:
                _probe_write(stores, "claimed-after-close")
            except sqlite3.ProgrammingError:
                outcome["result"] = "refused"
            else:
                outcome["result"] = "written"

    thread = threading.Thread(target=writer, name="claim-writer", daemon=True)
    thread.start()
    assert entered.wait(_BARRIER_TIMEOUT), "the writer never claimed its handles"
    stores.scores.close()
    release.set()
    thread.join(_BARRIER_TIMEOUT)

    assert not thread.is_alive()
    assert outcome == {"result": "refused"}
    assert _count(stores.scores.path, "chunk_score") == 1


def test_a_worker_scope_opens_on_the_worker_thread(stores: Stores) -> None:
    """The scope factory runs on the worker thread, so its claims are owned there."""
    from mnemoseed_local.util.daemon_executor import DaemonExecutor

    seen: dict[str, Any] = {}

    def scope() -> Any:
        seen["thread"] = threading.current_thread().name
        seen["handles"] = stores.claim_private()
        return seen["handles"]

    executor = DaemonExecutor(1, "mnemoseed-scope-probe", scope=scope)
    try:
        executor.submit(lambda: threading.current_thread().name).result(_BARRIER_TIMEOUT)
    finally:
        executor.close(timeout=1.0)

    assert seen["thread"].startswith("mnemoseed-scope-probe-")
    assert seen["thread"] != threading.current_thread().name


def test_the_sweeper_worker_owns_its_handles(stores: Stores, config: Config) -> None:
    """The sweep pass writes through handles its own thread claimed."""
    stores.meta.upsert_profile(StoredProfile(profile_id=_PROFILE))
    stores.graph.upsert_node(_stale_node("probe-node"))
    _seed_chunk(stores, _chunk("probe-chunk", "the sweep claim probe"))
    before = _registries(stores)
    sweeper = DecaySweeper(stores, config)
    try:
        assert sweeper._executor.submit(sweeper.run_once).result(_BARRIER_TIMEOUT)
    finally:
        sweeper.close(timeout=1.0)

    assert not any(_new_handles(before, _registries(stores)).values()), (
        "the sweep worker used a pooled handle"
    )


def test_the_drain_worker_owns_its_handles(stores: Stores) -> None:
    """The capture drain writes through handles its own thread claimed."""
    lane = DrainLane(scope=stores.claim_private)
    before = _registries(stores)
    try:

        def probe(session_id: str) -> None:
            del session_id
            _probe_write(stores, "drain-probe")

        asyncio.run(lane.drain(probe, "sess-1"))
    finally:
        asyncio.run(lane.stop())

    assert not any(_new_handles(before, _registries(stores)).values()), (
        "the drain worker used a pooled handle"
    )


def test_the_dream_worker_owns_its_handles(stores: Stores) -> None:
    """The dream chain writes through handles its own thread claimed."""

    class _NeverSnapshotter:
        def request(self, profile_id: str, turn_range: Any) -> Any:
            del profile_id, turn_range
            raise AssertionError("no dream runs in this test")

    worker = DreamWorker(
        DreamTrigger(snapshotter=_NeverSnapshotter(), auto_trigger=False),
        scope=stores.claim_private,
    )
    before = _registries(stores)
    try:
        worker._executor.submit(_probe_write, stores, "dream-probe").result(_BARRIER_TIMEOUT)
    finally:
        worker._executor.close(timeout=1.0)

    assert not any(_new_handles(before, _registries(stores)).values()), (
        "the dream worker used a pooled handle"
    )


def test_the_track_workers_own_their_handles(stores: Stores) -> None:
    """Both retrieval tracks read through handles their own threads claimed."""
    _seed_chunk(stores, _chunk("track-chunk", "the track claim probe"))
    stores.graph.upsert_node(_stale_node("track-node"))
    before = _registries(stores)
    retriever = HybridRetriever(_NO_FLOOR, scope=stores.claim_private)
    try:
        retriever.recall(
            "the track claim probe",
            ExtractedCues(cues=Cues(entities=["probe"]), intent=Intent.RECALL),
            profile_id=_PROFILE,
            vector_store=stores.vector,
            graph_store=stores.graph,
            embedder=stores.embed,
        )
    finally:
        retriever.close()

    assert not any(_new_handles(before, _registries(stores)).values()), "a track thread used a pooled handle"


def test_the_reinforcement_worker_owns_its_handles(stores: Stores, config: Config) -> None:
    """Every recall's reinforcement write lands on the worker's own handles."""
    before = _registries(stores)
    service = MemoryService(stores, config)
    try:
        service.remember(profile_id=_PROFILE, text="the reinforcement claim probe")
        service.recall(profile_id=_PROFILE, query="the reinforcement claim probe")
    finally:
        service.close()

    assert not any(_new_handles(before, _registries(stores)).values()), (
        "the reinforcement worker used a pooled handle"
    )
    assert _count(stores.scores.path, "chunk_score") >= 1


# ---------------------------------- AC4: close is bounded while a writer is parked


def test_the_sweeper_close_is_bounded_while_a_pass_is_parked(stores: Stores, config: Config) -> None:
    """A parked sweep is abandoned at the deadline, never joined."""
    entered = threading.Event()
    gate = threading.Event()
    stores.meta._pool = HeldHandlePort(stores.meta._pool, entered=entered, gate=gate)
    sweeper = DecaySweeper(stores, config)
    sweeper._executor.submit(sweeper.run_once)
    assert entered.wait(_BARRIER_TIMEOUT), "the sweep never reached the parked read"

    started = time.monotonic()
    close_thread = threading.Thread(target=sweeper.close, kwargs={"timeout": 0.2}, daemon=True)
    close_thread.start()
    close_thread.join(timeout=1.0)
    elapsed = time.monotonic() - started
    try:
        assert not close_thread.is_alive(), "close() hung past the bound (unbounded join?)"
        assert elapsed < 1.0, f"close() was not bounded: {elapsed:.3f}s"
    finally:
        gate.set()


def test_the_reinforcement_close_is_bounded_while_a_write_is_parked(stores: Stores, config: Config) -> None:
    """A parked reinforcement write is abandoned at the deadline, never joined."""
    entered = threading.Event()
    gate = threading.Event()
    stores.scores._conns = HeldHandlePort(stores.scores._conns, entered=entered, gate=gate)
    with memory_support.closing_memory_service(stores, config) as service:
        try:
            service._enqueue_reinforce(
                ["parked-chunk"], [], [], {"parked-chunk": _chunk("parked-chunk", "parked")}
            )
            assert entered.wait(_BARRIER_TIMEOUT), "the worker never reached the parked write"

            started = time.monotonic()
            close_thread = threading.Thread(
                target=service.close, kwargs={"flush_timeout": 0.2, "join_timeout": 0.2}, daemon=True
            )
            close_thread.start()
            close_thread.join(timeout=1.0)
            elapsed = time.monotonic() - started
            try:
                assert not close_thread.is_alive(), "close() hung past the bound (unbounded join?)"
                assert elapsed < 1.0, f"close() was not bounded: {elapsed:.3f}s"
                assert service._reinforce_thread.is_alive(), "the wedged worker was joined, not abandoned"
            finally:
                gate.set()
            # The abandoned worker holds its own handles until it lets go: the parked
            # write completes on them, and the sentinel close() restored lets it exit
            # so it does not outlive the test.
            assert service._reinforce_idle.wait(_BARRIER_TIMEOUT), "the parked write never finished"
            service._reinforce_thread.join(_BARRIER_TIMEOUT)
            assert not service._reinforce_thread.is_alive()
            assert _count(stores.scores.path, "chunk_score") == 1, "the parked write never landed"
        finally:
            gate.set()


def test_the_reinforcement_close_is_bounded_on_a_full_queue(stores: Stores, config: Config) -> None:
    """A full queue must not make the close wait for the parked worker.

    The sentinel goes through the same bounded queue as the hits, so a close that
    puts it while the queue is full waits for the worker to drain one — forever,
    if that worker is parked mid-write. This is the abandoned-writer state the
    mechanism exists for, so the queue is filled to its bound first and the close
    is timed: dropping what is queued (counted) is what makes room.
    """
    entered = threading.Event()
    gate = threading.Event()
    stores.scores._conns = HeldHandlePort(stores.scores._conns, entered=entered, gate=gate)
    with memory_support.closing_memory_service(stores, config) as service:
        try:
            service._enqueue_reinforce(
                ["parked-chunk"], [], [], {"parked-chunk": _chunk("parked-chunk", "parked")}
            )
            assert entered.wait(_BARRIER_TIMEOUT), "the worker never reached the parked write"
            capacity = service._reinforce_queue.maxsize
            for index in range(capacity):
                service._reinforce_queue.put_nowait(
                    {"chunk_ids": [f"queued-{index}"], "node_ids": [], "rescued": [], "stamps": {}}
                )
            assert service._reinforce_queue.full(), "the queue never reached its bound"

            started = time.monotonic()
            close_thread = threading.Thread(
                target=service.close, kwargs={"flush_timeout": 0.2, "join_timeout": 0.2}, daemon=True
            )
            close_thread.start()
            close_thread.join(timeout=_CLOSE_BOUND_S)
            elapsed = time.monotonic() - started
            try:
                assert not close_thread.is_alive(), "close() blocked putting the worker's sentinel"
                assert elapsed < _CLOSE_BOUND_S, f"close() was not bounded: {elapsed:.3f}s"
                assert service._reinforce_dropped >= capacity, "the dropped queue was not counted"
            finally:
                gate.set()
            # The abandoned worker takes the sentinel once it unwedges, exits, and
            # releases the handles it claimed: the file is deletable only then.
            service._reinforce_thread.join(_BARRIER_TIMEOUT)
            assert not service._reinforce_thread.is_alive(), "the worker never took its sentinel"
            stores.scores.close()
            stores.scores.path.unlink()
            assert not stores.scores.path.exists()
        finally:
            gate.set()


# ------------------------------ AC5: the write that is already inside its handle


def test_a_parked_write_completes_and_the_next_one_is_refused(stores: Stores) -> None:
    """The residual, exactly: the in-flight write lands, the next call raises."""
    entered = threading.Event()
    gate = threading.Event()
    stores.scores._conns = HeldHandlePort(stores.scores._conns, entered=entered, gate=gate)
    outcome: dict[str, str] = {}

    def writer() -> None:
        with stores.claim_private():
            _probe_write(stores, "in-flight")
            entered.set()
            assert gate.wait(_BARRIER_TIMEOUT)
            try:
                _probe_write(stores, "refused")
            except sqlite3.ProgrammingError:
                outcome["next"] = "refused"
            else:
                outcome["next"] = "written"

    thread = threading.Thread(target=writer, name="claim-writer", daemon=True)
    thread.start()
    assert entered.wait(_BARRIER_TIMEOUT), "the writer never entered its write"

    started = time.monotonic()
    stores.scores.close()
    elapsed = time.monotonic() - started
    gate.set()
    thread.join(_BARRIER_TIMEOUT)

    assert not thread.is_alive()
    assert elapsed < 1.0, f"close() waited on the in-flight write: {elapsed:.3f}s"
    assert outcome == {"next": "refused"}
    # The write that was already inside the owner's handle completed.
    assert _count(stores.scores.path, "chunk_score") == 1


# ---------------------------------------- AC6: the same home reopens after teardown


def test_the_same_home_reopens_after_teardown(config: Config, tmp_path: Path) -> None:
    """Nothing a writer owned outlives its thread: the home reopens and frees."""
    built = build_stores(config)
    _probe_write(built)
    asyncio.run(built.close())

    reopened = build_stores(config)
    try:
        assert reopened.scores.count() == 1
    finally:
        asyncio.run(reopened.close())

    # A handle still held anywhere fails this on Windows (delete-share).
    for name in ("scores.db", "graph.db", "meta.db"):
        (tmp_path / name).unlink()


# ---------------------------------------- AC7: a parked track read across a teardown


def test_a_parked_track_read_survives_the_stores_close(stores: Stores) -> None:
    """The track's read is on its own handle: the close lands, the read returns.

    The fixture order here is the one teardown must keep: the retriever is
    closed BEFORE the graph store, and no track thread outlives the read.
    """
    _seed_chunk(stores, _chunk("track-chunk", "the parked track probe"))
    stores.graph.upsert_node(_stale_node("track-node"))
    before = {t for t in threading.enumerate() if t.name.startswith("mnemoseed-track-")}
    entered = threading.Event()
    gate = threading.Event()
    stores.graph._pool = HeldHandlePort(
        stores.graph._pool,
        entered=entered,
        gate=gate,
        # This fixture's graph track makes six pool reads (the seed page, the
        # two-hop traversal, the one-hop centrality read); park on the last one,
        # so the read that is in flight when the close lands is also the track's
        # final read and can still return.
        pass_through_gets=5,
    )
    retriever = HybridRetriever(_NO_FLOOR, scope=stores.claim_private, close_timeout=0.2)
    outcome: dict[str, Any] = {}

    def recall() -> None:
        try:
            outcome["result"] = retriever.recall(
                "the parked track probe",
                ExtractedCues(cues=Cues(entities=["probe"]), intent=Intent.RECALL),
                profile_id=_PROFILE,
                vector_store=stores.vector,
                graph_store=stores.graph,
                embedder=stores.embed,
            )
        except Exception as exc:  # pragma: no cover - the crash class under test
            outcome["error"] = exc

    caller = threading.Thread(target=recall, name="track-caller", daemon=True)
    caller.start()
    assert entered.wait(_BARRIER_TIMEOUT), "the track never reached the parked read"
    during = {t for t in threading.enumerate() if t.name.startswith("mnemoseed-track-")} - before
    assert during, "no track worker thread was running"

    started = time.monotonic()
    retriever.close()
    elapsed = time.monotonic() - started
    asyncio.run(stores.graph.close())
    gate.set()
    caller.join(_BARRIER_TIMEOUT)
    for thread in during:
        thread.join(_BARRIER_TIMEOUT)

    assert elapsed < 1.0, f"retriever.close() was not bounded: {elapsed:.3f}s"
    assert "error" not in outcome, f"the parked read crashed: {outcome.get('error')!r}"
    assert outcome["result"].graph_hits >= 1, "the parked read did not return its rows"
    assert not [t for t in during if t.is_alive()], "a track thread outlived the teardown"


def _assert_closes_worker_after_failure(
    monkeypatch: pytest.MonkeyPatch, method: str, run: Callable[[], None]
) -> None:
    before = memory_support.reinforce_worker_threads()
    worker_at_failure: list[bool] = []

    def explode(self: object, *args: object, **kwargs: object) -> object:
        worker_at_failure.append(bool(memory_support.reinforce_worker_threads() - before))
        raise AssertionError("simulated teardown failure")

    with monkeypatch.context() as patch:
        patch.setattr(MemoryService, method, explode)
        with pytest.raises(AssertionError, match="simulated teardown failure"):
            run()

    assert worker_at_failure == [True], "the reinforcement worker must be enabled"
    assert memory_support.reinforce_worker_threads() - before == set(), (
        "a reinforce-worker outlived a failed teardown test"
    )


def test_the_bounded_close_closes_its_reinforcement_worker_when_it_fails(
    stores: Stores, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_closes_worker_after_failure(
        monkeypatch,
        "_enqueue_reinforce",
        lambda: test_the_reinforcement_close_is_bounded_while_a_write_is_parked(stores, config),
    )


def test_the_full_queue_close_closes_its_reinforcement_worker_when_it_fails(
    stores: Stores, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_closes_worker_after_failure(
        monkeypatch,
        "_enqueue_reinforce",
        lambda: test_the_reinforcement_close_is_bounded_on_a_full_queue(stores, config),
    )

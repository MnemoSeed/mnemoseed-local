"""The compaction maintenance surface: compact, cache the shape, report it.

The dataset's physical shape is a product of ingest: many small fragments and
tombstones left by deletes. Compaction is the maintenance window that rewrites
them, and it changes nothing a reader can observe — the same ids, the same
order, the same rows. These tests hold the three properties that make it safe to
run at all: the compaction is real (fragments and tombstones drop, the scan gets
cheaper), it is neutral (ids and the top-20 are byte-identical), and adopting its
commit inside the write lock keeps the read path from rebuilding the face it
already has. The state surface is a cache, so the request path is served without
measuring the dataset, and the attended verb refuses while the daemon is up.
"""

from __future__ import annotations

import json
import statistics
import threading
import time
from pathlib import Path
from typing import Any

import auth_support
import pytest
import score_support

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.maintenance import MAINTENANCE_STATE_NAME, maintenance_path
from mnemoseed_local.storage.ports import ChunkFilter
from mnemoseed_local.storage.score_store import ScoreStore
from mnemoseed_local.storage.version_gate import STORAGE_MARKER_NAME

_DIM = 8
_PROFILE = "alice"
_QUERY = [1.0] + [0.0] * (_DIM - 1)
#: The fragmented fixture: one commit per batch makes one fragment per batch.
_BATCHES = 20
_PER_BATCH = 10
_ROWS = _BATCHES * _PER_BATCH
#: Every tenth chunk is deleted, so the deletion lands inside one fragment and
#: leaves a tombstone instead of dropping the fragment whole.
_DELETED_EVERY = 10


def _stamp(index: int) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=f"c{index:04d}",
        profile_id=_PROFILE,
        text=f"body of chunk {index}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s1", source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=1.0,
    )


def _dense(index: int) -> list[float]:
    vector = [0.0] * _DIM
    vector[index % _DIM] = 1.0
    return vector


class _Clock:
    """A clock the test advances, so the read path's re-check interval expires."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _open(root: Path, clock: _Clock | None = None) -> tuple[LanceDbEmbeddedStore, ScoreStore]:
    store = LanceDbEmbeddedStore(uri=root / "chunks.lance", dimensions=_DIM, clock=clock)
    scores = ScoreStore(root / "scores.db")
    store.attach_scores(scores)
    return store, scores


def _fragment(root: Path, clock: _Clock | None = None) -> tuple[LanceDbEmbeddedStore, ScoreStore]:
    """A home shaped like ingest leaves it: many fragments and tombstones."""
    store, scores = _open(root, clock)
    stamps = [_stamp(index) for index in range(_ROWS)]
    for batch in range(_BATCHES):
        members = stamps[batch * _PER_BATCH : (batch + 1) * _PER_BATCH]
        store.upsert_chunks([(chunk, _dense(int(chunk.chunk_id[1:])), None) for chunk in members])
    score_support.seed_scores(scores, stamps)
    for index in range(0, _ROWS, _DELETED_EVERY):
        store.delete_chunk(f"c{index:04d}")
    store.select_recall_path("split")
    return store, scores


def _live_rows() -> int:
    return _ROWS - len(range(0, _ROWS, _DELETED_EVERY))


def _search(store: LanceDbEmbeddedStore, *, top_k: int = 20) -> list[tuple[str, float, str]]:
    hits = store.search(_QUERY, None, ChunkFilter(profile_id=_PROFILE), top_k)
    return [(hit.chunk.chunk_id, hit.similarity, hit.chunk.text) for hit in hits]


def _ids(store: LanceDbEmbeddedStore) -> list[str]:
    return sorted(chunk.chunk_id for chunk in store.snapshot_read(ChunkFilter(profile_id=_PROFILE)))


def _search_p50_ms(store: LanceDbEmbeddedStore, samples: int = 9) -> float:
    timings = []
    for _ in range(samples):
        started = time.perf_counter()
        _search(store)
        timings.append((time.perf_counter() - started) * 1000.0)
    return statistics.median(timings)


# ---------------------------------------------------------------- the compaction


def test_a_fragmented_dataset_compacts_into_one_fragment(tmp_path: Path) -> None:
    """The whole point: many small fragments and their tombstones become a few."""
    store, scores = _fragment(tmp_path)
    try:
        before = store.refresh_maintenance_state()
        assert before.live_fragments == _BATCHES
        assert before.live_deleted_rows == len(range(0, _ROWS, _DELETED_EVERY))
        assert before.live_bytes is not None and before.live_bytes > 0
        assert before.retained_versions is not None and before.retained_versions >= _BATCHES

        result = store.maintain()

        assert result.status.value == "done"
        assert result.state.fragments_before == _BATCHES
        assert result.state.fragments_after is not None and result.state.fragments_after <= 2
        assert result.state.live_deleted_rows == 0
        assert result.state.live_bytes is not None
        assert result.before is not None and result.before.live_bytes is not None
        assert result.state.live_bytes < result.before.live_bytes
        assert result.state.last_compact_s is not None and result.state.last_compact_s > 0.0
        assert result.state.last_compact_at is not None
        assert result.state.blocked_reason is None
        assert store.row_count == _live_rows()
    finally:
        scores.close()


def test_the_compaction_makes_the_store_scan_cheaper(tmp_path: Path) -> None:
    """Fragments are pure overhead: the same rows rank faster once they are merged."""
    store, scores = _fragment(tmp_path)
    try:
        before_ms = _search_p50_ms(store)

        store.maintain()
        after_ms = _search_p50_ms(store)

        assert before_ms > 0.0
        assert after_ms < before_ms, f"no gain: {before_ms:.2f} ms -> {after_ms:.2f} ms"
        assert _search(store)  # the compacted dataset still serves
    finally:
        scores.close()


def test_a_compaction_keeps_every_id_and_the_top_twenty(tmp_path: Path) -> None:
    """Neutrality: the same rows answer the same query in the same order."""
    store, scores = _fragment(tmp_path)
    try:
        before_ids = _ids(store)
        before_top = _search(store)
        before_rows = {
            chunk.chunk_id: chunk.text for chunk in store.snapshot_read(ChunkFilter(profile_id=_PROFILE))
        }

        store.maintain()

        assert _ids(store) == before_ids
        assert _search(store) == before_top
        after_rows = {
            chunk.chunk_id: chunk.text for chunk in store.snapshot_read(ChunkFilter(profile_id=_PROFILE))
        }
        assert after_rows == before_rows
    finally:
        scores.close()


def test_the_face_is_current_for_the_compaction_so_no_read_rebuilds_it(tmp_path: Path) -> None:
    """The commit the compaction produces is adopted inside the write lock.

    Without it the next read finds a version the face was not built from and
    rebuilds the whole thing — the cost this slice exists to avoid.
    """
    clock = _Clock()
    store, scores = _fragment(tmp_path, clock)
    try:
        _search(store)
        rebuilds = store.face_rebuilds
        version_before = store._table.version  # noqa: SLF001 - the version the read saw

        clock.now += 10.0  # the read path's re-check interval has expired
        store.maintain()
        assert store._table.version > version_before, "the compaction must commit a new version"

        _search(store)

        assert store.face_rebuilds == rebuilds
    finally:
        scores.close()


def test_a_busy_store_reports_busy_and_compacts_nothing(tmp_path: Path) -> None:
    """The attended caller may wait; a bounded caller must return without it."""
    store, scores = _fragment(tmp_path)
    try:
        before = store.refresh_maintenance_state()

        def hold() -> None:
            with store._write_lock:  # noqa: SLF001 - the lock the writer takes
                time.sleep(0.5)

        holder = threading.Thread(target=hold)
        holder.start()
        time.sleep(0.1)
        try:
            result = store.maintain(lock_timeout_s=0.05)
        finally:
            holder.join()

        assert result.status.value == "busy"
        assert result.state.blocked_reason == "busy"
        assert result.state.live_fragments == before.live_fragments
        assert result.state.fragments_after is None
        assert store.row_count == _live_rows()

        # A plain measurement is not an attempt, so it leaves the reason alone.
        assert store.refresh_maintenance_state().blocked_reason == "busy"
    finally:
        scores.close()


def test_an_engine_without_compaction_reports_that_instead_of_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, scores = _fragment(tmp_path)
    try:

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise NotImplementedError("this engine has no compaction")

        monkeypatch.setattr(type(store._table), "optimize", refuse)  # noqa: SLF001 - fixture surgery
        result = store.maintain()

        assert result.status.value == "unsupported"
        assert result.state.blocked_reason == "not_supported"
        assert result.state.fragments_after is None
    finally:
        scores.close()


def test_a_rewrite_preempted_by_another_writer_is_retried_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second process can commit between this store opening and its rewrite.

    The engine labels that preemption retryable, so the one call that compacts
    adopts the version that won and rewrites again instead of reporting a
    failure the operator cannot tell apart from a real one.
    """
    store, scores = _fragment(tmp_path)
    try:
        attempts: list[str] = []
        real = type(store._table).optimize  # noqa: SLF001 - fixture surgery

        def preempted(table: Any, **kwargs: Any) -> None:
            attempts.append("optimize")
            if len(attempts) == 1:
                raise RuntimeError(
                    "lance error: Retryable commit conflict for version 43: This Rewrite"
                    " transaction was preempted by concurrent transaction Rewrite at version 43."
                    " Please retry."
                )
            real(table, **kwargs)

        monkeypatch.setattr(type(store._table), "optimize", preempted)  # noqa: SLF001
        result = store.maintain()

        assert attempts == ["optimize", "optimize"]
        assert result.status.value == "done"
        assert result.state.fragments_after is not None and result.state.fragments_after <= 2
    finally:
        scores.close()


def test_an_adopted_foreign_commit_leaves_the_face_to_re_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version that won was not written here, so the face is not its own.

    Claiming the face current for it would serve a read past rows another writer
    added until the next re-check; the adoption has to leave that check pending.
    """
    store, scores = _fragment(tmp_path)
    try:
        attempts: list[str] = []
        real = type(store._table).optimize  # noqa: SLF001 - fixture surgery

        def preempted(table: Any, **kwargs: Any) -> None:
            attempts.append("optimize")
            if len(attempts) == 1:
                raise RuntimeError("Retryable commit conflict for version 41: Please retry.")
            real(table, **kwargs)

        monkeypatch.setattr(type(store._table), "optimize", preempted)  # noqa: SLF001
        rebuilds = store.face_rebuilds
        store.maintain()

        _search(store)

        assert store.face_rebuilds == rebuilds + 1
    finally:
        scores.close()


def test_a_rewrite_that_fails_for_another_reason_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, scores = _fragment(tmp_path)
    try:
        attempts: list[str] = []

        def failed(*args: Any, **kwargs: Any) -> None:
            attempts.append("optimize")
            raise RuntimeError("not a commit conflict: the device has no space left")

        monkeypatch.setattr(type(store._table), "optimize", failed)  # noqa: SLF001 - fixture surgery
        with pytest.raises(RuntimeError, match="no space left"):
            store.maintain()

        assert attempts == ["optimize"]
    finally:
        scores.close()


# ----------------------------------------------------------------- the cache


def test_the_state_is_cached_beside_the_dataset_marker(tmp_path: Path) -> None:
    """One atomic JSON next to the dataset, holding exactly the reported fields."""
    store, scores = _fragment(tmp_path)
    try:
        assert store.maintenance_state().updated_at is None, "nothing has measured it yet"

        state = store.refresh_maintenance_state()
        path = maintenance_path(store.uri)

        assert path.name == MAINTENANCE_STATE_NAME
        assert path.parent == Path(store.uri)
        assert (path.parent / STORAGE_MARKER_NAME).exists()
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload == state.as_dict()
        assert set(payload) == {
            "live_fragments",
            "retained_versions",
            "live_bytes",
            "live_deleted_rows",
            "last_compact_at",
            "last_compact_s",
            "fragments_before",
            "fragments_after",
            "blocked_reason",
            "updated_at",
        }
        assert store.maintenance_state() == state
    finally:
        scores.close()


def test_a_compaction_records_the_version_depth_it_started_from(tmp_path: Path) -> None:
    """Versions are retained: the compaction rewrites rows, never history."""
    store, scores = _fragment(tmp_path)
    try:
        before = store.refresh_maintenance_state()

        result = store.maintain()

        assert before.retained_versions is not None
        assert result.state.retained_versions is not None
        assert result.state.retained_versions > before.retained_versions
    finally:
        scores.close()


# ------------------------------------------------------------- the health block


def _write_config(home: Path) -> Path:
    """A bootable embedded config whose every store lands in the caller's home."""
    home.mkdir(parents=True, exist_ok=True)
    config = home / "config.toml"
    config.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(home / "chunks.lance").as_posix()}"\ndimensions = {_DIM}\n'
        f'[storage.graph]\npath = "{(home / "cortex.db").as_posix()}"\n'
        f'[storage.graph.instances.isolated]\npath = "{(home / "isolated.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(home / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n'
        '[dream.llm.dream]\ndriver = "stub"\nmodel = "stub"\n',
        encoding="utf-8",
    )
    return config


def _p50_ms(client: Any, path: str, samples: int = 25) -> float:
    timings = []
    for _ in range(samples):
        started = time.perf_counter()
        response = client.get(path)
        timings.append((time.perf_counter() - started) * 1000.0)
        assert response.status_code == 200, response.text
    return statistics.median(timings)


def test_healthz_serves_the_cached_state_and_never_measures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The block is a cache read: a request that measured the dataset would cost
    the handler a fragment scan, which is the cost this state exists to avoid."""
    _write_config(tmp_path)
    store, scores = _fragment(tmp_path)
    store.maintain()
    cached = store.maintenance_state()
    scores.close()

    def never_measure(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the health endpoint measured the dataset")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_measure", never_measure)

    with auth_support.boot(tmp_path) as client:
        body = client.get("/healthz").json()

    assert body["maintenance"] == cached.as_dict()
    assert body["maintenance"]["live_deleted_rows"] == 0
    assert body["maintenance"]["fragments_after"] is not None


def test_the_health_block_adds_no_measurable_cost_on_a_fragmented_home(tmp_path: Path) -> None:
    """The block rides the existing health surface instead of adding a scan."""
    _write_config(tmp_path)
    store, scores = _fragment(tmp_path)
    store.maintain()
    scores.close()

    with auth_support.boot(tmp_path) as client:
        for _ in range(3):
            client.get("/healthz")
            client.get("/health")
        baseline_ms = _p50_ms(client, "/health")
        with_block_ms = _p50_ms(client, "/healthz")

    assert with_block_ms - baseline_ms <= 5.0, (
        f"the maintenance block added {with_block_ms - baseline_ms:.2f} ms"
        f" ({baseline_ms:.2f} -> {with_block_ms:.2f} ms)"
    )


# ------------------------------------------------------------------ the verbs


class _AnsweringDaemon:
    """A daemon that answers the liveness probe."""

    profile_id = "default"

    def get(self, path: str) -> dict[str, Any]:
        return {"status": "ok"}


class _SilentDaemon:
    """A daemon that is not there."""

    profile_id = "default"

    def get(self, path: str) -> dict[str, Any]:
        raise ConnectionError("nothing is listening")


def _cli_home(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated config home with the memory service off."""
    _write_config(root)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_DIR", root)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_PATH", root / "config.toml")
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    from mnemoseed_local.daemon_state import set_disabled

    set_disabled()
    return root / "chunks.lance"


def _fragment_count(uri: Path) -> int:
    probe = LanceDbEmbeddedStore(uri=uri, dimensions=_DIM)
    stats: Any = probe._table.stats()  # noqa: SLF001 - the engine's own shape report
    return int(stats["fragment_stats"]["num_fragments"])


def test_the_compact_verb_refuses_while_the_daemon_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A rewrite under a live daemon would race its writer; the refusal is the gate."""
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()
    before = _fragment_count(uri)
    monkeypatch.setattr("mnemoseed_local.rest_client.resolve_client", lambda args: _AnsweringDaemon())

    assert main(["maintain", "--compact"]) == 1

    captured = capsys.readouterr()
    assert "running" in captured.err.lower()
    assert "off" in captured.err.lower()
    assert _fragment_count(uri) == before
    assert not maintenance_path(uri).exists(), "a refused run must not report a compaction"


def test_the_compact_verb_runs_offline_and_prints_the_shape_it_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()
    monkeypatch.setattr("mnemoseed_local.rest_client.resolve_client", lambda args: _SilentDaemon())

    assert main(["maintain", "--compact"]) == 0

    out = capsys.readouterr().out
    assert "fragments" in out and "->" in out
    assert "live bytes" in out
    assert "tombstones" in out
    assert "wall time" in out
    assert _fragment_count(uri) <= 2
    payload = json.loads(maintenance_path(uri).read_text(encoding="utf-8"))
    assert payload["fragments_before"] == _BATCHES
    assert payload["live_deleted_rows"] == 0


def test_the_status_verb_reports_without_a_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A measurement is a read: the operator needs no service, and no patch."""
    from mnemoseed_local.cli import main

    uri = _cli_home(tmp_path, monkeypatch)
    store, scores = _fragment(tmp_path)
    scores.close()

    assert main(["maintain", "--status"]) == 0

    out = capsys.readouterr().out
    assert "maintenance state:" in out
    assert "chunks.lance" in out
    assert "fragments" in out and str(_BATCHES) in out
    assert "versions" in out
    assert "tombstones" in out
    payload = json.loads(maintenance_path(uri).read_text(encoding="utf-8"))
    assert payload["live_fragments"] == _BATCHES
    assert payload["live_deleted_rows"] == len(range(0, _ROWS, _DELETED_EVERY))
    assert payload["last_compact_at"] is None

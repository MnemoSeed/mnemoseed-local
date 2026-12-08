"""Prune: the compaction that also reclaims the history it retains.

A compaction rewrites the fragments and keeps every version, so on its own it
never lowers the depth a home accumulates. The prune is the same rewrite with
the engine's retention cleanup: the latest version and every live row stay, the
history behind them is reclaimed, and the automatic cycle can run again. What
these tests hold is that the reclaim is real and neutral, that a reader pinned
to a version the prune removes is re-pinned instead of answered with an empty
page, that a pin nobody can recover is a typed failure at the HTTP boundary,
and that the attended verb inherits the stricter gate.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import auth_support
import maintenance_support as fixture
import pytest
from fastapi import FastAPI
from score_support import seed_score

from mnemoseed_local.schema.graph import GraphNode, NodeType
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.maintenance import maintenance_path
from mnemoseed_local.storage.ports import SNAPSHOT_UNAVAILABLE, ChunkFilter, SnapshotPinLost, TurnRange


class _Clock:
    """A clock the test advances, so the read path's re-check interval expires."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# ------------------------------------------------------------------ the reclaim


def test_a_prune_reclaims_the_history_a_compaction_keeps(tmp_path: Path) -> None:
    """One call: the fragments merge and the versions behind them are reclaimed."""
    clock = _Clock()
    store, scores = fixture.fragment(tmp_path, clock)
    try:
        before = store.refresh_maintenance_state()
        before_ids = fixture.ids(store)
        before_top = fixture.search(store)
        before_rows = fixture.rows(store)
        rebuilds = store.face_rebuilds
        assert before.retained_versions is not None

        result = store.maintain(prune=True)

        assert result.status.value == "done"
        assert result.state.fragments_after is not None and result.state.fragments_after <= 2
        assert result.state.live_deleted_rows == 0
        assert result.state.versions_before == before.retained_versions
        assert result.state.versions_after is not None and result.state.versions_after <= 2
        assert result.state.versions_after < result.state.versions_before
        assert result.state.reclaimed_versions == (result.state.versions_before - result.state.versions_after)
        assert result.state.pruned_at is not None
        assert result.state.blocked_reason is None
        assert store.row_count == fixture.live_rows()

        clock.now += 10.0
        assert fixture.ids(store) == before_ids, "the rows a reader can see do not move"
        assert fixture.search(store) == before_top, "the ranking does not move"
        assert fixture.rows(store) == before_rows
        assert store.face_rebuilds == rebuilds, "the prune adopted its own commit"
    finally:
        scores.close()


def test_a_compact_without_a_prune_keeps_the_history(tmp_path: Path) -> None:
    """The default call stays non-destructive: nothing is reclaimed, nothing is cut."""
    store, scores = fixture.fragment(tmp_path)
    try:
        before = store.refresh_maintenance_state()

        result = store.maintain()

        assert result.status.value == "done"
        assert result.state.versions_before is None
        assert result.state.versions_after is None
        assert result.state.reclaimed_versions is None
        assert result.state.pruned_at is None
        assert before.retained_versions is not None
        assert result.state.retained_versions is not None
        assert result.state.retained_versions > before.retained_versions
    finally:
        scores.close()


def test_a_prune_on_a_busy_store_reports_busy_and_reclaims_nothing(tmp_path: Path) -> None:
    """The destructive call still never waits for the writer holding the store."""
    store, scores = fixture.fragment(tmp_path)
    try:
        before = store.refresh_maintenance_state()

        def hold() -> None:
            with store._write_lock:  # noqa: SLF001 - the lock the writer takes
                time.sleep(0.4)

        holder = threading.Thread(target=hold)
        holder.start()
        time.sleep(0.1)
        try:
            result = store.maintain(prune=True, lock_timeout_s=0)
        finally:
            holder.join()

        assert result.status.value == "busy"
        assert result.state.blocked_reason == "busy"
        assert result.state.versions_after is None
        assert result.state.reclaimed_versions is None
        assert store.row_count == fixture.live_rows()
        assert store.refresh_maintenance_state().retained_versions == before.retained_versions
    finally:
        scores.close()


def test_a_prune_whose_snapshot_is_held_still_reports_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `/healthz` poll opening the snapshot must not fail the cycle's tick."""
    from mnemoseed_local.util import atomic_file

    store, scores = fixture.fragment(tmp_path)
    try:

        def never(temporary: str, path: Path) -> None:
            raise PermissionError("the target is held open")

        monkeypatch.setattr(atomic_file, "_replace_once", never)

        def hold() -> None:
            with store._write_lock:  # noqa: SLF001 - the lock the writer takes
                time.sleep(0.4)

        holder = threading.Thread(target=hold)
        holder.start()
        time.sleep(0.1)
        try:
            result = store.maintain(prune=True, lock_timeout_s=0)
        finally:
            holder.join()

        assert result.status.value == "busy"
        assert result.cached is False
        assert not maintenance_path(store.uri).exists()
        assert store.row_count == fixture.live_rows()
    finally:
        scores.close()


def test_the_prune_lands_in_the_status_and_the_health_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both surfaces report what the prune reclaimed, and both are cache reads."""
    from _ports import LOOPBACK_HOST, unused_loopback_port

    from mnemoseed_local.cli import main

    baseurl = f"http://{LOOPBACK_HOST}:{unused_loopback_port()}"
    uri = fixture.cli_home(tmp_path, monkeypatch, baseurl=baseurl)
    store, scores = fixture.fragment(tmp_path)
    scores.close()

    assert main(["maintain", "--prune"]) == 0
    capsys.readouterr()
    state = store.maintenance_state()
    assert state.reclaimed_versions is not None and state.reclaimed_versions > 0

    assert main(["maintain", "--status"]) == 0
    out = capsys.readouterr().out
    assert "last prune:" in out
    reclaim = f"{state.versions_before:,} -> {state.versions_after:,}, {state.reclaimed_versions:,} reclaimed"
    assert reclaim in out

    fixture.write_config(tmp_path, baseurl=baseurl)
    with auth_support.boot(tmp_path) as client:
        block = client.get("/healthz").json()["maintenance"]

    assert block["versions_before"] == state.versions_before
    assert block["versions_after"] == state.versions_after
    assert block["reclaimed_versions"] == state.reclaimed_versions
    assert block["pruned_at"] == state.pruned_at
    payload = json.loads(maintenance_path(uri).read_text(encoding="utf-8"))
    assert payload["reclaimed_versions"] == state.reclaimed_versions


# ---------------------------------------------------------------- the reader pin


def test_a_read_pinned_to_a_pruned_version_re_pins_and_keeps_the_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cycle lands between the pin and the open: one re-pin, the same rows.

    The pin is the version the read took before the rewrite; the rewrite removes
    it. Answering with an empty page would read as "this profile holds nothing",
    which is the one thing a lost pin must never look like.
    """
    store, scores = fixture.fragment(tmp_path)
    try:
        expected_rows = fixture.rows(store)
        expected_ids = fixture.ids(store)
        pinned = store._table.version  # noqa: SLF001 - the version a read pins
        real_open = store._db.open_table  # noqa: SLF001 - the engine's own open
        opened: list[int | None] = []

        def racing_open(name: str, version: int | None = None) -> Any:
            opened.append(version)
            if len(opened) == 1:
                store.maintain(prune=True)
            return real_open(name, version=version)

        monkeypatch.setattr(store._db, "open_table", racing_open)  # noqa: SLF001

        read = store.snapshot_read(ChunkFilter(profile_id=fixture.PROFILE))

        assert opened[0] == pinned, "the read started from the version the prune removed"
        assert len(opened) == 2, "one re-pin, no retry loop"
        assert opened[1] != pinned
        assert read, "a lost pin never reads as an empty page"
        assert sorted(chunk.chunk_id for chunk in read) == expected_ids
        assert {chunk.chunk_id: chunk.text for chunk in read} == expected_rows
    finally:
        scores.close()


def test_a_read_whose_pinned_files_went_missing_re_pins_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file the pinned version owned can vanish under an open that succeeded."""
    store, scores = fixture.fragment(tmp_path)
    try:
        expected_ids = fixture.ids(store)
        real_open = store._db.open_table  # noqa: SLF001 - the engine's own open
        attempts: list[int | None] = []

        def missing_once(name: str, version: int | None = None) -> Any:
            attempts.append(version)
            if len(attempts) == 1:
                raise FileNotFoundError(f"the files behind version {version} are gone")
            return real_open(name, version=version)

        monkeypatch.setattr(store._db, "open_table", missing_once)  # noqa: SLF001

        read = store.snapshot_read(ChunkFilter(profile_id=fixture.PROFILE))

        assert len(attempts) == 2
        assert sorted(chunk.chunk_id for chunk in read) == expected_ids
    finally:
        scores.close()


def test_a_read_that_cannot_re_pin_reports_the_loss(tmp_path: Path) -> None:
    """A handle that cannot see past the pruned version says so, never ``[]``."""
    store, scores = fixture.fragment(tmp_path)
    reader = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=fixture.DIM)
    try:
        pinned = reader._table.version  # noqa: SLF001 - the version the reader pins
        store.maintain(prune=True)

        with pytest.raises(SnapshotPinLost) as caught:
            reader.snapshot_read(ChunkFilter(profile_id=fixture.PROFILE))

        assert SNAPSHOT_UNAVAILABLE in str(caught.value)
        assert str(pinned) in str(caught.value)
    finally:
        scores.close()


def test_the_recall_route_answers_503_when_the_pin_cannot_be_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recall whose snapshot read loses its pin answers 503, never an empty page."""
    fixture.write_config(tmp_path)
    profile = "default"
    with auth_support.boot(tmp_path) as client:
        stores = client.app.state.stores
        _seed_recall_stack(stores, profile)
        driver = stores.maintenance_driver
        assert driver is not None
        real_open = driver._db.open_table  # noqa: SLF001 - the engine's own open
        opened: list[int | None] = []

        def pinned_gone(name: str, version: int | None = None) -> Any:
            opened.append(version)
            if version is None:
                return real_open(name, version=version)
            raise ValueError(f"Version {version} no longer exists. Was it cleaned up?")

        monkeypatch.setattr(driver._db, "open_table", pinned_gone)  # noqa: SLF001

        response = client.post(
            "/memory/recall", json={"profile_id": profile, "query": "LanceDb loader", "top_k": 5}
        )

    pinned = [version for version in opened if version is not None]
    assert len(pinned) == 2, "the read pinned once and re-pinned once"
    assert pinned[0] == pinned[1], "the re-pin read the version the handle still holds"
    assert response.status_code == 503, response.text
    body = response.json()
    assert SNAPSHOT_UNAVAILABLE in body["detail"]
    assert "memory" not in body, "a lost pin is not a memory payload"
    assert body != [], "a lost pin is never an empty page"


def _seed_recall_stack(stores: Any, profile: str) -> None:
    """A profile whose recall reaches the freshness probe: a watermark and a fact."""
    stores.meta.advance_watermark(profile, TurnRange(start=0, end=5))
    stores.graph.upsert_node(
        GraphNode(
            node_id="g_main",
            profile_id=profile,
            node_type=NodeType.PREFERENCE,
            entities=["LanceDb"],
            props={
                "domain": "coding",
                "statement": "prefers the LanceDb loader for the local store",
                "valence": 0.5,
                "prior_width": 0.3,
                "trait_anchor": "a",
                "evidence_chain": [],
            },
            provenance=Provenance(asserted_by="test-model", source="x", session_id=None),
            valid_from=100.0,
        )
    )
    stamp = ChunkStamp(
        chunk_id="c-fresh",
        profile_id=profile,
        text="recently switched to the LanceDb loader",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        cues=Cues(entities=["LanceDb"]),
        provenance=Provenance(asserted_by="capture", session_id="s1", source="capture.session"),
        turn_start=9,
        turn_end=10,
        ingested_at=50.0,
    )
    embedding = stores.embed.embed(stamp.text)
    stores.vector.upsert_chunk(stamp, embedding.dense, embedding.sparse)
    seed_score(stores.scores, stamp)


# --------------------------------------------------------------- the attended verb


def _home_with_a_fragmented_dataset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, int]:
    """The isolated home, the dataset inside it, and the fragment count it holds."""
    from _ports import LOOPBACK_HOST, unused_loopback_port

    uri = fixture.cli_home(tmp_path, monkeypatch, baseurl=f"http://{LOOPBACK_HOST}:{unused_loopback_port()}")
    store, scores = fixture.fragment(tmp_path)
    scores.close()
    return uri, fixture.fragment_count(uri)


def _assert_untouched(uri: Path, before: int, depth: int) -> None:
    """A refused run rewrites nothing, reclaims nothing, records nothing."""
    assert fixture.fragment_count(uri) == before
    assert not maintenance_path(uri).exists(), "a refused run records nothing"
    probe = LanceDbEmbeddedStore(uri=uri, dimensions=fixture.DIM)
    assert probe.measure_maintenance(shape_only=True).retained_versions == depth


def test_the_prune_verb_refuses_while_the_daemon_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class _Answering:
        profile_id = "default"

        def get(self, path: str) -> dict[str, Any]:
            return {"status": "ok"}

    from mnemoseed_local.cli import main

    uri, before = _home_with_a_fragmented_dataset(tmp_path, monkeypatch)
    depth = LanceDbEmbeddedStore(uri=uri, dimensions=fixture.DIM).measure_maintenance()
    assert depth.retained_versions is not None and depth.retained_versions > 2
    monkeypatch.setattr("mnemoseed_local.rest_client.resolve_client", lambda args: _Answering())

    assert main(["maintain", "--prune"]) == 1

    err = capsys.readouterr().err.lower()
    assert "running" in err and "off" in err
    _assert_untouched(uri, before, depth.retained_versions)


def test_the_prune_verb_refuses_a_live_record_with_no_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A recorded process that will not verify is not proof that nothing serves."""
    from _ports import LOOPBACK_HOST, unused_loopback_port

    from mnemoseed_local.cli import main

    uri, before = _home_with_a_fragmented_dataset(tmp_path, monkeypatch)
    depth = LanceDbEmbeddedStore(uri=uri, dimensions=fixture.DIM).measure_maintenance()
    assert depth.retained_versions is not None
    fixture.record_endpoint("recorded-instance", f"http://{LOOPBACK_HOST}:{unused_loopback_port()}")

    assert main(["maintain", "--prune"]) == 1

    assert "could not be read" in capsys.readouterr().err.lower()
    _assert_untouched(uri, before, depth.retained_versions)


def test_the_prune_verb_refuses_an_instance_that_answers_as_somebody_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from _ports import unused_loopback_port

    from mnemoseed_local.cli import main

    uri, before = _home_with_a_fragmented_dataset(tmp_path, monkeypatch)
    depth = LanceDbEmbeddedStore(uri=uri, dimensions=fixture.DIM).measure_maintenance()
    assert depth.retained_versions is not None
    app = FastAPI()

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "instance_id": "somebody-else"}

    with auth_support.live_server(app, unused_loopback_port()) as base_url:
        fixture.record_endpoint("recorded-instance", base_url)
        assert main(["maintain", "--prune"]) == 1

    assert "could not be read" in capsys.readouterr().err.lower()
    _assert_untouched(uri, before, depth.retained_versions)


def test_the_prune_verb_refuses_an_unparseable_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record this machine cannot read is unknown, not absent: refuse."""
    from mnemoseed_local.cli import main

    uri, before = _home_with_a_fragmented_dataset(tmp_path, monkeypatch)
    depth = LanceDbEmbeddedStore(uri=uri, dimensions=fixture.DIM).measure_maintenance()
    assert depth.retained_versions is not None
    (tmp_path / "endpoint.json").write_text("{ not a record", encoding="utf-8")

    assert main(["maintain", "--prune"]) == 1

    err = capsys.readouterr().err.lower()
    assert "could not be read" in err
    _assert_untouched(uri, before, depth.retained_versions)


def test_the_prune_verb_estimates_before_it_runs_and_reports_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The destructive verb shows what it would reclaim before it reclaims it."""
    from mnemoseed_local.cli import main

    uri, before_fragments = _home_with_a_fragmented_dataset(tmp_path, monkeypatch)
    depth = LanceDbEmbeddedStore(uri=uri, dimensions=fixture.DIM).measure_maintenance()
    assert depth.retained_versions is not None

    assert main(["maintain", "--prune"]) == 0

    out = capsys.readouterr().out
    estimate = out.find("reclaimable")
    reclaimed = out.find("reclaimed")
    assert "prune:" in out
    assert estimate > 0, "the estimate is printed before the rewrite"
    assert f"{depth.retained_versions:,} retained" in out
    assert f"{depth.retained_versions - 1:,} reclaimable" in out
    assert reclaimed > estimate, "the result is printed after the run"
    assert fixture.fragment_count(uri) <= 2

    payload = json.loads(maintenance_path(uri).read_text(encoding="utf-8"))
    assert payload["fragments_before"] == before_fragments
    assert payload["versions_before"] == depth.retained_versions
    assert payload["versions_after"] is not None and payload["versions_after"] <= 2
    assert payload["reclaimed_versions"] == payload["versions_before"] - payload["versions_after"]
    assert payload["pruned_at"] is not None
    assert payload["live_deleted_rows"] == 0


def test_the_prune_verb_keeps_a_completed_prune_when_the_snapshot_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reclaim is done: a diagnostic file must not report it as a failure."""
    from mnemoseed_local.cli import main
    from mnemoseed_local.util import atomic_file

    uri, _before = _home_with_a_fragmented_dataset(tmp_path, monkeypatch)

    def never(temporary: str, path: Path) -> None:
        raise PermissionError("the target is held open")

    monkeypatch.setattr(atomic_file, "_replace_once", never)

    assert main(["maintain", "--prune"]) == 0

    assert fixture.fragment_count(uri) <= 2, "the dataset was pruned"
    assert "snapshot" in capsys.readouterr().err.lower()


# ------------------------------------------------------------- the terminal record


def test_an_unparseable_record_is_unknown_not_absent(tmp_path: Path) -> None:
    """Only a home with no record at all answers "no daemon lives here"."""
    from mnemoseed_local import endpoint

    record = tmp_path / "endpoint.json"
    with pytest.raises(endpoint.NoLiveEndpointError):
        endpoint.resolve("http://127.0.0.1:1", path=record)

    record.write_text("{ not a record", encoding="utf-8")
    with pytest.raises(endpoint.StaleEndpointError) as caught:
        endpoint.resolve("http://127.0.0.1:1", path=record)

    assert not isinstance(caught.value, endpoint.NoLiveEndpointError)
    assert endpoint.read_endpoint(path=record) is None, "a lenient read is still no record"


def test_the_endpoint_record_is_cleared_only_after_the_stores_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is the verb's only witness to a running daemon.

    Clearing it before the stores close hands the attended verb a home that
    looks shut down while its writer is still open, so the record outlives the
    stores: it goes last in teardown.
    """
    from mnemoseed_local.storage.factory import Stores

    fixture.write_config(tmp_path)
    record = tmp_path / "endpoint.json"
    open_at_close: list[bool] = []
    real_close = Stores.close

    async def closing(self: Any) -> None:
        open_at_close.append(record.exists())
        await real_close(self)

    monkeypatch.setattr(Stores, "close", closing)

    with auth_support.boot(tmp_path) as client:
        assert client.get("/healthz").status_code == 200
        assert record.exists()

    assert open_at_close == [True], "the record was cleared while the stores were still open"
    assert not record.exists(), "a finished teardown leaves no record behind"

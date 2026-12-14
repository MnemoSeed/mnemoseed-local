"""The ``/healthz`` index block: the band and the dataset identity, for free.

The route is in the unauthenticated open set and must never become a load
source: every field here is a cached read, so N requests cost what one does and
none of them can build a face. Each value reports ``None`` when it cannot be
computed at this instant, and nothing in the block is an identity value or a
dataset location.

``change_seq_lag`` is not an SLO: the in-process weight copy advances on reads
only, so an idle daemon carries a non-zero lag by construction and the route
must keep answering 200 with it.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import auth_support
import maintenance_support as fixture
import pytest
from fastapi.testclient import TestClient

from mnemoseed_local.config import DEFAULT_INSTANCE
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.schema.turn import HostId
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.factory import Stores
from mnemoseed_local.storage.ports import ChunkFilter, ValidationReport
from mnemoseed_local.storage.score_store import REBUILD_INTERVAL_S, ScoreStore, ScoreUpdate
from mnemoseed_local.storage.version_gate import read_marker

_PROFILE = "default"
_DIM = fixture.DIM
#: The platforms whose private-commit probe answers (``process_memory``).
_COMMIT_PROBE_PLATFORMS = frozenset({"win32", "linux"})
_INDEX_FIELDS = {
    "path",
    "identity",
    "band_rows",
    "band_slots",
    "band_bytes",
    "band_row_bytes",
    "band_build_us_per_row",
    "band_built_at",
    "band_commit_mib",
    "change_seq_lag",
}


def _home(tmp_path: Path) -> Path:
    """A bootable home with the decay sweep off.

    The sweep writes score rows on its own schedule, which would move the lag
    the tests below measure. Nothing here is about decay, so it stays quiet.
    """
    home = tmp_path / "home"
    fixture.write_config(home)
    with (home / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write("[decay]\nenabled = false\n")
    return home


def _drain(client: TestClient, session_id: str, ts: float, text: str) -> None:
    response = client.post(
        "/ingest",
        json={
            "host": HostId.CLAUDE_CODE.value,
            "event": "user_prompt",
            "session_id": session_id,
            "profile_id": _PROFILE,
            "ts": ts,
            "content": {"text": text},
        },
    )
    assert response.status_code == 202, response.text
    settled = client.post("/session/end", json={"session_id": session_id, "profile_id": _PROFILE})
    assert settled.status_code == 200, settled.text


def _index(client: TestClient) -> dict:
    health = client.get("/healthz")
    assert health.status_code == 200, health.text
    return health.json()["index"]


def _driver(client: TestClient) -> LanceDbEmbeddedStore:
    return client.app.state.stores.vector.inner  # type: ignore[attr-defined]


def _one_row(driver: LanceDbEmbeddedStore, chunk_id: str) -> None:
    """A chunk written by another handle on the same dataset."""
    stamp = ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s1", source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=1.0,
    )
    dense = [0.0] * _DIM
    dense[0] = 1.0
    driver.upsert_chunk(stamp, dense, None)


# ---------------------------------------------------------------------- the block


def test_the_index_block_reports_the_band_it_serves(tmp_path: Path) -> None:
    """Shape, one-shot build cost and the memory that build left, from the cache."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
    credential = auth_support.stored_credential(home)

    with auth_support.boot(home, credential=credential) as client:
        payload = client.get("/healthz").json()
        face = _driver(client).face
        assert face is not None
        block = payload["index"]

        assert set(block) == _INDEX_FIELDS
        assert block["path"] == payload["recall"]["path"] == "split"
        assert block["identity"] == "match"
        assert block["band_rows"] == len(face) == 1
        assert block["band_bytes"] == face.band_bytes > 0
        assert block["band_build_us_per_row"] > 0
        assert block["band_built_at"] > 0
        commit_mib = block["band_commit_mib"]
        if sys.platform in _COMMIT_PROBE_PLATFORMS:
            assert commit_mib is not None, "the private-commit probe answers on this platform"
            assert commit_mib > 0
        else:
            assert commit_mib is None, "this platform has no private-commit probe"
        assert block["change_seq_lag"] == 0, "the boot's own reads left the copy current"


def test_the_index_block_publishes_no_identity_value_and_no_dataset_path(tmp_path: Path) -> None:
    """The route is unauthenticated: the state is public, the value is not."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
    credential = auth_support.stored_credential(home)

    with auth_support.boot(home, credential=credential) as client:
        text = json.dumps(client.get("/healthz").json())

    marker = read_marker(home / "chunks.lance")
    assert marker is not None
    assert marker.dataset_id not in text
    assert "chunks.lance" not in text


def test_an_empty_band_reports_a_build_with_no_per_row_cost(tmp_path: Path) -> None:
    """A one-shot cost per row needs rows: the arithmetic reports nothing instead."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        block = _index(client)

        assert block["band_rows"] == 0
        assert block["band_bytes"] > 0, "the band reserves capacity even when empty"
        assert block["band_build_us_per_row"] is None
        assert block["band_built_at"] > 0


def test_the_per_row_figure_is_the_build_cost_divided_by_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-row, never the whole build: the two differ by exactly the row count.

    The build's own elapsed time is pinned, so the figure has one arithmetic
    reading: microseconds per row, not the microseconds the build took.
    """
    rows = 4
    elapsed_us = 250_000.0
    driver = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    for index in range(rows):
        _one_row(driver, f"c{index}")
    scores = ScoreStore(tmp_path / "scores.db")
    driver.attach_scores(scores)
    stores = Stores(instances={"vector": {DEFAULT_INSTANCE: driver}}, report=ValidationReport(ok=True))
    started = 1_000.0
    readings: list[float] = []

    def perf_counter() -> float:
        readings.append(started)
        return started if len(readings) == 1 else started + elapsed_us / 1_000_000.0

    try:
        monkeypatch.setattr("time.perf_counter", perf_counter)
        driver.select_recall_path("split")
        block = stores.index_state
    finally:
        scores.close()

    assert block["band_rows"] == rows
    assert block["band_build_us_per_row"] * block["band_rows"] == pytest.approx(elapsed_us)


def test_the_block_shows_the_slots_a_rewrite_leaves_behind(tmp_path: Path) -> None:
    """A same-id write costs a slot, and the block is where that shows.

    ``band_rows`` is the live count and does not move when a row replaces a row.
    ``band_slots`` is what a read walks, because the superseded slot stays in the
    matrix until a compaction reclaims it, and ``band_row_bytes`` is the row cost
    ``band_bytes`` does not price at all. Without the slot count the inflation a
    rewrite workload pays is invisible on the surface that measures the band.
    """
    rows = 4
    driver = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    for index in range(rows):
        _one_row(driver, f"c{index}")
    scores = ScoreStore(tmp_path / "scores.db")
    driver.attach_scores(scores)
    stores = Stores(instances={"vector": {DEFAULT_INSTANCE: driver}}, report=ValidationReport(ok=True))
    try:
        driver.select_recall_path("split")
        before = stores.index_state
        for _ in range(3):
            _one_row(driver, "c0")
        after = stores.index_state
    finally:
        scores.close()

    assert before["band_rows"] == after["band_rows"] == rows, "one live row per id, rewritten or not"
    assert before["band_slots"] == rows, "a build reserves one slot per row"
    assert after["band_slots"] == rows + 3, "each rewrite left a slot behind"
    assert after["band_row_bytes"] == before["band_row_bytes"] > 0, "the row cost follows the rows"


# --------------------------------------------------------------- it builds nothing


def test_healthz_never_rebuilds_the_face(tmp_path: Path) -> None:
    """The band may be stale; the route reports it stale rather than rebuilding it."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
    credential = auth_support.stored_credential(home)

    with auth_support.boot(home, credential=credential) as client:
        driver = _driver(client)
        assert driver.face is not None
        rebuilds = driver.face_rebuilds

        _one_row(LanceDbEmbeddedStore(uri=home / "chunks.lance", dimensions=_DIM), "c-foreign")

        for _ in range(5):
            block = _index(client)
        assert driver.face_rebuilds == rebuilds, "an observation surface is not a load source"
        assert block["band_rows"] == 1, "the block reports the band it holds, stale count and all"

        # A read is what pays for the rebuild the route refused to trigger.
        driver.search([1.0] + [0.0] * (_DIM - 1), None, ChunkFilter(profile_id=_PROFILE), 5)
        assert driver.face_rebuilds == rebuilds + 1
        assert _index(client)["band_rows"] == 2


def test_a_face_that_is_not_serving_reports_null_band_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that failed leaves no band to measure: the route still answers."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
    credential = auth_support.stored_credential(home)

    with auth_support.boot(home, credential=credential) as client:
        driver = _driver(client)
        assert driver.face is not None
        built_at = _index(client)["band_built_at"]
        rebuilds = driver.face_rebuilds

        monkeypatch.setattr(driver, "_face", None)
        monkeypatch.setattr(driver, "_face_retry_at", driver._clock() + 300.0)  # noqa: SLF001

        block = _index(client)
        assert block["band_rows"] is None
        assert block["band_bytes"] is None
        assert block["band_build_us_per_row"] is not None, "the last full build is still a fact"
        assert block["band_built_at"] == built_at
        assert driver.face_rebuilds == rebuilds, "a failed build is not retried by a report"


# --------------------------------------------------------------- the lag (R18)


def test_the_change_seq_lag_is_signed_and_clamped_by_nothing(tmp_path: Path) -> None:
    """Forward, current, and behind: the third state is the one worth seeing."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
        scores = client.app.state.stores.scores  # type: ignore[attr-defined]
        chunk_id = next(iter(scores.chunk_ids()))

        assert _index(client)["change_seq_lag"] is None, "no copy, no lag"

        scores.get_many([chunk_id])
        assert _index(client)["change_seq_lag"] == 0, "a copy built at the counter's value"

        writer = ScoreStore(home / "scores.db")
        try:
            writer.apply([ScoreUpdate(chunk_id=chunk_id, decay_weight=0.5, last_reinforced=1.0)])
        finally:
            writer.close()
        assert _index(client)["change_seq_lag"] >= 1, "an external write outruns the copy"

        time.sleep(REBUILD_INTERVAL_S)
        scores.get_many([chunk_id])
        assert _index(client)["change_seq_lag"] == 0, "one join pays the whole lag back"

        seq = scores.change_seq()
        with sqlite3.connect(home / "scores.db") as conn:
            conn.execute("UPDATE score_meta SET value = '0' WHERE key = 'change_seq'")

        lag = _index(client)["change_seq_lag"]
        assert lag == -seq < 0, "a store older than its copy is a negative lag, not a clamp"


def test_a_non_zero_lag_is_not_an_error_state(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """An idle daemon is behind by definition; that is not a fault to shout about."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
        scores = client.app.state.stores.scores  # type: ignore[attr-defined]
        chunk_id = next(iter(scores.chunk_ids()))
        scores.get_many([chunk_id])

        writer = ScoreStore(home / "scores.db")
        try:
            writer.apply([ScoreUpdate(chunk_id=chunk_id, decay_weight=0.5, last_reinforced=1.0)])
        finally:
            writer.close()

        with caplog.at_level("ERROR"):
            health = client.get("/healthz")

        assert health.status_code == 200
        assert health.json()["index"]["change_seq_lag"] >= 1
        assert [record for record in caplog.records if record.levelno >= 40] == []

"""Which data ``scores.db`` holds: the dataset's identity, compared on both sides.

The vector dataset has recorded an identity since it learned to be rebuilt
without its score columns; the score store never did, so a ``scores.db`` swapped
in from another home served its weights as if they belonged here and nothing
could tell. The store records the dataset's id now, and the pairing is written
only where it can be proven: at creation, at the migration's stamp, or at
startup when every vector row already has a score row. A mismatch is named once
per process and never healed in code — rewriting it would make the next start
report a pairing that was never established.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import auth_support
import maintenance_support as fixture
import pytest
from fastapi.testclient import TestClient
from score_support import make_legacy_dataset

from mnemoseed_local.schema.turn import HostId
from mnemoseed_local.storage.dataset_identity import (
    DATASET_IDENTITY_MATCH,
    DATASET_IDENTITY_REPLACED,
    DATASET_IDENTITY_UNKNOWN,
    identity_sentence,
    measured_identity,
)
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.score_store import ScoreStore
from mnemoseed_local.storage.version_gate import marker_path, read_marker

_PROFILE = "default"
_IDENTITY_LOGGER = "mnemoseed_local.storage.dataset_identity"
_CHUNK_LOGGER = "mnemoseed_local.storage.drivers.lancedb_embedded"


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    fixture.write_config(home)
    return home


def _drain(client: TestClient, session_id: str, ts: float, text: str) -> None:
    """One captured turn, through the real ingest lane and drain."""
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


def _identity(client: TestClient) -> str:
    health = client.get("/healthz")
    assert health.status_code == 200, health.text
    return health.json()["index"]["identity"]


def _meta_value(home: Path, key: str) -> str | None:
    with sqlite3.connect(home / "scores.db") as conn:
        row = conn.execute("SELECT value FROM score_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _forget_pairing(home: Path) -> None:
    """Drop the two pairing keys, leaving a score store older than this record."""
    with sqlite3.connect(home / "scores.db") as conn:
        conn.execute("DELETE FROM score_meta WHERE key IN ('dataset_id', 'dataset_id_paired_at')")


def _signals(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if "dataset identity:" in record.getMessage()]


def _identity_errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """ERROR records the identity path produced — ``unknown`` must contribute none.

    ``unknown`` is the state every upgrade reaches, so a fault line there would
    fire on a healthy legacy boot. The filter catches the message under any
    logger as well as any record a report made on its own logger.
    """
    return [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and (record.name == _IDENTITY_LOGGER or "dataset identity:" in record.getMessage())
    ]


# ------------------------------------------------------------------- the pairing


def test_a_fresh_home_pairs_its_score_store_with_its_dataset(tmp_path: Path) -> None:
    """A dataset created here records its id on the store the first boot opens."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        assert _identity(client) == DATASET_IDENTITY_MATCH
        stores = client.app.state.stores  # type: ignore[attr-defined]
        marker = read_marker(home / "chunks.lance")
        assert marker is not None
        assert stores.scores.dataset_id() == marker.dataset_id
        assert stores.scores.dataset_id_paired_at() is not None


def test_a_paired_home_keeps_its_pairing_across_a_restart(tmp_path: Path) -> None:
    """The second boot compares two ids it did not have to write."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-paired", 1_000.0, "the deploy window is 02:00 UTC")
        paired_at = _meta_value(home, "dataset_id_paired_at")
    credential = auth_support.stored_credential(home)

    with auth_support.boot(home, credential=credential) as client:
        assert _identity(client) == DATASET_IDENTITY_MATCH

    assert _meta_value(home, "dataset_id_paired_at") == paired_at, "a restart re-pairs nothing"


# ------------------------------------------------------------- the mismatch state


def test_a_score_store_from_another_dataset_is_named_once_and_still_serves(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A swapped store is not healed in code: the report survives the next start."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-kept", 1_000.0, "the deploy window is 02:00 UTC")
        assert _identity(client) == DATASET_IDENTITY_MATCH
    credential = auth_support.stored_credential(home)
    marker = read_marker(home / "chunks.lance")
    assert marker is not None

    with sqlite3.connect(home / "scores.db") as conn:
        conn.execute("UPDATE score_meta SET value = 'another-dataset' WHERE key = 'dataset_id'")

    with caplog.at_level(logging.ERROR, logger=_IDENTITY_LOGGER):
        with auth_support.boot(home, credential=credential) as client:
            assert _identity(client) == DATASET_IDENTITY_REPLACED
            # The service keeps running: every row still carries its own weight.
            assert client.get("/healthz").status_code == 200

    signals = _signals(caplog)
    assert len(signals) == 1, "the mismatch must be named once per process, not once per read"
    assert signals[0].levelno == logging.ERROR
    assert signals[0].getMessage() == f"dataset identity: {identity_sentence(DATASET_IDENTITY_REPLACED)}"
    assert _meta_value(home, "dataset_id") == "another-dataset", (
        "a mismatch is never written back: that would report a pairing nobody established"
    )


def test_a_replaced_store_stays_replaced_on_the_start_after_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The state is stable: nothing on the boot path rewrites either side."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-kept", 1_000.0, "the deploy window is 02:00 UTC")
    credential = auth_support.stored_credential(home)
    with sqlite3.connect(home / "scores.db") as conn:
        conn.execute("UPDATE score_meta SET value = 'another-dataset' WHERE key = 'dataset_id'")

    with caplog.at_level(logging.ERROR, logger=_IDENTITY_LOGGER):
        with auth_support.boot(home, credential=credential) as client:
            assert _identity(client) == DATASET_IDENTITY_REPLACED
        with auth_support.boot(home, credential=credential) as client:
            assert _identity(client) == DATASET_IDENTITY_REPLACED

    assert len(_signals(caplog)) == 1, "one process names one dataset once"


# ------------------------------------------------------------------- the adoption


def test_an_unpaired_store_adopts_the_dataset_it_covers(tmp_path: Path) -> None:
    """The upgrade case: a store older than this record, with every row covered."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
        _drain(client, "sess-two", 2_000.0, "the rollback needs a migration snapshot")
    credential = auth_support.stored_credential(home)
    marker = read_marker(home / "chunks.lance")
    assert marker is not None
    _forget_pairing(home)

    with auth_support.boot(home, credential=credential) as client:
        assert _identity(client) == DATASET_IDENTITY_MATCH

    assert _meta_value(home, "dataset_id") == marker.dataset_id
    assert _meta_value(home, "dataset_id_paired_at") is not None


def test_an_unpaired_store_with_a_gap_stays_unknown_and_writes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Adoption is conditional on coverage: a short store proves no pairing."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
        _drain(client, "sess-two", 2_000.0, "the rollback needs a migration snapshot")
    credential = auth_support.stored_credential(home)
    _forget_pairing(home)
    with sqlite3.connect(home / "scores.db") as conn:
        conn.execute("DELETE FROM chunk_score WHERE rowid IN (SELECT rowid FROM chunk_score LIMIT 1)")

    with caplog.at_level(logging.ERROR, logger=_IDENTITY_LOGGER):
        with auth_support.boot(home, credential=credential) as client:
            assert _identity(client) == DATASET_IDENTITY_UNKNOWN

    assert _identity_errors(caplog) == [], "unknown is the common upgrade state and stays quiet"
    assert _meta_value(home, "dataset_id") is None
    assert _meta_value(home, "dataset_id_paired_at") is None


def test_a_pairing_that_cannot_be_written_leaves_the_home_unpaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store that refuses the write still serves; the next start retries it."""
    driver = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=fixture.DIM)
    scores = ScoreStore(tmp_path / "scores.db")

    def refuse(dataset_id: str) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(scores, "pair_dataset", refuse)
    try:
        driver.attach_scores(scores)
        driver.select_recall_path("split")

        assert driver.dataset_identity == DATASET_IDENTITY_UNKNOWN
        assert scores.dataset_id() is None
        assert driver.face is not None, "a pairing that failed is not a refused boot"
    finally:
        scores.close()


def test_a_legacy_dataset_has_no_identity_to_compare(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A dataset that predates its record is unknown, and none is invented for it."""
    uri = tmp_path / "chunks.lance"
    make_legacy_dataset(LanceDbEmbeddedStore(uri=uri, dimensions=fixture.DIM))
    driver = LanceDbEmbeddedStore(uri=uri, dimensions=fixture.DIM)
    scores = ScoreStore(tmp_path / "scores.db")
    try:
        driver.attach_scores(scores)
        with caplog.at_level(logging.ERROR, logger=_IDENTITY_LOGGER):
            driver.select_recall_path("split")

        assert driver.dataset_identity == DATASET_IDENTITY_UNKNOWN
        assert scores.dataset_id() is None
    finally:
        scores.close()

    assert _identity_errors(caplog) == [], "a legacy boot is not a fault"


def test_an_unreadable_identity_record_is_reported_and_leaves_the_home_unknown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A record edited after the store opened says so, and does not refuse the boot."""
    driver = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=fixture.DIM)
    scores = ScoreStore(tmp_path / "scores.db")
    marker_path(driver.uri).write_text("{not a record", encoding="utf-8")
    try:
        driver.attach_scores(scores)
        with caplog.at_level(logging.WARNING, logger=_CHUNK_LOGGER):
            driver.select_recall_path("split")

        assert driver.dataset_identity == DATASET_IDENTITY_UNKNOWN
        assert scores.dataset_id() is None
        assert driver.face is not None, "an unreadable record is an observation, not a refusal"
    finally:
        scores.close()

    warnings = [
        record for record in caplog.records if "identity record could not be read" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].exc_info is not None, "the traceback is the only account of why"


# ------------------------------------------------------------------ the invariants


def test_pairing_is_not_a_score_change(tmp_path: Path) -> None:
    """The identity write belongs to no score transaction, so the counter stands."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
    credential = auth_support.stored_credential(home)
    seq = _meta_value(home, "change_seq")
    assert seq is not None
    _forget_pairing(home)

    with auth_support.boot(home, credential=credential) as client:
        assert _identity(client) == DATASET_IDENTITY_MATCH

    assert _meta_value(home, "change_seq") == seq, "adoption is not a chunk_score mutation"


def test_opening_the_score_store_never_writes_an_identity(tmp_path: Path) -> None:
    """The schema check runs on every open (eval, doctor, tests): it pairs nothing."""
    path = tmp_path / "scores.db"
    for _ in range(3):
        store = ScoreStore(path)
        try:
            assert store.dataset_id() is None
            assert store.dataset_id_paired_at() is None
            assert "dataset_id" not in store.meta()
        finally:
            store.close()


# -------------------------------------------------------------------- the sentence


def test_the_mismatch_sentence_points_at_a_recovery_that_exists() -> None:
    """One sentence per state, shared by the log, ``status`` and ``doctor``."""
    replaced = identity_sentence(DATASET_IDENTITY_REPLACED)
    unknown = identity_sentence(DATASET_IDENTITY_UNKNOWN)

    assert "scores.db" in replaced
    assert "restore the scores.db" in replaced
    assert "Dataset identity" in replaced
    assert "score coverage:" not in replaced, "the identity signal keeps its own wording"

    assert unknown != replaced
    # A legacy home is paired by the migration; a store short of rows is not,
    # because that migration refuses an already-rebuilt dataset: the gap branch
    # must point at the copy an operator can put back.
    assert "'mnemoseed-local migrate' records the pairing" in unknown
    assert "restore the scores.db that was paired with this dataset" in unknown
    assert "Dataset identity" in unknown
    assert identity_sentence(DATASET_IDENTITY_MATCH) == ""


def test_an_identity_block_reads_only_the_three_states() -> None:
    """A block that says something else measured nothing."""
    assert measured_identity({"identity": DATASET_IDENTITY_MATCH}) == DATASET_IDENTITY_MATCH
    assert measured_identity({"identity": DATASET_IDENTITY_REPLACED}) == DATASET_IDENTITY_REPLACED
    assert measured_identity({"identity": DATASET_IDENTITY_UNKNOWN}) == DATASET_IDENTITY_UNKNOWN
    assert measured_identity({"identity": "paired"}) is None
    assert measured_identity({"path": "split"}) is None
    assert measured_identity(None) is None

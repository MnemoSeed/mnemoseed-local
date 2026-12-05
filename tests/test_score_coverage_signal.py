"""The boot-time score-coverage signal on a rebuilt dataset.

A chunk row carries no weight of its own, so a score row it lost is a weight
nobody recorded: the read resolves the decay curve and would otherwise report
``split``/``serving`` as if nothing were missing. The gap arrives out of band or
through an interrupted capture, and nothing back-fills it — which is exactly why
it must be loud without being fatal: refusing leaves the operator with no
service and no in-process diagnosis, while the log line plus ``/healthz`` names
the gap and the recovery that works.

A fresh home never trips it: the capture path writes a score row with every
chunk it writes.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import auth_support
import pytest
from fastapi.testclient import TestClient
from score_support import make_legacy_dataset

from mnemoseed_local.config import DEFAULT_INSTANCE
from mnemoseed_local.schema.turn import HostId
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.factory import Stores
from mnemoseed_local.storage.ports import StorageError, ValidationReport
from mnemoseed_local.storage.score_coverage import gap_sentence, measured_coverage
from mnemoseed_local.storage.score_store import ScoreStore
from mnemoseed_local.storage.version_gate import VECTOR_SCHEMA_LEGACY

_PROFILE = "default"
_CHUNK_LOGGER = "mnemoseed_local.storage.drivers.lancedb_embedded"
_SIGNAL = "score coverage:"


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(home / "chunks.lance").as_posix()}"\ndimensions = 64\n'
        f'[storage.graph]\npath = "{(home / "cortex.db").as_posix()}"\n'
        f'[storage.graph.instances.isolated]\npath = "{(home / "isolated.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(home / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 64\n'
        '[dream.llm.dream]\ndriver = "stub"\nmodel = "stub"\n'
        '[recall]\npath = "split"\n',
        encoding="utf-8",
    )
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


def _coverage(client: TestClient) -> dict[str, int]:
    health = client.get("/healthz")
    assert health.status_code == 200, health.text
    return health.json()["score_coverage"]


def _signals(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if _SIGNAL in record.getMessage()]


def test_a_fresh_home_never_trips_the_coverage_signal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Every captured chunk gets its score row, so the counts match."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-coverage", 1_000.0, "the deploy window is 02:00 UTC")
        assert _coverage(client) == {"rows": 1, "score_rows": 1, "missing": 0}

    with caplog.at_level(logging.ERROR, logger=_CHUNK_LOGGER):
        with auth_support.boot(home, credential=auth_support.stored_credential(home)) as client:
            assert _coverage(client) == {"rows": 1, "score_rows": 1, "missing": 0}

    assert _signals(caplog) == []


def test_a_score_row_lost_out_of_band_is_reported_at_boot_and_on_healthz(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The gap is named — count, missing rows, and the snapshot that closes it."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-kept", 1_000.0, "the deploy window is 02:00 UTC")
        _drain(client, "sess-lost", 2_000.0, "the rollback needs a migration snapshot")
        assert _coverage(client) == {"rows": 2, "score_rows": 2, "missing": 0}
    credential = auth_support.stored_credential(home)

    with sqlite3.connect(home / "scores.db") as conn:
        conn.execute("DELETE FROM chunk_score WHERE rowid IN (SELECT rowid FROM chunk_score LIMIT 1)")

    with caplog.at_level(logging.ERROR, logger=_CHUNK_LOGGER):
        with auth_support.boot(home, credential=credential) as client:
            assert _coverage(client) == {"rows": 2, "score_rows": 1, "missing": 1}

    signals = _signals(caplog)
    assert len(signals) == 1, "the signal must fire once per boot, not once per read"
    message = signals[0].getMessage()
    assert signals[0].levelno == logging.ERROR
    assert message == f"score coverage: {gap_sentence(_GAP)}"


_GAP = {"rows": 2, "score_rows": 1, "missing": 1}


def test_the_gap_sentence_names_both_causes_and_the_rollback_cost() -> None:
    """The sentence claims nothing false: no path that may not exist, no free recovery."""
    sentence = gap_sentence(_GAP)

    assert "1 of 2" in sentence
    assert "decay-curve default" in sentence
    assert "scores.db was replaced or edited out of band" in sentence
    assert "because a capture was interrupted" in sentence
    assert "a pre-migration snapshot was kept" in sentence
    assert "discards everything captured since" in sentence
    assert "Score coverage" in sentence
    assert "restore the pre-migration snapshot" not in sentence


def test_a_partial_coverage_payload_measures_nothing() -> None:
    """A count the daemon did not send is not a count to print."""
    assert measured_coverage({"missing": 1}) is None
    assert measured_coverage({"rows": 2, "score_rows": 1}) is None
    assert measured_coverage({"rows": 2, "score_rows": 1, "missing": True}) is None
    assert measured_coverage({"rows": 2, "score_rows": -1, "missing": 0}) is None
    assert measured_coverage(None) is None
    assert measured_coverage(_GAP) == _GAP


def test_a_pre_split_dataset_reports_no_coverage(tmp_path: Path) -> None:
    """A row that still carries its weight has not lost one: nothing to report.

    The pre-split row's own score columns are the weight, so a short score store
    there is a copy still in progress rather than lost state. The split shape
    keeps reporting, which the boot oracles above pin end to end.
    """
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
        _drain(client, "sess-two", 2_000.0, "the rollback needs a migration snapshot")

    make_legacy_dataset(LanceDbEmbeddedStore(uri=home / "chunks.lance", dimensions=64))
    legacy = LanceDbEmbeddedStore(uri=home / "chunks.lance", dimensions=64)
    assert legacy.vector_schema_version == VECTOR_SCHEMA_LEGACY

    with sqlite3.connect(home / "scores.db") as conn:
        conn.execute("DELETE FROM chunk_score WHERE rowid IN (SELECT rowid FROM chunk_score LIMIT 1)")

    stores = Stores(instances={"vector": {DEFAULT_INSTANCE: legacy}}, report=ValidationReport(ok=True))
    assert stores.score_coverage is None


def test_a_split_dataset_keeps_reporting_its_coverage(tmp_path: Path) -> None:
    driver = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=64)
    stores = Stores(instances={"vector": {DEFAULT_INSTANCE: driver}}, report=ValidationReport(ok=True))

    assert stores.score_coverage == {"rows": 0, "score_rows": 0, "missing": 0}


def test_the_coverage_line_survives_a_failed_face_build(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gap is named even when the same boot cannot build its face.

    The build failure is the louder of the two, and it is the only one that
    refuses the boot; the coverage line is the record of which rows lost their
    weights, so a build that raises must not take it down with the boot.
    """
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-kept", 1_000.0, "the deploy window is 02:00 UTC")
        _drain(client, "sess-lost", 2_000.0, "the rollback needs a migration snapshot")
    with sqlite3.connect(home / "scores.db") as conn:
        conn.execute("DELETE FROM chunk_score WHERE rowid IN (SELECT rowid FROM chunk_score LIMIT 1)")

    store = LanceDbEmbeddedStore(uri=home / "chunks.lance", dimensions=64)
    scores = ScoreStore(home / "scores.db")
    try:
        store.attach_scores(scores)

        def explode() -> None:
            raise RuntimeError("simulated build failure")

        monkeypatch.setattr(store, "_build_face", explode)
        with caplog.at_level(logging.ERROR, logger=_CHUNK_LOGGER):
            with pytest.raises(StorageError, match="face"):
                store.select_recall_path("split")
    finally:
        scores.close()

    signals = _signals(caplog)
    assert len(signals) == 1, "the coverage line must outlive the failed face build"
    assert "1 of 2" in signals[0].getMessage()


def test_a_fresh_home_keeps_its_coverage_after_capturing_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A reboot that captures more must not drift into a false alarm."""
    home = _home(tmp_path)
    with auth_support.boot(home) as client:
        _drain(client, "sess-one", 1_000.0, "the deploy window is 02:00 UTC")
    credential = auth_support.stored_credential(home)

    with caplog.at_level(logging.ERROR, logger=_CHUNK_LOGGER):
        with auth_support.boot(home, credential=credential) as client:
            _drain(client, "sess-two", 2_000.0, "the rollback needs a migration snapshot")
            assert _coverage(client) == {"rows": 2, "score_rows": 2, "missing": 0}

    assert _signals(caplog) == []

"""The compaction probe must compact and prove it changed nothing else.

Compaction is the action the S5 measurements point at, so the probe that runs it
is held to the same discipline as the read-path instruments: it names the call it
made, it records the live shape before and after, it refuses a home that is not a
disposable copy, and it proves the logical content survived — a compaction that
moved a row would otherwise look like a win.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mnemoseed_local.eval import compaction_probe
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter

_PROFILE = "alice"
_DIM = 8


def _stamp(chunk_id: str) -> ChunkStamp:
    return ChunkStamp(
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


def _home(tmp_path: Path, *, batches: int = 3, per_batch: int = 2) -> Path:
    """A home shaped like ingest leaves it: several fragments and a tombstone.

    A batch is one commit, so one fragment: two rows per batch leave a fragment
    that still serves a row after one of them is deleted, which is what makes
    the deletion a tombstone rather than a dropped fragment.
    """
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    for batch in range(batches):
        members = []
        for index in range(batch * per_batch, (batch + 1) * per_batch):
            vector = [0.0] * _DIM
            vector[index % _DIM] = 1.0
            members.append((_stamp(f"c{index}"), vector, None))
        store.upsert_chunks(members)
    store.delete_chunk("c1")
    return tmp_path


def test_the_probe_compacts_and_proves_the_content_survived(tmp_path: Path) -> None:
    home = _home(tmp_path)

    record = compaction_probe.probe(home)

    assert record["error"] is None
    assert record["within_budget"] is True
    assert record["content_identical"] is True
    assert record["version_advanced"] is True
    assert record["after"]["live_fragments"] < record["before"]["live_fragments"]
    assert record["after"]["live_deleted_rows"] == 0
    assert record["before"]["ids_sha256"] == record["after"]["ids_sha256"]
    assert record["optimize_call"] == "optimize(cleanup_older_than=timedelta(days=3650))"
    assert record["rows_preserved"] == 5


def test_the_probe_publishes_both_tombstone_scopes(tmp_path: Path) -> None:
    """A deletion file outlives the rows it describes: the scopes are published apart."""
    home = _home(tmp_path)

    record = compaction_probe.probe(home)

    assert record["before"]["live_deleted_rows"] == 1, "its fragment still serves the other row"
    assert record["before"]["deleted_rows_all_files"] == 1
    assert record["after"]["live_deleted_rows"] == 0
    assert record["after"]["deleted_rows_all_files"] == 1, "the file is on disk regardless"

    markdown = compaction_probe.render_markdown(record)
    assert "| live_deleted_rows (served fragments) |" in markdown
    assert "| deleted_rows_all_files (every deletion file) |" in markdown


def test_the_probe_measures_a_copy_that_carries_daemon_markers(tmp_path: Path) -> None:
    """A copy of a serving home carries its boot markers and is still a copy."""
    home = _home(tmp_path)
    for marker in ("endpoint.json", "daemon.coordination.lock", "daemon.log"):
        (home / marker).write_text("boot", encoding="utf-8")

    record = compaction_probe.probe(home)

    assert record["error"] is None
    assert record["content_identical"] is True
    assert record["rows_preserved"] == 5


def test_the_probe_refuses_the_installed_runtime() -> None:
    with pytest.raises(RuntimeError, match="installed runtime"):
        compaction_probe.probe(Path.home() / ".mnemoseed-local")


def test_the_probe_reports_an_empty_home_by_name(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="no chunks.lance"):
        compaction_probe.probe(tmp_path)


def test_the_probe_leaves_the_rows_readable_after_compaction(tmp_path: Path) -> None:
    home = _home(tmp_path)
    compaction_probe.probe(home)

    store = LanceDbEmbeddedStore(uri=home / "chunks.lance", dimensions=_DIM)
    from mnemoseed_local.storage.ports import StaticAdmission

    ids = store._admitted_ids(  # noqa: SLF001 - the driver's own admission scan
        StaticAdmission.from_filter(ChunkFilter(profile_id=_PROFILE, consolidated=False))
    )

    assert ids == ["c0", "c2", "c3", "c4", "c5"] or sorted(ids) == ["c0", "c2", "c3", "c4", "c5"]

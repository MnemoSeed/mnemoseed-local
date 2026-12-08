"""Score store: the in-process weight snapshot and its sequence-driven refresh.

A recall's ranking join asks for the current weight of every admitted row, and a
bound ``IN`` list over that whole set is the largest leg of the read path. The
store therefore keeps one immutable copy of the table in process: this
process's own writes are folded into it, and another process's write is picked
up by rebuilding from one statement once the sequence says the table moved.

The oracles below pin the three things that make the copy safe: it answers
exactly what the table holds (values, counters, quantization, and absent ids),
it is rebuilt only when the sequence moved and never more than once per
``REBUILD_INTERVAL_S``, and a copy that cannot be read answers from the table
instead of answering nothing.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy
import pytest

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Provenance
from mnemoseed_local.storage.score_store import (
    REBUILD_INTERVAL_S,
    ChunkScore,
    ScoreStore,
    ScoreUpdate,
    default_decay,
)

_PROFILE = "p1"
_NOW = 1_700_000_000.0
_DAY = 86400.0

#: A stored weight that equals what the never-reinforced default resolves for
#: the same chunk shape: the row and the default rule agree on the number.
_COLLISION_WEIGHT = default_decay(0.8, "manual", consolidated=False, ingested_at=_NOW - 10 * _DAY, now=_NOW)

_IDS = ["plain", "rounded", "used", "collision", "swept", "absent-1", "absent-2"]


class _Clock:
    """A clock the test moves by hand: the rebuild interval is time it owns."""

    def __init__(self, at: float = 0.0) -> None:
        self.at = at

    def __call__(self) -> float:
        return self.at


def _stamp() -> ChunkStamp:
    return ChunkStamp(
        chunk_id="collision",
        profile_id=_PROFILE,
        text="verbatim body",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        provenance=Provenance(asserted_by="user", source="manual", confidence=0.8),
        decay_weight=_COLLISION_WEIGHT,
        ingested_at=_NOW - 10 * _DAY,
    )


def _table_rows(path: Path) -> dict[str, ChunkScore]:
    """Every row as the table holds it, read here without the store."""
    raw = sqlite3.connect(path)
    raw.row_factory = sqlite3.Row
    try:
        rows = raw.execute(
            "SELECT chunk_id, decay_weight, last_reinforced, hit_count, last_hit_at,"
            " reinforce_count FROM chunk_score"
        ).fetchall()
    finally:
        raw.close()
    return {
        str(row["chunk_id"]): ChunkScore(
            chunk_id=str(row["chunk_id"]),
            decay_weight=float(numpy.float32(row["decay_weight"])),
            last_reinforced=float(row["last_reinforced"]),
            hit_count=int(row["hit_count"]),
            last_hit_at=None if row["last_hit_at"] is None else float(row["last_hit_at"]),
            reinforce_count=int(row["reinforce_count"]),
        )
        for row in rows
    }


def _corpus(tmp_path: Path, *, clock: Any = None) -> tuple[ScoreStore, dict[str, ChunkScore], list[str]]:
    """A store holding every row shape the join can meet, plus ids it lacks."""
    store = ScoreStore(tmp_path / "scores.db", clock=clock)
    store.apply(
        [
            ScoreUpdate(chunk_id="plain", decay_weight=0.5, last_reinforced=100.0),
            ScoreUpdate(chunk_id="rounded", decay_weight=1.0 / 3.0, last_reinforced=200.0),
            ScoreUpdate(
                chunk_id="used",
                decay_weight=0.75,
                last_reinforced=300.0,
                hit_increment=3,
                last_hit_at=310.0,
                reinforce_increment=2,
            ),
            ScoreUpdate(
                chunk_id="collision",
                decay_weight=_COLLISION_WEIGHT,
                last_reinforced=400.0,
                hit_increment=1,
                last_hit_at=410.0,
            ),
            ScoreUpdate(chunk_id="swept", decay_weight=0.001, last_reinforced=500.0),
        ]
    )
    return store, _table_rows(store.path), list(_IDS)


def _table_reads(statements: list[str]) -> list[str]:
    """The statements that read the score table (the counter check is not one)."""
    return [statement for statement in statements if "FROM chunk_score" in statement]


def test_the_snapshot_answers_exactly_what_the_table_holds(tmp_path: Path) -> None:
    """Values, counters, f32 quantization, and nothing for an id with no row."""
    store, expected, ids = _corpus(tmp_path)

    served = store.get_many(ids)

    assert served == expected
    assert set(served) == set(expected)
    assert "absent-1" not in served
    assert served["rounded"].decay_weight == float(numpy.float32(1.0 / 3.0))
    assert served["rounded"].decay_weight != 1.0 / 3.0
    assert served["used"].hit_count == 3
    assert served["used"].last_hit_at == pytest.approx(310.0)
    assert served["used"].reinforce_count == 2
    # answered again from the same copy, still exactly the table
    assert store.get_many(ids) == expected


def test_a_stored_weight_that_equals_the_default_is_still_the_row(tmp_path: Path) -> None:
    """A row whose weight matches the default rule is served as the row it is."""
    store, expected, ids = _corpus(tmp_path)

    served = store.get_many(["collision"])["collision"]

    assert served.decay_weight == pytest.approx(_COLLISION_WEIGHT)
    assert served.decay_weight == pytest.approx(
        default_decay(0.8, "manual", consolidated=False, ingested_at=_NOW - 10 * _DAY, now=_NOW)
    )
    # the counter is what tells the row from a default resolution
    assert served.hit_count == 1
    assert served == expected["collision"]


def test_an_id_with_no_row_is_omitted_so_the_reader_resolves_its_default(tmp_path: Path) -> None:
    """The copy is a copy of the table: an absent id is absent here too."""
    store, _expected, _ids = _corpus(tmp_path)

    assert store.get_many(["absent-1"]) == {}
    # a second handle has no copy yet, and omits the same id
    assert ScoreStore(store.path).get_many(["absent-1"]) == {}


def test_a_dropped_row_leaves_the_snapshot_with_its_own_write(tmp_path: Path) -> None:
    """A row this process deleted is gone at once, not at the next interval."""
    store, _expected, _ids = _corpus(tmp_path)
    assert store.get_many(["swept"])["swept"].decay_weight == pytest.approx(0.001)

    store.delete_scores(["swept"])

    assert store.get_many(["swept"]) == {}


def test_this_process_s_own_write_is_in_the_copy_at_once(tmp_path: Path) -> None:
    """Our own writes fold in; only another process's waits for the interval."""
    store, _expected, _ids = _corpus(tmp_path)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    store.apply(
        [
            ScoreUpdate(
                chunk_id="plain",
                decay_weight=0.25,
                last_reinforced=101.0,
                hit_increment=2,
                last_hit_at=102.0,
            )
        ]
    )
    served = store.get_many(["plain"])["plain"]
    store._conn().set_trace_callback(None)

    assert served.decay_weight == pytest.approx(0.25)
    assert served.last_reinforced == pytest.approx(101.0)
    # the counters accumulate exactly as the table does
    assert served.hit_count == 2
    assert served.last_hit_at == pytest.approx(102.0)
    # folded in, never rebuilt: no read of the whole table
    assert [statement for statement in _table_reads(statements) if "WHERE" not in statement] == []


def test_a_write_from_another_handle_is_visible_within_one_interval(tmp_path: Path) -> None:
    """0.9 s inside the interval is stale; 1.0 s is fresh."""
    clock = _Clock()
    store, _expected, _ids = _corpus(tmp_path, clock=clock)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    writer = ScoreStore(store.path)
    writer.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0)])

    clock.at = REBUILD_INTERVAL_S - 0.1
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)

    clock.at = REBUILD_INTERVAL_S
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.25)


def test_without_a_sequence_move_the_table_is_never_reread(tmp_path: Path) -> None:
    """Nothing wrote, so there is nothing to re-read however long the wait."""
    clock = _Clock()
    store, expected, ids = _corpus(tmp_path, clock=clock)
    assert store.get_many(ids) == expected
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    for at in (REBUILD_INTERVAL_S, REBUILD_INTERVAL_S * 5, REBUILD_INTERVAL_S * 60):
        clock.at = at
        assert store.get_many(ids) == expected
    store._conn().set_trace_callback(None)

    assert _table_reads(statements) == []


def test_a_refresh_reads_the_whole_table_in_one_statement(tmp_path: Path) -> None:
    """One statement for every row: never a bound ``IN`` list of the admission set."""
    clock = _Clock()
    store, _expected, ids = _corpus(tmp_path, clock=clock)
    assert store.get_many(ids)
    writer = ScoreStore(store.path)
    writer.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0)])
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    clock.at = REBUILD_INTERVAL_S
    served = store.get_many(ids)
    store._conn().set_trace_callback(None)

    reads = _table_reads(statements)
    assert len(reads) == 1
    assert "WHERE" not in reads[0].upper()
    assert " IN (" not in reads[0]
    assert served["plain"].decay_weight == pytest.approx(0.25)
    assert served == _table_rows(store.path)


def test_a_snapshot_that_cannot_be_read_answers_from_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy that cannot be built falls back to the table, never to nothing."""
    store, expected, ids = _corpus(tmp_path)
    fresh = ScoreStore(store.path)

    def refuse() -> dict[str, ChunkScore]:
        raise sqlite3.OperationalError("cannot read the score table")

    monkeypatch.setattr(fresh, "_read_table", refuse)

    assert fresh.get_many(ids) == expected
    assert fresh.get_many(ids) == expected
    assert fresh.get_many(ids)


def test_a_write_that_cannot_be_folded_leaves_the_copy_to_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit never fails because the copy could not follow it."""
    store, expected, ids = _corpus(tmp_path)
    assert store.get_many(ids) == expected
    original = store._read_many

    def refuse(chunk_ids: Sequence[str]) -> dict[str, ChunkScore]:
        raise sqlite3.OperationalError("cannot read the score table")

    monkeypatch.setattr(store, "_read_many", refuse)
    store.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0)])
    monkeypatch.setattr(store, "_read_many", original)

    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.25)


def test_readers_on_several_threads_share_one_snapshot(tmp_path: Path) -> None:
    """The copy is shared immutably: a reader takes no lock to answer."""
    store, expected, ids = _corpus(tmp_path)
    assert store.get_many(ids) == expected
    results: list[dict[str, ChunkScore]] = []

    def read() -> None:
        results.append(store.get_many(ids))

    threads = [threading.Thread(target=read) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 4
    assert all(result == expected for result in results)

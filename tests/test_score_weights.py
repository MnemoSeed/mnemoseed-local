"""Score store: the in-process weight snapshot and its sequence-driven refresh.

A recall's ranking join asks for the current weight of every admitted row, and a
bound ``IN`` list over that whole set is the largest leg of the read path. The
store therefore keeps one immutable copy of the table in process: this
process's own writes are folded into it, and another process's write is picked
up by rebuilding from one statement once the sequence says the table moved.

The oracles below pin what makes the copy safe: it answers exactly what the
table holds (values, counters, quantization, and absent ids), it is refreshed
only when the sequence moved and never more than once per
``REBUILD_INTERVAL_S`` of elapsed time, this process's own writes are in it at
once (folded when small, dropped when the batch is corpus-sized), and a copy
that cannot be kept current answers from the table instead of answering stale
rows.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy
import pytest

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Provenance
from mnemoseed_local.storage import score_store
from mnemoseed_local.storage.score_store import (
    _FOLD_LIMIT,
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


def _corpus(
    tmp_path: Path, *, clock: Any = None, monotonic: Any = None
) -> tuple[ScoreStore, dict[str, ChunkScore], list[str]]:
    """A store holding every row shape the join can meet, plus ids it lacks."""
    interval = monotonic if monotonic is not None else clock
    store = ScoreStore(tmp_path / "scores.db", clock=clock, monotonic=interval)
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


def test_a_write_on_a_real_clock_is_in_the_copy_without_a_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Our own write is the copy's, so even a join past the interval must not rebuild."""
    monkeypatch.setattr(score_store, "REBUILD_INTERVAL_S", 0.001)
    store = ScoreStore(tmp_path / "scores.db")
    store.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.5, last_reinforced=1.0)])
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    store.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=2.0)])
    time.sleep(0.02)
    served = store.get_many(["plain"])["plain"]
    store._conn().set_trace_callback(None)

    assert served.decay_weight == pytest.approx(0.25)
    assert served.last_reinforced == pytest.approx(2.0)
    assert [statement for statement in _table_reads(statements) if "WHERE" not in statement] == []


def test_a_recall_sized_write_folds_the_batch_and_never_reads_the_table(tmp_path: Path) -> None:
    """A recall's hits fold into the copy: the batch is read back, the table is not."""
    store, _expected, _ids = _corpus(tmp_path)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    hits = [f"hit-{index}" for index in range(64)]
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    store.apply([ScoreUpdate(chunk_id=chunk_id, decay_weight=0.25, last_reinforced=1.0) for chunk_id in hits])
    served = store.get_many(["plain", *hits])
    store._conn().set_trace_callback(None)

    assert [statement for statement in _table_reads(statements) if "WHERE" not in statement] == []
    assert set(served) == {"plain", *hits}
    assert all(served[chunk_id].decay_weight == pytest.approx(0.25) for chunk_id in hits)


def test_a_corpus_sized_write_drops_the_copy_instead_of_reading_it_back(tmp_path: Path) -> None:
    """A sweep writes the whole corpus: it forgets the copy, one join rebuilds it."""
    store, _expected, _ids = _corpus(tmp_path)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    updates = [
        ScoreUpdate(chunk_id=f"bulk-{index}", decay_weight=0.5, last_reinforced=1.0)
        for index in range(_FOLD_LIMIT)
    ]
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    store.apply(updates)
    written = _table_reads(statements)
    served = store.get_many(["plain", "bulk-0", f"bulk-{_FOLD_LIMIT - 1}"])
    store._conn().set_trace_callback(None)

    assert written == []
    reads = _table_reads(statements)
    assert len(reads) == 1
    assert "WHERE" not in reads[0].upper()
    assert served["bulk-0"].decay_weight == pytest.approx(0.5)
    table = _table_rows(store.path)
    assert served == {chunk_id: score for chunk_id, score in table.items() if chunk_id in served}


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


def test_a_backward_wall_clock_step_does_not_freeze_the_copy(tmp_path: Path) -> None:
    """The interval is elapsed time: a calendar step back is not a long wait."""
    wall = _Clock(at=1_700_000_000.0)
    elapsed = _Clock()
    store, _expected, _ids = _corpus(tmp_path, clock=wall, monotonic=elapsed)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    writer = ScoreStore(store.path, clock=wall)
    writer.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0)])

    wall.at = -1_700_000_000.0
    elapsed.at = REBUILD_INTERVAL_S

    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.25)


def test_a_write_during_the_table_read_is_picked_up_by_the_next_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy claims the sequence it read, so a write mid-read cannot hide."""
    clock = _Clock()
    store, _expected, _ids = _corpus(tmp_path, clock=clock)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    writer = ScoreStore(store.path)
    writer.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0)])
    original = store._read_table

    def read_then_write() -> dict[str, ChunkScore]:
        rows = original()
        writer.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.125, last_reinforced=102.0)])
        return rows

    monkeypatch.setattr(store, "_read_table", read_then_write)
    clock.at = REBUILD_INTERVAL_S

    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.25)

    monkeypatch.setattr(store, "_read_table", original)
    clock.at = REBUILD_INTERVAL_S * 2

    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.125)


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


def test_a_failed_refresh_answers_from_the_table_not_the_stale_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy that could not refresh is dropped: the table answers the interval."""
    clock = _Clock()
    store, expected, ids = _corpus(tmp_path, clock=clock)
    assert store.get_many(ids) == expected
    writer = ScoreStore(store.path)
    writer.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0)])
    original = store._read_table

    def refuse() -> dict[str, ChunkScore]:
        raise sqlite3.OperationalError("cannot read the score table")

    monkeypatch.setattr(store, "_read_table", refuse)
    clock.at = REBUILD_INTERVAL_S

    for _ in range(3):
        assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.25)

    monkeypatch.setattr(store, "_read_table", original)
    clock.at = REBUILD_INTERVAL_S * 2
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.25)

    writer.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.125, last_reinforced=102.0)])
    clock.at = REBUILD_INTERVAL_S * 3
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.125)


def test_a_counter_that_cannot_be_read_warns_once_and_answers_from_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A degraded counter is not silent, and it never distorts a value."""
    store, expected, ids = _corpus(tmp_path)
    assert store.get_many(ids) == expected

    def refuse() -> int:
        raise sqlite3.OperationalError("no such column: change_seq")

    monkeypatch.setattr(store, "change_seq", refuse)
    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.score_store"):
        for _ in range(3):
            assert store.get_many(ids) == expected

    warnings = [
        record
        for record in caplog.records
        if record.name == "mnemoseed_local.storage.score_store" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "no such column: change_seq" in warnings[0].getMessage()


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


def test_a_delete_whose_copy_update_fails_still_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delete commits first: a copy that cannot follow it never fails it."""
    store, _expected, _ids = _corpus(tmp_path)
    assert store.get_many(["swept"])["swept"].decay_weight == pytest.approx(0.001)
    original = store._swap

    def refuse(written: Mapping[str, ChunkScore], *, removed: Sequence[str] = (), committed: int) -> None:
        raise RuntimeError("copy update failed")

    monkeypatch.setattr(store, "_swap", refuse)

    store.delete_scores(["swept"])

    assert "swept" not in _table_rows(store.path)
    monkeypatch.setattr(store, "_swap", original)
    assert store.get_many(["swept"]) == {}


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


def test_a_fold_that_races_a_rebuild_never_tags_the_copy_past_the_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild between the commit and the fold already holds the written rows.

    The copy is served whenever its tag equals the counter, so a tag one past
    the counter is not a lag: the next external write takes the counter to
    exactly that value, the join sees a match, answers the copy, and never
    rebuilds — no warning, no staleness bound.
    """
    clock = _Clock()
    store, _expected, _ids = _corpus(tmp_path, clock=clock)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    original = store._read_many

    def read_after_a_rebuild(chunk_ids: Sequence[str]) -> dict[str, ChunkScore]:
        rows = original(chunk_ids)
        assert store._rebuild(store.change_seq(), store._monotonic()) is not None
        return rows

    monkeypatch.setattr(store, "_read_many", read_after_a_rebuild)
    store.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0)])

    assert store._snapshot is not None
    assert store._snapshot.seq <= store.change_seq()
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.25)

    writer = ScoreStore(store.path)
    writer.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.125, last_reinforced=102.0)])
    for at in (REBUILD_INTERVAL_S, REBUILD_INTERVAL_S * 2, REBUILD_INTERVAL_S * 60):
        clock.at = at
        assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.125)


def _assert_served_within_the_interval(
    store: ScoreStore, clock: _Clock, chunk_id: str, decay_weight: float
) -> None:
    """The value the table holds is the one served once an interval of elapsed time passes."""
    for multiple in (1, 2, 60):
        clock.at = REBUILD_INTERVAL_S * multiple
        served = store.get_many([chunk_id])[chunk_id]
        assert served.decay_weight == pytest.approx(decay_weight)


def test_a_replayed_fold_never_claims_a_counter_it_did_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild absorbs one write's rows, a second commit lands, then the first fold replays.

    The rebuild claimed the first write's commit and the second write took the
    counter past it, so a replay that counts its own commit again lands exactly
    on that newer counter. The join that matches it answers the copy as current,
    so the second write's row is never served: no rebuild, no warning, and no
    interval that expires.
    """
    clock = _Clock()
    store, _expected, _ids = _corpus(tmp_path, clock=clock)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    original = store._swap
    deferred: list[Callable[[], None]] = []

    def defer(written: Mapping[str, ChunkScore], *, removed: Sequence[str] = (), committed: int) -> None:
        deferred.append(lambda: original(written, removed=removed, committed=committed))

    monkeypatch.setattr(store, "_swap", defer)
    store.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0)])
    assert store._rebuild(store.change_seq(), store._monotonic()) is not None
    store.apply([ScoreUpdate(chunk_id="plain", decay_weight=0.125, last_reinforced=102.0)])

    assert len(deferred) == 2
    deferred[0]()

    assert store._snapshot is not None
    assert store._snapshot.seq <= store.change_seq()
    # the copy holds neither the second write's row nor its commit, so it is behind
    assert store._snapshot.seq < store.change_seq()
    _assert_served_within_the_interval(store, clock, "plain", 0.125)


def test_a_delete_that_races_a_rebuild_never_tags_the_copy_past_the_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delete twin: the dropped copy counts no commit the rebuild already claimed.

    A rebuild between the delete's commit and its copy update already holds the
    table without the deleted row. A copy that steps its tag there claims one
    commit too many, and the next external write takes the counter to exactly
    that value: the join matches, serves the copy, and the written row stays
    invisible for as long as nothing else writes.
    """
    clock = _Clock()
    store, _expected, _ids = _corpus(tmp_path, clock=clock)
    assert store.get_many(["swept"])["swept"].decay_weight == pytest.approx(0.001)
    original = store._drop

    def drop_after_a_rebuild(chunk_ids: Sequence[str], *, committed: int) -> None:
        assert store._rebuild(store.change_seq(), store._monotonic()) is not None
        original(chunk_ids, committed=committed)

    monkeypatch.setattr(store, "_drop", drop_after_a_rebuild)

    store.delete_scores(["swept"])

    assert "swept" not in _table_rows(store.path)
    assert store._snapshot is not None
    assert store._snapshot.seq <= store.change_seq()

    writer = ScoreStore(store.path)
    writer.apply([ScoreUpdate(chunk_id="swept", decay_weight=0.25, last_reinforced=600.0)])

    _assert_served_within_the_interval(store, clock, "swept", 0.25)


def test_a_write_of_one_id_many_times_folds_instead_of_dropping_the_copy(tmp_path: Path) -> None:
    """The fold threshold counts the ids a write touches, not the rows it sends."""
    store, _expected, _ids = _corpus(tmp_path)
    assert store.get_many(["plain"])["plain"].decay_weight == pytest.approx(0.5)
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    store.apply(
        [ScoreUpdate(chunk_id="plain", decay_weight=0.25, last_reinforced=101.0) for _ in range(_FOLD_LIMIT)]
    )
    served = store.get_many(["plain", "rounded"])
    store._conn().set_trace_callback(None)

    assert [statement for statement in _table_reads(statements) if "WHERE" not in statement] == []
    assert served["plain"].decay_weight == pytest.approx(0.25)
    assert served["plain"].last_reinforced == pytest.approx(101.0)


def test_a_duplicate_heavy_read_asks_the_copy_once_per_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeat ids are collapsed before the copy is consulted, not after."""
    store, expected, _ids = _corpus(tmp_path)
    assert store.get_many(list(expected)) == expected
    asked: list[str] = []

    class _Recording(dict[str, ChunkScore]):
        def get(self, key: str, default: ChunkScore | None = None) -> ChunkScore | None:
            asked.append(key)
            return super().get(key, default)

    monkeypatch.setattr(store, "_snapshot_rows", lambda: _Recording(expected))

    served = store.get_many(["plain", "plain", "rounded", "plain"])

    assert served == {"plain": expected["plain"], "rounded": expected["rounded"]}
    assert asked == ["plain", "rounded"]


def test_a_counter_that_fails_with_a_new_message_each_time_still_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning is one per failure kind, whatever its message says."""
    store, expected, ids = _corpus(tmp_path)
    assert store.get_many(ids) == expected
    attempts = iter(range(1, 100))

    def refuse() -> int:
        raise sqlite3.OperationalError(f"database is locked (attempt {next(attempts)})")

    monkeypatch.setattr(store, "change_seq", refuse)
    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.score_store"):
        for _ in range(3):
            assert store.get_many(ids) == expected

    warnings = [
        record
        for record in caplog.records
        if record.name == "mnemoseed_local.storage.score_store" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "database is locked (attempt 1)" in warnings[0].getMessage()

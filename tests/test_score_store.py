"""Score store: current-state rows, f32 fidelity, insert-only paged seeding.

The store owns the five mutable score columns of a chunk. These oracles pin the
three contract edges the vector row cannot provide: every weight written is an
f32 value (so a seeded weight is bit-identical to the column it came from), a
chunk without a row resolves to its never-reinforced default, and seeding is an
insert-only, page-per-commit copy whose integrity is counted in source rows.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import struct
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy
import pytest

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Provenance
from mnemoseed_local.storage.score_store import (
    SCORE_SCHEMA_VERSION,
    ChunkScore,
    ChunkScores,
    InvalidChunkIdError,
    InvalidSourceScoreError,
    ScoreStore,
    ScoreUpdate,
    resolve_missing_score,
)
from mnemoseed_local.storage.version_gate import StorageVersionError

_PROFILE = "p1"
_DAY = 86400.0


def _f32(value: float) -> float:
    """The design's write quantization, spelled out independently of the code."""
    return float(numpy.float32(value))


def _store(tmp_path: Path) -> ScoreStore:
    return ScoreStore(tmp_path / "scores.db")


def _stamp(
    chunk_id: str,
    *,
    confidence: float = 1.0,
    ingested_at: float = 1_700_000_000.0,
    decay_weight: float = 1.0,
    baseline: float | None = None,
    consolidated: bool = False,
    source: str = "manual",
) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text="verbatim body",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        provenance=Provenance(asserted_by="user", source=source, confidence=confidence),
        decay_weight=decay_weight,
        last_reinforced=baseline,
        ingested_at=ingested_at,
        consolidated=consolidated,
    )


class _Source:
    """A paging source: rows are plain dicts, exactly what the driver projects."""

    def __init__(self, rows: Sequence[Mapping[str, Any]]) -> None:
        self._rows = list(rows)
        self.calls: list[tuple[int, int]] = []

    def read_score_page(self, offset: int, limit: int) -> Sequence[Mapping[str, Any]]:
        self.calls.append((offset, limit))
        return self._rows[offset : offset + limit]


def _row(
    chunk_id: str,
    *,
    decay: float = 0.5,
    baseline: float = 123.0,
    hit_count: int = 0,
    last_hit_at: float | None = None,
    reinforce_count: int = 0,
) -> dict[str, Any]:
    return {
        "chunk_id": chunk_id,
        "decay_weight": decay,
        "last_reinforced": baseline,
        "hit_count": hit_count,
        "last_hit_at": last_hit_at,
        "reinforce_count": reinforce_count,
    }


# ------------------------------------------------------------------- schema


def test_schema_carries_the_five_score_columns_and_no_sequence(tmp_path: Path) -> None:
    """The row is current state only: no event ledger, no write-sequence column."""
    store = _store(tmp_path)
    names = [row["name"] for row in store._conn().execute("PRAGMA table_info(chunk_score)")]
    assert names == [
        "chunk_id",
        "decay_weight",
        "last_reinforced",
        "hit_count",
        "last_hit_at",
        "reinforce_count",
    ]
    assert store.schema_version() == SCORE_SCHEMA_VERSION
    assert store.seed_state is None


def test_pragmas_mirror_the_sqlite_drivers(tmp_path: Path) -> None:
    """Same pragmas as the meta/graph drivers, checkpointing left at default."""
    conn = _store(tmp_path)._conn()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    # SQLite's default autocheckpoint (1,000 pages) is the documented baseline
    assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 1000


# -------------------------------------------------------------- write shape


def test_a_recall_batch_is_one_transaction(tmp_path: Path) -> None:
    """One recall's hits land in a single BEGIN IMMEDIATE / COMMIT pair."""
    store = _store(tmp_path)
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    store.apply(
        [ScoreUpdate(chunk_id=f"c{index}", decay_weight=0.5, last_reinforced=1.0) for index in range(20)]
    )

    assert sum(1 for statement in statements if statement.startswith("BEGIN IMMEDIATE")) == 1
    assert sum(1 for statement in statements if statement.startswith("COMMIT")) == 1
    assert store.count() == 20


def test_apply_rejects_a_null_chunk_id_without_writing(tmp_path: Path) -> None:
    """A NULL id would store a row no read can reach; the write refuses it."""
    store = _store(tmp_path)

    with pytest.raises(InvalidChunkIdError, match="chunk_id"):
        store.apply([ScoreUpdate(chunk_id=None, decay_weight=0.5, last_reinforced=1.0)])

    assert store.count() == 0
    assert store.change_seq() == 0


def test_record_new_rejects_a_null_chunk_id_before_any_row_of_the_batch(tmp_path: Path) -> None:
    """One NULL id refuses the whole batch: nothing lands and the sequence stays put."""
    store = _store(tmp_path)

    with pytest.raises(InvalidChunkIdError, match="chunk_id"):
        store.record_new(
            [
                ScoreUpdate(chunk_id="valid", decay_weight=0.5, last_reinforced=1.0),
                ScoreUpdate(chunk_id=None, decay_weight=0.5, last_reinforced=1.0),
            ]
        )

    assert store.count() == 0
    assert store.change_seq() == 0


def test_decay_weight_is_quantized_to_f32_on_every_write(tmp_path: Path) -> None:
    """A written weight is the f32 value, never the raw f64 the caller passed."""
    store = _store(tmp_path)
    raw = 1.0 / 3.0
    store.apply([ScoreUpdate(chunk_id="c1", decay_weight=raw, last_reinforced=1.0)])

    stored = store.get_many(["c1"])["c1"].decay_weight
    assert stored == _f32(raw)
    assert stored != raw
    assert struct.pack("<f", stored) == struct.pack("<f", raw)


def test_counters_accumulate_while_the_decay_state_is_replaced(tmp_path: Path) -> None:
    """Usage counters add up; the decay state is the caller's resolved value."""
    store = _store(tmp_path)
    store.apply([ScoreUpdate(chunk_id="c1", decay_weight=0.5, last_reinforced=10.0)])
    store.apply(
        [
            ScoreUpdate(
                chunk_id="c1",
                decay_weight=0.6,
                last_reinforced=20.0,
                hit_increment=1,
                last_hit_at=20.0,
                reinforce_increment=2,
            )
        ]
    )
    store.apply(
        [
            ScoreUpdate(
                chunk_id="c1", decay_weight=0.7, last_reinforced=30.0, hit_increment=1, last_hit_at=30.0
            )
        ]
    )

    row = store.get_many(["c1"])["c1"]
    assert row.decay_weight == pytest.approx(0.7)
    assert row.last_reinforced == pytest.approx(30.0)
    assert row.hit_count == 2
    assert row.last_hit_at == pytest.approx(30.0)
    assert row.reinforce_count == 2


def test_record_new_never_overwrites_an_advanced_row(tmp_path: Path) -> None:
    """A chunk-creating write cannot roll back a row another write advanced."""
    store = _store(tmp_path)
    store.apply([ScoreUpdate(chunk_id="c1", decay_weight=0.55, last_reinforced=999.0)])

    store.record_new(
        [
            ScoreUpdate(chunk_id="c1", decay_weight=1.0, last_reinforced=1.0),
            ScoreUpdate(chunk_id="c2", decay_weight=1.0, last_reinforced=2.0),
        ]
    )

    kept = store.get_many(["c1"])["c1"]
    assert kept.decay_weight == pytest.approx(0.55)
    assert kept.last_reinforced == pytest.approx(999.0)
    assert store.get_many(["c2"])["c2"].decay_weight == pytest.approx(1.0)


def test_get_many_and_delete_scores(tmp_path: Path) -> None:
    """Batch lookup omits unknown ids; deletion drops rows without touching others."""
    store = _store(tmp_path)
    store.apply(
        [
            ScoreUpdate(chunk_id=chunk_id, decay_weight=0.5, last_reinforced=1.0)
            for chunk_id in ("a", "b", "c")
        ]
    )

    assert set(store.get_many(["a", "b", "missing"])) == {"a", "b"}
    assert store.get_many([]) == {}

    store.delete_scores(["a", "c"])
    assert store.get_many(["a", "b", "c"]).keys() == {"b"}
    store.delete_scores([])
    assert store.count() == 1

    # Past SQLite's bind-variable budget the lookup splits into batches.
    many = [f"m{index}" for index in range(1200)]
    store.apply([ScoreUpdate(chunk_id=chunk_id, decay_weight=0.5, last_reinforced=1.0) for chunk_id in many])
    assert len(store.get_many(many)) == 1200


# ---------------------------------------------------------- missing-row default


def test_missing_row_resolves_the_never_reinforced_default() -> None:
    """No row means: decay from ingestion time, baseline at ingestion time."""
    chunk = _stamp("c1", confidence=0.8, ingested_at=1_700_000_000.0)
    resolved = resolve_missing_score(chunk, now=1_700_000_000.0)

    assert resolved.decay_weight == pytest.approx(0.8)
    assert resolved.last_reinforced == pytest.approx(1_700_000_000.0)
    assert resolved.hit_count == 0
    assert resolved.last_hit_at is None
    assert resolved.reinforce_count == 0


def test_missing_row_keeps_the_stamp_baseline_and_only_falls_back_when_null() -> None:
    """The row's own baseline wins; ``ingested_at`` is only a NULL fallback."""
    stamped = _stamp("kept", ingested_at=1_700_000_000.0, baseline=500.0)
    assert resolve_missing_score(stamped, now=1_800_000_000.0).last_reinforced == pytest.approx(500.0)

    unstamped = _stamp("fallback", ingested_at=1_700_000_000.0, baseline=None)
    assert resolve_missing_score(unstamped, now=1_800_000_000.0).last_reinforced == pytest.approx(
        1_700_000_000.0
    )


def test_missing_row_default_uses_the_consolidated_rate() -> None:
    """A consolidated chunk resolves its λ at three times the base rate."""
    now = 1_700_000_000.0 + 100 * _DAY
    plain = resolve_missing_score(_stamp("plain", ingested_at=1_700_000_000.0), now=now).decay_weight
    consolidated = resolve_missing_score(
        _stamp("merged", ingested_at=1_700_000_000.0, consolidated=True), now=now
    ).decay_weight

    assert 0.0 < consolidated < plain <= 1.0


# ------------------------------------------------------------------- seeding


def test_seed_copies_the_source_columns(tmp_path: Path) -> None:
    store = _store(tmp_path)
    source = _Source(
        [
            _row("a", decay=1.0 / 3.0, baseline=11.0, hit_count=2, last_hit_at=12.0, reinforce_count=3),
            _row("b", decay=0.75, baseline=21.0),
        ]
    )

    assert store.seed(source) == 2

    row = store.get_many(["a"])["a"]
    assert row == ChunkScore(
        chunk_id="a",
        decay_weight=_f32(1.0 / 3.0),
        last_reinforced=11.0,
        hit_count=2,
        last_hit_at=12.0,
        reinforce_count=3,
    )
    assert store.seeded_rows == 2
    assert store.seed_state == "complete"
    assert store.seeded_at is not None


def test_seeded_weights_are_bit_identical_to_the_f32_source(tmp_path: Path) -> None:
    """AC-3: seeding preserves the vector column's f32 value exactly."""
    store = _store(tmp_path)
    raws = [1.0 / 3.0, 0.1, 0.35, 0.7, 0.937]
    source = _Source([_row(f"c{index}", decay=raw) for index, raw in enumerate(raws)])

    store.seed(source)

    seeded = store.get_many([f"c{index}" for index in range(len(raws))])
    for index, raw in enumerate(raws):
        weight = seeded[f"c{index}"].decay_weight
        assert struct.pack("<f", weight) == struct.pack("<f", raw)
        assert weight == _f32(raw)
        assert math.isfinite(weight) and 0.0 <= weight <= 1.0


def test_seed_pages_the_source_and_commits_per_page(tmp_path: Path) -> None:
    """Every page is its own transaction; the scan stops on a short page."""
    store = _store(tmp_path)
    source = _Source([_row(f"c{index}", decay=0.5) for index in range(5)])
    statements: list[str] = []
    store._conn().set_trace_callback(statements.append)

    assert store.seed(source, page_size=2) == 5

    assert source.calls == [(0, 2), (2, 2), (4, 2)]
    # one transaction opens the run, one commits each page, one closes it
    assert sum(1 for statement in statements if statement.startswith("BEGIN IMMEDIATE")) == 5
    assert store.count() == 5


def test_seed_never_overwrites_an_existing_row(tmp_path: Path) -> None:
    """A reinforcement that raced the copy is never rolled back to the source."""
    store = _store(tmp_path)
    source = _Source([_row("a", decay=0.40, baseline=123.0), _row("b", decay=0.40, baseline=123.0)])
    store.apply([ScoreUpdate(chunk_id="a", decay_weight=0.55, last_reinforced=999.0)])

    assert store.seed(source) == 2

    kept = store.get_many(["a"])["a"]
    assert kept.decay_weight == pytest.approx(0.55)
    assert kept.last_reinforced == pytest.approx(999.0)
    assert store.get_many(["b"])["b"].decay_weight == _f32(0.40)


def test_seed_counts_source_rows_read_not_sqlite_changes(tmp_path: Path) -> None:
    """Skipped rows still count: integrity is source rows read, not changes."""
    store = _store(tmp_path)
    source = _Source([_row("a"), _row("b"), _row("c")])
    store.apply([ScoreUpdate(chunk_id="a", decay_weight=0.9, last_reinforced=1.0)])
    store.apply([ScoreUpdate(chunk_id="b", decay_weight=0.9, last_reinforced=1.0)])

    assert store.seed(source) == 3

    # two of the three inserts changed nothing, yet the progress counter saw all
    assert store.seeded_rows == 3
    assert store.count() == 3
    changes = store._conn().total_changes
    assert changes >= 3


def test_seed_rejects_a_non_finite_source_weight(tmp_path: Path) -> None:
    """A NaN/inf source value fails loudly instead of being silently stored."""
    store = _store(tmp_path)

    with pytest.raises(InvalidSourceScoreError) as raised:
        store.seed(_Source([_row("bad", decay=math.nan)]))
    assert raised.value.chunk_id == "bad"

    with pytest.raises(InvalidSourceScoreError):
        store.seed(_Source([_row("bad", decay=math.inf)]))


def test_seed_rejects_a_weight_outside_the_unit_range(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(InvalidSourceScoreError):
        store.seed(_Source([_row("bad", decay=1.5)]))


def test_seed_raises_on_a_null_chunk_id(tmp_path: Path) -> None:
    """A NULL source id is corruption, never the literal id ``None``."""
    store = _store(tmp_path)
    rows = [_row("a")]
    rows[0]["chunk_id"] = None
    with pytest.raises(InvalidSourceScoreError, match="chunk_id"):
        store.seed(_Source(rows))
    assert store.count() == 0
    assert store.change_seq() == 0


def test_seed_raises_on_a_null_baseline(tmp_path: Path) -> None:
    """``last_reinforced`` is NOT NULL here; a NULL source row is corruption."""
    store = _store(tmp_path)
    rows = [_row("a")]
    rows[0]["last_reinforced"] = None
    with pytest.raises(InvalidSourceScoreError):
        store.seed(_Source(rows))


def test_seed_rejects_a_non_finite_baseline(tmp_path: Path) -> None:
    """A NaN/inf baseline is corruption too, and fails with the same named error."""
    store = _store(tmp_path)
    for bad in (math.nan, math.inf, -math.inf):
        rows = [_row("bad")]
        rows[0]["last_reinforced"] = bad
        with pytest.raises(InvalidSourceScoreError) as raised:
            store.seed(_Source(rows))
        assert raised.value.chunk_id == "bad"
    assert store.count() == 0


def test_seed_is_idempotent_on_the_copy(tmp_path: Path) -> None:
    store = _store(tmp_path)
    source = _Source([_row("a"), _row("b")])
    store.seed(source)
    after_first = store.get_many(["a", "b"])

    store.seed(source)

    assert store.get_many(["a", "b"]) == after_first


def test_start_seed_runs_on_a_background_thread_and_is_a_no_op_once_complete(
    tmp_path: Path,
) -> None:
    """The boot path never waits: the copy is a daemon thread that joins later."""
    store = _store(tmp_path)
    source = _Source([_row(f"c{index}") for index in range(40)])

    thread = store.start_seed(source, page_size=10)
    assert thread is not None
    assert thread is not threading.current_thread()
    thread.join(timeout=30)
    assert not thread.is_alive()

    assert store.seed_state == "complete"
    assert store.seeded_rows == 40
    assert store.count() == 40

    # a completed copy is not restarted
    assert store.start_seed(source) is None


class _Barrier:
    """Park the seeding thread at a known point until the test releases it."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.released = threading.Event()

    def wait(self) -> None:
        self.entered.set()
        if not self.released.wait(30.0):  # pragma: no cover - a wedged test run
            raise AssertionError("the test never released the seeding thread")


class _ParkingSource(_Source):
    """A paging source that parks the reader just after a given offset's page."""

    def __init__(self, rows: Sequence[Mapping[str, Any]], *, park_at: int, barrier: _Barrier) -> None:
        super().__init__(rows)
        self._park_at = park_at
        self._barrier = barrier

    def read_score_page(self, offset: int, limit: int) -> Sequence[Mapping[str, Any]]:
        rows = super().read_score_page(offset, limit)
        if offset == self._park_at:
            self._barrier.wait()
        return rows


class _RetiredSource:
    """A source whose dataset was rebuilt without the columns it copies.

    Standing in for the driver's own refusal: a rebuilt dataset has no columns
    left, so the projection raises instead of returning an empty page that would
    read as "nothing to copy".
    """

    def read_score_page(self, offset: int, limit: int) -> Sequence[Mapping[str, Any]]:
        raise StorageVersionError("this dataset was rebuilt: there is no source left to seed from")


class _TouchingSource(_Source):
    """A paging source that reads a public store method from the seeding thread."""

    def __init__(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        store: ScoreStore,
        park_at: int,
        barrier: _Barrier,
        seen: list[int],
    ) -> None:
        super().__init__(rows)
        self._store = store
        self._park_at = park_at
        self._barrier = barrier
        self._seen = seen

    def read_score_page(self, offset: int, limit: int) -> Sequence[Mapping[str, Any]]:
        rows = super().read_score_page(offset, limit)
        if offset == self._park_at:
            self._seen.append(self._store.count())
            self._barrier.wait()
            self._seen.append(self._store.count())
        return rows


def _meta_of(db: Path) -> tuple[dict[str, str], int]:
    """Read ``score_meta`` and the row count straight from the file, no store."""
    raw = sqlite3.connect(db)
    try:
        meta = {str(key): str(value) for key, value in raw.execute("SELECT key, value FROM score_meta")}
        count = int(raw.execute("SELECT COUNT(*) FROM chunk_score").fetchone()[0])
    finally:
        raw.close()
    return meta, count


def test_close_leaves_an_in_flight_seed_transaction_to_its_own_thread(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Teardown must never pull a live handle out from under the seeding thread.

    The copy is parked inside its completion transaction (the clock is read
    there), so ``close`` provably lands while that transaction is open: the own
    thread runs it to its commit, and the closed pool refuses everyone else.
    """
    db = tmp_path / "scores.db"
    barrier = _Barrier()

    def clock() -> float:
        barrier.wait()
        return 1_700_000_000.0

    store = ScoreStore(db, clock=clock)
    source = _Source([_row(f"c{index}", decay=0.5, baseline=1.0) for index in range(5)])
    thread = store.start_seed(source)
    assert thread is not None
    assert barrier.entered.wait(30.0)

    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.score_store"):
        store.close()
        store.close()  # a second teardown must close nothing twice
        assert not barrier.released.is_set()
        barrier.released.set()
        thread.join(30.0)

    assert not thread.is_alive()
    assert [record.getMessage() for record in caplog.records] == []

    meta, count = _meta_of(db)
    assert meta["seed_state"] == "complete"
    assert meta["seeded_rows"] == "5"
    assert count == 5

    # the pool stays closed: no thread may open a connection after teardown
    with pytest.raises(sqlite3.ProgrammingError):
        store.count()
    assert store.start_seed(source) is None


def test_close_between_pages_stops_the_copy_at_the_page_boundary(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A stop is cooperative: the copy starts no further transaction and leaves
    the resumable ``running`` state behind, without logging a fault."""
    db = tmp_path / "scores.db"
    barrier = _Barrier()
    store = ScoreStore(db)
    source = _ParkingSource(
        [_row(f"c{index}", decay=0.5, baseline=1.0) for index in range(20)],
        park_at=10,
        barrier=barrier,
    )
    thread = store.start_seed(source, page_size=10)
    assert thread is not None
    assert barrier.entered.wait(30.0)

    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.score_store"):
        store.close()
        barrier.released.set()
        thread.join(30.0)

    assert not thread.is_alive()
    assert [record.getMessage() for record in caplog.records] == []

    meta, count = _meta_of(db)
    assert meta["seed_state"] == "running"
    assert meta["seeded_rows"] == "10"
    assert "seeded_at" not in meta
    assert count == 10


def test_close_after_the_copy_finished_is_a_no_op(tmp_path: Path) -> None:
    """Both orders are safe: closing a store whose copy already completed."""
    store = _store(tmp_path)
    source = _Source([_row("a", decay=0.5, baseline=1.0)])
    thread = store.start_seed(source)
    assert thread is not None
    thread.join(30.0)

    store.close()
    store.close()

    meta, count = _meta_of(tmp_path / "scores.db")
    assert meta["seed_state"] == "complete"
    assert count == 1


def test_a_private_open_that_fails_reaches_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open that fails for any reason must be logged, not die in the thread.

    The next start resumes the copy, so a silent thread would leave the store
    permanently unseeded behind a default one-line traceback on stderr.
    """
    db = tmp_path / "scores.db"
    store = _store(tmp_path)
    source = _Source([_row(f"c{index}", decay=0.5, baseline=1.0) for index in range(5)])

    def refuse_open(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.score_store"):
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", refuse_open)
            thread = store.start_seed(source)
            assert thread is not None
            thread.join(30.0)

    assert not thread.is_alive()
    assert [record.getMessage() for record in caplog.records] == [
        "score-store seeding stopped early; it resumes on the next start"
    ]

    meta, count = _meta_of(db)
    assert "seed_state" not in meta
    assert count == 0

    resumed = store.start_seed(source)
    assert resumed is not None
    resumed.join(30.0)
    meta, count = _meta_of(db)
    assert meta["seed_state"] == "complete"
    assert count == 5


def test_a_rebuilt_dataset_never_promises_a_resume_that_cannot_happen(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A copy has nothing to resume from once the source's columns are gone.

    The migration removes the columns this copy reads, so the source refuses.
    The log has to say that — a fixed "it resumes on the next start" would
    promise a copy that can never run again.
    """
    store = _store(tmp_path)
    source = _RetiredSource()

    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.score_store"):
        thread = store.start_seed(source)
        assert thread is not None
        thread.join(30.0)

    assert not thread.is_alive()
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert messages[0].startswith("score-store seeding cannot resume:")
    assert "no source left" in messages[0]
    assert "resumes on the next start" not in messages[0]
    assert store.seed_state != "complete"


def test_a_private_open_that_loses_to_teardown_stays_quiet(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Teardown winning the open race is benign: it copies nothing and logs nothing."""
    db = tmp_path / "scores.db"
    store = _store(tmp_path)
    source = _Source([_row("a", decay=0.5, baseline=1.0)])
    pool = store._conns
    open_private = pool.open_private

    def open_after_teardown() -> sqlite3.Connection:
        store.close()
        return open_private()

    monkeypatch.setattr(pool, "open_private", open_after_teardown)
    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.score_store"):
        thread = store.start_seed(source)
        assert thread is not None
        thread.join(30.0)

    assert not thread.is_alive()
    assert [record.getMessage() for record in caplog.records] == []

    meta, count = _meta_of(db)
    assert "seed_state" not in meta
    assert count == 0


def test_seed_thread_public_calls_resolve_to_its_own_handle(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The seed thread never reads through a handle the pool can close under it.

    A public read made from the seeding thread after teardown still answers from
    the handle that thread owns, and the copy is not logged as a fault.
    """
    db = tmp_path / "scores.db"
    barrier = _Barrier()
    store = ScoreStore(db)
    seen: list[int] = []
    source = _TouchingSource(
        [_row(f"c{index}", decay=0.5, baseline=1.0) for index in range(20)],
        store=store,
        park_at=10,
        barrier=barrier,
        seen=seen,
    )
    thread = store.start_seed(source, page_size=10)
    assert thread is not None
    assert barrier.entered.wait(30.0)

    with caplog.at_level(logging.WARNING, logger="mnemoseed_local.storage.score_store"):
        store.close()
        barrier.released.set()
        thread.join(30.0)

    assert not thread.is_alive()
    assert seen == [10, 10]
    assert [record.getMessage() for record in caplog.records] == []


def test_store_is_usable_from_several_threads(tmp_path: Path) -> None:
    """One connection per thread, like the other SQLite drivers."""
    store = _store(tmp_path)

    def write(index: int) -> None:
        store.apply([ScoreUpdate(chunk_id=f"t{index}", decay_weight=0.5, last_reinforced=1.0)])

    threads = [threading.Thread(target=write, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert store.count() == 4
    assert isinstance(store._conn(), sqlite3.Connection)


# --------------------------------------------------------- change sequence


def test_a_fresh_store_carries_no_change_sequence(tmp_path: Path) -> None:
    """A home that never mutated ``chunk_score`` has no counter row and reads 0."""
    store = _store(tmp_path)
    assert store.change_seq() == 0
    meta, _count = _meta_of(tmp_path / "scores.db")
    assert "change_seq" not in meta


def test_change_seq_is_strictly_increasing_across_every_mutation(tmp_path: Path) -> None:
    """One bump per mutating transaction; a write with nothing in it counts nothing."""
    store = _store(tmp_path)
    seen = [store.change_seq()]
    store.apply([ScoreUpdate(chunk_id="a", decay_weight=0.5, last_reinforced=1.0)])
    seen.append(store.change_seq())
    store.record_new([ScoreUpdate(chunk_id="b", decay_weight=0.5, last_reinforced=1.0)])
    seen.append(store.change_seq())
    store.delete_scores(["a"])
    seen.append(store.change_seq())
    store.apply([])
    seen.append(store.change_seq())
    assert store.seed(_Source([_row("c"), _row("d"), _row("e")]), page_size=2) == 3
    seen.append(store.change_seq())

    assert seen == [0, 1, 2, 3, 3, 5]


def test_reseeding_never_resets_the_sequence(tmp_path: Path) -> None:
    """A second copy over the same table goes on counting, never back to zero."""
    store = _store(tmp_path)
    store.seed(_Source([_row("a")]))
    first = store.change_seq()
    store.seed(_Source([_row("a")]))

    assert first == 1
    assert store.change_seq() > first


def test_change_seq_is_stored_as_text_like_every_meta_value(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.apply([ScoreUpdate(chunk_id="a", decay_weight=0.5, last_reinforced=1.0)])

    raw = sqlite3.connect(tmp_path / "scores.db")
    try:
        stored = raw.execute(
            "SELECT value, typeof(value) FROM score_meta WHERE key = 'change_seq'"
        ).fetchone()
    finally:
        raw.close()

    assert stored == ("1", "text")


def test_a_rolled_back_write_leaves_the_rows_and_the_sequence_unchanged(tmp_path: Path) -> None:
    """The bump rides the write's transaction: a refused write carries neither."""
    store = _store(tmp_path)
    store.apply([ScoreUpdate(chunk_id="a", decay_weight=0.5, last_reinforced=1.0)])
    before = store.change_seq()

    # A NaN weight binds as NULL, which the NOT NULL column refuses.
    with pytest.raises(sqlite3.IntegrityError):
        store.apply([ScoreUpdate(chunk_id="b", decay_weight=math.nan, last_reinforced=1.0)])

    assert store.change_seq() == before
    assert store.count() == 1


def test_a_second_thread_sees_the_committed_sequence(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.apply([ScoreUpdate(chunk_id="a", decay_weight=0.5, last_reinforced=1.0)])
    seen: list[int] = []

    def read() -> None:
        seen.append(store.change_seq())

    thread = threading.Thread(target=read)
    thread.start()
    thread.join(timeout=30)

    assert seen == [1]


def test_the_score_port_carries_the_change_sequence(tmp_path: Path) -> None:
    """The read side asks the port for the counter, so it never learns sqlite."""
    assert hasattr(ChunkScores, "change_seq")
    port: ChunkScores = _store(tmp_path)
    assert port.change_seq() == 0

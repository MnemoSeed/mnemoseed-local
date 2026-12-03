"""Score store: current-state rows, f32 fidelity, insert-only paged seeding.

The store owns the five mutable score columns of a chunk. These oracles pin the
three contract edges the vector row cannot provide: every weight written is an
f32 value (so a seeded weight is bit-identical to the column it came from), a
chunk without a row resolves to its never-reinforced default, and seeding is an
insert-only, page-per-commit copy whose integrity is counted in source rows.
"""

from __future__ import annotations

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
    InvalidSourceScoreError,
    ScoreStore,
    ScoreUpdate,
    resolve_missing_score,
)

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

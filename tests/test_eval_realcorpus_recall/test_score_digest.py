import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate
from mnemoseed_local.storage.version_gate import StorageMarker

_EXPECTED = "47b75feebfc7bfaf8320d4effb4dac285081227f85c8a258a2aacd5c3e15b5cd"
_MARKER = StorageMarker(2, "paired-01", 1.0)
_IDS = ("z", "猫")
_CANONICAL = (
    ScoreUpdate("z", 0.5, 1.0, 2, None, 3),
    ScoreUpdate("猫", 0.25, 2.0, 4, 0.0, 5),
)


def _build(
    root: Path,
    updates: Sequence[ScoreUpdate] = _CANONICAL,
    *,
    dataset_id: str = "paired-01",
) -> Path:
    path = root / "scores.db"
    store = ScoreStore(path, clock=lambda: 1.0)
    store.pair_dataset(dataset_id)
    store.record_new(updates)
    store.close()
    return path


def _mutate(path: Path, statements: Sequence[str]) -> None:
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        for statement in statements:
            conn.execute(statement)


@contextmanager
def _read(
    path: Path,
    *,
    query_only: bool = True,
    begin: bool = True,
    setup: Sequence[str] = (),
) -> Iterator[sqlite3.Connection]:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
        for statement in setup:
            conn.execute(statement)
        if query_only:
            conn.execute("PRAGMA query_only=ON")
        if begin:
            conn.execute("BEGIN")
            assert conn.in_transaction
        yield conn
        if begin and query_only:
            assert conn.in_transaction
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO main.score_meta(key, value) VALUES ('probe', 'x')")
            assert conn.in_transaction


def _digest(
    conn: sqlite3.Connection,
    marker: StorageMarker = _MARKER,
    visible_ids: Sequence[str] = _IDS,
) -> str:
    from mnemoseed_local.eval.realcorpus_recall.score_digest import score_digest

    return score_digest(conn, marker=marker, visible_ids=visible_ids)


_NON_BMP_EXPECTED = "95873707cdb55b06218800752c61bb786597c953a8b1b327781dd4e3fa70deac"
_ZERO_EXPECTED = "d205b3ca043fd194c3a963d4f9c7f136bcccd8443cfc70501771a88b806bc3e3"


def test_canonical_digest_order_and_non_bmp(tmp_path: Path) -> None:
    path = _build(tmp_path)
    with _read(path) as conn:
        assert _digest(conn) == _EXPECTED
    reverse = _build(tmp_path / "reverse", tuple(reversed(_CANONICAL)))
    with _read(reverse) as conn:
        assert _digest(conn, visible_ids=tuple(reversed(_IDS))) == _EXPECTED
    rows = (("😀", 0.5, 1.0, 2, None, 3), ("\ue000", 0.25, 2.0, 4, 0.0, 5))
    path = _build(tmp_path / "nonbmp", tuple(ScoreUpdate(*row) for row in rows))
    with _read(path) as conn:
        assert _digest(conn, visible_ids=("\U0001f600", "\ue000")) == _NON_BMP_EXPECTED


def test_metadata_times_negative_zero_and_changed_pair(tmp_path: Path) -> None:
    path = _build(tmp_path)
    _mutate(
        path,
        (
            "UPDATE score_meta SET value='999.0' WHERE key='dataset_id_paired_at'",
            "UPDATE score_meta SET value='42' WHERE key='change_seq'",
            "INSERT INTO score_meta VALUES('seed_state','complete'),('seeded_at','123.5')",
            "INSERT INTO score_meta VALUES('seeded_rows','1')",
        ),
    )
    with _read(path) as conn:
        assert _digest(conn, marker=StorageMarker(2, "paired-01", 123.0)) == _EXPECTED
    zero = _build(tmp_path / "zero", (ScoreUpdate("z", 0.0, 1.0, 2, None, 3),))
    negative = _build(tmp_path / "negative", (ScoreUpdate("z", -0.0, 1.0, 2, None, 3),))
    with _read(zero) as conn:
        expected = _digest(conn, visible_ids=("z",))
    with _read(negative) as conn:
        assert _digest(conn, visible_ids=("z",)) == expected
    assert expected == _ZERO_EXPECTED
    changed = _build(tmp_path / "changed", dataset_id="paired-02")
    with _read(changed) as conn:
        assert _digest(conn, marker=StorageMarker(2, "paired-02", 1.0)) != _EXPECTED


@pytest.mark.parametrize("page_size", (1024, 8192))
def test_page_size_and_vacuum_do_not_change_digest(tmp_path: Path, page_size: int) -> None:
    path = _build(tmp_path)
    _mutate(path, ("PRAGMA journal_mode=DELETE", f"PRAGMA page_size={page_size}", "VACUUM"))
    with _read(path) as conn:
        assert conn.execute("PRAGMA page_size").fetchone()[0] == page_size
        assert _digest(conn) == _EXPECTED


def test_temp_tables_do_not_shadow_main(tmp_path: Path) -> None:
    path = _build(tmp_path)
    setup = (
        "CREATE TEMP TABLE chunk_score (chunk_id TEXT)",
        "CREATE TEMP TABLE score_meta (key TEXT, value TEXT)",
        "INSERT INTO score_meta VALUES ('schema_version', '999')",
    )
    with _read(path, setup=setup) as conn:
        assert _digest(conn) == _EXPECTED


@pytest.mark.parametrize(
    "statement",
    (
        "UPDATE chunk_score SET decay_weight=0.6 WHERE chunk_id='z'",
        "UPDATE chunk_score SET last_reinforced=1.5 WHERE chunk_id='z'",
        "UPDATE chunk_score SET hit_count=9 WHERE chunk_id='z'",
        "UPDATE chunk_score SET last_hit_at=0.0 WHERE chunk_id='z'",
        "UPDATE chunk_score SET reinforce_count=8 WHERE chunk_id='z'",
    ),
)
def test_each_score_change_changes_digest(tmp_path: Path, statement: str) -> None:
    path = _build(tmp_path)
    _mutate(path, (statement,))
    with _read(path) as conn:
        assert _digest(conn) != _EXPECTED


def test_wal_committed_pending_and_rollback(tmp_path: Path) -> None:
    path = _build(tmp_path, (ScoreUpdate("z", 0.25, 1.0, 2, None, 3),))
    ids = ("z",)
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with _read(path) as conn:
            baseline = _digest(conn, visible_ids=ids)
        writer.execute("BEGIN")
        writer.execute("UPDATE chunk_score SET decay_weight=0.75 WHERE chunk_id='z'")
        writer.execute("COMMIT")
        with _read(path) as conn:
            committed = _digest(conn, visible_ids=ids)
        assert committed != baseline
        writer.execute("BEGIN")
        writer.execute("UPDATE chunk_score SET decay_weight=0.875 WHERE chunk_id='z'")
        with _read(path) as conn:
            assert _digest(conn, visible_ids=ids) == committed
        writer.execute("ROLLBACK")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with _read(path) as conn:
            assert _digest(conn, visible_ids=ids) == committed


_BAD_VALUES = (
    *((column, value) for column in ("hit_count", "reinforce_count") for value in ("-1", "1.5")),
    *(("decay_weight", value) for value in ("'x'", "9e999", "-0.1", "1.1")),
    *(("last_reinforced", value) for value in ("'x'", "9e999")),
    *(("last_hit_at", value) for value in ("'x'", "9e999")),
)

_REJECT_CASES = (
    ((), StorageMarker(2, "other", 1.0), _IDS),
    ((), StorageMarker(1, "paired-01", 1.0), _IDS),
    ((), StorageMarker(2, "paired-01", float("nan")), _IDS),
    ((), StorageMarker(2, "paired-01", float("inf")), _IDS),
    (("DELETE FROM score_meta WHERE key='schema_version'",), _MARKER, _IDS),
    (("UPDATE score_meta SET value='2' WHERE key='schema_version'",), _MARKER, _IDS),
    (("UPDATE score_meta SET value='x' WHERE key='schema_version'",), _MARKER, _IDS),
    (("DROP TABLE chunk_score",), _MARKER, _IDS),
    (("DROP TABLE score_meta",), _MARKER, _IDS),
    (("INSERT INTO score_meta(key, value) VALUES ('mystery', '1')",), _MARKER, _IDS),
    (("DELETE FROM score_meta WHERE key='dataset_id'",), _MARKER, _IDS),
    (("DELETE FROM score_meta WHERE key='dataset_id_paired_at'",), _MARKER, _IDS),
    (("UPDATE score_meta SET value='nan' WHERE key='dataset_id_paired_at'",), _MARKER, _IDS),
    (("UPDATE score_meta SET value='inf' WHERE key='dataset_id_paired_at'",), _MARKER, _IDS),
    (("ALTER TABLE chunk_score ADD COLUMN extra TEXT",), _MARKER, _IDS),
    (
        (
            "INSERT INTO score_meta(key,value) VALUES('seed_state','running'),('seeded_at','1.0')",
            "INSERT INTO score_meta(key,value) VALUES('seeded_rows','2')",
        ),
        _MARKER,
        _IDS,
    ),
    (
        ("INSERT INTO score_meta(key,value) VALUES('seed_state','complete'),('seeded_at','1.0')",),
        _MARKER,
        _IDS,
    ),
    (
        ("INSERT INTO score_meta VALUES(NULL,'1')",),
        _MARKER,
        _IDS,
    ),
    (("UPDATE chunk_score SET chunk_id=NULL WHERE chunk_id='z'",), _MARKER, _IDS),
    (("UPDATE chunk_score SET chunk_id='' WHERE chunk_id='z'",), _MARKER, _IDS),
    (("UPDATE score_meta SET value='x' WHERE key='change_seq'",), _MARKER, _IDS),
    (
        (
            "INSERT INTO score_meta VALUES('seed_state','complete'),('seeded_at','1.0')",
            "INSERT INTO score_meta VALUES('seeded_rows','1.5')",
        ),
        _MARKER,
        _IDS,
    ),
    (
        (
            "INSERT INTO score_meta VALUES('seed_state','complete'),('seeded_at','inf')",
            "INSERT INTO score_meta VALUES('seeded_rows','1')",
        ),
        _MARKER,
        _IDS,
    ),
    ((), _MARKER, ("",)),
    ((), _MARKER, ("z", "")),
    ((), _MARKER, ()),
    ((), _MARKER, ("z",)),
    ((), _MARKER, ("z", "猫", "ghost")),
    ((), _MARKER, ("z", "ghost")),
    ((), _MARKER, ("z", "z")),
    ((), _MARKER, ("z", None)),
    ((), _MARKER, ("dog", "猫")),
    *(
        ((f"UPDATE chunk_score SET {column}={value} WHERE chunk_id='z'",), _MARKER, _IDS)
        for column, value in _BAD_VALUES
    ),
)


@pytest.mark.parametrize(("statements", "marker", "visible_ids"), _REJECT_CASES)
def test_rejects_invalid_inputs(
    tmp_path: Path,
    statements: Sequence[str],
    marker: StorageMarker,
    visible_ids: Sequence[str],
) -> None:
    path = _build(tmp_path)
    if statements:
        _mutate(path, statements)
    before = path.read_bytes()
    with _read(path) as conn, pytest.raises(InvalidRun):
        _digest(conn, marker=marker, visible_ids=visible_ids)
    assert path.read_bytes() == before


@pytest.mark.parametrize(("query_only", "begin"), ((True, False), (False, True)))
def test_rejects_untrusted_connection(tmp_path: Path, query_only: bool, begin: bool) -> None:
    path = _build(tmp_path)
    before = path.read_bytes()
    with _read(path, query_only=query_only, begin=begin) as conn:
        with pytest.raises(InvalidRun):
            _digest(conn)
    assert path.read_bytes() == before

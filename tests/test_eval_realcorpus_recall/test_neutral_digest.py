"""Writable-state digest of an evaluation home: byte layout, coverage and read-only guarantees."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from mnemoseed_local.eval.realcorpus_recall import neutral
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate

_DESCRIPTOR = {
    "schema": "MNEMOSEED-WRITABLE-STATE/1",
    "root": "work-home",
    "order": "relative posix path, UTF-8 bytes",
    "line": {"dir": "Y", "file": "F", "sqlite": "D"},
    "file": "<tag><lp path><u64be size><32-byte sha256>",
    "sqlite": "<tag><lp path><32-byte table_digest>",
    "dir": "<tag><lp path>",
    "lp": "<u32be length><bytes>",
    "excluded_suffixes": ["-wal", "-shm", "-journal"],
    "excluded_relpaths": ["daemon.log", "daemon.log.1", "secrets/daemon.credential.key"],
}

_TINY_CONFIG = (
    'preset = "embedded"\n'
    "[storage.vector]\n"
    'uri = "chunks.lance"\n'
    "dimensions = 4\n"
    "[storage.graph]\n"
    'path = "graph.db"\n'
    "[storage.meta]\n"
    'path = "meta.db"\n'
)


def _lp(value: str | bytes) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return struct.pack(">I", len(raw)) + raw


def _row(*values: object) -> bytes:
    parts = [b"R", struct.pack(">I", len(values))]
    for value in values:
        if value is None:
            parts.append(b"n")
        elif isinstance(value, bool):
            parts.append(b"b\x01" if value else b"b\x00")
        elif isinstance(value, int):
            parts.append(b"i" + struct.pack(">q", value))
        elif isinstance(value, float):
            parts.append(b"f" + struct.pack(">d", value))
        elif isinstance(value, str):
            parts.append(b"t" + _lp(value))
        elif isinstance(value, bytes):
            parts.append(b"x" + _lp(value))
        else:  # pragma: no cover
            raise AssertionError(type(value))
    return b"".join(parts)


def _table_digest(conn: sqlite3.Connection) -> str:
    schema_rows = conn.execute(
        "SELECT type, name, coalesce(sql, '') FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    parts = [b"MNEMOSEED-TABLE-DIGEST/1\n"]
    for kind, name, sql in schema_rows:
        parts.append(b"O" + _lp(kind) + _lp(name) + _lp(sql))
    for kind, name, _sql in schema_rows:
        if kind != "table":
            continue
        quoted = '"' + name.replace('"', '""') + '"'
        cols = [str(row[1]) for row in conn.execute(f"PRAGMA table_info({quoted})").fetchall()]
        rows = sorted(_row(*row) for row in conn.execute(f"SELECT * FROM {quoted}").fetchall())
        block = b"".join(struct.pack(">I", len(row)) + row for row in rows)
        parts.append(b"T" + _lp(name) + _lp(",".join(cols)) + hashlib.sha256(block).digest())
    return hashlib.sha256(b"".join(parts)).hexdigest()


def _descriptor_sha() -> str:
    encoded = json.dumps(
        _DESCRIPTOR,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _line_sqlite(rel: str, digest_hex: str) -> bytes:
    return b"D" + _lp(rel) + bytes.fromhex(digest_hex)


def _line_file(rel: str, data: bytes) -> bytes:
    return b"F" + _lp(rel) + struct.pack(">Q", len(data)) + hashlib.sha256(data).digest()


def _line_dir(rel: str) -> bytes:
    return b"Y" + _lp(rel)


def _make_note_tables(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE note (k TEXT PRIMARY KEY, v INTEGER, flag INTEGER)")
    conn.execute("INSERT INTO note (k, v, flag) VALUES ('x', 1, 0)")
    conn.execute("INSERT INTO note (k, v, flag) VALUES ('y', NULL, 1)")
    conn.execute("CREATE TABLE extra (a INTEGER, b TEXT)")
    conn.execute("INSERT INTO extra (a, b) VALUES (-2, 'b')")
    conn.execute("INSERT INTO extra (a, b) VALUES (5, 'a')")
    conn.execute("CREATE INDEX note_v ON note(v)")


def _tiny_home(root: Path) -> Path:
    home = root / "tiny"
    home.mkdir(parents=True)
    (home / "config.toml").write_bytes(_TINY_CONFIG.encode("utf-8"))
    (home / "a.txt").write_bytes(b"hello\n")
    (home / "sub").mkdir()
    (home / "sub" / "b.txt").write_bytes(b"")
    (home / "empty").mkdir()
    (home / "secrets").mkdir()
    (home / "secrets" / "daemon.credential.key").write_bytes(b"k")
    (home / "daemon.log").write_bytes(b"x")
    with closing(sqlite3.connect(home / "meta.db")) as conn:
        _make_note_tables(conn)
        conn.commit()
    (home / "meta.db-wal").write_bytes(b"w")
    return home


def _tiny_lines(meta_digest: str) -> list[bytes]:
    return [
        _line_file("a.txt", b"hello\n"),
        _line_file("config.toml", _TINY_CONFIG.encode("utf-8")),
        _line_dir("empty"),
        _line_sqlite("meta.db", meta_digest),
        _line_dir("secrets"),
        _line_dir("sub"),
        _line_file("sub/b.txt", b""),
    ]


def _tiny_expected(meta_digest: str) -> str:
    header = b"MNEMOSEED-WRITABLE-STATE/1\n"
    body = header + _descriptor_sha().encode("ascii") + b"".join(_tiny_lines(meta_digest))
    return hashlib.sha256(body).hexdigest()


def test_header_literals_pinned() -> None:
    assert (
        neutral.DIGEST_HEADER == b"MNEMOSEED-WRITABLE-STATE/1\n"
        and neutral.TABLE_HEADER == b"MNEMOSEED-TABLE-DIGEST/1\n"
        and neutral.DIGEST_SCHEMA == "MNEMOSEED-WRITABLE-STATE/1"
    )


def test_coverage_descriptor_matches_pinned_literal() -> None:
    assert neutral.COVERAGE_DESCRIPTOR == _DESCRIPTOR
    assert neutral.coverage_sha256() == _descriptor_sha()
    assert neutral.EXCLUDED_SUFFIXES == ("-wal", "-shm", "-journal")
    assert neutral.EXCLUDED_RELPATHS == (
        "daemon.log",
        "daemon.log.1",
        "secrets/daemon.credential.key",
    )


def test_encode_row_known_answer() -> None:
    expected = (
        b"R"
        + b"\x00\x00\x00\x06"
        + b"n"
        + b"b\x01"
        + b"i"
        + b"\x00\x00\x00\x00\x00\x00\x00\x07"
        + b"f"
        + b"\x3f\xf8\x00\x00\x00\x00\x00\x00"
        + b"t"
        + b"\x00\x00\x00\x01"
        + b"a"
        + b"x"
        + b"\x00\x00\x00\x01"
        + b"\x01"
    )
    assert neutral.encode_row((None, True, 7, 1.5, "a", b"\x01")) == expected


@pytest.mark.parametrize(
    "value",
    [float("nan"), float("inf"), float("-inf"), 2**63, -(2**63) - 1, object()],
)
def test_encode_row_refuses_unencodable(value: object) -> None:
    with pytest.raises(InvalidRun):
        neutral.encode_row((value,))


def test_table_digest_known_answer() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        _make_note_tables(conn)
        conn.commit()
        conn.execute("PRAGMA query_only=ON")
        schema_rows = conn.execute(
            "SELECT type, name, coalesce(sql, '') FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        assert [(kind, name) for kind, name, _ in schema_rows] == [
            ("index", "note_v"),
            ("table", "extra"),
            ("table", "note"),
        ]
        expected = [b"MNEMOSEED-TABLE-DIGEST/1\n"]
        for kind, name, sql in schema_rows:
            expected.append(b"O" + _lp(kind) + _lp(name) + _lp(sql))
        block_extra = b"".join(
            struct.pack(">I", len(row)) + row for row in sorted([_row(-2, "b"), _row(5, "a")])
        )
        block_note = b"".join(
            struct.pack(">I", len(row)) + row for row in sorted([_row("x", 1, 0), _row("y", None, 1)])
        )
        expected.append(b"T" + _lp("extra") + _lp("a,b") + hashlib.sha256(block_extra).digest())
        expected.append(b"T" + _lp("note") + _lp("k,v,flag") + hashlib.sha256(block_note).digest())
        first = neutral.table_digest(conn)
        assert first == hashlib.sha256(b"".join(expected)).hexdigest()
        assert first == _table_digest(conn)
        conn.execute("PRAGMA query_only=OFF")
        conn.execute("CREATE TABLE zzz (a INTEGER)")
        conn.commit()
        conn.execute("PRAGMA query_only=ON")
        assert neutral.table_digest(conn) != first


def test_table_digest_requires_query_only() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE t (a INTEGER)")
        with pytest.raises(InvalidRun):
            neutral.table_digest(conn)


def test_writable_state_digest_known_answer(tmp_path: Path) -> None:
    home = _tiny_home(tmp_path)
    with closing(sqlite3.connect((home / "meta.db").resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        meta_digest = _table_digest(conn)
    (home / "meta.db-shm").unlink(missing_ok=True)
    report = neutral.writable_state_digest(home)
    assert report.digest == _tiny_expected(meta_digest)
    assert report.entries == (
        ("a.txt", hashlib.sha256(b"hello\n").hexdigest()),
        ("config.toml", hashlib.sha256(_TINY_CONFIG.encode("utf-8")).hexdigest()),
        ("empty", "dir"),
        ("meta.db", meta_digest),
        ("secrets", "dir"),
        ("sub", "dir"),
        ("sub/b.txt", hashlib.sha256(b"").hexdigest()),
    )
    assert report.excluded == ("daemon.log", "meta.db-wal", "secrets/daemon.credential.key")
    assert report.schema == neutral.DIGEST_SCHEMA
    assert report.coverage_sha256 == _descriptor_sha()


def test_digest_is_read_only(tmp_path: Path) -> None:
    home = _tiny_home(tmp_path)
    before = {
        path.relative_to(home).as_posix(): path.read_bytes() for path in home.rglob("*") if path.is_file()
    }
    neutral.writable_state_digest(home)
    neutral.writable_state_digest(home)
    after = {rel: (home / rel).read_bytes() for rel in before}
    assert after == before


def test_digest_covers_new_file_and_directory(tmp_path: Path) -> None:
    home = _tiny_home(tmp_path)
    before = neutral.writable_state_digest(home)
    (home / "new.txt").write_bytes(b"n")
    with_file = neutral.writable_state_digest(home)
    assert with_file.digest != before.digest
    (home / "models").mkdir()
    with_dir = neutral.writable_state_digest(home)
    assert with_dir.digest != with_file.digest
    assert "models" in {path for path, _ in with_dir.entries}
    assert ("models", "dir") in with_dir.entries


def _score_home(root: Path) -> Path:
    home = root / "score-home"
    home.mkdir()
    (home / "config.toml").write_bytes(_TINY_CONFIG.encode("utf-8"))
    store = ScoreStore(home / "scores.db", clock=lambda: 10.0)
    store.pair_dataset("a" * 32)
    store.record_new([ScoreUpdate("c1", 0.5, 10.0, 0, None, 0)])
    store.close()
    return home


def test_digest_detects_score_row_change(tmp_path: Path) -> None:
    home = _score_home(tmp_path)
    before = neutral.writable_state_digest(home)
    store = ScoreStore(home / "scores.db", clock=lambda: 20.0)
    store.apply([ScoreUpdate("c1", 0.4, 20.0, 1, 20.0, 1)])
    store.close()
    after = neutral.writable_state_digest(home)
    assert after.digest != before.digest and after.entries != before.entries


def test_digest_detects_score_meta_pairing_change(tmp_path: Path) -> None:
    home = _score_home(tmp_path)
    before = neutral.writable_state_digest(home)
    store = ScoreStore(home / "scores.db", clock=lambda: 30.0)
    store.pair_dataset("b" * 32)
    store.close()
    after = neutral.writable_state_digest(home)
    assert after.digest != before.digest


def test_digest_detects_endpoint_record(tmp_path: Path) -> None:
    home = _tiny_home(tmp_path)
    absent = neutral.writable_state_digest(home)
    endpoint = home / "endpoint.json"
    endpoint.write_text('{"pid": 1}', encoding="utf-8")
    present = neutral.writable_state_digest(home)
    assert present.digest != absent.digest
    endpoint.unlink()
    assert neutral.writable_state_digest(home).digest == absent.digest


def test_digest_ignores_named_exclusions(tmp_path: Path) -> None:
    home = _tiny_home(tmp_path)
    before = neutral.writable_state_digest(home)
    (home / "secrets" / "daemon.credential.key").write_bytes(b"k2")
    (home / "daemon.log").write_text("line\n", encoding="utf-8")
    (home / "meta.db-wal").write_bytes(b"w2")
    first = neutral.writable_state_digest(home)
    second = neutral.writable_state_digest(home)
    assert first.digest == before.digest == second.digest
    assert set(first.excluded) == {
        "daemon.log",
        "meta.db-wal",
        "secrets/daemon.credential.key",
    }
    assert set(second.excluded) <= {
        "daemon.log",
        "meta.db-wal",
        "secrets/daemon.credential.key",
        "meta.db-shm",
    }


def test_digest_refuses_storage_outside_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside.lance"
    (home / "config.toml").write_text(
        'preset = "embedded"\n[storage.vector]\nuri = "' + outside.as_posix() + '"\ndimensions = 4\n',
        encoding="utf-8",
    )
    with pytest.raises(InvalidRun, match="outside"):
        neutral.writable_state_digest(home)


@contextmanager
def _wal_writer(path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS t (a INTEGER)")
    conn.execute("INSERT INTO t (a) VALUES (1)")
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def _iso_epoch(value: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _stored_timestamps(home: Path) -> list[float]:
    import json as _json

    import lancedb

    stamps: list[float] = [path.stat().st_mtime for path in home.rglob("*") if path.is_file()]
    db = lancedb.connect(str(home / "chunks.lance"))
    for row in db.open_table("chunks").to_arrow().to_pylist():
        stamps.append(float(row["ingested_at"]))
        provenance = row["provenance"]
        stamps.append(float(provenance["asserted_at"]))
        stamps.extend(float(event["at"]) for event in provenance["history"])
    with closing(sqlite3.connect(f"file:{home / 'scores.db'}?mode=ro", uri=True)) as conn:
        for (value,) in conn.execute("SELECT last_reinforced FROM chunk_score").fetchall():
            stamps.append(float(value))
        meta = dict(conn.execute("SELECT key, value FROM score_meta").fetchall())
        stamps.append(float(meta["dataset_id_paired_at"]))
        stamps.append(float(meta["seeded_at"]))
        assert _query_null(conn, "SELECT COUNT(*) FROM chunk_score WHERE last_hit_at IS NOT NULL") == 0
    with closing(sqlite3.connect(f"file:{home / 'graph.db'}?mode=ro", uri=True)) as conn:
        for row in conn.execute(
            "SELECT valid_from, valid_to, last_reinforced, created_at, updated_at FROM nodes"
        ).fetchall():
            assert row[1] is None
            stamps.extend(_iso_epoch(value) for value in (row[0], row[2], row[3], row[4]))
        for row in conn.execute("SELECT valid_from, changed_at FROM node_versions").fetchall():
            stamps.extend(_iso_epoch(value) for value in row)
        for (value,) in conn.execute("SELECT applied_at FROM schema_version").fetchall():
            stamps.append(_iso_epoch(value))
    with closing(sqlite3.connect(f"file:{home / 'meta.db'}?mode=ro", uri=True)) as conn:
        for (value,) in conn.execute(
            "SELECT updated_at FROM config WHERE key = '__retention__pin_weight_rebuild_v1'"
        ).fetchall():
            stamps.append(_iso_epoch(value))
        for (value,) in conn.execute("SELECT applied_at FROM schema_version").fetchall():
            stamps.append(_iso_epoch(value))
    marker = _json.loads((home / "chunks.lance" / "dataset.storage.json").read_text(encoding="utf-8"))
    stamps.append(float(marker["written_at"]))
    return stamps


def _query_null(conn: sqlite3.Connection, sql: str) -> int:
    row = conn.execute(sql).fetchone()
    return int(row[0]) if row is not None else 0


def test_fixture_is_clock_invariant(tmp_path: Path) -> None:
    from neutral_fixture import FIXED_CLOCK, build_fixture_home, fixture_sha256

    t_fixed = FIXED_CLOCK
    ten_years = 315_360_000.0
    a = build_fixture_home(tmp_path / "a", clock=t_fixed, wall=t_fixed)
    b = build_fixture_home(tmp_path / "b", clock=t_fixed, wall=t_fixed + 1234.5)
    c = build_fixture_home(
        tmp_path / "c",
        clock=t_fixed + ten_years,
        wall=t_fixed + ten_years + 98765.5,
    )
    for home, clock in ((a, t_fixed), (b, t_fixed), (c, t_fixed + ten_years)):
        stamps = _stored_timestamps(home)
        assert stamps, "no stored timestamps found"
        assert all(value == clock for value in stamps), (
            home.name,
            sorted({value - clock for value in stamps})[:5],
        )
    assert neutral.writable_state_digest(a).digest == neutral.writable_state_digest(
        b
    ).digest and fixture_sha256(a) == fixture_sha256(b)
    assert neutral.writable_state_digest(a).digest != neutral.writable_state_digest(c).digest


def test_digest_handles_a_live_wal_reader(tmp_path: Path) -> None:
    home = _tiny_home(tmp_path)
    with _wal_writer(home / "meta.db"):
        live = neutral.writable_state_digest(home).digest
    closed = neutral.writable_state_digest(home).digest
    assert live == closed


def test_digest_detects_lance_transaction_write(tmp_path: Path) -> None:
    import gc

    import lancedb
    from neutral_fixture import build_fixture_home

    home = build_fixture_home(tmp_path / "fixture")
    before = neutral.writable_state_digest(home)
    before_files = {
        path.relative_to(home).as_posix() for path in (home / "chunks.lance").rglob("*") if path.is_file()
    }
    db = lancedb.connect(str(home / "chunks.lance"))
    table = db.open_table("chunks")
    table.add(table.to_arrow().slice(0, 1))
    del table, db
    gc.collect()
    after = neutral.writable_state_digest(home)
    after_files = {
        path.relative_to(home).as_posix() for path in (home / "chunks.lance").rglob("*") if path.is_file()
    }
    changed = {rel for rel, _left, _right in before.diff(after)}
    assert after.digest != before.digest
    assert after.entries != before.entries
    assert after_files - before_files
    assert any(rel.startswith("chunks.lance/") for rel in changed)


def test_digest_refuses_symlink_entry(tmp_path: Path) -> None:
    home = _tiny_home(tmp_path)
    target = home / "a.txt"
    link = home / "link.txt"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    with pytest.raises(InvalidRun):
        neutral.writable_state_digest(home)

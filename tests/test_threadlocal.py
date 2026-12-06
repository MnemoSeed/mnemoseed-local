"""Owner-private sqlite handles: a writer's claim is not the pool's to close.

A long-lived writer thread declares itself the owner of the handles it opens and
holds them for its whole life, so ``close_all`` on another thread can never close
a handle the writer is executing on. A claim is also refused once the pool is
closed: the owner clears its pin, closes its own handle in its own thread, and
raises — a refused writer can never keep a Windows file lock past teardown.

Oracle discipline: handshakes are ``threading.Event`` barriers, never sleeps.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from mnemoseed_local.storage.drivers._threadlocal import ThreadLocalConnections

_BARRIER_TIMEOUT = 10.0


def _pool(tmp_path: Path) -> ThreadLocalConnections:
    return ThreadLocalConnections(tmp_path / "graph.db")


# --------------------------------------------------------------------- AC1


def test_a_claiming_thread_opens_a_handle_the_pool_never_tracks(tmp_path: Path) -> None:
    """AC1: a claimed handle is outside the registry, so close_all misses it.

    The pool must keep no reference to a handle its owner is inside: one entry
    left in ``_open`` is one handle a teardown closes from outside.
    """
    pool = _pool(tmp_path)
    pool.claim_thread()
    owned = pool.get()
    assert owned not in pool._open, "a claimed handle was left in the registry"

    pool.close_all()

    assert pool.closed
    # The owner may keep using the handle the pool never tracked.
    assert owned.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] >= 0


def test_a_claim_adopts_the_handle_the_thread_already_holds(tmp_path: Path) -> None:
    """A handle a thread opened before claiming becomes its own, not the pool's."""
    pool = _pool(tmp_path)
    pooled = pool.get()
    assert pooled in pool._open

    pool.claim_thread()

    assert pooled not in pool._open, "the claim left the handle under the pool's close"
    assert pool.get() is pooled


def test_a_claim_opens_nothing_on_a_thread_that_never_reads(tmp_path: Path) -> None:
    """Declaring the claim is free: the handle opens on the first read."""
    pool = _pool(tmp_path)
    before = set(pool._open)
    pool.claim_thread()
    assert pool._open == before
    pool.get()
    assert pool._open == before


# --------------------------------------------------------------------- AC2


def test_a_closed_pool_refuses_a_claiming_thread(tmp_path: Path) -> None:
    """AC2: after ``close_all`` the pool refuses every operation, a claim included."""
    pool = _pool(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    outcome: dict[str, str] = {}

    def writer() -> None:
        pool.claim_thread()
        pool.get().execute("SELECT 1")
        entered.set()
        assert release.wait(_BARRIER_TIMEOUT)
        try:
            pool.get().execute("SELECT 1")
        except sqlite3.ProgrammingError:
            outcome["result"] = "refused"
        else:
            outcome["result"] = "served"

    thread = threading.Thread(target=writer, name="claim-writer", daemon=True)
    thread.start()
    assert entered.wait(_BARRIER_TIMEOUT), "the writer never claimed its handle"
    pool.close_all()
    release.set()
    thread.join(_BARRIER_TIMEOUT)

    assert not thread.is_alive()
    assert outcome == {"result": "refused"}


# --------------------------------------------------------------------- AC3


def test_the_owner_self_releases_so_the_home_is_free_again(tmp_path: Path) -> None:
    """AC3: the refusing thread closes its own handle before it raises.

    The refusal is what keeps a wedged teardown from holding a Windows file
    lock: the handle has to be gone once the writer is refused, which is only
    provable from outside the pool by the file being deletable again.
    """
    db = tmp_path / "graph.db"
    pool = ThreadLocalConnections(db)
    entered = threading.Event()
    release = threading.Event()
    refused = threading.Event()
    outcome: dict[str, str] = {}

    def writer() -> None:
        pool.claim_thread()
        owned = pool.get()
        owned.execute("CREATE TABLE IF NOT EXISTS probe (x INTEGER)")
        owned.execute("INSERT INTO probe VALUES (1)")
        entered.set()
        assert release.wait(_BARRIER_TIMEOUT)
        try:
            pool.get()
        except sqlite3.ProgrammingError:
            outcome["result"] = "refused"
            refused.set()
        else:
            outcome["result"] = "served"

    thread = threading.Thread(target=writer, name="claim-writer", daemon=True)
    thread.start()
    assert entered.wait(_BARRIER_TIMEOUT), "the writer never claimed its handle"
    pool.close_all()
    release.set()
    assert refused.wait(_BARRIER_TIMEOUT), "the closed pool served a claimed handle"
    refused_at = outcome["result"]
    thread.join(_BARRIER_TIMEOUT)

    assert not thread.is_alive()
    assert refused_at == "refused"
    # The handle is gone: the file can be removed (an abandoned live handle on
    # Windows fails here), and a fresh pool over the same path reopens.
    db.unlink()
    assert not db.exists()
    reopened = ThreadLocalConnections(db)
    try:
        assert reopened.get().execute("SELECT 1").fetchone()[0] == 1
    finally:
        reopened.close_all()


def test_releasing_a_claim_pins_nothing_for_the_next_call(tmp_path: Path) -> None:
    """Releasing a claim clears the pin: the next read opens a pooled handle."""
    pool = _pool(tmp_path)
    pool.claim_thread()
    owned = pool.get()
    pool.release_thread_claim()

    pooled = pool.get()
    assert pooled in pool._open, "the released claim left its handle pinned"
    assert pooled is not owned


def test_releasing_a_claim_closes_the_handle_it_owned(tmp_path: Path) -> None:
    """The release lets go of the handle, not just of the bookkeeping.

    A claiming thread holds its own handle for its whole life; leaving it open
    after the release keeps a Windows file lock nobody would ever drop, so the
    file has to be deletable once the release returns.
    """
    db = tmp_path / "graph.db"
    pool = ThreadLocalConnections(db)
    pool.claim_thread()
    owned = pool.get()
    owned.execute("CREATE TABLE IF NOT EXISTS probe (x INTEGER)")
    owned.execute("INSERT INTO probe VALUES (1)")

    pool.release_thread_claim()

    db.unlink()  # Windows: fails while any handle still holds the file
    assert not db.exists()


# ---------------------------------------------------------- existing behaviour


def test_open_private_still_refuses_once_the_pool_is_closed(tmp_path: Path) -> None:
    """The copy handle is opened before teardown or not at all."""
    pool = _pool(tmp_path)
    pool.close_all()

    with pytest.raises(sqlite3.ProgrammingError):
        pool.open_private()


def test_claim_thread_refuses_once_the_pool_is_closed(tmp_path: Path) -> None:
    """A closed pool has no owners: nothing starts on it, a claim least of all."""
    pool = _pool(tmp_path)
    pool.close_all()

    with pytest.raises(sqlite3.ProgrammingError):
        pool.claim_thread()


def test_a_claiming_thread_cannot_open_a_private_handle(tmp_path: Path) -> None:
    """A claim already gives the thread a handle; a second one would be orphaned."""
    pool = _pool(tmp_path)
    pool.claim_thread()
    owned = pool.get()

    with pytest.raises(RuntimeError):
        pool.open_private()

    # The claim's handle is untouched and still the thread's own.
    assert pool.get() is owned
    assert owned.execute("SELECT 1").fetchone()[0] == 1
    assert owned not in pool._open


def test_closing_an_already_closed_connection_is_a_noop(tmp_path: Path) -> None:
    """Verified, not assumed: the refusal path does not depend on it, but the
    release path may see a handle the refusing thread already closed."""
    conn = sqlite3.connect(tmp_path / "graph.db")
    conn.close()
    conn.close()

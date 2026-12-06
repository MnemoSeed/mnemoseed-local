"""Per-thread SQLite connections for the embedded sqlite drivers.

A shared ``sqlite3`` connection is single-threaded by default
(``check_same_thread``), which forced the hybrid retriever's two tracks to run
sequentially rather than concurrently. WAL allows concurrent readers plus a
serialized writer across separate connections, so each thread lazily opens and
keeps its own connection. Every open handle is tracked so ``close_all``
releases all of them, and a closed pool refuses new connections so a driver
never silently reopens after teardown.

A thread that can outlive or race teardown owns its handle instead. Closing a
connection from another thread while its owner is inside it is not an exception
but a crash, so these handles sit outside the pool's registry — by
construction, never by luck. Two kinds exist:

- ``open_private`` serves a copy that is asked to stop: it finishes the page it
  is in and starts no other, so its own reads keep answering after the close.
- ``claim_thread`` serves a long-lived writer: the thread declares itself the
  owner of the handles it opens, holds them for its whole life and releases
  them itself. A closed pool refuses a claiming thread, on that thread, and the
  refusal clears the pin and closes the handle first — a refused writer
  therefore cannot keep a file lock past teardown.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import cast


class ThreadLocalConnections:
    """One lazily opened SQLite connection per thread, tracked for close."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._local = threading.local()
        self._lock = threading.Lock()
        self._open: set[sqlite3.Connection] = set()
        self._closed = False

    def get(self) -> sqlite3.Connection:
        """The calling thread's connection, opened on first use per thread.

        On a claiming thread the handle is that thread's own, and a closed pool
        refuses every further call: the caller drops its pin, closes the handle
        it owns and raises. No store operation starts on a torn-down pool.
        """
        conn = self._pinned_conn()
        if conn is not None:
            return conn
        with self._lock:
            conn = self._pinned_conn()
            if conn is not None:
                return conn
            if self._closed:
                raise sqlite3.ProgrammingError("cannot operate on a closed database")
            if self._claimed():
                return self._open_own()
            conn = self._connect()
            self._local.conn = conn
            self._local.claimed = False
            return conn

    def _local_conn(self) -> sqlite3.Connection | None:
        return cast("sqlite3.Connection | None", getattr(self._local, "conn", None))

    def _claimed(self) -> bool:
        return bool(getattr(self._local, "claimed", False))

    def _pinned_conn(self) -> sqlite3.Connection | None:
        """The calling thread's handle, refusing a claim whose pool has closed."""
        conn = self._local_conn()
        if conn is None or not self._closed or not self._claimed():
            return conn
        self._release_pinned()
        raise sqlite3.ProgrammingError("cannot operate on a closed database")

    def _release_pinned(self) -> None:
        """Clear the calling thread's pin, then close that handle here.

        The clear comes first so nothing can hand the handle out again, and so
        the close happens exactly once on the only thread allowed to run it.
        """
        conn = self._local_conn()
        self._local.conn = None
        self._local.claimed = False
        if conn is not None:
            conn.close()

    @property
    def closed(self) -> bool:
        """Whether the pool has been closed; a closed pool never reopens."""
        return self._closed

    def claim_thread(self) -> None:
        """Declare the calling thread the owner of the handles it holds or opens.

        Nothing is opened here: a handle the thread already has becomes its own,
        and its next read opens one of its own instead of a pooled one. Either
        way the handle stays that thread's until ``release_thread_claim``, so a
        claim costs no connection on a thread that never reads.
        """
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("cannot operate on a closed database")
            conn = self._local_conn()
            if conn is not None:
                self._open.discard(conn)
            self._local.claimed = True

    def release_thread_claim(self) -> None:
        """Release the calling thread's own handle and stop claiming."""
        conn = self._local_conn()
        claimed = self._claimed()
        self._local.conn = None
        self._local.claimed = False
        if claimed and conn is not None:
            conn.close()

    def open_private(self) -> sqlite3.Connection:
        """Open a connection the pool never tracks and never closes.

        For a thread that can outlive or race teardown: the caller owns the
        handle and releases it itself, so ``close_all`` on another thread can
        never close a connection that thread is executing on. The handle also
        becomes the calling thread's own connection, so a later ``get`` on that
        thread resolves to this handle instead of opening a pooled one.

        A claiming thread already owns its handle: a second one opened here
        would replace the pin and leave the first open with nobody to release
        it, so the call is refused.
        """
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("cannot operate on a closed database")
            if self._claimed():
                raise RuntimeError("a claiming thread cannot open a private handle")
            return self._open_own()

    def _open_own(self) -> sqlite3.Connection:
        """Open this thread's own handle: untracked, and not the pool's to close."""
        conn = self._connect()
        # Untracked from this instant: the pool keeps no reference to a handle
        # another thread is executing on.
        self._open.discard(conn)
        self._local.conn = conn
        return conn

    def _connect(self) -> sqlite3.Connection:
        # ``check_same_thread=False`` only permits close_all() to release a
        # handle from another thread at teardown; each handle is still opened
        # and used solely by one thread (``get`` keeps one per ``threading.local``),
        # so no two threads ever execute on the same connection.
        #
        # The PRAGMAs are ordered so a busy database can never hang a connect:
        # busy_timeout is armed before journal_mode, and a connect that loses the
        # brief write-lock contend is retried for a bounded window (the holder
        # commits quickly). Without this, two threads lazily opening their first
        # connection at the same time -- e.g. concurrent /api/v1/setup requests
        # on a Windows host -- could block on ``PRAGMA journal_mode=WAL`` far
        # past busy_timeout, turning the setup race into a hang.
        for attempt in range(10):
            try:
                conn = sqlite3.connect(self._path, isolation_level=None, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA foreign_keys=ON")
                self._open.add(conn)
                return conn
            except sqlite3.OperationalError:
                if attempt < 9:
                    time.sleep(0.05)
                    continue
                raise
        raise sqlite3.OperationalError("could not open the database after 10 attempts")

    def close_all(self) -> None:
        """Close every pooled connection the pool has opened (from any thread).

        Owner handles are not in the registry, so this releases none of them —
        the owner releases its own, in its own thread. The guarantee this makes
        is that no store operation *starts* after it returns, never that none
        completes: a write already inside a writer's own handle may still land,
        all or nothing, under WAL.
        """
        with self._lock:
            self._closed = True
            conns = list(self._open)
            self._open.clear()
        for conn in conns:
            conn.close()

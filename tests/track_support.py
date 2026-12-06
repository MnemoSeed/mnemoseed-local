"""Track-thread hygiene for the hybrid retrieval tests.

The retriever runs its two tracks on daemon executor threads that read the
sqlite stores. A fixture that closes its stores while a track thread still holds
a handle turns an ordering race into a native crash, so the retrieval tests
build every retriever through :class:`TrackRetrievers`: each retriever is closed
before its fixture closes the stores, and no track thread may survive that close.

``HeldHandlePort`` is the other half — a pool seam that parks a track between
resolving its handle and using it, so a test can drive a teardown into exactly
the window the ownership mechanism exists for.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from typing import Any, cast

from mnemoseed_local.retrieve.hybrid import HybridConfig, HybridRetriever
from mnemoseed_local.storage.drivers._threadlocal import ThreadLocalConnections
from mnemoseed_local.storage.factory import ClaimedStore, WriterHandles, claim_writer_handles

TRACK_THREAD_PREFIX = "mnemoseed-track-"
BARRIER_TIMEOUT_S = 10.0


def track_threads() -> set[threading.Thread]:
    """Every retrieval-track worker thread alive right now."""
    return {thread for thread in threading.enumerate() if thread.name.startswith(TRACK_THREAD_PREFIX)}


class TrackRetrievers:
    """The retrievers one test built, closed before its fixture closes the stores.

    ``bind_stores`` supplies the claim the retrievers' tracks run inside, so each
    track thread owns the handles it reads through and a teardown thread can
    never close one under it.
    """

    def __init__(self) -> None:
        self._claim: Callable[[], WriterHandles] | None = None
        self._built: list[HybridRetriever] = []
        self._preexisting = track_threads()

    def bind_stores(self, *stores: Any) -> None:
        """Claim these sqlite stores for the tracks the retrievers run."""
        claimed = [cast(ClaimedStore, store) for store in stores]
        self._claim = lambda: claim_writer_handles(claimed)

    def build(self, config: HybridConfig | None = None, **kwargs: Any) -> HybridRetriever:
        """Build a retriever whose tracks own the handles they read through."""
        retriever = HybridRetriever(config, scope=self._claim, **kwargs)
        self._built.append(retriever)
        return retriever

    def close_all(self) -> None:
        """Close every built retriever, then prove no track thread survived it."""
        for retriever in reversed(self._built):
            retriever.close()
        self._built.clear()
        leftover = track_threads() - self._preexisting
        for thread in leftover:
            thread.join(BARRIER_TIMEOUT_S)
        assert not [thread for thread in leftover if thread.is_alive()], (
            "a retrieval track outlived its retriever"
        )


class HeldHandlePort:
    """Test-only seam: park a reader between resolving its handle and using it.

    The park sits inside the store call — the handle is already in hand and the
    statement has not run — which is exactly the window a teardown would have to
    hit to close a handle out from under its owner. ``pass_through_gets`` lets
    the reads before the one under test run unparked.
    """

    def __init__(
        self,
        pool: ThreadLocalConnections,
        *,
        entered: threading.Event,
        gate: threading.Event,
        pass_through_gets: int = 0,
    ) -> None:
        self._pool = pool
        self._entered = entered
        self._gate = gate
        self._owner = threading.get_ident()
        self._remaining = pass_through_gets
        self._lock = threading.Lock()
        self.refused = threading.Event()

    @property
    def closed(self) -> bool:
        return self._pool.closed

    def __getattr__(self, name: str) -> Any:
        # Everything but the parked read passes through: the seam only delays
        # the statement, it never changes who owns the handle.
        return getattr(self._pool, name)

    def get(self) -> sqlite3.Connection:
        try:
            conn = self._pool.get()
        except sqlite3.ProgrammingError:
            self.refused.set()
            raise
        if threading.get_ident() == self._owner:
            return conn
        with self._lock:
            if self._remaining > 0:
                self._remaining -= 1
                return conn
            park = not self._entered.is_set()
            self._entered.set()
        if park and not self._gate.wait(BARRIER_TIMEOUT_S):
            raise AssertionError("the test never released the parked store call")
        return conn

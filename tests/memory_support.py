"""Test support for tests that own a directly constructed memory service.

A test that constructs a non-neutral ``MemoryService`` must close it; the
service starts the daemon ``reinforce-worker`` thread, which otherwise outlives
the test and can leak into later neutral recall runs.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from typing import Any


@contextlib.contextmanager
def closing_memory_service(stores: Any, config: Any) -> Iterator[Any]:
    """Own a directly constructed memory service and close it on exit, failure included."""
    from mnemoseed_local.daemon.memory import MemoryService

    service = MemoryService(stores, config)
    try:
        yield service
    finally:
        service.close()


def reinforce_worker_threads() -> set[int | None]:
    """The reinforcement worker thread identities alive in this process."""
    return {thread.ident for thread in threading.enumerate() if thread.name == "reinforce-worker"}

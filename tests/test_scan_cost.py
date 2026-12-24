"""The per-prompt readers must stay cheap on a real-sized, fragmented store.

``_focal_scan`` runs on the /ingest path *before* the 202 ack is written, so its
cost is the ack's cost. Two shapes made it explode: a decay floor pushed into the
storage filter (which reads a frozen column) and — the regression this file
exists for — building the storage predicate out of every surviving id (≈10k ids
at the focal floor, one ``IN`` per id), which cost tens of seconds per read on a
fragmented table.

The ceiling is a tripwire against an order-of-magnitude regression, not a
benchmark. The synthetic store is smaller than the corpus that regressed because
building fragments is expensive (180 commits at corpus depth cost 18 minutes),
while the defect's shape is what the mechanism check pins exactly: the corpus
symptom scales with ids x fragments (≈1.9 µs each), so a 2,000-row store cannot
reproduce 64 s and does not have to.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass

import memory_support
import pytest
from score_support import seed_scores

from mnemoseed_local.config import Config, load_config
from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.ports import ChunkFilter, Page, PageResult

_DIM = 8
_PROFILE = "alice"
_QUERY = "how did AtlasDb indexing go"

#: Rows the oracle scans.
_ROWS = 2_000

#: Rows per commit: the fragment layout of a store that drained, not one
#: fragment for the whole corpus. (Fragment count is the coefficient of the
#: regression; version depth is what makes building it expensive.)
_PER_COMMIT = 50

#: The ack ceiling. The regression measured 64-94 s on the real corpus.
_MAX_SECONDS = 3.0


def _stamp(index: int) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=f"c{index:05d}",
        profile_id=_PROFILE,
        text=f"body of chunk number {index} about AtlasDb indexing",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"] if index % 2 else ["Other"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s-other", source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=float(index),
    )


@dataclass
class _Stack:
    stores: Stores
    config: Config

    def service(self) -> AbstractContextManager[MemoryService]:
        return memory_support.closing_memory_service(self.stores, self.config)


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Stack]:
    home = tmp_path_factory.mktemp("scan-cost")
    cfg = home / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(home / "chunks.lance").as_posix()}"\ndimensions={_DIM}\n'
        f'[storage.graph]\npath = "{(home / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(home / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n',
        encoding="utf-8",
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("STORAGE_MODE", raising=False)
        config = load_config(cfg)
    stores = build_stores(config)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    for start in range(0, _ROWS, _PER_COMMIT):
        batch = [_stamp(index) for index in range(start, start + _PER_COMMIT)]
        driver.upsert_chunks([(stamp, [1.0] + [0.0] * (_DIM - 1), None) for stamp in batch])
        seed_scores(stores.scores, batch)
    yield _Stack(stores=stores, config=config)


def test_the_store_has_a_fragmented_layout(stack: _Stack) -> None:
    """The oracle is only meaningful if the store is not one single fragment."""
    driver = stack.stores.vector.inner  # type: ignore[attr-defined]
    assert int(driver._table.count_rows()) == _ROWS
    assert int(driver._table.version) >= _ROWS // _PER_COMMIT


def test_the_focal_scan_stays_inside_the_ack_budget(stack: _Stack) -> None:
    with stack.service() as service:
        started = time.perf_counter()
        items, non_focal = service._focal_scan(_PROFILE, "s-prompt", _QUERY, set())
        elapsed = time.perf_counter() - started

        assert items, "a prompt the store can answer must select something"
        assert non_focal >= 0
        assert elapsed < _MAX_SECONDS, f"_focal_scan took {elapsed:.1f}s on {_ROWS} rows"


def test_the_ack_path_stays_inside_the_ack_budget(stack: _Stack) -> None:
    """/ingest awaits exactly this call before it answers 202."""
    with stack.service() as service:
        started = time.perf_counter()
        service.note_user_prompt(_PROFILE, "s-prompt", _QUERY)
        elapsed = time.perf_counter() - started

        assert elapsed < _MAX_SECONDS, f"note_user_prompt took {elapsed:.1f}s on {_ROWS} rows"


class _RecordingVector:
    """Records every filtered read the readers issue."""

    def __init__(self, inner: object) -> None:
        self._inner = inner
        self.filters: list[ChunkFilter] = []

    def list_chunks(self, filter: ChunkFilter, page: Page) -> PageResult[ChunkStamp]:
        self.filters.append(filter)
        return self._inner.list_chunks(filter, page)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


class _ProxyStores:
    def __init__(self, inner: Stores, vector: _RecordingVector) -> None:
        self._inner = inner
        self.vector = vector

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def test_the_readers_never_build_a_predicate_out_of_surviving_ids(stack: _Stack) -> None:
    """The mechanism, not just the timing: no id set may reach the store.

    A timing oracle can pass on a fast machine while the shape is still wrong;
    this one fails the moment a survivor set is turned back into a filter.
    """
    recording = _RecordingVector(stack.stores.vector)
    with stack.service() as service:
        service._stores = _ProxyStores(stack.stores, recording)  # type: ignore[assignment]

        service._focal_scan(_PROFILE, "s-prompt", _QUERY, set())

        assert recording.filters, "the focal scan must read the store"
        for chunk_filter in recording.filters:
            assert chunk_filter.chunk_ids == (), (
                f"a survivor set reached the store as a predicate: {len(chunk_filter.chunk_ids)} ids"
            )


def _assert_closes_worker_after_failure(
    monkeypatch: pytest.MonkeyPatch, method: str, run: Callable[[], None]
) -> None:
    before = memory_support.reinforce_worker_threads()
    worker_at_failure: list[bool] = []

    def explode(self: object, *args: object, **kwargs: object) -> object:
        worker_at_failure.append(bool(memory_support.reinforce_worker_threads() - before))
        raise AssertionError("simulated scan failure")

    with monkeypatch.context() as patch:
        patch.setattr(MemoryService, method, explode)
        with pytest.raises(AssertionError, match="simulated scan failure"):
            run()

    assert worker_at_failure == [True], "the reinforcement worker must be enabled"
    assert memory_support.reinforce_worker_threads() - before == set(), (
        "a reinforce-worker outlived a failed scan test"
    )


def test_the_focal_scan_closes_its_reinforcement_worker_when_it_fails(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_closes_worker_after_failure(
        monkeypatch,
        "_focal_scan",
        lambda: test_the_focal_scan_stays_inside_the_ack_budget(stack),
    )


def test_the_ack_path_closes_its_reinforcement_worker_when_it_fails(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_closes_worker_after_failure(
        monkeypatch,
        "note_user_prompt",
        lambda: test_the_ack_path_stays_inside_the_ack_budget(stack),
    )


def test_the_survivor_predicate_check_closes_its_reinforcement_worker_when_it_fails(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_closes_worker_after_failure(
        monkeypatch,
        "_focal_scan",
        lambda: test_the_readers_never_build_a_predicate_out_of_surviving_ids(stack),
    )

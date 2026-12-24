"""R24: a removed vector row leaves no score row behind.

Orphan score rows are a defect, not tolerable residue: they grow without bound
and they make every later count-for-count integrity check fail. The removal
paths are ``delete_chunk`` (which back the forget verb), ``purge_range`` (whose
only id source is its own predicate) and the retention path — which does not
exist in this tree, so nothing can be wired there.
"""

from __future__ import annotations

from pathlib import Path

import memory_support
import pytest
from score_support import seed_scores

from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.score_store import ScoreStore

_DIM = 8
_PROFILE = "alice"


def _stamp(chunk_id: str, *, session_id: str = "s1", turn: int | None = None) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id=session_id, source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=1.0,
        turn_start=turn,
        turn_end=turn,
    )


class _Stack:
    def __init__(self, tmp_path: Path) -> None:
        self.store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
        self.scores = ScoreStore(tmp_path / "scores.db")
        self.store.attach_scores(self.scores)

    def write(self, stamp: ChunkStamp) -> None:
        self.store.upsert_chunk(stamp, [0.5] * _DIM, None)
        seed_scores(self.scores, [stamp])

    def row_counts(self) -> tuple[int, int]:
        return int(self.store._table.count_rows()), self.scores.count()


@pytest.fixture
def stack(tmp_path: Path) -> _Stack:
    return _Stack(tmp_path)


def test_delete_chunk_removes_its_score_row(stack: _Stack) -> None:
    stack.write(_stamp("a"))
    stack.write(_stamp("b"))
    assert stack.row_counts() == (2, 2)

    stack.store.delete_chunk("a")

    assert stack.row_counts() == (1, 1)


def test_purge_range_removes_the_score_rows_it_deleted(stack: _Stack) -> None:
    """The mutation this guards: a purge that only deletes vector rows."""
    stack.write(_stamp("in1", turn=3))
    stack.write(_stamp("in2", turn=4))
    stack.write(_stamp("out", turn=9))
    stack.write(_stamp("other-session", session_id="s2", turn=3))
    assert stack.row_counts() == (4, 4)

    removed = stack.store.purge_range("s1", 1, 5)

    assert removed == 2
    assert stack.row_counts() == (2, 2)
    assert stack.scores.get_many(["in1", "in2"]) == {}


def test_purging_a_range_with_no_matches_touches_nothing(stack: _Stack) -> None:
    stack.write(_stamp("kept", turn=9))

    assert stack.store.purge_range("s1", 1, 5) == 0
    assert stack.row_counts() == (1, 1)


def test_a_stack_without_a_score_link_still_deletes_rows(tmp_path: Path) -> None:
    """A store built without a score store must not fail on removal."""
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    stamp = _stamp("a")
    store.upsert_chunk(stamp, [0.5] * _DIM, None)

    store.delete_chunk("a")

    assert int(store._table.count_rows()) == 0


def test_score_rows_and_vector_rows_stay_in_step_across_a_mixed_workload(stack: _Stack) -> None:
    for index in range(5):
        stack.write(_stamp(f"c{index}", turn=index))

    stack.store.delete_chunk("c0")
    stack.store.purge_range("s1", 3, 4)

    rows, score_rows = stack.row_counts()
    assert rows == score_rows == 2


def test_the_forget_verb_leaves_no_score_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GDPR erasure erases the score row too: a residual row keeps the id."""
    from mnemoseed_local.config import load_config
    from mnemoseed_local.storage.factory import build_stores

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions=8\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        '[storage.embed]\ndriver = "synthetic"\ndimension = 8\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    config = load_config(cfg)
    stores = build_stores(config)
    with memory_support.closing_memory_service(stores, config) as service:
        written = service.remember(profile_id=_PROFILE, text="a fact the user wants erased")
        assert stores.scores.count() == 1

        service.forget_this(profile_id=_PROFILE, chunk_id=written["chunk_id"])

        assert stores.scores.count() == 0
        assert int(stores.vector.inner._table.count_rows()) == 0  # type: ignore[attr-defined]


def test_the_forget_verb_closes_its_reinforcement_worker_when_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemoseed_local.daemon.memory import MemoryService

    before = memory_support.reinforce_worker_threads()
    worker_at_failure: list[bool] = []

    def explode(self: object, *args: object, **kwargs: object) -> object:
        worker_at_failure.append(bool(memory_support.reinforce_worker_threads() - before))
        raise AssertionError("simulated forget failure")

    monkeypatch.setattr(MemoryService, "forget_this", explode)
    with pytest.raises(AssertionError, match="simulated forget failure"):
        test_the_forget_verb_leaves_no_score_row(tmp_path, monkeypatch)

    assert worker_at_failure == [True], "the reinforcement worker must be enabled"
    assert memory_support.reinforce_worker_threads() - before == set(), (
        "a reinforce-worker outlived the failed forget test"
    )

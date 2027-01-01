"""The score seam: one read path, the score store's values, batched.

``ScoreReader`` is the only place a stamp's decay state is resolved, so these
oracles drive it over a store whose returned stamps deliberately carry the
frozen vector-column values: every stamp-producing port method must come back
with the score store's state instead, and a chunk with no row must resolve to
its never-reinforced default. The integration half pins the write side: a
reinforcement, a sweep and a capture rebound must all leave the vector table
byte-for-byte alone.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, get_args, get_type_hints

import pytest
from memory_support import closing_memory_service
from score_support import make_legacy_dataset

from mnemoseed_local.config import Config, load_config
from mnemoseed_local.daemon.memory import _RESIDUE_SCAN_LIMIT
from mnemoseed_local.decay import Reinforcer
from mnemoseed_local.decay.sweeper import DecaySweeper
from mnemoseed_local.retrieve.readview import ScoreReader
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers import lancedb_embedded, sqlite_graph, sqlite_meta
from mnemoseed_local.storage.drivers.synthetic_embedder import SyntheticEmbedder
from mnemoseed_local.storage.factory import Stores, build_stores
from mnemoseed_local.storage.ports import (
    ChunkFilter,
    Page,
    PageResult,
    SearchHit,
    StoredProfile,
    VectorStore,
)
from mnemoseed_local.storage.registry import (
    EMBED_DRIVERS,
    GRAPH_DRIVERS,
    META_DRIVERS,
    VECTOR_DRIVERS,
    register,
)
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate, resolve_missing_score
from mnemoseed_local.storage.version_gate import StorageVersionError

_DAY = 86400.0
_PROFILE = "p1"
_NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _ensure_real_drivers() -> None:
    for registry, cls in (
        (VECTOR_DRIVERS, lancedb_embedded.LanceDbEmbeddedStore),
        (GRAPH_DRIVERS, sqlite_graph.SqliteGraphDriver),
        (META_DRIVERS, sqlite_meta.SqliteMetaDriver),
        (EMBED_DRIVERS, SyntheticEmbedder),
    ):
        if not registry.contains(cls.info.name):
            register(registry)(cls)


def _config_toml(tmp_path: Path) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions = 64\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = 64\n',
        encoding="utf-8",
    )
    return cfg


def _stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Config, Stores]:
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    config = load_config(_config_toml(tmp_path))
    stores = build_stores(config)
    stores.meta.upsert_profile(StoredProfile(profile_id=_PROFILE))
    return config, stores


def _vector_cost(stores: Stores) -> dict[str, int]:
    """The vector table's on-disk cost: version, fragment and data-file counts, bytes."""
    driver = stores.vector.inner
    stats = driver._table.stats()  # type: ignore[attr-defined]
    data_dir = Path(str(driver._uri)) / f"{driver.table_name}.lance" / "data"  # type: ignore[attr-defined]
    files = sorted(data_dir.glob("*.lance"))
    hint = json.loads((data_dir.parent / "_versions" / "latest_version_hint.json").read_text())
    return {
        "version": int(hint["version"]),
        "fragments": int(stats["fragment_stats"]["num_fragments"]),
        "data_files": len(files),
        "bytes": sum(path.stat().st_size for path in files),
    }


def _stamp(
    chunk_id: str,
    *,
    decay_weight: float = 1.0,
    baseline: float | None = None,
    ingested_at: float = 1_700_000_000.0,
    confidence: float = 1.0,
    consolidated: bool = False,
    profile: str = _PROFILE,
) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=profile,
        text=f"seed text {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test-model",
        cues=Cues(entities=["ui"]),
        provenance=Provenance(asserted_by="user", source="manual", confidence=confidence),
        decay_weight=decay_weight,
        last_reinforced=baseline,
        ingested_at=ingested_at,
        consolidated=consolidated,
    )


def _upsert(stores: Stores, stamp: ChunkStamp) -> None:
    embedder = SyntheticEmbedder(dimension=64)
    vector = embedder.embed(stamp.text)
    stores.vector.upsert_chunk(stamp, vector.dense, vector.sparse)


# ----------------------------------------------------------- AC-1: no vector writes


def test_a_reinforcement_round_leaves_the_vector_table_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: a recall's hits move the score store, never a Lance commit."""
    config, stores = _stack(tmp_path, monkeypatch)
    del config
    ids = [f"c{index}" for index in range(4)]
    for chunk_id in ids:
        stamp = _stamp(chunk_id, decay_weight=0.6, baseline=_NOW - 10 * _DAY)
        _upsert(stores, stamp)
        stores.scores.apply(
            [ScoreUpdate(chunk_id=chunk_id, decay_weight=0.6, last_reinforced=stamp.ingested_at)]
        )
    before = _vector_cost(stores)

    Reinforcer(stores, clock=lambda: _NOW).record_hits(ids, [])

    assert _vector_cost(stores) == before
    for chunk_id in ids:
        resolved = stores.vector.get_chunk(chunk_id)
        assert resolved is not None
        assert resolved.decay_weight == pytest.approx(0.7)
        assert resolved.last_reinforced == pytest.approx(_NOW)
    # the row has no frozen copy of the weight to keep in step
    assert stores.vector.inner.score_columns_present == ()  # type: ignore[union-attr]


def test_a_sweep_writes_the_score_store_not_the_vector_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decay trend lands in the score store; the vector column stays frozen."""
    config, stores = _stack(tmp_path, monkeypatch)
    stamp = _stamp("aged", decay_weight=0.9, ingested_at=_NOW - 10 * _DAY)
    _upsert(stores, stamp)
    stores.scores.apply([ScoreUpdate(chunk_id="aged", decay_weight=0.9, last_reinforced=stamp.ingested_at)])
    before = _vector_cost(stores)

    stats = DecaySweeper(stores, config, clock=lambda: _NOW).run_once()
    assert stats[0].chunks_updated == 1

    assert _vector_cost(stores) == before
    swept = stores.vector.get_chunk("aged")
    assert swept is not None
    assert swept.decay_weight < 0.9
    assert stores.vector.inner.score_columns_present == ()  # type: ignore[union-attr]


def test_a_capture_rebound_lands_in_the_score_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The drain's Hebbian rebound is a score write, not a row rewrite."""
    from mnemoseed_local.capture.stamper import StampWriter
    from mnemoseed_local.storage.ports import WeightUpdate

    config, stores = _stack(tmp_path, monkeypatch)
    del config
    baseline = _NOW - 100.0
    stamp = _stamp("hit", decay_weight=0.5, baseline=baseline)
    _upsert(stores, stamp)
    stores.scores.apply([ScoreUpdate(chunk_id="hit", decay_weight=0.5, last_reinforced=baseline)])
    before = _vector_cost(stores)

    writer = StampWriter(
        stores.vector,
        embedder=SyntheticEmbedder(dimension=64),
        clock=lambda: _NOW,
        scores=stores.scores,
    )
    writer._apply_weights([WeightUpdate(chunk_id="hit", decay_weight=0.6, last_reinforced=_NOW)])

    assert _vector_cost(stores) == before
    resolved = stores.vector.get_chunk("hit")
    assert resolved is not None
    assert resolved.decay_weight == pytest.approx(0.6)
    assert resolved.last_reinforced == pytest.approx(_NOW)


# ------------------------------------------------------------ the six read methods


class _FakeVector:
    """A vector store returning stamps that carry frozen column values."""

    info = lancedb_embedded.LanceDbEmbeddedStore.info

    def __init__(self, stamps: Sequence[ChunkStamp]) -> None:
        self._stamps = list(stamps)
        self.calls: list[str] = []
        self.listings: list[tuple[ChunkFilter, Page]] = []

    def capabilities(self) -> frozenset[Any]:
        return frozenset()

    def get_chunk(self, chunk_id: str) -> ChunkStamp | None:
        self.calls.append("get_chunk")
        return next((stamp for stamp in self._stamps if stamp.chunk_id == chunk_id), None)

    def search(self, dense: Sequence[float], sparse: Any, filter: ChunkFilter, top_k: int) -> list[SearchHit]:
        self.calls.append("search")
        return [SearchHit(chunk=stamp, similarity=0.5) for stamp in self._stamps[:top_k]]

    def list_chunks(self, filter: ChunkFilter, page: Page) -> PageResult[ChunkStamp]:
        self.calls.append("list_chunks")
        self.listings.append((filter, page))
        items = self._stamps[page.offset : page.offset + page.limit]
        return PageResult(items=list(items), total=len(self._stamps), offset=page.offset, limit=page.limit)

    def snapshot_read(self, filter: ChunkFilter) -> list[ChunkStamp]:
        self.calls.append("snapshot_read")
        return list(self._stamps)

    def near_duplicate(self, vector: Sequence[float], threshold: float, profile_id: str) -> list[ChunkStamp]:
        self.calls.append("near_duplicate")
        return list(self._stamps)

    def near_duplicate_ranked(
        self, vector: Sequence[float], threshold: float, profile_id: str
    ) -> list[tuple[ChunkStamp, float]]:
        self.calls.append("near_duplicate_ranked")
        return [(stamp, 0.95) for stamp in self._stamps]

    def find_exact_text(self, profile_id: str, text: str) -> ChunkStamp | None:
        self.calls.append("find_exact_text")
        matches = sorted(
            (stamp for stamp in self._stamps if stamp.profile_id == profile_id and stamp.text == text),
            key=lambda stamp: stamp.chunk_id,
        )
        return matches[0] if matches else None

    # writers the seam passes through untouched
    def upsert_chunk(self, chunk: ChunkStamp, dense: Sequence[float], sparse: Any = None) -> None:
        self.calls.append("upsert_chunk")

    def upsert_chunks(self, entries: Sequence[tuple[ChunkStamp, Sequence[float], Any]]) -> None:
        self.calls.append("upsert_chunks")

    def delete_chunk(self, chunk_id: str) -> None:
        self.calls.append("delete_chunk")

    def mark_consolidated(self, chunk_ids: Sequence[str]) -> None:
        self.calls.append("mark_consolidated")

    def purge_range(self, session_id: str, turn_start: int, turn_end: int) -> int:
        self.calls.append("purge_range")
        return 0

    def update_weights(self, updates: Sequence[Any]) -> None:
        self.calls.append("update_weights")

    def update_chunk_state(
        self, chunk_ids: Sequence[str], hit_increment: int | None = None, needs_reconcile: bool | None = None
    ) -> None:
        self.calls.append("update_chunk_state")

    def get_dense(self, chunk_ids: Sequence[str]) -> dict[str, list[float]]:
        return {}

    def distinct_profile_ids(self) -> set[str]:
        return set()

    async def close(self) -> None:
        """No resources to release."""


class _CountingVector(_FakeVector):
    """A vector store advertising the optional exact-count capability."""

    def __init__(
        self,
        stamps: Sequence[ChunkStamp],
        *,
        total: int | None = None,
        error: Exception | None = None,
    ) -> None:
        super().__init__(stamps)
        self._total = len(stamps) if total is None else total
        self._error = error
        self.count_filters: list[ChunkFilter] = []

    def count_chunks(self, filter: ChunkFilter) -> int:
        self.calls.append("count_chunks")
        self.count_filters.append(filter)
        if self._error is not None:
            raise self._error
        return self._total


def _reader(
    tmp_path: Path, stamps: Sequence[ChunkStamp], *, clock: Any = None
) -> tuple[ScoreReader, _FakeVector, ScoreStore]:
    store = ScoreStore(tmp_path / "scores.db", clock=clock)
    inner = _FakeVector(stamps)
    return ScoreReader(inner, store, clock=clock or (lambda: _NOW)), inner, store


def _overlaid(reader: ScoreReader, stamp: ChunkStamp) -> ChunkStamp:
    resolved = reader.get_chunk(stamp.chunk_id)
    assert resolved is not None
    return resolved


def _mentions_stamp(annotation: Any) -> bool:
    if annotation in (ChunkStamp, SearchHit):
        return True
    return any(_mentions_stamp(argument) for argument in get_args(annotation))


def _stamp_bearing_members() -> set[str]:
    """Every ``VectorStore`` member whose return value carries a stamp."""
    found: set[str] = set()
    for name, member in vars(VectorStore).items():
        if not callable(member):
            continue
        try:
            returned = get_type_hints(member).get("return")
        except NameError, TypeError:
            continue
        if returned is not None and _mentions_stamp(returned):
            found.add(name)
    return found


#: One fixture value per port parameter, so a member can be driven generically.
_PORT_ARGS: dict[str, Any] = {
    "chunk_id": "c1",
    "dense": [0.0],
    "sparse": None,
    "filter": ChunkFilter(profile_id=_PROFILE),
    "top_k": 10,
    "page": Page(0, 10),
    "vector": [0.0],
    "threshold": 0.9,
    "profile_id": _PROFILE,
    "text": "seed text c1",
}


def _call_member(reader: ScoreReader, name: str) -> Any:
    parameters = inspect.signature(getattr(reader, name)).parameters
    for parameter in parameters:
        if parameter not in _PORT_ARGS:
            pytest.fail(f"no fixture value for {name}({parameter}); extended the port?")
    return getattr(reader, name)(**{parameter: _PORT_ARGS[parameter] for parameter in parameters})


def _stamps_of(value: Any) -> list[ChunkStamp]:
    if isinstance(value, ChunkStamp):
        return [value]
    if isinstance(value, SearchHit):
        return [value.chunk]
    if isinstance(value, PageResult):
        return list(value.items)
    if isinstance(value, tuple):
        return _stamps_of(value[0]) if value else []
    if isinstance(value, list):
        return [stamp for item in value for stamp in _stamps_of(item)]
    return []


def test_every_stamp_bearing_port_member_is_overlaid(tmp_path: Path) -> None:
    """The seam's coverage is derived from the protocol, not from a name list."""
    stamps = [_stamp("c1", decay_weight=1.0), _stamp("c2", decay_weight=1.0)]
    reader, _inner, store = _reader(tmp_path, stamps)
    store.apply(
        [
            ScoreUpdate(chunk_id="c1", decay_weight=0.42, last_reinforced=777.0),
            ScoreUpdate(chunk_id="c2", decay_weight=0.33, last_reinforced=888.0),
        ]
    )
    expected = {"c1": (0.42, 777.0), "c2": (0.33, 888.0)}

    members = _stamp_bearing_members()
    assert len(members) >= 5

    for name in sorted(members):
        returned = _stamps_of(_call_member(reader, name))
        assert returned, f"{name} returned no stamp to check"
        for stamp in returned:
            decay, baseline = expected[stamp.chunk_id]
            assert stamp.decay_weight == pytest.approx(decay), f"{name} leaked a frozen weight"
            assert stamp.last_reinforced == pytest.approx(baseline), f"{name} leaked a frozen baseline"


def test_the_ingest_hot_path_probe_carries_the_score_store_value(tmp_path: Path) -> None:
    """``near_duplicate_ranked`` feeds the drain's rebound: it must be overlaid."""
    reader, _inner, store = _reader(tmp_path, [_stamp("dup", decay_weight=1.0)])
    store.apply([ScoreUpdate(chunk_id="dup", decay_weight=0.25, last_reinforced=4242.0)])

    ranked = reader.near_duplicate_ranked([0.0], 0.9, _PROFILE)

    assert len(ranked) == 1
    chunk, similarity = ranked[0]
    assert similarity == pytest.approx(0.95)
    assert chunk.decay_weight == pytest.approx(0.25)
    assert chunk.last_reinforced == pytest.approx(4242.0)


def test_the_overlay_never_mutates_the_inner_stamp(tmp_path: Path) -> None:
    """Copy discipline: the inner store's objects come back untouched."""
    frozen = _stamp("c1", decay_weight=1.0)
    reader, _inner, store = _reader(tmp_path, [frozen])
    store.apply([ScoreUpdate(chunk_id="c1", decay_weight=0.5, last_reinforced=1.0)])

    assert _overlaid(reader, frozen).decay_weight == pytest.approx(0.5)
    assert frozen.decay_weight == pytest.approx(1.0)


def test_search_batches_its_score_lookups(tmp_path: Path) -> None:
    """One lookup per batch of hits, never one per row."""
    stamps = [_stamp(f"c{index}") for index in range(200)]
    reader, _inner, store = _reader(tmp_path, stamps)
    sizes: list[int] = []
    original = store.get_many

    def recording(chunk_ids: Sequence[str]) -> Any:
        sizes.append(len(chunk_ids))
        return original(chunk_ids)

    store.get_many = recording  # type: ignore[method-assign]
    reader.search([0.0], None, ChunkFilter(profile_id=_PROFILE), 200)

    assert sizes == [80, 80, 40]


def test_list_chunks_and_snapshot_pages_use_their_own_batch_sizes(tmp_path: Path) -> None:
    stamps = [_stamp(f"c{index}") for index in range(60)]
    reader, _inner, store = _reader(tmp_path, stamps)
    sizes: list[int] = []
    original = store.get_many

    def recording(chunk_ids: Sequence[str]) -> Any:
        sizes.append(len(chunk_ids))
        return original(chunk_ids)

    store.get_many = recording  # type: ignore[method-assign]
    reader.list_chunks(ChunkFilter(profile_id=_PROFILE), Page(0, 50))
    reader.snapshot_read(ChunkFilter(profile_id=_PROFILE))
    reader.get_chunk("c0")

    assert sizes == [50, 60, 1]


# ------------------------------------------------- AC-4: the four missing-row scenes


def test_missing_row_scene_never_reinforced(tmp_path: Path) -> None:
    stamp = _stamp("fresh", ingested_at=_NOW - 5 * _DAY, confidence=0.8)
    reader, _inner, _store = _reader(tmp_path, [stamp])

    resolved = _overlaid(reader, stamp)

    expected = resolve_missing_score(stamp, now=_NOW)
    assert resolved.decay_weight == pytest.approx(expected.decay_weight)
    assert resolved.decay_weight < 0.8
    assert resolved.last_reinforced == pytest.approx(stamp.ingested_at)


def test_missing_row_scene_reinforced_then_cleared(tmp_path: Path) -> None:
    """A cleared score row reads as never reinforced again, not as the last value."""
    stamp = _stamp("cleared", ingested_at=_NOW - 5 * _DAY, confidence=0.8)
    reader, _inner, store = _reader(tmp_path, [stamp])
    store.apply([ScoreUpdate(chunk_id="cleared", decay_weight=0.9, last_reinforced=_NOW)])
    assert _overlaid(reader, stamp).decay_weight == pytest.approx(0.9)

    store.delete_scores(["cleared"])

    expected = resolve_missing_score(stamp, now=_NOW)
    resolved = _overlaid(reader, stamp)
    assert resolved.decay_weight == pytest.approx(expected.decay_weight)
    assert resolved.last_reinforced == pytest.approx(stamp.ingested_at)


def test_missing_row_scene_keeps_the_stored_baseline(tmp_path: Path) -> None:
    """A row without a score entry still carries its own reinforcement baseline."""
    stamp = _stamp("kept", ingested_at=_NOW - 50 * _DAY, baseline=_NOW - 5 * _DAY, confidence=0.9)
    reader, _inner, _store = _reader(tmp_path, [stamp])

    resolved = _overlaid(reader, stamp)

    assert resolved.last_reinforced == pytest.approx(stamp.last_reinforced)
    assert resolved.decay_weight == pytest.approx(resolve_missing_score(stamp, now=_NOW).decay_weight)


def test_missing_row_scene_after_a_sweep(tmp_path: Path) -> None:
    """A swept row wins over the default: the trend's value is the served one."""
    stamp = _stamp("swept", ingested_at=_NOW - 30 * _DAY, confidence=1.0)
    reader, _inner, store = _reader(tmp_path, [stamp])
    store.apply([ScoreUpdate(chunk_id="swept", decay_weight=0.11, last_reinforced=stamp.ingested_at)])

    resolved = _overlaid(reader, stamp)

    assert resolved.decay_weight == pytest.approx(0.11)
    assert resolved.decay_weight != pytest.approx(resolve_missing_score(stamp, now=_NOW).decay_weight)


def test_missing_row_scene_after_consolidation(tmp_path: Path) -> None:
    """A consolidated chunk with no row resolves the 3× λ default."""
    plain = _stamp("plain", ingested_at=_NOW - 60 * _DAY, confidence=1.0)
    merged = _stamp("merged", ingested_at=_NOW - 60 * _DAY, confidence=1.0, consolidated=True)
    reader, _inner, _store = _reader(tmp_path, [plain, merged])

    assert _overlaid(reader, merged).decay_weight == pytest.approx(
        resolve_missing_score(merged, now=_NOW).decay_weight
    )
    assert _overlaid(reader, merged).decay_weight < _overlaid(reader, plain).decay_weight


# --------------------------------------------------------- seeding on the driver


def test_seeding_copies_the_five_columns_through_a_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeding never pages full rows: the driver's list_chunks is never called.

    Only a dataset that still carries its score columns is ever copied, so the
    fixture builds that shape: this release creates the other one.
    """
    uri = tmp_path / "chunks.lance"
    embedder = SyntheticEmbedder(dimension=64)
    writer = lancedb_embedded.LanceDbEmbeddedStore(uri=uri, dimensions=64)
    for index in range(3):
        stamp = _stamp(f"c{index}")
        vector = embedder.embed(stamp.text)
        writer.upsert_chunk(stamp, vector.dense, vector.sparse)
    make_legacy_dataset(writer)
    frozen = {f"c{index}": 0.25 + index / 10 for index in range(3)}
    for chunk_id, decay in frozen.items():
        writer._table.update(  # noqa: SLF001 - fixture surgery
            where=f"chunk_id = '{chunk_id}'",
            values={"decay_weight": decay, "last_reinforced": 1_700_000_000.0},
        )

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("seeding must not page full rows through list_chunks")

    monkeypatch.setattr(lancedb_embedded.LanceDbEmbeddedStore, "list_chunks", forbidden)
    legacy = lancedb_embedded.LanceDbEmbeddedStore(uri=uri, dimensions=64)
    scores = ScoreStore(tmp_path / "scores.db")
    try:
        thread = scores.start_seed(legacy)
        assert thread is not None
        thread.join(timeout=60)
        assert not thread.is_alive()

        assert scores.seed_state == "complete"
        assert scores.seeded_rows == 3
        seeded = scores.get_many(list(frozen))
        for chunk_id, decay in frozen.items():
            assert seeded[chunk_id].decay_weight == pytest.approx(decay)
            assert seeded[chunk_id].last_reinforced == pytest.approx(1_700_000_000.0)
    finally:
        scores.close()


# ----------------------------------------------- optional capability: count_chunks


def test_count_chunks_uses_the_inner_count_without_reading_scores(tmp_path: Path) -> None:
    store = ScoreStore(tmp_path / "scores.db", clock=lambda: _NOW)
    inner = _CountingVector([_stamp("c1"), _stamp("c2")], total=7)
    reader = ScoreReader(inner, store, clock=lambda: _NOW)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("count_chunks must not read the score store")

    store.get_many = forbidden  # type: ignore[method-assign]
    chunk_filter = ChunkFilter(profile_id=_PROFILE, min_decay=0.5, entities=("ui",))

    assert reader.count_chunks(chunk_filter) == 7
    assert inner.count_filters == [chunk_filter]
    assert inner.calls == ["count_chunks"]
    assert inner.listings == []


def test_count_chunks_falls_back_to_a_single_row_listing_without_an_inner_count(
    tmp_path: Path,
) -> None:
    store = ScoreStore(tmp_path / "scores.db", clock=lambda: _NOW)
    chunk_filter = ChunkFilter(profile_id=_PROFILE, min_decay=0.5, entities=("ui",))
    absent = _FakeVector([_stamp("c1"), _stamp("c2"), _stamp("c3")])
    present_none = _FakeVector([_stamp("c1"), _stamp("c2"), _stamp("c3"), _stamp("c4")])
    present_none.count_chunks = None  # type: ignore[attr-defined]
    present_value = _FakeVector([_stamp("c1"), _stamp("c2")])
    present_value.count_chunks = 9  # type: ignore[attr-defined]

    for inner, expected in ((absent, 3), (present_none, 4), (present_value, 2)):
        reader = ScoreReader(inner, store, clock=lambda: _NOW)
        assert reader.count_chunks(chunk_filter) == expected
        assert inner.calls == ["list_chunks"]
        assert inner.listings == [(chunk_filter, Page(offset=0, limit=1))]


def test_count_chunks_propagates_an_inner_count_failure_without_listing(tmp_path: Path) -> None:
    store = ScoreStore(tmp_path / "scores.db", clock=lambda: _NOW)
    inner = _CountingVector([_stamp("c1")], error=RuntimeError("inner count failed"))
    reader = ScoreReader(inner, store, clock=lambda: _NOW)

    with pytest.raises(RuntimeError, match="inner count failed"):
        reader.count_chunks(ChunkFilter(profile_id=_PROFILE))
    assert inner.calls == ["count_chunks"]
    assert inner.listings == []


def test_count_chunks_through_the_seam_matches_listing_across_filters_and_inserts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, stores = _stack(tmp_path, monkeypatch)
    del config
    for chunk_id, profile in (
        ("a1", _PROFILE),
        ("a2", _PROFILE),
        ("b1", "bob"),
        ("q1", "o'brien x"),
    ):
        _upsert(stores, _stamp(chunk_id, profile=profile))
    reader = stores.vector
    for chunk_filter, expected in (
        (ChunkFilter(profile_id=_PROFILE), 2),
        (ChunkFilter(profile_id="bob"), 1),
        (ChunkFilter(profile_id="carol"), 0),
        (ChunkFilter(profile_id="o'brien x"), 1),
        (ChunkFilter(profile_id=_PROFILE, entities=("ui",)), 2),
        (ChunkFilter(profile_id=_PROFILE, entities=("absent",)), 0),
    ):
        assert reader.count_chunks(chunk_filter) == expected
        assert reader.count_chunks(chunk_filter) == reader.list_chunks(chunk_filter, Page(0, 10)).total

    _upsert(stores, _stamp("a3", profile=_PROFILE))
    alice = ChunkFilter(profile_id=_PROFILE)
    alice_ui = ChunkFilter(profile_id=_PROFILE, entities=("ui",))
    assert reader.count_chunks(alice) == 3
    assert reader.count_chunks(alice_ui) == 3
    assert reader.count_chunks(ChunkFilter(profile_id="bob")) == 1
    assert reader.count_chunks(alice) == reader.list_chunks(alice, Page(0, 10)).total
    assert reader.count_chunks(alice_ui) == reader.list_chunks(alice_ui, Page(0, 10)).total

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("count_chunks must not read the score store")

    monkeypatch.setattr(stores.scores, "get_many", forbidden)
    assert reader.count_chunks(alice) == 3

    driver = stores.vector.inner
    monkeypatch.setattr(driver, "_vector_schema_version", lancedb_embedded.VECTOR_SCHEMA_SCORE_SPLIT)
    monkeypatch.setattr(driver, "_scores", None)
    with pytest.raises(StorageVersionError):
        reader.count_chunks(alice)


def test_recall_counts_profile_chunks_through_the_driver_once_per_recall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, stores = _stack(tmp_path, monkeypatch)
    _upsert(stores, _stamp("a1"))
    _upsert(stores, _stamp("a2"))
    _upsert(stores, _stamp("b1", profile="bob"))
    profiles = (_PROFILE, "bob", "carol")
    for profile in profiles:
        stores.meta.upsert_profile(StoredProfile(profile_id=profile))
    driver = stores.vector.inner
    with closing_memory_service(stores, config) as service:
        for profile in profiles:
            service.recall(profile_id=profile, query="seed text")

        counts: list[ChunkFilter] = []
        listings: list[tuple[ChunkFilter, Page]] = []
        original_count = driver.count_chunks
        original_list = driver.list_chunks

        def recording_count(chunk_filter: ChunkFilter) -> int:
            counts.append(chunk_filter)
            return original_count(chunk_filter)

        def recording_list(chunk_filter: ChunkFilter, page: Page) -> Any:
            listings.append((chunk_filter, page))
            return original_list(chunk_filter, page)

        monkeypatch.setattr(driver, "count_chunks", recording_count)
        monkeypatch.setattr(driver, "list_chunks", recording_list)
        expected = {profile: original_count(ChunkFilter(profile_id=profile)) for profile in profiles}
        assert expected == {_PROFILE: 2, "bob": 1, "carol": 0}

        for profile in profiles:
            result = service.recall(profile_id=profile, query="seed text")
            assert result["memory"]["coverage"]["profile_chunks"] == expected[profile]

        assert counts == [ChunkFilter(profile_id=profile) for profile in profiles]
        assert [call for call in listings if call[1].limit == 1] == []
        assert [call for call in listings if call[1].limit != _RESIDUE_SCAN_LIMIT] == []

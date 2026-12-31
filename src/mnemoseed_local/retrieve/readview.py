"""PRD-448 read-side lexical-shadow view over the vector store.

``RecallVectorView`` implements the ``VectorStore`` port over a real store and
overrides ``search()`` only: the inner search runs untouched, then each
returned stamp is enriched with ``lexical_shadow_tokens`` of its own verbatim
text under the copy discipline — every enriched hit carries a fresh
``ChunkStamp`` built with ``model_copy``; inner-store objects are never
mutated and nothing is persisted. The stored side of the cue-overlap join
grows, so the beta entity component is monotonic non-decreasing and a
below-floor explicit pin can cross the rescue band (encoding specificity:
strong cues retrieve weak traces).

All other port methods pass through unchanged — ``snapshot_read`` stays
unenriched so the freshness probe is byte-stable. The view is stateless and
constructed once per service lifetime; shadow failures degrade fail-closed
(the original hits return, the observability counter moves, recall proceeds).

``ScoreReader`` in the same module is the single read seam for chunk scores:
it overlays every stamp-producing port method (``get_chunk``, ``find_exact_text``,
``search``, ``list_chunks``, ``snapshot_read``, ``near_duplicate``,
``near_duplicate_ranked``) with the score store's current values, so the
vector driver never has to know the score store exists.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from typing import ClassVar, Protocol

from mnemoseed_local.retrieve.cues import CueConfig, lexical_shadow_tokens
from mnemoseed_local.schema.stamp import ChunkStamp
from mnemoseed_local.storage.ports import (
    Capability,
    ChunkFilter,
    DriverInfo,
    Page,
    PageResult,
    SearchHit,
    SparseVector,
    VectorStore,
    WeightUpdate,
)
from mnemoseed_local.storage.score_store import (
    ChunkScore,
    ScoreStore,
    resolve_missing_score,
)

#: Ids per score lookup. One ``get_many`` call per group of hits — a decorator
#: that queried per row would put an N+1 on the recall and drain hot paths.
_SEARCH_BATCH = 80
_LIST_BATCH = 2000
_SNAPSHOT_BATCH = 500


class ShadowFallbackSink(Protocol):
    """The observability surface the view needs (structurally satisfied)."""

    def note_bridge_shadow_fallback(self) -> None: ...


class RecallVectorView:
    """Read-side shadow-enrichment decorator over one vector store."""

    info: ClassVar[DriverInfo] = DriverInfo(
        name="recall_vector_view",
        capabilities=frozenset(),
        description="read-side lexical-shadow view over a vector store",
    )

    def __init__(
        self,
        inner: VectorStore,
        *,
        observability: ShadowFallbackSink | None = None,
        cue_config: CueConfig | None = None,
    ) -> None:
        self._inner = inner
        self._observability = observability
        self._cue_config = cue_config

    @property
    def inner(self) -> VectorStore:
        return self._inner

    # ------------------------------------------------------------ the override

    def search(
        self,
        dense: Sequence[float],
        sparse: SparseVector | None,
        filter: ChunkFilter,
        top_k: int,
    ) -> list[SearchHit]:
        hits = self._inner.search(dense, sparse, filter, top_k)
        try:
            enriched = [SearchHit(chunk=self._enriched(hit.chunk), similarity=hit.similarity) for hit in hits]
        except Exception:
            if self._observability is not None:
                self._observability.note_bridge_shadow_fallback()
            return hits
        return enriched

    def _enriched(self, chunk: ChunkStamp) -> ChunkStamp:
        entities = list(chunk.cues.entities)
        seen = {entity.casefold() for entity in entities}
        for token in lexical_shadow_tokens(chunk.text, self._cue_config):
            folded = token.casefold()
            if folded not in seen:
                seen.add(folded)
                entities.append(token)
        return chunk.model_copy(update={"cues": chunk.cues.model_copy(update={"entities": entities})})

    # ------------------------------------------------------------ passthrough

    def capabilities(self) -> frozenset[Capability]:
        return self._inner.capabilities()

    def upsert_chunk(
        self,
        chunk: ChunkStamp,
        dense: Sequence[float],
        sparse: SparseVector | None = None,
    ) -> None:
        self._inner.upsert_chunk(chunk, dense, sparse)

    def upsert_chunks(
        self,
        entries: Sequence[tuple[ChunkStamp, Sequence[float], SparseVector | None]],
    ) -> None:
        self._inner.upsert_chunks(entries)

    def get_chunk(self, chunk_id: str) -> ChunkStamp | None:
        return self._inner.get_chunk(chunk_id)

    def find_exact_text(self, profile_id: str, text: str) -> ChunkStamp | None:
        return self._inner.find_exact_text(profile_id, text)

    def delete_chunk(self, chunk_id: str) -> None:
        self._inner.delete_chunk(chunk_id)

    def near_duplicate(self, vector: Sequence[float], threshold: float, profile_id: str) -> list[ChunkStamp]:
        return self._inner.near_duplicate(vector, threshold, profile_id)

    def near_duplicate_ranked(
        self, vector: Sequence[float], threshold: float, profile_id: str
    ) -> list[tuple[ChunkStamp, float]]:
        return self._inner.near_duplicate_ranked(vector, threshold, profile_id)

    def snapshot_read(self, filter: ChunkFilter) -> list[ChunkStamp]:
        return self._inner.snapshot_read(filter)

    def mark_consolidated(self, chunk_ids: Sequence[str]) -> None:
        self._inner.mark_consolidated(chunk_ids)

    def purge_range(self, session_id: str, turn_start: int, turn_end: int) -> int:
        return self._inner.purge_range(session_id, turn_start, turn_end)

    def update_weights(self, updates: Sequence[WeightUpdate]) -> None:
        self._inner.update_weights(updates)

    def update_chunk_state(
        self,
        chunk_ids: Sequence[str],
        hit_increment: int | None = None,
        needs_reconcile: bool | None = None,
    ) -> None:
        self._inner.update_chunk_state(
            chunk_ids, hit_increment=hit_increment, needs_reconcile=needs_reconcile
        )

    def list_chunks(self, filter: ChunkFilter, page: Page) -> PageResult[ChunkStamp]:
        return self._inner.list_chunks(filter, page)

    def get_dense(self, chunk_ids: Sequence[str]) -> dict[str, list[float]]:
        return self._inner.get_dense(chunk_ids)

    def distinct_profile_ids(self) -> set[str]:
        return self._inner.distinct_profile_ids()

    async def close(self) -> None:
        closer = getattr(self._inner, "close", None)
        if closer is not None:
            await closer()


class ScoreReader:
    """Read-side score overlay over one vector store.

    Every method that builds ``ChunkStamp`` values from stored rows passes its
    stamps through the score store here, so a caller never sees the frozen
    score columns the vector row still carries. Stamps with no score row
    resolve to their never-reinforced default (the decay curve from their own
    ingestion time). Inner-store objects are never mutated: each overlaid stamp
    is a fresh ``ChunkStamp`` under the same copy discipline as
    ``RecallVectorView``.

    All other port methods pass through unchanged, including the writers: the
    score write path is explicit at its call sites. Optional non-port
    capabilities such as ``count_chunks`` are mirrored, and any future
    ``VectorStore`` decorator must mirror the capabilities it intends to
    preserve.
    """

    def __init__(
        self,
        inner: VectorStore,
        scores: ScoreStore,
        *,
        lambda_per_type: Mapping[str, float] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._inner = inner
        self._scores = scores
        self._lambda_per_type = lambda_per_type
        self._clock = clock if clock is not None else time.time
        # The overlay is transparent to driver introspection: the stack's
        # primary vector instance still reports the driver actually serving it.
        self.info = inner.info

    @property
    def inner(self) -> VectorStore:
        return self._inner

    @property
    def scores(self) -> ScoreStore:
        return self._scores

    @property
    def recall_path(self) -> str | None:
        """The served read path of the inner store (``None`` when it has none)."""
        served = getattr(self._inner, "recall_path", None)
        return served if isinstance(served, str) else None

    # ------------------------------------------------------------ the overlay

    def _overlaid(self, stamps: Sequence[ChunkStamp], batch: int) -> list[ChunkStamp]:
        if not stamps:
            return []
        now = self._clock()
        ids = [stamp.chunk_id for stamp in stamps]
        found: dict[str, ChunkScore] = {}
        for start in range(0, len(ids), batch):
            found.update(self._scores.get_many(ids[start : start + batch]))
        result: list[ChunkStamp] = []
        for stamp in stamps:
            score = found.get(stamp.chunk_id)
            resolved = (
                score
                if score is not None
                else resolve_missing_score(stamp, now=now, lambda_per_type=self._lambda_per_type)
            )
            result.append(
                stamp.model_copy(
                    update={
                        "decay_weight": resolved.decay_weight,
                        "last_reinforced": resolved.last_reinforced,
                    }
                )
            )
        return result

    # -------------------------------------------------------------- reads

    def _overlaid_one(self, chunk: ChunkStamp | None) -> ChunkStamp | None:
        if chunk is None:
            return None
        return self._overlaid([chunk], 1)[0]

    def get_chunk(self, chunk_id: str) -> ChunkStamp | None:
        return self._overlaid_one(self._inner.get_chunk(chunk_id))

    def find_exact_text(self, profile_id: str, text: str) -> ChunkStamp | None:
        return self._overlaid_one(self._inner.find_exact_text(profile_id, text))

    def search(
        self,
        dense: Sequence[float],
        sparse: SparseVector | None,
        filter: ChunkFilter,
        top_k: int,
    ) -> list[SearchHit]:
        hits = self._inner.search(dense, sparse, filter, top_k)
        overlaid = self._overlaid([hit.chunk for hit in hits], _SEARCH_BATCH)
        return [
            SearchHit(chunk=chunk, similarity=hit.similarity)
            for chunk, hit in zip(overlaid, hits, strict=True)
        ]

    def list_chunks(self, filter: ChunkFilter, page: Page) -> PageResult[ChunkStamp]:
        result = self._inner.list_chunks(filter, page)
        return PageResult(
            items=self._overlaid(result.items, _LIST_BATCH),
            total=result.total,
            offset=result.offset,
            limit=result.limit,
        )

    def count_chunks(self, filter: ChunkFilter) -> int:
        """Exact filtered total; an inner store without counting falls back to listing."""
        counter = getattr(self._inner, "count_chunks", None)
        if callable(counter):
            return int(counter(filter))
        return self.list_chunks(filter, Page(offset=0, limit=1)).total

    def snapshot_read(self, filter: ChunkFilter) -> list[ChunkStamp]:
        return self._overlaid(self._inner.snapshot_read(filter), _SNAPSHOT_BATCH)

    def near_duplicate(self, vector: Sequence[float], threshold: float, profile_id: str) -> list[ChunkStamp]:
        return self._overlaid(self._inner.near_duplicate(vector, threshold, profile_id), _SEARCH_BATCH)

    def near_duplicate_ranked(
        self, vector: Sequence[float], threshold: float, profile_id: str
    ) -> list[tuple[ChunkStamp, float]]:
        ranked = self._inner.near_duplicate_ranked(vector, threshold, profile_id)
        overlaid = self._overlaid([chunk for chunk, _ in ranked], _SEARCH_BATCH)
        return [(chunk, similarity) for chunk, (_, similarity) in zip(overlaid, ranked, strict=True)]

    # ------------------------------------------------------------ passthrough

    def capabilities(self) -> frozenset[Capability]:
        return self._inner.capabilities()

    def upsert_chunk(
        self,
        chunk: ChunkStamp,
        dense: Sequence[float],
        sparse: SparseVector | None = None,
    ) -> None:
        self._inner.upsert_chunk(chunk, dense, sparse)

    def upsert_chunks(
        self,
        entries: Sequence[tuple[ChunkStamp, Sequence[float], SparseVector | None]],
    ) -> None:
        self._inner.upsert_chunks(entries)

    def delete_chunk(self, chunk_id: str) -> None:
        self._inner.delete_chunk(chunk_id)

    def mark_consolidated(self, chunk_ids: Sequence[str]) -> None:
        self._inner.mark_consolidated(chunk_ids)

    def purge_range(self, session_id: str, turn_start: int, turn_end: int) -> int:
        return self._inner.purge_range(session_id, turn_start, turn_end)

    def update_weights(self, updates: Sequence[WeightUpdate]) -> None:
        self._inner.update_weights(updates)

    def update_chunk_state(
        self,
        chunk_ids: Sequence[str],
        hit_increment: int | None = None,
        needs_reconcile: bool | None = None,
    ) -> None:
        self._inner.update_chunk_state(
            chunk_ids, hit_increment=hit_increment, needs_reconcile=needs_reconcile
        )

    def get_dense(self, chunk_ids: Sequence[str]) -> dict[str, list[float]]:
        return self._inner.get_dense(chunk_ids)

    def distinct_profile_ids(self) -> set[str]:
        return self._inner.distinct_profile_ids()

    async def close(self) -> None:
        closer = getattr(self._inner, "close", None)
        if closer is not None:
            await closer()

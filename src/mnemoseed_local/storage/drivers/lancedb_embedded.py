"""Embedded vector store over a local LanceDB directory (embedded default, prd-08 FR-8.3).

Implements the full VectorStore surface (prd-08 appendix B.1) on a lazy
pyarrow/LanceDB table named "chunks". The schema carries every appendix A.1
field: verbatim text, dense and structured sparse vectors, session/turn bounds,
and the cues/provenance/score structs. A chunk's mutable decay state and usage
counters are not on the row: they live in the score store, and a dataset still
carries their columns as a frozen copy only until the migration rebuilds it.

Search is hybrid: a dense ANN prefilter (cosine) followed by a sparse
dot-product re-rank so the stored sparse vectors actually participate in
ranking. Metadata filters (profile_id, decay floor, ingestion window, session,
turn window, entities, consolidation flag) are pushed into the LanceDB SQL
WHERE clause. Reads of a past committed version back a snapshot_read. Writes
merge with a chunk_id primary key (upsert), consolidations and weight updates
are batched column updates, and purge_range removes an overlapping turn window
for one session in one delete.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

import numpy
import pyarrow as pa
from lancedb import connect
from lancedb.query import ColumnOrdering
from lancedb.table import LanceTable

import mnemoseed_local.config as config_module
from mnemoseed_local.config import RECALL_PATH_LEGACY, RECALL_PATH_SPLIT, RECALL_PATHS
from mnemoseed_local.schema.stamp import (
    EXPLICIT_PIN_SOURCE,
    ChunkStamp,
    CognitiveTier,
    Cues,
    EmotionCue,
    Provenance,
    ProvenanceEvent,
    is_explicit_pin,
)
from mnemoseed_local.storage.ports import (
    Capability,
    ChunkFilter,
    DriverInfo,
    DynamicRank,
    Page,
    PageResult,
    SearchHit,
    SparseVector,
    StaticAdmission,
    WeightUpdate,
)
from mnemoseed_local.storage.registry import VECTOR_DRIVERS, register
from mnemoseed_local.storage.score_store import (
    SCORE_FIELDS,
    SCORE_SEED_COMPLETE,
    ChunkScore,
    ChunkScores,
    ScoreSeedIncompleteError,
    default_decay,
)
from mnemoseed_local.storage.vector_face import (
    FaceRow,
    VectorFace,
    face_row_from_columns,
    rebuild_interval_s,
)
from mnemoseed_local.storage.version_gate import (
    STORAGE_MARKER_NAME,
    VECTOR_SCHEMA_LEGACY,
    VECTOR_SCHEMA_SCORE_SPLIT,
    StorageVersionError,
    marker_path,
    read_marker,
)
from mnemoseed_local.util.process_memory import process_commit_mb

logger = logging.getLogger(__name__)

_CAPABILITIES = frozenset(
    {
        Capability.VECTOR_HYBRID_SEARCH,
        Capability.VECTOR_METADATA_FILTER,
        Capability.VECTOR_SNAPSHOT,
    }
)

_DEFAULT_TABLE = "chunks"

_DENSE_FUSION_WEIGHT = 0.5


def _rank_key(hit: SearchHit) -> tuple[float, str]:
    """Final order: fused similarity desc, then chunk id.

    The id tie-break is what makes the order reproducible: two captures of the
    same content score identically, and without it the sibling that fills a tied
    slot would depend on the engine's internal row order.
    """
    return (-hit.similarity, hit.chunk.chunk_id)


#: Rows per page of a projection scan. Text and vectors never enter an id scan;
#: a page is a batch, never a bound — the loops below stop on a short page.
_SCAN_PAGE = 50_000

#: Warning cadence for a split path that fell back to the direct scan.
_FACE_WARN_INTERVAL_S = 60.0

#: Backoff between face-build retries: doubling from the base, capped. A store
#: that cannot build must not pay a full rebuild attempt on every single read.
_FACE_RETRY_BASE_S = 1.0
_FACE_RETRY_CAP_S = 60.0

#: The stamp value for a row whose table has no score columns. Such a row is
#: always served through the read-side score overlay, which replaces both score
#: fields with the store's current state, so this is never a served value.
_ABSENT_DECAY = 1.0

#: The recovery for a rebuilt dataset asked to serve the direct scan: the split
#: path is the one that reads its weights from the score store.
_RECOVERY_SERVE_SPLIT = (
    'set [recall] path = "split" — a rebuilt dataset cannot push the decay band into the'
    " direct scan's WHERE clause"
)


def _fused_similarity(dense_sim: float, sparse_sim: float | None) -> float:
    """The store-level fused similarity with the gated dense floor (prd-448
    §8.2.1): a row is never admitted below what its dense similarity alone
    would admit. No sparse leg collapses to the dense score; a sparse leg
    carrying any mass (> 0.0) lifts the plain 0.5/0.5 fusion to
    ``max(dense, fused)`` — per-row monotonic non-decreasing vs the plain
    fusion — while an exactly-zero sparse leg (structurally disjoint XLM-R
    token ids, e.g. cross-lingual query vs stored text) keeps the plain
    fusion so lexically-disjoint queries admit nothing new.
    """
    if sparse_sim is None:
        return dense_sim
    fused = _DENSE_FUSION_WEIGHT * dense_sim + (1.0 - _DENSE_FUSION_WEIGHT) * sparse_sim
    return max(dense_sim, fused) if sparse_sim > 0.0 else fused


_NEAR_DUP_PREFILTER_K = 50
_NEAR_DUP_WIDEN_MARGIN = 0.05
_NEAR_DUP_WIDEN_FACTOR = 4
_NEAR_DUP_WIDEN_STEP = 50

_widening_count = 0


def near_duplicate_widenings() -> int:
    """Total near-duplicate prefilter widenings since import; approximate
    under concurrent probes (unlocked counter, diagnostics only)."""
    return _widening_count


def _escape(value: object) -> str:
    """SQL string/number literal for the LanceDB WHERE clause."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


@register(VECTOR_DRIVERS)
class LanceDbEmbeddedStore:
    """Vector store over a local LanceDB directory."""

    #: The chunks table handle. Reopened when the dataset's shape or commit
    #: changes, so it is never held across a rebuild.
    _table: LanceTable

    info = DriverInfo(
        name="lancedb_embedded",
        capabilities=_CAPABILITIES,
        description="local LanceDB chunks table, hybrid dense+sparse search, snapshots",
    )

    def __init__(
        self,
        uri: str | os.PathLike[str] | None = None,
        table_name: str = _DEFAULT_TABLE,
        dimensions: int = 1024,
        *,
        clock: Callable[[], float] | None = None,
        **kwargs: Any,
    ) -> None:
        if dimensions <= 0:
            raise ValueError("dimensions must be positive")
        self.params: dict[str, Any] = kwargs
        self.dimensions = dimensions
        self.table_name = table_name
        # Resolved here, not at import: the config home is process state a caller
        # may pin (tests, an isolated runtime) after this module was imported.
        default_uri = config_module.CONFIG_DIR / "chunks.lance"
        self._uri = str(os.path.expanduser(str(uri))) if uri is not None else str(default_uri)
        self._db = connect(self._uri)
        # One store-level lock serializes every mutation. LanceDB serializes
        # writers internally but concurrent commits still collide on the
        # latest_version_hint.json file (Windows: os error 5) and drain lance's
        # single background loop; a single write lock turns that collision storm
        # into an ordered queue. Reads are snapshot-based and safe lock-free.
        self._write_lock = threading.Lock()
        self._clock = clock if clock is not None else time.monotonic
        # The exact-scan face and the score link are wired by the factory, never
        # by the driver's own params: a stack without them serves the legacy
        # read path and the row-removal paths simply have no score rows to drop.
        self._recall_path = RECALL_PATH_LEGACY
        self._scores: ChunkScores | None = None
        self._face: VectorFace | None = None
        self._face_version = 0
        self._face_checked_at = 0.0
        self._face_warned_at = 0.0
        self._face_rebuilds = 0
        self._face_build_failures = 0
        self._face_retry_at = 0.0
        self._face_retry_delay_s = _FACE_RETRY_BASE_S
        self._ensure_table()
        self._vector_schema_version = self._reconcile_vector_schema()

    def capabilities(self) -> frozenset[Capability]:
        return self.info.capabilities

    # -------------------------------------------------------- dataset shape

    @property
    def uri(self) -> str:
        """The dataset directory this store serves."""
        return self._uri

    @property
    def row_count(self) -> int:
        """Rows in the chunks table."""
        return int(self._table.count_rows())

    def count_dataset(self, dataset_uri: str) -> int:
        """Rows in the dataset at `dataset_uri`, a sibling copy included.

        The migration verifies its own snapshot copy with this before that copy
        replaces the snapshot an operator would roll back to.
        """
        db = connect(str(dataset_uri))
        return int(db.open_table(self.table_name).count_rows())

    @property
    def vector_schema_version(self) -> int:
        """Which shape this dataset has: legacy rows or score-split rows."""
        return self._vector_schema_version

    @property
    def score_columns_present(self) -> tuple[str, ...]:
        """The score columns the table still carries (empty when rebuilt)."""
        names = set(self._table.schema.names)
        return tuple(field for field in SCORE_FIELDS if field in names)

    def drop_score_columns(self) -> None:
        """Rebuild the table without the five score columns, in one commit.

        The values it removes are already in the score store — the migration
        seeds and verifies them first — so this is the point of no return: the
        old row shape is gone and only the pre-migration snapshot can bring it
        back.
        """
        with self._write_lock:
            present = self.score_columns_present
            if present:
                self._table.drop_columns(list(present))
            self._table = self._db.open_table(self.table_name)
            rebuilt = list(self._table.schema.names)
            target = [field.name for field in self._schema()]
            if rebuilt != target:
                raise StorageVersionError(
                    f"the rebuild left {sorted(set(rebuilt) ^ set(target))} different from the A.1 row"
                    f" shape: {rebuilt} != {target}"
                )
            self._face = None
            self._face_checked_at = 0.0
            self._vector_schema_version = VECTOR_SCHEMA_SCORE_SPLIT
            self._note_face_version()

    def _reconcile_vector_schema(self) -> int:
        """Compare the dataset's recorded shape with the columns it has.

        Neither direction of disagreement is survivable: a rebuilt table without
        its record cannot be told from a fresh one, and a record promising a
        rebuilt table while the columns survive means the rebuild stopped
        halfway. Both refuse by name rather than serving or writing a mismatched
        dataset.
        """
        marker = read_marker(self._uri)
        present = self.score_columns_present
        if marker is None:
            if len(present) == len(SCORE_FIELDS):
                return VECTOR_SCHEMA_LEGACY
            raise StorageVersionError(
                f"{self._uri} carries {list(present)} of the score columns and no"
                f" {STORAGE_MARKER_NAME}: the dataset is half-migrated. Restore the"
                " pre-migration snapshot"
            )
        if marker.vector_schema_version >= VECTOR_SCHEMA_SCORE_SPLIT:
            if present:
                raise StorageVersionError(
                    f"{marker_path(self._uri)} records vector schema"
                    f" {marker.vector_schema_version} but the table still carries {list(present)}:"
                    " the dataset is half-migrated. Restore the pre-migration snapshot"
                )
            return marker.vector_schema_version
        if len(present) != len(SCORE_FIELDS):
            raise StorageVersionError(
                f"{marker_path(self._uri)} records vector schema"
                f" {marker.vector_schema_version} but the table carries only {list(present)}"
            )
        return VECTOR_SCHEMA_LEGACY

    def _require_score_columns(self, what: str, recovery: str) -> None:
        """Refuse a read or write the dataset's shape can no longer express.

        Each caller supplies its own recovery, because "the column is gone" is
        not an instruction: the operator has to know whether to write the score
        store, select the split read path, or restore the snapshot.
        """
        if self._vector_schema_version >= VECTOR_SCHEMA_SCORE_SPLIT:
            raise StorageVersionError(
                f"{what} lives in the score store: this dataset was rebuilt without its score"
                " columns by 'mnemoseed-local migrate'."
                f" Recovery: {recovery}"
            )

    # ------------------------------------------------------------- writes

    def upsert_chunk(
        self,
        chunk: ChunkStamp,
        dense: Sequence[float],
        sparse: SparseVector | None = None,
    ) -> None:
        with self._write_lock:
            row = self._to_row(chunk, dense, sparse)
            existing = self._find_row(chunk.chunk_id)
            if existing is not None:
                # B2.7 rules merge: a re-upsert of the same chunk_id carries the
                # row's usage counters forward and merges the rules_json (union,
                # ttl_turns takes the larger) instead of overwriting the row.
                row = self._merge_upsert_row(existing, row)
            self._table.merge_insert(
                "chunk_id"
            ).when_matched_update_all().when_not_matched_insert_all().execute([row])
            self._face_written([row])
            self._note_face_version()

    def _find_row(self, chunk_id: str) -> dict[str, Any] | None:
        rows = self._table.search().where(f"chunk_id = {_escape(chunk_id)}").limit(1).to_list()
        return rows[0] if rows else None

    def _merge_upsert_row(self, existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        """Fold a matched upsert onto the existing row: the incoming values win
        for the fields it models, while the usage counters and the reconcile
        flag (absent from ChunkStamp) are carried forward, and the rules merge
        by identity."""
        merged = dict(incoming)
        for key in ("hit_count", "reinforce_count", "last_hit_at", "needs_reconcile"):
            if existing.get(key) is not None:
                merged[key] = existing[key]
        merged["rules_json"] = self._merge_rules_json(existing.get("rules_json"), incoming.get("rules_json"))
        return merged

    @staticmethod
    def _merge_rules_json(old_json: object, new_json: object) -> object:
        """Union two rules_json payloads by rule identity; same-identity rules
        keep the larger ttl_turns. Either side empty falls through to the other."""
        old: list[dict[str, Any]] = json.loads(old_json) if isinstance(old_json, str) else []
        new: list[dict[str, Any]] = json.loads(new_json) if isinstance(new_json, str) else []
        if not old:
            return new_json
        if not new:
            return old_json
        merged: list[dict[str, Any]] = []
        index: dict[tuple[str, str, str, str | None], int] = {}
        for rule in [*old, *new]:
            key = (
                str(rule.get("kind", "")),
                json.dumps(rule.get("value"), sort_keys=True, ensure_ascii=False),
                str(rule.get("scope", "session")),
                rule.get("session_id"),
            )
            if key in index:
                merged[index[key]]["ttl_turns"] = max(
                    merged[index[key]].get("ttl_turns", 0), rule.get("ttl_turns", 0)
                )
            else:
                index[key] = len(merged)
                merged.append(dict(rule))
        return json.dumps(merged, separators=(",", ":"), ensure_ascii=False)

    def upsert_chunks(
        self,
        entries: Sequence[tuple[ChunkStamp, Sequence[float], SparseVector | None]],
    ) -> None:
        """Bulk upsert of many chunks in ONE merge commit (B6 drain batch write).

        The capture drain collects a whole session's new chunks and flushes them
        together — a single lock acquisition and LanceDB commit instead of one
        per turn. Empty entry list is a no-op. Each row reuses the per-chunk
        merge logic so counters and rules survive a bulk collision.
        """
        if not entries:
            return
        with self._write_lock:
            rows: list[dict[str, Any]] = []
            for chunk, dense, sparse in entries:
                row = self._to_row(chunk, dense, sparse)
                # intra-batch duplicate takes precedence over table lookup
                prior = next((p for p in rows if p["chunk_id"] == chunk.chunk_id), None)
                if prior is not None:
                    row = self._merge_upsert_row(prior, row)
                    rows.remove(prior)
                else:
                    existing = self._find_row(chunk.chunk_id)
                    if existing is not None:
                        row = self._merge_upsert_row(existing, row)
                rows.append(row)
            self._table.merge_insert(
                "chunk_id"
            ).when_matched_update_all().when_not_matched_insert_all().execute(rows)
            self._face_written(rows)
            self._note_face_version()

    def delete_chunk(self, chunk_id: str) -> None:
        with self._write_lock:
            self._table.delete(f"chunk_id = {_escape(chunk_id)}")
            self._face_dropped([chunk_id])
            self._scores_dropped([chunk_id])
            self._note_face_version()

    def mark_consolidated(self, chunk_ids: Sequence[str]) -> None:
        ids = list(chunk_ids)
        if not ids:
            return
        clause = ", ".join(_escape(cid) for cid in ids)
        with self._write_lock:
            self._table.update(where=f"chunk_id IN ({clause})", values={"consolidated": True})
            if self._face is not None:
                self._face.set_consolidated(ids)
            self._note_face_version()

    def purge_range(self, session_id: str, turn_start: int, turn_end: int) -> int:
        where = (
            f"session_id = {_escape(session_id)} "
            "AND turn_start IS NOT NULL AND turn_end IS NOT NULL "
            f"AND turn_start <= {_escape(turn_end)} AND turn_end >= {_escape(turn_start)}"
        )
        with self._write_lock:
            # The predicate is the only id source a delete has, so it is read
            # once under this lock: a row added between the read and the delete
            # would otherwise leave a score row behind.
            removed = [
                str(row["chunk_id"])
                for row in self._table.search().where(where).select(["chunk_id"]).to_list()
            ]
            self._table.delete(where)
            self._face_dropped(removed)
            self._scores_dropped(removed)
            self._note_face_version()
        return len(removed)

    def update_weights(self, updates: Sequence[WeightUpdate]) -> None:
        """Batch weight-column updates in ONE merge commit per field signature.

        The sweep/rebuild paths write only ``decay_weight`` and reinforce writes
        ``decay_weight`` + ``last_reinforced``, so a production batch is a single
        uniform signature and lands as exactly ONE ``merge_insert`` — one native
        commit instead of one per row. The original per-row ``table.update``
        burst (a commit per chunk) dragged the sweep to ~100ms/chunk on Windows
        and widened the concurrent-commit window until LanceDB's native writer
        deadlocked on overlapping enqueues (watchdog stack:
        background_loop.run -> concurrent.futures.result). Rows whose fields
        differ from a neighbour's are grouped by signature so ``merge_insert``
        never NULLs a column another row in the same batch deliberately leaves
        untouched; nothing is written for all-None rows.
        """
        wanted = [
            update
            for update in updates
            if update.decay_weight is not None
            or update.last_reinforced is not None
            or update.reinforce_count is not None
        ]
        if not wanted:
            return
        self._require_score_columns(
            "a decay weight",
            "write the score store instead (ScoreStore.apply) — the vector row no longer carries it",
        )
        groups: dict[tuple[bool, bool, bool], dict[str, WeightUpdate]] = {}
        for update in wanted:
            signature = (
                update.decay_weight is not None,
                update.last_reinforced is not None,
                update.reinforce_count is not None,
            )
            # A repeated chunk_id inside one batch resolves to its LAST member
            # (later declaration wins), matching the old sequential per-row
            # ``table.update`` path and the callers that intentionally collapse
            # two labels onto one carrier chunk. A deduped source also keeps
            # merge_insert strict — Lance refuses ambiguous multiple-source rows.
            groups.setdefault(signature, {})[str(update.chunk_id)] = update
        for signature, members in groups.items():
            has_decay, has_reinforced, has_count = signature
            rows = list(members.values())
            columns: dict[str, Any] = {"chunk_id": pa.array([u.chunk_id for u in rows], pa.string())}
            if has_decay:
                columns["decay_weight"] = pa.array(
                    [float(u.decay_weight) for u in rows if u.decay_weight is not None], pa.float32()
                )
            if has_reinforced:
                columns["last_reinforced"] = pa.array(
                    [float(u.last_reinforced) for u in rows if u.last_reinforced is not None],
                    pa.float64(),
                )
            if has_count:
                columns["reinforce_count"] = pa.array(
                    [int(u.reinforce_count) for u in rows if u.reinforce_count is not None], pa.int64()
                )
            with self._write_lock:
                self._table.merge_insert("chunk_id").when_matched_update_all().execute(pa.table(columns))
                self._note_face_version()

    def update_chunk_state(
        self,
        chunk_ids: Sequence[str],
        hit_increment: int | None = None,
        needs_reconcile: bool | None = None,
    ) -> None:
        """Port update_chunk_state; one batched SQL-expression update. The
        counter increment references the row; static pieces (last_hit_at,
        needs_reconcile) go in as SQL literals because LanceDB rejects passing
        `values` and `values_sql` in the same call."""
        ids = list(chunk_ids)
        if not ids:
            return
        if hit_increment is None and needs_reconcile is None:
            return
        if hit_increment is not None and hit_increment != 0:
            self._require_score_columns(
                "a hit count",
                "record the usage counter on the score store"
                " (ScoreUpdate.hit_increment) — the vector row no longer carries it",
            )
        clause = ", ".join(_escape(cid) for cid in ids)
        where = f"chunk_id IN ({clause})"
        updates_sql: dict[str, str] = {}
        if hit_increment is not None and hit_increment != 0:
            updates_sql["hit_count"] = f"hit_count + {int(hit_increment)}"
            if hit_increment > 0:
                updates_sql["last_hit_at"] = repr(time.time())
        if needs_reconcile is not None:
            updates_sql["needs_reconcile"] = "true" if needs_reconcile else "false"
        if updates_sql:
            with self._write_lock:
                self._table.update(where=where, values_sql=updates_sql)
                self._note_face_version()

    # ------------------------------------------------------------- reads

    def get_chunk(self, chunk_id: str) -> ChunkStamp | None:
        rows = self._table.search().where(f"chunk_id = {_escape(chunk_id)}").limit(1).to_list()
        return self._to_stamp(rows[0]) if rows else None

    def search(
        self,
        dense: Sequence[float],
        sparse: SparseVector | None,
        filter: ChunkFilter,
        top_k: int,
    ) -> list[SearchHit]:
        """Ranked hybrid search over the requested window (read path decides how)."""
        if self._recall_path == RECALL_PATH_SPLIT:
            hits = self._split_search(dense, sparse, filter, top_k)
            if hits is not None:
                return hits
        return self._legacy_search(dense, sparse, filter, top_k)

    def _legacy_search(
        self,
        dense: Sequence[float],
        sparse: SparseVector | None,
        filter: ChunkFilter,
        top_k: int,
    ) -> list[SearchHit]:
        where = self._filter_sql(filter)
        candidate_k = max(top_k * 4, top_k + 50)
        rows = (
            self._table.search(list(dense), vector_column_name="vector_dense")
            .where(where)
            .metric("cosine")
            .limit(candidate_k)
            .to_list()
        )
        hits: list[SearchHit] = []
        for row in rows:
            dense_sim = 1.0 - float(row["_distance"])
            sparse_sim = self._sparse_similarity(sparse, row) if sparse is not None else None
            score = _fused_similarity(dense_sim, sparse_sim)
            hits.append(SearchHit(chunk=self._to_stamp(row), similarity=float(score)))
        hits.sort(key=_rank_key)
        return hits[:top_k]

    def near_duplicate(
        self, vector: Sequence[float], threshold: float, profile_id: str | None = None
    ) -> list[ChunkStamp]:
        """Capped top-K scan + exact cosine re-score probe; returns the stamps.
        Thin wrapper over ``near_duplicate_ranked`` (the shared probe)."""
        return [chunk for chunk, _ in self.near_duplicate_ranked(vector, threshold, profile_id)]

    def near_duplicate_ranked(
        self, vector: Sequence[float], threshold: float, profile_id: str | None = None
    ) -> list[tuple[ChunkStamp, float]]:
        """Capped top-K scan + exact cosine re-score probe, returning
        ``(chunk, similarity)`` pairs sorted by similarity desc then chunk_id
        asc. profile_id scopes the probe to one profile (D5 isolation); when
        omitted the whole table is probed. The top-K cap widens while its K-th
        candidate's dense similarity stays within MARGIN of the threshold, so a
        true duplicate ranked just beyond the initial K is still caught.
        Residual envelope: a duplicate whose top-K rank lands beyond the widened
        K, or whose dense similarity sits below the threshold, is missed — the
        sparse signature never rescues the probe. Each match is reconstructed
        from the probe rows themselves — never re-read through ``get_chunk``
        (B6 round-trip elimination: no per-match table re-read on the drain
        hot path).
        """
        global _widening_count
        query = [float(value) for value in vector]
        query_norm = math.sqrt(sum(value * value for value in query)) or 1.0
        where = self._filter_sql_all(ChunkFilter(profile_id=profile_id or "*"))
        k = _NEAR_DUP_PREFILTER_K
        while True:
            rows = (
                self._table.search(query, vector_column_name="vector_dense")
                .where(where)
                .metric("cosine")
                .limit(k)
                .to_list()
            )
            if len(rows) < k:
                break
            kth_sim = 1.0 - float(rows[-1]["_distance"])
            if kth_sim < threshold - _NEAR_DUP_WIDEN_MARGIN:
                break
            _widening_count += 1
            k = max(k * _NEAR_DUP_WIDEN_FACTOR, k + _NEAR_DUP_WIDEN_STEP)
        matches: list[tuple[float, str]] = []
        for row in rows:
            similarity = self._dense_similarity(query, query_norm, row)
            if similarity >= threshold:
                matches.append((similarity, str(row["chunk_id"])))
        if not matches:
            return []
        matches.sort(key=lambda entry: (-entry[0], entry[1]))
        rows_by_id = {str(row["chunk_id"]): row for row in rows}
        return [(self._to_stamp(rows_by_id[chunk_id]), similarity) for similarity, chunk_id in matches]

    def snapshot_read(self, filter: ChunkFilter) -> list[ChunkStamp]:
        version = self._table.version
        snapshot = self._db.open_table(self.table_name, version=version)
        where = self._filter_sql(filter)
        total = snapshot.count_rows(filter=where)
        rows: list[dict[str, Any]] = []
        step = 500
        for offset in range(0, total, step):
            batch = snapshot.search().where(where).limit(min(step, total - offset)).offset(offset).to_list()
            rows.extend(batch)
        return [self._to_stamp(row) for row in rows]

    def distinct_profile_ids(self) -> set[str]:
        """Every captured namespace, paged as a projection-only scan."""
        ids: set[str] = set()
        step = 1000
        offset = 0
        while True:
            batch = self._table.search().select(["profile_id"]).limit(step).offset(offset).to_list()
            if not batch:
                break
            ids.update(str(row["profile_id"]) for row in batch)
            offset += step
        return ids

    def list_chunks(self, filter: ChunkFilter, page: Page) -> PageResult[ChunkStamp]:
        """One page of the filtered set, newest first.

        ``ingested_at`` descending, then ``chunk_id`` ascending: a page boundary
        must fall in one fixed place, so rows sharing a timestamp cannot page in
        an engine-defined order where the same read returns a different page
        for the same offset.
        """
        where = self._filter_sql(filter)
        total = self._table.count_rows(filter=where)
        rows = (
            self._table.search()
            .where(where)
            .order_by(
                [
                    ColumnOrdering(column_name="ingested_at", ascending=False),
                    ColumnOrdering(column_name="chunk_id", ascending=True),
                ]
            )
            .limit(page.limit)
            .offset(page.offset)
            .to_list()
        )
        return PageResult(
            items=[self._to_stamp(row) for row in rows],
            total=total,
            offset=page.offset,
            limit=page.limit,
        )

    def read_score_page(self, offset: int, limit: int) -> list[dict[str, Any]]:
        """Projection scan of the five score columns, one page at a time.

        The score store seeds from this: a projection keeps text and vectors
        out of the read, and the ordering makes offset paging deterministic. A
        rebuilt dataset has no columns left to project, and nothing else holds
        the values, so it refuses rather than returning an empty page that would
        read as "nothing to seed".
        """
        self._require_score_columns(
            "the seed's source rows",
            "there is no source left to seed from, so the score store is the only copy:"
            " restore the pre-migration snapshot 'mnemoseed-local migrate' keeps beside the dataset",
        )
        rows = (
            self._table.search()
            .select(
                [
                    "chunk_id",
                    "decay_weight",
                    "last_reinforced",
                    "hit_count",
                    "last_hit_at",
                    "reinforce_count",
                ]
            )
            .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
            .limit(limit)
            .offset(offset)
            .to_list()
        )
        return [dict(row) for row in rows]

    def get_dense(self, chunk_ids: Sequence[str]) -> dict[str, list[float]]:
        """Batch dense projection backing Atlas PCA (CHUNKS-ONLY)."""
        ids = [str(cid) for cid in chunk_ids if cid]
        if not ids:
            return {}
        clause = ", ".join(_escape(cid) for cid in ids)
        where = f"chunk_id IN ({clause})"
        rows = self._table.search().where(where).select(["chunk_id", "vector_dense"]).to_list()
        result: dict[str, list[float]] = {}
        for row in rows:
            cid = str(row.get("chunk_id"))
            vec = row.get("vector_dense")
            if vec is None:
                continue
            result[cid] = [float(v) for v in vec]
        return result

    async def close(self) -> None:
        """Release the connection (no-op; LanceDB owns no client handle)."""

    # ------------------------------------------------------- recall read path

    @property
    def recall_path(self) -> str:
        """The path this store actually serves.

        Never the configured one: a split selection whose face cannot be built
        serves the direct scan, so it must not report itself as split.
        """
        if self._recall_path == RECALL_PATH_SPLIT and self._face is None:
            return RECALL_PATH_LEGACY
        return self._recall_path

    @property
    def face(self) -> VectorFace | None:
        """The exact-scan face, or ``None`` when it is not serving."""
        return self._face

    def attach_scores(self, scores: ChunkScores) -> None:
        """Wire the score store: row removal co-deletes, split ranking reads it."""
        self._scores = scores

    def select_recall_path(self, path: str) -> None:
        """Select the read path and build the exact-scan face for ``split``.

        ``split`` refuses a store whose scores have not finished seeding: ranking
        a partially scored table would rank past rows it cannot weigh, and the
        refusal has to be loud because that is a data-integrity state, not a
        performance one.

        A face build failure is not fatal: the split path serves the direct scan
        (the legacy query) and warns, because a silent empty result would be the
        worst outcome of this feature. The build is retried on the read path.
        """
        if path not in RECALL_PATHS:
            raise ValueError(f"unknown recall path {path!r}")
        if path == RECALL_PATH_SPLIT:
            self._require_complete_scores()
        else:
            # The direct scan pushes the decay floor into the store's WHERE
            # clause; a rebuilt dataset has no such column, so serving it would
            # admit rows the floor exists to exclude.
            self._require_score_columns("the direct scan's decay floor", _RECOVERY_SERVE_SPLIT)
        self._recall_path = path
        if path != RECALL_PATH_SPLIT:
            self._face = None
            return
        self._face = self._rebuild_face("startup")

    def _require_complete_scores(self) -> None:
        """Refuse the split path on a store whose score rows are incomplete.

        An empty vector table has nothing unscored, so the first boot of a fresh
        home passes. A table with rows and no finished seed does not, and the
        recovery depends on the shape: re-seeding needs the score columns, which
        a rebuilt dataset no longer has.
        """
        scores = self._scores
        if scores is None:
            raise ScoreSeedIncompleteError("the split read path needs a score store and none is attached")
        rows = int(self._table.count_rows())
        if rows == 0:
            return
        state = scores.seed_state
        if state == SCORE_SEED_COMPLETE:
            return
        logger.error(
            "refusing the split recall path: score store seed is %r for %d vector rows",
            state,
            rows,
        )
        if self._vector_schema_version >= VECTOR_SCHEMA_SCORE_SPLIT:
            recovery = (
                "this dataset was rebuilt without its score columns, so there is nothing left to"
                " seed from: restore the pre-migration snapshot that 'mnemoseed-local migrate'"
                " keeps beside the dataset"
            )
        else:
            recovery = (
                'boot once with [recall] path = "legacy" — the boot seeding resumes and finishes'
                ' the copy — then set [recall] path = "split" again'
            )
        raise ScoreSeedIncompleteError(
            f"score store seed is {state!r} ({scores.count()} score rows) for {rows} vector rows;"
            f" the split read path would rank past unscored rows. Recovery: {recovery}"
        )

    @property
    def face_state(self) -> str:
        """The exact-scan face's state: ``off``, ``serving`` or ``degraded``.

        ``degraded`` means the split path is selected but the face cannot be
        built, so recall is serving the direct scan: the status surface reports
        that, not the configured path.
        """
        if self._recall_path != RECALL_PATH_SPLIT:
            return "off"
        return "serving" if self._face is not None else "degraded"

    @property
    def face_failures(self) -> int:
        """Consecutive face-build failures since the last successful build."""
        return self._face_build_failures

    @property
    def face_retry_in_s(self) -> float:
        """Seconds until the next build attempt (``0`` when none is pending)."""
        return max(0.0, round(self._face_retry_at - self._clock(), 1))

    @property
    def face_rebuilds(self) -> int:
        """Full face builds since this store was opened (diagnostics)."""
        return self._face_rebuilds

    def _rebuild_face(self, reason: str) -> VectorFace | None:
        """Build the face from the store; ``None`` when the build fails.

        A failed build is not fatal: the split path serves the direct scan and
        warns, and the next read retries. Only the first failure of a run is a
        warning — a store that cannot build would otherwise log once a second.
        """
        started = time.perf_counter()
        before_mb = process_commit_mb()
        try:
            face = self._build_face()
        except Exception:
            self._face_build_failures += 1
            self._face_retry_at = self._clock() + self._face_retry_delay_s
            self._face_retry_delay_s = min(_FACE_RETRY_CAP_S, self._face_retry_delay_s * 2.0)
            if self._face_build_failures == 1:
                logger.warning(
                    "vector face build failed (%s): the split recall path serves the direct scan"
                    " until a later read can rebuild it",
                    reason,
                    exc_info=True,
                )
            else:
                logger.debug("vector face build failed again (%s)", reason, exc_info=True)
            return None
        elapsed = time.perf_counter() - started
        after_mb = process_commit_mb()
        self._face_rebuilds += 1
        self._face_build_failures = 0
        self._face_retry_at = 0.0
        self._face_retry_delay_s = _FACE_RETRY_BASE_S
        self._face_version = int(self._table.version)
        logger.info(
            "vector face built (%s) in %.2f s: %d rows, %.1f MiB vectors, process commit %s -> %s MB",
            reason,
            elapsed,
            len(face),
            face.vectors_bytes / (1024.0 * 1024.0),
            "n/a" if before_mb is None else f"{before_mb:.0f}",
            "n/a" if after_mb is None else f"{after_mb:.0f}",
        )
        return face

    def _split_search(
        self,
        dense: Sequence[float],
        sparse: SparseVector | None,
        filter: ChunkFilter,
        top_k: int,
    ) -> list[SearchHit] | None:
        """The ordered read path: admit, score, join, gate, truncate, fuse.

        Returns ``None`` when the face cannot serve (missing or too far out of
        step with the store and unrebuildable), so the caller can fall back.
        """
        try:
            if self._scores is None:
                # Ranking without the current weights would be ranking on the
                # frozen column again: serve the direct scan instead of a
                # result that looks right and is not.
                self._warn_face_fallback("the split read path has no score store")
                return None
            face = self._current_face()
            if face is None:
                return None
            admission = StaticAdmission.from_filter(filter)
            rank = DynamicRank.from_filter(filter)
            # 1. static admission: ids only, the vector table's own semantics.
            ids = self._admitted_ids(admission)
            if not ids:
                return []
            # 2. exact cosine over the admission set (the in-process face).
            scored = face.rank(ids, numpy.asarray(dense, dtype=numpy.float32))
            # 3. left join the current scores; a missing row resolves to default.
            current: dict[str, ChunkScore] = dict(self._scores.get_many(ids))
            now = time.time()
            admitted: list[tuple[FaceRow, float]] = []
            # 4. the dynamic gate over the FULL admission set, before truncation.
            for row, similarity in scored:
                state = current.get(row.chunk_id)
                decay = (
                    state.decay_weight
                    if state is not None
                    else default_decay(
                        row.confidence,
                        row.source,
                        consolidated=row.consolidated,
                        ingested_at=row.ingested_at,
                        now=now,
                    )
                )
                if rank.admits(decay, explicit_pin=row.explicit_pin):
                    admitted.append((row, similarity))
            # 5. truncate by DENSE similarity to the candidate window.
            candidates = admitted[: max(top_k * 4, top_k + 50)]
            if not candidates:
                return []
            # 6. fuse sparse inside that window, order by the fused score.
            rows = self._rows_by_ids([row.chunk_id for row, _ in candidates])
            hits: list[SearchHit] = []
            for row, similarity in candidates:
                stored = rows.get(row.chunk_id)
                if stored is None:
                    continue
                sparse_sim = self._sparse_similarity(sparse, stored) if sparse is not None else None
                hits.append(
                    SearchHit(
                        chunk=self._to_stamp(stored),
                        similarity=float(_fused_similarity(similarity, sparse_sim)),
                    )
                )
        except Exception:
            self._warn_face_fallback("the split read path raised", exc_info=True)
            return None
        hits.sort(key=_rank_key)
        return hits[:top_k]

    def _admitted_ids(self, admission: StaticAdmission) -> list[str]:
        """Step 1: an id-only projection scan under the static admission.

        Ordered by id so a page boundary can never skip or repeat a row: offset
        paging over an unordered scan has no stable notion of "the next page".
        """
        where = self._filter_sql(admission.to_filter())
        ids: list[str] = []
        offset = 0
        while True:
            page = (
                self._table.search()
                .where(where)
                .select(["chunk_id"])
                .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
                .limit(_SCAN_PAGE)
                .offset(offset)
                .to_list()
            )
            ids.extend(str(row["chunk_id"]) for row in page)
            if len(page) < _SCAN_PAGE:
                return ids
            offset += len(page)

    def _rows_by_ids(self, chunk_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Full rows for a known id set (the candidate window)."""
        if not chunk_ids:
            return {}
        clause = ", ".join(_escape(chunk_id) for chunk_id in chunk_ids)
        rows = self._table.search().where(f"chunk_id IN ({clause})").limit(len(chunk_ids)).to_list()
        return {str(row["chunk_id"]): row for row in rows}

    # ------------------------------------------------------------- the face

    def _build_face(self) -> VectorFace:
        """Read every row's vector and admission columns into a new face."""
        face = VectorFace(dimensions=self.dimensions)
        entries: list[tuple[FaceRow, numpy.ndarray]] = []
        offset = 0
        while True:
            table = (
                self._table.search()
                .select(
                    [
                        "chunk_id",
                        "vector_dense",
                        "explicit_pin",
                        "provenance",
                        "ingested_at",
                        "consolidated",
                    ]
                )
                .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
                .limit(_SCAN_PAGE)
                .offset(offset)
                .to_arrow()
            )
            page = table.num_rows
            if page == 0:
                break
            ids = table.column("chunk_id").to_pylist()
            pins = table.column("explicit_pin").to_pylist()
            provenance = table.column("provenance").to_pylist()
            ingested = table.column("ingested_at").to_pylist()
            consolidated = table.column("consolidated").to_pylist()
            flat = table.column("vector_dense").combine_chunks().flatten()
            vectors = numpy.frombuffer(
                flat.buffers()[1],
                dtype=numpy.float32,
                count=len(flat),
                offset=flat.offset * (flat.type.bit_width // 8),
            ).reshape(page, self.dimensions)
            for position in range(page):
                entries.append(
                    (
                        face_row_from_columns(
                            {
                                "chunk_id": ids[position],
                                "explicit_pin": pins[position],
                                "provenance": provenance[position],
                                "ingested_at": ingested[position],
                                "consolidated": consolidated[position],
                            }
                        ),
                        vectors[position],
                    )
                )
            if page < _SCAN_PAGE:
                break
            offset += page
        face.load(entries)
        return face

    def _note_face_version(self) -> None:
        """Record that the face is current for the version this write produced."""
        self._face_version = int(self._table.version)

    def _current_face(self) -> VectorFace | None:
        """The face, re-checked against the store at most once a second.

        The signal is the pair ``(version, count)`` read from a probe handle: a
        version bump catches a writer that replaced a row in place (same count),
        a count bump catches one that added or removed rows. Both are cheap
        metadata. When either disagrees with what the face was built from, the
        face rebuilds before it serves.

        A face that could not be built is retried here rather than staying
        downgraded for the process's lifetime.
        """
        face = self._face
        now = self._clock()
        if face is not None and now - self._face_checked_at < rebuild_interval_s():
            return face
        if face is None:
            if self._recall_path != RECALL_PATH_SPLIT or now < self._face_retry_at:
                return None
            self._face = self._rebuild_face("retry after a failed build")
            if self._face is not None:
                self._face_checked_at = now
            return self._face
        try:
            # The serving handle keeps the version it opened, so its own pair is
            # this process's last write. A probe handle reads the store's current
            # one; only a mismatch is worth adopting, because that is the moment
            # the serving handle becomes a stale view of the dataset. LanceDB
            # tables hold no independent OS resource (no close to call), so a
            # probe is bounded by living exactly as long as this check unless it
            # is adopted; the adopted one replaces the previous reference.
            probe = self._db.open_table(self.table_name)
            version = int(probe.version)
            rows = int(probe.count_rows())
        except Exception:
            self._warn_face_fallback("the vector store could not be checked", exc_info=True)
            return None
        # Only a successful probe may advance the throttle: a check that could
        # not run is not a check.
        self._face_checked_at = now
        if version == self._face_version and rows == len(face):
            return face
        self._table = probe
        self._face = self._rebuild_face(
            f"store moved (version {self._face_version}->{version}, rows {len(face)}->{rows})"
        )
        return self._face

    def _warn_face_fallback(self, reason: str, *, exc_info: bool = False) -> None:
        now = self._clock()
        if now - self._face_warned_at < _FACE_WARN_INTERVAL_S:
            return
        self._face_warned_at = now
        logger.warning("%s: recall serves the direct scan instead", reason, exc_info=exc_info)

    def _face_written(self, rows: Sequence[dict[str, Any]]) -> None:
        """Record rows this store just wrote, so no rebuild is needed for them."""
        face = self._face
        if face is None or not rows:
            return
        face.add(
            [(self._face_row(row), numpy.asarray(row["vector_dense"], dtype=numpy.float32)) for row in rows]
        )

    def _face_dropped(self, chunk_ids: Sequence[str]) -> None:
        face = self._face
        if face is None or not chunk_ids:
            return
        face.discard([str(chunk_id) for chunk_id in chunk_ids])

    def _scores_dropped(self, chunk_ids: Sequence[str]) -> None:
        """Remove the score rows of chunks this store just removed."""
        if self._scores is None or not chunk_ids:
            return
        self._scores.delete_scores([str(chunk_id) for chunk_id in chunk_ids])

    @staticmethod
    def _face_row(row: dict[str, Any]) -> FaceRow:
        return face_row_from_columns(row)

    # ------------------------------------------------------------ schema

    def _schema(self) -> pa.Schema:
        """The A.1 row shape this release targets: no score columns on the row.

        A dataset reaches this shape by the migration that rebuilds it. A
        dataset created before that migration runs keeps the five score columns
        as a frozen copy (``_storage_schema``); both shapes are readable, and
        only the migration removes the second one.
        """
        sparse = pa.struct(
            [
                pa.field("indices", pa.list_(pa.int64())),
                pa.field("values", pa.list_(pa.float32())),
            ]
        )
        cues = pa.struct(
            [
                pa.field("project", pa.string()),
                pa.field("host", pa.string()),
                pa.field("task", pa.string()),
                pa.field("tools_used", pa.list_(pa.string())),
                pa.field("time_bucket", pa.string()),
                pa.field("emotion_valence", pa.float32()),
                pa.field("entities", pa.list_(pa.string())),
            ]
        )
        event = pa.struct(
            [
                pa.field("at", pa.float64()),
                pa.field("action", pa.string()),
                pa.field("actor", pa.string()),
                pa.field("detail", pa.string()),
            ]
        )
        provenance = pa.struct(
            [
                pa.field("asserted_by", pa.string()),
                pa.field("agent_id", pa.string()),
                pa.field("source", pa.string()),
                pa.field("source_ref", pa.string()),
                pa.field("confidence", pa.float32()),
                pa.field("asserted_at", pa.float64()),
                pa.field("history", pa.list_(event)),
            ]
        )
        score = pa.struct(
            [
                pa.field("emotion", pa.float32()),
                pa.field("novelty", pa.float32()),
                pa.field("causal", pa.float32()),
                pa.field("total", pa.float32()),
            ]
        )
        return pa.schema(
            [
                pa.field("chunk_id", pa.string()),
                pa.field("profile_id", pa.string()),
                pa.field("text", pa.string()),
                pa.field("vector_dense", pa.list_(pa.float32(), self.dimensions)),
                pa.field("vector_sparse", sparse),
                pa.field("session_id", pa.string()),
                pa.field("turn_start", pa.int64()),
                pa.field("turn_end", pa.int64()),
                pa.field("anima_id", pa.string()),
                pa.field("cognitive_tier", pa.int64()),
                pa.field("model_id", pa.string()),
                pa.field("persona_id", pa.string()),
                pa.field("cues", cues),
                pa.field("provenance", provenance),
                pa.field("score", score),
                pa.field("consolidated", pa.bool_()),
                pa.field("ingested_at", pa.float64()),
                pa.field("peripheral_gaps", pa.bool_()),
                pa.field("needs_reconcile", pa.bool_()),
                # denormalized filter index (internal, prd-08 A.4)
                pa.field("entities_filter", pa.string()),
                # B2.7 Scheme 2-lite: verbatim standing-constraint JSON
                pa.field("rules_json", pa.string()),
                # design/09 §3.5 route (b): denormalized pin-class flag so the
                # rescue-band prefilter can exclude sub-floor non-pin rows
                pa.field("explicit_pin", pa.bool_()),
                # inert origin-agent attribution label (write-time provenance)
                pa.field("origin_agent", pa.string()),
                # session lineage: parent session id (subagent/orchestrator nesting)
                pa.field("session_parent_id", pa.string()),
            ]
        )

    #: The five score columns a dataset carries until the migration rebuilds it,
    #: each inserted after the field it historically followed.
    _LEGACY_SCORE_LAYOUT: tuple[tuple[str, pa.DataType, str], ...] = (
        ("decay_weight", pa.float32(), "score"),
        ("last_reinforced", pa.float64(), "decay_weight"),
        ("hit_count", pa.int64(), "needs_reconcile"),
        ("last_hit_at", pa.float64(), "hit_count"),
        ("reinforce_count", pa.int64(), "last_hit_at"),
    )

    def _storage_schema(self) -> pa.Schema:
        """The row shape a dataset is created with.

        It is the A.1 row plus the five score columns: a dataset keeps them as a
        frozen copy until the migration rebuilds it, and the release that
        removes them for good is the one that also stops creating datasets this
        way.
        """
        fields = list(self._schema())
        for name, column_type, anchor in self._LEGACY_SCORE_LAYOUT:
            position = next(index for index, field in enumerate(fields) if field.name == anchor)
            fields.insert(position + 1, pa.field(name, column_type))
        return pa.schema(fields)

    def _existing_tables(self) -> list[str]:
        """Table names in this database.

        lancedb < 0.3x returned a plain list from list_tables(); newer
        versions return a response object with a ``tables`` attribute. Normalise
        both so the exists-check drives open-vs-create correctly.
        """
        listing = self._db.list_tables()
        if isinstance(listing, (list, tuple)):
            return [str(name) for name in listing]
        tables = getattr(listing, "tables", None)
        return [str(name) for name in tables] if tables is not None else []

    def _ensure_table(self) -> None:
        if self.table_name in self._existing_tables():
            self._table = self._db.open_table(self.table_name)
            # rules_json: B2.7 standing constraints; explicit_pin: design/09
            # §3.5 pin-class flag (legacy rows keep NULL until their next
            # rewrite and the filter clause falls back to the authoritative
            # provenance source); origin_agent: write-time attribution label;
            # session_parent_id: session-lineage carrier.
            for name, column_type in (
                ("rules_json", pa.string()),
                ("explicit_pin", pa.bool_()),
                ("origin_agent", pa.string()),
                ("session_parent_id", pa.string()),
            ):
                if name not in self._table.schema.names:
                    self._add_nullable_column(name, column_type)
        else:
            self._table = self._db.create_table(self.table_name, schema=self._storage_schema())

    def _add_nullable_column(self, name: str, column_type: pa.DataType) -> None:
        """Add one NULL-born column (existing rows stay NULL until rewritten)."""
        try:
            self._table.add_columns({name: column_type})
        except TypeError:
            # lancedb >= 0.20 expects a field/schema for NULL columns
            self._table.add_columns([pa.field(name, column_type)])
        self._table = self._db.open_table(self.table_name)

    # ------------------------------------------------------------- mapping

    def _to_row(
        self,
        chunk: ChunkStamp,
        dense: Sequence[float],
        sparse: SparseVector | None,
    ) -> dict[str, Any]:
        cues = chunk.cues
        emotion = cues.emotion
        provenance = chunk.provenance
        row: dict[str, Any] = {
            "chunk_id": chunk.chunk_id,
            "profile_id": chunk.profile_id,
            "text": chunk.text,
            "vector_dense": [float(value) for value in dense],
            "vector_sparse": (
                {"indices": [int(i) for i in sparse.indices], "values": [float(v) for v in sparse.values]}
                if sparse is not None
                else {"indices": [], "values": []}
            ),
            "session_id": provenance.session_id,
            "turn_start": chunk.turn_start,
            "turn_end": chunk.turn_end,
            "anima_id": chunk.persona_id,
            "cognitive_tier": int(chunk.cognitive_tier),
            "model_id": chunk.model_id,
            "persona_id": chunk.persona_id,
            "cues": {
                "project": cues.project,
                "host": cues.host,
                "task": cues.task,
                "tools_used": [str(tool) for tool in cues.tools_used],
                "time_bucket": cues.time_bucket,
                "emotion_valence": (
                    float(emotion.valence) if emotion and emotion.valence is not None else None
                ),
                "entities": [str(entity) for entity in cues.entities],
            },
            "provenance": {
                "asserted_by": provenance.asserted_by,
                "agent_id": provenance.agent_id,
                "source": provenance.source,
                "source_ref": provenance.session_id,
                "confidence": float(provenance.confidence),
                "asserted_at": float(provenance.asserted_at),
                "history": [self._event_to_row(event) for event in provenance.history],
            },
            "score": {
                "emotion": 0.0,
                "novelty": 0.0,
                "causal": 0.0,
                "total": float(chunk.score),
            },
            # The five score columns are a frozen copy on a dataset that has not
            # been migrated yet; writing them keeps that shape complete.
            "decay_weight": float(chunk.decay_weight),
            "last_reinforced": float(
                chunk.last_reinforced if chunk.last_reinforced is not None else chunk.ingested_at
            ),
            "consolidated": bool(chunk.consolidated),
            "ingested_at": float(chunk.ingested_at),
            "peripheral_gaps": bool(emotion.peripheral_gaps) if emotion else False,
            "needs_reconcile": False,
            "hit_count": 0,
            "last_hit_at": None,
            "reinforce_count": 0,
            "entities_filter": ",".join(cues.entities),
            "rules_json": (
                json.dumps(chunk.rules, separators=(",", ":"), ensure_ascii=False) if chunk.rules else None
            ),
            "explicit_pin": is_explicit_pin(provenance.source),
            "origin_agent": chunk.origin_agent,
            "session_parent_id": chunk.session_parent_id,
        }
        if self._vector_schema_version >= VECTOR_SCHEMA_SCORE_SPLIT:
            # A rebuilt dataset has no score columns; a payload that named them
            # would be rejected, and their values live in the score store.
            for field in SCORE_FIELDS:
                row.pop(field, None)
        return row

    def _to_stamp(self, row: dict[str, Any]) -> ChunkStamp:
        cues_row = row["cues"] or {}
        prov_row = row["provenance"] or {}
        score_row = row["score"] or {}
        valence_raw = cues_row.get("emotion_valence")
        valence = float(valence_raw) if isinstance(valence_raw, (int, float)) else None
        peripheral_gaps = bool(row["peripheral_gaps"])
        has_emotion = valence is not None or peripheral_gaps
        return ChunkStamp(
            chunk_id=str(row["chunk_id"]),
            profile_id=str(row["profile_id"]),
            text=str(row["text"]),
            cognitive_tier=CognitiveTier(int(row["cognitive_tier"])),
            model_id=str(row["model_id"]),
            persona_id=row.get("persona_id"),
            origin_agent=row.get("origin_agent"),
            session_parent_id=row.get("session_parent_id"),
            cues=Cues(
                project=cues_row.get("project"),
                host=cues_row.get("host"),
                task=cues_row.get("task"),
                tools_used=[str(tool) for tool in (cues_row.get("tools_used") or [])],
                time_bucket=cues_row.get("time_bucket"),
                entities=[str(entity) for entity in (cues_row.get("entities") or [])],
                emotion=(
                    EmotionCue(valence=valence, peripheral_gaps=peripheral_gaps) if has_emotion else None
                ),
            ),
            provenance=Provenance(
                asserted_by=str(prov_row.get("asserted_by", "")),
                agent_id=prov_row.get("agent_id"),
                session_id=prov_row.get("source_ref"),
                source=str(prov_row.get("source", "")),
                confidence=float(prov_row.get("confidence", 0.5)),
                asserted_at=float(prov_row.get("asserted_at", 0.0)),
                history=[
                    ProvenanceEvent(**self._event_from_row(event))
                    for event in (prov_row.get("history") or [])
                ],
            ),
            decay_weight=float(row["decay_weight"]) if "decay_weight" in row else _ABSENT_DECAY,
            last_reinforced=(
                float(row["last_reinforced"]) if row.get("last_reinforced") is not None else None
            ),
            score=float(score_row.get("total", 0.0)),
            consolidated=bool(row["consolidated"]),
            needs_reconcile=bool(row.get("needs_reconcile", False)),
            ingested_at=float(row["ingested_at"]),
            turn_start=int(row["turn_start"]) if row.get("turn_start") is not None else None,
            turn_end=int(row["turn_end"]) if row.get("turn_end") is not None else None,
            rules=self._parse_rules(row.get("rules_json")),
        )

    @staticmethod
    def _parse_rules(raw: object) -> list[dict[str, Any]]:
        if not isinstance(raw, str) or not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError, TypeError:
            return []
        return parsed if isinstance(parsed, list) else []

    # ------------------------------------------------------------- helpers

    def _event_to_row(self, event: ProvenanceEvent) -> dict[str, Any]:
        return {
            "at": float(event.at),
            "action": event.action,
            "actor": event.actor,
            "detail": json.dumps(event.detail, separators=(",", ":"), default=str),
        }

    def _event_from_row(self, event: dict[str, Any]) -> dict[str, Any]:
        detail_raw = event.get("detail") or "{}"
        try:
            detail = json.loads(detail_raw)
        except ValueError, TypeError:
            detail = {}
        return {
            "at": float(event.get("at", 0.0)),
            "action": str(event.get("action", "")),
            "actor": str(event.get("actor", "")),
            "detail": detail,
        }

    def _filter_sql(self, filter: ChunkFilter) -> str:
        """SQL WHERE clause scoped to one profile (search/list/snapshot)."""
        parts = [f"profile_id = {_escape(filter.profile_id)}"]
        parts.extend(self._filter_extra_sql(filter))
        return " AND ".join(parts)

    def _filter_sql_all(self, filter: ChunkFilter) -> str:
        """SQL WHERE clause covering every profile (near-duplicate probe)."""
        parts: list[str] = []
        if filter.profile_id not in (None, "", "*"):
            parts.append(f"profile_id = {_escape(filter.profile_id)}")
        parts.extend(self._filter_extra_sql(filter))
        return " AND ".join(parts) if parts else "true"

    def _filter_extra_sql(self, filter: ChunkFilter) -> list[str]:
        parts: list[str] = []
        if filter.pin_min_decay is not None and filter.pin_min_decay < filter.min_decay:
            # design/09 §3.5 route (b): two-band admission in the STORAGE
            # prefilter — sub-floor rows must be explicit pins. The flag covers
            # new rows; the provenance-source disjunct keeps pre-flag legacy
            # rows authoritative (NULL flag never changes class membership).
            self._require_score_columns("a decay band", _RECOVERY_SERVE_SPLIT)
            pin_band = (
                f"((explicit_pin = true OR provenance['source'] = {_escape(EXPLICIT_PIN_SOURCE)}) "
                f"AND decay_weight >= {_escape(filter.pin_min_decay)})"
            )
            if filter.min_decay > 0.0:
                parts.append(f"(decay_weight >= {_escape(filter.min_decay)} OR {pin_band})")
            else:
                parts.append(pin_band)
        elif filter.min_decay > 0.0:
            self._require_score_columns("a decay band", _RECOVERY_SERVE_SPLIT)
            parts.append(f"decay_weight >= {_escape(filter.min_decay)}")
        if filter.ingested_after is not None:
            parts.append(f"ingested_at >= {_escape(filter.ingested_after)}")
        if filter.ingested_before is not None:
            parts.append(f"ingested_at <= {_escape(filter.ingested_before)}")
        if filter.session_id is not None:
            parts.append(f"session_id = {_escape(filter.session_id)}")
        if filter.chunk_ids:
            ids = ", ".join(_escape(chunk_id) for chunk_id in filter.chunk_ids)
            parts.append(f"chunk_id IN ({ids})")
        if filter.turn_start is not None:
            parts.append(f"turn_start IS NOT NULL AND turn_start >= {_escape(filter.turn_start)}")
        if filter.turn_end is not None:
            parts.append(f"turn_end IS NOT NULL AND turn_end <= {_escape(filter.turn_end)}")
        if filter.entities:
            contains = []
            for entity in filter.entities:
                escaped = _escape(entity)
                contains.append(
                    f"(entities_filter = {escaped} OR entities_filter LIKE {_escape(entity + ',%')} "
                    f"OR entities_filter LIKE {_escape('%,' + entity)} "
                    f"OR entities_filter LIKE {_escape('%,' + entity + ',%')})"
                )
            group = " OR ".join(contains)
            if filter.entities_allow_missing:
                # Recall-surface tolerance (D2): an empty stored filter means
                # "no entity evidence", never a contradiction.
                group = "entities_filter = '' OR " + group
            parts.append("(" + group + ")")
        if filter.consolidated is not None:
            parts.append("consolidated = " + ("true" if filter.consolidated else "false"))
        if filter.needs_reconcile is not None:
            parts.append("needs_reconcile = " + ("true" if filter.needs_reconcile else "false"))
        if filter.rules_not_null:
            if "rules_json" not in self._table.schema.names:
                logger.warning("rules_json column missing; degrading rules_not_null filter to no-op")
            else:
                parts.append("rules_json IS NOT NULL AND rules_json <> ''")
        return parts

    def _dense_similarity(self, query: Sequence[float], query_norm: float, row: dict[str, Any]) -> float:
        row_vector = row["vector_dense"]
        row_norm = math.sqrt(sum(value * value for value in row_vector)) or 1.0
        dot = sum(q * v for q, v in zip(query, row_vector, strict=False))
        return float(dot / (query_norm * row_norm))

    def _sparse_similarity(self, query: SparseVector, row: dict[str, Any]) -> float:
        stored = row.get("vector_sparse") or {}
        indices = stored.get("indices") or []
        values = stored.get("values") or []
        if not indices or not values:
            return 0.0
        left = dict(zip(query.indices, query.values, strict=False))
        right = dict(zip((int(i) for i in indices), (float(v) for v in values), strict=False))
        query_norm = math.sqrt(sum(v * v for v in query.values)) or 1.0
        stored_norm = math.sqrt(sum(v * v for v in right.values())) or 1.0
        dot = sum(weight * right[index] for index, weight in left.items() if index in right)
        return float(dot / (query_norm * stored_norm))

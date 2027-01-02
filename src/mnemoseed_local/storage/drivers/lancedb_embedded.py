"""Embedded vector store over a local LanceDB directory (embedded default, prd-08 FR-8.3).

Implements the full VectorStore surface (prd-08 appendix B.1) on a lazy
pyarrow/LanceDB table named "chunks". The schema carries every appendix A.1
field: verbatim text, dense and structured sparse vectors, session/turn bounds,
and the cues/provenance/score structs. A chunk's mutable decay state and usage
counters are not on the row at all: they live in the score store, and a dataset
that predates that split keeps them as a frozen copy only until the migration
rebuilds it.

Search is the exact scan: a static admission pass over the vector table's own
columns, an exact cosine over the in-process vector face, a join of the current
scores, the dynamic decay bands and the reinforcement weights. Metadata filters
(profile_id, ingestion window, session, turn window, entities, consolidation
flag) are pushed into the LanceDB SQL WHERE clause; the decay bands are not, the
row no longer carries a current weight. Reads of a past committed version back a
snapshot_read. Writes merge with a chunk_id primary key (upsert), consolidations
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
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import numpy
import pyarrow as pa
from lancedb import connect
from lancedb.query import ColumnOrdering
from lancedb.table import LanceTable

import mnemoseed_local.config as config_module
from mnemoseed_local.config import RECALL_PATH_SPLIT, RECALL_PATHS
from mnemoseed_local.retrieve import textnorm
from mnemoseed_local.schema.stamp import (
    ChunkStamp,
    CognitiveTier,
    Cues,
    EmotionCue,
    Provenance,
    ProvenanceEvent,
    is_explicit_pin,
)
from mnemoseed_local.storage.dataset_identity import (
    DATASET_IDENTITY_UNKNOWN,
    identity_of,
    pairing_due,
    report_mismatch,
)
from mnemoseed_local.storage.maintenance import (
    DeletionScopes,
    MaintenanceMeasure,
    MaintenanceResult,
    MaintenanceState,
    MaintenanceStatus,
    blocked_reason,
    maintenance_path,
    read_maintenance_state,
    write_maintenance_state,
)
from mnemoseed_local.storage.ports import (
    Capability,
    ChunkFilter,
    DriverInfo,
    DynamicRank,
    Page,
    PageResult,
    SearchHit,
    SnapshotPinLost,
    SparseVector,
    StaticAdmission,
    StorageError,
    WeightUpdate,
)
from mnemoseed_local.storage.registry import VECTOR_DRIVERS, register
from mnemoseed_local.storage.score_coverage import gap_sentence
from mnemoseed_local.storage.score_store import (
    SCORE_FIELDS,
    SCORE_SEED_COMPLETE,
    ChunkScore,
    ChunkScores,
    ScoreSeedIncompleteError,
    ScoreStore,
    default_score,
)
from mnemoseed_local.storage.vector_face import (
    FaceRow,
    VectorFace,
    band_covers,
    current_fusion_weights,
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
    stamp_dataset,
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

#: Backoff between face-build retries: doubling from the base, capped. A store
#: that cannot build must not pay a full rebuild attempt on every single read.
_FACE_RETRY_BASE_S = 1.0
_FACE_RETRY_CAP_S = 60.0

#: Where the engine keeps one manifest per retained version and one file per
#: row deletion, both under the table's own directory.
_VERSIONS_DIR = "_versions"
_DELETIONS_DIR = "_deletions"

#: A row address carries its fragment in the high half and its offset in the low
#: half, so a live row id identifies the fragment that serves it.
_ROWID_FRAGMENT_SHIFT = 32


def _dataset_dir(table: LanceTable, uri: str | os.PathLike[str] | None = None) -> str:
    """The table's own directory: version records and deletion files live in it.

    The engine exposes it directly. The fallback is the layout ``connect(uri)``
    produces — one directory named after the table — so a caller that hands in
    the store's URI instead of the dataset's still resolves the same place.
    """
    path = getattr(table, "_dataset_path", None)
    if isinstance(path, str) and path:
        return path
    name = str(getattr(table, "name", None) or _DEFAULT_TABLE)
    return os.path.join("" if uri is None else str(uri), f"{name}.lance")


def _deletion_files(dataset_dir: str | os.PathLike[str]) -> list[tuple[int, str]] | None:
    """On-disk deletion files with the fragment each was written against.

    ``None`` when the directory cannot be listed: no files and an unreadable
    directory are different answers, and only one of them is a count.
    """
    directory = os.path.join(str(dataset_dir), _DELETIONS_DIR)
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    except OSError:
        logger.debug("the deletion directory at %s cannot be listed", directory, exc_info=True)
        return None
    found: list[tuple[int, str]] = []
    for name in names:
        fragment, _, _ = name.partition("-")
        if not name.endswith(".arrow") or not fragment.isdigit():
            continue
        found.append((int(fragment), os.path.join(directory, name)))
    return found


def _live_fragment_ids(table: LanceTable) -> set[int] | None:
    """The fragments the current version serves rows from."""
    try:
        total = int(table.count_rows())
        rows = table.search().select(["_rowid"]).limit(max(total, 1)).to_list()
        return {int(row["_rowid"]) >> _ROWID_FRAGMENT_SHIFT for row in rows}
    except Exception:
        # An unreadable row address leaves the tombstone count unknown
        # instead of reporting deletion files that cannot be placed.
        logger.debug("the dataset %s could not read its live row addresses", table.name, exc_info=True)
        return None


def deletion_row_scopes(table: LanceTable, uri: str | os.PathLike[str] | None = None) -> DeletionScopes:
    """Rows in the dataset's deletion files, by the scope each figure counts.

    A deletion file is written against one fragment. A compaction rewrites its
    fragments and leaves their files on disk until a prune removes the versions
    that owned them, so the files alone are not the answer to "what does the
    served dataset carry": only the ones whose fragment still serves a row
    describe it. One pass reads both scopes, because the walk opens every file
    either way.
    """
    files = _deletion_files(_dataset_dir(table, uri))
    if files is None:
        return DeletionScopes(None, None)
    if not files:
        return DeletionScopes(0, 0)
    live = _live_fragment_ids(table)
    served = 0
    all_files = 0
    for fragment_id, path in files:
        try:
            rows = int(pa.ipc.open_file(path).read_all().num_rows)
        except OSError, pa.ArrowException:
            logger.debug("a deletion file at %s could not be read", path, exc_info=True)
            return DeletionScopes(None, None)
        all_files += rows
        if live is not None and fragment_id in live:
            served += rows
    return DeletionScopes(served if live is not None else None, all_files)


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


def _weighted_similarity(
    dense_sim: float, sparse_sim: float | None, dense_weight: float, sparse_weight: float
) -> float:
    """Weighted dense/sparse fusion with the dense floor gate.

    For non-negative weights: ``fused = dense_weight*dense + sparse_weight*sparse``;
    when ``sparse > 0`` and ``dense_weight > 0`` the dense floor gate returns
    ``max(floor, fused)`` with ``floor = dense`` for ``dense_weight >= 0.5`` and
    ``dense * (dense_weight / 0.5)`` below that; ``sparse <= 0`` returns
    ``fused``. ``sparse is None`` or a zero sparse weight returns the dense-only
    value (or 0.0 with a zero dense weight), keeping the answer byte-identical to
    a disabled sparse term. The default (0.5, 0.5) is ``_fused_similarity``. A
    zero dense weight removes the dense contribution and its floor gate while
    the dense candidate window is still built and the sparse term keeps its own
    bytes.
    """
    if sparse_sim is None or sparse_weight == 0.0:
        return dense_sim if dense_weight > 0.0 else 0.0
    fused = dense_weight * dense_sim + sparse_weight * sparse_sim
    if sparse_sim > 0.0 and dense_weight > 0.0:
        floor = (
            dense_sim
            if dense_weight >= _DENSE_FUSION_WEIGHT
            else dense_sim * (dense_weight / _DENSE_FUSION_WEIGHT)
        )
        return max(floor, fused)
    return fused


_NEAR_DUP_PREFILTER_K = 50
_NEAR_DUP_WIDEN_MARGIN = 0.05
_NEAR_DUP_WIDEN_FACTOR = 4
_NEAR_DUP_WIDEN_STEP = 50

_widening_count = 0


def near_duplicate_widenings() -> int:
    """Total near-duplicate prefilter widenings since import; approximate
    under concurrent probes (unlocked counter, diagnostics only)."""
    return _widening_count


#: Bounds of the content-dedup lookahead: the candidate window times this
#: factor, with a floor, so a duplicate-heavy head cannot scan the whole set.
_DEDUP_LOOKAHEAD_FACTOR = 4
_DEDUP_LOOKAHEAD_FLOOR = 256
_SPARSE_DEDUP_LOOKAHEAD_FACTOR = 2
_SPARSE_DEDUP_LOOKAHEAD_FLOOR = 192

#: Row-address map memory bound: measured ~149 bytes per chunk_id entry
#: (dict slot, key string, int), so 32 MiB holds about 225k rows. Larger
#: tables and missing ids use the filtered row-address lookup instead.
_ROW_ID_CACHE_BYTES = 32 * 1024 * 1024
_ROW_ID_MAP_BYTES_PER_ROW = 149
_ROW_ID_CACHE_LIMIT = _ROW_ID_CACHE_BYTES // _ROW_ID_MAP_BYTES_PER_ROW

_dedup_collapsed_count = 0
_dedup_lookahead_exhausted_count = 0
_dedup_failure_count = 0
_dedup_shortfall_count = 0
_dedup_exhausted_warned = False
_dedup_shortfall_warned = False
_sparse_union_failure_count = 0
_sparse_union_added_count = 0

#: Sparse arm page size and the union switch. The switch is a measurement seam
#: only (it prices the same-tree short-circuit baseline); it is not product
#: configuration and the product read path always runs with the union enabled.
_SPARSE_FACE_PAGE = 2048
_SPARSE_UNION_ENABLED = True

_TEXT_MISSING = object()


@dataclass(frozen=True)
class _UniqueWalk:
    """One bounded content-dedup walk: its entries and the hashes it kept."""

    unique: list[Any]
    hashes_by_id: dict[str, str]


def dedup_collapsed() -> int:
    """Total content-duplicate rows collapsed in the candidate window since
    import; approximate under concurrent reads (unlocked counter, diagnostics
    only)."""
    return _dedup_collapsed_count


def dedup_lookahead_exhausted() -> int:
    """Total reads whose dedup lookahead reached its cap before filling the
    window; approximate under concurrent reads (unlocked counter, diagnostics
    only)."""
    return _dedup_lookahead_exhausted_count


def dedup_failures() -> int:
    """Total reads that fell back to the dense window because content dedup
    failed; approximate under concurrent reads (unlocked counter, diagnostics
    only)."""
    return _dedup_failure_count


def dedup_shortfalls() -> int:
    """Total text projections that returned fewer rows than requested; each
    missing row is kept as a unique candidate; approximate under concurrent
    reads (unlocked counter, diagnostics only)."""
    return _dedup_shortfall_count


def sparse_union_failures() -> int:
    """Total reads whose sparse lexical union failed and fell open to the
    dense-window answer; approximate under concurrent reads (unlocked counter,
    diagnostics only)."""
    return _sparse_union_failure_count


def sparse_union_added() -> int:
    """Total sparse-arm candidates added beyond the dense window in successful
    unions; approximate under concurrent reads (unlocked counter, diagnostics
    only)."""
    return _sparse_union_added_count


def _escape(value: object) -> str:
    """SQL string/number literal for the LanceDB WHERE clause."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def _engine_stats(table: LanceTable) -> dict[str, Any]:
    """The engine's table statistics as the mapping this release returns.

    The call is annotated as a dataclass and returns a plain dict at run time,
    so every read of it goes through a mapping instead of an attribute that only
    fails on the machine that took the other branch.
    """
    try:
        stats: Any = table.stats()
    except Exception:
        logger.debug("the engine reported no table statistics", exc_info=True)
        return {}
    return stats if isinstance(stats, dict) else {}


def _engine_count(stats: object, *path: str) -> int | None:
    """One integer out of the engine's statistics; ``None`` when it is absent."""
    value: Any = stats
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


#: The engine's own label for a rewrite another writer preempted: it is safe to
#: retry against the version that won, and nothing else is.
_COMMIT_CONFLICT = "Retryable commit conflict"


def _is_commit_conflict(exc: BaseException) -> bool:
    """True for a preempted commit the engine says can be retried."""
    return isinstance(exc, RuntimeError) and _COMMIT_CONFLICT in str(exc)


def dataset_uri(uri: str | os.PathLike[str] | None = None) -> str:
    """The dataset directory an instance resolves to, without opening the store.

    Building the store creates a table when none exists, so a surface that only
    wants to know whether a dataset is there asks this instead. The default is
    read here, not at import, for the same reason the store reads it that way.
    """
    if uri is None:
        return str(config_module.CONFIG_DIR / "chunks.lance")
    return str(os.path.expanduser(str(uri)))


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
        self._uri = dataset_uri(uri)
        self._db = connect(self._uri)
        # One store-level lock serializes every mutation. LanceDB serializes
        # writers internally but concurrent commits still collide on the
        # latest_version_hint.json file (Windows: os error 5) and drain lance's
        # single background loop; a single write lock turns that collision storm
        # into an ordered queue. Reads are snapshot-based and safe lock-free.
        self._write_lock = threading.Lock()
        self._clock = clock if clock is not None else time.monotonic
        # The exact-scan face and the score link are wired by the factory, never
        # by the driver's own params. A stack without the score link cannot rank
        # at all; the row-removal paths simply have no score rows to drop.
        self._scores: ChunkScores | None = None
        self._face: VectorFace | None = None
        self._face_version = 0
        self._face_checked_at = 0.0
        # The face the last search on this store served, held weakly, and the
        # clock it returned at, published as one record.
        self._served: tuple[weakref.ref[VectorFace], float] | None = None
        self._face_rebuilds = 0
        self._face_build_failures = 0
        self._face_retry_at = 0.0
        self._face_retry_delay_s = _FACE_RETRY_BASE_S
        self._band_failures = 0
        # What the last full build cost and left behind. A report reads these
        # instead of measuring, so it never pays for a build of its own.
        self._band_build_us_per_row: float | None = None
        self._band_built_at: float | None = None
        self._band_commit_mib: float | None = None
        self._dataset_identity = DATASET_IDENTITY_UNKNOWN
        self._row_ids_cache: tuple[int, str | None, dict[str, int]] | None = None
        created = self._ensure_table()
        self._vector_schema_version = self._reconcile_vector_schema(created=created)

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

    def _reconcile_vector_schema(self, *, created: bool) -> int:
        """Compare the dataset's recorded shape with the columns it has.

        A dataset this call created is the rebuilt shape by construction, and
        that is where its record comes from. Otherwise neither direction of
        disagreement is survivable: a rebuilt table without its record cannot be
        told from one whose rebuild stopped halfway, and a record promising a
        rebuilt table while the columns survive is that same half state. Both
        refuse by name rather than serving or writing a mismatched dataset.
        """
        if created:
            stamp_dataset(self._uri)
            return VECTOR_SCHEMA_SCORE_SPLIT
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
        store, record the counter there, or restore the snapshot.
        """
        if self._vector_schema_version >= VECTOR_SCHEMA_SCORE_SPLIT:
            raise StorageVersionError(
                f"{what} is on the score store: this dataset was rebuilt without its score"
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

    # ---------------------------------------------------------- maintenance

    def maintenance_state(self) -> MaintenanceState:
        """The cached compaction snapshot; reading it never measures the dataset.

        The measurement walks the dataset's metadata and costs hundreds of
        milliseconds on a fragmented home, so no request path may compute it:
        the maintenance call writes the snapshot and this serves it.
        """
        return read_maintenance_state(self._uri) or MaintenanceState()

    def measure_maintenance(self, *, shape_only: bool = False) -> MaintenanceMeasure:
        """The dataset's physical shape, from the engine's own metadata.

        ``shape_only`` reads what the automatic gate decides on — fragments,
        retained versions, live bytes — and skips the tombstone walk, which
        opens every deletion file and costs a scan per file. The count is an
        observation, not a trigger, so the loop does not pay for it.

        A field the engine cannot report stays unknown: the snapshot is an
        observation, so a number nobody read is worse than no number.
        """
        stats = _engine_stats(self._table)
        scopes = DeletionScopes(None, None) if shape_only else self._deletion_row_scopes()
        return MaintenanceMeasure(
            live_fragments=_engine_count(stats, "fragment_stats", "num_fragments"),
            retained_versions=self._retained_versions(),
            live_bytes=_engine_count(stats, "total_bytes"),
            live_deleted_rows=scopes.served,
            deleted_rows_all_files=scopes.all_files,
        )

    def note_maintenance(
        self, measure: MaintenanceMeasure, *, outcome: MaintenanceStatus | None = None
    ) -> MaintenanceState:
        """Record one measurement (and the decision it led to) in one write.

        The write is best-effort: a tick's answer is the measurement, and every
        health poll opens the same file it replaces.
        """
        state = self._merge_maintenance(measure=measure, outcome=outcome)
        self._cache_maintenance(state)
        return state

    def refresh_maintenance_state(self, *, best_effort: bool = False) -> MaintenanceState:
        """Measure the dataset's shape now and cache it; nothing is rewritten.

        It records no outcome: reading the dataset is not a maintenance attempt,
        so the reason the last one left behind stays as it was. ``best_effort``
        keeps a held snapshot from failing a caller whose answer does not depend
        on it.
        """
        return self._record_maintenance(measure=self.measure_maintenance(), best_effort=best_effort)

    def maintain(self, prune: bool = False, *, lock_timeout_s: float | None = None) -> MaintenanceResult:
        """Compact the dataset in place, keeping or reclaiming its history.

        ``prune=False`` is non-destructive by construction: the engine rewrites
        small fragments into fewer and its default retention removes no version,
        so a reader pinned to an older one still opens it. ``prune=True`` is the
        same rewrite with the engine's retention cleanup: every version but the
        latest is reclaimed, while the latest version and every live row stay —
        a reader pinned to a reclaimed one re-pins or reports the loss. The whole
        call runs under the write lock and adopts its own commit before releasing
        it — otherwise the next read finds a version the face was not built from
        and rebuilds the face the compaction just preserved.

        ``lock_timeout_s`` is ``None`` for a blocking acquire (the attended
        path, which owns the store while it runs) and a bound for a caller that
        must never wait on a busy store. ``None`` means no bound at all: a
        caller that runs on a serving process has to pass ``0``, because waiting
        on the write lock there stalls the writer it is waiting for.
        """
        started = time.perf_counter()
        if not self._write_lock.acquire(timeout=-1 if lock_timeout_s is None else lock_timeout_s):
            state = self._merge_maintenance(outcome=MaintenanceStatus.BUSY)
            return MaintenanceResult(MaintenanceStatus.BUSY, state, cached=self._cache_maintenance(state))
        try:
            before = self.measure_maintenance()
            try:
                adopted = self._compact(prune=prune)
            except NotImplementedError:
                logger.warning("the engine at %s offers no compaction", self._uri)
                state = self._merge_maintenance(measure=before, outcome=MaintenanceStatus.UNSUPPORTED)
                return MaintenanceResult(
                    MaintenanceStatus.UNSUPPORTED,
                    state,
                    before,
                    cached=self._cache_maintenance(state),
                )
            self._table.checkout_latest()
            if adopted:
                # The version this compaction started from was written by
                # another process, so the face no longer describes the store:
                # the next read re-checks it instead of trusting the throttle.
                self._face_checked_at = 0.0
            else:
                self._note_face_version()
            after = self.measure_maintenance()
        finally:
            self._write_lock.release()
        state = self._merge_maintenance(
            measure=after,
            compact=(before.live_fragments, after.live_fragments, time.perf_counter() - started),
            prune=(before.retained_versions, after.retained_versions) if prune else None,
            outcome=MaintenanceStatus.DONE,
        )
        return MaintenanceResult(
            MaintenanceStatus.DONE, state, before, after, cached=self._cache_maintenance(state)
        )

    def _compact(self, *, prune: bool = False) -> bool:
        """Rewrite the fragments; ``True`` when a foreign commit had to be adopted.

        A writer in another process can commit between this store opening the
        dataset and the rewrite committing; the engine names that preemption a
        retryable conflict. Retrying against the version that won keeps the one
        call that compacts from failing, and the caller is told about the
        adoption because the face it holds no longer describes the store.

        ``prune`` adds the engine's retention cleanup to the same rewrite: the
        latest version is never removed. Unverified files are left alone, because
        deleting one another process is still writing corrupts the dataset.
        """
        try:
            self._rewrite(prune)
        except RuntimeError as exc:
            if not _is_commit_conflict(exc):
                raise
            logger.warning("compaction preempted by another writer; adopting that version and retrying")
            self._table.checkout_latest()
            self._rewrite(prune)
            return True
        return False

    def _rewrite(self, prune: bool) -> None:
        if prune:
            self._table.optimize(cleanup_older_than=timedelta(0), delete_unverified=False)
        else:
            self._table.optimize()

    def _retained_versions(self) -> int | None:
        """How many version records the dataset still keeps.

        The engine offers no count, and asking it to list the versions costs
        hundreds of milliseconds even on a short history; one directory listing
        answers it in well under one.
        """
        try:
            names = os.listdir(os.path.join(self._table_dir(), _VERSIONS_DIR))
        except OSError:
            return None
        return sum(1 for name in names if name.endswith(".manifest"))

    def _deletion_row_scopes(self) -> DeletionScopes:
        """This dataset's deletion files under both published scopes."""
        return deletion_row_scopes(self._table, self._uri)

    def _table_dir(self) -> str:
        """The table's own directory: version records and deletion files live in it."""
        return _dataset_dir(self._table, self._uri)

    def _record_maintenance(
        self,
        *,
        measure: MaintenanceMeasure | None = None,
        compact: tuple[int | None, int | None, float] | None = None,
        outcome: MaintenanceStatus | None = None,
        best_effort: bool = False,
    ) -> MaintenanceState:
        """Merge what this call observed into the cache and persist it.

        A caller that cannot lose its result keeps the failure: the snapshot is
        the record it asked for. ``best_effort`` is for one whose answer does not
        depend on the write — a held file then costs a log line, not the call.
        """
        state = self._merge_maintenance(measure=measure, compact=compact, outcome=outcome)
        if best_effort:
            self._cache_maintenance(state)
            return state
        return write_maintenance_state(self._uri, state)

    def _cache_maintenance(self, state: MaintenanceState) -> bool:
        """Persist a snapshot best-effort; ``False`` when it could not be written.

        The compaction is already done by the time this runs, and the snapshot
        is a diagnostic: a reader holding the file must not turn a finished
        rewrite into an error the operator reads as "nothing happened". The
        previous snapshot stays in place, so no surface is served a half record.
        """
        try:
            write_maintenance_state(self._uri, state)
        except OSError as exc:
            logger.warning(
                "the maintenance snapshot %s was not written: %s", maintenance_path(self._uri), exc
            )
            return False
        return True

    def _merge_maintenance(
        self,
        *,
        measure: MaintenanceMeasure | None = None,
        compact: tuple[int | None, int | None, float] | None = None,
        prune: tuple[int | None, int | None] | None = None,
        outcome: MaintenanceStatus | None = None,
    ) -> MaintenanceState:
        """Fold this call's observations into the cached snapshot.

        An observation this call could not make keeps the one already cached:
        the snapshot is the only copy of those numbers, so replacing a real
        measurement with "unknown" would lose it. An outcome this call has none
        of leaves the recorded reason for the last one in place.
        """
        cached = read_maintenance_state(self._uri) or MaintenanceState()
        updated: dict[str, Any] = {"updated_at": time.time()}
        if outcome is not None:
            updated["blocked_reason"] = blocked_reason(outcome)
        if measure is not None:
            observed = measure.observed()
            updated.update(observed)
            if "live_deleted_rows" in observed:
                updated["tombstones_at"] = updated["updated_at"]
        if compact is not None:
            fragments_before, fragments_after, elapsed = compact
            updated.update(
                last_compact_at=updated["updated_at"],
                last_compact_s=round(elapsed, 3),
                fragments_before=fragments_before,
                fragments_after=fragments_after,
            )
        if prune is not None:
            versions_before, versions_after = prune
            updated.update(
                pruned_at=updated["updated_at"],
                versions_before=versions_before,
                versions_after=versions_after,
                reclaimed_versions=(
                    versions_before - versions_after
                    if versions_before is not None and versions_after is not None
                    else None
                ),
            )
        return replace(cached, **updated)

    # ------------------------------------------------------------- reads

    def get_chunk(self, chunk_id: str) -> ChunkStamp | None:
        rows = self._table.search().where(f"chunk_id = {_escape(chunk_id)}").limit(1).to_list()
        return self._stamps(rows)[0] if rows else None

    def find_exact_text(self, profile_id: str, text: str) -> ChunkStamp | None:
        """Exact raw text within one profile; historical duplicates pick the
        lowest ``chunk_id``. Unindexed scan; stamp read via ``_stamps``."""
        where = f"profile_id = {_escape(profile_id)} AND text = {_escape(text)}"
        rows = (
            self._table.search()
            .where(where)
            .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
            .limit(1)
            .to_list()
        )
        return self._stamps(rows)[0] if rows else None

    def search(
        self,
        dense: Sequence[float],
        sparse: SparseVector | None,
        filter: ChunkFilter,
        top_k: int,
    ) -> list[SearchHit]:
        """Ranked search over the requested window, by the exact scan."""
        hits = self._split_search(dense, sparse, filter, top_k)
        self._note_served_face()
        return hits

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
        stamps = dict(zip((str(row["chunk_id"]) for row in rows), self._stamps(rows), strict=True))
        return [(stamps[chunk_id], similarity) for similarity, chunk_id in matches]

    def snapshot_read(self, filter: ChunkFilter) -> list[ChunkStamp]:
        """The rows of one committed version, re-pinned once if a prune took it.

        The version is taken here, so a maintenance prune can remove it between
        the pin and the open. One re-pin is the recovery: the reader then reads
        the version the store serves now. When that fails too the loss is
        reported as :class:`SnapshotPinLost` — never as an empty page.
        """
        version = self._table.version
        try:
            return self._version_rows(version, filter)
        except OSError, ValueError:
            pass
        try:
            return self._version_rows(self._table.version, filter)
        except (OSError, ValueError) as exc:
            raise SnapshotPinLost(
                f"the version this read was pinned at ({version}) is gone and the re-pin"
                f" could not be opened: {exc}"
            ) from exc

    def _version_rows(self, version: int, filter: ChunkFilter) -> list[ChunkStamp]:
        """Every row the committed version at `version` serves for one filter."""
        snapshot = self._db.open_table(self.table_name, version=version)
        where = self._filter_sql(filter)
        total = snapshot.count_rows(filter=where)
        rows: list[dict[str, Any]] = []
        step = 500
        for offset in range(0, total, step):
            batch = snapshot.search().where(where).limit(min(step, total - offset)).offset(offset).to_list()
            rows.extend(batch)
        return self._stamps(rows)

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
        total = self._count_where(where)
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
            items=self._stamps(rows),
            total=total,
            offset=page.offset,
            limit=page.limit,
        )

    def count_chunks(self, filter: ChunkFilter) -> int:
        """Filtered total, answered from the face snapshot recall served.

        The default profile filter counts the face's live slots when the face is
        serving and covers the admission; every other filter, a degraded face and
        any failed check along the face path fall back to the table's exact SQL
        count. A standalone count sees a foreign writer's rows after at most the
        one-second store check; a count that follows a search answers from the
        snapshot that search served, so a foreign writer's rows reach it no later
        than the face's last store check plus two such intervals and that
        search's own duration. The score-split guard applies to both paths.
        """
        total = self._face_profile_count(filter)
        if total is None:
            total = self._count_where(self._filter_sql(filter))
        if total and self._vector_schema_version >= VECTOR_SCHEMA_SCORE_SPLIT:
            self._require_scores_attached()
        return total

    def _face_profile_count(self, filter: ChunkFilter) -> int | None:
        """The face's count for the default profile filter, or ``None`` for SQL.

        ``None`` covers every filter with another field set and the empty profile
        id, and every state where the face cannot prove it is current: degraded,
        with the band having failed, a failed store check, or a serving handle
        ahead of the face.
        """
        if filter != ChunkFilter(profile_id=filter.profile_id) or filter.profile_id == "":
            return None
        if self._face is None or self._band_failures != 0:
            return None
        try:
            face = self._face
            record = self._served
            if record is None:
                face = self._current_face()
            else:
                served_face, served_at = record
                if not (served_face() is face and self._clock() - served_at < rebuild_interval_s()):
                    face = self._current_face()
            if int(self._face_version) != int(self._table.version):
                return None
            return face.count_profile(filter.profile_id)
        except Exception:
            return None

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
        """The read path this store serves: the exact scan, and nothing else."""
        return RECALL_PATH_SPLIT

    @property
    def score_coverage(self) -> dict[str, int]:
        """Vector rows against score rows: the weights the ranking cannot weigh.

        A rebuilt row carries no weight of its own, so a score row the store no
        longer holds is a weight nobody recorded. Nothing in the product removes
        one without its vector row, so a gap here means ``scores.db`` was
        replaced or edited out of band.
        """
        rows = int(self._table.count_rows())
        scores = self._scores
        score_rows = int(scores.count()) if scores is not None else 0
        return {"rows": rows, "score_rows": score_rows, "missing": max(0, rows - score_rows)}

    @property
    def face(self) -> VectorFace | None:
        """The exact-scan face, or ``None`` when it is not serving."""
        return self._face

    @property
    def dataset_identity(self) -> str:
        """How the score store and this dataset compare: match, replaced, unknown.

        Resolved at startup and cached: it is a boot-time judgement about which
        data the weights belong to, not a per-read measurement.
        """
        return self._dataset_identity

    @property
    def band_build_us_per_row(self) -> float | None:
        """Microseconds one row cost the last full build; ``None`` without rows."""
        return self._band_build_us_per_row

    @property
    def band_built_at(self) -> float | None:
        """When the last full build completed (wall clock); ``None`` before one."""
        return self._band_built_at

    @property
    def band_commit_mib(self) -> float | None:
        """Private commit right after the last full build; ``None`` when unreadable."""
        return self._band_commit_mib

    def attach_scores(self, scores: ChunkScores) -> None:
        """Wire the score store: row removal co-deletes, the ranking reads it."""
        self._scores = scores

    def select_recall_path(self, path: str) -> None:
        """Select the read path — the exact scan — and build its face.

        The direct scan that ranked inside one vector query is gone: it read a
        weight the row no longer carries, so the only path left is admission on
        the vector table plus ranking in process against the score store. Asking
        for anything else refuses rather than serving a different rank order
        under the same name.

        A dataset that still carries its score columns refuses until its copy is
        finished (see ``_require_complete_scores``). A face that cannot be built
        refuses too: it is the only scorer this path has.
        """
        if path not in RECALL_PATHS:
            raise ValueError(f"unknown recall path {path!r}")
        if path != RECALL_PATH_SPLIT:
            raise StorageVersionError(
                f"recall path {path!r} is gone: recall ranks against the score store, so"
                ' [recall] path = "split"; a dataset that still carries its score columns is'
                " rebuilt by 'mnemoseed-local migrate'"
            )
        self._require_complete_scores()
        # The coverage line goes first: a face build that raises refuses the boot,
        # and the record of which rows lost their weights must outlive it. The
        # identity line follows for the same reason.
        self._report_score_coverage()
        self._pair_dataset_identity()
        self._face = self._rebuild_face("startup")

    def _pair_dataset_identity(self) -> None:
        """Compare the score store's identity with the dataset's, and pair once.

        A store older than the identity record holds no id; with every vector
        row covered, the two can only be the same data, so the dataset's own id
        is adopted and stamped with when that happened. The other direction is
        never written: a store holding a different id was replaced or edited,
        and rewriting it would make the next start report a pairing nobody
        established.

        Nothing here refuses the boot. A dataset without a record, an unreadable
        record and a mismatched store are all states the service keeps serving;
        the mismatch is named in the log once per process.
        """
        scores = self._scores if isinstance(self._scores, ScoreStore) else None
        marker_id = self._marker_dataset_id()
        score_id = scores.dataset_id() if scores is not None else None
        if scores is not None and marker_id is not None and score_id is None:
            if pairing_due(score_id, marker_id, missing=self.score_coverage["missing"]):
                if self._record_pairing(scores, marker_id):
                    score_id = marker_id
        self._dataset_identity = identity_of(score_id, marker_id)
        report_mismatch(self._uri, self._dataset_identity)

    def _record_pairing(self, scores: ScoreStore, dataset_id: str) -> bool:
        """Record the adopted id, and report whether the store took it.

        A store that cannot write this row is still a store that serves, so the
        boot continues and the home reports no pairing: the pairing is retried
        on the next start, and ``status`` keeps naming the state until then.
        """
        try:
            scores.pair_dataset(dataset_id)
        except Exception:
            logger.warning("scores.db could not record its dataset id", exc_info=True)
            return False
        logger.info(
            "scores.db paired with its dataset: every one of %d vector rows has a score row",
            self.score_coverage["rows"],
        )
        return True

    def _marker_dataset_id(self) -> str | None:
        """The id the dataset's own record carries; ``None`` when it has none.

        A record that exists but cannot be read is not an identity either, and it
        must not take the boot down with it: the pairing is an observation here.
        It is named once with its traceback, because a record edited out of band
        is otherwise indistinguishable from a dataset that never had one.
        """
        try:
            marker = read_marker(self._uri)
        except Exception:
            logger.warning("the dataset's identity record could not be read", exc_info=True)
            return None
        return None if marker is None else marker.dataset_id

    def _report_score_coverage(self) -> None:
        """Name a gap between vector rows and score rows, once per boot.

        A rebuilt row has no weight to fall back on, so its score row is the only
        copy: the migration seeds and verifies before it drops the columns, which
        makes a gap a replaced or hand-edited store rather than a state any
        supported operation produces.

        It is reported, not refused: every row the store still holds serves at
        its recorded weight, the rest serve at the decay curve, and refusing
        would cost the operator the service *and* the in-process path that shows
        which rows are affected.
        """
        if self._vector_schema_version < VECTOR_SCHEMA_SCORE_SPLIT:
            return
        coverage = self.score_coverage
        if coverage["missing"] == 0:
            return
        logger.error("score coverage: %s", gap_sentence(coverage))

    def _require_complete_scores(self) -> None:
        """Refuse a dataset whose score copy has not finished.

        An empty vector table has nothing unscored, so the first boot of a fresh
        home passes. A dataset that still carries its score columns and whose
        copy is unfinished does not: ranking it would weigh the rows it copied
        and rank past the rest by a default that is not their state.

        A rebuilt dataset is never gated: the migration seeds and verifies
        before it drops the columns, a fresh one has nothing to copy, and a
        chunk with no score row resolves to its decay curve rather than to a
        claim about the copy.
        """
        scores = self._scores
        if scores is None:
            raise ScoreSeedIncompleteError("the exact scan needs a score store and none is attached")
        if self._vector_schema_version >= VECTOR_SCHEMA_SCORE_SPLIT:
            return
        rows = int(self._table.count_rows())
        if rows == 0:
            return
        state = scores.seed_state
        if state == SCORE_SEED_COMPLETE:
            return
        logger.error(
            "refusing the recall read path: score store seed is %r for %d vector rows",
            state,
            rows,
        )
        raise ScoreSeedIncompleteError(
            f"score store seed is {state!r} ({scores.count()} score rows) for {rows} vector rows;"
            " the read path would rank past rows it cannot weigh."
            " Recovery: run 'mnemoseed-local migrate' with the service off — it finishes the copy"
            " into scores.db, verifies it against the score columns, and rebuilds the dataset"
            " without them"
        )

    @property
    def face_state(self) -> str:
        """The exact-scan face's state: ``serving`` or ``degraded``.

        ``degraded`` means the face cannot be built, so reads refuse until a
        later attempt succeeds: the status surface reports that, because a
        read path that cannot rank is not serving.
        """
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

    def _rebuild_face(self, reason: str) -> VectorFace:
        """Build the face from the store, and refuse the read when it fails.

        The face is this path's only scorer, so a build that fails has nothing
        to serve: the refusal carries the failure and the next read retries
        after a backoff that doubles to a cap. The failure is logged once per
        run — a store that cannot build would otherwise log once a second.
        """
        started = time.perf_counter()
        before_mb = process_commit_mb()
        try:
            face = self._build_face()
        except Exception as exc:
            self._face_build_failures += 1
            self._face_retry_at = self._clock() + self._face_retry_delay_s
            self._face_retry_delay_s = min(_FACE_RETRY_CAP_S, self._face_retry_delay_s * 2.0)
            if self._face_build_failures == 1:
                logger.error("vector face build failed (%s)", reason, exc_info=True)
            else:
                logger.debug("vector face build failed again (%s)", reason, exc_info=True)
            raise StorageError(
                f"the exact scan has no vector face: the build failed ({exc}), and recall has no"
                f" other read path. The next read retries in {self.face_retry_in_s} s"
            ) from exc
        elapsed = time.perf_counter() - started
        after_mb = process_commit_mb()
        rows = len(face)
        self._face_rebuilds += 1
        self._face_build_failures = 0
        self._face_retry_at = 0.0
        self._face_retry_delay_s = _FACE_RETRY_BASE_S
        self._band_failures = 0
        self._face_version = int(self._table.version)
        # The one-shot cost of this build and what it left resident, kept for the
        # report that must not measure them again.
        self._band_built_at = time.time()
        self._band_build_us_per_row = round(elapsed * 1_000_000.0 / rows, 3) if rows else None
        self._band_commit_mib = after_mb
        logger.info(
            "vector face built (%s) in %.2f s: %d rows, %.1f MiB vectors, process commit %s -> %s MB",
            reason,
            elapsed,
            rows,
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
    ) -> list[SearchHit]:
        """The read path: admit, score, join, gate, dedup, union, fuse.

        The order is the contract (storage kernel v2 §3.3, v3 R2): the dynamic
        gate applies to the FULL admission set before any truncation, so a
        sub-floor row never consumes a candidate slot; content duplicates are
        then collapsed before truncation; the full-library sparse lexical window
        is unioned with the dense window before fusion.
        """
        scores = self._scores
        if scores is None:
            raise ScoreSeedIncompleteError(
                "the exact scan ranks on the score store and this store has none attached:"
                " a vector row does not carry the current weights"
            )
        face = self._current_face()
        admission = StaticAdmission.from_filter(filter)
        rank = DynamicRank.from_filter(filter)
        # 1. static admission: the band's own columns when it covers the filter.
        ids = self._admit_ids(face, admission)
        if not ids:
            return []
        dense_weight, sparse_weight = current_fusion_weights()
        if sparse is not None and sparse_weight <= 0.0:
            sparse = None
        dense_query = numpy.asarray(dense, dtype=numpy.float32)
        sparse_full_scores: numpy.ndarray | None = None
        sparse_snapshot_error: BaseException | None = None
        # 2. exact cosine over the admission set (the in-process face), bound
        #    to the same face snapshot as the sparse score vector when active.
        if sparse is not None and _SPARSE_UNION_ENABLED:
            try:
                scored, sparse_full_scores = face.rank_with_slots_and_sparse(ids, dense_query, sparse)
            except Exception as exc:
                sparse_snapshot_error = exc
                scored = face.rank_with_slots(ids, dense_query)
        else:
            scored = face.rank_with_slots(ids, dense_query)
        # 3. left join the current scores; a missing row resolves to its default.
        current: dict[str, ChunkScore] = dict(scores.get_many(ids))
        now = time.time()
        admitted: list[tuple[FaceRow, float, ChunkScore, int]] = []
        admitted_slots: list[int] = []
        # 4. the dynamic gate over the FULL admission set, before truncation.
        for row, slot, similarity in scored:
            state = current.get(row.chunk_id) or default_score(
                row.chunk_id,
                confidence=row.confidence,
                source=row.source,
                consolidated=row.consolidated,
                ingested_at=row.ingested_at,
                last_reinforced=row.ingested_at,
                now=now,
            )
            if rank.admits(state.decay_weight, explicit_pin=row.explicit_pin):
                admitted.append((row, similarity, state, slot))
                admitted_slots.append(slot)
        if not admitted:
            return []
        window = max(top_k * 4, top_k + 50)
        text_cache: dict[str, Any] = {}
        text_hash_cache: dict[str, str] = {}
        # 5. collapse content-identical copies, then truncate by DENSE similarity
        #    to the candidate window.
        dense_walk = self._dense_walk(
            admitted, window, count=True, text_cache=text_cache, text_hash_cache=text_hash_cache
        )
        dense_candidates = dense_walk.unique
        if not dense_candidates:
            return []
        if sparse is None:
            return self._dense_only_hits(dense_candidates, top_k, dense_weight)
        if not _SPARSE_UNION_ENABLED:
            return self._window_fusion_hits(dense_candidates, sparse, top_k, dense_weight, sparse_weight)
        if sparse_snapshot_error is not None or sparse_full_scores is None:
            return self._sparse_union_fallback(
                dense_candidates,
                sparse,
                top_k,
                dense_weight,
                sparse_weight,
                error=sparse_snapshot_error,
            )
        # 6. union the full-library sparse lexical window with the dense window
        #    before fusion; a sparse failure falls open to the window answer.
        try:
            sparse_walk, sparse_scores, replacements = self._sparse_union_candidates(
                admitted,
                admitted_slots,
                sparse_full_scores,
                window,
                dense_walk=dense_walk,
                text_cache=text_cache,
                text_hash_cache=text_hash_cache,
                dense_weight=dense_weight,
                sparse_weight=sparse_weight,
            )
            return self._union_hits(
                dense_candidates,
                dense_walk,
                sparse_walk,
                sparse_scores,
                replacements,
                sparse,
                top_k,
                dense_weight,
                sparse_weight,
            )
        except Exception as exc:
            return self._sparse_union_fallback(
                dense_candidates,
                sparse,
                top_k,
                dense_weight,
                sparse_weight,
                error=exc,
            )

    def _sparse_union_fallback(
        self,
        dense_candidates: list[Any],
        sparse: SparseVector,
        top_k: int,
        dense_weight: float,
        sparse_weight: float,
        *,
        error: BaseException | None = None,
    ) -> list[SearchHit]:
        global _sparse_union_failure_count
        _sparse_union_failure_count += 1
        logger.error(
            "sparse lexical union failed; falling back to the dense window with in-window sparse fusion",
            exc_info=(type(error), error, error.__traceback__) if error is not None else True,
        )
        return self._window_fusion_hits(dense_candidates, sparse, top_k, dense_weight, sparse_weight)

    def _dense_only_hits(
        self,
        dense_candidates: list[Any],
        top_k: int,
        dense_weight: float,
    ) -> list[SearchHit]:
        ordered = sorted(
            dense_candidates,
            key=lambda entry: (-_weighted_similarity(entry[1], None, dense_weight, 0.0), entry[0].chunk_id),
        )
        selection = ordered[:top_k]
        rows = self._rows_by_ids([entry[0].chunk_id for entry in selection])
        hits: list[SearchHit] = []
        for row, similarity, state, _slot in selection:
            stored = rows.get(row.chunk_id)
            if stored is None:
                continue
            hits.append(
                SearchHit(
                    chunk=self._to_stamp(stored, score=state),
                    similarity=float(_weighted_similarity(similarity, None, dense_weight, 0.0)),
                )
            )
        hits.sort(key=_rank_key)
        return hits[:top_k]

    def _window_fusion_hits(
        self,
        dense_candidates: list[Any],
        sparse: SparseVector,
        top_k: int,
        dense_weight: float,
        sparse_weight: float,
    ) -> list[SearchHit]:
        rows = self._rows_by_ids([entry[0].chunk_id for entry in dense_candidates])
        hits: list[SearchHit] = []
        for row, similarity, state, _slot in dense_candidates:
            stored = rows.get(row.chunk_id)
            if stored is None:
                continue
            sparse_sim = self._sparse_similarity(sparse, stored)
            hits.append(
                SearchHit(
                    chunk=self._to_stamp(stored, score=state),
                    similarity=float(
                        _weighted_similarity(similarity, sparse_sim, dense_weight, sparse_weight)
                    ),
                )
            )
        hits.sort(key=_rank_key)
        return hits[:top_k]

    def _sparse_union_candidates(
        self,
        admitted: list[tuple[FaceRow, float, ChunkScore, int]],
        admitted_slots: list[int],
        full_scores: numpy.ndarray,
        window: int,
        *,
        dense_walk: _UniqueWalk,
        text_cache: dict[str, Any],
        text_hash_cache: dict[str, str],
        dense_weight: float,
        sparse_weight: float,
        count: bool = True,
    ) -> tuple[_UniqueWalk, dict[str, float], dict[str, tuple[FaceRow, float, ChunkScore, float]]]:
        slot_array = numpy.asarray(admitted_slots, dtype=numpy.int64)
        scores_array = full_scores[slot_array] if slot_array.size else numpy.zeros(0, dtype=numpy.float64)
        dense_by_id = {entry[0].chunk_id: entry for entry in dense_walk.unique}
        scores: dict[str, float] = {}
        for entry in dense_walk.unique:
            chunk_id = entry[0].chunk_id
            scores[chunk_id] = float(full_scores[entry[3]])
        positive = numpy.flatnonzero(scores_array > 0.0)
        if positive.size == 0:
            return _UniqueWalk([], {}), scores, {}
        cap = max(window * _SPARSE_DEDUP_LOOKAHEAD_FACTOR, _SPARSE_DEDUP_LOOKAHEAD_FLOOR)
        if positive.size > cap:
            values = scores_array[positive]
            threshold = numpy.partition(values, values.size - cap)[values.size - cap]
            chosen = positive[values >= threshold]
        else:
            chosen = positive
        ordered: list[tuple[FaceRow, float, ChunkScore, float]] = [
            (
                admitted[int(index)][0],
                admitted[int(index)][1],
                admitted[int(index)][2],
                float(scores_array[int(index)]),
            )
            for index in chosen.tolist()
        ]
        ordered.sort(key=lambda entry: (-entry[3], entry[0].chunk_id))
        if len(ordered) > cap:
            ordered = ordered[:cap]
        dense_by_hash: dict[str, tuple[FaceRow, float, ChunkScore, float]] = {}
        for chunk_id, content_hash in dense_walk.hashes_by_id.items():
            entry = dense_by_id.get(chunk_id)
            if entry is not None:
                dense_by_hash[content_hash] = (
                    entry[0],
                    entry[1],
                    entry[2],
                    float(scores.get(chunk_id, 0.0)),
                )
        replacements: dict[str, tuple[FaceRow, float, ChunkScore, float]] = {}

        def consider(entry: Any, content_hash: str) -> None:
            dense_entry = dense_by_hash.get(content_hash)
            if dense_entry is None:
                return
            current = replacements.get(content_hash, dense_entry)
            candidate_fused = _weighted_similarity(entry[1], entry[3], dense_weight, sparse_weight)
            current_fused = _weighted_similarity(current[1], current[3], dense_weight, sparse_weight)
            if candidate_fused > current_fused:
                replacements[content_hash] = entry

        walked = self._walk_unique(
            ordered,
            window,
            count=count,
            skip_hashes=set(dense_walk.hashes_by_id.values()),
            text_cache=text_cache,
            text_hash_cache=text_hash_cache,
            lookahead_cap=cap,
            batch_size=cap,
            total_ordered=int(positive.size),
            on_duplicate=consider,
        )
        return walked, scores, replacements

    def _union_hits(
        self,
        dense_candidates: list[Any],
        dense_walk: _UniqueWalk,
        sparse_walk: _UniqueWalk,
        sparse_scores: dict[str, float],
        replacements: dict[str, tuple[FaceRow, float, ChunkScore, float]],
        sparse: SparseVector,
        top_k: int,
        dense_weight: float,
        sparse_weight: float,
        count: bool = True,
    ) -> list[SearchHit]:
        global _sparse_union_added_count
        replacement_by_dense_id = {
            chunk_id: replacements[content_hash]
            for chunk_id, content_hash in dense_walk.hashes_by_id.items()
            if content_hash in replacements
        }
        union: list[tuple[FaceRow, float, ChunkScore, float]] = []
        seen_ids: set[str] = set()
        for row, similarity, state, _slot in dense_candidates:
            entry = replacement_by_dense_id.get(row.chunk_id)
            if entry is None:
                entry = (row, similarity, state, float(sparse_scores.get(row.chunk_id, 0.0)))
            union.append(entry)
            seen_ids.add(entry[0].chunk_id)
        added = 0
        for entry in sparse_walk.unique:
            chunk_id = entry[0].chunk_id
            if chunk_id in seen_ids:
                continue
            seen_ids.add(chunk_id)
            union.append(entry)
            added += 1
        if count:
            _sparse_union_added_count += added
        ordered = sorted(
            union,
            key=lambda entry: (
                -_weighted_similarity(entry[1], entry[3], dense_weight, sparse_weight),
                entry[0].chunk_id,
            ),
        )
        selection = ordered[:top_k]
        rows = self._rows_by_ids([entry[0].chunk_id for entry in selection])
        hits: list[SearchHit] = []
        for row, similarity, state, _approx in selection:
            stored = rows.get(row.chunk_id)
            if stored is None:
                continue
            sparse_sim = self._sparse_similarity(sparse, stored)
            hits.append(
                SearchHit(
                    chunk=self._to_stamp(stored, score=state),
                    similarity=float(
                        _weighted_similarity(similarity, sparse_sim, dense_weight, sparse_weight)
                    ),
                )
            )
        hits.sort(key=_rank_key)
        return hits[:top_k]

    def _dense_walk(
        self,
        admitted: list[Any],
        window: int,
        *,
        count: bool,
        text_cache: dict[str, Any] | None = None,
        text_hash_cache: dict[str, str] | None = None,
    ) -> _UniqueWalk:
        global _dedup_failure_count
        try:
            return self._walk_unique(
                admitted,
                window,
                count=count,
                text_cache=text_cache,
                text_hash_cache=text_hash_cache,
            )
        except Exception:
            if count:
                _dedup_failure_count += 1
                logger.error("content dedup failed; falling back to the dense window", exc_info=True)
            return _UniqueWalk(admitted[:window], {})

    def _text_batch(self, chunk_ids: list[str], text_cache: dict[str, Any] | None) -> dict[str, str | None]:
        if text_cache is None:
            return self._text_projection(chunk_ids)
        missing = [chunk_id for chunk_id in chunk_ids if chunk_id not in text_cache]
        if missing:
            fetched = self._text_projection(missing)
            for chunk_id in missing:
                text_cache[chunk_id] = fetched[chunk_id] if chunk_id in fetched else _TEXT_MISSING
        texts: dict[str, str | None] = {}
        for chunk_id in chunk_ids:
            value = text_cache.get(chunk_id, _TEXT_MISSING)
            if value is not _TEXT_MISSING:
                texts[chunk_id] = value
        return texts

    def _walk_unique(
        self,
        ordered: list[Any],
        window: int,
        *,
        count: bool,
        skip_hashes: set[str] | None = None,
        text_cache: dict[str, Any] | None = None,
        text_hash_cache: dict[str, str] | None = None,
        lookahead_cap: int | None = None,
        batch_size: int | None = None,
        total_ordered: int | None = None,
        on_duplicate: Callable[[Any, str], None] | None = None,
    ) -> _UniqueWalk:
        global _dedup_collapsed_count, _dedup_lookahead_exhausted_count
        global _dedup_exhausted_warned, _dedup_shortfall_count, _dedup_shortfall_warned
        if not ordered:
            return _UniqueWalk([], {})
        cap = (
            lookahead_cap
            if lookahead_cap is not None
            else max(window * _DEDUP_LOOKAHEAD_FACTOR, _DEDUP_LOOKAHEAD_FLOOR)
        )
        limit = min(cap, len(ordered))
        lookahead = ordered[:limit]
        batch_size = batch_size if batch_size is not None else max(window * 2, 1)
        unique: list[Any] = []
        seen: set[str] = set(skip_hashes) if skip_hashes else set()
        hashes_by_id: dict[str, str] = {}
        text_hashes: dict[str, str] = text_hash_cache if text_hash_cache is not None else {}
        collapsed = 0
        scanned = 0
        for start in range(0, limit, batch_size):
            if len(unique) >= window:
                break
            batch = lookahead[start : min(limit, start + batch_size)]
            batch_ids = [entry[0].chunk_id for entry in batch]
            texts = self._text_batch(batch_ids, text_cache)
            if count:
                missing = [chunk_id for chunk_id in batch_ids if chunk_id not in texts]
                if missing:
                    _dedup_shortfall_count += 1
                    if not _dedup_shortfall_warned:
                        _dedup_shortfall_warned = True
                        logger.warning(
                            "content dedup projection missed %d of %d rows; keeping them unique",
                            len(missing),
                            len(batch_ids),
                        )
                    else:
                        logger.debug(
                            "content dedup projection missed %d of %d rows; keeping them unique",
                            len(missing),
                            len(batch_ids),
                        )
            for entry in batch:
                row = entry[0]
                scanned += 1
                text = texts.get(row.chunk_id)
                if text is not None:
                    key = text_hashes.get(text)
                    if key is None:
                        key = textnorm.text_sha256(text)
                        text_hashes[text] = key
                    if key in seen:
                        collapsed += 1
                        if on_duplicate is not None:
                            on_duplicate(entry, key)
                        continue
                    seen.add(key)
                    hashes_by_id[row.chunk_id] = key
                unique.append(entry)
                if len(unique) >= window:
                    break
        if count:
            _dedup_collapsed_count += collapsed
            ordered_total = len(ordered) if total_ordered is None else total_ordered
            if ordered_total > cap and scanned >= cap and len(unique) < window:
                _dedup_lookahead_exhausted_count += 1
                if not _dedup_exhausted_warned:
                    _dedup_exhausted_warned = True
                    logger.warning(
                        "content dedup lookahead exhausted: %d rows scanned, %d of %d unique candidates",
                        scanned,
                        len(unique),
                        window,
                    )
        return _UniqueWalk(unique, hashes_by_id)

    def _dedup_candidates(
        self,
        admitted: list[Any],
        window: int,
        *,
        count: bool = True,
    ) -> list[Any]:
        """Step 5: keep one representative per normalized-text hash, then window.

        The admitted rows are already in dense rank order, so the first row of
        a content group is its best-ranked representative. The walk stops once
        `window` unique candidates are collected or the lookahead cap is
        reached; hitting the cap with the window unfilled is counted and
        logged. A projection or hashing failure returns the dense window, so
        dedup never fails a read. The text-to-hash map stays local to this
        walk; the only reused state is the row-address map for the current
        table version.
        """
        return self._dense_walk(admitted, window, count=count).unique

    def _row_ids(self) -> dict[str, int]:
        """Chunk-id to Lance row address for the current table version.

        The dataset id is read once per version when the map is built; any
        write or rewrite changes the version and drops the map, so a row
        address never outlives the table state it was read from. Oversized
        tables keep no map and use the filtered row-address lookup.
        """
        version = int(self._table.version)
        cached = self._row_ids_cache
        if cached is not None and cached[0] == version:
            return cached[2]
        rows = int(self._table.count_rows())
        if rows == 0 or rows > _ROW_ID_CACHE_LIMIT:
            return {}
        dataset_id = self._marker_dataset_id()
        entries = self._table.search().select(["chunk_id", "_rowid"]).limit(rows).to_list()
        mapping = {
            str(row["chunk_id"]): int(row["_rowid"])
            for row in entries
            if row.get("chunk_id") is not None and row.get("_rowid") is not None
        }
        self._row_ids_cache = (version, dataset_id, mapping)
        return mapping

    def _lookup_row_ids(self, chunk_ids: Sequence[str]) -> dict[str, int]:
        """Filtered chunk-id to row-address lookup for ids outside the map."""
        if not chunk_ids:
            return {}
        clause = ", ".join(_escape(chunk_id) for chunk_id in chunk_ids)
        rows = (
            self._table.search()
            .where(f"chunk_id IN ({clause})")
            .select(["chunk_id", "_rowid"])
            .limit(len(chunk_ids))
            .to_list()
        )
        return {
            str(row["chunk_id"]): int(row["_rowid"])
            for row in rows
            if row.get("chunk_id") is not None and row.get("_rowid") is not None
        }

    @staticmethod
    def _texts_from_rows(rows: Sequence[dict[str, Any]]) -> dict[str, str | None]:
        texts: dict[str, str | None] = {}
        for row in rows:
            chunk_id = row.get("chunk_id")
            if chunk_id is not None:
                text = row.get("text")
                texts[str(chunk_id)] = text if isinstance(text, str) else None
        return texts

    def _text_projection(self, chunk_ids: Sequence[str]) -> dict[str, str | None]:
        """Text-only projection for the dedup lookahead; no vectors are read."""
        if not chunk_ids:
            return {}
        ids = [str(chunk_id) for chunk_id in chunk_ids]
        addresses = self._row_ids()
        targets = {chunk_id: addresses.get(chunk_id) for chunk_id in ids}
        missing = [chunk_id for chunk_id in ids if targets[chunk_id] is None]
        if missing:
            for chunk_id, row_id in self._lookup_row_ids(missing).items():
                targets[chunk_id] = row_id
        ready = [chunk_id for chunk_id in ids if targets[chunk_id] is not None]
        if not ready:
            return {}
        take_addresses: list[int] = []
        for chunk_id in ready:
            target = targets[chunk_id]
            if target is not None:
                take_addresses.append(int(target))
        rows = self._table.take_row_ids(take_addresses).select(["chunk_id", "text"]).to_list()
        return self._texts_from_rows(rows)

    def _admit_ids(self, face: VectorFace, admission: StaticAdmission) -> list[str]:
        """Step 1: the ids the static admission selects, in chunk-id order.

        The band answers from its own columns whenever ``band_covers`` says it
        materializes every field the filter sets: same predicate, same order, no
        store walk. Otherwise — and whenever the band cannot answer — the
        projection scan does the same work against the store. The two are one
        algorithm at two speeds, never two answers.

        A band that fails to answer is the one failure this path hides: step 1
        has a slower branch with the same result, so the read takes it, logs
        once, and does not try the band again until the face is rebuilt.
        """
        if self._band_covers(admission):
            try:
                return [row.chunk_id for row in face.select(admission)]
            except Exception:
                self._band_failures += 1
                logger.error("the sorting band could not answer step 1; taking the scan", exc_info=True)
        return self._admitted_ids(admission)

    def _band_covers(self, admission: StaticAdmission) -> bool:
        """Whether step 1 may take the band's answer for this admission."""
        return self._band_failures == 0 and band_covers(admission)

    def _page_clause(self, where: str | None, cursor: str | None) -> str | None:
        """The page predicate: the filter, narrowed to the rows past the cursor."""
        if cursor is None:
            return where
        past = f"chunk_id > {_escape(cursor)}"
        return past if where is None else f"({where}) AND {past}"

    def _page_query(self, where: str | None, *, cursor: str | None, columns: Sequence[str]) -> Any:
        """One page of the id-ordered scan: the cursor it starts past, its rows, its bound."""
        query = self._table.search()
        clause = self._page_clause(where, cursor)
        if clause is not None:
            query = query.where(clause)
        return (
            query.select(list(columns))
            .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
            .limit(_SCAN_PAGE)
        )

    def _admitted_ids(self, admission: StaticAdmission) -> list[str]:
        """Step 1: an id-only projection scan under the static admission.

        Ordered by id, and each page starts past the last id it read, so a page
        reads only the rows no earlier page read: the walk is one pass. A page
        boundary can then neither skip nor repeat a row.
        """
        where = self._filter_sql(admission.to_filter())
        ids: list[str] = []
        cursor: str | None = None
        while True:
            page = self._page_query(where, cursor=cursor, columns=("chunk_id",)).to_list()
            ids.extend(str(row["chunk_id"]) for row in page)
            if len(page) < _SCAN_PAGE:
                return ids
            cursor = ids[-1]

    def _rows_by_ids(self, chunk_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Full rows for a known id set (the candidate window)."""
        if not chunk_ids:
            return {}
        clause = ", ".join(_escape(chunk_id) for chunk_id in chunk_ids)
        rows = self._table.search().where(f"chunk_id IN ({clause})").limit(len(chunk_ids)).to_list()
        return {str(row["chunk_id"]): row for row in rows}

    # ------------------------------------------------------------- the face

    def _build_face(self) -> VectorFace:
        """Read every row's vector and admission columns into a new band.

        The same one-pass walk as the admission scan: each page starts past the
        last id it read, so no row's vector is fetched twice.
        """
        face = VectorFace(dimensions=self.dimensions)
        entries: list[tuple[FaceRow, numpy.ndarray]] = []
        cursor: str | None = None
        while True:
            table = self._page_query(
                None,
                cursor=cursor,
                columns=(
                    "chunk_id",
                    "vector_dense",
                    "explicit_pin",
                    "provenance",
                    "ingested_at",
                    "consolidated",
                    "profile_id",
                ),
            ).to_arrow()
            page = table.num_rows
            if page == 0:
                break
            ids = table.column("chunk_id").to_pylist()
            pins = table.column("explicit_pin").to_pylist()
            provenance = table.column("provenance").to_pylist()
            ingested = table.column("ingested_at").to_pylist()
            consolidated = table.column("consolidated").to_pylist()
            profiles = table.column("profile_id").to_pylist()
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
                                "profile_id": profiles[position],
                            }
                        ),
                        vectors[position],
                    )
                )
            if page < _SCAN_PAGE:
                break
            cursor = str(ids[-1])
        face.load(entries)
        self._build_face_sparse(face)
        return face

    def _build_face_sparse(self, face: VectorFace) -> None:
        """Stream every row's sparse vector into the face CSR in slot order."""
        cursor: str | None = None
        while True:
            query = self._table.search()
            if cursor is not None:
                query = query.where(f"chunk_id > {_escape(cursor)}")
            table = (
                query.select(["chunk_id", "vector_sparse"])
                .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
                .limit(_SPARSE_FACE_PAGE)
                .to_arrow()
            )
            page = table.num_rows
            if page == 0:
                break
            ids = table.column("chunk_id").to_pylist()
            offsets, indices, values = self._sparse_page_arrays(table.column("vector_sparse"), page)
            face.load_sparse_block(ids, offsets, indices, values)
            if page < _SPARSE_FACE_PAGE:
                break
            cursor = str(ids[-1])
        face.finish_sparse_load()

    @staticmethod
    def _sparse_page_arrays(column: Any, page: int) -> tuple[numpy.ndarray, numpy.ndarray, numpy.ndarray]:
        combined = column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column
        if isinstance(combined, pa.StructArray) and combined.null_count == 0:
            indices_field = combined.field("indices")
            values_field = combined.field("values")
            if (
                isinstance(indices_field, (pa.ListArray, pa.LargeListArray))
                and isinstance(values_field, (pa.ListArray, pa.LargeListArray))
                and indices_field.null_count == 0
                and values_field.null_count == 0
            ):
                idx_offsets = numpy.asarray(
                    indices_field.offsets.to_numpy(zero_copy_only=False), dtype=numpy.int64
                )
                val_offsets = numpy.asarray(
                    values_field.offsets.to_numpy(zero_copy_only=False), dtype=numpy.int64
                )
                idx_values = numpy.asarray(
                    indices_field.values.to_numpy(zero_copy_only=False), dtype=numpy.int32
                )
                val_values = numpy.asarray(
                    values_field.values.to_numpy(zero_copy_only=False), dtype=numpy.float32
                )
                if (
                    len(idx_offsets) == page + 1
                    and len(val_offsets) == page + 1
                    and int(idx_offsets[-1]) == len(idx_values)
                    and int(val_offsets[-1]) == len(val_values)
                    and numpy.array_equal(idx_offsets, val_offsets)
                ):
                    return idx_offsets, idx_values, val_values
        rows = combined.to_pylist()
        offsets = [0]
        indices: list[int] = []
        values: list[float] = []
        for row in rows:
            entry = row or {}
            row_indices = entry.get("indices") or []
            row_values = entry.get("values") or []
            indices.extend(int(value) for value in row_indices)
            values.extend(float(value) for value in row_values)
            offsets.append(len(indices))
        return (
            numpy.asarray(offsets, dtype=numpy.int64),
            numpy.asarray(indices, dtype=numpy.int32),
            numpy.asarray(values, dtype=numpy.float32),
        )

    def _note_face_version(self) -> None:
        """Record that the face is current for the version this write produced."""
        self._face_version = int(self._table.version)

    def _note_served_face(self) -> None:
        """Publish the face the search that just returned served, with the clock it returned at.

        Both elements are evaluated before the single store, so a stalled writer
        can only ever publish its own face with its own search's stamp.
        """
        face = self._face
        if face is None:
            return
        self._served = (weakref.ref(face), self._clock())

    def _current_face(self) -> VectorFace:
        """The face, re-checked against the store at most once a second.

        The signal is the pair ``(version, count)`` read from a probe handle: a
        version bump catches a writer that replaced a row in place (same count),
        a count bump catches one that added or removed rows. Both are cheap
        metadata. When either disagrees with what the face was built from, the
        face rebuilds before it serves.

        A face that could not be built is retried here, after its backoff, for
        as long as this store lives.
        """
        face = self._face
        now = self._clock()
        if face is not None and now - self._face_checked_at < rebuild_interval_s():
            return face
        if face is None:
            if now < self._face_retry_at:
                raise StorageError(
                    "the exact scan has no vector face: its last build failed and recall has no"
                    f" other read path. The next attempt is in {self.face_retry_in_s} s"
                )
            self._face = self._rebuild_face("retry after a failed build")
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
        except Exception as exc:
            raise StorageError(
                f"the exact scan could not check its store ({exc}), so it cannot tell whether the"
                " face it holds still matches the dataset"
            ) from exc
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

    def _face_written(self, rows: Sequence[dict[str, Any]]) -> None:
        """Record rows this store just wrote, so no rebuild is needed for them."""
        face = self._face
        if face is None or not rows:
            return
        sparse: list[tuple[Sequence[int], Sequence[float]]] = []
        for row in rows:
            stored = row.get("vector_sparse") or {}
            sparse.append((stored.get("indices") or [], stored.get("values") or []))
        face.add(
            [(self._face_row(row), numpy.asarray(row["vector_dense"], dtype=numpy.float32)) for row in rows],
            sparse=sparse,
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
        """The A.1 row shape: a chunk row carries no score state at all."""
        return self.chunk_schema(self.dimensions)

    @staticmethod
    def chunk_schema(dimensions: int) -> pa.Schema:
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
                pa.field("vector_dense", pa.list_(pa.float32(), dimensions)),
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

    def _ensure_table(self) -> bool:
        """Open the dataset's table, or create it; ``True`` when it was created."""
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
            return False
        self._table = self._db.create_table(self.table_name, schema=self._schema())
        return True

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

    def _to_stamp(self, row: dict[str, Any], *, score: ChunkScore | None = None) -> ChunkStamp:
        """One stored row as a stamp, with the score state it can supply.

        A row of this shape carries no weight of its own: the values come from
        the score store, and a row with no score row resolves to its decay-curve
        default. Nothing outside the domain is invented here — a "just
        reinforced" weight for a row nobody has touched would outlive every
        floor the ranking applies.
        """
        cues_row = row["cues"] or {}
        prov_row = row["provenance"] or {}
        score_row = row["score"] or {}
        valence_raw = cues_row.get("emotion_valence")
        valence = float(valence_raw) if isinstance(valence_raw, (int, float)) else None
        peripheral_gaps = bool(row["peripheral_gaps"])
        has_emotion = valence is not None or peripheral_gaps
        decay_weight, last_reinforced = self._stored_score(row, score)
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
            decay_weight=decay_weight,
            last_reinforced=last_reinforced,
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

    def _stored_score(self, row: dict[str, Any], score: ChunkScore | None) -> tuple[float, float | None]:
        """The decay state a stamp reports: the row's frozen copy, or a resolved score.

        A dataset that still carries the score columns supplies the copy it was
        written with; a rebuilt row supplies nothing, so the caller passes the
        value the score store holds. Neither is invented here: a row with no
        value of its own and nothing resolved for it refuses, because a weight
        nobody recorded would outlive every floor the ranking applies.
        """
        decay = row.get("decay_weight")
        if decay is not None:
            baseline = row.get("last_reinforced")
            return float(decay), None if baseline is None else float(baseline)
        if score is None:
            raise StorageVersionError(
                f"chunk {str(row['chunk_id'])!r} carries no decay_weight and no score was resolved"
                " for it: this row shape keeps that value in the score store, and a stamp is never"
                " given a weight nobody recorded"
            )
        return float(score.decay_weight), float(score.last_reinforced)

    def _missing_score(self, row: dict[str, Any], now: float) -> ChunkScore:
        """The state of a row with no score row: the decay curve from its ingestion."""
        prov_row = row["provenance"] or {}
        ingested_at = float(row["ingested_at"])
        return default_score(
            str(row["chunk_id"]),
            confidence=float(prov_row.get("confidence", 0.5)),
            source=str(prov_row.get("source", "")),
            consolidated=bool(row["consolidated"]),
            ingested_at=ingested_at,
            last_reinforced=ingested_at,
            now=now,
        )

    def _stamps(self, rows: Sequence[dict[str, Any]]) -> list[ChunkStamp]:
        """Stamps for stored rows, with the score state the row no longer carries.

        A rebuilt dataset's rows have no score columns, and the score store is
        the only place their values live: a read that has no score store behind
        it refuses rather than reporting a weight nobody recorded.
        """
        if self._vector_schema_version < VECTOR_SCHEMA_SCORE_SPLIT:
            return [self._to_stamp(row) for row in rows]
        if not rows:
            return []
        scores = self._require_scores_attached()
        ids = [str(row["chunk_id"]) for row in rows]
        found = scores.get_many(ids)
        now = time.time()
        return [
            self._to_stamp(row, score=found.get(chunk_id) or self._missing_score(row, now))
            for row, chunk_id in zip(rows, ids, strict=True)
        ]

    # ------------------------------------------------------------- helpers

    def _require_scores_attached(self) -> Any:
        scores = self._scores
        if scores is None:
            raise StorageVersionError(
                f"{self._uri} was rebuilt without its score columns by 'mnemoseed-local migrate',"
                " so its weights live in scores.db and this store has no score store attached:"
                " a read here would have to invent them"
            )
        return scores

    def _count_where(self, where: str) -> int:
        return int(self._table.count_rows(filter=where))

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
        if filter.min_decay > 0.0 or filter.pin_min_decay is not None:
            # A decay band is a ranking rule, and the row carries no current
            # weight to express it against. Ignoring it here would silently
            # widen the read; the band belongs to the ranking side.
            raise StorageError(
                "a storage scan cannot express a decay band: the current weight lives in the"
                " score store, so a floor belongs to the ranking side of a read, not to this"
                " WHERE clause"
            )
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

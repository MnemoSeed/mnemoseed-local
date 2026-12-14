"""Storage factory: resolves drivers from Config and runs the startup gate.

Boot sequence per layer: resolve named instances from config, instantiate the
registered driver for each name, then run the appendix C capability gate over
the resolved stack. HARD findings refuse startup (CapabilityStartupError lists
the missing capabilities); DEGRADE findings log an explicit warning. No path is
silent.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import mnemoseed_local.config as config_module
from mnemoseed_local.config import (
    DEFAULT_INSTANCE,
    LAYER_TYPES,
    RECALL_PATH_SPLIT,
    Config,
)
from mnemoseed_local.retrieve.readview import ScoreReader
from mnemoseed_local.storage.dataset_identity import DATASET_IDENTITY_UNKNOWN
from mnemoseed_local.storage.maintenance import MaintenanceState, MaintenanceSurface
from mnemoseed_local.storage.ports import (
    CapabilityStartupError,
    Embedder,
    GraphStore,
    MetaStore,
    StorageError,
    Store,
    ValidationReport,
    VectorStore,
    validate_capabilities,
)
from mnemoseed_local.storage.registry import DRIVER_REGISTRIES
from mnemoseed_local.storage.score_store import ScoreSource, ScoreStore
from mnemoseed_local.storage.version_gate import VECTOR_SCHEMA_SCORE_SPLIT

logger = logging.getLogger(__name__)

#: The score database lives beside the vector layer's directory, so a relocated
#: home (or an isolated test home) keeps the two stores together.
SCORE_DB_NAME = "scores.db"


def _measured[T](read: Callable[[], T], default: T) -> T:
    """Read one observability value; a read that fails reports the default.

    A report is not a check: whatever this build or this platform cannot answer
    at this instant is reported as unknown, never as an exception on the route.
    """
    try:
        return read()
    except Exception:
        return default


class ClaimedStore(Protocol):
    """A store whose handles a writer thread can own itself."""

    def claim_thread(self) -> None: ...

    def release_thread_claim(self) -> None: ...


class WriterHandles:
    """The stores one writer thread has declared itself the owner of.

    The handles themselves open on the thread's first read and stay that
    thread's own until it releases the claim, so a teardown on another thread
    can never close one the writer is executing on. Releasing twice releases
    nothing twice.
    """

    def __init__(self, stores: Sequence[ClaimedStore]) -> None:
        self._stores: list[ClaimedStore] = list(stores)

    def release(self) -> None:
        """Release every claimed handle, on the thread that claimed it."""
        stores, self._stores = self._stores, []
        for store in reversed(stores):
            store.release_thread_claim()

    def __enter__(self) -> WriterHandles:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def claim_writer_handles(stores: Iterable[ClaimedStore]) -> WriterHandles:
    """Claim the calling thread's own handles on these stores, all or none.

    A store that refuses the claim (its pool is already closed) leaves no half
    claim behind: whatever was claimed before it is released again, so a thread
    never keeps an owner handle nobody would release.
    """
    claimed: list[ClaimedStore] = []
    try:
        for store in stores:
            store.claim_thread()
            claimed.append(store)
    except BaseException:
        for claimed_store in reversed(claimed):
            claimed_store.release_thread_claim()
        raise
    return WriterHandles(claimed)


@dataclass
class Stores:
    """The fully resolved, per-layer named storage stack plus its gate report."""

    instances: dict[str, dict[str, Store]]
    report: ValidationReport
    score_store: ScoreStore | None = None
    score_source: ScoreSource | None = None

    def _primary(self, kind: str) -> Store:
        named = self.instances[kind]
        store = named.get("main")
        if store is None:
            raise StorageError(f"layer {kind!r} resolved to no instance named 'main'")
        return store

    @property
    def vector(self) -> VectorStore:
        return cast(VectorStore, self._primary("vector"))

    @property
    def scores(self) -> ScoreStore:
        """The current-state score store every decay/reinforcement write targets."""
        if self.score_store is None:
            raise StorageError("this storage stack was built without a score store")
        return self.score_store

    @property
    def graph(self) -> GraphStore:
        return cast(GraphStore, self._primary("graph"))

    @property
    def recall_path(self) -> str:
        """The read path the vector store serves.

        There is one: the exact scan, which ranks against the score store.
        """
        served = getattr(self.instances["vector"].get(DEFAULT_INSTANCE), "recall_path", None)
        return served if isinstance(served, str) else RECALL_PATH_SPLIT

    @property
    def recall_state(self) -> dict[str, Any]:
        """The read path and the exact-scan face, as the status surface reports them."""
        store = self.instances["vector"].get(DEFAULT_INSTANCE)
        driver = getattr(store, "inner", store)
        path = getattr(driver, "recall_path", RECALL_PATH_SPLIT)
        state = getattr(driver, "face_state", "degraded")
        return {
            "path": path if isinstance(path, str) else RECALL_PATH_SPLIT,
            "face": {
                "state": state if isinstance(state, str) else "degraded",
                "failures": int(getattr(driver, "face_failures", 0)),
                "retry_in_s": float(getattr(driver, "face_retry_in_s", 0.0)),
            },
        }

    @property
    def index_state(self) -> dict[str, Any]:
        """The band and the dataset identity, as ``/healthz`` publishes them.

        Every read is a cache read. The band comes from the face the read path
        already holds and is never rebuilt here: this route is not a load source,
        and a report that rebuilt would pay a full walk of the table and could
        fail instead of answering. A value that cannot be computed at this
        instant is ``None``, and the identity is published as its state only —
        the route is unauthenticated, so no identity value and no dataset
        location leaves through it.

        ``band_rows`` is the live count and ``band_slots`` is what a read walks:
        a superseded row leaves a slot behind until a compaction reclaims it, and
        ``band_bytes`` is capacity-priced, so the slots are the only figure that
        shows that cost. ``band_row_bytes`` is the row objects beside them, which
        ``band_bytes`` does not price at all.
        """
        driver = self._vector_driver()
        face = _measured(lambda: driver.face, None)
        return {
            "path": self.recall_path,
            "identity": _measured(lambda: driver.dataset_identity, DATASET_IDENTITY_UNKNOWN),
            "band_rows": None if face is None else _measured(lambda: len(face), None),
            "band_slots": None if face is None else _measured(lambda: face.used, None),
            "band_bytes": None if face is None else _measured(lambda: int(face.band_bytes), None),
            "band_row_bytes": None if face is None else _measured(lambda: face.row_bytes, None),
            "band_build_us_per_row": _measured(lambda: driver.band_build_us_per_row, None),
            "band_built_at": _measured(lambda: driver.band_built_at, None),
            "band_commit_mib": _measured(lambda: driver.band_commit_mib, None),
            "change_seq_lag": self._change_seq_lag(),
        }

    def _change_seq_lag(self) -> int | None:
        """How many score transactions the in-process weight copy is behind.

        Signed and unclamped: a store that went backwards reports a negative
        lag, which is the one state the counter alone cannot express. The copy
        advances on reads only, so this is a snapshot of what the next join has
        to pay for and never an alarm.
        """
        store = self.score_store
        if store is None:
            return None
        try:
            snapshot = store.snapshot_seq()
            return None if snapshot is None else store.change_seq() - snapshot
        except Exception:
            return None

    @property
    def score_coverage(self) -> dict[str, int] | None:
        """Vector rows against score rows, as ``/healthz`` reports them.

        The driver computes it from the store it actually serves; a driver that
        does not expose it reports nothing rather than a number nobody measured.
        A pre-split row still carries its own weight, so a short score store
        there is a copy in progress rather than lost state — silence matches the
        driver's own boot signal instead of contradicting it.
        """
        store = self.instances["vector"].get(DEFAULT_INSTANCE)
        driver = getattr(store, "inner", store)
        version = int(getattr(driver, "vector_schema_version", VECTOR_SCHEMA_SCORE_SPLIT))
        if version < VECTOR_SCHEMA_SCORE_SPLIT:
            return None
        coverage = getattr(driver, "score_coverage", None)
        return dict(coverage) if isinstance(coverage, dict) else None

    @property
    def maintenance_driver(self) -> Any | None:
        """The vector driver the automatic loop drives.

        The loop calls the whole maintenance surface — a cheap measure, the
        snapshot write a tick makes, and the rewrite — so a driver that offers
        only some of it is rejected here instead of raising on every tick.
        """
        driver = self._vector_driver()
        return driver if isinstance(driver, MaintenanceSurface) else None

    @property
    def maintenance(self) -> dict[str, Any] | None:
        """The cached compaction snapshot, as ``/healthz`` reports it.

        Served from the cache the maintenance path wrote: a fragmented dataset
        costs hundreds of milliseconds to measure, so a request handler never
        computes it. A driver that does not maintain reports nothing.
        """
        driver = self._vector_driver()
        read = getattr(driver, "maintenance_state", None)
        if not callable(read):
            return None
        state = read()
        return state.as_dict() if isinstance(state, MaintenanceState) else None

    def _vector_driver(self) -> Any:
        """The primary vector instance, unwrapped from the read-side score overlay."""
        store = self.instances["vector"].get(DEFAULT_INSTANCE)
        return getattr(store, "inner", store)

    @property
    def meta(self) -> MetaStore:
        return cast(MetaStore, self._primary("meta"))

    @property
    def embed(self) -> Embedder:
        return cast(Embedder, self._primary("embed"))

    def layer(self, kind: str) -> dict[str, Store]:
        """All named instances of one layer (e.g. graph.main / graph.isolated)."""
        return self.instances[kind]

    def instance(self, kind: str, name: str) -> Store:
        """One named instance of one layer."""
        try:
            return self.instances[kind][name]
        except KeyError as exc:
            available = sorted(self.instances[kind])
            raise StorageError(
                f"no {kind} instance named {name!r} (available: {', '.join(available) or 'none'})"
            ) from exc

    async def close(self) -> None:
        """Close the stack: pooled handles only, owner handles never.

        A writer thread that claimed its handles still holds them, so a store
        operation already inside one may finish (all or nothing under WAL). What
        this guarantees is that no further operation starts: a claimed thread's
        next store call is refused and releases its own handle.
        """
        for named in self.instances.values():
            for store in named.values():
                closer = getattr(store, "close", None)
                if closer is not None:
                    await closer()
        if self.score_store is not None:
            self.score_store.close()

    def claim_private(self) -> WriterHandles:
        """Claim owner-private handles on every sqlite pool this stack owns.

        A long-lived writer thread runs inside this claim for its whole life:
        one store call can reach any pool, so the claim covers them all instead
        of a per-writer guess. The pools never track the handles this thread
        then opens, so ``close`` cannot release them and only the claiming
        thread can.
        """
        return claim_writer_handles(self.claimable_stores())

    def claimable_stores(self) -> list[ClaimedStore]:
        """Every store in this stack whose handles a writer thread can own."""
        claimable: list[ClaimedStore] = []
        for named in self.instances.values():
            for store in named.values():
                if getattr(store, "claim_thread", None) is not None:
                    claimable.append(cast(ClaimedStore, store))
        if self.score_store is not None:
            claimable.append(self.score_store)
        return claimable

    def start_score_seed(self) -> threading.Thread | None:
        """Copy the vector table's score columns into the score store.

        Runs as a bounded background task: the boot path never waits on it. A
        dataset that has been rebuilt has no columns left to copy — its score
        store is the only copy — so there is nothing to stage and no thread.
        """
        if self.score_store is None or self.score_source is None:
            return None
        present = getattr(self.score_source, "score_columns_present", None)
        if present is not None and not tuple(present):
            logger.debug(
                "score seed skipped: the vector table carries no score columns to copy"
                " (rebuilt or freshly created), so scores.db is the only copy"
            )
            return None
        return self.score_store.start_seed(self.score_source)


def build_stores(config: Config, *, clock: Callable[[], float] | None = None) -> Stores:
    """Resolve every layer's named driver instances and run the capability gate.

    The vector layer's primary instance is wrapped in the read-side score
    overlay, so every stamp read carries the score store's current values while
    the driver itself stays unaware of it.
    """
    resolved: dict[str, dict[str, Store]] = {}
    for kind in LAYER_TYPES:
        registry = DRIVER_REGISTRIES[kind]
        built: dict[str, Store] = {}
        for name, spec in config.layer_instances(kind).items():
            built[name] = registry.build(spec.driver, spec.params)
        resolved[kind] = built

    report = validate_capabilities(resolved)
    for issue in report.degradations:
        logger.warning(
            "capability degradation - %s.%s driver %r lacks %s (%s): %s",
            issue.layer,
            issue.instance,
            issue.driver,
            issue.capability.value,
            issue.feature,
            issue.behavior,
        )
    if report.hard_missing:
        raise CapabilityStartupError(report.hard_missing)

    score_store = ScoreStore(score_db_path(config))
    vector = cast(VectorStore, resolved["vector"][DEFAULT_INSTANCE])
    attach = getattr(vector, "attach_scores", None)
    if attach is not None:
        attach(score_store)
    select = getattr(vector, "select_recall_path", None)
    if select is None:
        # A store that cannot select a read path cannot rank against the score
        # store, and there is no other path to fall back to.
        logger.warning(
            "vector driver %r cannot select a read path: recall ranks against the score store,"
            " which this driver does not serve",
            cast(Store, vector).info.name,
        )
    else:
        select(config.recall.path)
    logger.info("recall read path: %s", getattr(vector, "recall_path", config.recall.path))
    resolved["vector"][DEFAULT_INSTANCE] = cast(
        Store,
        ScoreReader(
            vector,
            score_store,
            lambda_per_type=config.decay.lambda_per_type,
            clock=clock,
        ),
    )
    source: ScoreSource | None = (
        cast(ScoreSource, vector) if callable(getattr(vector, "read_score_page", None)) else None
    )
    if source is None:
        # Without the projection the store can never be seeded, so every chunk
        # that predates this store keeps resolving the missing-row default. A
        # driver swap must not reach that state quietly.
        logger.warning(
            "vector driver %r cannot project the score columns: the score store cannot be "
            "seeded, and chunks without a score row keep resolving the missing-row default",
            cast(Store, vector).info.name,
        )
    return Stores(
        instances=resolved,
        report=report,
        score_store=score_store,
        score_source=source,
    )


def score_db_path(config: Config) -> Path:
    """The score database next to the vector layer's directory."""
    spec = config.layer_instances("vector").get(DEFAULT_INSTANCE)
    uri = spec.params.get("uri") if spec is not None else None
    # Read the module attribute, never a copy bound at import: the resolved home
    # is process state a caller may pin (tests, an isolated runtime).
    base = Path(str(uri)).parent if isinstance(uri, str) and uri else config_module.CONFIG_DIR
    return base / SCORE_DB_NAME

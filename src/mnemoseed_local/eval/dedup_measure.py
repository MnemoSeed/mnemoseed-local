"""S4 dedup measurement harness over a copy home (eval only).

Modes:
  paired  one fresh-process interleaved A/B arm run (or main-only run)
  rss     one fresh-process single-arm RSS + cold-start run
  cost    map rebuild and fallback path cost measurements

Command line: ``python -m mnemoseed_local.eval.dedup_measure --mode paired
--home <copy-home> --out <record.json>``.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import math
import os
import random
import statistics
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LIVE_PORT = 7788

_LOOPBACK_HOST = "127.0.0.1"

_REPO_EVAL_TREE: Path = Path(__file__).resolve().parents[3] / "eval"

_FROZEN_CORPUS_HOMES: tuple[Path, ...] = (_REPO_EVAL_TREE / "corpus-baseline-home",)

BUDGET = {
    "full_mechanism_p50_regression_pct_max": 10.0,
    "seam_p50_delta_ms_max": 50.0,
    "rss_peak_delta_ws_mb_max": 64.0,
    "rss_peak_delta_private_mb_max": 64.0,
}

SEGMENT_NAMES: tuple[str, ...] = (
    "recall_ms",
    "split_search_ms",
    "seam_ms",
    "retrieve_ms",
    "retrieve_sans_seam_ms",
    "cue_extract_ms",
    "assemble_ms",
    "assemble_profile_count_ms",
    "assemble_core_ms",
)

SAMPLE_METADATA_KEYS: tuple[str, ...] = ("repeat", "query_index", "arm", "served_entries")

_COUNTER_NAMES: tuple[str, ...] = (
    "dedup_collapsed",
    "dedup_lookahead_exhausted",
    "dedup_failures",
    "dedup_shortfalls",
)

_REPEATS = 5

CONFIG_TEMPLATE = (
    'preset = "embedded"\n'
    'baseurl = "{base_url}"\n'
    '[storage.vector]\nuri = "{home}/chunks.lance"\ndimensions = 1024\n'
    '[storage.graph]\npath = "{home}/graph.db"\n'
    "[storage.graph.instances.isolated]\n"
    'driver = "sqlite_graph"\n'
    'path = "{home}/isolated.db"\n'
    '[storage.meta]\npath = "{home}/meta.db"\n'
    '[storage.embed]\ndriver = "bge_m3_onnx"\nmodel_dir = "{home}/models/bge-m3"\n'
    "[dream]\nauto_trigger = false\n"
    '[dream.llm.dream]\ndriver = "stub"\nmodel = "stub"\n'
    "[capture]\nauto_recall = false\n"
)


class PMC(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def rss_supported() -> bool:
    """Whether process memory counters are readable here (Windows psapi only)."""
    return sys.platform == "win32" and hasattr(ctypes, "windll")


def ws_priv() -> tuple[float, float]:
    """Working-set and private bytes of this process in MiB; (0.0, 0.0) off Windows."""
    if sys.platform != "win32":
        return 0.0, 0.0
    counters = PMC()
    counters.cb = ctypes.sizeof(PMC)
    windll = ctypes.windll
    kernel32 = windll.kernel32
    psapi = windll.psapi
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PMC), ctypes.c_ulong]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int
    ok = psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
    if not ok:
        return 0.0, 0.0
    return counters.WorkingSetSize / 1048576, counters.PrivateUsage / 1048576


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)]


def stats(values: list[float]) -> dict[str, float | int]:
    """Sample count, mean and percentiles of the values in milliseconds."""
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "mean_ms": round(statistics.mean(ordered), 3),
        "p50_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(_p95(ordered), 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
    }


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_output_detail(cwd: Path, *args: str) -> tuple[str | None, str | None]:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return None, detail or f"git {' '.join(args)} exited with {result.returncode}"
    return result.stdout, None


def _resolve_revision(module_file: str | Path) -> tuple[tuple[str, bool] | None, str | None]:
    path = Path(module_file).resolve()
    target = path if path.is_dir() else path.parent
    toplevel, error = _git_output_detail(target, "rev-parse", "--show-toplevel")
    if toplevel is None or not toplevel.strip():
        return None, error
    repo = Path(toplevel.strip())
    head, error = _git_output_detail(repo, "rev-parse", "HEAD")
    if head is None or not head.strip():
        return None, error
    status, error = _git_output_detail(repo, "status", "--porcelain")
    if status is None:
        return (head.strip(), True), error
    return (head.strip(), bool(status.strip())), None


def measured_revision(module_file: str | Path) -> tuple[str, bool] | None:
    """(HEAD sha, dirty flag) of the git repository that holds module_file,
    or None outside a git tree."""
    measured, _ = _resolve_revision(module_file)
    return measured


def _tree_record(path: Path) -> tuple[dict[str, Any], str | None]:
    measured, error = _resolve_revision(path)
    if measured is None:
        return {"repo_head": None, "dirty": None}, error
    head, dirty = measured
    return {"repo_head": head, "dirty": dirty}, error


def revision_metadata(
    module_file: str,
    *,
    code_rev: str | None,
    tree_dir: str | None = None,
) -> dict[str, Any]:
    """The run's revision fields: the caller-asserted ``code_rev``, the
    revision measured from the measured module's own git repository, and the
    reported tree head (``--tree-dir`` when supplied, else that repository)."""
    measured, measured_error = _resolve_revision(module_file)
    tree_path = Path(tree_dir).resolve() if tree_dir else Path(module_file).resolve()
    tree, tree_error = _tree_record(tree_path)
    return {
        "tree": tree,
        "tree_source": "--tree-dir" if tree_dir else "measured_module_file_repo",
        "measured_revision": measured[0] if measured else None,
        "measured_dirty": measured[1] if measured else None,
        "measured_module_file": module_file,
        "code_rev": code_rev,
        "tree_error": tree_error or measured_error,
    }


def run_notes(*, rss: bool) -> list[str]:
    """How tree.repo_head, measured_revision and code_rev relate, plus the
    off-Windows RSS disclosure."""
    notes = [
        "tree.repo_head is the git HEAD of --tree-dir when supplied, else of the repository "
        "that holds the measured module; measured_revision and measured_dirty are derived from "
        "the measured module_file's own git repository; code_rev is the caller-asserted revision"
    ]
    if not rss:
        notes.append(
            "rss_supported=false: ws_priv() reports (0.0, 0.0) outside Windows, so RSS fields carry no signal"
        )
    return notes


def require_spare_port(port: int) -> int:
    """Refuse the live runtime's default port; eval runs use a spare loopback port."""
    if port == LIVE_PORT:
        raise RuntimeError(f"live port {LIVE_PORT} is never used for eval runs")
    return port


def _eval_refusal_trees() -> list[Path]:
    """Every repository eval tree that is a copy source: those reported by the
    sibling harness (linked worktree main checkout included) plus the module's
    own repository eval home."""
    from mnemoseed_local.eval import read_path_parity

    trees: list[Path] = []
    for tree in (*read_path_parity.repository_eval_trees(), _REPO_EVAL_TREE):
        resolved = Path(tree).resolve()
        if resolved not in trees:
            trees.append(resolved)
    return trees


def require_copy_home(home: Path, *, source_homes: Sequence[Path] | None = None) -> None:
    """Refuse any home that is not a writable copy: the installed runtime,
    explicit frozen sources and every repository eval tree (main checkout and
    linked worktrees alike) are read-only."""
    from mnemoseed_local.eval import corpus_baseline

    corpus_baseline._require_copy_home(home)
    resolved = home.resolve()
    sources = _FROZEN_CORPUS_HOMES if source_homes is None else source_homes
    for source in sources:
        frozen = source.resolve()
        if resolved == frozen or resolved.is_relative_to(frozen):
            raise RuntimeError(f"corpus home {home} resolves onto frozen source {source}; copy it first")
    for eval_tree in _eval_refusal_trees():
        if resolved == eval_tree or resolved.is_relative_to(eval_tree):
            raise RuntimeError(
                f"corpus home {home} resolves inside the repository eval tree {eval_tree}; "
                "copy the home out of the tree first"
            )


def require_matching_source_path(source_path: str | Path | None) -> Path | None:
    """Accept ``--source-path`` only when it names the source root the loaded
    ``mnemoseed_local`` package already comes from; another root cannot be
    measured once the package is imported and would silently mis-attribute the
    run."""
    if source_path is None:
        return None
    requested = Path(source_path).resolve()
    loaded = sys.modules.get("mnemoseed_local")
    if loaded is None:
        sys.path.insert(0, str(requested))
        try:
            import mnemoseed_local as loaded
        except ImportError as exc:
            raise ValueError(
                f"--source-path {requested} does not contain an importable mnemoseed_local package"
            ) from exc
    loaded_file = getattr(loaded, "__file__", None)
    loaded_root = Path(loaded_file).resolve().parent.parent if loaded_file else None
    if loaded_root != requested:
        raise ValueError(
            f"--source-path {requested} does not match the loaded mnemoseed_local source root "
            f"{loaded_root}; a different tree cannot be measured through --source-path"
        )
    return requested


class StageInstrument:
    """Wall-time recorders installed on the measured classes; unwrap restores
    every patched attribute."""

    def __init__(self) -> None:
        self.current: dict[str, list[float]] = {}
        self.originals: dict[tuple[Any, str], Any] = {}
        self.arm = "branch"
        self.has_seam = False

    def wrap(self, cls: Any, name: str, key: str) -> None:
        original = getattr(cls, name, None)
        if original is None:
            return
        self.originals[(cls, name)] = original

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            began = time.perf_counter()
            result = original(*args, **kwargs)
            self.current.setdefault(key, []).append((time.perf_counter() - began) * 1000.0)
            return result

        setattr(cls, name, wrapper)

    def wrap_dedup(self, cls: Any, name: str = "_dedup_candidates") -> None:
        """Time the dedup seam; the baseline arm short-circuits it."""
        real = getattr(cls, name, None)
        if real is None:
            self.has_seam = False
            return
        self.has_seam = True
        self.originals[(cls, name)] = real
        instrument = self

        def wrapper(self_obj: Any, admitted: Any, window: int, *, count: bool = True) -> Any:
            if instrument.arm == "baseline":
                return admitted[:window]
            began = time.perf_counter()
            result = real(self_obj, admitted, window, count=count)
            instrument.current.setdefault("seam", []).append((time.perf_counter() - began) * 1000.0)
            return result

        setattr(cls, name, wrapper)

    def unwrap(self) -> None:
        while self.originals:
            (cls, name), original = self.originals.popitem()
            setattr(cls, name, original)

    def __enter__(self) -> StageInstrument:
        return self

    def __exit__(self, *exc: object) -> None:
        self.unwrap()


def install_stage_wrappers(
    instrument: StageInstrument,
    *,
    store_cls: Any,
    retriever_cls: Any,
    cue_cls: Any,
    assembler_cls: Any,
) -> None:
    """Install the stage timers on the measured classes."""
    instrument.wrap(store_cls, "_split_search", "split_search")
    instrument.wrap(retriever_cls, "recall", "retrieve")
    instrument.wrap(cue_cls, "extract", "cue_extract")
    instrument.wrap(assembler_cls, "assemble", "assemble")
    instrument.wrap(assembler_cls, "_profile_chunk_count", "assemble_profile_count")
    instrument.wrap_dedup(store_cls)


@dataclass
class PreparedRun:
    """The live neutral daemon state and cached probe embeddings of one run."""

    home: Path
    module_file: str
    test_client: Any
    memory: Any
    stores: Any
    store: Any
    driver: Any
    total_chunks: int
    queries: list[str]
    query_digest: str
    profile_id: str
    embed_times: list[float]
    driver_module: Any
    store_cls: Any
    retriever_cls: Any
    hybrid_config_cls: Any
    assembler_cls: Any
    cue_cls: Any
    textnorm: Any


def _driver_of(obj: Any) -> Any:
    seen: set[int] = set()
    while not hasattr(obj, "_table") and hasattr(obj, "inner") and id(obj) not in seen:
        seen.add(id(obj))
        obj = obj.inner
    return obj


def prepare(args: argparse.Namespace) -> PreparedRun:
    """Boot the neutral daemon against a copy home and cache the probe embeddings."""
    home = Path(args.home).resolve()
    port = require_spare_port(int(args.port))
    require_matching_source_path(args.source_path)
    require_copy_home(home)
    if not home.is_dir():
        raise RuntimeError(f"corpus copy home {home} is not a directory")
    (home / "config.toml").write_text(
        CONFIG_TEMPLATE.format(home=home.as_posix(), base_url=f"http://{_LOOPBACK_HOST}:{port}"),
        encoding="utf-8",
    )
    os.environ["MNEMOSEED_LOCAL_HOME"] = str(home)
    os.chdir(home)
    import mnemoseed_local

    module_file = str(Path(mnemoseed_local.__file__).resolve())
    from fastapi.testclient import TestClient

    from mnemoseed_local import config as config_module

    config_module.CONFIG_DIR = home
    config_module.CONFIG_PATH = home / "config.toml"
    from mnemoseed_local.daemon.app import create_app
    from mnemoseed_local.eval.corpus_baseline import (
        _chunk_epoch,
        _page_all,
        _plan_probes,
        _recency_cuts,
    )
    from mnemoseed_local.retrieve.assemble import Assembler
    from mnemoseed_local.retrieve.cues import CueExtractor
    from mnemoseed_local.retrieve.hybrid import HybridConfig, HybridRetriever
    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

    try:
        from mnemoseed_local.retrieve import textnorm as textnorm_module
    except ImportError:
        textnorm: Any = None
    else:
        textnorm = textnorm_module

    app = create_app(neutral=True)
    test_client = TestClient(app)
    test_client.__enter__()
    state = app.state
    memory = state.memory
    stores = state.stores
    store = stores.vector
    driver = _driver_of(store)
    chunks = _page_all(store)
    plan = _plan_probes(
        chunks,
        random.Random(20261127),
        _recency_cuts([_chunk_epoch(chunk) for chunk in chunks]),
        probes=12,
    )
    queries = [probe.query for probe in plan.probes]
    query_digest = hashlib.sha256("\n".join(queries).encode("utf-8")).hexdigest()
    profile_id = sorted(store.distinct_profile_ids())[0]
    embedder = stores.embed
    real_embed = embedder.embed
    embed_times: list[float] = []
    cache: dict[str, Any] = {}
    for query in queries:
        began = time.perf_counter()
        cache[query] = real_embed(query)
        embed_times.append((time.perf_counter() - began) * 1000.0)
    embedder.embed = lambda text: cache[text]

    return PreparedRun(
        home=home,
        module_file=module_file,
        test_client=test_client,
        memory=memory,
        stores=stores,
        store=store,
        driver=driver,
        total_chunks=len(chunks),
        queries=queries,
        query_digest=query_digest,
        profile_id=profile_id,
        embed_times=embed_times,
        driver_module=driver_module,
        store_cls=LanceDbEmbeddedStore,
        retriever_cls=HybridRetriever,
        hybrid_config_cls=HybridConfig,
        assembler_cls=Assembler,
        cue_cls=CueExtractor,
        textnorm=textnorm,
    )


def _close_run(run: PreparedRun) -> None:
    try:
        run.memory.close()
    finally:
        run.test_client.__exit__(None, None, None)


def _counters(driver_module: Any) -> dict[str, int]:
    return {
        name: int(getattr(driver_module, name)()) if hasattr(driver_module, name) else 0
        for name in _COUNTER_NAMES
    }


def _row_map_bounds(driver_module: Any) -> dict[str, Any]:
    return {
        "row_address_map_bytes_budget": getattr(driver_module, "_ROW_ID_CACHE_BYTES", None),
        "row_address_map_bytes_per_row": getattr(driver_module, "_ROW_ID_MAP_BYTES_PER_ROW", None),
        "row_address_map_row_limit": getattr(driver_module, "_ROW_ID_CACHE_LIMIT", None),
    }


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _harness_record() -> dict[str, str]:
    path = Path(__file__).resolve()
    return {"path": str(path), "sha256": sha256_file(path)}


def _write_record(record: dict[str, Any], out: str | Path) -> Path:
    out_path = Path(out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return out_path


def corpus_shape(store: Any, driver: Any) -> dict[str, Any]:
    measure = store.measure_maintenance()
    marker = driver._marker_dataset_id() if hasattr(driver, "_marker_dataset_id") else None
    return {
        "path": str(store.uri),
        "rows": int(store.row_count),
        "table_version": int(driver._table.version),
        "live_fragments": measure.live_fragments,
        "tombstones_served": measure.live_deleted_rows,
        "tombstones_all_files": measure.deleted_rows_all_files,
        "live_bytes": measure.live_bytes,
        "retained_versions": measure.retained_versions,
        "dataset_id": marker,
    }


def paired_sample(
    *,
    repeat: int,
    query_index: int,
    arm: str,
    elapsed_ms: float,
    current: Mapping[str, Sequence[float]],
    served_entries: int,
) -> dict[str, Any]:
    """One paired-mode sample row: the metadata keys, the served entry count and
    every measured segment."""

    def first(key: str) -> float:
        values = current.get(key)
        return values[0] if values else 0.0

    seam_ms = first("seam")
    split_search_ms = first("split_search")
    retrieve_ms = first("retrieve")
    assemble_ms = first("assemble")
    profile_ms = first("assemble_profile_count")
    return {
        "repeat": repeat,
        "query_index": query_index,
        "arm": arm,
        "recall_ms": round(elapsed_ms, 3),
        "split_search_ms": round(split_search_ms, 3),
        "seam_ms": round(seam_ms, 3),
        "retrieve_ms": round(retrieve_ms, 3),
        "retrieve_sans_seam_ms": round(max(0.0, retrieve_ms - seam_ms), 3),
        "cue_extract_ms": round(first("cue_extract"), 3),
        "assemble_ms": round(assemble_ms, 3),
        "assemble_profile_count_ms": round(profile_ms, 3),
        "assemble_core_ms": round(max(0.0, assemble_ms - profile_ms), 3),
        "served_entries": served_entries,
    }


def mode_paired(args: argparse.Namespace) -> int:
    started_at = _utc_stamp()
    run = prepare(args)
    from mnemoseed_local.eval.bridge_sweep import _latency_stats

    instrument = StageInstrument()
    current = instrument.current
    arm_mode = args.arm_mode
    arm_names = ["main"] if arm_mode == "main" else ["baseline", "branch"]
    rss = rss_supported()
    rss_ws_base, rss_private_base = ws_priv()
    peak_ws, peak_private = rss_ws_base, rss_private_base

    def set_arm(arm: str) -> None:
        instrument.arm = "branch" if arm == "branch" else "baseline"

    def sample_rss() -> None:
        nonlocal peak_ws, peak_private
        ws, private = ws_priv()
        peak_ws = max(peak_ws, ws)
        peak_private = max(peak_private, private)

    samples: list[dict[str, Any]] = []
    schedule: list[list[str]] = []
    try:
        install_stage_wrappers(
            instrument,
            store_cls=run.store_cls,
            retriever_cls=run.retriever_cls,
            cue_cls=run.cue_cls,
            assembler_cls=run.assembler_cls,
        )
        for arm in arm_names:
            set_arm(arm)
            for query in run.queries:
                run.memory.recall(profile_id=run.profile_id, query=query)
                sample_rss()
        rss_after_warm_ws, rss_after_warm_private = ws_priv()
        timed_before = _counters(run.driver_module)
        for repeat in range(_REPEATS):
            order = (
                list(arm_names)
                if len(arm_names) == 1
                else (["baseline", "branch"] if repeat % 2 == 0 else ["branch", "baseline"])
            )
            schedule.append(order)
            for query_index, query in enumerate(run.queries):
                for arm in order:
                    set_arm(arm)
                    for values in current.values():
                        values.clear()
                    began = time.perf_counter()
                    payload = run.memory.recall(profile_id=run.profile_id, query=query)
                    elapsed = (time.perf_counter() - began) * 1000.0
                    entries = payload["memory"]["entries"]
                    samples.append(
                        paired_sample(
                            repeat=repeat,
                            query_index=query_index,
                            arm=arm,
                            elapsed_ms=elapsed,
                            current=current,
                            served_entries=len(entries),
                        )
                    )
                    sample_rss()
        timed_after = _counters(run.driver_module)
        rss_end_ws, rss_end_private = ws_priv()
    finally:
        instrument.unwrap()
        _close_run(run)

    def arm_summary(arm: str) -> dict[str, Any]:
        arm_samples = [sample for sample in samples if sample["arm"] == arm]
        summary: dict[str, Any] = {
            name: stats([sample[name] for sample in arm_samples]) for name in SEGMENT_NAMES
        }
        summary["served_mean"] = round(statistics.mean(sample["served_entries"] for sample in arm_samples), 3)
        return summary

    summaries = {arm: arm_summary(arm) for arm in arm_names}
    paired: dict[str, Any] = {}
    if len(arm_names) == 2:
        by_key: dict[tuple[int, int], dict[str, dict[str, Any]]] = {}
        for sample in samples:
            by_key.setdefault((sample["repeat"], sample["query_index"]), {})[sample["arm"]] = sample
        for name in (*SEGMENT_NAMES, "served_entries"):
            deltas = [arms["branch"][name] - arms["baseline"][name] for arms in by_key.values()]
            paired[name] = {
                "median_delta": round(statistics.median(deltas), 3),
                "mean_delta": round(statistics.mean(deltas), 3),
                "p95_delta": round(_p95(deltas), 3),
            }
    budget_pass: dict[str, bool] = {}
    comparison: dict[str, Any] = {}
    if len(arm_names) == 2:
        full_base = summaries["baseline"]["recall_ms"]
        full_branch = summaries["branch"]["recall_ms"]
        seam_base = summaries["baseline"]["seam_ms"]
        seam_branch = summaries["branch"]["seam_ms"]
        full_delta = full_branch["p50_ms"] - full_base["p50_ms"]
        seam_delta = seam_branch["p50_ms"] - seam_base["p50_ms"]
        comparison = {
            "full_p50_delta_ms": round(full_delta, 3),
            "full_p50_regression_pct": round(full_delta / full_base["p50_ms"] * 100.0, 3),
            "full_p95_delta_ms": round(full_branch["p95_ms"] - full_base["p95_ms"], 3),
            "full_p95_regression_pct": round(
                (full_branch["p95_ms"] - full_base["p95_ms"]) / full_base["p95_ms"] * 100.0, 3
            ),
            "seam_p50_delta_ms": round(seam_delta, 3),
            "seam_p50_regression_pct": round(seam_delta / seam_base["p50_ms"] * 100.0, 3)
            if seam_base["p50_ms"]
            else None,
            "rss_peak_delta_ws_mb": round(peak_ws - rss_ws_base, 1),
            "rss_peak_delta_private_mb": round(peak_private - rss_private_base, 1),
        }
        budget_pass = {
            "full_mechanism_p50_regression": comparison["full_p50_regression_pct"]
            <= BUDGET["full_mechanism_p50_regression_pct_max"],
            "seam_p50_delta": comparison["seam_p50_delta_ms"] <= BUDGET["seam_p50_delta_ms_max"],
        }
    hybrid_config = run.hybrid_config_cls()
    top_k = getattr(hybrid_config, "vector_top_k", 20)
    window = max(top_k * 4, top_k + 50)
    lookahead_cap = max(window * 4, 256)
    resident: dict[str, Any] = {
        **_row_map_bounds(run.driver_module),
        "row_address_map_entries": len(run.driver._row_ids_cache[2])
        if getattr(run.driver, "_row_ids_cache", None) is not None
        else None,
    }
    if run.textnorm is not None:
        resident["hash_memo_entries_max"] = run.textnorm._HASH_CACHE_ENTRIES
        resident["hash_memo_chars_max"] = run.textnorm._HASH_CACHE_CHARS
        resident["hash_memo_entries_at_end"] = len(run.textnorm._hash_cache)
        resident["hash_memo_chars_at_end"] = run.textnorm._hash_cache_chars

    record = {
        "kind": "s4-paired-measurement-run",
        "mode": "paired",
        "run_index": args.run_index,
        "label": args.label,
        "arm_mode": arm_mode,
        "started_at": started_at,
        "finished_at": _utc_stamp(),
        **revision_metadata(run.module_file, code_rev=args.code_rev, tree_dir=args.tree_dir),
        "harness": _harness_record(),
        "rss_supported": rss,
        "corpus": corpus_shape(run.store, run.driver),
        "probes": len(run.queries),
        "query_digest": run.query_digest,
        "repeats": _REPEATS,
        "samples_per_arm": len(samples) // len(arm_names),
        "samples_total": len(samples),
        "arm_order_schedule": schedule,
        "config": {
            "vector_top_k": top_k,
            "window": window,
            "lookahead_cap": lookahead_cap,
            "min_decay": hybrid_config.min_decay,
            "pin_min_decay": getattr(hybrid_config, "rescue_min_decay", None),
            "consolidated": False,
        },
        "embed_only": _latency_stats(run.embed_times),
        "counter_names": list(_COUNTER_NAMES),
        "timed_counter_delta": {name: timed_after[name] - timed_before[name] for name in _COUNTER_NAMES},
        "rss": {
            "before_reads_ws_mb": round(rss_ws_base, 1),
            "after_warm_ws_mb": round(rss_after_warm_ws, 1),
            "peak_ws_mb": round(peak_ws, 1),
            "after_ws_mb": round(rss_end_ws, 1),
            "peak_delta_from_before_reads_ws_mb": round(peak_ws - rss_ws_base, 1),
            "before_reads_private_mb": round(rss_private_base, 1),
            "after_warm_private_mb": round(rss_after_warm_private, 1),
            "peak_private_mb": round(peak_private, 1),
            "after_private_mb": round(rss_end_private, 1),
            "peak_delta_from_before_reads_private_mb": round(peak_private - rss_private_base, 1),
        },
        "resident_bounds": resident,
        "segment_names": list(SEGMENT_NAMES),
        "segments": summaries,
        "paired_segment_deltas": paired,
        "comparison": comparison,
        "budget": BUDGET,
        "source_path": args.source_path,
        "budget_pass": budget_pass,
        "notes": run_notes(rss=rss),
        "raw_per_arm_samples": samples,
    }
    out_path = _write_record(record, args.out)
    summary = {
        "run_index": args.run_index,
        "label": args.label,
        "arm_mode": arm_mode,
        "samples_per_arm": record["samples_per_arm"],
        "comparison": comparison,
        "budget_pass": budget_pass,
        "p50": {arm: summaries[arm]["recall_ms"]["p50_ms"] for arm in arm_names},
        "p95": {arm: summaries[arm]["recall_ms"]["p95_ms"] for arm in arm_names},
        "seam_p50": {arm: summaries[arm]["seam_ms"]["p50_ms"] for arm in arm_names},
        "out": str(out_path),
    }
    print(json.dumps(summary, indent=2))
    return 0


def mode_rss(args: argparse.Namespace) -> int:
    started_at = _utc_stamp()
    process_start_ws, process_start_private = ws_priv()
    run = prepare(args)
    instrument = StageInstrument()
    arm = args.arm
    instrument.arm = "branch" if arm == "branch" else "baseline"
    rss = rss_supported()
    sample_rss_peak = [0.0, 0.0]
    ws, private = ws_priv()
    sample_rss_peak[0] = ws
    sample_rss_peak[1] = private

    def now_rss() -> dict[str, float]:
        ws_now, private_now = ws_priv()
        sample_rss_peak[0] = max(sample_rss_peak[0], ws_now)
        sample_rss_peak[1] = max(sample_rss_peak[1], private_now)
        return {
            "ws_mb": round(ws_now, 1),
            "private_mb": round(private_now, 1),
            "peak_ws_mb": round(sample_rss_peak[0], 1),
            "peak_private_mb": round(sample_rss_peak[1], 1),
        }

    original_row_ids = getattr(run.store_cls, "_row_ids", None)
    rowid_build = {"count": 0, "ms": 0.0}
    try:
        install_stage_wrappers(
            instrument,
            store_cls=run.store_cls,
            retriever_cls=run.retriever_cls,
            cue_cls=run.cue_cls,
            assembler_cls=run.assembler_cls,
        )
        if original_row_ids is not None:

            def row_ids_wrapper(self_obj: Any) -> Any:
                before = getattr(self_obj, "_row_ids_cache", None)
                began = time.perf_counter()
                result = original_row_ids(self_obj)
                elapsed = (time.perf_counter() - began) * 1000.0
                after = getattr(self_obj, "_row_ids_cache", None)
                if after is not None and after is not before:
                    rowid_build["count"] += 1
                    rowid_build["ms"] += elapsed
                return result

            run.store_cls._row_ids = row_ids_wrapper
        after_setup = now_rss()
        cold_textnorm_ms = None
        if run.textnorm is not None and arm == "branch":
            began = time.perf_counter()
            run.textnorm.text_sha256("cold start normalization probe " + "x" * 256)
            cold_textnorm_ms = round((time.perf_counter() - began) * 1000.0, 3)
        after_textnorm = now_rss()
        cold_counter_before = _counters(run.driver_module)
        began = time.perf_counter()
        cold_payload = run.memory.recall(profile_id=run.profile_id, query=run.queries[0])
        cold_recall_ms = round((time.perf_counter() - began) * 1000.0, 3)
        after_cold = now_rss()
        cold_counter_after = _counters(run.driver_module)
        cold_memo = (
            {"entries": len(run.textnorm._hash_cache), "chars": run.textnorm._hash_cache_chars}
            if run.textnorm is not None
            else None
        )
        for query in run.queries:
            run.memory.recall(profile_id=run.profile_id, query=query)
            now_rss()
        after_warm = now_rss()
        after_warm_ws = after_warm["ws_mb"]
        after_warm_private = after_warm["private_mb"]
        steady_times: list[float] = []
        for _ in range(_REPEATS):
            for query in run.queries:
                began = time.perf_counter()
                run.memory.recall(profile_id=run.profile_id, query=query)
                steady_times.append((time.perf_counter() - began) * 1000.0)
                now_rss()
        after_steady = now_rss()
    finally:
        if original_row_ids is not None:
            run.store_cls._row_ids = original_row_ids
        instrument.unwrap()
        _close_run(run)

    ws_base = round(process_start_ws, 1)
    private_base = round(process_start_private, 1)
    peak_ws = round(sample_rss_peak[0], 1)
    peak_private = round(sample_rss_peak[1], 1)
    record: dict[str, Any] = {
        "kind": "s4-rss-cold-run",
        "mode": "rss",
        "run_index": args.run_index,
        "label": args.label,
        "arm": arm,
        "started_at": started_at,
        "finished_at": _utc_stamp(),
        **revision_metadata(run.module_file, code_rev=args.code_rev, tree_dir=args.tree_dir),
        "harness": _harness_record(),
        "rss_supported": rss,
        "corpus": None,
        "total_chunks": run.total_chunks,
        "probes": len(run.queries),
        "query_digest": run.query_digest,
        "repeats": _REPEATS,
        "cold": {
            "textnorm_first_call_ms": cold_textnorm_ms,
            "row_address_map_build_count": rowid_build["count"],
            "row_address_map_build_ms": round(rowid_build["ms"], 3),
            "first_recall_ms": cold_recall_ms,
            "cold_memo_after": cold_memo,
            "cold_counter_delta": {
                name: cold_counter_after[name] - cold_counter_before[name] for name in cold_counter_before
            },
            "cold_entries": len(cold_payload["memory"]["entries"]),
        },
        "rss": {
            "process_start_ws_mb": ws_base,
            "process_start_private_mb": private_base,
            "after_setup": after_setup,
            "after_textnorm": after_textnorm,
            "after_cold": after_cold,
            "after_warm": after_warm,
            "after_steady": after_steady,
            "peak_ws_mb": peak_ws,
            "peak_private_mb": peak_private,
            "peak_delta_from_process_start_ws_mb": round(peak_ws - ws_base, 1),
            "peak_delta_from_process_start_private_mb": round(peak_private - private_base, 1),
            "steady_peak_delta_from_after_warm_ws_mb": round(peak_ws - after_warm_ws, 1),
            "steady_peak_delta_from_after_warm_private_mb": round(peak_private - after_warm_private, 1),
        },
        "resident_bounds": {
            **_row_map_bounds(run.driver_module),
            "hash_memo_entries_max": getattr(run.textnorm, "_HASH_CACHE_ENTRIES", None)
            if run.textnorm
            else None,
            "hash_memo_chars_max": getattr(run.textnorm, "_HASH_CACHE_CHARS", None) if run.textnorm else None,
            "hash_memo_entries_end": len(run.textnorm._hash_cache) if run.textnorm else None,
            "hash_memo_chars_end": run.textnorm._hash_cache_chars if run.textnorm else None,
        },
        "steady_recall_ms": stats(steady_times),
        "budget": BUDGET,
        "source_path": args.source_path,
        "notes": run_notes(rss=rss),
    }
    try:
        fresh = run.store_cls(uri=run.home / "chunks.lance", dimensions=1024)
        record["corpus"] = corpus_shape(fresh, fresh)
    except Exception as exc:
        record["corpus"] = {"error": str(exc)}
    _write_record(record, args.out)
    print(json.dumps(record, indent=2))
    return 0


def mode_cost(args: argparse.Namespace) -> int:
    started_at = _utc_stamp()
    run = prepare(args)
    from mnemoseed_local.storage.ports import ChunkFilter

    embed_cache = {query: run.stores.embed.embed(query) for query in run.queries[:6]}
    flt = ChunkFilter(profile_id=run.profile_id, min_decay=0.4, pin_min_decay=0.15, consolidated=False)
    map_build_ms = None
    map_entries = 0
    if hasattr(run.store_cls, "_row_ids"):
        run.driver._row_ids_cache = None
        began = time.perf_counter()
        mapping = run.driver._row_ids()
        map_build_ms = round((time.perf_counter() - began) * 1000.0, 3)
        map_entries = len(mapping)
    real_dedup = getattr(run.store_cls, "_dedup_candidates", None)
    has_dedup = real_dedup is not None
    real_limit = getattr(run.driver_module, "_ROW_ID_CACHE_LIMIT", None)

    def search_times(patched_dedup: Any = "real", limit: int | None = None) -> dict[str, float | int]:
        if has_dedup:
            run.store_cls._dedup_candidates = real_dedup if patched_dedup == "real" else patched_dedup
            if limit is not None and hasattr(run.driver_module, "_ROW_ID_CACHE_LIMIT"):
                run.driver_module._ROW_ID_CACHE_LIMIT = limit
        times: list[float] = []
        try:
            if hasattr(run.driver, "_row_ids_cache"):
                run.driver._row_ids_cache = None
            for query in list(embed_cache.values())[:2]:
                run.driver.search(query.dense, query.sparse, flt, 20)
            for _ in range(3):
                for query in embed_cache.values():
                    began = time.perf_counter()
                    run.driver.search(query.dense, query.sparse, flt, 20)
                    times.append((time.perf_counter() - began) * 1000.0)
        finally:
            if has_dedup:
                run.store_cls._dedup_candidates = real_dedup
            if (
                limit is not None
                and hasattr(run.driver_module, "_ROW_ID_CACHE_LIMIT")
                and real_limit is not None
            ):
                run.driver_module._ROW_ID_CACHE_LIMIT = real_limit
        return stats(times)

    arms: dict[str, Any] = {}
    rss = rss_supported()
    try:
        if has_dedup:
            run.driver._row_ids_cache = None
            arms["dedup_map"] = search_times()
            run.driver._row_ids_cache = None
            arms["dedup_fallback_over_limit"] = search_times(limit=0)
            arms["dedup_disabled"] = search_times(
                patched_dedup=lambda self_obj, admitted, window: admitted[:window]
            )
        else:
            arms["main"] = search_times()
        record: dict[str, Any] = {
            "kind": "s4-cost-model",
            "mode": "cost",
            "started_at": started_at,
            "finished_at": _utc_stamp(),
            **revision_metadata(run.module_file, code_rev=args.code_rev, tree_dir=args.tree_dir),
            "harness": _harness_record(),
            "rss_supported": rss,
            "corpus": None,
            "probes": len(embed_cache),
            "row_address_map_build_ms": map_build_ms,
            "row_address_map_entries": map_entries,
            **_row_map_bounds(run.driver_module),
            "hash_memo_entries_max": getattr(run.textnorm, "_HASH_CACHE_ENTRIES", None)
            if run.textnorm
            else None,
            "hash_memo_chars_max": getattr(run.textnorm, "_HASH_CACHE_CHARS", None) if run.textnorm else None,
            "search_arms": arms,
            "notes": [
                "row-address map rebuilds only when table.version changes (local write/rewrite or "
                "compaction); the cache hit path reads table.version only",
                "fallback path = filtered chunk_id -> _rowid lookup then take_row_ids on chunk_id+text",
                "50 ms seam evidence applies to the 21,894-row shape only; not an S5 trigger input",
                *run_notes(rss=rss),
            ],
        }
        try:
            record["corpus"] = corpus_shape(run.driver, run.driver)
        except Exception as exc:
            record["corpus"] = {"error": str(exc)}
    finally:
        _close_run(run)
    _write_record(record, args.out)
    print(json.dumps(record, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="S4 dedup measurement harness (eval only)")
    parser.add_argument("--mode", choices=("paired", "rss", "cost"), required=True)
    parser.add_argument(
        "--home",
        required=True,
        help="corpus-copy home (never a frozen or installed home)",
    )
    parser.add_argument("--out", required=True)
    parser.add_argument("--port", type=int, default=0, help="config baseurl loopback port (never 7788)")
    parser.add_argument("--run-index", type=int, default=1)
    parser.add_argument("--label", default="worktree")
    parser.add_argument("--tree-dir", default=None, help="optional override for the reported tree head")
    parser.add_argument(
        "--source-path",
        default=None,
        help="source root holding mnemoseed_local; must match the loaded package source root",
    )
    parser.add_argument("--code-rev", default=None, help="caller-asserted revision")
    parser.add_argument("--arm-mode", choices=("interleaved", "main"), default="interleaved")
    parser.add_argument("--arm", choices=("branch", "baseline", "main"), default="branch")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mode == "paired":
        return mode_paired(args)
    if args.mode == "rss":
        return mode_rss(args)
    return mode_cost(args)


if __name__ == "__main__":
    raise SystemExit(main())

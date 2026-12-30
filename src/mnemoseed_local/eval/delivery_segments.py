"""Route-interior delivery and hydration segments on the explicit recall route.

Sibling eval instruments own their slices of the same route: ``corpus_latency_profile``
times the route stages over six probes, ``latency_drilldown`` times the route stages
as isolated legs, and ``read_path_stages`` prices the storage kernel steps. This
instrument owns the route interior: the delivery and hydration segments inside
``MemoryService.recall`` over twelve probes by five repeats (12x5) on a copied corpus
home. Any future route instrument must reuse this one or stay slice-scoped.

Every segment is measured in process with transient wrappers installed per recall and
restored in ``finally``, so no timing hook survives into product code. Route siblings are
exclusive and are never summed with their overlapping children: ``retrieve_total`` is the
parent of the concurrent vector and graph tracks plus the merge, and ``assemble_total`` is
the parent of ``assemble_profile_count`` plus the derived ``assemble_core``.

Command line: ``python -m mnemoseed_local.eval.delivery_segments arm --home <copy> --out
<artifacts>``; ``paired`` runs the alternating schedule and ``summary`` aggregates arm
artifacts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from mnemoseed_local.eval.bridge_sweep import SweepRig, _config_toml, _latency_stats
from mnemoseed_local.eval.corpus_baseline import (
    _PROFILE_ID,
    _chunk_epoch,
    _home_scope,
    _page_all,
    _plan_probes,
    _recency_cuts,
    _require_copy_home,
    _require_manifest_root,
    _stage_models,
)
from mnemoseed_local.eval.corpus_latency_profile import _clean_boot_artifacts
from mnemoseed_local.eval.read_path_parity import code_rev, repository_eval_trees
from mnemoseed_local.eval.realcorpus_recall.corpus import (
    copy_corpus,
    restore_writable_state,
    snapshot_pristine,
)
from mnemoseed_local.eval.recall_harness import _LOOPBACK_HOST, _spare_loopback_port
from mnemoseed_local.retrieve import assemble as assemble_module
from mnemoseed_local.retrieve import hybrid as hybrid_module
from mnemoseed_local.retrieve.assemble import AssembleConfig, Assembler
from mnemoseed_local.retrieve.hybrid import HybridConfig
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore

SCHEMA_VERSION = 1
SEED = 20261127
PROBES = 12
REPEATS = 5
WARMUP_PASSES = 1
PAIRS = 3
RESERVED_PORT = 7788

_REPO_EVAL_TREE = Path(__file__).resolve().parents[3] / "eval"

ROUTE_SIBLINGS: tuple[str, ...] = (
    "cue_extract",
    "retrieve_total",
    "assemble_total",
    "record_hits",
    "record_served",
    "serve_id",
    "index_residue",
    "payload_rest",
)
_EXCLUSIVE_ROUTE_SIBLINGS: tuple[str, ...] = ROUTE_SIBLINGS[:-1]
RETRIEVE_CHILDREN: tuple[str, ...] = ("vector_track", "graph_track", "merge")
CANDIDATE_SEGMENTS: tuple[str, ...] = ("view_shadow", "hit_cue_overlap", "hit_temporal", "embed_default")
ASSEMBLE_CHILDREN: tuple[str, ...] = ("assemble_profile_count", "assemble_core")
ASSEMBLE_CORE_PARTS: tuple[str, ...] = (
    "assemble_pool_state",
    "assemble_dedup",
    "assemble_estimate",
    "assemble_select",
    "assemble_probe",
    "assemble_read_conflict",
    "assemble_entry",
)
FIXED_ASSEMBLE_SEGMENTS: tuple[str, ...] = ("assemble_profile_count",)
EXCLUDED_FROM_COMPARISON: tuple[str, ...] = ("embed_default",)

SEGMENTS: tuple[str, ...] = (
    "route_ms",
    *ROUTE_SIBLINGS,
    *RETRIEVE_CHILDREN,
    *CANDIDATE_SEGMENTS,
    *ASSEMBLE_CHILDREN,
    *ASSEMBLE_CORE_PARTS,
)

INSTRUMENTED_SEGMENTS: tuple[str, ...] = tuple(
    name for name in SEGMENTS if name not in {"route_ms", "payload_rest", "assemble_core"}
)

SEGMENT_PARENTS: dict[str, str | None] = {
    "route_ms": None,
    "cue_extract": "route_ms",
    "retrieve_total": "route_ms",
    "assemble_total": "route_ms",
    "record_hits": "route_ms",
    "record_served": "route_ms",
    "serve_id": "route_ms",
    "index_residue": "route_ms",
    "payload_rest": "route_ms",
    "vector_track": "retrieve_total",
    "graph_track": "retrieve_total",
    "merge": "retrieve_total",
    "view_shadow": "vector_track",
    "hit_cue_overlap": "vector_track",
    "hit_temporal": "vector_track",
    "embed_default": "vector_track",
    "assemble_profile_count": "assemble_total",
    "assemble_core": "assemble_total",
    "assemble_pool_state": "assemble_core",
    "assemble_dedup": "assemble_core",
    "assemble_estimate": "assemble_core",
    "assemble_select": "assemble_core",
    "assemble_probe": "assemble_core",
    "assemble_read_conflict": "assemble_core",
    "assemble_entry": "assemble_core",
}

DISCLOSURES: tuple[str, ...] = (
    "recall runs in process on the live daemon state of the copy, so route_ms carries no HTTP "
    "round trip or response parse.",
    "recall reinforces and appends served rows on the copy, so decay weights, last_reinforced "
    "stamps and the consumption ledger drift while the run proceeds.",
    "the frozen corpus home is copied to temporary working and pristine paths named in the arm "
    "record and never booted; the working copy is restored from its pristine snapshot before each "
    "arm run and cleanup of both temporary paths is left to the orchestrator.",
    "the embedder is pre-embedded once per query and swapped for a cache lookup in both arms; "
    "embed_default is disclosed and excluded from comparison.",
    "index_residue is served behind a TTL cache; its recompute outliers stay in the judged "
    "statistic (all samples) and a recompute-free view is reported secondarily.",
    "cold_start is the first recall of the warm-up pass across probes (face, row map, residue "
    "cache) and is excluded from every statistic.",
    "view_shadow sums RecallVectorView._enriched per-hit lexical shadow enrichment only (the inner "
    "vector search stays in vector_track); hit_cue_overlap and hit_temporal are summed over their "
    "calls; cue_extract counts only the route's own single extraction.",
    "assemble_core is derived as assemble_total minus assemble_profile_count; overlapping "
    "children are never summed as siblings.",
    "the model cache is staged read-only from the installed runtime; the configured base URL "
    "names a spare loopback port (never 7788) only for the config file and no HTTP socket is "
    "opened; port 7788 and the installed runtime are never touched.",
    "rss records the process peak working set, current private/pagefile bytes and, where reported "
    "(Windows PeakPagefileUsage), peak private bytes after the timed loop (cold start included); "
    "the pre-registered memory bound judges peak working set and current private bytes; an "
    "unsupported probe reports supported=false with null fields.",
    "the explain route is not covered because it does not call the profile chunk count.",
)


@dataclass
class _Collector:
    lock: threading.Lock = field(default_factory=threading.Lock)
    totals_ms: dict[str, float] = field(default_factory=lambda: dict.fromkeys(INSTRUMENTED_SEGMENTS, 0.0))
    calls: dict[str, int] = field(default_factory=lambda: dict.fromkeys(INSTRUMENTED_SEGMENTS, 0))
    view_hits: int = 0
    served_entries: int = 0
    candidate_hits: int = 0
    residue_recomputed: bool = False

    def record(self, segment: str, elapsed_ms: float) -> None:
        with self.lock:
            self.totals_ms[segment] = self.totals_ms.get(segment, 0.0) + elapsed_ms
            self.calls[segment] = self.calls.get(segment, 0) + 1


@dataclass
class _Patch:
    target: Any
    name: str
    raw: Any
    had_own: bool

    def restore(self) -> None:
        if self.had_own:
            setattr(self.target, self.name, self.raw)
            return
        payload = getattr(self.target, "__dict__", None)
        if isinstance(payload, dict) and self.name in payload:
            delattr(self.target, self.name)


def _install(target: Any, name: str, wrapper: Callable[..., Any]) -> _Patch:
    payload = getattr(target, "__dict__", None)
    had_own = isinstance(payload, Mapping) and name in payload
    raw = payload.get(name) if isinstance(payload, Mapping) and had_own else None
    replacement: Any = wrapper
    if isinstance(target, type) and isinstance(raw, staticmethod):
        replacement = staticmethod(wrapper)
    setattr(target, name, replacement)
    return _Patch(target=target, name=name, raw=raw, had_own=had_own)


def _note_view_hits(collector: _Collector, result: Any) -> None:
    del result
    with collector.lock:
        collector.view_hits += 1


def _note_candidate_hits(collector: _Collector, result: Any) -> None:
    candidates = getattr(result, "candidates", ())
    count = len(candidates) if isinstance(candidates, list) else 0
    with collector.lock:
        collector.candidate_hits += count


def _note_served_entries(collector: _Collector, result: Any) -> None:
    entries = getattr(result, "entries", ())
    count = len(entries) if isinstance(entries, (list, tuple)) else 0
    with collector.lock:
        collector.served_entries += count


def _note_residue(collector: _Collector, result: Any) -> None:
    cached = result.get("cached") if isinstance(result, Mapping) else None
    with collector.lock:
        collector.residue_recomputed = collector.residue_recomputed or not bool(cached)


def _wrap_call(
    original: Callable[..., Any],
    collector: _Collector,
    segment: str,
    *,
    on_result: Callable[[_Collector, Any], None] | None = None,
) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        result: Any = None
        try:
            result = original(*args, **kwargs)
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            collector.record(segment, elapsed_ms)
        if on_result is not None:
            on_result(collector, result)
        return result

    return wrapper


@contextmanager
def _installed_wrappers(service: Any, collector: _Collector) -> Iterator[None]:
    cues = service._cues
    retriever = service._retriever
    recall_view = service._recall_view
    stores = service._stores
    embed = stores.embed
    meta = stores.meta
    patches: list[_Patch] = []
    try:

        def add(target: Any, name: str, wrapper: Callable[..., Any]) -> None:
            patches.append(_install(target, name, wrapper))

        add(cues, "extract", _wrap_call(cues.extract, collector, "cue_extract"))
        add(
            retriever,
            "recall",
            _wrap_call(
                retriever.recall,
                collector,
                "retrieve_total",
                on_result=_note_candidate_hits,
            ),
        )
        add(
            retriever,
            "_vector_track",
            _wrap_call(retriever._vector_track, collector, "vector_track"),
        )
        add(
            retriever,
            "_graph_track",
            _wrap_call(retriever._graph_track, collector, "graph_track"),
        )
        add(
            hybrid_module,
            "_merge",
            _wrap_call(hybrid_module._merge, collector, "merge"),
        )
        add(
            recall_view,
            "_enriched",
            _wrap_call(
                recall_view._enriched,
                collector,
                "view_shadow",
                on_result=_note_view_hits,
            ),
        )
        add(
            hybrid_module,
            "_chunk_cue_overlap",
            _wrap_call(hybrid_module._chunk_cue_overlap, collector, "hit_cue_overlap"),
        )
        add(
            hybrid_module,
            "evaluate_temporal",
            _wrap_call(hybrid_module.evaluate_temporal, collector, "hit_temporal"),
        )
        add(
            embed,
            "embed",
            _wrap_call(embed.embed, collector, "embed_default"),
        )
        add(
            Assembler,
            "assemble",
            _wrap_call(
                Assembler.assemble,
                collector,
                "assemble_total",
                on_result=_note_served_entries,
            ),
        )
        add(
            Assembler,
            "_dedup_exact",
            _wrap_call(Assembler._dedup_exact, collector, "assemble_dedup"),
        )
        add(
            Assembler,
            "_profile_chunk_count",
            _wrap_call(Assembler._profile_chunk_count, collector, "assemble_profile_count"),
        )
        add(
            Assembler,
            "_select",
            _wrap_call(Assembler._select, collector, "assemble_select"),
        )
        add(
            Assembler,
            "_probe",
            _wrap_call(Assembler._probe, collector, "assemble_probe"),
        )
        add(
            Assembler,
            "_read_conflict_pairs",
            _wrap_call(Assembler._read_conflict_pairs, collector, "assemble_read_conflict"),
        )
        add(
            Assembler,
            "_entry",
            _wrap_call(Assembler._entry, collector, "assemble_entry"),
        )
        add(
            assemble_module,
            "estimate_tokens",
            _wrap_call(assemble_module.estimate_tokens, collector, "assemble_estimate"),
        )
        add(
            meta,
            "pool_state",
            _wrap_call(meta.pool_state, collector, "assemble_pool_state"),
        )
        add(
            service,
            "_record_hits",
            _wrap_call(service._record_hits, collector, "record_hits"),
        )
        add(
            service,
            "_record_served",
            _wrap_call(service._record_served, collector, "record_served"),
        )
        add(
            service,
            "_next_serve_id",
            _wrap_call(service._next_serve_id, collector, "serve_id"),
        )
        add(
            service,
            "_index_residue",
            _wrap_call(
                service._index_residue,
                collector,
                "index_residue",
                on_result=_note_residue,
            ),
        )
        yield
    finally:
        for patch in reversed(patches):
            patch.restore()


def _finalize_sample(
    collector: _Collector,
    route_ms: float,
    *,
    probe_id: str,
    family: str,
    repeat: int | None,
) -> dict[str, Any]:
    with collector.lock:
        totals = dict(collector.totals_ms)
        calls = dict(collector.calls)
        view_hits = collector.view_hits
        served_entries = collector.served_entries
        candidate_hits = collector.candidate_hits
        residue_recomputed = collector.residue_recomputed
    totals["route_ms"] = route_ms
    totals["assemble_core"] = float(totals.get("assemble_total", 0.0)) - float(
        totals.get("assemble_profile_count", 0.0)
    )
    totals["payload_rest"] = route_ms - sum(
        float(totals.get(segment, 0.0)) for segment in _EXCLUSIVE_ROUTE_SIBLINGS
    )
    segments = {segment: float(totals.get(segment, 0.0)) for segment in SEGMENTS}
    return {
        "probe_id": probe_id,
        "family": family,
        "repeat": repeat,
        "route_ms": route_ms,
        "served_entries": served_entries,
        "candidate_hits": candidate_hits,
        "cue_extract_calls": calls.get("cue_extract", 0),
        "view_hits": view_hits,
        "hit_cue_overlap_calls": calls.get("hit_cue_overlap", 0),
        "hit_temporal_calls": calls.get("hit_temporal", 0),
        "residue_recomputed": residue_recomputed,
        "segments_ms": segments,
        "calls": {segment: calls[segment] for segment in sorted(calls)},
    }


def measure_recall(
    service: Any,
    query: str,
    *,
    probe_id: str,
    family: str,
    repeat: int | None = None,
) -> dict[str, Any]:
    """One explicit recall with every transient wrapper installed and restored."""
    collector = _Collector()
    with _installed_wrappers(service, collector):
        started = time.perf_counter()
        payload = service.recall(profile_id=_PROFILE_ID, query=query)
        route_ms = (time.perf_counter() - started) * 1000.0
    with collector.lock:
        cue_calls = collector.calls.get("cue_extract", 0)
        residue_calls = collector.calls.get("index_residue", 0)
    if cue_calls != 1:
        raise RuntimeError(f"cue_extract self-check failed: expected 1 route cue extraction, got {cue_calls}")
    if residue_calls != 1:
        raise RuntimeError(
            f"index_residue self-check failed: expected 1 route residue call, got {residue_calls}"
        )
    sample = _finalize_sample(collector, route_ms, probe_id=probe_id, family=family, repeat=repeat)
    if sample["served_entries"] == 0 and isinstance(payload, Mapping):
        memory = payload.get("memory") if "memory" in payload else payload
        if isinstance(memory, Mapping):
            entries = memory.get("entries")
            if isinstance(entries, list):
                sample["served_entries"] = len(entries)
    return sample


def _sample_segment(sample: Mapping[str, Any], segment: str) -> float:
    segments = sample.get("segments_ms")
    if isinstance(segments, Mapping):
        return float(segments.get(segment, 0.0))
    return 0.0


def aggregate_segments(samples: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per-segment latency statistics over every measured sample."""
    result: dict[str, dict[str, Any]] = {}
    for segment in SEGMENTS:
        values = [_sample_segment(sample, segment) for sample in samples]
        result[segment] = _latency_stats(values)
    return result


def residue_block(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Residue tagging: judged statistic stays all samples; free view is secondary."""
    recomputed = [sample for sample in samples if bool(sample.get("residue_recomputed"))]
    free = [sample for sample in samples if not bool(sample.get("residue_recomputed"))]
    free_segments = {
        segment: _latency_stats([_sample_segment(sample, segment) for sample in free]) for segment in SEGMENTS
    }
    return {
        "judged_statistic": "all_samples_no_exclusion",
        "all_samples": len(samples),
        "recomputed_samples": len(recomputed),
        "recompute_free_samples": len(free),
        "recompute_free_segments": free_segments,
    }


def per_served_block(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Per-served ratios and the fixed-versus-delivery split for assembly."""
    served_values: list[float] = []
    delivery_values: list[float] = []
    ratios: dict[str, list[float]] = {segment: [] for segment in SEGMENTS}
    for sample in samples:
        served = int(sample.get("served_entries", 0))
        denominator = max(1, served)
        served_values.append(float(served))
        for segment in SEGMENTS:
            ratios[segment].append(_sample_segment(sample, segment) / denominator)
        fixed_ms = sum(_sample_segment(sample, segment) for segment in FIXED_ASSEMBLE_SEGMENTS)
        delivery_values.append((_sample_segment(sample, "assemble_total") - fixed_ms) / denominator)
    return {
        "served_entries": _latency_stats(served_values),
        "delivery_per_served_entry_ms": _latency_stats(delivery_values),
        "segment_ratio": {segment: _latency_stats(values) for segment, values in ratios.items()},
    }


def refuse_port(port: int) -> int:
    """Refuse the installed runtime's port."""
    if int(port) == RESERVED_PORT:
        raise RuntimeError(
            f"refusing port {RESERVED_PORT}: the installed runtime's port is never used by eval instruments"
        )
    return int(port)


def _spare_port() -> int:
    for _ in range(16):
        port = _spare_loopback_port()
        if int(port) != RESERVED_PORT:
            return int(port)
    raise RuntimeError(
        f"refusing port {RESERVED_PORT}: the loopback allocator kept returning the reserved port"
    )


def _resolve_port(port: int | None) -> int:
    if port is None:
        return _spare_port()
    return refuse_port(int(port))


def _repository_eval_trees() -> list[Path]:
    return [Path(tree).resolve() for tree in repository_eval_trees()]


def frozen_corpus_source() -> Path:
    """The frozen corpus copy source in any checkout of this repository."""
    for tree in _repository_eval_trees():
        candidate = tree / "corpus-baseline-home"
        if candidate.is_dir():
            return candidate
    return _REPO_EVAL_TREE / "corpus-baseline-home"


def refuse_home(home: Path) -> Path:
    """Refuse the installed runtime and the repository eval trees as a measured home."""
    _require_copy_home(home)
    resolved = Path(home).resolve()
    installed = (Path.home() / ".mnemoseed-local").resolve()
    if resolved == installed or resolved.is_relative_to(installed):
        raise RuntimeError(f"refusing to measure {resolved}: that is the installed runtime")
    for tree in _repository_eval_trees():
        if resolved == tree or resolved.is_relative_to(tree):
            raise RuntimeError(
                f"refusing to measure {resolved}: it is inside the repository's own eval tree "
                f"({tree}); copy the home out of the tree first"
            )
    return resolved


def refuse_source(source: Path) -> Path:
    """Refuse copying from the installed runtime; the repository eval tree is copy-only."""
    resolved = Path(source).resolve()
    installed = (Path.home() / ".mnemoseed-local").resolve()
    if resolved == installed or resolved.is_relative_to(installed):
        raise RuntimeError(f"refusing to copy from {resolved}: that is the installed runtime")
    if not resolved.is_dir():
        raise RuntimeError(f"refusing to copy from {resolved}: not a directory")
    return resolved


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")


def harness_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _query_digest(probes: Sequence[Any]) -> str:
    rows = [
        [
            str(probe.probe_id),
            str(probe.family),
            hashlib.sha256(str(probe.query).encode("utf-8")).hexdigest(),
        ]
        for probe in probes
    ]
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _probe_plan(probes: Sequence[Any]) -> list[dict[str, Any]]:
    return [
        {
            "probe_id": str(probe.probe_id),
            "family": str(probe.family),
            "source_chunk_id": getattr(probe, "source_chunk_id", None),
            "query_digest": hashlib.sha256(str(probe.query).encode("utf-8")).hexdigest(),
        }
        for probe in probes
    ]


def config_block(service: Any) -> dict[str, Any]:
    assembler = getattr(service, "_assembler", None)
    assemble_config = getattr(assembler, "config", None)
    if assemble_config is None:
        assemble_config = AssembleConfig()
    retriever = getattr(service, "_retriever", None)
    retriever_config = getattr(retriever, "config", None)
    if retriever_config is None:
        retriever_config = HybridConfig()
    return {
        "top_k": int(assemble_config.top_k),
        "budget_tokens": int(assemble_config.budget_tokens),
        "vector_top_k": int(retriever_config.vector_top_k),
        "min_decay": float(retriever_config.min_decay),
        "min_similarity": float(retriever_config.min_similarity),
    }


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def copy_shape(stores: Any, *, rows: int) -> dict[str, Any]:
    """The copy's physical store shape, read before the measured run."""
    driver = getattr(stores, "vector", None)
    for _ in range(4):
        inner = getattr(driver, "inner", None)
        if inner is None or inner is driver:
            break
        driver = inner
    measure: Any = None
    measure_fn = getattr(driver, "measure_maintenance", None)
    if callable(measure_fn):
        measure = measure_fn()
    table = getattr(driver, "_table", None)
    return {
        "rows": int(rows),
        "table_version": _int_or_none(getattr(table, "version", None)),
        "live_fragments": _int_or_none(getattr(measure, "live_fragments", None)),
        "tombstones_served": _int_or_none(getattr(measure, "live_deleted_rows", None)),
        "tombstones_all": _int_or_none(getattr(measure, "deleted_rows_all_files", None)),
        "live_bytes": _int_or_none(getattr(measure, "live_bytes", None)),
    }


def _linux_process_memory() -> tuple[int | None, int | None, int | None]:
    try:
        text = Path("/proc/self/status").read_text(encoding="utf-8")
    except OSError:
        return None, None, None
    values: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in {"VmHWM:", "VmRSS:"}:
            try:
                values[parts[0]] = int(parts[1]) * 1024
            except ValueError:
                continue
    return values.get("VmHWM:"), values.get("VmRSS:"), None


def _windows_process_memory() -> tuple[int | None, int | None, int | None]:
    import ctypes

    class _ProcessMemoryCountersEx(ctypes.Structure):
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
        PeakWorkingSetSize: int
        PagefileUsage: int
        PeakPagefileUsage: int

    try:
        counters = _ProcessMemoryCountersEx()
        counters.cb = ctypes.sizeof(_ProcessMemoryCountersEx)
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_ProcessMemoryCountersEx),
            ctypes.c_ulong,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        ok = psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
        if not ok:
            return None, None, None
        return (
            int(counters.PeakWorkingSetSize),
            int(counters.PagefileUsage),
            int(counters.PeakPagefileUsage),
        )
    except AttributeError, OSError, ValueError:
        return None, None, None


def _rss_probe() -> tuple[str | None, int | None, int | None, int | None]:
    if os.name == "nt":
        peak, private, peak_private = _windows_process_memory()
        return "windows_getprocessmemoryinfo", peak, private, peak_private
    if sys.platform.startswith("linux"):
        peak, private, peak_private = _linux_process_memory()
        return "linux_proc_status", peak, private, peak_private
    return None, None, None, None


def process_rss() -> dict[str, Any]:
    """Process peak working set and private bytes; unsupported yields null fields."""
    source, peak, private, peak_private = _rss_probe()
    if peak is None and private is None:
        return {
            "supported": False,
            "peak_working_set_bytes": None,
            "private_bytes": None,
            "peak_private_bytes": None,
            "source": None,
        }
    return {
        "supported": True,
        "peak_working_set_bytes": peak,
        "private_bytes": private,
        "peak_private_bytes": peak_private,
        "source": source,
    }


def _free_ram_bytes() -> int | None:
    try:
        if os.name == "nt":
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
                dwLength: int
                ullAvailPhys: int

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullAvailPhys)
            return None
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
    except AttributeError, OSError, ValueError:
        return None
    for line in meminfo.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                return int(parts[1]) * 1024
    return None


def _windows_load_percentage() -> float | None:
    import ctypes

    class _FileTime(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", ctypes.c_ulong),
            ("dwHighDateTime", ctypes.c_ulong),
        ]
        dwLowDateTime: int
        dwHighDateTime: int

    def _value(item: _FileTime) -> int:
        return (item.dwHighDateTime << 32) | item.dwLowDateTime

    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

        def _sample() -> tuple[int, int, int]:
            idle = _FileTime()
            kernel = _FileTime()
            user = _FileTime()
            ok = kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
            if not ok:
                raise OSError("GetSystemTimes failed")
            return _value(idle), _value(kernel), _value(user)

        idle_a, kernel_a, user_a = _sample()
        time.sleep(0.05)
        idle_b, kernel_b, user_b = _sample()
        idle_delta = idle_b - idle_a
        total_delta = (kernel_b - kernel_a) + (user_b - user_a)
        if total_delta <= 0:
            return None
        busy = total_delta - idle_delta
        return round(max(0.0, min(100.0, busy / total_delta * 100.0)), 2)
    except AttributeError, OSError, ValueError:
        return None


def _load_percentage() -> float | None:
    if os.name == "nt":
        return _windows_load_percentage()
    getloadavg = getattr(os, "getloadavg", None)
    if not callable(getloadavg):
        return None
    try:
        load = float(getloadavg()[0])
    except OSError, ValueError:
        return None
    return min(100.0, load / max(1, os.cpu_count() or 1) * 100.0)


def _concurrent_sessions() -> int | None:
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq opencode.exe", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if result.returncode != 0:
                return None
            lines = [line for line in result.stdout.splitlines() if "opencode" in line.lower()]
            return len(lines)
        result = subprocess.run(
            ["pgrep", "-c", "opencode"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode not in (0, 1):
            return None
        text = result.stdout.strip()
        return int(text) if text else 0
    except OSError, ValueError, subprocess.SubprocessError:
        return None


def load_block() -> dict[str, Any]:
    return {
        "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "concurrent_sessions": _concurrent_sessions(),
        "free_ram_bytes": _free_ram_bytes(),
        "load_percentage": _load_percentage(),
    }


@contextmanager
def _embed_cache(embed: Any, queries: Sequence[str]) -> Iterator[dict[str, Any]]:
    original = embed.embed
    cache: dict[str, Any] = {}
    for query in queries:
        cache[query] = original(query)
    stats: dict[str, Any] = {
        "swapped": True,
        "queries": len(queries),
        "unique_queries": len(cache),
        "hits": 0,
        "misses": 0,
    }

    def lookup(text: str) -> Any:
        if text not in cache:
            stats["misses"] = int(stats["misses"]) + 1
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            raise RuntimeError(f"embed cache miss for query digest {digest}")
        stats["hits"] = int(stats["hits"]) + 1
        return cache[text]

    payload = getattr(embed, "__dict__", None)
    had_own = isinstance(payload, Mapping) and "embed" in payload
    raw = payload.get("embed") if isinstance(payload, Mapping) and had_own else None
    embed.embed = lookup
    try:
        yield stats
    finally:
        if had_own:
            embed.embed = raw
        else:
            current = getattr(embed, "__dict__", None)
            if isinstance(current, Mapping) and "embed" in current:
                delattr(embed, "embed")


def _arm_record(
    *,
    home: Path,
    pristine: Path | None,
    port: int,
    arm: str,
    label: str,
    seed: int,
    probes: Sequence[Any],
    repeats: int,
    warmup_passes: int,
    config: Mapping[str, Any],
    shape: Mapping[str, Any],
    staging: Mapping[str, Any],
    cleaned: Sequence[str],
    embed_record: Mapping[str, Any],
    load: Mapping[str, Any],
    rss: Mapping[str, Any],
    cold_start: Mapping[str, Any] | None,
    samples: Sequence[Mapping[str, Any]],
    copy_info: Mapping[str, Any] | None,
    pair: int | None,
) -> dict[str, Any]:
    return {
        "kind": "delivery-segments-arm",
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now(),
        "arm": arm,
        "label": label,
        "pair": pair,
        "home": str(home),
        "pristine": str(pristine) if pristine is not None else None,
        "port": port,
        "code_rev": code_rev(),
        "harness_sha256": harness_sha256(),
        "seed": seed,
        "probes": len(probes),
        "repeats": repeats,
        "warmup_passes": warmup_passes,
        "warmup_recalls": warmup_passes * len(probes),
        "query_digest": _query_digest(probes),
        "probe_plan": _probe_plan(probes),
        "config": dict(config),
        "copy_shape": dict(shape),
        "copy": dict(copy_info) if copy_info is not None else None,
        "model_staging": dict(staging),
        "boot_artifacts_removed": list(cleaned),
        "embed_cache": dict(embed_record),
        "load": dict(load),
        "rss": dict(rss),
        "cold_start": dict(cold_start) if cold_start is not None else None,
        "samples": [dict(sample) for sample in samples],
        "segments": aggregate_segments(samples),
        "residue": residue_block(samples),
        "per_served": per_served_block(samples),
        "disclosures": list(DISCLOSURES),
    }


def _prepare_copy(
    source: Path,
    *,
    temp_root: Path | None = None,
) -> dict[str, Any]:
    resolved_source = refuse_source(source)
    copy = copy_corpus(resolved_source, temp_root=temp_root)
    home = copy.home
    pristine = snapshot_pristine(home, home.parent / "pristine")
    return {
        "source_home": str(copy.source_home),
        "home": str(home),
        "pristine": str(pristine),
        "file_count": copy.file_count,
        "total_bytes": copy.total_bytes,
        "elapsed_seconds": copy.elapsed_seconds,
    }


def _validated_pristine(pristine: Path, home: Path) -> Path:
    resolved_pristine = Path(pristine).resolve()
    resolved_home = Path(home).resolve()
    if not resolved_pristine.is_dir():
        raise RuntimeError(f"refusing pristine restore: {resolved_pristine} is not a directory")
    if resolved_pristine == resolved_home:
        raise RuntimeError(f"refusing pristine restore: {resolved_pristine} is the working home itself")
    return resolved_pristine


def run_arm(
    home: Path,
    *,
    arm: str,
    label: str | None = None,
    seed: int = SEED,
    probes: int = PROBES,
    repeats: int = REPEATS,
    warmup_passes: int = WARMUP_PASSES,
    pristine: Path | None = None,
    port: int | None = None,
    pair: int | None = None,
    copy_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one arm on a copied corpus home and return its full record."""
    resolved_home = refuse_home(home)
    resolved_port = _resolve_port(port)
    resolved_pristine = _validated_pristine(pristine, resolved_home) if pristine is not None else None
    if resolved_pristine is not None:
        restore_writable_state(resolved_pristine, resolved_home)
    load = load_block()
    cleaned = _clean_boot_artifacts(resolved_home)
    _require_manifest_root(resolved_home)
    staging = _stage_models(resolved_home)
    (resolved_home / "config.toml").write_text(
        _config_toml(resolved_home, f"http://{_LOOPBACK_HOST}:{resolved_port}"),
        encoding="utf-8",
    )
    rng = random.Random(seed)
    with _home_scope(resolved_home), SweepRig(resolved_home) as rig:
        state = rig.state
        service = state.memory
        store = cast(LanceDbEmbeddedStore, state.stores.vector)
        chunks = _page_all(store)
        epochs = [_chunk_epoch(chunk) for chunk in chunks]
        cuts = _recency_cuts(epochs)
        plan = _plan_probes(chunks, rng, cuts, probes=probes)
        planned = list(plan.probes)
        config = config_block(service)
        shape = copy_shape(state.stores, rows=len(chunks))
        cold_start: dict[str, Any] | None = None
        samples: list[dict[str, Any]] = []
        queries = [str(probe.query) for probe in planned]
        with _embed_cache(state.stores.embed, queries) as cache_stats:
            for pass_index in range(warmup_passes):
                for probe_index, probe in enumerate(planned):
                    sample = measure_recall(
                        service,
                        str(probe.query),
                        probe_id=str(probe.probe_id),
                        family=str(probe.family),
                        repeat=None,
                    )
                    if pass_index == 0 and probe_index == 0:
                        cold_start = sample
            for probe in planned:
                for repeat in range(repeats):
                    sample = measure_recall(
                        service,
                        str(probe.query),
                        probe_id=str(probe.probe_id),
                        family=str(probe.family),
                        repeat=repeat,
                    )
                    samples.append(sample)
            embed_record = dict(cache_stats)
        rss_record = process_rss()
    return _arm_record(
        home=resolved_home,
        pristine=resolved_pristine,
        port=resolved_port,
        arm=arm,
        label=label or arm,
        seed=seed,
        probes=planned,
        repeats=repeats,
        warmup_passes=warmup_passes,
        config=config,
        shape=shape,
        staging=staging,
        cleaned=cleaned,
        embed_record=embed_record,
        load=load,
        rss=rss_record,
        cold_start=cold_start,
        samples=samples,
        copy_info=copy_info,
        pair=pair,
    )


def build_schedule(pairs: int = PAIRS) -> list[tuple[str, str]]:
    """Alternating main/branch order; the first pair starts with main."""
    schedule: list[tuple[str, str]] = []
    for index in range(max(0, pairs)):
        if index % 2 == 0:
            schedule.append(("main", "branch"))
        else:
            schedule.append(("branch", "main"))
    return schedule


def build_arm_command(
    *,
    python: str,
    home: Path,
    pristine: Path,
    out: Path,
    arm: str,
    label: str,
    seed: int,
    probes: int,
    repeats: int,
    pair: int | None = None,
) -> list[str]:
    command = [
        python,
        "-m",
        "mnemoseed_local.eval.delivery_segments",
        "arm",
        "--home",
        str(home),
        "--pristine",
        str(pristine),
        "--out",
        str(out),
        "--arm",
        arm,
        "--label",
        label,
        "--seed",
        str(seed),
        "--probes",
        str(probes),
        "--repeats",
        str(repeats),
    ]
    if pair is not None:
        command.extend(["--pair", str(pair)])
    return command


def _run_arm_subprocess(command: Sequence[str], *, tree: Path | None) -> None:
    env = os.environ.copy()
    if tree is not None:
        source = str((Path(tree) / "src").resolve())
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = f"{source}{os.pathsep}{existing}" if existing else source
    try:
        result = subprocess.run(
            list(command),
            cwd=str(tree) if tree is not None else None,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise RuntimeError(f"arm subprocess failed to start: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"arm subprocess failed with exit {result.returncode}: {detail}")


def _write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_arm_artifact(record: Mapping[str, Any], out_dir: Path) -> Path:
    label = str(record.get("label", record.get("arm", "arm")))
    safe = label.replace("/", "_").replace("\\", "_")
    return _write_json(out_dir / f"arm-{safe}.json", record)


def _arm_meta(record: Mapping[str, Any], path: Path | None = None) -> dict[str, Any]:
    return {
        "label": record.get("label"),
        "arm": record.get("arm"),
        "pair": record.get("pair"),
        "path": str(path) if path is not None else None,
        "code_rev": record.get("code_rev"),
        "harness_sha256": record.get("harness_sha256"),
    }


def _arm_samples(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    samples = record.get("samples")
    if not isinstance(samples, list):
        return []
    return [sample for sample in samples if isinstance(sample, Mapping)]


def _segment_pair_stats(
    main_record: Mapping[str, Any],
    branch_record: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    main_stats = aggregate_segments(_arm_samples(main_record))
    branch_stats = aggregate_segments(_arm_samples(branch_record))
    rows: dict[str, dict[str, Any]] = {}
    for segment in SEGMENTS:
        main_row = main_stats[segment]
        branch_row = branch_stats[segment]
        main_p50 = float(main_row["p50_ms"])
        branch_p50 = float(branch_row["p50_ms"])
        main_p95 = float(main_row["p95_ms"])
        branch_p95 = float(branch_row["p95_ms"])
        rows[segment] = {
            "main": main_row,
            "branch": branch_row,
            "delta_p50_ms": branch_p50 - main_p50,
            "ratio_p50": branch_p50 / main_p50 if main_p50 else None,
            "delta_p95_ms": branch_p95 - main_p95,
            "ratio_p95": branch_p95 / main_p95 if main_p95 else None,
        }
    return rows


def summarize_arm_records(
    records: Sequence[Mapping[str, Any]],
    *,
    paths: Mapping[str, Path] | None = None,
) -> dict[str, Any]:
    """Aggregate arm records into per-pair comparisons and an overall summary."""
    arm_entries = [_arm_meta(record, (paths or {}).get(str(record.get("label")))) for record in records]
    grouped: dict[int, dict[str, Mapping[str, Any]]] = {}
    auxiliary: list[Mapping[str, Any]] = []
    for record in records:
        pair_value = record.get("pair")
        if pair_value is None:
            auxiliary.append(record)
            continue
        pair_index = int(pair_value)
        arm_name = str(record.get("arm"))
        pair_arms = grouped.setdefault(pair_index, {})
        if arm_name in pair_arms:
            raise RuntimeError(
                f"duplicate arm record for pair {pair_index}: arm {arm_name!r} appears more than once"
            )
        pair_arms[arm_name] = record
    per_pair: list[dict[str, Any]] = []
    main_samples: list[Mapping[str, Any]] = []
    branch_samples: list[Mapping[str, Any]] = []
    for pair_index in sorted(grouped):
        pair_arms = grouped[pair_index]
        if set(pair_arms) != {"main", "branch"}:
            raise RuntimeError(
                f"pair {pair_index} has arms {sorted(pair_arms)}: expected exactly ['branch', 'main']"
            )
        main_record = pair_arms["main"]
        branch_record = pair_arms["branch"]
        main_samples.extend(_arm_samples(main_record))
        branch_samples.extend(_arm_samples(branch_record))
        per_pair.append(
            {
                "pair": pair_index,
                "main": _arm_meta(main_record, (paths or {}).get(str(main_record.get("label")))),
                "branch": _arm_meta(branch_record, (paths or {}).get(str(branch_record.get("label")))),
                "segments": _segment_pair_stats(main_record, branch_record),
            }
        )
    aggregate: dict[str, Any] = {
        "main": aggregate_segments(main_samples) if main_samples else {},
        "branch": aggregate_segments(branch_samples) if branch_samples else {},
    }
    pairs_aggregate: dict[str, dict[str, float | None]] = {}
    for segment in SEGMENTS:
        deltas_p50 = [float(pair["segments"][segment]["delta_p50_ms"]) for pair in per_pair]
        deltas_p95 = [float(pair["segments"][segment]["delta_p95_ms"]) for pair in per_pair]
        pairs_aggregate[segment] = {
            "median_delta_p50_ms": _median_or_none(deltas_p50),
            "median_delta_p95_ms": _median_or_none(deltas_p95),
        }
    aggregate["pairs"] = pairs_aggregate
    return {
        "kind": "delivery-segments-summary",
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now(),
        "pairs": len(per_pair),
        "per_pair": per_pair,
        "aggregate": aggregate,
        "arms": arm_entries,
        "auxiliary": [_arm_meta(record) for record in auxiliary],
        "excluded_from_comparison": list(EXCLUDED_FROM_COMPARISON),
        "disclosures": list(DISCLOSURES),
    }


def _median_or_none(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def run_paired(
    *,
    out_dir: Path,
    source: Path | None = None,
    home: Path | None = None,
    pristine: Path | None = None,
    pairs: int = PAIRS,
    main_tree: Path | None = None,
    branch_tree: Path | None = None,
    python: str | None = None,
    seed: int = SEED,
    probes: int = PROBES,
    repeats: int = REPEATS,
    same_session_main: bool = True,
    copy_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the alternating pair schedule with one arm process per invocation."""
    out_dir = Path(out_dir)
    prepared: dict[str, Any] | None = dict(copy_info) if copy_info is not None else None
    if home is None:
        chosen_source = source if source is not None else frozen_corpus_source()
        prepared = _prepare_copy(chosen_source)
        home_path = Path(str(prepared["home"]))
        pristine_path = _validated_pristine(Path(str(prepared["pristine"])), home_path)
    else:
        home_path = Path(home)
        if pristine is None:
            raise RuntimeError("paired with an existing --home requires --pristine")
        pristine_path = _validated_pristine(Path(pristine), home_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    interpreter = python if python is not None else sys.executable
    schedule = build_schedule(pairs)
    schedule_rows = [{"pair": index + 1, "order": list(order)} for index, order in enumerate(schedule)]
    arms: list[dict[str, Any]] = []
    commands: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    paths: dict[str, Path] = {}

    def run_one(
        *,
        arm: str,
        label: str,
        tree: Path | None,
        pair: int | None,
    ) -> dict[str, Any]:
        command = build_arm_command(
            python=interpreter,
            home=home_path,
            pristine=pristine_path,
            out=out_dir,
            arm=arm,
            label=label,
            seed=seed,
            probes=probes,
            repeats=repeats,
            pair=pair,
        )
        commands.append(
            {
                "pair": pair,
                "arm": arm,
                "label": label,
                "tree": str(tree) if tree is not None else None,
                "command": command,
            }
        )
        _run_arm_subprocess(command, tree=tree)
        artifact_path = out_dir / f"arm-{label}.json"
        if not artifact_path.is_file():
            raise RuntimeError(f"arm subprocess produced no artifact at {artifact_path}")
        record = cast(dict[str, Any], json.loads(artifact_path.read_text(encoding="utf-8")))
        paths[label] = artifact_path
        records.append(record)
        entry = _arm_meta(record, artifact_path)
        arms.append(entry)
        return record

    for index, order in enumerate(schedule, start=1):
        for arm in order:
            tree = main_tree if arm == "main" else branch_tree
            run_one(arm=arm, label=f"pair{index}-{arm}", tree=tree, pair=index)
    same_entry: dict[str, Any] | None = None
    if same_session_main:
        same_entry = run_one(
            arm="main",
            label="same-session-main",
            tree=main_tree,
            pair=None,
        )
    summary = summarize_arm_records(records, paths=paths)
    summary_path = _write_json(out_dir / "summary.json", summary)
    paired_record = {
        "kind": "delivery-segments-paired",
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now(),
        "source": str(source) if source is not None else (str(prepared["source_home"]) if prepared else None),
        "home": str(home_path),
        "pristine": str(pristine_path),
        "copy": prepared,
        "schedule": schedule_rows,
        "commands": commands,
        "arms": arms,
        "same_session_main": same_entry,
        "summary_path": str(summary_path),
        "excluded_from_comparison": list(EXCLUDED_FROM_COMPARISON),
    }
    _write_json(out_dir / "paired.json", paired_record)
    return paired_record


def _artifact_paths(out_dir: Path, explicit: Sequence[Path] | None) -> list[Path]:
    if explicit:
        return list(explicit)
    return sorted(out_dir.glob("arm-*.json"))


def _cmd_arm(args: argparse.Namespace) -> int:
    copy_info: dict[str, Any] | None = None
    if args.source is not None:
        if args.pristine is not None:
            raise RuntimeError(
                "--source and --pristine are mutually exclusive: the fresh copy carries its own "
                "pristine snapshot"
            )
        copy_info = _prepare_copy(args.source)
        home = Path(str(copy_info["home"]))
        pristine: Path | None = Path(str(copy_info["pristine"]))
    else:
        home = cast(Path, args.home)
        pristine = cast(Path | None, args.pristine)
    record = run_arm(
        home,
        arm=args.arm,
        label=args.label or args.arm,
        seed=args.seed,
        probes=args.probes,
        repeats=args.repeats,
        warmup_passes=args.warmup_passes,
        pristine=pristine,
        port=args.port,
        pair=args.pair,
        copy_info=copy_info,
    )
    artifact = write_arm_artifact(record, args.out)
    print(f"arm record: {artifact}")
    print(f"arm: {record['arm']} label: {record['label']} samples: {len(record['samples'])}")
    return 0


def _cmd_paired(args: argparse.Namespace) -> int:
    paired = run_paired(
        out_dir=args.out,
        source=args.source,
        home=args.home,
        pristine=args.pristine,
        pairs=args.pairs,
        main_tree=args.main_tree,
        branch_tree=args.branch_tree,
        python=args.python,
        seed=args.seed,
        probes=args.probes,
        repeats=args.repeats,
        same_session_main=not args.no_same_session_main,
    )
    print(f"paired record: {args.out / 'paired.json'}")
    print(f"schedule: {paired['schedule']}")
    print(f"arms: {len(paired['arms'])}")
    return 0


def _cmd_summary(args: argparse.Namespace) -> int:
    paths = _artifact_paths(args.out, args.input)
    if not paths:
        raise RuntimeError(f"no arm artifacts found in {args.out}")
    records = [cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8"))) for path in paths]
    mapping = {
        str(record.get("label", record.get("arm", ""))): path
        for record, path in zip(records, paths, strict=True)
    }
    summary = summarize_arm_records(records, paths=mapping)
    summary_path = _write_json(args.out / "summary.json", summary)
    print(f"summary record: {summary_path}")
    print(f"pairs: {summary['pairs']} arms: {len(summary['arms'])}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Route-interior delivery segment instrument (eval only)")
    sub = parser.add_subparsers(dest="command", required=True)

    arm_parser = sub.add_parser("arm", help="measure one arm on a copied corpus home")
    home_group = arm_parser.add_mutually_exclusive_group(required=True)
    home_group.add_argument("--home", type=Path, help="existing corpus-copy home")
    home_group.add_argument("--source", type=Path, help="frozen corpus copy source (copied out)")
    arm_parser.add_argument("--pristine", type=Path, default=None)
    arm_parser.add_argument("--out", type=Path, required=True, help="artifact directory")
    arm_parser.add_argument("--arm", default="main", help="arm label")
    arm_parser.add_argument("--label", default=None, help="artifact label")
    arm_parser.add_argument("--seed", type=int, default=SEED)
    arm_parser.add_argument("--probes", type=int, default=PROBES)
    arm_parser.add_argument("--repeats", type=int, default=REPEATS)
    arm_parser.add_argument("--warmup-passes", type=int, default=WARMUP_PASSES)
    arm_parser.add_argument("--port", type=int, default=None)
    arm_parser.add_argument("--pair", type=int, default=None)

    paired_parser = sub.add_parser("paired", help="run the alternating paired schedule")
    paired_parser.add_argument("--source", type=Path, default=None)
    paired_parser.add_argument("--home", type=Path, default=None)
    paired_parser.add_argument("--pristine", type=Path, default=None)
    paired_parser.add_argument("--out", type=Path, required=True, help="artifact directory")
    paired_parser.add_argument("--pairs", type=int, default=PAIRS)
    paired_parser.add_argument("--main-tree", type=Path, default=None)
    paired_parser.add_argument("--branch-tree", type=Path, default=None)
    paired_parser.add_argument("--python", default=None)
    paired_parser.add_argument("--seed", type=int, default=SEED)
    paired_parser.add_argument("--probes", type=int, default=PROBES)
    paired_parser.add_argument("--repeats", type=int, default=REPEATS)
    paired_parser.add_argument("--no-same-session-main", action="store_true")

    summary_parser = sub.add_parser("summary", help="aggregate arm artifacts")
    summary_parser.add_argument("--out", type=Path, required=True, help="artifact directory")
    summary_parser.add_argument("--input", type=Path, nargs="*", default=None)

    args = parser.parse_args(argv)
    if args.command == "arm":
        return _cmd_arm(args)
    if args.command == "paired":
        return _cmd_paired(args)
    return _cmd_summary(args)


if __name__ == "__main__":
    raise SystemExit(main())

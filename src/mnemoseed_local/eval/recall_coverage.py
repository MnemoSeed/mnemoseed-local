"""Recall-coverage funnel diagnosis over a copied corpus home (eval only).

The corpus baseline measures how often a seeded probe brings its source chunk
back within the served top-8; this module answers WHERE the missing ones die.
Every source-backed probe is pushed through the retrieval funnel on the same
copy and classified by the stage that loses it:

- ``SERVED``: the source is in the served set (its rank is recorded);
- ``CONSOLIDATED_GATED``: the target chunk is consolidated and the static
  admission excludes it (evaluated before the decay gate);
- ``DECAY_GATED``: the target clears static admission but the dynamic decay
  gate excludes it, either below the decay floor or through the pin rescue
  band when the cue overlap stays under ``rescue_cue_min``;
- ``POOL_MISS``: the source is absent from the hybrid's ANN candidate window
  (membership is measured again at twice and four times that width, so ANN
  depth shows up as its own axis);
- ``FLOOR_KILLED``: the source's store similarity sits below the
  ``min_similarity`` floor and the wire recorded floor rejections this query;
- ``DEDUP_COLLAPSED``: the wire recorded an exact-duplicate collapse this
  query, it recorded no admission rejection at all, the source was a pool
  candidate and it cleared the floor, so the collapse is the only term left
  that could have removed it;
- ``RANK_CAPPED``: the source cleared the floor and the collapse could not be
  the sole cause, and the cap was full at the end of the gate, so the source
  was refused by the cap or by the token budget;
- ``BUDGET_KILLED``: the source cleared the floor and the collapse could not
  be the sole cause, and a top-k slot was still free at the end of the gate,
  so the gate's remaining term (the token budget) rejected it.

Every bucket is read from evidence the wire records per probe: the similarity
floor is tested on the measured source score, the collapse and the floor read
their own coverage counters (a zero count proves the term did not fire), and
the gate's two terms are separated by the served slot count as the gate left
it. That count only grows, so an end count below top-k proves a slot was free
at the source's own turn (the cap could not have refused it, and the budget
did); an end count at top-k is consistent with the cap refusing it and with
the budget refusing it before cheaper candidates refilled the slots, so the
bucket states that end state and claims no more. The wire reports the collapse
as a per-query count and never the collapsed ids, so a collapse is attributed
only when ``dedup_collapsed > 0`` and ``dropped_count == 0``: with a rejection
on the same query the source itself may be one of the gate's casualties, and
the ladder falls through to the gate buckets. A source whose own score is
below the floor without a recorded rejection is not attributed to the floor
either; it falls through to the gate buckets, because the hybrid admits a
rescued pin past the floor.

Gate buckets read the target's live facts through the store's ScoreReader
overlay before the wire recall: static admission and the score bands come from
the product explicit filter factory the explicit recall surface shares. On the
profile-only explicit filter no admission gate excludes the target, so the
facts are still recorded while the gate buckets stay empty. Gate-relaxed
windows repeat the same depth measurements with a profile-only filter,
separating a target excluded by a gate from one outside the ANN window.

The probe plan is the baseline's own (same seed, 30 paraphrase + 30 exact from
the stratified order); the disjoint family is planned for the invariant checks
but never run. Pool membership comes from direct ANN searches with the query's
own embedding and the store filter the product explicit recall surface passes;
the served set comes from the wire recall. The daemon boots against the copy on a spare
loopback port, never port 7788 and never the installed runtime.

The copy is measured once. The run records a fingerprint of its writable state
and refuses a home whose state has moved since that fingerprint was taken.
Neutral startup skips decay and disables recall reinforcement. Target scores
come from the copy before recall, and the queue is still checked. A changed
copy is refused, so use a fresh copy to re-run.

Command line: ``python -m mnemoseed_local.eval.recall_coverage --home
eval/corpus-baseline-home --out eval``.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import random
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from mnemoseed_local import daemon_state
from mnemoseed_local.eval.bridge_harness import _MODEL_ARTIFACTS
from mnemoseed_local.eval.bridge_sweep import (
    SweepRig,
    _config_toml,
)
from mnemoseed_local.eval.corpus_baseline import (
    _FAMILIES,
    _PER_FAMILY,
    _PROFILE_ID,
    _SOURCE_FAMILIES,
    _TOP_K,
    Probe,
    ProbePlan,
    _chunk_epoch,
    _corpus_totals,
    _family_quotas,
    _home_scope,
    _median,
    _page_all,
    _plan_probes,
    _recall,
    _recency_cuts,
    _require_copy_home,
    _require_manifest_root,
    _served_chunks,
    _stage_models,
)
from mnemoseed_local.eval.corpus_latency_profile import _clean_boot_artifacts
from mnemoseed_local.eval.realcorpus_recall.corpus import default_temp_root
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, _sha256_file
from mnemoseed_local.eval.realcorpus_recall.replay import validate_truncation_entries
from mnemoseed_local.eval.recall_harness import _LOOPBACK_HOST, _spare_loopback_port
from mnemoseed_local.retrieve.assemble import AssembleConfig
from mnemoseed_local.retrieve.hybrid import HybridConfig
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter

# ---------------------------------------------------------------- constants

#: The plan width the baseline uses (its per-family quota over its families).
_PLAN_PROBES = _PER_FAMILY * len(_FAMILIES)

#: The operative ANN candidate window this record is about: the hybrid vector
#: track's width, pinned so a change to its default fails at run start instead
#: of re-basing every depth measurement and pool bound underneath the record.
_WINDOW = 24

#: The daemon memory service's reinforcement drain: the one attribute every
#: caller uses to wait for a settled store.
_FLUSH_ATTRIBUTE = "_flush_reinforcement"

#: What the recorded settle counts describe.
_SETTLE_SCOPE = "daemon reinforcement queue drained after each wire recall"

#: Candidate-window multipliers measured per probe: the operative window and
#: the two deeper windows that expose ANN-depth sensitivity.
_DEPTH_STEPS: tuple[int, ...] = (1, 2, 4)
_DEPTH_LABELS: tuple[str, ...] = ("k", "2k", "4k")

#: The funnel fates in ladder order, and the loss fates a verdict ranks.
FATE_VALUES: tuple[str, ...] = (
    "SERVED",
    "CONSOLIDATED_GATED",
    "DECAY_GATED",
    "POOL_MISS",
    "FLOOR_KILLED",
    "DEDUP_COLLAPSED",
    "RANK_CAPPED",
    "BUDGET_KILLED",
)
LOSS_FATES: tuple[str, ...] = FATE_VALUES[1:]
_FATES = FATE_VALUES
_LOSS_FATES = LOSS_FATES

#: Evidence token recorded with each fate. The assembler reports collapse and
#: floor counts but never the ids, so a zero count is the only proof of absence.
_REASON_SERVED = "served"
_REASON_CONSOLIDATED = "consolidated-gated"
_REASON_DECAY = "decay-below-floor"
_REASON_RESCUE_CUE = "rescue-cue-below-min"
_REASON_WINDOW = "window"
_REASON_FLOOR = "similarity-floor"
_REASON_DEDUP = "exact-duplicate"
_REASON_TOPK = "top-k-cap-or-budget"
_REASON_BUDGET = "token-budget"

#: The wire counters the ladder reads: a missing one would read as zero, so
#: each set is refused rather than defaulted. The coverage block carries the
#: funnel terms; the recall payload carries the gate's own admission numbers.
_COVERAGE_COUNTERS: frozenset[str] = frozenset(
    {"pool_size", "vector_hits", "graph_hits", "floor_dropped", "dedup_collapsed"}
)
_GATE_COUNTERS: frozenset[str] = frozenset({"dropped_count", "tokens_used", "budget_tokens"})

#: The home entries the writable-state fingerprint skips: the embedder cache is
#: staged read-only, and config.toml is wiring this tool rewrites every run
#: rather than store state.
_UNWRITTEN_EXCLUDED: tuple[str, ...] = ("models", "config.toml")

#: The HOME entry that carries the copy's fingerprint baseline.
_COPY_STATE_MARKER_DIR = "recall-coverage-copy-state"

_DISCLOSURES: tuple[str, ...] = (
    "Neutral startup skips decay and disables recall reinforcement. Target scores "
    "come from the copy before recall. The run still checks the daemon's "
    "reinforcement queue before measuring each probe's membership. The copy is "
    "fingerprinted, and a changed copy is refused rather than re-measured.",
    "corpus totals are read from the copy before the first probe runs (the ground-truth "
    "snapshot of the copy as handed to the run).",
    "the daemon boots against the copy on a spare loopback port; port 7788 and the installed "
    "runtime are never touched.",
    "pool membership is measured by direct ANN searches on the query's own embedding and the "
    "store filter the product explicit recall surface passes; the operative window is the "
    "hybrid's vector_top_k and the deeper windows are diagnostic, not a proposed setting.",
    "the recorded source score is the store hit similarity, not a fused multi-track score: it "
    "is the value the hybrid's floor compares against min_similarity.",
    "a pool-missing source carries no score: its similarity is bounded above by the last "
    "candidate's similarity at the deepest measured window.",
    "the collapse is attributed only when the wire records a collapse and no admission "
    "rejection on the same query; the wire reports a per-query count and never the ids.",
    "the top-k bucket is an end-of-gate slot state, so it separates the cap from the token "
    "budget only in one direction: counts grow, so a source the budget refused can be followed "
    "by cheaper candidates that refill the cap, and token cost varies with the text (roughly "
    "one token per character of CJK against one per four characters of English).",
    "the embedder identity is read before and after the run, because a downloaded cache is "
    "materialized at first embed; a cache that differs between the two reads is flagged.",
    "target facts are read through the store's ScoreReader overlay before the wire recall and "
    "the gate bands come from the live retriever's explicit filter factory, not a default copy.",
    "gate-relaxed window membership repeats the depth measurements with a profile-only filter, "
    "separating a gate-excluded target from one truly outside the ANN window.",
)

# ---------------------------------------------------------------- records


@dataclass(frozen=True)
class DepthMeasurement:
    """One probe's source fate at one candidate-window width."""

    label: str
    depth: int
    returned: int
    present: bool
    edge_score: float | None
    member_similarity: float | None = None


@dataclass(frozen=True)
class _GateFacts:
    """The target's live gate facts, empty when the target did not resolve."""

    target_decay_weight: float | None = None
    target_consolidated: bool | None = None
    target_explicit_pin: bool | None = None
    target_tokens: int | None = None
    consolidated_gated: bool = False
    decay_gated: bool = False
    gate_detail: str | None = None


@dataclass(frozen=True)
class FunnelResult:
    """One source-backed probe's full funnel measurement, plus every field the
    fate ladder read to reach its verdict.

    ``served_rank`` and ``served_count`` are the chunk entries the hit rate
    reads; ``served_entries`` counts entries of every kind, which is what the
    assembler's top-k cap fills, and ``cap_full_at_end`` is that count against
    ``top_k`` once the gate has walked the pool.
    """

    probe_id: str
    family: str
    source_chunk_id: str
    query: str
    host_band: str
    recency_band: str
    source_excerpt: str
    content_token_hits: int
    window: int
    wire_pool_size: int
    depths: tuple[DepthMeasurement, ...]
    first_depth: str | None
    source_score: float | None
    floor: float
    above_floor: bool | None
    present_at_window: bool
    fate: str
    reason: str
    served_rank: int | None
    served_ids: tuple[str, ...]
    served_count: int
    served_entries: int
    top_k: int
    cap_full_at_end: bool
    floor_dropped: int
    dedup_collapsed: int
    tokens_used: int
    dropped_count: int
    budget_tokens: int
    settled: bool
    coverage: dict[str, Any]
    target_decay_weight: float | None = None
    target_consolidated: bool | None = None
    target_explicit_pin: bool | None = None
    target_tokens: int | None = None
    consolidated_gated: bool = False
    decay_gated: bool = False
    gate_detail: str | None = None
    relaxed_depths: tuple[DepthMeasurement, ...] = ()
    relaxed_first_depth: str | None = None
    relaxed_present_at_window: bool = False
    truncated_entries: int = 0
    truncated_ratio: float = 0.0
    hit_truncated: bool = False


# ---------------------------------------------------------------- home


def _require_directory(home: Path) -> None:
    """Refuse a home that is not an existing directory, before anything under
    it is read or removed."""
    if not home.is_dir():
        raise RuntimeError(f"corpus home {home} is not a directory")


def _copy_state_marker(home: Path, *, marker_root: Path | None = None) -> Path:
    """The fingerprint baseline file for one copy home, keyed by its resolved
    path so two copies never share a baseline."""
    root = marker_root if marker_root is not None else default_temp_root() / _COPY_STATE_MARKER_DIR
    key = f"{_sha256_text(str(home.resolve()))[:16]}.json"
    return root / key


def _sha256_text(text: str) -> str:
    """The hex digest of one string, used to key per-home state."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _store_state_digest(home: Path) -> tuple[str, int]:
    """A cheap fingerprint of the copy's writable state: relative path, size and
    modification stamp of every file this tool does not own. A content hash of
    the whole store set twice per run is not affordable."""
    aggregate = hashlib.sha256()
    entries = 0
    for path in sorted(home.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(home)
        if relative.parts[0] in _UNWRITTEN_EXCLUDED:
            continue
        stat = path.stat()
        aggregate.update(relative.as_posix().encode("utf-8"))
        aggregate.update(b"\0")
        aggregate.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode("ascii"))
        aggregate.update(b"\n")
        entries += 1
    return aggregate.hexdigest(), entries


def _require_unwritten_copy(home: Path, *, marker_root: Path | None = None) -> dict[str, Any]:
    """Record the copy's writable-state fingerprint on first sight. A modified
    copy is refused."""
    digest, entries = _store_state_digest(home)
    marker = _copy_state_marker(home, marker_root=marker_root)
    baseline: dict[str, Any] | None = None
    if marker.is_file():
        baseline = cast(dict[str, Any], json.loads(marker.read_text(encoding="utf-8")))
    if baseline is not None and baseline.get("digest") != digest:
        raise RuntimeError(
            f"corpus home {home} has already been written since it was measured "
            f"(recorded {baseline.get('digest')}, found {digest}); a changed copy is "
            "refused, so measure a fresh copy instead"
        )
    recorded = baseline is None
    if recorded:
        _require_manifest_root(home)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps({"home": str(home), "digest": digest, "entries": entries}, indent=2),
            encoding="utf-8",
        )
    return {
        "digest": digest,
        "files": entries,
        "scope": "path/size/mtime of every file outside models/ and config.toml",
        "marker": str(marker),
        "recorded": recorded,
        "matches_baseline": True,
    }


def _identity_index(state: Mapping[str, Any] | None) -> dict[tuple[str, int, int], str]:
    """The (name, size, stamp) -> digest pairs an earlier identity read
    established, so an unchanged artifact is not hashed a second time."""
    index: dict[tuple[str, int, int], str] = {}
    for row in cast(Sequence[Mapping[str, Any]], (state or {}).get("rows") or ()):
        index[(str(row["name"]), int(row["bytes"]), int(row["mtime_ns"]))] = str(row["sha256"])
    return index


def _embedder_state(
    home: Path,
    staged: Mapping[str, Any] | None = None,
    *,
    known: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The embedder artifacts on disk now, by name, and a hash over their
    name/bytes pairs: the identity the record attributes the run to. A cache the
    staging call shipped hands over its digests rather than being re-hashed, and
    an artifact whose name, size and stamp still match an earlier read reuses
    that digest instead of re-reading a multi-gigabyte file."""
    target = home / "models" / "bge-m3"
    delivered = {
        str(row["name"]): row
        for row in cast(Sequence[Mapping[str, Any]], (staged or {}).get("files") or ())
        if "sha256" in row
    }
    reusable = _identity_index(known)
    rows: list[dict[str, Any]] = []
    for name in _MODEL_ARTIFACTS:
        path = target / name
        if not path.is_file():
            continue
        stat = path.stat()
        digest = (
            delivered[name]["sha256"]
            if name in delivered
            else reusable.get((name, stat.st_size, stat.st_mtime_ns))
        )
        rows.append(
            {
                "name": name,
                "bytes": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "sha256": digest if digest is not None else _sha256_file(path),
            }
        )
    aggregate = hashlib.sha256()
    for row in rows:
        aggregate.update(f"{row['name']}:{row['sha256']}\n".encode("ascii"))
    return {
        "model": "bge-m3",
        "artifacts": len(rows),
        "files": [str(row["name"]) for row in rows],
        "rows": rows,
        "version": f"bge-m3@{aggregate.hexdigest()[:16]}" if rows else None,
    }


def _staging_record(home: Path, staging: Mapping[str, Any]) -> dict[str, Any]:
    """What the staging call did, separated from what is on disk: a copy that
    already carried the embedder cache takes no staging path at all, and only an
    empty cache set is downloaded at first embed."""
    target = home / "models" / "bge-m3"
    artifacts = sorted(entry.name for entry in target.iterdir() if entry.is_file()) if target.is_dir() else []
    mode = str(staging.get("mode"))
    if mode == "copied":
        disposition = "staged"
    elif artifacts:
        disposition = "cached"
    else:
        disposition = "downloaded"
    return {
        "mode": mode,
        "disposition": disposition,
        "source": staging.get("source"),
        "on_disk_files": len(artifacts),
        "embedder": _embedder_state(home, staging),
    }


def _staging_after_run(staging: Mapping[str, Any], home: Path) -> dict[str, Any]:
    """The staging record plus a second read of the embedder cache: the download
    path materializes the artifacts at first embed, so the identity read before
    the run is empty there, and a cache that moved between the two reads is
    flagged rather than reported as one embedder. The second read reuses the
    digests of every artifact the first read already identified."""
    before = cast(Mapping[str, Any], staging["embedder"])
    after = _embedder_state(home, known=before)
    before_version = before.get("version")
    record = dict(staging)
    record["after_run"] = {
        "embedder": after,
        "changed": before_version is not None and before_version != after["version"],
        "resolved": after["version"] is not None,
    }
    return record


# ---------------------------------------------------------------- funnel


def _store_filter(retriever: Any) -> ChunkFilter:
    """The store filter the product explicit recall surface passes to the ANN search."""
    from mnemoseed_local.eval.realcorpus_recall.neutral_app import _product_filter

    return _product_filter(_PROFILE_ID, retriever)


def _probe_window(config: HybridConfig) -> int:
    """The operative ANN candidate window: the hybrid vector track's own width."""
    return config.vector_top_k


def _live_hybrid_config(rig: SweepRig) -> HybridConfig:
    """The booted retriever's own config; a rig without one is refused."""
    memory = getattr(getattr(rig, "state", None), "memory", None)
    retriever = getattr(memory, "retriever", None)
    config = getattr(retriever, "config", None)
    if not isinstance(config, HybridConfig):
        raise InvalidRun("legacy funnel: the booted retriever exposes no config")
    return config


def _live_retriever(rig: SweepRig) -> Any:
    """The booted retriever whose explicit filter the funnel shares; a rig
    without one is refused."""
    memory = getattr(getattr(rig, "state", None), "memory", None)
    retriever = getattr(memory, "retriever", None)
    if retriever is None or not callable(getattr(retriever, "explicit_filter", None)):
        raise InvalidRun("legacy funnel: the booted retriever exposes no explicit filter")
    return retriever


def _live_assembler_config(rig: SweepRig) -> AssembleConfig:
    """The booted assembler's own config; a rig without one is refused."""
    memory = getattr(getattr(rig, "state", None), "memory", None)
    assembler = getattr(memory, "_assembler", None)
    config = getattr(assembler, "config", None)
    if not isinstance(config, AssembleConfig):
        raise InvalidRun("legacy funnel: the booted assembler exposes no config")
    return config


def _target_gate_facts(rig: SweepRig, config: HybridConfig, probe: Probe, source_id: str) -> _GateFacts:
    """The target's live gate facts, reusing the shared admission semantics."""
    from mnemoseed_local.eval.realcorpus_recall.neutral_app import _target_gate

    retriever = _live_retriever(rig)
    resolved = _target_gate(
        memory=rig.state.memory,
        stores=rig.state.stores,
        hybrid=config,
        retriever=retriever,
        profile_id=_PROFILE_ID,
        query=probe.query,
        family_ids=(source_id,),
    )
    return _GateFacts(
        target_decay_weight=resolved.target_decay_weight,
        target_consolidated=resolved.target_consolidated,
        target_explicit_pin=resolved.target_explicit_pin,
        target_tokens=resolved.target_tokens,
        consolidated_gated=resolved.consolidated_gated,
        decay_gated=resolved.decay_gated,
        gate_detail=resolved.gate_detail,
    )


def _measure_depths(
    store: LanceDbEmbeddedStore,
    embedding: Any,
    store_filter: ChunkFilter,
    source_id: str,
    window: int,
) -> tuple[tuple[DepthMeasurement, ...], float | None]:
    """The source's presence at each depth under one store filter."""
    depths: list[DepthMeasurement] = []
    source_score: float | None = None
    for label, step in zip(_DEPTH_LABELS, _DEPTH_STEPS, strict=True):
        hits = _search_hits(store, embedding, store_filter, window * step)
        present = False
        member_similarity: float | None = None
        for hit in hits:
            if hit.chunk.chunk_id == source_id:
                present = True
                member_similarity = float(hit.similarity)
                if source_score is None:
                    source_score = member_similarity
                break
        depths.append(
            DepthMeasurement(
                label=label,
                depth=window * step,
                returned=len(hits),
                present=present,
                edge_score=float(hits[-1].similarity) if hits else None,
                member_similarity=member_similarity,
            )
        )
    return tuple(depths), source_score


def _window_checks(results: Sequence[FunnelResult], config: HybridConfig) -> dict[str, Any]:
    """The window relationship the report asserts instead of documenting: every
    wire pool is a fused set bounded by the vector and graph windows."""
    bound = config.vector_top_k + config.graph_top_k
    max_pool = 0
    max_vector = 0
    for result in results:
        pool = result.wire_pool_size
        vector_hits = result.coverage.get("vector_hits")
        max_pool = max(max_pool, pool)
        if isinstance(vector_hits, int):
            max_vector = max(max_vector, vector_hits)
        if pool > bound:
            raise RuntimeError(
                f"probe {result.probe_id} reports a fused pool of {pool} beyond the "
                f"{bound}-hit ann window (vector {config.vector_top_k} + graph {config.graph_top_k})"
            )
        if isinstance(vector_hits, int) and vector_hits > config.vector_top_k:
            raise RuntimeError(
                f"probe {result.probe_id} reports {vector_hits} vector hits beyond the "
                f"{config.vector_top_k}-hit ann window"
            )
    return {
        "window": _probe_window(config),
        "window_source": "HybridConfig.vector_top_k",
        "vector_top_k": config.vector_top_k,
        "graph_top_k": config.graph_top_k,
        "fused_pool_bound": bound,
        "max_wire_pool_size": max_pool,
        "max_vector_hits": max_vector,
        "wire_pool_within_bound": True,
        "probes_checked": len(results),
    }


def _search_hits(
    store: LanceDbEmbeddedStore,
    embedding: Any,
    store_filter: ChunkFilter,
    depth: int,
) -> list[Any]:
    """One direct ANN search at the given width on the query's own embedding."""
    return list(store.search(embedding.dense, embedding.sparse, store_filter, depth))


def _settle_reinforcement(rig: SweepRig, timeout: float = 15.0) -> bool:
    """Drain the daemon's background reinforcement queue so the store state the
    next measurement reads is stable rather than racing the worker. A coroutine
    flush answers with an unawaited object instead of an answer, which reads as
    drained while the queue is still moving, so it is refused."""
    flush = getattr(getattr(rig.state, "memory", None), _FLUSH_ATTRIBUTE, None)
    if not callable(flush):
        raise RuntimeError(f"daemon memory service exposes no {_FLUSH_ATTRIBUTE}; membership is unstable")
    if inspect.iscoroutinefunction(flush):
        raise RuntimeError(
            f"daemon memory service {_FLUSH_ATTRIBUTE} is a coroutine; a synchronous drain is required"
        )
    return bool(flush(timeout=timeout))


@dataclass
class _SettleLog:
    """The reinforcement drains the run performed: one recorded outcome per
    flush call, so the run reports the calls it made rather than a count
    predicted from the number of probes."""

    outcomes: list[bool] = field(default_factory=list)

    def settle(self, rig: SweepRig) -> bool:
        drained = _settle_reinforcement(rig)
        self.outcomes.append(drained)
        return drained

    def record(self) -> dict[str, Any]:
        return {
            "flushes": len(self.outcomes),
            "timeouts": self.outcomes.count(False),
            "final_settle": self.outcomes[-1] if self.outcomes else False,
            "scope": _SETTLE_SCOPE,
        }


def _require_settled(record: Mapping[str, Any]) -> None:
    """Refuse a run whose drain timed out: membership measured against a store
    the queue was still moving is not comparable between probes."""
    timeouts = int(record["timeouts"])
    if timeouts:
        raise RuntimeError(
            f"{timeouts} of {record['flushes']} reinforcement drains timed out; the store was "
            "moving while membership was measured"
        )


def _above_floor(score: float | None, floor: float) -> bool | None:
    """Whether a measured store similarity clears the hybrid's floor: the
    floor's own comparison, so equality admits."""
    return None if score is None else score >= floor


def _cap_full_at_end(served_entries: int, top_k: int) -> bool:
    """Whether the gate's top-k slots were full as the gate left them: the only
    top-k evidence the wire carries, and it cannot separate a source the cap
    refused from one the token budget refused before a cheaper refill."""
    return served_entries >= top_k


def _classify_fate(
    *,
    served_rank: int | None,
    present_at_window: bool,
    above_floor: bool | None,
    floor_dropped: int,
    dedup_collapsed: int,
    dropped_count: int,
    served_entries: int,
    top_k: int,
    consolidated_gated: bool = False,
    decay_gated: bool = False,
    gate_detail: str | None = None,
) -> tuple[str, str]:
    """The retrieval stage that loses the source, with the evidence field it read.

    The ladder follows the product pipeline: the static admission gate, the
    dynamic decay gate (including the pin rescue cue band), the hybrid's
    similarity floor, the exact-duplicate collapse, then the admission gate
    whose two terms are ``len(kept) < top_k`` and ``used + cost <=
    budget_tokens``. Every rejected bucket is claimed only when its term left
    evidence on the wire; a gate bucket is claimed only when the earlier terms
    provably did not fire.

    The gate's two terms are separated by the slot count the gate left behind.
    That count only grows, so a count below ``top_k`` proves the cap was open at
    the source's own turn and the budget refused it; a count at ``top_k`` may be
    the cap refusing the source or the budget refusing it and cheaper candidates
    refilling the slots afterwards, so the bucket names both.

    The collapse is claimed as the sole cause only when the wire recorded a
    collapse and the gate rejected nothing: the collapse is a per-query count,
    so a query that also dropped entries may have dropped this source itself.
    """
    if served_rank is not None:
        return "SERVED", _REASON_SERVED
    if consolidated_gated:
        return "CONSOLIDATED_GATED", _REASON_CONSOLIDATED
    if decay_gated:
        rescue = gate_detail is not None and "rescue_cue_below_min" in gate_detail
        return "DECAY_GATED", _REASON_RESCUE_CUE if rescue else _REASON_DECAY
    if not present_at_window:
        return "POOL_MISS", _REASON_WINDOW
    if above_floor is False and floor_dropped > 0:
        return "FLOOR_KILLED", _REASON_FLOOR
    if dedup_collapsed > 0 and dropped_count == 0:
        return "DEDUP_COLLAPSED", _REASON_DEDUP
    if _cap_full_at_end(served_entries, top_k):
        return "RANK_CAPPED", _REASON_TOPK
    return "BUDGET_KILLED", _REASON_BUDGET


def _require_evidence(payload: Mapping[str, Any], required: frozenset[str], scope: str) -> None:
    """Refuse a wire payload that cannot feed the ladder: the ladder reads these
    counters, and a missing one would silently read as zero."""
    missing = required - set(payload)
    if missing:
        raise RuntimeError(f"{scope} is missing the fate evidence {sorted(missing)}")


def _require_coverage_counters(coverage: Mapping[str, Any]) -> None:
    """Refuse a wire payload whose coverage block cannot feed the ladder."""
    _require_evidence(coverage, _COVERAGE_COUNTERS, "wire coverage")


def _require_gate_counters(memory: Mapping[str, Any]) -> None:
    """Refuse a wire payload whose gate counters cannot feed the ladder."""
    _require_evidence(memory, _GATE_COUNTERS, "wire recall")


def _validated_entries(memory: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    """Every delivered entry after truncation wire validation; a malformed
    entry refuses the wire rather than feeding the record."""
    raw_entries = memory.get("entries")
    if not isinstance(raw_entries, Sequence) or isinstance(raw_entries, (str, bytes)):
        raise RuntimeError("wire recall entries is not a list")
    try:
        return validate_truncation_entries(raw_entries)
    except ValueError as exc:
        raise RuntimeError(f"wire recall entries invalid: {exc}") from exc


def _funnel(rig: SweepRig, probe: Probe, settle: _SettleLog) -> FunnelResult:
    """One probe's wire recall plus its source's fate at every measured window."""
    source_id = probe.source_chunk_id
    if source_id is None:
        raise RuntimeError(f"probe {probe.probe_id} carries no source chunk")
    live_config = _live_hybrid_config(rig)
    retriever = _live_retriever(rig)
    assembler = _live_assembler_config(rig)
    gate = _target_gate_facts(rig, live_config, probe, source_id)
    memory = _recall(rig, probe.query)
    coverage = dict(memory["coverage"])
    _require_coverage_counters(coverage)
    _require_gate_counters(memory)
    entries = _validated_entries(memory)
    served = _served_chunks(memory)
    settled = settle.settle(rig)
    window = _probe_window(live_config)
    store = cast(LanceDbEmbeddedStore, rig.state.stores.vector)
    embedding = rig.state.stores.embed.embed(probe.query)
    store_filter = _store_filter(retriever)
    relaxed_filter = ChunkFilter(profile_id=_PROFILE_ID)

    depths, source_score = _measure_depths(store, embedding, store_filter, source_id, window)
    relaxed_depths, _relaxed_score = _measure_depths(store, embedding, relaxed_filter, source_id, window)

    served_rank = next((entry.rank for entry in served if entry.chunk_id == source_id), None)
    served_entries = len(memory["entries"])
    top_k = assembler.top_k
    cap_full_at_end = _cap_full_at_end(served_entries, top_k)
    first_depth = next((measure.label for measure in depths if measure.present), None)
    relaxed_first_depth = next((measure.label for measure in relaxed_depths if measure.present), None)
    truncated_entries = sum(1 for entry in entries if entry["truncated"])
    truncated_ratio = truncated_entries / len(entries) if entries else 0.0
    hit_entry = next(
        (entry for entry in entries if entry.get("kind") == "chunk" and str(entry.get("id")) == source_id),
        None,
    )
    hit_truncated = bool(hit_entry["truncated"]) if hit_entry is not None else False
    above_floor = _above_floor(source_score, live_config.min_similarity)
    fate, reason = _classify_fate(
        served_rank=served_rank,
        present_at_window=depths[0].present,
        above_floor=above_floor,
        floor_dropped=int(coverage["floor_dropped"]),
        dedup_collapsed=int(coverage["dedup_collapsed"]),
        dropped_count=int(memory["dropped_count"]),
        served_entries=served_entries,
        top_k=top_k,
        consolidated_gated=gate.consolidated_gated,
        decay_gated=gate.decay_gated,
        gate_detail=gate.gate_detail,
    )
    return FunnelResult(
        probe_id=probe.probe_id,
        family=probe.family,
        source_chunk_id=source_id,
        query=probe.query,
        host_band=probe.host_band,
        recency_band=probe.recency_band,
        source_excerpt=probe.source_excerpt,
        content_token_hits=probe.content_token_hits,
        window=window,
        wire_pool_size=int(coverage["pool_size"]),
        depths=depths,
        first_depth=first_depth,
        source_score=source_score,
        floor=live_config.min_similarity,
        above_floor=above_floor,
        present_at_window=depths[0].present,
        fate=fate,
        reason=reason,
        served_rank=served_rank,
        served_ids=tuple(entry.chunk_id for entry in served),
        served_count=len(served),
        served_entries=served_entries,
        top_k=top_k,
        cap_full_at_end=cap_full_at_end,
        floor_dropped=int(coverage["floor_dropped"]),
        dedup_collapsed=int(coverage["dedup_collapsed"]),
        tokens_used=int(memory["tokens_used"]),
        dropped_count=int(memory["dropped_count"]),
        budget_tokens=int(memory["budget_tokens"]),
        settled=settled,
        coverage=coverage,
        target_decay_weight=gate.target_decay_weight,
        target_consolidated=gate.target_consolidated,
        target_explicit_pin=gate.target_explicit_pin,
        target_tokens=gate.target_tokens,
        consolidated_gated=gate.consolidated_gated,
        decay_gated=gate.decay_gated,
        gate_detail=gate.gate_detail,
        relaxed_depths=relaxed_depths,
        relaxed_first_depth=relaxed_first_depth,
        relaxed_present_at_window=relaxed_depths[0].present,
        truncated_entries=truncated_entries,
        truncated_ratio=truncated_ratio,
        hit_truncated=hit_truncated,
    )


# ---------------------------------------------------------------- metrics


def _percentage(count: int, total: int) -> float | None:
    """The count as a fraction of the total (None for an empty sample; the
    neutral pass ratios report 0.0 for an empty sample)."""
    return count / total if total else None


def _score_summary(values: Sequence[float]) -> dict[str, Any]:
    """Min / median / max over a score sample."""
    ordered = sorted(values)
    return {
        "samples": len(ordered),
        "min": ordered[0] if ordered else None,
        "median": _median(ordered),
        "max": ordered[-1] if ordered else None,
    }


def _fate_scores(results: Sequence[FunnelResult], fate: str) -> list[float]:
    """The measured source scores of the probes that ended in one fate."""
    scores: list[float] = []
    for result in results:
        if result.fate == fate and result.source_score is not None:
            scores.append(result.source_score)
    return scores


def _pool_edge_bounds(results: Sequence[FunnelResult], fate: str) -> list[float]:
    """The deepest window's last-candidate score for the probes of one fate:
    a pool-missing source scores at most this."""
    bounds: list[float] = []
    for result in results:
        if result.fate != fate or not result.depths:
            continue
        edge = result.depths[-1].edge_score
        if edge is not None:
            bounds.append(edge)
    return bounds


def _depth_at(result: FunnelResult, index: int, *, relaxed: bool = False) -> DepthMeasurement | None:
    """One probe's measurement at a window index, or None when the record
    carries fewer windows than the label set."""
    depths = result.relaxed_depths if relaxed else result.depths
    return depths[index] if index < len(depths) else None


def _depth_curve(results: Sequence[FunnelResult], *, relaxed: bool = False) -> dict[str, Any]:
    """Pool membership per window width: the ANN-depth sensitivity curve."""
    curve: dict[str, Any] = {}
    for index, label in enumerate(_DEPTH_LABELS):
        present = 0
        examined = 0
        widths: list[float] = []
        for result in results:
            measure = _depth_at(result, index, relaxed=relaxed)
            if measure is None:
                continue
            examined += 1
            if measure.present:
                present += 1
            widths.append(float(measure.depth))
        curve[label] = {
            "present": present,
            "rate": _percentage(present, examined),
            "median_depth": _median(widths),
        }
    return curve


def _depth_recovery(results: Sequence[FunnelResult], *, relaxed: bool = False) -> dict[str, int]:
    """Sources the operative window misses and a deeper window recovers, each
    attributed to the shallowest window that recovers it."""
    recovered = dict.fromkeys(_DEPTH_LABELS[1:], 0)
    for result in results:
        operative = _depth_at(result, 0, relaxed=relaxed)
        if operative is None or operative.present:
            continue
        for index, label in enumerate(_DEPTH_LABELS[1:], start=1):
            deeper = _depth_at(result, index, relaxed=relaxed)
            if deeper is not None and deeper.present:
                recovered[label] += 1
                break
    return recovered


def _gated(result: FunnelResult) -> bool:
    return result.consolidated_gated or result.decay_gated


def _relaxed_present_at_window(result: FunnelResult) -> bool:
    measure = _depth_at(result, 0, relaxed=True)
    return bool(measure.present) if measure is not None else False


def _gate_relaxed_metrics(results: Sequence[FunnelResult]) -> dict[str, Any]:
    """Gate-excluded targets that return in the gate-relaxed window, by fate."""
    relaxed_k_by_fate: dict[str, int] = dict.fromkeys(_FATES, 0)
    for result in results:
        if _relaxed_present_at_window(result):
            relaxed_k_by_fate[result.fate] += 1
    return {
        "gated_probes": sum(1 for result in results if _gated(result)),
        "gated_in_relaxed_k": sum(
            1 for result in results if _gated(result) and _relaxed_present_at_window(result)
        ),
        "relaxed_present_at_window": sum(1 for result in results if _relaxed_present_at_window(result)),
        "relaxed_k_by_fate": relaxed_k_by_fate,
        "relaxed_depth_curve": _depth_curve(results, relaxed=True),
        "relaxed_depth_recovery": _depth_recovery(results, relaxed=True),
    }


def _served_in_window(results: Sequence[FunnelResult]) -> int:
    """The probes whose source was served inside the top-k window: the single
    definition behind every hit rate the report carries."""
    return sum(1 for result in results if result.served_rank is not None and result.served_rank <= _TOP_K)


def _hit_rate(served_in_window: int, total: int) -> float | None:
    """The hit-rate@top-k over a sample (family and aggregate share it)."""
    return _percentage(served_in_window, total)


def _family_metrics(family: str, results: Sequence[FunnelResult]) -> dict[str, Any]:
    """One family's fate breakdown, depth curve, score distributions and
    dominant-loss verdict."""
    total = len(results)
    fates = Counter(result.fate for result in results)
    ranks = Counter(result.served_rank for result in results if result.served_rank is not None)
    served_in_window = _served_in_window(results)
    served_entries = sum(result.served_entries for result in results)
    truncated_entries = sum(result.truncated_entries for result in results)
    truncated_probes = sum(1 for result in results if result.truncated_entries > 0)
    losses = {fate: fates.get(fate, 0) for fate in _LOSS_FATES}
    dominant: str | None = None
    if any(losses.values()):
        dominant = max(_LOSS_FATES, key=lambda fate: losses[fate])
    return {
        "family": family,
        "probes": total,
        "fates": {fate: fates.get(fate, 0) for fate in _FATES},
        "fate_rates": {fate: _percentage(fates.get(fate, 0), total) for fate in _FATES},
        "served_ranks": {str(rank): count for rank, count in sorted(ranks.items())},
        "served_in_window": served_in_window,
        "hit_rate_at_8": _hit_rate(served_in_window, total),
        "median_served_count": _median([float(result.served_count) for result in results]),
        "median_tokens_used": _median([float(result.tokens_used) for result in results]),
        "served_entries": served_entries,
        "truncated_entries": truncated_entries,
        "truncated_probes": truncated_probes,
        "truncated_ratio": _percentage(truncated_entries, served_entries),
        "truncated_probe_ratio": _percentage(truncated_probes, total),
        "truncated_hits": sum(1 for result in results if result.hit_truncated),
        "ann_depth_curve": _depth_curve(results),
        "ann_depth_recovery": _depth_recovery(results),
        "gate_relaxed": _gate_relaxed_metrics(results),
        "source_similarity": {
            "served": _score_summary(_fate_scores(results, "SERVED")),
            "floor_killed": _score_summary(_fate_scores(results, "FLOOR_KILLED")),
            "dedup_collapsed": _score_summary(_fate_scores(results, "DEDUP_COLLAPSED")),
            "rank_capped": _score_summary(_fate_scores(results, "RANK_CAPPED")),
            "budget_killed": _score_summary(_fate_scores(results, "BUDGET_KILLED")),
            "pool_missing_upper_bound": _score_summary(_pool_edge_bounds(results, "POOL_MISS")),
        },
        "verdict": {
            "dominant_loss": dominant,
            "loss_counts": losses,
            "loss_rates": {fate: _percentage(count, total) for fate, count in losses.items()},
        },
    }


def _aggregate_metrics(families: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The run-level roll-up across the source families."""
    probes = sum(int(families[family]["probes"]) for family in _SOURCE_FAMILIES)
    fates: dict[str, int] = {}
    for fate in _FATES:
        fates[fate] = sum(int(families[family]["fates"][fate]) for family in _SOURCE_FAMILIES)
    served_in_window = sum(int(families[family]["served_in_window"]) for family in _SOURCE_FAMILIES)
    served_entries = sum(int(families[family]["served_entries"]) for family in _SOURCE_FAMILIES)
    truncated_entries = sum(int(families[family]["truncated_entries"]) for family in _SOURCE_FAMILIES)
    truncated_probes = sum(int(families[family]["truncated_probes"]) for family in _SOURCE_FAMILIES)
    losses = {fate: fates[fate] for fate in _LOSS_FATES}
    dominant: str | None = None
    if any(losses.values()):
        dominant = max(_LOSS_FATES, key=lambda fate: losses[fate])
    by_family: dict[str, Any] = {}
    for family in _SOURCE_FAMILIES:
        by_family[family] = families[family]["verdict"]["dominant_loss"]
    relaxed_k_by_fate: dict[str, int] = dict.fromkeys(_FATES, 0)
    for fate in _FATES:
        relaxed_k_by_fate[fate] = sum(
            int(families[family]["gate_relaxed"]["relaxed_k_by_fate"][fate]) for family in _SOURCE_FAMILIES
        )
    return {
        "probes": probes,
        "fates": fates,
        "fate_rates": {fate: _percentage(count, probes) for fate, count in fates.items()},
        "served_in_window": served_in_window,
        "hit_rate_at_8": _hit_rate(served_in_window, probes),
        "served_entries": served_entries,
        "truncated_entries": truncated_entries,
        "truncated_probes": truncated_probes,
        "truncated_ratio": _percentage(truncated_entries, served_entries),
        "truncated_probe_ratio": _percentage(truncated_probes, probes),
        "truncated_hits": sum(int(families[family]["truncated_hits"]) for family in _SOURCE_FAMILIES),
        "dominant_loss": dominant,
        "dominant_loss_by_family": by_family,
        "gate_relaxed": {
            "gated_probes": sum(
                int(families[family]["gate_relaxed"]["gated_probes"]) for family in _SOURCE_FAMILIES
            ),
            "gated_in_relaxed_k": sum(
                int(families[family]["gate_relaxed"]["gated_in_relaxed_k"]) for family in _SOURCE_FAMILIES
            ),
            "relaxed_present_at_window": sum(
                int(families[family]["gate_relaxed"]["relaxed_present_at_window"])
                for family in _SOURCE_FAMILIES
            ),
            "relaxed_k_by_fate": relaxed_k_by_fate,
        },
    }


# ---------------------------------------------------------------- run


def _instrument_contract(config: HybridConfig) -> dict[str, Any]:
    """The expectations the instrument holds about the modules it borrows, read
    off their own objects rather than trusted: a drift in a private constant
    changes a bucket silently, so it must fail loudly at run start."""
    quotas = _family_quotas(_PLAN_PROBES)
    expected = dict.fromkeys(_FAMILIES, _PER_FAMILY)
    if quotas != expected:
        raise RuntimeError(f"probe quota drifted: {quotas} != {expected}")
    assemble = AssembleConfig()
    if _TOP_K != assemble.top_k:
        raise RuntimeError(f"served window drifted: _TOP_K {_TOP_K} != AssembleConfig.top_k {assemble.top_k}")
    unknown = [family for family in _SOURCE_FAMILIES if family not in _FAMILIES]
    if unknown:
        raise RuntimeError(f"source families {unknown} are not part of the planned families {_FAMILIES}")
    window = _probe_window(config)
    if window != _WINDOW:
        raise RuntimeError(f"ann window drifted: {window} != {_WINDOW}")
    return {
        "probe_quotas": quotas,
        "plan_probes": _PLAN_PROBES,
        "source_families": list(_SOURCE_FAMILIES),
        "served_window": _TOP_K,
        "assemble_top_k": assemble.top_k,
        "budget_tokens": assemble.budget_tokens,
        "window": window,
        "window_source": "HybridConfig.vector_top_k",
        "vector_top_k": config.vector_top_k,
        "graph_top_k": config.graph_top_k,
        "min_similarity": config.min_similarity,
        "min_decay": config.min_decay,
        "rescue_min_decay": config.rescue_min_decay,
        "rescue_cue_min": config.rescue_cue_min,
    }


def _plan_record(plan: ProbePlan, run_families: Sequence[str]) -> dict[str, Any]:
    """The probe plan as the record states it: what was planned, what the plan
    selected, every planned family this run never measures, and the probes the
    run performed."""
    return {
        "requested": _PLAN_PROBES,
        "quotas": plan.quotas,
        "selected": plan.selected,
        "not_run": [family for family in _FAMILIES if family not in run_families],
        "run": len(run_families),
    }


def run_coverage(home: Path, *, seed: int = 20261127) -> dict[str, Any]:
    """One coverage pass over a corpus-copy home: the baseline's seeded probe
    plan, each probe's funnel measurement on the live daemon, the per-family
    breakdowns and the verdicts."""
    from mnemoseed_local.eval.realcorpus_recall import neutral_app

    _require_directory(home)
    _require_copy_home(home)
    # Only the two log files; the coordination lock is never removed here.
    pre_clean = _clean_boot_artifacts(
        home, names=(daemon_state.DAEMON_LOG_NAME, daemon_state.DAEMON_LOG_ARCHIVE_NAME)
    )
    copy_state = _require_unwritten_copy(home)
    _require_manifest_root(home)
    staging = _staging_record(home, _stage_models(home))
    (home / "config.toml").write_text(
        _config_toml(home, f"http://{_LOOPBACK_HOST}:{_spare_loopback_port()}"),
        encoding="utf-8",
    )
    rng = random.Random(seed)
    settle = _SettleLog()
    with _home_scope(home), SweepRig(home, app_factory=neutral_app.create) as rig:
        config = _live_hybrid_config(rig)
        contract = _instrument_contract(config)
        store = cast(LanceDbEmbeddedStore, rig.state.stores.vector)
        chunks = _page_all(store)
        epochs = [_chunk_epoch(chunk) for chunk in chunks]
        cuts = _recency_cuts(epochs)
        corpus = _corpus_totals(chunks, epochs, cuts)
        plan = _plan_probes(chunks, rng, cuts, probes=_PLAN_PROBES)
        probes = [probe for probe in plan.probes if probe.family in _SOURCE_FAMILIES]
        results = [_funnel(rig, probe, settle) for probe in probes]
        settle.settle(rig)
    settle_record = settle.record()
    _require_settled(settle_record)
    families: dict[str, dict[str, Any]] = {}
    for family in _SOURCE_FAMILIES:
        family_results = [result for result in results if result.family == family]
        families[family] = _family_metrics(family, family_results)
    windows = _window_checks(results, config)
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ"),
        "home": str(home),
        "profile_id": _PROFILE_ID,
        "seed": seed,
        "pre_clean": list(pre_clean),
        "copy_state": copy_state,
        "contract": contract,
        "model_staging": _staging_after_run(staging, home),
        "corpus": corpus,
        "plan": _plan_record(plan, [result.family for result in results]),
        "method": {
            "served_window": _TOP_K,
            "depth_multipliers": list(_DEPTH_STEPS),
            "candidate_window": "HybridConfig.vector_top_k (the hybrid vector track's ann width)",
            "window": windows["window"],
            "window_source": windows["window_source"],
            "decay_clock": "snapshot",
            "relaxed_window": "profile-only filter at the same depth multipliers",
            "gate_facts": "ScoreReader target facts read before recall; live retriever explicit filter",
            "config_source": "live retriever and assembler config",
            "wire_pool": "per-probe wire_pool_size (the post-floor fused pool, not the ann width)",
            "floor": config.min_similarity,
            "fates": list(_FATES),
        },
        "windows": windows,
        "settle": settle_record,
        "verification": plan.verification,
        "families": families,
        "aggregate": _aggregate_metrics(families),
        "probes": [asdict(result) for result in results],
        "disclosures": list(_DISCLOSURES),
    }


# ---------------------------------------------------------------- report


def _render_markdown(record: Mapping[str, Any]) -> str:
    """The human-readable funnel summary (the JSON carries the full detail)."""
    lines: list[str] = []
    append = lines.append
    method = record["method"]
    plan = record["plan"]
    corpus = record["corpus"]
    verification = record["verification"]
    staging = record["model_staging"]
    windows = record["windows"]
    settle = record["settle"]
    copy_state = record["copy_state"]
    append("# Recall coverage record")
    append("")
    append(f"- generated: {record['generated_at']}")
    append(f"- home: {record['home']}")
    append(f"- profile: {record['profile_id']} (seed {record['seed']})")
    append(f"- probes: {plan['run']} source-backed of {plan['requested']} planned")
    append(f"- plan quotas: {plan['quotas']} selected: {plan['selected']}")
    append(f"- planned, not run: {plan['not_run']}")
    append(f"- pre-clean: {record['pre_clean']}")
    append(
        f"- model staging: disposition={staging['disposition']} call-mode={staging['mode']}"
        f" source={staging.get('source')} embedder={staging['embedder']['version']}"
        f" files={staging['embedder']['files']}"
    )
    after = staging["after_run"]
    append(
        f"- embedder after run: version={after['embedder']['version']}"
        f" files={after['embedder']['files']}"
        f" changed={after['changed']} resolved={after['resolved']}"
    )
    append(
        f"- copy state: digest={copy_state['digest']} files={copy_state['files']}"
        f" recorded={copy_state['recorded']}"
    )
    append(f"- reinforcement settle: flushes={settle['flushes']} timeouts={settle['timeouts']}")
    append("")
    append("## Method")
    append("")
    append(f"- served window: top-{method['served_window']}")
    append(f"- candidate window: {method['candidate_window']}")
    append(f"- depth multipliers: {method['depth_multipliers']}")
    append(f"- similarity floor: {method['floor']}")
    append(f"- fates: {method['fates']}")
    append("")
    append("## Measured windows")
    append("")
    append(
        f"- window {windows['window']} from {windows['window_source']}"
        f" (graph {windows['graph_top_k']}, fused pool bound {windows['fused_pool_bound']})"
    )
    append(
        f"- largest wire pool {windows['max_wire_pool_size']}, largest vector hits"
        f" {windows['max_vector_hits']} over {windows['probes_checked']} probes"
    )
    append("")
    append("## Corpus totals (read from the copy before the first probe)")
    append("")
    append(f"- chunks: {corpus['total_chunks']} ({corpus['total_chars']} chars)")
    append(f"- hosts: {corpus['hosts']}")
    append(f"- recency bands: {corpus['recency_bands']}")
    append("")
    append("## Probe family invariants")
    append("")
    append(f"- paraphrase max source-content overlap: {verification['paraphrase_max_source_overlap']}")
    append(f"- exact min verbatim content-token hits: {verification['exact_min_token_hits']}")
    append(f"- checked: {verification['checked']}")
    append("")
    append("## Per-family funnel")
    append("")
    for family, metrics in record["families"].items():
        verdict = metrics["verdict"]
        append(f"### {family} ({metrics['probes']} probes)")
        append("")
        append(f"- fates: {metrics['fates']}")
        append(f"- fate rates: {metrics['fate_rates']}")
        append(f"- hit-rate@8: {metrics['hit_rate_at_8']}, ranks: {metrics['served_ranks']}")
        append(f"- ANN depth curve: {metrics['ann_depth_curve']}")
        append(f"- ANN depth recovery: {metrics['ann_depth_recovery']}")
        append(f"- gate-relaxed: {metrics['gate_relaxed']}")
        append(f"- source similarity: {metrics['source_similarity']}")
        append(f"- median served: {metrics['median_served_count']}")
        append(
            f"- truncation: entries={metrics['truncated_entries']}"
            f" ratio={metrics['truncated_ratio']}"
            f" probes={metrics['truncated_probes']}"
            f" hit={metrics['truncated_hits']}"
        )
        append(f"- verdict: dominant loss = {verdict['dominant_loss']} {verdict['loss_rates']}")
        append("")
    append("## Aggregate")
    append("")
    for key, value in record["aggregate"].items():
        append(f"- {key}: {value}")
    append("")
    append("## Disclosures")
    append("")
    for disclosure in record["disclosures"]:
        append(f"- {disclosure}")
    append("")
    append("## Probes (run order)")
    append("")
    append("| order | probe | family | window | fate | reason | rank | first depth | score | floor |")
    append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for index, probe in enumerate(record["probes"], start=1):
        append(
            f"| {index} | {probe['probe_id']} | {probe['family']} | {probe['window']}"
            f" | {probe['fate']} | {probe['reason']} | {probe['served_rank']}"
            f" | {probe['first_depth']} | {probe['source_score']} | {probe['floor']} |"
        )
    append("")
    return "\n".join(lines)


def write_report(record: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    """Write the JSON record and the Markdown summary (timestamped names, the
    eval artifact convention: <UTC-timestamp>-recall-coverage.{json,md}). The
    summary is rendered first so a render failure leaves no stale JSON."""
    summary = _render_markdown(record)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = f"{record['generated_at']}-recall-coverage"
    json_path = out_dir / f"{base}.json"
    md_path = out_dir / f"{base}.md"
    md_path.write_text(summary, encoding="utf-8")
    json_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return json_path, md_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recall coverage funnel diagnosis (eval only)")
    parser.add_argument(
        "--home",
        type=Path,
        required=True,
        help="corpus-copy home (never the installed runtime)",
    )
    parser.add_argument("--out", type=Path, default=Path("eval"), help="report output dir")
    parser.add_argument("--seed", type=int, default=20261127, help="sampling seed (recorded)")
    args = parser.parse_args(argv)
    try:
        record = run_coverage(args.home, seed=args.seed)
    except RuntimeError as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 2
    json_path, md_path = write_report(record, args.out)
    print(f"coverage record: {json_path}")
    print(f"summary: {md_path}")
    print(f"probes run: {record['plan']['run']} (seed {record['seed']})")
    for family, metrics in record["families"].items():
        print(
            f"{family}: probes={metrics['probes']} fates={metrics['fates']}"
            f" hit-rate@8={metrics['hit_rate_at_8']}"
            f" dominant-loss={metrics['verdict']['dominant_loss']}"
        )
    print(f"aggregate: {record['aggregate']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

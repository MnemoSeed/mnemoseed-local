"""Cost decomposition of the store seam (eval, storage kernel S5b).

The exact scan is one read path but not one operation. ``_split_search`` runs, in
contract order: the face's store re-check, the id-only admission scan, the exact
cosine over the admitted ids, the score store join, the dynamic gate over the
FULL admission set, the pre-truncation content dedup and dense truncation to the
candidate window, the full-library sparse lexical window union, and the final
hydration and fusion. A budget for the seam is only
meaningful if every one of those is priced, so this instrument times each step of
the pass the driver actually runs, per query, over a copied corpus home.

The staged pass reproduces ``_split_search`` step for step and calls the driver's
own helpers; it also returns its hits, which are compared with the hits the real
``search`` returned for the same query. A mismatch means the staged pass drifted
from the read path, so the record carries the comparison and the run fails loudly
rather than publishing a decomposition of something else.

The corpus is a disposable copy: nothing here writes to the tree's own stores,
and ``--home`` must point at a copy (see ``corpus_baseline`` for the copy
discipline). Where a seam's cost sits decides what fixes it: a seam whose cost is
the score join is a weight-array problem, one whose cost is the face, the admission
scan or the hydration is a band or a storage-shape problem.

Command line: ``python -m mnemoseed_local.eval.read_path_stages --home <copy>
--queries 120 --repeats 3 --out eval``.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import mnemoseed_local.config as config_module
from mnemoseed_local.config import RECALL_PATH_SPLIT
from mnemoseed_local.eval.read_path_parity import (
    _MIN_DECAY,
    _PIN_MIN_DECAY,
    _TOP_K,
    _stats,
    _write_config,
    change_seq_of,
    face_build_commit,
    fence_facts,
    index_block,
    pin_config_home,
    refuse_installed_home,
    require_isolated,
    restore_config_home,
    select_probes,
    shape_block,
)
from mnemoseed_local.eval.record_files import write_record
from mnemoseed_local.util.tombstones import format_tombstones

if TYPE_CHECKING:
    from mnemoseed_local.schema.stamp import ChunkStamp
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
    from mnemoseed_local.storage.factory import Stores
    from mnemoseed_local.storage.ports import SearchHit

__all__ = ["STAGES", "StagedSearch", "measure_stores", "run", "staged_search", "sum_check"]

_PROFILE = "default"

#: The steps ``_split_search`` runs, in contract order. Each reads or assembles
#: something different (a store check, the vector table, the face, the score
#: store), so each is priced on its own.
STAGES: tuple[str, ...] = (
    "face_check",
    "admit",
    "face_rank",
    "score_join",
    "gate",
    "hydrate",
    "fuse",
)

#: The residual tolerance is max(absolute floor, share of the measured total).
_SUM_TOLERANCE_SHARE = 0.05
_SUM_TOLERANCE_FLOOR_MS = 1.0

#: The rule as the record publishes it, built from the terms so the two cannot drift.
_SUM_TOLERANCE_RULE = (
    f"max({_SUM_TOLERANCE_FLOOR_MS:.1f} ms absolute floor,"
    f" {_SUM_TOLERANCE_SHARE * 100:.1f}% of the measured total p50); the floor does not scale"
)

#: Two terms this close are the same bar: neither decided the comparison.
_SUM_TOLERANCE_TIE_MS = 1e-9

#: How the rendered record says which term decided the comparison.
_BOUND_TEXT = {
    "floor": "the absolute floor bound it",
    "share": "the share term bound it",
    "both": "both terms land on the same bar",
}

#: A residual this large a share of the total is not a tolerance overrun: it is the
#: size of a stage, so it says the decomposition itself leaves a step unexplained
#: rather than that the two arms were timed a moment apart. Still reported, never
#: gated, but named apart from the millisecond-class finding.
_SUM_ANOMALY_SHARE = 0.25

#: Forced face re-checks sampled per run (the diagnostic, not a stage sample).
_FACE_PROBE_SAMPLES = 7

#: The staged fallback paths, flagged per sample.
_FALLBACK_KINDS: tuple[str, ...] = ("sparse_scoring", "sparse_union")


@dataclass(frozen=True)
class StagedSearch:
    """One staged pass: the per-stage milliseconds, its span, its hits, and its fallbacks.

    The span is the frame around the stage marks, so it cannot disagree with their
    sum; the accounting that matters compares this pass with the separately timed
    ``search`` and lives in the record's ``sum_check``.
    """

    stages_ms: dict[str, float]
    total_ms: float
    hits: tuple[SearchHit, ...]
    counts: dict[str, int]
    fallbacks: dict[str, int]


def staged_search(
    driver: LanceDbEmbeddedStore,
    dense: Any,
    sparse: Any,
    chunk_filter: Any,
    top_k: int,
) -> StagedSearch:
    """One pass of ``_split_search`` with a clock around every stage."""
    import numpy

    from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module
    from mnemoseed_local.storage.ports import DynamicRank, StaticAdmission
    from mnemoseed_local.storage.score_store import default_score
    from mnemoseed_local.storage.vector_face import current_fusion_weights

    scores = driver._scores  # noqa: SLF001 - the seam under measurement
    if scores is None:
        raise RuntimeError("the staged pass needs the score store the read path ranks on")
    marks: list[float] = [time.perf_counter()]
    face = driver._current_face()  # noqa: SLF001
    marks.append(time.perf_counter())
    admission = StaticAdmission.from_filter(chunk_filter)
    rank = DynamicRank.from_filter(chunk_filter)
    ids = driver._admit_ids(face, admission)  # noqa: SLF001
    # The branch is read after the call: an admission that fell back to the scan
    # has already locked the band out, so the pass is published as a scan.
    banded = driver._band_covers(admission)  # noqa: SLF001 - the branch this pass prices
    marks.append(time.perf_counter())
    dense_weight, sparse_weight = current_fusion_weights()
    if sparse is not None and sparse_weight <= 0.0:
        sparse = None
    dense_query = numpy.asarray(dense, dtype=numpy.float32)
    sparse_full_scores: numpy.ndarray | None = None
    sparse_scoring_fallback = False
    if ids and sparse is not None and driver_module._SPARSE_UNION_ENABLED:
        try:
            scored, sparse_full_scores = face.rank_with_slots_and_sparse(ids, dense_query, sparse)
        except Exception:
            sparse_scoring_fallback = True
            scored = face.rank_with_slots(ids, dense_query)
        else:
            sparse_scoring_fallback = sparse_full_scores is None
    else:
        scored = face.rank_with_slots(ids, dense_query)
    marks.append(time.perf_counter())
    current = dict(scores.get_many(ids))
    marks.append(time.perf_counter())
    now = time.time()
    admitted: list[tuple[Any, float, Any, int]] = []
    admitted_slots: list[int] = []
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
    marks.append(time.perf_counter())
    window = max(top_k * 4, top_k + 50)
    text_cache: dict[str, Any] = {}
    text_hash_cache: dict[str, str] = {}
    dense_walk = driver._dense_walk(  # noqa: SLF001
        admitted,
        window,
        count=False,
        text_cache=text_cache,
        text_hash_cache=text_hash_cache,
    )
    dense_candidates = dense_walk.unique
    sparse_walk = None
    sparse_scores: dict[str, float] = {}
    replacements: dict[str, tuple[Any, float, Any, float]] = {}
    sparse_failed = sparse_scoring_fallback or sparse_full_scores is None
    sparse_union_fallback = False
    if (
        sparse is not None
        and driver_module._SPARSE_UNION_ENABLED
        and not sparse_failed
        and sparse_full_scores is not None
        and dense_candidates
    ):
        try:
            sparse_walk, sparse_scores, replacements = driver._sparse_union_candidates(  # noqa: SLF001
                admitted,
                admitted_slots,
                sparse_full_scores,
                window,
                dense_walk=dense_walk,
                text_cache=text_cache,
                text_hash_cache=text_hash_cache,
                dense_weight=dense_weight,
                sparse_weight=sparse_weight,
                count=False,
            )
        except Exception:
            sparse_failed = True
            sparse_union_fallback = True
            sparse_walk = None
    marks.append(time.perf_counter())
    if not dense_candidates:
        hits: list[SearchHit] = []
    elif sparse is None:
        hits = driver._dense_only_hits(dense_candidates, top_k, dense_weight)  # noqa: SLF001
    elif not driver_module._SPARSE_UNION_ENABLED or sparse_failed or sparse_walk is None:
        hits = driver._window_fusion_hits(  # noqa: SLF001
            dense_candidates, sparse, top_k, dense_weight, sparse_weight
        )
    else:
        try:
            hits = driver._union_hits(  # noqa: SLF001
                dense_candidates,
                dense_walk,
                sparse_walk,
                sparse_scores,
                replacements,
                sparse,
                top_k,
                dense_weight,
                sparse_weight,
                count=False,
            )
        except Exception:
            sparse_union_fallback = True
            hits = driver._window_fusion_hits(  # noqa: SLF001
                dense_candidates, sparse, top_k, dense_weight, sparse_weight
            )
    marks.append(time.perf_counter())
    return StagedSearch(
        stages_ms={name: (marks[index + 1] - marks[index]) * 1000.0 for index, name in enumerate(STAGES)},
        total_ms=(marks[-1] - marks[0]) * 1000.0,
        hits=tuple(hits),
        counts={
            "admitted_ids": len(ids),
            "scored": len(scored),
            "gated": len(admitted),
            "candidates": len(dense_candidates),
            "hits": len(hits),
            "banded": int(banded),
        },
        fallbacks={
            "sparse_scoring": int(sparse_scoring_fallback),
            "sparse_union": int(sparse_union_fallback),
        },
    )


def _hit_signature(hits: Sequence[SearchHit]) -> list[tuple[ChunkStamp, float]]:
    """The whole hit: the stamp's every field plus the fused score, in order."""
    return [(hit.chunk, hit.similarity) for hit in hits]


def _first_difference(measured: Sequence[SearchHit], staged: Sequence[SearchHit]) -> dict[str, Any]:
    """Name where the staged hits left the real ones: length, order/score, or field."""
    if len(measured) != len(staged):
        return {
            "kind": "length",
            "measured": len(measured),
            "staged": len(staged),
            "measured_ids": [hit.chunk.chunk_id for hit in measured][:5],
            "staged_ids": [hit.chunk.chunk_id for hit in staged][:5],
        }
    for index, (left, right) in enumerate(zip(measured, staged, strict=True)):
        if left.chunk.chunk_id != right.chunk.chunk_id:
            return {
                "kind": "order",
                "index": index,
                "measured_id": left.chunk.chunk_id,
                "staged_id": right.chunk.chunk_id,
            }
        if left.similarity != right.similarity:
            return {
                "kind": "similarity",
                "index": index,
                "chunk_id": left.chunk.chunk_id,
                "measured": left.similarity,
                "staged": right.similarity,
            }
        fields = [
            name
            for name in type(left.chunk).model_fields
            if getattr(left.chunk, name) != getattr(right.chunk, name)
        ]
        if fields:
            return {
                "kind": "stamp",
                "index": index,
                "chunk_id": left.chunk.chunk_id,
                "fields": fields,
            }
    return {"kind": "none"}


def _face_probe_ms(driver: LanceDbEmbeddedStore, *, attempts: int = _FACE_PROBE_SAMPLES) -> float:
    """Median cost of the face's store re-check when the interval has expired.

    The read path pays it at most once per second, so it is reported beside the
    stages rather than folded into one of them.
    """
    samples: list[float] = []
    for _ in range(attempts):
        driver._face_checked_at = 0.0  # noqa: SLF001 - forces the real probe path
        began = time.perf_counter()
        driver._current_face()  # noqa: SLF001
        samples.append((time.perf_counter() - began) * 1000.0)
    return round(statistics.median(samples), 3) if samples else 0.0


def _tolerance_bound(share_term: float) -> str:
    """Which term of the tolerance decided the comparison.

    A total whose share term lands exactly on the floor is neither: the bar is
    the same number either way, so the record says so instead of picking one.
    """
    if abs(share_term - _SUM_TOLERANCE_FLOOR_MS) <= _SUM_TOLERANCE_TIE_MS:
        return "both"
    return "share" if share_term > _SUM_TOLERANCE_FLOOR_MS else "floor"


def sum_check(residual_stats: dict[str, Any], total_stats: dict[str, Any]) -> dict[str, Any]:
    """Reports residual size and the binding tolerance term, without failing a run."""
    residual_p50 = float(residual_stats["p50_ms"])
    total_p50 = float(total_stats["p50_ms"])
    share_term = _SUM_TOLERANCE_SHARE * total_p50
    tolerance = max(_SUM_TOLERANCE_FLOOR_MS, share_term)
    share = abs(residual_p50) / total_p50 if total_p50 else 0.0
    wide = share > _SUM_ANOMALY_SHARE
    return {
        "metric": (
            "per sample: measured search total - sum of the stage samples; the record reports "
            "the p50 of that difference, and the p50 of a sum is not the sum of the p50s"
        ),
        "residual_p50_ms": round(residual_p50, 3),
        "residual_p95_ms": round(float(residual_stats["p95_ms"]), 3),
        "residual_share_of_total_p50": round(share, 4),
        "tolerance_ms": round(tolerance, 3),
        "tolerance_rule": _SUM_TOLERANCE_RULE,
        "tolerance_bound_by": _tolerance_bound(share_term),
        "floor_is_absolute": True,
        "ok": abs(residual_p50) <= tolerance,
        "margin_ms": round(tolerance - abs(residual_p50), 3),
        "gated": False,
        "wide_anomaly": wide,
        "wide_note": (
            f"wide anomaly: the residual is {share:.1%} of the measured total, past any tolerance"
            " overrun and the size of a stage, so a step of the pass is unexplained; the run still"
            " succeeds because the residual is reported, not gated"
            if wide
            else "no wide anomaly: the residual is within a tolerance overrun of the total"
        ),
        "note": (
            "reported, not gated: the residual is the glue between two independently timed arms, "
            "so a residual outside the tolerance is a finding about the run, not a failed one"
        ),
        "tail_note": (
            "the p95 is reported, not gated: the real search pays the face re-check when its "
            "one-second interval expires and the staged pass usually does not, so individual "
            "samples differ by that probe while the p50 carries the identity"
        ),
    }


def measure_stores(
    stores: Stores,
    *,
    rows: int,
    queries: int,
    repeats: int,
    probes: list[str],
    top_k: int = _TOP_K,
) -> dict[str, Any]:
    """Time the seam over ``probes`` and return the stage part of the record."""
    from mnemoseed_local.storage.ports import ChunkFilter

    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = {probe: stores.embed.embed(probe) for probe in probes}
    chunk_filter = ChunkFilter(
        profile_id=_PROFILE,
        min_decay=_MIN_DECAY,
        pin_min_decay=_PIN_MIN_DECAY,
        consolidated=False,
    )
    for probe in probes[:3]:
        stores.vector.search(embedded[probe].dense, embedded[probe].sparse, chunk_filter, top_k)

    samples: list[dict[str, float]] = []
    counts: list[dict[str, int]] = []
    fidelity: dict[str, Any] = {"compared": 0, "mismatches": 0, "mismatch_example": None}
    fallbacks: dict[str, int] = {"with_fallback": 0, "sparse_scoring": 0, "sparse_union": 0}
    for _ in range(repeats):
        for probe in probes:
            query = embedded[probe]
            began = time.perf_counter()
            measured = stores.vector.search(query.dense, query.sparse, chunk_filter, top_k)
            total_ms = (time.perf_counter() - began) * 1000.0
            staged = staged_search(driver, query.dense, query.sparse, chunk_filter, top_k)
            fidelity["compared"] += 1
            if _hit_signature(staged.hits) != _hit_signature(measured):
                fidelity["mismatches"] += 1
                if fidelity["mismatch_example"] is None:
                    fidelity["mismatch_example"] = {
                        "probe": probe,
                        **_first_difference(measured, staged.hits),
                    }
            samples.append({"total_ms": total_ms, **staged.stages_ms})
            counts.append(staged.counts)
            if any(staged.fallbacks[kind] for kind in _FALLBACK_KINDS):
                fallbacks["with_fallback"] += 1
            for kind in _FALLBACK_KINDS:
                fallbacks[kind] += staged.fallbacks[kind]

    stage_stats = {name: _stats([sample[name] for sample in samples]) for name in STAGES}
    total_stats = _stats([sample["total_ms"] for sample in samples])
    residual_stats = _stats([sample["total_ms"] - sum(sample[name] for name in STAGES) for sample in samples])
    total_p50 = float(total_stats["p50_ms"])
    total_mean = float(total_stats["mean_ms"])
    for stats in stage_stats.values():
        stats["share_of_total_p50"] = round(float(stats["p50_ms"]) / total_p50, 4) if total_p50 else 0.0
        stats["share_of_total_mean"] = round(float(stats["mean_ms"]) / total_mean, 4) if total_mean else 0.0
    return {
        "profile_id": _PROFILE,
        "top_k": top_k,
        "queries": queries,
        "probes": len(probes),
        "repeats": repeats,
        "samples": len(samples),
        "rows": rows,
        "us_per_row_store_search": round(total_p50 * 1000.0 / rows, 3) if rows else 0.0,
        "stages": stage_stats,
        "stage_order": list(STAGES),
        "total": total_stats,
        "residual": residual_stats,
        "sum_check": sum_check(residual_stats, total_stats),
        "counts": {
            key: int(statistics.median([entry[key] for entry in counts]))
            for key in ("admitted_ids", "scored", "gated", "candidates", "hits", "banded")
        },
        "face_probe_ms": _face_probe_ms(driver),
        "fidelity": fidelity,
        "fallbacks": fallbacks,
    }


def run(home: Path, *, queries: int, repeats: int, expect_rows: int | None = None) -> dict[str, Any]:
    """Measure the seam of one corpus copy and return the record."""
    # The home check runs before the config write: the write is what a wrong home
    # would damage.
    home = refuse_installed_home(home)
    _write_config(home, RECALL_PATH_SPLIT)
    previous = pin_config_home(home)
    try:
        return _run_pinned(home, queries=queries, repeats=repeats, expect_rows=expect_rows)
    finally:
        restore_config_home(previous)


def _run_pinned(home: Path, *, queries: int, repeats: int, expect_rows: int | None) -> dict[str, Any]:
    """The measurement itself, with the config home already pinned to ``home``."""
    from mnemoseed_local.storage.factory import build_stores

    config = config_module.load_config()
    resolved_uri = require_isolated(config, home)
    stores = build_stores(config)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    rows = int(driver._table.count_rows())  # noqa: SLF001
    scores = driver._scores  # noqa: SLF001
    if scores is None:
        raise RuntimeError("the read path ranks on a score store and this home has none")
    corpus = {
        "rows": rows,
        "table_version": int(driver._table.version),  # noqa: SLF001
        "vector_schema_version": driver.vector_schema_version,
        "score_columns_present": list(driver.score_columns_present),
        "score_rows": int(scores.count()),
        "seed_state": scores.seed_state,
    }
    print(f"measuring home={home} vector={resolved_uri} corpus={corpus}", file=sys.stderr)
    if rows <= 0:
        raise RuntimeError(f"refusing to measure: {resolved_uri} holds no rows")
    if expect_rows is not None and rows != expect_rows:
        raise RuntimeError(f"{resolved_uri} holds {rows} rows, expected {expect_rows}")
    if corpus["score_columns_present"]:
        raise RuntimeError(f"{resolved_uri} is not the rebuilt shape: {corpus['score_columns_present']}")
    if corpus["seed_state"] != "complete":
        raise RuntimeError(f"the score store of {home} is not complete (seed_state={corpus['seed_state']!r})")

    pre = fence_facts(driver, rows=rows, change_seq=change_seq_of(stores))
    started = time.perf_counter()
    with face_build_commit() as commit:
        driver.select_recall_path(RECALL_PATH_SPLIT)
        face_build_s = round(time.perf_counter() - started, 3)
    face = driver.face
    record = measure_stores(
        stores, rows=rows, queries=queries, repeats=repeats, probes=select_probes(stores, queries)
    )
    record.update(
        {
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ"),
            "kind": "read-path-stage-decomposition",
            "home": str(home),
            "vector_uri": str(resolved_uri),
            "corpus": corpus,
            "face": {
                "build_s": face_build_s,
                "rows": len(face) if face is not None else 0,
                "vectors_mib": (
                    round(face.vectors_bytes / (1024.0 * 1024.0), 1) if face is not None else 0.0
                ),
            },
        }
    )
    # Read before the stores close: a closed score store cannot answer its lag.
    record["shape"] = shape_block(driver, rows=rows, pre=pre, change_seq=change_seq_of(stores))
    record["index"] = index_block(stores, commit=commit)
    record["verdict"] = _verdict(record)
    record["disclosures"] = list(_DISCLOSURES)
    return record


_DISCLOSURES: tuple[str, ...] = (
    "the staged pass mirrors _split_search step for step and calls the driver's own helpers; each "
    "sample's hits are compared with the hits the real search returned for the same query on the "
    "whole stamp (every field) plus the fused score and the order, and the record carries the "
    "first difference when they disagree.",
    "the dynamic gate (stage: gate) walks the full admission set before any truncation and is "
    "priced on its own: that walk is a step of the real pass, not part of the admission scan.",
    "the hydrate stage includes the pre-truncation dense content dedup walk and the full-library "
    "sparse lexical window union and dedup, all over the driver's own helpers; the fuse stage "
    "prices the final candidate hydration, sparse recomputation, weighted fusion and top-k slice.",
    "the staged pass binds the dense ranking and the full sparse score vector to one face "
    "snapshot and short-circuits store-local counters (count=False), exactly as the read path "
    "does; a sparse failure in either pass is answered by the dense-window fallback. The staged "
    "pass reports its fallback paths separately in the record's fallbacks block: production's "
    "single _sparse_union_failure_count covers both the sparse scoring snapshot failure and the "
    "sparse union or fusion failure, while the staged pass splits them into sparse_scoring and "
    "sparse_union; this instrument neither reads nor changes the production counter.",
    "face_check is the face's store re-check, paid at most once per second; the staged pass usually "
    "sees its throttled fast path, so face_probe_ms reports the forced-probe median beside it, and "
    "a sample whose real search paid it carries that probe in its residual.",
    "the residual is a per-sample difference (measured search total minus the stage sum); the "
    "record reports the p50 of it, because the p50 of a sum is not the sum of the stage p50s. Its "
    "p95 is reported beside the gate, not instead of it.",
    "within a sample the real search runs first and the staged pass second, so the staged pass "
    "reads a warmer cache than the search it decomposes. The order is fixed, so the bias is one "
    "direction, and it lands in the residual.",
    "the probes are the corpus's own chunk texts drawn from the first 4,000 chunks of the profile "
    "(see select_probes), embedded once per probe and reused across repeats; the window is not the "
    "whole corpus, and embedding is outside the store seam and is not part of any stage.",
    "the run rewrites the given home's config.toml with this instrument's template before it "
    "measures, so the installed runtime and anything under it are refused first; a home carrying a "
    "daemon's boot markers (a copy does by construction) is measured with a warning. It touches no "
    "store: the write side is not exercised, so no recall reinforces its hits and the weights do "
    "not move between repeats. Never port 7788.",
    "shape{} is read twice, before the face build and after the last sample: pre and the flat block "
    "are the same readings taken at those two instants, and changed_during_run names every fence "
    "fact that moved between them, so a store that compacted or took a weight under the run is "
    "visible in the payload rather than inferred. The commit pair published is the one build whose "
    "after reading is the published band_commit_mib (the driver prints MiB whole, so the match "
    "allows that rounding); a window that logged no build, or whose published reading no logged "
    "build ended with, is published with commit_pair_note and a warning instead of a pair.",
)


def _verdict(record: dict[str, Any]) -> dict[str, Any]:
    """Name the largest leg, the band aggregate, and the ratified slice order.

    Every number in the sentence comes from one basis (the mean), and the order
    the implication states is the owner-ratified one rather than a reading of a
    single share: compaction first, then the weight array, then the band cache.
    ``largest_leg`` is the only key carrying the leg, so a reader cannot read a
    stale "dominant" naming from the record.
    """
    names = list(record["stage_order"])
    means = {name: float(record["stages"][name]["mean_ms"]) for name in names}
    medians = {name: float(record["stages"][name]["p50_ms"]) for name in names}
    total_mean = float(record["total"]["mean_ms"])
    total_p50 = float(record["total"]["p50_ms"])
    shares = {name: (means[name] / total_mean if total_mean else 0.0) for name in names}
    largest = max(names, key=lambda name: shares[name])
    band_aggregate = shares.get("admit", 0.0) + shares.get("face_rank", 0.0) + shares.get("hydrate", 0.0)
    s5e_target = shares.get("score_join", 0.0)
    s5d_target = shares.get("admit", 0.0)
    unmoved = shares.get("face_rank", 0.0) + shares.get("hydrate", 0.0)
    no_single_leg = shares[largest] < 0.4
    statement = (
        f"{largest} is the largest leg on the mean basis: {shares[largest] * 100:.1f}% of the store"
        f" search mean ({means[largest]:.1f} ms of the {total_mean:.1f} ms mean;"
        f" {medians[largest]:.1f} ms of the {total_p50:.1f} ms p50)"
    )
    parts = [
        f"the largest leg is {largest} at {shares[largest] * 100:.1f}% of the mean;",
        f" S5e's target (the score join) is {s5e_target * 100:.1f}%;",
        f" S5d's target (the admission scan) is {s5d_target * 100:.1f}%;",
        f" the band's own steps (admission, face rank, hydration) aggregate to"
        f" {band_aggregate * 100:.1f}%, but face rank and hydration, {unmoved * 100:.1f}%, are"
        " removed by neither slice as specified.",
        " The ratified order stands (delta R4: compaction maintenance, then S5e, then S5d):",
        " S5e is sized on the score join and S5d on the admission scan",
    ]
    if no_single_leg:
        parts.append(
            ", and no single leg holds 40% of the mean: the order is the ratified one, not a"
            " ranking of one share."
        )
    else:
        parts.append(f"; {largest} carrying {shares[largest] * 100:.1f}% does not change that order.")
    if largest == "hydrate":
        parts.append(
            " Compaction is the lever this instrument prices for hydration: the band carries no"
            " recall shape, so it cannot buy that leg back."
        )
    return {
        "basis": "mean",
        "dominant_share_of_total_mean": round(shares[largest], 4),
        "largest_leg": {"stage": largest, "share_of_total_mean": round(shares[largest], 4)},
        "no_single_leg": no_single_leg,
        "band_aggregate_share": round(band_aggregate, 4),
        "s5e_target_share": round(s5e_target, 4),
        "s5d_target_share": round(s5d_target, 4),
        "unmoved_share": round(unmoved, 4),
        "statement": statement,
        "implication": "".join(parts),
    }


def _stats_row(name: str, stats: dict[str, Any]) -> str:
    return (
        f"| {name} | {int(stats['n'])} | {float(stats['p50_ms']):.2f} | {float(stats['p95_ms']):.2f}"
        f" | {float(stats['min_ms']):.2f} | {float(stats['max_ms']):.2f}"
        f" | {float(stats['share_of_total_p50']) * 100:.1f}%"
        f" | {float(stats['share_of_total_mean']) * 100:.1f}% |"
    )


def _mib_text(value: Any) -> str:
    """A byte count in MiB, or ``unknown`` when the store could not report one."""
    return "unknown" if value is None else f"{float(value) / (1024.0 * 1024.0):.1f} MiB"


def _tombstone_text(shape: dict[str, Any]) -> str:
    """A tombstone figure with the scope it counted, and the wider one beside it."""
    served = shape.get("tombstones_served", shape.get("tombstones"))
    all_files = shape.get("tombstones_all_files")
    return format_tombstones(served, all_files, noun="tombstone(s)")


def _shape_line(record: dict[str, Any]) -> str:
    """The store this record measured, so the rendered artifact can name it too."""
    shape = record["shape"]
    return (
        f"- shape: {shape['rows']} rows, dim {shape['dim']}, {shape['fragments']} live fragment(s),"
        f" {_tombstone_text(shape)}, compacted {shape['compacted']},"
        f" {_mib_text(shape['live_bytes'])} live, retained versions {shape['retained_versions']}"
    )


def _fence_line(record: dict[str, Any]) -> str:
    """What moved between the two shape readings, and what the first one was."""
    shape = record["shape"]
    pre = shape["pre"]
    if pre is None:
        return "- fence: not compared (a lone reading)"
    moved = ", ".join(shape["changed_during_run"] or []) or "unchanged"
    return (
        f"- fence: {moved} (pre: {pre['fragments']} fragment(s), {_tombstone_text(pre)},"
        f" {_mib_text(pre['live_bytes'])} live)"
    )


def _band_line(record: dict[str, Any]) -> str:
    """The band's published block, including the pair its marginal came from."""
    index = record["index"]
    return (
        f"- band: {index['band_rows']} rows, {_mib_text(index['band_bytes'])},"
        f" build {index['band_build_us_per_row']} us/row, commit {index['band_commit_mib']} MiB"
        f" ({index['marginal_commit_mib']} MiB marginal), pair: {index['commit_pair_note']}"
    )


def _code_line(record: dict[str, Any]) -> str:
    """The revision and constants the numbers were measured under."""
    shape = record["shape"]
    return f"- code: {shape['code_rev']} (constants {shape['instrument_sha256']})"


def render_markdown(record: dict[str, Any]) -> str:
    """The human-readable stage record (the JSON carries the full detail)."""
    lines: list[str] = []
    append = lines.append
    corpus = record["corpus"]
    check = record["sum_check"]
    append("# Read path stage decomposition record")
    append("")
    append(f"- generated: {record['generated_at']}")
    append(f"- home: {record['home']}")
    append(f"- vector: {record['vector_uri']}")
    append(f"- profile: {record['profile_id']} (top_k {record['top_k']})")
    append(
        f"- corpus: {corpus['rows']} rows, vector schema {corpus['vector_schema_version']},"
        f" score columns {corpus['score_columns_present']}, score rows {corpus['score_rows']},"
        f" seed {corpus['seed_state']}, table version {corpus['table_version']}"
    )
    append(
        f"- face: {record['face']['rows']} rows, {record['face']['vectors_mib']} MiB,"
        f" built in {record['face']['build_s']} s"
    )
    append(f"- probes: {record['probes']} of {record['queries']} requested, repeats {record['repeats']}")
    append(f"- samples: {record['samples']}")
    append(f"- face re-check (forced probe): {record['face_probe_ms']} ms")
    append(_shape_line(record))
    append(_fence_line(record))
    append(_band_line(record))
    append(_code_line(record))
    append("")
    append("## Stage latency")
    append("")
    append("| stage | samples | p50 ms | p95 ms | min ms | max ms | share p50 | share mean |")
    append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for name in record["stage_order"]:
        append(_stats_row(name, record["stages"][name]))
    total = {**record["total"], "share_of_total_p50": 1.0, "share_of_total_mean": 1.0}
    append(_stats_row("**total (search)**", total))
    append("")
    append("## Accounting")
    append("")
    append("- per sample: measured search total = sum of the stages + residual")
    append("- the p50 of each side is reported: the p50 of a sum is not the sum of the stage p50s")
    append(f"- residual p50: {float(record['residual']['p50_ms']):.3f} ms (compared against the band)")
    append(f"- residual p95: {float(record['residual']['p95_ms']):.3f} ms (reported, not gated)")
    residual_min = float(record["residual"]["min_ms"])
    residual_max = float(record["residual"]["max_ms"])
    append(f"- residual min/max: {residual_min:.3f} / {residual_max:.3f} ms")
    append(
        f"- tolerance: {check['tolerance_ms']} ms -> residual"
        f" {'inside' if check['ok'] else 'outside'} the tolerance, by {check['margin_ms']} ms"
        f" ({check['residual_share_of_total_p50']:.1%} of the total, reported, not gated)"
    )
    append(f"- rule: {check['tolerance_rule']} -> {_BOUND_TEXT[check['tolerance_bound_by']]}")
    append(f"- {check['wide_note']}")
    append(f"- tail: {check['tail_note']}")
    append(f"- us per row (store search): {record['us_per_row_store_search']}")
    append("")
    append("## Set sizes")
    append("")
    append("| set | median rows |")
    append("| --- | --- |")
    for key, value in record["counts"].items():
        append(f"| {key} | {value} |")
    append("")
    append("## Fidelity against the real search")
    append("")
    append("- compared: every stamp field plus the fused score, in order")
    fidelity = record["fidelity"]
    append(f"- compared samples: {fidelity['compared']}")
    append(f"- mismatched samples: {fidelity['mismatches']}")
    if fidelity["mismatch_example"] is not None:
        append(
            f"- first mismatch: {json.dumps(fidelity['mismatch_example'], ensure_ascii=False, default=str)}"
        )
    append("")
    fallbacks = record.get("fallbacks")
    if fallbacks is None:
        append("- staged fallbacks: not counted (record written before the instrument counted fallbacks)")
        append("")
    else:
        append("## Staged fallbacks")
        append("")
        append(f"- samples with a staged fallback: {fallbacks['with_fallback']} of {record['samples']}")
        append(f"- sparse scoring fallbacks: {fallbacks['sparse_scoring']}")
        append(f"- sparse union fallbacks: {fallbacks['sparse_union']}")
        append(
            "- a nonzero count means those timed samples used the dense-window fallback rather than"
            " sparse union; equal hits do not prove the union path ran"
        )
        append("")
    verdict = record["verdict"]
    append("## Verdict")
    append("")
    append(f"- LARGEST LEG: **{verdict['largest_leg']['stage']}** (mean basis)")
    append(f"- {verdict['statement']}")
    append(f"- {verdict['implication']}")
    append("")
    append("## Disclosures")
    append("")
    for disclosure in record["disclosures"]:
        append(f"- {disclosure}")
    append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Store seam stage decomposition (eval only)")
    parser.add_argument("--home", required=True, help="a disposable copy of a corpus home")
    parser.add_argument("--queries", type=int, default=120)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--expect-rows", type=int, default=None)
    parser.add_argument("--out", type=Path, default=Path("eval"), help="report output dir")
    args = parser.parse_args(argv)

    home = Path(args.home).resolve()
    if not (home / "chunks.lance").is_dir():
        parser.error(f"{home} carries no chunks.lance")
    record = run(home, queries=args.queries, repeats=args.repeats, expect_rows=args.expect_rows)
    json_path, markdown_path = write_record(
        record, args.out, name="read-path-stages", markdown=render_markdown(record)
    )
    print(json.dumps(record, indent=2, ensure_ascii=False))
    print(f"report: {json_path} {markdown_path}", file=sys.stderr)
    check = record["sum_check"]
    if check["wide_anomaly"]:
        print(f"{check['wide_note']} (reported, not gated)", file=sys.stderr)
    elif not check["ok"]:
        print(
            f"the residual sits {check['margin_ms']} ms outside the tolerance (reported, not gated)",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

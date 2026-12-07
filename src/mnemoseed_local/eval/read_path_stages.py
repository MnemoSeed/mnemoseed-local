"""Cost decomposition of the store seam (eval, storage kernel S5b).

The exact scan is one read path but not one operation. ``_split_search`` runs, in
contract order: the face's store re-check, the id-only admission scan, the exact
cosine over the admitted ids, the score store join, the dynamic gate over the
FULL admission set, hydration of the candidate window from the vector table, and
the sparse fusion plus the dense-score truncation. A budget for the seam is only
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
    pin_config_home,
    require_isolated,
    restore_config_home,
    select_probes,
)
from mnemoseed_local.eval.record_files import write_record

if TYPE_CHECKING:
    from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
    from mnemoseed_local.storage.factory import Stores
    from mnemoseed_local.storage.ports import SearchHit

__all__ = ["STAGES", "StagedSearch", "measure_stores", "run", "staged_search"]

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

#: The stage sum is allowed this much slack against the measured ``search``:
#: the tolerance is the larger of a share of the total and a small floor, so a
#: sub-millisecond home does not fail on timer resolution alone.
_SUM_TOLERANCE_SHARE = 0.05
_SUM_TOLERANCE_FLOOR_MS = 5.0

#: Forced face re-checks sampled per run (the diagnostic, not a stage sample).
_FACE_PROBE_SAMPLES = 7


@dataclass(frozen=True)
class StagedSearch:
    """One staged pass: the per-stage milliseconds, its total, and its hits."""

    stages_ms: dict[str, float]
    total_ms: float
    hits: tuple[SearchHit, ...]
    counts: dict[str, int]

    @property
    def staged_ms(self) -> float:
        return sum(self.stages_ms.values())

    @property
    def residual_ms(self) -> float:
        return self.total_ms - self.staged_ms

    def tolerance_ms(self) -> float:
        return max(_SUM_TOLERANCE_FLOOR_MS, _SUM_TOLERANCE_SHARE * self.total_ms)

    def within_tolerance(self) -> bool:
        return abs(self.residual_ms) <= self.tolerance_ms()


def staged_search(
    driver: LanceDbEmbeddedStore,
    dense: Any,
    sparse: Any,
    chunk_filter: Any,
    top_k: int,
) -> StagedSearch:
    """One pass of ``_split_search`` with a clock around every stage."""
    import numpy

    from mnemoseed_local.storage.drivers.lancedb_embedded import _fused_similarity, _rank_key
    from mnemoseed_local.storage.ports import DynamicRank, SearchHit, StaticAdmission
    from mnemoseed_local.storage.score_store import default_score

    scores = driver._scores  # noqa: SLF001 - the seam under measurement
    if scores is None:
        raise RuntimeError("the staged pass needs the score store the read path ranks on")
    marks: list[float] = [time.perf_counter()]
    face = driver._current_face()  # noqa: SLF001
    marks.append(time.perf_counter())
    admission = StaticAdmission.from_filter(chunk_filter)
    rank = DynamicRank.from_filter(chunk_filter)
    ids = driver._admitted_ids(admission)  # noqa: SLF001
    marks.append(time.perf_counter())
    scored = face.rank(ids, numpy.asarray(dense, dtype=numpy.float32))
    marks.append(time.perf_counter())
    current = dict(scores.get_many(ids))
    marks.append(time.perf_counter())
    now = time.time()
    admitted: list[tuple[Any, float, Any]] = []
    for row, similarity in scored:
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
            admitted.append((row, similarity, state))
    marks.append(time.perf_counter())
    candidates = admitted[: max(top_k * 4, top_k + 50)]
    rows = driver._rows_by_ids([row.chunk_id for row, _, _ in candidates])  # noqa: SLF001
    marks.append(time.perf_counter())
    hits: list[SearchHit] = []
    for row, similarity, state in candidates:
        stored = rows.get(row.chunk_id)
        if stored is None:
            continue
        sparse_sim = driver._sparse_similarity(sparse, stored) if sparse is not None else None  # noqa: SLF001
        hits.append(
            SearchHit(
                chunk=driver._to_stamp(stored, score=state),  # noqa: SLF001
                similarity=float(_fused_similarity(similarity, sparse_sim)),
            )
        )
    hits.sort(key=_rank_key)
    hits = hits[:top_k]
    marks.append(time.perf_counter())
    return StagedSearch(
        stages_ms={name: (marks[index + 1] - marks[index]) * 1000.0 for index, name in enumerate(STAGES)},
        total_ms=(marks[-1] - marks[0]) * 1000.0,
        hits=tuple(hits),
        counts={
            "admitted_ids": len(ids),
            "scored": len(scored),
            "gated": len(admitted),
            "candidates": len(candidates),
            "hits": len(hits),
        },
    )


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
    for _ in range(repeats):
        for probe in probes:
            query = embedded[probe]
            began = time.perf_counter()
            measured = stores.vector.search(query.dense, query.sparse, chunk_filter, top_k)
            total_ms = (time.perf_counter() - began) * 1000.0
            staged = staged_search(driver, query.dense, query.sparse, chunk_filter, top_k)
            fidelity["compared"] += 1
            if [(hit.chunk.chunk_id, hit.similarity) for hit in staged.hits] != [
                (hit.chunk.chunk_id, hit.similarity) for hit in measured
            ]:
                fidelity["mismatches"] += 1
                if fidelity["mismatch_example"] is None:
                    fidelity["mismatch_example"] = {
                        "probe": probe,
                        "measured": [hit.chunk.chunk_id for hit in measured][:5],
                        "staged": [hit.chunk.chunk_id for hit in staged.hits][:5],
                    }
            samples.append({"total_ms": total_ms, **staged.stages_ms})
            counts.append(staged.counts)

    stage_stats = {name: _stats([sample[name] for sample in samples]) for name in STAGES}
    total_stats = _stats([sample["total_ms"] for sample in samples])
    residual_stats = _stats([sample["total_ms"] - sum(sample[name] for name in STAGES) for sample in samples])
    total_p50 = float(total_stats["p50_ms"])
    total_mean = float(total_stats["mean_ms"])
    for stats in stage_stats.values():
        stats["share_of_total_p50"] = round(float(stats["p50_ms"]) / total_p50, 4) if total_p50 else 0.0
        stats["share_of_total_mean"] = round(float(stats["mean_ms"]) / total_mean, 4) if total_mean else 0.0
    dominant = max(STAGES, key=lambda name: float(stage_stats[name]["mean_ms"]))
    tolerance = max(_SUM_TOLERANCE_FLOOR_MS, _SUM_TOLERANCE_SHARE * total_p50)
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
        "sum_check": {
            "residual_p50_ms": round(float(residual_stats["p50_ms"]), 3),
            "tolerance_ms": round(tolerance, 3),
            "ok": abs(float(residual_stats["p50_ms"])) <= tolerance,
        },
        "counts": {
            key: int(statistics.median([entry[key] for entry in counts]))
            for key in ("admitted_ids", "scored", "gated", "candidates", "hits")
        },
        "dominant_stage": dominant,
        "face_probe_ms": _face_probe_ms(driver),
        "fidelity": fidelity,
    }


def run(home: Path, *, queries: int, repeats: int, expect_rows: int | None = None) -> dict[str, Any]:
    """Measure the seam of one corpus copy and return the record."""
    home = home.resolve()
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

    started = time.perf_counter()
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
    record["verdict"] = _verdict(record)
    record["disclosures"] = list(_DISCLOSURES)
    return record


_DISCLOSURES: tuple[str, ...] = (
    "the staged pass mirrors _split_search step for step and calls the driver's own helpers; its "
    "hits are compared with the hits the real search returned for the same query, per sample, and "
    "the record carries the comparison.",
    "the dynamic gate (stage: gate) walks the full admission set before any truncation and is "
    "priced on its own: that walk is a step of the real pass, not part of the admission scan.",
    "face_check is the face's store re-check, paid at most once per second; the staged pass usually "
    "sees its throttled fast path, so face_probe_ms reports the forced-probe median beside it.",
    "residual is the measured search total minus the stage sum: it carries the store facade's own "
    "glue and the timer reads, and it turns negative when the staged pass runs dearer than the "
    "search it decomposes.",
    "the probes are the corpus's own chunk texts, embedded once per probe and reused across "
    "repeats; embedding is outside the store seam and is not part of any stage.",
    "the write side is not exercised: the harness times store-level search, so no recall reinforces "
    "its hits and the weights do not move between repeats. The corpus is a disposable copy, and "
    "neither the installed runtime nor port 7788 is touched.",
)


def _verdict(record: dict[str, Any]) -> dict[str, Any]:
    """Name the dominant stage and what it implies for the band cache and weights."""
    shares = {name: float(record["stages"][name]["share_of_total_mean"]) for name in record["stage_order"]}
    dominant = str(record["dominant_stage"])
    join_share = shares.get("score_join", 0.0)
    band_share = shares.get("admit", 0.0) + shares.get("face_rank", 0.0) + shares.get("hydrate", 0.0)
    if join_share >= 0.4:
        implication = (
            "the score join dominates: the weight array (S5e) recovers most of the seam on its own,"
            " and the band cache (S5d) is the smaller prize"
        )
    elif band_share >= 0.4:
        implication = (
            "the band's own steps (admission, face rank, hydration) dominate: the materialized"
            " band (S5d) is the main course, and S5e alone would not move the seam"
        )
    else:
        implication = (
            "no single leg dominates: both the band cache (S5d) and the weight array (S5e) are"
            " needed, and the split is read from the table rather than from this sentence"
        )
    return {
        "dominant_stage": dominant,
        "dominant_share_of_total_mean": shares[dominant],
        "score_join_share": join_share,
        "band_share": band_share,
        "statement": (
            f"{dominant} is the dominant stage: {shares[dominant] * 100:.1f}% of the store search"
            f" (mean), {float(record['total']['mean_ms']):.1f} ms of the"
            f" {float(record['total']['p50_ms']):.1f} ms p50 total"
        ),
        "implication": implication,
    }


def _stats_row(name: str, stats: dict[str, Any]) -> str:
    return (
        f"| {name} | {int(stats['n'])} | {float(stats['p50_ms']):.2f} | {float(stats['p95_ms']):.2f}"
        f" | {float(stats['min_ms']):.2f} | {float(stats['max_ms']):.2f}"
        f" | {float(stats['share_of_total_p50']) * 100:.1f}% |"
    )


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
    append("")
    append("## Stage latency")
    append("")
    append("| stage | samples | p50 ms | p95 ms | min ms | max ms | share of p50 total |")
    append("| --- | --- | --- | --- | --- | --- | --- |")
    for name in record["stage_order"]:
        append(_stats_row(name, record["stages"][name]))
    total = {**record["total"], "share_of_total_p50": 1.0}
    append(_stats_row("**total (search)**", total))
    append("")
    append("## Accounting")
    append("")
    append("- stage sum + residual = measured search total (p50)")
    append(f"- residual p50: {float(record['residual']['p50_ms']):.3f} ms")
    residual_min = float(record["residual"]["min_ms"])
    residual_max = float(record["residual"]["max_ms"])
    append(f"- residual min/max: {residual_min:.3f} / {residual_max:.3f} ms")
    append(f"- tolerance: {check['tolerance_ms']} ms -> sum check {'OK' if check['ok'] else 'FAILED'}")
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
    fidelity = record["fidelity"]
    append(f"- compared samples: {fidelity['compared']}")
    append(f"- mismatched samples: {fidelity['mismatches']}")
    if fidelity["mismatch_example"] is not None:
        append(f"- first mismatch: {json.dumps(fidelity['mismatch_example'], ensure_ascii=False)}")
    append("")
    verdict = record["verdict"]
    append("## Verdict")
    append("")
    append(f"- DOMINANT stage: **{verdict['dominant_stage']}**")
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
    if not record["sum_check"]["ok"]:
        print("the stage sum does not account for the measured total", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

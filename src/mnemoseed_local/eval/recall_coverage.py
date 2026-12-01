"""Recall-coverage funnel diagnosis over a copied corpus home (eval only).

The corpus baseline measures how often a seeded probe brings its source chunk
back within the served top-8; this module answers WHERE the missing ones die.
Every source-backed probe is pushed through the retrieval funnel on the same
copy and classified by the stage that loses it:

- ``SERVED``: the source is in the served set (its rank is recorded);
- ``POOL_MISS``: the source is absent from the hybrid's ANN candidate window
  (membership is measured again at twice and four times that width, so ANN
  depth shows up as its own axis);
- ``FLOOR_KILLED``: the source is a candidate whose fused score sits below the
  store's ``min_similarity`` floor;
- ``BUDGET_KILLED``: the source clears the floor but the assembler's budget
  leaves it out of the served set.

The probe plan is the baseline's own (same seed, 30 paraphrase + 30 exact from
the stratified order); the disjoint family is planned for the invariant checks
but never run. Pool membership comes from direct ANN searches with the query's
own embedding and the store filter the hybrid's vector track passes; the served
set comes from the wire recall. The daemon boots against the copy on a spare
loopback port, never port 7788 and never the installed runtime.

Command line: ``python -m mnemoseed_local.eval.recall_coverage --home
eval/corpus-baseline-home --out eval``.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from mnemoseed_local.eval.bridge_sweep import SweepRig, _config_toml
from mnemoseed_local.eval.corpus_baseline import (
    _FAMILIES,
    _PER_FAMILY,
    _PROFILE_ID,
    _SOURCE_FAMILIES,
    _TOP_K,
    Probe,
    _chunk_epoch,
    _corpus_totals,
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
from mnemoseed_local.eval.recall_harness import _LOOPBACK_HOST, _spare_loopback_port
from mnemoseed_local.retrieve.hybrid import HybridConfig
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import ChunkFilter

# ---------------------------------------------------------------- constants

#: The plan width the baseline uses (its per-family quota over its families).
_PLAN_PROBES = _PER_FAMILY * len(_FAMILIES)

#: Candidate-window multipliers measured per probe: the operative window and
#: the two deeper windows that expose ANN-depth sensitivity.
_DEPTH_STEPS: tuple[int, ...] = (1, 2, 4)
_DEPTH_LABELS: tuple[str, ...] = ("k", "2k", "4k")

#: The funnel fates, and the loss fates a verdict ranks.
_FATES: tuple[str, ...] = ("SERVED", "POOL_MISS", "FLOOR_KILLED", "BUDGET_KILLED")
_LOSS_FATES: tuple[str, ...] = ("POOL_MISS", "FLOOR_KILLED", "BUDGET_KILLED")

#: Files a previous boot leaves in the copy; removed before the manifest check
#: so the copied store set can be verified (the stores are never touched).
_BOOT_ARTIFACTS: tuple[str, ...] = ("daemon.log", "daemon.err.log", "daemon.out.log", "journal.jsonl")
_BOOT_ARTIFACT_DIRS: tuple[str, ...] = ("eval", "secrets")

_DISCLOSURES: tuple[str, ...] = (
    "/memory/recall is fire-and-forget on the daemon: each probe serves and reinforces its "
    "served chunks on the copy, so decay weights and last_reinforced stamps drift while the "
    "run proceeds.",
    "corpus totals are read from the copy before the first probe runs (the ground-truth "
    "snapshot of the copy as handed to the run).",
    "the daemon boots against the copy on a spare loopback port; port 7788 and the installed "
    "runtime are never touched.",
    "pool membership is measured by direct ANN searches on the query's own embedding and the "
    "store filter the hybrid's vector track passes; the deeper windows are diagnostic, not a "
    "proposed setting.",
    "a pool-missing source carries no fused score: its similarity is bounded above by the last "
    "candidate's fused score at the deepest measured window.",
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


@dataclass(frozen=True)
class FunnelResult:
    """One source-backed probe's full funnel measurement."""

    probe_id: str
    family: str
    source_chunk_id: str
    query: str
    host_band: str
    recency_band: str
    source_excerpt: str
    content_token_hits: int
    window: int
    depths: tuple[DepthMeasurement, ...]
    first_depth: str | None
    source_score: float | None
    floor: float
    above_floor: bool | None
    fate: str
    served_rank: int | None
    served_ids: tuple[str, ...]
    served_count: int
    tokens_used: int
    dropped_count: int
    budget_tokens: int
    coverage: dict[str, Any]


# ---------------------------------------------------------------- staging


def _clean_boot_artifacts(home: Path) -> tuple[str, ...]:
    """Remove a previous boot's artifacts from the copy before the manifest
    check (the copied store set itself is never touched)."""
    removed: list[str] = []
    for name in _BOOT_ARTIFACTS:
        target = home / name
        if target.is_file():
            print(f"pre-clean: removing boot artifact {target}")
            target.unlink()
            removed.append(name)
    for name in _BOOT_ARTIFACT_DIRS:
        target = home / name
        if target.is_dir():
            print(f"pre-clean: removing boot artifact dir {target}")
            shutil.rmtree(target)
            removed.append(name)
    return tuple(removed)


# ---------------------------------------------------------------- funnel


def _store_filter(config: HybridConfig) -> ChunkFilter:
    """The store filter the hybrid's vector track passes to the ANN search."""
    return ChunkFilter(
        profile_id=_PROFILE_ID,
        min_decay=config.min_decay,
        pin_min_decay=config.rescue_min_decay,
        consolidated=False,
    )


def _window_depth(pool_size: Any, served_count: int) -> int:
    """The operative ANN candidate window for one query: the pool size the wire
    response reports, else the served window as a lower bound."""
    if isinstance(pool_size, int) and pool_size > 0:
        return int(pool_size)
    return max(served_count, _TOP_K)


def _search_hits(
    store: LanceDbEmbeddedStore,
    embedding: Any,
    store_filter: ChunkFilter,
    depth: int,
) -> list[Any]:
    """One direct ANN search at the given width on the query's own embedding."""
    return list(store.search(embedding.dense, embedding.sparse, store_filter, depth))


def _funnel(rig: SweepRig, probe: Probe, config: HybridConfig) -> FunnelResult:
    """One probe's wire recall plus its source's fate at every measured window."""
    source_id = probe.source_chunk_id
    if source_id is None:
        raise RuntimeError(f"probe {probe.probe_id} carries no source chunk")
    memory = _recall(rig, probe.query)
    served = _served_chunks(memory)
    coverage = dict(memory["coverage"])
    window = _window_depth(coverage.get("pool_size"), len(served))
    store = cast(LanceDbEmbeddedStore, rig.state.stores.vector)
    embedding = rig.state.stores.embed.embed(probe.query)
    store_filter = _store_filter(config)

    depths: list[DepthMeasurement] = []
    source_score: float | None = None
    for label, step in zip(_DEPTH_LABELS, _DEPTH_STEPS, strict=True):
        hits = _search_hits(store, embedding, store_filter, window * step)
        present = False
        for hit in hits:
            if hit.chunk.chunk_id == source_id:
                present = True
                if source_score is None:
                    source_score = float(hit.similarity)
                break
        depths.append(
            DepthMeasurement(
                label=label,
                depth=window * step,
                returned=len(hits),
                present=present,
                edge_score=float(hits[-1].similarity) if hits else None,
            )
        )

    served_rank = next((entry.rank for entry in served if entry.chunk_id == source_id), None)
    first_depth = next((measure.label for measure in depths if measure.present), None)
    above_floor = None if source_score is None else source_score >= config.min_similarity
    if served_rank is not None:
        fate = "SERVED"
    elif not depths[0].present:
        fate = "POOL_MISS"
    elif above_floor:
        fate = "BUDGET_KILLED"
    else:
        fate = "FLOOR_KILLED"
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
        depths=tuple(depths),
        first_depth=first_depth,
        source_score=source_score,
        floor=config.min_similarity,
        above_floor=above_floor,
        fate=fate,
        served_rank=served_rank,
        served_ids=tuple(entry.chunk_id for entry in served),
        served_count=len(served),
        tokens_used=int(memory["tokens_used"]),
        dropped_count=int(memory["dropped_count"]),
        budget_tokens=int(memory["budget_tokens"]),
        coverage=coverage,
    )


# ---------------------------------------------------------------- metrics


def _percentage(count: int, total: int) -> float | None:
    """The count as a fraction of the total (None for an empty sample)."""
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


def _depth_curve(results: Sequence[FunnelResult]) -> dict[str, Any]:
    """Pool membership per window width: the ANN-depth sensitivity curve."""
    curve: dict[str, Any] = {}
    for index, label in enumerate(_DEPTH_LABELS):
        present = 0
        widths: list[float] = []
        for result in results:
            if index >= len(result.depths):
                continue
            if result.depths[index].present:
                present += 1
            widths.append(float(result.depths[index].depth))
        curve[label] = {
            "present": present,
            "rate": _percentage(present, len(results)),
            "median_depth": _median(widths),
        }
    return curve


def _depth_recovery(results: Sequence[FunnelResult]) -> dict[str, int]:
    """Sources the operative window misses and a deeper window recovers."""
    recovered_2k = 0
    recovered_4k = 0
    for result in results:
        if result.depths[0].present:
            continue
        if result.depths[1].present:
            recovered_2k += 1
        elif result.depths[2].present:
            recovered_4k += 1
    return {"2k": recovered_2k, "4k": recovered_4k}


def _family_metrics(family: str, results: Sequence[FunnelResult]) -> dict[str, Any]:
    """One family's fate breakdown, depth curve, score distributions and
    dominant-loss verdict."""
    total = len(results)
    fates = Counter(result.fate for result in results)
    ranks = Counter(result.served_rank for result in results if result.served_rank is not None)
    ranks_in_window = sum(count for rank, count in ranks.items() if rank <= _TOP_K)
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
        "hit_rate_at_8": _percentage(ranks_in_window, total),
        "median_served_count": _median([float(result.served_count) for result in results]),
        "median_tokens_used": _median([float(result.tokens_used) for result in results]),
        "ann_depth_curve": _depth_curve(results),
        "ann_depth_recovery": _depth_recovery(results),
        "fused_scores": {
            "served": _score_summary(_fate_scores(results, "SERVED")),
            "floor_killed": _score_summary(_fate_scores(results, "FLOOR_KILLED")),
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
    losses = {fate: fates[fate] for fate in _LOSS_FATES}
    dominant: str | None = None
    if any(losses.values()):
        dominant = max(_LOSS_FATES, key=lambda fate: losses[fate])
    by_family: dict[str, Any] = {}
    for family in _SOURCE_FAMILIES:
        by_family[family] = families[family]["verdict"]["dominant_loss"]
    return {
        "probes": probes,
        "fates": fates,
        "fate_rates": {fate: _percentage(count, probes) for fate, count in fates.items()},
        "hit_rate_at_8": _percentage(fates["SERVED"], probes),
        "dominant_loss": dominant,
        "dominant_loss_by_family": by_family,
    }


# ---------------------------------------------------------------- run


def run_coverage(home: Path, *, seed: int = 20261127) -> dict[str, Any]:
    """One coverage pass over a corpus-copy home: the baseline's seeded probe
    plan, each probe's funnel measurement on the live daemon, the per-family
    breakdowns and the verdicts."""
    pre_clean = _clean_boot_artifacts(home)
    _require_manifest_root(home)
    _require_copy_home(home)
    staging = _stage_models(home)
    (home / "config.toml").write_text(
        _config_toml(home, f"http://{_LOOPBACK_HOST}:{_spare_loopback_port()}"),
        encoding="utf-8",
    )
    config = HybridConfig()
    rng = random.Random(seed)
    with _home_scope(home), SweepRig(home) as rig:
        store = cast(LanceDbEmbeddedStore, rig.state.stores.vector)
        chunks = _page_all(store)
        epochs = [_chunk_epoch(chunk) for chunk in chunks]
        cuts = _recency_cuts(epochs)
        corpus = _corpus_totals(chunks, epochs, cuts)
        plan = _plan_probes(chunks, rng, cuts, probes=_PLAN_PROBES)
        probes = [probe for probe in plan.probes if probe.family in _SOURCE_FAMILIES]
        results = [_funnel(rig, probe, config) for probe in probes]
    families: dict[str, dict[str, Any]] = {}
    for family in _SOURCE_FAMILIES:
        family_results = [result for result in results if result.family == family]
        families[family] = _family_metrics(family, family_results)
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ"),
        "home": str(home),
        "profile_id": _PROFILE_ID,
        "seed": seed,
        "pre_clean": list(pre_clean),
        "model_staging": staging,
        "corpus": corpus,
        "plan": {
            "requested": _PLAN_PROBES,
            "quotas": plan.quotas,
            "selected": plan.selected,
            "run": len(results),
        },
        "method": {
            "served_window": _TOP_K,
            "depth_multipliers": list(_DEPTH_STEPS),
            "candidate_window": "wire coverage pool_size (the ANN candidate window in effect)",
            "floor": config.min_similarity,
            "fates": list(_FATES),
        },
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
    append("# Recall coverage record")
    append("")
    append(f"- generated: {record['generated_at']}")
    append(f"- home: {record['home']}")
    append(f"- profile: {record['profile_id']} (seed {record['seed']})")
    append(f"- probes: {plan['run']} source-backed of {plan['requested']} planned")
    append(f"- plan quotas: {plan['quotas']} selected: {plan['selected']}")
    append(f"- pre-clean: {record['pre_clean']}")
    append(f"- model staging: mode={staging['mode']} source={staging.get('source')}")
    append("")
    append("## Method")
    append("")
    append(f"- served window: top-{method['served_window']}")
    append(f"- candidate window: {method['candidate_window']}")
    append(f"- depth multipliers: {method['depth_multipliers']}")
    append(f"- similarity floor: {method['floor']}")
    append(f"- fates: {method['fates']}")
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
        append(f"- fused scores: {metrics['fused_scores']}")
        append(f"- median served: {metrics['median_served_count']}")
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
    append("| order | probe | family | window | fate | rank | first depth | score | floor |")
    append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for index, probe in enumerate(record["probes"], start=1):
        append(
            f"| {index} | {probe['probe_id']} | {probe['family']} | {probe['window']}"
            f" | {probe['fate']} | {probe['served_rank']} | {probe['first_depth']}"
            f" | {probe['source_score']} | {probe['floor']} |"
        )
    append("")
    return "\n".join(lines)


def write_report(record: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    """Write the JSON record and the Markdown summary (timestamped names, the
    eval artifact convention: <UTC-timestamp>-recall-coverage.{json,md})."""
    out_dir.mkdir(parents=True, exist_ok=True)
    base = f"{record['generated_at']}-recall-coverage"
    json_path = out_dir / f"{base}.json"
    md_path = out_dir / f"{base}.md"
    json_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(_render_markdown(record), encoding="utf-8")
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
    record = run_coverage(args.home, seed=args.seed)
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

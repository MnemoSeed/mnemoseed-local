"""Evaluation-only funnel driver: per-probe loss attribution on a neutral surface."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Protocol

from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.normalize import text_sha256
from mnemoseed_local.eval.realcorpus_recall.probes import ProbeSet, probe_set_digest
from mnemoseed_local.eval.realcorpus_recall.replay import parse_truncation_wire
from mnemoseed_local.eval.recall_coverage import FATE_VALUES, LOSS_FATES, _classify_fate
from mnemoseed_local.retrieve.assemble import AssembleConfig
from mnemoseed_local.retrieve.hybrid import HybridConfig

FUNNEL_SCHEMA = "mnemoseed.funnel/3"

_ASSEMBLE_DEFAULTS = AssembleConfig()
_HYBRID_DEFAULTS = HybridConfig()
_TARGET_FACT_FIELDS = ("target_decay_weight", "target_consolidated", "target_explicit_pin", "target_tokens")

_COVERAGE_KEYS = ("pool_size", "vector_hits", "graph_hits", "floor_dropped", "dedup_collapsed")
_VIEW_CONFIG_FIELDS = (
    "window_multiples",
    "vector_top_k",
    "min_similarity",
    "top_k",
    "budget_tokens",
    "min_decay",
    "rescue_min_decay",
    "rescue_cue_min",
)


@dataclass(frozen=True)
class WindowHit:
    label: str
    depth: int
    returned: int
    present: bool
    member_similarity: float | None
    edge_score: float | None


@dataclass(frozen=True)
class FunnelCandidate:
    rank: int
    kind: str
    id: str
    score: float
    breakdown: dict[str, float]
    rescued: bool = False
    expired_window: bool = False
    selection_score: float | None = None


@dataclass(frozen=True)
class ExplainView:
    """One probe's explain view over the explicit recall surface.

    ``min_decay``, ``rescue_min_decay`` and ``rescue_cue_min`` record the
    retriever's active-surface settings for diagnostics; the explicit surface
    this view describes applies no decay floor and no rescue band.
    """

    profile_id: str
    query: str
    candidates: tuple[FunnelCandidate, ...] = ()
    windows: tuple[WindowHit, ...] = ()
    relaxed_windows: tuple[WindowHit, ...] = ()
    window_multiples: tuple[int, ...] = (1, 2, 4)
    vector_hits: int = 0
    graph_hits: int = 0
    floor_dropped: int = 0
    top_k: int = _ASSEMBLE_DEFAULTS.top_k
    budget_tokens: int = _ASSEMBLE_DEFAULTS.budget_tokens
    vector_top_k: int = _HYBRID_DEFAULTS.vector_top_k
    min_similarity: float = _HYBRID_DEFAULTS.min_similarity
    min_decay: float = _HYBRID_DEFAULTS.min_decay
    rescue_min_decay: float = _HYBRID_DEFAULTS.rescue_min_decay
    rescue_cue_min: float = _HYBRID_DEFAULTS.rescue_cue_min
    target_decay_weight: float | None = None
    target_consolidated: bool | None = None
    target_explicit_pin: bool | None = None
    target_tokens: int | None = None
    consolidated_gated: bool = False
    decay_gated: bool = False
    gate_detail: str | None = None


@dataclass(frozen=True)
class FunnelConfig:
    profile_id: str = "default"
    top_k: int = _ASSEMBLE_DEFAULTS.top_k
    budget_tokens: int = _ASSEMBLE_DEFAULTS.budget_tokens
    vector_top_k: int = _HYBRID_DEFAULTS.vector_top_k
    min_similarity: float = _HYBRID_DEFAULTS.min_similarity
    min_decay: float = _HYBRID_DEFAULTS.min_decay
    rescue_min_decay: float = _HYBRID_DEFAULTS.rescue_min_decay
    rescue_cue_min: float = _HYBRID_DEFAULTS.rescue_cue_min
    window_multiples: tuple[int, ...] = (1, 2, 4)


@dataclass(frozen=True)
class FunnelStage:
    stored: bool
    windows: tuple[WindowHit, ...]
    in_window: bool
    first_window: str | None
    target: FunnelCandidate | None
    above_floor: bool | None
    served_rank: int | None
    served_ids: tuple[str, ...]
    served_entries: int
    tokens_used: int
    dropped_count: int
    fate: str
    reason: str
    competitor: str | None
    signed_competitor: str | None
    relaxed_windows: tuple[WindowHit, ...] = ()
    relaxed_first_window: str | None = None
    target_decay_weight: float | None = None
    target_consolidated: bool | None = None
    target_explicit_pin: bool | None = None
    target_tokens: int | None = None
    gate_detail: str | None = None
    truncated_entries: int = 0
    truncated_ratio: float = 0.0
    hit_truncated: bool = False


@dataclass(frozen=True)
class ProbeFunnel:
    qid: str
    stratum: str
    kind: str
    family_ids: tuple[str, ...]
    family_hashes: tuple[str, ...]
    stage: FunnelStage
    confirmed: bool


@dataclass(frozen=True)
class FunnelReport:
    schema: str = FUNNEL_SCHEMA
    probe_set_digest: str = ""
    probe_set_phase: str = ""
    config: dict[str, object] = field(default_factory=dict)
    probes: tuple[ProbeFunnel, ...] = ()
    fates: dict[str, int] = field(default_factory=dict)
    dominant_loss: str | None = None
    stop_rule: str = "continue"
    confirmations: int = 0
    truncated_entries: int = 0
    truncated_probes: int = 0
    truncated_ratio: float = 0.0
    truncated_probe_ratio: float = 0.0
    truncated_hits: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class RecallSurface(Protocol):
    neutral: bool

    def explain(self, *, profile_id: str, query: str, family_ids: Sequence[str]) -> ExplainView: ...

    def recall(self, *, profile_id: str, query: str) -> dict[str, Any]: ...


def _served_hit(entry: Mapping[str, Any], family_ids: frozenset[str], family_hashes: frozenset[str]) -> bool:
    if entry["kind"] != "chunk":
        return False
    return entry["id"] in family_ids or text_sha256(entry["text"]) in family_hashes


def _competitor_hit(
    entry: Mapping[str, Any], family_ids: frozenset[str], family_hashes: frozenset[str]
) -> bool:
    if entry["id"] in family_ids:
        return True
    return entry["kind"] == "chunk" and text_sha256(entry["text"]) in family_hashes


def competitor_of(
    entries: Sequence[Mapping[str, Any]],
    family_ids: Sequence[str],
    family_hashes: Sequence[str],
) -> str | None:
    ids = frozenset(family_ids)
    hashes = frozenset(family_hashes)
    for entry in entries:
        if not _competitor_hit(entry, ids, hashes):
            return str(entry["id"])
    return None


def stop_rule(report: FunnelReport) -> str:
    admission = {"CONSOLIDATED_GATED", "DECAY_GATED", "POOL_MISS", "FLOOR_KILLED"}
    return "reopen_admission" if report.dominant_loss in admission else "continue"


def _dominant_loss(fates: Mapping[str, int]) -> str | None:
    dominant: str | None = None
    best = 0
    for fate in LOSS_FATES:
        count = fates.get(fate, 0)
        if count > best:
            best = count
            dominant = fate
    return dominant


def _validate_view(view: ExplainView, config: FunnelConfig) -> None:
    for name in _VIEW_CONFIG_FIELDS:
        if getattr(view, name) != getattr(config, name):
            raise InvalidRun(f"view config mismatch: {name}")


def _require_target_facts(view: ExplainView, probe: Any) -> None:
    present = [getattr(view, name) is not None for name in _TARGET_FACT_FIELDS]
    if all(present):
        return
    if any(present) or probe.presence.verified:
        raise InvalidRun(f"unresolved target facts: {probe.qid}")


def _require_counter(value: Any, key: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise InvalidRun(f"wire payload invalid {key}")
    return value


def _validate_wire(
    body: Any,
) -> tuple[Mapping[str, Any], tuple[Mapping[str, Any], ...], Mapping[str, Any]]:
    if not isinstance(body, Mapping):
        raise InvalidRun("wire payload missing memory")
    memory = body.get("memory")
    if not isinstance(memory, Mapping):
        raise InvalidRun("wire payload missing memory")
    coverage = memory.get("coverage")
    if not isinstance(coverage, Mapping):
        raise InvalidRun("wire payload missing coverage")
    for key in _COVERAGE_KEYS:
        if key not in coverage:
            raise InvalidRun(f"wire payload missing {key}")
        _require_counter(coverage[key], key)
    for key in ("entries", "tokens_used", "dropped_count"):
        if key not in memory:
            raise InvalidRun(f"wire payload missing {key}")
    _require_counter(memory["tokens_used"], "tokens_used")
    _require_counter(memory["dropped_count"], "dropped_count")
    raw_entries = memory["entries"]
    if not isinstance(raw_entries, Sequence) or isinstance(raw_entries, (str, bytes)):
        raise InvalidRun("wire payload invalid entries")
    entries: list[Mapping[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, Mapping):
            raise InvalidRun("wire payload invalid entries")
        if not isinstance(entry.get("id"), str) or not isinstance(entry.get("kind"), str):
            raise InvalidRun("wire payload invalid entries")
        if entry["kind"] == "chunk" and not isinstance(entry.get("text"), str):
            raise InvalidRun("wire payload invalid entries")
        try:
            parse_truncation_wire(entry)
        except ValueError as exc:
            raise InvalidRun(f"wire payload invalid entries: {exc}") from exc
        entries.append(entry)
    return memory, tuple(entries), coverage


def _best_candidate(
    candidates: Sequence[FunnelCandidate], family_ids: frozenset[str]
) -> FunnelCandidate | None:
    matches = [candidate for candidate in candidates if candidate.id in family_ids]
    if not matches:
        return None
    return min(matches, key=lambda candidate: candidate.rank)


def _signed_competitor(probe: Any) -> str | None:
    competitor = probe.competitor
    if competitor is None:
        return None
    if isinstance(competitor, Mapping):
        value = competitor.get("chunk_id")
    else:
        value = getattr(competitor, "chunk_id", None)
    return value if isinstance(value, str) else None


def _confirming_ids(body: Any) -> list[str] | None:
    if not isinstance(body, Mapping):
        return None
    memory = body.get("memory")
    if not isinstance(memory, Mapping):
        return None
    entries = memory.get("entries")
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return None
    ids: list[str] = []
    for entry in entries:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("id"), str):
            return None
        ids.append(entry["id"])
    return ids


def _confirm_tokens(body: Any) -> Any:
    if not isinstance(body, Mapping):
        return None
    memory = body.get("memory")
    if not isinstance(memory, Mapping):
        return None
    return memory.get("tokens_used")


def _drive_probe(
    surface: RecallSurface,
    probe: Any,
    config: FunnelConfig,
    confirm: Callable[[str, str], dict[str, Any]] | None,
) -> ProbeFunnel:
    family_ids = tuple(member.chunk_id for member in probe.family)
    family_hashes = tuple(member.normalized_text_sha256 for member in probe.family)
    ids = frozenset(family_ids)
    hashes = frozenset(family_hashes)

    view = surface.explain(profile_id=config.profile_id, query=probe.cue, family_ids=family_ids)
    _validate_view(view, config)
    _require_target_facts(view, probe)

    windows = tuple(view.windows)
    relaxed_windows = tuple(view.relaxed_windows)
    relaxed_first_window = next((window.label for window in relaxed_windows if window.present), None)
    first = windows[0] if windows else None
    present = bool(first.present) if first is not None else False
    if present:
        if first is None or first.member_similarity is None:
            raise InvalidRun("window hit present without member_similarity")
        above_floor: bool | None = first.member_similarity >= view.min_similarity
    else:
        above_floor = None
    in_window = any(window.present for window in windows)
    first_window = next((window.label for window in windows if window.present), None)
    target = _best_candidate(view.candidates, ids)

    body = surface.recall(profile_id=config.profile_id, query=probe.cue)
    memory, entries, coverage = _validate_wire(body)
    truncated_entries = sum(1 for entry in entries if entry["truncated"])
    truncated_ratio = truncated_entries / len(entries) if entries else 0.0
    served_ids = tuple(entry["id"] for entry in entries)
    served_rank: int | None = None
    hit_truncated = False
    for index, entry in enumerate(entries, start=1):
        if _served_hit(entry, ids, hashes):
            served_rank = index
            hit_truncated = bool(entry["truncated"])
            break
    competitor = competitor_of(entries, family_ids, family_hashes)
    signed_competitor = _signed_competitor(probe)

    tokens_used = _require_counter(memory["tokens_used"], "tokens_used")
    dropped_count = _require_counter(memory["dropped_count"], "dropped_count")
    fate, reason = _classify_fate(
        served_rank=served_rank,
        present_at_window=present,
        above_floor=above_floor,
        floor_dropped=view.floor_dropped,
        dedup_collapsed=_require_counter(coverage["dedup_collapsed"], "dedup_collapsed"),
        dropped_count=dropped_count,
        served_entries=len(entries),
        top_k=view.top_k,
        consolidated_gated=view.consolidated_gated,
        decay_gated=view.decay_gated,
        gate_detail=view.gate_detail,
    )

    confirmed = False
    if confirm is not None:
        wire = confirm(config.profile_id, probe.cue)
        if _confirming_ids(wire) != list(served_ids):
            raise InvalidRun(f"confirming recall mismatch: {probe.qid} served_ids")
        if _confirm_tokens(wire) != tokens_used:
            raise InvalidRun(f"confirming recall mismatch: {probe.qid} tokens_used")
        confirmed = True

    stage = FunnelStage(
        stored=probe.presence.verified,
        windows=windows,
        in_window=in_window,
        first_window=first_window,
        target=target,
        above_floor=above_floor,
        served_rank=served_rank,
        served_ids=served_ids,
        served_entries=len(entries),
        tokens_used=tokens_used,
        dropped_count=dropped_count,
        fate=fate,
        reason=reason,
        competitor=competitor,
        signed_competitor=signed_competitor,
        relaxed_windows=relaxed_windows,
        relaxed_first_window=relaxed_first_window,
        target_decay_weight=view.target_decay_weight,
        target_consolidated=view.target_consolidated,
        target_explicit_pin=view.target_explicit_pin,
        target_tokens=view.target_tokens,
        gate_detail=view.gate_detail,
        truncated_entries=truncated_entries,
        truncated_ratio=truncated_ratio,
        hit_truncated=hit_truncated,
    )
    return ProbeFunnel(
        qid=probe.qid,
        stratum=probe.stratum,
        kind=probe.kind,
        family_ids=family_ids,
        family_hashes=family_hashes,
        stage=stage,
        confirmed=confirmed,
    )


def run_funnel(
    surface: RecallSurface,
    probe_set: ProbeSet,
    *,
    config: FunnelConfig,
    confirm: Callable[[str, str], dict[str, Any]] | None = None,
) -> FunnelReport:
    if getattr(surface, "neutral", None) is not True:
        raise InvalidRun("surface is not neutral")
    if probe_set.phase != "tune":
        raise InvalidRun("funnel runs on the tune partition only")
    results: list[ProbeFunnel] = []
    for probe in probe_set.entries:
        if probe.kind not in {"positive", "miss_seed"} or not probe.family:
            continue
        results.append(_drive_probe(surface, probe, config, confirm))
    fates = {fate: 0 for fate in FATE_VALUES}
    for result in results:
        fates[result.stage.fate] += 1
    served_entries = sum(result.stage.served_entries for result in results)
    truncated_entries = sum(result.stage.truncated_entries for result in results)
    truncated_probes = sum(1 for result in results if result.stage.truncated_entries > 0)
    report = FunnelReport(
        probe_set_digest=probe_set_digest(probe_set),
        probe_set_phase=probe_set.phase,
        config=asdict(config),
        probes=tuple(results),
        fates=fates,
        dominant_loss=_dominant_loss(fates),
        confirmations=sum(1 for result in results if result.confirmed),
        truncated_entries=truncated_entries,
        truncated_probes=truncated_probes,
        truncated_ratio=truncated_entries / served_entries if served_entries else 0.0,
        truncated_probe_ratio=truncated_probes / len(results) if results else 0.0,
        truncated_hits=sum(1 for result in results if result.stage.hit_truncated),
    )
    return replace(report, stop_rule=stop_rule(report))

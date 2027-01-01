"""Evaluation-only funnel driver: per-probe loss attribution on a neutral surface."""

from __future__ import annotations

import ast
import builtins
import dataclasses
import io
import json
import os
import pathlib
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.dream.delta import estimate_tokens
from mnemoseed_local.eval import recall_coverage as recall_coverage_module
from mnemoseed_local.eval.realcorpus_recall import funnel
from mnemoseed_local.eval.realcorpus_recall.funnel import (
    FATE_VALUES,
    FUNNEL_SCHEMA,
    LOSS_FATES,
    ExplainView,
    FunnelCandidate,
    FunnelConfig,
    FunnelReport,
    ProbeFunnel,
    WindowHit,
    competitor_of,
    run_funnel,
    stop_rule,
)
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.normalize import text_sha256
from mnemoseed_local.eval.recall_coverage import _classify_fate
from mnemoseed_local.retrieve.assemble import AssembleConfig
from mnemoseed_local.retrieve.hybrid import HybridConfig

_FUNNEL_PATH = Path(__file__).resolve().parents[2] / "src/mnemoseed_local/eval/realcorpus_recall/funnel.py"
_COVERAGE_KEYS = ("pool_size", "vector_hits", "graph_hits", "floor_dropped", "dedup_collapsed")
_ALLOWED_STDLIB = {
    "__future__",
    "collections.abc",
    "dataclasses",
    "hashlib",
    "json",
    "math",
    "struct",
    "typing",
}
_ALLOWED_EVAL_MODULES = {
    "mnemoseed_local.eval.recall_coverage",
    "mnemoseed_local.eval.realcorpus_recall.manifest",
    "mnemoseed_local.eval.realcorpus_recall.normalize",
    "mnemoseed_local.eval.realcorpus_recall.probes",
    "mnemoseed_local.eval.realcorpus_recall.replay",
}
_ALLOWED_PRODUCT_CONFIG_MODULES = {
    "mnemoseed_local.retrieve.assemble",
    "mnemoseed_local.retrieve.hybrid",
}


@dataclass(frozen=True)
class _Member:
    chunk_id: str
    normalized_text_sha256: str


@dataclass(frozen=True)
class _Presence:
    verified: bool


@dataclass(frozen=True)
class _Probe:
    qid: str
    cue: str
    kind: str
    stratum: str
    family: tuple[_Member, ...]
    presence: _Presence
    competitor: Mapping[str, str] | None


@dataclass(frozen=True)
class _ProbeSet:
    entries: tuple[_Probe, ...]
    phase: str
    frozen_sha256: str


def _probe(
    qid: str = "p1",
    cue: str = "q1",
    *,
    kind: str = "positive",
    stratum: str = "s1",
    family: Sequence[tuple[str, str]] = (("c1", "h1"),),
    verified: bool = True,
    competitor: Any = None,
) -> _Probe:
    return _Probe(
        qid=qid,
        cue=cue,
        kind=kind,
        stratum=stratum,
        family=tuple(_Member(chunk_id=cid, normalized_text_sha256=h) for cid, h in family),
        presence=_Presence(verified=verified),
        competitor=competitor,
    )


def _probe_set(*probes: _Probe, phase: str = "tune", digest: str = "a" * 64) -> _ProbeSet:
    return _ProbeSet(entries=tuple(probes), phase=phase, frozen_sha256=digest)


def _window(
    *,
    label: str = "k",
    depth: int = 20,
    returned: int = 1,
    present: bool = False,
    member_similarity: float | None = None,
    edge_score: float | None = 0.5,
) -> WindowHit:
    return WindowHit(
        label=label,
        depth=depth,
        returned=returned,
        present=present,
        member_similarity=member_similarity,
        edge_score=edge_score,
    )


def _view(**overrides: Any) -> ExplainView:
    values: dict[str, Any] = {
        "profile_id": "default",
        "query": "q1",
        "windows": (_window(),),
        "target_decay_weight": 1.0,
        "target_consolidated": False,
        "target_explicit_pin": False,
        "target_tokens": 1,
    }
    values.update(overrides)
    return ExplainView(**values)


def _candidate(
    ident: str = "c1",
    *,
    rank: int = 1,
    kind: str = "chunk",
    score: float = 0.9,
) -> FunnelCandidate:
    return FunnelCandidate(
        rank=rank,
        kind=kind,
        id=ident,
        score=score,
        breakdown={
            "semantic": 0.5,
            "cue_overlap": 0.1,
            "decay_weight": 1.0,
            "graph_centrality": 0.0,
            "cooccurrence": 0.0,
            "total": 0.6,
            "short_term_activation": 0.0,
            "lexical_content": 0.0,
        },
    )


def _body(
    entries: Sequence[Mapping[str, Any]] | None = None,
    *,
    tokens_used: int = 10,
    dropped_count: int = 0,
    coverage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if entries is None:
        entries = ({"id": "c1", "kind": "chunk", "text": "x"},)
    counts: dict[str, Any] = {key: 0 for key in _COVERAGE_KEYS}
    if coverage is not None:
        counts.update(coverage)
    return {
        "memory": {
            "entries": [_wire_entry(entry) for entry in entries],
            "tokens_used": tokens_used,
            "dropped_count": dropped_count,
            "coverage": counts,
        }
    }


def _outsider(ident: str = "c2", text: str = "z", kind: str = "chunk") -> dict[str, Any]:
    return {"id": ident, "kind": kind, "text": text}


_TRUNCATION_FIELDS = ("truncated", "original_tokens", "delivered_tokens")


def _wire_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    wire = dict(entry)
    if not set(_TRUNCATION_FIELDS) & set(wire):
        tokens = wire.get("tokens", 0)
        wire["tokens"] = tokens
        wire["truncated"] = False
        wire["original_tokens"] = tokens
        wire["delivered_tokens"] = tokens
    return wire


def _entry(
    ident: str = "c1",
    *,
    kind: str = "chunk",
    text: str = "x",
    tokens: int | None = None,
    truncated: bool = False,
    original_tokens: int | None = None,
    delivered_tokens: int | None = None,
) -> dict[str, Any]:
    delivered = delivered_tokens
    if delivered is None:
        delivered = tokens if tokens is not None else (original_tokens or 0)
    original = original_tokens if original_tokens is not None else delivered
    return {
        "id": ident,
        "kind": kind,
        "text": text,
        "tokens": delivered if tokens is None else tokens,
        "truncated": truncated,
        "original_tokens": original,
        "delivered_tokens": delivered,
    }


class StubSurface:
    neutral: Any = True

    def __init__(
        self,
        *,
        neutral: Any = True,
        explain: Any = None,
        recall: Any = None,
    ) -> None:
        self.neutral = neutral
        self.explain_calls: list[dict[str, Any]] = []
        self.recall_calls: list[dict[str, Any]] = []
        self._explain = explain or (lambda **_: _view())
        self._recall = recall or (lambda **_: _body())

    def explain(self, *, profile_id: str, query: str, family_ids: Sequence[str]) -> ExplainView:
        ids = tuple(family_ids)
        self.explain_calls.append({"profile_id": profile_id, "query": query, "family_ids": ids})
        return self._explain(profile_id=profile_id, query=query, family_ids=ids)

    def recall(self, *, profile_id: str, query: str) -> dict[str, Any]:
        self.recall_calls.append({"profile_id": profile_id, "query": query})
        return self._recall(profile_id=profile_id, query=query)


class SpySurface:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.calls.append(name)
        if name == "neutral":
            return True
        if name == "explain":
            return self._explain
        if name == "recall":
            return self._recall
        raise AssertionError(f"non-read surface method {name}")

    def _explain(self, *, profile_id: str, query: str, family_ids: Sequence[str]) -> ExplainView:
        return _view(profile_id=profile_id, query=query)

    def _recall(self, *, profile_id: str, query: str) -> dict[str, Any]:
        return _body()


class _StrictMember:
    __slots__ = ("chunk_id", "normalized_text_sha256")

    def __init__(self, chunk_id: str, normalized_text_sha256: str) -> None:
        self.chunk_id = chunk_id
        self.normalized_text_sha256 = normalized_text_sha256

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected family attribute {name}")


class _StrictPresence:
    __slots__ = ("verified",)

    def __init__(self, verified: bool) -> None:
        self.verified = verified

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected presence attribute {name}")


class _StrictProbe:
    __slots__ = ("qid", "cue", "kind", "stratum", "family", "presence", "competitor")

    def __init__(
        self,
        qid: str,
        cue: str,
        kind: str,
        stratum: str,
        family: tuple[_StrictMember, ...],
        presence: _StrictPresence,
        competitor: Mapping[str, str] | None,
    ) -> None:
        self.qid = qid
        self.cue = cue
        self.kind = kind
        self.stratum = stratum
        self.family = family
        self.presence = presence
        self.competitor = competitor

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected probe attribute {name}")


class _StrictProbeSet:
    __slots__ = ("entries", "phase", "frozen_sha256")

    def __init__(self, entries: tuple[_StrictProbe, ...], phase: str, frozen_sha256: str) -> None:
        self.entries = entries
        self.phase = phase
        self.frozen_sha256 = frozen_sha256

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected probe-set attribute {name}")


def _fate_parts(fate: str) -> tuple[ExplainView, dict[str, Any]]:
    if fate == "SERVED":
        return _view(), _body()
    if fate == "POOL_MISS":
        return _view(windows=(_window(),)), _body((_outsider(),))
    if fate == "FLOOR_KILLED":
        view = _view(
            windows=(_window(present=True, member_similarity=0.3),),
            floor_dropped=1,
        )
        return view, _body((_outsider(),))
    if fate == "DEDUP_COLLAPSED":
        view = _view(windows=(_window(present=True, member_similarity=0.9),))
        return view, _body((_outsider(),), coverage={"dedup_collapsed": 1})
    if fate == "RANK_CAPPED":
        view = _view(windows=(_window(present=True, member_similarity=0.9),))
        return view, _body(tuple(_outsider(f"o{i}", "z") for i in range(8)))
    if fate == "BUDGET_KILLED":
        view = _view(windows=(_window(present=True, member_similarity=0.9),))
        return view, _body(
            (_entry("c2", text="z", tokens=800),),
            tokens_used=800,
            dropped_count=1,
        )
    if fate == "CONSOLIDATED_GATED":
        view = _view(
            windows=(_window(),),
            consolidated_gated=True,
            target_consolidated=True,
            gate_detail="consolidated",
        )
        return view, _body((_outsider(),))
    if fate == "DECAY_GATED":
        view = _view(
            windows=(_window(),),
            decay_gated=True,
            target_decay_weight=0.05,
            gate_detail="decay_below_floor",
        )
        return view, _body((_outsider(),))
    raise AssertionError(f"unknown fate {fate}")


def _run_fates(fates: Sequence[str]) -> FunnelReport:
    probes = []
    parts: dict[str, tuple[ExplainView, dict[str, Any]]] = {}
    for index, fate in enumerate(fates):
        cue = f"q{index}"
        probes.append(_probe(f"p{index}", cue, family=(("c1", "h1"),)))
        parts[cue] = _fate_parts(fate)
    promises = StubSurface(
        explain=lambda *, query, **_: parts[query][0],
        recall=lambda *, query, **_: parts[query][1],
    )
    return run_funnel(promises, _probe_set(*probes), config=FunnelConfig())


def test_funnel_refuses_non_neutral_surface() -> None:
    for neutral in (False, None, 1, "true"):
        surface = StubSurface(neutral=neutral)
        with pytest.raises(InvalidRun, match="neutral"):
            run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    missing = object()
    with pytest.raises(InvalidRun, match="neutral"):
        run_funnel(missing, _probe_set(_probe()), config=FunnelConfig())  # type: ignore[arg-type]


@pytest.mark.parametrize("phase", ["judge", "dev"])
def test_funnel_refuses_non_tune_partition(phase: str) -> None:
    with pytest.raises(InvalidRun, match="tune"):
        run_funnel(StubSurface(), _probe_set(_probe(), phase=phase), config=FunnelConfig())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("min_similarity", 0.2),
        ("top_k", 4),
        ("budget_tokens", 400),
        ("vector_top_k", 10),
        ("window_multiples", (1, 2)),
        ("min_decay", 0.1),
        ("rescue_min_decay", 0.1),
        ("rescue_cue_min", 0.1),
    ],
)
def test_funnel_refuses_view_config_mismatch(field: str, value: Any) -> None:
    surface = StubSurface(explain=lambda **_: _view(**{field: value}))
    with pytest.raises(InvalidRun, match=field):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


@pytest.mark.parametrize("key", _COVERAGE_KEYS)
def test_funnel_refuses_missing_coverage_counter(key: str) -> None:
    body = _body()
    del body["memory"]["coverage"][key]
    surface = StubSurface(recall=lambda **_: body)
    with pytest.raises(InvalidRun, match=key):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


@pytest.mark.parametrize("key", ("dropped_count", "tokens_used", "entries"))
def test_funnel_refuses_missing_gate_counter(key: str) -> None:
    body = _body()
    del body["memory"][key]
    surface = StubSurface(recall=lambda **_: body)
    with pytest.raises(InvalidRun, match=key):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"memory": {}},
        {"memory": {"entries": None}},
        {"memory": {"entries": ["bad"], "tokens_used": 1, "dropped_count": 0, "coverage": {}}},
        {
            "memory": {
                "entries": [{"id": "c1", "kind": "chunk"}],
                "tokens_used": 1,
                "dropped_count": 0,
                "coverage": {key: 0 for key in _COVERAGE_KEYS},
            }
        },
    ],
)
def test_funnel_refuses_malformed_recall_payload(body: dict[str, Any]) -> None:
    surface = StubSurface(recall=lambda **_: body)
    with pytest.raises(InvalidRun):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


@pytest.mark.parametrize("field", _TRUNCATION_FIELDS)
def test_funnel_refuses_missing_truncation_field(field: str) -> None:
    body = _body()
    del body["memory"]["entries"][0][field]
    surface = StubSurface(recall=lambda **_: body)
    with pytest.raises(InvalidRun, match=field):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


def test_funnel_refuses_missing_entry_tokens() -> None:
    body = _body()
    del body["memory"]["entries"][0]["tokens"]
    surface = StubSurface(recall=lambda **_: body)
    with pytest.raises(InvalidRun, match="tokens"):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("truncated", 0),
        ("truncated", 1),
        ("truncated", "true"),
        ("truncated", None),
        ("original_tokens", True),
        ("original_tokens", False),
        ("original_tokens", -1),
        ("original_tokens", 12.5),
        ("original_tokens", "12"),
        ("original_tokens", None),
        ("delivered_tokens", True),
        ("delivered_tokens", False),
        ("delivered_tokens", -1),
        ("delivered_tokens", 1.5),
        ("delivered_tokens", "1"),
        ("delivered_tokens", None),
    ],
)
def test_funnel_refuses_malformed_truncation_field(field: str, value: Any) -> None:
    body = _body()
    body["memory"]["entries"][0][field] = value
    surface = StubSurface(recall=lambda **_: body)
    with pytest.raises(InvalidRun, match=field):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


@pytest.mark.parametrize(
    ("truncated", "original_tokens", "delivered_tokens", "match"),
    [
        (False, 10, 9, "original_tokens"),
        (False, 10, 11, "delivered_tokens"),
        (True, 10, 10, "truncated"),
        (True, 10, 11, "delivered_tokens"),
    ],
)
def test_funnel_refuses_inconsistent_truncation_fields(
    truncated: bool,
    original_tokens: int,
    delivered_tokens: int,
    match: str,
) -> None:
    entry = _entry(
        "c1",
        truncated=truncated,
        original_tokens=original_tokens,
        delivered_tokens=delivered_tokens,
    )
    surface = StubSurface(recall=lambda **_: _body((entry,)))
    with pytest.raises(InvalidRun, match=match):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


@pytest.mark.parametrize("tokens", (9, True, -1, 1.5, "10"))
def test_funnel_refuses_entry_tokens_disagreeing_with_delivered_tokens(tokens: Any) -> None:
    body = _body((_entry("c1", tokens=10),))
    body["memory"]["entries"][0]["tokens"] = tokens
    surface = StubSurface(recall=lambda **_: body)
    with pytest.raises(InvalidRun, match="tokens"):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


def test_funnel_accepts_matching_untruncated_and_truncated_wire_fields() -> None:
    untruncated = _entry("c1", tokens=10)
    truncated = _entry("c1", truncated=True, original_tokens=2000, delivered_tokens=800)
    for entry in (untruncated, truncated):
        surface = StubSurface(
            explain=lambda entry=entry, **_: _view(
                windows=(_window(present=True, member_similarity=0.9),),
                target_tokens=entry["original_tokens"],
            ),
            recall=lambda entry=entry, **_: _body((entry,), tokens_used=entry["delivered_tokens"]),
        )
        report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
        stage = report.probes[0].stage
        assert (stage.fate, stage.reason) == ("SERVED", "served")
        assert stage.served_rank == 1


def test_truncated_long_target_is_served_not_budget_killed() -> None:
    target = _entry("c1", truncated=True, original_tokens=2000, delivered_tokens=800)
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.9),),
            target_tokens=2000,
        ),
        recall=lambda **_: _body((target,), tokens_used=800),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert (stage.fate, stage.reason) == ("SERVED", "served")
    assert stage.served_rank == 1
    assert stage.truncated_entries == 1
    assert stage.truncated_ratio == pytest.approx(1.0)
    assert stage.hit_truncated is True
    assert report.truncated_entries == 1
    assert report.truncated_probes == 1
    assert report.truncated_ratio == pytest.approx(1.0)
    assert report.truncated_probe_ratio == pytest.approx(1.0)
    assert report.truncated_hits == 1
    assert report.fates["BUDGET_KILLED"] == 0


def test_budget_exhaustion_with_truncated_competitor_is_budget_killed() -> None:
    competitor = _entry("c2", text="z", truncated=True, original_tokens=2000, delivered_tokens=800)
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.9),),
            target_tokens=2000,
        ),
        recall=lambda **_: _body((competitor,), tokens_used=800, dropped_count=1),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert (stage.fate, stage.reason) == ("BUDGET_KILLED", "token-budget")
    assert stage.truncated_entries == 1
    assert stage.truncated_ratio == pytest.approx(1.0)
    assert stage.hit_truncated is False
    assert report.truncated_entries == 1
    assert report.truncated_probes == 1
    assert report.truncated_hits == 0


def test_target_dropped_below_delivery_floor_is_budget_killed() -> None:
    budget = AssembleConfig().min_entry_tokens - 1
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.9),),
            budget_tokens=budget,
            target_tokens=2000,
        ),
        recall=lambda **_: _body((), tokens_used=0, dropped_count=1),
    )
    report = run_funnel(
        surface,
        _probe_set(_probe()),
        config=FunnelConfig(budget_tokens=budget),
    )
    stage = report.probes[0].stage
    assert (stage.fate, stage.reason) == ("BUDGET_KILLED", "token-budget")
    assert stage.served_entries == 0
    assert stage.truncated_entries == 0
    assert stage.truncated_ratio == 0.0
    assert stage.hit_truncated is False


def test_long_target_at_delivery_floor_budget_is_served_clipped() -> None:
    floor = AssembleConfig().min_entry_tokens
    target = _entry("c1", truncated=True, original_tokens=2000, delivered_tokens=floor)
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.9),),
            budget_tokens=floor,
            target_tokens=2000,
        ),
        recall=lambda **_: _body((target,), tokens_used=floor),
    )
    report = run_funnel(
        surface,
        _probe_set(_probe()),
        config=FunnelConfig(budget_tokens=floor),
    )
    stage = report.probes[0].stage
    assert (stage.fate, stage.reason) == ("SERVED", "served")
    assert stage.truncated_entries == 1
    assert stage.hit_truncated is True


def test_funnel_truncation_ratios_aggregate_across_probes() -> None:
    mixed = _body(
        (
            _entry("c2", text="z", truncated=True, original_tokens=900, delivered_tokens=100),
            _entry("c1", text="x", tokens=10),
        ),
        tokens_used=110,
    )
    killed = _body((_entry("c2", text="z", tokens=800),), tokens_used=800, dropped_count=1)
    views = {
        "q0": _view(windows=(_window(present=True, member_similarity=0.9),)),
        "q1": _view(windows=(_window(present=True, member_similarity=0.9),)),
    }
    bodies = {"q0": mixed, "q1": killed}
    surface = StubSurface(
        explain=lambda *, query, **_: views[query],
        recall=lambda *, query, **_: bodies[query],
    )
    probes = (_probe("p0", "q0"), _probe("p1", "q1"))
    report = run_funnel(surface, _probe_set(*probes), config=FunnelConfig())
    first, second = (probe.stage for probe in report.probes)
    assert (first.fate, second.fate) == ("SERVED", "BUDGET_KILLED")
    assert (first.truncated_entries, first.served_entries) == (1, 2)
    assert first.truncated_ratio == pytest.approx(0.5)
    assert (second.truncated_entries, second.truncated_ratio) == (0, 0.0)
    assert report.truncated_entries == 1
    assert report.truncated_probes == 1
    assert report.truncated_ratio == pytest.approx(1 / 3)
    assert report.truncated_probe_ratio == pytest.approx(0.5)
    assert report.truncated_hits == 0
    assert sum(report.fates.values()) == len(report.probes) == 2


def test_probe_with_two_truncated_entries_reports_stage_and_report_semantics() -> None:
    entries = (
        _entry("c1", text="x", truncated=True, original_tokens=900, delivered_tokens=100),
        _entry("c2", text="z", truncated=True, original_tokens=800, delivered_tokens=100),
        _entry("c3", text="w", tokens=10),
    )
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.9),),
            target_tokens=900,
        ),
        recall=lambda **_: _body(entries, tokens_used=210),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert (stage.fate, stage.served_rank) == ("SERVED", 1)
    assert stage.served_entries == 3
    assert stage.truncated_entries == 2
    assert stage.truncated_ratio == pytest.approx(2 / 3)
    assert stage.hit_truncated is True
    assert report.truncated_entries == 2
    assert report.truncated_probes == 1
    assert report.truncated_ratio == pytest.approx(2 / 3)
    assert report.truncated_probe_ratio == pytest.approx(1.0)
    assert report.truncated_hits == 1


def test_untruncated_hit_with_two_truncated_entries_keeps_hit_flag_false() -> None:
    entries = (
        _entry("c1", text="x", tokens=10),
        _entry("c2", text="z", truncated=True, original_tokens=800, delivered_tokens=100),
        _entry("c3", text="w", truncated=True, original_tokens=900, delivered_tokens=100),
    )
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.9),),
            target_tokens=10,
        ),
        recall=lambda **_: _body(entries, tokens_used=210),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert (stage.fate, stage.served_rank) == ("SERVED", 1)
    assert stage.served_entries == 3
    assert stage.truncated_entries == 2
    assert stage.truncated_ratio == pytest.approx(2 / 3)
    assert stage.hit_truncated is False
    assert report.truncated_entries == 2
    assert report.truncated_probes == 1
    assert report.truncated_ratio == pytest.approx(2 / 3)
    assert report.truncated_probe_ratio == pytest.approx(1.0)
    assert report.truncated_hits == 0


def test_truncation_ratios_are_zero_without_driven_probes() -> None:
    probes = (_probe("p0", "q0", kind="honest_empty", family=()),)
    report = run_funnel(StubSurface(), _probe_set(*probes), config=FunnelConfig())
    assert report.probes == ()
    assert report.truncated_entries == 0
    assert report.truncated_probes == 0
    assert report.truncated_ratio == 0.0
    assert report.truncated_probe_ratio == 0.0
    assert report.truncated_hits == 0


def test_truncated_clone_text_hash_no_longer_hits_the_family() -> None:
    original = "long stored text " * 40
    truncated = original[:40] + "…"
    probe = _probe(family=(("c1", text_sha256(original)),))
    entry = _entry(
        "c9",
        text=truncated,
        truncated=True,
        original_tokens=estimate_tokens(original),
        delivered_tokens=estimate_tokens(truncated),
    )
    surface = StubSurface(
        explain=lambda **_: _view(windows=(_window(present=True, member_similarity=0.9),)),
        recall=lambda **_: _body((entry,), tokens_used=entry["delivered_tokens"], dropped_count=1),
    )
    report = run_funnel(surface, _probe_set(probe), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.served_rank is None
    assert stage.hit_truncated is False
    assert stage.truncated_entries == 1


def test_synthetic_truncated_funnel_record_uses_product_entry_payload_shape() -> None:
    from mnemoseed_local.retrieve.assemble import AssembledEntry

    def payload_entry(
        ident: str,
        *,
        text: str,
        tokens: int,
        truncated: bool,
        original_tokens: int,
    ) -> dict[str, Any]:
        return MemoryService._entry_payload(
            AssembledEntry(
                kind="chunk",
                id=ident,
                source="vector",
                text=text,
                score=0.9,
                tokens=tokens,
                flags=(),
                truncated=truncated,
                original_tokens=original_tokens,
                delivered_tokens=tokens,
            )
        )

    target = payload_entry("c1", text="long clipped…", tokens=32, truncated=True, original_tokens=500)
    competitor = payload_entry("c2", text="short", tokens=3, truncated=False, original_tokens=3)
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.9),),
            target_tokens=500,
        ),
        recall=lambda **_: _body((target, competitor), tokens_used=35),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "SERVED"
    assert stage.truncated_entries == 1
    assert stage.truncated_ratio == pytest.approx(0.5)
    assert report.truncated_entries == 1
    assert report.truncated_probes == 1
    assert report.truncated_ratio == pytest.approx(0.5)
    assert report.truncated_hits == 1
    decoded = json.loads(json.dumps(report.to_dict(), allow_nan=False))
    assert decoded["schema"] == "mnemoseed.funnel/3"
    assert decoded["truncated_entries"] == 1
    stage_dict = decoded["probes"][0]["stage"]
    assert stage_dict["truncated_entries"] == 1
    assert stage_dict["truncated_ratio"] == 0.5
    assert stage_dict["hit_truncated"] is True


def test_funnel_calls_only_protocol_read_methods() -> None:
    spy = SpySurface()
    probes = (_probe("p1", "q1"), _probe("p2", "q2"))
    run_funnel(spy, _probe_set(*probes), config=FunnelConfig())  # type: ignore[arg-type]
    assert set(spy.calls) == {"neutral", "explain", "recall"}
    assert spy.calls.count("explain") == len(probes)
    assert spy.calls.count("recall") == len(probes)


def test_spy_fails_when_driver_step_calls_a_write_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = SpySurface()
    original = funnel._drive_probe

    def wrapper(
        surface: Any,
        probe: Any,
        config: FunnelConfig,
        confirm: Any,
    ) -> ProbeFunnel:
        surface.record_state()
        return original(surface, probe, config, confirm)

    monkeypatch.setattr(funnel, "_drive_probe", wrapper)
    with pytest.raises(AssertionError, match="record_state"):
        run_funnel(spy, _probe_set(_probe()), config=FunnelConfig())  # type: ignore[arg-type]
    assert spy.calls == ["neutral", "record_state"]


def test_explain_receives_family_ids() -> None:
    surface = StubSurface()
    probe = _probe(family=(("c1", "h1"), ("c2", "h2")))
    run_funnel(surface, _probe_set(probe), config=FunnelConfig())
    assert surface.explain_calls == [{"profile_id": "default", "query": "q1", "family_ids": ("c1", "c2")}]


def test_explain_and_recall_receive_configured_profile() -> None:
    surface = StubSurface()
    config = FunnelConfig(profile_id="p7")
    run_funnel(surface, _probe_set(_probe()), config=config)
    assert surface.explain_calls[0]["profile_id"] == "p7"
    assert surface.recall_calls[0]["profile_id"] == "p7"


def test_stages_recorded_for_every_probe() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            candidates=(_candidate("c1"),),
            windows=(_window(present=True, member_similarity=0.8),),
        ),
        recall=lambda **_: _body(({"id": "c1", "kind": "chunk", "text": "x"},)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    probe = report.probes[0]
    assert probe.stage.target is not None and probe.stage.target.id == "c1"
    assert probe.stage.served_rank == 1
    assert probe.stage.fate == "SERVED"
    assert probe.stage.above_floor is True
    assert probe.stage.in_window is True and probe.stage.first_window == "k"
    assert probe.stage.stored is True


def test_fate_floor_killed_when_below_floor() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.3),),
            floor_dropped=1,
        ),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "FLOOR_KILLED" and stage.above_floor is False


def test_above_floor_boundary_accepts_equal_similarity() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(present=True, member_similarity=0.45),),
            floor_dropped=1,
        ),
        recall=lambda **_: _body((_entry("c2", text="z", tokens=800),), tokens_used=800, dropped_count=1),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.above_floor is True
    assert stage.fate == "BUDGET_KILLED"


def test_fate_pool_miss_when_absent_from_windows() -> None:
    surface = StubSurface(recall=lambda **_: _body((_outsider(),)))
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "POOL_MISS" and stage.above_floor is None
    assert stage.in_window is False and stage.first_window is None


def test_empty_windows_treated_as_absent() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(windows=()),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "POOL_MISS" and stage.above_floor is None


def test_window_present_without_similarity_is_refused() -> None:
    surface = StubSurface(explain=lambda **_: _view(windows=(_window(present=True, member_similarity=None),)))
    with pytest.raises(InvalidRun, match="member_similarity"):
        run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())


def test_deeper_window_hit_records_first_present_label() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(
                _window(label="k", depth=20, present=False),
                _window(label="2k", depth=40, present=True, member_similarity=0.7),
            )
        ),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.in_window is True and stage.first_window == "2k"
    assert stage.above_floor is None and stage.fate == "POOL_MISS"


@pytest.mark.parametrize(
    ("served_rank", "present", "above_floor", "floor_dropped", "dedup", "dropped", "entries", "top_k"),
    [
        (1, True, True, 0, 0, 0, 1, 8),
        (None, False, None, 0, 0, 0, 1, 8),
        (None, True, False, 1, 0, 0, 1, 8),
        (None, True, False, 0, 0, 0, 1, 8),
        (None, True, True, 0, 1, 0, 1, 8),
        (None, True, True, 0, 1, 1, 1, 8),
        (None, True, True, 0, 0, 0, 8, 8),
        (None, True, True, 0, 0, 0, 7, 8),
    ],
)
def test_fate_ladder_matches_product_classifier(
    served_rank: int | None,
    present: bool,
    above_floor: bool | None,
    floor_dropped: int,
    dedup: int,
    dropped: int,
    entries: int,
    top_k: int,
) -> None:
    expected = _classify_fate(
        served_rank=served_rank,
        present_at_window=present,
        above_floor=above_floor,
        floor_dropped=floor_dropped,
        dedup_collapsed=dedup,
        dropped_count=dropped,
        served_entries=entries,
        top_k=top_k,
    )
    if present:
        similarity = 0.8 if above_floor is not False else 0.3
        windows: tuple[WindowHit, ...] = (_window(present=True, member_similarity=similarity),)
    else:
        windows = (_window(),)
    recalled: Sequence[Mapping[str, Any]]
    if served_rank is None:
        recalled = tuple(_outsider(f"o{i}", "z") for i in range(entries))
    else:
        recalled = ({"id": "c1", "kind": "chunk", "text": "x"},)
    body = _body(
        recalled,
        dropped_count=dropped,
        coverage={"dedup_collapsed": dedup},
    )
    surface = StubSurface(
        explain=lambda **_: _view(windows=windows, top_k=top_k, floor_dropped=floor_dropped),
        recall=lambda **_: body,
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig(top_k=top_k))
    stage = report.probes[0].stage
    assert (stage.fate, stage.reason) == expected
    assert stage.fate in FATE_VALUES


def test_fate_ladder_distinguishes_collapse_rank_and_budget() -> None:
    for fate in ("DEDUP_COLLAPSED", "RANK_CAPPED", "BUDGET_KILLED"):
        report = _run_fates([fate])
        assert report.probes[0].stage.fate == fate


def test_fate_ladder_distinguishes_gate_fates() -> None:
    for fate in ("CONSOLIDATED_GATED", "DECAY_GATED"):
        report = _run_fates([fate])
        assert report.probes[0].stage.fate == fate


def test_consolidated_gate_fixture_records_target_facts() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(),),
            consolidated_gated=True,
            target_consolidated=True,
            gate_detail="consolidated",
        ),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "CONSOLIDATED_GATED"
    assert stage.reason == "consolidated-gated"
    assert stage.gate_detail == "consolidated"
    assert stage.target_consolidated is True
    assert stage.target_decay_weight == 1.0
    assert stage.target_explicit_pin is False
    assert stage.target_tokens == 1


def test_decay_gate_fixture_records_decay_detail() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(),),
            decay_gated=True,
            target_decay_weight=0.05,
            gate_detail="decay_below_floor",
        ),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "DECAY_GATED"
    assert stage.reason == "decay-below-floor"
    assert stage.gate_detail == "decay_below_floor"
    assert stage.target_decay_weight == 0.05


def test_both_gates_take_consolidated_fate_and_record_both_facts() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(),),
            consolidated_gated=True,
            decay_gated=True,
            target_consolidated=True,
            target_decay_weight=0.05,
            gate_detail="consolidated+decay_below_floor",
        ),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "CONSOLIDATED_GATED"
    assert stage.gate_detail == "consolidated+decay_below_floor"
    assert stage.target_consolidated is True
    assert stage.target_decay_weight == 0.05


def test_pin_rescue_cue_insufficient_is_a_distinct_decay_gate_reason() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            windows=(_window(),),
            decay_gated=True,
            target_explicit_pin=True,
            target_decay_weight=0.2,
            gate_detail="rescue_cue_below_min",
        ),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "DECAY_GATED"
    assert stage.gate_detail == "rescue_cue_below_min"
    assert stage.reason == "rescue-cue-below-min"
    assert stage.target_explicit_pin is True


def test_window_diagnostics_record_relaxed_windows_and_first_window() -> None:
    relaxed = (
        _window(label="k", depth=20, present=False),
        _window(label="2k", depth=40, present=True, member_similarity=0.8),
    )
    surface = StubSurface(
        explain=lambda **_: _view(windows=(_window(),), relaxed_windows=relaxed),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.relaxed_windows == relaxed
    assert stage.relaxed_first_window == "2k"
    assert stage.in_window is False and stage.fate == "POOL_MISS"


def test_relaxed_first_window_is_none_when_no_relaxed_window_hits() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(windows=(_window(),), relaxed_windows=(_window(),)),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    assert report.probes[0].stage.relaxed_first_window is None


@pytest.mark.parametrize(
    "fate",
    [
        "SERVED",
        "CONSOLIDATED_GATED",
        "DECAY_GATED",
        "POOL_MISS",
        "FLOOR_KILLED",
        "DEDUP_COLLAPSED",
        "RANK_CAPPED",
        "BUDGET_KILLED",
    ],
)
def test_every_fixture_classifies_uniquely_and_arithmetic_conserves(fate: str) -> None:
    report = _run_fates([fate])
    assert [probe.stage.fate for probe in report.probes] == [fate]
    assert sum(report.fates.values()) == len(report.probes) == 1
    assert report.fates[fate] == 1


def test_fixture_fates_are_pairwise_distinct_and_conserve_arithmetic() -> None:
    fixtures = (
        "SERVED",
        "CONSOLIDATED_GATED",
        "DECAY_GATED",
        "POOL_MISS",
        "FLOOR_KILLED",
        "DEDUP_COLLAPSED",
        "RANK_CAPPED",
        "BUDGET_KILLED",
    )
    report = _run_fates(list(fixtures))
    observed = [probe.stage.fate for probe in report.probes]
    assert observed == list(fixtures)
    assert len(set(observed)) == len(fixtures)
    assert sum(report.fates.values()) == len(report.probes) == len(fixtures)


def test_unresolved_verified_target_is_refused() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            target_decay_weight=None,
            target_consolidated=None,
            target_explicit_pin=None,
            target_tokens=None,
        )
    )
    with pytest.raises(InvalidRun, match="target"):
        run_funnel(surface, _probe_set(_probe(verified=True)), config=FunnelConfig())


def test_unresolved_unverified_target_is_allowed() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            target_decay_weight=None,
            target_consolidated=None,
            target_explicit_pin=None,
            target_tokens=None,
        ),
        recall=lambda **_: _body((_outsider(),)),
    )
    report = run_funnel(surface, _probe_set(_probe(verified=False)), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.fate == "POOL_MISS"
    assert stage.target_decay_weight is None
    assert stage.target_consolidated is None
    assert stage.target_explicit_pin is None
    assert stage.target_tokens is None


def test_partial_target_facts_are_refused() -> None:
    surface = StubSurface(explain=lambda **_: _view(target_tokens=None))
    with pytest.raises(InvalidRun, match="target"):
        run_funnel(surface, _probe_set(_probe(verified=False)), config=FunnelConfig())


def test_competitor_default_rule() -> None:
    entries = (
        {"id": "c1", "kind": "chunk", "text": "x"},
        {"id": "c2", "kind": "chunk", "text": "z"},
        {"id": "g1", "kind": "graph"},
    )
    surface = StubSurface(recall=lambda **_: _body(entries))
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    assert report.probes[0].stage.competitor == "c2"


def test_hit_and_competitor_use_both_family_arms() -> None:
    target_hash = text_sha256("y")
    family = (("c1", target_hash),)
    probe = _probe(family=family)

    body_id_arm = _body(
        (
            {"id": "c1", "kind": "chunk", "text": "x"},
            {"id": "c2", "kind": "chunk", "text": "z"},
        )
    )
    report = run_funnel(StubSurface(recall=lambda **_: body_id_arm), _probe_set(probe), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.served_rank == 1 and stage.fate == "SERVED"

    body_sha_arm_late = _body(
        (
            {"id": "c2", "kind": "chunk", "text": "z"},
            {"id": "c9", "kind": "chunk", "text": "y"},
        )
    )
    report = run_funnel(
        StubSurface(recall=lambda **_: body_sha_arm_late),
        _probe_set(probe),
        config=FunnelConfig(),
    )
    stage = report.probes[0].stage
    assert stage.served_rank == 2 and stage.fate == "SERVED"
    assert stage.competitor == "c2"

    body_sha_arm_first = _body(
        (
            {"id": "c9", "kind": "chunk", "text": "y"},
            {"id": "c2", "kind": "chunk", "text": "z"},
        )
    )
    report = run_funnel(
        StubSurface(recall=lambda **_: body_sha_arm_first),
        _probe_set(probe),
        config=FunnelConfig(),
    )
    stage = report.probes[0].stage
    assert stage.served_rank == 1 and stage.competitor == "c2"


def test_non_chunk_entry_is_not_a_served_hit() -> None:
    quick = StubSurface(recall=lambda **_: _body(({"id": "c1", "kind": "graph"}, _outsider())))
    report = run_funnel(quick, _probe_set(_probe()), config=FunnelConfig())
    assert report.probes[0].stage.served_rank is None


def test_signed_competitor_reported_alongside() -> None:
    entries = (
        {"id": "c1", "kind": "chunk", "text": "x"},
        {"id": "c2", "kind": "chunk", "text": "z"},
    )
    surface = StubSurface(recall=lambda **_: _body(entries))
    probe = _probe(competitor={"chunk_id": "c9", "reason": "x"})
    report = run_funnel(surface, _probe_set(probe), config=FunnelConfig())
    stage = report.probes[0].stage
    assert stage.signed_competitor == "c9" and stage.competitor == "c2"


def test_signed_competitor_absent_when_probe_has_none() -> None:
    surface = StubSurface(recall=lambda **_: _body((_outsider(),)))
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    assert report.probes[0].stage.signed_competitor is None


def test_signed_competitor_reads_attribute_form() -> None:
    @dataclass(frozen=True)
    class _Competitor:
        chunk_id: str

    surface = StubSurface(recall=lambda **_: _body((_outsider(),)))
    probe = _probe(competitor=_Competitor("c8"))
    report = run_funnel(surface, _probe_set(probe), config=FunnelConfig())
    assert report.probes[0].stage.signed_competitor == "c8"


def test_competitor_of_rules() -> None:
    entries = (
        {"id": "g1", "kind": "graph"},
        {"id": "c9", "kind": "chunk", "text": "y"},
        {"id": "c2", "kind": "chunk", "text": "z"},
    )
    hashes = (text_sha256("y"),)
    assert competitor_of(entries, ("g1",), hashes) == "c2"
    assert competitor_of(entries, ("other",), hashes) == "g1"
    assert competitor_of(entries, ("g1", "c2"), hashes) is None
    assert competitor_of((), ("c1",), ("h1",)) is None


def test_stop_rule_reopens_on_pool_miss() -> None:
    report = _run_fates(["POOL_MISS", "POOL_MISS", "SERVED"])
    assert report.stop_rule == "reopen_admission" and report.dominant_loss == "POOL_MISS"
    assert stop_rule(report) == "reopen_admission"


def test_stop_rule_reopens_on_floor_killed() -> None:
    report = _run_fates(["FLOOR_KILLED", "SERVED", "SERVED"])
    assert report.stop_rule == "reopen_admission" and report.dominant_loss == "FLOOR_KILLED"


def test_stop_rule_continues_when_ranking_losses_dominate() -> None:
    report = _run_fates(["RANK_CAPPED", "RANK_CAPPED", "SERVED"])
    assert report.stop_rule == "continue" and report.dominant_loss == "RANK_CAPPED"
    assert stop_rule(report) == "continue"


@pytest.mark.parametrize("fate", ["DEDUP_COLLAPSED", "RANK_CAPPED", "BUDGET_KILLED"])
def test_stop_rule_continues_for_each_other_single_loss(fate: str) -> None:
    report = _run_fates([fate])
    assert report.dominant_loss == fate and report.stop_rule == "continue"


@pytest.mark.parametrize("fate", ["CONSOLIDATED_GATED", "DECAY_GATED", "POOL_MISS", "FLOOR_KILLED"])
def test_stop_rule_reopens_for_each_admission_loss(fate: str) -> None:
    report = _run_fates([fate, "SERVED"])
    assert report.dominant_loss == fate and report.stop_rule == "reopen_admission"
    assert stop_rule(report) == "reopen_admission"


def test_dominant_loss_ties_follow_loss_fate_order() -> None:
    report = _run_fates(["FLOOR_KILLED", "POOL_MISS"])
    assert report.dominant_loss == "POOL_MISS"
    assert stop_rule(FunnelReport(dominant_loss="POOL_MISS")) == "reopen_admission"
    report = _run_fates(["RANK_CAPPED", "DEDUP_COLLAPSED"])
    assert report.dominant_loss == "DEDUP_COLLAPSED"
    report = _run_fates(["DECAY_GATED", "CONSOLIDATED_GATED"])
    assert report.dominant_loss == "CONSOLIDATED_GATED"
    report = _run_fates(["POOL_MISS", "DECAY_GATED"])
    assert report.dominant_loss == "DECAY_GATED"
    report = _run_fates(["CONSOLIDATED_GATED", "SERVED"])
    assert report.dominant_loss == "CONSOLIDATED_GATED"
    assert LOSS_FATES == FATE_VALUES[1:]
    assert LOSS_FATES == (
        "CONSOLIDATED_GATED",
        "DECAY_GATED",
        "POOL_MISS",
        "FLOOR_KILLED",
        "DEDUP_COLLAPSED",
        "RANK_CAPPED",
        "BUDGET_KILLED",
    )


def test_no_losses_leaves_no_dominant_loss() -> None:
    report = _run_fates(["SERVED", "SERVED"])
    assert report.dominant_loss is None and report.stop_rule == "continue"
    assert report.fates == {
        "SERVED": 2,
        "CONSOLIDATED_GATED": 0,
        "DECAY_GATED": 0,
        "POOL_MISS": 0,
        "FLOOR_KILLED": 0,
        "DEDUP_COLLAPSED": 0,
        "RANK_CAPPED": 0,
        "BUDGET_KILLED": 0,
    }


def test_confirming_recall_mismatch_refused() -> None:
    probe = _probe("p1", "q1")
    other = _body((_outsider(),))
    with pytest.raises(InvalidRun, match="confirming recall mismatch"):
        run_funnel(
            StubSurface(),
            _probe_set(probe),
            config=FunnelConfig(),
            confirm=lambda _profile, _cue: other,
        )


@pytest.mark.parametrize(
    ("mutate", "field"),
    [
        (lambda body: body["memory"].__setitem__("tokens_used", 999), "tokens_used"),
        (
            lambda body: body["memory"].__setitem__(
                "entries",
                [
                    {"id": "c1", "kind": "chunk", "text": "x"},
                    {"id": "c2", "kind": "chunk", "text": "z"},
                ],
            ),
            "served_ids",
        ),
    ],
)
def test_confirming_recall_mismatch_names_probe_and_field(mutate: Any, field: str) -> None:
    surface = StubSurface()
    original = _body()

    def confirm(_profile: str, _cue: str) -> dict[str, Any]:
        body = json.loads(json.dumps(original))
        mutate(body)
        return body

    with pytest.raises(InvalidRun, match=rf"confirming recall mismatch: p1 {field}"):
        run_funnel(surface, _probe_set(_probe("p1", "q1")), config=FunnelConfig(), confirm=confirm)


def test_confirm_malformed_body_is_a_mismatch() -> None:
    with pytest.raises(InvalidRun, match="confirming recall mismatch: p1"):
        run_funnel(
            StubSurface(),
            _probe_set(_probe("p1", "q1")),
            config=FunnelConfig(),
            confirm=lambda _profile, _cue: {},
        )


def test_confirm_order_mismatch_is_refused() -> None:
    surface = StubSurface(
        recall=lambda **_: _body(
            (
                {"id": "c1", "kind": "chunk", "text": "x"},
                {"id": "c2", "kind": "chunk", "text": "z"},
            )
        )
    )
    reversed_body = _body(
        (
            {"id": "c2", "kind": "chunk", "text": "z"},
            {"id": "c1", "kind": "chunk", "text": "x"},
        )
    )
    with pytest.raises(InvalidRun, match="confirming recall mismatch: p1 served_ids"):
        run_funnel(
            surface,
            _probe_set(_probe("p1", "q1")),
            config=FunnelConfig(),
            confirm=lambda _profile, _cue: reversed_body,
        )


def test_confirming_recall_match_recorded() -> None:
    surface = StubSurface()
    report = run_funnel(
        surface,
        _probe_set(_probe("p1", "q1"), _probe("p2", "q2")),
        config=FunnelConfig(),
        confirm=lambda _profile, _cue: _body(),
    )
    assert report.confirmations == 2 and all(p.confirmed for p in report.probes)


def test_confirm_not_called_when_absent_and_flags_false() -> None:
    surface = StubSurface()
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    assert report.confirmations == 0 and report.probes[0].confirmed is False


def test_confirm_receives_profile_and_cue_in_order() -> None:
    calls: list[tuple[str, str]] = []

    def confirm(profile_id: str, cue: str) -> dict[str, Any]:
        calls.append((profile_id, cue))
        return _body()

    run_funnel(
        StubSurface(),
        _probe_set(_probe("p1", "q1"), _probe("p2", "q2")),
        config=FunnelConfig(),
        confirm=confirm,
    )
    assert calls == [("default", "q1"), ("default", "q2")]


def test_confirm_receives_configured_profile() -> None:
    calls: list[tuple[str, str]] = []

    def confirm(profile_id: str, cue: str) -> dict[str, Any]:
        calls.append((profile_id, cue))
        return _body()

    run_funnel(
        StubSurface(),
        _probe_set(_probe("p1", "q1")),
        config=FunnelConfig(profile_id="p9"),
        confirm=confirm,
    )
    assert calls == [("p9", "q1")]


def test_confirm_skips_unprocessed_probes() -> None:
    calls: list[tuple[str, str]] = []

    def confirm(profile_id: str, cue: str) -> dict[str, Any]:
        calls.append((profile_id, cue))
        return _body()

    probes = (
        _probe("p0", "q0", kind="honest_empty", family=()),
        _probe("p1", "q1"),
    )
    report = run_funnel(StubSurface(), _probe_set(*probes), config=FunnelConfig(), confirm=confirm)
    assert calls == [("default", "q1")]
    assert report.confirmations == 1


def test_funnel_skips_honest_empty_probes() -> None:
    probes = (
        _probe("p0", "q0", kind="honest_empty", family=()),
        _probe("p1", "q1"),
    )
    report = run_funnel(StubSurface(), _probe_set(*probes), config=FunnelConfig())
    assert [p.qid for p in report.probes] == ["p1"]


def test_funnel_skips_honest_empty_probe_with_nonempty_family() -> None:
    probes = (_probe("p0", "q0", kind="honest_empty", family=(("c1", "h1"),)),)
    surface = StubSurface()
    report = run_funnel(surface, _probe_set(*probes), config=FunnelConfig())
    assert report.probes == ()
    assert surface.explain_calls == []


@pytest.mark.parametrize("kind", ["positive", "miss_seed"])
def test_funnel_skips_non_honest_probe_with_empty_family(kind: str) -> None:
    probes = (_probe("p0", "q0", kind=kind, family=()),)
    surface = StubSurface()
    report = run_funnel(surface, _probe_set(*probes), config=FunnelConfig())
    assert report.probes == ()
    assert surface.explain_calls == []


def test_funnel_skips_probes_without_family_or_unknown_kind() -> None:
    probes = (
        _probe("p0", "q0", family=()),
        _probe("p1", "q1", kind="other"),
        _probe("p2", "q2", kind="miss_seed"),
    )
    surface = StubSurface()
    report = run_funnel(surface, _probe_set(*probes), config=FunnelConfig())
    assert [p.qid for p in report.probes] == ["p2"]
    assert len(surface.explain_calls) == 1


def test_funnel_preserves_entry_order_and_probe_metadata() -> None:
    probes = (
        _probe("p2", "q2", kind="miss_seed", stratum="hard", family=(("c7", "h7"),)),
        _probe("p1", "q1", kind="positive", stratum="easy", family=(("c1", "h1"), ("c2", "h2"))),
    )
    surface = StubSurface()
    report = run_funnel(surface, _probe_set(*probes), config=FunnelConfig())
    assert [p.qid for p in report.probes] == ["p2", "p1"]
    assert [p.kind for p in report.probes] == ["miss_seed", "positive"]
    assert [p.stratum for p in report.probes] == ["hard", "easy"]
    assert report.probes[1].family_ids == ("c1", "c2")
    assert report.probes[1].family_hashes == ("h1", "h2")
    assert [call["query"] for call in surface.explain_calls] == ["q2", "q1"]


def test_target_uses_best_ranked_family_candidate() -> None:
    candidates = (
        _candidate("outsider", rank=1),
        _candidate("c1", rank=3, kind="chunk"),
        _candidate("c1", rank=2, kind="graph"),
    )
    surface = StubSurface(explain=lambda **_: _view(candidates=candidates))
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    target = report.probes[0].stage.target
    assert target is not None and target.id == "c1" and target.rank == 2 and target.kind == "graph"


def test_target_none_when_no_family_candidate() -> None:
    surface = StubSurface(explain=lambda **_: _view(candidates=(_candidate("other", rank=1),)))
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    assert report.probes[0].stage.target is None


def test_funnel_reads_only_pinned_probe_fields() -> None:
    ps = _StrictProbeSet(
        entries=(
            _StrictProbe(
                qid="p1",
                cue="q1",
                kind="positive",
                stratum="s1",
                family=(_StrictMember("c1", "h1"),),
                presence=_StrictPresence(True),
                competitor={"chunk_id": "c9", "reason": "x"},
            ),
        ),
        phase="tune",
        frozen_sha256="b" * 64,
    )
    surface = StubSurface(
        explain=lambda **_: _view(candidates=(_candidate("c1"),)),
        recall=lambda **_: _body(
            (
                {"id": "c1", "kind": "chunk", "text": "x"},
                {"id": "c2", "kind": "chunk", "text": "z"},
            )
        ),
    )
    report = run_funnel(surface, ps, config=FunnelConfig())  # type: ignore[arg-type]
    assert report.probe_set_digest == ps.frozen_sha256
    assert report.probe_set_phase == "tune"
    assert report.probes[0].stage.signed_competitor == "c9"
    assert report.probes[0].stage.competitor == "c2"


def test_funnel_report_is_json_serializable() -> None:
    surface = StubSurface(
        explain=lambda **_: _view(
            candidates=(_candidate("c1"),),
            windows=(_window(present=True, member_similarity=0.8),),
        ),
    )
    report = run_funnel(surface, _probe_set(_probe()), config=FunnelConfig())
    serialized = json.dumps(report.to_dict(), allow_nan=False)
    decoded = json.loads(serialized)
    assert decoded["schema"] == "mnemoseed.funnel/3"
    assert decoded["schema"] == FUNNEL_SCHEMA
    assert sorted(decoded["config"]) == [
        "budget_tokens",
        "min_decay",
        "min_similarity",
        "profile_id",
        "rescue_cue_min",
        "rescue_min_decay",
        "top_k",
        "vector_top_k",
        "window_multiples",
    ]
    assert decoded["config"]["window_multiples"] == [1, 2, 4]
    assert decoded["truncated_entries"] == 0
    assert decoded["truncated_probes"] == 0
    assert decoded["truncated_ratio"] == 0.0
    assert decoded["truncated_probe_ratio"] == 0.0
    assert decoded["truncated_hits"] == 0
    stage = decoded["probes"][0]["stage"]
    assert stage["truncated_entries"] == 0
    assert stage["truncated_ratio"] == 0.0
    assert stage["hit_truncated"] is False
    assert report.to_dict()["config"] == dataclasses.asdict(FunnelConfig())
    assert report.to_dict() == dataclasses.asdict(report)


def test_funnel_report_defaults_and_field_sets() -> None:
    report = FunnelReport()
    assert report.schema == FUNNEL_SCHEMA
    assert report.stop_rule == "continue"
    assert report.probe_set_digest == "" and report.probe_set_phase == ""
    assert report.probes == () and report.fates == {}
    assert report.dominant_loss is None and report.confirmations == 0
    assert report.truncated_entries == 0
    assert report.truncated_probes == 0
    assert report.truncated_ratio == 0.0
    assert report.truncated_probe_ratio == 0.0
    assert report.truncated_hits == 0
    assert dataclasses.fields(FunnelConfig) and (
        [field.name for field in dataclasses.fields(FunnelConfig)]
        == [
            "profile_id",
            "top_k",
            "budget_tokens",
            "vector_top_k",
            "min_similarity",
            "min_decay",
            "rescue_min_decay",
            "rescue_cue_min",
            "window_multiples",
        ]
    )


def test_funnel_runs_are_deterministic() -> None:
    probes = (_probe("p1", "q1"), _probe("p2", "q2", kind="miss_seed"))
    first = run_funnel(StubSurface(), _probe_set(*probes), config=FunnelConfig())
    second = run_funnel(StubSurface(), _probe_set(*probes), config=FunnelConfig())
    assert first.to_dict() == second.to_dict()


def test_funnel_defaults_derive_from_product_config_objects() -> None:
    assemble = AssembleConfig()
    hybrid = HybridConfig()
    config = FunnelConfig()
    assert config.top_k == assemble.top_k
    assert config.budget_tokens == assemble.budget_tokens
    assert config.vector_top_k == hybrid.vector_top_k
    assert config.min_similarity == hybrid.min_similarity
    assert config.min_decay == hybrid.min_decay
    assert config.rescue_min_decay == hybrid.rescue_min_decay
    assert config.rescue_cue_min == hybrid.rescue_cue_min
    view = ExplainView(profile_id="default", query="q1")
    assert view.top_k == assemble.top_k
    assert view.budget_tokens == assemble.budget_tokens
    assert view.vector_top_k == hybrid.vector_top_k
    assert view.min_similarity == hybrid.min_similarity
    assert view.min_decay == hybrid.min_decay
    assert view.rescue_min_decay == hybrid.rescue_min_decay
    assert view.rescue_cue_min == hybrid.rescue_cue_min
    assert dataclasses.fields(ExplainView)
    assert {field.name for field in dataclasses.fields(ExplainView)} == {
        "profile_id",
        "query",
        "candidates",
        "windows",
        "relaxed_windows",
        "window_multiples",
        "vector_hits",
        "graph_hits",
        "floor_dropped",
        "top_k",
        "budget_tokens",
        "vector_top_k",
        "min_similarity",
        "min_decay",
        "rescue_min_decay",
        "rescue_cue_min",
        "target_decay_weight",
        "target_consolidated",
        "target_explicit_pin",
        "target_tokens",
        "consolidated_gated",
        "decay_gated",
        "gate_detail",
    }


def test_funnel_derived_defaults_are_product_config_attribute_accesses() -> None:
    expected = {
        "top_k": "_ASSEMBLE_DEFAULTS.top_k",
        "budget_tokens": "_ASSEMBLE_DEFAULTS.budget_tokens",
        "vector_top_k": "_HYBRID_DEFAULTS.vector_top_k",
        "min_similarity": "_HYBRID_DEFAULTS.min_similarity",
        "min_decay": "_HYBRID_DEFAULTS.min_decay",
        "rescue_min_decay": "_HYBRID_DEFAULTS.rescue_min_decay",
        "rescue_cue_min": "_HYBRID_DEFAULTS.rescue_cue_min",
    }
    tree = ast.parse(_FUNNEL_PATH.read_text(encoding="utf-8"), filename=str(_FUNNEL_PATH))
    module_assigns: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                module_assigns[target.id] = ast.unparse(node.value)
    assert module_assigns.get("_ASSEMBLE_DEFAULTS") == "AssembleConfig()"
    assert module_assigns.get("_HYBRID_DEFAULTS") == "HybridConfig()"
    for class_name in ("ExplainView", "FunnelConfig"):
        class_defaults: dict[str, str] = {}
        for node in tree.body:
            if not (isinstance(node, ast.ClassDef) and node.name == class_name):
                continue
            for statement in node.body:
                if (
                    isinstance(statement, ast.AnnAssign)
                    and isinstance(statement.target, ast.Name)
                    and statement.value is not None
                ):
                    class_defaults[statement.target.id] = ast.unparse(statement.value)
        assert class_defaults, class_name
        for field_name, expression in expected.items():
            actual = class_defaults[field_name]
            assert actual == expression, f"{class_name}.{field_name} default is {actual!r}"
            parsed = ast.parse(actual, mode="eval").body
            assert isinstance(parsed, ast.Attribute)
            assert isinstance(parsed.value, ast.Name)
            assert parsed.value.id in {"_ASSEMBLE_DEFAULTS", "_HYBRID_DEFAULTS"}
            assert not isinstance(parsed.value, ast.Constant)


def test_funnel_fate_ladder_is_the_shared_definition() -> None:
    assert funnel.FATE_VALUES is recall_coverage_module.FATE_VALUES
    assert funnel.LOSS_FATES is recall_coverage_module.LOSS_FATES
    tree = ast.parse(_FUNNEL_PATH.read_text(encoding="utf-8"), filename=str(_FUNNEL_PATH))
    assigned: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                assigned.add(target.id)
    assert not ({"FATE_VALUES", "LOSS_FATES"} & assigned)


def test_funnel_module_imports_are_limited_to_config_and_eval() -> None:
    tree = ast.parse(_FUNNEL_PATH.read_text(encoding="utf-8"), filename=str(_FUNNEL_PATH))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            assert node.module is not None
            if node.module == "__future__":
                assert [alias.name for alias in node.names] == ["annotations"]
                assert node.level == 0
            imported.add(node.module)
    assert imported <= _ALLOWED_STDLIB | _ALLOWED_EVAL_MODULES | _ALLOWED_PRODUCT_CONFIG_MODULES
    allowed_product = _ALLOWED_EVAL_MODULES | _ALLOWED_PRODUCT_CONFIG_MODULES
    assert not any(
        module.startswith("mnemoseed_local") and module not in allowed_product for module in imported
    )
    assert "__future__" in imported


def test_funnel_import_names_are_pinned() -> None:
    tree = ast.parse(_FUNNEL_PATH.read_text(encoding="utf-8"), filename=str(_FUNNEL_PATH))
    names: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("mnemoseed_local"):
            names.setdefault(node.module, set()).update(alias.name for alias in node.names)
    assert names == {
        "mnemoseed_local.eval.recall_coverage": {"FATE_VALUES", "LOSS_FATES", "_classify_fate"},
        "mnemoseed_local.eval.realcorpus_recall.manifest": {"InvalidRun"},
        "mnemoseed_local.eval.realcorpus_recall.normalize": {"text_sha256"},
        "mnemoseed_local.eval.realcorpus_recall.probes": {"ProbeSet", "probe_set_digest"},
        "mnemoseed_local.eval.realcorpus_recall.replay": {"parse_truncation_wire"},
        "mnemoseed_local.retrieve.assemble": {"AssembleConfig"},
        "mnemoseed_local.retrieve.hybrid": {"HybridConfig"},
    }


def test_funnel_reads_ast_matches_protocol() -> None:
    spy = SpySurface()
    probes = (_probe("p1", "q1"), _probe("p2", "q2"))
    run_funnel(spy, _probe_set(*probes), config=FunnelConfig())  # type: ignore[arg-type]
    assert spy.calls.count("explain") == len(probes)
    assert spy.calls.count("recall") == len(probes)
    assert set(spy.calls) - {"neutral", "explain", "recall"} == set()


def test_funnel_does_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("funnel performed I/O")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(io, "open", forbidden)
    monkeypatch.setattr(os, "open", forbidden)
    monkeypatch.setattr(pathlib.Path, "open", forbidden)
    monkeypatch.setattr(pathlib.Path, "read_bytes", forbidden)
    monkeypatch.setattr(pathlib.Path, "read_text", forbidden)
    monkeypatch.setattr(pathlib.Path, "write_bytes", forbidden)
    monkeypatch.setattr(pathlib.Path, "write_text", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    report = run_funnel(StubSurface(), _probe_set(_probe()), config=FunnelConfig())
    assert [p.qid for p in report.probes] == ["p1"]

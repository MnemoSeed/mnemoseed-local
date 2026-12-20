"""Probe-set document loading, anchor verification and bucket assignment."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date as date_type
from pathlib import Path

from mnemoseed_local.eval.realcorpus_recall import normalize
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, is_sha256, load_strict_json

PROBE_SET_SCHEMA = "mnemoseed.probe-set/1"
ANCHOR_SCHEMA = "mnemoseed.probe-set-anchor/1"
FROZEN_SHA256_ALGORITHM = (
    "sha256 of UTF-8 JSON with frozen_sha256 removed (top and per-entry), "
    "sort_keys=True, ensure_ascii=False, separators=(',', ':')"
)
DEFAULT_ANCHOR_PATH = Path("docs/zh/eval/realcorpus-recall/probe-sets/probe-set-anchor.json")
PHASES = ("tune", "judge")
STRATA = frozenset({"self_cue", "cross_turn", "owner_authored"})
KINDS = frozenset({"positive", "miss_seed", "honest_empty"})
BUCKETS = ("primary", "self_cue", "honest_empty", "unavailable")

_TOP_KEYS = frozenset(
    {
        "schema",
        "status",
        "signed",
        "owner_signature",
        "frozen_at",
        "frozen_sha256_algorithm",
        "phase",
        "snapshot",
        "rule_digest",
        "entries",
        "frozen_sha256",
    }
)
_ENTRY_REQUIRED_KEYS = frozenset(
    {
        "qid",
        "cue",
        "lang",
        "kind",
        "stratum",
        "source",
        "family",
        "overlap",
        "presence",
        "absence",
        "author",
        "date",
        "frozen_sha256",
    }
)
_SOURCE_KEYS = frozenset({"origin", "session_id", "turn_start", "turn_end", "document_id"})
_SIGNATURE_KEYS = frozenset({"kind", "verbatim", "date", "provenance"})
_SNAPSHOT_KEYS = frozenset(
    {
        "corpus_manifest_sha256",
        "config_sha256",
        "embedder_model_version",
        "row_count",
        "vector_sha256",
        "score_sha256",
        "model_sha256",
        "semantic_root_sha256",
    }
)
_SNAPSHOT_SHA256_KEYS = (
    "corpus_manifest_sha256",
    "config_sha256",
    "vector_sha256",
    "score_sha256",
    "model_sha256",
    "semantic_root_sha256",
)
_RULE_DIGEST_KEYS = frozenset(
    {
        "normalization",
        "ngram_n",
        "unspaced",
        "neardup_jaccard",
        "neardup_cosine",
        "neardup_margin",
        "absence_nn_threshold",
        "absence_calibration_digest",
        "stop_entities",
        "stop_df_min",
    }
)
_FAMILY_KEYS = frozenset({"chunk_id", "normalized_text_sha256"})
_OVERLAP_KEYS = frozenset({"cue_in_target", "char5_jaccard", "entity_overlap"})
_PRESENCE_KEYS = frozenset({"verified", "checked_at"})
_ABSENCE_KEYS = frozenset(
    {"lexical_hits", "entity_hits", "nn_max_cosine", "nn_chunk_id", "attested_by", "attested_at"}
)
_COMPETITOR_KEYS = frozenset({"chunk_id", "reason"})
_ANCHOR_KEYS = frozenset({"schema", "sets"})
_ANCHOR_SET_KEYS = frozenset({"phase", "digest", "entry_count", "qids", "signed", "owner_signature", "date"})
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def frozen_digest(document: Mapping[str, object]) -> str:
    payload = {key: value for key, value in document.items() if key != "frozen_sha256"}
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def rules_sha256(ps: ProbeSet) -> str:
    encoded = json.dumps(
        ps.rule_digest,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def probe_set_digest(ps: ProbeSet) -> str:
    return ps.frozen_sha256


def _require_mapping(value: object, what: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise InvalidRun(f"malformed {what}")
    return value


def _exact_keys(data: Mapping[str, object], keys: frozenset[str], what: str) -> None:
    if set(data) != keys:
        raise InvalidRun(f"malformed {what}")


def _require_str(data: Mapping[str, object], key: str, what: str, *, allow_empty: bool = False) -> str:
    value = data[key]
    if not isinstance(value, str) or (not allow_empty and not value):
        raise InvalidRun(f"invalid {what}: {key}")
    return value


def _require_date(value: object, what: str) -> str:
    if not isinstance(value, str) or not _DATE_PATTERN.match(value):
        raise InvalidRun(f"invalid {what}: date")
    try:
        date_type.fromisoformat(value)
    except ValueError as exc:
        raise InvalidRun(f"invalid {what}: date") from exc
    return value


def _require_bool(data: Mapping[str, object], key: str, what: str) -> bool:
    value = data[key]
    if not isinstance(value, bool):
        raise InvalidRun(f"invalid {what}: {key}")
    return value


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_int(data: Mapping[str, object], key: str, what: str, *, minimum: int | None = None) -> int:
    value = data[key]
    if not _is_int(value):
        raise InvalidRun(f"invalid {what}: {key}")
    assert isinstance(value, int)
    if minimum is not None and value < minimum:
        raise InvalidRun(f"invalid {what}: {key}")
    return value


def _require_number(
    data: Mapping[str, object],
    key: str,
    what: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidRun(f"invalid {what}: {key}")
    number = float(value)
    if not math.isfinite(number):
        raise InvalidRun(f"invalid {what}: {key}")
    if minimum is not None and number < minimum:
        raise InvalidRun(f"invalid {what}: {key}")
    if maximum is not None and number > maximum:
        raise InvalidRun(f"invalid {what}: {key}")
    return number


def _require_sha(data: Mapping[str, object], key: str, what: str) -> str:
    value = data[key]
    if not isinstance(value, str) or not is_sha256(value):
        raise InvalidRun(f"invalid {what}: {key}")
    return value


def _validate_owner_signature(value: object, what: str) -> dict[str, object]:
    signature = _require_mapping(value, what)
    _exact_keys(signature, _SIGNATURE_KEYS, what)
    for key in _SIGNATURE_KEYS:
        _require_str(signature, key, what)
    return dict(signature)


def _validate_snapshot(value: object) -> dict[str, object]:
    snapshot = _require_mapping(value, "snapshot")
    _exact_keys(snapshot, _SNAPSHOT_KEYS, "snapshot")
    for key in _SNAPSHOT_SHA256_KEYS:
        _require_sha(snapshot, key, "snapshot")
    _require_str(snapshot, "embedder_model_version", "snapshot")
    _require_int(snapshot, "row_count", "snapshot", minimum=0)
    return dict(snapshot)


def _validate_rule_digest(value: object) -> dict[str, object]:
    digest = _require_mapping(value, "rule_digest")
    _exact_keys(digest, _RULE_DIGEST_KEYS, "rule_digest")
    if digest["normalization"] != normalize.NORMALIZATION_ID:
        raise InvalidRun("invalid rule_digest: normalization")
    if not _is_int(digest["ngram_n"]) or digest["ngram_n"] != normalize.NGRAM_N:
        raise InvalidRun("invalid rule_digest: ngram_n")
    if digest["unspaced"] is not True:
        raise InvalidRun("invalid rule_digest: unspaced")
    _require_number(digest, "neardup_jaccard", "rule_digest", minimum=0.0, maximum=1.0)
    _require_number(digest, "neardup_cosine", "rule_digest", minimum=-1.0, maximum=1.0)
    _require_number(digest, "neardup_margin", "rule_digest", minimum=0.0)
    _require_number(digest, "absence_nn_threshold", "rule_digest", minimum=0.0, maximum=1.0)
    _require_sha(digest, "absence_calibration_digest", "rule_digest")
    _require_sha(digest, "stop_entities", "rule_digest")
    _require_int(digest, "stop_df_min", "rule_digest", minimum=1)
    return dict(digest)


@dataclass(frozen=True)
class FamilyMember:
    chunk_id: str
    normalized_text_sha256: str


@dataclass(frozen=True)
class Presence:
    verified: bool
    checked_at: str


@dataclass(frozen=True)
class Probe:
    qid: str
    cue: str
    lang: str
    kind: str
    stratum: str
    source: Mapping[str, object]
    family: tuple[FamilyMember, ...]
    overlap: Mapping[str, object] | None
    presence: Presence
    absence: Mapping[str, object] | None
    competitor: Mapping[str, object] | None
    author: str
    date: str
    frozen_sha256: str


@dataclass(frozen=True)
class ProbeSet:
    schema: str
    phase: str
    entries: tuple[Probe, ...]
    rule_digest: Mapping[str, object]
    snapshot: Mapping[str, object]
    status: str
    signed: bool
    owner_signature: Mapping[str, object]
    frozen_at: str
    frozen_sha256_algorithm: str
    frozen_sha256: str


@dataclass(frozen=True)
class BucketReport:
    entry_count: int
    primary: int
    self_cue: int
    honest_empty: int
    unavailable: int
    buckets: Mapping[str, str]


def _validate_source(value: object, *, honest_empty: bool) -> dict[str, object]:
    source = _require_mapping(value, "source")
    _exact_keys(source, _SOURCE_KEYS, "source")
    _require_str(source, "origin", "source")
    for key in ("session_id", "document_id"):
        item = source[key]
        if item is None:
            if not honest_empty:
                raise InvalidRun(f"invalid source: {key}")
        elif not isinstance(item, str) or not item:
            raise InvalidRun(f"invalid source: {key}")
    for key in ("turn_start", "turn_end"):
        item = source[key]
        if item is None:
            if not honest_empty:
                raise InvalidRun(f"invalid source: {key}")
        elif not _is_int(item):
            raise InvalidRun(f"invalid source: {key}")
    return dict(source)


def _validate_family(value: object, *, honest_empty: bool) -> tuple[FamilyMember, ...]:
    if not isinstance(value, list):
        raise InvalidRun("malformed family")
    if honest_empty and value:
        raise InvalidRun("malformed family")
    if not honest_empty and not value:
        raise InvalidRun("malformed family")
    members: list[FamilyMember] = []
    for raw in value:
        member = _require_mapping(raw, "family")
        _exact_keys(member, _FAMILY_KEYS, "family")
        chunk_id = _require_str(member, "chunk_id", "family")
        digest = _require_sha(member, "normalized_text_sha256", "family")
        members.append(FamilyMember(chunk_id=chunk_id, normalized_text_sha256=digest))
    return tuple(members)


def _validate_overlap(value: object, *, honest_empty: bool) -> dict[str, object] | None:
    if honest_empty:
        if value is not None:
            raise InvalidRun("malformed overlap")
        return None
    overlap = _require_mapping(value, "overlap")
    _exact_keys(overlap, _OVERLAP_KEYS, "overlap")
    _require_bool(overlap, "cue_in_target", "overlap")
    _require_number(overlap, "char5_jaccard", "overlap", minimum=0.0, maximum=1.0)
    _require_number(overlap, "entity_overlap", "overlap", minimum=0.0, maximum=1.0)
    return dict(overlap)


def _validate_presence(value: object) -> Presence:
    presence = _require_mapping(value, "presence")
    _exact_keys(presence, _PRESENCE_KEYS, "presence")
    verified = _require_bool(presence, "verified", "presence")
    checked_at = _require_str(presence, "checked_at", "presence", allow_empty=True)
    return Presence(verified=verified, checked_at=checked_at)


def _validate_absence(value: object, *, honest_empty: bool) -> dict[str, object] | None:
    if not honest_empty:
        if value is not None:
            raise InvalidRun("malformed absence")
        return None
    absence = _require_mapping(value, "absence")
    _exact_keys(absence, _ABSENCE_KEYS, "absence")
    _require_int(absence, "lexical_hits", "absence", minimum=0)
    _require_int(absence, "entity_hits", "absence", minimum=0)
    _require_number(absence, "nn_max_cosine", "absence")
    _require_str(absence, "nn_chunk_id", "absence", allow_empty=True)
    _require_str(absence, "attested_by", "absence")
    _require_str(absence, "attested_at", "absence")
    return dict(absence)


def _validate_competitor(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    competitor = _require_mapping(value, "competitor")
    _exact_keys(competitor, _COMPETITOR_KEYS, "competitor")
    _require_str(competitor, "chunk_id", "competitor")
    _require_str(competitor, "reason", "competitor")
    return dict(competitor)


def _parse_entry(raw: object) -> tuple[Probe, Mapping[str, object]]:
    entry = _require_mapping(raw, "entry")
    keys = set(entry)
    if not _ENTRY_REQUIRED_KEYS <= keys or not keys <= (_ENTRY_REQUIRED_KEYS | {"competitor"}):
        raise InvalidRun("malformed entry")
    kind = _require_str(entry, "kind", "entry")
    if kind not in KINDS:
        raise InvalidRun(f"invalid kind: {kind}")
    stratum = _require_str(entry, "stratum", "entry")
    if stratum not in STRATA:
        raise InvalidRun(f"invalid stratum: {stratum}")
    honest_empty = kind == "honest_empty"
    qid = _require_str(entry, "qid", "entry")
    cue = _require_str(entry, "cue", "entry")
    lang = _require_str(entry, "lang", "entry")
    source = _validate_source(entry["source"], honest_empty=honest_empty)
    family = _validate_family(entry["family"], honest_empty=honest_empty)
    overlap = _validate_overlap(entry["overlap"], honest_empty=honest_empty)
    presence = _validate_presence(entry["presence"])
    absence = _validate_absence(entry["absence"], honest_empty=honest_empty)
    competitor = _validate_competitor(entry.get("competitor"))
    author = _require_str(entry, "author", "entry")
    date = _require_date(entry["date"], "entry")
    frozen_sha256 = entry["frozen_sha256"]
    if not isinstance(frozen_sha256, str) or not is_sha256(frozen_sha256):
        raise InvalidRun("invalid entry: frozen_sha256")
    probe = Probe(
        qid=qid,
        cue=cue,
        lang=lang,
        kind=kind,
        stratum=stratum,
        source=source,
        family=family,
        overlap=overlap,
        presence=presence,
        absence=absence,
        competitor=competitor,
        author=author,
        date=date,
        frozen_sha256=frozen_sha256,
    )
    return probe, entry


def _validate_document(document: Mapping[str, object], *, expected_phase: str) -> ProbeSet:
    _exact_keys(document, _TOP_KEYS, "probe set")
    if document["schema"] != PROBE_SET_SCHEMA:
        raise InvalidRun("malformed probe set: schema")
    status = _require_str(document, "status", "probe set")
    if not status.startswith("FROZEN"):
        raise InvalidRun("malformed probe set: status")
    if document["signed"] is not True:
        raise InvalidRun("malformed probe set: signed")
    owner_signature = _validate_owner_signature(document["owner_signature"], "owner_signature")
    frozen_at = _require_str(document, "frozen_at", "probe set")
    if document["frozen_sha256_algorithm"] != FROZEN_SHA256_ALGORITHM:
        raise InvalidRun("malformed probe set: frozen_sha256_algorithm")
    phase = document["phase"]
    if phase not in PHASES:
        raise InvalidRun("invalid probe set phase")
    if phase != expected_phase:
        raise InvalidRun("invalid probe set phase: expected phase mismatch")
    snapshot = _validate_snapshot(document["snapshot"])
    rule_digest = _validate_rule_digest(document["rule_digest"])
    raw_entries = document["entries"]
    if not isinstance(raw_entries, list) or not raw_entries:
        raise InvalidRun("malformed probe set: entries")
    probes: list[Probe] = []
    raw_pairs: list[tuple[Probe, Mapping[str, object]]] = []
    seen_qids: set[str] = set()
    for raw in raw_entries:
        probe, raw_entry = _parse_entry(raw)
        if probe.qid in seen_qids:
            raise InvalidRun(f"duplicate qid: {probe.qid}")
        seen_qids.add(probe.qid)
        probes.append(probe)
        raw_pairs.append((probe, raw_entry))
    collection_sha = document["frozen_sha256"]
    if not isinstance(collection_sha, str) or not is_sha256(collection_sha):
        raise InvalidRun("invalid probe set: frozen_sha256")
    if collection_sha != frozen_digest(document):
        raise InvalidRun("probe set digest mismatch")
    for probe, raw_entry in raw_pairs:
        if probe.frozen_sha256 != frozen_digest(raw_entry):
            raise InvalidRun("probe entry digest mismatch")
    return ProbeSet(
        schema=PROBE_SET_SCHEMA,
        phase=str(phase),
        entries=tuple(probes),
        rule_digest=rule_digest,
        snapshot=snapshot,
        status=status,
        signed=True,
        owner_signature=owner_signature,
        frozen_at=frozen_at,
        frozen_sha256_algorithm=FROZEN_SHA256_ALGORITHM,
        frozen_sha256=collection_sha,
    )


def _load_strict(path: Path, what: str) -> object:
    try:
        return load_strict_json(path)
    except OSError as exc:
        raise InvalidRun(f"{what} unreadable: {path}") from exc


def _validate_anchor(raw: object, *, expected_phase: str) -> dict[str, dict[str, object]]:
    anchor = _require_mapping(raw, "anchor")
    _exact_keys(anchor, _ANCHOR_KEYS, "anchor")
    if anchor["schema"] != ANCHOR_SCHEMA:
        raise InvalidRun("malformed anchor: schema")
    sets = anchor["sets"]
    if not isinstance(sets, list) or not sets:
        raise InvalidRun("malformed anchor: sets")
    by_phase: dict[str, dict[str, object]] = {}
    all_qids: set[str] = set()
    for raw_set in sets:
        entry = _require_mapping(raw_set, "anchor set")
        _exact_keys(entry, _ANCHOR_SET_KEYS, "anchor set")
        phase = entry["phase"]
        if phase not in PHASES:
            raise InvalidRun("invalid anchor set phase")
        if phase in by_phase:
            raise InvalidRun("duplicate anchor set phase")
        _require_sha(entry, "digest", "anchor set")
        _require_int(entry, "entry_count", "anchor set", minimum=1)
        if entry["signed"] is not True:
            raise InvalidRun("malformed anchor set: signed")
        _validate_owner_signature(entry["owner_signature"], "anchor owner_signature")
        _require_date(entry["date"], "anchor set")
        qids = entry["qids"]
        if not isinstance(qids, list) or not qids:
            raise InvalidRun("malformed anchor set: qids")
        seen: set[str] = set()
        for qid in qids:
            if not isinstance(qid, str) or not qid:
                raise InvalidRun("malformed anchor set: qids")
            if qid in seen:
                raise InvalidRun("duplicate anchor qid")
            if qid in all_qids:
                raise InvalidRun("anchor qid overlap")
            seen.add(qid)
        all_qids.update(seen)
        by_phase[str(phase)] = dict(entry)
    if expected_phase not in by_phase:
        raise InvalidRun(f"anchor phase missing: {expected_phase}")
    return by_phase


def load_probe_set(path: Path, *, expected_phase: str, anchor: Path) -> ProbeSet:
    raw = _load_strict(path, "probe set")
    document = _require_mapping(raw, "probe set")
    ps = _validate_document(document, expected_phase=expected_phase)
    anchor_raw = _load_strict(anchor, "anchor")
    anchor_sets = _validate_anchor(anchor_raw, expected_phase=expected_phase)
    entry = anchor_sets[expected_phase]
    if entry["digest"] != ps.frozen_sha256:
        raise InvalidRun("anchor digest mismatch")
    if entry["entry_count"] != len(ps.entries):
        raise InvalidRun("anchor entry_count mismatch")
    qids = entry["qids"]
    if not isinstance(qids, list):
        raise InvalidRun("malformed anchor set: qids")
    if set(qids) != {probe.qid for probe in ps.entries}:
        raise InvalidRun("anchor qid set mismatch")
    return ps


def validate_buckets(ps: ProbeSet, *, verified: Mapping[str, bool] | None = None) -> BucketReport:
    qids = {probe.qid for probe in ps.entries}
    if verified is not None:
        for qid in qids:
            if qid not in verified:
                raise InvalidRun(f"missing verified presence: {qid}")
            if not isinstance(verified[qid], bool):
                raise InvalidRun(f"invalid verified presence: {qid}")
    buckets: dict[str, str] = {}
    counts = {name: 0 for name in BUCKETS}
    for probe in ps.entries:
        verified_flag = verified[probe.qid] if verified is not None else probe.presence.verified
        if probe.kind == "honest_empty":
            bucket = "honest_empty"
        elif probe.stratum == "self_cue":
            bucket = "self_cue"
        elif not verified_flag:
            bucket = "unavailable"
        else:
            bucket = "primary"
        buckets[probe.qid] = bucket
        counts[bucket] += 1
    if sum(counts.values()) != len(ps.entries):
        raise InvalidRun("bucket counts do not sum to entry_count")
    return BucketReport(
        entry_count=len(ps.entries),
        primary=counts["primary"],
        self_cue=counts["self_cue"],
        honest_empty=counts["honest_empty"],
        unavailable=counts["unavailable"],
        buckets=buckets,
    )

"""Disjointness, custody and mechanical presence guards for recall probes."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date as date_type
from pathlib import Path

from mnemoseed_local.eval.realcorpus_recall import candidates, custody, normalize, probes
from mnemoseed_local.eval.realcorpus_recall.custody import AllowlistEntry
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, is_sha256, load_strict_json
from mnemoseed_local.eval.realcorpus_recall.probes import Probe, ProbeSet
from mnemoseed_local.storage.ports import Embedder

DEFAULT_STOP_ENTITIES_PATH = Path("docs/zh/eval/realcorpus-recall/stop-entities-v1.json")
_STOP_ENTITIES_SCHEMA = "mnemoseed.stop-entities/1"
_TARGET_MANIFEST_SCHEMA = "mnemoseed.frozen-targets/1"
_TARGET_MANIFEST_RELPATH = Path("docs/zh/eval/realcorpus-recall/frozen-targets-manifest.json")
_SIGNATURE_KEYS = frozenset({"kind", "verbatim", "date", "provenance"})
_STOP_TOP_KEYS = frozenset({"schema", "signed", "owner_signature", "date", "entries"})
_STOP_ENTRY_KEYS = frozenset({"entity", "rationale", "added_by", "date"})
_MANIFEST_TOP_KEYS = frozenset({"schema", "signed", "owner_signature", "date", "entries"})
_MANIFEST_ENTRY_KEYS = frozenset({"qid", "target_chunk_id", "content_sha256", "source", "signed_by", "date"})
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SNAPSHOT_FACT_FIELDS = (
    "corpus_manifest_sha256",
    "config_sha256",
    "embedder_model_version",
    "row_count",
    "vector_sha256",
    "score_sha256",
    "model_sha256",
    "semantic_root_sha256",
)
_POPULATIONS = ("cue_cue", "target_target", "cue_target")
_WINDOW = 24


@dataclass(frozen=True)
class GuardParams:
    neardup_jaccard: float
    neardup_cosine: float
    absence_nn_threshold: float
    custody_repo_root: Path
    neardup_margin: float = 0.01
    stop_df_min: int = 20
    max_probe_df: int = 2
    max_corpus_df: int = 3
    custody_allowlist: tuple[AllowlistEntry, ...] = ()
    stop_entities_path: Path | None = None

    def __post_init__(self) -> None:
        _check_float(self.neardup_jaccard, "neardup_jaccard", 0.0, 1.0)
        _check_float(self.neardup_cosine, "neardup_cosine", -1.0, 1.0)
        _check_float(self.absence_nn_threshold, "absence_nn_threshold", 0.0, 1.0)
        _check_float(self.neardup_margin, "neardup_margin", 0.0, None)
        _check_int(self.stop_df_min, "stop_df_min", 1)
        _check_int(self.max_probe_df, "max_probe_df", 0)
        _check_int(self.max_corpus_df, "max_corpus_df", 0)
        if not isinstance(self.custody_repo_root, Path):
            raise InvalidRun("invalid custody_repo_root")
        if not isinstance(self.custody_allowlist, tuple):
            raise InvalidRun("invalid custody_allowlist")
        for entry in self.custody_allowlist:
            if not isinstance(entry, AllowlistEntry):
                raise InvalidRun("invalid custody_allowlist entry")
        if self.stop_entities_path is not None and not isinstance(self.stop_entities_path, Path):
            raise InvalidRun("invalid stop_entities_path")

    @classmethod
    def from_probe_sets(
        cls,
        probe_sets: Sequence[ProbeSet],
        *,
        custody_repo_root: Path,
        custody_allowlist: tuple[AllowlistEntry, ...] = (),
        stop_entities_path: Path | None = None,
    ) -> GuardParams:
        sets = tuple(probe_sets)
        if not sets:
            raise InvalidRun("at least one probe set is required")
        first = dict(sets[0].rule_digest)
        for probe_set in sets[1:]:
            if dict(probe_set.rule_digest) != first:
                raise InvalidRun("probe sets disagree on rule_digest")
        return cls(
            neardup_jaccard=_rule_float(first, "neardup_jaccard", 0.0, 1.0),
            neardup_cosine=_rule_float(first, "neardup_cosine", -1.0, 1.0),
            absence_nn_threshold=_rule_float(first, "absence_nn_threshold", 0.0, 1.0),
            custody_repo_root=custody_repo_root,
            neardup_margin=_rule_float(first, "neardup_margin", 0.0, None),
            stop_df_min=_rule_int(first, "stop_df_min", 1),
            custody_allowlist=tuple(custody_allowlist),
            stop_entities_path=stop_entities_path,
        )


@dataclass(frozen=True)
class SnapshotChunk:
    chunk_id: str
    session_id: str | None
    turn_start: int
    turn_end: int
    document_id: str | None
    text: str


@dataclass(frozen=True)
class SnapshotFacts:
    chunks: Mapping[str, SnapshotChunk]
    row_count: int
    vector_sha256: str
    score_sha256: str
    corpus_manifest_sha256: str
    config_sha256: str
    model_sha256: str
    semantic_root_sha256: str
    embedder_model_version: str


@dataclass(frozen=True)
class GuardResult:
    guard: str
    passed: bool
    violations: tuple[str, ...] = ()
    numbers: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardReport:
    schema: str = "mnemoseed.guard-report/1"
    verdict: str = "pass"
    rules_sha256: str = ""
    probe_set_digests: Mapping[str, str] = field(default_factory=dict)
    computed_presence: Mapping[str, bool] = field(default_factory=dict)
    manifest_sha256: str | None = None
    results: tuple[GuardResult, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "verdict": self.verdict,
            "rules_sha256": self.rules_sha256,
            "probe_set_digests": dict(self.probe_set_digests),
            "computed_presence": dict(self.computed_presence),
            "manifest_sha256": self.manifest_sha256,
            "results": [
                {
                    "guard": result.guard,
                    "passed": result.passed,
                    "violations": list(result.violations),
                    "numbers": _jsonable(result.numbers),
                }
                for result in self.results
            ],
        }


@dataclass(frozen=True)
class AbsenceCheck:
    lexical_hits: int
    entity_hits: int
    nn_max_cosine: float | None
    nn_chunk_id: str | None
    threshold: float
    passes: bool


@dataclass(frozen=True)
class StopEntityRule:
    entity: str
    rationale: str
    added_by: str
    date: str


@dataclass(frozen=True)
class TargetManifestEntry:
    qid: str
    target_chunk_id: str
    content_sha256: str
    source: str
    signed_by: str
    date: str


@dataclass(frozen=True)
class TargetManifest:
    schema: str
    signed: bool
    owner_signature: Mapping[str, object]
    date: str
    entries: tuple[TargetManifestEntry, ...]
    sha256: str = ""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _check_float(value: object, name: str, minimum: float | None, maximum: float | None) -> float:
    if not _is_number(value):
        raise InvalidRun(f"invalid {name}")
    assert isinstance(value, int | float)
    number = float(value)
    if not math.isfinite(number):
        raise InvalidRun(f"invalid {name}")
    if minimum is not None and number < minimum:
        raise InvalidRun(f"invalid {name}")
    if maximum is not None and number > maximum:
        raise InvalidRun(f"invalid {name}")
    return number


def _check_int(value: object, name: str, minimum: int) -> int:
    if not _is_int(value):
        raise InvalidRun(f"invalid {name}")
    assert isinstance(value, int)
    if value < minimum:
        raise InvalidRun(f"invalid {name}")
    return value


def _rule_float(rule: Mapping[str, object], key: str, minimum: float | None, maximum: float | None) -> float:
    if key not in rule:
        raise InvalidRun(f"rule_digest missing {key}")
    return _check_float(rule[key], key, minimum, maximum)


def _rule_int(rule: Mapping[str, object], key: str, minimum: int) -> int:
    if key not in rule:
        raise InvalidRun(f"rule_digest missing {key}")
    return _check_int(rule[key], key, minimum)


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_jsonable(item) for item in value]
    return value


def _require_mapping(value: object, what: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise InvalidRun(f"malformed {what}")
    return value


def _require_nonempty_str(data: Mapping[str, object], key: str, what: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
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


def _validate_signature(value: object, what: str) -> dict[str, object]:
    signature = _require_mapping(value, what)
    if set(signature) != _SIGNATURE_KEYS:
        raise InvalidRun(f"malformed {what}")
    for key in _SIGNATURE_KEYS:
        _require_nonempty_str(signature, key, what)
    return dict(signature)


def _canonical_sha256(document: Mapping[str, object]) -> str:
    encoded = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_document(path: Path, what: str) -> Mapping[str, object]:
    try:
        raw = load_strict_json(Path(path))
    except OSError as exc:
        raise InvalidRun(f"{what} unreadable: {path}") from exc
    return _require_mapping(raw, what)


def load_stop_entities(path: Path, *, expected_sha256: str) -> tuple[StopEntityRule, ...]:
    if not is_sha256(expected_sha256):
        raise InvalidRun("invalid expected_sha256")
    document = _read_document(path, "stop entities")
    if set(document) != _STOP_TOP_KEYS:
        raise InvalidRun("malformed stop entities")
    if document["schema"] != _STOP_ENTITIES_SCHEMA:
        raise InvalidRun("malformed stop entities: schema")
    if document["signed"] is not True:
        raise InvalidRun("malformed stop entities: signed")
    _validate_signature(document["owner_signature"], "owner_signature")
    _require_date(document["date"], "stop entities")
    raw_entries = document["entries"]
    if not isinstance(raw_entries, list):
        raise InvalidRun("malformed stop entities: entries")
    rules: list[StopEntityRule] = []
    seen: set[str] = set()
    for raw in raw_entries:
        entry = _require_mapping(raw, "stop entity")
        if set(entry) != _STOP_ENTRY_KEYS:
            raise InvalidRun("malformed stop entity")
        entity = _require_nonempty_str(entry, "entity", "stop entity")
        rationale = _require_nonempty_str(entry, "rationale", "stop entity")
        added_by = _require_nonempty_str(entry, "added_by", "stop entity")
        entry_date = _require_date(entry["date"], "stop entity")
        if entity in seen:
            raise InvalidRun(f"duplicate stop entity: {entity}")
        seen.add(entity)
        rules.append(StopEntityRule(entity, rationale, added_by, entry_date))
    if _canonical_sha256(document) != expected_sha256:
        raise InvalidRun("stop entities digest mismatch")
    return tuple(rules)


def load_target_manifest(path: Path) -> TargetManifest:
    document = _read_document(path, "target manifest")
    if set(document) != _MANIFEST_TOP_KEYS:
        raise InvalidRun("malformed target manifest")
    if document["schema"] != _TARGET_MANIFEST_SCHEMA:
        raise InvalidRun("malformed target manifest: schema")
    if document["signed"] is not True:
        raise InvalidRun("malformed target manifest: signed")
    signature = _validate_signature(document["owner_signature"], "owner_signature")
    manifest_date = _require_date(document["date"], "target manifest")
    raw_entries = document["entries"]
    if not isinstance(raw_entries, list) or not raw_entries:
        raise InvalidRun("malformed target manifest: entries")
    entries: list[TargetManifestEntry] = []
    seen_qids: set[str] = set()
    for raw in raw_entries:
        entry = _require_mapping(raw, "target manifest entry")
        if set(entry) != _MANIFEST_ENTRY_KEYS:
            raise InvalidRun("malformed target manifest entry")
        qid = _require_nonempty_str(entry, "qid", "target manifest entry")
        target_chunk_id = _require_nonempty_str(entry, "target_chunk_id", "target manifest entry")
        content_sha = _require_nonempty_str(entry, "content_sha256", "target manifest entry")
        if not is_sha256(content_sha):
            raise InvalidRun("invalid target manifest: content_sha256")
        source = _require_nonempty_str(entry, "source", "target manifest entry")
        signed_by = _require_nonempty_str(entry, "signed_by", "target manifest entry")
        entry_date = _require_date(entry["date"], "target manifest entry")
        if qid in seen_qids:
            raise InvalidRun(f"duplicate target manifest qid: {qid}")
        seen_qids.add(qid)
        entries.append(TargetManifestEntry(qid, target_chunk_id, content_sha, source, signed_by, entry_date))
    return TargetManifest(
        schema=_TARGET_MANIFEST_SCHEMA,
        signed=True,
        owner_signature=signature,
        date=manifest_date,
        entries=tuple(entries),
        sha256=_canonical_sha256(document),
    )


def _text_key(text: str) -> str:
    return hashlib.sha256(normalize.normalize_text(text).encode("utf-8")).hexdigest()


def _as_vector(dense: object, label: str) -> list[float]:
    if isinstance(dense, str | bytes) or not isinstance(dense, Sequence):
        raise InvalidRun(f"invalid embedding output: {label}")
    vector: list[float] = []
    for item in dense:
        if not _is_number(item):
            raise InvalidRun(f"invalid embedding value: {label}")
        number = float(item)
        if not math.isfinite(number):
            raise InvalidRun(f"invalid embedding value: {label}")
        vector.append(number)
    if not vector:
        raise InvalidRun("empty embedding output")
    return vector


def _load_cache(path: Path) -> dict[str, list[float]]:
    if not path.exists():
        return {}
    try:
        raw = load_strict_json(path)
    except OSError as exc:
        raise InvalidRun(f"embed cache unreadable: {path}") from exc
    if not isinstance(raw, dict):
        raise InvalidRun("malformed embed cache")
    cache: dict[str, list[float]] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not is_sha256(key):
            raise InvalidRun("malformed embed cache key")
        if not isinstance(value, list):
            raise InvalidRun("malformed embed cache value")
        vector: list[float] = []
        for item in value:
            if not _is_number(item):
                raise InvalidRun("malformed embed cache value")
            number = float(item)
            if not math.isfinite(number):
                raise InvalidRun("malformed embed cache value")
            vector.append(number)
        cache[key] = vector
    return cache


def embed_cached(
    texts: Iterable[str], embedder: Embedder | None, cache_path: Path | None = None
) -> dict[str, list[float]]:
    if embedder is None:
        raise InvalidRun("embedder is required")
    requested: dict[str, str] = {}
    for text in texts:
        normalized = normalize.normalize_text(text)
        key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        requested.setdefault(key, normalized)
    cache = _load_cache(Path(cache_path)) if cache_path is not None else {}
    changed = False
    for key, normalized in requested.items():
        if key in cache:
            continue
        result = embedder.embed(normalized)
        cache[key] = _as_vector(result.dense, normalized)
        changed = True
    if cache_path is not None and (changed or not Path(cache_path).exists()):
        path = Path(cache_path)
        payload = json.dumps(
            cache, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        try:
            path.write_text(payload + "\n", encoding="utf-8")
        except OSError as exc:
            raise InvalidRun(f"embed cache unwritable: {path}") from exc
    return {key: cache[key] for key in requested}


def _vector_key(text: str) -> str:
    return hashlib.sha256(normalize.normalize_text(text).encode("utf-8")).hexdigest()


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        raise InvalidRun("embedding dimension mismatch")
    if not left:
        raise InvalidRun("empty embedding")
    dot = math.fsum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(math.fsum(a * a for a in left))
    right_norm = math.sqrt(math.fsum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


def _chunk_texts(snapshot: SnapshotFacts) -> list[tuple[str, str]]:
    return [(chunk_id, snapshot.chunks[chunk_id].text) for chunk_id in sorted(snapshot.chunks)]


def absence_scan(
    cue: str,
    snapshot: SnapshotFacts,
    embedder: Embedder | None,
    threshold: float,
) -> AbsenceCheck:
    if embedder is None:
        raise InvalidRun("embedder is required")
    limit = _check_float(threshold, "absence threshold", 0.0, 1.0)
    cue_ngrams = normalize.char_ngrams(cue)
    entities = candidates.entity_set(cue)
    chunk_items = _chunk_texts(snapshot)
    normalized_chunks = [
        (chunk_id, normalize.normalize_text(text), normalize.normalize_text(text).replace(" ", ""))
        for chunk_id, text in chunk_items
    ]
    lexical_hits = sum(
        1 for ngram in cue_ngrams if any(ngram in unspaced for _, _, unspaced in normalized_chunks)
    )
    entity_hits = sum(
        1
        for entity in entities
        if any(
            normalize.normalize_text(entity) in normalized_text for _, normalized_text, _ in normalized_chunks
        )
    )
    texts = [cue, *(text for _, text in chunk_items)]
    vectors = embed_cached(texts, embedder, None)
    cue_vector = vectors[_vector_key(cue)]
    nn_max_cosine: float | None = None
    nn_chunk_id: str | None = None
    for chunk_id, text in chunk_items:
        cosine = _cosine(cue_vector, vectors[_vector_key(text)])
        if nn_max_cosine is None or cosine > nn_max_cosine:
            nn_max_cosine = cosine
            nn_chunk_id = chunk_id
    passes = lexical_hits == 0 and entity_hits == 0 and (nn_max_cosine is None or nn_max_cosine <= limit)
    return AbsenceCheck(
        lexical_hits=lexical_hits,
        entity_hits=entity_hits,
        nn_max_cosine=nn_max_cosine,
        nn_chunk_id=nn_chunk_id,
        threshold=limit,
        passes=passes,
    )


def _near_copy_reasons(
    target_text: str,
    other_text: str,
    target_vector: Sequence[float],
    other_vector: Sequence[float],
    params: GuardParams,
) -> tuple[list[str], float]:
    target_flat = normalize.normalize_text(target_text).replace(" ", "")
    other_flat = normalize.normalize_text(other_text).replace(" ", "")
    reasons: list[str] = []
    if len(target_flat) >= _WINDOW and len(other_flat) >= _WINDOW:
        target_windows = {
            target_flat[index : index + _WINDOW] for index in range(len(target_flat) - _WINDOW + 1)
        }
        other_windows = {
            other_flat[index : index + _WINDOW] for index in range(len(other_flat) - _WINDOW + 1)
        }
        if target_windows & other_windows:
            reasons.append("window24")
    jaccard = normalize.jaccard(normalize.char_ngrams(target_text), normalize.char_ngrams(other_text))
    if jaccard >= params.neardup_jaccard:
        reasons.append("jaccard")
    cosine = _cosine(target_vector, other_vector)
    if cosine >= params.neardup_cosine + params.neardup_margin:
        reasons.append("cosine")
    return reasons, cosine


def target_manifest_check(
    manifest: TargetManifest,
    snapshot: SnapshotFacts,
    *,
    embedder: Embedder | None,
    params: GuardParams,
) -> GuardResult:
    if embedder is None:
        raise InvalidRun("embedder is required")
    if not isinstance(manifest, TargetManifest):
        raise InvalidRun("invalid target manifest")
    text_by_chunk: dict[str, str] = {}
    for entry in manifest.entries:
        chunk = snapshot.chunks.get(entry.target_chunk_id)
        if chunk is None:
            raise InvalidRun(f"target chunk missing from snapshot: {entry.target_chunk_id}")
        digest = hashlib.sha256(chunk.text.encode("utf-8")).hexdigest()
        if digest != entry.content_sha256:
            raise InvalidRun(f"target manifest hash mismatch: {entry.target_chunk_id}")
        text_by_chunk[entry.target_chunk_id] = chunk.text
    chunk_items = _chunk_texts(snapshot)
    texts = set(text_by_chunk.values()) | {text for _, text in chunk_items}
    vectors = embed_cached(sorted(texts), embedder, None)
    violations: list[str] = []
    cosines: dict[str, float] = {}
    for entry in manifest.entries:
        target_text = text_by_chunk[entry.target_chunk_id]
        target_vector = vectors[_vector_key(target_text)]
        for chunk_id, other_text in chunk_items:
            if chunk_id == entry.target_chunk_id:
                continue
            reasons, cosine = _near_copy_reasons(
                target_text,
                other_text,
                target_vector,
                vectors[_vector_key(other_text)],
                params,
            )
            cosines[f"{entry.target_chunk_id}|{chunk_id}"] = cosine
            if reasons:
                violations.append(f"near_copy:{entry.target_chunk_id}:{chunk_id}:{'+'.join(reasons)}")
    ordered = tuple(sorted(set(violations)))
    return GuardResult(
        guard="G7",
        passed=not ordered,
        violations=ordered,
        numbers={"cosines": cosines},
    )


def _pair_sets(probe_sets: Sequence[ProbeSet]) -> list[tuple[ProbeSet, ProbeSet]]:
    return [
        (probe_sets[index], probe_sets[other])
        for index in range(len(probe_sets))
        for other in range(index + 1, len(probe_sets))
    ]


def _check_g1(probe_sets: Sequence[ProbeSet]) -> GuardResult:
    violations: set[str] = set()
    for left, right in _pair_sets(probe_sets):
        left_digests = {normalize.text_sha256(entry.cue) for entry in left.entries}
        right_digests = {normalize.text_sha256(entry.cue) for entry in right.entries}
        for digest in sorted(left_digests & right_digests):
            violations.add(f"cue_digest:{digest}")
    ordered = tuple(sorted(violations))
    return GuardResult("G1", not ordered, ordered)


def _check_g2(probe_sets: Sequence[ProbeSet]) -> GuardResult:
    violations: set[str] = set()
    for left, right in _pair_sets(probe_sets):
        left_hashes = {member.normalized_text_sha256 for entry in left.entries for member in entry.family}
        right_hashes = {member.normalized_text_sha256 for entry in right.entries for member in entry.family}
        for digest in sorted(left_hashes & right_hashes):
            violations.add(f"text_hash:{digest}")
    ordered = tuple(sorted(violations))
    return GuardResult("G2", not ordered, ordered)


def _target_members(probe_set: ProbeSet, snapshot: SnapshotFacts) -> dict[str, str]:
    members: dict[str, str] = {}
    for entry in probe_set.entries:
        for member in entry.family:
            chunk = snapshot.chunks.get(member.chunk_id)
            if chunk is not None:
                members[member.chunk_id] = chunk.text
    return members


def _check_g3(
    probe_sets: Sequence[ProbeSet],
    snapshot: SnapshotFacts,
    params: GuardParams,
    embedder: Embedder | None,
) -> GuardResult:
    if embedder is None:
        raise InvalidRun("embedder is required")
    texts: set[str] = set()
    for probe_set in probe_sets:
        for entry in probe_set.entries:
            texts.add(entry.cue)
        texts.update(_target_members(probe_set, snapshot).values())
    vectors = embed_cached(sorted(texts), embedder, None)
    violations: list[str] = []
    cosines: dict[str, float] = {}
    borderline: list[str] = []
    seen_populations: set[str] = set()
    threshold = params.neardup_cosine + params.neardup_margin

    def compare(label: str, tag_a: str, tag_b: str, text_a: str, text_b: str) -> None:
        left_vector = vectors[_vector_key(text_a)]
        right_vector = vectors[_vector_key(text_b)]
        jaccard = normalize.jaccard(normalize.char_ngrams(text_a), normalize.char_ngrams(text_b))
        cosine = _cosine(left_vector, right_vector)
        key = f"{label}:{tag_a}|{tag_b}"
        cosines[key] = cosine
        is_edge = jaccard >= params.neardup_jaccard or cosine >= threshold
        if is_edge:
            seen_populations.add(label)
            violations.append(f"near_duplicate:{label}:{tag_a}:{tag_b}")
        elif params.neardup_cosine <= cosine < threshold:
            borderline.append(key)

    for left, right in _pair_sets(probe_sets):
        left_cues = [(entry.qid, entry.cue) for entry in left.entries]
        right_cues = [(entry.qid, entry.cue) for entry in right.entries]
        left_targets = _target_members(left, snapshot)
        right_targets = _target_members(right, snapshot)

        for left_qid, left_cue in left_cues:
            for right_qid, right_cue in right_cues:
                compare("cue_cue", f"cue:{left_qid}", f"cue:{right_qid}", left_cue, right_cue)
        for left_cid, left_text in sorted(left_targets.items()):
            for right_cid, right_text in sorted(right_targets.items()):
                compare(
                    "target_target",
                    f"target:{left_cid}",
                    f"target:{right_cid}",
                    left_text,
                    right_text,
                )
        for left_qid, left_cue in left_cues:
            for right_cid, right_text in sorted(right_targets.items()):
                compare(
                    "cue_target",
                    f"cue:{left_qid}",
                    f"target:{right_cid}",
                    left_cue,
                    right_text,
                )
        for right_qid, right_cue in right_cues:
            for left_cid, left_text in sorted(left_targets.items()):
                compare(
                    "cue_target",
                    f"cue:{right_qid}",
                    f"target:{left_cid}",
                    right_cue,
                    left_text,
                )

    populations = [label for label in _POPULATIONS if label in seen_populations]
    numbers: dict[str, object] = {"populations": populations, "cosines": cosines}
    if borderline:
        numbers["borderline"] = sorted(set(borderline))
    ordered = tuple(sorted(set(violations)))
    return GuardResult("G3", not ordered, ordered, numbers)


def _source_strings(entries: Sequence[Probe], key: str) -> set[str]:
    values: set[str] = set()
    for entry in entries:
        value = entry.source.get(key)
        if isinstance(value, str):
            values.add(value)
    return values


def _source_turns(entries: Sequence[Probe]) -> list[tuple[str, int]]:
    turns: list[tuple[str, int]] = []
    for entry in entries:
        session = entry.source.get("session_id")
        turn = entry.source.get("turn_start")
        if isinstance(session, str) and isinstance(turn, int) and not isinstance(turn, bool):
            turns.append((session, turn))
    return turns


def _check_g4(probe_sets: Sequence[ProbeSet]) -> GuardResult:
    violations: set[str] = set()
    for left, right in _pair_sets(probe_sets):
        for session in sorted(
            _source_strings(left.entries, "session_id") & _source_strings(right.entries, "session_id")
        ):
            violations.add(f"session:{session}")
        for document in sorted(
            _source_strings(left.entries, "document_id") & _source_strings(right.entries, "document_id")
        ):
            violations.add(f"document:{document}")
        for left_session, left_turn in _source_turns(left.entries):
            for right_session, right_turn in _source_turns(right.entries):
                if left_session == right_session and abs(left_turn - right_turn) <= 1:
                    violations.add(f"turn_neighbour:{left_session}:{left_turn}:{right_turn}")
    ordered = tuple(sorted(violations))
    return GuardResult("G4", not ordered, ordered)


def _all_target_texts(probe_sets: Sequence[ProbeSet], snapshot: SnapshotFacts) -> list[str]:
    texts: list[str] = []
    for probe_set in probe_sets:
        for entry in probe_set.entries:
            for member in entry.family:
                chunk = snapshot.chunks.get(member.chunk_id)
                if chunk is not None:
                    texts.append(chunk.text)
    return texts


def _check_g5(
    probe_sets: Sequence[ProbeSet],
    snapshot: SnapshotFacts,
    params: GuardParams,
) -> GuardResult:
    first_rule = probe_sets[0].rule_digest
    expected_digest = first_rule.get("stop_entities")
    if not isinstance(expected_digest, str) or not is_sha256(expected_digest):
        raise InvalidRun("invalid rule_digest: stop_entities")
    target_texts = _all_target_texts(probe_sets, snapshot)
    normalized_targets = [normalize.normalize_text(text) for text in target_texts]
    stopped: set[str] = set()
    if params.stop_entities_path is not None:
        rules = load_stop_entities(params.stop_entities_path, expected_sha256=expected_digest)
        for rule in rules:
            normalized_entity = normalize.normalize_text(rule.entity)
            if not normalized_entity:
                raise InvalidRun(f"stop entity normalizes to empty: {rule.entity}")
            if any(normalized_entity in target for target in normalized_targets):
                raise InvalidRun(f"stop entity occurs in target text: {rule.entity}")
            df = sum(
                1
                for chunk in snapshot.chunks.values()
                if normalized_entity in normalize.normalize_text(chunk.text)
            )
            if df < params.stop_df_min:
                raise InvalidRun(f"stop entity df below stop_df_min: {rule.entity}")
            stopped.add(rule.entity)

    violations: set[str] = set()
    for left, right in _pair_sets(probe_sets):
        left_cues: set[str] = set()
        for entry in left.entries:
            left_cues.update(candidates.entity_set(entry.cue))
        right_cues: set[str] = set()
        for entry in right.entries:
            right_cues.update(candidates.entity_set(entry.cue))
        left_target_entities: set[str] = set()
        for text in _all_target_texts([left], snapshot):
            left_target_entities.update(candidates.entity_set(text))
        right_target_entities: set[str] = set()
        for text in _all_target_texts([right], snapshot):
            right_target_entities.update(candidates.entity_set(text))
        shared = (
            (left_cues & right_cues)
            | (left_cues & right_target_entities)
            | (right_cues & left_target_entities)
        )
        for entity in sorted(shared - stopped):
            violations.add(f"shared_entity:{entity}")
    ordered = tuple(sorted(violations))
    return GuardResult(
        "G5",
        not ordered,
        ordered,
        {"stopped_entities": sorted(stopped)},
    )


def _check_g6(probe_sets: Sequence[ProbeSet], snapshot: SnapshotFacts) -> GuardResult:
    violations: set[str] = set()
    for left, right in _pair_sets(probe_sets):
        for source_set, target_set in ((left, right), (right, left)):
            for entry in source_set.entries:
                normalized_cue = normalize.normalize_text(entry.cue)
                if len(normalized_cue) < 12:
                    continue
                for target_entry in target_set.entries:
                    for member in target_entry.family:
                        chunk = snapshot.chunks.get(member.chunk_id)
                        if chunk is None:
                            if target_entry.presence.verified:
                                violations.add(f"missing_target:{entry.qid}:{member.chunk_id}")
                            continue
                        if normalized_cue in normalize.normalize_text(chunk.text):
                            violations.add(f"cue_in_target:{entry.qid}:{member.chunk_id}")
    ordered = tuple(sorted(violations))
    return GuardResult("G6", not ordered, ordered)


def _computed_presence(entry: Probe, snapshot: SnapshotFacts) -> bool:
    if entry.kind == "honest_empty":
        return False
    for member in entry.family:
        chunk = snapshot.chunks.get(member.chunk_id)
        if chunk is not None and normalize.text_sha256(chunk.text) == member.normalized_text_sha256:
            return True
    return False


def _snapshot_block_matches(probe_set: ProbeSet, snapshot: SnapshotFacts) -> bool:
    expected = {name: getattr(snapshot, name) for name in _SNAPSHOT_FACT_FIELDS}
    return dict(probe_set.snapshot) == expected


def _check_g8(
    probe_sets: Sequence[ProbeSet],
    snapshot: SnapshotFacts,
    params: GuardParams,
    embedder: Embedder | None,
) -> tuple[GuardResult, dict[str, bool]]:
    violations: set[str] = set()
    computed_presence: dict[str, bool] = {}
    for probe_set in probe_sets:
        if not _snapshot_block_matches(probe_set, snapshot):
            violations.add(f"snapshot_mismatch:{probe_set.phase}")
        for entry in probe_set.entries:
            if entry.qid in computed_presence:
                raise InvalidRun(f"duplicate qid: {entry.qid}")
            computed = _computed_presence(entry, snapshot)
            computed_presence[entry.qid] = computed
            if entry.presence.verified != computed:
                violations.add(f"presence_disagreement:{entry.qid}")
            if entry.kind != "honest_empty":
                continue
            absence = entry.absence
            if not isinstance(absence, Mapping):
                raise InvalidRun(f"missing absence attestation: {entry.qid}")
            attested_by = absence.get("attested_by")
            attested_at = absence.get("attested_at")
            if (
                not isinstance(attested_by, str)
                or not attested_by
                or not isinstance(attested_at, str)
                or not attested_at
            ):
                raise InvalidRun(f"missing absence attestation: {entry.qid}")
            check = absence_scan(entry.cue, snapshot, embedder, params.absence_nn_threshold)
            if check.lexical_hits != 0:
                violations.add(f"absence_lexical:{entry.qid}")
            if check.entity_hits != 0:
                violations.add(f"absence_entity:{entry.qid}")
            if absence.get("lexical_hits") != check.lexical_hits:
                violations.add(f"absence_lexical_attestation:{entry.qid}")
            if absence.get("entity_hits") != check.entity_hits:
                violations.add(f"absence_entity_attestation:{entry.qid}")
            if check.nn_max_cosine is not None and check.nn_max_cosine > check.threshold:
                violations.add(f"absence_nn:{entry.qid}")
            if not check.passes:
                violations.add(f"absence_failed:{entry.qid}")
    ordered = tuple(sorted(violations))
    return GuardResult("G8", not ordered, ordered), computed_presence


def _check_g9(
    probe_sets: Sequence[ProbeSet],
    snapshot: SnapshotFacts,
    params: GuardParams,
) -> GuardResult:
    needed: set[str] = set()
    for probe_set in probe_sets:
        for entry in probe_set.entries:
            needed.update(normalize.char_ngrams(entry.cue))
    snapshot_df = {ngram: 0 for ngram in needed}
    for chunk in snapshot.chunks.values():
        unspaced = normalize.normalize_text(chunk.text).replace(" ", "")
        for ngram in needed:
            if ngram in unspaced:
                snapshot_df[ngram] += 1
    report = custody.custody_scan(
        custody.default_scan_roots(params.custody_repo_root),
        probe_sets,
        allowlist=params.custody_allowlist,
        snapshot_df=snapshot_df,
        base=params.custody_repo_root,
        max_probe_df=params.max_probe_df,
        max_corpus_df=params.max_corpus_df,
    )
    violations = tuple(f"{hit.path}:{hit.line}:{hit.kind}:{hit.needle_sha256}" for hit in report.hits)
    hit_rows = [
        {
            "path": hit.path,
            "line": hit.line,
            "kind": hit.kind,
            "needle_sha256": hit.needle_sha256,
        }
        for hit in report.hits
    ]
    return GuardResult(
        "G9",
        report.verdict == "pass",
        violations,
        {
            "files_scanned": report.files_scanned,
            "scanned_roots": report.scanned_roots,
            "hits": hit_rows,
        },
    )


def run_guards(
    probe_sets: Sequence[ProbeSet],
    *,
    snapshot: SnapshotFacts,
    params: GuardParams,
    embedder: Embedder | None,
) -> GuardReport:
    sets = tuple(probe_sets)
    if not sets:
        raise InvalidRun("at least one probe set is required")
    phases = [probe_set.phase for probe_set in sets]
    if len(set(phases)) != len(phases):
        raise InvalidRun("duplicate probe set phase")
    if any(phase not in probes.PHASES for phase in phases):
        raise InvalidRun("invalid probe set phase")
    digests = [probe_set.frozen_sha256 for probe_set in sets]
    if len(set(digests)) != len(digests):
        raise InvalidRun("duplicate probe set digest")
    first_rule = dict(sets[0].rule_digest)
    if any(dict(probe_set.rule_digest) != first_rule for probe_set in sets[1:]):
        raise InvalidRun("probe sets disagree on rule_digest")

    manifest = load_target_manifest(Path(params.custody_repo_root) / _TARGET_MANIFEST_RELPATH)
    g1 = _check_g1(sets)
    g2 = _check_g2(sets)
    g3 = _check_g3(sets, snapshot, params, embedder)
    g4 = _check_g4(sets)
    g5 = _check_g5(sets, snapshot, params)
    g6 = _check_g6(sets, snapshot)
    g7 = target_manifest_check(manifest, snapshot, embedder=embedder, params=params)
    g8, computed_presence = _check_g8(sets, snapshot, params, embedder)
    g9 = _check_g9(sets, snapshot, params)
    results = (g1, g2, g3, g4, g5, g6, g7, g8, g9)
    verdict = "pass" if all(result.passed for result in results) else "fail"
    return GuardReport(
        schema="mnemoseed.guard-report/1",
        verdict=verdict,
        rules_sha256=probes.rules_sha256(sets[0]),
        probe_set_digests={probe_set.phase: probe_set.frozen_sha256 for probe_set in sets},
        computed_presence=computed_presence,
        manifest_sha256=manifest.sha256,
        results=results,
    )

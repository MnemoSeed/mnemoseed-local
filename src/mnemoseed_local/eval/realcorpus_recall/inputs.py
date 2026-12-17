"""Input loading and integrity checks for real-corpus recall runs."""

from __future__ import annotations

import hashlib
import json
import math
import warnings
from dataclasses import fields
from pathlib import Path

from mnemoseed_local.eval.realcorpus_recall.contract import Thresholds
from mnemoseed_local.eval.realcorpus_recall.manifest import (
    InvalidRun,
    is_sha256,
    load_strict_json,
)
from mnemoseed_local.eval.realcorpus_recall.metrics import QuerySpec

_QUERY_KINDS = frozenset({"positive", "miss_seed", "honest_empty"})
_QUERY_FIELDS = frozenset(field.name for field in fields(QuerySpec))
_THRESHOLD_FIELDS = frozenset(field.name for field in fields(Thresholds))
_FROZEN_QUERY_SET_SHA256 = "a43e94cb3460aa41fc0084297b8e683d08b4a3895176c410d001e67597028172"
_ENTRY_KEYS = ("queries", "entries")


def _warn_ad_hoc() -> None:
    warnings.warn("ad-hoc unsigned query input accepted without signature", UserWarning, stacklevel=2)


def _frozen_digest(document: dict[str, object]) -> str:
    payload = {key: value for key, value in document.items() if key != "frozen_sha256"}
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _optional_string(document: dict[str, object], key: str) -> str | None:
    if key not in document:
        return None
    value = document[key]
    if not isinstance(value, str):
        raise InvalidRun(f"invalid query document field: {key}")
    return value


def _require_string(data: dict[str, object], key: str) -> str:
    value = data[key]
    if not isinstance(value, str):
        raise InvalidRun(f"invalid query field: {key}")
    return value


def _require_bool(data: dict[str, object], key: str) -> bool:
    value = data[key]
    if not isinstance(value, bool):
        raise InvalidRun(f"invalid query field: {key}")
    return value


def _string_list(data: dict[str, object], key: str) -> list[str]:
    value = data[key]
    if not isinstance(value, list):
        raise InvalidRun(f"invalid query field: {key}")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise InvalidRun(f"invalid query field: {key}")
        result.append(item)
    return result


def _parse_query(raw: object, *, draft: bool) -> QuerySpec:
    if not isinstance(raw, dict):
        raise InvalidRun("query entry must be an object")
    data: dict[str, object] = raw
    if set(data) != _QUERY_FIELDS:
        raise InvalidRun("malformed query entry")
    qid = _require_string(data, "qid")
    text = _require_string(data, "text")
    kind = _require_string(data, "kind")
    if not qid or not text:
        raise InvalidRun("query qid and text must be nonempty")
    if kind not in _QUERY_KINDS:
        raise InvalidRun(f"invalid query kind: {kind}")
    target_sha = _require_string(data, "target_content_sha256")
    frozen_sha = _require_string(data, "frozen_sha256")
    if target_sha and not is_sha256(target_sha):
        raise InvalidRun("invalid target_content_sha256")
    if not target_sha and not draft and kind != "honest_empty":
        raise InvalidRun("invalid target_content_sha256")
    if not draft or frozen_sha:
        if not is_sha256(frozen_sha) or frozen_sha != _frozen_digest(data):
            raise InvalidRun("query entry digest mismatch")
    return QuerySpec(
        qid=qid,
        text=text,
        lang=_require_string(data, "lang"),
        kind=kind,
        target_chunk_ids=_string_list(data, "target_chunk_ids"),
        target_content_sha256=target_sha,
        ingestion_verified=_require_bool(data, "ingestion_verified"),
        rationale=_require_string(data, "rationale"),
        author=_require_string(data, "author"),
        date=_require_string(data, "date"),
        holdout=_require_bool(data, "holdout"),
        seen=_require_bool(data, "seen"),
        frozen_sha256=frozen_sha,
    )


def _parse_queries(entries: list[object], *, draft: bool) -> list[QuerySpec]:
    if not entries:
        raise InvalidRun("query set is empty")
    queries = [_parse_query(entry, draft=draft) for entry in entries]
    seen: set[str] = set()
    for query in queries:
        if query.qid in seen:
            raise InvalidRun(f"duplicate qid: {query.qid}")
        seen.add(query.qid)
    return queries


def _collection_entries(document: dict[str, object]) -> list[object]:
    keys = [key for key in _ENTRY_KEYS if key in document]
    if len(keys) != 1:
        raise InvalidRun("query collection must have one entries field")
    value = document[keys[0]]
    if not isinstance(value, list):
        raise InvalidRun("query collection entries must be a list")
    entries: list[object] = value
    return entries


def _load_query_document(document: dict[str, object], *, ad_hoc: bool) -> list[QuerySpec]:
    signed: bool | None = None
    if "signed" in document:
        signed_value = document["signed"]
        if not isinstance(signed_value, bool):
            raise InvalidRun("signed must be a boolean")
        signed = signed_value
    status = _optional_string(document, "status")
    collection_hash = _optional_string(document, "frozen_sha256")
    owner_signature = document.get("owner_signature")
    is_frozen = (
        signed is True or (status is not None and status.startswith("FROZEN")) or bool(collection_hash)
    )
    if is_frozen:
        if signed is not True:
            raise InvalidRun("signed query set required")
        if status is None or not status.startswith("FROZEN"):
            raise InvalidRun("frozen query set requires FROZEN status")
        if (
            not isinstance(owner_signature, dict)
            or not isinstance(owner_signature.get("verbatim"), str)
            or not owner_signature["verbatim"].strip()
            or not isinstance(owner_signature.get("date"), str)
            or not owner_signature["date"].strip()
        ):
            raise InvalidRun("owner_signature is invalid")
        if not collection_hash or collection_hash != _frozen_digest(document):
            raise InvalidRun("query collection digest mismatch")
        if collection_hash != _FROZEN_QUERY_SET_SHA256:
            raise InvalidRun("query collection is not the frozen v1 set")
        return _parse_queries(_collection_entries(document), draft=False)
    if not ad_hoc:
        raise InvalidRun("signed query set required")
    queries = _parse_queries(_collection_entries(document), draft=True)
    _warn_ad_hoc()
    return queries


def load_queries(path: Path, *, ad_hoc: bool = False) -> list[QuerySpec]:
    raw = load_strict_json(path)
    if isinstance(raw, list):
        if not ad_hoc:
            raise InvalidRun("ad-hoc mode is required for a query list")
        entries: list[object] = raw
        queries = _parse_queries(entries, draft=True)
        _warn_ad_hoc()
        return queries
    if not isinstance(raw, dict):
        raise InvalidRun("query input must be an object or list")
    document: dict[str, object] = raw
    return _load_query_document(document, ad_hoc=ad_hoc)


def _rate_field(data: dict[str, object], key: str, default: float) -> float:
    if key not in data:
        return default
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidRun(f"invalid threshold: {key}")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise InvalidRun(f"invalid threshold: {key}")
    return number


def _positive_float_field(data: dict[str, object], key: str, default: float) -> float:
    if key not in data:
        return default
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidRun(f"invalid threshold: {key}")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise InvalidRun(f"invalid threshold: {key}")
    return number


def _positive_int_field(data: dict[str, object], key: str, default: int) -> int:
    if key not in data:
        return default
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidRun(f"invalid threshold: {key}")
    return value


def load_thresholds(path: Path | None) -> Thresholds:
    if path is None:
        return Thresholds()
    raw = load_strict_json(path)
    if not isinstance(raw, dict):
        raise InvalidRun("thresholds must be a JSON object")
    document: dict[str, object] = raw
    unknown = set(document) - _THRESHOLD_FIELDS
    if unknown:
        raise InvalidRun(f"unknown threshold fields: {sorted(unknown)}")
    defaults = Thresholds()
    return Thresholds(
        b2_recall_at_8=_rate_field(document, "b2_recall_at_8", defaults.b2_recall_at_8),
        b4_noise_max=_rate_field(document, "b4_noise_max", defaults.b4_noise_max),
        dispersion_bound=_rate_field(document, "dispersion_bound", defaults.dispersion_bound),
        n_runs=_positive_int_field(document, "n_runs", defaults.n_runs),
        p95_ratio_max=_positive_float_field(document, "p95_ratio_max", defaults.p95_ratio_max),
        budget_tokens=_positive_int_field(document, "budget_tokens", defaults.budget_tokens),
    )

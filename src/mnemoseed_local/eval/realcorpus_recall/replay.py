"""Product-bound recall replay over the real MemoryService output."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from mnemoseed_local.credential import DaemonCredentialError, read_credential_at
from mnemoseed_local.rest_client import credential_headers
from mnemoseed_local.retrieve.assemble import AssembleConfig

PayloadSource = Callable[..., dict[str, Any]]


def _require_token_count(entry: Mapping[str, Any], field: str) -> int:
    value = entry.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"entry {field} must be a non-negative integer")
    return value


def parse_truncation_wire(entry: Mapping[str, Any]) -> tuple[bool, int, int]:
    """Read and validate one delivered entry's truncation fields and invariants."""
    truncated = entry.get("truncated")
    if not isinstance(truncated, bool):
        raise ValueError("entry truncated must be a boolean")
    original_tokens = _require_token_count(entry, "original_tokens")
    delivered_tokens = _require_token_count(entry, "delivered_tokens")
    tokens = _require_token_count(entry, "tokens")
    if tokens != delivered_tokens:
        raise ValueError("entry tokens disagrees with delivered_tokens")
    if delivered_tokens > original_tokens:
        raise ValueError("entry delivered_tokens exceeds original_tokens")
    if truncated and delivered_tokens >= original_tokens:
        raise ValueError("entry truncated requires delivered_tokens < original_tokens")
    if not truncated and delivered_tokens != original_tokens:
        raise ValueError("entry untruncated requires delivered_tokens == original_tokens")
    return truncated, original_tokens, delivered_tokens


def validate_truncation_entries(entries: Sequence[Any]) -> tuple[Mapping[str, Any], ...]:
    """Validate every delivered entry's truncation fields, refusing non-objects."""
    validated: list[Mapping[str, Any]] = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, Mapping):
            raise ValueError(f"entry {index} is not an object")
        try:
            parse_truncation_wire(entry)
        except ValueError as exc:
            raise ValueError(f"entry {index}: {exc}") from exc
        validated.append(entry)
    return tuple(validated)


@dataclass(frozen=True)
class EntryObservation:
    id: str
    kind: str
    rank: int
    score: float
    tokens: int
    text: str
    truncated: bool
    original_tokens: int
    delivered_tokens: int


@dataclass(frozen=True)
class RecallObservation:
    qid: str
    query: str
    profile_id: str
    session_id: str | None
    entries: tuple[EntryObservation, ...]
    dropped_count: int
    tokens_used: int
    budget_tokens: int
    coverage: Mapping[str, Any]

    @property
    def served_ids(self) -> tuple[str, ...]:
        return tuple(entry.id for entry in self.entries)


def product_payload_source(service: Any, **kwargs: Any) -> dict[str, Any]:
    payload: dict[str, Any] = service.recall(**kwargs)
    return payload


class HttpRecallService:
    def __init__(self, base_url: str, *, home: Path | None = None, timeout: float = 300.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._headers: dict[str, str] = {}
        if home is not None:
            try:
                self._headers = credential_headers(read_credential_at(home))
            except DaemonCredentialError as exc:
                raise ValueError("evaluation home has no daemon credential") from exc

    def recall(self, **kwargs: Any) -> dict[str, Any]:
        response = httpx.post(
            f"{self._base_url}/memory/recall",
            json=kwargs,
            headers=self._headers,
            timeout=self._timeout,
        )
        response.raise_for_status()
        payload: dict[str, Any] = response.json()
        return payload


class ProductRecallReplay:
    def __init__(
        self,
        service: Any,
        *,
        payload_source: PayloadSource = product_payload_source,
        top_k: int | None = None,
        budget: int | None = None,
    ) -> None:
        defaults = AssembleConfig()
        self._service = service
        self._payload_source = payload_source
        self._top_k = defaults.top_k if top_k is None else top_k
        self._budget = defaults.budget_tokens if budget is None else budget

    def replay(
        self,
        query: str,
        *,
        qid: str,
        profile_id: str,
        session_id: str | None = None,
    ) -> RecallObservation:
        result = self._payload_source(
            self._service,
            profile_id=profile_id,
            query=query,
            top_k=self._top_k,
            budget=self._budget,
            session_id=session_id,
        )
        payload = result.get("memory")
        if not isinstance(payload, dict):
            raise ValueError("product recall response has no memory payload")
        raw_entries = payload.get("entries", [])
        parsed: list[EntryObservation] = []
        for rank, entry in enumerate(raw_entries, start=1):
            if not isinstance(entry, Mapping):
                raise ValueError("product recall entry is not an object")
            truncated, original_tokens, delivered_tokens = parse_truncation_wire(entry)
            parsed.append(
                EntryObservation(
                    id=str(entry["id"]),
                    kind=str(entry.get("kind", "")),
                    rank=rank,
                    score=float(entry["score"]),
                    tokens=int(entry["tokens"]),
                    text=str(entry.get("text", "")),
                    truncated=truncated,
                    original_tokens=original_tokens,
                    delivered_tokens=delivered_tokens,
                )
            )
        entries = tuple(parsed)
        raw_coverage = payload.get("coverage", {})
        return RecallObservation(
            qid=qid,
            query=query,
            profile_id=profile_id,
            session_id=session_id,
            entries=entries,
            dropped_count=int(payload["dropped_count"]),
            tokens_used=int(payload["tokens_used"]),
            budget_tokens=int(payload.get("budget_tokens", self._budget)),
            coverage=dict(raw_coverage) if isinstance(raw_coverage, dict) else {},
        )

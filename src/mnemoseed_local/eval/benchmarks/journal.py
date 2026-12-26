"""Append-only result journal and resume helpers for benchmark runs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.benchmarks import schema
from mnemoseed_local.eval.benchmarks.errors import BenchmarkError
from mnemoseed_local.eval.benchmarks.hashing import canonical_json, sha256_text


def sample_digest(qids: Sequence[str]) -> str:
    return sha256_text(canonical_json(list(qids)))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BenchmarkError(f"cannot read output journal: {exc}") from exc
    records: list[dict[str, Any]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            decoded = json.loads(line)
        except ValueError as exc:
            raise BenchmarkError(f"invalid output journal line {line_number}: {exc}") from exc
        if not isinstance(decoded, dict):
            raise BenchmarkError(f"invalid output journal line {line_number}: object required")
        records.append(decoded)
    return records


def append_line(handle: Any, document: Mapping[str, Any]) -> None:
    handle.write(canonical_json(dict(document)) + "\n")
    handle.flush()


def resume_items(
    path: Path,
    *,
    config_digest: str,
    selected_qids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    if not path.exists() or path.stat().st_size == 0:
        return {}
    records = read_jsonl(path)
    selected = frozenset(selected_qids)
    resumed: dict[str, dict[str, Any]] = {}
    for line_number, record in enumerate(records, start=1):
        if record.get("record") == "item":
            digest = record.get("config_digest")
            if not isinstance(digest, str):
                raise BenchmarkError(f"invalid item journal line {line_number}: missing config_digest")
            if digest != config_digest:
                raise BenchmarkError("resume config mismatch: item journal belongs to another config")
            item = record.get("item")
            if not isinstance(item, dict):
                raise BenchmarkError(f"invalid item journal line {line_number}: missing item")
            qid = item.get("qid")
            if isinstance(qid, str) and qid in selected:
                resumed[qid] = item
        elif record.get("schema") == schema.RESULT_SCHEMA:
            digest = record.get("config_digest")
            if digest != config_digest:
                raise BenchmarkError("resume config mismatch: result journal belongs to another config")
        else:
            raise BenchmarkError(f"invalid output journal line {line_number}: unknown record")
    return resumed

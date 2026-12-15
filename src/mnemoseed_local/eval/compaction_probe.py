"""Bounded compaction probe (eval, storage kernel S5b).

The S5b measurements point at the dataset's storage shape: an append-heavy table
accumulates one fragment per commit, and the read path pays for every one of
them. This probe compacts one disposable copy and records what that bought — the
wall time, the live shape before and after, and the proof that the logical
content did not move.

It makes one call, the least destructive one available: ``optimize`` with a
retention window far wider than any version in the copy, so nothing is pruned
and only compaction happens. The call is recorded verbatim in the artifact, with
the ordered-id digest of the rows on both sides, so the result is reproducible
without trusting this record.

Nothing here is a product behavior: the probe compacts a copy, refuses the
installed runtime and anything under it by name, warns when the copy carries a
daemon's boot markers (a copy of a serving home does), and never touches port
7788.

Command line: ``python -m mnemoseed_local.eval.compaction_probe --home <copy>
--out eval``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.admission_walk import dataset_shape
from mnemoseed_local.eval.read_path_parity import refuse_installed_home
from mnemoseed_local.eval.record_files import write_record

__all__ = [
    "DEFAULT_BUDGET_S",
    "DEFAULT_RETAIN_DAYS",
    "optimize_call",
    "probe",
    "render_markdown",
]

_TABLE = "chunks"

#: Versions older than this are prunable; ten years keeps every one of them.
DEFAULT_RETAIN_DAYS = 3650

#: The probe stops reporting a win past this wall time and says so instead.
DEFAULT_BUDGET_S = 1200


def optimize_call(*, retain_days: int = DEFAULT_RETAIN_DAYS) -> str:
    """The exact call this probe makes, recorded so the run can be repeated."""
    return f"optimize(cleanup_older_than=timedelta(days={retain_days}))"


def _open(uri: Path) -> Any:
    import lancedb

    return lancedb.connect(str(uri)).open_table(_TABLE)


def _content_digest(table: Any) -> dict[str, Any]:
    """The rows in id order, hashed: compaction must not move one of them."""
    from lancedb.query import ColumnOrdering

    ids = [
        str(row["chunk_id"])
        for row in (
            table.search()
            .select(["chunk_id"])
            .order_by([ColumnOrdering(column_name="chunk_id", ascending=True)])
            .limit(1_000_000)
            .to_list()
        )
    ]
    return {
        "rows": int(table.count_rows()),
        "ids": len(ids),
        "ids_sha256": hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest(),
    }


def _snapshot(table: Any, uri: Path) -> dict[str, Any]:
    return {
        **dataset_shape(table, uri),
        **_content_digest(table),
        "version": int(table.version),
    }


def probe(
    home: Path, *, retain_days: int = DEFAULT_RETAIN_DAYS, budget_s: int = DEFAULT_BUDGET_S
) -> dict[str, Any]:
    """Compact ``home``'s chunks table once and return the record."""
    resolved = refuse_installed_home(home)
    uri = resolved / "chunks.lance"
    if not uri.is_dir():
        raise RuntimeError(f"{resolved} carries no chunks.lance: nothing to compact")

    table = _open(uri)
    before = _snapshot(table, uri)
    began = time.perf_counter()
    error: str | None = None
    stats: Any = None
    try:
        stats = table.optimize(cleanup_older_than=timedelta(days=retain_days))
    except Exception as exc:  # recorded, never swallowed: the record carries it
        error = f"{type(exc).__name__}: {exc}"
    optimize_s = round(time.perf_counter() - began, 1)

    table = _open(uri)
    after = _snapshot(table, uri)
    return {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ"),
        "kind": "compaction-probe",
        "home": str(resolved),
        "vector_uri": str(uri),
        "optimize_call": optimize_call(retain_days=retain_days),
        "stats_returned": None if stats is None else str(stats),
        "budget_s": budget_s,
        "optimize_s": optimize_s,
        "within_budget": optimize_s <= budget_s,
        "error": error,
        "before": before,
        "after": after,
        "rows_preserved": int(after["rows"]),
        "content_identical": before["ids_sha256"] == after["ids_sha256"]
        and int(before["rows"]) == int(after["rows"]),
        "version_advanced": int(after["version"]) > int(before["version"]),
        "disclosures": [
            "the probe compacts the given copy with one optimize() call whose retention window is"
            " wider than any version it holds, so no version is pruned and nothing is deleted",
            "the copy may carry a daemon's boot markers: it is a copy of a serving home, so they"
            " are recorded as a warning, not a refusal",
            "compaction rewrites the fragment layout: the logical rows, their ids and their order"
            " are compared before and after, and a moved row fails the record",
            "the live shape is the version a read walks; data_files and version_manifests count"
            " what the directory retains, which is larger once a compaction has run",
        ],
    }


def render_markdown(record: dict[str, Any]) -> str:
    """The human-readable compaction record (the JSON carries the full detail)."""
    lines: list[str] = []
    append = lines.append
    before = record["before"]
    after = record["after"]
    append("# Compaction probe record")
    append("")
    append(f"- generated: {record['generated_at']}")
    append(f"- home: {record['home']}")
    append(f"- call: `{record['optimize_call']}`")
    append(f"- wall time: {record['optimize_s']} s (budget {record['budget_s']} s)")
    append(f"- error: {record['error'] or 'none'}")
    append(f"- content identical: {record['content_identical']} (rows {after['rows']})")
    append(f"- version: {before['version']} -> {after['version']}")
    append("")
    append("## Shape")
    append("")
    append("| metric | before | after |")
    append("| --- | --- | --- |")
    # Each tombstone row carries the scope it counted: the served count and the
    # count over every deletion file the directory holds answer different
    # questions.
    labels = {
        "live_deleted_rows": "live_deleted_rows (served fragments)",
        "deleted_rows_all_files": "deleted_rows_all_files (every deletion file)",
    }
    for key in (
        "rows",
        "live_fragments",
        "live_small_fragments",
        "live_deleted_rows",
        "deleted_rows_all_files",
        "live_bytes",
        "data_files",
        "version_manifests",
        "ids_sha256",
    ):
        append(f"| {labels.get(key, key)} | {before[key]} | {after[key]} |")
    append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bounded compaction probe (eval only)")
    parser.add_argument("--home", required=True, help="a disposable copy of a corpus home")
    parser.add_argument("--retain-days", type=int, default=DEFAULT_RETAIN_DAYS)
    parser.add_argument("--budget-s", type=int, default=DEFAULT_BUDGET_S)
    parser.add_argument("--out", type=Path, default=Path("eval"), help="report output dir")
    args = parser.parse_args(argv)

    record = probe(Path(args.home).resolve(), retain_days=args.retain_days, budget_s=args.budget_s)
    json_path, markdown_path = write_record(
        record, args.out, name="compaction-probe", markdown=render_markdown(record)
    )
    print(json.dumps(record, indent=2, ensure_ascii=False))
    print(f"report: {json_path} {markdown_path}", file=sys.stderr)
    return 0 if record["error"] is None else 1


if __name__ == "__main__":
    sys.exit(main())

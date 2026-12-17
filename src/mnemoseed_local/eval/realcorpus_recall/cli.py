"""Standalone real-corpus recall evaluation runner."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

import mnemoseed_local.eval.realcorpus_recall.contract as contract
import mnemoseed_local.eval.realcorpus_recall.corpus as corpus
import mnemoseed_local.eval.realcorpus_recall.manifest as manifest
from mnemoseed_local.eval.realcorpus_recall.corpus import copy_corpus, snapshot_pristine
from mnemoseed_local.eval.realcorpus_recall.inputs import load_queries, load_thresholds
from mnemoseed_local.eval.realcorpus_recall.isolation import (
    daemon_context,
    pin_home_in_config,
    validate_output,
    validate_source,
    validate_temp_root,
)
from mnemoseed_local.eval.realcorpus_recall.metrics import QuerySpec, RunMetrics, score_run
from mnemoseed_local.eval.realcorpus_recall.replay import HttpRecallService, ProductRecallReplay
from mnemoseed_local.eval.realcorpus_recall.report import append_report

DEFAULT_PIN_PATH = Path("docs/zh/eval/realcorpus-recall/corpus_manifest.sha256")
DEFAULT_QUERIES_PATH = Path("docs/zh/eval/realcorpus-recall/queries-v1.json")
_REPO_ROOT = Path(__file__).resolve().parents[4]
_FROZEN_DEFAULTS = (
    DEFAULT_PIN_PATH,
    DEFAULT_QUERIES_PATH,
    _REPO_ROOT / DEFAULT_PIN_PATH,
    _REPO_ROOT / DEFAULT_QUERIES_PATH,
)


def _resolved_temp_root(raw: str | None) -> Path:
    return (Path(raw) if raw else corpus.default_temp_root()).absolute()


def copy_command(args: argparse.Namespace) -> int:
    pin_path = Path(args.pin)
    source = Path(args.source)
    temp_root = _resolved_temp_root(args.temp_root)
    if pin_path.exists() or pin_path.is_symlink():
        raise manifest.InvalidRun("pin already exists")
    validate_source(source)
    validate_temp_root(temp_root, source)
    validate_output(pin_path, source, ())
    copy = copy_corpus(source, temp_root=temp_root, code_revision=args.code_revision)
    manifest.write_manifest(copy.manifest, pin_path)
    print(
        json.dumps(
            {
                "corpus_home": str(copy.home),
                "file_count": copy.file_count,
                "total_bytes": copy.total_bytes,
                "elapsed_seconds": copy.elapsed_seconds,
                "pin": str(pin_path),
            },
            indent=2,
        )
    )
    return 0


def verify_command(args: argparse.Namespace) -> int:
    expected = manifest.read_manifest(Path(args.pin))
    validate_source(Path(args.home))
    _verify_home(Path(args.home), expected)
    print("tree, config and model verified; snapshot code_revision is provenance only")
    return 0


def _verify_home(home: Path, expected: manifest.CorpusManifest) -> None:
    actual = manifest.compute_corpus_manifest(home, code_revision=expected.code_revision)
    manifest.verify_manifest(actual, expected)


def _emit(
    out: Path,
    expected: manifest.CorpusManifest | None,
    thresholds: contract.Thresholds,
    result: contract.ContractResult,
    runs: Sequence[RunMetrics],
    *,
    query_mode: str,
    **extra: Any,
) -> int:
    record: dict[str, Any] = {
        "utc": datetime.now(UTC).isoformat(),
        "run_id": uuid.uuid4().hex,
        "verdict": result.verdict.value,
        "tested_code_revision": manifest.tested_code_revision(),
        "query_mode": query_mode,
        "authority": "diagnostic",
        "pins": expected.to_dict() if expected is not None else None,
        "thresholds": dict(thresholds.__dict__),
        "ratified_ids": sorted(thresholds.ratified_ids),
        "unratified_ids": sorted(thresholds.unratified_ids),
        "contract": result.to_dict(),
        "runs": [
            {
                "run_index": run.run_index,
                "baseline_sha256": run.baseline_sha256,
                "queries": [
                    {
                        "qid": metric.qid,
                        "kind": metric.kind,
                        "holdout": metric.holdout,
                        "seen": metric.seen,
                        "ingestion_verified": metric.ingestion_verified,
                        "hit": metric.hit,
                        "rank": metric.rank,
                        "tokens_used": metric.tokens_used,
                    }
                    for metric in run.per_query
                ],
            }
            for run in runs
        ],
    }
    record.update(extra)
    try:
        append_report(out, record)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"verdict": result.verdict.value, "report": str(out), **extra}, indent=2))
    return 0 if result.verdict is contract.Verdict.PASS else 1


def run_command(args: argparse.Namespace) -> int:
    pin_path = Path(args.pin)
    queries_path = Path(args.queries)
    thresholds_path = Path(args.thresholds) if args.thresholds else None
    out_path = Path(args.out)
    temp_root = _resolved_temp_root(getattr(args, "temp_root", None))
    ad_hoc = bool(getattr(args, "ad_hoc", False))
    query_mode = "ad-hoc" if ad_hoc else "signed-v1"
    raw_home = getattr(args, "home", None)
    raw_source = getattr(args, "source", None)
    home_arg = Path(raw_home) if raw_home else None
    source_arg = Path(raw_source) if raw_source else None
    guards = [p for p in (home_arg, source_arg) if p is not None] or [Path.home() / ".mnemoseed-local"]
    protected = [pin_path, queries_path, *_FROZEN_DEFAULTS, *([thresholds_path] if thresholds_path else [])]
    try:
        for guard in guards:
            validate_output(out_path, guard, protected)
    except (manifest.InvalidRun, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    expected: manifest.CorpusManifest | None = None
    queries: list[QuerySpec] = []
    thresholds = contract.Thresholds()
    runs: list[RunMetrics] = []
    try:
        expected = manifest.read_manifest(pin_path)
        queries = load_queries(queries_path, ad_hoc=ad_hoc)
        thresholds = load_thresholds(thresholds_path)
        for guard in guards:
            validate_temp_root(temp_root, guard)
        source_path = source_arg or Path.home() / ".mnemoseed-local"
        validate_source(home_arg if home_arg is not None else source_path)
        if home_arg is not None:
            _verify_home(home_arg, expected)
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="s0-run-", dir=temp_root) as scratch_name:
            root = Path(scratch_name)
            if home_arg is None:
                home = copy_corpus(source_path, temp_root=root, code_revision=expected.code_revision).home
                _verify_home(home, expected)
            else:
                home = home_arg
            pristine_dir = Path(tempfile.mkdtemp(prefix="s0-pristine-", dir=root))
            pristine = snapshot_pristine(home, pristine_dir)
            baseline = corpus.directory_digest(pristine)
            for index in range(thresholds.n_runs):
                work = Path(tempfile.mkdtemp(prefix="s0-work-", dir=root))
                corpus.restore_writable_state(pristine, work)
                if corpus.directory_digest(work) != baseline:
                    raise manifest.InvalidRun("pristine restore mismatch")
                pin_home_in_config(work)
                with daemon_context(work) as handle:
                    replay = ProductRecallReplay(HttpRecallService(handle.base_url, home=work))
                    observations = {
                        query.qid: replay.replay(query.text, qid=query.qid, profile_id=args.profile_id)
                        for query in queries
                    }
                    runs.append(score_run(observations, queries, run_index=index, baseline_sha256=baseline))
        contract.check_no_drift(runs)
        result = contract.judge(runs, queries, thresholds)
    except (
        manifest.InvalidRun,
        OSError,
        ValueError,
        OverflowError,
        RecursionError,
        httpx.HTTPError,
    ) as exc:
        result = contract.judge(runs, queries, thresholds, invalid_runs=1)
        error = str(exc) or type(exc).__name__
        return _emit(out_path, expected, thresholds, result, runs, query_mode=query_mode, error=error)
    return _emit(out_path, expected, thresholds, result, runs, query_mode=query_mode)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mnemoseed_local.eval.realcorpus_recall")
    sub = parser.add_subparsers(dest="command", required=True)

    copy = sub.add_parser("copy", help="measure a corpus copy and write the provenance pin")
    copy.add_argument("--source", default=str(Path.home() / ".mnemoseed-local"))
    copy.add_argument("--temp-root", default=None)
    copy.add_argument("--pin", required=True)
    copy.add_argument("--code-revision", default=None)

    verify = sub.add_parser("verify", help="verify a corpus home against its pin")
    verify.add_argument("--home", required=True)
    verify.add_argument("--pin", default=str(DEFAULT_PIN_PATH))

    run = sub.add_parser("run", help="run the full contract over independent cold starts")
    run.add_argument("--source", default=str(Path.home() / ".mnemoseed-local"))
    run.add_argument("--home", default=None, help="existing pinned corpus copy; skips re-copy")
    run.add_argument("--temp-root", default=None)
    run.add_argument("--pin", default=str(DEFAULT_PIN_PATH))
    run.add_argument("--queries", default=str(DEFAULT_QUERIES_PATH))
    run.add_argument("--thresholds", default=None)
    run.add_argument("--out", default="realcorpus-recall.jsonl")
    run.add_argument("--profile-id", default="default")
    run.add_argument("--ad-hoc", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "copy":
            return copy_command(args)
        if args.command == "verify":
            return verify_command(args)
        return run_command(args)
    except (
        manifest.InvalidRun,
        OSError,
        ValueError,
        OverflowError,
        RecursionError,
        httpx.HTTPError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

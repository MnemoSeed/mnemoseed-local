"""Command-line entry for the external memory benchmark harness."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from mnemoseed_local.eval.benchmarks import locomo_product, locomo_runner, product_arm, report
from mnemoseed_local.eval.benchmarks.datasets import (
    DEFAULT_DATASET_ID,
    DEFAULT_MANIFEST_PATH,
    verify_dataset,
    verify_manifest_entry,
)
from mnemoseed_local.eval.benchmarks.errors import BenchmarkError
from mnemoseed_local.eval.benchmarks.product_arm import EmbedOverride
from mnemoseed_local.eval.benchmarks.runner import EmbedderProvider, RunRequest, run_retrieval
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

_ERRORS = (BenchmarkError, InvalidRun, OSError, ValueError)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mnemoseed_local.eval.benchmarks")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a benchmark arm")
    run.add_argument("--benchmark", default="longmemeval")
    run.add_argument("--mode", default="retrieval")
    run.add_argument("--arm", default="r1")
    run.add_argument("--matched-k", type=int, default=10)
    run.add_argument("--granularity", default=None)
    run.add_argument("--top-k", type=int, default=None)
    run.add_argument("--split", default="dev")
    run.add_argument("--dataset-path", required=True)
    run.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    run.add_argument("--limit", type=int, default=None)
    run.add_argument("--out", required=True)
    run.add_argument("--temp-root", default=None)
    run.add_argument("--model-cache", default=None)
    run.add_argument("--cache-dir", default=None)
    run.add_argument("--resume", action="store_true")
    run.add_argument("--code-revision", default=None)

    verify = sub.add_parser("verify-dataset", help="verify a manifest entry and dataset bytes")
    verify.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    verify.add_argument("--dataset", default=DEFAULT_DATASET_ID)
    verify.add_argument("--dataset-path", default=None)

    summarize = sub.add_parser("summarize", help="summarize a results journal")
    summarize.add_argument("--results", required=True)
    return parser


def _run_command(
    args: argparse.Namespace,
    embedder_provider: EmbedderProvider | None,
    embed_override: EmbedOverride | None,
) -> int:
    request = RunRequest(
        dataset_path=Path(args.dataset_path),
        out_path=Path(args.out),
        manifest_path=Path(args.manifest),
        benchmark=args.benchmark,
        mode=args.mode,
        arm=args.arm,
        split=args.split,
        limit=args.limit,
        resume=bool(args.resume),
        temp_root=Path(args.temp_root) if args.temp_root else None,
        model_cache_dir=Path(args.model_cache) if args.model_cache else None,
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
        code_revision=args.code_revision,
        matched_k=args.matched_k,
        granularity=args.granularity,
        top_k=args.top_k,
    )
    if request.benchmark == "locomo":
        if request.arm in product_arm.R2_ARMS:
            result = locomo_product.run_locomo_product(request, embed_override=embed_override)
        else:
            result = locomo_runner.run_locomo_retrieval(request, embedder_provider=embedder_provider)
    elif request.arm in product_arm.R2_ARMS:
        result = product_arm.run_product(request, embed_override=embed_override)
    else:
        result = run_retrieval(request, embedder_provider=embedder_provider)
    print(
        json.dumps(
            {
                "status": result["status"],
                "n": result["n"],
                "non_claimable": result["non_claimable"],
                "determinism_digest": result["determinism_digest"],
                "out": str(request.out_path),
            },
            sort_keys=True,
        )
    )
    return 0


def _verify_command(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    if args.dataset_path:
        verified = verify_dataset(args.dataset, Path(args.dataset_path), manifest_path=manifest_path)
        payload = {
            "dataset": verified.pin.dataset_id,
            "dataset_sha256": verified.sha256,
            "bytes": verified.bytes,
            "dataset_revision": verified.pin.revision,
            "license": verified.pin.license,
            "split_sha256": verified.split_sha256,
            "split_path": str(verified.split_path),
        }
    else:
        pin, split_path, split_sha256 = verify_manifest_entry(args.dataset, manifest_path=manifest_path)
        payload = {
            "dataset": pin.dataset_id,
            "dataset_revision": pin.revision,
            "dataset_sha256": pin.sha256,
            "bytes": pin.bytes,
            "license": pin.license,
            "split_sha256": split_sha256,
            "split_path": str(split_path),
        }
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    embedder_provider: EmbedderProvider | None = None,
    embed_override: EmbedOverride | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            return _run_command(args, embedder_provider, embed_override)
        if args.command == "verify-dataset":
            return _verify_command(args)
        summary = report.summarize_results(Path(args.results))
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    except _ERRORS as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

"""Command-line entry for the external memory benchmark harness."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mnemoseed_local.eval.benchmarks import locomo_product, locomo_runner, product_arm, qa, report
from mnemoseed_local.eval.benchmarks.datasets import (
    DEFAULT_DATASET_ID,
    DEFAULT_MANIFEST_PATH,
    verify_dataset,
    verify_manifest_entry,
)
from mnemoseed_local.eval.benchmarks.errors import BenchmarkError
from mnemoseed_local.eval.benchmarks.product_arm import EmbedOverride
from mnemoseed_local.eval.benchmarks.qa import QaRequest
from mnemoseed_local.eval.benchmarks.runner import EmbedderProvider, RunRequest, run_retrieval
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

_ERRORS = (BenchmarkError, InvalidRun, OSError, ValueError)


def _parse_cutoffs(value: str | None) -> tuple[int, ...] | None:
    if value is None:
        return None
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not parts:
        raise BenchmarkError("--top-k-cutoffs must be a comma-separated list of integers")
    try:
        return tuple(int(part) for part in parts)
    except ValueError as exc:
        raise BenchmarkError("--top-k-cutoffs must be a comma-separated list of integers") from exc


def _parse_categories(value: str) -> tuple[int, ...]:
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not parts:
        raise BenchmarkError("--categories must be a comma-separated list of category ids")
    try:
        return tuple(int(part) for part in parts)
    except ValueError as exc:
        raise BenchmarkError("--categories must be a comma-separated list of category ids") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mnemoseed_local.eval.benchmarks")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a benchmark arm")
    run.add_argument("--benchmark", default="longmemeval")
    run.add_argument("--mode", default="retrieval")
    run.add_argument("--arm", default=None)
    run.add_argument("--matched-k", type=int, default=10)
    run.add_argument("--granularity", default=None)
    run.add_argument("--top-k", type=int, default=None)
    run.add_argument("--top-k-cutoffs", default=None)
    run.add_argument("--split", default=None)
    run.add_argument("--dataset-path", required=True)
    run.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    run.add_argument("--limit", type=int, default=None)
    run.add_argument("--out", required=True)
    run.add_argument("--temp-root", default=None)
    run.add_argument("--model-cache", default=None)
    run.add_argument("--cache-dir", default=None)
    run.add_argument("--resume", action="store_true")
    run.add_argument("--code-revision", default=None)
    run.add_argument("--provider", default=None)
    run.add_argument("--base-url", default=None)
    run.add_argument("--api-key-ref", default=None)
    run.add_argument("--answerer-model", default=None)
    run.add_argument("--judge-model", default=None)
    run.add_argument("--answerer-price", default=None)
    run.add_argument("--judge-price", default=None)
    run.add_argument("--temperature", type=float, default=0.0)
    run.add_argument("--max-tokens", type=int, default=512)
    run.add_argument("--max-budget", type=float, default=None)
    run.add_argument("--approver", default=None)
    run.add_argument("--predict-only", action="store_true")
    run.add_argument("--evaluate-only", action="store_true")
    run.add_argument("--predictions", default=None)
    run.add_argument("--judge-mode", default="answerer+judge")
    run.add_argument("--judge-prompt", default=None)
    run.add_argument("--per-type", type=int, default=qa.QA_DEFAULT_PER_TYPE)
    run.add_argument("--seed", type=int, default=qa.QA_DEFAULT_SEED)
    run.add_argument("--all-questions", action="store_true")
    run.add_argument("--categories", default=",".join(str(value) for value in qa.QA_DEFAULT_CATEGORIES))
    run.add_argument("--with-evidence", action="store_true")

    verify = sub.add_parser("verify-dataset", help="verify a manifest entry and dataset bytes")
    verify.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    verify.add_argument("--dataset", default=DEFAULT_DATASET_ID)
    verify.add_argument("--dataset-path", default=None)

    summarize = sub.add_parser("summarize", help="summarize a results journal")
    summarize.add_argument("--results", required=True)
    return parser


def _run_qa_command(
    args: argparse.Namespace,
    embed_override: EmbedOverride | None,
    qa_clients: Any,
) -> int:
    arm = args.arm or qa.QA_ARM_PRODUCT
    judge_mode = args.judge_mode
    if judge_mode == "retrieval":
        judge_mode = "retrieval-judge"
    if qa_clients is not None and not isinstance(qa_clients, dict):
        raise BenchmarkError("qa_clients must be a mapping of role -> LlmClient")
    clients: dict[str, Any] = dict(qa_clients) if isinstance(qa_clients, dict) else {}
    unexpected = sorted(set(clients) - {"answerer", "judge"})
    if unexpected:
        raise BenchmarkError(f"unknown qa_clients roles: {unexpected}")
    request = QaRequest(
        dataset_path=Path(args.dataset_path),
        out_path=Path(args.out),
        manifest_path=Path(args.manifest),
        benchmark=args.benchmark,
        arm=arm,
        split=args.split or "full",
        limit=args.limit,
        temp_root=Path(args.temp_root) if args.temp_root else None,
        model_cache_dir=Path(args.model_cache) if args.model_cache else None,
        code_revision=args.code_revision,
        provider=args.provider,
        base_url=args.base_url,
        api_key_ref=args.api_key_ref,
        answerer_model=args.answerer_model,
        judge_model=args.judge_model,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        max_budget=args.max_budget,
        approver=args.approver,
        answerer_price=args.answerer_price,
        judge_price=args.judge_price,
        top_k=args.top_k,
        top_k_cutoffs=_parse_cutoffs(args.top_k_cutoffs),
        predict_only=bool(args.predict_only),
        evaluate_only=bool(args.evaluate_only),
        predictions_path=Path(args.predictions) if args.predictions else None,
        judge_mode=judge_mode,
        judge_prompt=args.judge_prompt,
        per_type=args.per_type,
        seed=args.seed,
        all_questions=bool(args.all_questions),
        categories=_parse_categories(args.categories),
        with_evidence=bool(args.with_evidence),
    )
    result = qa.run_qa(
        request,
        embed_override=embed_override,
        answerer_client=clients.get("answerer"),
        judge_client=clients.get("judge"),
    )
    print(
        json.dumps(
            {
                "status": result["status"],
                "mode": result["mode"],
                "stage": result["stage"],
                "n": result["n"],
                "non_claimable": result["non_claimable"],
                "predictions_digest": result["predictions_digest"],
                "out": str(request.out_path),
            },
            sort_keys=True,
        )
    )
    return 0


def _run_command(
    args: argparse.Namespace,
    embedder_provider: EmbedderProvider | None,
    embed_override: EmbedOverride | None,
    qa_clients: Any,
) -> int:
    if args.mode == "qa":
        return _run_qa_command(args, embed_override, qa_clients)
    arm = args.arm or "r1"
    request = RunRequest(
        dataset_path=Path(args.dataset_path),
        out_path=Path(args.out),
        manifest_path=Path(args.manifest),
        benchmark=args.benchmark,
        mode=args.mode,
        arm=arm,
        split=args.split or "dev",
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
    qa_clients: Any = None,
) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            return _run_command(args, embedder_provider, embed_override, qa_clients)
        if args.command == "verify-dataset":
            return _verify_command(args)
        summary = report.summarize_results(Path(args.results))
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    except _ERRORS as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

"""Read-path parity and cost over a copied corpus home (eval, AC-2 / AC-5).

The storage kernel's slice S2 changes *where* a recall ranks, not what it
serves: ``legacy`` ranks inside one vector scan, ``split`` admits on the vector
table and ranks in process against the score store. This harness measures the
two claims that need a real corpus rather than a fixture:

- **parity** — the same queries served by both paths return the same hits in the
  same order (ids and order; the fused scores are compared to a tolerance
  because the two paths compute the dense leg with different arithmetic);
- **cost** — the end-to-end recall p50 and the store-level search p50 of each
  path, the exact-scan matmul, and the per-row cost of the new shape. The
  storage kernel's S5 trigger reads that per-row number, so it is measured here
  rather than extrapolated from matmul slopes.

Both numbers are read with the write side stubbed: a recall that reinforces its
hits would move the weights between the two passes and compare different
corpora. This is a read-path harness, not a live-daemon one.

The corpus is a disposable copy: nothing here writes to the tree's own stores.
``--home`` must point at a copy of a corpus home (see ``corpus_baseline`` for
the copy discipline).

Command line: ``python -m mnemoseed_local.eval.read_path_parity --home <copy>``
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import mnemoseed_local.config as config_module
from mnemoseed_local.config import RECALL_PATH_LEGACY, RECALL_PATH_SPLIT

_CONFIG_TEMPLATE = """preset = "embedded"
baseurl = "http://127.0.0.1:57917"
[storage.vector]
uri = "{home}/chunks.lance"
dimensions = 1024
[storage.graph]
path = "{home}/graph.db"
[storage.graph.instances.isolated]
driver = "sqlite_graph"
path = "{home}/isolated.db"
[storage.meta]
path = "{home}/meta.db"
[storage.embed]
driver = "bge_m3_onnx"
model_dir = "{home}/models/bge-m3"
[dream]
auto_trigger = false
[dream.llm.dream]
driver = "stub"
model = "stub"
[capture]
auto_recall = false
[recall]
path = "{path}"
"""

#: The candidate window the store-level comparison asks both paths for.
_TOP_K = 20

#: Fusion floor used by the recall path (the retriever's shipped defaults).
_MIN_DECAY = 0.4
_PIN_MIN_DECAY = 0.15


def _stats(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {
        "n": len(values),
        "p50_ms": round(statistics.median(values), 2),
        "mean_ms": round(statistics.fmean(values), 2),
        "p95_ms": round(ordered[int(0.95 * (len(ordered) - 1))], 2),
        "min_ms": round(ordered[0], 2),
        "max_ms": round(ordered[-1], 2),
    }


def _write_config(home: Path, path: str) -> None:
    (home / "config.toml").write_text(
        _CONFIG_TEMPLATE.format(home=home.as_posix(), path=path), encoding="utf-8"
    )


def pin_config_home(home: Path) -> tuple[Path, Path, str | None]:
    """Point the config module at ``home``; return what it pointed at before.

    The config module resolves its home at import time, so setting the
    environment afterwards changes nothing: these module attributes are the
    resolution the loader actually reads.
    """
    previous = (
        config_module.CONFIG_DIR,
        config_module.CONFIG_PATH,
        os.environ.get("MNEMOSEED_LOCAL_HOME"),
    )
    config_module.CONFIG_DIR = home
    config_module.CONFIG_PATH = home / "config.toml"
    os.environ["MNEMOSEED_LOCAL_HOME"] = str(home)
    return previous


def restore_config_home(previous: tuple[Path, Path, str | None]) -> None:
    """Undo :func:`pin_config_home`: a harness is a guest in the process."""
    config_module.CONFIG_DIR, config_module.CONFIG_PATH, environment = previous
    if environment is None:
        os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
    else:
        os.environ["MNEMOSEED_LOCAL_HOME"] = environment


def load_home_config(home: Path) -> Any:
    """Load the config of ``home``, pinned for the duration of the load."""
    pin_config_home(home)
    return config_module.load_config()


def require_isolated(config: Any, home: Path) -> Path:
    """Refuse a config whose vector store is not inside ``home``.

    A measurement that silently opens the installed runtime is worse than a
    failed run: it publishes numbers about the wrong corpus and writes to a
    directory development never touches.
    """
    spec = config.layer_instances("vector").get("main")
    uri = spec.params.get("uri") if spec is not None else None
    if not isinstance(uri, str) or not uri:
        raise RuntimeError(f"refusing to measure: {home} declares no vector uri")
    resolved = Path(uri).resolve()
    if not resolved.is_relative_to(home.resolve()):
        raise RuntimeError(
            f"refusing to measure: the resolved vector store {resolved} is outside the given home"
            f" {home} — the config was resolved from the installed runtime"
        )
    return resolved


def run(home: Path, *, queries: int, repeats: int) -> dict[str, Any]:
    """Measure both read paths over one corpus copy and return the report."""
    home = home.resolve()
    _write_config(home, RECALL_PATH_LEGACY)
    previous = pin_config_home(home)
    try:
        return _run_pinned(home, queries=queries, repeats=repeats)
    finally:
        restore_config_home(previous)


def _run_pinned(home: Path, *, queries: int, repeats: int) -> dict[str, Any]:
    """The measurement itself, with the config home already pinned to ``home``."""
    import numpy

    from mnemoseed_local.daemon.memory import MemoryService
    from mnemoseed_local.storage.factory import build_stores
    from mnemoseed_local.storage.ports import ChunkFilter, Page

    config = config_module.load_config()
    resolved_uri = require_isolated(config, home)
    stores = build_stores(config)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    scores = stores.scores
    rows = int(driver._table.count_rows())
    # Printed before any timing: the numbers below describe this store.
    print(
        f"measuring home={home} vector={resolved_uri} rows={rows}",
        file=sys.stderr,
    )

    if scores.seed_state != "complete":
        source = stores.score_source
        if source is None:
            raise RuntimeError("this vector driver cannot project the score columns")
        scores.seed(source)

    report: dict[str, Any] = {
        "home": str(home),
        "vector_uri": str(resolved_uri),
        "rows": rows,
        "table_version": int(driver._table.version),
    }

    started = time.perf_counter()
    driver.select_recall_path(RECALL_PATH_SPLIT)
    report["face_build_s"] = round(time.perf_counter() - started, 3)
    report["face_rows"] = len(driver.face) if driver.face is not None else 0
    report["face_vectors_mib"] = (
        round(driver.face.vectors_bytes / (1024.0 * 1024.0), 1) if driver.face is not None else 0
    )

    page = stores.vector.list_chunks(ChunkFilter(profile_id="default"), Page(offset=0, limit=4000))
    texts = [chunk.text for chunk in page.items if 200 <= len(chunk.text)]
    stride = max(1, len(texts) // queries)
    probes = [texts[index * stride][:160] for index in range(min(queries, len(texts)))]
    report["queries"] = len(probes)

    service = MemoryService(stores, config)
    # The read path is what changed: stub the write side so both passes rank the
    # same weights (a live recall reinforces its hits between the two passes).
    service._record_hits = lambda *args, **kwargs: None  # type: ignore[method-assign]
    service._record_served = lambda *args, **kwargs: None  # type: ignore[method-assign]

    def serve(path: str) -> tuple[list[float], list[list[str]]]:
        driver.select_recall_path(path)
        timings: list[float] = []
        served: list[list[str]] = []
        for _ in range(repeats):
            for probe in probes:
                began = time.perf_counter()
                payload = service.recall(profile_id="default", query=probe)
                timings.append((time.perf_counter() - began) * 1000.0)
                served.append([entry["id"] for entry in payload["memory"]["entries"]])
        return timings, served

    for probe in probes[:3]:
        service.recall(profile_id="default", query=probe)  # warmup

    legacy_times, legacy_served = serve(RECALL_PATH_LEGACY)
    split_times, split_served = serve(RECALL_PATH_SPLIT)

    report["end_to_end"] = {"legacy": _stats(legacy_times), "split": _stats(split_times)}
    report["end_to_end_ratio"] = round(
        report["end_to_end"]["split"]["p50_ms"] / report["end_to_end"]["legacy"]["p50_ms"], 4
    )
    report["us_per_row_end_to_end"] = {
        "legacy": round(report["end_to_end"]["legacy"]["p50_ms"] * 1000.0 / rows, 3),
        "split": round(report["end_to_end"]["split"]["p50_ms"] * 1000.0 / rows, 3),
    }

    pairs = list(zip(legacy_served, split_served, strict=True))
    report["parity"] = {
        "pairs": len(pairs),
        "identical_order": sum(1 for left, right in pairs if left == right),
        "identical_set": sum(1 for left, right in pairs if set(left) == set(right)),
    }

    search_times: dict[str, list[float]] = {"legacy": [], "split": []}
    window_parity: list[bool] = []
    score_deltas: list[float] = []
    for probe in probes:
        embedded = stores.embed.embed(probe)
        chunk_filter = ChunkFilter(
            profile_id="default",
            min_decay=_MIN_DECAY,
            pin_min_decay=_PIN_MIN_DECAY,
            consolidated=False,
        )
        hits: dict[str, list[tuple[str, float]]] = {}
        for path in (RECALL_PATH_LEGACY, RECALL_PATH_SPLIT):
            driver.select_recall_path(path)
            began = time.perf_counter()
            found = stores.vector.search(embedded.dense, embedded.sparse, chunk_filter, _TOP_K)
            search_times[path].append((time.perf_counter() - began) * 1000.0)
            hits[path] = [(hit.chunk.chunk_id, hit.similarity) for hit in found]
        window_parity.append(
            [entry[0] for entry in hits[RECALL_PATH_LEGACY]]
            == [entry[0] for entry in hits[RECALL_PATH_SPLIT]]
        )
        aligned = list(zip(hits[RECALL_PATH_LEGACY], hits[RECALL_PATH_SPLIT], strict=False))
        if aligned:
            score_deltas.append(max(abs(left[1] - right[1]) for left, right in aligned))

    report["store_search"] = {
        "legacy": _stats(search_times[RECALL_PATH_LEGACY]),
        "split": _stats(search_times[RECALL_PATH_SPLIT]),
    }
    report["us_per_row_store_search"] = {
        "legacy": round(report["store_search"]["legacy"]["p50_ms"] * 1000.0 / rows, 3),
        "split": round(report["store_search"]["split"]["p50_ms"] * 1000.0 / rows, 3),
    }
    report["store_window"] = {
        "pairs": len(window_parity),
        "identical_order": sum(window_parity),
        "max_similarity_delta": round(max(score_deltas, default=0.0), 9),
    }

    driver.select_recall_path(RECALL_PATH_SPLIT)
    query = numpy.asarray(stores.embed.embed(probes[0]).dense, dtype=numpy.float32)
    face = driver.face
    assert face is not None
    matrix = face._vectors[: face._used]  # noqa: SLF001 - measurement probe
    matmul: list[float] = []
    for _ in range(20):
        began = time.perf_counter()
        matrix @ query
        matmul.append((time.perf_counter() - began) * 1000.0)
    report["matmul_p50_ms"] = round(statistics.median(matmul), 2)

    service.close()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, help="a disposable copy of a corpus home")
    parser.add_argument("--queries", type=int, default=24)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out", default=None, help="write the JSON report here")
    args = parser.parse_args(argv)

    home = Path(args.home).resolve()
    if not (home / "chunks.lance").is_dir():
        parser.error(f"{home} carries no chunks.lance")
    report = run(home, queries=args.queries, repeats=args.repeats)
    text = json.dumps(report, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

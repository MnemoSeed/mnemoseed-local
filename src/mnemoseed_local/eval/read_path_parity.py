"""Recall cost over a copied corpus home (eval, storage kernel AC-5).

The storage kernel's read path is one exact scan: admission on the vector
table's own columns, an exact cosine over the in-process vector face, a join of
the score store's current weights. This harness measures what a real corpus
costs on that path — the numbers S5's trigger reads:

- the end-to-end recall p50 over one query set;
- the store-level search p50 and its per-row cost;
- the exact-scan matmul itself, so the ranking arithmetic is separable from
  everything around it;
- the face's build time and resident vectors.

The write side is stubbed: a recall that reinforces its hits would move the
weights between repeats and time a corpus that keeps changing. This is a
read-path harness, not a live-daemon one.

The corpus is a disposable copy: nothing here writes to the tree's own stores.
``--home`` must point at a copy of a corpus home (see ``corpus_baseline`` for
the copy discipline).

Command line: ``python -m mnemoseed_local.eval.read_path_parity --home <copy>``
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import mnemoseed_local.config as config_module
from mnemoseed_local.config import RECALL_PATH_SPLIT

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

#: The candidate window the store-level comparison asks for.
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


#: Files a booted home leaves behind. A copy of a serving or crashed home carries
#: them by construction and is still the corpus shape every rig measures, so they
#: warn rather than refuse (the same shape ``corpus_baseline`` blesses).
_DAEMON_MARKERS: tuple[str, ...] = ("endpoint.json", "daemon.coordination.lock")

logger = logging.getLogger(__name__)


def refuse_installed_home(home: Path) -> Path:
    """Refuse the installed runtime; warn about a home a daemon has written to.

    The instruments rewrite the config of the home they measure, so the installed
    runtime and anything under it are refused before anything is written. A copied
    home carries the daemon's boot markers by construction — it is a copy of a
    serving or crashed instance — so those only warn.
    """
    resolved = Path(home).resolve()
    installed = (Path.home() / ".mnemoseed-local").resolve()
    if resolved == installed or resolved.is_relative_to(installed):
        raise RuntimeError(f"refusing to measure {resolved}: that is the installed runtime")
    for marker in _DAEMON_MARKERS:
        if (resolved / marker).exists():
            logger.warning(
                "measuring %s: it carries %s, so it is a copy of a daemon-owned home",
                resolved,
                marker,
            )
            break
    return resolved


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


def select_probes(stores: Any, queries: int, *, page_limit: int = 4000) -> list[str]:
    """The probe queries: ``queries`` stored chunk texts, evenly strided.

    The probes are the corpus's own text, so the measured embedding is the one a
    real recall would compute, not a synthetic one.
    """
    from mnemoseed_local.storage.ports import ChunkFilter, Page

    page = stores.vector.list_chunks(ChunkFilter(profile_id="default"), Page(offset=0, limit=page_limit))
    texts = [chunk.text for chunk in page.items if 200 <= len(chunk.text)]
    if not texts or queries <= 0:
        return []
    stride = max(1, len(texts) // queries)
    return [texts[index * stride][:160] for index in range(min(queries, len(texts)))]


def run(home: Path, *, queries: int, repeats: int) -> dict[str, Any]:
    """Measure the read path over one corpus copy and return the report."""
    home = home.resolve()
    _write_config(home, RECALL_PATH_SPLIT)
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
    from mnemoseed_local.storage.ports import ChunkFilter

    config = config_module.load_config()
    resolved_uri = require_isolated(config, home)
    stores = build_stores(config)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    rows = int(driver._table.count_rows())
    # Printed before any timing: the numbers below describe this store.
    print(
        f"measuring home={home} vector={resolved_uri} rows={rows}",
        file=sys.stderr,
    )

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

    probes = select_probes(stores, queries)
    report["queries"] = len(probes)

    service = MemoryService(stores, config)
    # The read path is what is measured: stub the write side so a recall does not
    # reinforce its own hits and move the weights between repeats.
    service._record_hits = lambda *args, **kwargs: None  # type: ignore[method-assign]
    service._record_served = lambda *args, **kwargs: None  # type: ignore[method-assign]

    for probe in probes[:3]:
        service.recall(profile_id="default", query=probe)  # warmup

    timings: list[float] = []
    for _ in range(repeats):
        for probe in probes:
            began = time.perf_counter()
            service.recall(profile_id="default", query=probe)
            timings.append((time.perf_counter() - began) * 1000.0)
    report["end_to_end"] = _stats(timings)
    report["us_per_row_end_to_end"] = round(report["end_to_end"]["p50_ms"] * 1000.0 / rows, 3)

    search_times: list[float] = []
    for probe in probes:
        embedded = stores.embed.embed(probe)
        chunk_filter = ChunkFilter(
            profile_id="default",
            min_decay=_MIN_DECAY,
            pin_min_decay=_PIN_MIN_DECAY,
            consolidated=False,
        )
        began = time.perf_counter()
        stores.vector.search(embedded.dense, embedded.sparse, chunk_filter, _TOP_K)
        search_times.append((time.perf_counter() - began) * 1000.0)
    report["store_search"] = _stats(search_times)
    report["us_per_row_store_search"] = round(report["store_search"]["p50_ms"] * 1000.0 / rows, 3)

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

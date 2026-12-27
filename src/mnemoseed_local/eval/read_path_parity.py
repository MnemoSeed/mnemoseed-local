"""Recall cost over a copied corpus home (eval, storage kernel AC-5).

The storage kernel's read path is one exact scan: admission on the vector
table's own columns, an exact cosine over the in-process vector face, a join of
the score store's current weights. This harness measures what a real corpus
costs on that path — the numbers S5's trigger reads:

- the end-to-end recall p50 over one query set (``MemoryService.recall``, the explicit
  recall surface);
- the store-level search p50 and its per-row cost under the fixed active-shape admission
  (decay floor, rescue band, unconsolidated only);
- the exact-scan matmul itself, so the ranking arithmetic is separable from
  everything around it;
- the face's build time and resident vectors.

It also compares the two admission branches of that one read path over the same
probes: the band's own columns against the projection scan. The comparison is
the band's oracle on a real corpus — one id list and one set of hits, or a named
divergence.

The write side is stubbed: a recall that reinforces its hits would move the
weights between repeats and time a corpus that keeps changing. This is a
read-path harness, not a live-daemon one.

The corpus is a disposable copy: nothing here writes to the tree's own stores.
``--home`` must point at a copy of a corpus home (see ``corpus_baseline`` for
the copy discipline).

Command line: ``python -m mnemoseed_local.eval.read_path_parity --home <copy>``
or ``--home <copy> --parity`` for the branch comparison.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import statistics
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import mnemoseed_local.config as config_module
from mnemoseed_local.config import RECALL_PATH_SPLIT
from mnemoseed_local.retrieve.hybrid import HybridConfig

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

#: The candidate window the store-level comparison asks for: the hybrid's own width.
_TOP_K = HybridConfig().vector_top_k

#: Decay floors of the fixed active-shape admission the store-level probe prices.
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


# --------------------------------------------------------- report blocks

#: The facts R31's shape fence compares: a store that moved while it was measured
#: moves at least one of them.
_FENCE_FIELDS: tuple[str, ...] = (
    "rows",
    "fragments",
    "tombstones_served",
    "live_bytes",
    "change_seq",
)

#: The driver that logs its face build, and the line it prints around it. The
#: readings are printed in whole MiB, so a pair is matched to the published
#: reading within that rounding rather than for equality.
_FACE_BUILD_LOGGER = "mnemoseed_local.storage.drivers.lancedb_embedded"
_COMMIT_PAIR = re.compile(r"process commit (n/a|[\d.]+) -> (n/a|[\d.]+) MB")
_COMMIT_ROUNDING_MIB = 0.5


def _mib(reading: str) -> float | None:
    """One commit reading as the log printed it; ``None`` for ``n/a``."""
    return None if reading == "n/a" else round(float(reading), 1)


def instrument_constants() -> dict[str, Any]:
    """The constants a reported number is only valid under.

    The admission floor, the probe window and the band's own build headroom
    decide what is measured, so they are part of the fingerprint. They are read
    at call time: a payload measured after one of them moved must not claim the
    value it was not measured under.
    """
    from mnemoseed_local.storage.vector_face import _BUILD_HEADROOM, _DENSE_SELECTION_SHARE

    return {
        "profile_id": "default",
        "min_decay": _MIN_DECAY,
        "pin_min_decay": _PIN_MIN_DECAY,
        "top_k": _TOP_K,
        "dense_selection_share": _DENSE_SELECTION_SHARE,
        "build_headroom": _BUILD_HEADROOM,
    }


def _constants_digest(constants: Mapping[str, Any]) -> str:
    """A short digest of the instrument constants, recomputable from the payload."""
    payload = json.dumps(dict(constants), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _git_dir(checkout: Path) -> Path | None:
    """The directory holding ``checkout``'s git metadata (its own, when linked)."""
    marker = checkout / ".git"
    if marker.is_dir():
        return marker
    if not marker.is_file():
        return None
    try:
        text = marker.read_text(encoding="utf-8")
    except OSError:
        return None
    pointer = next(
        (line.split("gitdir:", 1)[1].strip() for line in text.splitlines() if "gitdir:" in line), None
    )
    if not pointer:
        return None
    path = Path(pointer)
    return path if path.is_absolute() else (checkout / pointer).resolve()


def _shared_git_dir(git_dir: Path) -> Path:
    """The directory a linked worktree shares its refs with."""
    marker = git_dir / "commondir"
    if not marker.is_file():
        return git_dir
    try:
        pointer = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return git_dir
    path = Path(pointer)
    return path if path.is_absolute() else (git_dir / pointer).resolve()


def code_rev() -> str | None:
    """The short revision of the code a payload measured, from git's own metadata.

    Read from the repository, so the fingerprint survives without a git binary: a
    linked worktree keeps its ``HEAD`` in its own git directory and shares its
    refs with the checkout it points at, and a detached ``HEAD`` is already the
    revision. ``None`` when the tree carries no readable metadata (an installed
    wheel), which the payload then states instead of guessing.
    """
    checkout = _checkout_root(Path(__file__).resolve())
    git_dir = _git_dir(checkout) if checkout is not None else None
    if git_dir is None:
        return None
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head.startswith("ref: "):
        return head[:12] or None
    ref = head.removeprefix("ref: ").strip()
    for base in (git_dir, _shared_git_dir(git_dir)):
        candidate = base / ref
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8").strip()[:12] or None
            except OSError:
                return None
    packed = _shared_git_dir(git_dir) / "packed-refs"
    try:
        lines = packed.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            return parts[0][:12]
    return None


def _package_version() -> str | None:
    """The distribution version this payload's code came from."""
    try:
        from mnemoseed_local import __version__

        return __version__
    except Exception:
        return None


@contextmanager
def face_build_commit() -> Iterator[dict[str, Any]]:
    """Every private-commit pair the face build logged inside the window.

    The driver prints one pair around every build it completes, so reading them
    back costs nothing and cannot disagree with what it printed. It also
    overwrites its published commit on every build, so the window keeps all of
    them and ``index_block`` publishes the pair that produced the published
    reading. A window that logged none is published as such, never as a silent
    pair of ``None``s.
    """
    capture: dict[str, Any] = {"pairs": []}

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            match = _COMMIT_PAIR.search(record.getMessage())
            if match is not None:
                capture["pairs"].append((_mib(match.group(1)), _mib(match.group(2))))

    target = logging.getLogger(_FACE_BUILD_LOGGER)
    handler = _Capture()
    previous_level = target.level
    target.addHandler(handler)
    target.setLevel(logging.INFO)
    try:
        yield capture
    finally:
        target.removeHandler(handler)
        target.setLevel(previous_level)


def change_seq_of(stores: Any) -> int | None:
    """The score store's change counter, or ``None`` when the store cannot say."""
    try:
        return int(stores.scores.change_seq())
    except Exception:
        return None


def fence_facts(driver: Any, *, rows: int, change_seq: int | None = None) -> dict[str, Any]:
    """The shape fence's readings, taken at one instant.

    Every field is the store's own answer: the two reads exist to be compared, so
    none of them may be a value this process remembered from another moment.
    """
    measure = driver.measure_maintenance()
    return {
        "rows": rows,
        "fragments": measure.live_fragments,
        "tombstones_served": measure.live_deleted_rows,
        "tombstones_all_files": measure.deleted_rows_all_files,
        "live_bytes": measure.live_bytes,
        "retained_versions": measure.retained_versions,
        "change_seq": change_seq,
    }


def shape_block(
    driver: Any, *, rows: int, pre: Mapping[str, Any] | None = None, change_seq: int | None = None
) -> dict[str, Any]:
    """Which store a payload measured, before and after the run.

    A report that does not say whether it measured one fragment or 1,661 is not
    comparable to any other report, and a shape read only at the end cannot show
    that the store stood still while it was measured. So the block publishes the
    reading taken before the run alongside the one taken after it, and names
    every fence fact that moved between the two.
    """
    post = fence_facts(driver, rows=rows, change_seq=change_seq)
    instrument = instrument_constants()
    fragments = post["fragments"]
    return {
        "rows": post["rows"],
        "dim": int(driver.dimensions),
        "fragments": fragments,
        "tombstones_served": post["tombstones_served"],
        "tombstones_all_files": post["tombstones_all_files"],
        "compacted": None if fragments is None else fragments == 1,
        "live_bytes": post["live_bytes"],
        "retained_versions": post["retained_versions"],
        "change_seq": post["change_seq"],
        "pre": None if pre is None else dict(pre),
        "changed_during_run": (
            None if pre is None else [name for name in _FENCE_FIELDS if pre.get(name) != post.get(name)]
        ),
        "instrument": instrument,
        "instrument_sha256": _constants_digest(instrument),
        "code_rev": code_rev(),
        "package_version": _package_version(),
    }


def _commit_pair_note(*, builds: int, matched: int | None) -> str:
    """Say which build the published pair belongs to, or why there is none."""
    if builds == 0:
        return "no face build landed inside the window: the commit reading before it is absent"
    if matched is None:
        plural = "" if builds == 1 else "s"
        return (
            f"the published commit matches none of the {builds} face build{plural} logged in the"
            " window: the pair is not one build's"
        )
    return f"the pair is the published build's: build {matched} of {builds} logged in the window"


def index_block(stores: Any, *, commit: Mapping[str, Any]) -> dict[str, Any]:
    """The band and identity the stores publish, with the one build they came from.

    The driver overwrites its published commit on every build, so a before/after
    pair belongs to one build only when its "after" reading is the published one;
    the log prints whole MiB, so the match allows that rounding. A window that
    logged no build, or whose published reading no logged build ended with, is
    published as an unmatched pair with its note and a warning: a marginal across
    two builds is not a marginal.
    """
    state = dict(stores.index_state)
    after = state.get("band_commit_mib")
    pairs = list(commit.get("pairs") or ())
    matched: int | None = None
    if after is not None:
        matched = next(
            (
                position
                for position, pair in reversed(list(enumerate(pairs, start=1)))
                if pair[1] is not None and abs(pair[1] - float(after)) <= _COMMIT_ROUNDING_MIB
            ),
            None,
        )
    before = None if matched is None else pairs[matched - 1][0]
    state["commit_builds"] = len(pairs)
    state["commit_pair_matched"] = matched is not None
    state["commit_pair_note"] = _commit_pair_note(builds=len(pairs), matched=matched)
    state["commit_before_mib"] = before
    state["marginal_commit_mib"] = (
        None if before is None or after is None else round(float(after) - before, 1)
    )
    if matched is None:
        logger.warning("the commit pair is not one build's: %s", state["commit_pair_note"])
    return state


# ---------------------------------------------------------------- parity mode

#: The probe count the parity comparison uses: every probe is one comparison.
_PARITY_PROBES = 120

#: The eval tree of the checkout this module ships inside (a linked worktree when
#: it is imported from one): the corpus copy source, never a home to measure.
_REPO_EVAL_TREE = Path(__file__).resolve().parents[3] / "eval"


def _checkout_root(start: Path) -> Path | None:
    """The nearest directory at or above ``start`` that holds a ``.git`` entry."""
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _linked_checkout_root(checkout: Path) -> Path | None:
    """The main checkout a linked worktree's ``.git`` file points at.

    ``.git`` is a directory in a main checkout and a file in a linked worktree,
    and that file holds a ``gitdir:`` pointer into the main checkout's
    ``.git/worktrees``. A pointer that does not name a worktree — an installed
    tree, a lookalike, an unreadable file — resolves to ``None``, and the caller
    keeps the single tree it already had rather than refusing everything.
    """
    marker = Path(checkout) / ".git"
    if not marker.is_file():
        return None
    try:
        text = marker.read_text(encoding="utf-8")
    except OSError:
        return None
    pointer = next(
        (line.split("gitdir:", 1)[1].strip() for line in text.splitlines() if "gitdir:" in line), None
    )
    if not pointer:
        return None
    gitdir = Path(pointer)
    if not gitdir.is_absolute():
        gitdir = (Path(checkout) / gitdir).resolve()
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
        return None
    return gitdir.parent.parent.parent


def repository_eval_trees() -> list[Path]:
    """Every ``eval`` tree this module's repository owns, as resolved paths.

    A linked worktree carries the repository's history without an ``eval``
    directory of its own, so a guard that only looked at the tree the module sits
    in would measure the main checkout's corpus through a path it never
    recognized. Both trees are refused; a tree whose checkout cannot be resolved
    contributes only itself.
    """
    anchor = Path(_REPO_EVAL_TREE)
    trees = [anchor.resolve()]
    checkout = _checkout_root(anchor.parent)
    linked = _linked_checkout_root(checkout) if checkout is not None else None
    if linked is not None:
        trees.append((linked / "eval").resolve())
    return trees


def refuse_repository_corpus(home: Path) -> Path:
    """Refuse a home inside the ``eval`` tree of this repository, in any checkout.

    The instruments rewrite the config of the home they measure, and the tree's
    corpus is the copy source every run starts from: measuring it would write into
    the baseline and publish numbers about a home that is not a copy.
    """
    resolved = Path(home).resolve()
    for eval_tree in repository_eval_trees():
        if resolved == eval_tree or resolved.is_relative_to(eval_tree):
            raise RuntimeError(
                f"refusing to measure {resolved}: it is inside the repository's own eval tree"
                f" ({eval_tree}), whose corpus is the copy source; copy the home out of the tree first"
            )
    return resolved


def refuse_unmeasurable_home(home: Path) -> Path:
    """Refuse the installed runtime and the repository's own corpus, before any write.

    Both refusals precede ``_write_config``: the write is what a wrong home would
    damage, so nothing may be resolved or written until the home is proven to be a
    copy.
    """
    return refuse_repository_corpus(refuse_installed_home(home))


@contextmanager
def _forced_scan(driver: Any) -> Iterator[None]:
    """Step 1 by the projection scan: the comparison's reference branch.

    The switch is an instance attribute on the driver, because the branch is
    chosen by ``_band_covers`` and the configuration surface carries no key for
    it. The band itself stays built, so the other pass reads the same face.
    """
    setattr(driver, "_band_covers", lambda admission: False)  # noqa: B010 - the switch
    try:
        yield
    finally:
        del driver.__dict__["_band_covers"]


def _hit_digest(hits: Sequence[Any]) -> str:
    """A byte-level fingerprint of one probe's hits: the id and the fused score.

    The payload belongs to this comparison while the unit instrument keeps the
    whole stamp, so the two are not comparable to each other by design; the
    serialization is what they share, and it rounds nothing.
    """
    payload = [[hit.chunk.chunk_id, hit.similarity] for hit in hits]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def parity_pass(driver: Any, embedded: Sequence[Any], chunk_filter: Any, *, forced: bool) -> list[list[Any]]:
    """One branch's hits, probe by probe, over the embeddings both passes share.

    The pass is store-level search only: ``MemoryService.recall`` records hits and
    served chunks, so a recall would move the weights the next pass reads and the
    two passes would compare different stores.
    """
    if not forced:
        return [driver.search(query.dense, query.sparse, chunk_filter, _TOP_K) for query in embedded]
    with _forced_scan(driver):
        return [driver.search(query.dense, query.sparse, chunk_filter, _TOP_K) for query in embedded]


def _gated_count(face: Any, ids: Sequence[str], dense: Any, rank: Any, weights: Any) -> int:
    """How many admitted rows clear the dynamic gate: the non-vacuity witness.

    It counts the gate the read path applies (step 3's join, step 4's comparison)
    rather than offering a second answer to it, so a probe whose hits are not
    ``min(top_k, this)`` is a read that lost or over-served the window.
    """
    import numpy

    scored = face.rank(list(ids), numpy.asarray(dense, dtype=numpy.float32))
    return sum(
        1
        for row, _ in scored
        if rank.admits(weights[row.chunk_id].decay_weight, explicit_pin=row.explicit_pin)
    )


def _first_id_divergence(banded: Sequence[str], scanned: Sequence[str]) -> dict[str, Any] | None:
    """Where the two admission lists leave each other, or ``None`` when they agree.

    The shared prefix is compared first, so a dropped id is reported at the index
    it went missing rather than at the end of the shorter list.
    """
    shared = min(len(banded), len(scanned))
    for index in range(shared):
        if banded[index] != scanned[index]:
            return {"index": index, "banded": banded[index], "scanned": scanned[index]}
    if len(banded) != len(scanned):
        return {
            "index": shared,
            "banded_ids": len(banded),
            "scanned_ids": len(scanned),
            "banded": list(banded[shared : shared + 3]),
            "scanned": list(scanned[shared : shared + 3]),
        }
    return None


def _first_hit_divergence(banded: Sequence[list[Any]], scanned: Sequence[list[Any]]) -> dict[str, Any] | None:
    """The first probe whose hits or probe count differ, with both sides' numbers.

    A count that differs is a divergence with a name, never a crash: the two
    passes have to answer the same number of probes with the same number of hits,
    and when they do not, which count moved is what the record has to say.
    """
    shared = min(len(banded), len(scanned))
    for index in range(shared):
        left, right = banded[index], scanned[index]
        if _hit_digest(left) == _hit_digest(right):
            continue
        return {
            "probe": index,
            "banded_sha256": _hit_digest(left),
            "scanned_sha256": _hit_digest(right),
            "banded_count": len(left),
            "scanned_count": len(right),
            "banded_hits": [hit.chunk.chunk_id for hit in left][:3],
            "scanned_hits": [hit.chunk.chunk_id for hit in right][:3],
            "banded_similarities": [hit.similarity for hit in left][:3],
            "scanned_similarities": [hit.similarity for hit in right][:3],
        }
    if len(banded) != len(scanned):
        return {
            "probe": shared,
            "banded_probes": len(banded),
            "scanned_probes": len(scanned),
            "banded_counts": [len(hits) for hits in banded[shared : shared + 3]],
            "scanned_counts": [len(hits) for hits in scanned[shared : shared + 3]],
        }
    return None


def run_parity(home: Path, *, queries: int = _PARITY_PROBES) -> dict[str, Any]:
    """Compare the two admission branches over one corpus copy and return the record."""
    home = refuse_unmeasurable_home(home)
    _write_config(home, RECALL_PATH_SPLIT)
    previous = pin_config_home(home)
    try:
        return _parity_pinned(home, queries=queries)
    finally:
        restore_config_home(previous)


def _parity_pinned(home: Path, *, queries: int) -> dict[str, Any]:
    """The comparison itself, with the config home already pinned to ``home``."""
    from mnemoseed_local.storage.factory import build_stores

    config = config_module.load_config()
    resolved_uri = require_isolated(config, home)
    stores = build_stores(config)
    scores = stores.vector.inner._scores  # type: ignore[attr-defined]  # noqa: SLF001
    if scores is None:
        raise RuntimeError("the read path ranks on a score store and this home has none")
    try:
        return _compare(stores, resolved_uri, home, queries=queries)
    finally:
        # The score store owns the in-process copy and its pooled connections; the
        # vector driver's close is an async no-op that owns no handle here.
        scores.close()


def _compare(stores: Any, resolved_uri: Path, home: Path, *, queries: int) -> dict[str, Any]:
    """One comparison pass pair over the built stores."""
    from mnemoseed_local.storage.ports import ChunkFilter, DynamicRank, StaticAdmission

    driver = stores.vector.inner  # type: ignore[attr-defined]
    scores = driver._scores  # type: ignore[attr-defined]
    rows = int(driver._table.count_rows())  # type: ignore[attr-defined]
    corpus = {
        "rows": rows,
        "table_version": int(driver._table.version),  # type: ignore[attr-defined]
        "vector_schema_version": driver.vector_schema_version,
        "score_columns_present": list(driver.score_columns_present),
        "score_rows": int(scores.count()),
        "seed_state": scores.seed_state,
    }
    print(f"parity home={home} vector={resolved_uri} corpus={corpus}", file=sys.stderr)
    if rows <= 0:
        raise RuntimeError(f"refusing to compare: {resolved_uri} holds no rows")
    if corpus["score_columns_present"]:
        raise RuntimeError(f"{resolved_uri} is not the rebuilt shape: {corpus['score_columns_present']}")

    pre = fence_facts(driver, rows=rows, change_seq=change_seq_of(stores))
    started = time.perf_counter()
    with face_build_commit() as commit:
        driver.select_recall_path(RECALL_PATH_SPLIT)
    face = driver.face
    if face is None:
        raise RuntimeError(f"the exact scan has no vector face on {home}: there is nothing to compare")
    probes = select_probes(stores, queries)
    if len(probes) != queries:
        raise RuntimeError(
            f"the probe set is short: {len(probes)} of the {queries} probes the comparison uses"
            " (select_probes returns fewer when the first pages hold fewer long chunks)"
        )
    # Embedded once: both passes rank the same vectors, so an embedding difference
    # cannot enter the comparison.
    embedded = [stores.embed.embed(probe) for probe in probes]
    chunk_filter = ChunkFilter(
        profile_id="default",
        min_decay=_MIN_DECAY,
        pin_min_decay=_PIN_MIN_DECAY,
        consolidated=False,
    )
    admission = StaticAdmission.from_filter(chunk_filter)

    failures_before = int(driver._band_failures)  # type: ignore[attr-defined]  # noqa: SLF001
    forced_began = time.perf_counter()
    scanned_ids = driver._admitted_ids(admission)  # type: ignore[attr-defined]
    forced = parity_pass(driver, embedded, chunk_filter, forced=True)
    forced_s = round(time.perf_counter() - forced_began, 3)

    # The branch the banded pass will take, read with no override in force.
    coverable = bool(driver._band_covers(admission))  # type: ignore[attr-defined]  # noqa: SLF001
    banded_began = time.perf_counter()
    banded_ids = [row.chunk_id for row in face.select(admission)]
    banded = parity_pass(driver, embedded, chunk_filter, forced=False)
    banded_s = round(time.perf_counter() - banded_began, 3)
    failures_after = int(driver._band_failures)  # type: ignore[attr-defined]  # noqa: SLF001

    if not coverable:
        raise RuntimeError(
            "the band does not cover this admission, so both passes walk the scan:"
            " the comparison would compare the scan with itself"
        )
    if failures_after != failures_before:
        raise RuntimeError(
            f"the band recorded {failures_after - failures_before} failure(s) during the comparison:"
            " a pass that fell back to the scan is not the band's answer"
        )
    if not scanned_ids:
        raise RuntimeError(f"the admission set is empty on {resolved_uri}: the comparison would be vacuous")

    digests = [_hit_digest(hits) for hits in banded]
    id_divergence = _first_id_divergence(banded_ids, scanned_ids)
    hit_divergence = _first_hit_divergence(banded, forced)
    failures: list[str] = []
    attribution: str | None = None
    if id_divergence is not None:
        # The hit difference is this one's consequence: steps 2-6 are shared, so
        # the two are not separate failures.
        failures.append(f"assertion 1: the admission lists differ at index {id_divergence['index']}")
        attribution = "the hits are not counted a second time; the admission list is the difference"
    elif hit_divergence is not None:
        failures.append(f"assertion 2: the hits differ at probe {hit_divergence['probe']}")

    def record(gated: list[int] | None) -> dict[str, Any]:
        """The record; the gate counts are filled in once the comparison holds."""
        return {
            "kind": "read-path-parity",
            "home": str(home),
            "vector_uri": str(resolved_uri),
            "rows": rows,
            "table_version": corpus["table_version"],
            "corpus": corpus,
            "probes": len(probes),
            "probes_requested": queries,
            "top_k": _TOP_K,
            "admitted_ids": len(scanned_ids),
            "admission": {
                "banded": len(banded_ids),
                "scanned": len(scanned_ids),
                "agrees": id_divergence is None,
                "first_divergence": id_divergence,
            },
            "hits": {
                "min": min(len(hits) for hits in banded),
                "max": max(len(hits) for hits in banded),
                "gated_min": min(gated) if gated is not None else None,
                "gated_max": max(gated) if gated is not None else None,
            },
            "digest": {
                "aggregate_sha256": hashlib.sha256("\n".join(digests).encode("utf-8")).hexdigest(),
                "per_probe": digests,
                "first_divergence": hit_divergence,
            },
            "cost_s": {
                "forced": forced_s,
                "banded": banded_s,
                "total": round(time.perf_counter() - started, 3),
            },
            "branch": {
                "forced_step_1": "projection scan: _band_covers overridden to False for the pass",
                "banded_step_1": "band: face.select covered this admission",
                "admission_coverable": coverable,
                "band_failures_before": failures_before,
                "band_failures_after": failures_after,
            },
            "parity": {"ok": not failures, "failures": failures, "attribution": attribution},
            "notes": [
                "assertion 1 is the load-bearing one: the admitted id list, element for element and in order",
                "assertion 2 is a wiring witness, not a second witness: both branches share steps 2-6,"
                " so an equal id list entails equal hits",
                "both passes read the store only: no recall, so no hit or served record moves the weights",
            ],
        }

    def described(payload: dict[str, Any]) -> dict[str, Any]:
        """The payload with the store it came from: a number without it is not valid."""
        payload["shape"] = shape_block(driver, rows=rows, pre=pre, change_seq=change_seq_of(stores))
        payload["index"] = index_block(stores, commit=commit)
        return payload

    if failures:
        # Reported before the gate counts: an admission difference explains a hit
        # count that moved, and the divergence is the answer that has to carry it.
        print(json.dumps(described(record(gated=None)), indent=2), file=sys.stderr)
        raise RuntimeError("parity failed: " + "; ".join(failures))

    rank = DynamicRank.from_filter(chunk_filter)
    weights = scores.get_many(scanned_ids)
    if len(weights) != len(scanned_ids):
        missing = len(scanned_ids) - len(weights)
        raise RuntimeError(
            f"the score store covers {len(weights)} of {len(scanned_ids)} admitted rows"
            f" ({missing} missing): the comparison needs every row"
        )
    gated = [_gated_count(face, scanned_ids, query.dense, rank, weights) for query in embedded]
    for index, admitted in enumerate(gated):
        expected = min(_TOP_K, admitted)
        if expected < 1 or len(banded[index]) != expected:
            raise RuntimeError(
                f"probe {index}: {len(banded[index])} hits against min({_TOP_K}, {admitted})"
                " admitted by the gate"
            )
    return described(record(gated))


def run(home: Path, *, queries: int, repeats: int) -> dict[str, Any]:
    """Measure the read path over one corpus copy and return the report."""
    home = refuse_unmeasurable_home(home)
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

    pre = fence_facts(driver, rows=rows, change_seq=change_seq_of(stores))
    started = time.perf_counter()
    with face_build_commit() as commit:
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

    # The blocks are read before the stores close: they are what this payload's
    # numbers belong to, and a closed score store cannot answer its lag.
    report["shape"] = shape_block(driver, rows=rows, pre=pre, change_seq=change_seq_of(stores))
    report["index"] = index_block(stores, commit=commit)
    service.close()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, help="a disposable copy of a corpus home")
    parser.add_argument("--queries", type=int, default=24)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out", default=None, help="write the JSON report here")
    parser.add_argument(
        "--parity",
        action="store_true",
        help="compare the two admission branches over the probes instead of timing the read path",
    )
    parser.add_argument("--parity-queries", type=int, default=_PARITY_PROBES)
    args = parser.parse_args(argv)

    home = Path(args.home).resolve()
    # Both modes write the home's config, so both are refused before anything does.
    home = refuse_unmeasurable_home(home)
    if not (home / "chunks.lance").is_dir():
        parser.error(f"{home} carries no chunks.lance")
    report = (
        run_parity(home, queries=args.parity_queries)
        if args.parity
        else run(home, queries=args.queries, repeats=args.repeats)
    )
    text = json.dumps(report, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The read-path harness must measure the home it is given, and nothing else.

The config module resolves its home at *import* time, so a harness that sets the
environment after importing it measures — and seeds — the installed runtime
instead of the corpus copy it was pointed at. That failure mode published
numbers about the wrong corpus and wrote into a directory development never
touches, so it is pinned here at both ends: the resolution, and the guard that
refuses a store outside the given home.

The parity mode compares the two admission branches over one corpus copy, so its
own contract is pinned here too: the probe set is not allowed to be short, the
band is never allowed to hide a vacuous pass, and each pass has to reach the
branch it claims.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from test_eval_read_path_stages import _DIM, _ROWS, _boot, _filter, _stamp

import mnemoseed_local.config as config_module
from mnemoseed_local.eval import read_path_parity as parity
from mnemoseed_local.eval import read_path_stages as stages
from mnemoseed_local.storage import vector_face
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.ports import SearchHit
from mnemoseed_local.storage.score_store import ScoreUpdate

_VECTOR_TEMPLATE = """preset = "embedded"
[storage.vector]
uri = "{uri}"
dimensions = 8
[storage.graph]
path = "{base}/graph.db"
[storage.meta]
path = "{base}/meta.db"
[storage.embed]
driver = "synthetic"
dimension = 8
"""


@pytest.fixture(autouse=True)
def _restore_config_home(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The harness pins process-wide config state; no test may leak it.

    A leaked home points every later test (and every child process) at a temp
    directory that no longer exists.
    """
    monkeypatch.setattr(config_module, "CONFIG_DIR", config_module.CONFIG_DIR)
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_module.CONFIG_PATH)
    environment = os.environ.get("MNEMOSEED_LOCAL_HOME")
    yield
    if environment is None:
        os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
    else:
        os.environ["MNEMOSEED_LOCAL_HOME"] = environment


def _home(base: Path, *, uri: Path) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "config.toml").write_text(
        _VECTOR_TEMPLATE.format(uri=uri.as_posix(), base=base.as_posix()), encoding="utf-8"
    )
    return base


def test_the_harness_loads_the_given_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path / "home", uri=tmp_path / "home" / "chunks.lance")
    # Snapshot the process-wide resolution so this test cannot leak it.
    monkeypatch.setattr(config_module, "CONFIG_DIR", config_module.CONFIG_DIR)
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_module.CONFIG_PATH)

    config = parity.load_home_config(home)

    spec = config.layer_instances("vector")["main"]
    assert Path(spec.params["uri"]).resolve().is_relative_to(home.resolve())
    assert config_module.CONFIG_PATH == home / "config.toml"
    assert config_module.CONFIG_DIR == home


def test_the_isolation_guard_refuses_a_store_outside_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path / "home", uri=tmp_path / "elsewhere" / "chunks.lance")
    monkeypatch.setattr(config_module, "CONFIG_DIR", config_module.CONFIG_DIR)
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_module.CONFIG_PATH)
    config = parity.load_home_config(home)

    with pytest.raises(RuntimeError, match="outside the given home"):
        parity.require_isolated(config, home)


def test_a_resolution_that_ignores_the_home_aborts_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defect this pins: a loader that resolves somewhere else.

    ``--home`` is only honoured if the loader reads it; the guard has to catch
    the case where it silently resolved another home, before anything is
    measured or seeded.
    """
    home = _home(tmp_path / "home", uri=tmp_path / "home" / "chunks.lance")
    decoy = _home(tmp_path / "installed", uri=tmp_path / "installed" / "chunks.lance")
    decoy_config = config_module.load_config(decoy / "config.toml")
    monkeypatch.setattr(config_module, "load_config", lambda *args, **kwargs: decoy_config)

    with pytest.raises(RuntimeError, match="outside the given home"):
        parity.run(home, queries=1, repeats=1)


def test_a_run_leaves_the_process_home_as_it_found_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A harness is a guest: pinning the home must not outlive the run."""
    home = _home(tmp_path / "home", uri=tmp_path / "home" / "chunks.lance")
    decoy = _home(tmp_path / "installed", uri=tmp_path / "installed" / "chunks.lance")
    decoy_config = config_module.load_config(decoy / "config.toml")
    monkeypatch.setattr(config_module, "CONFIG_DIR", decoy)
    monkeypatch.setattr(config_module, "CONFIG_PATH", decoy / "config.toml")
    monkeypatch.setattr(config_module, "load_config", lambda *args, **kwargs: decoy_config)

    with pytest.raises(RuntimeError):
        parity.run(home, queries=1, repeats=1)

    assert config_module.CONFIG_DIR == decoy
    assert config_module.CONFIG_PATH == decoy / "config.toml"


# ------------------------------------------------------------------- parity


def _shield_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the fixture's own config: the parity entry rewrites a corpus home's."""
    monkeypatch.setattr(parity, "_write_config", lambda home, path: None)


def test_a_home_under_the_repository_eval_tree_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tree's own corpus is the copy source, never the home measured."""
    eval_tree = tmp_path / "eval"
    home = eval_tree / "corpus-baseline-home"
    home.mkdir(parents=True)
    monkeypatch.setattr(parity, "_REPO_EVAL_TREE", eval_tree)

    with pytest.raises(RuntimeError, match="repository's own eval tree"):
        parity.refuse_repository_corpus(home)
    with pytest.raises(RuntimeError, match="repository's own eval tree"):
        parity.refuse_repository_corpus(eval_tree)

    assert parity.refuse_repository_corpus(tmp_path / "copy") == (tmp_path / "copy").resolve()


def test_the_tree_corpus_is_refused_before_its_config_is_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal has to happen before the write it protects."""
    written: list[Path] = []
    monkeypatch.setattr(parity, "_REPO_EVAL_TREE", tmp_path / "eval")
    monkeypatch.setattr(parity, "_write_config", lambda home, path: written.append(home))
    home = tmp_path / "eval" / "corpus-baseline-home"
    home.mkdir(parents=True)

    with pytest.raises(RuntimeError, match="repository's own eval tree"):
        parity.run_parity(home, queries=1)

    assert written == []


# ------------------------------------------------- the guard from a worktree


def _linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A synthetic main checkout, its worktree metadata, and the linked worktree."""
    main = tmp_path / "mnemoseed-local"
    gitdir = main / ".git" / "worktrees" / "batch"
    gitdir.mkdir(parents=True)
    worktree = tmp_path / "worktree"
    (worktree / "eval").mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {gitdir.as_posix()}\n", encoding="utf-8")
    return worktree, main


def test_a_linked_worktree_refuses_the_main_checkout_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worktree carries no ``eval`` tree of its own; the corpus is the main one's."""
    worktree, main = _linked_worktree(tmp_path)
    monkeypatch.setattr(parity, "_REPO_EVAL_TREE", worktree / "eval")

    trees = parity.repository_eval_trees()

    assert trees == [(worktree / "eval").resolve(), (main / "eval").resolve()]
    with pytest.raises(RuntimeError, match="repository's own eval tree"):
        parity.refuse_repository_corpus(main / "eval" / "corpus-baseline-home")
    with pytest.raises(RuntimeError, match="repository's own eval tree"):
        parity.refuse_repository_corpus(worktree / "eval" / "corpus-baseline-home")
    assert parity.refuse_repository_corpus(tmp_path / "copy") == (tmp_path / "copy").resolve()


def test_a_pointer_that_names_no_worktree_falls_back_to_one_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pointer the resolver cannot trust must not turn into a refusal of everything."""
    worktree, _ = _linked_worktree(tmp_path)
    (worktree / ".git").write_text("gitdir: /elsewhere/not-a-worktree\n", encoding="utf-8")
    monkeypatch.setattr(parity, "_REPO_EVAL_TREE", worktree / "eval")

    assert parity.repository_eval_trees() == [(worktree / "eval").resolve()]
    assert parity.refuse_repository_corpus(tmp_path / "copy") == (tmp_path / "copy").resolve()


def test_the_main_checkout_corpus_is_refused_from_this_checkout() -> None:
    """The live guard, against the checkout this module is imported from."""
    checkout = parity._REPO_EVAL_TREE.parent
    marker = checkout / ".git"
    if not marker.is_file():
        pytest.skip("this checkout is not a linked worktree")
    gitdir = Path(marker.read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
    main = gitdir.parent.parent.parent

    assert (main / "eval").resolve() in parity.repository_eval_trees()
    with pytest.raises(RuntimeError, match="repository's own eval tree"):
        parity.refuse_repository_corpus(main / "eval" / "corpus-baseline-home")


def test_the_default_mode_refuses_the_tree_corpus_before_its_config_is_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cost mode writes a config too, so it is refused by the same guard."""
    written: list[Path] = []
    monkeypatch.setattr(parity, "_REPO_EVAL_TREE", tmp_path / "eval")
    monkeypatch.setattr(parity, "_write_config", lambda home, path: written.append(home))
    home = tmp_path / "eval" / "corpus-baseline-home"
    home.mkdir(parents=True)

    with pytest.raises(RuntimeError, match="repository's own eval tree"):
        parity.run(home, queries=1, repeats=1)

    assert written == []


def test_the_command_line_refuses_the_tree_corpus_in_both_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every entry the harness exposes goes through the same refusal."""
    monkeypatch.setattr(parity, "_REPO_EVAL_TREE", tmp_path / "eval")
    home = tmp_path / "eval" / "corpus-baseline-home"
    (home / "chunks.lance").mkdir(parents=True)

    for argv in (["--home", str(home)], ["--home", str(home), "--parity"]):
        with pytest.raises(RuntimeError, match="repository's own eval tree"):
            parity.main(argv)


def test_a_copy_outside_the_tree_still_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard refuses the baseline, never a legitimate copy."""
    monkeypatch.setattr(
        parity, "_run_pinned", lambda home, *, queries, repeats: {"home": str(home), "ran": True}
    )
    home = tmp_path / "copy"
    home.mkdir()

    assert parity.run(home, queries=1, repeats=1) == {"home": str(home.resolve()), "ran": True}


def test_the_hit_digest_is_the_id_and_the_score_serialized() -> None:
    """The two instruments must fingerprint the same way (the payload may differ)."""
    hits = [SearchHit(chunk=_stamp("c1"), similarity=0.5)]

    assert parity._hit_digest(hits) == "e285fa650b4a4f1da436e626d65c78c948880b8c8fcff262bb50fe7b126784c4"
    # An id or a score that moves has to move the digest: nothing is rounded away.
    assert parity._hit_digest([SearchHit(chunk=_stamp("c2"), similarity=0.5)]) != parity._hit_digest(hits)
    assert parity._hit_digest([]) == "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"


def test_the_parity_record_compares_both_branches_over_the_same_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The instrument's own claim: same ids, same order, same hits, one probe set."""
    _boot(tmp_path, monkeypatch, padded=True)
    _shield_config(monkeypatch)

    record = parity.run_parity(tmp_path, queries=3)
    assert record["probes"] == 3
    assert record["probes_requested"] == 3
    assert record["admission"]["banded"] == record["admission"]["scanned"] == 6
    assert record["admission"]["agrees"] is True
    assert record["admission"]["first_divergence"] is None
    assert record["digest"]["first_divergence"] is None
    assert len(record["digest"]["per_probe"]) == 3
    assert (
        record["digest"]["aggregate_sha256"]
        == hashlib.sha256("\n".join(record["digest"]["per_probe"]).encode("utf-8")).hexdigest()
    )
    assert record["hits"]["min"] == record["hits"]["max"] == 6
    assert record["hits"]["gated_min"] == record["hits"]["gated_max"] == 6
    assert record["parity"] == {"ok": True, "failures": [], "attribution": None}
    assert record["corpus"]["score_columns_present"] == []
    assert record["branch"]["admission_coverable"] is True
    assert "band" in record["branch"]["banded_step_1"]
    assert "scan" in record["branch"]["forced_step_1"]
    assert record["branch"]["band_failures_before"] == record["branch"]["band_failures_after"] == 0


def test_a_short_probe_set_is_refused_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``select_probes`` returns fewer silently; a short set would compare nothing."""
    _boot(tmp_path, monkeypatch)
    _shield_config(monkeypatch)

    with pytest.raises(RuntimeError, match="probe set is short"):
        parity.run_parity(tmp_path, queries=3)


def test_the_forced_pass_scans_and_the_banded_pass_bands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each pass has to reach the branch it is named for, or the comparison is empty.

    The stage record's ``counts["banded"]`` cannot witness this: it re-reads the
    predicate after the pass, so under the forced override it is false by
    construction.
    """
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    face = driver.face
    assert face is not None
    embedded = [stores.embed.embed("body of c1"), stores.embed.embed("body of c3")]  # type: ignore[attr-defined]
    calls = {"scanned": 0, "banded": 0}
    real_scanned = driver._admitted_ids  # noqa: SLF001 - the production branch
    real_banded = face.select

    def scanned(admission: object) -> list[str]:
        calls["scanned"] += 1
        return real_scanned(admission)  # type: ignore[arg-type]

    def banded(admission: object) -> list[object]:
        calls["banded"] += 1
        return real_banded(admission)  # type: ignore[arg-type]

    monkeypatch.setattr(driver, "_admitted_ids", scanned)
    monkeypatch.setattr(face, "select", banded)

    forced = parity.parity_pass(driver, embedded, _filter(), forced=True)
    assert calls == {"scanned": 2, "banded": 0}

    calls.update(scanned=0, banded=0)
    banded_hits = parity.parity_pass(driver, embedded, _filter(), forced=False)
    assert calls == {"scanned": 0, "banded": 2}

    assert [parity._hit_digest(hits) for hits in forced] == [parity._hit_digest(hits) for hits in banded_hits]


# ------------------------------------------------------- the comparison's red


def _patch_band(monkeypatch: pytest.MonkeyPatch, replace: Callable[[list[Any]], list[Any]]) -> None:
    """Answer step 1 with ``replace`` of the band's own rows, for every face."""
    real = vector_face.VectorFace.select

    def answer(self: Any, admission: Any) -> list[Any]:
        return replace(list(real(self, admission)))

    monkeypatch.setattr(vector_face.VectorFace, "select", answer)


def test_a_reversed_banded_answer_is_the_named_admission_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The load-bearing assertion has to be able to say no.

    A band that answered in the wrong order is the case the comparison exists for;
    without this, ``banded_ids = list(scanned_ids)`` would pass the whole suite.
    """
    _boot(tmp_path, monkeypatch, padded=True)
    _shield_config(monkeypatch)
    _patch_band(monkeypatch, lambda rows: list(reversed(rows)))

    with pytest.raises(RuntimeError, match="assertion 1: the admission lists differ at index 0"):
        parity.run_parity(tmp_path, queries=3)


def test_a_dropped_mid_list_id_is_the_named_admission_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-prefix difference is the case an index-0-only comparison would miss."""
    _boot(tmp_path, monkeypatch, padded=True)
    _shield_config(monkeypatch)
    _patch_band(monkeypatch, lambda rows: rows[:2] + rows[3:])

    with pytest.raises(RuntimeError, match="assertion 1: the admission lists differ at index 2"):
        parity.run_parity(tmp_path, queries=3)


def test_a_hit_count_difference_is_a_named_divergence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A count that moves is reported by name, and never crashes the comparison."""
    _boot(tmp_path, monkeypatch, padded=True)
    _shield_config(monkeypatch)
    real = parity.parity_pass

    def truncated(driver: Any, embedded: Any, chunk_filter: Any, *, forced: bool) -> list[list[Any]]:
        hits = real(driver, embedded, chunk_filter, forced=forced)
        return [list(one)[:-1] for one in hits] if forced else hits

    monkeypatch.setattr(parity, "parity_pass", truncated)

    with pytest.raises(RuntimeError, match="assertion 2: the hits differ at probe 0"):
        parity.run_parity(tmp_path, queries=3)


def test_the_divergence_finders_report_a_count_difference() -> None:
    """Both finders answer with a divergence dict; neither raises on a count."""
    one = [SearchHit(chunk=_stamp("c1"), similarity=0.5)]
    two = [*one, SearchHit(chunk=_stamp("c2"), similarity=0.4)]

    inside = parity._first_hit_divergence([two], [one])
    assert inside is not None
    assert inside["probe"] == 0
    assert (inside["banded_count"], inside["scanned_count"]) == (2, 1)

    probes = parity._first_hit_divergence([one], [one, one])
    assert probes is not None
    assert probes["probe"] == 1
    assert (probes["banded_probes"], probes["scanned_probes"]) == (1, 2)

    short = parity._first_id_divergence(["a", "b"], ["a"])
    assert short is not None
    assert (short["index"], short["banded_ids"], short["scanned_ids"]) == (1, 2, 1)

    assert parity._first_hit_divergence([one], [one]) is None
    assert parity._first_id_divergence(["a", "b"], ["a", "b"]) is None


def test_a_band_that_cannot_cover_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two scans compared with each other is not the band's answer."""
    _boot(tmp_path, monkeypatch, padded=True)
    _shield_config(monkeypatch)
    monkeypatch.setattr(LanceDbEmbeddedStore, "_band_covers", lambda self, admission: False)

    with pytest.raises(RuntimeError, match="compare the scan with itself"):
        parity.run_parity(tmp_path, queries=3)


def test_a_band_failure_during_the_banded_pass_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A band that fell back to the scan mid-comparison is not the band's answer either."""
    _boot(tmp_path, monkeypatch, padded=True)
    _shield_config(monkeypatch)
    real = vector_face.VectorFace.select
    answers: list[int] = []

    def failing(self: Any, admission: Any) -> list[Any]:
        answers.append(1)
        if len(answers) > 1:
            raise RuntimeError("simulated band failure")
        return list(real(self, admission))

    monkeypatch.setattr(vector_face.VectorFace, "select", failing)

    with pytest.raises(RuntimeError, match="fell back to the scan"):
        parity.run_parity(tmp_path, queries=3)


# ------------------------------------------------------- the report blocks

#: What a payload publishes about the store it measured, in its order.
_SHAPE_KEYS = (
    "rows",
    "dim",
    "fragments",
    "tombstones_served",
    "tombstones_all_files",
    "compacted",
    "live_bytes",
    "retained_versions",
    "change_seq",
    "pre",
    "changed_during_run",
    "instrument",
    "instrument_sha256",
    "code_rev",
    "package_version",
)

#: What a payload publishes about the band, in its order.
_INDEX_KEYS = (
    "path",
    "identity",
    "band_rows",
    "band_bytes",
    "band_build_us_per_row",
    "band_built_at",
    "band_commit_mib",
    "change_seq_lag",
    "commit_builds",
    "commit_pair_matched",
    "commit_pair_note",
    "commit_before_mib",
    "marginal_commit_mib",
)


class _NoRows:
    """A seed source with nothing to copy: it completes a store, and adds no row."""

    def read_score_page(self, offset: int, limit: int) -> Sequence[Mapping[str, Any]]:
        return []


class _FakeStores:
    """A store stack whose only job is to answer the band's published block."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.index_state = state


def _payload_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, complete: bool) -> Path:
    """A tiny home both instruments can measure, with the fixture's own config."""
    stores = _boot(tmp_path, monkeypatch, padded=True)
    if complete:
        stores.scores.seed(_NoRows())  # type: ignore[arg-type]
    stores.scores.close()
    monkeypatch.setattr(parity, "_write_config", lambda home, path: None)
    monkeypatch.setattr(stages, "_write_config", lambda home, path: None)
    return tmp_path


def _assert_blocks(payload: dict[str, Any], *, rows: int) -> None:
    """The payload's shape and band blocks, checked as R27 reads them."""
    shape = payload["shape"]
    index = payload["index"]
    assert [name for name in _SHAPE_KEYS if name not in shape] == []
    assert [name for name in _INDEX_KEYS if name not in index] == []
    assert shape["rows"] == rows == payload["rows"]
    assert shape["dim"] == _DIM
    assert shape["compacted"] == (shape["fragments"] == 1)
    assert shape["pre"]["rows"] == rows
    assert shape["changed_during_run"] == []
    assert shape["change_seq"] == shape["pre"]["change_seq"]
    assert index["band_rows"] == rows
    assert index["commit_builds"] == 1
    assert index["commit_pair_matched"] is True
    assert index["commit_before_mib"] is not None
    assert index["marginal_commit_mib"] == round(index["band_commit_mib"] - index["commit_before_mib"], 1)
    # The fingerprint has to be recomputable from the payload it is published in.
    assert (
        shape["instrument_sha256"]
        == hashlib.sha256(
            json.dumps(shape["instrument"], sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]
    )
    assert shape["code_rev"] is None or re.fullmatch(r"[0-9a-f]{12}", shape["code_rev"])


def test_the_cost_payload_publishes_the_shape_the_band_and_the_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every number in this payload has to name the store and the band it belongs to."""
    home = _payload_home(tmp_path, monkeypatch, complete=False)

    payload = parity.run(home, queries=1, repeats=1)

    _assert_blocks(payload, rows=_ROWS)


def test_the_stage_payload_publishes_the_same_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The decomposition is the payload the record transcribes, so it carries them too."""
    home = _payload_home(tmp_path, monkeypatch, complete=True)

    record = stages.run(home, queries=1, repeats=1)

    _assert_blocks(record, rows=_ROWS)


def test_the_parity_payload_publishes_the_same_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R32.1: a payload that cannot say which store it compared is not valid."""
    _boot(tmp_path, monkeypatch, padded=True)
    _shield_config(monkeypatch)

    record = parity.run_parity(tmp_path, queries=3)

    _assert_blocks(record, rows=_ROWS)


def test_the_commit_pair_is_one_build_and_a_second_build_never_pairs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The two-build probe: the published reading is the last build's, so the pair is too.

    The driver overwrites its published commit on every build, and the log prints
    MiB whole, so a pair only belongs to the published reading when its "after"
    reading is that one. Taking the first pair publishes a marginal across two
    builds (255.2 where the last build's own marginal is 111.2).
    """
    stores = _FakeStores({"path": "split", "band_commit_mib": 1061.2, "band_rows": 12})
    two = {"pairs": [(806.0, 909.0), (950.0, 1061.0)]}

    with caplog.at_level("WARNING", logger="mnemoseed_local.eval.read_path_parity"):
        index = parity.index_block(stores, commit=two)

    assert index["commit_builds"] == 2
    assert index["commit_pair_matched"] is True
    assert index["commit_before_mib"] == 950.0
    assert index["marginal_commit_mib"] == 111.2
    assert index["marginal_commit_mib"] != round(1061.2 - 806.0, 1)
    assert caplog.records == []


def test_a_published_commit_no_build_matches_is_named_not_silent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A pair across two builds must never be published, and the gap is disclosed."""
    stores = _FakeStores({"path": "split", "band_commit_mib": 1200.0, "band_rows": 12})

    with caplog.at_level("WARNING", logger="mnemoseed_local.eval.read_path_parity"):
        index = parity.index_block(stores, commit={"pairs": [(806.0, 909.0)]})

    assert index["commit_pair_matched"] is False
    assert index["commit_before_mib"] is None
    assert index["marginal_commit_mib"] is None
    assert "none of the 1 face build" in str(index["commit_pair_note"])
    assert any("commit pair" in record.message for record in caplog.records)


def test_a_window_that_logged_no_build_says_so(caplog: pytest.LogCaptureFixture) -> None:
    """No build inside the window is a disclosure, never a silent ``None`` pair."""
    stores = _FakeStores({"path": "split", "band_commit_mib": 908.6, "band_rows": 12})

    with caplog.at_level("WARNING", logger="mnemoseed_local.eval.read_path_parity"):
        index = parity.index_block(stores, commit={"pairs": []})

    assert index["commit_builds"] == 0
    assert index["commit_pair_matched"] is False
    assert index["commit_before_mib"] is None
    assert index["marginal_commit_mib"] is None
    assert "no face build landed inside the window" in str(index["commit_pair_note"])
    assert any("commit pair" in record.message for record in caplog.records)


def test_the_shape_block_flips_to_compacted_after_a_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``compacted`` is read from the store, not asserted by the run."""
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]

    before = parity.shape_block(driver, rows=_ROWS)
    assert before["fragments"] == _ROWS  # one fragment per commit
    assert before["compacted"] is False

    driver._table.optimize()  # noqa: SLF001 - the compaction the record describes
    driver._table = driver._db.open_table(driver.table_name)  # noqa: SLF001

    after = parity.shape_block(driver, rows=_ROWS)
    assert after["fragments"] == 1
    assert after["compacted"] is True
    assert after["pre"] is None  # nothing to compare a lone reading with


def test_the_fence_names_a_shape_that_compacted_during_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defect this pins: a store read only at the end hides a mid-run compaction."""
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    pre = parity.fence_facts(driver, rows=_ROWS, change_seq=parity.change_seq_of(stores))
    assert pre["fragments"] == _ROWS

    driver._table.optimize()  # noqa: SLF001 - maintenance under a running measurement
    driver._table = driver._db.open_table(driver.table_name)  # noqa: SLF001

    block = parity.shape_block(driver, rows=_ROWS, pre=pre)

    assert block["compacted"] is True
    assert block["pre"]["fragments"] == _ROWS
    assert {"fragments", "live_bytes"} <= set(block["changed_during_run"])
    assert "rows" not in block["changed_during_run"]


def test_the_shape_block_names_the_scope_of_each_tombstone_figure(tmp_path: Path) -> None:
    """The served count and the on-disk count are different answers, both published.

    A deletion file outlives the rows it describes: after the rewrite nothing
    serves the tombstone, while the replaced file stays in the directory. One
    number without its scope reads as a contradiction between two records of the
    same store.
    """
    store = LanceDbEmbeddedStore(uri=tmp_path / "chunks.lance", dimensions=_DIM)
    vectors = []
    for index in range(2):
        vector = [0.0] * _DIM
        vector[index] = 1.0
        vectors.append(vector)
    store.upsert_chunks([(_stamp(f"c{index}"), vectors[index], None) for index in range(2)])
    store.delete_chunk("c1")

    before = parity.shape_block(store, rows=1)
    assert before["tombstones_served"] == 1, "the fragment still serves c0"
    assert before["tombstones_all_files"] == 1

    store._table.optimize()  # noqa: SLF001 - the compaction under measurement
    store._table = store._db.open_table(store.table_name)  # noqa: SLF001

    after = parity.shape_block(store, rows=1)
    assert after["tombstones_served"] == 0, "the rewrite materialises the deletion"
    assert after["tombstones_all_files"] == 1, "and leaves the replaced file on disk"


def test_the_fence_names_a_score_write_during_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The score counter is the fence's other half: a weight write moves it."""
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    pre = parity.fence_facts(driver, rows=_ROWS, change_seq=parity.change_seq_of(stores))

    stores.scores.record_new([ScoreUpdate(chunk_id="c9", decay_weight=1.0, last_reinforced=1.0)])

    block = parity.shape_block(driver, rows=_ROWS, pre=pre, change_seq=parity.change_seq_of(stores))

    assert block["changed_during_run"] == ["change_seq"]


def test_the_fingerprint_moves_when_a_measurement_constant_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A static version string cannot separate two revisions; the constants can."""
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    base = parity.shape_block(driver, rows=_ROWS)

    monkeypatch.setattr(vector_face, "_DENSE_SELECTION_SHARE", 0.5)
    moved = parity.shape_block(driver, rows=_ROWS)

    assert base["instrument"]["dense_selection_share"] != 0.5
    assert moved["instrument"]["dense_selection_share"] == 0.5
    assert moved["instrument_sha256"] != base["instrument_sha256"]
    assert moved["code_rev"] == base["code_rev"]


def _checkout_metadata_rev(root: Path) -> str | None:
    """The revision a checkout's git metadata records, resolved here independently.

    The instrument reads this itself, so the oracle resolves it the same way from
    the same files rather than asking a git binary what it thinks.
    """
    marker = root / ".git"
    if marker.is_dir():
        git_dir = marker
    elif marker.is_file():
        pointer = next(
            (
                line.split("gitdir:", 1)[1].strip()
                for line in marker.read_text(encoding="utf-8").splitlines()
                if "gitdir:" in line
            ),
            None,
        )
        if pointer is None:
            return None
        git_dir = Path(pointer)
        if not git_dir.is_absolute():
            git_dir = (root / pointer).resolve()
    else:
        return None
    head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    if not head.startswith("ref: "):
        return head[:12] or None
    ref = head.removeprefix("ref: ").strip()
    shared = git_dir
    commondir = git_dir / "commondir"
    if commondir.is_file():
        pointer = commondir.read_text(encoding="utf-8").strip()
        shared = Path(pointer) if Path(pointer).is_absolute() else (git_dir / pointer).resolve()
    for base in (git_dir, shared):
        candidate = base / ref
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()[:12] or None
    packed = shared / "packed-refs"
    if not packed.is_file():
        return None
    for line in packed.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            return parts[0][:12]
    return None


def test_the_code_revision_is_the_head_the_checkout_records() -> None:
    """The fingerprint's only field naming the code has to be the real revision.

    A function that answered ``None`` everywhere would leave a payload claiming
    an installed distribution while it measured from a checkout, and nothing else
    in the record would notice.
    """
    checkout = parity._checkout_root(Path(parity.__file__).resolve())  # noqa: SLF001
    assert checkout is not None
    expected = _checkout_metadata_rev(checkout)
    if expected is None:
        pytest.skip("this tree carries no readable git metadata (an installed distribution)")

    rev = parity.code_rev()

    assert rev is not None, "readable metadata must never read back as None"
    assert re.fullmatch(r"[0-9a-f]{12}", rev), rev
    assert rev == expected


def test_the_git_metadata_plumbing_reads_every_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each git layout the resolver claims to handle, with a fixed expected answer."""
    first = "1111111111111111111111111111111111111111"
    second = "2222222222222222222222222222222222222222"
    loose = tmp_path / "loose"
    (loose / ".git" / "refs" / "heads").mkdir(parents=True)
    (loose / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (loose / ".git" / "refs" / "heads" / "main").write_text(f"{first}\n", encoding="utf-8")

    packed = tmp_path / "packed"
    (packed / ".git").mkdir(parents=True)
    (packed / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (packed / ".git" / "packed-refs").write_text(
        f"# pack-refs with: peeled fully-peeled sorted\n{second} refs/heads/main\n", encoding="utf-8"
    )

    detached = tmp_path / "detached"
    (detached / ".git").mkdir(parents=True)
    (detached / ".git" / "HEAD").write_text(f"{second}\n", encoding="utf-8")

    main = tmp_path / "main"
    git_dir = main / ".git" / "worktrees" / "batch"
    git_dir.mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/batch\n", encoding="utf-8")
    (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (main / ".git" / "refs" / "heads").mkdir(parents=True)
    (main / ".git" / "refs" / "heads" / "batch").write_text(f"{first}\n", encoding="utf-8")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {git_dir.as_posix()}\n", encoding="utf-8")

    bare = tmp_path / "bare"
    bare.mkdir()

    expected = {
        loose: first[:12],
        packed: second[:12],  # the ref is only in packed-refs
        detached: second[:12],  # a detached HEAD is already the revision
        worktree: first[:12],  # HEAD in the worktree's gitdir, ref in the shared one
        bare: None,  # no metadata at all is the one honest ``None``
    }
    for root, rev in expected.items():
        monkeypatch.setattr(parity, "_checkout_root", lambda start, root=root: root)  # noqa: SLF001
        assert parity.code_rev() == rev, root.name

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
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_eval_read_path_stages import _boot, _filter, _stamp

import mnemoseed_local.config as config_module
from mnemoseed_local.eval import read_path_parity as parity
from mnemoseed_local.storage.ports import SearchHit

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

"""Unit oracles for the S4 dedup measurement harness."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mnemoseed_local.eval import corpus_baseline, dedup_measure, read_path_parity


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_repo(repo: Path, *, text: str = "VALUE = 1\n") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    module = repo / "src" / "pkg" / "mod.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-q",
        "-m",
        "init",
    )
    return _git(repo, "rev-parse", "HEAD")


def test_measured_revision_reads_head_and_tracks_dirty(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    module = repo / "src" / "pkg" / "mod.py"

    assert dedup_measure.measured_revision(module) == (head, False)

    module.write_text("VALUE = 2\n", encoding="utf-8")
    assert dedup_measure.measured_revision(module) == (head, True)


def test_measured_revision_returns_none_outside_a_git_tree(tmp_path: Path) -> None:
    plain = tmp_path / "plain" / "mod.py"
    plain.parent.mkdir(parents=True)
    plain.write_text("VALUE = 1\n", encoding="utf-8")

    assert dedup_measure.measured_revision(plain) is None


def test_revision_metadata_keeps_caller_code_rev_distinct_from_measured(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    module = repo / "src" / "pkg" / "mod.py"

    meta = dedup_measure.revision_metadata(str(module), code_rev="caller-asserted-sha")

    assert meta["code_rev"] == "caller-asserted-sha"
    assert meta["measured_revision"] == head
    assert meta["measured_revision"] != meta["code_rev"]
    assert meta["measured_dirty"] is False
    assert meta["measured_module_file"] == str(module)
    assert meta["tree"] == {"repo_head": head, "dirty": False}
    assert meta["tree_source"] == "measured_module_file_repo"
    assert meta["tree_error"] is None
    assert set(meta) == {
        "tree",
        "tree_source",
        "measured_revision",
        "measured_dirty",
        "measured_module_file",
        "code_rev",
        "tree_error",
    }


def test_revision_metadata_tree_dir_overrides_only_the_tree_head(tmp_path: Path) -> None:
    module_repo = tmp_path / "module-repo"
    module_head = _init_repo(module_repo)
    tree_repo = tmp_path / "tree-repo"
    tree_head = _init_repo(tree_repo, text="VALUE = 2\n")
    module = module_repo / "src" / "pkg" / "mod.py"

    meta = dedup_measure.revision_metadata(str(module), code_rev="abc", tree_dir=str(tree_repo))

    assert meta["tree"] == {"repo_head": tree_head, "dirty": False}
    assert meta["tree"]["repo_head"] != module_head
    assert meta["measured_revision"] == module_head
    assert meta["tree_source"] == "--tree-dir"


def test_revision_metadata_outside_git_reports_none(tmp_path: Path) -> None:
    plain = tmp_path / "plain" / "mod.py"
    plain.parent.mkdir(parents=True)
    plain.write_text("VALUE = 1\n", encoding="utf-8")

    meta = dedup_measure.revision_metadata(str(plain), code_rev="abc")

    assert meta["measured_revision"] is None
    assert meta["measured_dirty"] is None
    assert meta["tree"] == {"repo_head": None, "dirty": None}
    assert meta["tree_error"]


def test_revision_metadata_git_error_detail_distinguishes_non_git_from_empty_repo(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain" / "mod.py"
    plain.parent.mkdir(parents=True)
    plain.write_text("VALUE = 1\n", encoding="utf-8")
    empty_repo = tmp_path / "empty-repo"
    empty_repo.mkdir()
    _git(empty_repo, "init", "-q")

    plain_meta = dedup_measure.revision_metadata(str(plain), code_rev="abc")
    empty_meta = dedup_measure.revision_metadata(str(empty_repo / "mod.py"), code_rev="abc")

    assert plain_meta["tree_error"]
    assert empty_meta["tree_error"]
    assert plain_meta["tree_error"] != empty_meta["tree_error"]
    assert plain_meta["tree"] == {"repo_head": None, "dirty": None}
    assert empty_meta["tree"] == {"repo_head": None, "dirty": None}


def test_run_notes_explain_repo_head_and_rss_disclosure() -> None:
    supported = " ".join(dedup_measure.run_notes(rss=True))
    unsupported = " ".join(dedup_measure.run_notes(rss=False))

    assert "tree.repo_head" in supported
    assert "measured_revision" in supported
    assert "code_rev" in supported
    assert "rss_supported=false" not in supported
    assert "rss_supported=false" in unsupported


def test_stage_instrument_restores_attributes_on_exception() -> None:
    class Store:
        def _split_search(self, value: int) -> int:
            return value * 2

    original = Store._split_search
    instrument = dedup_measure.StageInstrument()

    with pytest.raises(RuntimeError):
        with instrument:
            instrument.wrap(Store, "_split_search", "split_search")
            assert Store._split_search is not original
            assert Store()._split_search(3) == 6
            assert len(instrument.current["split_search"]) == 1
            raise RuntimeError("boom")

    assert Store._split_search is original
    instrument.unwrap()
    assert Store._split_search is original


def test_dedup_wrapper_short_circuits_in_the_baseline_arm_and_unwraps() -> None:
    class Store:
        def _dedup_candidates(self, admitted: list[int], window: int, *, count: bool = True) -> list[int]:
            return admitted[: max(0, window - 1)]

    original = Store._dedup_candidates
    instrument = dedup_measure.StageInstrument()
    instrument.wrap_dedup(Store)

    assert instrument.has_seam is True
    assert Store()._dedup_candidates([1, 2, 3], 2) == [1]
    assert len(instrument.current["seam"]) == 1
    instrument.arm = "baseline"
    assert Store()._dedup_candidates([1, 2, 3], 2) == [1, 2]

    instrument.unwrap()
    assert Store._dedup_candidates is original


def test_install_stage_wrappers_records_each_named_stage_and_unwraps() -> None:
    class Store:
        def _split_search(self, value: int) -> int:
            return value

    class Retriever:
        def recall(self, value: int) -> int:
            return value

    class Cues:
        def extract(self, value: int) -> int:
            return value

    class Assembler:
        def assemble(self, value: int) -> int:
            return value

        def _profile_chunk_count(self, value: int) -> int:
            return value

    originals = {
        (Store, "_split_search"): Store._split_search,
        (Retriever, "recall"): Retriever.recall,
        (Cues, "extract"): Cues.extract,
        (Assembler, "assemble"): Assembler.assemble,
        (Assembler, "_profile_chunk_count"): Assembler._profile_chunk_count,
    }
    instrument = dedup_measure.StageInstrument()
    dedup_measure.install_stage_wrappers(
        instrument,
        store_cls=Store,
        retriever_cls=Retriever,
        cue_cls=Cues,
        assembler_cls=Assembler,
    )
    Store()._split_search(1)
    Retriever().recall(1)
    Cues().extract(1)
    Assembler().assemble(1)
    Assembler()._profile_chunk_count(1)

    assert instrument.has_seam is False
    assert set(instrument.current) == {
        "split_search",
        "retrieve",
        "cue_extract",
        "assemble",
        "assemble_profile_count",
    }
    instrument.unwrap()
    for (owner, name), original in originals.items():
        assert getattr(owner, name) is original


def test_segment_names_include_split_search_ms() -> None:
    assert "split_search_ms" in dedup_measure.SEGMENT_NAMES
    assert len(set(dedup_measure.SEGMENT_NAMES)) == len(dedup_measure.SEGMENT_NAMES)
    assert dedup_measure.SEGMENT_NAMES[0] == "recall_ms"


def test_paired_sample_cross_checks_segment_names_and_metadata_keys() -> None:
    sample = dedup_measure.paired_sample(
        repeat=2,
        query_index=1,
        arm="branch",
        elapsed_ms=12.3456,
        current={
            "seam": [1.5],
            "split_search": [2.5],
            "retrieve": [4.0],
            "cue_extract": [0.5],
            "assemble": [3.0],
            "assemble_profile_count": [1.0],
        },
        served_entries=7,
    )

    assert set(dedup_measure.SAMPLE_METADATA_KEYS) == {"repeat", "query_index", "arm", "served_entries"}
    assert set(sample) == set(dedup_measure.SEGMENT_NAMES) | set(dedup_measure.SAMPLE_METADATA_KEYS)
    assert "split_search_ms" in sample
    assert sample["split_search_ms"] == 2.5
    assert sample["retrieve_sans_seam_ms"] == 2.5
    assert sample["assemble_core_ms"] == 2.0
    assert sample["served_entries"] == 7
    assert sample["arm"] == "branch"


def test_stats_reports_counts_p50_and_p95() -> None:
    even = dedup_measure.stats([10.0, 40.0, 20.0, 30.0])
    assert even == {
        "n": 4,
        "mean_ms": 25.0,
        "p50_ms": 25.0,
        "p95_ms": 40.0,
        "min_ms": 10.0,
        "max_ms": 40.0,
    }

    odd = dedup_measure.stats([1.0, 2.0, 3.0, 4.0, 5.0])
    assert odd["n"] == 5
    assert odd["p50_ms"] == 3.0
    assert odd["p95_ms"] == 5.0
    assert odd["mean_ms"] == 3.0


def test_require_copy_home_refuses_the_installed_runtime() -> None:
    with pytest.raises(RuntimeError, match="installed runtime"):
        dedup_measure.require_copy_home(corpus_baseline._INSTALLED_HOME)


def test_require_copy_home_refuses_frozen_corpus_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen = tmp_path / "frozen"
    monkeypatch.setattr(dedup_measure, "_FROZEN_CORPUS_HOMES", (frozen,))

    with pytest.raises(RuntimeError, match="frozen"):
        dedup_measure.require_copy_home(frozen)
    with pytest.raises(RuntimeError, match="frozen"):
        dedup_measure.require_copy_home(frozen / "nested" / "home")
    dedup_measure.require_copy_home(tmp_path / "copy")


def _linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A synthetic main checkout, its worktree metadata, and the linked worktree."""
    main = tmp_path / "mnemoseed-local"
    gitdir = main / ".git" / "worktrees" / "batch"
    gitdir.mkdir(parents=True)
    worktree = tmp_path / "worktree"
    (worktree / "eval").mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {gitdir.as_posix()}\n", encoding="utf-8")
    return worktree, main


def test_require_copy_home_refuses_main_checkout_corpus_from_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree, main = _linked_worktree(tmp_path)
    monkeypatch.setattr(read_path_parity, "_REPO_EVAL_TREE", worktree / "eval")
    monkeypatch.setattr(dedup_measure, "_REPO_EVAL_TREE", worktree / "eval")
    monkeypatch.setattr(dedup_measure, "_FROZEN_CORPUS_HOMES", ())

    with pytest.raises(RuntimeError, match="repository eval tree"):
        dedup_measure.require_copy_home(main / "eval" / "corpus-baseline-home")
    with pytest.raises(RuntimeError, match="repository eval tree"):
        dedup_measure.require_copy_home(worktree / "eval" / "corpus-baseline-home")
    dedup_measure.require_copy_home(tmp_path / "copy")

    home = main / "eval" / "corpus-baseline-home"
    home.mkdir(parents=True)
    args = dedup_measure.build_parser().parse_args(
        ["--mode", "paired", "--home", str(home), "--out", str(tmp_path / "out.json")]
    )
    with pytest.raises(RuntimeError, match="repository eval tree"):
        dedup_measure.prepare(args)
    assert not (home / "config.toml").exists()


def test_require_matching_source_path_accepts_absent_and_loaded_root() -> None:
    import mnemoseed_local

    loaded_root = Path(mnemoseed_local.__file__).resolve().parent.parent

    assert dedup_measure.require_matching_source_path(None) is None
    assert dedup_measure.require_matching_source_path(loaded_root) == loaded_root


def test_require_matching_source_path_rejects_a_different_tree(tmp_path: Path) -> None:
    other = tmp_path / "other-src"
    other.mkdir()

    with pytest.raises(ValueError, match="source-path"):
        dedup_measure.require_matching_source_path(other)


def test_prepare_refuses_source_path_mismatch_before_writing(tmp_path: Path) -> None:
    other = tmp_path / "other-src"
    other.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    args = dedup_measure.build_parser().parse_args(
        [
            "--mode",
            "paired",
            "--home",
            str(home),
            "--out",
            str(tmp_path / "out.json"),
            "--source-path",
            str(other),
        ]
    )

    with pytest.raises(ValueError, match="source-path"):
        dedup_measure.prepare(args)

    assert not (home / "config.toml").exists()


def test_require_spare_port_refuses_live_port() -> None:
    assert dedup_measure.require_spare_port(0) == 0
    assert dedup_measure.require_spare_port(18080) == 18080
    with pytest.raises(RuntimeError, match="7788"):
        dedup_measure.require_spare_port(7788)


def test_prepare_refuses_live_port_before_writing(tmp_path: Path) -> None:
    args = dedup_measure.build_parser().parse_args(
        [
            "--mode",
            "paired",
            "--home",
            str(tmp_path / "home"),
            "--out",
            str(tmp_path / "out.json"),
            "--port",
            "7788",
        ]
    )

    with pytest.raises(RuntimeError, match="7788"):
        dedup_measure.prepare(args)

    assert not (tmp_path / "home" / "config.toml").exists()


def test_prepare_refuses_frozen_home_before_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    frozen = tmp_path / "frozen"
    home = frozen / "nested"
    home.mkdir(parents=True)
    monkeypatch.setattr(dedup_measure, "_FROZEN_CORPUS_HOMES", (frozen,))
    args = dedup_measure.build_parser().parse_args(
        ["--mode", "paired", "--home", str(home), "--out", str(tmp_path / "out.json")]
    )

    with pytest.raises(RuntimeError, match="frozen"):
        dedup_measure.prepare(args)

    assert not (home / "config.toml").exists()


def test_prepare_refuses_installed_home_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = tmp_path / "installed"
    installed.mkdir()
    monkeypatch.setattr(corpus_baseline, "_INSTALLED_HOME", installed)
    args = dedup_measure.build_parser().parse_args(
        ["--mode", "paired", "--home", str(installed), "--out", str(tmp_path / "out.json")]
    )

    with pytest.raises(RuntimeError, match="installed runtime"):
        dedup_measure.prepare(args)

    assert not (installed / "config.toml").exists()


def test_ws_priv_reports_unsupported_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    assert dedup_measure.rss_supported() is False
    assert dedup_measure.ws_priv() == (0.0, 0.0)


def test_cli_parser_defaults_and_rejects_bad_choices() -> None:
    parser = dedup_measure.build_parser()
    args = parser.parse_args(["--mode", "rss", "--home", "h", "--out", "o"])

    assert args.mode == "rss"
    assert args.port == 0
    assert args.run_index == 1
    assert args.label == "worktree"
    assert args.arm_mode == "interleaved"
    assert args.arm == "branch"
    assert args.tree_dir is None
    assert args.source_path is None
    assert args.code_rev is None

    with pytest.raises(SystemExit):
        parser.parse_args(["--mode", "bogus", "--home", "h", "--out", "o"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--home", "h", "--out", "o"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--mode", "pair", "--home", "h", "--out", "o"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--mode", "paired", "--arm-mode", "bogus", "--home", "h", "--out", "o"])


class _FakeStore:
    def _split_search(self, value: int) -> int:
        return value


class _FakeStoreWithRowIds(_FakeStore):
    def _row_ids(self, value: int) -> int:
        return value


class _FakeRetriever:
    def recall(self, value: int) -> int:
        return value


class _FakeCues:
    def extract(self, value: int) -> int:
        return value


class _FakeAssembler:
    def assemble(self, value: int) -> int:
        return value

    def _profile_chunk_count(self, value: int) -> int:
        return value


class _FakeMemory:
    def __init__(self) -> None:
        self.closed = False

    def recall(self, **kwargs: Any) -> Any:
        raise RuntimeError("recall boom")

    def close(self) -> None:
        self.closed = True


class _FakeClient:
    def __init__(self) -> None:
        self.exited = False

    def __exit__(self, *exc: object) -> None:
        self.exited = True


def _fake_run(tmp_path: Path, store_cls: type[Any]) -> tuple[SimpleNamespace, _FakeMemory, _FakeClient]:
    memory = _FakeMemory()
    client = _FakeClient()
    run = SimpleNamespace(
        home=tmp_path,
        module_file=str(tmp_path / "module.py"),
        test_client=client,
        memory=memory,
        stores=SimpleNamespace(),
        store=SimpleNamespace(),
        driver=SimpleNamespace(),
        total_chunks=0,
        queries=["q"],
        query_digest="",
        profile_id="default",
        embed_times=[],
        driver_module=SimpleNamespace(),
        store_cls=store_cls,
        retriever_cls=_FakeRetriever,
        hybrid_config_cls=lambda: SimpleNamespace(vector_top_k=20, min_decay=0.4, rescue_min_decay=0.15),
        assembler_cls=_FakeAssembler,
        cue_cls=_FakeCues,
        textnorm=None,
    )
    return run, memory, client


def _wrapped_originals(store_cls: type[Any]) -> dict[tuple[Any, str], Any]:
    owners: tuple[tuple[Any, tuple[str, ...]], ...] = (
        (store_cls, ("_split_search",)),
        (_FakeRetriever, ("recall",)),
        (_FakeCues, ("extract",)),
        (_FakeAssembler, ("assemble", "_profile_chunk_count")),
    )
    return {(owner, name): getattr(owner, name) for owner, names in owners for name in names}


def test_mode_paired_unwraps_and_closes_in_finally_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, memory, client = _fake_run(tmp_path, _FakeStore)
    originals = _wrapped_originals(_FakeStore)
    monkeypatch.setattr(dedup_measure, "prepare", lambda args: run)
    args = dedup_measure.build_parser().parse_args(
        ["--mode", "paired", "--arm-mode", "main", "--home", "h", "--out", "o"]
    )

    with pytest.raises(RuntimeError, match="recall boom"):
        dedup_measure.mode_paired(args)

    assert memory.closed is True
    assert client.exited is True
    for (owner, name), original in originals.items():
        assert getattr(owner, name) is original


def test_mode_rss_restores_row_ids_unwraps_and_closes_in_finally_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, memory, client = _fake_run(tmp_path, _FakeStoreWithRowIds)
    originals = _wrapped_originals(_FakeStoreWithRowIds)
    originals[(_FakeStoreWithRowIds, "_row_ids")] = _FakeStoreWithRowIds._row_ids
    monkeypatch.setattr(dedup_measure, "prepare", lambda args: run)
    args = dedup_measure.build_parser().parse_args(
        ["--mode", "rss", "--arm", "branch", "--home", "h", "--out", "o"]
    )

    with pytest.raises(RuntimeError, match="recall boom"):
        dedup_measure.mode_rss(args)

    assert memory.closed is True
    assert client.exited is True
    for (owner, name), original in originals.items():
        assert getattr(owner, name) is original

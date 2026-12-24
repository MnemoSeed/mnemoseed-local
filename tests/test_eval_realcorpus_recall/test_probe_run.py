"""Tests for the real-corpus recall probe runner."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from neutral_fixture import build_fixture_home

from mnemoseed_local.eval.realcorpus_recall import (
    corpus,
    funnel,
    guards,
    isolation,
    manifest,
    neutral,
    neutral_app,
    probes,
    runledger,
    stats,
)
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

PROJECTION_TEXT = (
    'preset = "embedded"\n'
    "[recall]\n"
    'path = "split"\n'
    "rescue_cue_min = 0.2\n"
    "rescue_floor = 0.15\n"
    "[storage.embed]\n"
    'driver = "bge_m3_onnx"\n'
    "dimension = 64\n"
    "max_length = 1024\n"
    "[storage.vector]\n"
    'driver = "lancedb_embedded"\n'
    "dimensions = 64\n"
)
PROJECTION_BYTES = PROJECTION_TEXT.encode("utf-8")

_TUNE_RULE_DIGEST = {
    "normalization": "mnemoseed-normalize/1",
    "ngram_n": 5,
    "unspaced": True,
    "neardup_jaccard": 0.8,
    "neardup_cosine": 0.9,
    "neardup_margin": 0.01,
    "absence_nn_threshold": 0.5,
    "absence_calibration_digest": "a" * 64,
    "stop_entities": "b" * 64,
    "stop_df_min": 20,
}
_OWNER_SIGNATURE = {
    "kind": "signature",
    "verbatim": "owner-signature",
    "date": "2026-12-19",
    "provenance": "synthetic",
}
_AUTHORED_SNAPSHOT = {
    "corpus_manifest_sha256": "c" * 64,
    "config_sha256": "d" * 64,
    "embedder_model_version": "probe-set@authored",
    "row_count": 7,
    "vector_sha256": "e" * 64,
    "score_sha256": "f" * 64,
    "model_sha256": "1" * 64,
    "semantic_root_sha256": "2" * 64,
}
_MECH = {"constants": {}, "module": None, "module_sha256": None}
_STUB_CONFIG_SHA = hashlib.sha256(PROJECTION_BYTES).hexdigest()


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=True,
    )


def _commit(repo: Path, message: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=tester",
            "-c",
            "user.email=tester@example.com",
            "commit",
            "-q",
            "-m",
            message,
        ],
        capture_output=True,
        check=True,
    )


def _probe_document(
    phase: str,
    *,
    qid: str,
    kind: str = "positive",
    stratum: str = "cross_turn",
    verified: bool = True,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "qid": qid,
        "cue": f"cue for {qid}",
        "lang": "en",
        "kind": kind,
        "stratum": stratum,
        "source": {
            "origin": "synthetic",
            "session_id": f"session-{qid}",
            "turn_start": 0,
            "turn_end": 1,
            "document_id": f"document-{qid}",
        },
        "family": [{"chunk_id": "golden-target", "normalized_text_sha256": "9" * 64}],
        "overlap": {"cue_in_target": True, "char5_jaccard": 0.0, "entity_overlap": 0.0},
        "presence": {"verified": verified, "checked_at": "2026-12-19"},
        "absence": None,
        "author": "tester",
        "date": "2026-12-19",
    }
    entry["frozen_sha256"] = probes.frozen_digest(entry)
    document: dict[str, Any] = {
        "schema": probes.PROBE_SET_SCHEMA,
        "status": "FROZEN",
        "signed": True,
        "owner_signature": dict(_OWNER_SIGNATURE),
        "frozen_at": "2026-12-19T00:00:00+00:00",
        "frozen_sha256_algorithm": probes.FROZEN_SHA256_ALGORITHM,
        "phase": phase,
        "snapshot": dict(_AUTHORED_SNAPSHOT),
        "rule_digest": dict(_TUNE_RULE_DIGEST),
        "entries": [entry],
    }
    document["frozen_sha256"] = probes.frozen_digest(document)
    return document


def _anchor_document(documents: list[dict[str, Any]]) -> dict[str, Any]:
    sets = []
    for document in documents:
        sets.append(
            {
                "phase": document["phase"],
                "digest": document["frozen_sha256"],
                "entry_count": len(document["entries"]),
                "qids": [entry["qid"] for entry in document["entries"]],
                "signed": True,
                "owner_signature": dict(_OWNER_SIGNATURE),
                "date": "2026-12-19",
            }
        )
    return {"schema": probes.ANCHOR_SCHEMA, "sets": sets}


@pytest.fixture(scope="module")
def snapshot_env(tmp_path_factory: pytest.TempPathFactory) -> Any:
    base = tmp_path_factory.mktemp("snapshot")
    home = build_fixture_home(base / "home")
    models = home / "models" / "bge-m3"
    models.mkdir(parents=True, exist_ok=True)
    (models / "model_quantized.onnx").write_bytes(b"onnx-bytes")
    (models / "tokenizer.json").write_bytes(b"{}")
    (models / "sparse_linear.pt").write_bytes(b"sparse-bytes")
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    snapshot = probe_run.measure_snapshot(home, projection_bytes=PROJECTION_BYTES)
    expected = manifest.compute_corpus_manifest(home)
    baseline = corpus.directory_digest(home)
    revision = manifest.tested_code_revision()
    return SimpleNamespace(
        home=home,
        snapshot=snapshot,
        manifest=expected,
        baseline=baseline,
        revision=revision,
    )


@pytest.fixture(scope="module")
def stub_identity(tmp_path_factory: pytest.TempPathFactory) -> Any:
    home = tmp_path_factory.mktemp("stub-home")
    (home / "config.toml").write_bytes(PROJECTION_BYTES)
    return SimpleNamespace(
        config_file_sha256=_STUB_CONFIG_SHA,
        work_home_state_sha256=neutral.writable_state_digest(home).digest,
    )


class Seam:
    def __init__(self, tmp_path: Path, snapshot_env: Any, stub_identity: Any) -> None:
        self.tmp_path = tmp_path
        self.snapshot_env = snapshot_env
        self.stub_identity = stub_identity
        self.repo = tmp_path / "repo"
        self.docs = self.repo / "docs" / "zh" / "eval" / "realcorpus-recall"
        self.projection_path = self.docs / "config-projection.toml"
        self.anchor_path = self.repo / probes.DEFAULT_ANCHOR_PATH
        self.tune_path = self.docs / "probe-sets" / "tune-probes.json"
        self.judge_path = self.docs / "probe-sets" / "judge-probes.json"
        self.pin_path = self.docs / "corpus_manifest.sha256"
        self.live = runledger.canonical_ledger_path(self.repo)
        self.ledger_dir = self.live.parent
        self.reports_dir = self.ledger_dir / "reports"
        self.temp_root = tmp_path / "tmp"
        self.cal_cfg = stub_identity.config_file_sha256
        self.cal_state = stub_identity.work_home_state_sha256
        self._build()
        self.tune_set = probes.load_probe_set(self.tune_path, expected_phase="tune", anchor=self.anchor_path)
        self.judge_set = probes.load_probe_set(
            self.judge_path, expected_phase="judge", anchor=self.anchor_path
        )
        self.tune_digest = self.tune_set.frozen_sha256
        self.judge_digest = self.judge_set.frozen_sha256
        self.identity: dict[str, Any] = {
            "snapshot": dict(snapshot_env.snapshot),
            "baseline_sha256": snapshot_env.baseline,
            "tested_code_revision": snapshot_env.revision,
            "retrieval_surface_sha256": runledger.retrieval_surface_sha256(self.repo),
            "rules_sha256": probes.rules_sha256(self.tune_set),
            "config_sha256": snapshot_env.snapshot["config_sha256"],
            "mechanism": dict(_MECH),
        }

    def _build(self) -> None:
        _write(self.repo / "src" / "mnemoseed_local" / "__init__.py", b"")
        _write(
            self.repo / "src" / "mnemoseed_local" / "retrieve" / "hybrid.py",
            b"def recall():\n    return []\n",
        )
        _write(self.repo / "pyproject.toml", b'[project]\nname = "seam"\n')
        _write(self.projection_path, PROJECTION_BYTES)
        tune = _probe_document("tune", qid="T-1")
        judge = _probe_document("judge", qid="J-1")
        _write(self.tune_path, json.dumps(tune, sort_keys=True).encode("utf-8"))
        _write(self.judge_path, json.dumps(judge, sort_keys=True).encode("utf-8"))
        anchor = _anchor_document([tune, judge])
        _write(self.anchor_path, json.dumps(anchor, sort_keys=True).encode("utf-8"))
        manifest.write_manifest(self.snapshot_env.manifest, self.pin_path)

    def row(
        self,
        phase: str,
        status: str,
        *,
        run_id: str,
        attempt_id: str | None = None,
        digest: str | None = None,
        **over: Any,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            field.name: None
            for field in dataclasses.fields(runledger.LedgerRow)
            if field.name not in {"seq", "utc", "prev_sha256", "row_sha256"}
        }
        row.update(
            {
                "schema": runledger.ROW_SCHEMA,
                "run_id": run_id,
                "attempt_id": attempt_id or uuid.uuid4().hex,
                "phase": phase,
                "status": status,
                "tested_code_revision": self.identity["tested_code_revision"],
                "retrieval_surface_sha256": self.identity["retrieval_surface_sha256"],
            }
        )
        if phase != "genesis":
            row.update(
                {
                    "probe_set_digest": digest,
                    "probe_set_phase": "judge" if phase in {"guard", "judge"} else "tune",
                    "snapshot": dict(self.identity["snapshot"]),
                    "baseline_sha256": self.identity["baseline_sha256"],
                    "rules_sha256": self.identity["rules_sha256"],
                    "config_sha256": self.identity["config_sha256"],
                }
            )
        row.update(over)
        return row

    def init_genesis(self) -> None:
        runledger.init_ledger(signer="owner", date="2026-12-19")

    def publish(self, *, by: str = "PR #1", at: str = "2026-12-19") -> None:
        runledger.publish_prefix(published_by=by, published_at=at)

    def append_calibration(
        self,
        *,
        run_id: str = "0a" * 16,
        cfg_file: str | None = None,
        state: str | None = None,
        digest: str | None = None,
    ) -> str:
        row = self.row(
            "calibration",
            "finished",
            run_id=run_id,
            digest=digest or self.tune_digest,
            mechanism=dict(_MECH),
            config_file_sha256=cfg_file or self.cal_cfg,
            work_home_state_sha256=state or self.cal_state,
            report_sha256="e" * 64,
            cited_report_sha256="f" * 64,
        )
        return runledger.append_row(row)

    def seed_claim_ready(
        self,
        *,
        cfg_file: str | None = None,
        state: str | None = None,
    ) -> None:
        self.init_genesis()
        self.append_calibration(cfg_file=cfg_file, state=state)
        self.publish()

    def seed_funnel(
        self,
        *,
        run_id: str = "0b" * 16,
        stop_rule: str = "continue",
        cfg_file: str | None = None,
        state: str | None = None,
    ) -> dict[str, Any]:
        report = {
            "funnel": {
                "probe_set_digest": self.tune_digest,
                "probe_set_phase": "tune",
                "stop_rule": stop_rule,
                "fates": {},
                "confirmations": 0,
            }
        }
        _path, sha = runledger.write_report(run_id, report)
        row = self.row(
            "funnel",
            "finished",
            run_id=run_id,
            digest=self.tune_digest,
            probe_set_phase="tune",
            config_file_sha256=cfg_file or self.cal_cfg,
            work_home_state_sha256=state or self.cal_state,
            report_sha256=sha,
        )
        runledger.append_row(row)
        return row

    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.live.read_text(encoding="utf-8").splitlines() if line]

    def args(self, command: str, **over: Any) -> list[str]:
        if command == "claim":
            argv = [
                "claim",
                "--pin",
                str(self.pin_path),
                "--snapshot",
                str(self.snapshot_env.home),
                "--probe-set",
                str(self.judge_path),
                "--partition",
                "judge",
                "--compare",
                str(self.tune_path),
                "--witness",
                "Owner",
                "--witness-date",
                "2026-12-19",
                "--temp-root",
                str(self.temp_root),
            ]
        elif command == "guard":
            argv = [
                "guard",
                "--pin",
                str(self.pin_path),
                "--snapshot",
                str(self.snapshot_env.home),
                "--probe-set",
                str(self.tune_path),
                "--partition",
                "tune",
                "--compare",
                str(self.judge_path),
            ]
        else:
            argv = [
                command,
                "--pin",
                str(self.pin_path),
                "--snapshot",
                str(self.snapshot_env.home),
                "--probe-set",
                str(self.tune_path),
                "--partition",
                "tune",
                "--temp-root",
                str(self.temp_root),
            ]
        for key, value in over.items():
            flag = "--" + key.replace("_", "-")
            if flag in argv:
                argv[argv.index(flag) + 1] = str(value)
            else:
                argv.extend([flag, str(value)])
        return argv


@pytest.fixture
def make_seam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot_env: Any, stub_identity: Any) -> Any:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    original_measure = probe_run.measure_snapshot

    def _make() -> Seam:
        seam = Seam(tmp_path, snapshot_env, stub_identity)
        monkeypatch.setattr(runledger, "repo_root", lambda: seam.repo)
        monkeypatch.setattr(
            probe_run,
            "measure_snapshot",
            lambda snapshot_copy, *, projection_bytes: dict(snapshot_env.snapshot),
        )
        monkeypatch.setattr(probe_run, "worktree_dirty_paths", lambda root: ())
        seam._original_measure = original_measure  # type: ignore[attr-defined]
        return seam

    return _make


@pytest.fixture
def seam(make_seam: Any) -> Seam:
    return make_seam()


class BootStub:
    def __init__(self) -> None:
        self.calls = 0
        self.homes: list[Path] = []
        self.config_bytes = PROJECTION_BYTES

    def restore(self, snapshot_copy: Path, temp_root: Path, *, index: int) -> Path:
        home = Path(temp_root) / f"replay-{index}"
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.toml").write_bytes(self.config_bytes)
        return home

    def warm_up(self, home: Path, *, timeout_s: float = 120.0, port: int | None = None) -> Any:
        self.calls += 1
        self.homes.append(Path(home))
        return neutral_app.WarmupResult(
            home=Path(home),
            healthy=True,
            healthz={"status": "ok"},
            digest_a=neutral.writable_state_digest(Path(home)),
        )


@pytest.fixture
def boot_stub(monkeypatch: pytest.MonkeyPatch) -> BootStub:
    stub = BootStub()
    monkeypatch.setattr(neutral_app, "restore_work_home", stub.restore)
    monkeypatch.setattr(neutral_app, "warm_up_home", stub.warm_up)
    return stub


class WarmStub:
    def __init__(self, stub_identity: Any) -> None:
        self.stub_identity = stub_identity
        self.events: list[str] | None = None
        self.homes: list[Any] = []

    def __call__(
        self,
        snapshot_copy: Path,
        temp_root: Path,
        *,
        index: int,
        projection_bytes: bytes,
    ) -> Any:
        import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

        if self.events is not None:
            self.events.append(f"warm{index + 1}")
        home = Path(temp_root) / f"replay-{index}"
        sample = probe_run.HomeSample(
            home=home,
            config_file_sha256=self.stub_identity.config_file_sha256,
            work_home_state_sha256=self.stub_identity.work_home_state_sha256,
        )
        self.homes.append(sample)
        return sample


@pytest.fixture
def warm_stub(monkeypatch: pytest.MonkeyPatch, stub_identity: Any) -> WarmStub:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    stub = WarmStub(stub_identity)
    monkeypatch.setattr(probe_run, "warm_replay_home", stub)
    return stub


class ReplayStub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.verdict: Any = None
        self.events: list[str] | None = None

    def __call__(
        self,
        homes: Any,
        *,
        judge_set: Any,
        tune_set: Any,
        guard_report: Any,
        denominator: int,
        projection_bytes: bytes,
    ) -> Any:
        from mnemoseed_local.eval.realcorpus_recall import stats as stats_module

        self.calls.append(
            {
                "homes": tuple(homes),
                "judge_set": judge_set,
                "tune_set": tune_set,
                "guard_report": guard_report,
                "denominator": denominator,
                "projection_bytes": projection_bytes,
            }
        )
        if self.events is not None:
            self.events.append("replay")
        if self.verdict is not None:
            return self.verdict
        return stats_module.ClaimVerdict(
            hits=denominator,
            n=denominator,
            misses=0,
            lower=0.95,
            target=0.95,
            passes=True,
        )


@pytest.fixture
def replay_stub(monkeypatch: pytest.MonkeyPatch) -> ReplayStub:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    stub = ReplayStub()
    monkeypatch.setattr(probe_run, "run_cold_replays", stub)
    return stub


class GuardStub:
    def __init__(self) -> None:
        self.calls: list[Any] = []
        self.report: Any = None
        self.error: Exception | None = None
        self.events: list[str] | None = None

    def __call__(
        self,
        probe_sets: Any,
        *,
        snapshot: Any,
        params: Any,
        embedder: Any,
    ) -> Any:
        self.calls.append({"probe_sets": tuple(probe_sets), "snapshot": snapshot, "params": params})
        if self.events is not None:
            self.events.append("guards")
        if self.error is not None:
            raise self.error
        if self.report is not None:
            return self.report
        presence = {entry.qid: True for probe_set in probe_sets for entry in probe_set.entries}
        return guards.GuardReport(
            verdict="pass",
            rules_sha256=probes.rules_sha256(probe_sets[0]),
            probe_set_digests={probe_set.phase: probe_set.frozen_sha256 for probe_set in probe_sets},
            computed_presence=presence,
            results=(guards.GuardResult("G1", True),),
        )


@pytest.fixture
def guard_stub(monkeypatch: pytest.MonkeyPatch) -> GuardStub:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    stub = GuardStub()
    monkeypatch.setattr(probe_run, "run_guards", stub)
    return stub


def test_parser_has_no_ledger_option() -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    parser = probe_run.build_parser()
    valid = [
        "claim",
        "--pin",
        "pin.json",
        "--snapshot",
        "snapshot",
        "--probe-set",
        "judge.json",
        "--partition",
        "judge",
        "--compare",
        "tune.json",
        "--witness",
        "Owner",
    ]
    for extra in (["--ledger", "x"], ["--report-dir", "x"], ["--projection", "x"]):
        with pytest.raises(SystemExit):
            parser.parse_args([*valid, *extra])


def test_requires_pin_and_never_writes_golden_pin(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    with pytest.raises(SystemExit):
        probe_run.build_parser().parse_args(
            [
                "guard",
                "--snapshot",
                "snapshot",
                "--probe-set",
                "tune.json",
                "--partition",
                "tune",
                "--compare",
                "judge.json",
            ]
        )
    seam.seed_claim_ready()
    seen: list[object] = []
    with mock.patch.object(manifest, "write_manifest", side_effect=lambda *a, **k: seen.append(a)):
        assert probe_run.main(seam.args("claim")) == 0
    assert seen == []
    existing = tmp_path / "existing-pin.json"
    existing.write_text("{}", encoding="utf-8")
    with pytest.raises(FileExistsError):
        manifest.write_manifest(manifest.CorpusManifest("a" * 64, "b" * 64, "v", "r"), existing)
    capsys.readouterr()


def test_ledger_unwritable_aborts_before_boot(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    original = runledger.append_row

    def failing_append(row: dict[str, Any]) -> str:
        if row["phase"] == "judge" and row["status"] == "started":
            raise InvalidRun("ledger append failed")
        return original(row)

    monkeypatch.setattr(runledger, "append_row", failing_append)
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    assert replay_stub.calls == []
    assert "ledger append failed" in capsys.readouterr().err


def test_dirty_worktree_refuses_to_start(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    boot_stub: BootStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    before_bytes = seam.live.read_bytes()
    before_files = {path.relative_to(seam.ledger_dir) for path in seam.ledger_dir.rglob("*")}
    monkeypatch.setattr(
        probe_run, "worktree_dirty_paths", lambda root: ("src/mnemoseed_local/retrieve/hybrid.py",)
    )
    rc = probe_run.main(seam.args("claim"))
    after_files = {path.relative_to(seam.ledger_dir) for path in seam.ledger_dir.rglob("*")}
    assert rc != 0
    assert seam.live.read_bytes() == before_bytes
    assert after_files == before_files
    assert boot_stub.calls == 0
    assert replay_stub.calls == []
    assert "dirty" in capsys.readouterr().err


def test_worktree_dirty_paths_reads_real_git(tmp_path: Path) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    repo = tmp_path / "gitrepo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo / "src" / "mnemoseed_local" / "retrieve" / "hybrid.py", b"def recall():\n    return []\n")
    _write(repo / "src" / "mnemoseed_local" / "retrieve" / "moved.py", b"MOVED = 1\n")
    _write(repo / "src" / "mnemoseed_local" / "staged.py", b"STAGED = 1\n")
    _write(repo / "pyproject.toml", b'[project]\nname = "seam"\n')
    _write(repo / "uv.lock", b"lock\n")
    _write(repo / "docs" / "zh" / "eval" / "realcorpus-recall" / "config-projection.toml", PROJECTION_BYTES)
    _write(repo / ".gitignore", b"*.log\n__pycache__/\nsrc/mnemoseed_local/tmp_ign/\n")
    _git(repo, "add", "-A")
    _commit(repo, "init")
    _write(repo / "src" / "mnemoseed_local" / "retrieve" / "hybrid.py", b"def recall():\n    return [1]\n")
    _write(repo / "src" / "mnemoseed_local" / "untracked.py", b"UNTRACKED = 1\n")
    _write(repo / "src" / "mnemoseed_local" / "staged.py", b"STAGED = 2\n")
    _git(repo, "add", "src/mnemoseed_local/staged.py")
    _git(repo, "mv", "src/mnemoseed_local/retrieve/moved.py", "src/mnemoseed_local/retrieve/renamed.py")
    _write(repo / "src" / "mnemoseed_local" / "x.log", b"ignored\n")
    _write(repo / "src" / "mnemoseed_local" / "tmp_ign" / "y.log", b"ignored\n")
    _write(repo / "src" / "mnemoseed_local" / "__pycache__" / "x.pyc", b"pyc")
    _write(repo / "pyproject.toml.bak", b"backup\n")
    _write(repo / "uv.lock.bak", b"backup\n")
    _write(repo / "src" / "mnemoseed_local" / "ünï code" / "mô dule.py", b"x = 1\n")
    _write(repo / "pyproject.toml", b'[project]\nname = "changed"\n')
    _write(
        repo / "docs" / "zh" / "eval" / "realcorpus-recall" / "config-projection.toml",
        PROJECTION_BYTES + b"# edit\n",
    )
    expected = tuple(
        sorted(
            [
                "src/mnemoseed_local/retrieve/hybrid.py",
                "src/mnemoseed_local/untracked.py",
                "src/mnemoseed_local/staged.py",
                "src/mnemoseed_local/retrieve/renamed.py",
                "src/mnemoseed_local/retrieve/moved.py",
                "src/mnemoseed_local/x.log",
                "src/mnemoseed_local/tmp_ign/y.log",
                "src/mnemoseed_local/ünï code/mô dule.py",
                "pyproject.toml",
                "docs/zh/eval/realcorpus-recall/config-projection.toml",
            ]
        )
    )
    assert probe_run.worktree_dirty_paths(repo) == expected

    clean = tmp_path / "clean"
    clean.mkdir()
    _git(clean, "init", "-q")
    _git(clean, "config", "core.autocrlf", "false")
    _write(clean / "src" / "mnemoseed_local" / "__init__.py", b"")
    _write(clean / "pyproject.toml", b'[project]\nname = "clean"\n')
    _git(clean, "add", "-A")
    _commit(clean, "init")
    assert probe_run.worktree_dirty_paths(clean) == ()

    not_repo = tmp_path / "not-repo"
    not_repo.mkdir()
    with pytest.raises(InvalidRun):
        probe_run.worktree_dirty_paths(not_repo)


def test_dirty_worktree_refuses_uncommitted_projection_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_env: Any,
    stub_identity: Any,
    boot_stub: BootStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    repo = tmp_path / "gitseam" / "repo"
    docs = repo / "docs" / "zh" / "eval" / "realcorpus-recall"
    projection = docs / "config-projection.toml"
    _write(repo / "src" / "mnemoseed_local" / "retrieve" / "hybrid.py", b"def recall():\n    return []\n")
    _write(repo / "pyproject.toml", b'[project]\nname = "seam"\n')
    _write(projection, PROJECTION_BYTES)
    _write(repo / "tmp-untracked-placeholder", b"")
    (repo / "tmp-untracked-placeholder").unlink()
    _git(repo, "init", "-q")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "add", "-A")
    _commit(repo, "init")
    monkeypatch.setattr(runledger, "repo_root", lambda: repo)
    monkeypatch.setattr(
        probe_run,
        "measure_snapshot",
        lambda snapshot_copy, *, projection_bytes: dict(snapshot_env.snapshot),
    )
    temp_root = tmp_path / "tmp"
    argv = [
        "claim",
        "--pin",
        str(tmp_path / "pin.json"),
        "--snapshot",
        str(snapshot_env.home),
        "--probe-set",
        str(tmp_path / "judge.json"),
        "--partition",
        "judge",
        "--compare",
        str(tmp_path / "tune.json"),
        "--witness",
        "Owner",
        "--witness-date",
        "2026-12-19",
        "--temp-root",
        str(temp_root),
    ]
    _write(projection, PROJECTION_BYTES + b"# uncommitted\n")
    live = runledger.canonical_ledger_path(repo)
    before = live.read_bytes() if live.exists() else b""
    rc = probe_run.main(argv)
    after = live.read_bytes() if live.exists() else b""
    err = capsys.readouterr().err
    assert rc != 0
    assert after == before
    assert boot_stub.calls == 0
    assert replay_stub.calls == []
    assert "dirty" in err
    _git(repo, "add", "docs/zh/eval/realcorpus-recall/config-projection.toml")
    _commit(repo, "edit projection")
    rc2 = probe_run.main(argv)
    err2 = capsys.readouterr().err
    assert rc2 != 0
    assert "worktree is dirty" not in err2
    assert "probe set unreadable" in err2
    assert boot_stub.calls == 0
    assert replay_stub.calls == []
    _ = stub_identity


def test_funnel_rejects_judge_partition(
    seam: Seam,
    boot_stub: BootStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    for command in ("funnel", "diagnose-order", "calibrate"):
        argv = [
            command,
            "--pin",
            str(seam.pin_path),
            "--snapshot",
            str(seam.snapshot_env.home),
            "--probe-set",
            str(seam.judge_path),
            "--partition",
            "judge",
            "--temp-root",
            str(seam.temp_root),
        ]
        rc = probe_run.main(argv)
        assert rc != 0
        assert "judge" in capsys.readouterr().err
        assert boot_stub.calls == 0


def test_claim_requires_witness(
    seam: Seam,
    replay_stub: ReplayStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    parser = probe_run.build_parser()
    without_witness = [
        "claim",
        "--pin",
        "p",
        "--snapshot",
        "s",
        "--probe-set",
        "j",
        "--partition",
        "judge",
        "--compare",
        "t",
    ]
    with pytest.raises(SystemExit):
        parser.parse_args(without_witness)
    seam.seed_claim_ready()
    rc = probe_run.main(seam.args("claim", witness="  "))
    assert rc != 0
    assert replay_stub.calls == []
    assert "witness" in capsys.readouterr().err


def test_claim_refuses_broken_chain(
    seam: Seam,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    seam.live.write_bytes(seam.live.read_bytes() + b"{not canonical\n")
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    assert replay_stub.calls == []
    assert capsys.readouterr().err


def _events_for(guard_stub: GuardStub, warm_stub: WarmStub, replay_stub: ReplayStub) -> list[str]:
    events: list[str] = []
    guard_stub.events = events
    warm_stub.events = events
    replay_stub.events = events
    return events


def test_claim_runs_guards_before_replay(
    seam: Seam,
    guard_stub: GuardStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    events = _events_for(guard_stub, warm_stub, replay_stub)
    assert probe_run.main(seam.args("claim")) == 0
    assert events == ["guards", "warm1", "warm2", "warm3", "replay"]
    capsys.readouterr()


def test_reserved_port_and_live_home_refused(
    seam: Seam,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    boot_stub: BootStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    for port in (7788, 4096):
        with pytest.raises(InvalidRun):
            isolation.assert_port_is_spare(port)
    live_temp = Path.home() / ".mnemoseed-local" / "s8-never-created-temp"
    rc = probe_run.main(seam.args("claim", temp_root=live_temp))
    assert rc != 0
    assert replay_stub.calls == []
    assert boot_stub.calls == 0
    assert not live_temp.exists()
    assert "live home" in capsys.readouterr().err


def test_verify_ledger_detects_tamper(
    seam: Seam,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    assert probe_run.main(["verify-ledger"]) == 0
    capsys.readouterr()
    before = seam.live.read_bytes()
    seam.live.write_bytes(before + b"garbage\n")
    tampered = seam.live.read_bytes()
    rc = probe_run.main(["verify-ledger"])
    assert rc == 1
    assert seam.live.read_bytes() == tampered
    capsys.readouterr()


def test_started_row_written_before_boot(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    seen: dict[str, Any] = {}

    def fake_replay(
        homes: Any,
        *,
        judge_set: Any,
        tune_set: Any,
        guard_report: Any,
        denominator: int,
        projection_bytes: bytes,
    ) -> Any:
        seen["rows"] = seam.rows()
        seen["current"] = (seam.ledger_dir / "current-run.json").exists()
        return stats.ClaimVerdict(
            hits=denominator,
            n=denominator,
            misses=0,
            lower=0.95,
            target=0.95,
            passes=True,
        )

    monkeypatch.setattr(probe_run, "run_cold_replays", fake_replay)
    assert probe_run.main(seam.args("claim")) == 0
    assert seen["rows"][-1]["phase"] == "judge"
    assert seen["rows"][-1]["status"] == "started"
    assert seen["current"] is False
    capsys.readouterr()


def test_report_written_before_finished_row(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    original = runledger.append_row
    seen: dict[str, Any] = {}

    def wrapper(row: dict[str, Any]) -> str:
        if row["phase"] == "judge" and row["status"] == "finished":
            report_path = seam.reports_dir / f"{row['run_id']}.json"
            seen["exists"] = report_path.is_file()
            seen["sha"] = (
                hashlib.sha256(report_path.read_bytes()).hexdigest() if report_path.is_file() else None
            )
            seen["row_sha"] = row["report_sha256"]
        return original(row)

    monkeypatch.setattr(runledger, "append_row", wrapper)
    assert probe_run.main(seam.args("claim")) == 0
    assert seen["exists"] is True
    assert seen["sha"] == seen["row_sha"]
    capsys.readouterr()


def test_publish_writes_prefix_and_custody(
    seam: Seam,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    seam.append_calibration()
    rc = probe_run.main(["publish", "--published-by", "PR #999", "--published-at", "2026-12-19"])
    assert rc == 0
    snapshot = seam.docs / "run-ledger" / "snapshot.jsonl"
    custody = seam.docs / "run-ledger" / "custody.json"
    assert snapshot.read_bytes() == seam.live.read_bytes()
    rows = seam.rows()
    expected = (
        "{"
        f'"genesis_row_sha256":"{rows[0]["row_sha256"]}",'
        f'"head_row_sha256":"{rows[-1]["row_sha256"]}",'
        f'"head_seq":{len(rows)},'
        '"published_at":"2026-12-19",'
        '"published_by":"PR #999",'
        '"schema":"mnemoseed.run-ledger-custody/1"'
        "}\n"
    ).encode()
    assert custody.read_bytes() == expected
    capsys.readouterr()


def test_claim_refuses_when_guards_fail(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    guard_stub.report = guards.GuardReport(
        verdict="fail",
        results=(guards.GuardResult("G1", False),),
        computed_presence={"J-1": True, "T-1": True},
    )
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    rows_after_fail = seam.rows()
    first_run_id = rows_after_fail[-1]["run_id"]
    assert rows_after_fail[-1]["phase"] == "judge"
    assert rows_after_fail[-1]["status"] == "started"
    assert not (seam.reports_dir / f"{first_run_id}.json").exists()
    assert not any(row["phase"] == "guard" and row["status"] == "finished" for row in rows_after_fail)
    assert not any(row["phase"] == "judge" and row["status"] == "finished" for row in rows_after_fail)
    assert "G1" in capsys.readouterr().err
    minted = runledger.open_run(command="claim", phase="judge", probe_set_digest=seam.judge_digest)
    assert minted[0] == first_run_id
    guard_stub.report = None
    original = runledger.append_row
    captured: dict[str, Any] = {}

    def wrapper(row: dict[str, Any]) -> str:
        if row["phase"] == "judge" and row["status"] == "finished":
            captured["row"] = dict(row)
            captured["allowed"] = runledger.claim_allowed(row)
        return original(row)

    monkeypatch.setattr(runledger, "append_row", wrapper)
    assert probe_run.main(seam.args("claim")) == 0
    assert captured["allowed"] is None
    assert captured["row"]["run_id"] == first_run_id
    capsys.readouterr()


def test_claim_precheck_refusal_writes_nothing(
    seam: Seam,
    boot_stub: BootStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    other_run = "ab" * 16
    other = seam.row(
        "judge",
        "finished",
        run_id=other_run,
        digest=seam.judge_digest,
        probe_set_phase="judge",
        mechanism=dict(_MECH),
        config_file_sha256=seam.cal_cfg,
        work_home_state_sha256=seam.cal_state,
        guard_report_sha256="a" * 64,
        report_sha256="a" * 64,
        calibration_row_sha256=runledger.latest_calibration_row().row_sha256,
        witness={"name": "Owner", "date": "2026-12-19"},
        outcome={"hits": 1, "n": 1, "misses": 0, "lower": 0.95, "passes": True},
    )
    runledger.append_row(other)
    before = seam.live.read_bytes()
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    assert seam.live.read_bytes() == before
    assert boot_stub.calls == 0
    assert replay_stub.calls == []
    assert not seam.reports_dir.exists()
    assert "rule 3:" in capsys.readouterr().err


@pytest.mark.parametrize("field", ["storage.embed.max_length", "recall.rescue_floor"])
def test_claim_projection_mismatch_refuses(
    field: str,
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    boot_stub: BootStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()

    def rejecting_verify(home: Path, projection_bytes: bytes) -> None:
        raise InvalidRun(f"projection mismatch: {field}")

    monkeypatch.setattr(probe_run, "verify_projection", rejecting_verify)
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    assert replay_stub.calls == []
    assert not seam.reports_dir.exists()
    rows = seam.rows()
    assert rows[-1]["phase"] == "judge"
    assert rows[-1]["status"] == "started"
    assert not any(row["phase"] in {"guard", "judge"} and row["status"] == "finished" for row in rows)
    assert field in capsys.readouterr().err


def test_claim_snapshot_measured_from_snapshot_copy(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_env: Any,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    monkeypatch.setattr(probe_run, "measure_snapshot", seam._original_measure)  # type: ignore[attr-defined]
    seam.seed_claim_ready()
    assert probe_run.main(seam.args("claim")) == 0
    rows = seam.rows()
    row = next(item for item in rows if item["phase"] == "judge" and item["status"] == "finished")
    measured = probe_run.measure_snapshot(snapshot_env.home, projection_bytes=PROJECTION_BYTES)
    assert row["snapshot"] == measured
    assert row["snapshot"] != dict(_AUTHORED_SNAPSHOT)
    assert row["snapshot"] != dict(seam.judge_set.snapshot)
    capsys.readouterr()


@pytest.mark.parametrize(
    ("bad_index", "mode"),
    [(0, "state"), (1, "state"), (2, "state"), (1, "config"), (0, "calibration")],
)
def test_claim_three_homes_must_agree(
    bad_index: int,
    mode: str,
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    boot_stub: BootStub,
    stub_identity: Any,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    cal_cfg = "8" * 64 if mode == "calibration" else stub_identity.config_file_sha256
    seam.seed_claim_ready(cfg_file=cal_cfg, state=stub_identity.work_home_state_sha256)

    def fake_sample(home: Path) -> tuple[str, str]:
        home = Path(home)
        good = (
            hashlib.sha256((home / "config.toml").read_bytes()).hexdigest(),
            neutral.writable_state_digest(home).digest,
        )
        if mode == "calibration":
            return good
        index = int(home.name.removeprefix("replay-"))
        if index != bad_index:
            return good
        if mode == "state":
            return (good[0], "9" * 64)
        return ("9" * 64, good[1])

    monkeypatch.setattr(probe_run, "sample_home", fake_sample)
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    assert replay_stub.calls == []
    rows = seam.rows()
    assert rows[-1]["phase"] == "judge"
    assert rows[-1]["status"] == "started"
    assert not any(row["phase"] in {"guard", "judge"} and row["status"] == "finished" for row in rows)
    assert f"replay-{bad_index}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "msg",
    ["rule 6: guard report verdict is fail", "rule 7: witness date is not a calendar date"],
)
def test_claim_records_refusal_after_replay(
    msg: str,
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    lower = stats.clopper_pearson_lower(1, 4)
    replay_stub.verdict = stats.ClaimVerdict(hits=1, n=4, misses=3, lower=lower, target=0.95, passes=False)

    def refusing_claim_allowed(row: Any) -> None:
        raise InvalidRun(msg)

    monkeypatch.setattr(runledger, "claim_allowed", refusing_claim_allowed)
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    rows = seam.rows()
    judge_row = rows[-1]
    assert judge_row["phase"] == "judge"
    assert judge_row["status"] == "finished"
    assert judge_row["outcome"] is None
    assert judge_row["refusal"] == msg
    assert rows[-2]["phase"] == "guard"
    assert rows[-2]["status"] == "finished"
    report_file = seam.reports_dir / f"{judge_row['run_id']}.json"
    assert report_file.exists()
    assert json.loads(report_file.read_text(encoding="utf-8"))["judge"]["lower"] == lower
    lines = capsys.readouterr().err.splitlines()
    expected_line = (
        f"claim refused: {msg}; report {report_file}; judge digest {seam.judge_digest} spent under O-26"
    )
    assert expected_line in lines
    assert not any(line.startswith("error: ") for line in lines)

    before = seam.live.read_bytes()
    rc_before = probe_run.main(seam.args("claim"))
    assert rc_before != 0
    assert seam.live.read_bytes() == before
    err_before = capsys.readouterr().err
    assert "rule 3:" in err_before

    assert probe_run.main(["publish", "--published-by", "PR #9", "--published-at", "2026-12-20"]) == 0
    capsys.readouterr()
    before_after = seam.live.read_bytes()
    rc_after = probe_run.main(seam.args("claim"))
    assert rc_after != 0
    assert seam.live.read_bytes() == before_after
    lines_after = capsys.readouterr().err.splitlines()
    assert any("rule 5:" in line for line in lines_after)
    spent_line = (
        f"judge digest {seam.judge_digest} spent under O-26: run {judge_row['run_id']}; report {report_file}"
    )
    assert spent_line in lines_after


def test_homes_warmed_before_any_probe(
    seam: Seam,
    guard_stub: GuardStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    events: list[str] = []
    warm_stub.events = events
    replay_stub.events = events
    assert probe_run.main(seam.args("claim")) == 0
    assert events == ["warm1", "warm2", "warm3", "replay"]
    capsys.readouterr()


@pytest.mark.parametrize(
    "msg",
    ["rule 6: guard report verdict is fail", "rule 7: witness date is not a calendar date"],
)
def test_refusal_row_append_failure_reports_spent_digest(
    msg: str,
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    lower = stats.clopper_pearson_lower(1, 4)
    replay_stub.verdict = stats.ClaimVerdict(hits=1, n=4, misses=3, lower=lower, target=0.95, passes=False)

    def refusing_claim_allowed(row: Any) -> None:
        raise InvalidRun(msg)

    monkeypatch.setattr(runledger, "claim_allowed", refusing_claim_allowed)
    original = runledger.append_row

    def failing_append(row: dict[str, Any]) -> str:
        if row["phase"] == "judge" and row["status"] == "finished":
            raise InvalidRun("append failed")
        return original(row)

    monkeypatch.setattr(runledger, "append_row", failing_append)
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    rows = seam.rows()
    assert rows[-1]["phase"] == "guard"
    assert rows[-1]["status"] == "finished"
    assert not any(row["phase"] == "judge" and row["status"] == "finished" for row in rows)
    started = next(row for row in rows if row["phase"] == "judge" and row["status"] == "started")
    report_file = seam.reports_dir / f"{started['run_id']}.json"
    assert report_file.exists()
    assert json.loads(report_file.read_text(encoding="utf-8"))["judge"]["lower"] == lower
    lines = capsys.readouterr().err.splitlines()
    expected = (
        f"claim refused: {msg}; report {report_file}; "
        f"judge digest {seam.judge_digest} spent under O-26; refusal row not appended"
    )
    assert expected in lines
    assert not any(line.startswith("error: ") for line in lines)

    before = seam.live.read_bytes()
    rc_again = probe_run.main(seam.args("claim"))
    assert rc_again != 0
    assert seam.live.read_bytes() == before
    assert "rule 5:" in capsys.readouterr().err


@pytest.mark.parametrize("fail_phase", ["guard", "judge"])
def test_append_failure_after_report_reports_spent_digest(
    fail_phase: str,
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    lower = 0.95
    replay_stub.verdict = stats.ClaimVerdict(hits=1, n=1, misses=0, lower=lower, target=0.95, passes=True)
    original = runledger.append_row

    def failing_append(row: dict[str, Any]) -> str:
        if row["phase"] == fail_phase and row["status"] == "finished":
            raise InvalidRun("append failed")
        return original(row)

    monkeypatch.setattr(runledger, "append_row", failing_append)
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    rows = seam.rows()
    started = next(row for row in rows if row["phase"] == "judge" and row["status"] == "started")
    report_file = seam.reports_dir / f"{started['run_id']}.json"
    assert report_file.exists()
    assert json.loads(report_file.read_text(encoding="utf-8"))["judge"]["lower"] == lower
    lines = capsys.readouterr().err.splitlines()
    expected = f"claim aborted; report {report_file}; judge digest {seam.judge_digest} spent under O-26"
    assert expected in lines
    assert not any(line.startswith("error: ") for line in lines)
    if fail_phase == "guard":
        assert rows[-1]["phase"] == "judge"
        assert rows[-1]["status"] == "started"
    else:
        assert rows[-1]["phase"] == "guard"
        assert rows[-1]["status"] == "finished"


@pytest.mark.parametrize("raise_mode", [False, True])
def test_claim_denominator_from_validate_buckets(
    raise_mode: bool,
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    original = probe_run.validate_buckets
    calls: list[tuple[Any, dict[str, Any]]] = []
    returned: dict[str, Any] = {}

    def spy(probe_set: Any, *, verified: Any = None) -> Any:
        calls.append((probe_set, {"verified": verified}))
        if raise_mode:
            raise InvalidRun("bucket counts do not sum")
        result = original(probe_set, verified=verified)
        returned["report"] = result
        return result

    monkeypatch.setattr(probe_run, "validate_buckets", spy)
    rc = probe_run.main(seam.args("claim"))
    if raise_mode:
        assert rc != 0
        assert len(calls) == 1
        assert replay_stub.calls == []
        rows = seam.rows()
        assert rows[-1]["phase"] == "judge"
        assert rows[-1]["status"] == "started"
        assert not any(row["phase"] in {"guard", "judge"} and row["status"] == "finished" for row in rows)
    else:
        assert rc == 0
        assert len(calls) == 1
        used_set, kwargs = calls[0]
        assert used_set.frozen_sha256 == seam.judge_digest
        assert kwargs["verified"] == guard_stub_report_presence(guard_stub)
        assert len(replay_stub.calls) == 1
        rows = seam.rows()
        row = next(item for item in rows if item["phase"] == "judge" and item["status"] == "finished")
        assert row["outcome"]["n"] == returned["report"].primary
    capsys.readouterr()


def guard_stub_report_presence(guard_stub: GuardStub) -> Any:
    report = guard_stub.calls[-1]["probe_sets"]
    return {entry.qid: True for probe_set in report for entry in probe_set.entries}


def test_claim_after_report_without_judge_row_refused(
    seam: Seam,
    boot_stub: BootStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    seam.publish()
    c1 = "cd" * 16
    started = seam.row(
        "judge",
        "started",
        run_id=c1,
        digest=seam.judge_digest,
        probe_set_phase="judge",
    )
    runledger.append_row(started)
    report_path, _sha = runledger.write_report(
        c1, {"judge": {"hits": 0, "n": 1, "misses": 1, "lower": 0.0, "passes": False}}
    )
    runledger.append_row(
        seam.row(
            "funnel",
            "finished",
            run_id="ce" * 16,
            digest=seam.tune_digest,
            probe_set_phase="tune",
            config_file_sha256=seam.cal_cfg,
            work_home_state_sha256=seam.cal_state,
            report_sha256="e" * 64,
        )
    )
    seam.append_calibration(run_id="cf" * 16)
    before = seam.live.read_bytes()
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    assert seam.live.read_bytes() == before
    assert boot_stub.calls == 0
    assert replay_stub.calls == []
    lines = capsys.readouterr().err.splitlines()
    assert any("rule 5:" in line for line in lines)
    assert f"judge digest {seam.judge_digest} spent under O-26: run {c1}; report {report_path}" in lines


@pytest.mark.parametrize("mode", ["equal", "work_drift", "config_drift"])
def test_funnel_samples_before_probe_and_after_teardown(
    mode: str,
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    boot_stub: BootStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    events: list[str] = []
    cfg_a, state_a = "c" * 64, "d" * 64
    if mode == "work_drift":
        second = (cfg_a, "e" * 64)
    elif mode == "config_drift":
        second = ("f" * 64, state_a)
    else:
        second = (cfg_a, state_a)
    samples = iter([(cfg_a, state_a), second])
    calls: list[tuple[Path, tuple[str, str]]] = []

    def spy_sample(home: Path) -> tuple[str, str]:
        value = next(samples)
        calls.append((Path(home), value))
        events.append("sample_before" if len(calls) == 1 else "sample_after")
        return value

    @contextlib.contextmanager
    def fake_open(home: Path) -> Any:
        yield object()

    def fake_funnel(surface: Any, probe_set: Any, *, config: Any, confirm: Any = None) -> Any:
        events.append("funnel")
        return funnel.FunnelReport(
            probe_set_digest=probe_set.frozen_sha256,
            probe_set_phase=probe_set.phase,
            fates={},
        )

    monkeypatch.setattr(probe_run, "sample_home", spy_sample)
    monkeypatch.setattr(neutral_app, "open_neutral_app", fake_open)
    monkeypatch.setattr(funnel, "run_funnel", fake_funnel)
    rc = probe_run.main(seam.args("funnel"))
    rows = seam.rows()
    if mode == "equal":
        assert rc == 0
        assert len(calls) == 2
        assert events == ["sample_before", "funnel", "sample_after"]
        row = next(item for item in rows if item["phase"] == "funnel" and item["status"] == "finished")
        assert row["config_file_sha256"] == cfg_a
        assert row["work_home_state_sha256"] == state_a
    else:
        assert rc != 0
        assert len(calls) == 2
        assert not any(item["phase"] == "funnel" and item["status"] == "finished" for item in rows)
        err = capsys.readouterr().err
        expected_field = "work_home_state_sha256" if mode == "work_drift" else "config_file_sha256"
        assert expected_field in err
    capsys.readouterr()


@pytest.mark.parametrize("mode", ["reopen", "tune_only"])
def test_calibrate_assertions_before_started(
    mode: str,
    seam: Seam,
    boot_stub: BootStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    if mode == "reopen":
        seam.seed_funnel(stop_rule="reopen_admission")
    else:
        runledger.append_row(
            seam.row(
                "tune",
                "finished",
                run_id="0d" * 16,
                digest=seam.tune_digest,
                probe_set_phase="tune",
                report_sha256="e" * 64,
            )
        )
    before = seam.live.read_bytes()
    rc = probe_run.main(seam.args("calibrate"))
    assert rc != 0
    assert seam.live.read_bytes() == before
    assert not any(row["phase"] == "calibration" for row in seam.rows())
    capsys.readouterr()


def test_calibrate_home_fields_must_match_funnel_row(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    boot_stub: BootStub,
    stub_identity: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    seam.seed_funnel()

    def wrong_sample(home: Path) -> tuple[str, str]:
        return (stub_identity.config_file_sha256, "9" * 64)

    monkeypatch.setattr(probe_run, "sample_home", wrong_sample)
    rc = probe_run.main(seam.args("calibrate"))
    assert rc != 0
    assert not any(row["phase"] == "calibration" and row["status"] == "finished" for row in seam.rows())
    assert boot_stub.calls >= 1
    capsys.readouterr()


def test_init_ledger_seeds_from_committed_snapshot(
    seam: Seam,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    seam.append_calibration()
    seam.publish()
    snapshot = seam.docs / "run-ledger" / "snapshot.jsonl"
    expected = snapshot.read_bytes()
    seam.live.unlink()
    assert probe_run.main(["init-ledger"]) == 0
    assert seam.live.read_bytes() == expected
    assert runledger.verify_chain().rows == 2
    capsys.readouterr()


def test_claim_exit_code_is_not_the_verdict(
    seam: Seam,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    replay_stub.verdict = stats.ClaimVerdict(hits=0, n=1, misses=1, lower=0.0, target=0.95, passes=False)
    assert probe_run.main(seam.args("claim")) == 0
    row = seam.rows()[-1]
    assert row["phase"] == "judge"
    assert row["status"] == "finished"
    assert row["outcome"]["passes"] is False
    capsys.readouterr()


def test_calibrate_resumes_aborted_run(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    boot_stub: BootStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    seam.seed_funnel()
    original_verify = probe_run.verify_projection

    def failing_verify(home: Path, projection_bytes: bytes) -> None:
        raise InvalidRun("projection mismatch: storage.embed.max_length")

    monkeypatch.setattr(probe_run, "verify_projection", failing_verify)
    rc = probe_run.main(seam.args("calibrate"))
    assert rc != 0
    rows_after_abort = seam.rows()
    started = [row for row in rows_after_abort if row["phase"] == "calibration"]
    assert len(started) == 1
    assert started[0]["status"] == "started"
    aborted_run_id = started[0]["run_id"]
    monkeypatch.setattr(probe_run, "verify_projection", original_verify)
    rc2 = probe_run.main(seam.args("calibrate"))
    assert rc2 == 0
    rows = seam.rows()
    finished = [row for row in rows if row["phase"] == "calibration" and row["status"] == "finished"]
    assert len(finished) == 1
    assert finished[0]["run_id"] == aborted_run_id
    latest = runledger.latest_calibration_row()
    assert latest.run_id == aborted_run_id
    assert latest.row_sha256 == finished[0]["row_sha256"]
    capsys.readouterr()


def _direct_probe(
    qid: str,
    *,
    kind: str = "positive",
    stratum: str = "cross_turn",
    verified: bool = True,
) -> Any:
    family = (
        ()
        if kind == "honest_empty"
        else (probes.FamilyMember(chunk_id="golden-target", normalized_text_sha256="9" * 64),)
    )
    return probes.Probe(
        qid=qid,
        cue=f"cue {qid}",
        lang="en",
        kind=kind,
        stratum=stratum,
        source={
            "origin": "test",
            "session_id": f"s-{qid}",
            "turn_start": 0,
            "turn_end": 1,
            "document_id": f"d-{qid}",
        },
        family=family,
        overlap=None
        if kind == "honest_empty"
        else {"cue_in_target": True, "char5_jaccard": 0.0, "entity_overlap": 0.0},
        presence=probes.Presence(verified=verified, checked_at="2026-12-19"),
        absence=None,
        competitor=None,
        author="tester",
        date="2026-12-19",
        frozen_sha256="a" * 64,
    )


def _direct_set(phase: str, entries: list[Any]) -> Any:
    return probes.ProbeSet(
        schema=probes.PROBE_SET_SCHEMA,
        phase=phase,
        entries=tuple(entries),
        rule_digest=dict(_TUNE_RULE_DIGEST),
        snapshot=dict(_AUTHORED_SNAPSHOT),
        status="FROZEN",
        signed=True,
        owner_signature=dict(_OWNER_SIGNATURE),
        frozen_at="2026-12-19",
        frozen_sha256_algorithm=probes.FROZEN_SHA256_ALGORITHM,
        frozen_sha256="b" * 64,
    )


def _digest_report(state: str) -> Any:
    return neutral.DigestReport(
        schema=neutral.DIGEST_SCHEMA,
        digest=state,
        coverage_sha256=neutral.coverage_sha256(),
        entries=(),
        excluded=(),
    )


def test_claim_invalid_witness_date_rejected_before_write(
    seam: Seam,
    boot_stub: BootStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    before = seam.live.read_bytes()
    rc = probe_run.main(seam.args("claim", witness_date="2026-02-30"))
    assert rc != 0
    assert seam.live.read_bytes() == before
    assert not seam.reports_dir.exists()
    assert boot_stub.calls == 0
    assert warm_stub.homes == []
    assert replay_stub.calls == []
    assert guard_stub.calls == []
    err = capsys.readouterr().err
    assert "error: witness date is not a calendar date" in err
    assert "claim refused" not in err
    assert "spent under O-26" not in err


def test_claim_unpadded_witness_date_rejected_before_write(
    seam: Seam,
    boot_stub: BootStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    before = seam.live.read_bytes()
    rc = probe_run.main(seam.args("claim", witness_date="2026-1-5"))
    assert rc != 0
    assert seam.live.read_bytes() == before
    assert not seam.reports_dir.exists()
    assert boot_stub.calls == 0
    assert warm_stub.homes == []
    assert replay_stub.calls == []
    assert guard_stub.calls == []
    err = capsys.readouterr().err
    assert "error: witness date is not a calendar date: 2026-1-5" in err
    assert "claim refused" not in err
    assert "spent under O-26" not in err


@pytest.mark.parametrize(
    ("predecessor_mechanism", "expected"),
    [
        (
            {"constants": {"weight": 1}, "module": "first_stage.py", "module_sha256": "7" * 64},
            "calibrate predecessor mechanism.constants mismatch",
        ),
        (
            {"constants": {}, "module": "first_stage.py", "module_sha256": "7" * 64},
            "calibrate predecessor mechanism.module_sha256 mismatch",
        ),
    ],
)
def test_calibrate_rejects_non_inactive_predecessor_mechanism(
    predecessor_mechanism: dict[str, Any],
    expected: str,
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    boot_stub: BootStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    seam.seed_funnel()
    predecessor = dict(seam.rows()[-1], mechanism=predecessor_mechanism)
    monkeypatch.setattr(probe_run, "_ledger_rows_loose", lambda: [predecessor])
    before = seam.live.read_bytes()
    rc = probe_run.main(seam.args("calibrate"))
    assert rc != 0
    assert seam.live.read_bytes() == before
    assert not any(row["phase"] == "calibration" for row in seam.rows())
    assert expected in capsys.readouterr().err


def test_guard_pass_receives_product_embedder(
    seam: Seam,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    captured: dict[str, Any] = {}

    def fake_run_guards(probe_sets: Any, *, snapshot: Any, params: Any, embedder: Any) -> Any:
        captured["embedder"] = embedder
        presence = {entry.qid: True for probe_set in probe_sets for entry in probe_set.entries}
        return guards.GuardReport(
            verdict="pass",
            rules_sha256=probes.rules_sha256(probe_sets[0]),
            probe_set_digests={s.phase: s.frozen_sha256 for s in probe_sets},
            computed_presence=presence,
            results=(guards.GuardResult("G1", True),),
        )

    monkeypatch.setattr(probe_run, "run_guards", fake_run_guards)
    assert probe_run.main(seam.args("guard")) == 0
    embedder = captured["embedder"]
    assert embedder is not None
    assert getattr(embedder.info, "name", None) == "synthetic"
    assert embedder.dimension == 64
    assert callable(embedder.embed)
    capsys.readouterr()


def test_build_embedder_requires_model_files_and_known_driver(tmp_path: Path) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    home = tmp_path / "bge-home"
    _write(home / "config.toml", PROJECTION_BYTES)
    with pytest.raises(InvalidRun, match="model file unreadable"):
        probe_run.build_embedder(home)
    models = home / "models" / "bge-m3"
    models.mkdir(parents=True)
    (models / "model_quantized.onnx").write_bytes(b"onnx")
    (models / "tokenizer.json").write_bytes(b"{}")
    (models / "sparse_linear.pt").write_bytes(b"sparse")
    embedder = probe_run.build_embedder(home)
    assert embedder.info.name == "bge_m3_onnx"
    assert embedder.dimension == 64
    assert embedder.max_length == 1024

    unsupported = tmp_path / "unsupported"
    _write(
        unsupported / "config.toml",
        PROJECTION_BYTES.replace(b'driver = "bge_m3_onnx"', b'driver = "no_such_driver"'),
    )
    with pytest.raises(InvalidRun, match="unsupported"):
        probe_run.build_embedder(unsupported)

    missing_dimension = tmp_path / "missing-dimension"
    _write(
        missing_dimension / "config.toml",
        PROJECTION_BYTES.replace(b"dimension = 64\n", b""),
    )
    with pytest.raises(InvalidRun, match="dimension"):
        probe_run.build_embedder(missing_dimension)


def test_verify_projection_real_mismatch_and_shape(tmp_path: Path) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    home = tmp_path / "home"
    _write(home / "config.toml", PROJECTION_BYTES)
    probe_run.verify_projection(home, PROJECTION_BYTES)
    bad_value = PROJECTION_BYTES.replace(b"max_length = 1024", b"max_length = 512")
    with pytest.raises(InvalidRun, match="projection mismatch: storage.embed.max_length"):
        probe_run.verify_projection(home, bad_value)
    _write(home / "config.toml", PROJECTION_BYTES.replace(b"max_length = 1024\n", b""))
    with pytest.raises(InvalidRun, match="projection mismatch: storage.embed.max_length"):
        probe_run.verify_projection(home, PROJECTION_BYTES)
    _write(home / "config.toml", PROJECTION_BYTES)
    extra_projection = PROJECTION_BYTES + b"[extra]\nkey = 1\n"
    with pytest.raises(InvalidRun, match="projection mismatch: extra.key"):
        probe_run.verify_projection(home, extra_projection)
    with pytest.raises(InvalidRun):
        probe_run.verify_projection(home, b"not toml [")


def test_effective_config_applies_settings_db_overlay_and_fails_closed(tmp_path: Path) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        PROJECTION_TEXT + "[dream]\nauto_trigger = false\nidle_min_sec = 5\n",
        encoding="utf-8",
    )
    connection = sqlite3.connect(home / "meta.db")
    connection.execute("CREATE TABLE config (key TEXT, value TEXT, version INTEGER, updated_at TEXT)")
    connection.execute(
        "INSERT INTO config VALUES (?, ?, ?, ?)",
        ("dream.auto_trigger", json.dumps({"value": False}), 1, "t"),
    )
    connection.execute(
        "INSERT INTO config VALUES (?, ?, ?, ?)",
        ("dream.auto_trigger", json.dumps({"value": True}), 2, "t"),
    )
    connection.execute(
        "INSERT INTO config VALUES (?, ?, ?, ?)",
        ("unrelated.key", json.dumps({"value": 1}), 1, "t"),
    )
    connection.commit()
    connection.close()
    effective = probe_run.effective_config(home)
    dream = effective["dream"]
    assert isinstance(dream, dict)
    assert dream["auto_trigger"] is True
    assert dream["idle_min_sec"] == 5
    assert "unrelated" not in effective
    probe_run.verify_projection(home, PROJECTION_BYTES)

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "config.toml").write_bytes(PROJECTION_BYTES)
    connection = sqlite3.connect(broken / "meta.db")
    connection.execute("CREATE TABLE other (x INTEGER)")
    connection.commit()
    connection.close()
    with pytest.raises(InvalidRun, match="cannot read settings DB"):
        probe_run.effective_config(broken)


def test_measure_snapshot_reads_snapshot_copy_contents(snapshot_env: Any, tmp_path: Path) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    copy = tmp_path / "copy"
    shutil.copytree(snapshot_env.home, copy, copy_function=shutil.copy2)
    baseline = probe_run.measure_snapshot(copy, projection_bytes=PROJECTION_BYTES)
    assert baseline == snapshot_env.snapshot
    changed_projection = PROJECTION_BYTES.replace(b"rescue_floor = 0.15", b"rescue_floor = 0.25")
    from_projection = probe_run.measure_snapshot(copy, projection_bytes=changed_projection)
    assert from_projection["config_sha256"] != baseline["config_sha256"]
    assert from_projection["semantic_root_sha256"] != baseline["semantic_root_sha256"]
    assert from_projection["row_count"] == baseline["row_count"]
    assert from_projection["vector_sha256"] == baseline["vector_sha256"]
    assert from_projection["score_sha256"] == baseline["score_sha256"]
    assert from_projection["model_sha256"] == baseline["model_sha256"]
    model_file = copy / "models" / "bge-m3" / "model_quantized.onnx"
    model_file.write_bytes(model_file.read_bytes() + b"-changed")
    from_model = probe_run.measure_snapshot(copy, projection_bytes=changed_projection)
    assert from_model["model_sha256"] != from_projection["model_sha256"]
    assert from_model["config_sha256"] == from_projection["config_sha256"]
    assert from_model["semantic_root_sha256"] != from_projection["semantic_root_sha256"]
    assert from_model["corpus_manifest_sha256"] != from_projection["corpus_manifest_sha256"]


def test_claim_real_projection_mismatch_refuses(
    seam: Seam,
    boot_stub: BootStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    boot_stub.config_bytes = PROJECTION_BYTES.replace(b"max_length = 1024", b"max_length = 512")
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    assert replay_stub.calls == []
    assert not seam.reports_dir.exists()
    rows = seam.rows()
    assert rows[-1]["phase"] == "judge"
    assert rows[-1]["status"] == "started"
    assert not any(row["phase"] in {"guard", "judge"} and row["status"] == "finished" for row in rows)
    assert "projection mismatch: storage.embed.max_length" in capsys.readouterr().err


def test_run_cold_replays_filters_primary_and_counts_hits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    judge = _direct_set(
        "judge",
        [
            _direct_probe("P-1"),
            _direct_probe("P-2"),
            _direct_probe("P-3"),
            _direct_probe("P-4"),
            _direct_probe("S-1", stratum="self_cue"),
            _direct_probe("H-1", kind="honest_empty", verified=False),
            _direct_probe("U-1", verified=False),
        ],
    )
    tune = _direct_set("tune", [_direct_probe("T-1")])
    report = guards.GuardReport(
        verdict="pass",
        computed_presence={
            "P-1": True,
            "P-2": True,
            "P-3": True,
            "P-4": True,
            "S-1": True,
            "H-1": False,
            "U-1": False,
        },
        results=(guards.GuardResult("G1", True),),
    )
    states = {tmp_path / f"replay-{index}": str(index + 1) * 64 for index in range(3)}
    homes = [
        probe_run.HomeSample(
            home=home,
            config_file_sha256="c" * 64,
            work_home_state_sha256=state,
        )
        for home, state in states.items()
    ]
    calls: list[tuple[Path, tuple[Any, ...]]] = []

    def fake_serve(home: Path, requests: Any, *, timeout_s: float = 120.0) -> Any:
        home = Path(home)
        calls.append((home, tuple(requests)))
        outcomes = tuple(
            neutral_app.ProbeOutcome(
                qid=request.qid,
                hit=request.qid == "P-1",
                rank=1 if request.qid == "P-1" else None,
                tokens_used=2,
                served_ids=("golden-target",),
            )
            for request in requests
        )
        return neutral_app.ProbePass(
            outcomes=outcomes,
            digest_b=_digest_report(states[home]),
        )

    monkeypatch.setattr(neutral_app, "serve_probe_pass", fake_serve)
    verdict = probe_run.run_cold_replays(
        homes,
        judge_set=judge,
        tune_set=tune,
        guard_report=report,
        denominator=4,
        projection_bytes=PROJECTION_BYTES,
    )
    assert len(calls) == 3
    assert [home for home, _requests in calls] == [sample.home for sample in homes]
    for _home, requests in calls:
        assert [request.qid for request in requests] == ["P-1", "P-2", "P-3", "P-4"]
        assert all(request.profile_id == "default" for request in requests)
    assert (verdict.hits, verdict.n, verdict.misses) == (1, 4, 3)
    assert verdict.lower == pytest.approx(stats.clopper_pearson_lower(1, 4), abs=1e-12)
    assert verdict.passes is (verdict.lower >= 0.95)


def test_run_cold_replays_digest_drift_refuses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    judge = _direct_set("judge", [_direct_probe("P-1")])
    tune = _direct_set("tune", [_direct_probe("T-1")])
    report = guards.GuardReport(
        verdict="pass",
        computed_presence={"P-1": True},
        results=(guards.GuardResult("G1", True),),
    )
    home = tmp_path / "replay-0"
    sample = probe_run.HomeSample(home=home, config_file_sha256="c" * 64, work_home_state_sha256="1" * 64)

    def fake_serve(home_arg: Path, requests: Any, *, timeout_s: float = 120.0) -> Any:
        outcomes = tuple(
            neutral_app.ProbeOutcome(
                qid=request.qid, hit=True, rank=1, tokens_used=1, served_ids=("golden-target",)
            )
            for request in requests
        )
        return neutral_app.ProbePass(outcomes=outcomes, digest_b=_digest_report("2" * 64))

    monkeypatch.setattr(neutral_app, "serve_probe_pass", fake_serve)
    with pytest.raises(InvalidRun, match="replay digest drift"):
        probe_run.run_cold_replays(
            [sample],
            judge_set=judge,
            tune_set=tune,
            guard_report=report,
            denominator=1,
            projection_bytes=PROJECTION_BYTES,
        )


def test_run_cold_replays_disagreement_and_denominator_refuse(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    judge = _direct_set("judge", [_direct_probe("P-1")])
    tune = _direct_set("tune", [_direct_probe("T-1")])
    report = guards.GuardReport(
        verdict="pass",
        computed_presence={"P-1": True},
        results=(guards.GuardResult("G1", True),),
    )
    homes = [
        probe_run.HomeSample(
            home=tmp_path / f"replay-{index}",
            config_file_sha256="c" * 64,
            work_home_state_sha256=str(index + 1) * 64,
        )
        for index in range(2)
    ]
    states = {sample.home.name: sample.work_home_state_sha256 for sample in homes}

    def disagreeing_serve(home: Path, requests: Any, *, timeout_s: float = 120.0) -> Any:
        home = Path(home)
        hit = home.name == "replay-0"
        outcomes = tuple(
            neutral_app.ProbeOutcome(
                qid=request.qid,
                hit=hit,
                rank=1 if hit else None,
                tokens_used=1,
                served_ids=("golden-target",),
            )
            for request in requests
        )
        return neutral_app.ProbePass(outcomes=outcomes, digest_b=_digest_report(states[home.name]))

    monkeypatch.setattr(neutral_app, "serve_probe_pass", disagreeing_serve)
    with pytest.raises(InvalidRun, match="disagree"):
        probe_run.run_cold_replays(
            homes,
            judge_set=judge,
            tune_set=tune,
            guard_report=report,
            denominator=1,
            projection_bytes=PROJECTION_BYTES,
        )

    calls: list[Any] = []

    def never_serve(home: Path, requests: Any, *, timeout_s: float = 120.0) -> Any:
        calls.append((home, requests))
        return neutral_app.ProbePass(outcomes=(), digest_b=_digest_report("1" * 64))

    monkeypatch.setattr(neutral_app, "serve_probe_pass", never_serve)
    with pytest.raises(InvalidRun, match="denominator"):
        probe_run.run_cold_replays(
            homes[:1],
            judge_set=judge,
            tune_set=tune,
            guard_report=report,
            denominator=2,
            projection_bytes=PROJECTION_BYTES,
        )
    assert calls == []


def test_claim_precheck_rule5_without_spender_prints_no_spent_line(
    seam: Seam,
    boot_stub: BootStub,
    warm_stub: WarmStub,
    replay_stub: ReplayStub,
    guard_stub: GuardStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.seed_claim_ready()
    runledger.append_row(
        seam.row(
            "tune",
            "finished",
            run_id="ee" * 16,
            digest=seam.judge_digest,
            probe_set_phase="tune",
            report_sha256="e" * 64,
        )
    )
    before = seam.live.read_bytes()
    rc = probe_run.main(seam.args("claim"))
    assert rc != 0
    assert seam.live.read_bytes() == before
    assert boot_stub.calls == 0
    assert warm_stub.homes == []
    assert replay_stub.calls == []
    assert guard_stub.calls == []
    err = capsys.readouterr().err
    assert "rule 5:" in err
    assert "spent under O-26" not in err
    assert f"judge digest {seam.judge_digest} spent under O-26" not in err


def test_diagnose_order_writes_report_and_null_home_fields(
    seam: Seam,
    boot_stub: BootStub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import mnemoseed_local.eval.realcorpus_recall.probe_run as probe_run

    seam.init_genesis()
    calls: list[tuple[Path, tuple[Any, ...]]] = []

    def fake_serve(home: Path, requests: Any, *, timeout_s: float = 120.0) -> Any:
        calls.append((Path(home), tuple(requests)))
        outcomes = tuple(
            neutral_app.ProbeOutcome(
                qid=request.qid, hit=True, rank=1, tokens_used=3, served_ids=("golden-target",)
            )
            for request in requests
        )
        return neutral_app.ProbePass(outcomes=outcomes, digest_b=_digest_report("1" * 64))

    monkeypatch.setattr(neutral_app, "serve_probe_pass", fake_serve)
    assert probe_run.main(seam.args("diagnose-order")) == 0
    assert len(calls) == 2
    finished = next(
        row for row in seam.rows() if row["phase"] == "diagnostic_sequential" and row["status"] == "finished"
    )
    assert finished["config_file_sha256"] is None
    assert finished["work_home_state_sha256"] is None
    report_path = seam.reports_dir / f"{finished['run_id']}.json"
    assert report_path.is_file()
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["diagnostic_sequential"]["probe_set_digest"] == seam.tune_digest
    assert payload["diagnostic_sequential"]["flips"] == []
    capsys.readouterr()

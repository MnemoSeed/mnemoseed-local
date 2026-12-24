"""Tests for the isolated run ledger library."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local.eval.realcorpus_recall import cli, isolation, manifest, runledger
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

_ORIGINAL_REPO_ROOT = runledger.repo_root

_REV = "a" * 40
_D_T = "1" * 64
_D_J = "2" * 64
_D_J1 = "1a" * 32
_D_J2 = "3" * 64
_BASE = "4" * 64
_RULES = "5" * 64
_CONFIG = "6" * 64
_CONFIG_FILE = "7" * 64
_WORK_STATE = "8" * 64
_REPORT = "9" * 64
_CITED = "b" * 64
_OTHER = "d" * 64
_TS = "2026-12-19T00:00:00+00:00"
_MECH = {"constants": {"window": 3}, "module": "m", "module_sha256": "c" * 64}
_SNAP = {
    "corpus_manifest_sha256": "a" * 64,
    "config_sha256": "b" * 64,
    "embedder_model_version": "bge@snap",
    "row_count": 12,
    "vector_sha256": "c" * 64,
    "score_sha256": "d" * 64,
    "model_sha256": "e" * 64,
    "semantic_root_sha256": "f" * 64,
}
_FIELDS = (
    "schema",
    "seq",
    "utc",
    "run_id",
    "attempt_id",
    "phase",
    "status",
    "probe_set_digest",
    "probe_set_phase",
    "compared_probe_set_digest",
    "snapshot",
    "baseline_sha256",
    "tested_code_revision",
    "retrieval_surface_sha256",
    "rules_sha256",
    "config_sha256",
    "config_file_sha256",
    "work_home_state_sha256",
    "mechanism",
    "calibration_row_sha256",
    "guard_report_sha256",
    "outcome",
    "refusal",
    "report_sha256",
    "cited_report_sha256",
    "witness",
    "signer",
    "date",
    "prev_sha256",
    "row_sha256",
)
_APPENDABLE = tuple(name for name in _FIELDS if name not in {"seq", "utc", "prev_sha256", "row_sha256"})
_G = "01" * 16
_GA = "02" * 16
_K1 = "06" * 16
_K2 = "07" * 16
_T1 = "03" * 16
_T2 = "04" * 16
_T3 = "05" * 16
_C1 = "08" * 16
_C2 = "09" * 16
_C3 = "0a" * 16
_GB = "0b" * 16
_CX = "0c" * 16
_A1 = "0d" * 16
_A2 = "0e" * 16
_OUTCOME = {"hits": 2, "n": 10, "misses": 8, "lower": 0.2, "passes": False}


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _build_repo(repo: Path) -> None:
    _write(repo / "src" / "mnemoseed_local" / "__init__.py", b"")
    _write(repo / "src" / "mnemoseed_local" / "retrieve" / "hybrid.py", b"def recall():\n    return []\n")
    _write(repo / "src" / "mnemoseed_local" / "storage" / "drivers" / "lancedb_embedded.py", b"DRIVER = 1\n")
    _write(repo / "src" / "mnemoseed_local" / "eval" / "realcorpus_recall" / "sample.py", b"VALUE = 1\n")
    _write(repo / "src" / "mnemoseed_local" / "__pycache__" / "skip.pyc", b"pyc")
    _write(repo / "pyproject.toml", b'[project]\nname = "seam"\n')


def _default_row(
    phase: str,
    status: str,
    *,
    run_id: str,
    attempt_id: str,
    digest: str | None,
    surface: str,
) -> dict[str, Any]:
    row: dict[str, Any] = {name: None for name in _APPENDABLE}
    row["schema"] = runledger.ROW_SCHEMA
    row["run_id"] = run_id
    row["attempt_id"] = attempt_id
    row["phase"] = phase
    row["status"] = status
    row["tested_code_revision"] = _REV
    row["retrieval_surface_sha256"] = surface
    if phase == "genesis":
        row["signer"] = "owner"
        row["date"] = "2026-12-19"
        return row
    row["probe_set_digest"] = digest
    row["probe_set_phase"] = "judge" if phase in {"guard", "judge"} else "tune"
    row["snapshot"] = dict(_SNAP)
    row["baseline_sha256"] = _BASE
    row["rules_sha256"] = _RULES
    row["config_sha256"] = _CONFIG
    if phase == "guard" and status == "finished":
        row["compared_probe_set_digest"] = _D_T
        row["guard_report_sha256"] = _REPORT
        row["report_sha256"] = _REPORT
    elif phase == "funnel" and status == "finished":
        row["config_file_sha256"] = _CONFIG_FILE
        row["work_home_state_sha256"] = _WORK_STATE
        row["report_sha256"] = _REPORT
    elif phase == "tune" and status == "finished":
        row["report_sha256"] = _REPORT
    elif phase == "diagnostic_sequential" and status == "finished":
        row["report_sha256"] = _REPORT
    elif phase == "calibration":
        row["mechanism"] = dict(_MECH)
        if status == "finished":
            row["config_file_sha256"] = _CONFIG_FILE
            row["work_home_state_sha256"] = _WORK_STATE
            row["report_sha256"] = _REPORT
            row["cited_report_sha256"] = _CITED
    elif phase == "judge" and status == "finished":
        row["config_file_sha256"] = _CONFIG_FILE
        row["work_home_state_sha256"] = _WORK_STATE
        row["mechanism"] = dict(_MECH)
        row["guard_report_sha256"] = _REPORT
        row["report_sha256"] = _REPORT
        row["calibration_row_sha256"] = _CITED
        row["witness"] = {"name": "owner", "date": "2026-12-19"}
        row["outcome"] = dict(_OUTCOME)
    return row


class _Env:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.live = runledger.canonical_ledger_path(repo)
        self.committed = repo / runledger.COMMITTED_RELPATH
        self.surface = runledger.retrieval_surface_sha256(repo)

    def row(
        self,
        phase: str,
        status: str,
        *,
        run_id: str = "0" * 32,
        attempt_id: str | None = None,
        digest: str | None = None,
        **over: Any,
    ) -> dict[str, Any]:
        row = _default_row(
            phase,
            status,
            run_id=run_id,
            attempt_id=attempt_id or uuid.uuid4().hex,
            digest=digest,
            surface=self.surface,
        )
        row.update(over)
        return row

    def rows(self) -> list[dict[str, Any]]:
        text = self.live.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines()]


def _new_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "repo") -> _Env:
    repo = tmp_path / "repo" if name == "repo" else tmp_path / name / "repo"
    _build_repo(repo)
    monkeypatch.setattr(runledger, "repo_root", lambda: repo)
    return _Env(repo)


@pytest.fixture
def seam_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    env = _new_env(tmp_path, monkeypatch)
    assert isolation._same_or_within(runledger.canonical_ledger_path(runledger.repo_root()), tmp_path)
    return env.repo


@pytest.fixture
def env(seam_repo: Path) -> _Env:
    return _Env(seam_repo)


@pytest.fixture(autouse=True)
def _seam_is_isolated(tmp_path: Path) -> Any:
    if runledger.repo_root is not _ORIGINAL_REPO_ROOT:
        assert isolation._same_or_within(runledger.canonical_ledger_path(runledger.repo_root()), tmp_path)
    yield


def _oracle_sha(row: dict[str, Any]) -> str:
    payload = {key: value for key, value in row.items() if key != "row_sha256"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _line(row: dict[str, Any]) -> bytes:
    return json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"


def _complete(row: dict[str, Any], *, seq: int = 2, prev: str | None = None) -> dict[str, Any]:
    full: dict[str, Any] = {name: None for name in _FIELDS}
    full.update(row)
    full["seq"] = seq
    full["utc"] = _TS
    full["prev_sha256"] = prev or "0" * 64
    full.pop("row_sha256", None)
    full["row_sha256"] = _oracle_sha(full)
    return full


def _write_chain(path: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prev = "0" * 64
    encoded: list[bytes] = []
    written: list[dict[str, Any]] = []
    for index, row in enumerate(rows, 1):
        full: dict[str, Any] = {name: None for name in _FIELDS}
        full.update(row)
        full.pop("row_sha256", None)
        full["seq"] = index
        full["prev_sha256"] = prev
        full["utc"] = _TS
        full["row_sha256"] = _oracle_sha(full)
        prev = full["row_sha256"]
        encoded.append(_line(full))
        written.append(full)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(encoded))
    return written


def _custody_bytes(payload: dict[str, Any]) -> bytes:
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
    )


def _commit_snapshot(env: _Env, head_seq: int) -> list[dict[str, Any]]:
    lines = env.live.read_bytes().split(b"\n")[:-1]
    head = lines[:head_seq]
    rows = [json.loads(line.decode("utf-8")) for line in head]
    env.committed.mkdir(parents=True, exist_ok=True)
    (env.committed / runledger.SNAPSHOT_FILENAME).write_bytes(b"".join(line + b"\n" for line in head))
    custody = {
        "schema": runledger.CUSTODY_SCHEMA,
        "genesis_row_sha256": _oracle_sha(rows[0]),
        "head_seq": head_seq,
        "head_row_sha256": _oracle_sha(rows[-1]),
        "published_by": "PR #1",
        "published_at": "2026-12-19",
    }
    (env.committed / runledger.CUSTODY_FILENAME).write_bytes(_custody_bytes(custody))
    return rows


def _flat_identity(env: _Env, cal_sha: str, **over: Any) -> dict[str, Any]:
    identity: dict[str, Any] = {
        "calibration_row_sha256": cal_sha,
        "retrieval_surface_sha256": env.surface,
        "tested_code_revision": _REV,
        "rules_sha256": _RULES,
        "config_sha256": _CONFIG,
        "snapshot": dict(_SNAP),
        "baseline_sha256": _BASE,
        "mechanism.constants": dict(_MECH["constants"]),
        "mechanism.module_sha256": _MECH["module_sha256"],
    }
    identity.update(over)
    return identity


def _seed_published(env: _Env) -> dict[str, Any]:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    runledger.append_row(env.row("guard", "finished", run_id=_GA, digest=_D_J))
    runledger.append_row(env.row("funnel", "started", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("calibration", "started", run_id=_K1, digest=_D_T))
    runledger.append_row(env.row("calibration", "finished", run_id=_K1, digest=_D_T))
    rows = _commit_snapshot(env, 6)
    return {"rows": rows, "cal_sha": rows[5]["row_sha256"]}


def _candidate(env: _Env, cal_sha: str, *, run_id: str, digest: str, **over: Any) -> dict[str, Any]:
    return env.row(
        "judge",
        "finished",
        run_id=run_id,
        digest=digest,
        probe_set_phase="judge",
        calibration_row_sha256=cal_sha,
        **over,
    )


def _prepare_claim_tail(
    env: _Env,
    cal_sha: str,
    *,
    run_id: str,
    digest: str,
    outcome: dict[str, Any] | None = None,
    guard_section: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, Path]:
    chosen = dict(_OUTCOME) if outcome is None else dict(outcome)
    guard = {"verdict": "pass", "results": [{"id": "G1", "passed": True}]}
    if guard_section is not None:
        guard = guard_section
    path, sha = runledger.write_report(run_id, {"guard": guard, "judge": chosen})
    runledger.append_row(
        env.row(
            "guard",
            "finished",
            run_id=run_id,
            digest=digest,
            probe_set_phase="judge",
            report_sha256=sha,
            guard_report_sha256=sha,
            compared_probe_set_digest=_D_T,
        )
    )
    row = env.row(
        "judge",
        "finished",
        run_id=run_id,
        digest=digest,
        probe_set_phase="judge",
        calibration_row_sha256=cal_sha,
        guard_report_sha256=sha,
        report_sha256=sha,
        outcome=chosen,
    )
    return row, sha, path


def test_constants_and_public_surface() -> None:
    assert runledger.LEDGER_DIRNAME == "462-eval-ledger"
    assert runledger.LEDGER_FILENAME == "run-ledger.jsonl"
    assert runledger.COMMITTED_RELPATH == "docs/zh/eval/realcorpus-recall/run-ledger"
    assert runledger.SNAPSHOT_FILENAME == "snapshot.jsonl"
    assert runledger.CUSTODY_FILENAME == "custody.json"
    assert runledger.COMMITTED_RELPATHS == (
        "docs/zh/eval/realcorpus-recall/run-ledger/snapshot.jsonl",
        "docs/zh/eval/realcorpus-recall/run-ledger/custody.json",
    )
    assert runledger.FROZEN_RELPATHS == (
        "docs/zh/eval/realcorpus-recall/corpus_manifest.sha256",
        "docs/zh/eval/realcorpus-recall/queries-v1.json",
    )
    assert runledger.PROTECTED_RELPATHS == runledger.COMMITTED_RELPATHS + runledger.FROZEN_RELPATHS
    assert runledger.ROW_SCHEMA == "mnemoseed.run-ledger-row/1"
    assert runledger.CUSTODY_SCHEMA == "mnemoseed.run-ledger-custody/1"
    assert runledger.PHASES == (
        "genesis",
        "guard",
        "funnel",
        "tune",
        "calibration",
        "judge",
        "diagnostic_sequential",
    )
    assert runledger.GENESIS_PREV == "0" * 64
    assert runledger.InvalidRun is manifest.InvalidRun
    assert not hasattr(runledger, "CURRENT_RUN_FILENAME")
    assert not hasattr(runledger, "RUN_SCHEMA")


def test_frozen_relpaths_match_cli() -> None:
    assert runledger.FROZEN_RELPATHS == (
        cli.DEFAULT_PIN_PATH.as_posix(),
        cli.DEFAULT_QUERIES_PATH.as_posix(),
    )


def test_no_public_function_takes_a_ledger_path() -> None:
    import inspect

    for name in (
        "append_row",
        "verify_chain",
        "claim_allowed",
        "claim_precheck",
        "open_run",
        "write_report",
        "init_ledger",
        "publish_prefix",
        "check_published_prefix",
        "latest_calibration_row",
        "ledger_path",
        "committed_ledger_dir",
    ):
        signature = inspect.signature(getattr(runledger, name))
        assert "ledger" not in signature.parameters
        assert "path" not in signature.parameters
        assert "root" not in signature.parameters


def test_canonical_path_formula(env: _Env) -> None:
    assert runledger.repo_root() == env.repo
    assert (
        runledger.canonical_ledger_path(env.repo)
        == env.repo.parent / "runs" / "462-eval-ledger" / "run-ledger.jsonl"
    )
    assert (
        runledger.committed_ledger_dir()
        == env.repo / "docs" / "zh" / "eval" / "realcorpus-recall" / "run-ledger"
    )
    assert runledger.ledger_path() == env.live
    assert env.live.exists() is False


def test_append_chains_prev_hash(env: _Env) -> None:
    first = runledger.append_row(env.row("genesis", "finished", run_id=_G))
    second = runledger.append_row(env.row("funnel", "started", run_id=_T1, digest=_D_T))
    rows = env.rows()
    assert rows[0]["prev_sha256"] == "0" * 64
    assert rows[0]["row_sha256"] == first
    assert rows[1]["prev_sha256"] == rows[0]["row_sha256"] and rows[1]["seq"] == 2
    assert rows[1]["row_sha256"] == second
    assert rows[1]["utc"] == rows[0]["utc"] or rows[1]["utc"].endswith("+00:00")
    for index, row in enumerate(rows, 1):
        assert row["schema"] == runledger.ROW_SCHEMA
        assert row["seq"] == index
        assert row["row_sha256"] == _oracle_sha(row)
    lines = env.live.read_bytes().split(b"\n")[:-1]
    assert b"".join(line + b"\n" for line in lines) == env.live.read_bytes()
    assert lines[1] == json.dumps(rows[1], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    report = runledger.verify_chain()
    assert report.rows == 2
    assert report.head_seq == 2
    assert report.head_row_sha256 == rows[1]["row_sha256"]
    assert report.genesis_row_sha256 == rows[0]["row_sha256"]


def test_append_rejects_supplied_generated_fields(env: _Env) -> None:
    for key in ("seq", "prev_sha256", "row_sha256"):
        row = env.row("genesis", "finished", run_id=_G)
        row[key] = 7 if key == "seq" else "0" * 64
        with pytest.raises(InvalidRun):
            runledger.append_row(row)
        assert not env.live.exists()


def test_append_non_genesis_needs_existing_ledger(env: _Env) -> None:
    with pytest.raises(InvalidRun):
        runledger.append_row(env.row("funnel", "started", run_id=_T1, digest=_D_T))
    assert not env.live.exists()


def test_tampered_row_refused(env: _Env) -> None:
    _seed_published(env)
    raw = bytearray(env.live.read_bytes())
    start = raw.index(b'"attempt_id":"') + len(b'"attempt_id":"')
    raw[start] = ord("Z")
    env.live.write_bytes(bytes(raw))
    with pytest.raises(InvalidRun):
        runledger.verify_chain()


def test_deleted_ledger_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    env.live.unlink()
    with pytest.raises(InvalidRun, match=r"^rule 1:"):
        runledger.claim_allowed(row)


def test_fresh_path_refused(tmp_path: Path) -> None:
    with pytest.raises(InvalidRun, match="ledger path is not canonical"):
        runledger._open_ledger(tmp_path / "fresh.jsonl")


def test_missing_custody_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    (env.committed / runledger.CUSTODY_FILENAME).unlink()
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_allowed(row)


def test_live_ledger_not_extending_snapshot_refused(env: _Env) -> None:
    baseline = _seed_published(env)
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    lines = env.live.read_bytes().split(b"\n")[:-1]
    env.live.write_bytes(b"".join(line + b"\n" for line in lines[:3]))
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_allowed(row)


def test_unpublished_judge_run_refused(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(_candidate(env, baseline["cal_sha"], run_id=_CX, digest=_D_J))
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 3:"):
        runledger.claim_allowed(row)


def test_recreated_rows_refused(env: _Env) -> None:
    baseline = _seed_published(env)
    original = env.rows()
    copies = [dict(row) for row in original]
    copies[0]["signer"] = "someone-else"
    _write_chain(env.live, copies)
    assert runledger.verify_chain().rows == 6
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_allowed(row)


def test_own_started_row_allows_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    assert runledger.claim_allowed(row) is None


def test_guard_rows_allow_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    assert env.rows()[1]["phase"] == "guard"
    assert env.rows()[1]["run_id"] == _GA
    assert runledger.claim_allowed(row) is None


def test_foreign_started_row_does_not_spend_digest(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_CX, digest=_D_J, probe_set_phase="judge"))
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    assert runledger.claim_allowed(row) is None


def test_foreign_finished_judge_row_on_digest_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(_candidate(env, baseline["cal_sha"], run_id=_CX, digest=_D_J))
    runledger.publish_prefix("PR #1", "2026-12-19")
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_allowed(row)


def test_foreign_judge_row_and_started_partner_refused(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_CX, digest=_D_J, probe_set_phase="judge"))
    runledger.append_row(_candidate(env, baseline["cal_sha"], run_id=_CX, digest=_D_J))
    runledger.publish_prefix("PR #1", "2026-12-19")
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_allowed(row)


def test_interrupted_attempt_resume_same_run_allowed(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(
        env.row("judge", "started", run_id=_C1, attempt_id=_A1, digest=_D_J, probe_set_phase="judge")
    )
    resumed_run, resumed_attempt = runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)
    assert resumed_run == _C1
    assert resumed_attempt != _A1
    runledger.append_row(
        env.row(
            "judge", "started", run_id=_C1, attempt_id=resumed_attempt, digest=_D_J, probe_set_phase="judge"
        )
    )
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    assert runledger.claim_allowed(row) is None
    assert not (env.live.parent / "current-run.json").exists()


def test_new_run_id_same_judge_digest_refused(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(_candidate(env, baseline["cal_sha"], run_id=_CX, digest=_D_J))
    runledger.publish_prefix("PR #1", "2026-12-19")
    row = _candidate(env, baseline["cal_sha"], run_id=_C2, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_allowed(row)


def test_resume_after_other_command_does_not_burn_digest(env: _Env) -> None:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    runledger.append_row(
        env.row("judge", "started", run_id=_C1, attempt_id=_A1, digest=_D_J, probe_set_phase="judge")
    )
    runledger.append_row(env.row("guard", "finished", run_id=_GB, digest=_D_J))
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    runledger.append_row(env.row("calibration", "finished", run_id=_K1, digest=_D_T))
    runledger.publish_prefix("PR #1", "2026-12-19")
    rows = env.rows()
    new_cal_sha = rows[4]["row_sha256"]
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] == _C1
    row, _sha, _path = _prepare_claim_tail(env, new_cal_sha, run_id=_C1, digest=_D_J)
    assert runledger.claim_allowed(row) is None
    runledger.append_row(row)
    assert runledger.verify_chain().rows == 7


def test_open_run_reuses_only_matching_phase_and_digest(env: _Env) -> None:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J2)[0] != _C1
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] == _C1
    runledger.append_row(env.row("guard", "started", run_id=_GB, digest=_D_J2))
    assert runledger.open_run(command="funnel", phase="funnel", probe_set_digest=_D_J2)[0] != _GB
    with pytest.raises(InvalidRun):
        runledger.open_run(command="claim", phase="funnel", probe_set_digest=_D_T)
    with pytest.raises(InvalidRun):
        runledger.open_run(command="unknown", phase="judge", probe_set_digest=_D_J)


def test_judge_requires_calibration_binding(
    env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_published(env)
    row = _candidate(env, _OTHER, run_id=_C1, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row)
    row_absent = _candidate(env, None, run_id=_C1, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row_absent)
    env2 = _new_env(tmp_path, monkeypatch, "repo-cal-free")
    runledger.append_row(env2.row("genesis", "finished", run_id=_G))
    _commit_snapshot(env2, 1)
    candidate = _candidate(env2, None, run_id=_C1, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(candidate)


def test_stale_calibration_refused(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("calibration", "started", run_id=_K2, digest=_D_T))
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row)


def test_surface_change_in_storage_driver_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    assert runledger.claim_allowed(row) is None
    driver = env.repo / "src" / "mnemoseed_local" / "storage" / "drivers" / "lancedb_embedded.py"
    original = driver.read_bytes()
    driver.write_bytes(b"DRIVER = 2\n")
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row)
    driver.write_bytes(original)
    assert runledger.claim_allowed(row) is None


def test_surface_ignores_eval_package(env: _Env) -> None:
    before = runledger.retrieval_surface_sha256(env.repo)
    _write(env.repo / "src" / "mnemoseed_local" / "eval" / "realcorpus_recall" / "sample.py", b"VALUE = 2\n")
    _write(env.repo / "src" / "mnemoseed_local" / "eval" / "__pycache__" / "x.pyc", b"pyc")
    _write(env.repo / "src" / "mnemoseed_local" / "retrieve" / "__pycache__" / "x.pyc", b"pyc")
    _write(env.repo / "src" / "mnemoseed_local" / "retrieve" / "raw.pyc", b"pyc")
    assert runledger.retrieval_surface_sha256(env.repo) == before


def test_surface_known_answer(tmp_path: Path) -> None:
    root = tmp_path / "surface"
    files = {
        "src/mnemoseed_local/__init__.py": b"",
        "src/mnemoseed_local/retrieve/hybrid.py": b"hybrid\n",
        "src/mnemoseed_local/x.log": b"log\n",
        "pyproject.toml": b"[project]\n",
    }
    for relative, data in files.items():
        _write(root / relative, data)
    _write(root / "src" / "mnemoseed_local" / "eval" / "skip.py", b"skip\n")
    _write(root / "src" / "mnemoseed_local" / "__pycache__" / "skip.pyc", b"pyc")
    _write(root / "src" / "mnemoseed_local" / "retrieve" / "mod.pyc", b"pyc")
    expected = hashlib.sha256()
    expected.update(b"MNEMOSEED-SURFACE/2\n")
    for relative in sorted(files):
        digest = hashlib.sha256(files[relative]).hexdigest()
        expected.update(relative.encode("utf-8") + b"\0" + digest.encode("ascii") + b"\n")
    assert runledger.retrieval_surface_sha256(root) == expected.hexdigest()


def test_surface_rejects_symlink(env: _Env) -> None:
    target = env.repo / "src" / "mnemoseed_local" / "outside.py"
    _write(target, b"X = 1\n")
    link = env.repo / "src" / "mnemoseed_local" / "retrieve" / "link.py"
    try:
        os.symlink(target, link)
    except OSError, NotImplementedError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(InvalidRun):
        runledger.retrieval_surface_sha256(env.repo)


def test_revision_change_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J, tested_code_revision="b" * 40)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row)
    bad = env.row("funnel", "finished", run_id=_T2, digest=_D_T, tested_code_revision="unknown")
    with pytest.raises(InvalidRun):
        runledger.append_row(bad)


def test_config_file_change_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J, config_file_sha256=_OTHER)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row)


def test_config_sha256_change_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    snapshot = dict(_SNAP)
    snapshot["config_sha256"] = _OTHER
    row = _candidate(
        env, baseline["cal_sha"], run_id=_C1, digest=_D_J, config_sha256=_OTHER, snapshot=snapshot
    )
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row)


def test_work_home_state_sha256_change_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J, work_home_state_sha256=_OTHER)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row)


def test_baseline_change_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J, baseline_sha256=_OTHER)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_allowed(row)


_PHASE_STATUS = [("genesis", "finished")] + [
    (phase, status)
    for phase in ("guard", "funnel", "tune", "calibration", "judge", "diagnostic_sequential")
    for status in ("started", "finished")
]


@pytest.mark.parametrize("phase,status", _PHASE_STATUS)
@pytest.mark.parametrize("field", ["config_file_sha256", "work_home_state_sha256"])
def test_work_home_state_required_and_null_by_phase(env: _Env, phase: str, status: str, field: str) -> None:
    valid = env.row(phase, status, run_id=_K1 if phase == "calibration" else _T1, digest=_D_T)
    if phase == "judge":
        valid = env.row(phase, status, run_id=_C1, digest=_D_J, probe_set_phase="judge")
    if phase == "guard":
        valid = env.row(phase, status, run_id=_GA, digest=_D_J)
    runledger.validate_row(_complete(valid))
    required = phase in {"funnel", "calibration", "judge"} and status == "finished"
    broken = dict(valid)
    broken[field] = None if required else _OTHER
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(broken))


def test_all_seven_phases_append_cleanly(env: _Env) -> None:
    rows = [
        env.row("genesis", "finished", run_id=_G),
        env.row("guard", "started", run_id=_GA, digest=_D_J),
        env.row("guard", "finished", run_id=_GA, digest=_D_J),
        env.row("funnel", "started", run_id=_T1, digest=_D_T),
        env.row("funnel", "finished", run_id=_T1, digest=_D_T),
        env.row("tune", "finished", run_id=_K1, digest=_D_T),
        env.row("calibration", "started", run_id=_K1, digest=_D_T),
        env.row("calibration", "finished", run_id=_K1, digest=_D_T),
        env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"),
        env.row("judge", "finished", run_id=_C1, digest=_D_J, probe_set_phase="judge"),
        env.row("diagnostic_sequential", "finished", run_id=_K1, digest=_D_T),
    ]
    for row in rows:
        runledger.append_row(row)
    report = runledger.verify_chain()
    assert report.rows == len(rows)
    assert report.head_seq == len(rows)
    assert env.rows()[-1]["phase"] == "diagnostic_sequential"


def test_guard_row_cited_by_judge_row(env: _Env) -> None:
    baseline = _seed_published(env)
    outcome = dict(_OUTCOME)
    _path, sha = runledger.write_report(
        _C1, {"guard": {"verdict": "pass", "results": [{"passed": True}]}, "judge": outcome}
    )
    row = _candidate(
        env,
        baseline["cal_sha"],
        run_id=_C1,
        digest=_D_J,
        guard_report_sha256=sha,
        report_sha256=sha,
        outcome=outcome,
    )
    with pytest.raises(InvalidRun, match=r"^rule 6:"):
        runledger.claim_allowed(row)
    runledger.append_row(
        env.row(
            "guard",
            "finished",
            run_id=_C2,
            digest=_D_J,
            report_sha256=sha,
            guard_report_sha256=sha,
            compared_probe_set_digest=_D_T,
        )
    )
    with pytest.raises(InvalidRun, match=r"^rule 6:"):
        runledger.claim_allowed(row)
    runledger.append_row(
        env.row(
            "guard",
            "finished",
            run_id=_C1,
            digest=_D_J,
            report_sha256=sha,
            guard_report_sha256=sha,
            compared_probe_set_digest=_D_T,
        )
    )
    assert runledger.claim_allowed(row) is None


@pytest.mark.parametrize(
    "guard_section",
    [
        {"verdict": "fail", "results": [{"id": "G1", "passed": True}]},
        {"verdict": "pass", "results": [{"id": "G1", "passed": True}, {"id": "G2", "passed": False}]},
        {"verdict": "pass", "results": [{"id": "G1", "passed": 1}]},
    ],
)
def test_failed_guard_report_refuses_claim(env: _Env, guard_section: dict[str, Any]) -> None:
    baseline = _seed_published(env)
    row, _sha, _path = _prepare_claim_tail(
        env, baseline["cal_sha"], run_id=_C1, digest=_D_J, guard_section=guard_section
    )
    with pytest.raises(InvalidRun, match=r"^rule 6:"):
        runledger.claim_allowed(row)


def test_judge_finished_requires_exactly_one_of_outcome_and_refusal(
    env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = env.row("judge", "finished", run_id=_C1, digest=_D_J, probe_set_phase="judge")
    both = dict(candidate)
    both["refusal"] = "rule 4: refused"
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(both))
    neither = dict(candidate)
    neither["outcome"] = None
    neither["refusal"] = None
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(neither))
    non_judge = [
        ("genesis", "finished", env.row("genesis", "finished", run_id=_G)),
        ("guard", "finished", env.row("guard", "finished", run_id=_GA, digest=_D_J)),
        ("funnel", "finished", env.row("funnel", "finished", run_id=_T1, digest=_D_T)),
        ("tune", "finished", env.row("tune", "finished", run_id=_T1, digest=_D_T)),
        ("calibration", "finished", env.row("calibration", "finished", run_id=_K1, digest=_D_T)),
        (
            "diagnostic_sequential",
            "finished",
            env.row("diagnostic_sequential", "finished", run_id=_K1, digest=_D_T),
        ),
        ("judge", "started", env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge")),
    ]
    for _phase, _status, row in non_judge:
        broken = dict(row)
        broken["refusal"] = "rule 4: refused"
        broken["outcome"] = None
        with pytest.raises(InvalidRun):
            runledger.validate_row(_complete(broken))
    for message in (
        "rule x: bad",
        "rule 0: bad",
        "rule 9: bad",
        "rule 1:",
        "rule 1:  ",
        "see rule 2: bad",
    ):
        refused = dict(candidate)
        refused["outcome"] = None
        refused["refusal"] = message
        with pytest.raises(InvalidRun):
            runledger.validate_row(_complete(refused))
    good_messages = ("rule 6: guard report verdict is fail", "rule 7: witness date is not a calendar date")
    for index, message in enumerate(good_messages):
        refused_env = _new_env(tmp_path, monkeypatch, f"repo-refusal-{index}")
        seed = _seed_published(refused_env)
        refused = refused_env.row(
            "judge",
            "finished",
            run_id=_C1,
            digest=_D_J,
            probe_set_phase="judge",
            calibration_row_sha256=seed["cal_sha"],
            outcome=None,
            refusal=message,
        )
        digest = runledger.append_row(refused)
        assert digest == refused_env.rows()[-1]["row_sha256"]
        assert re.fullmatch(r"[0-9a-f]{64}", digest)


def test_refused_judge_row_spends_digest(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J2, probe_set_phase="judge"))
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J2)[0] == _C1
    refused = env.row(
        "judge",
        "finished",
        run_id=_CX,
        digest=_D_J,
        probe_set_phase="judge",
        calibration_row_sha256=baseline["cal_sha"],
        outcome=None,
        refusal="rule 4: refused after replay",
    )
    runledger.append_row(refused)
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] != _CX
    candidate = _candidate(env, baseline["cal_sha"], run_id=_C2, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 3:"):
        runledger.claim_allowed(candidate)
    runledger.publish_prefix("PR #1", "2026-12-19")
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_allowed(candidate)


def test_report_with_judge_object_spends_digest(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    before = env.live.read_bytes()
    report = {
        "guard": {"verdict": "pass", "results": [{"passed": True}]},
        "judge": {"hits": 0, "n": 10, "misses": 10, "lower": 0.0, "passes": False},
    }
    _path, _sha = runledger.write_report(_C1, report)
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] != _C1
    assert env.live.read_bytes() == before
    identity = _flat_identity(env, baseline["cal_sha"])
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_precheck(_D_J, run_id=_C2, identity=identity)
    (env.live.parent / "reports" / f"{_C1}.json").write_bytes(b"{not json")
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] != _C1
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_precheck(_D_J, run_id=_C2, identity=identity)
    runledger.write_report(_C1, {"guard": {"verdict": "pass", "results": [{"passed": True}]}})
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] == _C1
    assert env.live.read_bytes() == before


def test_guard_row_without_judge_row_spends_digest(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    runledger.append_row(env.row("guard", "finished", run_id=_C1, digest=_D_J))
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] != _C1
    identity = _flat_identity(env, baseline["cal_sha"])
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_precheck(_D_J, run_id=_C2, identity=identity)
    row = _candidate(env, baseline["cal_sha"], run_id=_C2, digest=_D_J)
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_allowed(row)


def test_witness_required(env: _Env) -> None:
    baseline = _seed_published(env)
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    assert runledger.claim_allowed(row) is None
    for witness in (
        None,
        {"name": "   ", "date": "2026-12-19"},
        {"name": "owner"},
        {"name": "owner", "date": "2026-02-30"},
        {},
    ):
        broken = dict(row)
        broken["witness"] = witness
        with pytest.raises(InvalidRun, match=r"^rule 7:"):
            runledger.claim_allowed(broken)


def test_io_failure_fail_closed(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_published(env)
    before = env.live.read_bytes()

    original_write = runledger.os.write

    def _boom(_fd: int, _data: bytes) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(runledger.os, "write", _boom)
    row = env.row("funnel", "finished", run_id=_T2, digest=_D_T)
    with pytest.raises(InvalidRun):
        runledger.append_row(row)
    monkeypatch.setattr(runledger.os, "write", original_write)
    assert env.live.read_bytes() == before


def test_genesis_requires_signer_and_date(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    unsigned = env.row("genesis", "finished", run_id=_G, signer=None)
    with pytest.raises(InvalidRun):
        runledger.append_row(unsigned)
    undated = env.row("genesis", "finished", run_id=_G, date=None)
    with pytest.raises(InvalidRun):
        runledger.append_row(undated)
    assert not env.live.exists()
    with pytest.raises(InvalidRun):
        runledger.init_ledger(signer=None)
    monkeypatch.setattr(runledger.manifest, "tested_code_revision", lambda: _REV)
    with pytest.raises(InvalidRun):
        runledger.init_ledger(signer="owner", date="2026-02-30")


def test_existing_ledger_refuses_second_genesis(env: _Env) -> None:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    with pytest.raises(InvalidRun):
        runledger.append_row(env.row("genesis", "finished", run_id="ff" * 16))


def test_canonical_row_known_answer() -> None:
    doc = {
        "schema": "s",
        "text": "café 猫",
        "row_sha256": "f" * 64,
        "a": 1,
        "nested": {"z": True, "b": None},
    }
    expected = '{"a":1,"nested":{"b":null,"z":true},"schema":"s","text":"café 猫"}'.encode()
    assert runledger.canonical_row(doc) == expected
    assert runledger.row_sha256(doc) == hashlib.sha256(expected).hexdigest()
    stripped = {key: value for key, value in doc.items() if key != "row_sha256"}
    assert runledger.canonical_row(stripped) == expected
    with pytest.raises(InvalidRun):
        runledger.canonical_row({"x": float("nan")})


def test_write_report_canonical_and_atomic(env: _Env) -> None:
    payload = {"b": 1, "a": "猫", "list": [True, None]}
    path, sha = runledger.write_report(_C1, payload)
    expected = '{"a":"猫","b":1,"list":[true,null]}\n'.encode()
    assert path == env.live.parent / "reports" / f"{_C1}.json"
    assert path.read_bytes() == expected
    assert sha == hashlib.sha256(expected).hexdigest()
    with pytest.raises(InvalidRun):
        runledger.write_report("NOT-A-RUN", payload)
    with pytest.raises(InvalidRun):
        runledger.write_report(_C1, {"x": float("nan")})


def test_open_run_writes_nothing(env: _Env) -> None:
    _seed_published(env)
    before = env.live.read_bytes()
    entries = sorted(path.relative_to(env.repo.parent).as_posix() for path in env.repo.parent.rglob("*"))
    result = runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)
    assert re.fullmatch(r"[0-9a-f]{32}", result[0])
    assert re.fullmatch(r"[0-9a-f]{32}", result[1])
    assert env.live.read_bytes() == before
    after = sorted(path.relative_to(env.repo.parent).as_posix() for path in env.repo.parent.rglob("*"))
    assert after == entries
    assert not (env.live.parent / "current-run.json").exists()


def test_latest_calibration_row(env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = _seed_published(env)
    row = runledger.latest_calibration_row()
    assert isinstance(row, runledger.LedgerRow)
    assert row.phase == "calibration"
    assert row.status == "finished"
    assert row.run_id == _K1
    assert row.row_sha256 == baseline["cal_sha"]
    runledger.append_row(env.row("calibration", "started", run_id=_K2, digest=_D_T))
    assert runledger.latest_calibration_row().run_id == _K1
    runledger.append_row(env.row("calibration", "finished", run_id=_K2, digest=_D_T))
    assert runledger.latest_calibration_row().run_id == _K2
    fresh = _new_env(tmp_path, monkeypatch, "repo-no-cal")
    runledger.append_row(fresh.row("genesis", "finished", run_id=_G))
    with pytest.raises(InvalidRun, match=r"^rule 4: no finished calibration row"):
        runledger.latest_calibration_row()


def test_init_seeds_from_committed_snapshot(env: _Env) -> None:
    _seed_published(env)
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    env.live.unlink()
    report = runledger.init_ledger()
    assert env.live.read_bytes() == snapshot.read_bytes()
    assert report.rows == 6
    assert report.head_seq == 6
    rows = env.rows()
    assert report.head_row_sha256 == rows[-1]["row_sha256"]
    assert report.genesis_row_sha256 == rows[0]["row_sha256"]
    again = runledger.init_ledger()
    assert again == report
    other = _new_env(env.repo.parent.parent, pytest.MonkeyPatch(), "repo-bad-first")
    bad = other.row("funnel", "started", run_id=_T1, digest=_D_T)
    _write_chain(other.live, [bad])
    with pytest.raises(InvalidRun):
        runledger.init_ledger()


def test_init_creates_genesis_once(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runledger.manifest, "tested_code_revision", lambda: _REV)
    report = runledger.init_ledger(signer="owner", date="2026-12-19")
    rows = env.rows()
    assert len(rows) == 1
    assert rows[0]["phase"] == "genesis"
    assert rows[0]["status"] == "finished"
    assert rows[0]["signer"] == "owner"
    assert rows[0]["date"] == "2026-12-19"
    assert rows[0]["prev_sha256"] == "0" * 64
    assert rows[0]["schema"] == runledger.ROW_SCHEMA
    assert rows[0]["tested_code_revision"] == _REV
    assert rows[0]["retrieval_surface_sha256"] == env.surface
    assert rows[0]["row_sha256"] == _oracle_sha(rows[0])
    assert report.rows == 1
    assert report.head_seq == 1
    assert report.genesis_row_sha256 == rows[0]["row_sha256"]
    before = env.live.read_bytes()
    assert runledger.init_ledger(signer="owner") == report
    assert env.live.read_bytes() == before


def test_publish_writes_canonical_custody(env: _Env) -> None:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    runledger.append_row(env.row("guard", "finished", run_id=_GA, digest=_D_J))
    runledger.append_row(env.row("funnel", "started", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("calibration", "started", run_id=_K1, digest=_D_T))
    runledger.append_row(env.row("calibration", "finished", run_id=_K1, digest=_D_T))
    rows = env.rows()
    genesis_sha = _oracle_sha(rows[0])
    head_sha = _oracle_sha(rows[-1])
    template = (
        '{"genesis_row_sha256":"%s","head_row_sha256":"%s","head_seq":6,'
        '"published_at":"2026-12-19","published_by":"PR #999",'
        '"schema":"mnemoseed.run-ledger-custody/1"}\n'
    )
    expected = (template % (genesis_sha, head_sha)).encode("utf-8")
    report = runledger.publish_prefix("PR #999", "2026-12-19")
    custody = env.committed / runledger.CUSTODY_FILENAME
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    assert custody.read_bytes() == expected
    assert snapshot.read_bytes() == env.live.read_bytes()
    assert report.head_seq == 6
    assert report.head_row_sha256 == head_sha
    assert report.genesis_row_sha256 == genesis_sha
    assert report.snapshot_sha256 == hashlib.sha256(env.live.read_bytes()).hexdigest()


def test_publish_default_date_is_utc_today(env: _Env) -> None:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    before = datetime.now(UTC).date().isoformat()
    runledger.publish_prefix("PR #7")
    after = datetime.now(UTC).date().isoformat()
    custody = json.loads((env.committed / runledger.CUSTODY_FILENAME).read_text(encoding="utf-8"))
    assert custody["published_at"] in {before, after}
    with pytest.raises(InvalidRun):
        runledger.publish_prefix("   ")
    with pytest.raises(InvalidRun):
        runledger.publish_prefix("PR #8", "2026-02-30")


def test_publish_refuses_non_extension(env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_published(env)
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    original_rows = env.rows()[:6]
    altered = [dict(row) for row in original_rows]
    altered[0]["signer"] = "intruder"
    _write_chain(snapshot, altered)
    altered_rows = [json.loads(line) for line in snapshot.read_text(encoding="utf-8").splitlines()]
    custody.write_bytes(
        _custody_bytes(
            {
                "schema": runledger.CUSTODY_SCHEMA,
                "genesis_row_sha256": _oracle_sha(altered_rows[0]),
                "head_seq": 6,
                "head_row_sha256": _oracle_sha(altered_rows[-1]),
                "published_by": "PR #1",
                "published_at": "2026-12-19",
            }
        )
    )
    snapshot_before = snapshot.read_bytes()
    custody_before = custody.read_bytes()
    with pytest.raises(InvalidRun):
        runledger.publish_prefix("PR #1", "2026-12-19")
    assert snapshot.read_bytes() == snapshot_before
    assert custody.read_bytes() == custody_before
    second = _new_env(tmp_path, monkeypatch, "repo-truncated")
    _seed_published(second)
    runledger.append_row(second.row("funnel", "finished", run_id=_T2, digest=_D_T))
    lines = second.live.read_bytes().split(b"\n")[:-1]
    second.live.write_bytes(b"".join(line + b"\n" for line in lines[:5]))
    snap2 = second.committed / runledger.SNAPSHOT_FILENAME
    snap2_before = snap2.read_bytes()
    with pytest.raises(InvalidRun):
        runledger.publish_prefix("PR #1", "2026-12-19")
    assert snap2.read_bytes() == snap2_before


def test_publish_refuses_when_nothing_is_new(env: _Env) -> None:
    _seed_published(env)
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    snap_before = snapshot.read_bytes()
    cust_before = custody.read_bytes()
    with pytest.raises(InvalidRun):
        runledger.publish_prefix("PR #1")
    assert snapshot.read_bytes() == snap_before
    assert custody.read_bytes() == cust_before


def test_publish_refuses_custody_mismatch(env: _Env) -> None:
    _seed_published(env)
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    snap_before = snapshot.read_bytes()
    rows = env.rows()[:6]
    for field, value in (("head_seq", 5), ("head_row_sha256", "0" * 64)):
        payload = {
            "schema": runledger.CUSTODY_SCHEMA,
            "genesis_row_sha256": _oracle_sha(rows[0]),
            "head_seq": 6,
            "head_row_sha256": _oracle_sha(rows[-1]),
            "published_by": "PR #1",
            "published_at": "2026-12-19",
        }
        payload[field] = value
        custody.write_bytes(_custody_bytes(payload))
        before = custody.read_bytes()
        with pytest.raises(InvalidRun):
            runledger.publish_prefix("PR #1")
        assert custody.read_bytes() == before
        assert snapshot.read_bytes() == snap_before


def test_publish_refuses_unsafe_committed_path(env: _Env) -> None:
    _seed_published(env)
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    snap_before = snapshot.read_bytes()
    custody.unlink()
    custody.mkdir()
    with pytest.raises(InvalidRun):
        runledger.publish_prefix("PR #1")
    assert snapshot.read_bytes() == snap_before
    assert custody.is_dir()


def test_publish_refuses_hardlinked_committed_path(env: _Env, tmp_path: Path) -> None:
    _seed_published(env)
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    snap_before = snapshot.read_bytes()
    spacer = tmp_path / "custody-spacer.json"
    spacer.write_bytes(custody.read_bytes())
    custody.unlink()
    try:
        os.link(spacer, custody)
    except OSError, NotImplementedError:
        pytest.skip("hardlinks unavailable")
    with pytest.raises(InvalidRun):
        runledger.publish_prefix("PR #1")
    assert snapshot.read_bytes() == snap_before


def test_claim_precheck_refuses_before_started(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(_candidate(env, baseline["cal_sha"], run_id=_CX, digest=_D_J))
    before = env.live.read_bytes()
    identity = _flat_identity(env, baseline["cal_sha"])
    with pytest.raises(InvalidRun, match=r"^rule 3:"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=identity)
    assert env.live.read_bytes() == before
    runledger.publish_prefix("PR #1", "2026-12-19")
    assert env.live.read_bytes() == before
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=identity)
    assert env.live.read_bytes() == before


def test_claim_precheck_ignores_open_started_row_of_other_run(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_CX, digest=_D_J, probe_set_phase="judge"))
    identity = _flat_identity(env, baseline["cal_sha"])
    assert runledger.claim_precheck(_D_J, run_id=_C1, identity=identity) is None
    runledger.append_row(env.row("guard", "finished", run_id=_GB, digest=_D_J))
    assert runledger.claim_precheck(_D_J, run_id=_C1, identity=identity) is None
    runledger.write_report(_CX, {"judge": {"hits": 0, "n": 10, "misses": 10, "lower": 0.0, "passes": False}})
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=identity)


def test_claim_precheck_needs_calibration_and_identity(
    env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = _seed_published(env)
    identity = _flat_identity(env, baseline["cal_sha"])
    assert runledger.claim_precheck(_D_J, run_id=_C1, identity=identity) is None
    runledger.append_row(env.row("calibration", "started", run_id=_K2, digest=_D_T))
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=identity)
    tampered = _flat_identity(env, baseline["cal_sha"], retrieval_surface_sha256="0" * 64)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=tampered)
    with pytest.raises(InvalidRun):
        runledger.claim_precheck(_D_J, run_id=_C1, identity={"retrieval_surface_sha256": "x"})
    nested = {key: value for key, value in identity.items() if not key.startswith("mechanism.")}
    nested["mechanism"] = dict(_MECH)
    with pytest.raises(InvalidRun):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=nested)
    no_cal = _new_env(tmp_path, monkeypatch, "repo-precheck-no-cal")
    runledger.append_row(no_cal.row("genesis", "finished", run_id=_G))
    _commit_snapshot(no_cal, 1)
    with pytest.raises(InvalidRun, match=r"^rule 4:"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=_flat_identity(no_cal, _OTHER))


def test_rule_message_prefix(env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _fresh(name: str) -> tuple[_Env, dict[str, Any]]:
        made = _new_env(tmp_path, monkeypatch, name)
        return made, _seed_published(made)

    cases: list[tuple[int, _Env, dict[str, Any], dict[str, Any]]] = []

    e1, b1 = _fresh("r1")
    row1 = _candidate(e1, b1["cal_sha"], run_id=_C1, digest=_D_J)
    e1.live.unlink()
    cases.append((1, e1, b1, row1))

    e2, b2 = _fresh("r2")
    row2 = _candidate(e2, b2["cal_sha"], run_id=_C1, digest=_D_J)
    (e2.committed / runledger.CUSTODY_FILENAME).unlink()
    cases.append((2, e2, b2, row2))

    e3, b3 = _fresh("r3")
    runledger.append_row(_candidate(e3, b3["cal_sha"], run_id=_CX, digest=_D_J))
    row3 = _candidate(e3, b3["cal_sha"], run_id=_C1, digest=_D_J)
    cases.append((3, e3, b3, row3))

    e4, b4 = _fresh("r4")
    row4 = _candidate(e4, _OTHER, run_id=_C1, digest=_D_J)
    cases.append((4, e4, b4, row4))

    e5, b5 = _fresh("r5")
    runledger.append_row(_candidate(e5, b5["cal_sha"], run_id=_CX, digest=_D_J))
    runledger.publish_prefix("PR #1", "2026-12-19")
    row5 = _candidate(e5, b5["cal_sha"], run_id=_C1, digest=_D_J)
    cases.append((5, e5, b5, row5))

    e6, b6 = _fresh("r6")
    row6 = _candidate(e6, b6["cal_sha"], run_id=_C1, digest=_D_J)
    cases.append((6, e6, b6, row6))

    e7, b7 = _fresh("r7")
    row7, _sha7, _path7 = _prepare_claim_tail(e7, b7["cal_sha"], run_id=_C1, digest=_D_J)
    row7 = dict(row7)
    row7["witness"] = {"name": " ", "date": "2026-12-19"}
    cases.append((7, e7, b7, row7))

    e8, b8 = _fresh("r8")
    row8, _sha8, _path8 = _prepare_claim_tail(e8, b8["cal_sha"], run_id=_C1, digest=_D_J)
    row8 = dict(row8)
    row8["outcome"] = {"hits": 1, "n": 10, "misses": 9, "lower": 0.2, "passes": False}
    cases.append((8, e8, b8, row8))

    for number, case_env, _base, row in cases:
        monkeypatch.setattr(runledger, "repo_root", lambda e=case_env: e.repo)
        with pytest.raises(InvalidRun) as excinfo:
            runledger.claim_allowed(row)
        assert str(excinfo.value).startswith(f"rule {number}:")


def test_ledger_path_checks_before_mkdir(env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*_args: Any, **_kwargs: Any) -> None:
        raise InvalidRun("blocked")

    monkeypatch.setattr(runledger.isolation, "validate_output", _blocked)
    with pytest.raises(InvalidRun):
        runledger.ledger_path()
    assert not (tmp_path / "runs").exists()


def test_verify_chain_rejects_framing(env: _Env) -> None:
    _seed_published(env)
    original = env.live.read_bytes()
    lines = original.split(b"\n")[:-1]
    first = lines[0]
    duplicate = first.replace(
        b'"schema":"mnemoseed.run-ledger-row/1"',
        b'"schema":"mnemoseed.run-ledger-row/1","schema":"mnemoseed.run-ledger-row/1"',
        1,
    )
    nan_line = first.replace(b'"rules_sha256":null', b'"rules_sha256":NaN', 1)
    spaced = json.dumps(json.loads(first.decode("utf-8")), sort_keys=True).encode("utf-8")
    variants = [
        b"\xef\xbb\xbf" + original,
        original.replace(b"\n", b"\r\n"),
        lines[0] + b"\n\n" + b"\n".join(lines[1:]) + b"\n",
        original[:-1],
        b"".join([duplicate + b"\n", *[line + b"\n" for line in lines[1:]]]),
        b"".join([nan_line + b"\n", *[line + b"\n" for line in lines[1:]]]),
        b"".join([spaced + b"\n", *[line + b"\n" for line in lines[1:]]]),
    ]
    for variant in variants:
        env.live.write_bytes(variant)
        with pytest.raises(InvalidRun):
            runledger.verify_chain()
    env.live.write_bytes(original)
    assert runledger.verify_chain().rows == 6


def test_verify_chain_rejects_bad_chain(env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_published(env)
    original = env.live.read_bytes()
    lines = original.split(b"\n")[:-1]
    second = json.loads(lines[1].decode("utf-8"))
    second["prev_sha256"] = "0" * 64
    second["row_sha256"] = _oracle_sha(second)
    bad_prev = b"".join([lines[0] + b"\n", _line(second), *[line + b"\n" for line in lines[2:]]])
    third = json.loads(lines[2].decode("utf-8"))
    third["seq"] = 9
    third["row_sha256"] = _oracle_sha(third)
    bad_seq = b"".join(
        [lines[0] + b"\n", lines[1] + b"\n", _line(third), *[line + b"\n" for line in lines[3:]]]
    )
    tampered_sha = json.loads(lines[1].decode("utf-8"))
    tampered_sha["row_sha256"] = "0" * 64
    bad_sha = b"".join([lines[0] + b"\n", _line(tampered_sha), *[line + b"\n" for line in lines[2:]]])
    for variant in (bad_prev, bad_seq, bad_sha):
        env.live.write_bytes(variant)
        with pytest.raises(InvalidRun):
            runledger.verify_chain()
    other = _new_env(tmp_path, monkeypatch, "repo-no-genesis")
    row = other.row("funnel", "started", run_id=_T1, digest=_D_T)
    _write_chain(other.live, [row])
    with pytest.raises(InvalidRun):
        runledger.verify_chain()
    env.live.write_bytes(original)


def test_validate_row_rejects_bad_shapes(env: _Env) -> None:
    valid = env.row("judge", "finished", run_id=_C1, digest=_D_J, probe_set_phase="judge")
    snapshot = dict(valid["snapshot"])
    snapshot["extra"] = "x"
    bad_snapshot = dict(valid, snapshot=snapshot)
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(bad_snapshot))
    short_snapshot = dict(valid)
    short_snapshot["snapshot"] = {k: v for k, v in _SNAP.items() if k != "row_count"}
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(short_snapshot))
    bad_outcome = dict(valid, outcome={"hits": 11, "n": 10, "misses": -1, "lower": 0.2, "passes": False})
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(bad_outcome))
    bool_outcome = dict(valid, outcome={"hits": True, "n": 10, "misses": 9, "lower": 0.2, "passes": False})
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(bool_outcome))
    bad_mech = dict(valid, mechanism={"constants": {}, "module": None})
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(bad_mech))
    bad_hex = dict(valid, retrieval_surface_sha256="XYZ")
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(bad_hex))
    missing = _complete(valid)
    missing.pop("signer")
    with pytest.raises(InvalidRun):
        runledger.validate_row(missing)
    extra = _complete(valid)
    extra["extra"] = 1
    with pytest.raises(InvalidRun):
        runledger.validate_row(extra)


def test_validate_row_accepts_all_phases(env: _Env) -> None:
    for phase, status in _PHASE_STATUS:
        if phase == "judge":
            row = env.row(phase, status, run_id=_C1, digest=_D_J, probe_set_phase="judge")
        else:
            row = env.row(phase, status, run_id=_K1, digest=_D_T)
        validated = runledger.validate_row(_complete(row))
        assert isinstance(validated, runledger.LedgerRow)
        assert validated.phase == phase
        assert validated.status == status


def _walk_a_setup(env: _Env) -> dict[str, Any]:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    runledger.append_row(env.row("guard", "finished", run_id=_GA, digest=_D_J))
    runledger.append_row(env.row("funnel", "started", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("funnel", "started", run_id=_T2, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    runledger.append_row(env.row("calibration", "started", run_id=_K1, digest=_D_T))
    runledger.append_row(env.row("calibration", "finished", run_id=_K1, digest=_D_T))
    runledger.publish_prefix("PR #1", "2026-12-19")
    rows = env.rows()
    cal_sha = rows[7]["row_sha256"]
    assert runledger.claim_precheck(_D_J, run_id=_C1, identity=_flat_identity(env, cal_sha)) is None
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    row, sha, path = _prepare_claim_tail(env, cal_sha, run_id=_C1, digest=_D_J)
    assert runledger.verify_chain().rows == 10
    assert runledger.claim_allowed(row) is None
    runledger.append_row(row)
    assert runledger.verify_chain().rows == 11
    runledger.publish_prefix("PR #1", "2026-12-19")
    return {"cal_sha": cal_sha, "sha": sha, "path": path}


def test_walk_a_first_claim(env: _Env) -> None:
    state = _walk_a_setup(env)
    assert state["sha"] == env.rows()[9]["report_sha256"]
    assert runledger.verify_chain().rows == 11
    assert runledger.verify_chain().head_seq == 11
    assert (env.committed / runledger.CUSTODY_FILENAME).is_file()
    rows = env.rows()
    assert [row["seq"] for row in rows] == list(range(1, 12))
    assert rows[9]["phase"] == "guard" and rows[9]["run_id"] == _C1
    assert rows[10]["phase"] == "judge" and rows[10]["status"] == "finished"
    assert rows[10]["outcome"] == _OUTCOME
    assert rows[10]["report_sha256"] == state["sha"]
    assert rows[8]["phase"] == "judge" and rows[8]["status"] == "started"


def test_walk_b_failed_claim_new_judge_set(env: _Env) -> None:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    runledger.append_row(env.row("guard", "finished", run_id=_GA, digest=_D_J1))
    runledger.append_row(env.row("funnel", "started", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("calibration", "started", run_id=_K1, digest=_D_T))
    runledger.append_row(env.row("calibration", "finished", run_id=_K1, digest=_D_T))
    _commit_snapshot(env, 6)
    rows = env.rows()
    cal_sha = rows[5]["row_sha256"]
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J1, probe_set_phase="judge"))
    row9, _sha9, _path9 = _prepare_claim_tail(
        env,
        cal_sha,
        run_id=_C1,
        digest=_D_J1,
        outcome={"hits": 4, "n": 10, "misses": 6, "lower": 0.2, "passes": False},
    )
    runledger.append_row(row9)
    before = env.live.read_bytes()
    identity = _flat_identity(env, cal_sha)
    with pytest.raises(InvalidRun, match=r"^rule 3:"):
        runledger.claim_precheck(_D_J2, run_id=_C2, identity=identity)
    assert env.live.read_bytes() == before
    runledger.publish_prefix("PR #1", "2026-12-19")
    new_claim = _candidate(env, cal_sha, run_id=_C3, digest=_D_J1)
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_allowed(new_claim)
    runledger.append_row(env.row("judge", "started", run_id=_C2, digest=_D_J2, probe_set_phase="judge"))
    row12, _sha12, _path12 = _prepare_claim_tail(env, cal_sha, run_id=_C2, digest=_D_J2)
    assert runledger.verify_chain().rows == 11
    assert runledger.claim_allowed(row12) is None
    runledger.append_row(row12)
    assert runledger.verify_chain().rows == 12


def test_walk_c_interrupted_resume(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(
        env.row("judge", "started", run_id=_C1, attempt_id=_A1, digest=_D_J, probe_set_phase="judge")
    )
    resumed_run, resumed_attempt = runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)
    assert resumed_run == _C1
    assert resumed_attempt != _A1
    runledger.append_row(
        env.row(
            "judge", "started", run_id=_C1, attempt_id=resumed_attempt, digest=_D_J, probe_set_phase="judge"
        )
    )
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    assert runledger.verify_chain().rows == 9
    assert runledger.claim_allowed(row) is None
    runledger.append_row(row)
    assert runledger.verify_chain().rows == 10
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] != _C1
    runledger.publish_prefix("PR #1", "2026-12-19")
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_allowed(_candidate(env, baseline["cal_sha"], run_id=_C2, digest=_D_J))


def test_walk_d_deleted_published_rows(env: _Env) -> None:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    runledger.append_row(env.row("guard", "finished", run_id=_GA, digest=_D_J1))
    runledger.append_row(env.row("funnel", "started", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T1, digest=_D_T))
    runledger.append_row(env.row("calibration", "started", run_id=_K1, digest=_D_T))
    runledger.append_row(env.row("calibration", "finished", run_id=_K1, digest=_D_T))
    runledger.publish_prefix("PR #1", "2026-12-19")
    cal_sha = env.rows()[5]["row_sha256"]
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J1, probe_set_phase="judge"))
    row9, _sha9, _path9 = _prepare_claim_tail(env, cal_sha, run_id=_C1, digest=_D_J1)
    runledger.append_row(row9)
    runledger.publish_prefix("PR #1", "2026-12-19")
    lines = env.live.read_bytes().split(b"\n")[:-1]
    env.live.write_bytes(b"".join(line + b"\n" for line in lines[:6]))
    assert runledger.verify_chain().rows == 6
    identity = _flat_identity(env, cal_sha)
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_precheck(_D_J2, run_id=_C2, identity=identity)
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_allowed(_candidate(env, cal_sha, run_id=_C2, digest=_D_J2))


def test_walk_e_recreated_file(env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = _seed_published(env)
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    env.live.unlink()
    env.live.write_bytes(snapshot.read_bytes())
    assert runledger.verify_chain().rows == 6
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    assert runledger.claim_allowed(row) is None
    runledger.append_row(row)
    assert runledger.verify_chain().rows == 9
    e2 = _new_env(tmp_path, monkeypatch, "repo-e2")
    base2 = _seed_published(e2)
    snapshot2 = e2.committed / runledger.SNAPSHOT_FILENAME
    original_rows = [json.loads(line) for line in snapshot2.read_text(encoding="utf-8").splitlines()]
    altered = [dict(row) for row in original_rows]
    altered[0]["signer"] = "rewritten"
    _write_chain(e2.live, altered)
    assert runledger.verify_chain().rows == 6
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=_flat_identity(e2, base2["cal_sha"]))
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_allowed(_candidate(e2, base2["cal_sha"], run_id=_C1, digest=_D_J))
    e3 = _new_env(tmp_path, monkeypatch, "repo-e3")
    base3 = _seed_published(e3)
    genesis_only = [e3.rows()[0]]
    _write_chain(e3.live, genesis_only)
    assert runledger.verify_chain().rows == 1
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=_flat_identity(e3, base3["cal_sha"]))
    with pytest.raises(InvalidRun, match=r"^rule 2:"):
        runledger.claim_allowed(_candidate(e3, base3["cal_sha"], run_id=_C1, digest=_D_J))


def test_walk_f_fresh_path(env: _Env, tmp_path: Path) -> None:
    _seed_published(env)
    fresh = tmp_path / "fresh.jsonl"
    fresh.write_bytes(env.live.read_bytes())
    with pytest.raises(InvalidRun, match="ledger path is not canonical"):
        runledger._open_ledger(fresh)
    with pytest.raises(InvalidRun, match="ledger path is not canonical"):
        runledger._open_ledger(tmp_path / "empty.jsonl")


def test_walk_g_tune_after_claim_then_new_judge_set(env: _Env) -> None:
    state = _walk_a_setup(env)
    runledger.append_row(env.row("funnel", "started", run_id=_T3, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T3, digest=_D_T))
    assert runledger.verify_chain().rows == 13
    identity = _flat_identity(env, state["cal_sha"])
    assert runledger.claim_precheck(_D_J2, run_id=_C2, identity=identity) is None
    runledger.append_row(env.row("judge", "started", run_id=_C2, digest=_D_J2, probe_set_phase="judge"))
    row, _sha, _path = _prepare_claim_tail(env, state["cal_sha"], run_id=_C2, digest=_D_J2)
    assert runledger.verify_chain().rows == 15
    assert runledger.claim_allowed(row) is None
    runledger.append_row(row)
    assert runledger.verify_chain().rows == 16
    assert runledger.verify_chain().head_seq == 16


def test_walk_h_interrupted_with_other_commands(env: _Env) -> None:
    _seed_published(env)
    runledger.append_row(
        env.row("judge", "started", run_id=_C1, attempt_id=_A1, digest=_D_J, probe_set_phase="judge")
    )
    runledger.append_row(env.row("guard", "started", run_id=_GB, digest=_D_J))
    runledger.append_row(env.row("guard", "finished", run_id=_GB, digest=_D_J))
    runledger.append_row(env.row("funnel", "started", run_id=_T2, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    runledger.append_row(env.row("calibration", "started", run_id=_K2, digest=_D_T))
    runledger.append_row(env.row("calibration", "finished", run_id=_K2, digest=_D_T))
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] == _C1
    resumed_run, resumed_attempt = runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)
    assert resumed_run == _C1
    assert resumed_attempt != _A1
    cal_sha = env.rows()[12]["row_sha256"]
    runledger.append_row(
        env.row(
            "judge", "started", run_id=_C1, attempt_id=resumed_attempt, digest=_D_J, probe_set_phase="judge"
        )
    )
    row, _sha, _path = _prepare_claim_tail(env, cal_sha, run_id=_C1, digest=_D_J)
    assert runledger.verify_chain().rows == 15
    assert runledger.claim_allowed(row) is None
    runledger.append_row(row)
    assert runledger.verify_chain().rows == 16


def test_walk_i_refusal_after_replays(env: _Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    _path, sha = runledger.write_report(
        _C1,
        {"guard": {"verdict": "pass", "results": [{"passed": True}]}, "judge": dict(_OUTCOME)},
    )
    row = _candidate(
        env,
        baseline["cal_sha"],
        run_id=_C1,
        digest=_D_J,
        guard_report_sha256=sha,
        report_sha256=sha,
        outcome=dict(_OUTCOME),
    )
    with pytest.raises(InvalidRun, match=r"^rule 6:"):
        runledger.claim_allowed(row)
    refused = dict(row)
    refused["outcome"] = None
    refused["refusal"] = "rule 6: guard report verdict is fail"
    runledger.append_row(refused)
    assert runledger.verify_chain().rows == 8
    identity = _flat_identity(env, baseline["cal_sha"])
    with pytest.raises(InvalidRun, match=r"^rule 3:"):
        runledger.claim_precheck(_D_J, run_id=_C2, identity=identity)
    runledger.publish_prefix("PR #1", "2026-12-19")
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_precheck(_D_J, run_id=_C2, identity=identity)
    assert runledger.claim_precheck(_D_J2, run_id=_C2, identity=identity) is None
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] != _C1
    fresh = _new_env(tmp_path, monkeypatch, "repo-open")
    base_open = _seed_published(fresh)
    runledger.append_row(fresh.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    assert (
        runledger.claim_precheck(_D_J, run_id=_C1, identity=_flat_identity(fresh, base_open["cal_sha"]))
        is None
    )
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] == _C1


def test_walk_j_host_kill_report_spent(env: _Env) -> None:
    _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    runledger.write_report(
        _C1,
        {"guard": {"verdict": "pass", "results": [{"passed": True}]}, "judge": dict(_OUTCOME)},
    )
    runledger.append_row(env.row("funnel", "started", run_id=_T2, digest=_D_T))
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    runledger.append_row(env.row("calibration", "started", run_id=_K2, digest=_D_T))
    runledger.append_row(env.row("calibration", "finished", run_id=_K2, digest=_D_T))
    assert runledger.verify_chain().rows == 11
    cal_sha = env.rows()[10]["row_sha256"]
    minted_run, _attempt = runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)
    assert minted_run != _C1
    before = env.live.read_bytes()
    identity = _flat_identity(env, cal_sha)
    with pytest.raises(InvalidRun, match=r"^rule 5:"):
        runledger.claim_precheck(_D_J, run_id=minted_run, identity=identity)
    assert env.live.read_bytes() == before
    assert runledger.claim_precheck(_D_J2, run_id=minted_run, identity=identity) is None
    (env.live.parent / "reports" / f"{_C1}.json").unlink()
    assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] == _C1


def test_committed_snapshot_is_valid_chain() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    ledger_dir = repo_root / "docs" / "zh" / "eval" / "realcorpus-recall" / "run-ledger"
    snapshot_path = ledger_dir / "snapshot.jsonl"
    custody_path = ledger_dir / "custody.json"
    if not snapshot_path.is_file() or not custody_path.is_file():
        pytest.skip("committed ledger snapshot is absent")
    raw = snapshot_path.read_bytes()
    lines = raw.split(b"\n")[:-1]
    assert lines, "snapshot must hold at least the genesis row"
    rows: list[dict[str, Any]] = []
    previous_sha = "0" * 64
    for index, line in enumerate(lines, 1):
        row = json.loads(line.decode("utf-8"))
        body = {key: value for key, value in row.items() if key != "row_sha256"}
        recomputed = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        assert row["row_sha256"] == recomputed
        assert row["seq"] == index
        assert row["prev_sha256"] == previous_sha
        previous_sha = recomputed
        rows.append(row)
    custody = json.loads(custody_path.read_text(encoding="utf-8"))
    first = rows[0]
    last = rows[-1]
    assert (
        custody["schema"] == "mnemoseed.run-ledger-custody/1"
        and custody["genesis_row_sha256"] == first["row_sha256"]
        and custody["head_seq"] == last["seq"]
        and custody["head_row_sha256"] == last["row_sha256"]
        and isinstance(custody["published_by"], str)
        and custody["published_by"].strip()
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", custody["published_at"])
    )


@pytest.mark.parametrize("bad", ["d" * 64, {"sha": "e" * 64}])
@pytest.mark.parametrize(
    "phase,status,field",
    [
        ("calibration", "started", "calibration_row_sha256"),
        ("calibration", "finished", "calibration_row_sha256"),
        ("judge", "started", "cited_report_sha256"),
        ("judge", "finished", "cited_report_sha256"),
    ],
)
def test_null_matrix_refuses_cross_phase_citation_fields(
    env: _Env, phase: str, status: str, field: str, bad: Any
) -> None:
    run_id = _K1 if phase == "calibration" else _C1
    digest = _D_T if phase == "calibration" else _D_J
    row = env.row(phase, status, run_id=run_id, digest=digest)
    runledger.validate_row(_complete(row))
    broken = dict(row)
    broken[field] = bad
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(broken))


def test_append_partial_write_rollback_success_preserves_original(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_published(env)
    before = env.live.read_bytes()
    original_write = runledger.os.write

    def _short_write(fd: int, data: bytes) -> int:
        original_write(fd, data[:10])
        return 10

    monkeypatch.setattr(runledger.os, "write", _short_write)
    with pytest.raises(InvalidRun, match="short write"):
        runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    assert env.live.read_bytes() == before


def test_append_partial_write_rollback_failure_surfaces_both_and_damages(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_published(env)
    before = env.live.read_bytes()
    original_write = runledger.os.write
    original_truncate = runledger.os.ftruncate

    def _partial_write(fd: int, data: bytes) -> int:
        original_write(fd, data[:10])
        raise OSError("disk full")

    def _failed_truncate(_fd: int, _size: int) -> None:
        raise OSError("truncate denied")

    monkeypatch.setattr(runledger.os, "write", _partial_write)
    monkeypatch.setattr(runledger.os, "ftruncate", _failed_truncate)
    with pytest.raises(InvalidRun) as excinfo:
        runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    message = str(excinfo.value)
    assert "disk full" in message and "truncate denied" in message
    damaged = env.live.read_bytes()
    assert damaged.startswith(before) and len(damaged) > len(before)
    monkeypatch.setattr(runledger.os, "write", original_write)
    monkeypatch.setattr(runledger.os, "ftruncate", original_truncate)
    with pytest.raises(InvalidRun):
        runledger.verify_chain()
    with pytest.raises(InvalidRun):
        runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    assert env.live.read_bytes() == damaged


def test_init_refuses_hardlinked_committed_seed(env: _Env, tmp_path: Path) -> None:
    _seed_published(env)
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    spacer = tmp_path / "snapshot-spacer.jsonl"
    spacer.write_bytes(snapshot.read_bytes())
    env.live.unlink()
    snapshot.unlink()
    try:
        os.link(spacer, snapshot)
    except OSError, NotImplementedError:
        pytest.skip("hardlinks unavailable")
    with pytest.raises(InvalidRun):
        runledger.init_ledger()
    assert not env.live.exists()


def test_init_refuses_symlinked_committed_seed(env: _Env, tmp_path: Path) -> None:
    _seed_published(env)
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    target = tmp_path / "snapshot-target.jsonl"
    target.write_bytes(snapshot.read_bytes())
    env.live.unlink()
    snapshot.unlink()
    try:
        os.symlink(target, snapshot)
    except OSError, NotImplementedError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(InvalidRun):
        runledger.init_ledger()
    assert not env.live.exists()


def test_init_seeds_valid_committed_path(env: _Env) -> None:
    _seed_published(env)
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    env.live.unlink()
    report = runledger.init_ledger()
    assert env.live.read_bytes() == snapshot.read_bytes()
    assert report.rows == 6


def test_publish_rolls_back_snapshot_on_custody_write_failure(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_published(env)
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    snap_before = snapshot.read_bytes()
    cust_before = custody.read_bytes()
    original = runledger._atomic_write

    def _fail_custody(path: Path, data: bytes) -> None:
        if path == custody:
            raise InvalidRun("custody denied")
        original(path, data)

    monkeypatch.setattr(runledger, "_atomic_write", _fail_custody)
    with pytest.raises(InvalidRun, match="custody denied"):
        runledger.publish_prefix("PR #2", "2026-12-19")
    assert snapshot.read_bytes() == snap_before
    assert custody.read_bytes() == cust_before
    monkeypatch.setattr(runledger, "_atomic_write", original)
    report = runledger.publish_prefix("PR #2", "2026-12-19")
    assert report.head_seq == 7
    assert snapshot.read_bytes() == env.live.read_bytes()


def test_publish_removes_new_snapshot_on_custody_write_failure(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    runledger.append_row(env.row("genesis", "finished", run_id=_G))
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    original = runledger._atomic_write

    def _fail_custody(path: Path, data: bytes) -> None:
        if path == custody:
            raise InvalidRun("custody denied")
        original(path, data)

    monkeypatch.setattr(runledger, "_atomic_write", _fail_custody)
    with pytest.raises(InvalidRun, match="custody denied"):
        runledger.publish_prefix("PR #1", "2026-12-19")
    assert not snapshot.exists()
    assert not custody.exists()
    monkeypatch.setattr(runledger, "_atomic_write", original)
    report = runledger.publish_prefix("PR #1", "2026-12-19")
    assert report.head_seq == 1


def test_publish_rollback_failure_raises_explicit_error(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_published(env)
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    original = runledger._atomic_write
    snapshot_calls = 0

    def _broken(path: Path, data: bytes) -> None:
        nonlocal snapshot_calls
        if path == custody:
            raise InvalidRun("custody denied")
        if path == snapshot:
            snapshot_calls += 1
            if snapshot_calls > 1:
                raise InvalidRun("restore denied")
        original(path, data)

    monkeypatch.setattr(runledger, "_atomic_write", _broken)
    with pytest.raises(InvalidRun) as excinfo:
        runledger.publish_prefix("PR #2", "2026-12-19")
    message = str(excinfo.value)
    assert "custody denied" in message and "rollback" in message and "restore denied" in message
    assert custody.read_bytes() != snapshot.read_bytes()


def test_publish_refuses_tampered_prefix_without_repair(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_published(env)
    runledger.append_row(env.row("funnel", "finished", run_id=_T2, digest=_D_T))
    snapshot = env.committed / runledger.SNAPSHOT_FILENAME
    custody = env.committed / runledger.CUSTODY_FILENAME
    altered = [dict(row) for row in env.rows()[:6]]
    altered[0]["signer"] = "intruder"
    _write_chain(snapshot, altered)
    snap_before = snapshot.read_bytes()
    cust_before = custody.read_bytes()

    def _forbidden(path: Path, data: bytes) -> None:
        raise AssertionError(f"publish must not write {path.name}")

    monkeypatch.setattr(runledger, "_atomic_write", _forbidden)
    with pytest.raises(InvalidRun):
        runledger.publish_prefix("PR #1", "2026-12-19")
    assert snapshot.read_bytes() == snap_before
    assert custody.read_bytes() == cust_before


def test_verify_chain_rejects_genesis_beyond_seq_one(env: _Env) -> None:
    _write_chain(
        env.live,
        [env.row("genesis", "finished", run_id=_G), env.row("genesis", "finished", run_id="ff" * 16)],
    )
    with pytest.raises(InvalidRun):
        runledger.verify_chain()


@pytest.mark.parametrize("constants", [[], "x", None, 3])
def test_validate_row_rejects_non_object_constants(env: _Env, constants: Any) -> None:
    row = env.row("judge", "finished", run_id=_C1, digest=_D_J, probe_set_phase="judge")
    mechanism = dict(_MECH)
    mechanism["constants"] = constants
    row["mechanism"] = mechanism
    with pytest.raises(InvalidRun):
        runledger.validate_row(_complete(row))


def test_claim_refuses_symlinked_reports_dir(env: _Env, tmp_path: Path) -> None:
    baseline = _seed_published(env)
    row, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    reports = env.live.parent / "reports"
    moved = tmp_path / "moved-reports"
    reports.rename(moved)
    os.symlink(moved, reports, target_is_directory=True)
    with pytest.raises(InvalidRun, match="report"):
        runledger.claim_allowed(row)


def test_claim_refuses_symlinked_report_file(env: _Env, tmp_path: Path) -> None:
    baseline = _seed_published(env)
    row, _sha, path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    target = tmp_path / "report-target.json"
    path.rename(target)
    os.symlink(target, path)
    with pytest.raises(InvalidRun, match="link"):
        runledger.claim_allowed(row)


def test_witness_impossible_date_refused_at_append_and_verify(env: _Env) -> None:
    baseline = _seed_published(env)
    bad = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    bad["witness"] = {"name": "owner", "date": "2026-02-30"}
    before = env.live.read_bytes()
    with pytest.raises(InvalidRun):
        runledger.append_row(bad)
    assert env.live.read_bytes() == before
    forged = env.rows()
    forged.append(bad)
    _write_chain(env.live, forged)
    with pytest.raises(InvalidRun):
        runledger.verify_chain()


def test_read_only_methods_do_not_create_ledger_directory(env: _Env) -> None:
    candidate = env.row("judge", "finished", run_id=_C1, digest=_D_J, probe_set_phase="judge")
    identity = _flat_identity(env, "0" * 64)
    calls = [
        lambda: runledger.verify_chain(),
        lambda: runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J),
        lambda: runledger.latest_calibration_row(),
        lambda: runledger.claim_allowed(candidate),
        lambda: runledger.claim_precheck(_D_J, run_id=_C1, identity=identity),
    ]
    for call in calls:
        with pytest.raises(InvalidRun):
            call()
        assert not (env.repo.parent / "runs").exists()


def test_empty_guard_results_refuses_claim(env: _Env) -> None:
    baseline = _seed_published(env)
    row, _sha, _path = _prepare_claim_tail(
        env,
        baseline["cal_sha"],
        run_id=_C1,
        digest=_D_J,
        guard_section={"verdict": "pass", "results": []},
    )
    with pytest.raises(InvalidRun, match=r"^rule 6:"):
        runledger.claim_allowed(row)


def _tree_state(root: Path) -> dict[str, bytes | None]:
    state: dict[str, bytes | None] = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        base = Path(current)
        for name in dirs:
            state[(base / name).relative_to(root).as_posix() + "/"] = None
        for name in files:
            path = base / name
            state[path.relative_to(root).as_posix()] = path.read_bytes()
    return state


def test_finished_judge_run_refuses_its_own_run_id_before_and_after_publish(env: _Env) -> None:
    baseline = _seed_published(env)
    runledger.append_row(env.row("judge", "started", run_id=_C1, digest=_D_J, probe_set_phase="judge"))
    completion, _sha, _path = _prepare_claim_tail(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    runledger.append_row(completion)
    candidate = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    identity = _flat_identity(env, baseline["cal_sha"])

    def _assert_refused() -> None:
        before = _tree_state(env.repo.parent)
        with pytest.raises(InvalidRun, match=r"^rule 3: run already has a finished judge row$"):
            runledger.claim_allowed(candidate)
        with pytest.raises(InvalidRun, match=r"^rule 3: run already has a finished judge row$"):
            runledger.claim_precheck(_D_J, run_id=_C1, identity=identity)
        assert runledger.open_run(command="claim", phase="judge", probe_set_digest=_D_J)[0] != _C1
        assert _tree_state(env.repo.parent) == before

    _assert_refused()
    runledger.publish_prefix("PR #1", "2026-12-19")
    _assert_refused()


@pytest.mark.parametrize("filename", [runledger.SNAPSHOT_FILENAME, runledger.CUSTODY_FILENAME])
def test_claim_reads_refuse_symlinked_committed_path(env: _Env, tmp_path: Path, filename: str) -> None:
    baseline = _seed_published(env)
    committed_path = env.committed / filename
    moved = tmp_path / f"moved-{filename}"
    moved.write_bytes(committed_path.read_bytes())
    committed_path.unlink()
    try:
        os.symlink(moved, committed_path)
    except OSError, NotImplementedError:
        pytest.skip("symlinks unavailable")
    candidate = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    identity = _flat_identity(env, baseline["cal_sha"])
    before = _tree_state(tmp_path)
    with pytest.raises(InvalidRun, match=r"^rule 2: committed path is a link$"):
        runledger.claim_allowed(candidate)
    with pytest.raises(InvalidRun, match=r"^rule 2: committed path is a link$"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=identity)
    with pytest.raises(InvalidRun, match=r"^rule 2: committed path is a link$"):
        runledger.check_published_prefix()
    assert _tree_state(tmp_path) == before


@pytest.mark.parametrize("filename", [runledger.SNAPSHOT_FILENAME, runledger.CUSTODY_FILENAME])
def test_claim_reads_refuse_hardlinked_committed_path(env: _Env, tmp_path: Path, filename: str) -> None:
    baseline = _seed_published(env)
    committed_path = env.committed / filename
    spacer = tmp_path / f"spacer-{filename}"
    spacer.write_bytes(committed_path.read_bytes())
    committed_path.unlink()
    try:
        os.link(spacer, committed_path)
    except OSError, NotImplementedError:
        pytest.skip("hardlinks unavailable")
    candidate = _candidate(env, baseline["cal_sha"], run_id=_C1, digest=_D_J)
    identity = _flat_identity(env, baseline["cal_sha"])
    before = _tree_state(tmp_path)
    with pytest.raises(InvalidRun, match=r"^rule 2: committed path is a hardlink$"):
        runledger.claim_allowed(candidate)
    with pytest.raises(InvalidRun, match=r"^rule 2: committed path is a hardlink$"):
        runledger.claim_precheck(_D_J, run_id=_C1, identity=identity)
    with pytest.raises(InvalidRun, match=r"^rule 2: committed path is a hardlink$"):
        runledger.check_published_prefix()
    assert _tree_state(tmp_path) == before


def test_write_report_refuses_linked_reports_dir(env: _Env, tmp_path: Path) -> None:
    _seed_published(env)
    reports = env.live.parent / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "marker.txt").write_text("keep", encoding="utf-8")
    moved = tmp_path / "moved-reports"
    reports.rename(moved)
    try:
        os.symlink(moved, reports, target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("symlinks unavailable")
    before = _tree_state(tmp_path)
    with pytest.raises(InvalidRun, match="reports directory is not a regular directory"):
        runledger.write_report(_C1, {"guard": {"verdict": "pass", "results": [{"passed": True}]}})
    assert _tree_state(tmp_path) == before
    assert not (moved / f"{_C1}.json").exists()

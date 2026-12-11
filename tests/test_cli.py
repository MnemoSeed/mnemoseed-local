"""CLI surface (A2 MVP): init writes a working config, verb dispatch returns
proper exit codes, config ops are loopback-only, and uninstall --purge stays
scoped to the app's own config home."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mnemoseed_local.cli import _opencode_mcp_registered, build_parser, main, models_contain
from mnemoseed_local.config import default_config_toml, load_config
from mnemoseed_local.hardware import recommended_tier
from mnemoseed_local.llm.types import HealthReport
from mnemoseed_local.storage.dataset_identity import (
    DATASET_IDENTITY_MATCH,
    DATASET_IDENTITY_REPLACED,
    DATASET_IDENTITY_UNKNOWN,
    identity_sentence,
)
from mnemoseed_local.storage.score_coverage import gap_sentence


@pytest.fixture
def cli_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".mnemoseed-local"
    # One namespace: the CLI resolves the home from the config module when a
    # verb runs, so pinning it here reaches both the CLI and load_config().
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_DIR", home)
    monkeypatch.setattr("mnemoseed_local.config.CONFIG_PATH", home / "config.toml")
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    # Host-adapter path variables aim at the real user profile: they point
    # inside the sandbox home so no run can reach a real Claude config.
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv(
        "MNEMOSEED_CLAUDE_DESKTOP_CONFIG", str(tmp_path / "Claude" / "claude_desktop_config.json")
    )
    return home


def test_init_writes_a_working_config(cli_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["init"]) == 0
    config_path = cli_home / "config.toml"
    assert config_path.exists()
    cfg = load_config(config_path)
    assert cfg.preset == "embedded"
    assert cfg.baseurl == "http://localhost:7788"
    # fresh installs ship with no dream route: dreams defer until one is bound
    assert cfg.llm == {}
    # the A2 schedule trigger keys are present
    assert cfg.dream.floor_pool_points == 10.0
    assert cfg.dream.idle_min_sec == 900.0
    assert cfg.dream.hard_deadline_sec == 86400.0
    # AC2: the init template writes the mandatory isolated graph instance
    assert "isolated" in cfg.layer_instances("graph")


def test_init_refuses_to_overwrite_without_force(cli_home: Path, capsys) -> None:
    assert main(["init"]) == 0
    assert main(["init"]) == 1
    assert "already exists" in capsys.readouterr().out


def test_init_force_overwrites(cli_home: Path) -> None:
    assert main(["init"]) == 0
    (cli_home / "config.toml").write_text('preset = "embedded"\n', encoding="utf-8")
    assert main(["init", "--force"]) == 0
    assert load_config(cli_home / "config.toml").baseurl == "http://localhost:7788"


def test_default_config_toml_parses_clean() -> None:
    import tomllib

    tomllib.loads(default_config_toml())


def test_recall_against_a_down_daemon_is_a_clean_error(capsys) -> None:
    code = main(["recall", "pnpm", "--baseurl", "http://127.0.0.1:1"])
    assert code == 1
    assert "error:" in capsys.readouterr().err


def test_unknown_command_prints_help(capsys) -> None:
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["bogus"])


def test_config_get_requires_loopback(capsys) -> None:
    code = main(["config", "get", "--baseurl", "http://10.0.0.5:7788"])
    assert code == 1
    assert "loopback-only" in capsys.readouterr().err


def test_windows_task_scripts_are_included_in_the_wheel() -> None:
    import tomllib

    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    includes = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert includes["scripts/windows-logon-task.ps1"] == "mnemoseed_local/windows/windows-logon-task.ps1"
    assert includes["scripts/windows-logon.ps1"] == "mnemoseed_local/windows/windows-logon.ps1"


def test_uninstall_removes_owned_task_even_when_config_is_missing(
    cli_home: Path, monkeypatch, capsys
) -> None:
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("mnemoseed_local.cli.sys.platform", "win32")
    monkeypatch.setattr("subprocess.run", fake_run)
    assert main(["uninstall"]) == 0
    assert calls and "MnemoSeedLocalDaemon" in calls[0]
    assert "no mnemoseed-local data directory" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["missing-helper", "launch-error", "nonzero"])
def test_windows_uninstall_task_cleanup_fails_closed(
    cli_home: Path, monkeypatch, capsys, failure: str
) -> None:
    monkeypatch.setattr("mnemoseed_local.cli.sys.platform", "win32")
    scripts = (Path("task.ps1"), Path("boot.ps1"))
    if failure == "missing-helper":
        monkeypatch.setattr("mnemoseed_local.cli._task_script_paths", lambda: None)
    elif failure == "launch-error":
        monkeypatch.setattr("mnemoseed_local.cli._task_script_paths", lambda: scripts)
        monkeypatch.setattr(
            "subprocess.run", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("pwsh failed"))
        )
    else:
        monkeypatch.setattr("mnemoseed_local.cli._task_script_paths", lambda: scripts)
        monkeypatch.setattr(
            "subprocess.run",
            lambda *args, **kwargs: type(
                "Result", (), {"returncode": 7, "stdout": "", "stderr": "task cleanup failed"}
            )(),
        )

    result = main(["uninstall"])
    assert result == (7 if failure == "nonzero" else 1)
    assert capsys.readouterr().err


def test_uninstall_purge_deletes_only_the_config_home(cli_home: Path, monkeypatch, capsys) -> None:
    cli_home.mkdir(parents=True, exist_ok=True)
    config_file = cli_home / "config.toml"
    config_file.write_text('preset = "embedded"\n', encoding="utf-8")

    def fail_if_task_cleanup_is_touched(*args, **kwargs):
        raise AssertionError("non-Windows uninstall must not inspect a scheduled task")

    monkeypatch.setattr("mnemoseed_local.cli.sys.platform", "linux")
    monkeypatch.setattr("mnemoseed_local.cli._task_script_paths", fail_if_task_cleanup_is_touched)
    monkeypatch.setattr("subprocess.run", fail_if_task_cleanup_is_touched)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    assert main(["uninstall", "--purge"]) == 0
    assert not config_file.exists()
    assert not cli_home.exists()
    assert "data dir deleted" in capsys.readouterr().out


# ---------------------------------------------------------------- doctor


class _FakeDoctorStores:
    def close(self) -> None:
        pass


class _FakeDoctorLLM:
    def check(self) -> HealthReport:
        # The healthy fixture also reports the default dream model as pulled,
        # so the A3 "dream model" check passes alongside the "dream llm" probe.
        return HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]})


class _FakeDoctorRouter:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def resolve(self, role: str) -> _FakeDoctorLLM:
        del role
        return _FakeDoctorLLM()


def _mock_doctor_backend(cli_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run cmd_doctor offline: no storage assembly and no ollama network probe.
    The hermetic config home is already patched by the cli_home fixture (both
    the cli and the config module namespaces), so doctor loads the file the
    test wrote there. The hardware probes are patched too, so no real
    nvidia-smi / RAM lookup leaks the host's hardware into the report. The
    stale-plugin lane is patched as well: it reads the host's installed plugin
    bytes, which no offline fixture controls (its own hermetic test below
    pins it against a drifted copy under a temporary home)."""
    monkeypatch.setattr("mnemoseed_local.storage.factory.build_stores", lambda config: _FakeDoctorStores())
    monkeypatch.setattr("mnemoseed_local.llm.RoleRouter", _FakeDoctorRouter)
    monkeypatch.setattr("mnemoseed_local.hardware.probe_max_vram_gb", lambda: 0.0)
    monkeypatch.setattr("mnemoseed_local.hardware.probe_ram_gb", lambda: None)
    monkeypatch.setattr("mnemoseed_local.cli.OPENCODE_CONFIG_PATH", cli_home / "no-opencode.json")
    monkeypatch.setattr("mnemoseed_local.cli._stale_installed_plugin_warning", lambda: None)

    class _UnreachableDaemonClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def get(self, path: str) -> dict[str, int]:
            raise Exception("daemon unreachable")

    monkeypatch.setattr("mnemoseed_local.cli.DaemonClient", _UnreachableDaemonClient)


#: Every doctor fixture carries the mandatory isolated graph instance (AC2): a
#: missing instance is itself a FAILING doctor check, so the healthy-fixture
#: tests include it and only the dedicated missing-isolated test omits it.
_ISOLATED_BLOCK = '[storage.graph.instances.isolated]\ndriver = "sqlite_graph"\n'


def test_doctor_reports_window_gap_on_a_default_sized_ollama_ctx(cli_home: Path, monkeypatch, capsys) -> None:
    """D4 honesty: a 16384 window (the size the legacy factory route shipped)
    does not fit the 32000 delta ceiling, so the doctor check FAILS with the
    actionable hint (tier-coherent pairing lives on
    dream.delta_budget_ceiling_tokens — never in the driver)."""
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n'
        + _ISOLATED_BLOCK
        + '[dream.llm.dream]\ndriver = "ollama"\nmodel = "qwen3.5:9b"\nnum_ctx = 16384\n',
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "ctx window" in out
    assert "num_ctx=16384" in out
    assert "lower the delta ceiling or raise num_ctx" in out


def test_doctor_reports_small_num_ctx_with_fix_hint(cli_home: Path, monkeypatch, capsys) -> None:
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n'
        + _ISOLATED_BLOCK
        + '[dream.llm.dream]\ndriver = "ollama"\nmodel = "qwen3.5:9b"\nnum_ctx = 1024\n',
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "ctx window" in out
    assert "num_ctx=1024" in out
    assert "lower the delta ceiling or raise num_ctx" in out


def test_doctor_ctx_window_passes_when_num_ctx_fits(cli_home: Path, monkeypatch, capsys) -> None:
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n'
        + _ISOLATED_BLOCK
        + '[dream.llm.dream]\ndriver = "ollama"\nmodel = "qwen3.5:9b"\nnum_ctx = 40000\n',
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "ctx window" in out
    assert "all checks passed" in out


def test_doctor_rejects_non_integer_num_predict(cli_home: Path, monkeypatch, capsys) -> None:
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n'
        + _ISOLATED_BLOCK
        + '[dream.llm.dream]\ndriver = "ollama"\nmodel = "qwen3.5:9b"\n'
        'num_ctx = 40000\nnum_predict = "lots"\n',
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "num_predict must be an integer" in out


def test_doctor_delta_component_follows_config_ceiling(cli_home: Path, monkeypatch, capsys) -> None:
    """QA handoff: the doctor formula's delta component reads the
    dream.delta_budget_ceiling_tokens config key — lowering the ceiling makes
    a previously-failing window fit, WITHOUT touching num_ctx."""
    from mnemoseed_local.dream.delta import estimate_tokens
    from mnemoseed_local.dream.prompts import build_cache_prefix

    prefix = estimate_tokens(build_cache_prefix())
    margin = 2048  # DREAM_MARGIN_TOKENS_DEFAULT (num_predict unset)
    num_ctx = prefix + 5000 + margin + 16  # fits a 5000 ceiling, NOT the 32000 default
    route = f'[dream.llm.dream]\ndriver = "ollama"\nmodel = "qwen3.5:9b"\nnum_ctx = {num_ctx}\n'
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n' + _ISOLATED_BLOCK + "[dream]\ndelta_budget_ceiling_tokens = 5000\n" + route,
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "all checks passed" in out

    # the same window with the 32000 default ceiling fails the check
    (cli_home / "config.toml").write_text(
        f'preset = "embedded"\n{_ISOLATED_BLOCK}{route}',
        encoding="utf-8",
    )
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "lower the delta ceiling or raise num_ctx" in out


def test_doctor_skips_ctx_window_check_for_non_ollama_route(cli_home: Path, monkeypatch, capsys) -> None:
    """AC5: the ctx-window check (and its num_ctx hints) apply to the ollama
    driver only; a non-ollama route is skipped even with a tiny num_ctx."""
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n' + _ISOLATED_BLOCK + "[dream.llm.dream]\n"
        'driver = "openai_compatible"\n'
        'model = "deepseek-chat"\n'
        "num_ctx = 1024\n",  # far too small: would fail the ollama check
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "all checks passed" in out
    assert "not ollama" in out
    assert "lower the delta ceiling" not in out


def test_doctor_reports_missing_isolated_instance_with_fix_hint(cli_home: Path, monkeypatch, capsys) -> None:
    """AC2: doctor hard-checks the isolated graph instance — a config without
    it is a FAIL with a fix hint, never a silent downgrade."""
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text('preset = "embedded"\n', encoding="utf-8")
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "isolated" in out
    assert "storage.graph.instances.isolated" in out


# ------------------------------------------- A3 T5: doctor "dream model" check


def _write_doctor_config(cli_home: Path, extra: str = "") -> None:
    cli_home.mkdir(parents=True, exist_ok=True)
    # these tests exercise the model/tier checks, not the ctx window — give
    # the config an explicit window-coherent ollama route (there is no factory
    # route to inherit anymore) so the window math doesn't wash the target
    # check's outcome; when `extra` opens the role table itself, the key lands
    # inside it instead of declaring the table twice
    window = 'driver = "ollama"\nmodel = "qwen3.5:9b"\nnum_ctx = 40000\n'
    if "[dream.llm.dream]" not in extra:
        window = "[dream.llm.dream]\n" + window
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n' + _ISOLATED_BLOCK + extra + window,
        encoding="utf-8",
    )


def _router_class(report: HealthReport) -> type:
    """A RoleRouter stub whose dream LLM probe returns the given report."""

    class _ReportLLM:
        def check(self) -> HealthReport:
            return report

    class _ReportRouter:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def resolve(self, role: str) -> _ReportLLM:
            del role
            return _ReportLLM()

    return _ReportRouter


def test_doctor_dream_model_present(cli_home: Path, monkeypatch, capsys) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    report = HealthReport(ok=True, detail={"models": ["qwen3.5:9b", "bge-m3:latest"]})
    monkeypatch.setattr("mnemoseed_local.llm.RoleRouter", _router_class(report))
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[  ok] dream model: model 'qwen3.5:9b' present" in out


def test_doctor_dream_model_missing_fails_with_pull_hint(cli_home: Path, monkeypatch, capsys) -> None:
    """A pulled-list without the configured model is a FAIL with the pull hint
    — never a silent pull (A3 model-missing UX)."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    report = HealthReport(ok=True, detail={"models": ["someone-else:7b"]})
    monkeypatch.setattr("mnemoseed_local.llm.RoleRouter", _router_class(report))
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "model 'qwen3.5:9b' not pulled; run: ollama pull qwen3.5:9b" in out


def test_doctor_dream_model_server_unreachable(cli_home: Path, monkeypatch, capsys) -> None:
    """Server down is a FAIL with a start-ollama hint only (no pull advice)."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    report = HealthReport(ok=False, detail={"error": "connection refused"})
    monkeypatch.setattr("mnemoseed_local.llm.RoleRouter", _router_class(report))
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "ollama server unreachable (connection refused); start ollama first" in out
    assert "ollama pull" not in out


def test_doctor_cloud_dream_route_probes_the_provider(cli_home: Path, monkeypatch, capsys) -> None:
    """A configured cloud route is probed through the driver's check() — the
    old 'not ollama; check skipped' wording is gone; a healthy provider passes
    the check honestly."""
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n'
        + _ISOLATED_BLOCK
        + '[dream.llm.dream]\ndriver = "openai_compatible"\nmodel = "gpt-4o-mini"\nnum_ctx = 40000\n',
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    model_line = next(item for item in out.splitlines() if "dream model" in item)
    assert "probe ok" in model_line
    assert "not ollama" not in model_line
    assert "check skipped" not in model_line


def test_doctor_cloud_dream_route_probe_failure_fails_the_check(cli_home: Path, monkeypatch, capsys) -> None:
    """A cloud provider that fails its probe FAILS the model check with the
    provider's error surfaced — the same honesty as an unreachable ollama."""
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n'
        + _ISOLATED_BLOCK
        + '[dream.llm.dream]\ndriver = "openai_compatible"\nmodel = "gpt-4o-mini"\nnum_ctx = 40000\n',
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.llm.RoleRouter",
        _router_class(HealthReport(ok=False, detail={"error": "HTTP 401"})),
    )
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "provider probe failed (HTTP 401)" in out
    assert "ollama pull" not in out


def test_doctor_reports_no_dream_route_with_advisory(cli_home: Path, monkeypatch, capsys) -> None:
    """Route-optional doctor: a fresh install (no dream route anywhere) passes
    every dream check with the bind-a-model advisory — never an exception,
    never a KeyError, never a fake ollama instruction. The ensemble check
    stays the dormant-mode skip when the ensemble is off."""
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text('preset = "embedded"\n' + _ISOLATED_BLOCK, encoding="utf-8")
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    for check in ("dream llm", "dream model", "dream ctx window"):
        line = next(item for item in out.splitlines() if item.startswith("[  ok] " + check))
        assert "no dream route configured" in line
        assert "http://localhost:7788/#/config" in line
    assert "ensemble mode 'off'; verifier model check skipped" in out
    assert "ollama pull" not in out
    assert "ollama server unreachable" not in out


def test_doctor_ensemble_on_with_missing_verifier_route_is_advisory(
    cli_home: Path, monkeypatch, capsys
) -> None:
    """Ensemble opt-in without a bound verifier seat must not KeyError: the
    seat checks report the advisory and doctor stays green."""
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n' + _ISOLATED_BLOCK + '[dream]\nensemble = "verify"\n',
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "no dream_verifier route configured" in _verify_line(out)


def test_doctor_vote_on_with_no_seat_routes_is_advisory(cli_home: Path, monkeypatch, capsys) -> None:
    """Vote mode with neither dream_vote nor dream_verifier bound: the vote
    seat check reports the advisory (never a KeyError) and the vote ctx-window
    check skips."""
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text(
        'preset = "embedded"\n' + _ISOLATED_BLOCK + '[dream]\nensemble = "vote"\n',
        encoding="utf-8",
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "no dream_verifier route configured" in _verify_line(out)
    assert "verifier ctx window" in out


def test_doctor_report_lists_new_checks_in_order(cli_home: Path, monkeypatch, capsys) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "dream model" in out
    assert "hardware tier" in out
    assert out.index("dream llm") < out.index("dream model")
    # the informational tier line is config-only, before the storage assembly
    assert out.index("hardware tier") < out.index("storage")


# --------------------------------------- score coverage on status and doctor


def _status_health(score_coverage: dict[str, int] | None = None) -> dict:
    health: dict = {
        "preset": "embedded",
        "gate": {"ok": True},
        "capabilities": {},
        "recall": {"path": "split"},
    }
    if score_coverage is not None:
        health["score_coverage"] = score_coverage
    return health


def _run_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], health: dict
) -> tuple[int, str]:
    class _Client:
        profile_id = "default"

        def get(self, path: str) -> dict:
            if path == "/healthz":
                return health
            return {"config": {"dream": {"auto_trigger": False, "llm": {}}}}

    monkeypatch.setattr("mnemoseed_local.rest_client.resolve_client", lambda args: _Client())
    monkeypatch.setattr("mnemoseed_local.cli._refinement_state", lambda: None)
    code = main(["status"])
    return code, capsys.readouterr().out


def test_status_names_a_score_coverage_gap(monkeypatch, capsys) -> None:
    """The operator's own verb prints the shared sentence, not a paraphrase of it."""
    coverage = {"rows": 2, "score_rows": 1, "missing": 1}
    code, out = _run_status(monkeypatch, capsys, _status_health(coverage))

    assert code == 0
    line = next(line for line in out.splitlines() if line.startswith("score coverage:"))
    assert line == f"score coverage: {gap_sentence(coverage)}"
    assert out.index("recall: split") < out.index("score coverage:")


def test_status_is_silent_when_every_row_has_a_score_row(monkeypatch, capsys) -> None:
    code, out = _run_status(monkeypatch, capsys, _status_health({"rows": 2, "score_rows": 2, "missing": 0}))

    assert code == 0
    assert "score coverage" not in out


def test_status_is_silent_without_a_coverage_block(monkeypatch, capsys) -> None:
    """A daemon that reports no coverage leaves the line with nothing to say."""
    code, out = _run_status(monkeypatch, capsys, _status_health(None))

    assert code == 0
    assert "score coverage" not in out


def test_status_is_silent_on_a_partial_coverage_block(monkeypatch, capsys) -> None:
    """A block carrying only ``missing`` says nothing about the row counts."""
    health = _status_health(None)
    health["score_coverage"] = {"missing": 1}
    code, out = _run_status(monkeypatch, capsys, health)

    assert code == 0
    assert "score coverage" not in out


class _CoverageDoctorStores:
    """A stores object whose coverage is only readable while it is open."""

    def __init__(self, coverage: dict[str, int]) -> None:
        self._coverage = coverage
        self._open = True

    @property
    def score_coverage(self) -> dict[str, int]:
        assert self._open, "the coverage must be read before the stores are closed"
        return self._coverage

    async def close(self) -> None:
        self._open = False


class _UnreadableCoverageStores:
    """A stores object whose coverage read fails."""

    @property
    def score_coverage(self) -> dict[str, int]:
        raise RuntimeError("the vector layer is unreadable")

    async def close(self) -> None:
        pass


def _doctor_with_coverage(cli_home: Path, monkeypatch: pytest.MonkeyPatch, coverage: dict[str, int]) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.storage.factory.build_stores",
        lambda config: _CoverageDoctorStores(coverage),
    )


def test_doctor_fails_a_score_coverage_gap(cli_home: Path, monkeypatch, capsys) -> None:
    """A gap fails the checklist row, right after the storage it qualifies."""
    coverage = {"rows": 2, "score_rows": 1, "missing": 1}
    _doctor_with_coverage(cli_home, monkeypatch, coverage)

    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("[FAIL] score coverage"))
    assert row == f"[FAIL] score coverage: {gap_sentence(coverage)}"
    assert out.index("] storage:") < out.index("] score coverage:") < out.index("] dream llm:")


def test_doctor_reports_a_coverage_read_that_raises(cli_home: Path, monkeypatch, capsys) -> None:
    """A store that cannot be read fails the row with the error, not a traceback."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.storage.factory.build_stores", lambda config: _UnreadableCoverageStores()
    )

    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("[FAIL] score coverage"))
    assert "the vector layer is unreadable" in row


def test_doctor_passes_complete_score_coverage(cli_home: Path, monkeypatch, capsys) -> None:
    _doctor_with_coverage(cli_home, monkeypatch, {"rows": 2, "score_rows": 2, "missing": 0})

    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("[  ok] score coverage"))
    assert "none missing" in row


def test_doctor_omits_the_row_when_coverage_is_not_measured(cli_home: Path, monkeypatch, capsys) -> None:
    """A driver that does not measure coverage reports nothing, not a zero."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)

    assert main(["doctor"]) == 0
    assert "score coverage" not in capsys.readouterr().out


# --------------------------------------- dataset identity on status and doctor


def _with_index(health: dict, identity: str) -> dict:
    health["index"] = {"path": "split", "identity": identity}
    return health


def test_status_names_a_replaced_dataset_identity(monkeypatch, capsys) -> None:
    """The operator's verb prints the shared sentence, not a paraphrase of it."""
    code, out = _run_status(monkeypatch, capsys, _with_index(_status_health(None), DATASET_IDENTITY_REPLACED))

    assert code == 0
    line = next(line for line in out.splitlines() if line.startswith("dataset identity:"))
    assert line == f"dataset identity: {identity_sentence(DATASET_IDENTITY_REPLACED)}"


def test_status_names_an_unpaired_home(monkeypatch, capsys) -> None:
    code, out = _run_status(monkeypatch, capsys, _with_index(_status_health(None), DATASET_IDENTITY_UNKNOWN))

    assert code == 0
    line = next(line for line in out.splitlines() if line.startswith("dataset identity:"))
    assert line == f"dataset identity: {identity_sentence(DATASET_IDENTITY_UNKNOWN)}"


def test_status_is_silent_when_the_dataset_is_paired(monkeypatch, capsys) -> None:
    code, out = _run_status(monkeypatch, capsys, _with_index(_status_health(None), DATASET_IDENTITY_MATCH))

    assert code == 0
    assert "dataset identity" not in out


def test_status_is_silent_without_an_index_block(monkeypatch, capsys) -> None:
    code, out = _run_status(monkeypatch, capsys, _status_health(None))

    assert code == 0
    assert "dataset identity" not in out


class _IdentityDoctorStores:
    """A stores object whose coverage and index block live only while it is open."""

    def __init__(self, identity: str) -> None:
        self._identity = identity
        self._open = True

    @property
    def score_coverage(self) -> dict[str, int]:
        assert self._open
        return {"rows": 2, "score_rows": 2, "missing": 0}

    @property
    def index_state(self) -> dict:
        assert self._open, "the index block must be read before the stores are closed"
        return {"path": "split", "identity": self._identity}

    async def close(self) -> None:
        self._open = False


def _doctor_with_identity(cli_home: Path, monkeypatch: pytest.MonkeyPatch, identity: str) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.storage.factory.build_stores",
        lambda config: _IdentityDoctorStores(identity),
    )


def test_doctor_fails_a_replaced_dataset_identity(cli_home: Path, monkeypatch, capsys) -> None:
    """A failing checklist row, right after the coverage row it qualifies."""
    _doctor_with_identity(cli_home, monkeypatch, DATASET_IDENTITY_REPLACED)

    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("[FAIL] dataset identity"))
    assert row == f"[FAIL] dataset identity: {identity_sentence(DATASET_IDENTITY_REPLACED)}"
    assert out.index("] score coverage:") < out.index("] dataset identity:") < out.index("] dream llm:")


def test_doctor_fails_an_unpaired_dataset_identity(cli_home: Path, monkeypatch, capsys) -> None:
    """Anything that is not a pairing is a state the operator has to close."""
    _doctor_with_identity(cli_home, monkeypatch, DATASET_IDENTITY_UNKNOWN)

    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("[FAIL] dataset identity"))
    assert "mnemoseed-local migrate" in row


def test_doctor_passes_a_paired_dataset_identity(cli_home: Path, monkeypatch, capsys) -> None:
    _doctor_with_identity(cli_home, monkeypatch, DATASET_IDENTITY_MATCH)

    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if line.startswith("[  ok] dataset identity"))
    assert "records this dataset's id" in row


# ------------------------------------------- B1 T3: doctor "ensemble verifier" check


class _PerRoleLLM:
    def __init__(self, report: HealthReport) -> None:
        self._report = report

    def check(self) -> HealthReport:
        return self._report


def _per_role_router_class(reports: dict[str, HealthReport]) -> type:
    """A RoleRouter stub resolving each role to its own canned health probe
    (the dream route and the verify judging seat probe different models)."""

    class _PerRoleRouter:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def resolve(self, role: str) -> _PerRoleLLM:
            return _PerRoleLLM(reports[role])

    return _PerRoleRouter


def _verify_line(out: str) -> str:
    return next(line for line in out.splitlines() if "ensemble verifier" in line)


def test_doctor_verifier_check_skips_when_ensemble_off(cli_home: Path, monkeypatch, capsys) -> None:
    """The verifier judging seat is dormant with the ensemble off (factory
    default): the check reports the skip, never a false alarm."""
    _write_doctor_config(cli_home)  # default ensemble = "off"
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    assert "skipped" in _verify_line(capsys.readouterr().out)


def test_doctor_verifier_present_when_verify_on(cli_home: Path, monkeypatch, capsys) -> None:
    # B1.1: belt-and-braces config — the ctx-window check must clear too
    _write_doctor_config(
        cli_home,
        '[dream]\nensemble = "verify"\n'
        '[dream.llm.dream_verifier]\ndriver = "ollama"\nmodel = "gemma4:e4b"\nnum_ctx = 67000\n',
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.llm.RoleRouter",
        _per_role_router_class(
            {
                "dream": HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]}),
                "dream_verifier": HealthReport(ok=True, detail={"models": ["gemma4:e4b"]}),
            }
        ),
    )
    assert main(["doctor"]) == 0
    assert "[  ok] ensemble verifier: model 'gemma4:e4b' present" in capsys.readouterr().out


def test_doctor_verifier_missing_model_fails_with_pull_hint(cli_home: Path, monkeypatch, capsys) -> None:
    """Opted-in verify with a missing judge model is a FAIL with the pull hint
    — never a silent pull (the runtime fallback is the safety net, doctor is
    the honest report)."""
    _write_doctor_config(
        cli_home,
        '[dream]\nensemble = "verify"\n'
        '[dream.llm.dream_verifier]\ndriver = "ollama"\nmodel = "gemma4:e4b"\nnum_ctx = 67000\n',
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.llm.RoleRouter",
        _per_role_router_class(
            {
                "dream": HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]}),
                "dream_verifier": HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]}),
            }
        ),
    )
    assert main(["doctor"]) == 1
    line = _verify_line(capsys.readouterr().out)
    assert "model 'gemma4:e4b' not pulled; run: ollama pull gemma4:e4b" in line


def test_doctor_verifier_server_unreachable_fails_without_pull_advice(
    cli_home: Path, monkeypatch, capsys
) -> None:
    _write_doctor_config(
        cli_home,
        '[dream]\nensemble = "verify"\n'
        '[dream.llm.dream_verifier]\ndriver = "ollama"\nmodel = "gemma4:e4b"\nnum_ctx = 67000\n',
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.llm.RoleRouter",
        _per_role_router_class(
            {
                "dream": HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]}),
                "dream_verifier": HealthReport(ok=False, detail={"error": "connection refused"}),
            }
        ),
    )
    assert main(["doctor"]) == 1
    line = _verify_line(capsys.readouterr().out)
    assert "ollama server unreachable (connection refused); start ollama first" in line
    assert "ollama pull" not in line


def test_doctor_cloud_verifier_route_probes_the_provider(cli_home: Path, monkeypatch, capsys) -> None:
    """A configured cloud verifier seat is probed through the driver's check()
    — the old 'not ollama; check skipped' wording is gone."""
    _write_doctor_config(
        cli_home,
        '[dream]\nensemble = "verify"\n'
        '[dream.llm.dream_verifier]\ndriver = "openai_compatible"\nmodel = "judge"\n',
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    line = _verify_line(capsys.readouterr().out)
    assert "probe ok" in line
    assert "not ollama" not in line
    assert "skipped" not in line


def test_doctor_verifier_present_when_vote_on(cli_home: Path, monkeypatch, capsys) -> None:
    """B5 vote: seat B is an independent generator — ``dream_vote`` when
    configured, otherwise it falls back to the ``dream_verifier`` judging route
    (daemon ``_build_vote_llm`` — still distinct from the dream generator).
    Doctor validates the effective vote seat so the preflight stays consistent
    with the runtime fallback; a small verifier window would not have been
    noticed when the old skip hid the check."""
    _write_doctor_config(
        cli_home,
        '[dream]\nensemble = "vote"\n'
        '[dream.llm.dream_verifier]\ndriver = "ollama"\nmodel = "gemma4:e4b"\nnum_ctx = 67000\n',
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.llm.RoleRouter",
        _per_role_router_class(
            {
                "dream": HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]}),
                "dream_verifier": HealthReport(ok=True, detail={"models": ["gemma4:e4b"]}),
            }
        ),
    )
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[  ok] ensemble verifier: model 'gemma4:e4b' present" in out
    # vote without a dedicated dream_vote route falls back to dream_verifier
    assert "skipped" not in _verify_line(out)


def test_doctor_verifier_fallback_distinct_model_for_vote(cli_home: Path, monkeypatch, capsys) -> None:
    """B5 vote I1: when ``dream_vote`` is unconfigured the vote seat falls back
    to ``dream_verifier`` (daemon ``_build_vote_llm``). The fallback must be a
    distinct model from the dream generator — a same-model vote would degenerate
    to a duplicate pass."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    # dream and verifier share the same model — should fail distinct check
    monkeypatch.setattr(
        "mnemoseed_local.llm.RoleRouter",
        _per_role_router_class(
            {
                "dream": HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]}),
                "dream_verifier": HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]}),
            }
        ),
    )
    # configure same model for both roles via file
    cli_home.joinpath("config.toml").write_text(
        'preset = "embedded"\n'
        + _ISOLATED_BLOCK
        + '[dream]\nensemble = "vote"\n'
        + '[dream.llm.dream]\ndriver = "ollama"\nmodel = "qwen3.5:9b"\nnum_ctx = 40000\n'
        + '[dream.llm.dream_verifier]\ndriver = "ollama"\nmodel = "qwen3.5:9b"\nnum_ctx = 67000\n',
        encoding="utf-8",
    )
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "must be distinct" in _verify_line(out)


def test_doctor_vote_uses_dedicated_dream_vote_route_when_configured(
    cli_home: Path, monkeypatch, capsys
) -> None:
    """B5 vote: when ``[dream.llm.dream_vote]`` is configured, doctor validates
    that dedicated route (daemon ``_build_vote_llm`` resolves it first)."""
    _write_doctor_config(
        cli_home,
        '[dream]\nensemble = "vote"\n'
        '[dream.llm.dream_verifier]\ndriver = "ollama"\nmodel = "gemma4:e4b"\nnum_ctx = 67000\n'
        '[dream.llm.dream_vote]\ndriver = "ollama"\nmodel = "qwen3.5:7b"\nnum_ctx = 67000\n',
    )
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.llm.RoleRouter",
        _per_role_router_class(
            {
                "dream": HealthReport(ok=True, detail={"models": ["qwen3.5:9b"]}),
                "dream_verifier": HealthReport(ok=True, detail={"models": ["gemma4:e4b"]}),
                "dream_vote": HealthReport(ok=True, detail={"models": ["qwen3.5:7b"]}),
            }
        ),
    )
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[  ok] ensemble verifier: model 'qwen3.5:7b' present" in out


# ------------------------------------------- A3 T5: model name normalization


@pytest.mark.parametrize(
    ("models", "configured", "expected"),
    [
        (["qwen3.5:9b"], "qwen3.5:9b", True),  # tag matches exactly
        (["qwen3.5:9b"], "qwen3.5:7b", False),  # a different tag misses
        (["qwen3.5:9b"], "qwen3.5", False),  # tagless config never matches a pinned tag
        (["qwen3.5:latest"], "qwen3.5", True),  # tagless config matches name:latest
        (["qwen3.5"], "qwen3.5", True),  # bare server entry, tagless config
        (["qwen3.5"], "qwen3.5:latest", True),  # server entry eliding the default :latest tag
        (["qwen3.5:9b"], "qwen3.5:latest", False),  # latest config never matches a pinned tag
        (["qwen3.5:9b", "bge-m3:latest"], "bge-m3", True),
        ([], "qwen3.5:9b", False),  # empty inventory misses
    ],
)
def test_models_contain_name_normalization(models, configured, expected) -> None:
    assert models_contain(models, configured) is expected


# ------------------------------------------- A3 T5: doctor "hardware tier"


@pytest.mark.parametrize(
    ("vram", "ram", "expected"),
    [
        (21.9, None, "standard"),  # just below the advanced VRAM floor
        (22.0, None, "advanced"),  # VRAM >= 22 GiB
        (6.9, 8.0, "lite"),  # below both floors
        (7.0, None, "standard"),  # VRAM >= 7 qualifies even with unknown RAM
        (None, 29.9, "lite"),  # just below the RAM floor
        (None, 30.0, "standard"),  # RAM >= 30 GiB alone qualifies
        (6.9, 30.0, "standard"),  # the RAM leg qualifies without a GPU
        (None, None, "lite"),  # both probes unknown degrades to lite
    ],
)
def test_recommended_tier_boundaries(vram, ram, expected) -> None:
    assert recommended_tier(vram, ram) == expected


def test_doctor_hardware_tier_pinned_format(cli_home: Path, monkeypatch, capsys) -> None:
    """The tier line is a pinned machine-readable contract for the install
    script: probe seams are injected, the exact format is regex-pinned."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr("mnemoseed_local.hardware.probe_max_vram_gb", lambda: 12.0)
    monkeypatch.setattr("mnemoseed_local.hardware.probe_ram_gb", lambda: 32.0)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    line = next(item for item in out.splitlines() if "hardware tier" in item)
    detail = line.split("hardware tier: ", 1)[1]
    assert re.fullmatch(
        r'^recommended tier "(standard|lite|advanced)" \(vram=\d+GB, ram=\d+GB\); current tier "\w+"$',
        detail,
    )
    assert 'recommended tier "standard" (vram=12GB, ram=32GB); current tier "standard"' in out


def test_doctor_hardware_tier_mismatch_is_hint_only(cli_home: Path, monkeypatch, capsys) -> None:
    """Recommended != current is a hint, never a FAIL (check stays ok)."""
    _write_doctor_config(cli_home, '[dream]\nhardware_tier = "lite"\n')
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr("mnemoseed_local.hardware.probe_max_vram_gb", lambda: 24.0)
    monkeypatch.setattr("mnemoseed_local.hardware.probe_ram_gb", lambda: 64.0)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert 'recommended tier "advanced" (vram=24GB, ram=64GB); current tier "lite"' in out
    assert "all checks passed" in out


# ------------------------------------------- A3 T5: up start check


def _write_up_config(cli_home: Path, extra: str = "") -> None:
    cli_home.mkdir(parents=True, exist_ok=True)
    (cli_home / "config.toml").write_text('preset = "embedded"\n' + extra, encoding="utf-8")


def _fake_up_runtime(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Replace the storage stack and the daemon runner with call counters, so
    no real daemon boots during cmd_up tests."""
    calls = {"build_stores": 0, "run_server": 0}

    class _FakeUpStores:
        async def close(self) -> None:
            pass

    def _fake_build_stores(config: object) -> _FakeUpStores:
        calls["build_stores"] += 1
        return _FakeUpStores()

    def _fake_run_server(host: str, port: int) -> int:
        calls["run_server"] += 1
        return 0

    monkeypatch.setattr("mnemoseed_local.storage.factory.build_stores", _fake_build_stores)
    monkeypatch.setattr("mnemoseed_local.daemon.runner.run_server", _fake_run_server)
    return calls


def test_up_boots_when_dream_model_is_missing_but_does_not_pull(cli_home: Path, monkeypatch, capsys) -> None:
    """A missing dream model pauses only dream work; memory APIs still boot."""
    _write_up_config(cli_home)
    calls = _fake_up_runtime(monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.cli._dream_model_check",
        lambda config: (False, "model 'qwen3.5:9b' not pulled; run: ollama pull qwen3.5:9b"),
    )

    assert main(["up"]) == 0
    assert calls == {"build_stores": 1, "run_server": 1}
    assert "daemon on http://127.0.0.1:7788" in capsys.readouterr().out


def test_up_boots_when_ollama_is_unreachable(cli_home: Path, monkeypatch, capsys) -> None:
    _write_up_config(cli_home)
    calls = _fake_up_runtime(monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.llm.RoleRouter",
        _router_class(HealthReport(ok=False, detail={"error": "connection refused"})),
    )

    assert main(["up"]) == 0
    assert calls == {"build_stores": 1, "run_server": 1}
    assert "daemon on http://127.0.0.1:7788" in capsys.readouterr().out


def test_up_proceeds_when_dream_model_present(cli_home: Path, monkeypatch, capsys) -> None:
    _write_up_config(cli_home)
    calls = _fake_up_runtime(monkeypatch)
    monkeypatch.setattr(
        "mnemoseed_local.cli._dream_model_check",
        lambda config: (True, "model 'qwen3.5:9b' present"),
    )
    assert main(["up"]) == 0
    assert calls == {"build_stores": 1, "run_server": 1}
    assert "daemon on http://127.0.0.1:7788" in capsys.readouterr().out


def test_up_skips_model_preflight_for_non_ollama_route(cli_home: Path, monkeypatch, capsys) -> None:
    _write_up_config(
        cli_home,
        '[dream.llm.dream]\ndriver = "openai_compatible"\nmodel = "gpt-4o-mini"\n',
    )
    calls = _fake_up_runtime(monkeypatch)
    consulted: list[object] = []

    def _boom(config: object) -> tuple[bool, str]:
        consulted.append(config)
        raise AssertionError("a non-ollama route must not consult the model check")

    monkeypatch.setattr("mnemoseed_local.cli._dream_model_check", _boom)
    assert main(["up"]) == 0
    assert consulted == []
    assert calls == {"build_stores": 1, "run_server": 1}


def test_up_prints_not_configured_route_summary(cli_home: Path, monkeypatch, capsys) -> None:
    """A fresh install (no dream route) gets the honest not-configured summary,
    not an ollama-specific readiness note."""
    _write_up_config(cli_home)
    _fake_up_runtime(monkeypatch)
    assert main(["up"]) == 0
    out = capsys.readouterr().out
    assert "dream route: not configured (dreams deferred)" in out
    assert "Ollama readiness" not in out


def test_up_prints_ollama_route_summary_and_readiness_note(cli_home: Path, monkeypatch, capsys) -> None:
    _write_up_config(
        cli_home,
        '[dream.llm.dream]\ndriver = "ollama"\nmodel = "qwen3.5:9b"\n',
    )
    _fake_up_runtime(monkeypatch)
    assert main(["up"]) == 0
    out = capsys.readouterr().out
    assert "dream route: ollama/qwen3.5:9b @ http://localhost:11434" in out
    assert "Ollama readiness does not gate the memory daemon" in out


def test_up_prints_cloud_route_summary_without_ollama_note(cli_home: Path, monkeypatch, capsys) -> None:
    """The ollama-specific readiness note prints only for ollama routes; a
    cloud route gets the same summary shape with its own endpoint."""
    _write_up_config(
        cli_home,
        '[dream.llm.dream]\ndriver = "openai_compatible"\n'
        'model = "deepseek-chat"\nbase_url = "https://api.deepseek.com/v1"\n',
    )
    _fake_up_runtime(monkeypatch)
    assert main(["up"]) == 0
    out = capsys.readouterr().out
    assert "dream route: openai_compatible/deepseek-chat @ https://api.deepseek.com/v1" in out
    assert "Ollama readiness" not in out


def test_up_banner_reflects_the_db_primary_overlay(cli_home: Path, monkeypatch, capsys) -> None:
    """The settings DB is primary: an install whose DB holds the route but
    whose file lost it gets the restored-route summary — never the
    'not configured' line the pre-reconcile file view would print."""
    from mnemoseed_local.storage.drivers.sqlite_meta import SqliteMetaDriver

    _write_up_config(cli_home)
    meta_store = SqliteMetaDriver(path=str(cli_home / "meta.db"))
    for key, value in {
        "dream.llm.dream.driver": "ollama",
        "dream.llm.dream.model": "qwen3.5:9b",
        "dream.llm.dream.base_url": "http://localhost:11434",
    }.items():
        meta_store.set_config(key, {"value": value})
    _fake_up_runtime(monkeypatch)

    class _MetaStores:
        meta = meta_store

        async def close(self) -> None:
            pass

    monkeypatch.setattr("mnemoseed_local.storage.factory.build_stores", lambda config: _MetaStores())
    assert main(["up"]) == 0
    out = capsys.readouterr().out
    assert "dream route: ollama/qwen3.5:9b @ http://localhost:11434" in out
    assert "not configured" not in out


# ------------------------------------------- B2.12: doctor observability checks


def test_credential_rotate_writes_a_fresh_credential_and_names_the_path(
    cli_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rotation is a file operation, not an HTTP route: the new value lands in
    the config home and every client resolves it on its next request."""
    from mnemoseed_local.credential import CREDENTIAL_FILE_NAME, read_credential_at

    cli_home.mkdir(parents=True, exist_ok=True)
    assert main(["credential", "rotate"]) == 0
    rotated = read_credential_at(cli_home)
    out = capsys.readouterr().out
    assert str(cli_home / "secrets" / CREDENTIAL_FILE_NAME) in out
    assert main(["credential", "rotate"]) == 0
    assert read_credential_at(cli_home) != rotated


def test_a_refused_credential_is_reported_as_an_auth_failure(cli_home: Path, monkeypatch, capsys) -> None:
    """A 401 must never read as "daemon not running": the hint names the two
    causes that actually happen."""
    from mnemoseed_local.rest_client import DaemonRestError

    def _refused(args: object) -> object:
        raise DaemonRestError(401, "daemon credential required")

    monkeypatch.setattr("mnemoseed_local.rest_client.resolve_client", _refused)
    assert main(["off"]) == 1
    err = capsys.readouterr().err
    assert "MNEMOSEED_LOCAL_HOME" in err
    assert "credential rotate" in err
    assert "not running" not in err


def test_doctor_warns_about_an_installed_plugin_that_differs_from_the_shipped_bytes(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """A stale plugin does not error — it keeps calling the daemon the old way,
    which the credential boundary refuses. The doctor must name it, or capture
    stops silently after an upgrade."""
    import httpx

    from mnemoseed_local import cli
    from mnemoseed_local.hosts import install as hook_install

    real_stale_plugin_warning = cli._stale_installed_plugin_warning
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    # this lane's own subject: the shared fixture silences it, this test puts
    # the real one back against an isolated home holding a drifted copy
    monkeypatch.setattr("mnemoseed_local.cli._stale_installed_plugin_warning", real_stale_plugin_warning)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("OPENCODE_CONFIG_DIR", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(var, raising=False)
    # the real warning resolves its daemon base from the environment; aim it at
    # the unroutable loopback base so a doctor run cannot dial the live daemon
    monkeypatch.setenv("MNEMOSEED_LOCAL_BASEURL", hook_install.DETECTION_PROBE_BASE)
    probed_urls: list[str] = []
    real_get = httpx.get

    def _record_get(url: str, **kwargs: object) -> httpx.Response:
        probed_urls.append(url)
        return real_get(url, **kwargs)

    monkeypatch.setattr(httpx, "get", _record_get)
    root = tmp_path / ".config" / "opencode"
    target = hook_install.target_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    hook_install.install_plugin(root)
    target.write_bytes(b"// drifted plugin bytes\n")

    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[warn] stale plugin:" in out
    assert "hook install opencode" in out
    assert str(target) in out
    assert set(probed_urls) == {f"{hook_install.DETECTION_PROBE_BASE}/healthz"}


def _write_opencode_registration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str = "") -> Path:
    """Point the doctor's opencode-config seam at a hermetic file."""
    path = tmp_path / "opencode.json"
    path.write_text(body or '{"mcp": {"mnemoseed": {"type": "local"}}}', encoding="utf-8")
    monkeypatch.setattr("mnemoseed_local.cli.OPENCODE_CONFIG_PATH", path)
    return path


def _mock_daemon_activity(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ingests: int = 0,
    gateway_calls: int = 0,
    other_calls: int = 0,
    unreachable: bool = False,
) -> None:
    from mnemoseed_local.rest_client import DaemonUnavailableError

    class _ObservabilityClient:
        def __init__(self, base_url: str, **kwargs: object) -> None:
            self.base_url = base_url

        def get(self, path: str) -> dict[str, object]:
            del path
            if unreachable:
                raise DaemonUnavailableError("connection refused")
            counts = {"hook": ingests, "cli": other_calls}
            if gateway_calls:
                counts["mcp"] = gateway_calls
            return {
                "capture_ingest_count": ingests,
                "authenticated_actor_counts": counts,
            }

    monkeypatch.setattr("mnemoseed_local.cli.DaemonClient", _ObservabilityClient)


class _ProfileProbeStores:
    """Storage double exposing the captured-vs-registered profile seams."""

    class vector:
        @staticmethod
        def distinct_profile_ids() -> set[str]:
            return {"default", "typo-x"}

    class meta:
        @staticmethod
        def list_profiles() -> list[object]:
            return [type("P", (), {"profile_id": "default"})()]

    async def close(self) -> None:
        pass


def _mock_profile_probe_backend(cli_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr("mnemoseed_local.storage.factory.build_stores", lambda config: _ProfileProbeStores())


def test_doctor_warns_when_mcp_registered_but_never_connected(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Capture hooks ingest but the MCP gateway never reached the daemon — the
    exact silent-failure state that hid missing tools from sessions."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(monkeypatch, tmp_path)
    _mock_daemon_activity(monkeypatch, ingests=3, gateway_calls=0)
    assert main(["doctor"]) == 0, "warnings must not fail the doctor"
    out = capsys.readouterr().out
    assert "[warn] mcp injection:" in out
    assert (
        "MCP server registered but the gateway has made no authenticated call since the daemon booted" in out
    )
    assert "tools likely not injected into sessions" in out


def test_doctor_warns_when_only_other_actors_reached_the_daemon(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """Authenticated CLI traffic is not gateway traffic: the connected signal
    keys on the mcp actor, so a hooked-and-CLI'd daemon still names the
    missing-tools state."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(monkeypatch, tmp_path)
    _mock_daemon_activity(monkeypatch, ingests=3, gateway_calls=0, other_calls=5)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[warn] mcp injection:" in out


@pytest.mark.parametrize("body", ['{"mcp": {}}', "{ not json", '{"other": 1}'])
def test_doctor_stays_quiet_without_a_live_registration(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys, body: str
) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(monkeypatch, tmp_path, body)
    _mock_daemon_activity(monkeypatch, ingests=3, gateway_calls=0)
    assert main(["doctor"]) == 0
    assert "[warn]" not in capsys.readouterr().out


def test_namespace_absent_cli_and_gateway_still_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC-A3: no MCP tools registered in the host, yet the CLI and the stdio
    gateway still work."""
    from mnemoseed_local.mcp_gateway import server

    config = tmp_path / "opencode.json"
    config.write_text('{"mcp": {}}', encoding="utf-8")
    assert _opencode_mcp_registered(config) is False

    assert main(["instructions", "--surface", "generic"]) == 0
    assert capsys.readouterr().out.strip()

    class _Client:
        profile_id = "default"

        def post(self, path: str, body: dict[str, object] | None = None) -> dict[str, object]:
            del path, body
            return {"memory": {"entries": []}}

    result = server.call_tool(_Client(), "recall", {"query": "x"})  # type: ignore[arg-type]
    assert result["isError"] is False


def test_doctor_absent_opencode_config_skips_silently(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    monkeypatch.setattr("mnemoseed_local.cli.OPENCODE_CONFIG_PATH", tmp_path / "absent" / "opencode.json")
    _mock_daemon_activity(monkeypatch, ingests=3, gateway_calls=0)
    assert main(["doctor"]) == 0
    assert "[warn]" not in capsys.readouterr().out


_FACTORY_STDIO_ENTRY = """{"mcp": {"mnemoseed": {
  "type": "local",
  "command": ["mnemoseed-local", "mcp"],
  "enabled": true
}}}"""
_REMOTE_MCP_ENTRY = """{"mcp": {"servers": {"mnemoseed": {
  "type": "remote",
  "url": "http://localhost:7788/mcp",
  "oauth": false
}}}}"""


def test_doctor_warns_about_a_legacy_stdio_mcp_entry(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """The daemon serves the MCP tools over loopback HTTP on POST /mcp, so the
    factory stdio entry spawns a long-lived gateway process per host and
    connects the slow way; the doctor names it."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(monkeypatch, tmp_path, _FACTORY_STDIO_ENTRY)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[warn] legacy stdio mcp entry:" in out
    assert "POST /mcp" in out
    assert "restart the host" in out


def test_doctor_warns_about_a_legacy_stdio_entry_under_the_servers_map(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """The entry can live under either mcp map; the hint reads both."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(
        monkeypatch,
        tmp_path,
        '{"mcp": {"servers": {"mnemoseed": {"type": "local", "command": ["mnemoseed-local", "mcp"]}}}}',
    )
    assert main(["doctor"]) == 0
    assert "[warn] legacy stdio mcp entry:" in capsys.readouterr().out


def test_doctor_stays_quiet_about_a_remote_mcp_entry(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(monkeypatch, tmp_path, _REMOTE_MCP_ENTRY)
    assert main(["doctor"]) == 0
    assert "legacy stdio mcp entry" not in capsys.readouterr().out


def test_doctor_stays_quiet_about_a_foreign_stdio_mcp_entry(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(
        monkeypatch,
        tmp_path,
        '{"mcp": {"mnemoseed": {"type": "local", "command": ["other-tool", "mcp"]}}}',
    )
    assert main(["doctor"]) == 0
    assert "legacy stdio mcp entry" not in capsys.readouterr().out


def test_doctor_stays_quiet_when_gateway_connected(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(monkeypatch, tmp_path)
    _mock_daemon_activity(monkeypatch, ingests=3, gateway_calls=2)
    assert main(["doctor"]) == 0
    assert "[warn]" not in capsys.readouterr().out


def test_doctor_stays_quiet_without_capture_activity(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(monkeypatch, tmp_path)
    _mock_daemon_activity(monkeypatch, ingests=0, gateway_calls=0)
    assert main(["doctor"]) == 0
    assert "[warn]" not in capsys.readouterr().out


def test_doctor_stays_quiet_when_daemon_unreachable(
    cli_home: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)
    _write_opencode_registration(monkeypatch, tmp_path)
    _mock_daemon_activity(monkeypatch, ingests=3, gateway_calls=0, unreachable=True)
    assert main(["doctor"]) == 0
    assert "[warn]" not in capsys.readouterr().out


def test_doctor_flags_captured_profiles_missing_from_the_profiles_table(
    cli_home: Path, monkeypatch, capsys
) -> None:
    """#110: a typo'd profile_id presents as an empty namespace — doctor lists
    captured ids that have no profiles-table row."""
    _write_doctor_config(cli_home)
    _mock_profile_probe_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[warn] unknown profiles:" in out
    listed = out.split("no profiles-table row:", 1)[1].split(" - ", 1)[0]
    assert "default" not in listed
    assert "typo-x" in out
    assert "non-default namespaces may be intentional (MNEMOSEED_LOCAL_PROFILE_ID)" in out
    assert "empty memory" in out


def test_doctor_ignores_implicit_default_profile_with_no_row(cli_home: Path, monkeypatch, capsys) -> None:
    """#109: 'default' is the conventionally-known namespace — an intentionally
    empty profiles table on a single-user install must not cry wolf."""
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)

    class _DefaultOnlyStores:
        class vector:
            @staticmethod
            def distinct_profile_ids() -> set[str]:
                return {"default"}

        class meta:
            @staticmethod
            def list_profiles() -> list[object]:
                return []

        async def close(self) -> None:
            pass

    monkeypatch.setattr("mnemoseed_local.storage.factory.build_stores", lambda config: _DefaultOnlyStores())
    assert main(["doctor"]) == 0
    assert "[warn]" not in capsys.readouterr().out


def test_doctor_profile_check_quiet_when_every_id_is_registered(cli_home: Path, monkeypatch, capsys) -> None:
    _write_doctor_config(cli_home)
    _mock_doctor_backend(cli_home, monkeypatch)

    class _AllRegisteredVector:
        @staticmethod
        def distinct_profile_ids() -> set[str]:
            return {"default"}

    stores = _ProfileProbeStores()
    stores.vector = _AllRegisteredVector
    monkeypatch.setattr("mnemoseed_local.storage.factory.build_stores", lambda config: stores)
    assert main(["doctor"]) == 0
    assert "[warn]" not in capsys.readouterr().out


# ------------------------------------------- A3 T5: init guidance


def test_init_prints_next_steps_guidance(cli_home: Path, capsys) -> None:
    """No factory dream route: the next step is binding one via the console
    wizard, never an ollama pull."""
    assert main(["init"]) == 0
    out = capsys.readouterr().out
    assert "next steps:" in out
    assert "  1. mnemoseed-local doctor   (self-check incl. hardware tier)" in out
    assert "  2. bind a dream model in the console: http://localhost:7788/#/config" in out
    assert "  3. mnemoseed-local up" in out
    assert "ollama pull" not in out


# ---------------------------------------------------------------- profiles (#109)


class _FakeProfileDaemon:
    """Daemon double recording profile writes and answering the reads."""

    def __init__(self, base_url: str, **kwargs: object) -> None:
        self.base_url = base_url
        self.calls: list[tuple[str, str, object]] = []

    def get(self, path: str) -> dict[str, object]:
        self.calls.append(("GET", path, None))
        return {"profiles": [{"profile_id": "research", "display_name": "Research", "archived": False}]}

    def post(self, path: str, body: dict[str, object] | None = None) -> dict[str, object]:
        from mnemoseed_local.rest_client import DaemonRestError

        self.calls.append(("POST", path, body))
        assert body is not None
        if path == "/api/v1/profiles":
            return {
                "profile_id": body["profile_id"],
                "display_name": body.get("display_name", ""),
                "archived": False,
            }
        if path == "/api/v1/profiles/archive" and body.get("profile_id") == "ghost":
            raise DaemonRestError(404, "unknown profile")
        return {
            "profile_id": body.get("profile_id"),
            "archived": body.get("archived", True),
        }


def _mock_profile_daemon(monkeypatch: pytest.MonkeyPatch) -> _FakeProfileDaemon:
    daemon = _FakeProfileDaemon(base_url="http://localhost:7788")
    monkeypatch.setenv("MNEMOSEED_LOCAL_BASEURL", "http://localhost:7788")
    monkeypatch.setattr("mnemoseed_local.rest_client.DaemonClient", lambda **kwargs: daemon)
    return daemon


def test_profile_create_posts_and_reports(cli_home: Path, monkeypatch, capsys) -> None:
    daemon = _mock_profile_daemon(monkeypatch)
    assert main(["profile", "create", "research", "--display-name", "Research"]) == 0
    expected = {"profile_id": "research", "display_name": "Research"}
    assert ("POST", "/api/v1/profiles", expected) in daemon.calls
    assert "created profile research" in capsys.readouterr().out


def test_profile_list_prints_rows_and_json(cli_home: Path, monkeypatch, capsys) -> None:
    _mock_profile_daemon(monkeypatch)
    assert main(["profile", "list"]) == 0
    out = capsys.readouterr().out
    assert "research" in out
    assert "[archived]" not in out
    assert main(["profile", "list", "--json"]) == 0
    assert '"profile_id": "research"' in capsys.readouterr().out


def test_profile_archive_and_unarchive_post_the_flag(cli_home: Path, monkeypatch, capsys) -> None:
    daemon = _mock_profile_daemon(monkeypatch)
    assert main(["profile", "archive", "research"]) == 0
    assert ("POST", "/api/v1/profiles/archive", {"profile_id": "research", "archived": True}) in daemon.calls
    assert main(["profile", "unarchive", "research"]) == 0
    assert ("POST", "/api/v1/profiles/archive", {"profile_id": "research", "archived": False}) in daemon.calls


def test_profile_unknown_target_is_a_clean_error(cli_home: Path, monkeypatch, capsys) -> None:
    _mock_profile_daemon(monkeypatch)
    assert main(["profile", "archive", "ghost"]) == 1
    assert "error:" in capsys.readouterr().err


def test_doctor_warning_points_at_profile_create(cli_home: Path, monkeypatch, capsys) -> None:
    """#109 coherence: with lifecycle verbs landed, the unknown-profiles
    warning names the registration fix."""
    _write_doctor_config(cli_home)
    _mock_profile_probe_backend(cli_home, monkeypatch)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "mnemoseed-local profile create" in out

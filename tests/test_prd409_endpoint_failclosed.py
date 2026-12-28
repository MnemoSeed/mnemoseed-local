"""Missing or malformed endpoint records close every credential path."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local import cli, endpoint, rest_client
from mnemoseed_local import config as config_mod
from mnemoseed_local.hosts.common import daemon as hook_daemon


def _config(home: Path) -> None:
    (home / "config.toml").write_text(
        'preset = "embedded"\nbaseurl = "http://127.0.0.1:8899"\n', encoding="utf-8"
    )


@pytest.mark.parametrize("content", [None, "{not-json", "{}"])
def test_all_python_paths_fail_closed_without_a_valid_record(
    content: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.delenv("MNEMOSEED_LOCAL_BASEURL", raising=False)
    if content is not None:
        (tmp_path / "endpoint.json").write_text(content, encoding="utf-8")

    with pytest.raises(endpoint.StaleEndpointError):
        rest_client.resolve_client(argparse.Namespace(baseurl=None))
    with pytest.raises(endpoint.StaleEndpointError):
        cli._import_base_url()
    with pytest.raises(endpoint.StaleEndpointError):
        hook_daemon.resolve_base_url(verify=True)


def test_call_sites_request_fail_closed_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path)
    seen: list[dict[str, Any]] = []

    def spy(url: str, **kwargs: Any) -> str:
        seen.append(
            {"url": url, "override": kwargs.get("override"), "allow_missing": kwargs.get("allow_missing")}
        )
        return url

    monkeypatch.setattr(endpoint, "resolve", spy)
    monkeypatch.delenv("MNEMOSEED_LOCAL_BASEURL", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", tmp_path / "config.toml")

    rest_client.resolve_client(argparse.Namespace(baseurl=None))
    cli._import_base_url()
    hook_daemon.resolve_base_url(verify=True)

    assert len(seen) == 3
    assert all(call["allow_missing"] is not True for call in seen), "no path may opt into a missing record"


_STALE_RECORD = endpoint.EndpointRecord(
    pid=2**31 - 1,
    instance_id="gone",
    base_url="http://127.0.0.1:8899",
    started_at=1_700_000_000.0,
)


def _unwired_home(home: Path, monkeypatch: pytest.MonkeyPatch, *, stale_record: bool) -> None:
    _config(home)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", home / "config.toml")
    monkeypatch.delenv("MNEMOSEED_LOCAL_BASEURL", raising=False)
    if stale_record:
        endpoint.write_endpoint(_STALE_RECORD)


@pytest.mark.parametrize(
    "stale_record", [pytest.param(True, id="stale-record"), pytest.param(False, id="no-record")]
)
def test_cmd_status_with_an_unwired_endpoint_prints_an_honest_error(
    stale_record: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=stale_record)
    assert cli.main(["status"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err
    assert "mnemoseed-local up" in captured.err
    assert "Traceback" not in captured.err


def test_cmd_status_with_the_disabled_marker_points_at_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=True)
    (tmp_path / "daemon.off").write_text("", encoding="utf-8")
    assert cli.main(["status"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err
    assert "mnemoseed-local on" in captured.err
    assert "mnemoseed-local up" not in captured.err
    assert "Traceback" not in captured.err


def test_cmd_status_with_a_corrupt_endpoint_prints_an_honest_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _unwired_home(tmp_path, monkeypatch, stale_record=False)
    (tmp_path / "endpoint.json").write_text("{not-json", encoding="utf-8")
    assert cli.main(["status"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err
    assert "not readable JSON" in captured.err
    assert "mnemoseed-local up" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("override", ["arg", "env"])
def test_cmd_status_with_a_baseurl_override_and_disabled_marker_points_at_on(
    override: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from _ports import LOOPBACK_HOST, unused_loopback_port

    _unwired_home(tmp_path, monkeypatch, stale_record=False)
    (tmp_path / "daemon.off").write_text("", encoding="utf-8")
    url = f"http://{LOOPBACK_HOST}:{unused_loopback_port()}"
    argv = ["status"]
    if override == "arg":
        argv += ["--baseurl", url]
    else:
        monkeypatch.setenv("MNEMOSEED_LOCAL_BASEURL", url)
    assert cli.main(argv) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err
    assert "mnemoseed-local on" in captured.err
    assert "mnemoseed-local up" not in captured.err
    assert "Traceback" not in captured.err

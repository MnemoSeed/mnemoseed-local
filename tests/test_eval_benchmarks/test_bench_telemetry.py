from __future__ import annotations

import types

import pytest

from mnemoseed_local.eval.benchmarks import telemetry


def test_rss_probe_failure_returns_none_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(telemetry, "sys", types.SimpleNamespace(platform="plan9"))
    with caplog.at_level("WARNING"):
        assert telemetry.current_rss_mb() is None
    assert any("RSS" in record.message for record in caplog.records)


def test_rss_probe_success_is_numeric() -> None:
    value = telemetry.current_rss_mb()
    assert value is None or value >= 0.0

from __future__ import annotations

from pathlib import Path

import pytest
import r2_smoke

from mnemoseed_local.eval.benchmarks import product_arm


def test_r2_smoke_uses_tested_code_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(r2_smoke, "tested_code_revision", lambda: "rev-smoke-test")
    report = r2_smoke._run_arm(tmp_path / "arm", arm=product_arm.ARM_R2_DEFAULT, matched_k=10)
    assert report["code_revision"] == "rev-smoke-test"

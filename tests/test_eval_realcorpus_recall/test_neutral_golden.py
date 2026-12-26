"""Golden harness behaviour: reproducibility, clock invariance and refusal paths."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import golden_capture
import pytest
from neutral_fixture import (
    FIXED_CLOCK,
    GOLDEN_QUERY,
    PROFILE,
    TEMPLATE_DIR,
    TEMPLATE_MANIFEST_PATH,
    TEMPLATE_SCHEMA,
    FixtureOptions,
    build_fixture_home,
    fixture_sha256,
    fresh_copy,
    materialize_template,
    template_sha256,
    verify_template,
)

from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.neutral import writable_state_digest

_TESTS_ROOT = Path(__file__).resolve().parents[1]
_ALLOWED_WRITE_GOLDEN_FUNCTIONS = {
    "test_write_golden_refuses_dirty_tree",
    "test_write_golden_refuses_existing_file",
}


def test_golden_fixture_template_matches_manifest(tmp_path: Path) -> None:
    manifest = verify_template(TEMPLATE_DIR, TEMPLATE_MANIFEST_PATH)
    assert manifest["schema"] == TEMPLATE_SCHEMA
    raw = json.loads(TEMPLATE_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert raw["dirs"] == sorted(raw["dirs"])
    relpaths = [entry["relpath"] for entry in raw["files"]]
    assert relpaths == sorted(relpaths)
    assert all(
        re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) and entry["size"] >= 0 for entry in raw["files"]
    )
    canonical = json.dumps(
        {"dirs": raw["dirs"], "files": raw["files"]},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    assert raw["tree_sha256"] == hashlib.sha256(canonical).hexdigest()
    for dirpath, dirnames, filenames in os.walk(TEMPLATE_DIR, followlinks=False):
        for name in (*dirnames, *filenames):
            assert not (Path(dirpath) / name).is_symlink()

    copy = materialize_template(tmp_path / "copy")
    verify_template(copy, TEMPLATE_MANIFEST_PATH)
    (copy / "extra.bin").write_bytes(b"x")
    with pytest.raises(InvalidRun):
        verify_template(copy, TEMPLATE_MANIFEST_PATH)
    (copy / "extra.bin").unlink()
    first_rel = relpaths[0]
    (copy / first_rel).unlink()
    with pytest.raises(InvalidRun):
        verify_template(copy, TEMPLATE_MANIFEST_PATH)
    try:
        (copy / first_rel).symlink_to(copy / relpaths[1])
    except OSError:
        pass
    else:
        with pytest.raises(InvalidRun):
            verify_template(copy, TEMPLATE_MANIFEST_PATH)

    bad_manifest = tmp_path / "bad-manifest.json"
    escaped = json.loads(json.dumps(raw))
    escaped["files"][0]["relpath"] = "../escape"
    bad_manifest.write_text(json.dumps(escaped), encoding="utf-8")
    with pytest.raises(InvalidRun):
        verify_template(TEMPLATE_DIR, bad_manifest)


def test_fixture_export_fails_when_store_close_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import neutral_fixture

    from mnemoseed_local import config as config_module

    home = tmp_path / "home"
    monkeypatch.setattr(config_module, "CONFIG_DIR", home)
    monkeypatch.setattr(config_module, "CONFIG_PATH", home / "config.toml")

    class FailingClose:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

        async def close(self) -> None:
            await self._inner.close()  # type: ignore[attr-defined]
            raise RuntimeError("store close failed")

    real_build_stores = neutral_fixture.build_stores

    def wrapped_build(config: object) -> FailingClose:
        return FailingClose(real_build_stores(config))

    monkeypatch.setattr(neutral_fixture, "build_stores", wrapped_build)
    template_dir = tmp_path / "template"
    manifest_path = tmp_path / "manifest.json"
    with pytest.raises(RuntimeError, match="store close failed"):
        neutral_fixture.export_chunks_lance_template(tmp_path / "scratch", template_dir, manifest_path)
    assert not template_dir.exists()
    assert not manifest_path.exists()


def test_golden_fixture_uses_template(tmp_path: Path) -> None:
    manifest = verify_template(TEMPLATE_DIR, TEMPLATE_MANIFEST_PATH)
    template_files = {
        entry["relpath"]: (TEMPLATE_DIR / entry["relpath"]).read_bytes() for entry in manifest["files"]
    }
    home = build_fixture_home(tmp_path / "fixture")
    verify_template(home / "chunks.lance", TEMPLATE_MANIFEST_PATH)
    assert {
        path.relative_to(home / "chunks.lance").as_posix(): path.read_bytes()
        for path in (home / "chunks.lance").rglob("*")
        if path.is_file()
    } == template_files
    assert {
        entry["relpath"]: (TEMPLATE_DIR / entry["relpath"]).read_bytes() for entry in manifest["files"]
    } == template_files


def test_verify_template_rejects_corrupted_file_and_manifest(tmp_path: Path) -> None:
    copy = materialize_template(tmp_path / "copy")
    raw = json.loads(TEMPLATE_MANIFEST_PATH.read_text(encoding="utf-8"))
    first_rel = raw["files"][0]["relpath"]
    target = copy / first_rel
    original = target.read_bytes()
    flipped = bytearray(original)
    flipped[0] ^= 0xFF
    target.write_bytes(bytes(flipped))
    with pytest.raises(InvalidRun, match="digest mismatch"):
        verify_template(copy, TEMPLATE_MANIFEST_PATH)
    target.write_bytes(original)
    verify_template(copy, TEMPLATE_MANIFEST_PATH)

    wrong_sha = json.loads(json.dumps(raw))
    original_sha = wrong_sha["files"][0]["sha256"]
    wrong_sha["files"][0]["sha256"] = "0" * 64 if original_sha != "0" * 64 else "1" * 64
    canonical = json.dumps(
        {"dirs": wrong_sha["dirs"], "files": wrong_sha["files"]},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    wrong_sha["tree_sha256"] = hashlib.sha256(canonical).hexdigest()
    bad_sha_manifest = tmp_path / "bad-sha-manifest.json"
    bad_sha_manifest.write_text(json.dumps(wrong_sha), encoding="utf-8", newline="\n")
    with pytest.raises(InvalidRun, match="digest mismatch"):
        verify_template(copy, bad_sha_manifest)

    bad_tree = json.loads(json.dumps(raw))
    bad_tree["tree_sha256"] = "0" * 64 if raw["tree_sha256"] != "0" * 64 else "1" * 64
    bad_tree_manifest = tmp_path / "bad-tree-manifest.json"
    bad_tree_manifest.write_text(json.dumps(bad_tree), encoding="utf-8", newline="\n")
    with pytest.raises(InvalidRun, match="tree_sha256 mismatch"):
        verify_template(copy, bad_tree_manifest)


def test_non_default_fixture_keeps_constructor_path(tmp_path: Path) -> None:
    manifest = verify_template(TEMPLATE_DIR, TEMPLATE_MANIFEST_PATH)
    template_files = {
        entry["relpath"]: (TEMPLATE_DIR / entry["relpath"]).read_bytes() for entry in manifest["files"]
    }
    template_rels = set(template_files)
    default = build_fixture_home(tmp_path / "default")
    default_digest = writable_state_digest(default).digest
    default_fixture_sha = fixture_sha256(default)
    other_clock = build_fixture_home(tmp_path / "late", clock=FIXED_CLOCK + 10.0)
    other_options = build_fixture_home(tmp_path / "opts", options=FixtureOptions(pin_marker=False))
    for home in (other_clock, other_options):
        chunk_files = {
            path.relative_to(home / "chunks.lance").as_posix(): path.read_bytes()
            for path in (home / "chunks.lance").rglob("*")
            if path.is_file()
        }
        assert set(chunk_files) != template_rels
        assert chunk_files != template_files
        assert writable_state_digest(home).digest != default_digest
        assert fixture_sha256(home) != default_fixture_sha


def test_template_build_is_root_and_wall_and_seed_invariant(tmp_path: Path) -> None:
    manifest = verify_template(TEMPLATE_DIR, TEMPLATE_MANIFEST_PATH)
    template_files = {
        entry["relpath"]: (TEMPLATE_DIR / entry["relpath"]).read_bytes() for entry in manifest["files"]
    }
    a = build_fixture_home(tmp_path / "home one", wall=FIXED_CLOCK)
    b = build_fixture_home(tmp_path / "home two", wall=FIXED_CLOCK + 1234.5)
    for home in (a, b):
        assert {rel: (home / "chunks.lance" / rel).read_bytes() for rel in template_files} == template_files
    assert fixture_sha256(a) == fixture_sha256(b)
    h1 = fresh_copy(a, tmp_path / "copy one")
    h2 = fresh_copy(b, tmp_path / "copy two")
    out1 = tmp_path / "out one.json"
    out2 = tmp_path / "out two.json"
    for home, out, seed in ((h1, out1, "0"), (h2, out2, "12345")):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        subprocess.run(
            [sys.executable, str(Path(golden_capture.__file__)), "capture", str(home), str(out)],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
    json_out1 = json.loads(out1.read_text(encoding="utf-8"))
    json_out2 = json.loads(out2.read_text(encoding="utf-8"))
    assert (
        json_out1["payload"] == json_out2["payload"]
        and json_out1["digest"] == json_out2["digest"]
        and json_out1["coverage_sha256"] == json_out2["coverage_sha256"]
    )


def test_invariance_checks_pass(tmp_path: Path) -> None:
    golden_capture._invariance_checks(tmp_path)


def test_golden_template_sha_matches() -> None:
    manifest = verify_template(TEMPLATE_DIR, TEMPLATE_MANIFEST_PATH)
    assert template_sha256() == manifest["tree_sha256"]
    document = golden_capture.golden_document()
    assert document["template_sha256"] == manifest["tree_sha256"]
    golden = golden_capture.load_golden()
    assert golden["template_sha256"] == manifest["tree_sha256"]
    assert golden["template_sha256"] != golden["fixture_sha256"]


def test_golden_default_reproduces_payload_and_digest(tmp_path: Path) -> None:
    golden = golden_capture.load_golden()
    fixture_root = build_fixture_home(tmp_path / "fixture")
    home = fresh_copy(fixture_root, tmp_path / "fresh")
    result = golden_capture.capture(home)
    assert set(golden) == {
        "schema",
        "version",
        "header",
        "head",
        "fixture_sha256",
        "template_sha256",
        "request",
        "payload_sha256",
        "payload",
        "writable_state_digest",
        "coverage_sha256",
        "exclusions",
    }
    assert golden["schema"] == golden_capture.GOLDEN_SCHEMA == "mnemoseed.offstate-golden/1"
    assert golden["version"] == golden_capture.GOLDEN_VERSION == "offstate-golden-v1"
    assert golden["header"] == result.digest.schema == "MNEMOSEED-WRITABLE-STATE/1"
    assert golden["request"] == {"profile_id": PROFILE, "query": GOLDEN_QUERY} == result.request
    assert golden["exclusions"] == {
        "suffixes": ["-wal", "-shm", "-journal"],
        "relpaths": ["daemon.log", "daemon.log.1", "secrets/daemon.credential.key"],
    }
    assert result.payload_bytes == golden["payload"].encode("utf-8")
    assert result.payload_sha256 == golden["payload_sha256"]
    assert result.digest.digest == golden["writable_state_digest"]
    assert result.digest.coverage_sha256 == golden["coverage_sha256"]


def test_golden_fixture_sha_matches(tmp_path: Path) -> None:
    golden = golden_capture.load_golden()
    root = build_fixture_home(tmp_path / "fixture")
    assert golden["fixture_sha256"] == fixture_sha256(root)
    assert golden["template_sha256"] == template_sha256()


def test_golden_records_the_head_it_was_cut_at() -> None:
    golden = golden_capture.load_golden()
    assert isinstance(golden["head"], str)
    assert re.fullmatch(r"[0-9a-f]{40}", golden["head"])
    assert isinstance(golden["payload"], str)
    assert golden["payload_sha256"] == hashlib.sha256(golden["payload"].encode("utf-8")).hexdigest()


def test_golden_capture_is_reproducible(tmp_path: Path) -> None:
    golden = golden_capture.load_golden()
    fixture_root = build_fixture_home(tmp_path / "fixture")
    source_before = fixture_sha256(fixture_root)
    h1 = fresh_copy(fixture_root, tmp_path / "h1")
    h2 = fresh_copy(fixture_root, tmp_path / "h2")
    out1 = tmp_path / "out1.json"
    out2 = tmp_path / "out2.json"
    for home, out, seed in ((h1, out1, "0"), (h2, out2, "12345")):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        subprocess.run(
            [sys.executable, str(Path(golden_capture.__file__)), "capture", str(home), str(out)],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
    json_out1 = json.loads(out1.read_text(encoding="utf-8"))
    json_out2 = json.loads(out2.read_text(encoding="utf-8"))
    assert b"\r\n" not in out1.read_bytes() and out1.read_bytes().endswith(b"\n")
    assert b"\r\n" not in out2.read_bytes() and out2.read_bytes().endswith(b"\n")
    assert (
        json_out1["payload"] == json_out2["payload"]
        and json_out1["digest"] == json_out2["digest"]
        and json_out1["coverage_sha256"] == json_out2["coverage_sha256"]
        and json_out1["payload_sha256"] == json_out2["payload_sha256"]
        and json_out1["payload"] == golden["payload"]
        and json_out1["payload_sha256"] == golden["payload_sha256"]
        and json_out1["digest"] == golden["writable_state_digest"]
        and json_out1["coverage_sha256"] == golden["coverage_sha256"]
        and fixture_sha256(fixture_root) == source_before
        and all(path.resolve() != fixture_root.resolve() for path in (h1, h2))
    )


def test_golden_payload_is_clock_invariant(tmp_path: Path) -> None:
    golden = golden_capture.load_golden()
    fixture_root = build_fixture_home(tmp_path / "fixture")
    h1 = fresh_copy(fixture_root, tmp_path / "h1")
    h2 = fresh_copy(fixture_root, tmp_path / "h2")
    r1 = golden_capture.capture(h1)
    r2 = golden_capture.capture(h2, clock=FIXED_CLOCK + 315_360_000.0)
    assert r1.payload_bytes == r2.payload_bytes == golden["payload"].encode("utf-8")


def test_write_golden_refuses_dirty_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "golden.json"
    monkeypatch.setattr(golden_capture, "GOLDEN_PATH", out)

    def dirty_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["git"], returncode=0, stdout=" M src/x.py\n", stderr="")

    monkeypatch.setattr(golden_capture.subprocess, "run", dirty_run)
    with pytest.raises(InvalidRun, match="worktree"):
        golden_capture.write_golden(replace=True)
    assert not out.exists()

    def clean_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(golden_capture.subprocess, "run", clean_run)
    monkeypatch.setattr(golden_capture, "tested_code_revision", lambda: "unknown")
    with pytest.raises(InvalidRun, match="revision"):
        golden_capture.write_golden(replace=True)
    assert not out.exists()


def test_write_golden_refuses_existing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "golden.json"
    out.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(golden_capture, "GOLDEN_PATH", out)
    with pytest.raises(FileExistsError):
        golden_capture.write_golden()
    sample = {
        "schema": golden_capture.GOLDEN_SCHEMA,
        "version": golden_capture.GOLDEN_VERSION,
        "header": "MNEMOSEED-WRITABLE-STATE/1",
        "head": "b" * 40,
        "fixture_sha256": "b" * 64,
        "request": {"profile_id": "default", "query": "q"},
        "payload_sha256": "c" * 64,
        "payload": "{}",
        "writable_state_digest": "d" * 64,
        "coverage_sha256": "e" * 64,
        "exclusions": {"suffixes": [], "relpaths": []},
    }
    monkeypatch.setattr(golden_capture, "_worktree_is_clean", lambda _root: True)
    monkeypatch.setattr(golden_capture, "tested_code_revision", lambda: "a" * 40)
    monkeypatch.setattr(golden_capture, "_invariance_checks", lambda: None)
    monkeypatch.setattr(golden_capture, "golden_document", lambda: dict(sample))
    golden_capture.write_golden(replace=True)
    raw = out.read_bytes()
    assert raw.endswith(b"\n") and b"\r\n" not in raw
    written = json.loads(raw.decode("utf-8"))
    assert written["head"] == "a" * 40
    assert {**written, "head": sample["head"]} == sample


def _write_golden_calls(tree: ast.AST) -> list[ast.Call]:
    calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = node.func
            name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
            if name == "write_golden":
                calls.append(node)
    return calls


def _enclosing_function(tree: ast.AST, call: ast.Call) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if any(child is call for child in ast.walk(node)):
                return node.name
    return None


def test_write_golden_not_called_by_tests() -> None:
    offenders: list[str] = []
    for path in sorted(_TESTS_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts or path.resolve() == Path(golden_capture.__file__).resolve():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for call in _write_golden_calls(tree):
            owner = _enclosing_function(tree, call)
            if owner in _ALLOWED_WRITE_GOLDEN_FUNCTIONS:
                continue
            offenders.append(f"{path.name}:{call.lineno}")
    assert offenders == []

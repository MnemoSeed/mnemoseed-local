from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local.eval.realcorpus_recall import cli
from mnemoseed_local.eval.realcorpus_recall.manifest import (
    InvalidRun,
    compute_corpus_manifest,
    write_manifest,
)


def _fixture(tmp_path: Path) -> tuple[Path, Path, Any]:
    home = tmp_path / "home"
    (home / "models").mkdir(parents=True)
    (home / "models" / "x").write_bytes(b"x")
    (home / "config.toml").write_text('preset = "embedded"', encoding="utf-8")
    manifest = compute_corpus_manifest(home, code_revision="r1")
    pin = tmp_path / "pin.json"
    write_manifest(manifest, pin)
    return home, pin, manifest


def _args(tmp_path: Path, home: Path, pin: Path, out: Path, queries: Path | None = None) -> Any:
    argv = ["run", "--home", str(home), "--temp-root", str(tmp_path / "tmp")]
    argv += ["--pin", str(pin), "--out", str(out)] + (["--queries", str(queries)] if queries else [])
    return cli.build_parser().parse_args(argv)


def _sentinel(monkeypatch: Any, calls: list[Any]) -> None:
    def _raise(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        raise InvalidRun("sentinel")

    monkeypatch.setattr(cli, "daemon_context", _raise)


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _bad_queries(tmp_path: Path, kind: str) -> Path:
    path = tmp_path / f"{kind}.json"
    if kind == "malformed":
        path.write_text("{", encoding="utf-8")
        return path
    doc = json.loads(Path(cli.DEFAULT_QUERIES_PATH).read_text(encoding="utf-8"))
    if kind == "text":
        entry = next(item for item in doc["queries"] if item.get("text"))
        entry["text"] = f"{entry['text']} altered"
    else:
        doc["status"], doc["signed"] = "DRAFT", False
    for obj in [*doc["queries"], doc]:
        payload = {key: value for key, value in obj.items() if key != "frozen_sha256"}
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        obj["frozen_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return path


def test_signed_inputs_reach_daemon_with_revision_and_authority(tmp_path: Path, monkeypatch: Any) -> None:
    home, pin, manifest = _fixture(tmp_path)
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    out = tmp_path / "report.jsonl"
    assert cli.run_command(_args(tmp_path, home, pin, out)) != 0 and len(calls) == 1
    record = _records(out)[0]
    assert record["verdict"] == "UNKNOWN" and "sentinel" in record["error"]
    assert record["tested_code_revision"] and record["tested_code_revision"] != "r1"
    assert record["pins"]["code_revision"] == manifest.code_revision == "r1"
    assert record["query_mode"] == "signed-v1"
    assert record["authority"] == "diagnostic"
    assert json.loads(pin.read_text(encoding="utf-8"))["code_revision"] == "r1"


def test_model_drift_blocks_run_and_verify(tmp_path: Path, monkeypatch: Any) -> None:
    home, _, manifest = _fixture(tmp_path)
    wrong = tmp_path / "wrong-pin.json"
    write_manifest(replace(manifest, embedder_model_version="wrong"), wrong)
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    out = tmp_path / "report.jsonl"
    assert cli.run_command(_args(tmp_path, home, wrong, out)) != 0 and not calls
    assert [record["verdict"] for record in _records(out)] == ["UNKNOWN"]
    args = cli.build_parser().parse_args(["verify", "--home", str(home), "--pin", str(wrong)])
    with pytest.raises(InvalidRun):
        cli.verify_command(args)
    assert not calls


@pytest.mark.parametrize("kind", ["text", "downgrade", "malformed"])
def test_tampered_inputs_are_unknown(tmp_path: Path, monkeypatch: Any, kind: str) -> None:
    home, pin, _ = _fixture(tmp_path)
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    out = tmp_path / f"{kind}.jsonl"
    queries = _bad_queries(tmp_path, kind)
    assert cli.run_command(_args(tmp_path, home, pin, out, queries)) != 0 and not calls
    assert [record["verdict"] for record in _records(out)] == ["UNKNOWN"]


def test_source_run_reaches_sentinel_with_isolated_work(tmp_path: Path, monkeypatch: Any) -> None:
    source, pin, manifest = _fixture(tmp_path)
    pin_before = pin.read_text(encoding="utf-8")
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    argv = ["run", "--source", str(source), "--temp-root", str(tmp_path / "tmp")]
    argv += ["--pin", str(pin), "--out", str(tmp_path / "source.jsonl")]
    assert cli.run_command(cli.build_parser().parse_args(argv)) != 0 and len(calls) == 1
    work = Path(calls[0][0][0])
    assert work.is_relative_to(tmp_path / "tmp") and work != tmp_path / "tmp"
    assert work != source and not work.is_relative_to(source)
    assert "corpus" not in str(work.relative_to(tmp_path / "tmp")).lower()
    assert compute_corpus_manifest(source, code_revision="r1") == manifest
    assert pin.read_text(encoding="utf-8") == pin_before


def test_source_wrong_embedder_blocks_before_daemon(tmp_path: Path, monkeypatch: Any) -> None:
    source, _, manifest = _fixture(tmp_path)
    wrong = tmp_path / "wrong-source-pin.json"
    write_manifest(replace(manifest, embedder_model_version="wrong"), wrong)
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    argv = ["run", "--source", str(source), "--temp-root", str(tmp_path / "tmp")]
    argv += ["--pin", str(wrong), "--out", str(tmp_path / "source-wrong.jsonl")]
    assert cli.run_command(cli.build_parser().parse_args(argv)) != 0 and not calls
    assert [r["verdict"] for r in _records(tmp_path / "source-wrong.jsonl")] == ["UNKNOWN"]


@pytest.mark.parametrize(
    "case,payload",
    [
        ("true", '{"n_runs": true}'),
        ("zero", '{"n_runs": 0}'),
        ("overflow", '{"n_runs": 1e999}'),
        ("range", '{"b2_recall_at_8": 1.1}'),
        ("nan", '{"b2_recall_at_8": NaN}'),
        ("json", "{"),
        ("pin-json", None),
        ("pin-missing", "code_revision"),
        ("pin-missing", "embedder_model_version"),
    ],
)
def test_bad_inputs_unknown(tmp_path: Path, monkeypatch: Any, case: str, payload: str | None) -> None:
    home, pin, _ = _fixture(tmp_path)
    args = _args(tmp_path, home, pin, tmp_path / f"{case}.jsonl")
    if case.startswith("pin-"):
        if payload is None:
            pin.write_text("{", encoding="utf-8")
        else:
            doc = json.loads(pin.read_text(encoding="utf-8"))
            doc.pop(payload)
            pin.write_text(json.dumps(doc), encoding="utf-8")
    else:
        thresholds = tmp_path / f"{case}-thresholds.json"
        thresholds.write_text(payload or "", encoding="utf-8")
        args.thresholds = str(thresholds)
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    assert cli.run_command(args) != 0 and not calls
    assert [r["verdict"] for r in _records(Path(args.out))] == ["UNKNOWN"]


def _refused(args: Any) -> None:
    assert cli.run_command(args) != 0


def test_copy_requires_pin(tmp_path: Path) -> None:
    argv = ["copy", "--source", str(tmp_path / "source"), "--temp-root", str(tmp_path / "tmp")]
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(argv)
    assert exc.value.code == 2


def test_copy_refuses_existing_pin(tmp_path: Path, monkeypatch: Any) -> None:
    source, pin, _ = _fixture(tmp_path)
    before = pin.read_bytes()

    def _copy(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("copy invoked")

    monkeypatch.setattr(cli, "copy_corpus", _copy)
    argv = ["copy", "--source", str(source), "--temp-root", str(tmp_path / "tmp")]
    argv += ["--pin", str(pin), "--code-revision", "r1"]
    assert cli.main(argv) != 0
    assert pin.read_bytes() == before


def test_copy_verify_preserves_original(tmp_path: Path, capsys: Any) -> None:
    source, _, manifest = _fixture(tmp_path)
    pin = tmp_path / "fresh-pin.json"
    argv = ["copy", "--source", str(source), "--temp-root", str(tmp_path / "tmp")]
    argv += ["--pin", str(pin), "--code-revision", "r1"]
    assert cli.main(argv) == 0
    corpus_home = json.loads(capsys.readouterr().out)["corpus_home"]
    assert json.loads(pin.read_text(encoding="utf-8"))["code_revision"] == "r1"
    assert cli.main(["verify", "--home", corpus_home, "--pin", str(pin)]) == 0
    assert compute_corpus_manifest(source, code_revision="r1") == manifest


@pytest.mark.parametrize("kind", ["pin", "under", "hardlink", "symlink", "junction"])
def test_out_cannot_alias_pin_or_source(tmp_path: Path, monkeypatch: Any, kind: str) -> None:
    if kind == "symlink" and sys.platform == "win32":
        pytest.skip("POSIX symlink")
    if kind == "junction" and sys.platform != "win32":
        pytest.skip("Windows junction")
    source, pin, manifest = _fixture(tmp_path)
    args = _args(tmp_path, source, pin, tmp_path / "report.jsonl")
    args.source, args.home = str(source), None
    if kind == "pin":
        args.out = str(pin)
    elif kind == "under":
        args.out = str(source / "report.jsonl")
    elif kind == "hardlink":
        args.out = str(tmp_path / "hardlink.jsonl")
        os.link(pin, args.out)
    elif kind == "symlink":
        args.out = str(tmp_path / "symlink.jsonl")
        Path(args.out).symlink_to(pin)
    else:
        import _winapi

        junction = tmp_path / "junction"
        _winapi.CreateJunction(str(source), str(junction))
        args.out = str(junction / "report.jsonl")
    before = pin.read_bytes()
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    _refused(args)
    assert not calls
    assert pin.read_bytes() == before
    assert not (source / "report.jsonl").exists()
    assert compute_corpus_manifest(source, code_revision="r1") == manifest


def test_temp_root_under_source_is_refused(tmp_path: Path, monkeypatch: Any) -> None:
    source, pin, manifest = _fixture(tmp_path)
    args = _args(tmp_path, source, pin, tmp_path / "report.jsonl")
    args.source, args.temp_root = str(source), str(source / "tmp")
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    monkeypatch.setattr(cli, "snapshot_pristine", lambda *a, **kw: pytest.fail("unsafe snapshot"))
    _refused(args)
    assert not calls
    assert not (source / "tmp").exists()
    assert compute_corpus_manifest(source, code_revision="r1") == manifest


@pytest.mark.parametrize(
    "config,reaches",
    [
        ('[storage.embed]\nmodel_dir = "~/.mnemoseed-local/../outside"', False),
        ('[storage.vector]\nuri = "relative.db"', False),
        ('[storage.vector]\nuri = "https://example.invalid/db"', False),
        ('[storage.embed]\nmodel_dir = "models"', False),
        ('[storage.graph.instances.isolated]\npath = "../outside"', False),
        ('[storage.graph.instances.isolated]\npath = "{outside}"', False),
        ('[storage.graph.instances.isolated]\npath = "graph.db"', True),
    ],
)
def test_config_path_guard(tmp_path: Path, monkeypatch: Any, config: str, reaches: bool) -> None:
    home, _, _ = _fixture(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (home / "graph").mkdir()
    text = 'preset = "embedded"\n' + config.format(outside=outside.as_posix())
    (home / "config.toml").write_text(text, encoding="utf-8")
    pin = tmp_path / "config-pin.json"
    write_manifest(compute_corpus_manifest(home, code_revision="r1"), pin)
    out = tmp_path / "config.jsonl"
    args = _args(tmp_path, home, pin, out)
    args.source = str(home)
    calls: list[Any] = []
    _sentinel(monkeypatch, calls)
    assert cli.run_command(args) != 0 and len(calls) == int(reaches)
    assert [record["verdict"] for record in _records(out)] == ["UNKNOWN"]


def test_daemon_env_strips_storage_mode(tmp_path: Path, monkeypatch: Any) -> None:
    from mnemoseed_local.eval.realcorpus_recall.isolation import daemon_env

    monkeypatch.setenv("STORAGE_MODE", "remote")
    home = tmp_path / "env-home"
    home.mkdir()
    assert "STORAGE_MODE" not in daemon_env(home)


def test_validate_output_aliasing_through_directory_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemoseed_local.eval.realcorpus_recall import isolation

    real = tmp_path / "real"
    real.mkdir()
    pin = real / "pin.json"
    pin.write_text("{}", encoding="utf-8")
    protected = real / "protected.bin"
    protected.write_bytes(b"secret")
    alias = tmp_path / "alias"
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(real), str(alias))
    else:
        alias.symlink_to(real, target_is_directory=True)
    source = tmp_path / "source"
    source.mkdir()
    with pytest.raises(InvalidRun):
        isolation.validate_output(pin, source, [alias / "pin.json"])
    with pytest.raises(InvalidRun):
        isolation.validate_output(alias / "protected.bin", source, [protected])
    with pytest.raises(InvalidRun):
        isolation.validate_output(real / "report.jsonl", alias, [pin])
    monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(alias))
    with pytest.raises(InvalidRun):
        isolation.validate_temp_root(real / "tmp", source)


def test_validate_source_rejects_hardlink_into_source(tmp_path: Path) -> None:
    from mnemoseed_local.eval.realcorpus_recall import isolation

    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    source = tmp_path / "source"
    source.mkdir()
    os.link(outside, source / "linked.json")
    with pytest.raises(InvalidRun):
        isolation.validate_source(source)


def test_pin_home_in_config_ignores_invalid_storage_mode_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemoseed_local.eval.realcorpus_recall import isolation

    home = tmp_path / "home"
    (home / "graph").mkdir(parents=True)
    (home / "config.toml").write_text('preset = "embedded"\ngraph = "graph"\n', encoding="utf-8")
    monkeypatch.setenv("STORAGE_MODE", "definitely-not-a-storage-mode")
    before = dict(os.environ)
    isolation.pin_home_in_config(home)
    assert dict(os.environ) == before


@pytest.mark.parametrize(
    "storage",
    [
        'storage.graph.path = "~/.mnemoseed-local/graph.db"',
        'storage.graph = {path = "~/.mnemoseed-local/graph.db"}',
        "[storage.graph]\npath = '~/.mnemoseed-local/graph.db'",
        '[storage]\ngraph.path = "~/.mnemoseed-local/graph.db"',
    ],
)
def test_pin_home_in_config_rewrites_only_storage_path(tmp_path: Path, storage: str) -> None:
    import tomllib

    from mnemoseed_local.eval.realcorpus_recall.isolation import pin_home_in_config

    alias = "~/.mnemoseed-local/graph.db"
    work = tmp_path / "work"
    (work / "graph").mkdir(parents=True)
    config = work / "config.toml"
    text = f'preset = "embedded"\n{storage}\n[other]\npath = "{alias}"\n'
    config.write_text(text, encoding="utf-8")
    pin_home_in_config(work)
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert Path(parsed["storage"]["graph"]["path"]).resolve() == (work / "graph.db").resolve()
    assert parsed["other"]["path"] == alias

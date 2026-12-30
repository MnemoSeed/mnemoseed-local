"""Neutral factory, readiness gate, replay proof, launcher and eval-only scan."""

from __future__ import annotations

import ast
import json
import os
import signal
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import auth_support
import pytest
from fastapi.testclient import TestClient
from neutral_fixture import (
    FIXED_CLOCK,
    FIXED_CREDENTIAL,
    FIXED_INSTANCE_ID,
    FIXED_PID,
    GOLDEN_QUERY,
    GRAPH_DB_NAME,
    PROFILE,
    FixtureOptions,
    build_fixture_home,
    fresh_copy,
)

from mnemoseed_local import config as config_module
from mnemoseed_local.credential import credential_path
from mnemoseed_local.daemon.app import create_app
from mnemoseed_local.eval.realcorpus_recall import isolation
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.neutral import writable_state_digest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TESTS_ROOT = Path(__file__).resolve().parents[1]
_EVAL_ROOT = _REPO_ROOT / "src" / "mnemoseed_local" / "eval"
_SRC_ROOT = _REPO_ROOT / "src" / "mnemoseed_local"
_LOOP_STATE_NAMES = (
    "decay",
    "decay_task",
    "scheduler",
    "scheduler_task",
    "idle_flush",
    "idle_flush_task",
    "maintenance_loop",
    "maintenance_task",
)


def _neutral_app() -> object:
    import mnemoseed_local.eval.realcorpus_recall.neutral_app as module

    return module


def _neutral() -> object:
    import mnemoseed_local.eval.realcorpus_recall.neutral as module

    return module


def _make_fixture(tmp_path: Path, options: FixtureOptions | None = None) -> Path:
    return build_fixture_home(tmp_path / "fixture", options=options or FixtureOptions())


class _ThreadStartWatch:
    def __init__(self, before: frozenset[threading.Thread]) -> None:
        self._before = before
        self._start: mock.Mock | None = None

    def new_threads(self) -> tuple[threading.Thread, ...]:
        return tuple(thread for thread in threading.enumerate() if thread not in self._before)

    def started_names(self) -> tuple[str, ...]:
        if self._start is None:
            return ()
        return tuple(call.args[0].name for call in self._start.call_args_list if call.args)


@contextmanager
def _watch_thread_starts() -> Iterator[_ThreadStartWatch]:
    watch = _ThreadStartWatch(before=frozenset(threading.enumerate()))
    with mock.patch.object(
        threading.Thread, "start", autospec=True, side_effect=threading.Thread.start
    ) as start:
        watch._start = start
        yield watch


@contextmanager
def _pinned_home(home: Path, *, clock: float = FIXED_CLOCK) -> Iterator[None]:
    previous_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    previous_cwd = os.getcwd()
    previous_dir = config_module.CONFIG_DIR
    previous_path = config_module.CONFIG_PATH
    os.environ["MNEMOSEED_LOCAL_HOME"] = str(home)
    os.chdir(home)
    config_module.CONFIG_DIR = home
    config_module.CONFIG_PATH = home / "config.toml"
    try:
        with mock.patch("time.time", lambda: clock), mock.patch("os.getpid", lambda: FIXED_PID):
            yield
    finally:
        config_module.CONFIG_DIR = previous_dir
        config_module.CONFIG_PATH = previous_path
        os.chdir(previous_cwd)
        if previous_home is None:
            os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
        else:
            os.environ["MNEMOSEED_LOCAL_HOME"] = previous_home


@contextmanager
def _default_boot(home: Path, *, clock: float = FIXED_CLOCK) -> Iterator[tuple[object, TestClient]]:
    with _pinned_home(home, clock=clock):
        app = create_app()
        app.state.instance_id = FIXED_INSTANCE_ID
        client = TestClient(app, headers=auth_support.credential_headers(FIXED_CREDENTIAL))
        try:
            with client:
                app.state.memory._clock = lambda: clock
                yield app, client
        finally:
            client.close()


@contextmanager
def _neutral_boot(home: Path, *, clock: float = FIXED_CLOCK) -> Iterator[tuple[object, TestClient]]:
    with _pinned_home(home, clock=clock):
        app = _neutral_app().create()
        app.state.instance_id = FIXED_INSTANCE_ID
        client = TestClient(app, headers=auth_support.credential_headers(FIXED_CREDENTIAL))
        try:
            with client:
                app.state.memory._clock = lambda: clock
                yield app, client
        finally:
            client.close()


def _recall(client: TestClient) -> dict[str, object]:
    response = client.post("/memory/recall", json={"profile_id": PROFILE, "query": GOLDEN_QUERY})
    response.raise_for_status()
    body: dict[str, object] = response.json()
    return body


def _canonical(body: object) -> bytes:
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _ready_home(tmp_path: Path, options: FixtureOptions | None = None) -> Path:
    source = _make_fixture(tmp_path, options)
    return fresh_copy(source, tmp_path / "work")


def _changed(before: object, after: object) -> set[str]:
    return {rel for rel, _left, _right in before.diff(after)}  # type: ignore[attr-defined]


class _FakeProcess:
    def __init__(self, returncode: int | None = None) -> None:
        self.returncode = returncode
        self.killed = 0
        self.terminated = 0
        self.signals: list[object] = []
        self.pid = FIXED_PID

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9

    def terminate(self) -> None:
        self.terminated += 1
        self.returncode = 0

    def send_signal(self, sig: object) -> None:
        self.signals.append(sig)
        self.returncode = 0


def _stub_neutral_server(
    monkeypatch: pytest.MonkeyPatch,
    recall_body: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    import httpx

    calls: list[dict[str, object]] = []
    response_body: dict[str, object] = (
        recall_body
        if recall_body is not None
        else {
            "memory": {
                "entries": [
                    {
                        "kind": "chunk",
                        "id": "golden-target",
                        "text": GOLDEN_QUERY,
                        "truncated": False,
                        "original_tokens": 10,
                        "delivered_tokens": 10,
                        "tokens": 10,
                    }
                ],
                "tokens_used": 80,
            }
        }
    )
    real_client = httpx.Client

    def fake_launch_daemon(home: Path, port: int, **kwargs: object) -> isolation.DaemonHandle:
        calls.append({"launch": dict(kwargs)})
        return isolation.DaemonHandle(
            home=Path(home),
            port=port,
            base_url=f"http://{isolation.LOOPBACK_HOST}:{port}",
            process=_FakeProcess(),
            process_group=True,
        )

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        calls.append({"healthz": url})
        return httpx.Response(200, json={"status": "ok"})

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"recall": request.url.path, "json": json.loads(request.content)})
        return httpx.Response(200, json=response_body, request=request)

    def fake_client(*args: object, **kwargs: object) -> httpx.Client:
        kwargs.pop("transport", None)
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(isolation, "launch_daemon", fake_launch_daemon)
    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "Client", fake_client)
    return calls


def test_neutral_boot_stop_digest_equals_pristine(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    with _neutral_boot(home):
        pass
    digest_a = writable_state_digest(home)
    with _neutral_boot(home) as (_app, client):
        _recall(client)
    digest_b = writable_state_digest(home)
    assert digest_a.digest == digest_b.digest, digest_a.diff(digest_b)


def test_neutral_payload_equals_default_payload(tmp_path: Path) -> None:
    neutral_home = _ready_home(tmp_path / "neutral-side")
    default_home = _ready_home(tmp_path / "default-side")
    with _neutral_boot(neutral_home) as (_app, client):
        neutral_body = _recall(client)
    with _default_boot(default_home) as (_app2, client2):
        default_body = _recall(client2)
    assert _canonical(neutral_body) == _canonical(default_body)


def test_neutral_creates_no_daemon_log(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    with _neutral_boot(home):
        pass
    assert not (home / "daemon.log").exists()


def test_neutral_leaves_endpoint_record_absent(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    with _neutral_boot(home):
        pass
    assert not (home / "endpoint.json").exists()


def test_neutral_leaves_existing_endpoint_record_byte_identical(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    endpoint = home / "endpoint.json"
    endpoint.write_bytes(b'{"port": 1234, "pid": 4242}\n')
    before = endpoint.read_bytes()
    with _neutral_boot(home):
        assert endpoint.read_bytes() == before
    assert endpoint.read_bytes() == before


def test_neutral_boot_creates_no_background_tasks(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    ready_report = _neutral().ReadyReport
    with _neutral_boot(home) as (app, _client):
        assert all(getattr(app.state, name, None) is None for name in _LOOP_STATE_NAMES)
        assert app.state.dream_worker.started is False
        assert app.state.memory.neutral is True
        assert app.state.neutral is True
        assert isinstance(app.state.neutral_readiness, ready_report)
        assert app.state.neutral_readiness.checks == ("R1", "R2", "R3", "R4")


def test_neutral_starts_no_reinforcement_thread(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    with _watch_thread_starts() as spy:
        with _neutral_boot(home) as (app, _client):
            assert app.state.memory.neutral is True
            assert app.state.memory._reinforce_thread is None
            assert "reinforce-worker" not in spy.started_names()
            assert not any(t.name == "reinforce-worker" for t in spy.new_threads())
        assert "reinforce-worker" not in spy.started_names()
        assert not any(t.name == "reinforce-worker" for t in spy.new_threads())


def test_spy_detects_real_reinforce_worker_on_default_boot(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    with _watch_thread_starts() as spy:
        with _default_boot(home) as (app, _client):
            assert app.state.memory.neutral is False
            assert app.state.memory._reinforce_thread is not None
            assert "reinforce-worker" in spy.started_names()
            assert any(t.name == "reinforce-worker" for t in spy.new_threads())


def test_neutral_runs_no_recorder_but_default_negative_control_fires(tmp_path: Path) -> None:
    from mnemoseed_local.daemon.memory import MemoryService

    hits: list[str] = []
    served: list[str] = []
    real_hits = MemoryService._record_hits
    real_served = MemoryService._record_served

    def counting_hits(self: object, *args: object, **kwargs: object) -> object:
        hits.append("entry")
        return real_hits(self, *args, **kwargs)  # type: ignore[arg-type]

    def counting_served(self: object, *args: object, **kwargs: object) -> object:
        served.append("entry")
        return real_served(self, *args, **kwargs)  # type: ignore[arg-type]

    neutral_home = _ready_home(tmp_path / "neutral-side")
    with (
        mock.patch.object(MemoryService, "_record_hits", counting_hits),
        mock.patch.object(MemoryService, "_record_served", counting_served),
    ):
        with _neutral_boot(neutral_home) as (app, client):
            app.state.memory._clock = lambda: FIXED_CLOCK
            before = writable_state_digest(neutral_home)
            body = _recall(client)
            after = writable_state_digest(neutral_home)
            entries = body["memory"]["entries"]
            assert any(
                entry.get("kind") == "chunk" and entry.get("id") == "golden-target" for entry in entries
            )
            assert hits and served
            assert app.state.memory._reinforce_queue.empty()
            assert app.state.memory._reinforce_thread is None
            assert before.digest == after.digest
        rows = _sqlite_rows(neutral_home / "meta.db", "SELECT COUNT(*) FROM consumption_events")
        assert rows[0][0] == 0

    hits.clear()
    served.clear()
    default_home = _ready_home(tmp_path / "default-side")
    with (
        mock.patch.object(MemoryService, "_record_hits", counting_hits),
        mock.patch.object(MemoryService, "_record_served", counting_served),
    ):
        with _default_boot(default_home) as (app2, client2):
            app2.state.memory._clock = lambda: FIXED_CLOCK
            before_default = writable_state_digest(default_home)
            _recall(client2)
            after_default = writable_state_digest(default_home)
            assert hits and served
        assert "meta.db" in _changed(before_default, after_default)
        rows = _sqlite_rows(default_home / "meta.db", "SELECT COUNT(*) FROM consumption_events")
        assert rows[0][0] > 0


def test_kept_boot_write_absorbed_before_digest_a(tmp_path: Path, boot_write: str) -> None:
    mode = boot_write
    if mode == "credential":
        home = build_fixture_home(tmp_path / "fixture")
        (home / "secrets" / "daemon.credential.key").unlink()
        baseline = writable_state_digest(home)
        with _neutral_boot(home):
            pass
        digest_a = writable_state_digest(home)
        assert credential_path(home).exists()
        assert digest_a.digest != baseline.digest
    else:
        home = _ready_home(tmp_path)
        baseline = writable_state_digest(home)
        with _neutral_boot(home):
            pass
        digest_a = writable_state_digest(home)
        rows = _sqlite_rows(home / "meta.db", "SELECT COUNT(*) FROM config")
        assert rows and rows[0][0] >= 1
        assert "meta.db" in _changed(baseline, digest_a)
    with _neutral_boot(home):
        pass
    digest_b = writable_state_digest(home)
    assert digest_a.digest == digest_b.digest


@pytest.fixture(params=["credential", "config_reconcile"])
def boot_write(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _sqlite_rows(db: Path, sql: str) -> list[tuple[object, ...]]:
    import sqlite3

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_neutral_flag_is_eval_only() -> None:
    assert _neutral_true_violations(_REPO_ROOT / "src") == []


def test_neutral_scan_killer_planted_literal_fires(tmp_path: Path) -> None:
    planted = tmp_path / "src" / "mnemoseed_local" / "x.py"
    planted.parent.mkdir(parents=True)
    planted.write_text("create_app(neutral=True)\n", encoding="utf-8")
    nested = tmp_path / "src" / "mnemoseed_local" / "daemon" / "deep" / "y.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("MemoryService(stores, cfg, neutral=True)\n", encoding="utf-8")
    exempt = tmp_path / "src" / "mnemoseed_local" / "eval" / "realcorpus_recall" / "z.py"
    exempt.parent.mkdir(parents=True)
    exempt.write_text("create_app(neutral=True)\n", encoding="utf-8")
    forwarded = tmp_path / "src" / "mnemoseed_local" / "daemon" / "ok.py"
    forwarded.write_text("MemoryService(stores, cfg, neutral=neutral)\n", encoding="utf-8")
    assert _neutral_true_violations(tmp_path) == [
        "daemon/deep/y.py:1 neutral=True",
        "x.py:1 neutral=True",
    ]


def test_neutral_scan_flags_non_name_assignment(tmp_path: Path) -> None:
    planted = tmp_path / "src" / "mnemoseed_local" / "daemon" / "z.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(
        "app.state.neutral = True\napp.state.neutral = forwarded\napp.state.neutral: bool = enabled\n",
        encoding="utf-8",
    )
    assert _neutral_true_violations(tmp_path) == [
        "daemon/z.py:1 neutral=True",
        "daemon/z.py:2 neutral=forwarded",
        "daemon/z.py:3 neutral=enabled",
    ]


def _package_root(root: Path) -> Path:
    root = Path(root)
    for candidate in (root / "mnemoseed_local", root / "src" / "mnemoseed_local"):
        if candidate.is_dir():
            return candidate
    raise AssertionError(f"no mnemoseed_local package under {root}")


def _neutral_true_violations(root: Path) -> list[str]:
    base = _package_root(root)
    paths = [path for path in sorted(base.rglob("*.py")) if "__pycache__" not in path.parts]
    if not paths:
        raise AssertionError(f"neutral scan found no Python modules under {base}")
    offenders: list[str] = []
    for path in paths:
        rel = path.relative_to(base)
        if rel.parts and rel.parts[0] == "eval":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg != "neutral":
                        continue
                    value = keyword.value
                    if isinstance(value, ast.Name) and value.id == "neutral":
                        continue
                    offenders.append(f"{rel.as_posix()}:{keyword.lineno} neutral={ast.unparse(value)}")
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = list(node.targets) if isinstance(node, ast.Assign) else [node.target]
                value = node.value
                if value is None:
                    continue
                for target in targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and target.attr == "neutral"
                        and not (isinstance(value, ast.Name) and value.id == "neutral")
                    ):
                        offenders.append(f"{rel.as_posix()}:{node.lineno} neutral={ast.unparse(value)}")
    return offenders


def test_restore_work_home_refuses_existing_target(tmp_path: Path) -> None:
    source = _make_fixture(tmp_path)
    snapshot_copy = fresh_copy(source, tmp_path / "snapshot")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    home = _neutral_app().restore_work_home(snapshot_copy, temp_root, index=1)
    assert home.is_dir()
    assert home == temp_root / "replay-1"
    with pytest.raises(InvalidRun, match="exists"):
        _neutral_app().restore_work_home(snapshot_copy, temp_root, index=1)


def _storage_fields(root: Path) -> dict[str, str]:
    return {
        "vector_uri": (root / "chunks.lance").as_posix(),
        "vector_instance_uri": (root / "extra.lance").as_posix(),
        "graph_path": (root / "graph.db").as_posix(),
        "isolated_path": (root / "isolated.db").as_posix(),
        "meta_path": (root / "meta.db").as_posix(),
        "model_dir": (root / "models" / "bge-m3").as_posix(),
    }


def _config_text_from(fields: dict[str, str]) -> str:
    return (
        'preset = "embedded"\n'
        "[storage.vector]\n"
        f"uri = {json.dumps(fields['vector_uri'])}\n"
        "dimensions = 64\n"
        "[storage.vector.instances.extra]\n"
        f"uri = {json.dumps(fields['vector_instance_uri'])}\n"
        "[storage.graph]\n"
        f"path = {json.dumps(fields['graph_path'])}\n"
        "[storage.graph.instances.isolated]\n"
        f"path = {json.dumps(fields['isolated_path'])}\n"
        "[storage.meta]\n"
        f"path = {json.dumps(fields['meta_path'])}\n"
        "[storage.embed]\n"
        'driver = "synthetic"\n'
        "dimension = 64\n"
        f"model_dir = {json.dumps(fields['model_dir'])}\n"
    )


def _snapshot_tree(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_restore_work_home_rebases_snapshot_paths_to_work_home(tmp_path: Path) -> None:
    import tomllib

    snapshot_copy = tmp_path / "snapshot"
    snapshot_copy.mkdir()
    config = snapshot_copy / "config.toml"
    config.write_text(_config_text_from(_storage_fields(snapshot_copy)), encoding="utf-8")
    (snapshot_copy / "graph.db").write_bytes(b"snapshot-graph")
    before = _snapshot_tree(snapshot_copy)
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    home = _neutral_app().restore_work_home(snapshot_copy, temp_root, index=1)
    parsed = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    vector = parsed["storage"]["vector"]
    graph = parsed["storage"]["graph"]
    assert Path(vector["uri"]) == home / "chunks.lance"
    assert Path(vector["instances"]["extra"]["uri"]) == home / "extra.lance"
    assert Path(graph["path"]) == home / "graph.db"
    assert Path(graph["instances"]["isolated"]["path"]) == home / "isolated.db"
    assert Path(parsed["storage"]["meta"]["path"]) == home / "meta.db"
    assert Path(parsed["storage"]["embed"]["model_dir"]) == home / "models" / "bge-m3"
    loaded = config_module.load_config(home / "config.toml")
    assert Path(loaded.layer_instances("vector")["main"].params["uri"]) == home / "chunks.lance"
    assert Path(loaded.layer_instances("vector")["extra"].params["uri"]) == home / "extra.lance"
    assert Path(loaded.layer_instances("graph")["main"].params["path"]) == home / "graph.db"
    assert Path(loaded.layer_instances("graph")["isolated"].params["path"]) == home / "isolated.db"
    assert _snapshot_tree(snapshot_copy) == before


def test_restore_work_home_rejects_unsafe_config_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    snapshot_probe = tmp_path / "snapshot-probe"
    snapshot_probe.mkdir()
    bad_overrides = [
        {"vector_uri": (outside / "chunks.lance").as_posix()},
        {"vector_instance_uri": (outside / "extra.lance").as_posix()},
        {"graph_path": (outside / "graph.db").as_posix()},
        {"isolated_path": (outside / "isolated.db").as_posix()},
        {"meta_path": (outside / "meta.db").as_posix()},
        {"model_dir": (outside / "models" / "bge-m3").as_posix()},
        {"model_dir": (snapshot_probe / "other" / "model").as_posix()},
        {"graph_path": "../outside.db"},
        {"vector_uri": "../outside.lance"},
        {"vector_instance_uri": "../extra.lance"},
        {"model_dir": "other-model"},
        {"model_dir": "../models"},
    ]
    launches: list[object] = []

    def fail_launch(*args: object, **kwargs: object) -> object:
        launches.append((args, kwargs))
        pytest.fail("daemon launched for unsafe config")

    monkeypatch.setattr(isolation, "launch_daemon", fail_launch)
    for index, override in enumerate(bad_overrides):
        snapshot_copy = tmp_path / f"snapshot-{index}"
        snapshot_copy.mkdir()
        fields = _storage_fields(snapshot_copy)
        fields.update(override)
        config = snapshot_copy / "config.toml"
        config.write_text(_config_text_from(fields), encoding="utf-8")
        before = config.read_bytes()
        temp_root = tmp_path / f"temp-{index}"
        temp_root.mkdir()
        with pytest.raises(InvalidRun):
            _neutral_app().replay_home(snapshot_copy, temp_root, index=1, probes=(), baseline_sha256="b" * 64)
        assert config.read_bytes() == before
    assert not launches


def test_restore_work_home_refuses_links_before_copy(tmp_path: Path) -> None:
    snapshot_copy = tmp_path / "snapshot"
    snapshot_copy.mkdir()
    (snapshot_copy / "config.toml").write_text('preset = "embedded"\n', encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(outside), str(snapshot_copy / "linked"))
    else:
        (snapshot_copy / "linked").symlink_to(outside, target_is_directory=True)
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    with pytest.raises(InvalidRun):
        _neutral_app().restore_work_home(snapshot_copy, temp_root, index=1)
    assert not (temp_root / "replay-1").exists()


def test_restore_work_home_refuses_hardlinks_before_copy(tmp_path: Path) -> None:
    snapshot_copy = tmp_path / "snapshot"
    snapshot_copy.mkdir()
    (snapshot_copy / "config.toml").write_text('preset = "embedded"\n', encoding="utf-8")
    outside_file = tmp_path / "outside.bin"
    outside_file.write_bytes(b"outside")
    os.link(outside_file, snapshot_copy / "linked.bin")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    with pytest.raises(InvalidRun):
        _neutral_app().restore_work_home(snapshot_copy, temp_root, index=1)
    assert not (temp_root / "replay-1").exists()
    assert outside_file.read_bytes() == b"outside"


def test_restore_work_home_keeps_valid_relative_config_unchanged(tmp_path: Path) -> None:
    import tomllib

    snapshot_copy = tmp_path / "snapshot"
    snapshot_copy.mkdir()
    fields = {
        "vector_uri": "chunks.lance",
        "vector_instance_uri": "extra.lance",
        "graph_path": "graph.db",
        "isolated_path": "isolated.db",
        "meta_path": "meta.db",
        "model_dir": "models/bge-m3",
    }
    config = snapshot_copy / "config.toml"
    config.write_bytes(_config_text_from(fields).encode("utf-8"))
    before = config.read_bytes()
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    home = _neutral_app().restore_work_home(snapshot_copy, temp_root, index=1)
    assert (home / "config.toml").read_bytes() == before
    assert config.read_bytes() == before
    parsed = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert parsed["storage"]["vector"]["uri"] == "chunks.lance"
    assert parsed["storage"]["graph"]["instances"]["isolated"]["path"] == "isolated.db"
    assert parsed["storage"]["embed"]["model_dir"] == "models/bge-m3"


def test_restore_work_home_accepts_missing_config(tmp_path: Path) -> None:
    snapshot_copy = tmp_path / "snapshot"
    snapshot_copy.mkdir()
    (snapshot_copy / "meta.db").write_bytes(b"meta")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    home = _neutral_app().restore_work_home(snapshot_copy, temp_root, index=1)
    assert home.is_dir()
    assert not (home / "config.toml").exists()
    assert (home / "meta.db").read_bytes() == b"meta"
    assert (snapshot_copy / "meta.db").read_bytes() == b"meta"


def test_restore_work_home_relocates_live_alias_into_work_home(tmp_path: Path) -> None:
    import tomllib

    snapshot_copy = tmp_path / "snapshot"
    snapshot_copy.mkdir()
    fields = _storage_fields(snapshot_copy)
    live_root = (Path.home() / ".mnemoseed-local").as_posix()
    fields["graph_path"] = "~/.mnemoseed-local/graph.db"
    fields["isolated_path"] = f"{live_root}/isolated.db"
    (snapshot_copy / "config.toml").write_text(_config_text_from(fields), encoding="utf-8")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    home = _neutral_app().restore_work_home(snapshot_copy, temp_root, index=1)
    parsed = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert Path(parsed["storage"]["graph"]["path"]) == home / "graph.db"
    assert Path(parsed["storage"]["graph"]["instances"]["isolated"]["path"]) == home / "isolated.db"
    text = (home / "config.toml").read_text(encoding="utf-8")
    assert "~/.mnemoseed-local" not in text
    assert live_root not in text


def test_warm_up_home_returns_healthz_and_digest_a(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    warm = _neutral_app().warm_up_home(home, timeout_s=60.0)
    assert warm.healthy is True
    assert warm.healthz["status"] == "ok"
    assert warm.digest_a.digest == writable_state_digest(home).digest


def test_warm_up_home_reports_refusal_from_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _ready_home(tmp_path)
    stderr_path = home.parent / "warmup.stderr.log"

    class _Exited:
        returncode = 1
        pid = FIXED_PID

        def poll(self) -> int:
            return 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

        def kill(self) -> None:
            raise AssertionError("kill fallback used")

        def terminate(self) -> None:
            raise AssertionError("terminate fallback used")

        def send_signal(self, _signal: object) -> None:
            return None

    def refusing_launch(home_arg: Path, port: int, **kwargs: object) -> object:
        target = kwargs.get("stderr_path", stderr_path)
        Path(str(target)).write_text(
            "neutral readiness: R2 seed_state: scores.db seed_state is 'pending' — "
            "boot the default daemon once on a scratch copy\n",
            encoding="utf-8",
        )
        return isolation.DaemonHandle(
            home=Path(home_arg),
            port=port,
            base_url=f"http://{isolation.LOOPBACK_HOST}:{port}",
            process=_Exited(),
            process_group=True,
        )

    monkeypatch.setattr(isolation, "launch_daemon", refusing_launch)
    with pytest.raises(InvalidRun, match="R2") as excinfo:
        _neutral_app().warm_up_home(home, timeout_s=1.0)
    assert str(excinfo.value).startswith("neutral warm-up refused")
    assert str(excinfo.value).count("neutral warm-up refused") == 1


def test_neutral_launcher_stops_gracefully(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    port = isolation.allocate_spare_port()
    stderr_path = home.parent / f"warmup-{port}.stderr.log"
    handle = isolation.launch_daemon(
        home,
        port,
        app_target=_neutral_app().ASGI_TARGET,
        factory=True,
        new_process_group=True,
        stderr_path=stderr_path,
        neutral_factory=True,
    )
    killed: list[int] = []
    signals: list[object] = []
    terminated: list[int] = []
    real_send_signal = handle.process.send_signal

    def spying_send_signal(sig: object) -> None:
        signals.append(sig)
        return real_send_signal(sig)  # type: ignore[arg-type]

    real_kill = handle.process.kill

    def spying_kill() -> None:
        killed.append(1)
        return real_kill()

    real_terminate = handle.process.terminate

    def spying_terminate() -> None:
        terminated.append(1)
        return real_terminate()

    handle.process.send_signal = spying_send_signal  # type: ignore[method-assign]
    handle.process.kill = spying_kill  # type: ignore[method-assign]
    handle.process.terminate = spying_terminate  # type: ignore[method-assign]
    try:
        isolation.stop_daemon(handle, graceful=True)
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""
        assert handle.process.returncode == 0, stderr[-2000:]
        assert killed == []
        assert terminated == []
        expected_signal = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT
        assert signals == [expected_signal]
        assert not (home / "endpoint.json").exists()
    finally:
        if handle.process.poll() is None:
            handle.process.kill()
            handle.process.wait(timeout=10.0)


def test_daemon_command_default_is_unchanged() -> None:
    port = isolation.allocate_spare_port()
    assert isolation.daemon_command(port) == [
        sys.executable,
        "-m",
        "uvicorn",
        isolation.DEFAULT_APP_TARGET,
        "--host",
        isolation.LOOPBACK_HOST,
        "--port",
        str(port),
    ]
    assert isolation.daemon_command(port, factory=True) == [
        sys.executable,
        "-m",
        "uvicorn",
        isolation.DEFAULT_APP_TARGET,
        "--factory",
        "--host",
        isolation.LOOPBACK_HOST,
        "--port",
        str(port),
    ]


@pytest.mark.skipif(os.name != "nt", reason="SIGBREAK guard is Windows-only")
def test_daemon_command_windows_neutral_factory_uses_sigbreak_guard() -> None:
    port = isolation.allocate_spare_port()
    target = _neutral_app().ASGI_TARGET
    command = isolation.daemon_command(port, app_target=target, factory=True, neutral_factory=True)
    assert command[:2] == [sys.executable, "-c"]
    guard = command[2]
    assert "signal.SIGBREAK" in guard
    assert "signal.default_int_handler" in guard
    assert "runpy.run_module('uvicorn', run_name='__main__', alter_sys=True)" in guard
    assert command[3:] == [
        target,
        "--factory",
        "--host",
        isolation.LOOPBACK_HOST,
        "--port",
        str(port),
    ]
    assert isolation.daemon_command(port, app_target=target, factory=True) == [
        sys.executable,
        "-m",
        "uvicorn",
        target,
        "--factory",
        "--host",
        isolation.LOOPBACK_HOST,
        "--port",
        str(port),
    ]


def test_launch_daemon_threads_timeout_s_to_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    home = tmp_path / "home"
    home.mkdir()
    process = _FakeProcess()

    def fake_popen(*args: object, **kwargs: object) -> _FakeProcess:
        return process

    def refuse_health(*args: object, **kwargs: object) -> object:
        raise httpx.ConnectError("not ready")

    monkeypatch.setattr(isolation.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(isolation.httpx, "get", refuse_health)
    started = time.monotonic()
    with pytest.raises(InvalidRun, match="timeout"):
        isolation.launch_daemon(home, isolation.allocate_spare_port(), timeout_s=0.3)
    elapsed = time.monotonic() - started
    assert elapsed < 5.0
    assert process.terminated == 1


class _GracefulProcess:
    def __init__(self, *, code: int = 0, timeout: bool = False) -> None:
        self.returncode: int | None = None
        self.code = code
        self.timeout = timeout
        self.signals: list[object] = []
        self.waits: list[float | None] = []
        self.killed = 0
        self.terminated = 0
        self.pid = FIXED_PID

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.timeout:
            raise subprocess.TimeoutExpired(cmd="daemon", timeout=timeout)
        self.returncode = self.code
        return self.code

    def send_signal(self, sig: object) -> None:
        self.signals.append(sig)

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9

    def terminate(self) -> None:
        self.terminated += 1
        self.returncode = 0


def _handle_for(process: object, *, process_group: bool = True) -> isolation.DaemonHandle:
    return isolation.DaemonHandle(
        home=Path("synthetic-home"),
        port=12345,
        base_url=f"http://{isolation.LOOPBACK_HOST}:12345",
        process=process,  # type: ignore[arg-type]
        process_group=process_group,
    )


@pytest.mark.skipif(os.name != "nt", reason="CTRL_BREAK_EVENT is Windows-only")
def test_graceful_stop_requires_owned_process_group() -> None:
    process = _GracefulProcess()
    with pytest.raises(InvalidRun, match="process group"):
        isolation.stop_daemon(_handle_for(process, process_group=False), graceful=True)
    assert process.signals == []
    assert process.killed == 0
    assert process.terminated == 0


def test_graceful_stop_timeout_raises_without_kill_fallback() -> None:
    process = _GracefulProcess(timeout=True)
    with pytest.raises(InvalidRun, match="cleanly"):
        isolation.stop_daemon(_handle_for(process), graceful=True)
    assert process.waits == [isolation.GRACEFUL_STOP_TIMEOUT_S]
    assert isolation.GRACEFUL_STOP_TIMEOUT_S == 20.0
    assert process.killed == 0
    assert process.terminated == 0
    expected_signal = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT
    assert process.signals == [expected_signal]


@pytest.mark.parametrize("code", [1, 3])
def test_graceful_stop_nonzero_exit_raises(code: int) -> None:
    process = _GracefulProcess(code=code)
    with pytest.raises(InvalidRun, match=str(code)):
        isolation.stop_daemon(_handle_for(process), graceful=True)
    assert process.killed == 0
    assert process.terminated == 0


def test_warm_up_home_reports_bounded_refusal_on_not_ready_fixture(tmp_path: Path) -> None:
    home = _ready_home(tmp_path, FixtureOptions(seed_state="absent"))
    started = time.monotonic()
    with pytest.raises(InvalidRun) as excinfo:
        _neutral_app().warm_up_home(home, timeout_s=30.0)
    elapsed = time.monotonic() - started
    message = str(excinfo.value)
    assert message.startswith("neutral warm-up refused")
    assert message.count("neutral warm-up refused") == 1
    assert "R2" in message
    assert "seed_state" in message
    assert "re-run the readiness check" in message
    assert FIXED_CREDENTIAL not in message
    assert elapsed < 25.0


def test_serve_probe_pass_reports_bounded_refusal_on_not_ready_fixture(tmp_path: Path) -> None:
    home = _ready_home(tmp_path, FixtureOptions(seed_state="absent"))
    started = time.monotonic()
    with pytest.raises(InvalidRun) as excinfo:
        _neutral_app().serve_probe_pass(home, (), timeout_s=30.0)
    elapsed = time.monotonic() - started
    message = str(excinfo.value)
    assert message.startswith("neutral probe pass refused")
    assert "warm-up" not in message
    assert message.count("neutral probe pass refused") == 1
    assert "R2" in message
    assert "seed_state" in message
    assert "re-run the readiness check" in message
    assert elapsed < 25.0


def test_warm_up_home_refusal_omits_credential_from_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _ready_home(tmp_path)
    stderr_path = home.parent / "warmup-secret.stderr.log"

    class _Exited:
        returncode = 1
        pid = FIXED_PID

        def poll(self) -> int:
            return 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

        def kill(self) -> None:
            raise AssertionError("kill fallback used")

        def terminate(self) -> None:
            raise AssertionError("terminate fallback used")

        def send_signal(self, _signal: object) -> None:
            return None

    def refusing_launch(home_arg: Path, port: int, **kwargs: object) -> object:
        target = kwargs.get("stderr_path", stderr_path)
        Path(str(target)).write_text(
            f"neutral readiness: R2 seed_state: bad — re-run the readiness check\n"
            f"Authorization: Bearer {FIXED_CREDENTIAL}\n",
            encoding="utf-8",
        )
        return isolation.DaemonHandle(
            home=Path(home_arg),
            port=port,
            base_url=f"http://{isolation.LOOPBACK_HOST}:{port}",
            process=_Exited(),
            process_group=True,
        )

    monkeypatch.setattr(isolation, "launch_daemon", refusing_launch)
    with pytest.raises(InvalidRun, match="R2") as excinfo:
        _neutral_app().warm_up_home(home, timeout_s=1.0)
    message = str(excinfo.value)
    assert message.startswith("neutral warm-up refused")
    assert message.count("neutral warm-up refused") == 1
    assert "re-run the readiness check" in message
    assert FIXED_CREDENTIAL not in message


def test_warm_up_home_prefixes_raised_launch_refusal_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _ready_home(tmp_path)

    def refusing_launch(home_arg: Path, port: int, **kwargs: object) -> object:
        target = kwargs.get("stderr_path")
        Path(str(target)).write_text(
            "neutral readiness: R2 seed_state: bad — re-run the readiness check\n"
            f"Authorization: Bearer {FIXED_CREDENTIAL}\n",
            encoding="utf-8",
        )
        raise InvalidRun("daemon exited before readiness with exit code 1")

    monkeypatch.setattr(isolation, "launch_daemon", refusing_launch)
    with pytest.raises(InvalidRun) as excinfo:
        _neutral_app().warm_up_home(home, timeout_s=1.0)
    message = str(excinfo.value)
    assert message.startswith("neutral warm-up refused")
    assert message.count("neutral warm-up refused") == 1
    assert "R2 seed_state" in message
    assert "re-run the readiness check" in message
    assert FIXED_CREDENTIAL not in message


@pytest.mark.parametrize("entrypoint", ["warm_up", "probe_pass"])
def test_post_launch_poll_refusal_reports_exit_code_when_stderr_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str
) -> None:
    home = _ready_home(tmp_path)
    stderr_path = home.parent / f"exited-{entrypoint}.stderr.log"

    def fake_launch(home_arg: Path, port: int, **kwargs: object) -> isolation.DaemonHandle:
        target = kwargs.get("stderr_path", stderr_path)
        Path(str(target)).write_text("", encoding="utf-8")
        return isolation.DaemonHandle(
            home=Path(home_arg),
            port=port,
            base_url=f"http://{isolation.LOOPBACK_HOST}:{port}",
            process=_FakeProcess(returncode=17),
            process_group=True,
        )

    monkeypatch.setattr(isolation, "launch_daemon", fake_launch)
    prefix = "neutral warm-up refused" if entrypoint == "warm_up" else "neutral probe pass refused"
    with pytest.raises(InvalidRun) as excinfo:
        if entrypoint == "warm_up":
            _neutral_app().warm_up_home(home, timeout_s=1.0)
        else:
            _neutral_app().serve_probe_pass(home, (), timeout_s=1.0)
    message = str(excinfo.value)
    assert message.startswith(prefix)
    assert message.count(prefix) == 1
    assert "17" in message


@pytest.mark.parametrize("entrypoint", ["warm_up", "probe_pass"])
@pytest.mark.parametrize("shape", ["malformed", "non-object"])
def test_healthz_malformed_body_refuses_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: str,
    shape: str,
) -> None:
    import httpx

    home = _ready_home(tmp_path)
    handles: list[isolation.DaemonHandle] = []

    def fake_launch(home_arg: Path, port: int, **kwargs: object) -> isolation.DaemonHandle:
        handle = isolation.DaemonHandle(
            home=Path(home_arg),
            port=port,
            base_url=f"http://{isolation.LOOPBACK_HOST}:{port}",
            process=_FakeProcess(),  # type: ignore[arg-type]
            process_group=True,
        )
        handles.append(handle)
        return handle

    def bad_get(url: str, **kwargs: object) -> httpx.Response:
        if shape == "malformed":
            return httpx.Response(200, text="not-json", request=httpx.Request("GET", url))
        return httpx.Response(200, json=["not", "an", "object"], request=httpx.Request("GET", url))

    monkeypatch.setattr(isolation, "launch_daemon", fake_launch)
    monkeypatch.setattr(httpx, "get", bad_get)
    with pytest.raises(InvalidRun, match="healthz"):
        if entrypoint == "warm_up":
            _neutral_app().warm_up_home(home, timeout_s=5.0)
        else:
            _neutral_app().serve_probe_pass(home, (), timeout_s=5.0)
    assert len(handles) == 1
    process = handles[0].process
    assert process.returncode == 0  # type: ignore[attr-defined]
    assert process.killed == 0  # type: ignore[attr-defined]
    assert process.terminated == 0  # type: ignore[attr-defined]


def test_serve_probe_pass_stops_handle_when_credential_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _ready_home(tmp_path)
    process = _GracefulProcess()
    process.returncode = None

    def fake_launch(home_arg: Path, port: int, **kwargs: object) -> isolation.DaemonHandle:
        return isolation.DaemonHandle(
            home=Path(home_arg),
            port=port,
            base_url=f"http://{isolation.LOOPBACK_HOST}:{port}",
            process=process,  # type: ignore[arg-type]
            process_group=True,
        )

    def failing_credential(path: Path) -> str:
        raise RuntimeError("credential unavailable")

    monkeypatch.setattr(isolation, "launch_daemon", fake_launch)
    monkeypatch.setattr(_neutral_app(), "read_credential_at", failing_credential)
    with pytest.raises(RuntimeError, match="credential unavailable"):
        _neutral_app().serve_probe_pass(home, (), timeout_s=5.0)
    expected_signal = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT
    assert process.signals == [expected_signal]
    assert process.killed == 0
    assert process.terminated == 0


def test_serve_probe_pass_hash_arm_and_rank_scoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mnemoseed_local.eval.realcorpus_recall.normalize import text_sha256

    home = _ready_home(tmp_path)
    target_text = "LanternLedger checkpoint storage note"
    body: dict[str, object] = {
        "memory": {
            "entries": [
                {
                    "kind": "chunk",
                    "id": "other",
                    "text": "unrelated text",
                    "truncated": False,
                    "original_tokens": 4,
                    "delivered_tokens": 4,
                    "tokens": 4,
                },
                {
                    "kind": "graph",
                    "id": "graph-node",
                    "truncated": False,
                    "original_tokens": 3,
                    "delivered_tokens": 3,
                    "tokens": 3,
                },
                {
                    "kind": "chunk",
                    "id": "served-third",
                    "text": target_text,
                    "truncated": False,
                    "original_tokens": 8,
                    "delivered_tokens": 8,
                    "tokens": 8,
                },
            ],
            "tokens_used": 42,
        }
    }
    _stub_neutral_server(monkeypatch, recall_body=body)
    probe_request = _neutral_app().ProbeRequest
    probes = (
        probe_request(
            qid="p1",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=(),
            family_hashes=(text_sha256(target_text),),
        ),
    )
    served = _neutral_app().serve_probe_pass(home, probes, timeout_s=60.0)
    assert len(served.outcomes) == 1
    outcome = served.outcomes[0]
    assert outcome.hit is True
    assert outcome.rank == 3
    assert outcome.tokens_used == 42
    assert outcome.served_ids == ("other", "graph-node", "served-third")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"memory": "bad"},
        {"memory": {"tokens_used": 10}},
        {"memory": {"entries": None, "tokens_used": 10}},
        {"memory": {"entries": "bad", "tokens_used": 10}},
        {"memory": {"entries": {"id": "x"}, "tokens_used": 10}},
        {"memory": {"entries": ["bad"], "tokens_used": 10}},
        {"memory": {"entries": [{"kind": "chunk", "text": "x"}], "tokens_used": 10}},
        {"memory": {"entries": [{"kind": "chunk", "id": 7, "text": "x"}], "tokens_used": 10}},
        {"memory": {"entries": [{"kind": "chunk", "id": "", "text": "x"}], "tokens_used": 10}},
        {"memory": {"entries": [{"id": "x", "text": "x"}], "tokens_used": 10}},
        {"memory": {"entries": []}},
        {"memory": {"entries": [], "tokens_used": True}},
        {"memory": {"entries": [], "tokens_used": -1}},
        {"memory": {"entries": [], "tokens_used": "10"}},
        {"memory": {"entries": [{"kind": "chunk", "id": "x", "text": 7}], "tokens_used": 10}},
        {"memory": {"entries": [{"kind": "chunk", "id": "x"}], "tokens_used": 10}},
    ],
)
def test_serve_probe_pass_rejects_malformed_recall_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: dict[str, object]
) -> None:
    home = _ready_home(tmp_path)
    _stub_neutral_server(monkeypatch, recall_body=body)
    probe_request = _neutral_app().ProbeRequest
    probes = (
        probe_request(
            qid="p1",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=("golden-target",),
            family_hashes=(),
        ),
    )
    with pytest.raises(InvalidRun):
        _neutral_app().serve_probe_pass(home, probes, timeout_s=60.0)


@pytest.mark.parametrize(
    "entry",
    [
        {"kind": "chunk", "id": "x", "text": "x"},
        {
            "kind": "chunk",
            "id": "x",
            "text": "x",
            "truncated": 0,
            "original_tokens": 1,
            "delivered_tokens": 1,
            "tokens": 1,
        },
        {
            "kind": "chunk",
            "id": "x",
            "text": "x",
            "truncated": False,
            "original_tokens": -1,
            "delivered_tokens": 0,
            "tokens": 0,
        },
        {
            "kind": "chunk",
            "id": "x",
            "text": "x",
            "truncated": True,
            "original_tokens": 10,
            "delivered_tokens": 10,
            "tokens": 10,
        },
        {
            "kind": "chunk",
            "id": "x",
            "text": "x",
            "truncated": False,
            "original_tokens": 10,
            "delivered_tokens": 10,
            "tokens": 9,
        },
        {
            "kind": "chunk",
            "id": "x",
            "text": "x",
            "truncated": False,
            "original_tokens": 10,
            "delivered_tokens": 9,
            "tokens": 9,
        },
    ],
)
def test_serve_probe_pass_rejects_invalid_truncation_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: dict[str, object]
) -> None:
    home = _ready_home(tmp_path)
    _stub_neutral_server(monkeypatch, recall_body={"memory": {"entries": [entry], "tokens_used": 10}})
    probe_request = _neutral_app().ProbeRequest
    probes = (
        probe_request(
            qid="p1",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=("x",),
            family_hashes=(),
        ),
    )
    with pytest.raises(InvalidRun, match="truncation"):
        _neutral_app().serve_probe_pass(home, probes, timeout_s=60.0)


def test_serve_probe_pass_surfaces_truncation_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _ready_home(tmp_path)
    body: dict[str, object] = {
        "memory": {
            "entries": [
                {
                    "kind": "chunk",
                    "id": "golden-target",
                    "text": GOLDEN_QUERY,
                    "truncated": True,
                    "original_tokens": 2000,
                    "delivered_tokens": 800,
                    "tokens": 800,
                },
                {
                    "kind": "graph",
                    "id": "g1",
                    "truncated": False,
                    "original_tokens": 5,
                    "delivered_tokens": 5,
                    "tokens": 5,
                },
            ],
            "tokens_used": 42,
        }
    }
    _stub_neutral_server(monkeypatch, recall_body=body)
    probe_request = _neutral_app().ProbeRequest
    probes = (
        probe_request(
            qid="p1",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=("golden-target",),
            family_hashes=(),
        ),
    )
    served = _neutral_app().serve_probe_pass(home, probes, timeout_s=60.0)
    outcome = served.outcomes[0]
    assert outcome.hit is True
    assert outcome.truncated_entries == 1
    assert outcome.truncated_ratio == pytest.approx(0.5)
    assert outcome.hit_truncated is True
    assert served.truncated_entries == 1
    assert served.truncated_probes == 1
    assert served.truncated_ratio == pytest.approx(0.5)
    assert served.truncated_probe_ratio == pytest.approx(1.0)
    assert served.truncated_hits == 1


def test_serve_probe_pass_accumulates_truncation_across_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _ready_home(tmp_path)
    body: dict[str, object] = {
        "memory": {
            "entries": [
                {
                    "kind": "chunk",
                    "id": "golden-target",
                    "text": GOLDEN_QUERY,
                    "truncated": True,
                    "original_tokens": 2000,
                    "delivered_tokens": 800,
                    "tokens": 800,
                },
                {
                    "kind": "graph",
                    "id": "g1",
                    "truncated": False,
                    "original_tokens": 5,
                    "delivered_tokens": 5,
                    "tokens": 5,
                },
            ],
            "tokens_used": 42,
        }
    }
    _stub_neutral_server(monkeypatch, recall_body=body)
    probe_request = _neutral_app().ProbeRequest
    probes = (
        probe_request(
            qid="p1",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=("golden-target",),
            family_hashes=(),
        ),
        probe_request(
            qid="p2",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=("golden-target",),
            family_hashes=(),
        ),
    )
    served = _neutral_app().serve_probe_pass(home, probes, timeout_s=60.0)
    assert served.truncated_entries == 2
    assert served.truncated_probes == 2
    assert served.truncated_hits == 2
    assert served.truncated_ratio == pytest.approx(0.5)


def test_serve_probe_pass_untruncated_hit_with_truncated_competitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _ready_home(tmp_path)
    body: dict[str, object] = {
        "memory": {
            "entries": [
                {
                    "kind": "chunk",
                    "id": "competitor",
                    "text": "other text",
                    "truncated": True,
                    "original_tokens": 900,
                    "delivered_tokens": 100,
                    "tokens": 100,
                },
                {
                    "kind": "chunk",
                    "id": "golden-target",
                    "text": GOLDEN_QUERY,
                    "truncated": False,
                    "original_tokens": 6,
                    "delivered_tokens": 6,
                    "tokens": 6,
                },
            ],
            "tokens_used": 30,
        }
    }
    _stub_neutral_server(monkeypatch, recall_body=body)
    probe_request = _neutral_app().ProbeRequest
    probes = (
        probe_request(
            qid="p1",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=("golden-target",),
            family_hashes=(),
        ),
    )
    served = _neutral_app().serve_probe_pass(home, probes, timeout_s=60.0)
    outcome = served.outcomes[0]
    assert outcome.rank == 2
    assert outcome.truncated_entries == 1
    assert outcome.truncated_ratio == pytest.approx(0.5)
    assert outcome.hit_truncated is False
    assert served.truncated_entries == 1
    assert served.truncated_hits == 0


def test_serve_probe_pass_scores_hits_and_takes_digest_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _ready_home(tmp_path)
    calls = _stub_neutral_server(monkeypatch)
    probe_request = _neutral_app().ProbeRequest
    probes = (
        probe_request(
            qid="p1",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=("golden-target",),
            family_hashes=(),
        ),
        probe_request(
            qid="p2",
            profile_id=PROFILE,
            query="An unrelated question about tides.",
            family_ids=("absent-family",),
            family_hashes=("0" * 64,),
        ),
    )
    digest_a = writable_state_digest(home).digest
    pass_ = _neutral_app().serve_probe_pass(home, probes, timeout_s=60.0)
    assert [outcome.qid for outcome in pass_.outcomes] == ["p1", "p2"]
    assert [outcome.hit for outcome in pass_.outcomes] == [True, False]
    assert pass_.outcomes[0].rank == 1
    assert pass_.outcomes[0].tokens_used == 80
    assert pass_.outcomes[1].rank is None
    assert pass_.digest_b.digest == digest_a
    assert sum(1 for call in calls if call.get("recall") == "/memory/recall") == 2


def test_replay_home_reports_two_digests_and_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _make_fixture(tmp_path)
    snapshot_copy = fresh_copy(source, tmp_path / "snapshot")
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    calls = _stub_neutral_server(monkeypatch)
    probe_request = _neutral_app().ProbeRequest
    probes = (
        probe_request(
            qid="p1",
            profile_id=PROFILE,
            query=GOLDEN_QUERY,
            family_ids=("golden-target",),
            family_hashes=(),
        ),
    )
    expected_digest = writable_state_digest(snapshot_copy).digest
    replay = _neutral_app().replay_home(
        snapshot_copy, temp_root, index=1, probes=probes, baseline_sha256="b" * 64
    )
    assert replay.home == temp_root / "replay-1"
    assert replay.healthy is True
    assert replay.healthz["status"] == "ok"
    assert (
        replay.digest_a.digest,
        replay.digest_b.digest,
        replay.hits,
        replay.rank,
        replay.tokens_used,
        replay.baseline_sha256,
        replay.equal,
    ) == (expected_digest, expected_digest, 1, 1, 80, "b" * 64, True)
    assert replay.changed == ()
    assert sum(1 for call in calls if call.get("recall") == "/memory/recall") == 1
    assert sum(1 for call in calls if "launch" in call) == 2


def test_replay_proof_on_fixture_is_equal(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    proof = _neutral().run_replay_proof(home, (("p1", GOLDEN_QUERY), ("p2", "Tides and moons.")))
    assert proof.equal is True
    assert proof.probes == 2
    assert proof.digest_a == proof.digest_b
    assert proof.changed == ()


def test_replay_proof_reports_inequality_from_pass_two_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _ready_home(tmp_path)
    neutral_app = _neutral_app()
    real_open = neutral_app.open_neutral_app
    boots: list[int] = []
    marker = "pass-two-marker.txt"

    @contextmanager
    def mutating_open(path: Path, *, credential: str | None = None) -> Iterator[object]:
        boots.append(1)
        with real_open(path, credential=credential) as surface:
            if len(boots) == 2:
                _append_meta_audit_row(path)
                (path / marker).write_text("pass-two\n", encoding="utf-8")
            yield surface

    monkeypatch.setattr(neutral_app, "open_neutral_app", mutating_open)
    proof = _neutral().run_replay_proof(home, ((PROFILE, GOLDEN_QUERY),))
    assert len(boots) == 2
    assert proof.equal is False
    changed_paths = {rel for rel, _left, _right in proof.changed}
    assert marker in changed_paths
    assert "meta.db" in changed_paths
    rows = _sqlite_rows(
        home / "meta.db",
        "SELECT COUNT(*) FROM audit_log WHERE action = 'proof' AND detail = 'pass-two'",
    )
    assert rows[0][0] == 1


def _append_meta_audit_row(home: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(home / "meta.db")
    try:
        conn.execute(
            "INSERT INTO audit_log (at, actor, action, detail) VALUES (?, 'eval', 'proof', 'pass-two')",
            (FIXED_CLOCK,),
        )
        conn.commit()
    except sqlite3.Error:
        conn.execute("CREATE TABLE IF NOT EXISTS audit_log (at REAL, actor TEXT, action TEXT, detail TEXT)")
        conn.execute(
            "INSERT INTO audit_log (at, actor, action, detail) VALUES (?, 'eval', 'proof', 'pass-two')",
            (FIXED_CLOCK,),
        )
        conn.commit()
    finally:
        conn.close()


def _neutral_state(stores: object, config: object) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        neutral=True,
        memory=types.SimpleNamespace(neutral=True),
        dream_worker=types.SimpleNamespace(started=False),
        stores=stores,
        config=config,
    )


def _bge_config_home(tmp_path: Path) -> Path:
    home = _ready_home(tmp_path)
    config_path = home / "config.toml"
    text = config_path.read_text(encoding="utf-8")
    assert 'driver = "synthetic"' in text
    config_path.write_text(
        text.replace('driver = "synthetic"', 'driver = "bge_m3_onnx"'),
        encoding="utf-8",
    )
    return home


def test_assert_neutral_ready_refuses_incomplete_model_files(tmp_path: Path) -> None:
    import sqlite3

    home = _bge_config_home(tmp_path)
    with _fixture_stores(home) as (stores, config):
        assert stores.embed.info.name == "bge_m3_onnx"
        conn = sqlite3.connect((home / "scores.db").as_uri() + "?mode=ro", uri=True)
        try:
            score_tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ('chunk_score', 'score_meta')"
                ).fetchall()
            }
        finally:
            conn.close()
        assert score_tables == {"chunk_score", "score_meta"}
        state = _neutral_state(stores, config)
        model_dir = home / "models" / "bge-m3"
        assert not any((model_dir / name).exists() for name in _neutral().MODEL_FILE_NAMES)
        with pytest.raises(InvalidRun, match=r"R1.*model"):
            _neutral().assert_neutral_ready(state)
        for name in _neutral().MODEL_FILE_NAMES:
            dest = model_dir / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"model-bytes")
            dest.with_name(dest.name + ".complete").write_text(str(dest.stat().st_size), encoding="utf-8")
        ready = _neutral().assert_neutral_ready(state)
        assert ready.model_driver == "bge_m3_onnx"
        assert ready.checks == ("R1", "R2", "R3", "R4")


@pytest.mark.parametrize("missing", ["chunk_score", "score_meta"])
def test_assert_neutral_ready_refuses_missing_score_tables(tmp_path: Path, missing: str) -> None:
    import sqlite3

    home = _ready_home(tmp_path / missing)
    with _fixture_stores(home) as (stores, config):
        pass
    conn = sqlite3.connect(home / "scores.db")
    try:
        conn.execute(f'DROP TABLE "{missing}"')
        conn.commit()
    finally:
        conn.close()
    with _pinned_home(home):
        with pytest.raises(InvalidRun, match=rf"R1 score store.*{missing}"):
            _neutral().assert_neutral_ready(_neutral_state(stores, config))


_EXPECTED_MODEL_FILE_NAMES = ("model_quantized.onnx", "tokenizer.json", "sparse_linear.pt")


def _write_model_state(dest: Path, state: str) -> None:
    payload = b"model-bytes"
    if state == "missing":
        return
    if state == "empty":
        dest.write_bytes(b"")
        return
    dest.write_bytes(payload)
    complete = dest.with_name(dest.name + ".complete")
    partial = dest.with_name(dest.name + ".partial")
    if state == "legacy":
        return
    if state == "partial":
        partial.write_text("0", encoding="utf-8")
    elif state == "complete_ok":
        complete.write_text(str(len(payload)), encoding="utf-8")
    elif state == "complete_mismatch":
        complete.write_text(str(len(payload) + 1), encoding="utf-8")
    elif state == "complete_empty":
        complete.write_text("", encoding="utf-8")
    elif state == "complete_with_partial":
        complete.write_text(str(len(payload)), encoding="utf-8")
        partial.write_text("0", encoding="utf-8")
    else:
        raise AssertionError(f"unknown model file state: {state}")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("missing", False),
        ("empty", False),
        ("legacy", True),
        ("partial", False),
        ("complete_ok", True),
        ("complete_mismatch", False),
        ("complete_empty", False),
        ("complete_with_partial", True),
    ],
)
def test_neutral_model_file_rule_matches_driver(tmp_path: Path, state: str, expected: bool) -> None:
    from mnemoseed_local.storage.drivers.bge_m3_onnx import BgeM3OnnxEmbedder

    neutral = _neutral()
    assert neutral.MODEL_FILE_NAMES == _EXPECTED_MODEL_FILE_NAMES
    driver = BgeM3OnnxEmbedder.__new__(BgeM3OnnxEmbedder)
    for artifact in neutral.MODEL_FILE_NAMES:
        root = tmp_path / f"{state}-{artifact}" / "models"
        root.mkdir(parents=True)
        for name in neutral.MODEL_FILE_NAMES:
            dest = root / name
            if name == artifact:
                _write_model_state(dest, state)
            else:
                dest.write_bytes(b"model-bytes")
        neutral_rule = neutral._model_files_complete(root)
        driver_rule = all(driver._is_complete(root / name) for name in neutral.MODEL_FILE_NAMES)
        assert neutral_rule is expected, (state, artifact)
        assert driver_rule is expected, (state, artifact)
        assert neutral_rule == driver_rule, (state, artifact)


def test_in_process_surface_marks_only_family_ids(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    with _neutral_app().open_neutral_app(home) as surface:
        view = surface.explain(profile_id=PROFILE, query=GOLDEN_QUERY, family_ids=("golden-target",))
        assert surface.neutral is True
        assert view.windows
        assert view.windows[0].present is True
        assert view.windows[0].member_similarity is not None
        other = surface.explain(profile_id=PROFILE, query=GOLDEN_QUERY, family_ids=("other-family",))
        assert all(window.present is False for window in other.windows)
        body = surface.recall(profile_id=PROFILE, query=GOLDEN_QUERY)
        assert body["memory"]["entries"]


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def test_neutral_test_hygiene_scans() -> None:
    test_files = sorted(Path(__file__).parent.glob("test_*.py"))
    assert test_files
    calls = 0
    for path in test_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _call_name(node) == "TestClient"):
                continue
            calls += 1
            headers = [keyword for keyword in node.keywords if keyword.arg == "headers"]
            assert headers, f"{path.name}:{node.lineno} TestClient missing headers="
            assert "credential_headers" in ast.unparse(headers[0].value), (
                f"{path.name}:{node.lineno} headers= lacks credential_headers"
            )
    assert calls > 0, "no TestClient call site was scanned"
    assert not list(Path(__file__).parent.glob("conftest.py"))
    assert not list(Path(__file__).parent.glob("__init__.py"))
    for name in ("neutral_app.py", "neutral.py"):
        text = (_EVAL_ROOT / "realcorpus_recall" / name).read_text(encoding="utf-8")
        for token in ("synthetic_embedder", "stub_dream", "recall_matrix", "TARGET_BARS"):
            assert token not in text, f"{name} contains {token}"


def test_eval_modules_do_not_bind_config_paths_at_module_scope() -> None:
    offenders: list[str] = []
    for path in sorted(_EVAL_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id in ("CONFIG_DIR", "CONFIG_PATH"):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == []


def test_reserved_ports_never_used_by_this_module() -> None:
    source = Path(__file__).read_text(encoding="utf-8")
    for reserved in isolation.RESERVED_PORTS:
        assert f"port={reserved}" not in source
        assert f":{reserved}" not in source


# ---------------------------------------------------------------- W1-W17 killers


@contextmanager
def _fixture_stores(home: Path, *, clock: float = FIXED_CLOCK) -> Iterator[object]:
    from mnemoseed_local.config import load_config
    from mnemoseed_local.storage.factory import build_stores

    with _pinned_home(home, clock=clock):
        config = load_config(home / "config.toml")
        stores = build_stores(config)
        try:
            yield stores, config
        finally:
            import asyncio

            asyncio.run(stores.close())


def _unmask_memory_writers(monkeypatch: pytest.MonkeyPatch) -> None:
    from mnemoseed_local.daemon import memory as memory_module

    real_init = memory_module.MemoryService.__init__

    def unmasked_init(self: object, *args: object, **kwargs: object) -> None:
        kwargs["neutral"] = False
        real_init(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(memory_module.MemoryService, "__init__", unmasked_init)
    monkeypatch.setattr(memory_module.MemoryService, "neutral", property(lambda _self: True))


def _chunk_score_row(home: Path, chunk_id: str) -> tuple[object, ...] | None:
    rows = _sqlite_rows(
        home / "scores.db",
        f"SELECT hit_count, last_hit_at FROM chunk_score WHERE chunk_id = '{chunk_id}'",
    )
    return rows[0] if rows else None


def test_killer_unmasked_reinforce_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _unmask_memory_writers(monkeypatch)
    home = _ready_home(tmp_path)
    before_score = _chunk_score_row(home, "golden-target")
    assert before_score == (0, None)
    proof = _neutral().run_replay_proof(home, ((PROFILE, GOLDEN_QUERY),))
    assert proof.equal is False
    changed_paths = {rel for rel, _left, _right in proof.changed}
    assert "scores.db" in changed_paths
    after_score = _chunk_score_row(home, "golden-target")
    assert after_score is not None
    assert after_score[0] == 1 and after_score[1] is not None


def test_killer_unmasked_served_site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _unmask_memory_writers(monkeypatch)
    home = _ready_home(tmp_path)
    before_rows = _sqlite_rows(home / "meta.db", "SELECT COUNT(*) FROM consumption_events")
    assert before_rows[0][0] == 0
    proof = _neutral().run_replay_proof(home, ((PROFILE, GOLDEN_QUERY),))
    assert proof.equal is False
    changed_paths = {rel for rel, _left, _right in proof.changed}
    assert "meta.db" in changed_paths
    after_rows = _sqlite_rows(home / "meta.db", "SELECT COUNT(*) FROM consumption_events")
    assert after_rows[0][0] > before_rows[0][0]


def test_killer_unmasked_graph_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mnemoseed_local.daemon import memory as memory_module

    def unmasked_set_flags(self: object, nodes: object, flags: object) -> object:
        return self._graph.set_flags(nodes, flags)  # type: ignore[attr-defined]

    def unmasked_read_conflict(self: object, node_a: str, node_b: str) -> object:
        return self._graph.set_read_conflict(node_a, node_b)  # type: ignore[attr-defined]

    monkeypatch.setattr(memory_module._NoWriteGraphStore, "set_flags", unmasked_set_flags)
    monkeypatch.setattr(memory_module._NoWriteGraphStore, "set_read_conflict", unmasked_read_conflict)
    home = _ready_home(tmp_path)
    before_rows = _sqlite_rows(
        home / GRAPH_DB_NAME,
        "SELECT pending_consolidation FROM nodes WHERE node_id = 'golden-node'",
    )
    assert before_rows == [(0,)]
    proof = _neutral().run_replay_proof(home, ((PROFILE, GOLDEN_QUERY),))
    assert proof.equal is False
    changed_paths = {rel for rel, _left, _right in proof.changed}
    assert "graph.db" in changed_paths
    after_rows = _sqlite_rows(
        home / GRAPH_DB_NAME,
        "SELECT pending_consolidation FROM nodes WHERE node_id = 'golden-node'",
    )
    assert after_rows == [(1,)]


def test_killer_unmasked_log_handler_creates_file(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    with _pinned_home(home):
        app = create_app()
        app.state.instance_id = FIXED_INSTANCE_ID
        client = TestClient(app, headers=auth_support.credential_headers(FIXED_CREDENTIAL))
        try:
            with client:
                log = home / "daemon.log"
                assert log.is_file()
                assert log.stat().st_size > 0
        finally:
            client.close()
    neutral_home = _ready_home(tmp_path / "neutral")
    with _neutral_boot(neutral_home):
        assert not (neutral_home / "daemon.log").exists()
    assert not (neutral_home / "daemon.log").exists()


def test_killer_unmasked_endpoint_record(tmp_path: Path) -> None:
    home = _ready_home(tmp_path)
    endpoint = home / "endpoint.json"
    endpoint.write_bytes(b'{"port": 1234, "pid": 4242}\n')
    before = endpoint.read_bytes()
    with _neutral_boot(home):
        assert endpoint.read_bytes() == before
    assert endpoint.read_bytes() == before

    unmasked = _ready_home(tmp_path / "unmasked")
    target = unmasked / "endpoint.json"
    with _pinned_home(unmasked):
        app = create_app()
        app.state.instance_id = FIXED_INSTANCE_ID
        client = TestClient(app, headers=auth_support.credential_headers(FIXED_CREDENTIAL))
        try:
            with client:
                assert target.is_file()
                record = json.loads(target.read_text(encoding="utf-8"))
                assert record["pid"] == FIXED_PID
                assert record["instance_id"] == FIXED_INSTANCE_ID
            assert not target.exists()
        finally:
            client.close()

    neutral_absent = _ready_home(tmp_path / "neutral-absent")
    with _neutral_boot(neutral_absent):
        assert not (neutral_absent / "endpoint.json").exists()
    assert not (neutral_absent / "endpoint.json").exists()


def test_killer_unmasked_decay_sweeper(tmp_path: Path) -> None:
    from mnemoseed_local.decay.sweeper import DecaySweeper

    home = _ready_home(tmp_path / "home", FixtureOptions(decay_enabled=True))
    with _neutral_boot(home) as (app, _client):
        before = writable_state_digest(home)
        DecaySweeper(
            app.state.stores,
            app.state.config,
            clock=lambda: FIXED_CLOCK + 2 * 86_400.0,
        ).run_once()
        after = writable_state_digest(home)
    changed = _changed(before, after)
    assert "meta.db" in changed
    assert "scores.db" in changed


def test_killer_unmasked_maintenance_tick(tmp_path: Path) -> None:
    from mnemoseed_local.daemon.maintenance import MaintenanceLoop

    home = _ready_home(tmp_path / "home")
    with _neutral_boot(home) as (app, _client):
        driver = app.state.stores.maintenance_driver
        assert driver is not None
        before = writable_state_digest(home)
        loop = MaintenanceLoop(driver, clock=lambda: FIXED_CLOCK)
        try:
            tick = loop.run_tick()
        finally:
            loop.stop()
        after = writable_state_digest(home)
    assert tick.reason == "not_due"
    changed = _changed(before, after)
    assert "chunks.lance/dataset.maintenance.json" in changed


def test_killer_unmasked_dream_worker_resume(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home", FixtureOptions(journal_snapshot=True))
    before = writable_state_digest(home)
    with _default_boot(home) as (app, _client):
        import time

        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline and not app.state.dream_worker.resume_drained.is_set():
            time.sleep(0.1)
        assert app.state.dream_worker.resume_drained.is_set()
    after = writable_state_digest(home)
    changed = _changed(before, after)
    assert after.digest != before.digest
    assert any(rel.startswith("chunks.lance/") for rel in changed)


def test_killer_unmasked_dream_scheduler(tmp_path: Path) -> None:
    from mnemoseed_local.dream.trigger import DreamScheduler
    from mnemoseed_local.storage.ports import TurnRange

    home = _ready_home(tmp_path / "home", FixtureOptions(dream_auto_trigger=True, pool_due=True))
    with _neutral_boot(home) as (app, _client):
        app.state.memory._clock = lambda: FIXED_CLOCK
        app.state.stores.meta.pool_credit(PROFILE, 1_000_000.0, TurnRange(0, 2))
        before = writable_state_digest(home)
        scheduler = DreamScheduler(
            app.state.stores,
            app.state.config,
            drain=app.state.score_pool.drain,
            trigger=app.state.dream,
            clock=lambda: FIXED_CLOCK,
        )
        emitted = scheduler.tick()
        after = writable_state_digest(home)
    assert len(emitted) == 1
    assert emitted[0].profile_id == PROFILE
    assert emitted[0].pool_points == 1_000_000.0
    changed = _changed(before, after)
    assert "meta.db" in changed
    assert any(rel.startswith("dreams/") for rel in changed)
    rows = _sqlite_rows(
        home / "meta.db",
        f"SELECT balance, filed_points_total FROM profile_score_pool WHERE profile_id = '{PROFILE}'",
    )
    assert rows and rows[0][0] == 0.0 and rows[0][1] == 1_000_000.0


def test_killer_unmasked_idle_flush(tmp_path: Path) -> None:
    from mnemoseed_local.daemon.idle_flush import IdleFlushSweeper

    home = _ready_home(tmp_path / "home", FixtureOptions(idle_open_session=True))
    with _neutral_boot(home) as (app, client):
        response = client.post(
            "/ingest",
            json={
                "host": "generic",
                "event": "user_prompt",
                "session_id": "idle-session",
                "profile_id": PROFILE,
                "ts": FIXED_CLOCK,
                "content": {"text": "Idle flush note about the LanternLedger."},
                "transcript_ordinal": 0,
            },
        )
        assert response.status_code in (200, 202)
        before = writable_state_digest(home)
        sweeper = IdleFlushSweeper(
            app.state.segmenter,
            app.state.capture,
            app.state.config,
            lane=app.state.drain_lane,
            drain_fn=app.state.drain,
            clock=lambda: FIXED_CLOCK + 10_000.0,
        )
        assert sweeper.run_once() == ["idle-session"]

        import time

        deadline = time.monotonic() + 10.0
        changed: set[str] = set()
        while time.monotonic() < deadline:
            changed = _changed(before, writable_state_digest(home))
            if any(rel.startswith("chunks.lance/") for rel in changed):
                break
            time.sleep(0.05)
        assert any(rel.startswith("chunks.lance/") for rel in changed)


def test_killer_seed_gate_refused_unready(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home", FixtureOptions(seed_state="absent"))
    with pytest.raises(InvalidRun, match="R2.*seed_state"):
        with _neutral_boot(home):
            pass


def test_killer_seed_digest_visible(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "unseeded", FixtureOptions(seed_state="absent"))
    before = writable_state_digest(home)
    with _default_boot(home) as (app, _client):
        import time

        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline and app.state.stores.score_store.seed_state != "complete":
            time.sleep(0.1)
        assert app.state.stores.score_store.seed_state == "complete"
    after = writable_state_digest(home)
    assert "scores.db" in _changed(before, after)
    rows = _sqlite_rows(home / "scores.db", "SELECT value FROM score_meta WHERE key = 'seed_state'")
    assert rows == [("complete",)]


def test_killer_pin_marker_gate_refused(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home", FixtureOptions(pin_marker=False))
    with pytest.raises(InvalidRun, match="R3"):
        with _neutral_boot(home):
            pass


def test_killer_pin_digest_visible(tmp_path: Path) -> None:
    from mnemoseed_local.decay.rebuild import PIN_REBUILD_MARKER_KEY

    home = _ready_home(tmp_path / "unpinned", FixtureOptions(pin_marker=False))
    before = writable_state_digest(home)
    with _default_boot(home):
        pass
    after = writable_state_digest(home)
    assert "meta.db" in _changed(before, after)
    rows = _sqlite_rows(
        home / "meta.db",
        f"SELECT COUNT(*) FROM config WHERE key = '{PIN_REBUILD_MARKER_KEY}'",
    )
    assert rows[0][0] == 1


def test_killer_ingest_gate_refused_pending(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home", FixtureOptions(ingest_pending=True))
    with pytest.raises(InvalidRun, match="R4"):
        with _neutral_boot(home):
            pass


def test_killer_ingest_digest_visible(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "pending", FixtureOptions(ingest_pending=True))
    before = writable_state_digest(home)
    with _default_boot(home) as (app, _client):
        assert app.state.stores.meta.ingest_pending() == ()
    after = writable_state_digest(home)
    assert "meta.db" in _changed(before, after)
    assert _ingest_applied_rows(home) > 0


def _ingest_applied_rows(home: Path) -> int:
    rows = _sqlite_rows(home / "meta.db", "SELECT COUNT(*) FROM ingest_applied")
    return int(rows[0][0])


def test_killer_pairing_gate_refused_unpaired(tmp_path: Path) -> None:
    import sqlite3

    home = _ready_home(tmp_path / "home", FixtureOptions(pair_dataset=False))
    conn = sqlite3.connect(home / "scores.db")
    try:
        conn.execute(
            "INSERT INTO score_meta (key, value) VALUES ('dataset_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("e" * 32,),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(InvalidRun, match="R2.*pairing"):
        with _neutral_boot(home):
            pass


def test_killer_pairing_digest_visible(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "unpaired", FixtureOptions(pair_dataset=False))
    before = writable_state_digest(home)
    with _default_boot(home):
        pass
    after = writable_state_digest(home)
    assert "scores.db" in _changed(before, after)
    rows = _sqlite_rows(
        home / "scores.db",
        "SELECT value FROM score_meta WHERE key = 'dataset_id'",
    )
    assert rows == [("f" * 32,)]
    paired_rows = _sqlite_rows(
        home / "scores.db",
        "SELECT value FROM score_meta WHERE key = 'dataset_id_paired_at'",
    )
    assert paired_rows and paired_rows[0][0] is not None


def test_killer_constructor_write_digest_visible(tmp_path: Path) -> None:
    import lancedb

    source = _make_fixture(tmp_path / "fixture")

    missing_column = fresh_copy(source, tmp_path / "missing-column")
    db = lancedb.connect(str(missing_column / "chunks.lance"))
    db.open_table("chunks").drop_columns(["origin_agent"])
    before = writable_state_digest(missing_column)
    with _fixture_stores(missing_column):
        pass
    after = writable_state_digest(missing_column)
    changed = _changed(before, after)
    assert "chunks.lance/chunks.lance/_versions/latest_version_hint.json" in changed
    table = lancedb.connect(str(missing_column / "chunks.lance")).open_table("chunks")
    assert "origin_agent" in table.schema.names

    zero_sqlite = fresh_copy(source, tmp_path / "zero-sqlite")
    (zero_sqlite / "meta.db").write_bytes(b"")
    (zero_sqlite / "graph.db").write_bytes(b"")
    before = writable_state_digest(zero_sqlite)
    with _fixture_stores(zero_sqlite):
        pass
    after = writable_state_digest(zero_sqlite)
    changed = _changed(before, after)
    assert "meta.db" in changed
    assert "graph.db" in changed

    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "config.toml").write_bytes((source / "config.toml").read_bytes())
    before = writable_state_digest(empty)
    with _fixture_stores(empty):
        pass
    after = writable_state_digest(empty)
    changed = _changed(before, after)
    assert {"scores.db", "meta.db", "graph.db"} <= changed
    assert (empty / "scores.db").is_file()
    score_tables = {
        row[0]
        for row in _sqlite_rows(empty / "scores.db", "SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"chunk_score", "score_meta"} <= score_tables


def test_killer_w5_credential_kept_and_neutral_equal(tmp_path: Path) -> None:
    home = build_fixture_home(tmp_path / "fixture")
    (home / "secrets" / "daemon.credential.key").unlink()
    assert not credential_path(home).exists()
    with _neutral_boot(home):
        pass
    assert credential_path(home).exists()
    digest_a = writable_state_digest(home)
    with _neutral_boot(home):
        pass
    assert writable_state_digest(home).digest == digest_a.digest


def test_killer_w7_config_reconcile_kept_and_neutral_equal(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home")
    before = writable_state_digest(home)
    with _neutral_boot(home):
        pass
    after = writable_state_digest(home)
    assert "meta.db" in _changed(before, after)
    with _neutral_boot(home):
        pass
    assert writable_state_digest(home).digest == after.digest


def test_killer_w17_boot_is_idempotent_on_ready_copy(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home")
    with _neutral_boot(home):
        pass
    first = writable_state_digest(home)
    with _neutral_boot(home):
        pass
    second = writable_state_digest(home)
    assert first.digest == second.digest


def _audit_count(home: Path, action: str) -> int:
    rows = _sqlite_rows(home / "meta.db", f"SELECT COUNT(*) FROM audit_log WHERE action = '{action}'")
    return int(rows[0][0])


def test_killer_pairing_gate_refused_true_unpaired_without_mutation(tmp_path: Path) -> None:
    import sqlite3

    home = _ready_home(tmp_path / "home", FixtureOptions(pair_dataset=False))
    before = writable_state_digest(home)
    with pytest.raises(InvalidRun, match="R2.*pairing"):
        with _neutral_boot(home):
            pass
    after = writable_state_digest(home)
    assert after.digest == before.digest
    conn = sqlite3.connect(home / "scores.db")
    try:
        keys = {
            str(row[0])
            for row in conn.execute(
                "SELECT key FROM score_meta WHERE key IN ('dataset_id', 'dataset_id_paired_at')"
            ).fetchall()
        }
    finally:
        conn.close()
    assert keys == set()


@pytest.mark.parametrize("missing", ["chunk_score", "score_meta"])
def test_preflight_refuses_missing_score_table_before_any_write(tmp_path: Path, missing: str) -> None:
    import sqlite3

    home = _ready_home(tmp_path / missing)
    conn = sqlite3.connect(home / "scores.db")
    try:
        conn.execute(f'DROP TABLE "{missing}"')
        conn.commit()
    finally:
        conn.close()
    before = writable_state_digest(home)
    with pytest.raises(InvalidRun, match=rf"R1 score store.*{missing}") as excinfo:
        with _neutral_boot(home):
            pass
    assert "re-run the readiness check" in str(excinfo.value)
    assert writable_state_digest(home).digest == before.digest


def test_preflight_refuses_malformed_marker_before_any_write(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home")
    marker = home / "chunks.lance" / "dataset.storage.json"
    marker.write_text("{not-json", encoding="utf-8")
    before = writable_state_digest(home)
    with pytest.raises(InvalidRun, match=r"R2 marker.*re-run the readiness check"):
        with _neutral_boot(home):
            pass
    assert writable_state_digest(home).digest == before.digest


def test_preflight_refuses_bad_config_before_any_write(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home")
    path = home / "config.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace('preset = "embedded"', 'preset = "bogus"'),
        encoding="utf-8",
    )
    before = writable_state_digest(home)
    with pytest.raises(InvalidRun, match=r"R1 config.*re-run the readiness check"):
        with _neutral_boot(home):
            pass
    assert writable_state_digest(home).digest == before.digest


def test_preflight_refuses_empty_dataset_id_before_any_write(tmp_path: Path) -> None:
    import sqlite3

    home = _ready_home(tmp_path / "home")
    conn = sqlite3.connect(home / "scores.db")
    try:
        conn.execute("UPDATE score_meta SET value = '' WHERE key = 'dataset_id'")
        conn.commit()
    finally:
        conn.close()
    before = writable_state_digest(home)
    with pytest.raises(InvalidRun, match=r"R2 pairing.*re-run the readiness check"):
        with _neutral_boot(home):
            pass
    assert writable_state_digest(home).digest == before.digest


def test_w5_open_neutral_app_missing_credential_first_boot_and_stable_next(tmp_path: Path) -> None:
    home = _ready_home(tmp_path / "home")
    cred = credential_path(home)
    cred.unlink()
    assert not cred.exists()
    with _neutral_app().open_neutral_app(home) as surface:
        assert cred.is_file()
        value = cred.read_bytes()
        body = surface.recall(profile_id=PROFILE, query=GOLDEN_QUERY)
        assert body["memory"]["entries"]
    assert cred.read_bytes() == value
    with _neutral_app().open_neutral_app(home) as surface:
        assert cred.read_bytes() == value
        body = surface.recall(profile_id=PROFILE, query=GOLDEN_QUERY)
        assert body["memory"]["entries"]
    assert cred.read_bytes() == value


def test_w5_open_neutral_app_explicit_bad_credential_is_rejected(tmp_path: Path) -> None:
    import httpx

    home = _ready_home(tmp_path / "home")
    before = credential_path(home).read_bytes()
    with _neutral_app().open_neutral_app(home, credential="not-the-credential") as surface:
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            surface.recall(profile_id=PROFILE, query=GOLDEN_QUERY)
        assert excinfo.value.response.status_code == 401
    assert credential_path(home).read_bytes() == before


def test_w5_open_neutral_app_restores_pins_on_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _ready_home(tmp_path / "home").resolve()
    previous_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    previous_cwd = os.getcwd()
    previous_dir = config_module.CONFIG_DIR
    previous_path = config_module.CONFIG_PATH
    module = _neutral_app()
    seen: list[tuple[str, str, Path]] = []

    def failing_create() -> object:
        seen.append((os.environ["MNEMOSEED_LOCAL_HOME"], os.getcwd(), config_module.CONFIG_DIR))
        raise RuntimeError("setup failed")

    monkeypatch.setattr(module, "create", failing_create)
    with pytest.raises(RuntimeError, match="setup failed"):
        with module.open_neutral_app(home):
            pass
    assert len(seen) == 1
    assert Path(seen[0][0]).resolve() == home
    assert Path(seen[0][1]).resolve() == home
    assert Path(seen[0][2]).resolve() == home
    assert os.environ.get("MNEMOSEED_LOCAL_HOME") == previous_home
    assert os.getcwd() == previous_cwd
    assert config_module.CONFIG_DIR == previous_dir
    assert config_module.CONFIG_PATH == previous_path


@pytest.mark.parametrize("preset_home", [None, "preset-home"])
def test_w5_open_neutral_app_missing_home_restores_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preset_home: str | None
) -> None:
    start = tmp_path / "start"
    start.mkdir()
    monkeypatch.chdir(start)
    fake_dir = tmp_path / "fake-config-dir"
    fake_path = fake_dir / "config.toml"
    monkeypatch.setattr(config_module, "CONFIG_DIR", fake_dir)
    monkeypatch.setattr(config_module, "CONFIG_PATH", fake_path)
    if preset_home is None:
        monkeypatch.delenv("MNEMOSEED_LOCAL_HOME", raising=False)
    else:
        monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", preset_home)
    expected_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    expected_cwd = os.getcwd()
    module = _neutral_app()

    def fail_create() -> object:
        raise AssertionError("app booted on missing home")

    def fail_credential(*args: object, **kwargs: object) -> object:
        raise AssertionError("credential read on missing home")

    monkeypatch.setattr(module, "create", fail_create)
    monkeypatch.setattr(module, "read_credential_or_none", fail_credential)
    monkeypatch.setattr(module, "read_credential_at", fail_credential)
    missing = tmp_path / "missing-home"
    assert not missing.exists()
    with pytest.raises(OSError):
        with module.open_neutral_app(missing):
            pass
    assert os.environ.get("MNEMOSEED_LOCAL_HOME") == expected_home
    assert os.getcwd() == expected_cwd
    assert config_module.CONFIG_DIR == fake_dir
    assert config_module.CONFIG_PATH == fake_path


def test_w5_open_neutral_app_relative_home_pins_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    home = _ready_home(root / "home").resolve()
    monkeypatch.chdir(root)
    module = _neutral_app()
    seen: list[tuple[str, Path, Path]] = []

    def failing_create() -> object:
        seen.append(
            (
                os.environ["MNEMOSEED_LOCAL_HOME"],
                config_module.CONFIG_DIR,
                config_module.CONFIG_PATH,
            )
        )
        raise RuntimeError("setup failed")

    monkeypatch.setattr(module, "create", failing_create)
    with pytest.raises(RuntimeError, match="setup failed"):
        with module.open_neutral_app(home.relative_to(root)):
            pass
    assert len(seen) == 1
    assert Path(seen[0][0]) == home
    assert seen[0][1] == home
    assert seen[0][2] == home / "config.toml"
    assert Path(os.getcwd()) == root


def test_window_labels_follow_multiples_and_real_s5_view_validation(tmp_path: Path) -> None:
    from mnemoseed_local.eval.realcorpus_recall import funnel

    home = _ready_home(tmp_path / "home")
    with _neutral_boot(home) as (app, client):
        surface = _neutral_app().InProcessSurface(app, client, window_multiples=(1, 4))
        view = surface.explain(profile_id=PROFILE, query=GOLDEN_QUERY, family_ids=("golden-target",))
    assert view.window_multiples == (1, 4)
    assert tuple(window.label for window in view.windows) == ("k", "4k")
    assert tuple(window.depth for window in view.windows) == (view.vector_top_k, 4 * view.vector_top_k)
    assert view.windows[0].present is True
    matching = funnel.FunnelConfig(
        profile_id=PROFILE,
        top_k=view.top_k,
        budget_tokens=view.budget_tokens,
        vector_top_k=view.vector_top_k,
        min_similarity=view.min_similarity,
        window_multiples=(1, 4),
    )
    funnel._validate_view(view, matching)
    default = funnel.FunnelConfig(
        profile_id=PROFILE,
        top_k=view.top_k,
        budget_tokens=view.budget_tokens,
        vector_top_k=view.vector_top_k,
        min_similarity=view.min_similarity,
    )
    with pytest.raises(InvalidRun, match="view config mismatch: window_multiples"):
        funnel._validate_view(view, default)


def test_killer_w18_role_audit_mutant_breaks_neutral_equality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from mnemoseed_local.daemon import app as app_module
    from mnemoseed_local.storage.drivers.sqlite_meta import SqliteMetaDriver

    control_home = _ready_home(tmp_path / "control")
    control = _neutral().run_replay_proof(control_home, ())
    assert control.equal is True
    assert _audit_count(control_home, "llm_role_configured") == 0

    home = _ready_home(tmp_path / "mutant")
    assert _audit_count(home, "llm_role_configured") == 0
    real_router = app_module.RoleRouter
    sink = SqliteMetaDriver(home / "meta.db")
    try:

        def mutant_router(*args: object, **kwargs: object) -> object:
            if kwargs.get("audit") is None:
                kwargs["audit"] = sink
            return real_router(*args, **kwargs)

        monkeypatch.setattr(app_module, "RoleRouter", mutant_router)
        proof = _neutral().run_replay_proof(home, ())
    finally:
        asyncio.run(sink.close())
    assert proof.equal is False
    assert "meta.db" in {rel for rel, _left, _right in proof.changed}
    rows = _sqlite_rows(home / "meta.db", "SELECT detail FROM audit_log WHERE action = 'llm_role_configured'")
    details = [json.loads(row[0]) for row in rows]
    assert len(details) >= 2
    assert all(detail.get("role") == "dream" for detail in details)

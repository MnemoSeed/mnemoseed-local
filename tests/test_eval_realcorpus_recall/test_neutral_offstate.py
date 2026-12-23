"""The default path stays byte-identical to the pre-neutral behaviour."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import golden_capture
from fastapi.testclient import TestClient
from neutral_fixture import (
    FIXED_CLOCK,
    FIXED_CREDENTIAL,
    FIXED_INSTANCE_ID,
    FIXED_PID,
    GOLDEN_QUERY,
    PROFILE,
    build_fixture_home,
    fresh_copy,
)

from mnemoseed_local import config as config_module
from mnemoseed_local.daemon.app import create_app
from mnemoseed_local.daemon.memory import MemoryService
from mnemoseed_local.rest_client import credential_headers

_DEFAULT_REQUEST = {"profile_id": PROFILE, "query": GOLDEN_QUERY}


@contextmanager
def _frozen_home(home: Path) -> Iterator[None]:
    previous_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    previous_cwd = os.getcwd()
    previous_dir = config_module.CONFIG_DIR
    previous_path = config_module.CONFIG_PATH
    os.environ["MNEMOSEED_LOCAL_HOME"] = str(home)
    os.chdir(home)
    config_module.CONFIG_DIR = home
    config_module.CONFIG_PATH = home / "config.toml"
    try:
        with mock.patch("time.time", lambda: FIXED_CLOCK), mock.patch("os.getpid", lambda: FIXED_PID):
            yield
    finally:
        config_module.CONFIG_DIR = previous_dir
        config_module.CONFIG_PATH = previous_path
        os.chdir(previous_cwd)
        if previous_home is None:
            os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
        else:
            os.environ["MNEMOSEED_LOCAL_HOME"] = previous_home


def _boot(home: Path, **kwargs: object) -> tuple[object, TestClient]:
    app = create_app(**kwargs)
    app.state.instance_id = FIXED_INSTANCE_ID
    return app, TestClient(app, headers=credential_headers(FIXED_CREDENTIAL))


def test_off_state_default_equals_absent_arg(tmp_path: Path) -> None:
    source = build_fixture_home(tmp_path / "fixture")
    default_home = fresh_copy(source, tmp_path / "default")
    absent_home = fresh_copy(source, tmp_path / "absent")

    spellings: list[dict[str, object]] = []
    real_create = golden_capture.create_app

    def recording_create(*args: object, **kwargs: object) -> object:
        spellings.append(dict(kwargs))
        return real_create(*args, **kwargs)

    def explicit_absent_create(*args: object, **kwargs: object) -> object:
        spellings.append({"neutral": False})
        return real_create(*args, **kwargs, neutral=False)

    with mock.patch.object(golden_capture, "create_app", recording_create):
        default = golden_capture.capture(default_home)
    with mock.patch.object(golden_capture, "create_app", explicit_absent_create):
        absent = golden_capture.capture(absent_home)

    assert spellings == [{}, {"neutral": False}]
    assert default.payload_bytes == absent.payload_bytes
    assert default.digest.digest == absent.digest.digest
    assert default.digest.coverage_sha256 == absent.digest.coverage_sha256


def test_off_state_default_equals_golden(tmp_path: Path) -> None:
    golden = golden_capture.load_golden()
    source = build_fixture_home(tmp_path / "fixture")
    home = fresh_copy(source, tmp_path / "capture")
    result = golden_capture.capture(home)
    assert result.payload_bytes == golden["payload"].encode("utf-8")
    assert result.digest.digest == golden["writable_state_digest"]
    assert result.digest.coverage_sha256 == golden["coverage_sha256"]


def test_off_state_default_starts_dream_worker_and_neutral_does_not(tmp_path: Path) -> None:
    source = build_fixture_home(tmp_path / "fixture")
    started: dict[str, bool] = {}
    for spelling, kwargs, name in (
        ("default", {}, "default"),
        ("neutral", {"neutral": True}, "neutral"),
    ):
        home = fresh_copy(source, tmp_path / name)
        with _frozen_home(home):
            app, client = _boot(home, **kwargs)
            try:
                with client:
                    app.state.memory._clock = lambda: FIXED_CLOCK
                    started[spelling] = app.state.dream_worker.started
            finally:
                client.close()
    assert started == {"default": True, "neutral": False}


def test_off_state_default_explain_invokes_no_recorder(tmp_path: Path) -> None:
    source = build_fixture_home(tmp_path / "fixture")
    home = fresh_copy(source, tmp_path / "default")
    hits: list[str] = []
    served: list[str] = []
    real_hits = MemoryService._record_hits
    real_served = MemoryService._record_served

    def counting_hits(self: object, *args: object, **kwargs: object) -> None:
        hits.append("record")
        return real_hits(self, *args, **kwargs)  # type: ignore[arg-type]

    def counting_served(self: object, *args: object, **kwargs: object) -> None:
        served.append("record")
        return real_served(self, *args, **kwargs)  # type: ignore[arg-type]

    with _frozen_home(home):
        with (
            mock.patch.object(MemoryService, "_record_hits", counting_hits),
            mock.patch.object(MemoryService, "_record_served", counting_served),
        ):
            app, client = _boot(home)
            try:
                with client:
                    app.state.memory._clock = lambda: FIXED_CLOCK
                    view = app.state.memory.explain(profile_id=PROFILE, query=GOLDEN_QUERY)
                    assert view.profile_id == PROFILE
                    assert (len(hits), len(served)) == (0, 0)
                    response = client.post("/memory/recall", json=_DEFAULT_REQUEST)
                    response.raise_for_status()
                    assert len(hits) > 0
                    assert len(served) > 0
            finally:
                client.close()


def test_off_state_neutral_recall_leaves_reinforce_queue_empty(tmp_path: Path) -> None:
    source = build_fixture_home(tmp_path / "fixture")
    home = fresh_copy(source, tmp_path / "neutral")
    with _frozen_home(home):
        app, client = _boot(home, neutral=True)
        try:
            with client:
                app.state.memory._clock = lambda: FIXED_CLOCK
                assert app.state.memory.neutral is True
                response = client.post("/memory/recall", json=_DEFAULT_REQUEST)
                response.raise_for_status()
                body = response.json()
                assert body["memory"]["entries"]
                assert app.state.memory._reinforce_queue.empty()
                assert app.state.memory._reinforce_thread is None
        finally:
            client.close()


def test_off_state_neutral_boot_leaves_default_threads_absent(tmp_path: Path) -> None:
    source = build_fixture_home(tmp_path / "fixture")
    home = fresh_copy(source, tmp_path / "neutral")
    with _frozen_home(home):
        before_threads = frozenset(threading.enumerate())
        with mock.patch.object(
            threading.Thread, "start", autospec=True, side_effect=threading.Thread.start
        ) as start:
            app, client = _boot(home, neutral=True)
            try:
                with client:
                    app.state.memory._clock = lambda: FIXED_CLOCK
                    assert app.state.memory.neutral is True
                    assert app.state.memory._reinforce_thread is None
                    assert not any(
                        thread.name == "reinforce-worker"
                        for thread in threading.enumerate()
                        if thread not in before_threads
                    )
            finally:
                client.close()
            assert not any(
                thread.name == "reinforce-worker"
                for thread in threading.enumerate()
                if thread not in before_threads
            )
        started_threads = tuple(call.args[0] for call in start.call_args_list if call.args)
        assert "reinforce-worker" not in tuple(thread.name for thread in started_threads)
        assert not any(
            thread.name == "reinforce-worker"
            for thread in threading.enumerate()
            if thread not in before_threads
        )
    assert not (home / "daemon.log").exists()

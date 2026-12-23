"""Spare-port daemon lifecycle for the isolated evaluation home."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlparse

import httpx

from mnemoseed_local.config import ConfigError, load_config
from mnemoseed_local.credential import DaemonCredentialError, read_credential_at
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun

RESERVED_PORTS = (7788, 4096)
LOOPBACK_HOST = "127.0.0.1"
DEFAULT_APP_TARGET = "mnemoseed_local.daemon.app:app"
GRACEFUL_STOP_TIMEOUT_S = 20.0
READINESS_TIMEOUT_S = 120.0
STDERR_TAIL_LIMIT = 2000
_BEARER_TOKEN = re.compile(r"(?i)\b(authorization\s*:\s*bearer\s+)\S+")
_SIGBREAK_BOOTSTRAP = (
    "import runpy, signal; "
    "signal.signal(signal.SIGBREAK, signal.default_int_handler); "
    "runpy.run_module('uvicorn', run_name='__main__', alter_sys=True)"
)
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _is_reparse(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


def _checked_parts(text: str) -> list[str]:
    parts: list[str] = []
    for part in text.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == ".." or ":" in part or part.endswith((" ", ".")):
            raise InvalidRun("unsafe path component")
        if any(ord(ch) < 32 for ch in part):
            raise InvalidRun("unsafe path component")
        if part.split(".")[0].upper() in _DEVICE_NAMES:
            raise InvalidRun("device path component")
        parts.append(part)
    return parts


def _validate_spelling(path: Path) -> str:
    text = os.fspath(path)
    if not text or text.startswith("~") or text.startswith(("\\\\", "//")):
        raise InvalidRun("unsafe path spelling")
    if os.name == "nt":
        if len(text) >= 2 and text[0].isalpha() and text[1] == ":":
            if len(text) < 3 or text[2] not in "\\/":
                raise InvalidRun("drive-relative path")
            text = text[3:]
        elif text.startswith(("\\", "/")):
            raise InvalidRun("ambiguous rooted path")
    elif len(text) >= 2 and text[0].isalpha() and text[1] == ":":
        raise InvalidRun("non-native drive path")
    _checked_parts(text)
    return os.path.abspath(os.fspath(path))


def _norm_path(path: Path) -> str:
    try:
        return os.path.normcase(os.fspath(path.resolve(strict=False)))
    except (OSError, RuntimeError, ValueError) as exc:
        raise InvalidRun(f"cannot resolve path: {exc}") from exc


def _same_or_within(child: Path, parent: Path, *, allow_equal: bool = True) -> bool:
    child_value, parent_value = _norm_path(child), _norm_path(parent)
    if child_value == parent_value:
        return allow_equal
    try:
        return os.path.commonpath((child_value, parent_value)) == parent_value
    except ValueError:
        return False


def _live_roots(extra: Path | None = None) -> tuple[Path, ...]:
    roots = [Path.home() / ".mnemoseed-local"]
    env_home = os.environ.get("MNEMOSEED_LOCAL_HOME", "")
    if env_home.strip():
        roots.append(Path(env_home))
    if extra is not None:
        roots.append(extra)
    return tuple(roots)


def _assert_no_links_above(path: Path) -> None:
    for ancestor in reversed(path.parents):
        try:
            st = os.lstat(ancestor)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise InvalidRun(f"cannot inspect path: {exc}") from exc
        if _is_reparse(st):
            raise InvalidRun("link in path")
        if not stat.S_ISDIR(st.st_mode):
            raise InvalidRun("non-directory ancestor")


def _lstat_optional(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InvalidRun(f"cannot inspect path: {exc}") from exc


def validate_source(source: Path) -> None:
    source_abs = Path(_validate_spelling(source))
    _assert_no_links_above(source_abs)
    st = _lstat_optional(source_abs)
    if st is None or _is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise InvalidRun("source is not a regular directory")

    def _on_error(exc: OSError) -> None:
        raise InvalidRun(f"source walk failed: {exc}") from exc

    for current, dirs, files in os.walk(source_abs, topdown=True, followlinks=False, onerror=_on_error):
        for name in (*dirs, *files):
            try:
                est = os.lstat(os.path.join(current, name))
            except OSError as exc:
                raise InvalidRun(f"source scan failed: {exc}") from exc
            if _is_reparse(est):
                raise InvalidRun("link in source")
            if stat.S_ISDIR(est.st_mode):
                continue
            if not stat.S_ISREG(est.st_mode) or est.st_nlink > 1:
                raise InvalidRun("unsafe entry in source")


def validate_temp_root(temp_root: Path, source: Path) -> None:
    root_abs = Path(_validate_spelling(temp_root))
    source_abs = Path(os.path.abspath(os.fspath(source)))
    if _same_or_within(root_abs, source_abs):
        raise InvalidRun("temp root inside source")
    if any(_same_or_within(root_abs, live) for live in _live_roots()):
        raise InvalidRun("temp root inside live home")
    _assert_no_links_above(root_abs)
    st = _lstat_optional(root_abs)
    if st is not None and (_is_reparse(st) or not stat.S_ISDIR(st.st_mode)):
        raise InvalidRun("temp root is not a regular directory")


def validate_output(out: Path, source: Path, protected: Sequence[Path]) -> None:
    out_abs = Path(_validate_spelling(out))
    source_abs = Path(os.path.abspath(os.fspath(source)))
    if _same_or_within(out_abs, source_abs):
        raise InvalidRun("output aliases source")
    if any(_same_or_within(out_abs, live) for live in _live_roots()):
        raise InvalidRun("output inside live home")
    out_key = _norm_path(out_abs)
    if any(_norm_path(path) == out_key for path in protected):
        raise InvalidRun("output aliases protected file")
    _assert_no_links_above(out_abs)
    st = _lstat_optional(out_abs)
    if st is not None:
        if _is_reparse(st):
            raise InvalidRun("output is a link")
        if not stat.S_ISREG(st.st_mode):
            raise InvalidRun("output is not a regular file")
        if st.st_nlink > 1:
            raise InvalidRun("output is a hardlink")


def _slash_path(path: Path) -> str:
    return os.fspath(path).replace("\\", "/")


def _config_target(target: Path, field: str, home: Path) -> str:
    if field == "uri":
        allowed = _same_or_within(target, home, allow_equal=False)
    elif field == "model_dir":
        allowed = _same_or_within(target, home / "models")
    else:
        allowed = _same_or_within(target, home)
    if not allowed:
        raise InvalidRun(f"{field} outside work home")
    _assert_no_links_above(target)
    st = _lstat_optional(target)
    if st is not None:
        if _is_reparse(st):
            raise InvalidRun("link in config path")
        if stat.S_ISREG(st.st_mode):
            if st.st_nlink > 1:
                raise InvalidRun("hardlink in config path")
        elif not stat.S_ISDIR(st.st_mode):
            raise InvalidRun("special file in config path")
    return _slash_path(target)


def _relative_parts(path: Path, base: Path) -> tuple[str, ...] | None:
    try:
        return path.relative_to(base).parts
    except ValueError:
        if os.name == "nt" and _same_or_within(path, base):
            return path.parts[len(base.parts) :]
        return None


def _resolve_config_value(
    value: Any,
    field: str,
    home: Path,
    lives: tuple[Path, ...],
    *,
    allow_relative: bool = False,
) -> str | None:
    if not isinstance(value, str) or not value:
        raise InvalidRun("invalid config path value")
    marker = value.find("://")
    if (marker >= 0 and not (marker == 1 and value[0].isalpha())) or (value.lower().startswith("file:")):
        raise InvalidRun("remote config path")
    if value.startswith(("//", "\\\\")):
        raise InvalidRun("UNC config path")
    slash = value.replace("\\", "/")
    legacy = "~/.mnemoseed-local"
    if slash == legacy or slash.startswith(legacy + "/"):
        alias_parts = _checked_parts(slash[len(legacy) :])
        return _config_target(home.joinpath(*alias_parts), field, home)
    if value.startswith("~"):
        raise InvalidRun("unsupported home alias")
    drive, rest = os.path.splitdrive(value)
    if drive:
        if not rest.startswith(("/", "\\")):
            raise InvalidRun("drive-relative config path")
        absolute = True
    elif os.name == "nt" and value.startswith(("/", "\\")):
        raise InvalidRun("ambiguous rooted config path")
    else:
        absolute = value.startswith("/") if os.name != "nt" else False
    _checked_parts(rest if drive else value)
    if not absolute:
        if field != "path" and not allow_relative:
            raise InvalidRun("relative config path")
        _config_target(home / value, field, home)
        return None
    path = Path(value)
    for live in lives:
        parts = _relative_parts(path, live)
        if parts is not None:
            return _config_target(home.joinpath(*parts), field, home)
    parts = _relative_parts(path, home)
    if parts is None:
        raise InvalidRun("config path outside work home")
    _config_target(home.joinpath(*parts), field, home)
    return None


def _toml_literal(value: Any) -> str:
    from datetime import date, datetime, time

    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_literal(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise InvalidRun("unsupported config value")
        body = ", ".join(f"{_toml_literal(key)} = {_toml_literal(item)}" for key, item in value.items())
        return "{ " + body + " }" if value else "{}"
    raise InvalidRun("unsupported config value")


def _storage_path_entries(raw: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    def entries(table: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
        for key in ("path", "uri", "model_dir"):
            if key in table:
                yield table, key

    storage = raw.get("storage")
    if storage is None:
        return
    if not isinstance(storage, dict):
        raise InvalidRun("invalid storage config")
    for layer in storage.values():
        if not isinstance(layer, dict):
            raise InvalidRun("invalid storage layer")
        yield from entries(layer)
        instances = layer.get("instances")
        if instances is None:
            continue
        if not isinstance(instances, dict):
            raise InvalidRun("invalid storage instances")
        for entry in instances.values():
            if not isinstance(entry, dict):
                raise InvalidRun("invalid storage instance")
            yield from entries(entry)


def assert_port_is_spare(port: int) -> None:
    if port in RESERVED_PORTS:
        raise InvalidRun(f"reserved port {port}")
    if not 1024 < port < 65536:
        raise InvalidRun(f"port out of range: {port}")


def allocate_spare_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((LOOPBACK_HOST, 0))
        port = int(probe.getsockname()[1])
    assert_port_is_spare(port)
    return port


def daemon_command(
    port: int,
    *,
    host: str = LOOPBACK_HOST,
    app_target: str = DEFAULT_APP_TARGET,
    factory: bool = False,
    neutral_factory: bool = False,
) -> list[str]:
    assert_port_is_spare(port)
    if not isinstance(app_target, str) or ":" not in app_target:
        raise InvalidRun(f"invalid app target: {app_target!r}")
    command = [sys.executable, "-m", "uvicorn", app_target]
    if factory:
        command.append("--factory")
    command.extend(["--host", host, "--port", str(port)])
    if neutral_factory and os.name == "nt":
        return [sys.executable, "-c", _SIGBREAK_BOOTSTRAP, *command[3:]]
    return command


def daemon_env(home: Path, base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["MNEMOSEED_LOCAL_HOME"] = str(home)
    env.pop("STORAGE_MODE", None)
    return env


@dataclass
class DaemonHandle:
    home: Path
    port: int
    base_url: str
    process: subprocess.Popen[bytes]
    process_group: bool = False


def home_credential(home: Path) -> str | None:
    try:
        return read_credential_at(Path(home))
    except DaemonCredentialError, OSError, ValueError:
        return None


def scrub_readiness_stderr(text: str, *, secret: str | None = None) -> str:
    if secret:
        text = text.replace(secret, "[redacted]")
    return _BEARER_TOKEN.sub(r"\1[redacted]", text)


def bounded_stderr_tail(
    stderr_path: Path | None, *, secret: str | None = None, limit: int = STDERR_TAIL_LIMIT
) -> str:
    if stderr_path is None:
        return ""
    try:
        text = stderr_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return scrub_readiness_stderr(text.strip(), secret=secret)[-limit:]


def _wait_ready(
    base_url: str,
    process: subprocess.Popen[bytes],
    timeout: float = READINESS_TIMEOUT_S,
    *,
    stderr_path: Path | None = None,
    secret: str | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            tail = bounded_stderr_tail(stderr_path, secret=secret)
            detail = f": {tail}" if tail else ""
            raise InvalidRun(f"daemon exited before readiness with exit code {code}{detail}")
        try:
            if httpx.get(f"{base_url}/healthz", timeout=1.0).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    tail = bounded_stderr_tail(stderr_path, secret=secret)
    detail = f": {tail}" if tail else ""
    raise InvalidRun(f"daemon readiness timeout{detail}")


def launch_daemon(
    home: Path,
    port: int,
    *,
    app_target: str = DEFAULT_APP_TARGET,
    factory: bool = False,
    new_process_group: bool = False,
    stderr_path: Path | None = None,
    timeout_s: float = READINESS_TIMEOUT_S,
    neutral_factory: bool = False,
) -> DaemonHandle:
    assert_port_is_spare(port)
    base_url = f"http://{LOOPBACK_HOST}:{port}"
    creationflags = 0
    start_new_session = False
    if new_process_group:
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            start_new_session = True
    stderr_stream: int | IO[bytes] = subprocess.DEVNULL
    opened: IO[bytes] | None = None
    if stderr_path is not None:
        target = _validated_stderr_path(home, stderr_path)
        try:
            opened = open(target, "wb")
        except OSError as exc:
            raise InvalidRun(f"cannot open stderr capture: {exc}") from exc
        stderr_stream = opened
    try:
        process = subprocess.Popen(
            daemon_command(
                port,
                app_target=app_target,
                factory=factory,
                neutral_factory=neutral_factory,
            ),
            env=daemon_env(home),
            cwd=os.fspath(home),
            stdout=subprocess.DEVNULL,
            stderr=stderr_stream,
            creationflags=creationflags,
            start_new_session=start_new_session,
        )
    except OSError as exc:
        raise InvalidRun(f"cannot launch daemon: {exc}") from exc
    finally:
        if opened is not None:
            opened.close()
    handle = DaemonHandle(
        home=home,
        port=port,
        base_url=base_url,
        process=process,
        process_group=new_process_group,
    )
    try:
        _wait_ready(
            base_url,
            process,
            timeout=timeout_s,
            stderr_path=stderr_path,
            secret=home_credential(home),
        )
    except InvalidRun:
        stop_daemon(handle)
        raise
    return handle


def _validated_stderr_path(home: Path, stderr_path: Path) -> Path:
    home_abs = Path(os.path.abspath(os.fspath(home)))
    temp_root = home_abs.parent
    candidate = Path(os.path.abspath(os.fspath(stderr_path)))
    if _same_or_within(candidate, home_abs):
        raise InvalidRun("stderr path inside work home")
    if not _same_or_within(candidate, temp_root):
        raise InvalidRun("stderr path outside temp root")
    if _lstat_optional(candidate) is not None and _is_reparse(os.lstat(candidate)):
        raise InvalidRun("stderr path is a link")
    parent = candidate.parent
    parent_info = _lstat_optional(parent)
    if parent_info is None or not stat.S_ISDIR(parent_info.st_mode):
        raise InvalidRun("stderr path parent missing")
    if _is_reparse(parent_info):
        raise InvalidRun("stderr path parent is a link")
    return candidate


def stop_daemon(handle: DaemonHandle, *, graceful: bool = False) -> None:
    if handle.process.poll() is not None:
        return
    if not graceful:
        handle.process.terminate()
        try:
            handle.process.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            handle.process.kill()
            handle.process.wait(timeout=10.0)
        return
    if sys.platform == "win32":
        if not handle.process_group:
            raise InvalidRun("graceful stop requires an owned process group")
        handle.process.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        handle.process.send_signal(signal.SIGINT)
    try:
        code = handle.process.wait(timeout=GRACEFUL_STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise InvalidRun("daemon did not stop cleanly") from exc
    if code != 0:
        raise InvalidRun(f"daemon did not stop cleanly: exit code {code}")


def pin_home_in_config(home: Path, *, live_home: Path | None = None, allow_relative: bool = False) -> None:
    home_abs = Path(_validate_spelling(home))
    roots = _live_roots(live_home)
    lives = tuple(
        sorted(
            (Path(os.path.abspath(os.fspath(root))) for root in roots),
            key=lambda path: len(path.parts),
            reverse=True,
        )
    )
    if any(_same_or_within(home_abs, live) for live in lives):
        raise InvalidRun("work home aliases live home")
    config = home_abs / "config.toml"
    _assert_no_links_above(config)
    try:
        st = os.lstat(config)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise InvalidRun(f"cannot inspect config: {exc}") from exc
    if _is_reparse(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        raise InvalidRun("config is not a safe regular file")
    try:
        text = config.read_text(encoding="utf-8")
        raw: dict[str, Any] = tomllib.loads(text)
        _storage_mode = os.environ.pop("STORAGE_MODE", None)
        _old_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
        os.environ["MNEMOSEED_LOCAL_HOME"] = str(home_abs)
        try:
            _loaded = load_config(config)
            for _layer in ("vector", "graph", "meta", "embed"):
                _loaded.layer_instances(_layer)
        finally:
            if _storage_mode is None:
                os.environ.pop("STORAGE_MODE", None)
            else:
                os.environ["STORAGE_MODE"] = _storage_mode
            if _old_home is None:
                os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
            else:
                os.environ["MNEMOSEED_LOCAL_HOME"] = _old_home
    except (tomllib.TOMLDecodeError, ConfigError, OSError) as exc:
        raise InvalidRun(f"invalid config: {exc}") from exc
    changed = False
    for table, field in _storage_path_entries(raw):
        resolved = _resolve_config_value(table[field], field, home_abs, lives, allow_relative=allow_relative)
        if resolved is not None:
            table[field] = resolved
            changed = True
    if not changed:
        return
    new_text = "\n".join(f"{_toml_literal(key)} = {_toml_literal(value)}" for key, value in raw.items())
    try:
        new_raw: dict[str, Any] = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise InvalidRun(f"invalid pinned config: {exc}") from exc
    for table, field in _storage_path_entries(new_raw):
        if (
            _resolve_config_value(table[field], field, home_abs, lives, allow_relative=allow_relative)
            is not None
        ):
            raise InvalidRun("live home alias remains in config")
    try:
        config.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        raise InvalidRun(f"cannot write config: {exc}") from exc


def resolve_home_from_env(env: dict[str, str]) -> Path:
    value = env.get("MNEMOSEED_LOCAL_HOME", "")
    if not value.strip():
        raise InvalidRun("MNEMOSEED_LOCAL_HOME is not pinned")
    home = Path(value)
    if home == Path.home() / ".mnemoseed-local":
        raise InvalidRun("live home is not an evaluation home")
    return home


@contextmanager
def daemon_context(
    home: Path,
    *,
    app_target: str = DEFAULT_APP_TARGET,
    factory: bool = False,
    new_process_group: bool = False,
    graceful_stop: bool = False,
    stderr_path: Path | None = None,
) -> Iterator[DaemonHandle]:
    port = allocate_spare_port()
    handle = launch_daemon(
        home,
        port,
        app_target=app_target,
        factory=factory,
        new_process_group=new_process_group,
        stderr_path=stderr_path,
    )
    try:
        yield handle
    finally:
        stop_daemon(handle, graceful=graceful_stop)


def port_of_base_url(base_url: str) -> int:
    port = urlparse(base_url).port
    if port is None:
        raise InvalidRun("base url has no port")
    assert_port_is_spare(port)
    return port

"""Capture harness for the pre-neutral off-state golden."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from neutral_fixture import (
    FIXED_CLOCK,
    FIXED_CREDENTIAL,
    FIXED_INSTANCE_ID,
    FIXED_PID,
    GOLDEN_QUERY,
    PROFILE,
    build_fixture_home,
    fixture_sha256,
    fresh_copy,
    template_sha256,
)

from mnemoseed_local import config as config_module
from mnemoseed_local.daemon.app import create_app
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, tested_code_revision
from mnemoseed_local.eval.realcorpus_recall.neutral import (
    DIGEST_SCHEMA,
    EXCLUDED_RELPATHS,
    EXCLUDED_SUFFIXES,
    DigestReport,
    writable_state_digest,
)
from mnemoseed_local.rest_client import credential_headers

GOLDEN_VERSION = "offstate-golden-v1"
GOLDEN_SCHEMA = "mnemoseed.offstate-golden/1"
GOLDEN_PATH = Path(__file__).parent / "golden" / "offstate-golden-v1.json"
_REQUEST = {"profile_id": PROFILE, "query": GOLDEN_QUERY}
_HEAD_RE = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class CaptureResult:
    payload_bytes: bytes
    payload_sha256: str
    digest: DigestReport
    request: dict[str, str]


@contextlib.contextmanager
def _capture_environment(home: Path, clock: float) -> Iterator[None]:
    previous_home = os.environ.get("MNEMOSEED_LOCAL_HOME")
    previous_cwd = os.getcwd()
    os.environ["MNEMOSEED_LOCAL_HOME"] = str(home)
    os.chdir(home)
    config_module.CONFIG_DIR = home
    config_module.CONFIG_PATH = home / "config.toml"
    try:
        with mock.patch("time.time", lambda: clock), mock.patch("os.getpid", lambda: FIXED_PID):
            yield
    finally:
        os.chdir(previous_cwd)
        if previous_home is None:
            os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
        else:
            os.environ["MNEMOSEED_LOCAL_HOME"] = previous_home


def _canonical(body: object) -> bytes:
    return json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def capture(home: Path, *, clock: float = FIXED_CLOCK) -> CaptureResult:
    home = Path(home).resolve()
    with _capture_environment(home, clock):
        app = create_app()
        app.state.instance_id = FIXED_INSTANCE_ID
        with TestClient(app, headers=credential_headers(FIXED_CREDENTIAL)) as client:
            app.state.memory._clock = lambda: clock
            response = client.post("/memory/recall", json=_REQUEST)
            response.raise_for_status()
            body = response.json()
        payload = _canonical(body)
    digest = writable_state_digest(home)
    return CaptureResult(
        payload_bytes=payload,
        payload_sha256=hashlib.sha256(payload).hexdigest(),
        digest=digest,
        request=dict(_REQUEST),
    )


def golden_document() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="mnemoseed-golden-") as raw:
        base = Path(raw)
        source = build_fixture_home(base / "fixture")
        source_sha = fixture_sha256(source)
        copy = fresh_copy(source, base / "capture")
        result = capture(copy)
    return {
        "schema": GOLDEN_SCHEMA,
        "version": GOLDEN_VERSION,
        "header": DIGEST_SCHEMA,
        "head": tested_code_revision(),
        "fixture_sha256": source_sha,
        "template_sha256": template_sha256(),
        "request": result.request,
        "payload_sha256": result.payload_sha256,
        "payload": result.payload_bytes.decode("utf-8"),
        "writable_state_digest": result.digest.digest,
        "coverage_sha256": result.digest.coverage_sha256,
        "exclusions": {
            "suffixes": list(EXCLUDED_SUFFIXES),
            "relpaths": list(EXCLUDED_RELPATHS),
        },
    }


def load_golden() -> dict[str, object]:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


def _repository_root() -> Path:
    for candidate in (Path(__file__).resolve(), *Path(__file__).resolve().parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    raise InvalidRun("repository root not found")


def _worktree_is_clean(root: Path) -> bool:
    result = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == ""


def _subprocess_capture(home: Path, out: Path, hash_seed: str) -> dict[str, object]:
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = hash_seed
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "capture", str(home), str(out)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(out.read_text(encoding="utf-8"))


def _invariance_checks(base: Path | None = None) -> None:
    with contextlib.ExitStack() as stack:
        if base is None:
            base = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mnemoseed-invariance-")))
        a = build_fixture_home(base / "a", wall=FIXED_CLOCK)
        b = build_fixture_home(base / "b", wall=FIXED_CLOCK + 1234.5)
        if writable_state_digest(a).digest != writable_state_digest(b).digest:
            raise InvalidRun("golden capture invariance: fixture wall invariance failed")
        if fixture_sha256(a) != fixture_sha256(b):
            raise InvalidRun("golden capture invariance: fixture sha invariance failed")
        hut1 = fresh_copy(a, base / "h1")
        hut2 = fresh_copy(a, base / "h2")
        out1 = _subprocess_capture(hut1, base / "out1.json", "0")
        out2 = _subprocess_capture(hut2, base / "out2.json", "12345")
        if (
            out1["payload"] != out2["payload"]
            or out1["digest"] != out2["digest"]
            or out1["coverage_sha256"] != out2["coverage_sha256"]
        ):
            raise InvalidRun("golden capture invariance: subprocess reproducibility failed")
        late = fresh_copy(a, base / "late")
        if (
            capture(late, clock=FIXED_CLOCK + 315_360_000.0).payload_bytes
            != capture(fresh_copy(a, base / "early"), clock=FIXED_CLOCK).payload_bytes
        ):
            raise InvalidRun("golden capture invariance: payload clock invariance failed")


def write_golden(*, replace: bool = False) -> None:
    if GOLDEN_PATH.exists() and not replace:
        raise FileExistsError(str(GOLDEN_PATH))
    if not _worktree_is_clean(_repository_root()):
        raise InvalidRun("golden capture requires a clean worktree")
    head = tested_code_revision()
    if not _HEAD_RE.fullmatch(head):
        raise InvalidRun(f"golden capture requires a 40-hex revision, got {head!r}")
    _invariance_checks()
    document = golden_document()
    document["head"] = head
    GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN_PATH.write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )


def cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="golden_capture")
    subparsers = parser.add_subparsers(dest="command", required=True)
    capture_parser = subparsers.add_parser("capture")
    capture_parser.add_argument("home", type=Path)
    capture_parser.add_argument("out", type=Path)
    write_parser = subparsers.add_parser("write-golden")
    write_parser.add_argument("--replace", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "capture":
        result = capture(args.home)
        payload = {
            "payload": result.payload_bytes.decode("utf-8"),
            "payload_sha256": result.payload_sha256,
            "digest": result.digest.digest,
            "coverage_sha256": result.digest.coverage_sha256,
            "request": result.request,
        }
        args.out.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
        )
        return 0
    write_golden(replace=args.replace)
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())

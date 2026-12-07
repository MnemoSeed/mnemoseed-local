"""Replace a file's bytes without ever exposing a half-written one.

The write lands in a unique temporary file beside the target, is flushed to the
device and then renamed over it: a reader sees either the old bytes or the new
ones, and two writers of the same record cannot collide on a predictable
temporary path.

The rename itself is not always available on the first try. Windows refuses it
while another process has the target open, and tools that poll a record (a
health surface, an editor) do open it — briefly. The hold is momentary, so a few
short attempts keep a finished operation from reporting itself as a failure.
"""

from __future__ import annotations

import os
import tempfile
import time
from contextlib import suppress
from pathlib import Path

__all__ = ["write_text_atomically"]

#: Attempts at the rename, and the pause between them: about 200 ms of grace
#: before a reader's hold is reported as a failure.
_REPLACE_ATTEMPTS = 8
_REPLACE_DELAY_S = 0.025


def _replace_once(temporary: str, path: Path) -> None:
    """One rename of the temporary file onto the target."""
    os.replace(temporary, path)


def _replace(temporary: str, path: Path) -> None:
    """Rename into place, retrying a hold another process has on the target."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            _replace_once(temporary, path)
            return
        except PermissionError:
            if attempt + 1 == _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_DELAY_S)


def write_text_atomically(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Write `text` to `path` in one rename; the target is never half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding=encoding, newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        _replace(temporary, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary)
        raise

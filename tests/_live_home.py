"""The session's ownership of the documented home override.

``MNEMOSEED_LOCAL_HOME`` is how a run is pointed at a spare home, and a process
reads it once, when ``mnemoseed_local.config`` is imported. A session that
inherited the variable therefore started on a home the per-test redirect
deliberately leaves alone, so a test expecting its own home saw the caller's
spare one instead and failed about a change it did not make. The session takes
the variable out before collection, reports the value it took, and hands it back
at the end, so a caller's override cannot leak into a test's home.
"""

from __future__ import annotations

import os
import sys


def clear_live_home() -> str | None:
    """Remove the home override and re-resolve a config module already imported.

    Returns the value the session took out. The module's bindings are
    re-resolved rather than reloaded: every reader holds a reference to the
    module, never to the value, so the new resolution reaches all of them.
    """
    previous = os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
    module = sys.modules.get("mnemoseed_local.config")
    if module is not None:
        from mnemoseed_local.config import live_home_dir

        module.CONFIG_DIR = live_home_dir()
        module.CONFIG_PATH = module.CONFIG_DIR / "config.toml"
    return previous


def restore_live_home(value: str | None) -> None:
    """Hand the variable back exactly as it was found."""
    if value is None:
        os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
    else:
        os.environ["MNEMOSEED_LOCAL_HOME"] = value


def summary_line(taken: str | None) -> str | None:
    """The one line a session owes a caller whose override it removed.

    None when no override was taken or the taken value was blank: a blank
    value never resolved a home, so there is nothing to report.
    """
    if taken is None or not taken.strip():
        return None
    return f"MNEMOSEED_LOCAL_HOME={taken} removed for this session; the per-test pins own the home"

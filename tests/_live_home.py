"""The session's ownership of the documented home override.

``MNEMOSEED_LOCAL_HOME`` is how a run is pointed at a spare home, and a process
reads it once, when ``mnemoseed_local.config`` is imported. A session that
inherited the variable therefore started on a home the per-test redirect
deliberately leaves alone, so a test expecting its own home saw the caller's
spare one instead and failed about a change it did not make. The session takes
the variable out before collection, reports the value it took, and hands it back
once at the end, so a caller's override cannot leak into a test's home.

Each of those two steps moves the variable and a loaded config module's
``CONFIG_DIR``/``CONFIG_PATH`` together. A step with no record moves neither: a
value set after collection is not this session's to remove and is not adopted
into the binding either, so the two can disagree at exit by design and the
following step is the caller's, not the session's.
"""

from __future__ import annotations

import os
import sys

_taken: str | None = None


def _rebind_config_module() -> None:
    """Re-resolve a loaded config module's home bindings from the environment.

    The module is re-resolved rather than reloaded: every reader holds a
    reference to the module, never to the value, so the new resolution reaches
    all of them.
    """
    module = sys.modules.get("mnemoseed_local.config")
    if module is None:
        return
    from mnemoseed_local.config import live_home_dir

    module.CONFIG_DIR = live_home_dir()
    module.CONFIG_PATH = module.CONFIG_DIR / "config.toml"


def clear_live_home() -> str | None:
    """Remove the home override and re-resolve a config module already imported.

    Returns the value taken out and leaves the session record alone: the session
    records what it took through :func:`remember_live_home`, so a direct caller
    never leaves a trace in another caller's summary.
    """
    previous = os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
    _rebind_config_module()
    return previous


def remember_live_home(value: str | None) -> None:
    """Record what the session took out: the summary names it, the hand-back restores it."""
    global _taken
    _taken = value


def taken_live_home() -> str | None:
    """The override this session took out, None when it took none."""
    return _taken


def restore_live_home() -> None:
    """Hand the recorded override back exactly as it was found, and forget it.

    The variable and a loaded config module's ``CONFIG_DIR``/``CONFIG_PATH`` are
    handed back together. A step with no record moves neither: a value set after
    this session took its own is not this session's to remove, nor is it adopted
    into the binding, so two calls hand back one value instead of toggling it.
    """
    global _taken
    if _taken is None:
        return
    os.environ["MNEMOSEED_LOCAL_HOME"] = _taken
    _taken = None
    _rebind_config_module()


def summary_line(taken: str | None) -> str | None:
    """The one line a session owes a caller whose override it removed.

    None when no override was taken or the taken value was blank: a blank
    value never resolved a home, so there is nothing to report.
    """
    if taken is None or not taken.strip():
        return None
    return f"MNEMOSEED_LOCAL_HOME={taken} removed for this session; the per-test pins own the home"

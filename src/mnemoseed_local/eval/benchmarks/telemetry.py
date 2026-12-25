"""Run-level telemetry for benchmark result envelopes."""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime

_MB = float(1024 * 1024)
logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def current_rss_mb() -> float | None:
    if sys.platform == "win32":
        value = _rss_windows()
    elif sys.platform.startswith("linux"):
        value = _rss_linux()
    else:
        value = None
    if value is None:
        logger.warning("process RSS probe unavailable on platform %s", sys.platform)
    return value


def _rss_windows() -> float | None:
    import ctypes

    class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]
        WorkingSetSize: int

    try:
        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX),
            ctypes.c_ulong,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        ok = psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
        if not ok:
            return None
        return float(counters.WorkingSetSize) / _MB
    except AttributeError, OSError, ValueError:
        return None


def _rss_linux() -> float | None:
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            parts = handle.read().split()
        resident_pages = int(parts[1])
    except OSError, IndexError, ValueError:
        return None
    return resident_pages * 4096.0 / _MB

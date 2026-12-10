"""Keep scheduled runs from piling up on a struggling PC.

Two guards, both set in fleet.yaml `limits` (standard library only):
  min_free_memory_mb: 1024     # hold a scheduled run while free RAM is below this (0 = off)
  low_memory_wait_minutes: 30  # how long to keep re-checking before the run is skipped (0 = skip at once)
  always_run_agents: [kihyo]   # these still run after the wait, even if memory stayed low (never skipped)
  agent_timeout_minutes: 20    # stop a scheduled agent run that takes longer than this (0 = off)

Why the wait (2026-12-10): free RAM on this PC swings between ~700 and ~1900 MB minute to minute, so
skipping on the first low reading dropped 26 runs in one day (including the noon ticketing run).

Why (2026-12-08): with the PC already short of memory, four agents started one after another,
none finished for 30+ minutes, and each one added a Python + Claude CLI process on top.
"""
from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
import time
from pathlib import Path

from .config import ConfigError, load_fleet

log = logging.getLogger(__name__)

DEFAULT_MIN_FREE_MB = 1024
DEFAULT_TIMEOUT_MINUTES = 20
DEFAULT_WAIT_MINUTES = 30
CHECK_EVERY_SECONDS = 120
_sleep = time.sleep  # replaced in tests


def _limit(key: str, default: int) -> int:
    try:
        value = (load_fleet().limits or {}).get(key, default)
        return max(0, int(value))
    except (ConfigError, TypeError, ValueError):
        return default


def min_free_mb() -> int:
    return _limit("min_free_memory_mb", DEFAULT_MIN_FREE_MB)


def timeout_seconds() -> int:
    return _limit("agent_timeout_minutes", DEFAULT_TIMEOUT_MINUTES) * 60


def free_memory_mb() -> int | None:
    """Available physical memory in MB, or None when it cannot be read on this OS."""
    try:
        if sys.platform == "win32":
            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            status = MemoryStatusEx()
            status.dwLength = ctypes.sizeof(MemoryStatusEx)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return int(status.ullAvailPhys // (1024 * 1024))
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            for line in meminfo.read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024  # value is in kB
    except (OSError, ValueError, AttributeError):
        log.debug("free memory could not be read", exc_info=True)
    return None


def low_memory() -> int | None:
    """Free MB when it is below the limit (the run should be skipped), else None."""
    limit = min_free_mb()
    if not limit:
        return None
    free = free_memory_mb()
    return free if free is not None and free < limit else None


def wait_for_memory(name: str) -> int | None:
    """Re-check free RAM every 2 min for up to low_memory_wait_minutes.

    Returns None once there is enough memory (go ahead), or the last free MB when it stayed low (skip).
    """
    free = low_memory()
    waited, limit = 0, _limit("low_memory_wait_minutes", DEFAULT_WAIT_MINUTES) * 60
    while free is not None and waited < limit:
        if waited == 0:
            log.info("%s: free memory %d MB < %d MB, waiting up to %d min", name, free, min_free_mb(), limit // 60)
        _sleep(CHECK_EVERY_SECONDS)
        waited += CHECK_EVERY_SECONDS
        free = low_memory()
    if free is None and waited:
        log.info("%s: memory recovered after %d min, starting", name, waited // 60)
    return free


def always_runs(name: str) -> bool:
    """True for agents listed in limits.always_run_agents (e.g. the ticketing run must not be dropped)."""
    try:
        names = (load_fleet().limits or {}).get("always_run_agents") or []
    except ConfigError:
        return False
    return name in names if isinstance(names, list) else False


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop a child and everything it started (the Claude CLI) - only this child's tree."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                           timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            proc.kill()
        proc.wait(timeout=30)
    except (OSError, subprocess.SubprocessError):
        log.exception("could not stop pid %s", proc.pid)

"""Keep scheduled runs from piling up on a struggling PC.

Two guards, both set in fleet.yaml `limits` (standard library only):
  min_free_memory_mb: 2048     # skip a scheduled run while free RAM is below this (0 = off)
  agent_timeout_minutes: 20    # stop a scheduled agent run that takes longer than this (0 = off)

Why (2026-12-08): with the PC already short of memory, four agents started one after another,
none finished for 30+ minutes, and each one added a Python + Claude CLI process on top.
"""
from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
from pathlib import Path

from .config import ConfigError, load_fleet

log = logging.getLogger(__name__)

DEFAULT_MIN_FREE_MB = 2048
DEFAULT_TIMEOUT_MINUTES = 20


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

import os
import sys


def _drop_stray_console() -> None:
    """Windows: started as pythonw (the scheduled task), but the venv launcher ran the console python.exe,
    so Windows opened a big console window showing the log. Detach from it (the window closes) before
    anything else runs; the log still goes to logs/nakama.log. A terminal you typed into is left alone."""
    if sys.platform != "win32" or not os.path.basename(sys.executable).lower().startswith("pythonw"):
        return
    import ctypes

    k32 = ctypes.windll.kernel32
    if not k32.GetConsoleWindow():
        return
    if k32.GetConsoleProcessList((ctypes.c_uint * 4)(), 4) > 1:  # a console shared with a shell: keep it
        return
    k32.FreeConsole()
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # writes to the closed console would fail


_drop_stray_console()

from .cli import main  # noqa: E402 - after the console is gone

sys.exit(main())

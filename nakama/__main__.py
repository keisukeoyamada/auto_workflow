import os
import subprocess
import sys


def _hide_child_consoles() -> None:
    """Without a console of our own, every console program we start (the Claude CLI behind the
    Agent SDK, git, ...) gets a new visible window. CREATE_NO_WINDOW gives it a hidden one instead.
    The SDK calls anyio.open_process without creationflags, so set the default on Popen itself.
    After FreeConsole our own std handles are dead: a child that would inherit one (e.g. stdin left unset next to
    capture_output=True) fails with WinError 50 while duplicating it, so unset streams go to DEVNULL instead."""
    original = subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        if not kwargs.get("creationflags"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        for stream in ("stdin", "stdout", "stderr") if len(args) <= 1 else ():  # streams given positionally: left as is
            if kwargs.get(stream) is None:
                kwargs[stream] = subprocess.DEVNULL
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = init


def _drop_stray_console() -> None:
    """Windows: started as pythonw (the scheduled task), but the venv launcher ran the console python.exe,
    so Windows opened a big console window showing the log. Detach from it (the window closes) before
    anything else runs; the log still goes to logs/nakama.log. A terminal you typed into is left alone."""
    if sys.platform != "win32" or not os.path.basename(sys.executable).lower().startswith("pythonw"):
        return
    import ctypes

    k32 = ctypes.windll.kernel32
    if k32.GetConsoleWindow():
        if k32.GetConsoleProcessList((ctypes.c_uint * 4)(), 4) > 1:  # a console shared with a shell: keep it
            return
        k32.FreeConsole()
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # writes to the closed console would fail
    _hide_child_consoles()


_drop_stray_console()

from .cli import main  # noqa: E402 - after the console is gone

sys.exit(main())

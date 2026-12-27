"""A solver for the tests of Windows: it does what its first argument says, on each system.

    save: when it is asked to stop, write saved.txt, then end with 0
    deaf: ignore the request to stop
    leave: start a process that ignores it too, then end
    under: start "save", then end when it is asked to stop, before the save, as cmd.exe can
    say: print a line, wait for the file "end", then print another
    cores: print the cores that Windows lets it use, a bit each
    print: print the variables named by the other arguments

It writes "ready" beside its log once it can be asked to stop.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    STOP = signal.SIGBREAK
else:
    STOP = signal.SIGTERM


def _wait() -> None:
    Path("ready").touch()
    until = time.monotonic() + 60
    while time.monotonic() < until and not Path("end").exists():
        time.sleep(0.02)


def _save(*_: object) -> None:
    time.sleep(0.3)
    Path("saved.txt").write_text("saved")
    sys.exit(0)


def _end(*_: object) -> None:
    os._exit(1)


def _start(kind: str) -> None:
    subprocess.Popen(  # noqa: S603 (this file)
        [sys.executable, __file__, kind], stdin=subprocess.DEVNULL
    )
    while not Path("ready").exists():
        time.sleep(0.02)


def main(kind: str, *arguments: str) -> None:
    """Do what ``kind`` says."""
    if kind == "save":
        signal.signal(STOP, _save)
        _wait()
    elif kind == "deaf":
        signal.signal(STOP, signal.SIG_IGN)
        _wait()
    elif kind == "leave":
        _start("deaf")
    elif kind == "under":
        signal.signal(STOP, _end)
        _start("save")
        Path("both").touch()
        _wait()
    elif kind == "say":
        sys.stdout.buffer.write(b"first\n")
        sys.stdout.buffer.flush()
        _wait()
        sys.stdout.buffer.write(b"last\n")
    elif kind == "cores":
        if sys.platform == "win32":
            mine, computer = ctypes.c_size_t(), ctypes.c_size_t()
            kernel = ctypes.WinDLL("kernel32")
            this = ctypes.c_void_p(-1)
            kernel.GetProcessAffinityMask(this, ctypes.byref(mine), ctypes.byref(computer))
            sys.stdout.write(f"{mine.value}\n")
    elif kind == "print":
        for name in arguments:
            sys.stdout.write(f"{name}={os.environ.get(name)}\n")
    else:
        sys.exit(int(kind))


if __name__ == "__main__":
    main(*sys.argv[1:])

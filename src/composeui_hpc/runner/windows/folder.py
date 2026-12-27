"""The files of a run folder on Windows, read and written here by the app and the watcher.

Windows refuses to replace or to rename a file that another program has open, such as an antivirus
or a reader of the other side: each step is tried again for a moment.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from typing import TYPE_CHECKING, Callable, Optional, TypeVar

from composeui_hpc.runner.locks import try_claim
from composeui_hpc.runner.runfolder import CANNOT_START, CANNOT_START_SIZE
from composeui_hpc.runner.windows.system import ProcessId

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from composeui_hpc.runner.windows.system import System

T = TypeVar("T")

PID = "pid"
"""The watcher's process: the run has started, and is never launched again."""

COMMAND_PID = "command_pid"
"""The process of the command, or of the setup lines: it can outlive a watcher for a moment."""

ATTACHED = "ends_with_the_app"
"""The file that says that Windows ends the run with the app that started it."""

OPEN_ELSEWHERE_S = 2.0
"""How long a file that another program holds open is tried again."""

_STEP_S = 0.02


def patiently(action: Callable[[], T], seconds: float = OPEN_ELSEWHERE_S) -> T:
    """Return what ``action`` returns, tried again while another program holds a file open."""
    until = time.monotonic() + seconds
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= until:
                raise
        time.sleep(_STEP_S)


def read(path: Path) -> Optional[str]:
    """Return the text of ``path``, or ``None`` when it is missing."""
    try:
        return patiently(lambda: path.read_text("utf-8", errors="replace"))
    except (FileNotFoundError, NotADirectoryError):
        return None


def put(path: Path, text: str) -> None:
    """Write ``path`` beside, on the disk, then move it: a reader never sees half of it."""
    beside = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with beside.open("w", encoding="utf-8", newline="\n") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        patiently(lambda: beside.replace(path))
    except OSError:
        with contextlib.suppress(OSError):
            beside.unlink()
        raise


@contextlib.contextmanager
def claimed(path: Path, seconds: float) -> Iterator[None]:
    """Hold the lock of the file ``path``; raise ``TimeoutError`` when it isn't free in time.

    The system frees it when this process ends. The file goes with the lock.
    """
    until = time.monotonic() + seconds
    while True:
        try:
            claim = try_claim(path)
        except PermissionError:  # its holder removes it now
            if time.monotonic() >= until:
                raise
            claim = None
        if claim is not None:
            break
        if time.monotonic() >= until:
            msg = f"Another program holds {path}."
            raise TimeoutError(msg)
        time.sleep(_STEP_S)
    try:
        yield
    finally:
        claim.release()


def lock_of(folder: Path) -> Path:
    """Return the lock of a run folder: beside it, as Windows doesn't rename a folder in use."""
    return folder.with_name(f".lock-{folder.name}")


def goes_on(system: System, folder: Path) -> bool:
    """Return whether a process of the run goes on: its watcher, or its command without it."""
    return any(
        process is not None and system.goes_on(process)
        for process in (ProcessId.read(read(folder / name)) for name in (PID, COMMAND_PID))
    )


def say_why_not_started(folder: Path, why: str) -> None:
    """Keep in the folder why the last launch failed, or nothing for ``""``, for every app.

    It is written in place, over blanks: a full disk takes it. A run that has started has none.
    """
    if (folder / PID).exists():
        return
    text = " ".join(why.split()).encode()[:CANNOT_START_SIZE].ljust(CANNOT_START_SIZE)
    with contextlib.suppress(OSError), (folder / CANNOT_START).open("r+b") as file:
        file.write(text)


def is_link(path: Path) -> bool:
    """Return whether ``path`` leads elsewhere: a symbolic link, or a junction of Windows."""
    status = os.lstat(path)
    # Python before 3.12 doesn't take a junction for a link. 0xA0000003: a junction's tag
    return path.is_symlink() or getattr(status, "st_reparse_tag", 0) == 0xA0000003  # noqa: PLR2004


def files_of(folder: Path) -> Iterator[Path]:
    """Return the regular files under ``folder``, without what a link leads to."""
    for entry in sorted(folder.iterdir()):
        if is_link(entry):
            continue
        if entry.is_dir():
            yield from files_of(entry)
        elif entry.is_file():
            yield entry


def copy_file(source: Path, target: Path, moved: Callable[[int], None]) -> None:
    """Copy a file with its date, in parts; ``moved`` gets the size of each part."""
    with source.open("rb") as reader, target.open("wb") as writer:
        while True:
            part = reader.read(1 << 20)
            if not part:
                break
            writer.write(part)
            moved(len(part))
    status = source.stat()
    os.utime(target, ns=(status.st_atime_ns, status.st_mtime_ns))

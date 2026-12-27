"""Locks on files of this computer, which the system releases when their process ends.

A lock held by a process that crashed is never stale: the system has released it. Two opens of
one file conflict, also in one process: two sessions of an app can't both hold it.
"""

from __future__ import annotations

import contextlib
import errno
import os
import sys
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["FileClaim", "lock", "try_claim", "unlock"]

if sys.platform == "win32":  # pragma: no cover (the Windows run of the tests covers it)
    import msvcrt

    def _try(fd: int, mode: int, held: int) -> bool:
        """Lock ``fd`` in ``mode``; return ``False`` for the error ``held``, another's lock."""
        try:
            msvcrt.locking(fd, mode, 1)
        except OSError as exc:
            if exc.errno != held:
                raise
            return False
        return True

    def lock(fd: int) -> None:
        """Wait for the lock of the open file ``fd``, as long as it takes."""
        # LK_LOCK gives up after about 10 s: keep waiting, as flock does
        while not _try(fd, msvcrt.LK_LOCK, errno.EDEADLOCK):
            pass

    def _try_lock(fd: int) -> bool:
        return _try(fd, msvcrt.LK_NBLCK, errno.EACCES)

    def unlock(fd: int) -> None:
        """Release the lock of the open file ``fd``."""
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

    def _remove_held(_path: Path) -> None:
        """Do nothing: Windows refuses to remove a file open here, it goes once released."""

    def _remove_released(path: Path) -> None:
        # another holder has it open now: it stays for them
        with contextlib.suppress(OSError):
            path.unlink()

else:
    import fcntl

    def lock(fd: int) -> None:
        """Wait for the lock of the open file ``fd``, as long as it takes."""
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def unlock(fd: int) -> None:
        """Release the lock of the open file ``fd``."""
        fcntl.flock(fd, fcntl.LOCK_UN)

    def _remove_held(path: Path) -> None:
        # while held: a file removed once released could be another holder's new one
        with contextlib.suppress(FileNotFoundError):
            path.unlink()

    def _remove_released(_path: Path) -> None:
        """Do nothing: the file went while it was held."""


class FileClaim:
    """The lock of a file, held by this process until ``release``, or until it ends."""

    def __init__(self, path: Path, fd: int) -> None:
        """Hold the lock of ``path``, taken on its open file ``fd``."""
        self.path = path
        self._fd: Optional[int] = fd

    def release(self) -> None:
        """Remove the file and release its lock; a second call does nothing."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _remove_held(self.path)
            unlock(fd)
        finally:
            os.close(fd)
        _remove_released(self.path)


def try_claim(path: Path) -> Optional[FileClaim]:
    """Take the lock of the file ``path``, made if missing; ``None`` while another holds it.

    It never waits. A holder removes the file as it releases it: a lock taken on a file removed
    meanwhile is taken again on the file now at ``path``.
    """
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        claimed = False
        try:
            if not _try_lock(fd):
                return None
            if _is_at(fd, path):
                claimed = True
                return FileClaim(path, fd)
            unlock(fd)
        finally:
            if not claimed:  # pragma: no branch (a claim leaves the loop)
                os.close(fd)


def _is_at(fd: int, path: Path) -> bool:
    """Return whether the open file ``fd`` is still the file at ``path``, not one removed."""
    try:
        return os.path.samestat(os.fstat(fd), path.stat())
    except FileNotFoundError:
        return False

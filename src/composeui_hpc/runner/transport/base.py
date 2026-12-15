"""What a transport is: the protocol, a command's result, and a file to send."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, Optional, Protocol, Union

import attrs

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence


@attrs.frozen
class Completed:
    """A command that ran to its end: its exit code, its output, and how long it took."""

    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes
    duration: float


def relative_name(name: PurePosixPath) -> PurePosixPath:
    """Return ``name`` if it stays inside a folder, or raise ``ValueError``.

    A name in a tar stream or a remote file list must not be absolute or go up with ``..``:
    it would then reach outside the folder it is sent to or read from.
    """
    if name.is_absolute() or ".." in name.parts or not name.parts:
        msg = f"A file name must be relative and stay inside its folder: {name}"
        raise ValueError(msg)
    return name


@attrs.frozen
class HeldContent:
    """A file's content, read before its send: it is sent as it was then."""

    content: bytes = attrs.field(repr=False)
    modified_ns: int
    mode: int


@attrs.frozen
class FileDate:
    """A file's size and date, read before its send: once they changed, it isn't sent."""

    size: int
    modified_ns: int


@attrs.frozen
class LocalFile:
    """A file on this computer, and the relative name it gets on the machine.

    ``kept`` is what was read of it before its send. Without it, the file is sent as it is then.
    """

    path: Path
    name: PurePosixPath = attrs.field(converter=relative_name)
    kept: Optional[Union[HeldContent, FileDate]] = None


class Transport(Protocol):
    """Runs commands on a machine and moves files to and from it. It doesn't schedule.

    Every remote path is a ``PurePosixPath``, whatever this computer's system is. A
    ``progress`` callback gets the number of bytes moved so far.
    """

    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        """Run ``command`` and wait for it, at most ``timeout`` seconds.

        Raise ``CommandTimeoutError`` past the timeout, and ``ConnectionFailedError`` when
        the machine can't be reached. A command that fails returns its exit code.
        """
        ...

    def stream(self, command: Sequence[str]) -> tuple[str, ...]:
        """Return the argv that runs ``command`` on the machine, for a caller to stream."""
        ...

    def send_tar(
        self,
        files: Iterable[LocalFile],
        destination: PurePosixPath,
        progress: Callable[[int], None] | None = None,
    ) -> None:
        """Send ``files`` in one tar stream, unpacked under ``destination``, which exists.

        Send the content of a ``HeldContent`` in place of the file's. Raise
        ``InputChangedError`` for a file that no longer has its ``FileDate``, or that is gone.
        """
        ...

    def receive_tar(
        self,
        files: Sequence[PurePosixPath],
        source: PurePosixPath,
        consume: Callable[[BinaryIO], None],
        progress: Callable[[int], None] | None = None,
        *,
        wrapper: Sequence[str] = (),
    ) -> None:
        """Give ``consume`` a tar stream of ``files``, named relative to ``source``.

        ``wrapper`` is a command that runs ``tar`` on the machine, its arguments after its own,
        such as one that holds a lock while ``tar`` reads the files. It may refuse, and end
        without running ``tar``: its exit code then reaches the ``TransferError``.
        The transport never unpacks the stream: the caller checks each member first.
        Raise ``TransferError`` when the remote ``tar`` fails, even after ``consume``
        returned: what it read is then incomplete. A dropped connection or a failed ``tar``
        that cuts the stream raises its own error, not the error that ``consume`` raised at
        the cut.
        """
        ...

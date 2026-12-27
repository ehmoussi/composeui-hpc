"""A transport that runs each command as a process on this computer: the base of local and SSH."""

from __future__ import annotations

import contextlib
import io
import os
import stat
import subprocess
import tarfile
import threading
import time
from typing import TYPE_CHECKING, BinaryIO, Optional, cast

from typing_extensions import override

from composeui_hpc.runner.transport.base import (
    Completed,
    FileDate,
    HeldContent,
    relative_name,
)
from composeui_hpc.runner.transport.errors import (
    CommandTimeoutError,
    InputChangedError,
    TransferError,
    TransportError,
    decode_output,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path, PurePosixPath

    from typing_extensions import Buffer

    from composeui_hpc.runner.transport.base import LocalFile


_CHUNK = 1 << 16
# seconds that a send stopped on this computer gives the remote tar to end
_STOP_S = 5.0


class _CountingWriter(io.RawIOBase):
    """Writes to ``inner`` and reports the bytes written so far."""

    def __init__(self, inner: BinaryIO, progress: Callable[[int], None] | None) -> None:
        self._inner = inner
        self._progress = progress
        self._count = 0

    @override
    def writable(self) -> bool:
        return True

    @override
    def write(self, b: Buffer, /) -> int:
        data = bytes(b)
        self._inner.write(data)
        self._count += len(data)
        if self._progress is not None:
            self._progress(self._count)
        return len(data)


class _CountingReader(io.RawIOBase):
    """Reads from ``inner`` and reports the bytes read so far, and whether it ended."""

    def __init__(self, inner: BinaryIO, progress: Callable[[int], None] | None) -> None:
        self._inner = inner
        self._progress = progress
        self._count = 0
        self.ended = False

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Buffer, /) -> int:
        view = memoryview(buffer).cast("B")
        data = self._inner.read(len(view))
        view[: len(data)] = data
        if data:
            self._count += len(data)
            if self._progress is not None:
                self._progress(self._count)
        else:  # the ``BufferedReader`` around it never asks for 0 bytes
            self.ended = True
        return len(data)


def _drain(stream: BinaryIO, chunks: list[bytes]) -> threading.Thread:
    """Read ``stream`` to its end in a thread, so that a full pipe never blocks the process."""
    thread = threading.Thread(target=lambda: chunks.append(stream.read()), daemon=True)
    thread.start()
    return thread


def _add_file(tar: tarfile.TarFile, file: LocalFile) -> None:
    """Add ``file`` to the stream: the content held, or the file, unless it changed."""
    kept = file.kept
    if isinstance(kept, HeldContent):
        info = _tar_info(file.name, len(kept.content), kept.modified_ns, kept.mode)
        tar.addfile(info, io.BytesIO(kept.content))
        return
    try:
        status = file.path.stat()
        _check_date(file.path, status, kept)
        if not stat.S_ISREG(status.st_mode):
            msg = f"Only regular files can be sent: {file.path}"
            raise ValueError(msg)
        with file.path.open("rb") as content:
            info = _tar_info(file.name, status.st_size, status.st_mtime_ns, status.st_mode)
            try:
                tar.addfile(info, content)
            except OSError:
                _check_date(file.path, os.fstat(content.fileno()), kept)  # cut while it was read
                raise
            # written to while it was read, or replaced before it was opened
            _check_date(file.path, os.fstat(content.fileno()), kept)
    except FileNotFoundError as error:
        raise InputChangedError(file.path) from error


def _check_date(path: Path, status: os.stat_result, kept: Optional[FileDate]) -> None:
    if kept is not None and kept != FileDate(status.st_size, status.st_mtime_ns):
        raise InputChangedError(path)


def _tar_info(name: PurePosixPath, size: int, modified_ns: int, mode: int) -> tarfile.TarInfo:
    """Return the member of a regular file: its mode and time, no owner's name."""
    info = tarfile.TarInfo(name.as_posix())
    info.size = size
    info.mtime = modified_ns // 10**9
    info.mode = stat.S_IMODE(mode)
    # the owner of this computer's files means nothing on the machine
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


class ProcessTransport:
    """Runs commands and ``tar`` through processes started on this computer.

    A subclass says how a command becomes the argv of a process, and what an ended process
    means for the connection.
    """

    def _argv(self, command: Sequence[str]) -> list[str]:
        """Return the argv of the process that runs ``command`` on the machine."""
        raise NotImplementedError

    def _check_connection(self, argv: Sequence[str], returncode: int, stderr: bytes) -> None:
        """Raise ``ConnectionFailedError`` when the process failed to reach the machine."""

    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        """Run ``command`` and wait for it, at most ``timeout`` seconds."""
        argv = self._argv(command)
        start = time.monotonic()
        try:
            # without a standard input, the process gets an empty one, never the app's
            result = subprocess.run(  # noqa: S603 (an argv list, no shell on this computer)
                argv,
                input=stdin if stdin is not None else b"",
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise CommandTimeoutError(argv, timeout) from None
        self._check_connection(argv, result.returncode, result.stderr)
        return Completed(
            argv=tuple(argv),
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            duration=time.monotonic() - start,
        )

    def stream(self, command: Sequence[str]) -> tuple[str, ...]:
        """Return the argv that runs ``command`` on the machine, for a caller to stream."""
        return tuple(self._argv(command))

    def send_tar(
        self,
        files: Iterable[LocalFile],
        destination: PurePosixPath,
        progress: Callable[[int], None] | None = None,
    ) -> None:
        """Send ``files`` in one tar stream, unpacked under ``destination``, which exists."""
        argv = self._argv(["tar", "-C", destination.as_posix(), "-xf", "-"])
        process = subprocess.Popen(  # noqa: S603 (an argv list, no shell on this computer)
            argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        # stdin=PIPE and stderr=PIPE give both streams
        stdin, stderr_stream = cast("BinaryIO", process.stdin), cast("BinaryIO", process.stderr)
        stderr: list[bytes] = []
        drainer = _drain(stderr_stream, stderr)
        try:
            # one line, not parenthesized context managers: Python 3.9 doesn't promise those
            writer = io.BufferedWriter(_CountingWriter(stdin, progress))
            with writer, tarfile.open(fileobj=writer, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                for file in files:
                    _add_file(tar, file)
        except BrokenPipeError:
            # the remote tar or the connection ended first: its exit code and stderr say why
            pass
        except BaseException:
            # the remote tar reads the end of the stream and stops, then the process ends: its
            # folder can then be removed. A kill would leave that tar writing for a moment
            try:
                _close_quietly(stdin)
                process.wait(_STOP_S)
            except subprocess.TimeoutExpired:
                pass  # killed below
            finally:
                process.kill()  # nothing to do for a process that has ended
                process.wait()
            raise
        finally:
            _close_quietly(stdin)
        returncode = process.wait()
        drainer.join()
        self._finish_transfer(argv, returncode, b"".join(stderr), "The files were not sent")

    def receive_tar(
        self,
        files: Sequence[PurePosixPath],
        source: PurePosixPath,
        consume: Callable[[BinaryIO], None],
        progress: Callable[[int], None] | None = None,
        *,
        wrapper: Sequence[str] = (),
    ) -> None:
        """Give ``consume`` a tar stream of ``files``, named relative to ``source``."""
        names = [relative_name(name).as_posix() for name in files]
        argv = self._argv([*wrapper, "tar", "-C", source.as_posix(), "-cf", "-", "--", *names])
        process = subprocess.Popen(  # noqa: S603 (an argv list, no shell on this computer)
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        # stdout=PIPE and stderr=PIPE give both streams
        stdout, stderr_stream = cast("BinaryIO", process.stdout), cast("BinaryIO", process.stderr)
        stderr: list[bytes] = []
        drainer = _drain(stderr_stream, stderr)
        counter = _CountingReader(stdout, progress)
        try:
            with io.BufferedReader(counter) as reader:
                consume(reader)
                # a consumer that stops before the end would leave tar blocked on a full pipe
                while reader.read(_CHUNK):
                    pass
        except BaseException as error:
            # an interruption, or a consumer that stopped before the end: tar may still write
            if not counter.ended or not isinstance(error, Exception):
                process.kill()
                process.wait()
                raise
            # the stream ended, and the process ends on its own: a dropped connection or a
            # failed tar that cut the stream is the cause of the consumer's error
            returncode = process.wait()
            drainer.join()
            try:
                self._finish_transfer(
                    argv, returncode, b"".join(stderr), "The files were not received"
                )
            except TransportError as transport_error:
                raise transport_error from error
            raise
        returncode = process.wait()
        drainer.join()
        self._finish_transfer(argv, returncode, b"".join(stderr), "The files were not received")

    def _finish_transfer(
        self, argv: Sequence[str], returncode: int, stderr: bytes, message: str
    ) -> None:
        self._check_connection(argv, returncode, stderr)
        if returncode != 0:
            raise TransferError(message, returncode, decode_output(stderr))


def _close_quietly(stream: BinaryIO) -> None:
    """Close a pipe whose other end may be closed: an ``OSError`` of another kind on Windows."""
    with contextlib.suppress(OSError):
        stream.close()

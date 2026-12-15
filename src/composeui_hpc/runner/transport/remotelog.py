"""``remote.log``: what a run's transport did, for a diagnosis, with no secret in it."""

from __future__ import annotations

import logging
import shlex
import threading
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, BinaryIO, Optional

from typing_extensions import override

from composeui_hpc.runner.transport.errors import decode_output

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path, PurePosixPath

    from typing_extensions import Self

    from composeui_hpc.runner.transport.base import Completed, LocalFile, Transport

_LOGGER = logging.getLogger(__name__)

# a log's lines have a bound: the error output of one command is cut past it
_STDERR_LIMIT = 4000


def _clip(text: str) -> str:
    text = text.strip()
    if len(text) > _STDERR_LIMIT:
        return f"{text[:_STDERR_LIMIT]}… ({len(text) - _STDERR_LIMIT} characters more)"
    return text


class _EntriesTransport:
    """Wraps a transport and writes an entry for each command and transfer."""

    def __init__(self, inner: Transport) -> None:
        self.inner = inner

    def _write(self, text: str) -> None:
        """Keep the text of an entry. It never raises: the command it tells of has run."""
        raise NotImplementedError

    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        """Run ``command`` through the inner transport, and log it."""
        line = shlex.join(command)
        if stdin is not None:
            line += f" < {len(stdin)} bytes"
        with self._entry("run", line) as entry:
            completed = self.inner.run(command, timeout=timeout, stdin=stdin)
            entry.append(f"exit {completed.returncode}")
            stderr = _clip(decode_output(completed.stderr))
            if stderr:
                entry.append(f"stderr: {stderr}")
        return completed

    def stream(self, command: Sequence[str]) -> tuple[str, ...]:
        """Return the argv of the inner transport, and log the command."""
        with self._entry("stream", shlex.join(command)):
            return self.inner.stream(command)

    def send_tar(
        self,
        files: Iterable[LocalFile],
        destination: PurePosixPath,
        progress: Callable[[int], None] | None = None,
    ) -> None:
        """Send ``files`` through the inner transport, and log the bytes sent."""
        counter = _Counter(progress)
        with self._entry("send", f"to {destination}") as entry:
            self.inner.send_tar(files, destination, counter)
            entry.append(f"{counter.count} bytes")

    def receive_tar(
        self,
        files: Sequence[PurePosixPath],
        source: PurePosixPath,
        consume: Callable[[BinaryIO], None],
        progress: Callable[[int], None] | None = None,
        *,
        wrapper: Sequence[str] = (),
    ) -> None:
        """Receive ``files`` through the inner transport, and log the bytes received."""
        counter = _Counter(progress)
        with self._entry("receive", f"{len(files)} files from {source}") as entry:
            self.inner.receive_tar(files, source, consume, counter, wrapper=wrapper)
            entry.append(f"{counter.count} bytes")

    def _entry(self, action: str, what: str) -> _Entry:
        return _Entry(self._write, action, what)


class LoggingTransport(_EntriesTransport):
    """Wraps a transport and appends each command and transfer to a log file.

    Each entry has its time, duration and outcome: the exit code and the error output of a
    command, the bytes of a transfer, or the error that stopped it. Standard input and output
    are never written: they can hold a run's data. Neither are values of the environment,
    which no transport command carries. An entry that can't be written, such as in a folder that
    is gone, is left out with a warning: it never fails the command or the transfer.
    """

    def __init__(self, inner: Transport, log_path: Path) -> None:
        """Log what ``inner`` does to ``log_path``, appended to what it already holds."""
        super().__init__(inner)
        self.log_path = log_path
        self._lock = threading.Lock()

    @override
    def _write(self, text: str) -> None:
        # a path on the machine can hold bytes that aren't UTF-8
        text = text.encode(errors="backslashreplace").decode()
        try:
            with self._lock, self.log_path.open("a", encoding="utf-8") as log:
                log.write(text)
        except OSError as error:
            _LOGGER.warning("The log %s couldn't be written: %s", self.log_path, error)


class HeldTransport(_EntriesTransport):
    """Wraps a transport and holds its log's entries, until the file that gets them is known.

    Such as for the commands that check a machine before a run has its ID.
    """

    def __init__(self, inner: Transport) -> None:
        """Hold the entries of what ``inner`` does."""
        super().__init__(inner)
        self._entries: list[str] = []

    @override
    def _write(self, text: str) -> None:
        self._entries.append(text)

    def to_file(self, log_path: Path) -> LoggingTransport:
        """Append the entries held to ``log_path``, and return the transport that goes on there."""
        transport = LoggingTransport(self.inner, log_path)
        if self._entries:
            transport._write("".join(self._entries))  # noqa: SLF001 (the same module)
        return transport


class _Counter:
    """Keeps the last byte count of a transfer, and passes it on."""

    def __init__(self, progress: Callable[[int], None] | None) -> None:
        self.count = 0
        self._progress = progress

    def __call__(self, count: int) -> None:
        self.count = count
        if self._progress is not None:
            self._progress(count)


class _Entry:
    """One entry of the log, written when the action ends, whether it succeeded or not."""

    def __init__(self, write: Callable[[str], None], action: str, what: str) -> None:
        self._write = write
        self._action = action
        self._what = what
        self._outcome: list[str] = []
        self._started_at = datetime.now(timezone.utc)
        self._start = time.monotonic()

    def append(self, outcome: str) -> None:
        self._outcome.append(outcome)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, kind: object, error: object, traceback: object) -> None:
        if isinstance(error, BaseException):
            self._outcome.append(f"error: {_clip(str(error))}")
        duration = time.monotonic() - self._start
        when = self._started_at.isoformat(timespec="seconds")
        lines = [f"{when} {self._action} ({duration:.3f} s): {self._what}"]
        # every line after the first is indented, those of a multi-line error output too
        lines += ["  " + outcome.replace("\n", "\n  ") for outcome in self._outcome]
        self._write("\n".join(lines) + "\n")

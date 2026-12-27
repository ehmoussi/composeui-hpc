"""What the runs of this computer need from Windows: its processes and its jobs.

A job is a group of processes that Windows ends together. The decisions are in the other modules,
which use this protocol: ``win32.py`` keeps it with the calls of Windows.
"""

from __future__ import annotations

import enum
import sys
from typing import TYPE_CHECKING, BinaryIO, Optional, Protocol

import attrs

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from composeui_hpc.runner.windows.command import Program


@attrs.frozen
class ProcessId:
    """A process: its number, and its creation time, as Windows gives a number again."""

    pid: int
    created: int

    def text(self) -> str:
        """Return what ``pid`` and ``command_pid`` hold for this process."""
        return f"{self.pid} {self.created}"

    @classmethod
    def read(cls, text: Optional[str]) -> Optional[ProcessId]:
        """Return the process that a file names, or ``None`` for a missing or damaged file."""
        numbers = [] if text is None else text.split()
        if len(numbers) != 2 or not all(number.isdecimal() for number in numbers):  # noqa: PLR2004
            return None
        return cls(int(numbers[0]), int(numbers[1]))


class Command(Protocol):
    """A process that a job runs."""

    @property
    def process(self) -> ProcessId:
        """The process, known before it runs."""
        ...

    def resume(self) -> None:
        """Let the process run: it was started suspended."""
        ...

    def ended(self, seconds: float) -> Optional[int]:
        """Wait ``seconds`` at most for the end of the process, and return its exit code."""
        ...

    def interrupt(self) -> None:
        """Send Ctrl+Break to the process and to those of its console, so that they can save.

        A batch file ends at once: none of its next lines runs.
        """
        ...


class Job(Protocol):
    """The processes of a run. Windows ends them all once this object's process has ended."""

    def start(
        self,
        program: Program,
        environment: Mapping[str, str],
        folder: Path,
        log: BinaryIO,
        errors: Optional[BinaryIO] = None,
    ) -> Command:
        """Start ``program`` in the job, suspended, its output in ``log``.

        Its error output goes to ``errors``, or to ``log`` too without it. Raise ``OSError``
        when Windows can't start it.
        """
        ...

    def count(self) -> int:
        """Return how many processes go on in the job."""
        ...

    def end(self) -> None:
        """End every process of the job now."""
        ...

    def close(self) -> None:
        """Let the job go, which ends what is left in it."""
        ...


class Way(enum.Enum):
    """How the app starts a watcher, the best first."""

    detached = "detached"
    """Out of the app's own job, such as the one of a terminal that ends its programs."""
    service = "service"
    """By Windows' management service (WMI), when the app's job lets no process out."""
    attached = "attached"
    """In the app's job: the watcher ends with it."""


class Started(Protocol):
    """A watcher that the app started, and that may not have done anything yet."""

    def ended(self) -> bool:
        """Return whether its process has ended."""
        ...


class System(Protocol):
    """The calls of Windows."""

    def myself(self) -> ProcessId:
        """Return this process."""
        ...

    def goes_on(self, process: ProcessId) -> bool:
        """Return whether ``process`` hasn't ended."""
        ...

    def kill(self, process: ProcessId) -> None:
        """End ``process`` at once, if it goes on."""
        ...

    def cores(self) -> tuple[int, ...]:
        """Return the logical processors that this process may use: 64 at most."""
        ...

    def new_job(self, cores: Sequence[int]) -> Job:
        """Return an empty job, whose processes run on ``cores``."""
        ...

    def start_watcher(self, arguments: Sequence[str], way: Way) -> Optional[Started]:
        """Start a watcher with ``arguments``, or return ``None`` when Windows refuses ``way``."""
        ...

    def ends_with_its_starter(self) -> bool:
        """Return whether Windows ends this process with the job of the app that started it."""
        ...

    def elapsed(self) -> float:
        """Return a time in seconds that doesn't count this computer's sleep."""
        ...

    def keep_awake(self) -> None:
        """Keep this computer from going to sleep by itself until this process ends."""
        ...


def this_system() -> System:
    """Return the calls of this computer's Windows; raise ``OSError`` on another system."""
    if sys.platform == "win32":  # pragma: no cover (the Windows run of the tests covers it)
        from composeui_hpc.runner.windows.win32 import Win32  # noqa: PLC0415 (Windows only)

        return Win32()
    msg = "Only Windows runs this."  # type: ignore[unreachable,unused-ignore]
    raise OSError(msg)

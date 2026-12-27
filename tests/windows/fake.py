"""A fake Windows for Linux: a watcher is a thread, and a job a session of processes.

It keeps what ``system.py`` promises, so that the decisions of the watcher and of the provider run
here, line by line: ``test_win32.py`` checks the same promises of the real calls, on Windows. A
test can kill a watcher or make it hang, at any wait of its command.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Optional

import attrs
from typing_extensions import override

from composeui_hpc.runner.serialization import from_json
from composeui_hpc.runner.windows.system import Command, Job, ProcessId, Started, System, Way
from composeui_hpc.runner.windows.watcher import Launch, watch

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from composeui_hpc.runner.windows.command import Program

_BATCH = Path(__file__).with_name("batch.py")
_WATCHERS = itertools.count(10**9)  # no process of Linux has such a number


class KilledError(BaseException):
    """What a watcher that a test killed raises: it does nothing more."""


def _stat(pid: int) -> Optional[list[str]]:
    """Return the fields of a process from its state on, or ``None`` once it has ended."""
    try:
        # in bytes: Linux cuts a name after 15 of them, even in the middle of a letter
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    fields = stat.rpartition(b")")[2].decode("ascii").split()
    return None if fields[0] in {"Z", "X"} else fields


def _created(pid: int) -> int:
    fields = _stat(pid)
    assert fields is not None
    return int(fields[19])


@attrs.define
class FakeWatcher(Started):
    """A watcher: a thread, which looks at each wait whether it was killed or hangs."""

    process: ProcessId
    killed: threading.Event = attrs.field(factory=threading.Event)
    hangs: threading.Event = attrs.field(factory=threading.Event)
    over: threading.Event = attrs.field(factory=threading.Event)
    #: how many times it looked: a test waits for two more, to know that it read the files again
    looks: int = 0
    keeps_awake: bool = False

    @override
    def ended(self) -> bool:
        return self.over.is_set()

    def look(self) -> None:
        """Raise ``KilledError`` once killed; wait for it while the watcher hangs."""
        while self.hangs.is_set() and not self.killed.is_set():
            time.sleep(0.01)
        if self.killed.is_set():
            raise KilledError
        self.looks += 1


class FakeCommand(Command):
    """A process that waits for a line on its input before it becomes the command."""

    def __init__(self, process: subprocess.Popen[bytes], watcher: FakeWatcher) -> None:
        """Know the process before it runs."""
        self._popen = process
        self._watcher = watcher
        self._id = ProcessId(process.pid, _created(process.pid))

    @property
    @override
    def process(self) -> ProcessId:
        return self._id

    @override
    def resume(self) -> None:
        assert self._popen.stdin is not None
        self._popen.stdin.write(b"\n")
        self._popen.stdin.close()

    @override
    def ended(self, seconds: float) -> Optional[int]:
        self._watcher.look()
        try:
            code = self._popen.wait(seconds)
        except subprocess.TimeoutExpired:
            return None
        finally:
            self._watcher.look()  # killed during the wait
        return 137 if code < 0 else code

    @override
    def interrupt(self) -> None:
        self._watcher.look()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._popen.pid, signal.SIGTERM)


class FakeJob(Job):
    """The sessions of the processes that it started."""

    def __init__(self, system: FakeSystem) -> None:
        """Start empty."""
        self._system = system
        self._sessions: list[int] = []

    @override
    def start(
        self,
        program: Program,
        environment: Mapping[str, str],
        folder: Path,
        log: BinaryIO,
        errors: Optional[BinaryIO] = None,
    ) -> Command:
        line = [str(program.path), *program.arguments]
        if program.is_batch:
            line = [sys.executable, str(_BATCH), *line]
        elif program.path.read_bytes()[:4] != b"\x7fELF":
            raise PermissionError(13, "Not a program", str(program.path))
        process = subprocess.Popen(  # noqa: S603 (the tests' own command)
            ["/bin/sh", "-c", 'read -r _; exec "$@" </dev/null', "sh", *line],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT if errors is None else errors,
            env=dict(environment),
            cwd=folder,
            start_new_session=True,
        )
        self._sessions.append(process.pid)
        return FakeCommand(process, self._system.watcher())

    def _processes(self) -> list[int]:
        return [
            int(entry.name)
            for entry in Path("/proc").iterdir()
            if entry.name.isdigit()
            and (fields := _stat(int(entry.name))) is not None
            and int(fields[3]) in self._sessions
        ]

    @override
    def count(self) -> int:
        self._system.watcher().look()
        return len(self._processes())

    @override
    def end(self) -> None:
        for pid in self._processes():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    @override
    def close(self) -> None:
        # Windows ends the job of a watcher that was killed a moment after it
        if self._system.watcher().killed.is_set():
            self._system.jobs_end.wait()
        self.end()


class FakeSystem(System):
    """The calls of Windows that a test needs, on Linux."""

    def __init__(self) -> None:
        """Have two cores, let every watcher out of the app's job, and end jobs at once."""
        self.its_cores: tuple[int, ...] = (0, 1)
        self.watchers: dict[ProcessId, FakeWatcher] = {}
        #: cleared, the job of a watcher that was killed goes on
        self.jobs_end = threading.Event()
        self.jobs_end.set()
        #: how a watcher can leave the app's job
        self.ways: tuple[Way, ...] = (Way.detached,)
        #: the ways that Windows refuses
        self.refused: tuple[Way, ...] = ()
        self.asked: list[Way] = []
        #: what a test adds to the clock
        self.ahead = 0.0
        self._here = threading.local()

    def watcher(self) -> FakeWatcher:
        """Return the watcher that this thread is; the app's own thread is one too."""
        if not hasattr(self._here, "watcher"):
            number = next(_WATCHERS)
            self._here.watcher = FakeWatcher(ProcessId(number, number))
        watcher = self._here.watcher
        assert isinstance(watcher, FakeWatcher)
        return watcher

    @override
    def myself(self) -> ProcessId:
        return self.watcher().process

    @override
    def goes_on(self, process: ProcessId) -> bool:
        watcher = self.watchers.get(process)
        if watcher is not None:
            return not (watcher.ended() or watcher.killed.is_set())
        fields = _stat(process.pid)
        return fields is not None and int(fields[19]) == process.created

    @override
    def kill(self, process: ProcessId) -> None:
        self.watchers[process].killed.set()

    @override
    def cores(self) -> tuple[int, ...]:
        return self.its_cores

    @override
    def new_job(self, cores: Sequence[int]) -> Job:
        return FakeJob(self)

    @override
    def start_watcher(self, arguments: Sequence[str], way: Way) -> Optional[Started]:
        self.asked.append(way)
        if way in self.refused:
            return None
        number = next(_WATCHERS)
        watcher = FakeWatcher(ProcessId(number, number))
        self.watchers[watcher.process] = watcher
        launch = from_json(arguments[-1], Launch)
        threading.Thread(target=self._watch, args=(watcher, launch, way), daemon=True).start()
        return watcher

    def _watch(self, watcher: FakeWatcher, launch: Launch, way: Way) -> None:
        self._here.watcher = watcher
        self._here.way = way
        try:
            with contextlib.suppress(KilledError):
                watch(self, launch)
        finally:
            watcher.over.set()

    @override
    def ends_with_its_starter(self) -> bool:
        return self._here.way not in self.ways

    @override
    def elapsed(self) -> float:
        return time.monotonic() + self.ahead

    @override
    def keep_awake(self) -> None:
        self.watcher().keeps_awake = True

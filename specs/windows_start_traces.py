"""Record starts of runs of the real `WindowsProvider` as traces of `WindowsStart.tla`.

Each trace sends the runs A and B to a computer of one core, with a `HOME` of its own, and starts
them in one order. The calls of Windows are the fake ones of `tests/windows/fake.py`, on Linux: the
watcher and the provider are the real code. After each step, the trace reads the run folders and
the bookings from outside the code, and writes them with the spec's variable names, a line of JSON
per step. `check_specs.py` then asks everystate whether the spec allows each trace.

The step of each watcher is left out of the lines.
"""

from __future__ import annotations

import contextlib
import json
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Optional
from unittest import mock

from bookings_traces import DEADLINE_S, own_home, wait_until

from composeui_hpc.runner.bookings import BookingError
from composeui_hpc.runner.model import RunRef
from composeui_hpc.runner.providers import WaitingForCoresError
from composeui_hpc.runner.windows.bookings import bookings_folder, bookings_lock
from composeui_hpc.runner.windows.folder import COMMAND_PID, PID, put
from composeui_hpc.runner.windows.system import ProcessId
from tests.windows.fake import FakeSystem
from tests.windows.traced import attempt_of_shell, traced_provider

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

#: the spec's names of the watchers: one that ended gives its name back
_NAMES = ("one", "two")


class _Trace:
    """Two runs sent to a computer of one core, and their trace."""

    def __init__(self, home: Path) -> None:
        self.system = FakeSystem()
        self.system.its_cores = (0,)
        self.provider = traced_provider(home, self.system)
        self.folders = {name: home / "workspace" / name for name in "AB"}
        self.attempts = {name: attempt_of_shell(self.provider, name) for name in "AB"}
        for attempt in self.attempts.values():
            self.provider.send(attempt)
        self.names: dict[ProcessId, str] = {}
        self.lines: list[dict[str, Any]] = []
        self.log()

    def ref(self, name: str) -> RunRef:
        """Return where a run is."""
        return RunRef(machine="computer", folder=self.attempts[name].folder)

    def _watcher(self, process: Optional[ProcessId]) -> str:
        """Return the spec's name of a watcher, or "dead" once it has ended."""
        if process is None:
            return "none"
        if not self.system.goes_on(process):
            self.names.pop(process, None)
            return "dead"
        if process not in self.names:
            self.names[process] = next(name for name in _NAMES if name not in self.names.values())
        return self.names[process]

    def _process(self, name: str, file: str) -> Optional[ProcessId]:
        path = self.folders[name] / file
        return ProcessId.read(path.read_text()) if path.exists() else None

    def _bookings(self) -> dict[str, Optional[ProcessId]]:
        file = bookings_folder() / "bookings.json"
        booked = json.loads(file.read_text())["bookings"] if file.exists() else []
        watchers = {booking["folder"]: ProcessId.read(booking["watcher"]) for booking in booked}
        return {name: watchers.get(str(folder)) for name, folder in self.folders.items()}

    def log(self) -> None:
        """Write the runs as their files say them now."""
        for process in [process for process in self.names if not self.system.goes_on(process)]:
            del self.names[process]
        bookings = self._bookings()
        # the pid of a folder removed goes with it: the spec keeps it
        pids = {name: self._process(name, PID) for name in "AB" if self.folders[name].is_dir()}
        commands = {name: self._process(name, COMMAND_PID) for name in "AB"}
        state: dict[str, Any] = {
            "there": {name: self.folders[name].is_dir() for name in "AB"},
            "booking": {name: self._watcher(bookings[name]) for name in "AB"},
            "computes": {
                name: command is not None and self.system.goes_on(command)
                for name, command in commands.items()
            },
        }
        if len(pids) == len(self.folders):
            state["pid"] = {name: self._watcher(process) for name, process in pids.items()}
            for variable, file in (("asked", "cancel_requested"), ("exited", "exit_code")):
                state[variable] = {
                    name: (self.folders[name] / file).exists() for name in self.folders
                }
        self.lines.append({"state": state})

    def launch(self, name: str) -> None:
        """Launch a run, and wait until its command computes."""
        self.provider.launch(self.attempts[name])
        wait_until((self.folders[name] / "command").exists)
        self.log()

    def launch_in_vain(self, name: str) -> None:
        """Launch a run that must wait for the core."""
        with contextlib.suppress(WaitingForCoresError):
            self.provider.launch(self.attempts[name])
            msg = f"{name} started without the core"
            raise RuntimeError(msg)
        self.wait_for_the_watchers()
        self.log()

    def wait_for_the_watchers(self) -> None:
        """Wait until the watchers that follow no run have ended."""
        pids = [self._process(name, PID) for name in "AB"]
        wait_until(
            lambda: all(
                watcher.ended() or process in pids
                for process, watcher in self.system.watchers.items()
            )
        )

    def end(self, name: str) -> None:
        """Let the command of a run end, and wait for the end of its watcher."""
        (self.folders[name] / "end").write_text("0")
        self.wait_for_the_end(name)
        self.log()

    def wait_for_the_end(self, name: str) -> None:
        """Wait until the watcher of a run has written its end, and has ended."""
        wait_until((self.folders[name] / "exit_code").exists)
        process = self._process(name, PID)
        wait_until(lambda: process is None or not self.system.goes_on(process))

    def kill(self, name: str) -> None:
        """Kill the watcher of a run."""
        process = self._process(name, PID)
        assert process is not None  # noqa: S101 (a run that was launched)
        self.system.kill(process)

    @contextlib.contextmanager
    def starting(self, name: str) -> Iterator[None]:
        """Start the watcher of a run, held before its booking until the block ends."""
        attempt, before = self.attempts[name], len(self.system.watchers)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with bookings_lock(DEADLINE_S):
                launch = pool.submit(self.provider.launch, attempt)
                wait_until(lambda: len(self.system.watchers) > before)
                self.log()
                yield
            with contextlib.suppress(BookingError):
                launch.result(DEADLINE_S)


def _one_after_the_other(trace: _Trace) -> None:
    """B waits for the core of A, and starts once A has ended."""
    trace.launch("A")
    trace.launch_in_vain("B")
    trace.end("A")
    trace.launch("B")
    trace.end("B")


def _started_by_two_apps(trace: _Trace) -> None:
    """Start two watchers for A at once: one alone runs the command."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        with trace.starting("A"):
            other = pool.submit(trace.provider.launch, trace.attempts["A"])
            wait_until(lambda: len(trace.system.watchers) == len(_NAMES))
            trace.log()
        with contextlib.suppress(BookingError):
            other.result(DEADLINE_S)
    wait_until((trace.folders["A"] / "command").exists)
    trace.wait_for_the_watchers()
    trace.log()
    trace.end("A")


def _killed_while_it_computes(trace: _Trace) -> None:
    """Kill the watcher of A: B waits for the core until Windows has ended the job of A."""
    trace.launch("A")
    trace.system.jobs_end.clear()
    trace.kill("A")
    trace.log()
    trace.launch_in_vain("B")
    command = ProcessId.read((trace.folders["A"] / COMMAND_PID).read_text())
    trace.system.jobs_end.set()
    wait_until(lambda: command is not None and not trace.system.goes_on(command))
    trace.log()
    trace.launch("B")
    trace.end("B")


def _canceled_as_it_starts(trace: _Trace) -> None:
    """Cancel A before its `pid`: the answer is that it never starts, and it never does."""
    with trace.starting("A"):
        trace.provider.cancel(trace.ref("A"))
        trace.log()
    trace.wait_for_the_end("A")
    trace.log()
    trace.launch("B")
    trace.end("B")


def _removed_as_it_starts(trace: _Trace) -> None:
    """Remove A before its `pid`: its watcher finds no folder, and B gets the core."""
    with trace.starting("A"):
        trace.provider.remove(trace.ref("A"))
        trace.log()
    trace.wait_for_the_watchers()
    trace.log()
    trace.launch("B")
    trace.end("B")


def _refused_pid(trace: _Trace) -> None:
    """Refuse the `pid` of A, as a full disk does: B takes the core, then A is launched again."""

    def full(path: Path, text: str) -> None:
        if path.name == PID:
            raise OSError(28, "No space left on device")
        put(path, text)

    with (
        mock.patch("composeui_hpc.runner.windows.watcher.put", full),
        contextlib.suppress(BookingError),
    ):
        trace.provider.launch(trace.attempts["A"])
    trace.wait_for_the_watchers()
    trace.log()
    trace.launch("B")
    trace.end("B")
    trace.launch("A")
    trace.end("A")


def _removed_once_it_ended(trace: _Trace) -> None:
    """Remove A once it has ended, while B computes."""
    trace.launch("A")
    trace.end("A")
    trace.launch("B")
    trace.provider.remove(trace.ref("A"))
    trace.log()
    trace.end("B")


#: the traces, each in a `HOME` of its own
_TRACES: tuple[Callable[[_Trace], None], ...] = (
    _one_after_the_other,
    _started_by_two_apps,
    _killed_while_it_computes,
    _canceled_as_it_starts,
    _removed_as_it_starts,
    _refused_pid,
    _removed_once_it_ended,
)


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in _TRACES:
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home:
            trace = _Trace(home)
            try:
                steps(trace)
            finally:
                for watcher in trace.system.watchers.values():
                    watcher.killed.set()
                trace.system.jobs_end.set()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files

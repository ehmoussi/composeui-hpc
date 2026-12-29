"""Record ends of runs of the real `WindowsProvider` as traces of `WindowsEnd.tla`.

Each trace starts one run, with a `HOME` of its own, and makes it end in one way: by itself, at its
time limit, by cancels, or by the end of its watcher. The calls of Windows are the fake ones of
`tests/windows/fake.py`, on Linux: the watcher and the provider are the real code. After each step,
the trace reads the run folder from outside the code, then the state that the provider shows, and
writes them with the spec's variable names, a line of JSON per step. `check_specs.py` then asks
everystate whether the spec allows each trace.

The spec's other variables, such as the steps of a cancel, are left out of the lines.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Optional
from unittest import mock

from bookings_traces import DEADLINE_S, own_home, wait_until

from composeui_hpc.runner.runfolder import KILL_AFTER_S
from composeui_hpc.runner.windows.folder import COMMAND_PID, PID
from composeui_hpc.runner.windows.system import ProcessId
from tests.windows.fake import FakeSystem
from tests.windows.traced import COMMAND, LEAVES, attempt_of_shell, traced_provider

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

#: a time limit that the trace reaches itself, by the clock of the fake Windows
_LIMIT_S = 3600


class _Trace:
    """One run, and its trace."""

    def __init__(
        self,
        home: Path,
        system: FakeSystem,
        command: str = COMMAND,
        *,
        limit_s: Optional[int] = None,
        cancel_grace: float = DEADLINE_S,
    ) -> None:
        self.system = system
        self.provider = traced_provider(home, system, cancel_grace=cancel_grace)
        self.lines: list[dict[str, Any]] = []
        self.ref = self.provider.start(
            attempt_of_shell(self.provider, "run", command, limit_s=limit_s)
        )
        self.folder = home / "workspace" / "run"
        wait_until((self.folder / "command").exists)
        self.log()

    def _process(self, name: str) -> ProcessId:
        process = ProcessId.read((self.folder / name).read_text())
        assert process is not None  # noqa: S101 (written with the run's start)
        return process

    def _code(self, name: str) -> str:
        """Return the exit code in a file of the run, as the spec names it."""
        if not (self.folder / name).exists():
            return "none"
        code = int((self.folder / name).read_text())
        return {0: "zero", 124: "limit", 137: "killed"}.get(code, "error")

    def breaks(self) -> int:
        """Return how many Ctrl+Break the command got."""
        file = self.folder / "breaks"
        return len(file.read_text().splitlines()) if file.exists() else 0

    def log(self) -> None:
        """Write the run as its files say it now, then with the state that the provider shows."""
        watcher = self.system.watchers[self._process(PID)]
        computes = self.system.goes_on(self._process(COMMAND_PID))
        if self.breaks() > 1:
            msg = "The command got a second Ctrl+Break"
            raise RuntimeError(msg)
        state: dict[str, Any] = {
            "command": ("saves" if self.breaks() else "computes") if computes else "ended",
            "hung": watcher.hangs.is_set() and not watcher.killed.is_set(),
            "asked": (self.folder / "cancel_requested").exists(),
            "canceled": (self.folder / "canceled").exists(),
            "limited": (self.folder / "time_limit_reached").exists(),
            "written": self._code("command_ended"),
            "exited": self._code("exit_code"),
        }
        if watcher.killed.is_set():
            state["watch"] = "killed"
        shown = self.provider.states([self.ref])[self.ref].execution.value
        before = self.lines[-1]["state"]["shown"] if self.lines else "running"
        self.lines += [{"state": {**state, "shown": before}}, {"state": {**state, "shown": shown}}]

    def wait_for_the_break(self) -> None:
        """Wait until the command got its Ctrl+Break."""
        wait_until(lambda: self.breaks() > 0)
        self.log()

    def wait_for_two_looks(self) -> None:
        """Wait until the watcher has read the files again, and acted on them."""
        watcher = self.system.watchers[self._process(PID)]
        looks = watcher.looks
        wait_until(lambda: watcher.looks > looks + 2)

    def let_end(self, code: int) -> None:
        """Let the command end with `code`."""
        (self.folder / "end.new").write_text(str(code))
        (self.folder / "end.new").rename(self.folder / "end")

    def wait_for_the_end(self) -> None:
        """Wait for the end of the run."""
        wait_until((self.folder / "exit_code").exists)
        self.log()

    def kill_watcher(self) -> None:
        """Kill the watcher: Windows ends its job only once the trace lets it."""
        self.system.jobs_end.clear()
        self.system.kill(self._process(PID))
        self.log()

    def end_job(self) -> None:
        """Let Windows end the job of a watcher that was killed."""
        command = self._process(COMMAND_PID)
        self.system.jobs_end.set()
        wait_until(lambda: not self.system.goes_on(command))


def _succeeds(home: Path, system: FakeSystem) -> _Trace:
    """Let the command succeed: the run is `completed`."""
    trace = _Trace(home, system)
    trace.let_end(0)
    trace.wait_for_the_end()
    return trace


def _fails(home: Path, system: FakeSystem) -> _Trace:
    """Let the command fail: the run is `failed`."""
    trace = _Trace(home, system)
    trace.let_end(3)
    trace.wait_for_the_end()
    return trace


def _leaves_a_process(home: Path, system: FakeSystem) -> _Trace:
    """End what the command left, before `exit_code`: the run is over once nothing computes."""
    trace = _Trace(home, system, LEAVES)
    trace.let_end(0)
    wait_until((trace.folder / "command_ended").exists)
    trace.log()
    system.ahead += _LIMIT_S  # past the time that what is left has
    trace.wait_for_the_end()
    return trace


def _canceled_twice(home: Path, system: FakeSystem) -> _Trace:
    """Cancel again while the command saves: it gets one Ctrl+Break, and is `canceled`."""
    trace = _Trace(home, system)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(trace.provider.cancel, trace.ref)
        trace.wait_for_the_break()
        asked = trace.folder / "cancel_requested"
        before = asked.stat().st_mtime_ns
        second = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: asked.stat().st_mtime_ns != before)
        trace.wait_for_two_looks()
        trace.log()
        trace.let_end(3)
        first.result(DEADLINE_S)
        second.result(DEADLINE_S)
    trace.log()
    return trace


def _succeeds_during_a_cancel(home: Path, system: FakeSystem) -> _Trace:
    """Let the command save and succeed after the cancel: the run is `completed`."""
    trace = _Trace(home, system)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        trace.wait_for_the_break()
        trace.let_end(0)
        cancel.result(DEADLINE_S)
    trace.log()
    return trace


def _ended_by_a_cancel(home: Path, system: FakeSystem) -> _Trace:
    """Cancel a command that ignores it: its job ends after the grace."""
    trace = _Trace(home, system)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        trace.wait_for_the_break()
        system.ahead += DEADLINE_S
        cancel.result(DEADLINE_S)
    trace.log()
    return trace


def _saves_at_the_limit(home: Path, system: FakeSystem) -> _Trace:
    """Let the command succeed after the time limit: the run is `timeout` all the same."""
    trace = _Trace(home, system, limit_s=_LIMIT_S)
    system.ahead += _LIMIT_S
    trace.wait_for_the_break()
    trace.let_end(0)
    trace.wait_for_the_end()
    return trace


def _canceled_after_the_limit(home: Path, system: FakeSystem) -> _Trace:
    """Cancel a command that saves at its limit: no second Ctrl+Break, and it stays `timeout`."""
    trace = _Trace(home, system, limit_s=_LIMIT_S)
    system.ahead += _LIMIT_S
    trace.wait_for_the_break()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        wait_until((trace.folder / "cancel_requested").exists)
        trace.wait_for_two_looks()
        trace.log()
        system.ahead += KILL_AFTER_S
        cancel.result(DEADLINE_S)
    trace.log()
    return trace


def _gives_the_limits_code(home: Path, system: FakeSystem) -> _Trace:
    """Let the command end with the code of the limit by itself: the run is `failed`."""
    trace = _Trace(home, system, limit_s=_LIMIT_S)
    trace.let_end(124)
    trace.wait_for_the_end()
    return trace


def _watcher_killed(home: Path, system: FakeSystem) -> _Trace:
    """Kill the watcher: the run goes on until Windows ends its job, then is `machine_stopped`."""
    trace = _Trace(home, system)
    trace.kill_watcher()
    trace.end_job()
    trace.log()
    return trace


def _canceled_without_its_watcher(home: Path, system: FakeSystem) -> _Trace:
    """Cancel a run whose watcher was killed, before Windows ends its job: it is `canceled`."""
    trace = _Trace(home, system)
    trace.kill_watcher()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        wait_until((trace.folder / "cancel_requested").exists)
        trace.log()
        trace.end_job()
        cancel.result(DEADLINE_S)
    trace.log()
    return trace


def _canceled_while_its_watcher_hangs(home: Path, system: FakeSystem) -> _Trace:
    """Cancel a run whose watcher was suspended: the cancel kills it, and writes the end."""
    trace = _Trace(home, system, cancel_grace=0)
    system.watchers[trace._process(PID)].hangs.set()  # noqa: SLF001 (this module's)
    trace.log()
    with mock.patch.multiple(
        "composeui_hpc.runner.windows.provider", HUNG_AFTER_S=0, KILL_AFTER_S=0
    ):
        trace.provider.cancel(trace.ref)
    trace.log()
    return trace


def _killed_once_the_command_ended(home: Path, system: FakeSystem) -> _Trace:
    """Kill the watcher before `exit_code`: what it wrote of the command's end says the state."""
    trace = _Trace(home, system, LEAVES)
    trace.let_end(0)
    wait_until((trace.folder / "command_ended").exists)
    trace.log()
    system.kill(trace._process(PID))  # noqa: SLF001 (this module's)
    trace.log()
    return trace


#: the traces, each in a `HOME` of its own
_TRACES: tuple[Callable[[Path, FakeSystem], _Trace], ...] = (
    _succeeds,
    _fails,
    _leaves_a_process,
    _canceled_twice,
    _succeeds_during_a_cancel,
    _ended_by_a_cancel,
    _saves_at_the_limit,
    _canceled_after_the_limit,
    _gives_the_limits_code,
    _watcher_killed,
    _canceled_without_its_watcher,
    _canceled_while_its_watcher_hangs,
    _killed_once_the_command_ended,
)


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in _TRACES:
        name = steps.__name__.strip("_")
        system = FakeSystem()
        with own_home(folder / name) as home:
            try:
                trace = steps(home, system)
            finally:
                for watcher in system.watchers.values():
                    watcher.killed.set()
                system.jobs_end.set()
                for watcher in system.watchers.values():
                    wait_until(watcher.ended)  # it can still write in the folder, and end its job
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files

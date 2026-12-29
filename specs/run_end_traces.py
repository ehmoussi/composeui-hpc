"""Record ends of runs of the real `PlainProvider` as traces of `RunEnd.tla`.

Each trace starts one run on this computer, with a `HOME` of its own, and makes it end in one way:
by itself, at its time limit, by cancels, or by a KILL. After each step, it reads the run folder
from outside the code, then the state that the provider shows, and writes them with the spec's
variable names: a line of JSON per step. `check_specs.py` then asks everystate whether the spec
allows each trace.

The spec's other variables, such as the steps of a cancel, are left out of the lines. It needs
Linux, as run.sh does.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, Optional

from bookings_traces import DEADLINE_S, goes_on, own_home, wait_for_run_sh, wait_until

from composeui_hpc.runner.model import (
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
)
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.runfolder import KILL_AFTER_S
from composeui_hpc.runner.transport import LocalTransport

if TYPE_CHECKING:
    from collections.abc import Callable

#: the command: it notes each TERM, and ends once the file `end` gives its exit code, or once the
#: run folder is gone, as when a trace failed. The file `command` holds its pid
COMMAND = """trap 'echo TERM >> ../terms' TERM
echo $$ > ../command.tmp; mv ../command.tmp ../command
while [ -e ../request.json ] && [ ! -e ../end ]; do sleep 0.02; done
exit "$(cat ../end)\""""
#: the same, which leaves a process that ignores TERM: run.sh waits for it once the command ended
LEAVES = f"""(trap '' TERM; while [ -e ../request.json ]; do sleep 0.05; done) &
{COMMAND}"""
#: a setup line: run.sh notes each signal that it handles, with its touch of `cancel_requested`
_NOTES_SIGNALS = 'touch() { echo >> ../handled; command touch "$@"; }'

#: a time limit that the trace reaches itself: with this setup line, watch.py reads the time in the
#: file `clock`
LIMIT_S = 3600
_CLOCK = """import signal, time
def _now():
    try:
        with open("../clock") as clock:
            return float(clock.read())
    except OSError:
        return 0.0
time.monotonic = _now
_wait = signal.sigtimedwait
signal.sigtimedwait = lambda signals, left: _wait(signals, min(left, 0.01))
"""
HOLDS_CLOCK = (
    f"printf %s {shlex.quote(_CLOCK)} | cat - ../watch.py > ../held.py; mv ../held.py ../watch.py"
)

#: the run as the spec starts it, before its command
_BEFORE = {
    "command": "none",
    "limited": False,
    "asked": False,
    "sending": False,
    "termed": False,
    "canceled": False,
    "written": "none",
    "exited": "none",
    "terms": 0,
    "shown": "running",
}


class _Trace:
    """One run on this computer, and its trace."""

    #: those that go on, to stop when a trace fails
    started: ClassVar[list[_Trace]] = []

    def __init__(
        self,
        home: Path,
        command: str = COMMAND,
        *,
        limit_s: Optional[int] = None,
        cancel_grace: float = DEADLINE_S,
    ) -> None:
        machine = Machine(
            name="machine",
            kind=Local(cores=(min(os.sched_getaffinity(0)),)),
            workspace=PurePosixPath(home / "workspace"),
            tmpdir=PurePosixPath(home),
            environments=(
                Environment(
                    name="any", path=PurePosixPath("/usr"), setup=(_NOTES_SIGNALS, HOLDS_CLOCK)
                ),
            ),
        )
        self.provider = PlainProvider(
            machine, LocalTransport(), computer="desk", cancel_grace=cancel_grace
        )
        request = RunRequest(
            machine="machine",
            environment="any",
            command=Command("sh", ("-c", command)),
            input_folder=LocalPath(str(home)),
            resources=Resources(time_limit_s=limit_s),
        )
        self.lines: list[dict[str, Any]] = [{"state": _BEFORE}]
        self.ref = self.provider.start(self.provider.new_attempt(request))
        self.folder = Path(self.ref.folder)
        self.started.append(self)
        wait_until((self.folder / "command").exists)
        self.log()

    def _code(self, name: str) -> str:
        """Return the exit code in a file of the run, as the spec names it."""
        if not (self.folder / name).exists():
            return "none"
        code = int((self.folder / name).read_text())
        return {0: "zero", 124: "limit", 137: "stopped", 143: "stopped"}.get(code, "error")

    def count(self, name: str) -> int:
        """Return the lines of a file that the command or run.sh notes something in."""
        file = self.folder / name
        return len(file.read_text().splitlines()) if file.exists() else 0

    def log(self) -> None:
        """Write the run as its files say it now, then with the state that the provider shows."""
        terms = self.count("terms")
        if not goes_on(self.folder / "command"):
            command = "ended"
        else:
            command = "saves" if terms else "computes"
            if terms:  # who sent it notes it just after
                wait_until((self.folder / "term_sent").exists)
        state = {
            "command": command,
            "limited": (self.folder / "time_limit_reached").exists(),
            "asked": (self.folder / "cancel_requested").exists(),
            "sending": (self.folder / "term_sending").exists(),
            "termed": (self.folder / "term_sent").exists(),
            "canceled": (self.folder / "canceled").exists(),
            "written": self._code("command_ended"),
            "exited": self._code("exit_code"),
            "terms": 0 if command == "ended" else terms,  # as `Forget` of the spec
            "shown": self.lines[-1]["state"]["shown"],
        }
        if command == "ended" and terms and self.lines[-1]["state"].get("command") != "ended":
            # `Forget`: how many TERMs the command got shows only before its end
            self.lines.append({"state": {"command": "saves", "terms": terms}})
        self.lines.append({"state": state})
        shown = self.provider.states([self.ref])[self.ref].execution.value
        self.lines.append({"state": {**state, "shown": shown}})

    def set_clock(self, seconds: int) -> None:
        """Set the time that watch.py reads."""
        (self.folder / "clock.new").write_text(str(seconds))
        (self.folder / "clock.new").rename(self.folder / "clock")

    def reach_limit(self) -> None:
        """Reach the time limit: watch.py sends TERM to the command."""
        self.set_clock(LIMIT_S)
        wait_until(lambda: self.count("terms") == 1)
        self.log()

    def pass_grace(self) -> None:
        """Let the 30 s after the limit pass: watch.py kills the command."""
        self.set_clock(LIMIT_S + KILL_AFTER_S)

    def wait_for_no_process(self) -> None:
        """Wait until nothing of the run goes on."""
        pgrep = ["pgrep", "-s", str(self.pid())]
        wait_until(
            lambda: subprocess.run(pgrep, check=False, capture_output=True).returncode == 1  # noqa: S603
        )

    def kill_watch(self) -> None:
        """Kill watch.py alone: run.sh ends the command."""
        kill = ["pkill", "-KILL", "-P", str(self.pid()), "-f", "watch.py"]
        subprocess.run(kill, check=True)  # noqa: S603

    def kill_run_sh(self) -> None:
        """Kill run.sh alone: its command goes on."""
        os.kill(self.pid(), signal.SIGKILL)
        wait_until(lambda: not goes_on(self.folder / "pid"))
        self.log()

    def stop(self) -> None:
        """End what a failed trace left, and wait for the last write of `run.sh`."""
        self.let_end(0)
        self.provider.cancel(self.ref)
        wait_for_run_sh(self.folder.parent)

    def let_end(self, code: int) -> None:
        """Let the command end with `code`."""
        (self.folder / "end.tmp").write_text(str(code))
        (self.folder / "end.tmp").rename(self.folder / "end")

    def end(self, code: int) -> None:
        """Let the command end with `code`, and wait for the end of the run."""
        self.let_end(code)
        wait_until((self.folder / "exit_code").exists)
        self.log()

    def pid(self) -> int:
        """Return the pid of run.sh, which is its session's too."""
        return int((self.folder / "pid").read_text())

    def handled(self, signals: int) -> None:
        """Wait until run.sh handles `signals` signals: the run's end shows what each has sent."""
        wait_until(lambda: self.count("handled") == signals)


def _succeeds(home: Path) -> _Trace:
    """Let the command succeed: the run is `completed`."""
    trace = _Trace(home)
    trace.end(0)
    return trace


def _fails(home: Path) -> _Trace:
    """Let the command fail: the run is `failed`."""
    trace = _Trace(home)
    trace.end(3)
    return trace


def _canceled_twice(home: Path) -> _Trace:
    """Cancel the run again while the command saves: it gets one TERM, and is `canceled`."""
    trace = _Trace(home)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: trace.count("terms") > 0)
        trace.log()
        second = pool.submit(trace.provider.cancel, trace.ref)
        trace.handled(2)
        trace.log()
        trace.end(3)
        first.result(DEADLINE_S)
        second.result(DEADLINE_S)
    return trace


def _canceled_twice_without_run_sh(home: Path) -> _Trace:
    """Cancel twice a run whose run.sh was killed alone: the command gets one TERM."""
    trace = _Trace(home)
    trace.kill_run_sh()
    asked = trace.folder / "cancel_requested"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: trace.count("terms") > 0)
        trace.log()
        before = asked.stat().st_mtime_ns
        second = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: asked.stat().st_mtime_ns != before)
        trace.end(3)
        first.result(DEADLINE_S)
        second.result(DEADLINE_S)
    return trace


def _canceled_twice_without_both(home: Path) -> _Trace:
    """Cancel twice a run whose run.sh and watch.py were killed: the command gets one TERM."""
    trace = _Trace(home)
    watch = trace.folder / "watch_pid"
    trace.kill_run_sh()
    os.kill(int(watch.read_text()), signal.SIGKILL)
    wait_until(lambda: not goes_on(watch))
    trace.log()
    asked = trace.folder / "cancel_requested"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: trace.count("terms") > 0)
        trace.log()
        before = asked.stat().st_mtime_ns
        second = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: asked.stat().st_mtime_ns != before)
        trace.let_end(3)
        first.result(DEADLINE_S)
        second.result(DEADLINE_S)
    trace.log()
    return trace


def _run_sh_killed_with_the_term(home: Path) -> _Trace:
    """Kill run.sh as it holds a cancel's TERM: the cancel sends it again."""
    trace = _Trace(home)
    os.kill(trace.pid(), signal.SIGSTOP)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: _holds_a_term(trace.pid()))
        trace.kill_run_sh()
        wait_until(lambda: trace.count("terms") > 0)
        trace.log()
        trace.let_end(3)
        cancel.result(DEADLINE_S)
    trace.log()
    return trace


def _holds_a_term(pid: int) -> bool:
    """Return whether a TERM waits for the process to take it."""
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        name, _, mask = line.partition(":")
        if name == "ShdPnd":
            return bool(int(mask, 16) >> (signal.SIGTERM - 1) & 1)
    return False


def _succeeds_during_a_cancel(home: Path) -> _Trace:
    """Let the command succeed after the cancel's TERM: the run is `completed`."""
    trace = _Trace(home)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: trace.count("terms") > 0)
        trace.log()
        trace.end(0)
        cancel.result(DEADLINE_S)
    return trace


def _killed_by_a_cancel(home: Path) -> _Trace:
    """Cancel a command that goes on after TERM: the cancel's KILL ends the run, `canceled`."""
    trace = _Trace(home, cancel_grace=2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: trace.count("terms") > 0)
        trace.log()
        cancel.result(DEADLINE_S)
    trace.log()
    return trace


def _canceled_after_the_limit(home: Path) -> _Trace:
    """Cancel the run while the command saves at its time limit: the run is `timeout`."""
    trace = _Trace(home, limit_s=LIMIT_S)
    trace.reach_limit()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        trace.handled(1)
        trace.log()
        trace.end(3)
        cancel.result(DEADLINE_S)
    return trace


def _killed_after_the_limit(home: Path) -> _Trace:
    """Let the command go on after the limit's TERM: KILL ends the run, `timeout`."""
    trace = _Trace(home, limit_s=LIMIT_S)
    trace.reach_limit()
    trace.pass_grace()
    wait_until((trace.folder / "exit_code").exists)
    trace.log()
    return trace


def _limited_without_run_sh(home: Path) -> _Trace:
    """Kill run.sh alone: watch.py ends the command at the limit, and the run is `timeout`."""
    trace = _Trace(home, limit_s=LIMIT_S)
    trace.kill_run_sh()
    trace.reach_limit()
    trace.pass_grace()
    trace.wait_for_no_process()
    trace.log()
    return trace


def _ends_without_run_sh(home: Path) -> _Trace:
    """Kill run.sh alone: watch.py writes the command's code, and the run is `failed`."""
    trace = _Trace(home)
    trace.kill_run_sh()
    trace.let_end(3)
    trace.wait_for_no_process()
    trace.log()
    return trace


def _watch_killed(home: Path) -> _Trace:
    """Kill watch.py alone: run.sh ends the command, and the run is `failed`."""
    trace = _Trace(home)
    trace.kill_watch()
    wait_until(lambda: trace.count("terms") > 0)
    trace.log()
    trace.let_end(3)
    wait_until((trace.folder / "exit_code").exists)
    trace.log()
    return trace


def _watch_killed_after_the_limit(home: Path) -> _Trace:
    """Kill watch.py alone while the command saves: run.sh sends it no second TERM."""
    trace = _Trace(home, limit_s=LIMIT_S)
    trace.reach_limit()
    trace.kill_watch()
    wait_until((trace.folder / "command_ended").exists)
    trace.log()
    trace.end(3)
    return trace


def _canceled_in_doubt(home: Path) -> _Trace:
    """Cancel again after a cancel that was cut, without run.sh and watch.py: a grace is first."""
    trace = _Trace(home, cancel_grace=2)
    watch = trace.folder / "watch_pid"
    trace.kill_run_sh()
    os.kill(int(watch.read_text()), signal.SIGKILL)
    wait_until(lambda: not goes_on(watch))
    (trace.folder / "cancel_requested").touch()
    trace.log()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: trace.count("terms") > 0)
        trace.log()
        trace.let_end(3)
        cancel.result(DEADLINE_S)
    trace.log()
    return trace


def _gives_the_limits_code(home: Path) -> _Trace:
    """Let the command end with 124 by itself: the run is `failed`, not `timeout`."""
    trace = _Trace(home)
    trace.end(124)
    return trace


def _run_sh_killed_at_the_end(home: Path) -> _Trace:
    """Kill the run once its command has succeeded, before `exit_code`: it is `completed`."""
    trace = _Trace(home, LEAVES)
    trace.let_end(0)
    wait_until((trace.folder / "command_ended").exists)
    _kill(trace)
    return trace


def _stopped_with_the_machine(home: Path) -> _Trace:
    """Kill the whole run as it computes: it is `machine_stopped`."""
    trace = _Trace(home)
    _kill(trace)
    return trace


def _kill(trace: _Trace) -> None:
    """Kill run.sh and all that it started, as a stop of the machine does."""
    kill = ["pkill", "-KILL", "-s", str(trace.pid())]
    # again until none is found: the command can start one meanwhile
    wait_until(lambda: subprocess.run(kill, check=False).returncode == 1)  # noqa: S603
    trace.log()


#: the traces, each in a `HOME` of its own
_TRACES: tuple[Callable[[Path], _Trace], ...] = (
    _succeeds,
    _fails,
    _canceled_twice,
    _canceled_twice_without_run_sh,
    _canceled_twice_without_both,
    _run_sh_killed_with_the_term,
    _succeeds_during_a_cancel,
    _killed_by_a_cancel,
    _canceled_after_the_limit,
    _killed_after_the_limit,
    _limited_without_run_sh,
    _ends_without_run_sh,
    _watch_killed,
    _watch_killed_after_the_limit,
    _canceled_in_doubt,
    _gives_the_limits_code,
    _run_sh_killed_at_the_end,
    _stopped_with_the_machine,
)


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in _TRACES:
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home:
            try:
                trace = steps(home)
            finally:
                while _Trace.started:
                    _Trace.started.pop().stop()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files

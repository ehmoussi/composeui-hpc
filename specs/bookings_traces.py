"""Record launches and ends of runs of the real `PlainProvider` as traces of `Bookings.tla`.

Each trace starts two runs, A and B, on one core of this computer, with a `HOME` of its own: the
bookings of the user's own runs are never read. After each step, it reads the run folders and
the bookings from outside the code, and writes them with the spec's variable names: a line of
JSON per step. `check_specs.py` then asks everystate whether the spec allows each trace.

What a command does inside the machine isn't seen: the spec's other variables are left out of
the lines, and `check_specs.py` allows hidden steps between two lines. It needs Linux, as
run.sh does.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from unittest import mock

from composeui_hpc.runner.bookings import BOOKINGS_FOLDER, book_cores
from composeui_hpc.runner.bookings_remote import LAUNCH_GRACE_S
from composeui_hpc.runner.model import (
    Attempt,
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    RunRef,
    RunRequest,
)
from composeui_hpc.runner.providers import PlainProvider, ProviderError, WaitingForCoresError
from composeui_hpc.runner.runfolder import FREES_LAUNCHED
from composeui_hpc.runner.transport import LocalTransport

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

DEADLINE_S = 30
_RUNS = ("A", "B")
#: the command of each run: it goes on until the file `end` is in its run folder, or the folder is
#: gone, as when a trace failed and left a run that no cancel reaches
UNTIL_END = "while [ -e ../request.json ] && [ ! -e ../end ]; do sleep 0.05; done"
#: the command, once the file `leaves` is in its folder, leaves a process that ignores TERM. The
#: files `command` and `left` hold the pids of the two
_COMMAND = f"""echo $$ > ../command.tmp; mv ../command.tmp ../command
if [ -e ../leaves ]; then
  (trap '' TERM; while [ -e ../request.json ]; do sleep 0.05; done) &
  echo $! > ../left.tmp; mv ../left.tmp ../left
fi
{UNTIL_END}"""


class _Trace:
    """Two runs sent to a machine of one core, launched from two computers, and their trace."""

    def __init__(self, home: Path) -> None:
        self.core = min(os.sched_getaffinity(0))
        self.bookings = home / BOOKINGS_FOLDER / "bookings.json"
        self.bookings_lock = self.bookings.with_name("bookings.lock")
        workspace = home / "workspace"
        machine = Machine(
            name="machine",
            kind=Local(cores=(self.core,)),
            workspace=PurePosixPath(workspace),
            tmpdir=PurePosixPath(home),
            environments=(Environment(name="any", path=PurePosixPath("/usr")),),
        )
        # a timeout below the trace's own: a launch that fails says why first
        self.provider = PlainProvider(
            machine,
            LocalTransport(),
            computer="desk",
            timeout=DEADLINE_S / 2,
            cancel_grace=1,
        )
        request = RunRequest(
            machine="machine",
            environment="any",
            command=Command("sh", ("-c", _COMMAND)),
            input_folder=LocalPath(str(home)),
        )
        self.attempts = {
            run: Attempt(
                run_id=run, number=1, request=request, folder=PurePosixPath(workspace / run)
            )
            for run in _RUNS
        }
        self.lines: list[dict[str, Any]] = []
        for attempt in self.attempts.values():
            self.provider.send(attempt)
        self.log()

    def folder(self, run: str) -> Path:
        return Path(self.attempts[run].folder)

    def ref(self, run: str) -> RunRef:
        return RunRef("machine", self.attempts[run].folder)

    def _phase(self, run: str) -> str:
        """Return the run's phase, from the last file written to the first."""
        folder = self.folder(run)
        if not folder.exists():
            return "removed"
        if (folder / "exit_code").exists():
            return "ended"
        if (folder / "pid").exists():
            return self._started_phase(run)
        return self._phase_before_pid(folder)

    def _started_phase(self, run: str) -> str:
        """Return the phase of a run whose `pid` is written, and not its `exit_code`."""
        if not goes_on(self.folder(run) / "pid"):
            return "orphan" if self._computes(run) else "stopped"
        return "running" if goes_on(self.folder(run) / "command") else "left"

    @staticmethod
    def _phase_before_pid(folder: Path) -> str:
        if not (folder / "launched").exists():
            return "sent"
        if not (folder / "launched").stat().st_size:
            return "launched"  # without hard links, the launch is about to fill it
        with (folder / "launched").open() as launched:
            try:
                fcntl.flock(launched, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return "launched"
        return "lost"  # its run.sh, which would hold the lock, died

    def _computes(self, run: str) -> bool:
        """Return whether a process of the run's command goes on."""
        return any(goes_on(self.folder(run) / name) for name in ("command", "left"))

    def wait_for_the_lock(self, run: str) -> None:
        """Wait until the launch holds the lock of `launched`: before, the start looks dead."""
        wait_until(lambda: self._phase(run) == "launched")

    def _bookings(self) -> list[dict[str, Any]]:
        if not self.bookings.exists():
            return []
        bookings: list[dict[str, Any]] = json.loads(self.bookings.read_text())["bookings"]
        return bookings

    def log(self) -> None:
        """Write the runs and their bookings as they are now, a line of the trace."""
        booking = dict.fromkeys(_RUNS, "none")
        for each in self._bookings():
            folder = Path(each["folder"])
            failed = not (folder / "cores").exists() and not (folder / "pid").exists()
            if failed and folder.exists():
                continue  # a start that failed: the next booking frees it, as the spec says at once
            old = time.time() - each["booked_at"] > LAUNCH_GRACE_S
            booking[Path(each["folder"]).name] = "old" if old else "fresh"
        phase = {run: self._phase(run) for run in _RUNS}
        computes = {run: self._computes(run) for run in _RUNS}
        self.lines.append({"state": {"phase": phase, "booking": booking, "computes": computes}})

    def launch(self, run: str) -> None:
        self.provider.launch(self.attempts[run])
        wait_until((self.folder(run) / "command").exists)
        self.log()

    def launch_in_vain(self, run: str) -> None:
        """Launch a run that must wait for the core."""
        with contextlib.suppress(WaitingForCoresError):
            self.provider.launch(self.attempts[run])
            msg = f"{run} started, and the core was taken"
            raise RuntimeError(msg)

    def book_alone(self, run: str) -> None:
        """Book as a launch that is stopped on the machine before it starts the run."""
        book_cores(
            self.provider.transport,
            self.attempts[run].folder,
            1,
            (self.core,),
            computer="laptop",
            timeout=DEADLINE_S,
            then=("true",),
        )
        self.log()

    def five_minutes(self) -> None:
        """Age every booking past the time that a run has to write its pid."""
        data = json.loads(self.bookings.read_text())
        for each in data["bookings"]:
            each["booked_at"] -= LAUNCH_GRACE_S + 60
        self.bookings.write_text(json.dumps(data))
        self.log()

    def end(self, run: str) -> None:
        (self.folder(run) / "end").touch()
        self.provider.wait(self.ref(run), poll=0.05, timeout=DEADLINE_S)
        # run.sh's last write: the trace's folder can be removed after it
        state = self.folder(run) / "state"
        wait_until(lambda: state.read_text().strip() == "ended")
        self.log()

    def cancel(self, run: str) -> None:
        self.provider.cancel(self.ref(run))
        self.log()

    def remove(self, run: str) -> None:
        self.provider.remove(self.ref(run))
        self.log()

    def kill(self, run: str, *, whole: bool) -> None:
        """Kill the run's run.sh, or its whole session, and wait for its end."""
        pid = (self.folder(run) / "pid").read_text().strip()
        kill = ["pkill", "-KILL", "-s", pid] if whole else ["kill", "-KILL", pid]
        subprocess.run(kill, check=True)  # noqa: S603 (the trace's own run)
        if whole:  # again until none is found: the command can start one meanwhile
            wait_until(lambda: subprocess.run(kill, check=False).returncode == 1)  # noqa: S603
        else:
            wait_until(lambda: not goes_on(self.folder(run) / "pid"))
        self.log()

    def stop(self) -> None:
        """End what a failed trace left."""
        for run in _RUNS:
            self.provider.cancel(self.ref(run))


def _one_after_the_other(trace: _Trace) -> None:
    """B waits for the core of A, and starts once A has ended."""
    trace.launch("A")
    trace.launch_in_vain("B")
    trace.end("A")
    trace.launch("B")
    trace.end("B")


def _stopped_before_its_start(trace: _Trace) -> None:
    """Book A without its start, that never comes: B takes the core, then A starts after B."""
    trace.book_alone("A")
    trace.launch_in_vain("B")
    trace.five_minutes()
    trace.launch("B")
    trace.end("B")
    trace.launch("A")
    trace.end("A")


def _slow_start(trace: _Trace) -> None:
    """Hold the start of A past the 5 minutes of its booking: B still doesn't take its core."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        with (trace.folder("A") / "lock").open("a") as lock:  # run.sh writes pid under it
            fcntl.flock(lock, fcntl.LOCK_EX)
            starting = pool.submit(trace.provider.launch, trace.attempts["A"])
            trace.wait_for_the_lock("A")
            trace.log()
            trace.five_minutes()
            waiting = pool.submit(trace.launch_in_vain, "B")
            # held until B waits for the bookings' lock, or has ended without it
            wait_until(lambda: waiting.done() or _waits_for(trace.bookings_lock))
            if waiting.done():
                msg = "B didn't wait for the start of A"
                raise RuntimeError(msg)
        starting.result(DEADLINE_S)
        waiting.result(DEADLINE_S)
    wait_until((trace.folder("A") / "command").exists)
    trace.log()
    trace.end("A")
    trace.launch("B")
    trace.end("B")


def _refused_pid(trace: _Trace) -> None:
    """Refuse the pid of A, as a full disk does: B takes the core, then A is launched again."""
    refused = trace.folder("A") / "pid.tmp"
    refused.symlink_to("/dev/full")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with (trace.folder("A") / "lock").open("a") as lock:  # run.sh writes pid under it
            fcntl.flock(lock, fcntl.LOCK_EX)
            starting = pool.submit(trace.provider.launch, trace.attempts["A"])
            trace.wait_for_the_lock("A")
            trace.log()  # launched: only a refused pid leads from here back to sent
        try:
            starting.result(DEADLINE_S)
        except ProviderError as error:
            if "couldn't write its pid" not in str(error):
                raise
        else:
            msg = "A started without its pid"
            raise RuntimeError(msg)
    trace.log()
    trace.launch("B")
    trace.end("B")
    refused.unlink()
    trace.launch("A")
    trace.end("A")


def _ended_before_its_start(trace: _Trace) -> None:
    """End the run.sh of A before its pid, as without setsid: B takes the core at once."""
    script = trace.folder("A") / "run.sh"
    lines = script.read_text()
    ready = trace.folder("A") / "ready"
    # held until the trace has seen `launched`
    script.write_text(
        f"while [ ! -e {shlex.quote(str(ready))} ]; do sleep 0.05; done; exit 1\n"
        f"# {FREES_LAUNCHED}\n"
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        starting = pool.submit(trace.provider.launch, trace.attempts["A"])
        try:
            trace.wait_for_the_lock("A")
            trace.log()
        finally:
            ready.touch()
        try:
            starting.result(DEADLINE_S)
        except ProviderError as error:
            if "ended without its pid" not in str(error):
                raise
        else:
            msg = "A started without its pid"
            raise RuntimeError(msg)
    script.write_text(lines)
    trace.log()
    trace.launch("B")
    trace.end("B")
    trace.launch("A")
    trace.end("A")


def _leaves_a_process(trace: _Trace) -> None:
    """End the command of A, which leaves a process: B takes the core once it has ended too."""
    (trace.folder("A") / "leaves").touch()
    trace.launch("A")
    wait_until((trace.folder("A") / "left").exists)
    (trace.folder("A") / "end").touch()
    wait_until(lambda: not goes_on(trace.folder("A") / "command"))
    trace.log()  # run.sh gives it 5 s: `left`, unless the computer is very slow
    trace.end("A")
    trace.launch("B")
    trace.end("B")


def _run_sh_killed(trace: _Trace) -> None:
    """Kill the run.sh of A alone: its command keeps the core until a cancel ends it."""
    trace.launch("A")
    trace.kill("A", whole=False)
    trace.launch_in_vain("B")
    trace.cancel("A")
    trace.launch("B")
    trace.end("B")


def _killed_then_removed(trace: _Trace) -> None:
    """Kill all of A, as the machine does: B takes the core of a run whose folder is gone."""
    trace.launch("A")
    trace.kill("A", whole=True)
    trace.remove("A")
    trace.launch("B")
    trace.end("B")


@contextlib.contextmanager
def _start_left_alone(trace: _Trace, run: str) -> Iterator[None]:
    """Hold `run` before its `pid`, once its launch has stopped waiting for it."""
    with (trace.folder(run) / "lock").open("a") as lock:  # run.sh writes pid under it
        fcntl.flock(lock, fcntl.LOCK_EX)
        timeout, trace.provider.timeout = trace.provider.timeout, 2
        try:
            trace.provider.launch(trace.attempts[run])
        except ProviderError as error:
            if "hasn't started yet" not in str(error):
                raise
        else:
            msg = f"{run} started, and it was held"
            raise RuntimeError(msg)
        finally:
            trace.provider.timeout = timeout
        trace.log()
        yield


def _slower_than_its_launch(trace: _Trace) -> None:
    """Hold the start of A past its 5 minutes, and no launch waits for it: A keeps the core."""
    with _start_left_alone(trace, "A"):
        trace.five_minutes()
        trace.launch_in_vain("B")
        trace.log()
    wait_until((trace.folder("A") / "command").exists)
    trace.log()
    trace.end("A")
    trace.launch("B")
    trace.end("B")


def _died_before_its_start(trace: _Trace) -> None:
    """Kill the run.sh of A once no launch waits for it: A waits, and starts at its next launch."""
    with _start_left_alone(trace, "A"):
        kill_starting(trace.folder("A"))
    trace.log()
    trace.launch_in_vain("B")
    trace.launch("A")
    trace.end("A")
    trace.launch("B")
    trace.end("B")


def kill_starting(folder: Path) -> None:
    """Kill the session of the run.sh of `folder`, which has no `pid` yet, and wait for its end."""
    pgrep = ["pgrep", "-f", f"{folder}/run.sh"]
    found = subprocess.run(pgrep, capture_output=True, text=True, check=True)  # noqa: S603
    pkill = ["pkill", "-KILL", "-s", found.stdout.split()[0]]
    # its flock, a child, goes too: it holds the launch's lock as well
    wait_until(lambda: subprocess.run(pkill, check=False).returncode != 0)  # noqa: S603


def goes_on(file: Path) -> bool:
    """Return whether the process whose pid is in `file` goes on. A zombie has ended."""
    try:
        stat = Path("/proc", file.read_text().strip(), "stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rpartition(")")[2].split()[0] not in {"Z", "X"}


def wait_for_run_sh(workspace: Path) -> None:
    """Wait until the `run.sh` of each run of `workspace` has ended.

    Until then, it writes in its run folder, which can't be removed. A run that never started has
    no `pid`, and nothing to wait for.
    """
    wait_until(lambda: not any(goes_on(pid) for pid in workspace.glob("*/pid")))


def _waits_for(lock: Path) -> bool:
    """Return whether a `flock` command waits for `lock`, which is held, as descriptor 9."""
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):  # it has ended meanwhile, or isn't the user's
            is_flock = (process / "comm").read_text() == "flock\n"
            if is_flock and (process / "fd" / "9").resolve() == lock.resolve():
                return True
    return False


def wait_until(happened: Callable[[], bool]) -> None:
    """Wait until `happened()` is true, for `DEADLINE_S` at most."""
    deadline = time.monotonic() + DEADLINE_S
    while not happened():
        if time.monotonic() > deadline:
            msg = "a run never came to its next step"
            raise TimeoutError(msg)
        time.sleep(0.02)


@contextlib.contextmanager
def own_home(folder: Path) -> Iterator[Path]:
    """Give the machine's commands a `HOME` of their own: their bookings go there."""
    folder.mkdir()
    with mock.patch.dict(os.environ, {"HOME": str(folder)}):
        yield folder


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in (
        _one_after_the_other,
        _stopped_before_its_start,
        _slow_start,
        _refused_pid,
        _ended_before_its_start,
        _slower_than_its_launch,
        _died_before_its_start,
        _leaves_a_process,
        _run_sh_killed,
        _killed_then_removed,
    ):
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home:
            trace = _Trace(home)
            try:
                steps(trace)
            finally:
                trace.stop()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files

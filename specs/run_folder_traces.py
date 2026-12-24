"""Record the life of a run of the real `PlainProvider` as traces of `RunFolder.tla`.

Each trace sends one run from the computer `laptop`, which the computer `desk` can take over, in
a `HOME` of its own. After each step, it reads the run folder from outside the code, and writes
it with the spec's variable names: a line of JSON per step. `check_specs.py` then asks
everystate whether the spec allows each trace. It needs Linux, as run.sh does.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Optional

from bookings_traces import DEADLINE_S, UNTIL_END, kill_starting, own_home, wait_until
from typing_extensions import override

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
from composeui_hpc.runner.providers import PlainProvider, ProviderError
from composeui_hpc.runner.runfolder import FREES_LAUNCHED
from composeui_hpc.runner.transport import CommandTimeoutError, LocalTransport

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from composeui_hpc.runner.transport import Completed

#: the spec's variable that each file of the run folder tells
_FILES = {
    "launched": "launched",
    "asked": "cancel_requested",
    "pid": "pid",
    "exited": "exit_code",
}


class _SleepyTransport(LocalTransport):
    """The laptop's: it loses the answer that its run is sent, once `asleep` has run."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self.folder = folder
        self.asleep: Optional[Callable[[], None]] = None

    @override
    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        completed = super().run(command, timeout=timeout, stdin=stdin)
        if self.asleep is not None and (self.folder / "state").exists():
            asleep, self.asleep = self.asleep, None
            asleep()
            raise CommandTimeoutError(command, timeout)
        return completed


class _Trace:
    """One run, the two computers that act on it, and its trace."""

    def __init__(self, home: Path) -> None:
        workspace = home / "workspace"
        self.folder = workspace / "run"
        machine = Machine(
            name="machine",
            kind=Local(),
            workspace=PurePosixPath(workspace),
            tmpdir=PurePosixPath(home),
            environments=(Environment(name="any", path=PurePosixPath("/usr")),),
        )
        self.sleepy = _SleepyTransport(self.folder)
        self.laptop = PlainProvider(machine, self.sleepy, computer="laptop", cancel_grace=1)
        self.desk = PlainProvider(machine, LocalTransport(), computer="desk", cancel_grace=1)
        request = RunRequest(
            machine="machine",
            environment="any",
            command=Command("sh", ("-c", UNTIL_END)),
            input_folder=LocalPath(str(home)),
        )
        self.attempt = Attempt(
            run_id="run", number=1, request=request, folder=PurePosixPath(self.folder)
        )
        self.ref = RunRef("machine", self.attempt.folder)
        self.holder: dict[str, Any] = {"name": "nobody", "taken": False}
        self.session: Optional[str] = None  # run.sh's, for a run whose folder is gone
        self.lines: list[dict[str, Any]] = []
        self.log()

    def log(self, remover: str = "nobody") -> None:
        """Write the run folder as it is now, a line of the trace.

        ``remover`` is the computer whose send or removal has just ended. The line of a folder
        gone names it with the last holder: only the holder removes a run.
        """
        state: dict[str, Any]
        if self.folder.exists():
            sent = self.folder / "state"
            state = {name: (self.folder / file).exists() for name, file in _FILES.items()}
            state["folder"] = "there"
            self.holder = {
                "name": (self.folder / "holder").read_text().strip(),
                "taken": (self.folder / "taken_over").exists(),
            }
            state["holder"] = self.holder
            state["sent"] = sent.exists()
        else:
            state = {"folder": "gone" if self.lines else "none", "holder": self.holder}
            state["remover"] = remover
        self.lines.append({"state": state})

    def send(self) -> None:
        self.laptop.send(self.attempt)
        self.log()

    def send_asleep(self, meanwhile: Callable[[], None]) -> None:
        """Send the run, but lose the answer: `meanwhile` comes before the laptop is back."""
        self.sleepy.asleep = meanwhile
        with contextlib.suppress(CommandTimeoutError):
            self.laptop.send(self.attempt)
            msg = "the send never lost its answer"
            raise RuntimeError(msg)
        self.log("laptop")

    def take_over(self) -> None:
        self.log()
        self.desk.take_over(self.ref)
        self.log()

    def take_back(self) -> None:
        PlainProvider(self.desk.machine, self.desk.transport, computer="laptop").take_over(self.ref)
        self.log()

    def launch(self, provider: PlainProvider) -> None:
        provider.launch(self.attempt)
        self.session = (self.folder / "pid").read_text().strip()
        self.log()

    def end(self) -> None:
        (self.folder / "end").touch()
        self.desk.wait(self.ref, poll=0.05, timeout=DEADLINE_S)
        self.wait_for_its_last_write()
        self.log()

    def wait_for_its_last_write(self) -> None:
        state = self.folder / "state"
        wait_until(lambda: state.read_text().strip() == "ended")

    def remove(self, provider: PlainProvider) -> None:
        provider.remove(self.ref)
        self.log(provider.computer)

    def stop(self) -> None:
        """End what a failed trace left, also without its folder."""
        if self.session is not None:
            subprocess.run(["pkill", "-KILL", "-s", self.session], check=False)  # noqa: S603, S607


def _sent_and_ended(trace: _Trace) -> None:
    """End the run on the computer that sent it, which removes it."""
    trace.send()
    trace.launch(trace.laptop)
    trace.end()
    trace.remove(trace.laptop)


def _send_that_fails(trace: _Trace) -> None:
    """Lose the answer of a send: nobody took the run over, so its folder goes."""
    trace.send_asleep(trace.log)


def _taken_over_as_its_send_fails(trace: _Trace) -> None:
    """Lose the answer of a send while the desk takes the run over: its folder stays."""
    trace.send_asleep(trace.take_over)
    if not trace.folder.exists():
        return  # the spec refuses it
    trace.launch(trace.desk)
    trace.end()
    trace.remove(trace.desk)


def _launched_as_its_send_fails(trace: _Trace) -> None:
    """Lose the answer of a send while the desk takes the run over and launches it."""

    def meanwhile() -> None:
        trace.take_over()
        trace.launch(trace.desk)

    trace.send_asleep(meanwhile)
    if not trace.folder.exists():
        return  # the spec refuses it
    trace.end()
    trace.remove(trace.desk)


def _taken_back_as_its_send_fails(trace: _Trace) -> None:
    """Lose the answer of a send while the desk computes the run, and the laptop takes it back."""

    def meanwhile() -> None:
        trace.take_over()
        trace.launch(trace.desk)
        trace.end()
        trace.take_back()

    trace.send_asleep(meanwhile)
    if not trace.folder.exists():
        # the spec allows it: the laptop holds the run, and can remove it when the user asks
        msg = "the failed send removed a run that was launched"
        raise RuntimeError(msg)
    trace.remove(trace.laptop)


def _launched_again_after_its_run_sh_ended(trace: _Trace) -> None:
    """End run.sh before its pid, as without setsid: the run can be launched again."""
    trace.send()
    script = trace.folder / "run.sh"
    lines = script.read_text()
    seen = trace.folder / "seen"
    script.write_text(
        f"while [ ! -e {shlex.quote(str(seen))} ]; do sleep 0.05; done; exit 1\n"
        f"# {FREES_LAUNCHED}\n"
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        starting = pool.submit(trace.laptop.launch, trace.attempt)
        try:
            wait_until((trace.folder / "launched").exists)
            trace.log()
        finally:
            seen.touch()
        try:
            starting.result(DEADLINE_S)
        except ProviderError as error:
            if "ended without its pid" not in str(error):
                raise
        else:
            msg = "the run started without its pid"
            raise RuntimeError(msg)
    script.write_text(lines)
    trace.log()
    trace.launch(trace.laptop)
    trace.end()
    trace.remove(trace.laptop)


def _die_before_its_pid(trace: _Trace) -> None:
    """Launch the run, and kill its run.sh before its `pid`, once the launch stopped waiting."""
    timeout, trace.laptop.timeout = trace.laptop.timeout, 2
    with (trace.folder / "lock").open("a") as lock:  # run.sh writes pid under it
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            trace.laptop.launch(trace.attempt)
        except ProviderError as error:
            if "hasn't started yet" not in str(error):
                raise
        trace.log()
        kill_starting(trace.folder)
    trace.laptop.timeout = timeout
    trace.log()


def _launched_again_after_its_start_died(trace: _Trace) -> None:
    """Kill run.sh before its pid once no launch waits: the run can be launched again."""
    trace.send()
    _die_before_its_pid(trace)
    trace.launch(trace.laptop)
    trace.end()
    trace.remove(trace.laptop)


def _removed_after_its_start_died(trace: _Trace) -> None:
    """Kill run.sh before its pid once no launch waits: the run can be removed, without a cancel."""
    trace.send()
    _die_before_its_pid(trace)
    trace.remove(trace.laptop)


def _canceled_before_its_start(trace: _Trace) -> None:
    """Cancel a run whose run.sh has no `pid` yet: its command never starts."""
    trace.send()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with (trace.folder / "lock").open("a") as lock:  # run.sh writes pid under it
            fcntl.flock(lock, fcntl.LOCK_EX)
            starting = pool.submit(trace.laptop.launch, trace.attempt)
            wait_until((trace.folder / "launched").exists)
            trace.log()
            trace.laptop.cancel(trace.ref)
            trace.log()
        starting.result(DEADLINE_S)
    trace.wait_for_its_last_write()
    trace.log()
    trace.remove(trace.laptop)


def _canceled_as_it_computes(trace: _Trace) -> None:
    """Cancel a run that computes."""
    trace.send()
    trace.launch(trace.laptop)
    trace.laptop.cancel(trace.ref)
    trace.log()
    trace.remove(trace.laptop)


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in (
        _sent_and_ended,
        _send_that_fails,
        _taken_over_as_its_send_fails,
        _launched_as_its_send_fails,
        _taken_back_as_its_send_fails,
        _launched_again_after_its_run_sh_ended,
        _launched_again_after_its_start_died,
        _removed_after_its_start_died,
        _canceled_before_its_start,
        _canceled_as_it_computes,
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

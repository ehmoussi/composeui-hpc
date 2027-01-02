"""Record what the real `RunJobs` of two computers do with a run, as traces of `Records.tla`.

Each trace is the life of one run that the computer `laptop` starts, on a machine that is this
computer, in a `HOME` of its own. The laptop and the computer `desk` have their own records, as two
apps do. The service of each app checks nothing by itself: a trace asks for each check, at its
step. After each step, it reads the run folders and the two records, and writes them with the
spec's variable names: a line of JSON per step. `check_specs.py` then asks everystate whether the
spec allows each trace.
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import threading
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional
from unittest import mock

from bookings_traces import DEADLINE_S, UNTIL_END, own_home, wait_until
from composeui.core.services import running_services
from composeui.core.sqlitemodel import DatabaseModel, shared
from composeui.core.view import MainView
from typing_extensions import override

from composeui_hpc.app import RunChecks, RunJobs, RunRecords
from composeui_hpc.app import jobs as jobs_module
from composeui_hpc.app.checks import Round
from composeui_hpc.runner.model import (
    Command,
    Environment,
    ExecutionState,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.runfolder import NEVER_SENT
from composeui_hpc.runner.transport import CommandTimeoutError, Completed
from composeui_hpc.runner.windows.provider import WindowsProvider

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from composeui.core.jobs import Job

    from composeui_hpc.app import RunRecord, RunRecordTable
    from composeui_hpc.runner.model import Attempt


class _AskedChecks(RunChecks):
    """Checks whose service reads nothing by itself: only `check` does."""

    @override
    def read_states(
        self, records: RunRecordTable, machine: str, taken_over: Callable[[Attempt], None]
    ) -> Round:
        return Round(going_on=0)

    def check(self, records: RunRecordTable) -> None:
        """Read the states of the runs on the machine, as a round of the service does."""
        super().read_states(records, "machine", lambda _: None)


class Computer:
    """The app of one computer: its records, and the jobs that drive its runs."""

    def __init__(
        self,
        name: str,
        home: Path,
        machine: Callable[[], Machine],
        app: str = "",
        main_view: Optional[MainView] = None,
    ) -> None:
        """Open the records of `app` on the computer `name`; `machine` gives the machine now."""
        file = home / f"{app or name}.sqlite"

        class Model(DatabaseModel):
            runs = shared(RunRecords, location=file)

        self.model = Model()
        self.records = self.model.runs.records
        self.folder = home / name  # the input folder of its runs, where their results come
        self.folder.mkdir(exist_ok=True)  # another session of the app has it too
        self.main_view = MainView() if main_view is None else main_view
        self.checks = _AskedChecks(file, lambda: [machine()], computer=name)
        self._service = contextlib.ExitStack()
        self._service.enter_context(running_services(self.checks.service))
        self.study: list[str] = []
        self.jobs = RunJobs(
            self.main_view, self.records, self.checks, self.study.append, retry_delay=0.01
        )
        provider = self.jobs.provider(machine().name)
        assert isinstance(provider, (PlainProvider, WindowsProvider))  # noqa: S101 (narrows the type)
        self.provider = provider

    def outcome(self, job: Optional[Job[Any, Any]]) -> object:
        """Wait for the end of `job`; return its result, or its error, which a trace expects."""
        if job is None:
            msg = "the app started no job"
            raise RuntimeError(msg)
        ends: list[object] = []
        job.finished.connect(ends.append)
        job.failed.connect(ends.append)
        self.main_view.jobs.wait(DEADLINE_S, until=lambda: bool(ends))
        return ends[0]

    def done(self, job: Optional[Job[Any, Any]]) -> None:
        """Wait for the end of `job`; raise its error: a refusal would leave no trace."""
        outcome = self.outcome(job)
        if isinstance(outcome, Exception):
            raise outcome

    def close(self) -> None:
        """End its jobs, with their threads, then its records.

        A thread left would go on in the user's own `HOME`.
        """
        self.main_view.jobs.cancel()
        self.main_view.jobs.wait(DEADLINE_S)
        wait_until(lambda: not self.main_view.jobs.has_workers)
        self._service.close()
        self.model.close()


def _execution(record: RunRecord) -> str:
    """Return the spec's name of the attempt's execution state."""
    if record.execution is None:
        return "none"
    state = record.execution.execution
    if state is ExecutionState.waiting_for_cores:
        return "waiting"
    if state is ExecutionState.completed:
        return "completed"
    return "failed" if state.ended else "on"


def transfer_name(record: RunRecord) -> str:
    """Return the spec's name of the attempt's transfer state."""
    if record.transfer is TransferState.waiting_to_send:
        return "sending"
    if record.transfer is TransferState.waiting_to_retrieve:
        return "retrieving"
    if record.removed_after_retrieval and record.transfer is TransferState.retrieved:
        return "cleared"
    transfer: str = record.transfer.value
    return transfer


class _HeldSend:
    """A send that waits for the other computer before it loses its answer."""

    def __init__(self) -> None:
        self.arrived, self.release = threading.Event(), threading.Event()

    def wait(self) -> None:
        self.arrived.set()
        if not self.release.wait(DEADLINE_S):
            msg = "the held send was never released"
            raise TimeoutError(msg)


class Trace:
    """One run, the two computers that act on it, and its trace."""

    def __init__(self, home: Path, attempts: int, *, retrieves: bool) -> None:
        """Start the two apps on a machine that `home` holds, for a run of `attempts` attempts."""
        self.attempts = attempts  # those of the spec: its constant `Last`
        self.retrieves = retrieves  # whether the spec has the retrieval of the results
        self.workspace = home / "workspace"
        self.workspace.mkdir()
        machine = Machine(
            name="machine",
            kind=Local(),
            workspace=PurePosixPath(self.workspace),
            tmpdir=PurePosixPath(home),
            environments=(Environment(name="any", path=PurePosixPath("/usr")),),
        )
        self.laptop = Computer("laptop", home, lambda: machine)
        #: another session of the laptop's app: the same records, other jobs
        self.session = Computer("laptop", home, lambda: machine)
        self.desk = Computer("desk", home, lambda: machine)
        self.run_id = ""
        self.holders: list[dict[str, Any]] = [{"name": "nobody", "taken": False}] * attempts
        self.lines: list[dict[str, Any]] = []
        self.log()

    def folder(self, number: int) -> Path:
        """Return the run folder of the attempt."""
        return self.workspace / (self.run_id if number == 1 else f"{self.run_id}.{number}")

    def _run(self, number: int) -> str:
        """Return the spec's state of the attempt on the machine."""
        folder = self.folder(number)
        if not self.run_id or not folder.exists():
            mark = folder.with_name(f"{NEVER_SENT}{folder.name}")
            return "barred" if self.run_id and mark.exists() else "none"
        self.holders[number - 1] = {
            "name": (folder / "holder").read_text().strip(),
            "taken": (folder / "taken_over").exists(),
        }
        if (folder / "exit_code").exists():
            if not (folder / "pid").exists():
                return "canceled"
            return "completed" if (folder / "exit_code").read_text().strip() == "0" else "failed"
        if (folder / "pid").exists():
            return "running"
        if (folder / "cancel_requested").exists():
            return "canceled"
        return "waiting" if (folder / "state").exists() else "partial"

    def _transfer(self, record: RunRecord) -> str:
        """Return the transfer state in the spec: without a retrieval, the run stays sent."""
        transfer = transfer_name(record)
        return transfer if self.retrieves or transfer not in {"retrieving", "retrieved"} else "sent"

    def _records(self, computer: Computer) -> list[dict[str, str]]:
        found = [{"transfer": "none", "execution": "none"} for _ in range(self.attempts)]
        for record in computer.records.attempts(self.run_id):
            found[record.attempt.number - 1] = {
                "transfer": self._transfer(record),
                "execution": _execution(record),
            }
        return found

    def log(self) -> None:
        """Write the machine and the records as they are now, a line of the trace."""
        run = [self._run(number) for number in range(1, self.attempts + 1)]
        self.lines.append(
            {
                "state": {
                    "run": run,
                    "holder": list(self.holders),
                    "record": {
                        "laptop": self._records(self.laptop),
                        "desk": self._records(self.desk),
                    },
                }
            }
        )

    @contextlib.contextmanager
    def _sends(self, *, held: bool = False) -> Iterator[_HeldSend]:
        """Write a line before and after each send; with `held`, hold the first, then fail it."""
        send, trace, hold = PlainProvider.send, self, _HeldSend()
        holds = [hold] if held else []

        def sends(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's)
            trace.run_id = attempt.run_id
            trace.log()
            run = provider.transport.run

            def loses(*command: Any, **options: Any) -> Completed:  # noqa: ANN401 (run's own)
                completed = run(*command, **options)
                if holds and (Path(attempt.folder) / "state").exists():  # just marked sent
                    trace.log()
                    holds.pop().wait()
                    raise CommandTimeoutError(("send",), 0)
                return completed

            # the send fails in its own code, which removes its folder
            with mock.patch.object(provider.transport, "run", loses):
                send(provider, attempt, *args)
            trace.log()

        delay = mock.patch.object(jobs_module, "SEND_RETRY_DELAY_S", 0.01)
        with delay, mock.patch.object(PlainProvider, "send", sends):
            try:
                yield hold
            finally:
                hold.release.set()

    def start(
        self, meanwhile: Optional[Callable[[], None]] = None, *, fails: bool = False
    ) -> object:
        """Start the run on the laptop, and return the outcome of its job.

        With `meanwhile`, the laptop sleeps once its run is sent, and loses the answer: the
        other computer acts before its next try. The caller checks the error of a job that
        `fails`, or that has `meanwhile`; any other error is raised.
        """
        request = RunRequest(
            machine="machine",
            environment="any",
            command=Command("sh", ("-c", UNTIL_END)),
            input_folder=LocalPath(str(self.laptop.folder)),
            keep_on_machine=not self.retrieves,
        )
        with self._sends(held=meanwhile is not None) as hold:
            job = self.laptop.jobs.run(request)
            if meanwhile is not None:
                self.laptop.main_view.jobs.wait(DEADLINE_S, until=hold.arrived.is_set)
                meanwhile()
                hold.release.set()
            outcome = self.laptop.outcome(job)
        if meanwhile is None and not fails and isinstance(outcome, Exception):
            raise outcome
        self.log()
        return outcome

    def retry(self, computer: Computer, *, fails: str = "") -> None:
        """Try the run again on `computer`; with `fails`, check that it fails for this reason."""
        with self._sends():
            job = computer.jobs.retry(self.run_id, Resources())
            if fails:
                expect(computer.outcome(job), fails)
            else:
                computer.done(job)
        self.log()

    def open(self, computer: Computer) -> None:
        """Open the study again on `computer`, which follows its run."""
        computer.jobs.follow([self.run_id])
        computer.main_view.jobs.wait(DEADLINE_S)
        self.log()

    def check(self, computer: Computer) -> None:
        """Read the run's state on `computer`, as its service does."""
        computer.checks.check(computer.records)
        self.log()

    def take_over(self, computer: Computer) -> None:
        """Take the run over on `computer`, from its Machines screen."""
        stored = computer.provider.stored_runs().runs[0]
        computer.done(computer.jobs.take_over(stored, computer.folder))
        self.log()

    def cancel(self, computer: Computer) -> None:
        """Cancel the last attempt on `computer`."""
        computer.done(computer.jobs.cancel(self.run_id))
        self.log()

    def remove(self, computer: Computer) -> None:
        """Remove the run from the machine on `computer`."""
        computer.done(computer.jobs.remove(computer.provider.stored_runs().runs[:1]))
        self.log()

    def abandon(self, computer: Computer) -> None:
        """Stop following the run on `computer`, whose machine doesn't answer."""
        computer.jobs.abandon(self.run_id)
        self.log()

    def follow_again(self, computer: Computer) -> None:
        """Follow the abandoned run again on `computer`."""
        computer.done(computer.jobs.follow_again(self.run_id))
        self.log()

    def end(self, number: int = 1) -> None:
        """Let the attempt's command end, and wait until its folder says so."""
        folder = self.folder(number)
        (folder / "end").touch()
        self.laptop.provider.wait(
            self.laptop.records.attempt(self.run_id, number).ref, poll=0.05, timeout=DEADLINE_S
        )
        self.log()

    def retrieved(self, computer: Computer, number: int = 1) -> None:
        """Wait until the app has retrieved the attempt, and removed its folder."""
        computer.main_view.jobs.wait(
            DEADLINE_S,
            until=lambda: transfer_name(computer.records.attempt(self.run_id, number)) == "cleared",
        )
        self.log()

    def stop(self) -> None:
        """Close the two apps, and end what a failed trace left."""
        with contextlib.ExitStack() as stack:  # each is done, also when one before fails
            stack.callback(self._kill)
            for computer in (self.laptop, self.session, self.desk):
                stack.callback(computer.close)

    def _kill(self) -> None:
        for pid in self.workspace.glob("*/pid"):
            subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


def expect(outcome: object, reason: str) -> None:
    """Check that a send failed for `reason`: a spec would allow another end too."""
    if not isinstance(outcome, Exception) or reason not in str(outcome):
        msg = f"the send ended with {outcome!r}, not {reason!r}"
        raise RuntimeError(msg)


def _sent_and_retrieved(trace: Trace) -> None:
    """End a run on the computer that started it, which retrieves and removes it."""
    trace.start()
    trace.end()
    trace.check(trace.laptop)
    trace.retrieved(trace.laptop)


def _taken_over(trace: Trace) -> None:
    """Take the run over on the desk as it computes: the laptop lets it go."""
    trace.start()
    trace.take_over(trace.desk)
    trace.check(trace.laptop)
    trace.end()
    trace.check(trace.desk)
    trace.retrieved(trace.desk)


def _removed_elsewhere_during_its_send(trace: Trace) -> None:
    """Take over, cancel and remove the run on the desk while the laptop sleeps in its send."""

    def meanwhile() -> None:
        trace.take_over(trace.desk)
        trace.cancel(trace.desk)
        trace.remove(trace.desk)

    expect(trace.start(meanwhile), "isn't sent again")


def _taken_over_during_its_send(trace: Trace) -> None:
    """Take the run over on the desk while the laptop sleeps in its send: its folder stays."""
    expect(trace.start(lambda: trace.take_over(trace.desk)), "desk holds the run")
    trace.cancel(trace.desk)
    trace.remove(trace.desk)


def _taken_back_during_its_send(trace: Trace) -> None:
    """Take the run over on the desk, then in another session of the laptop, during its send."""

    def meanwhile() -> None:
        trace.take_over(trace.desk)
        trace.take_over(trace.session)

    expect(trace.start(meanwhile), "No answer after")
    trace.cancel(trace.session)
    trace.remove(trace.session)


def _abandoned_then_followed_again(trace: Trace) -> None:
    """Abandon the run as it computes, then follow it to its end."""
    trace.start()
    trace.abandon(trace.laptop)
    trace.follow_again(trace.laptop)
    trace.end()
    trace.check(trace.laptop)
    trace.retrieved(trace.laptop)


def _launched_as_the_app_stops(trace: Trace) -> None:
    """Launch the run, whose app stops before it records so; abandon it, then follow it again."""
    launch = PlainProvider.launch

    def stops(provider: PlainProvider, attempt: Attempt) -> None:
        trace.log()
        launch(provider, attempt)
        msg = "the app stops"
        raise RuntimeError(msg)

    with mock.patch.object(PlainProvider, "launch", stops):
        expect(trace.start(fails=True), "the app stops")
    trace.abandon(trace.laptop)
    trace.follow_again(trace.laptop)
    trace.end()
    trace.check(trace.laptop)
    trace.retrieved(trace.laptop)


def _stopped_before_its_launch(trace: Trace) -> None:
    """Stop the app once the run is sent; abandon it, then follow it again: a check launches it."""
    with mock.patch.object(PlainProvider, "launch", side_effect=RuntimeError("the app stops")):
        expect(trace.start(fails=True), "the app stops")
    trace.abandon(trace.laptop)
    trace.follow_again(trace.laptop)
    trace.check(trace.laptop)
    trace.end()
    trace.check(trace.laptop)
    trace.retrieved(trace.laptop)


def _opened_after_a_stop_before_its_launch(trace: Trace) -> None:
    """Stop the app once the run is sent, then open the study again: a check launches the run."""
    with mock.patch.object(PlainProvider, "launch", side_effect=RuntimeError("the app stops")):
        expect(trace.start(fails=True), "the app stops")
    trace.open(trace.laptop)
    trace.check(trace.laptop)
    trace.end()
    trace.check(trace.laptop)
    trace.retrieved(trace.laptop)


def write_traces(
    folder: Path,
    lives: Sequence[Callable[[Trace], None]],
    *,
    attempts: int,
    retrieves: bool = True,
) -> list[Path]:
    """Write in `folder` the trace of each of `lives`, and return their files."""
    # ComposeUI logs the error of each job that fails: here, those that a trace expects
    logging.getLogger("COMPOSEUI").setLevel(logging.CRITICAL)
    files = []
    for steps in lives:
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home:
            trace = Trace(home, attempts, retrieves=retrieves)
            try:
                steps(trace)
            finally:
                trace.stop()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files


def record(folder: Path) -> list[Path]:
    """Write each trace of one attempt in `folder`, and return their files."""
    lives = (
        _sent_and_retrieved,
        _taken_over,
        _removed_elsewhere_during_its_send,
        _taken_over_during_its_send,
        _taken_back_during_its_send,
        _abandoned_then_followed_again,
        _launched_as_the_app_stops,
        _stopped_before_its_launch,
        _opened_after_a_stop_before_its_launch,
    )
    return write_traces(folder, lives, attempts=1)

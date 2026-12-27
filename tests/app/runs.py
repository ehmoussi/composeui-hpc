"""The app of the tests: a main view that no toolkit shows, its ``RunJobs``, and the fake solver.

Each test runs the fake solver of ``examples/`` for real, detached: on this computer, or over
the fake ``ssh``.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import sys
import threading
import time
import weakref
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Union

import attrs
from composeui.core.services import running_services
from composeui.core.view import MainView
from typing_extensions import override

from composeui_hpc.app import RunChecks, RunJobs, RunRecords
from composeui_hpc.runner.model import (
    Command,
    EarlierInput,
    ExecutionState,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
    RunState,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from composeui.core.jobs import Job
    from composeui.core.renderer import Renderer
    from composeui.core.services import Service

    from composeui_hpc.app import RunRecord, RunRecordTable
    from composeui_hpc.app.checks import Round
    from composeui_hpc.runner.model import Attempt
    from composeui_hpc.runner.providers import Provider
    from composeui_hpc.runner.transfers import FileList

SOLVER = Path(__file__).resolve().parents[2] / "examples" / "solver.py"
DEADLINE_S = 30
GATE = "release"  # the file in the run folder that lets a held solver end
#: the file of each test's records, for the service of their checks
RECORDS_FILES: weakref.WeakKeyDictionary[RunRecordTable, Path] = weakref.WeakKeyDictionary()
#: what closes each test's records, as an app's stop does
RECORDS_CLOSES: weakref.WeakKeyDictionary[RunRecordTable, Callable[[], None]] = (
    weakref.WeakKeyDictionary()
)
_RUNNING: list[contextlib.ExitStack] = []


class _StopsLate(logging.Handler):
    """Keep ComposeUI's warnings of a service, or of its jobs, still running after their stop."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if "still run after the stop" in message or "doesn't stop" in message:
            self.messages.append(message)


def plain(provider: Provider) -> PlainProvider:
    """Return ``provider``, which runs ``run.sh`` through a transport, as each machine here."""
    assert isinstance(provider, PlainProvider)
    return provider


@contextlib.contextmanager
def stopped_in_time() -> Generator[None, None, None]:
    """Fail when a service that the block stops, or one of its jobs, still runs after the stop.

    ComposeUI waits about 6 seconds for them, then only logs a warning: a round of the checks
    could then reach the machine after the test removed it.
    """
    late = _StopsLate()
    logger = logging.getLogger("COMPOSEUI")
    logger.addHandler(late)
    try:
        yield
    finally:
        logger.removeHandler(late)
    assert not late.messages, late.messages


@contextlib.contextmanager
def services_of_the_test() -> Generator[None, None, None]:
    """Run the services that the test starts with ``run_service``, until its end."""
    with stopped_in_time(), contextlib.ExitStack() as stack:
        _RUNNING.append(stack)
        try:
            yield
        finally:
            _RUNNING.pop()


def run_service(service: Service[Any]) -> None:
    """Run ``service`` until the end of the test, as the app's ``run`` does."""
    _RUNNING[-1].enter_context(running_services(service))


#: seconds of each turn of ``stop_apps``: a turn's wait can hand over a change of the records
_STOP_TURN_S = 1.0
#: the main views of the test's apps, whose jobs end before the records close
_MAIN_VIEWS: list[MainView] = []


def follow_records(main_view: MainView) -> None:
    """Note that the jobs of ``main_view`` follow the test's records, until ``stop_apps``."""
    _MAIN_VIEWS.append(main_view)


def stop_apps() -> None:
    """End the jobs of the test's apps, then their services, as Close does.

    Call it before the test's machine goes: a round of the checks could launch a run after.
    The end of the services waits a few seconds for the threads of their jobs, such as a round
    that goes on: ``stopped_in_time`` fails the test when they still run.
    """
    while _MAIN_VIEWS:
        end_jobs(_MAIN_VIEWS.pop())
    if _RUNNING:
        _RUNNING[-1].close()


def end_jobs(main_view: MainView) -> None:
    """Cancel the jobs of ``main_view``, and wait for their results, then for their threads.

    A canceled job goes on until it next looks whether it was canceled, such as at the end of an
    ``ssh`` command: it could still book cores, launch a run, or read the machine's folder.
    """
    deadline = time.monotonic() + DEADLINE_S
    # ``Jobs.wait`` refuses a main view with a renderer, such as a test's web page: its jobs'
    # threads take the results. Without one, a change of the records that the wait hands over can
    # start a look again: cancel it each time
    while main_view.renderer is None:
        main_view.jobs.cancel()
        try:
            main_view.jobs.wait(_STOP_TURN_S)
            break
        except TimeoutError:
            if time.monotonic() > deadline:
                raise
    renderer = main_view.renderer
    while True:
        if renderer is not None:  # as a request, under the page's lock: a job can end meanwhile
            # in a thread: a job stuck under that lock would hold this one for ever
            canceled: Future[None] = Future()
            threading.Thread(
                target=_cancel_on_the_page, args=(renderer, main_view, canceled), daemon=True
            ).start()
            # raises what the cancel raised, or ``TimeoutError`` when a job never lets the page go
            canceled.result(max(0.0, deadline - time.monotonic()))
        if not main_view.jobs.has_workers:
            break
        assert time.monotonic() < deadline, "a job's thread didn't end"
        time.sleep(0.01)


def _cancel_on_the_page(
    renderer: Renderer[Any, Any], main_view: MainView, canceled: Future[None]
) -> None:
    """Cancel the jobs of ``main_view`` as a request does, and give ``canceled`` the outcome."""
    try:
        renderer.call_on_main_thread(main_view.jobs.cancel)
    except Exception as error:  # noqa: BLE001 (the test's thread raises it)
        canceled.set_exception(error)
    else:
        canceled.set_result(None)


def close_records(records: RunRecordTable) -> None:
    """Close ``records``, as the app's stop does: its ``RunJobs`` hears of no change since."""
    RECORDS_CLOSES[records]()


def update_records(records: RunRecordTable) -> None:
    """Bring the file of ``records`` to a later version, as an updated app does in its process.

    Its tables stay as they are: this version would read them all, and write in them.
    """
    with contextlib.closing(sqlite3.connect(RECORDS_FILES[records], timeout=DEADLINE_S)) as db:
        db.execute(f"PRAGMA user_version = {RunRecords.schema_version + 1}")


class CountedChecks(RunChecks):
    """The checks of a test's app, which keep what each round of the service did."""

    def __init__(
        self,
        records: RunRecordTable,
        machines: Callable[[], Sequence[Machine]],
        *,
        computer: Optional[str],
        remote_log: Optional[Callable[[Attempt], Path]],
    ) -> None:
        """Check the runs of ``records`` every 50 ms."""
        super().__init__(
            RECORDS_FILES[records],
            machines,
            every=0.05,
            computer=computer,
            remote_log=remote_log,
        )
        self._rounds_lock = threading.Lock()
        self._rounds: list[Round] = []
        self._errors: list[Exception] = []

    @property
    def rounds(self) -> tuple[Round, ...]:
        """Return the rounds that have ended, in their order."""
        with self._rounds_lock:
            return tuple(self._rounds)

    @property
    def errors(self) -> tuple[Exception, ...]:
        """Return the errors that the rounds raised, such as a machine that didn't answer."""
        with self._rounds_lock:
            return tuple(self._errors)

    def stopped(self) -> bool:
        """Return whether the last round read no run going on: the service stops after it.

        A round that starts later, such as for a run launched since, comes after it.
        """
        rounds = self.rounds
        return len(rounds) > 0 and rounds[-1].going_on == 0

    @override
    def read_states(
        self, records: RunRecordTable, machine: str, taken_over: Callable[[Attempt], None]
    ) -> Round:
        try:
            checked = super().read_states(records, machine, taken_over)
        except Exception as error:
            with self._rounds_lock:
                self._errors.append(error)
            raise
        with self._rounds_lock:
            self._rounds.append(checked)
        return checked


def run_checks(
    records: RunRecordTable,
    machines: Callable[[], Sequence[Machine]],
    *,
    computer: Optional[str] = "laptop",
    remote_log: Optional[Callable[[Attempt], Path]] = None,
) -> CountedChecks:
    """Return the checks of ``records``, every 50 ms, their service running until the end."""
    checks = CountedChecks(records, machines, computer=computer, remote_log=remote_log)
    run_service(checks.service)
    return checks


class App:
    """A main view that no toolkit shows, its ``RunJobs``, and the run IDs of its study."""

    def __init__(  # noqa: PLR0913 (each setting is a keyword argument with a default)
        self,
        records: RunRecordTable,
        machine: Machine,
        main_view: Optional[MainView] = None,
        *,
        computer: str = "laptop",
        case: Optional[Path] = None,
        results: str = "results",
        remote_log: Optional[Callable[[Attempt], Path]] = None,
        checks: Optional[CountedChecks] = None,
    ) -> None:
        """Start and follow the runs of ``machine`` in ``records``, checked every 50 ms.

        ``computer`` names the computer that the app runs on. ``case`` is the input folder of
        the runs that ``run`` starts: their results go to its folder ``results``. ``checks``
        are those of another session of the same app: by default, the app has its own.
        """
        self.records = records
        self.machine = machine
        self.case = case
        self.main_view = MainView() if main_view is None else main_view
        self.study: list[str] = []
        #: the name and the transfer state of each attempt that ``transfer_ended`` was called for
        self.ended: list[tuple[str, TransferState]] = []
        #: called after each ``transfer_ended``, in its job's thread: a test can hold it there
        self.on_ended: Callable[[RunRecord], None] = lambda _: None
        if checks is None:
            checks = run_checks(
                records, lambda: [self.machine], computer=computer, remote_log=remote_log
            )
        #: the checks of the app, which its service runs
        self.checks = checks
        self._results = results
        self._jobs: Optional[RunJobs] = None

    @property
    def jobs(self) -> RunJobs:
        """Return the app's ``RunJobs``, built at the first use unless the test gave its own.

        A ``RunJobs`` follows the records as it is built: a test that gives its own leaves
        none other in the main view.
        """
        if self._jobs is None:
            follow_records(self.main_view)
            self._jobs = RunJobs(
                self.main_view,
                self.records,
                self.checks,
                self.study.append,
                retry_delay=0.01,
                results=self._results,
                transfer_ended=self._transfer_ended,
            )
        return self._jobs

    @jobs.setter
    def jobs(self, jobs: RunJobs) -> None:
        follow_records(self.main_view)
        self._jobs = jobs

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the jobs' results to the main thread until ``until()`` is true."""
        self.main_view.jobs.wait(DEADLINE_S, until=until)

    def checked(self) -> frozenset[str]:
        """Return the machines that the service checks, once it has read the records' changes."""
        found: list[frozenset[str]] = []
        self.main_view.jobs.start(_checked, self.checks).finished.connect(found.append)
        self.wait(lambda: bool(found))
        return found[0]

    def wait_unchecked(self, machine: str) -> None:
        """Wait until a round reads none of the machine's runs going on, and the checks stop."""
        self.wait(self.checks.stopped)
        deadline = time.monotonic() + DEADLINE_S
        while machine in self.checked():
            assert time.monotonic() < deadline, f"the service still checks {machine}"

    def wait_checked(self, machine: str) -> None:
        """Wait until the service checks the machine, such as for a run just followed again."""
        deadline = time.monotonic() + DEADLINE_S
        while machine not in self.checked():
            assert time.monotonic() < deadline, f"the service doesn't check {machine}"

    def _transfer_ended(self, record: RunRecord) -> None:
        self.ended.append((record.attempt.name, record.transfer))
        self.on_ended(record)

    def run(
        self,
        *solver_args: str,
        inputs: Union[FileList, None] = None,
        threads: int = 1,
        earlier_inputs: tuple[EarlierInput, ...] = (),
        keep_on_machine: bool = False,
        allowed_cores: Optional[tuple[int, ...]] = None,
    ) -> str:
        """Start the solver, wait for the start's outcome, and return the run's ID."""
        folder = None if self.case is None else LocalPath(str(self.case))
        started = attrs.evolve(
            request(
                *solver_args, threads=threads, input_folder=folder, allowed_cores=allowed_cores
            ),
            earlier_inputs=earlier_inputs,
            keep_on_machine=keep_on_machine,
        )
        run_id = self.outcome(self.jobs.run(started, inputs))
        assert isinstance(run_id, str), run_id
        return run_id

    def outcome(self, job: Optional[Job[Any, Any]]) -> object:
        """Wait for the job's end; return its result, or the error it failed with."""
        assert job is not None
        outcome: list[object] = []
        job.finished.connect(outcome.append)
        job.failed.connect(outcome.append)
        self.wait(lambda: bool(outcome))
        return outcome[0]

    def wait_for(self, run_id: str, *wanted: ExecutionState) -> RunState:
        """Wait until the run's recorded execution state is one of ``wanted``, and return it."""

        def reached() -> bool:
            execution = self.records.get(run_id).execution
            return execution is not None and execution.execution in wanted

        self.wait(reached)
        execution = self.records.get(run_id).execution
        assert execution is not None
        return execution

    def wait_for_transfer(self, run_id: str, *wanted: TransferState) -> RunRecord:
        """Wait until the run's recorded transfer state is one of ``wanted``; return the record."""
        self.wait(lambda: self.records.get(run_id).transfer in wanted)
        return self.records.get(run_id)

    def folder(self, run_id: str) -> Path:
        """Return the run's folder: the fake machine shares this file system."""
        return Path(self.records.get(run_id).attempt.folder.as_posix())


def request(
    *solver_args: str,
    machine: str = "server",
    threads: int = 1,
    input_folder: Optional[LocalPath] = None,
    allowed_cores: Optional[tuple[int, ...]] = None,
) -> RunRequest:
    """Return a request of the fake solver with ``solver_args``.

    Without ``input_folder``, the run's input folder doesn't exist: its results aren't
    retrieved (``destination_missing``).
    """
    return RunRequest(
        machine=machine,
        environment="dev",
        command=Command(sys.executable, (str(SOLVER), *solver_args)),
        input_folder=input_folder or LocalPath("/home/user/case"),
        resources=Resources(threads=threads, allowed_cores=allowed_cores),
    )


def _checked(job: Job[frozenset[str], None], checks: RunChecks) -> frozenset[str]:
    """Return the machines that the service of ``checks`` checks; in a job."""
    # the service tells no one what it checks: the test reads its tasks
    return checks.service.call(
        job,
        lambda checker: frozenset(
            name
            for name, task in checker._tasks.items()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            if task.is_repeating
        ),
    )

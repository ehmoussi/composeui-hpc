"""The ComposeUI jobs that start an app's runs, follow them, and find them again after Open."""

from __future__ import annotations

import codecs
import contextlib
import threading
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Optional, Union

import attrs
from typing_extensions import assert_never

from composeui_hpc.app.records import RunIdTakenError
from composeui_hpc.runner.bookings import BookingError
from composeui_hpc.runner.check import check_machine
from composeui_hpc.runner.machines import MachinesError, transport_for
from composeui_hpc.runner.model import (
    ConnectionState,
    ExecutionState,
    Run,
    RunRef,
    RunState,
    TransferState,
)
from composeui_hpc.runner.providers.base import (
    ProviderError,
    RequestRefusedError,
    WaitingForCoresError,
)
from composeui_hpc.runner.providers.plain import PlainProvider
from composeui_hpc.runner.serialization import UnreadableError
from composeui_hpc.runner.transport.errors import TransportError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from composeui.core.jobs import Job, Task
    from composeui.core.view import MainView

    from composeui_hpc.app.records import RunRecord, RunRecordTable
    from composeui_hpc.runner.check import CheckResult
    from composeui_hpc.runner.hooks import CheckHooks
    from composeui_hpc.runner.model import Attempt, Machine, RunRequest
    from composeui_hpc.runner.providers.base import StoredRun, StoredRuns
    from composeui_hpc.runner.transfers import FileList

__all__ = [
    "LogConnection",
    "LogEvent",
    "LogStream",
    "LogText",
    "RunJobs",
    "can_cancel",
    "check_connection",
    "read_stored_runs",
    "stream_log",
]

#: a send that the connection drops is tried again from the start, this many times (§11)
SEND_RETRIES = 3
#: seconds before the first retry of a send; each retry waits twice as long as the one before
SEND_RETRY_DELAY_S = 2.0
#: how many new run IDs a start draws when the one it drew is recorded already
_NEW_IDS = 3
#: seconds before a log stream that stopped starts again; each try in a row waits twice as
#: long as the one before, up to ``LOG_RETRY_MAX_S``
LOG_RETRY_DELAY_S = 1.0
LOG_RETRY_MAX_S = 30.0
#: a log stream that stops this many times in a row, with nothing new, while its machine
#: answers and its run goes on, gives up with the stream's errors
LOG_FAILURES = 3
#: the characters of a log stream's errors kept for the message of its failure
_LOG_ERRORS_KEPT = 2000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _launch_cut(transfer: TransferState) -> bool:
    """Return whether a run in ``transfer``, never read on its machine, may have started there."""
    if transfer is TransferState.sent:
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
    ):
        return False
    assert_never(transfer)


def _waits(execution: ExecutionState) -> bool:
    """Return whether a run in ``execution`` waits for its app to launch it."""
    if execution is ExecutionState.waiting_for_cores:
        return True
    if (
        execution is ExecutionState.submitting
        or execution is ExecutionState.unknown
        or execution is ExecutionState.pending
        or execution is ExecutionState.running
        or execution is ExecutionState.completed
        or execution is ExecutionState.failed
        or execution is ExecutionState.canceled
        or execution is ExecutionState.timeout
        or execution is ExecutionState.out_of_memory
        or execution is ExecutionState.machine_stopped
    ):
        return False
    assert_never(execution)


def can_cancel(record: RunRecord) -> bool:
    """Return whether the run of ``record`` can be canceled: it is sent and hasn't ended.

    A run being sent can't: its send ends first.
    """
    return record.execution is not None and not record.execution.execution.ended


@attrs.frozen
class LogText:
    """A piece of a run's log, as it came, decoded from UTF-8."""

    text: str


@attrs.frozen
class LogConnection:
    """The log stream's connection: ``reconnecting`` while it can't reach the machine.

    ``connected`` comes once it reaches the machine again.
    """

    state: ConnectionState


#: what a log stream reports, in order: its text, and the changes of its connection
LogEvent = Union[LogText, LogConnection]


@attrs.frozen
class LogStream:
    """The stream of one run's log: its provider and where the run is. ``stream_log`` runs it."""

    provider: PlainProvider
    ref: RunRef
    #: seconds before the first new try of a stream that stopped
    retry_delay: float = LOG_RETRY_DELAY_S


def stream_log(job: Job[None, LogEvent], stream: LogStream) -> None:
    """Report the run's log as it comes, until the run ends: the function of a job.

    A stream that stops goes on from the byte it reached. While the machine doesn't answer,
    it reports ``reconnecting`` and tries again, every 30 s at most: the run's state stays
    as it is. Raise ``ProviderError`` when the stream stops ``LOG_FAILURES`` times in a row
    with nothing new while the run goes on, with the stream's errors.
    """
    _LogFollower(job, stream).run()


class _LogFollower:
    """The state of one log stream across its tries: the bytes received, the connection."""

    def __init__(self, job: Job[None, LogEvent], stream: LogStream) -> None:
        self._job = job
        self._stream = stream
        # the stream's bytes come as Latin-1, a character per byte, so that the offset counts
        # bytes; this decoder keeps a character whose bytes come in two pieces, across tries
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._offset = 0
        self._errors: list[str] = []
        self._delay = stream.retry_delay
        self._failures = 0
        self._reconnecting = False

    def run(self) -> None:
        while self._follow():
            if not self._job.sleep(self._delay):
                return
            self._delay = min(self._delay * 2, LOG_RETRY_MAX_S)
        self._connected()
        self._report(b"", final=True)

    def _follow(self) -> bool:
        """Stream the log until it stops; return whether to wait and try again.

        A stream ends with 0 for a run not started yet too: only the state tells the end. The
        rest of an ended run's log, cut by a drop, is read at once.
        """
        again, ended = True, False
        while again:
            self._errors.clear()
            start = self._offset
            code = self._job.run_process(
                self._stream.provider.follow_log(self._stream.ref, self._offset),
                on_output=self._output,
                on_errors=self._errors.append,
                encoding="latin-1",
            )
            got_more = self._offset > start
            if got_more:
                self._delay, self._failures = self._stream.retry_delay, 0
            ended = self._ended(stream_failed=code != 0)
            # a run canceled before it started has no log: its stream fails with nothing new
            again = ended and code != 0 and got_more
        return not ended

    def _ended(self, *, stream_failed: bool) -> bool:
        """Read the run's state after the stream stopped; return whether the run has ended.

        A failed stream counts as a failure while the run hasn't ended.
        """
        ref = self._stream.ref
        try:
            state = self._stream.provider.states([ref]).get(ref)
        except (TransportError, ProviderError):
            if not self._reconnecting:
                self._reconnecting = True
                self._job.report_progress(LogConnection(ConnectionState.reconnecting))
            return False
        self._connected()
        if state is not None and state.execution.ended:
            return True
        if stream_failed:
            self._failures += 1
            if self._failures == LOG_FAILURES:
                reason = "".join(self._errors).strip()[-_LOG_ERRORS_KEPT:]
                msg = f"The log of the run in {ref.folder} can't be followed: {reason}"
                raise ProviderError(msg)
        return False

    def _connected(self) -> None:
        if self._reconnecting:
            self._reconnecting = False
            self._job.report_progress(LogConnection(ConnectionState.connected))

    def _output(self, text: str) -> None:
        self._connected()  # the log comes again: the machine answers
        self._offset += len(text)
        self._report(text.encode("latin-1"))

    def _report(self, data: bytes, *, final: bool = False) -> None:
        text = self._decoder.decode(data, final=final)
        if text:
            self._job.report_progress(LogText(text))


def check_connection(
    job: Job[tuple[CheckResult, ...], CheckResult],
    machine: Machine,
    hooks: Optional[CheckHooks] = None,
) -> tuple[CheckResult, ...]:
    """Run Test connection on ``machine``, and report each step's result as it ends.

    The function of a job. Return the results: the last one is ``ready`` when every step
    passed. A cancel stops the checks once the step that runs has ended. Raise
    ``MachinesError`` for a machine that this version can't reach, such as a WSL machine.
    """
    results: list[CheckResult] = []
    for result in check_machine(machine, transport_for(machine), hooks):
        job.raise_if_canceled()
        results.append(result)
        job.report_progress(result)
    return tuple(results)


def read_stored_runs(job: Job[StoredRuns, None], provider: PlainProvider) -> StoredRuns:
    """Return the run folders of the provider's machine: the function of a job.

    A read canceled meanwhile raises ``JobCanceledError``, whatever its outcome: its machine
    may no longer be the one shown.
    """
    try:
        return provider.stored_runs()
    finally:
        job.raise_if_canceled()


def _try_launch(provider: PlainProvider, attempt: Attempt) -> Optional[Exception]:
    """Launch a waiting run; return why it can't start, or ``None`` when it starts or waits."""
    try:
        provider.launch(attempt)
    except WaitingForCoresError:
        return None
    except (ProviderError, BookingError) as error:
        return error
    return None


def _interrupted(transfer: TransferState) -> bool:
    """Return whether a run in ``transfer`` was being sent when its app stopped."""
    if transfer is TransferState.waiting_to_send or transfer is TransferState.sending:
        return True
    if (
        transfer is TransferState.sent
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
    ):
        return False
    assert_never(transfer)


class RunJobs:
    """The jobs of a main view that start its runs, check them, and find them again after Open.

    ``machines`` gives the machines as they are now, such as from ``machines.json``.
    ``add_to_study`` adds a run's ID to the study, once the run is recorded and before
    anything is sent. It is called in a job's thread: write to a ComposeUI database there,
    never to a view. Build it on the main thread, once the main view is built.
    """

    def __init__(  # noqa: PLR0913 (each setting is a keyword argument with a default)
        self,
        main_view: MainView,
        records: RunRecordTable,
        machines: Callable[[], Sequence[Machine]],
        add_to_study: Callable[[str], None],
        *,
        computer: Optional[str] = None,
        every: float = 30.0,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """Start and follow runs with the jobs of ``main_view``, recorded in ``records``."""
        self._main_view = main_view
        self._records = records
        self._machines = machines
        self._add_to_study = add_to_study
        self._computer = computer
        self._every = every
        self._clock = clock
        #: the run that a click on Run starts: one at a time, a second click does nothing.
        #: Its result is the run's ID; its progress, the bytes of the inputs sent so far
        self.starting: Task[str, [RunRequest, Optional[FileList]], int] = main_view.jobs.task(
            self._start
        )
        self.starting.finished.connect(self._started)
        #: the checking task of each machine, by its name, while it has runs that go on
        self.checks: dict[str, Task[int, [str], None]] = {}
        # the runs that a job of this process sends or launches now, with their machines:
        # Open leaves them alone, and their machine's check goes on for them
        self._sending: dict[str, str] = {}
        self._sending_lock = threading.Lock()
        # the runs that a job of this process cancels now: a second cancel waits for the first
        self._canceling: set[str] = set()
        self._canceling_lock = threading.Lock()

    def run(self, request: RunRequest, inputs: Optional[FileList] = None) -> bool:
        """Start a run of ``request`` with its ``inputs``; return False if a start goes on."""
        return self.starting.start(request, inputs)

    def cancel(self, run_id: str) -> Optional[Job[None, None]]:
        """Cancel the run ``run_id`` in a job, and record the state it ended in; on the main thread.

        Return the job, or ``None`` while a cancel of the run goes on. Raise
        ``RequestRefusedError`` for a run that ``can_cancel`` refuses. A cancel that the
        connection cuts fails, and leaves the run's state as it was.
        """
        record = self._records.get(run_id)
        if not can_cancel(record):
            msg = f"The run {run_id} can't be canceled: it is being sent, or it has ended."
            raise RequestRefusedError(msg)
        with self._canceling_lock:
            if run_id in self._canceling:
                return None
            self._canceling.add(run_id)
        return self._main_view.jobs.start(self._cancel, record)

    def remove(self, runs: Sequence[StoredRun]) -> Job[None, None]:
        """Remove the folders of ``runs`` from their machines in a job; on the main thread.

        A run recorded here gets the transfer state ``removed``. A run that its machine
        refuses to remove, as one that goes on or that another computer holds, is left as it
        is, and the others are removed: the job then fails with the first refusal. A
        machine that doesn't answer fails the job at once.
        """
        return self._main_view.jobs.start(self._remove, tuple(runs))

    def take_over(self, run: StoredRun) -> Job[str, None]:
        """Make this computer hold ``run`` in a job, record it, and follow it; on the main thread.

        The job's result is the run's ID, added to the study. A run that this computer
        recorded before, such as one it started, keeps its record. Its machine's checking
        task then follows it.
        """
        job = self._main_view.jobs.start(self._take_over, run)
        job.finished.connect(self._started)
        return job

    def log(self, run_id: str) -> LogStream:
        """Return the stream of the run's log, for ``stream_log``.

        Raise ``KeyError`` for a run that isn't recorded, and ``RequestRefusedError`` when its
        machine is no longer in the list of machines.
        """
        record = self._records.get(run_id)
        return LogStream(self.provider(record.run.request.machine), record.ref)

    def follow(self, run_ids: Iterable[str]) -> None:
        """Follow the study's runs again, such as after Open: call it on the main thread.

        The runs that go on are checked again, each machine's in one task. A run whose send
        the app's stop cut is marked failed, and its folder is removed from the machine.
        """
        interrupted: list[RunRecord] = []
        machines: set[str] = set()
        for run_id in run_ids:
            try:
                record = self._records.get(run_id)
            except KeyError:
                continue  # a study from another computer: its runs aren't recorded here
            machine = record.run.request.machine
            with self._sending_lock:
                if run_id in self._sending:
                    # Open dropped its start's outcome: check its machine from here
                    machines.add(machine)
                    continue
            if _interrupted(record.transfer):
                interrupted.append(record)
                continue
            if record.execution is not None and record.execution.execution.ended:
                continue
            if record.execution is None:
                if not _launch_cut(record.transfer):
                    continue  # a send that failed: run.sh never started
                # sent, and its launch cut: whether run.sh started, only the folder knows
                self._records.observe(run_id, RunState(ExecutionState.unknown, self._clock()))
            machines.add(machine)
        for machine in sorted(machines):
            self._check(machine)
        if interrupted:
            self._main_view.jobs.start(self._abandon, tuple(interrupted))

    def provider(self, name: str) -> PlainProvider:
        """Return the provider of the machine ``name``, which acts as this app's computer.

        Raise ``RequestRefusedError`` when the machine is no longer in the list of machines,
        and ``MachinesError`` for one that this version can't reach.
        """
        machine = next((machine for machine in self._machines() if machine.name == name), None)
        if machine is None:
            msg = f"The machine {name} is no longer in the list of machines."
            raise RequestRefusedError(msg)
        return PlainProvider(
            machine, transport_for(machine), computer=self._computer, clock=self._clock
        )

    def _start(self, job: Job[str, int], request: RunRequest, inputs: Optional[FileList]) -> str:
        """Check, record, send and launch a run, in a job's thread; return its ID."""
        provider = self.provider(request.machine)
        provider.check(request)
        # a machine that doesn't answer refuses the run before it is recorded (§13)
        provider.transport.run(["true"], timeout=provider.timeout)
        attempt = self._record(provider, request)
        run_id = attempt.run_id
        with self._sending_lock:
            self._sending[run_id] = request.machine
        try:
            try:
                self._add_to_study(run_id)
            except Exception as error:
                self._fail_send(run_id, error)
                raise
            self._send(job, provider, attempt, inputs)
            self._launch(provider, attempt)
        finally:
            with self._sending_lock:
                del self._sending[run_id]
        return run_id

    def _record(self, provider: PlainProvider, request: RunRequest) -> Attempt:
        """Record a new run of ``request``, with a new ID while the one drawn is taken."""
        for retry in range(_NEW_IDS):  # pragma: no branch (it returns or raises)
            attempt = provider.new_attempt(request)
            run = Run(id=attempt.run_id, request=request, computer=provider.computer)
            try:
                self._records.add(run, attempt, self._clock())
            except RunIdTakenError:
                if retry == _NEW_IDS - 1:  # pragma: no cover (32 random bits, taken 3 times)
                    raise
            else:
                return attempt
        raise AssertionError  # pragma: no cover (the loop returns or raises)

    def _launch(self, provider: PlainProvider, attempt: Attempt) -> None:
        """Launch a sent run; a run that can't start yet is left for the checking job."""
        run_id = attempt.run_id
        try:
            provider.launch(attempt)
        except WaitingForCoresError:
            self._records.observe(run_id, RunState(ExecutionState.waiting_for_cores, self._clock()))
        except (ProviderError, BookingError, TransportError) as error:
            # the run is sent, and run.sh may still start: the checking job reads it
            state = RunState(ExecutionState.unknown, self._clock(), reason=str(error))
            self._records.observe(run_id, state)
        else:
            self._records.observe(run_id, RunState(ExecutionState.unknown, self._clock()))

    def _send(
        self,
        job: Job[str, int],
        provider: PlainProvider,
        attempt: Attempt,
        inputs: Optional[FileList],
    ) -> None:
        """Send the run, again from the start after a dropped connection; mark it sent."""
        run_id = attempt.run_id
        delay = SEND_RETRY_DELAY_S
        for retry in range(SEND_RETRIES + 1):
            self._records.set_transfer(run_id, TransferState.sending, self._clock())
            try:
                provider.send(attempt, inputs, job.report_progress)
            except TransportError as error:
                if retry == SEND_RETRIES or not job.sleep(delay):
                    self._fail_send(run_id, error)
                    raise
                delay *= 2
                # the failed send removes its folder, unless the drop cut that removal too.
                # A folder still there makes the next try fail, with the reason
                with contextlib.suppress(TransportError, ProviderError, UnreadableError):
                    provider.remove(RunRef(machine=provider.machine.name, folder=attempt.folder))
            except Exception as error:
                self._fail_send(run_id, error)
                raise
            else:
                break
        self._records.set_transfer(run_id, TransferState.sent, self._clock())

    def _fail_send(self, run_id: str, error: Exception) -> None:
        self._records.set_transfer(run_id, TransferState.failed, self._clock(), reason=str(error))

    def _started(self, run_id: str) -> None:
        """Check the machine of a run that has just started, on the main thread."""
        self._check(self._records.get(run_id).run.request.machine)

    def _check(self, machine: str) -> None:
        """Start the checking task of ``machine``, unless it repeats already."""
        task = self.checks.get(machine)
        if task is None:
            task = self._main_view.jobs.task(self._read_states, every=self._every)
            task.finished.connect(lambda going_on: self._stop_check(machine, going_on))
            self.checks[machine] = task
        task.start(machine)

    def _stop_check(self, machine: str, going_on: int) -> None:
        """Stop checking ``machine`` once none of its runs goes on, nor starts in this app.

        The round that read none may have read before a run started: read the records again.
        """
        if going_on > 0 or self._records.unfinished(machine):
            return
        with self._sending_lock:
            if machine in self._sending.values():
                return
        self.checks.pop(machine).cancel()

    def _read_states(self, _job: Job[int, None], machine: str) -> int:
        """Read the states of the machine's runs that go on, and launch the waiting ones.

        Return how many runs go on. A failed read changes the connection state only.
        """
        provider = self.provider(machine)
        going_on = self._records.unfinished(machine)
        if not going_on:
            return 0
        try:
            states = provider.states([record.ref for record in going_on])
        except (ProviderError, TransportError):
            for record in going_on:
                self._records.set_connection(record.run.id, ConnectionState.lost, self._clock())
            raise
        waiting: list[RunRecord] = []
        for record in going_on:
            run_id = record.run.id
            self._records.set_connection(run_id, ConnectionState.connected, self._clock())
            state = states.get(record.ref)
            if state is not None:
                self._records.observe(run_id, state)
                if _waits(state.execution):
                    waiting.append(record)
        # in the order the runs were made: a small one may pass. A run that can't start for
        # another reason holds no other back; the first such error fails the round, after them
        errors = [_try_launch(provider, record.attempt) for record in waiting]
        error = next((error for error in errors if error is not None), None)
        if error is not None:
            raise error
        return len(going_on)

    def _cancel(self, _job: Job[None, None], record: RunRecord) -> None:
        """Cancel a run, then record the state it ended in; in a job's thread."""
        run_id = record.run.id
        try:
            provider = self.provider(record.run.request.machine)
            provider.cancel(record.ref)
            # the cancel returns once the run has ended: its end, or a crossing exit code
            state = provider.states([record.ref]).get(record.ref)
            if state is not None:
                self._records.observe(run_id, state)
        finally:
            with self._canceling_lock:
                self._canceling.discard(run_id)

    def _remove(self, _job: Job[None, None], runs: Sequence[StoredRun]) -> None:
        """Remove each run's folder, and record the runs removed; in a job's thread."""
        providers: dict[str, PlainProvider] = {}
        refusals: list[Exception] = []
        for run in runs:
            machine = run.ref.machine
            provider = providers.get(machine) or providers.setdefault(
                machine, self.provider(machine)
            )
            try:
                provider.remove(run.ref)
            except (ProviderError, UnreadableError) as error:
                refusals.append(error)  # this run only: it goes on, or another computer holds it
            else:
                self._removed(run)
        if refusals:
            raise refusals[0]

    def _removed(self, run: StoredRun) -> None:
        """Record that the folder of ``run`` is removed, if this computer records the run."""
        try:
            record = self._records.get(run.attempt.run_id)
        except KeyError:
            return  # a run of another computer, never taken over here
        if record.ref == run.ref:
            self._records.set_transfer(record.run.id, TransferState.removed, self._clock())

    def _take_over(self, _job: Job[str, None], run: StoredRun) -> str:
        """Hold the run here, record it, and read its state; in a job's thread."""
        provider = self.provider(run.ref.machine)
        attempt = provider.take_over(run.ref)
        run_id = attempt.run_id
        with contextlib.suppress(RunIdTakenError):  # recorded already, such as started here
            self._records.add(
                Run(id=run_id, request=attempt.request, computer=run.computer),
                attempt,
                self._clock(),
            )
        self._records.set_transfer(run_id, TransferState.sent, self._clock())
        try:
            state = provider.states([run.ref]).get(run.ref)
        except (TransportError, ProviderError):
            state = None  # the checking task reads it
        self._records.observe(run_id, state or RunState(ExecutionState.unknown, self._clock()))
        self._add_to_study(run_id)
        return run_id

    def _abandon(self, _job: Job[None, None], interrupted: Sequence[RunRecord]) -> None:
        """Mark failed the runs whose send the app's stop cut, and remove their folders."""
        for record in interrupted:
            reason = "The app stopped while it sent the run."
            try:
                self.provider(record.run.request.machine).remove(record.ref)
            except TransportError:
                continue  # the machine doesn't answer: the run stays as it is, for the next Open
            except (ProviderError, UnreadableError, RequestRefusedError, MachinesError) as error:
                reason = f"{reason} Its folder on the machine is kept: {error}"
            self._records.set_transfer(
                record.run.id, TransferState.failed, self._clock(), reason=reason
            )

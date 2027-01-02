"""The ComposeUI jobs that start an app's runs, follow them, and find them again after Open."""

from __future__ import annotations

import codecs
import contextlib
import glob
import inspect
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, TypeVar, Union

import attrs
from composeui.core.jobs import JobCanceledError, JobSlots
from composeui.core.model import DatabaseVersionError
from composeui.core.signal import Signal
from composeui.core.view import LogType, T
from typing_extensions import Concatenate, ParamSpec, assert_never

from composeui_hpc.app.checks import RunChecks, other_than, refuse_changed, taken_error, unfollow
from composeui_hpc.app.records import (
    AttemptTakenError,
    RetrievalChoice,
    RetrievedBefore,
    RunIdTakenError,
    RunRecord,
    changed_after,
    ended_in,
    holds_machine,
    last_sent,
    let_go,
    note_before,
    note_taken,
    put_back,
    read_before,
    removed_from_machine,
    started_next,
    waits_for_cores,
    withdraw,
)
from composeui_hpc.runner.bookings import BookingError
from composeui_hpc.runner.check import check_machine
from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.model import (
    ConnectionState,
    ExecutionState,
    LocalPath,
    Run,
    RunRef,
    RunState,
    TransferState,
)
from composeui_hpc.runner.providers.base import (
    LOG_GONE,
    KeptRunError,
    Provider,
    ProviderError,
    RemoteCopyGoneError,
    RequestRefusedError,
    RunBusyError,
    RunTakenOverError,
    WaitingForCoresError,
)
from composeui_hpc.runner.providers.choose import provider_for
from composeui_hpc.runner.reports import LineReader, Report, ReportReader
from composeui_hpc.runner.runfolder import LOG, SEND_LIMIT, RunFolderExistsError
from composeui_hpc.runner.serialization import UnreadableError
from composeui_hpc.runner.transfers import (
    INPUTS,
    SMALL_TRANSFER_BYTES,
    DestinationMissingError,
    FileList,
    NotEnoughSpaceError,
    PartlyRetrievedError,
    RetrievalError,
    build_file_list,
    sync_files,
)
from composeui_hpc.runner.transport.errors import TransportError
from composeui_hpc.runner.windows.provider import WindowsProvider

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
    from pathlib import PurePosixPath

    from composeui.core.jobs import Job
    from composeui.core.view import MainView

    from composeui_hpc.app.records import RunRecordTable
    from composeui_hpc.runner.check import CheckResult
    from composeui_hpc.runner.hooks import CheckHooks
    from composeui_hpc.runner.inputs import KeptStudy
    from composeui_hpc.runner.locks import FileClaim
    from composeui_hpc.runner.model import Attempt, Machine, Resources, RunRequest
    from composeui_hpc.runner.providers.base import (
        RunResults,
        StoredRun,
        StoredRuns,
        StoredSizes,
    )
    from composeui_hpc.runner.transfers import ListedFile, RemoteFile

__all__ = [
    "LogConnection",
    "LogEvent",
    "LogReports",
    "LogStream",
    "LogText",
    "NotReachable",
    "Reach",
    "Reachable",
    "RunJobs",
    "always_retrieved",
    "can_abandon",
    "can_cancel",
    "can_copy",
    "can_follow_again",
    "can_retrieve",
    "check_connection",
    "check_reachable",
    "read_kept_inputs",
    "read_results",
    "read_stored_runs",
    "read_stored_sizes",
    "remove_kept_inputs",
    "stream_log",
]

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")
_ProgressT = TypeVar("_ProgressT")
_P = ParamSpec("_P")

#: a send that the connection drops is tried again from the start, this many times (§11)
SEND_RETRIES = 3
#: seconds before the first retry of a send; each retry waits twice as long as the one before
SEND_RETRY_DELAY_S = 2.0
#: the least seconds between two reports of the bytes that a transfer moved
_SHOW_EVERY_S = 0.1
#: a send leaves alone a run that the user abandoned meanwhile, such as in another session
_LEFT = (TransferState.abandoned,)

#: the states that a send doesn't write before its run is sent: its end leaves them
_NOT_SENDING = other_than(TransferState.waiting_to_send, TransferState.sending)

#: the seconds between two looks of the job that waits for the end of others: has one ended?
_ENDS_POLL_S = 0.1

#: seconds between two looks of a session for the ended runs to retrieve: no signal tells it that
#: another session freed one, or that another process ended one. It reads this computer only
_LOOK_EVERY_S = 2.0
#: the most seconds that the looks leave a run whose retrieval this computer can't record, such as
#: on a full disk. They leave it ``_LOOK_EVERY_S`` seconds first, then twice as long each time
_PUT_OFF_MAX_S = 30.0

#: how many new run IDs a start draws when the one it drew is recorded already
_NEW_IDS = 3
#: seconds between the tries to claim an attempt whose send may be cut
_CLAIM_WAITS_S = (0.05, 0.2)
#: seconds before a log stream that stopped starts again; each try in a row waits twice as
#: long as the one before, up to ``LOG_RETRY_MAX_S``
LOG_RETRY_DELAY_S = 1.0
LOG_RETRY_MAX_S = 30.0
#: a log stream that fails this many tries in a row, with nothing new, while its machine
#: answers, gives up with the stream's errors
LOG_FAILURES = 3
#: a log stream that lasted this long had reached the log, even with nothing new: a run can write
#: nothing for hours
LOG_FOLLOWED_S = 60.0
#: the characters of a log stream's errors kept for the message of its failure
_LOG_ERRORS_KEPT = 2000
#: the bytes of a retrieved log read at a time
_LOG_CHUNK = 64 * 1024
#: a retrieval that the connection drops, or that another app holds, is tried again this many
#: times (§11), the first after ``RETRIEVE_RETRY_DELAY_S``, each one after twice the one before
RETRIEVE_RETRIES = 3
RETRIEVE_RETRY_DELAY_S = 2.0
_MB = 1024 * 1024
#: the folder of the runs' results in their input folder, unless ``RunJobs`` names another,
#: and the folder of a run's copies in its results
RESULTS_FOLDER = "results"
COPIES_FOLDER = "copies"
#: the name of a copy's folder: the local time of the copy. Only such folders are removed
_COPY_NAME = "%Y-%m-%dT%H-%M-%S"
_COPY_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}")
#: seconds that the quick check of a machine, before a choice, waits for its answer
REACH_TIMEOUT_S = 30.0


def _launch_cut(transfer: TransferState) -> bool:
    """Return whether a run in ``transfer``, never read on its machine, may have started there."""
    if transfer is TransferState.sent:
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.send_canceled
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
        or transfer is TransferState.abandoned
    ):
        return False
    assert_never(transfer)


def can_start_next(record: RunRecord) -> bool:
    """Return whether the run of ``record`` can move to the front of its machine's line.

    It waits for its cores (``waiting_for_cores``), and this computer still follows it.
    """
    return waits_for_cores(record)


def can_cancel(record: RunRecord) -> bool:
    """Return whether the run of ``record`` can be canceled: it is being sent, or goes on.

    A run that has ended can't, nor one that this computer let go: the user abandoned or removed
    it, or another computer or app took it over.
    """
    if record.execution is None:
        return _interrupted(record.transfer) or _launch_cut(record.transfer)
    return _goes_on(record)


def _goes_on(record: RunRecord) -> bool:
    """Return whether the run was read on its machine, hasn't ended, and is followed here."""
    return (
        record.execution is not None
        and not record.execution.execution.ended
        and not let_go(record.transfer)
    )


def can_abandon(record: RunRecord) -> bool:
    """Return whether the user can abandon the attempt of ``record``: it holds its machine.

    Such as a run whose machine no longer answers: it goes on, or its results aren't all here.
    """
    return holds_machine(record)


def can_follow_again(record: RunRecord) -> bool:
    """Return whether the user can follow the attempt of ``record`` again: they abandoned it."""
    return record.transfer is TransferState.abandoned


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


@attrs.frozen
class LogGone:
    """The run folder is gone from the machine, and no copy of its log is on this computer."""

    ref: RunRef


@attrs.frozen
class LogReports:
    """What the solver reported in a piece of its log, in order: its progress and its metrics.

    ``restarts`` says that a view follows another log from now on, of another run or attempt: the
    reports before were those of the log shown until then. A log stream never sets it.
    """

    reports: tuple[Report, ...]
    restarts: bool = False


#: what a log stream reports, in order: its text, what the solver reports in it, the changes of its
#: connection, and the end of a log that is nowhere
LogEvent = Union[LogText, LogReports, LogConnection, LogGone]


@attrs.frozen
class LogStream:
    """The stream of one run's log: its provider and where the run is. ``stream_log`` runs it.

    ``retrieved`` is the log's copy on this computer, read once the run folder is gone, such as
    after its retrieval.
    """

    provider: Provider
    ref: RunRef
    retrieved: Optional[Path] = None
    #: seconds before the first new try of a stream that stopped
    retry_delay: float = LOG_RETRY_DELAY_S
    #: reads what a line of text reports, for a solver that doesn't mark its reports, in the job's
    #: thread: each read of the log makes a new object of the class
    line_reader: Optional[type[LineReader]] = None


def stream_log(job: Job[None, LogEvent], stream: LogStream) -> None:
    """Report the run's log as it comes, until the run ends: the function of a job.

    The lines in which the solver reports its progress and its metrics come as ``LogReports``, and
    are left out of the text.

    Once the run folder is gone, such as removed after its retrieval, the rest of the log
    comes from the stream's ``retrieved`` copy, and the stream ends. Without that copy, it
    reports ``LogGone`` and ends. A stream that stops goes on from the byte it reached.
    While the machine doesn't answer, it reports ``reconnecting`` and tries again, every 30 s
    at most: the run's state stays as it is. Raise ``ProviderError`` when the stream fails
    ``LOG_FAILURES`` tries in a row with nothing new while the machine answers, with the
    stream's errors. This holds for an ended run too: its log is whole only once a read of it
    ends with 0.
    """
    _LogFollower(job, stream).run()


def _check_line_reader(line_reader: object) -> None:
    """Raise ``TypeError`` for what isn't a class of line readers, such as a function.

    The app then stops as it starts, not at the first log that a user opens. No object is made.
    """
    if isinstance(line_reader, type) and any("__call__" in vars(c) for c in line_reader.__mro__):
        try:
            inspect.signature(line_reader).bind()
        except (TypeError, ValueError):  # it needs an argument, or tells nothing of its arguments
            pass
        else:
            return
    msg = (
        "line_reader must be a class made without an argument, with a method "
        f"__call__(self, line), not {line_reader!r}: each read of a log makes a new object of it."
    )
    raise TypeError(msg)


def _new_line_reader(stream: LogStream) -> Optional[LineReader]:
    """Return a new object of the app's class; ``None`` without a class, or when it fails."""
    if stream.line_reader is None:
        return None
    try:
        return stream.line_reader()
    except Exception:  # the app's class: the log goes on without it
        _LOGGER.exception("The app's line_reader failed: this read of the log goes on without it.")
        return None


class _LogFollower:
    """The state of one log stream across its tries: the bytes received, the connection."""

    def __init__(self, job: Job[None, LogEvent], stream: LogStream) -> None:
        self._job = job
        self._stream = stream
        # the stream's bytes come as Latin-1, a character per byte, so that the offset counts
        # bytes; this decoder keeps a character whose bytes come in two pieces, across tries
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        # as the decoder, across tries: it keeps the line that has not ended
        self._reader = ReportReader(_new_line_reader(stream))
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
        state is read after the stream: the run may have started and ended between them, so
        the log of an ended run is read once more, at once. So is its rest, cut by a drop. When
        that read fails with nothing new, it is tried again later: the log may not be whole.
        """
        ended = False
        while True:
            self._errors.clear()
            start, started = self._offset, time.monotonic()
            code = self._read()
            got_more = self._offset > start
            followed = got_more or time.monotonic() - started >= LOG_FOLLOWED_S
            if followed:
                self._delay = self._stream.retry_delay
            if followed or code == 0:  # the failures counted are those in a row
                self._failures = 0
            failed = code != 0 and not followed
            # a folder removed, such as after its retrieval, holds no more log: its copy does
            if code == LOG_GONE:
                self._connected()  # first: the view then keeps what LogGone says
                self._read_retrieved()
                return False
            if ended and code == 0:  # the log has come whole
                return False
            # the rest of an ended run's log is read at once for as long as it comes
            if not (ended and got_more):
                ended = self._ended(stream_failed=failed)
                if failed or not ended:
                    return True

    def _read(self) -> int:
        """Report the log from the byte reached until the run ends; return the stream's code."""
        provider, ref = self._stream.provider, self._stream.ref
        if not isinstance(provider, WindowsProvider):
            return self._job.run_program(
                provider.follow_log(ref, self._offset),
                on_output=lambda text: self._received(text.encode("latin-1")),
                on_errors=self._errors.append,
                encoding="latin-1",
            )
        # the log is a file of this computer: no other program needs to start for it
        try:
            there = provider.read_log(ref, self._offset, self._received)
        except OSError as error:
            self._errors.append(str(error))
            return 1
        return 0 if there else LOG_GONE

    def _ended(self, *, stream_failed: bool) -> bool:
        """Read the run's state after the stream stopped; return whether the run has ended.

        A stream that failed with nothing new counts as a failure when the state is read: raise
        ``ProviderError`` once there are too many in a row.
        """
        ref = self._stream.ref
        try:
            state = self._stream.provider.states([ref]).get(ref)
        except (TransportError, ProviderError):
            self._failures = 0  # those in a row while the machine answers
            if not self._reconnecting:
                self._reconnecting = True
                self._job.report_progress(LogConnection(ConnectionState.reconnecting))
            return False
        self._connected()
        if stream_failed:
            self._failures += 1
            if self._failures == LOG_FAILURES:
                reason = "".join(self._errors).strip()[-_LOG_ERRORS_KEPT:]
                msg = f"The log of the run in {ref.folder} can't be followed: {reason}"
                raise ProviderError(msg)
        return state is not None and state.execution.ended

    def _read_retrieved(self) -> None:
        """Report the retrieved log from the byte reached, or ``LogGone`` without it."""
        path = self._stream.retrieved
        if path is None or not path.is_file():
            self._job.report_progress(LogGone(self._stream.ref))
            return
        with path.open("rb") as file:
            file.seek(self._offset)
            for data in iter(lambda: file.read(_LOG_CHUNK), b""):
                self._job.raise_if_canceled()
                self._offset += len(data)
                self._report(data)

    def _connected(self) -> None:
        if self._reconnecting:
            self._reconnecting = False
            self._job.report_progress(LogConnection(ConnectionState.connected))

    def _received(self, data: bytes) -> None:
        self._job.raise_if_canceled()
        if data:
            self._connected()  # the log comes again: the machine answers
            self._offset += len(data)
            self._report(data)

    def _report(self, data: bytes, *, final: bool = False) -> None:
        text, reports = self._reader.feed(self._decoder.decode(data, final=final), final=final)
        if text:
            self._job.report_progress(LogText(text))
        if reports:
            self._job.report_progress(LogReports(reports))


@attrs.frozen
class Reachable:
    """A machine that ran ``true``: it answers now."""

    machine: str


@attrs.frozen
class NotReachable:
    """A machine that didn't run ``true``, and why: a ``TransportError`` or a ``MachinesError``."""

    machine: str
    error: Exception = attrs.field(eq=False)


Reach = Union[Reachable, NotReachable]


def check_reachable(job: Job[None, Reach], machines: Sequence[Machine]) -> None:
    """Try to reach each of ``machines`` at once, and report each answer as it comes.

    The function of a job. Each machine waits ``REACH_TIMEOUT_S`` at most. A cancel ends the
    job at the next answer; the checks still going end on their own, unreported.
    """
    pool = ThreadPoolExecutor(max_workers=max(1, len(machines)))
    try:
        for future in as_completed([pool.submit(_reach, machine) for machine in machines]):
            job.raise_if_canceled()
            job.report_progress(future.result())
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _reach(machine: Machine) -> Reach:
    try:
        provider_for(machine).reach(timeout=REACH_TIMEOUT_S)
    except (TransportError, MachinesError) as error:
        return NotReachable(machine.name, error)
    return Reachable(machine.name)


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
    for result in check_machine(machine, hooks=hooks):
        job.raise_if_canceled()
        results.append(result)
        job.report_progress(result)
    return tuple(results)


def read_stored_runs(job: Job[StoredRuns, None], provider: Provider) -> StoredRuns:
    """Return the run folders of the provider's machine: the function of a job.

    A read canceled meanwhile raises ``JobCanceledError``, whatever its outcome: its machine
    may no longer be the one shown.
    """
    try:
        return provider.stored_runs()
    finally:
        job.raise_if_canceled()


def read_stored_sizes(job: Job[StoredSizes, None], provider: Provider) -> StoredSizes:
    """Return the disk space of the workspace of the provider's machine: the function of a job.

    A read canceled meanwhile raises ``JobCanceledError``, as ``read_stored_runs`` does.
    """
    try:
        return provider.stored_sizes()
    finally:
        job.raise_if_canceled()


def read_kept_inputs(
    job: Job[tuple[KeptStudy, ...], None], provider: Provider
) -> tuple[KeptStudy, ...]:
    """Return the studies whose inputs the provider's machine keeps: the function of a job."""
    studies = provider.kept_inputs()
    job.raise_if_canceled()
    return studies


def remove_kept_inputs(
    _job: Job[None, None], provider: Provider, studies: tuple[KeptStudy, ...]
) -> None:
    """Remove the inputs that the machine keeps for ``studies``: the function of a job."""
    provider.remove_kept_inputs(studies)


def _interrupted(transfer: TransferState) -> bool:
    """Return whether a run in ``transfer`` was being sent when its app stopped."""
    if transfer is TransferState.waiting_to_send or transfer is TransferState.sending:
        return True
    if (
        transfer is TransferState.sent
        or transfer is TransferState.send_canceled
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
        or transfer is TransferState.abandoned
    ):
        return False
    assert_never(transfer)


def _final(transfer: TransferState) -> bool:
    """Return whether the transfer has ended: the app's ``transfer_ended`` is called for it."""
    if (
        transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.send_canceled  # the app may show the run since its click
    ):
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.sent
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.removed  # the user asked for it
        or transfer is TransferState.abandoned  # the user asked for it
    ):
        return False
    assert_never(transfer)


def _is_failure(transfer: TransferState) -> bool:
    """Return whether ``transfer`` is the end of a retrieval that failed."""
    if transfer is TransferState.failed or transfer is TransferState.destination_missing:
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.sent
        or transfer is TransferState.send_canceled
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
        or transfer is TransferState.abandoned
    ):
        return False
    assert_never(transfer)


def _retrieves(transfer: TransferState) -> bool:
    """Return whether an ended run in ``transfer`` is retrieved without the user.

    Its retrieval hasn't started, or the app's stop cut it. A retrieval that ended, failed, or
    waits for the user's choice waits for the user.
    """
    if (
        transfer is TransferState.sent
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
    ):
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.send_canceled
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
        or transfer is TransferState.abandoned
    ):
        return False
    assert_never(transfer)


def can_retrieve(record: RunRecord) -> bool:
    """Return whether the user can retrieve files of the run: it has ended, and isn't retrieved now.

    A run that another computer or app took over, or whose folder is removed, can't.
    """
    if removed_from_machine(record):
        return False
    if record.execution is None or not record.execution.execution.ended:
        return False
    transfer = record.transfer
    if (
        transfer is TransferState.sent
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
    ):
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.send_canceled
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
        or transfer is TransferState.abandoned
    ):
        return False
    assert_never(transfer)


def _dated(inputs: Optional[FileList]) -> Optional[FileList]:
    """Date the inputs before anything else: one that changes later isn't sent in silence."""
    return None if inputs is None else inputs.dated()


def _remove_unless_taken(provider: Provider, ref: RunRef) -> None:
    """Remove the folder of a send that didn't end well; raise ``RunTakenOverError`` if it is taken.

    The other computer can hold the folder's lock, such as while it retrieves the results: the
    removal then can't read the holder, which this reads without the lock.
    """
    try:
        provider.remove_failed_send(ref)
    except RunBusyError as busy:
        # not results(): its list of the files fails when the run removes one meanwhile
        taken = taken_error(ref, provider.observe([ref]).get(ref), provider.computer)
        if taken is not None:
            raise taken from busy
        raise


def _not_its_own(attempt: Attempt) -> str:
    """Return why a retry doesn't send ``attempt``, which another computer made first."""
    return (
        f"Another computer started the run {attempt.name} first, and another session here follows "
        "it, or abandoned or removed it: it isn't sent."
    )


def _taken_back(transfer: TransferState) -> bool:
    """Return whether another session took back or removed, during its send, a run in it."""
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.abandoned  # the user left it: its send goes on
    ):
        return False
    if (
        transfer is TransferState.sent
        or transfer is TransferState.send_canceled
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
    ):
        return True
    assert_never(transfer)


def _never_launched(transfer: TransferState) -> bool:
    """Return whether the send of a run in ``transfer``, never read on its machine, is over.

    A send that failed or was canceled started nothing from here. A run that another computer
    took over meanwhile is ``taken_over``, unless the machine didn't answer to say so.
    """
    if transfer is TransferState.failed or transfer is TransferState.send_canceled:
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.sent
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
        or transfer is TransferState.abandoned
    ):
        return False
    assert_never(transfer)


def can_read_log(record: RunRecord) -> bool:
    """Return whether the attempt of ``record`` has a log to read: its send has ended well.

    Before, its folder can be missing on the machine: ``stream_log`` would say that the log is gone,
    and end, while the attempt goes on. An attempt abandoned before a check saw it can still be one
    that another session sends.
    """
    if record.execution is not None:
        return True
    transfer = record.transfer
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.send_canceled
        or transfer is TransferState.failed
        or transfer is TransferState.abandoned
    ):
        return False
    if (
        transfer is TransferState.sent
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
    ):
        return True
    assert_never(transfer)


def can_retry(record: RunRecord) -> bool:
    """Return whether the run of ``record``, its last attempt, can be tried again.

    The attempt ended without success, and this computer holds it, or its send failed or was
    canceled. A choice of its files that waits comes first: it would stay hidden behind the
    next attempt.
    """
    if record.execution is None:
        return _never_launched(record.transfer)
    if not _unsuccessful(record.execution.execution):
        return False
    transfer = record.transfer
    if (
        transfer is TransferState.sent
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.removed
    ):
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.send_canceled  # it has no execution state: see above
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.taken_over
        or transfer is TransferState.abandoned
    ):
        return False
    assert_never(transfer)


def _unsuccessful(execution: ExecutionState) -> bool:
    """Return whether an attempt in ``execution`` ended without success."""
    if (
        execution is ExecutionState.failed
        or execution is ExecutionState.canceled
        or execution is ExecutionState.timeout
        or execution is ExecutionState.out_of_memory
        or execution is ExecutionState.machine_stopped
    ):
        return True
    if (
        execution is ExecutionState.completed
        or execution is ExecutionState.waiting_for_cores
        or execution is ExecutionState.submitting
        or execution is ExecutionState.unknown
        or execution is ExecutionState.pending
        or execution is ExecutionState.running
    ):
        return False
    assert_never(execution)


def _not_retrievable(attempt: Attempt) -> RequestRefusedError:
    """Return the refusal of a retrieval that ``can_retrieve`` refuses."""
    return RequestRefusedError(
        f"The run {attempt.name} can't be retrieved: it goes on, it is retrieved now, "
        "another computer or app took it over, or its folder was removed."
    )


def can_copy(record: RunRecord) -> bool:
    """Return whether the user can fetch a copy of the run's files: it is sent, and goes on."""
    return _goes_on(record)


def always_retrieved(name: PurePosixPath, patterns: Sequence[str]) -> bool:
    """Return whether the choice before a retrieval keeps ``name`` of a run's working folder.

    It keeps the run's log, and the files whose name ends as one of ``patterns``, such as
    ``*.log``.
    """
    return name == LOG or any(name.match(pattern) for pattern in patterns)


def read_results(job: Job[Any, None], provider: Provider, ref: RunRef) -> RunResults:
    """Return the results of the run in ``ref`` on the provider's machine: the function of a job.

    A read canceled meanwhile raises ``JobCanceledError``, whatever its outcome: its run may
    no longer be the one shown.
    """
    try:
        return provider.results(ref)
    finally:
        job.raise_if_canceled()


def in_place(folder: Path, name: PurePosixPath) -> bool:
    """Return whether the result ``name`` is a file of ``folder``, on this computer."""
    # unlike Path.is_file, it never raises: a file that can't be read isn't known to be there
    return os.path.isfile(folder.joinpath(*name.parts))  # noqa: PTH113 (see above)


def missing_files(results: RunResults, computer: str, folder: Path) -> tuple[RemoteFile, ...]:
    """Return the files of ``results`` to retrieve into ``folder``, on ``computer``.

    Those retrieved before and still in ``folder`` are left out. The machine's ``retrieved`` file
    alone can't tell: the user can have deleted the files since, or retrieved them elsewhere.
    """
    before = results.retrieved_by(computer)
    return tuple(
        file for file in results.files if file.name not in before or not in_place(folder, file.name)
    )


def whole_files(files: Iterable[RemoteFile], folder: Path) -> frozenset[PurePosixPath]:
    """Return the names of the results that ``folder`` holds whole, with their size there.

    Another file can have a result's name, such as one that a copy of the study cut. Two results
    whose names differ only by case are one file on Windows and macOS: neither is whole.
    """
    found: dict[tuple[str, int, int], list[PurePosixPath]] = {}
    for file in files:
        try:
            status = folder.joinpath(*file.name.parts).stat()
        except OSError:  # missing, or not known to be there
            continue
        if stat.S_ISREG(status.st_mode) and status.st_size == file.size:
            # two hard links whose names differ otherwise are two files
            name = unicodedata.normalize("NFC", str(file.name)).casefold()
            found.setdefault((name, status.st_dev, status.st_ino), []).append(file.name)
    return frozenset(names[0] for names in found.values() if len(names) == 1)


def _size(files: Iterable[RemoteFile]) -> int:
    return sum(file.size for file in files)


class _SendCanceledError(Exception):
    """The user canceled the run while this app sent it."""


class _Send:
    """The send and the launch of an attempt by a job of this process."""

    def __init__(self, machine: str, job: Job[str, int], claim: FileClaim, *, retry: bool) -> None:
        self.machine = machine
        self.job = job
        #: the attempt's claim: another session or app leaves its send alone until let go
        self.claim = claim
        #: a retry's send: the run is in ``_retrying`` until the send lets it go
        self.retry = retry
        #: a try of the send failed: a run folder that exists can be the one that it left
        self.tried = False
        #: the send let its attempt go (``_let_go``), with its call of ``transfer_ended`` if any
        self.let_go = False
        self.ended: Optional[_EndedCall] = None
        #: the user canceled the run: the job stops its send, and ends the run
        self.asked = threading.Event()
        #: the launch is over: a cancel goes to the run on its machine
        self.launched = False

    def raise_if_asked(self) -> None:
        if self.asked.is_set():
            raise _SendCanceledError


@attrs.frozen
class _EndedCall:
    """A call of ``transfer_ended``: the record as read for it, and its turn among its run's."""

    record: RunRecord
    turn: int


class _GaveUpError(Exception):
    """A retrieval's call failed after its tries again (``_tried``), with ``error``."""

    def __init__(self, error: Union[TransportError, RunBusyError]) -> None:
        super().__init__(str(error))
        self.error = error


@attrs.frozen
class _Case:
    """What a look read of an attempt to retrieve: in another case, a failure says nothing."""

    #: the run's input folder: in another one, the disk can be another too
    folder: LocalPath
    #: the last time that it was sent, taken over or followed again (``last_sent``)
    sent: Optional[tuple[int, str]]


@attrs.frozen
class _Wait:
    """How long the looks leave an attempt whose retrieval this computer can't record."""

    seconds: float
    #: when they end, in ``time.monotonic``'s time
    until: float
    #: the wait holds in this case only: ``None`` until a look has read the attempt
    case: Optional[_Case]


class _Retrieval:
    """The retrieval of an attempt by a job of this process: its own mark in ``_retrieving``."""

    def __init__(
        self, record: RunRecord, claim: FileClaim, before: Optional[RetrievedBefore]
    ) -> None:
        self.record = record
        self.attempt = record.attempt
        #: the attempt was ``retrieved`` before: it stays so when its files don't come
        self.before = before
        #: the attempt's claim: another session or app leaves its retrieval alone until released
        self.claim = claim
        #: its last state is written (``_last``), with its call of ``transfer_ended`` if any
        self.written = False
        self.ended: Optional[_EndedCall] = None
        #: why the retrieval failed, for a run that stays ``retrieved``: its state doesn't say it
        self.failure: Optional[str] = None
        #: the files of this failure are here all the same
        self.files_here = False


class _FolderClaims:
    """The claims of a run's attempts, while its input folder changes: no session uses it then."""

    def __init__(self) -> None:
        self._copies: dict[str, FileClaim] = {}
        self._transfers: dict[str, FileClaim] = {}

    def take(
        self,
        records: RunRecordTable,
        attempts: Iterable[Attempt],
        removing: Collection[str] = (),
    ) -> None:
        """Claim the attempts not claimed yet; raise ``RequestRefusedError`` if one is used.

        Another session or app with the same records retrieves it, or copies its files. One that
        sends it doesn't use the folder of its results: its claim is left, and can be tried again.
        So is that of an attempt named in ``removing``: its retrieval has ended.
        """
        for attempt in attempts:
            name = attempt.name
            if name not in self._copies:
                copies = records.claim_copies(attempt)
                if copies is None:
                    raise RequestRefusedError(_folder_used(attempt.run_id))
                self._copies[name] = copies
            if name not in self._transfers:
                transfer = records.claim(attempt)
                if transfer is not None:
                    self._transfers[name] = transfer
                elif name not in removing and _has_ended(records, attempt):  # it is retrieved
                    raise RequestRefusedError(_folder_used(attempt.run_id))

    def release(self) -> None:
        """Let the attempts go."""
        with contextlib.ExitStack() as stack:  # each is let go, also when one before fails
            for claims in (self._copies, self._transfers):
                while claims:
                    stack.callback(claims.popitem()[1].release)


def _has_ended(records: RunRecordTable, attempt: Attempt) -> bool:
    """Return whether the attempt has ended, as recorded now."""
    return any(
        record.execution is not None and record.execution.execution.ended
        for record in records.attempts(attempt.run_id)
        if record.attempt.name == attempt.name
    )


class _FewReports:
    """Reports the bytes that a transfer receives a few times a second, and the last count.

    The stream calls it for each block, and counts tar's headers too: no count tells the last
    block. ``last`` reports it, once the transfer has ended.
    """

    def __init__(self, report: Callable[[int], None]) -> None:
        self._report = report
        self._shown_at = -math.inf
        self._done = 0

    def __call__(self, done: int) -> None:
        self._done = done
        now = time.monotonic()
        if now - self._shown_at >= _SHOW_EVERY_S:
            self._shown_at = now
            self._report(done)

    def last(self) -> None:
        """Report the last count, also when it is reported already."""
        self._report(self._done)


class RunJobs:
    """The jobs of a main view that start its runs, retrieve them, and find them again after Open.

    ``checks`` holds the settings that every session shares: the machines, this computer's
    name, the clock and ``remote.log``. Its service, which the app runs, checks the runs of
    every session. Give each session's ``RunJobs`` the same ``RunChecks``. A ``RunJobs``
    retrieves the runs that have ended as the records change, as soon as a takeover ends, and at
    each look for them in the records, every 2 seconds.

    ``add_to_study`` adds a run's ID to the study, once the run is recorded and before
    anything is sent, also for a run taken over. It is called in a job's thread: write to a
    ComposeUI database there, never to a view. ``always_retrieve`` holds patterns, such as
    ``*.log``, of the files that the choice before a retrieval always keeps, with the run's
    log. ``results`` names the folder of the results in each run's input folder: it is never
    sent, and ``run`` adds it to the request's exclusions. ``run_files`` gives the app's files
    of an attempt, by their path in its working folder, such as a case file that names the
    inputs with ``machine_path``.
    It is called in a job's thread, for each attempt, before its send: read files or data that
    the app kept, never a view. Build it on the main thread, once the main view is built.

    ``transfer_ended`` is called with an attempt's record, in a job's thread, once its transfer
    has ended: ``retrieved``, ``partly_retrieved``, ``failed`` (a send or a retrieval; a send
    has no ``execution``), ``send_canceled``, ``destination_missing`` or ``taken_over``. It is
    called by the job that wrote the state, once written, and again by ``follow`` for each such
    attempt, such as after Open. A run that the service's check finds taken over by another computer
    or app is ``taken_over`` at once, but the call then comes only from ``follow``, such as at the
    next Open. Make its work such that a second call does no harm. The calls of a run come one
    at a time, in the order asked, each with the record as read when asked;
    those of several runs can run at once. A send or a retrieval asks as it writes its last
    state, and frees its run at once: a click that the state allows, such as Retry or "Retrieve
    into…", isn't refused while the call runs, and its own call comes after. A transfer that
    Open drops still calls it when it ends. The app's closing can cut a call, or stop those of
    ``follow``: the next Open calls it again.
    The run may not be in the study, such as one whose ``add_to_study`` failed, a run of another
    study, or after Open replaced the study: check it. Each session retrieves the ended runs of
    every study. Another session's write calls the other session's function
    only. An exception that it raises is logged.

    Runs are sent one at a time per machine, in a line of their own: a run started while
    another is sent waits (``waiting_to_send``). Small sends don't wait. Each ``RunJobs``,
    such as one per web session, has its own lines.

    The ``remote_log`` of ``checks`` gives the ``remote.log`` of an attempt: the file that gets
    each command and transfer of its start's checks, send, launch, cancel, retrieval and copies,
    with its outcome and no secret (``LoggingTransport``). It is called in a job's thread, at
    each of these steps, once ``add_to_study`` has returned. Its folder must exist: the function
    makes it, or the log is left out with a warning. The reads of the states and the launches
    refused as no cores are free aren't written: they come again at each check. A run refused
    before it is recorded has no log. A log that can't be written fails no run.

    A run that ends is retrieved into ``results_folder``, one transfer at a time per machine.
    Above the machine's ``retrieve_choose_mb``, it waits for the user's choice instead
    (``waiting_for_choice``), with a notification.

    ``line_reader`` is for a solver that writes only text: a class whose ``__call__`` takes a
    line of a run's log, and returns what it reports, or ``None``. The streams of ``log`` then
    give it as ``LogReports``. Each read of a log, from its start, makes a new object, which can
    keep a value from one line to the next, such as a count. It is called in a job's thread, for
    each line that isn't a report already. An exception that it raises, also as it is made, is
    logged, and that stream no longer calls it.
    """

    def __init__(  # noqa: PLR0913 (each setting is a keyword argument with a default)
        self,
        main_view: MainView,
        records: RunRecordTable,
        checks: RunChecks,
        add_to_study: Callable[[str], None],
        *,
        always_retrieve: Sequence[str] = (),
        results: str = RESULTS_FOLDER,
        retry_delay: float = RETRIEVE_RETRY_DELAY_S,
        run_files: Optional[Callable[[Attempt], Mapping[str, bytes]]] = None,
        transfer_ended: Optional[Callable[[RunRecord], None]] = None,
        line_reader: Optional[type[LineReader]] = None,
    ) -> None:
        """Start and follow runs with the jobs of ``main_view``, recorded in ``records``.

        Raise ``ValueError`` for a ``results`` that isn't the name of one folder, and
        ``TypeError`` for a ``line_reader`` that isn't a class made without an argument, whose
        objects can be called.
        """
        if line_reader is not None:
            _check_line_reader(line_reader)
        if results in ("", ".", "..") or "/" in results or "\\" in results:
            msg = f"The folder of the results must be one folder's name: {results!r}"
            raise ValueError(msg)
        #: the folder of the results in each run's input folder
        self.results = results
        #: the patterns of the files that the choice before a retrieval always keeps
        self.always_retrieve = tuple(always_retrieve)
        #: a run's ID, the bytes moved and the bytes to move, as the send or the retrieval of
        #: its last attempt goes on
        self.transfer_progress = Signal[str, int, int]()
        self._main_view = main_view
        self._records = records
        self._checks = checks
        self._add_to_study = add_to_study
        self._transfer_ended = transfer_ended
        self._clock = checks.clock
        # the attempts that a job of this process sends or launches now, by name: Open leaves
        # them alone, and their machine's check goes on for them. A thread that takes two locks
        # takes this one first. One that writes under a lock enters ``changed_after`` before it
        self._sending: dict[str, _Send] = {}
        # the runs whose next attempt a job of this process starts now: one job each at a time
        self._retrying: set[str] = set()
        # the runs that a job of this session takes over now: they aren't copied, relocated or
        # tried again until the app has added them to its study. ``RunChecks.takeover_of`` holds
        # their retrieval, in every session. Each has the event of the takeover's end
        self._taking: dict[str, threading.Event] = {}
        self._sending_lock = threading.Lock()
        # the runs that a job of this process cancels now: a second cancel waits for the first
        self._canceling: set[str] = set()
        self._canceling_lock = threading.Lock()
        # the attempts that a job of this process retrieves now, by name, with that job's
        # ``_Retrieval``, and the runs that one copies now: one job each at a time. A
        # retrieval's last state and its removal from here are one step (``_last``): a click
        # that the state allows is never refused
        self._retrieving: dict[str, _Retrieval] = {}
        self._copying: set[str] = set()
        # the attempts, by name, whose folder a job of this process removes now, once retrieved:
        # the run is free, but a new retrieval is refused (``retrieve``)
        self._removing: set[str] = set()
        # the attempts, by name, that the looks leave for now (``_put_off``)
        self._waits: dict[str, _Wait] = {}
        # the case of each attempt that the last look found, by name
        self._cases: dict[str, _Case] = {}
        self._transfers_lock = threading.Lock()
        # the turns of the calls of ``transfer_ended``, per run: how many were asked, and the
        # one that comes now. The calls of a run come one at a time (``_ask_ended``). A thread
        # that takes this lock and the transfers' one takes the transfers' one first
        self._ended_asked: dict[str, int] = {}
        self._ended_now: dict[str, int] = {}
        self._ended_turns = threading.Condition()
        # one send and one retrieval at a time per machine, in the order they came (§11): a
        # send doesn't wait for the results of other runs
        self._sends: dict[str, JobSlots] = {}
        self._slots: dict[str, JobSlots] = {}
        self._retry_delay = retry_delay
        self._run_files = run_files
        self._line_reader = line_reader
        # the runs that ended are retrieved once the records change, such as when the service
        # reads their end, and at each look: one that another session left, as it closed, is
        # retrieved from here. A change is read in a job: it doesn't hold up the main thread
        self._looking = main_view.jobs.task(self._ended_records, every=_LOOK_EVERY_S)
        self._looking.finished.connect(self._retrieve_records)
        self._looking.failed.connect(self._stop_looking)
        # the ends of the jobs of this process that can leave an ended run to retrieve. An Open
        # drops these jobs: they go on, and this session hears nothing of what they write
        self._going_on: set[threading.Event] = set()
        self._going_on_lock = threading.Lock()
        # the ends that this session waits for, after which it looks again: on the main thread
        self._awaited: frozenset[threading.Event] = frozenset()
        self._waiting = main_view.jobs.task(self._first_ended, debounce=0)
        self._waiting.finished.connect(self._after_an_end)
        self._changed = main_view.jobs.task(self._ended_records)
        self._changed.finished.connect(self._retrieve_records)
        records.changed.connect(self._changed.start_latest)
        self._looking.start()
        # a job, to ask the service: it fails, and logs why, when the app doesn't run it
        main_view.jobs.start(_ask_checks, checks)

    def inputs(self, request: RunRequest) -> FileList:
        """Return the files to send for ``request``: ``build_file_list`` without the results.

        The input folder's ``results`` folder is left out, with the request's exclusions.
        Raise ``InputsError`` as ``build_file_list`` does.
        """
        return build_file_list(
            Path(request.input_folder),
            self._excluding_results(request).exclusions,
            tuple(Path(path) for path in request.external_inputs),
            request.input_paths,
        )

    def _excluding_results(self, request: RunRequest) -> RunRequest:
        """Return ``request`` with the input folder's ``results`` folder among its exclusions.

        ``run`` records the run with it, so that ``machine_path`` leaves the results out too.
        """
        pattern = f"{glob.escape(self.results)}/*"
        if pattern in request.exclusions:
            return request
        return attrs.evolve(request, exclusions=(*request.exclusions, pattern))

    def run(
        self,
        request: RunRequest,
        inputs: Optional[FileList] = None,
        *,
        add_to_study: Optional[Callable[[str], None]] = None,
    ) -> Job[str, int]:
        """Start a run of ``request`` with its ``inputs`` in a job; on the main thread.

        ``inputs`` is the list of files to send, such as ``inputs(request)`` gives it: without
        it, no input file is sent. They are read as they are sent, which can be later: one that
        changed since the job started fails the send with ``InputChangedError``. Those that
        ``FileList.holding`` read are sent as they were then. The run is recorded
        with the ``results`` folder among its exclusions. The files of ``inputs`` in the input
        folder's ``results`` folder are not sent. ``add_to_study`` takes the place of the
        function given to ``RunJobs``, for this run: such as one that keeps the app's own data
        of the run by its ID, before ``run_files`` needs them.

        Return the job. Its result is the run's ID, also for a run that the user canceled: the
        record says how the run stands. Its progress is the bytes of the inputs sent so far, with
        those that the machine had. It fails with the reason when the run is refused or its send
        fails, and with ``RunTakenOverError`` when another computer or app took the run over during
        its send, also after a cancel: the run is then ``taken_over`` here. It fails with
        ``RequestRefusedError`` after a cancel when another session took the run back during its
        send: the run goes on. It fails with ``RequestRefusedError`` too, and no run is made, when
        the machine's name, address, workspace or kind changes during the checks, or the machine is
        removed. Each call starts a run: two clicks start two. To cancel the run, call ``cancel``,
        not the job's ``cancel``.
        """
        return self._start_job(
            self._start,
            self._excluding_results(request),
            self._without_results(inputs),
            add_to_study or self._add_to_study,
        )

    def _without_results(self, inputs: Optional[FileList]) -> Optional[FileList]:
        if inputs is None:
            return None
        return FileList(tuple(file for file in inputs.files if not self._is_result(file)))

    def retry(
        self, run_id: str, resources: Resources, inputs: Optional[FileList] = None
    ) -> Optional[Job[str, int]]:
        """Start the run's next attempt with ``resources`` and ``inputs``; on the main thread.

        Return the job, as ``run`` does, or ``None`` while a retry of the run is being started.
        The attempt is the same run, on its machine, with its environment and command; only
        the resources change. Its send waits for the machine's other sends only, even while an
        earlier attempt is retrieved. Raise ``KeyError`` for a run that isn't recorded, and
        ``RequestRefusedError`` for a run that ``can_retry`` refuses, or that this ``RunJobs``
        takes over now. The job fails with ``RequestRefusedError`` when another session or app
        on this computer starts the same attempt: it sends it now, or has just started it. So it
        does when the machine changes during the checks, as for ``run``: no attempt is made.
        After a send that failed or was canceled, the job first removes the folder that the send
        may have left. It fails with ``RunTakenOverError`` when another computer or app holds the
        run, which is then ``taken_over`` here, and with ``ProviderError`` when the folder can't be
        removed, such as for a run that another computer launched, or that was taken over and
        back: no attempt starts.
        """
        record = self._records.get(run_id)
        inputs = self._without_results(inputs)
        with self._sending_lock:
            if run_id in self._retrying:
                return None
            if run_id in self._taking or not can_retry(record):
                msg = (
                    f"The run {run_id} can't be tried again: it goes on, it completed, another "
                    "computer holds it, it is being taken over, it is abandoned, or the choice "
                    "of its files waits."
                )
                raise RequestRefusedError(msg)
            self._retrying.add(run_id)
        return self._start_job(self._retry, run_id, resources, inputs)

    def results_folder(self, record: RunRecord) -> Path:
        """Return where the attempt's results go, in its input folder.

        It is ``<results>/<run ID>/`` for a run's first attempt, ``<results>/<run ID>.2/`` for
        its second, as ``Attempt.name`` names them.
        """
        return Path(record.run.request.input_folder) / self.results / record.attempt.name

    def relocate(self, run_id: str, folder: Path) -> None:
        """Make ``folder`` the input folder of the run, such as its study's new place.

        Call it on the main thread, and before ``follow`` when the study opens from its new
        place: ``follow`` starts the retrievals at once. Each attempt's ``results_folder``, and
        so its next retrieval, its copies and its retrieved log, are in ``folder`` from now on.
        So are the inputs of a retry. Only the record changes: no file moves, nothing is retrieved,
        and the external inputs keep their paths. A cut retrieval into another folder that the user
        chose still goes on there. The run folder on the machine keeps the old path, which another
        computer that takes the run over records.

        Raise ``KeyError`` for a run that isn't recorded, ``DestinationMissingError`` when
        ``folder`` isn't a folder, and ``RequestRefusedError`` while this ``RunJobs``
        sends, retrieves or copies an attempt of the run, or takes it over, and while another
        session of the app retrieves, copies or takes it over: its files would go to the old
        folder. That session's retrieval goes on until it has removed the run's folder.
        """
        self._records.get(run_id)
        _check_input_folder(run_id, folder)
        claims = _FolderClaims()
        with changed_after(self._records), self._sending_lock, self._transfers_lock:
            self._check_folder_free(run_id)
            try:
                # one whose folder this session removes gets no more file. That folder stays, if a
                # file isn't here
                claims.take(self._records, self._attempts(run_id), removing=self._removing)
                self._records.relocate(run_id, LocalPath(str(folder)))
            finally:
                claims.release()

    def _retrieved_log(self, record: RunRecord) -> Path:
        """Return where the retrieved log is, or would come."""
        chosen = _chosen_folder(record)
        if chosen is not None and in_place(chosen, LOG):
            return chosen / LOG
        return self.results_folder(record) / LOG

    def _attempts(self, run_id: str) -> tuple[Attempt, ...]:
        """Return the run's attempts recorded here."""
        return tuple(record.attempt for record in self._records.attempts(run_id))

    def _check_folder_free(self, run_id: str) -> None:
        """Refuse a new input folder while a job holds the old one; under the two locks.

        A job keeps the record that it started with: its files would go to the old folder.
        """
        names = {record.attempt.name for record in self._records.attempts(run_id)}
        if (
            run_id in self._taking
            or run_id in self._retrying
            or run_id in self._copying
            or names & (set(self._sending) | set(self._retrieving))
        ):
            raise RequestRefusedError(_folder_used(run_id))

    def cancel(self, run_id: str) -> Optional[Job[None, None]]:
        """Cancel the run ``run_id``; on the main thread.

        A run being sent is canceled by the job that sends it, and ``None`` is returned: the
        job stops the send, removes the run folder, and records ``send_canceled``, or
        ``taken_over`` when another computer or app holds the run: its folder then stays. If it
        launches the run at that moment, it cancels it there. Otherwise, a job cancels the run
        on its machine and records the state it ended in: return it, or ``None`` while a cancel
        of the run goes on.

        Raise ``RequestRefusedError`` for a run that ``can_cancel`` refuses, and for a run that
        another session of the app sends, or whose send was cut. A cancel that the connection
        cuts fails, and leaves the run's state as it was. The cancel of a run that another
        computer or app took over fails with ``RunTakenOverError``: the run goes on, and is
        ``taken_over`` here. When another session took the run back during its send, the job
        that sends it fails with ``RequestRefusedError``, and the run goes on: cancel it again.
        """
        with self._sending_lock:
            record = self._records.get(run_id)
            if not can_cancel(record):
                msg = f"The run {run_id} can't be canceled: it has ended, or isn't followed here."
                raise RequestRefusedError(msg)
            send = self._sending.get(record.attempt.name)
            if send is not None and not send.launched:
                send.asked.set()
                send.job.cancel()  # wakes it, in the line or before its next try
                return None
        if record.execution is None and _interrupted(record.transfer):
            msg = (
                f"The run {run_id} can't be canceled here: another session of the app sends it, "
                "or its send was cut. Open the study again to end a send that was cut."
            )
            raise RequestRefusedError(msg)
        with self._canceling_lock:
            if run_id in self._canceling:
                return None
            self._canceling.add(run_id)
        job = self._start_job(self._cancel, record)
        machine = record.run.request.machine
        job.finished.connect(lambda _: self._retrieve_ended(machine))
        return job

    def abandon(self, run_id: str) -> None:
        """Stop following the run here, and let its machine go; on the main thread.

        Each attempt that holds its machine (``can_abandon``) gets the transfer state
        ``abandoned``. Its execution state stays the last one read, and nothing is done on the
        machine: the run and its folder stay there. ``follow_again`` follows it again. Raise
        ``KeyError`` for a run that isn't recorded, and ``RequestRefusedError`` when no
        attempt holds the machine, or while this ``RunJobs`` sends or retrieves one of them.
        Another session of the app, with its own ``RunJobs``, can still send or retrieve it:
        its writes then leave the run abandoned.
        """
        self._records.get(run_id)
        attempts = [record for record in self._records.attempts(run_id) if can_abandon(record)]
        if not attempts:
            msg = f"The run {run_id} can't be abandoned: it no longer holds its machine."
            raise RequestRefusedError(msg)
        names = {record.attempt.name for record in attempts}
        with changed_after(self._records), self._sending_lock, self._transfers_lock:
            if names & (set(self._sending) | set(self._retrieving)):
                msg = (
                    f"The run {run_id} can't be abandoned while it is sent or retrieved: "
                    "wait for the end of its transfer, or cancel its send."
                )
                raise RequestRefusedError(msg)
            for record in attempts:
                attempt = record.attempt
                # one forgotten since the read, a takeover that was refused, holds nothing
                with contextlib.suppress(KeyError), self._records.connection():
                    # a state written since the read, such as removed by a job, stays
                    self._records.set_transfer(
                        attempt,
                        TransferState.abandoned,
                        self._clock(),
                        unless=other_than(record.transfer),
                    )
                    left = self._records.attempt(attempt.run_id, attempt.number).transfer
                    # a choice that a stop cut goes on later, and so does another session's
                    if left is TransferState.abandoned and not _retrieves(record.transfer):
                        self._records.set_choice(attempt, None)

    def follow_again(self, run_id: str) -> Job[str, None]:
        """Follow the abandoned attempts of the run again in a job; on the main thread.

        The job reads each one's folder on the machine first. An attempt that this computer still
        holds is ``sent`` again: the checking task of ``checks`` reads its state, and a session
        retrieves it once it has ended. One that another computer or app took over meanwhile
        is ``taken_over``. One whose send was cut and that this computer holds is ended as Open ends
        it: ``failed``, and its folder removed. When all its inputs were sent, or the run was
        launched or taken over, before the app stopped, it is ``sent`` again instead. It starts if
        all its inputs were sent; otherwise, cancel it, then remove it. The job's result is the
        run's ID. It fails, and the run stays abandoned, when the machine is no longer in the list,
        doesn't answer, or no longer has the folder of a run whose state was read. So it does while
        another session or app still sends the run, or, for a run whose state was never read, locks
        its folder. It fails too when the machine's name, address, workspace or kind changes
        meanwhile, or it is removed: the attempts that it would follow stay abandoned. Raise
        ``KeyError`` for a run that isn't recorded, and ``RequestRefusedError`` for a run with no
        attempt abandoned.
        """
        self._records.get(run_id)
        attempts = tuple(
            record for record in self._records.attempts(run_id) if can_follow_again(record)
        )
        if not attempts:
            msg = f"The run {run_id} can't be followed again: it isn't abandoned."
            raise RequestRefusedError(msg)
        return self._start_job(self._follow_again, run_id, attempts)

    def retrieve(
        self, attempt: Attempt, files: Sequence[RemoteFile], into: Optional[Path] = None
    ) -> Optional[Job[None, int]]:
        """Retrieve ``files`` of a run's attempt in a job, into ``results_folder`` or ``into``.

        In ``into``, a folder that exists, the files come into a folder named after the attempt:
        two runs retrieved there don't mix. The record keeps this choice (``RunRecord.choice``): a
        retrieval that the app's stop cuts goes on with the same files, in the same place. A run
        that stays ``retrieved`` without these files gets its choice of before back.

        Call it on the main thread. Return the job, or ``None`` while a retrieval of the
        attempt goes on, here or in another session or app on this computer: until its last
        state is written, such as ``destination_missing``, or until its folder is removed once
        all retrieved. ``remove_retrieved`` holds it in the same way, and so does a takeover of
        the run.
        Raise ``RequestRefusedError`` for an attempt that ``can_retrieve`` refuses, or whose
        folder is being removed from its machine once all retrieved. The attempt is
        ``waiting_to_retrieve`` once this returns, so that a choice of files ends at once. The
        retrieval waits for the other transfers of its machine. When it fails, the attempt is
        ``failed`` or ``destination_missing``; one that was ``retrieved`` stays so, with the reason,
        and the app shows a notification. Don't call ``job.cancel()``: the next look would start
        the retrieval again.
        """
        with self._transfers_lock:
            if attempt.name in self._retrieving:
                return None
            if attempt.name in self._removing:
                msg = (
                    f"The run {attempt.name} can't be retrieved: every file is here, and its "
                    "folder is being removed from its machine."
                )
                raise RequestRefusedError(msg)
        record = self._records.attempt(attempt.run_id, attempt.number)
        if not can_retrieve(record):
            raise _not_retrievable(attempt)
        return self._start_retrieval(record, tuple(files), into)

    def copy(self, run_id: str, files: Sequence[RemoteFile]) -> Optional[Job[Path, int]]:
        """Copy ``files`` of a run that goes on, in a job, into a new folder of its copies.

        Call it on the main thread. The job's result is the copy's folder, in
        ``results_folder``'s ``copies/``, named after the local time. Return ``None`` while
        a copy of the run goes on, the removal of its copies, or its takeover, here or in another
        session or app on this computer. Raise
        ``RequestRefusedError`` for a run that ``can_copy`` refuses. A file that the run writes
        meanwhile can come incomplete.
        """
        record = self._records.get(run_id)
        if not can_copy(record):
            msg = (
                f"The run {run_id} can't be copied: it is being sent, it has ended, or it isn't "
                "followed here."
            )
            raise RequestRefusedError(msg)
        with self._sending_lock, self._transfers_lock:
            if run_id in self._copying or run_id in self._taking:
                return None
            claim = self._records.claim_copies(record.attempt)
            if claim is None:
                return None
            self._copying.add(run_id)
        try:
            # read again, once claimed: another session can have changed its input folder since
            record = self._records.attempt(run_id, record.attempt.number)
            job = self._main_view.jobs.start(self._copy, record, tuple(files), claim)
        except BaseException:  # no job lets the copies go
            self._end_copying(run_id, claim)
            raise
        total = _size(files)
        # the stream counts tar's headers too: the files' bytes are fewer
        job.progress.connect(
            lambda done: self.transfer_progress.emit(run_id, min(done, total), total)
        )
        return job

    def copies(self, run_id: str) -> tuple[Path, ...]:
        """Return the folders of the run's copies, the oldest first."""
        folder = self.results_folder(self._records.get(run_id)) / COPIES_FOLDER
        if not folder.is_dir():
            return ()
        return tuple(sorted(path for path in folder.iterdir() if _is_copy(path)))

    def remove_copies(self, run_id: str) -> Job[None, None]:
        """Remove the folders of the run's copies in a job; on the main thread.

        Only the folders that ``copy`` names are removed, with what they hold. The
        ``copies/`` folder goes too once it is empty. The run can go on. Raise
        ``RequestRefusedError`` while a session or app on this computer copies its files, removes
        its copies, or takes it over.
        """
        attempt = self._records.get(run_id).attempt
        with self._transfers_lock:
            claim = None if run_id in self._copying else self._records.claim_copies(attempt)
            if claim is None:
                msg = (
                    f"The copies of the run {run_id} can't be removed while its files are copied, "
                    "its copies removed, or the run taken over: wait for the end."
                )
                raise RequestRefusedError(msg)
            # held until the removal ends: it would delete the folder of a copy started meanwhile
            self._copying.add(run_id)
        try:
            # read once claimed: the run's input folder no longer changes
            folder = self.results_folder(self._records.get(run_id)) / COPIES_FOLDER
            return self._main_view.jobs.start(self._remove_copies, run_id, folder, claim)
        except BaseException:  # no job lets the copies go
            self._end_copying(run_id, claim)
            raise

    def _end_copying(self, run_id: str, claim: FileClaim) -> None:
        """Let the run's copies go: another copy, or their removal, can start."""
        with self._transfers_lock:
            self._copying.discard(run_id)
            claim.release()

    def remove(self, runs: Sequence[StoredRun]) -> Job[None, None]:
        """Remove the folders of ``runs`` from their machines in a job; on the main thread.

        A run recorded here gets the transfer state ``removed``. A run that its machine
        refuses to remove, as one that goes on or that another computer or app holds, is left as
        it is, and the others are removed: the job then fails with the first refusal. A
        machine that doesn't answer fails the job at once.
        """
        return self._main_view.jobs.start(self._remove, tuple(runs))

    def remove_retrieved(self, runs: Sequence[StoredRun]) -> Job[None, None]:
        """Remove the folders of retrieved ``runs`` as ``remove``, if their results are still here.

        A run stays on its machine when a file that this computer retrieved is no longer whole
        in the run's results folder, nor in the one that the user chose for its last retrieval
        (``RunRecord.choice``). So does a run whose files retrieved aren't known, one that a
        session retrieves, and one that ``remove`` refuses. The others are removed: the job then
        fails with ``RequestRefusedError``, which names each run that stays, with the reason. A
        machine that doesn't answer fails the job at once. The files that the user left on the
        machine are removed with the folder.
        """
        return self._main_view.jobs.start(self._remove_retrieved, tuple(runs))

    def take_over(
        self,
        run: StoredRun,
        folder: Path,
        *,
        add_to_study: Optional[Callable[[str], None]] = None,
    ) -> Job[str, None]:
        """Make this computer hold ``run`` in a job, record it, and follow it; on the main thread.

        ``folder`` becomes the run's input folder here, as with ``relocate``: its results go
        into its ``results`` folder. The folder in the run's request is a path of the computer
        that started it. A run that this computer recorded before, such as one it started,
        keeps its record, with ``folder`` as the input folder of all its attempts.

        ``add_to_study`` takes the place of the function given to ``RunJobs``, for this run, as
        in ``run``. It is called in the job's thread, once the run is recorded and before
        anything of it is retrieved. When it raises, the job fails and nothing is retrieved:
        this computer holds the run, and another ``take_over`` adds it.

        The job's result is the run's ID. The checking task of ``checks`` then follows the run, and
        a session retrieves it once it has ended: at once, for a run that has already ended. Raise
        ``DestinationMissingError`` when ``folder`` isn't a folder, and ``RequestRefusedError``
        while this ``RunJobs`` sends, retrieves or copies an attempt of the run, or takes it over,
        and while another session of the app retrieves, copies or takes it over: the machine isn't
        asked then. When another session's send of the run ends in its retrieval during the job, the
        job fails with this error. So it does when the machine's name, address, workspace or kind
        changes meanwhile, or the machine is removed. This computer then holds the run: take it over
        again once the machine has its old settings back. Files that this computer retrieved before
        are retrieved again, unless they are in ``folder``'s results already.
        """
        run_id = run.attempt.run_id
        _check_input_folder(run_id, folder)
        claims = _FolderClaims()
        with self._sending_lock, self._transfers_lock:
            self._check_folder_free(run_id)
            # before the claims: a session that they refuse finds the takeover to wait for
            ended = self._checks.start_takeover(run_id)
            try:
                claims.take(self._records, (*self._attempts(run_id), run.attempt))
            except BaseException:
                claims.release()
                self._checks.end_takeover(run_id, ended)
                raise
            self._taking[run_id] = ended
        try:
            return self._start_job(
                self._take_over,
                run,
                LocalPath(str(folder)),
                add_to_study or self._add_to_study,
                claims,
            )
        except BaseException:  # no job lets the run go
            self._end_takeover(run_id, claims)
            raise

    def log(self, run_id: str, number: Optional[int] = None) -> LogStream:
        """Return the stream of the log of the run's attempt ``number``, for ``stream_log``.

        Without ``number``, the run's last attempt. Raise ``KeyError`` for an attempt that
        isn't recorded, ``RequestRefusedError`` when its machine is no longer in the list
        of machines, and ``MachinesError`` for one that this computer can't reach, such as a WSL
        machine.
        """
        record = (
            self._records.get(run_id) if number is None else self._records.attempt(run_id, number)
        )
        return LogStream(
            self.provider(record.run.request.machine),
            record.ref,
            retrieved=self._retrieved_log(record),
            line_reader=self._line_reader,
        )

    def start_next(self, run_id: str) -> None:
        """Move the run's last attempt to the front of its machine's line; on the main thread.

        Its machine's check launches it first once its cores are free. Until then, no other run of
        the app takes a core that it may use, so cores can stay free meanwhile. This holds for the
        last run moved only: starting another run next ends it for the one before. A run of another
        app can still take the cores. The place is recorded: it holds after Open, and for each
        session.

        Raise ``KeyError`` for a run that isn't recorded, and ``RequestRefusedError`` for a run
        whose record doesn't say that it waits for its cores (``can_start_next``). A run that a
        check has just launched still says so until the next check reads it: its move only stops
        keeping the cores for the run moved before.
        """
        record = self._records.get(run_id)
        if not self._records.move_ahead(record.attempt):
            msg = f"The run {run_id} can't start next: it doesn't wait for its cores."
            raise RequestRefusedError(msg)

    def follow(self, run_ids: Iterable[str]) -> None:
        """Follow the study's runs again, such as after Open: call it on the main thread.

        The service of ``checks`` goes on checking the runs that go on. ``follow`` starts again the
        look for the ended runs, which Open cancels. A run whose send the app's stop cut is marked
        failed, and its folder is removed from the machine. When another computer or app took it
        over, it is ``taken_over``, and its folder stays. When the machine doesn't answer, or
        another app locks the folder, the run stays as it is, for the next Open. A send, a launch or
        a retrieval that another session or app on this computer holds the claim of goes on there,
        and is left alone (``RunRecordTable.claim``). A takeover, a cancel or another job of this
        session that Open dropped goes on: ``follow`` looks for the ended runs again as soon as it
        ends. The app's ``transfer_ended`` is called again, in a job, for each attempt whose
        transfer has ended.
        """
        interrupted: list[RunRecord] = []
        ended: set[str] = set()
        records = tuple(self._recorded(run_ids))
        for record in records:
            with self._sending_lock:
                if record.attempt.name in self._sending or record.run.id in self._taking:
                    continue  # Open dropped its job's outcome: the job goes on
            if _interrupted(record.transfer):
                interrupted.append(record)
                continue
            if record.execution is not None and record.execution.execution.ended:
                ended.add(record.run.request.machine)
                continue
            if record.execution is None and _launch_cut(record.transfer):
                self._unknown_launch(record)
        self._resume(ended, interrupted, records)

    def _unknown_launch(self, record: RunRecord) -> None:
        """Note that whether ``record``'s sent run started, only its folder knows.

        Unless another session or app launches it now: it holds the attempt's claim.
        """
        claim = self._records.claim(record.attempt)
        if claim is None:
            return
        try:
            # read again, once claimed: its launch may have just ended
            now = self._records.attempt(record.run.id, record.attempt.number)
            if now.execution is None and _launch_cut(now.transfer):
                state = RunState(ExecutionState.unknown, self._clock())
                self._records.observe(record.attempt, state)
        except KeyError:
            pass  # forgotten since the read: another session's takeover was refused
        finally:
            claim.release()

    def _resume(
        self, ended: set[str], interrupted: Sequence[RunRecord], records: Sequence[RunRecord]
    ) -> None:
        """Start what ``follow`` found to do: the retrievals, the ends and the calls.

        Open canceled the look for the runs that ended: it starts again.
        """
        with self._going_on_lock:
            # before the look: it reads what a job that has ended since wrote
            going_on = frozenset(self._going_on)
        with self._transfers_lock:
            self._waits.clear()  # the user can have freed the disk: try each run at once
        self._looking.start()
        self._wait_for(going_on)
        self._retrieve_ended(*sorted(ended))
        if interrupted:
            self._main_view.jobs.start(self._end_cut_sends, tuple(interrupted))
        if self._transfer_ended is not None:
            self._main_view.jobs.start(self._ended_before, records)

    def _recorded(self, run_ids: Iterable[str]) -> Iterator[RunRecord]:
        """Return the records of each attempt of ``run_ids`` recorded here.

        A run of a study from another computer isn't recorded here: it is left out.
        """
        for run_id in run_ids:
            yield from self._records.attempts(run_id)

    def _is_result(self, file: ListedFile) -> bool:
        return file.name.parts[:2] == (*INPUTS.parts, self.results)

    def provider(self, name: str) -> Provider:
        """Return the provider of the machine ``name``, which acts as this app's computer.

        Raise ``RequestRefusedError`` when the machine is no longer in the list of machines,
        and ``MachinesError`` for one that this version can't reach.
        """
        return self._checks.provider(name)

    def _start(
        self,
        job: Job[str, int],
        request: RunRequest,
        inputs: Optional[FileList],
        add_to_study: Callable[[str], None],
    ) -> str:
        """Check, record, send and launch a run, in a job's thread; return its ID."""
        inputs = _dated(inputs)
        provider = self._checks.held(self.provider(request.machine))
        self._check_start(job, provider, request)
        attempt, send = self._record(job, provider, request)
        run_id = attempt.run_id
        try:
            self._refuse_changed(provider, send, attempt)
            self._deliver(send, provider, attempt, inputs, lambda: add_to_study(run_id))
        finally:
            self._end_send(send, attempt)
        return run_id

    def _refuse_changed(self, provider: Provider, send: _Send, attempt: Attempt) -> None:
        """Refuse an attempt just recorded if its machine changed during its checks.

        Nothing of it stays: its folder would be where no check looks for it.
        """
        try:
            refuse_changed(self._checks, provider)
        except BaseException:
            forget = partial(withdraw, self._records, attempt, TransferState.waiting_to_send)
            self._let_go(send, attempt, forget, ask=False)
            raise

    def _check_start(self, job: Job[str, int], provider: Provider, request: RunRequest) -> None:
        """Refuse a run before it is recorded: nothing of it stays."""
        provider.check(request)
        # a machine that doesn't answer refuses the run before it is recorded (§13), and so
        # does an input from an earlier run that can't be copied, such as one removed since
        provider.reach()
        provider.check_earlier(request)
        # Open or New came during the checks: the study that asked for the run is gone
        job.raise_if_canceled()

    def _retry(
        self, job: Job[str, int], run_id: str, resources: Resources, inputs: Optional[FileList]
    ) -> str:
        """Check, record, send and launch the run's next attempt, in a job's thread.

        The run stays in ``_retrying`` until its send lets it go, or until a check refuses it.
        """
        record: Optional[RunRecord] = None
        try:
            inputs = _dated(inputs)
            record = self._records.get(run_id)
            provider, attempt = self._next_attempt(job, record, resources)
            # marked before it is recorded: an Open that reads the record leaves its send alone
            send = self._mark(job, attempt, retry=True)
        except BaseException as error:
            ended: Optional[_EndedCall] = None
            # in one step, as _let_go does: the state allows a takeover at once
            with changed_after(self._records), self._sending_lock, self._ended_turns:
                self._retrying.discard(run_id)
                if record is not None and isinstance(error, RunTakenOverError):
                    self._records.set_transfer(
                        record.attempt,
                        TransferState.taken_over,
                        self._clock(),
                        reason=str(error),
                        # another session can have taken the run back meanwhile
                        unless=other_than(record.transfer),
                    )
                    ended = self._ask_ended(record.attempt)
            if ended is not None:
                self._call_in_turn(ended)
            raise
        try:
            try:
                self._records.add_attempt(attempt, self._clock())
            except AttemptTakenError as error:
                # another session or app made it, and sent it, during this one's checks: the
                # attempt is that one's, and so is the call of ``transfer_ended``
                self._let_go(send, attempt, lambda: None, ask=False)
                msg = (
                    "Another session or app on this computer has just started the run "
                    f"{attempt.name}."
                )
                raise RequestRefusedError(msg) from error
            self._refuse_changed(provider, send, attempt)
            self._deliver(send, provider, attempt, inputs)
        except RunFolderExistsError as error:
            if send.tried:
                raise  # the attempt is failed: its next retry finds who holds the folder
            if self._records.attempts(run_id)[-1].attempt.number == attempt.number:
                raise RequestRefusedError(_not_its_own(attempt)) from error
            msg = (
                f"Another computer started the attempt {attempt.number} of the run {run_id}. "
                "Take it over from the Machines screen to follow it here."
            )
            raise RequestRefusedError(msg) from error
        finally:
            self._end_send(send, attempt)
        return run_id

    def _next_attempt(
        self, job: Job[str, int], record: RunRecord, resources: Resources
    ) -> tuple[Provider, Attempt]:
        """Check the run's next attempt before it is recorded: nothing of it stays.

        A send that failed here can have left its folder on the machine. It is removed: no
        other computer can then launch it beside this attempt. Raise ``RunTakenOverError``
        when another computer holds it, and ``ProviderError`` when its run was launched, or
        taken over and back.
        """
        if not can_retry(record):
            # it changed since the click, such as taken over
            msg = f"The run {record.run.id} can't be tried again now."
            raise RequestRefusedError(msg)
        provider = self._checks.held(self.provider(record.run.request.machine))
        attempt = provider.next_attempt(record.attempt, resources)
        self._check_start(job, provider, attempt.request)
        for earlier in self._records.attempts(record.run.id)[:-1]:
            if earlier.execution is None and _never_launched(earlier.transfer):
                # one that Retry left there, before it removed them: the machine would refuse the
                # new attempt while that one can start. One that it refuses to remove stays
                with contextlib.suppress(ProviderError, UnreadableError):
                    _remove_unless_taken(provider, earlier.ref)
        if record.execution is None:
            # without its request.json, no computer can take it over
            with contextlib.suppress(UnreadableError):
                _remove_unless_taken(provider, record.ref)
        return provider, attempt

    def _deliver(
        self,
        send: _Send,
        provider: Provider,
        attempt: Attempt,
        inputs: Optional[FileList],
        first: Callable[[], None] = lambda: None,
    ) -> None:
        """Call ``first``, then send and launch a recorded attempt that ``_mark`` marked.

        A cancel of the user stops it, and is recorded: it is no failure of the job.
        """
        try:
            first()
            provider = self._checks.logged(provider, attempt)
            self._send_in_line(send, provider, attempt, inputs)
        except Exception as error:
            # what a cancel can raise, or a drop that it crossed. Any other error is the run's
            stopped = (_SendCanceledError, JobCanceledError, TransportError)
            if send.asked.is_set() and isinstance(error, stopped):
                self._end_canceled(send, provider, attempt)
                return
            if isinstance(error, RunTakenOverError):
                self._end_taken(send, attempt, error, TransferState.sending)
                raise
            if send.retry and not send.tried and isinstance(error, RunFolderExistsError):
                # another computer made this attempt first: it is theirs, to take over
                # taken over already in another session of this app, its record stays
                self._let_go(
                    send, attempt, lambda: self._records.forget(attempt, unless=_NOT_SENDING)
                )
                raise
            reason = str(error)
            if isinstance(error, JobCanceledError):
                reason = "The app stopped, or opened another study, before it sent the run."
            self._let_go(
                send,
                attempt,
                lambda: self._records.set_transfer(
                    attempt,
                    TransferState.failed,
                    self._clock(),
                    reason=reason,
                    unless=_NOT_SENDING,
                ),
            )
            raise
        try:
            self._launch(provider, attempt)
        finally:
            # also when the launch can't be recorded: ``cancel`` left the user's cancel to this job
            self._cancel_if_asked(send, provider, attempt)

    def _cancel_if_asked(self, send: _Send, provider: Provider, attempt: Attempt) -> None:
        """Cancel a launched run on its machine if the user asked it during the launch."""
        with self._sending_lock:
            send.launched = True  # from here on, a cancel goes to the run on its machine
            asked = send.asked.is_set()
            if asked:
                with self._canceling_lock:
                    self._canceling.add(attempt.run_id)  # a second cancel waits for this one
        if asked:
            try:
                self._cancel_launched(provider, attempt)
            finally:
                with self._canceling_lock:
                    self._canceling.discard(attempt.run_id)

    def _end_taken(
        self, send: _Send, attempt: Attempt, error: RunTakenOverError, now: TransferState
    ) -> None:
        """Record that another computer took the run over during its send: it is no failure.

        Only over ``now``, the state before the holder was read: another session can have taken
        the run back since.
        """
        self._let_go(
            send,
            attempt,
            lambda: self._records.set_transfer(
                attempt,
                TransferState.taken_over,
                self._clock(),
                reason=str(error),
                unless=(*_LEFT, *other_than(now)),
            ),
        )

    def _end_canceled(self, send: _Send, provider: Provider, attempt: Attempt) -> None:
        """Record that the user canceled the attempt before its launch, its folder removed.

        Raise ``RunTakenOverError``, once recorded, for a run that another computer holds, and
        ``RequestRefusedError`` for one that another session took back: it stays as it is.
        """
        reason = None
        record = self._records.attempt(attempt.run_id, attempt.number)
        if _taken_back(record.transfer) and not let_go(record.transfer):
            msg = (
                f"The send of the run {attempt.name} is canceled, but another session took the "
                "run over again: cancel it once more."
            )
            raise RequestRefusedError(msg)
        if record.transfer is not TransferState.waiting_to_send:  # else it has no folder
            try:
                _remove_unless_taken(provider, record.ref)
            except RunTakenOverError as error:
                self._end_taken(send, attempt, error, record.transfer)
                raise
            except (TransportError, ProviderError, UnreadableError) as error:
                reason = f"Its folder may still be on the machine: {error}"
        self._let_go(
            send,
            attempt,
            lambda: self._records.set_transfer(
                attempt,
                TransferState.send_canceled,
                self._clock(),
                reason=reason,
                unless=_NOT_SENDING,
            ),
        )

    def _taken_back(self, attempt: Attempt) -> bool:
        """Return whether another session took the run back, or removed it, during its send."""
        return _taken_back(self._records.attempt(attempt.run_id, attempt.number).transfer)

    def _mark(self, job: Job[str, int], attempt: Attempt, *, retry: bool = False) -> _Send:
        """Mark ``attempt`` as sent or launched by ``job``: Open leaves it alone.

        Take its claim too, for the other sessions and apps. Raise ``RequestRefusedError``
        while another holds it, such as one that tries the run again at the same time.
        """
        claim = self._records.claim(attempt)
        if claim is None:
            msg = f"Another session or app on this computer is sending the run {attempt.name}."
            raise RequestRefusedError(msg)
        send = _Send(attempt.request.machine, job, claim, retry=retry)
        with self._sending_lock:
            self._sending[attempt.name] = send
        return send

    def _unmark(self, attempt: Attempt) -> None:
        """Let Open read ``attempt`` again: a run ID taken, before anything was sent."""
        with self._sending_lock:
            send = self._sending.pop(attempt.name)
        send.claim.release()

    def _let_go(
        self, send: _Send, attempt: Attempt, write: Callable[[], None], *, ask: bool = True
    ) -> None:
        """Write a send's last state with ``write``, and let the attempt go, in one step.

        A click that the state allows, such as Retry or a new input folder, is then never
        refused while ``transfer_ended`` runs: its call comes after (``_end_send``), unless
        not ``ask``, for an attempt that isn't this send's. Once only.
        """
        # under the turns' lock too: a call that ends meanwhile sees this one's turn taken
        with changed_after(self._records), self._sending_lock, self._ended_turns:
            if send.let_go:
                return
            write()
            del self._sending[attempt.name]
            send.claim.release()  # once its state is written: a session that takes it reads it
            if send.retry:
                self._retrying.discard(attempt.run_id)
            send.let_go = True
            send.ended = self._ask_ended(attempt) if ask else None

    def _end_send(self, send: _Send, attempt: Attempt) -> None:
        """Let the attempt go once its send and launch ended, then call ``transfer_ended``."""
        self._let_go(send, attempt, lambda: None)
        if send.ended is not None:
            self._call_in_turn(send.ended)

    def _record(
        self, job: Job[str, int], provider: Provider, request: RunRequest
    ) -> tuple[Attempt, _Send]:
        """Record a new run of ``request``, with a new ID while the one drawn is taken.

        The attempt returned is marked (``_mark``): ``_end_send`` lets it go once its send ended.
        """
        for retry in range(_NEW_IDS):  # pragma: no branch (it returns or raises)
            attempt = provider.new_attempt(request)
            run = Run(id=attempt.run_id, request=request, computer=provider.computer)
            # marked before it is recorded: an Open that reads the record leaves its send alone
            send = self._mark(job, attempt)
            try:
                self._records.add(run, attempt, self._clock())
            except RunIdTakenError:
                self._unmark(attempt)
                if retry == _NEW_IDS - 1:  # pragma: no cover (32 random bits, taken 3 times)
                    raise
            except BaseException:  # pragma: no cover (no test makes the records' write fail)
                self._unmark(attempt)  # its claim too: no session nor app would read it again
                raise
            else:
                return attempt, send
        raise AssertionError  # pragma: no cover (the loop returns or raises)

    def _launch(self, provider: Provider, attempt: Attempt) -> None:
        """Launch a sent run; a run that can't start yet is left for the checking job.

        So is any run while the cores are kept for the one that the user started next: the check
        knows which cores this one may take. No core is kept when the last launch of the run
        started next failed for another reason, such as a full disk: free cores wouldn't start it.
        """
        ahead = started_next(self._records, attempt.request.machine)
        if ahead is not None and ahead.execution is not None and ahead.execution.reason is None:
            waits = RunState(ExecutionState.waiting_for_cores, self._clock())
            self._records.observe(attempt, waits)
            return
        try:
            provider.launch(attempt)
        except WaitingForCoresError:
            state = RunState(ExecutionState.waiting_for_cores, self._clock())
        except (ProviderError, BookingError, TransportError) as error:
            # the run is sent, and run.sh may still start: the checking job reads it
            state = RunState(ExecutionState.unknown, self._clock(), reason=str(error))
        else:
            state = RunState(ExecutionState.unknown, self._clock())
        self._records.observe(attempt, state)

    def _send_in_line(
        self, send: _Send, provider: Provider, attempt: Attempt, inputs: Optional[FileList]
    ) -> None:
        """Send the attempt once the machine's other sends have ended."""

        def waiting(place: int) -> None:
            reason = T("{count} sends to this machine before it").format(count=place)
            self._records.set_transfer(
                attempt, TransferState.waiting_to_send, self._clock(), reason, unless=_NOT_SENDING
            )

        size = 0 if inputs is None else inputs.total
        with self._slot(send.job, self._sends, send.machine, size, waiting):
            self._send(send, provider, attempt, inputs)

    def _send(
        self, send: _Send, provider: Provider, attempt: Attempt, inputs: Optional[FileList]
    ) -> None:
        """Send the run and its app's files, again from the start after a dropped connection.

        Raise ``RunTakenOverError`` when another computer took the run over during a send that
        failed here: its folder is that computer's.
        """
        files = None if self._run_files is None else self._run_files(attempt)
        total = 0 if inputs is None else inputs.total
        shown = -math.inf  # when the bytes sent were last shown

        def progress(done: int) -> None:
            nonlocal shown
            send.raise_if_asked()
            now = time.monotonic()
            # each block calls it: the main thread shows a few a second, and the last
            if now - shown >= _SHOW_EVERY_S or done >= total:
                shown = now
                send.job.report_progress(done)
                send.job.call_on_main_thread(lambda: self._report(attempt, done, total))

        delay = SEND_RETRY_DELAY_S
        failure: Optional[Exception] = None  # the last try's
        began = self._clock()  # not time.monotonic, which stops while the computer sleeps
        for retry in range(SEND_RETRIES + 1):  # pragma: no branch (it breaks or raises)
            send.raise_if_asked()
            self._records.set_transfer(
                attempt, TransferState.sending, self._clock(), unless=_NOT_SENDING
            )
            self._check_its_own(send, attempt, failure)
            if failure is not None and self._clock() - began > SEND_LIMIT:
                msg = (
                    f"The send of the run {attempt.name} began more than a day ago: it isn't tried "
                    f"again. Its last try failed: {failure}"
                )
                raise RequestRefusedError(msg) from failure
            try:
                provider.send(attempt, inputs, progress, files)
            except (RunFolderExistsError, _SendCanceledError):
                raise  # the folder isn't this send's; or _end_canceled removes it
            except Exception as error:
                failure = error
                again = (
                    isinstance(error, TransportError)
                    and retry < SEND_RETRIES
                    and send.job.sleep(delay)
                )
                delay *= 2
                send.tried = True
                # a cancel removes the folder itself (_end_canceled)
                if not (send.asked.is_set() and isinstance(error, TransportError)):
                    self._remove_failed(provider, attempt, error)
                if not again:
                    raise
            else:
                break
        # the last look: a cancel that comes once the run is recorded sent ends it on its machine,
        # after its launch. The run can then be another session's, which took it back
        send.raise_if_asked()
        self._records.set_transfer(attempt, TransferState.sent, self._clock(), unless=_NOT_SENDING)

    def _check_its_own(self, send: _Send, attempt: Attempt, failure: Optional[Exception]) -> None:
        """Raise ``failure``, the last try's error, if another session took the run back.

        Without a try yet, another computer made the attempt while this retry waited in line. A
        new run can't be taken over before its first try: its record isn't read.
        """
        if (send.retry or failure is not None) and self._taken_back(attempt):
            raise failure or RequestRefusedError(_not_its_own(attempt))

    def _remove_failed(self, provider: Provider, attempt: Attempt, error: Exception) -> None:
        """Remove the folder of a send that failed with ``error``, if it is still there.

        The send removed it, unless the drop cut that removal too, or another computer took the
        run over: raise ``RunTakenOverError`` then. A folder that stays for another reason makes
        the next try fail, with the reason. The folder of a run that another session took back
        stays, and also when the record can't be read: ``error`` is the job's outcome then, unless
        a newer version of the app updated the records.
        """
        try:
            if self._taken_back(attempt):
                return
            _remove_unless_taken(
                provider, RunRef(machine=provider.machine.name, folder=attempt.folder)
            )
        except RunTakenOverError as taken:
            raise taken from error
        except (TransportError, ProviderError, UnreadableError, sqlite3.Error):
            pass

    def _claim_ended_send(self, attempt: Attempt) -> FileClaim:
        """Claim an attempt to follow again; refuse while another session or app still sends it.

        It would be ``sending`` once its send has ended: Open would take it for a cut send, and
        remove a run that waits for its cores.
        """
        claim = self._records.claim(attempt)
        if claim is None:
            msg = (
                f"Another session or app on this computer still sends the run {attempt.name}: "
                "follow it again once its send has ended."
            )
            raise RequestRefusedError(msg)
        return claim

    def _follow_again(self, _job: Job[str, None], run_id: str, records: Sequence[RunRecord]) -> str:
        """Follow the abandoned attempts again, once their folders are read; in a job's thread."""
        try:
            with contextlib.ExitStack() as claims:
                for record in records:
                    if record.execution is None:
                        claims.callback(self._claim_ended_send(record.attempt).release)
                # read again, once claimed: a send that has just ended wrote its run's state
                now = [self._records.attempt(run_id, record.attempt.number) for record in records]
                self._follow_claimed_again(now)
        finally:  # also when the machine changed: an attempt can have ended all the same
            for record in records:
                self._ended(record.attempt)
        return run_id

    def _follow_claimed_again(self, records: Sequence[RunRecord]) -> None:
        """Follow the abandoned attempts again, once those without a state are claimed."""
        provider = self.provider(records[0].run.request.machine)
        # every folder is read before any state is written: a failure leaves the run abandoned.
        # The folder is the authority: it is still there, and says which computer holds it
        ends: list[tuple[TransferState, Optional[str]]] = []
        for record in records:
            # not results(): its list of the files fails when the run removes one meanwhile
            observed = provider.observe([record.ref]).get(record.ref)
            taken = taken_error(record.ref, observed, provider.computer)
            whole = (  # sent, and not launched
                observed is not None
                and observed.holder is not None
                and taken is None
                and observed.state.execution is ExecutionState.waiting_for_cores
            )
            if record.execution is None and not whole:
                # its send was cut: it ends as Open ends it, maybe without a folder. Or the app
                # stopped once the run was launched or taken over
                transfer, reason, kept = self._cut_end(record, provider)
                ends.append((TransferState.sent, None) if kept else (transfer, reason))
            elif taken is not None:
                ends.append((TransferState.taken_over, str(taken)))
            elif observed is None or observed.holder is None:
                raise RemoteCopyGoneError(record.ref)
            else:
                ends.append((TransferState.sent, None))
        for record, (transfer, end) in zip(records, ends):
            self._records.set_transfer(
                record.attempt,
                transfer,
                self._clock(),
                reason=end,
                # an attempt that is no longer abandoned, such as removed meanwhile, stays
                unless=other_than(TransferState.abandoned),
            )
        followed = [
            record for record, (transfer, _) in zip(records, ends) if transfer is TransferState.sent
        ]
        try:
            refuse_changed(self._checks, provider)
        except BaseException:
            for record in followed:
                unfollow(self._records, record.attempt, TransferState.abandoned, self._clock())
            raise
        for record in followed:
            if record.execution is None:
                # as Open does: the checks read whether it started
                self._records.observe(
                    record.attempt, RunState(ExecutionState.unknown, self._clock())
                )

    def _cancel(self, _job: Job[None, None], record: RunRecord) -> None:
        """Cancel a run, then record the state it ended in; in a job's thread."""
        try:
            provider = self._checks.logged(
                self.provider(record.run.request.machine), record.attempt
            )
            self._cancel_launched(provider, record.attempt)
        finally:
            with self._canceling_lock:
                self._canceling.discard(record.run.id)
            self._ended(record.attempt)  # a run that another computer took over

    def _cancel_launched(self, provider: Provider, attempt: Attempt) -> None:
        """Cancel a launched attempt, then record the state it ended in.

        Raise ``RunTakenOverError``, once recorded, for a run that another computer holds.
        """
        ref = RunRef(machine=provider.machine.name, folder=attempt.folder)
        takeovers = self._checks.takeovers()
        try:
            provider.cancel(ref)
        except RunTakenOverError as error:
            self._checks.taken_over(self._records, attempt, error, takeovers)
            raise
        # the cancel returns once the run has ended: its end, or a crossing exit code
        state = provider.states([ref]).get(ref)
        if state is not None:
            self._records.observe(attempt, state)

    def _remove(self, _job: Job[None, None], runs: Sequence[StoredRun]) -> None:
        """Remove each run's folder, and record the runs removed; in a job's thread."""
        providers: dict[str, Provider] = {}
        refusals: list[Exception] = []
        for run in runs:
            machine = run.ref.machine
            provider = providers.get(machine) or providers.setdefault(
                machine, self.provider(machine)
            )
            # refused once a newer app updated the records: this one couldn't record the removal
            self._records.attempts(run.attempt.run_id)
            try:
                provider.remove(run.ref)
            except (ProviderError, UnreadableError) as error:
                refusals.append(error)  # this run only: it goes on, or another computer holds it
            else:
                self._removed(run)
        if refusals:
            raise refusals[0]

    def _remove_retrieved(self, _job: Job[None, None], runs: Sequence[StoredRun]) -> None:
        """Remove the retrieved runs whose files are still here; in a job's thread."""
        providers: dict[str, Provider] = {}
        #: the runs that stay, by reason
        stay: dict[str, list[str]] = {}
        for run in runs:
            machine = run.ref.machine
            provider = providers.get(machine) or providers.setdefault(
                machine, self.provider(machine)
            )
            try:
                reason = self._remove_whole(provider, run)
            except (ProviderError, UnreadableError, OSError) as error:
                reason = str(error)
            if reason is not None:
                stay.setdefault(reason, []).append(run.attempt.name)
        if stay:
            reasons = [f"{', '.join(names)}: {reason}" for reason, names in stay.items()]
            raise RequestRefusedError("\n".join(["These runs stay on their machine.", *reasons]))

    def _remove_whole(self, provider: Provider, run: StoredRun) -> Optional[str]:
        """Remove the folder of a retrieved ``run`` if its files are still here, and record it.

        Else, return why it stays: a file still to come would go with the folder, or a file here
        no longer would have no other copy.
        """
        lost = (
            "Results retrieved from it are no longer whole on this computer. Retrieve them again, "
            'or select the run and click "Remove runs".'
        )
        run_id, number = run.attempt.run_id, run.attempt.number
        try:
            with self._transfers_lock:  # a retrieval that ends writes its state, then lets it go
                claim = self._records.claim(self._records.attempt(run_id, number).attempt)
        except KeyError:  # not recorded here: nobody knows where its files came
            return lost
        if claim is None:
            return "It is being retrieved, or removed."
        try:
            # read once claimed: the user can have asked for other files since the click
            record = self._records.attempt(run_id, number)
            if record.transfer is TransferState.removed:
                return None  # by another session, since the click
            if record.transfer is not TransferState.retrieved:
                return "Its results aren't all retrieved. Retrieve them again."
            if not self._still_here(provider, run.ref, record):
                return lost
            provider.remove(run.ref)
            self._removed(run)
            return None
        finally:
            claim.release()

    def _still_here(self, provider: Provider, ref: RunRef, record: RunRecord) -> bool:
        """Return whether the files that this computer retrieved from the run are whole here.

        ``ref`` is the folder to remove: the record can name it by a path that is gone.
        """
        try:
            results = provider.results(ref)
        except RemoteCopyGoneError:
            return True  # nothing is left to lose: the removal records it
        retrieved = results.retrieved_by(provider.computer)
        if results.files and not retrieved:  # such as a ``retrieved`` file that can't be read
            return False
        retrieved |= record.received  # the machine can have failed to note some
        files = [file for file in results.files if file.name in retrieved]
        return self._keep_on_disk(record, files)

    def _removed(self, run: StoredRun) -> None:
        """Record that the folder of ``run`` is removed, if this computer records its attempt.

        A run of another computer, never taken over here, isn't recorded.
        """
        for record in self._records.attempts(run.attempt.run_id):
            # not by its folder: the computer that sent it can name it by another path
            if (record.ref.machine, record.attempt.number) != (
                run.ref.machine,
                run.attempt.number,
            ):
                continue
            # at once: ended and not removed, a session would retrieve it
            with self._records.connection():
                self._records.set_transfer(record.attempt, TransferState.removed, self._clock())
                if run.state is not None:  # its end, that no check has read yet
                    self._records.observe(record.attempt, run.state)

    def _take_over(
        self,
        _job: Job[str, None],
        run: StoredRun,
        folder: LocalPath,
        add_to_study: Callable[[str], None],
        claims: _FolderClaims,
    ) -> str:
        """Hold the run here, record it, and read its state; in a job's thread."""
        run_id = run.attempt.run_id
        try:
            provider = self.provider(run.ref.machine)
            attempt = provider.take_over(run.ref)
            # those that another session sent as the takeover began: it can retrieve them since
            claims.take(self._records, self._attempts(run_id))
            before = self._record_taken(run, attempt, folder)
            self._refuse_changed_takeover(provider, attempt, before)
            add_to_study(run_id)
            # only now: a run that can't be added to the study isn't retrieved
            note_taken(self._records, attempt, self._clock())
            # again: a run whose states stayed can hold its machine since this write only
            self._refuse_changed_takeover(provider, attempt, before)
            try:
                state = provider.states([run.ref]).get(run.ref)
            except (TransportError, ProviderError):
                state = None  # the checking task reads it
            self._records.observe(attempt, state or RunState(ExecutionState.unknown, self._clock()))
        finally:
            self._end_takeover(run_id, claims)
        return run_id

    def _end_takeover(self, run_id: str, claims: _FolderClaims) -> None:
        with self._sending_lock:
            ended = self._taking.pop(run_id)
            claims.release()
            # last: a session that waits for this end then claims the run
            self._checks.end_takeover(run_id, ended)

    def _refuse_changed_takeover(
        self, provider: Provider, attempt: Attempt, before: Sequence[RunRecord]
    ) -> None:
        """Refuse a takeover if its machine changed meanwhile, and put its run back.

        ``before`` is what was recorded of the run here, by attempt. This computer holds the run
        on the machine as it was: once the machine is back, another takeover follows it.
        """
        try:
            refuse_changed(self._checks, provider)
        except BaseException:
            put_back(self._records, attempt, before, self._clock())
            raise

    def _record_taken(
        self, run: StoredRun, attempt: Attempt, folder: LocalPath
    ) -> tuple[RunRecord, ...]:
        """Record the attempt taken over, with ``folder`` as its run's input folder.

        Return what was recorded of the run before, by attempt.
        """
        request = attrs.evolve(attempt.request, input_folder=folder)
        attempt = attrs.evolve(attempt, request=request)
        # in one transaction: a retry of another session, which finds the folder made, forgets an
        # attempt that it reads being sent
        with self._records.connection() as db:
            db.execute("BEGIN IMMEDIATE")  # nor does another app record the run meanwhile
            before = self._records.attempts(attempt.run_id)
            try:
                self._records.add(
                    Run(id=attempt.run_id, request=request, computer=run.computer),
                    attempt,
                    self._clock(),
                )
            except RunIdTakenError:
                # another attempt of the run is recorded here, or this one, such as started here
                self._records.relocate(attempt.run_id, folder)
                self._records.set_choice(attempt, None)  # its files come into ``folder``
                try:
                    self._records.add_attempt(attempt, self._clock())
                except AttemptTakenError:
                    recorded = self._records.attempt(attempt.run_id, attempt.number)
                    if recorded.execution is not None:
                        return before  # its states stay until the app has added the run
                    if attempt.number > 1 and recorded.attempt.request != request:
                        # another computer made this attempt, and a retry from here failed before
                        # it found out: what was asked here was never sent
                        self._records.forget(attempt)
                        self._records.add_attempt(attempt, self._clock())
            # at once: Open takes a run that waits to be sent, or that is being sent, for a cut
            # send, and Retry takes a failed one for a run that nobody launched
            self._records.set_transfer(attempt, TransferState.sent, self._clock())
        return before

    def _end_cut_sends(self, _job: Job[None, None], interrupted: Sequence[RunRecord]) -> None:
        """Mark failed the runs whose send the app's stop cut, and remove their folders."""
        self._end_cut(interrupted)
        for record in interrupted:
            self._ended(record.attempt)

    def _ended_before(self, job: Job[None, None], records: Sequence[RunRecord]) -> None:
        """Call ``transfer_ended`` for attempts that ended before ``follow``; in a job's thread."""
        for record in records:
            if job.is_canceled:
                return  # such as the app closing: the next Open calls it again
            if _final(record.transfer):  # as Open read it: one that ends later, its job calls
                self._ended(record.attempt)

    def _ended(self, attempt: Attempt) -> None:
        """Call ``transfer_ended`` if the attempt's transfer has ended.

        It is called also from a job that Open dropped: the transfer still ended. It never
        raises: the job's own outcome stays its own.
        """
        call = self._ask_ended(attempt)
        if call is not None:
            self._call_in_turn(call)

    def _ask_ended(self, attempt: Attempt) -> Optional[_EndedCall]:
        """Read the attempt's record, and give it the next turn of its run's calls.

        The calls of ``transfer_ended`` for a run come one at a time, in the order of their
        turns, each with the record as it was read for its turn. A retrieval takes its turn as
        it writes its last state (``_last``): a click that the state allows, such as Retry,
        can't make the app hear of a later state first. ``None``, and no turn, for a record
        that can't be read or whose transfer hasn't ended.
        """
        with self._ended_turns:
            try:
                record = self._records.attempt(attempt.run_id, attempt.number)
            except KeyError:
                return None  # forgotten, such as an attempt that another computer made first
            except DatabaseVersionError:
                return None  # the log says it already: the newer app calls it at its next Open
            except Exception:
                _LOGGER.exception("The record of the run %s can't be read", attempt.name)
                return None
            if not _final(record.transfer):
                return None  # no call: nothing waits for a turn, such as a send that goes on
            turn = self._ended_asked.get(attempt.run_id, 0)
            self._ended_asked[attempt.run_id] = turn + 1
            return _EndedCall(record, turn)

    def _call_in_turn(self, call: _EndedCall) -> None:
        """Wait for the call's turn, make it, then give the next turn.

        It never raises: an exception of ``transfer_ended`` is logged.
        """
        record = call.record
        run_id = record.run.id
        with self._ended_turns:
            self._ended_turns.wait_for(lambda: self._ended_now.get(run_id, 0) == call.turn)
        try:
            if self._transfer_ended is not None:
                self._transfer_ended(record)
        except Exception:
            _LOGGER.exception("The app's transfer_ended failed for the run %s", record.attempt.name)
        finally:
            with self._ended_turns:
                if self._ended_asked[run_id] == call.turn + 1:  # no call waits: forget the run
                    del self._ended_asked[run_id]
                    self._ended_now.pop(run_id, None)
                else:
                    self._ended_now[run_id] = call.turn + 1
                self._ended_turns.notify_all()

    def _end_cut(self, interrupted: Sequence[RunRecord]) -> None:
        """Mark failed the runs whose send was cut, and remove their folders; in a job's thread.

        A send that another session or app holds the claim of goes on: it stays as it is.
        """
        for record in interrupted:
            claim = self._claim_cut_send(record.attempt)
            if claim is None:
                continue
            try:
                self._end_claimed_cut(record)
            finally:
                claim.release()

    def _claim_cut_send(self, attempt: Attempt) -> Optional[FileClaim]:
        """Claim an attempt whose send may be cut, or return ``None`` while a send holds it.

        A Machines screen takes the claim for an instant, to know whether the send goes on
        (``RunRecordTable.followed``): it is tried again. A send holds it for longer.
        """
        for wait in _CLAIM_WAITS_S:
            claim = self._records.claim(attempt)
            if claim is not None:
                return claim
            time.sleep(wait)
        return self._records.claim(attempt)

    def _end_claimed_cut(self, record: RunRecord) -> None:
        """Mark failed a run whose send was cut, and remove its folder, once its claim is taken.

        A run that another computer took over since is ``taken_over``, and keeps its folder.
        """
        # read again, once claimed: a send that has just ended wrote its last state
        try:
            now = self._records.attempt(record.run.id, record.attempt.number)
        except KeyError:
            return  # forgotten: another computer had made the attempt that a retry sent here
        if not _interrupted(now.transfer):
            return
        try:
            transfer, reason, _ = self._cut_end(now)
        except (TransportError, RunBusyError):
            return  # the run stays as it is, for the next Open: nothing says how its send ended
        self._records.set_transfer(
            now.attempt,
            transfer,
            self._clock(),
            reason=reason,
            unless=other_than(now.transfer),  # the user can have taken the run over meanwhile
        )

    def _cut_end(
        self, record: RunRecord, provider: Optional[Provider] = None
    ) -> tuple[TransferState, str, bool]:
        """Remove the folder of a cut send; return how its transfer ended, and why.

        With ``provider``, ask the machine that it was made for, whatever its settings are now.
        Return too whether the folder is kept for a run that was launched or taken over. Raise
        ``TransportError`` when the machine doesn't answer, and ``RunBusyError`` while another
        app holds the folder's lock.
        """
        kept = False
        reason = "The app stopped while it sent the run."
        try:
            provider = provider or self.provider(record.run.request.machine)
            _remove_unless_taken(self._checks.logged(provider, record.attempt), record.ref)
        except RunTakenOverError as error:
            return TransferState.taken_over, str(error), False
        except (TransportError, RunBusyError):
            raise
        except (ProviderError, UnreadableError, RequestRefusedError, MachinesError) as error:
            kept = isinstance(error, KeptRunError)
            reason = f"{reason} Its folder on the machine is kept: {error}"
        return TransferState.failed, reason, kept

    def _ended_records(self, _job: Job[tuple[RunRecord, ...], None]) -> tuple[RunRecord, ...]:
        """Return the ended runs that wait to be retrieved, of every machine; in a job."""
        found = ended_in(self._records, tuple(filter(_retrieves, TransferState)))
        if found:
            machines = {machine.name for machine in self._checks.machines()}
            found = tuple(record for record in found if record.ref.machine in machines)
        sent = last_sent(self._records) if found else {}
        cases = {
            name: _Case(record.run.request.input_folder, sent.get(name))
            for name, record in ((record.attempt.name, record) for record in found)
        }
        with self._transfers_lock:
            self._cases = cases
            waits = self._waits
            # not one that another session or app retrieved, or took over, since: its next
            # failure is a first one again
            self._waits = {
                name: attrs.evolve(waits[name], case=case)
                for name, case in cases.items()
                if name in waits and waits[name].case in (None, case)
            }
        return found

    def _start_job(
        self,
        work: Callable[Concatenate[Job[_T, _ProgressT], _P], _T],
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> Job[_T, _ProgressT]:
        """Start a job whose end ``follow`` waits for, when an Open drops it meanwhile."""
        ended = threading.Event()

        def end() -> None:
            with self._going_on_lock:
                self._going_on.remove(ended)
            ended.set()

        def followed(job: Job[_T, _ProgressT], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
            try:
                return work(job, *args, **kwargs)
            finally:
                end()

        followed.__name__ = getattr(work, "__name__", "job")  # which ComposeUI logs
        with self._going_on_lock:
            self._going_on.add(ended)
        try:
            return self._main_view.jobs.start(followed, *args, **kwargs)
        except BaseException:  # no job ends it
            end()
            raise

    def _wait_for(self, ends: frozenset[threading.Event]) -> None:
        """Look for the ended runs again after each of ``ends``; on the main thread."""
        if ends <= self._awaited and self._waiting.is_running:
            return
        self._awaited |= ends
        if self._awaited:
            self._waiting.start_latest(self._awaited)

    def _first_ended(
        self,
        job: Job[frozenset[threading.Event], None],
        ends: frozenset[threading.Event],
    ) -> frozenset[threading.Event]:
        """Wait for one of ``ends``; return those that are set; in a job."""
        over: frozenset[threading.Event] = frozenset()
        while not over:
            job.sleep(_ENDS_POLL_S)
            job.raise_if_canceled()  # such as another Open, which waits anew
            over = frozenset(end for end in ends if end.is_set())
        return over

    def _after_an_end(self, over: frozenset[threading.Event]) -> None:
        """Look for the ended runs, and wait for the other ends; on the main thread."""
        self._awaited -= over
        self._wait_for(frozenset())
        self._changed.start_latest()

    def _stop_looking(self, error: Exception) -> None:
        """End the looks if a newer version of the app updated the records; on the main thread.

        ComposeUI asks the user to restart the app at each failure: the message that the user
        closed would come back every few seconds. The user's next click shows it again.
        """
        if isinstance(error, DatabaseVersionError):
            self._looking.cancel()

    def _retrieve_records(self, records: Sequence[RunRecord]) -> None:
        """Retrieve the ended runs that ``_ended_records`` read; on the main thread.

        One whose retrieval can't start, such as when this computer can't record it, doesn't hold
        up the others.
        """
        for record in records:
            name = record.attempt.name
            with self._transfers_lock:
                wait = self._waits.get(name)
            if wait is not None and time.monotonic() < wait.until:
                continue
            try:
                self._start_retrieval(record, None, None)
            except Exception as error:
                _LOGGER.exception("The retrieval of the run %s can't start", name)
                with self._transfers_lock:
                    self._put_off(name)
                if isinstance(error, sqlite3.OperationalError) and "locked" in str(error):
                    return  # each of the others would hold up the main thread too, for a minute
                if isinstance(error, DatabaseVersionError):
                    return  # each of the others would fail too: the next look asks for a restart

    def _put_off(self, name: str) -> None:
        """Make the looks leave the attempt for a while, longer each time; under the lock.

        Its record can't say ``failed``: each look would try again, and log the error.
        """
        last = self._waits.get(name)
        seconds = _LOOK_EVERY_S if last is None else min(2 * last.seconds, _PUT_OFF_MAX_S)
        self._waits[name] = _Wait(seconds, time.monotonic() + seconds, self._cases.get(name))

    def _retrieve_ended(self, *machines: str) -> None:
        """Retrieve the ended runs of ``machines`` that wait for it; on the main thread."""
        ended = [record for machine in machines for record in self._records.ended(machine)]
        self._retrieve_records([record for record in ended if _retrieves(record.transfer)])

    def _start_retrieval(
        self, record: RunRecord, files: Optional[tuple[RemoteFile, ...]], into: Optional[Path]
    ) -> Optional[Job[None, int]]:
        """Start the job that retrieves the attempt, unless a session takes its run over now.

        This session then looks again at the takeover's end. The rest is ``_claim_retrieval``'s.
        """
        if self._waits_for_takeover(record.run.id):
            return None
        job = self._claim_retrieval(record, files, into)
        if job is None:
            self._waits_for_takeover(record.run.id)  # one that began since holds the claim
        return job

    def _waits_for_takeover(self, run_id: str) -> bool:
        """Return whether a session takes the run over now: this one then looks at its end."""
        takeover = self._checks.takeover_of(run_id)
        if takeover is None:
            return False
        # its end may write nothing: the next look would come up to 2 s later
        self._wait_for(frozenset((takeover,)))
        return True

    def _claim_retrieval(
        self, record: RunRecord, files: Optional[tuple[RemoteFile, ...]], into: Optional[Path]
    ) -> Optional[Job[None, int]]:
        """Start the job that retrieves the attempt, unless one does already.

        Another session or app retrieves it while it holds its claim: none starts here. Once
        claimed, the record is read again: with ``files``, raise ``RequestRefusedError`` if
        ``can_retrieve`` now refuses it, such as a folder removed since.
        With ``files``, the user's choice, the attempt waits to be retrieved from now on: a
        retry asked right after the choice finds it made, before the job's thread begins. The
        choice is recorded: without ``files``, a retrieval that an app's stop cut goes on with it.
        """
        name = record.attempt.name
        with self._sending_lock, self._transfers_lock:
            if name in self._retrieving:
                return None
            claim = self._records.claim(record.attempt)
            if claim is None:
                return None
            # read again, once claimed: a retrieval that ended since the read, here or in
            # another session, wrote its last state, and may have removed the folder
            try:
                record = self._records.attempt(record.run.id, record.attempt.number)
                before = self._before(record)
            except KeyError:  # pragma: no cover (forgotten since the read: another session)
                claim.release()
                return None
            except BaseException:  # pragma: no cover (no test makes the records' read fail)
                claim.release()  # else no session nor app would retrieve it until this one ends
                raise
            if files is None and not _retrieves(record.transfer):
                claim.release()
                return None
            if files is not None and not can_retrieve(record):
                claim.release()
                raise _not_retrievable(record.attempt)
            if files is not None:
                # a folder of its own: two runs in one folder would overwrite each other's files
                folder = None if into is None else LocalPath(str(into.absolute() / name))
                choice = RetrievalChoice(tuple(file.name for file in files), folder)
                record = attrs.evolve(record, choice=choice)
            retrieval = self._retrieving[name] = _Retrieval(record, claim, before)
        try:
            with self._records.connection():  # all at once, for a stop of the app just after
                note_before(self._records, record.attempt, before)
                if files is not None:
                    self._records.set_choice(record.attempt, record.choice)
                    self._set_transfer(record.attempt, TransferState.waiting_to_retrieve)
            # once started, the job's function runs, and releases the claim
            return self._start_job(self._retrieve, retrieval, files)
        except BaseException:
            with self._transfers_lock:
                del self._retrieving[name]
            claim.release()  # else no session nor app would retrieve it until this one ends
            raise

    def _before(self, record: RunRecord) -> Optional[RetrievedBefore]:
        """Return what a run already ``retrieved`` had, as its next retrieval starts or goes on."""
        if record.transfer is TransferState.retrieved:
            return RetrievedBefore(record.choice)
        if (
            record.transfer is TransferState.waiting_to_retrieve
            or record.transfer is TransferState.retrieving
        ):  # the app's stop cut it
            return read_before(self._records, record.attempt)
        return None

    def _report(self, attempt: Attempt, done: int, total: int) -> None:
        """Show the bytes of a transfer, at most ``total``: tar's headers aren't in it."""
        # the run's row shows its last attempt: an earlier one's bytes would mix with its own
        try:
            shown = self._records.get(attempt.run_id).attempt
        except DatabaseVersionError:
            return  # the user is asked to restart the app as the job ends, not at each report
        if shown != attempt:
            return
        self.transfer_progress.emit(attempt.run_id, min(done, total), total)

    def _retrieve(
        self,
        job: Job[None, int],
        retrieval: _Retrieval,
        files: Optional[tuple[RemoteFile, ...]],
    ) -> None:
        """List the run's results unless ``files`` are given, then retrieve them; in a job."""
        record, attempt = retrieval.record, retrieval.attempt
        try:
            provider = self._checks.logged(self.provider(record.run.request.machine), attempt)
            if files is None:
                files = self._wanted(job, provider, retrieval)
            if files is not None:
                self._transfer(job, provider, retrieval, files)
        except (RequestRefusedError, MachinesError, ProviderError, UnreadableError) as error:
            # the record says why: such as a folder gone, or a machine no longer listed
            self._last(retrieval, TransferState.failed, error)
        except JobCanceledError:
            raise  # no failure: see below
        except Exception as error:
            # a defect: left as it is, each look would try again. The job fails with it all the
            # same, unless a notification says it (``_tell_end``): the user would read it twice
            self._last(retrieval, TransferState.failed, error)
            if retrieval.failure is None:
                raise
            _LOGGER.exception("The retrieval of the run %s failed", attempt.name)
        finally:
            # no last state, such as a cancel when the app closes: the attempt stays as it is,
            # and the next session or Open that reads it retrieves it
            with self._transfers_lock:
                if self._retrieving.get(attempt.name) is retrieval:
                    del self._retrieving[attempt.name]
                    if not job.is_canceled:  # its last state couldn't be written
                        self._put_off(attempt.name)
                # in one step: ``relocate`` ignores the claim of a removal of this session only
                self._removing.discard(attempt.name)
                retrieval.claim.release()
            self._tell_end(job, retrieval)  # of a defect too, which goes on from here

    def _tell_end(self, job: Job[None, int], retrieval: _Retrieval) -> None:
        """Call ``transfer_ended``, and show why the files of a ``retrieved`` run didn't come."""
        if not retrieval.written:
            self._ended(retrieval.attempt)
            return
        if retrieval.ended is not None:
            self._call_in_turn(retrieval.ended)
        if retrieval.failure is None:
            return
        text = (
            T(
                "The files chosen of the run {run} are on this computer, but their retrieval"
                " didn't end: {reason}"
            )
            if retrieval.files_here
            else T("The files chosen of the run {run} didn't all come: {reason}")
        ).format(run=retrieval.attempt.name, reason=retrieval.failure)
        job.call_on_main_thread(lambda: self._main_view.notify(text, LogType.WARNING))

    def _last(
        self,
        retrieval: _Retrieval,
        state: TransferState,
        reason: Union[Exception, str, None] = None,
        *,
        removes: bool = False,
    ) -> None:
        """Write a retrieval's last state, and let the attempt go, in one step.

        A click that the state allows is then never refused, such as "Retrieve into…" for a
        folder gone, while ``transfer_ended`` still runs. With ``removes``, the attempt's folder
        is removed next (``_retrieved``).

        A run that was ``retrieved`` stays so when its retrieval fails, with ``reason``, and with
        the choice of before unless its files are here. With ``failed``, it would hold its machine
        again, maybe one that has moved since.
        """
        name = retrieval.attempt.name
        # under the turns' lock too: a call that ends meanwhile sees this one's turn taken
        with changed_after(self._records), self._transfers_lock, self._ended_turns:
            # a job writes one last state, while its mark is still its own. None is left to write
            # for an error that comes after it, such as during the removal
            if self._retrieving.get(name) is retrieval:
                if _is_failure(state) and retrieval.before is not None:
                    self._stay_retrieved(retrieval, retrieval.before, reason)
                else:
                    yields = _is_failure(state) or state is TransferState.waiting_for_choice
                    self._set_transfer(retrieval.attempt, state, reason, yields=yields)
                del self._retrieving[name]
                self._waits.pop(name, None)
                if removes:
                    self._removing.add(name)
                else:
                    # a removal keeps the claim until it ends (``_retrieve``): another session
                    # doesn't retrieve from a folder that is being removed
                    retrieval.claim.release()
                retrieval.written = True
                retrieval.ended = self._ask_ended(retrieval.attempt)

    def _stay_retrieved(
        self,
        retrieval: _Retrieval,
        before: RetrievedBefore,
        reason: Union[Exception, str, None],
    ) -> None:
        """Write ``retrieved`` again, with the choice that says where the files here are."""
        attempt = retrieval.attempt
        with self._records.connection():
            self._set_transfer(attempt, TransferState.retrieved, reason, yields=True)
            record = self._records.attempt(attempt.run_id, attempt.number)
            if record.transfer is not TransferState.retrieved:
                return  # another session's word on the run stays, with its choice
            retrieval.failure = str(reason)
            # also when they came before a stop of the app, or the machine couldn't note them
            retrieval.files_here = record.choice is not None and all(
                name in record.received
                and in_place(_chosen_folder(record) or self.results_folder(record), name)
                for name in record.choice.files
            )
            if not retrieval.files_here:
                self._records.set_choice(attempt, before.choice)

    def _wanted(
        self, job: Job[None, int], provider: Provider, retrieval: _Retrieval
    ) -> Optional[tuple[RemoteFile, ...]]:
        """Return the files of the run to retrieve now, or ``None`` when none is, with why.

        A retrieval of the user's choice, which the app's stop cut, brings the files chosen again,
        whatever their size. Else, the files that this computer retrieved before, and still has in
        ``results_folder``, are left out. Above the machine's ``retrieve_choose_mb``, the run waits
        for the user's choice.
        """
        record, attempt = retrieval.record, retrieval.attempt
        try:
            results = self._tried(job, lambda: provider.results(record.ref))
        except _GaveUpError as gave_up:
            self._last(retrieval, TransferState.failed, gave_up.error)
            return None
        if results.holder != provider.computer or results.other_app:
            error = RunTakenOverError(record.ref, results.holder or "", other_app=results.other_app)
            self._last(retrieval, TransferState.taken_over, error)
            return None
        if record.choice is not None:
            return self._chosen(retrieval, record.choice, results)
        wanted = missing_files(results, provider.computer, self.results_folder(record))
        if not wanted:
            self._retrieved(provider, retrieval, results)
            return None
        if _size(wanted) > provider.machine.retrieve_choose_mb * _MB:
            self._last(retrieval, TransferState.waiting_for_choice)
            stored = self._records.attempt(attempt.run_id, attempt.number)
            # else another computer holds the run, or the user let it go
            if stored.transfer is TransferState.waiting_for_choice:
                text = T("The run {run} ended: choose the files to retrieve.")
                text = text.format(run=attempt.name)
                job.call_on_main_thread(lambda: self._main_view.notify(text, LogType.INFO))
            return None
        return wanted

    def _chosen(
        self, retrieval: _Retrieval, choice: RetrievalChoice, results: RunResults
    ) -> Optional[tuple[RemoteFile, ...]]:
        """Return the files that the user chose, or ``None``, with why, when one is gone."""
        listed = {file.name: file for file in results.files}
        gone = [str(name) for name in choice.files if name not in listed]
        if gone:
            msg = f"These files are no longer on the machine: {', '.join(gone)}"
            self._last(retrieval, TransferState.failed, msg)
            return None
        return tuple(listed[name] for name in choice.files)

    def _transfer(
        self,
        job: Job[None, int],
        provider: Provider,
        retrieval: _Retrieval,
        files: tuple[RemoteFile, ...],
    ) -> None:
        """Retrieve ``files`` once the machine's other transfers have ended; record the outcome."""
        record, attempt = retrieval.record, retrieval.attempt
        into = _chosen_folder(record)
        size = _size(files)
        self._set_transfer(attempt, TransferState.waiting_to_retrieve, yields=True)

        def waiting(place: int) -> None:
            reason = T("{count} transfers to this machine before it").format(count=place)
            self._set_transfer(attempt, TransferState.waiting_to_retrieve, reason, yields=True)

        def show(done: int) -> None:
            job.report_progress(done)
            # with its total: the main thread can show the last bytes once the job has ended
            job.call_on_main_thread(lambda: self._report(attempt, done, size))

        with self._slot(job, self._slots, provider.machine.name, size, waiting):
            self._set_transfer(attempt, TransferState.retrieving, yields=True)
            destination = self.results_folder(record) if into is None else into
            try:

                def receive() -> bool:
                    _made(destination) if into is None else _made_in(destination)
                    progress = _FewReports(show)  # each try counts from 0
                    try:
                        provider.retrieve(record.ref, files, destination, progress=progress)
                    finally:  # also when the machine, or this disk, refuses to note them
                        self._records.add_received(attempt, whole_files(files, destination))
                    progress.last()
                    return True

                self._tried(job, receive)
            except _GaveUpError as gave_up:
                _remove_if_empty(destination, into)
                self._last(retrieval, TransferState.failed, gave_up.error)
                return
            except DestinationMissingError as error:
                self._last(retrieval, TransferState.destination_missing, error)
                return
            except PartlyRetrievedError as error:
                self._last(retrieval, TransferState.partly_retrieved, error)
                return
            except RunTakenOverError as error:
                _remove_if_empty(destination, into)
                self._last(retrieval, TransferState.taken_over, error)
                return
            except (RetrievalError, NotEnoughSpaceError, OSError) as error:
                _remove_if_empty(destination, into)
                self._last(retrieval, TransferState.failed, error)
                return
            except ProviderError:  # such as a folder gone from the machine: the caller records it
                _remove_if_empty(destination, into)
                raise
        self._retrieved(provider, retrieval)

    def _tried(self, job: Job[None, int], call: Callable[[], _T]) -> _T:
        """Return ``call()``, tried again after a dropped connection or a busy run folder.

        After ``RETRIEVE_RETRIES`` tries again, raise ``_GaveUpError`` with the reason: the
        caller cleans up, then ends the retrieval (``_last``). A cancel, such as when the app
        closes, leaves the state as it is.
        """
        for retry in range(RETRIEVE_RETRIES):
            try:
                return call()
            except (TransportError, RunBusyError):
                pass
            if not job.sleep(self._retry_delay * 2**retry):
                job.raise_if_canceled()
        try:
            return call()
        except (TransportError, RunBusyError) as error:
            raise _GaveUpError(error) from error

    def _retrieved(
        self,
        provider: Provider,
        retrieval: _Retrieval,
        results: Optional[RunResults] = None,
    ) -> None:
        """Write ``retrieved``, then remove the run folder if the machine says so.

        The machine's ``remove_after_retrieval`` says so, unless the run's request keeps it on
        the machine (``keep_on_machine``). The state comes first: an app that stops during the
        removal finds the run ``retrieved``, its folder left or gone. The run is free during
        the removal, but ``retrieve`` refuses it. The record notes the removal. A removal that
        fails leaves the folder. So does a file that isn't whole on this computer's disk, in the
        run's results folder or in the one that the user chose: the machine has its last copy.
        """
        record = retrieval.record
        removes = (
            provider.machine.remove_after_retrieval and not record.attempt.request.keep_on_machine
        )
        self._last(retrieval, TransferState.retrieved, removes=removes)
        if not removes:
            return
        try:
            if results is None:
                results = provider.results(record.ref)
            names = {file.name for file in results.files}
            retrieved = results.retrieved_by(provider.computer)
            if not (names <= retrieved and self._keep_on_disk(record, results.files)):
                _LOGGER.info(
                    "The run folder %s is kept: some of its files aren't whole on this computer",
                    record.ref.folder,
                )
            else:
                provider.remove(record.ref)
                self._records.set_removed_after_retrieval(record.attempt)
                ended = retrieval.ended
                if ended is not None:  # pragma: no branch (none: removed or abandoned meanwhile)
                    # the app hears of the removal too, as its record now says
                    removed = attrs.evolve(ended.record, removed_after_retrieval=True)
                    retrieval.ended = attrs.evolve(ended, record=removed)
        except (TransportError, ProviderError, UnreadableError, OSError) as error:
            _LOGGER.warning("The run folder %s is kept: %s", record.ref.folder, error)

    def _keep_on_disk(self, record: RunRecord, files: Sequence[RemoteFile]) -> bool:
        """Return whether each of ``files`` is whole on this computer, once on its disk.

        Each is in the run's results folder, or in the one that the user chose. A power cut would
        else lose files that the system hasn't written yet, once their last other copy is
        removed. Raise ``OSError`` when the disk refuses.
        """
        # each folder, with the one above it that the retrieval didn't make
        folders = [(self.results_folder(record), Path(record.run.request.input_folder))]
        chosen = _chosen_folder(record)
        if chosen is not None:
            folders.append((chosen, chosen.parent))
        places = [(folder, root, whole_files(files, folder)) for folder, root in folders]
        if not all(any(file.name in whole for _, _, whole in places) for file in files):
            return False
        kept = [
            (folder.joinpath(*name.parts), root) for folder, root, whole in places for name in whole
        ]
        sync_files(kept)
        return True

    def _copy(
        self,
        job: Job[Path, int],
        record: RunRecord,
        files: tuple[RemoteFile, ...],
        claim: FileClaim,
    ) -> Path:
        """Copy ``files`` into a new folder of the run's copies, and return it; in a job."""
        try:
            provider = self._checks.logged(
                self.provider(record.run.request.machine), record.attempt
            )
            name = self._clock().astimezone().strftime(_COPY_NAME)
            destination = _made(self.results_folder(record)) / COPIES_FOLDER / name
            destination.mkdir(parents=True, exist_ok=True)
            with self._slot(job, self._slots, provider.machine.name, _size(files)):
                progress = _FewReports(job.report_progress)
                provider.copy(record.ref, files, destination, progress=progress)
                progress.last()
            return destination
        finally:
            self._end_copying(record.run.id, claim)

    def _remove_copies(
        self, _job: Job[None, None], run_id: str, folder: Path, claim: FileClaim
    ) -> None:
        """Remove the folders of the copies in ``folder``, then ``folder`` once it is empty."""
        try:
            if not folder.is_dir():
                return
            for path in folder.iterdir():
                if _is_copy(path):
                    shutil.rmtree(path)
            with contextlib.suppress(OSError):  # it holds something else: it stays
                folder.rmdir()
        finally:
            self._end_copying(run_id, claim)

    @contextlib.contextmanager
    def _slot(
        self,
        job: Job[Any, int],
        line: dict[str, JobSlots],
        machine: str,
        size: int,
        on_wait: Optional[Callable[[int], None]] = None,
    ) -> Iterator[None]:
        """Wait for the machine's other transfers of ``line``, unless this one is small (§11).

        ``on_wait`` gets the transfer's place in the line, from 1, each time it changes.
        """
        if size < SMALL_TRANSFER_BYTES:
            yield
            return
        with self._transfers_lock:
            slots = line.setdefault(machine, JobSlots(1))
        with slots.slot(job, on_wait=on_wait):
            yield

    def _set_transfer(
        self,
        attempt: Attempt,
        state: TransferState,
        reason: Union[Exception, str, None] = None,
        *,
        yields: bool = False,
    ) -> None:
        """Write a retrieval's state, unless the user removed or abandoned the run meanwhile.

        With ``yields``, it doesn't hide either that another computer holds the run: a retrieval
        without its files yet, or that failed, says nothing of who holds it.
        """
        kept = (TransferState.removed, TransferState.abandoned)
        self._records.set_transfer(
            attempt,
            state,
            self._clock(),
            reason=None if reason is None else str(reason),
            unless=(*kept, TransferState.taken_over) if yields else kept,
        )


def _ask_checks(job: Job[None, None], checks: RunChecks) -> None:
    """Ask the service of ``checks``: raise ``ServiceError`` when the app doesn't run it."""
    checks.service.call(job, lambda _checker: None)


def _folder_used(run_id: str) -> str:
    """Return why the run's input folder can't change now."""
    return (
        f"The input folder of the run {run_id} can't change while the run is sent, "
        "retrieved, copied or taken over: wait for the end."
    )


def _check_input_folder(run_id: str, folder: Path) -> None:
    """Raise ``DestinationMissingError`` when ``folder``, the run's new input folder, is none."""
    if not folder.is_dir():
        msg = f"The new input folder of the run {run_id} doesn't exist: {folder}"
        raise DestinationMissingError(msg)


def _made(folder: Path) -> Path:
    """Make ``folder`` in the run's input folder, and return it.

    Raise ``DestinationMissingError`` when the input folder is gone, such as moved.
    """
    input_folder = folder.parent.parent
    if not input_folder.is_dir():
        msg = f"The input folder of the run no longer exists: {input_folder}"
        raise DestinationMissingError(msg)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _made_in(folder: Path) -> Path:
    """Make ``folder``, a run's own, in the folder that the user chose, and return it.

    Raise ``DestinationMissingError`` when the folder chosen is gone.
    """
    if not folder.parent.is_dir():
        msg = f"The folder chosen for the results no longer exists: {folder.parent}"
        raise DestinationMissingError(msg)
    folder.mkdir(exist_ok=True)
    return folder


def _chosen_folder(record: RunRecord) -> Optional[Path]:
    """Return the attempt's own folder in the one that the user chose, ``None`` without one."""
    if record.choice is None or record.choice.into is None:
        return None
    return Path(record.choice.into)


def _remove_if_empty(destination: Path, into: Optional[Path]) -> None:
    """Remove the run's results folder, and the folder of the results, while they are empty.

    Of a retrieval ``into`` the folder that the user chose, only the run's own folder goes.
    """
    with contextlib.suppress(OSError):  # it holds files: it stays
        destination.rmdir()
        if into is None:
            destination.parent.rmdir()


def _is_copy(path: Path) -> bool:
    """Return whether ``path`` is the folder of a copy: ``copy`` named it."""
    return path.is_dir() and _COPY_PATTERN.fullmatch(path.name) is not None

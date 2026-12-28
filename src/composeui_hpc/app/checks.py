"""The check of a machine's runs: read their states, and launch the waiting runs."""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import threading
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Optional, Union

import attrs
from composeui.core.model import DatabaseVersionError
from composeui.core.services import Service, ServiceContext, service
from composeui.core.sqlitemodel import DatabaseModel, shared

from composeui_hpc.app.records import (
    RunRecords,
    changed_after,
    let_go,
    note_launch,
    started_next,
)
from composeui_hpc.runner.bookings import BookingError, StartedAlreadyError, cores_wanted
from composeui_hpc.runner.machines import RUN_FIELDS, MachinesError, diff_machine
from composeui_hpc.runner.model import (
    Attempt,
    ConnectionState,
    ExecutionState,
    Slurm,
    TransferState,
)
from composeui_hpc.runner.providers.base import (
    ProviderError,
    RequestRefusedError,
    RunTakenOverError,
    WaitingForCoresError,
)
from composeui_hpc.runner.providers.choose import provider_for
from composeui_hpc.runner.providers.plain import PlainProvider, RunFolderProvider
from composeui_hpc.runner.providers.slurm import SlurmProvider
from composeui_hpc.runner.serialization import UnreadableError
from composeui_hpc.runner.transport.errors import TransportError
from composeui_hpc.runner.transport.remotelog import HeldTransport

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from composeui.core.jobs import Job, Jobs, Task

    from composeui_hpc.app.records import RunRecord, RunRecordTable
    from composeui_hpc.runner.model import Machine, RunRef
    from composeui_hpc.runner.providers.base import ObservedRun, Provider
    from composeui_hpc.runner.transport import Transport

__all__ = ["RunChecks"]

_LOGGER = logging.getLogger(__name__)


def utc_now() -> datetime:
    """Return the time now, in UTC: the records' clock unless the app gives another."""
    return datetime.now(timezone.utc)


def other_than(*transfers: TransferState) -> tuple[TransferState, ...]:
    """Return the transfer states but ``transfers``: a write that expects them skips the others."""
    return tuple(state for state in TransferState if state not in transfers)


def taken_error(
    ref: RunRef, observed: Optional[ObservedRun], computer: str
) -> Optional[RunTakenOverError]:
    """Return the error of a run that another computer or app holds, or ``None``.

    ``None`` too for a folder without a holder, or gone.
    """
    if observed is None or observed.holder is None:
        return None
    if observed.holder != computer or observed.other_app:
        return RunTakenOverError(ref, observed.holder, other_app=observed.other_app)
    return None


def refuse_changed(checks: RunChecks, provider: Provider) -> None:
    """Raise ``RequestRefusedError`` if the machine of ``provider`` has moved, or is gone.

    It has moved when a setting that it keeps while it has runs (``RUN_FIELDS``) changed. Call
    it once the record of a run holds the machine (``holds_machine``), when ``provider`` was
    read before: an edit made in between saw no run, and was allowed. One made later sees the
    run, and is refused. The two exclude each other through the lock of the machines' file.
    """
    old = provider.machine
    # not checks.provider: a kind that this version can't reach is a change too
    now = next((machine for machine in checks.machines() if machine.name == old.name), None)
    if now is None or diff_machine(old, now).intersection(RUN_FIELDS):
        msg = (
            f"The machine {old.name} was changed or removed meanwhile. Check its settings, then "
            "try again."
        )
        raise RequestRefusedError(msg)


def unfollow(
    records: RunRecordTable,
    attempt: Attempt,
    state: TransferState,
    at: datetime,
    reason: Optional[str] = None,
) -> None:
    """Write ``state`` again over the ``sent`` that ``refuse_changed`` refused just after.

    Or over ``failed``: a session that saw the ``sent`` of an ended run can have tried to
    retrieve it from the machine as it is now.
    """
    unless = other_than(TransferState.sent, TransferState.failed)
    records.set_transfer(attempt, state, at, reason=reason, unless=unless)


@attrs.frozen
class Round:
    """What one check of a machine did: how many runs go on, and a refusal.

    ``refusal`` is the first error of a launch that isn't a wait, such as a booking that
    can't be read: the round fails with it.
    """

    going_on: int
    refusal: Optional[Exception] = None


class RunChecks:
    """The check of the runs of this computer, for the whole app: one per app, as its service.

    The service, ``service``, checks each machine that has runs going on, every ``every``
    seconds, whatever the number of sessions: it reads their states and launches the waiting
    runs. Pass it to ComposeUI's ``run``, as ``services=[checks.service]``, and give the
    ``RunChecks`` to each session's ``RunJobs``.

    ``records`` is the file of the run records, as the app's model gives it to ``shared(RunRecords,
    location=...)``. Its path also names the app among those of this computer: a run that one of
    them takes over leaves the others. ``machines`` gives the machines as they are now.
    ``computer`` names this computer in the run folders: ``None`` for its network name. ``clock``
    gives the time of the records. ``remote_log`` gives the ``remote.log`` of an attempt, or
    ``None`` for none.
    """

    def __init__(  # noqa: PLR0913 (each setting is a keyword argument with a default)
        self,
        records: Union[Path, Callable[[], Path]],
        machines: Callable[[], Sequence[Machine]],
        *,
        every: float = 30.0,
        computer: Optional[str] = None,
        clock: Callable[[], datetime] = utc_now,
        remote_log: Optional[Callable[[Attempt], Path]] = None,
    ) -> None:
        """Keep the settings of the checks, and make their service."""
        #: gives the machines as they are now
        self.machines = machines
        #: seconds between two checks of a machine
        self.every = every
        self.computer = computer
        self.clock = clock
        self._remote_log = remote_log
        self._location = records

        class Records(DatabaseModel):
            runs = shared(RunRecords, location=records)

        self._model = Records
        # the takeovers that the sessions' jobs start and end: a holder read across one of
        # them may be the one before it (``taken_over``). Each run taken over now has the event of
        # each takeover's end: a session can start one just before another's ends
        self._takeovers_lock = threading.Lock()
        self._takeovers = 0
        self._taking: dict[str, tuple[threading.Event, ...]] = {}

        def run_checks(context: ServiceContext) -> Iterator[_Checker]:
            """Check the machines that have runs going on, until the app stops."""
            model = self._model()
            try:
                context.use_model(model)
                checker = _Checker(self, model.runs.records, context.jobs)
                model.runs.records.changed.connect(checker.look)
                checker.start()
                yield checker
            finally:
                model.close()

        #: the service of the app that checks the machines: pass it to ``run``
        self.service: Service[_Checker] = service(run_checks)

    def provider(self, name: str) -> Provider:
        """Return the provider of the machine ``name``, which acts as this app's computer.

        Raise ``RequestRefusedError`` when the machine is no longer in the list of machines,
        and ``MachinesError`` for one that this version can't reach.
        """
        machine = next((machine for machine in self.machines() if machine.name == name), None)
        if machine is None:
            msg = f"The machine {name} is no longer in the list of machines."
            raise RequestRefusedError(msg)
        return provider_for(machine, computer=self.computer, app=self._app, clock=self.clock)

    def through(self, machine: Machine, transport: Transport) -> RunFolderProvider:
        """Return the provider of ``machine`` through ``transport``."""
        provider = SlurmProvider if isinstance(machine.kind, Slurm) else PlainProvider
        return provider(machine, transport, computer=self.computer, app=self._app, clock=self.clock)

    @functools.cached_property
    def _app(self) -> str:
        """The name of this app on its computer: a digest of the path of its records.

        Every session of the app gives the same one. The machine doesn't learn the path. It is
        read once: the sessions open keep their file when ``location`` gives another one later.
        """
        location = self._location() if callable(self._location) else self._location
        path = os.path.normcase(location.resolve())
        return hashlib.sha256(os.fsencode(path)).hexdigest()[:16]

    def held(self, provider: Provider) -> Provider:
        """Return ``provider`` with its commands held, for ``logged`` to write them later.

        Only a provider that runs commands on its machine has some to write.
        """
        if self._remote_log is None or not isinstance(provider, RunFolderProvider):
            return provider
        return self.through(provider.machine, HeldTransport(provider.transport))

    def logged(self, provider: Provider, attempt: Attempt) -> Provider:
        """Return ``provider`` with its commands written to the attempt's ``remote.log``.

        The commands that ``held`` kept are written there first.
        """
        if self._remote_log is None or not isinstance(provider, RunFolderProvider):
            return provider
        transport = provider.transport
        held = transport if isinstance(transport, HeldTransport) else HeldTransport(transport)
        try:
            path = self._remote_log(attempt)
        except Exception:
            _LOGGER.exception("The app's remote_log failed for the run %s", attempt.name)
            return self.through(provider.machine, held.inner)
        return self.through(provider.machine, held.to_file(path))

    def start_takeover(self, run_id: str) -> threading.Event:
        """Note that a job of a session takes the run over now; return the event of its end."""
        ended = threading.Event()
        with self._takeovers_lock:
            self._taking[run_id] = (*self._taking.get(run_id, ()), ended)
            self._takeovers += 1
        return ended

    def end_takeover(self, run_id: str, ended: threading.Event) -> None:
        """Note that the takeover of the run has ended, whatever its outcome, and set ``ended``.

        ``ended`` is the event that ``start_takeover`` returned.
        """
        with self._takeovers_lock:
            others = tuple(event for event in self._taking[run_id] if event is not ended)
            # in one step: ``takeover_of`` reads without the lock
            if others:
                self._taking[run_id] = others
            else:
                del self._taking[run_id]
            self._takeovers += 1
        ended.set()

    def takeover_of(self, run_id: str) -> Optional[threading.Event]:
        """Return the event that the end of the run's takeover sets, or ``None`` without one.

        The takeover can be another session's: it keeps the run's claims until this end.
        """
        # one read of the dict, which needs no lock: the main thread waits for no job here
        events = self._taking.get(run_id)
        return None if events is None else events[0]

    def takeovers(self) -> int:
        """Return how many takeovers started or ended so far: read it before a holder."""
        with self._takeovers_lock:
            return self._takeovers

    def taken_over(
        self,
        records: RunRecordTable,
        attempt: Attempt,
        error: RunTakenOverError,
        takeovers: int,
    ) -> None:
        """Record that another computer or app holds a run that goes on, as ``error`` says.

        ``takeovers`` is ``takeovers()`` before the holder was read. If a job of a session took
        a run over since then, or takes this one over now, the holder read may be the one
        before: nothing is written, and the next check or cancel reads it again. Nor is
        anything written over another transfer state, such as a removal.

        The holder is then read again: another window of this app can have taken the run back
        since the first read. The run is ``sent`` again when this computer holds it, and stays
        ``taken_over`` when the machine doesn't answer, or has moved or been removed since the read.
        """
        with changed_after(records), self._takeovers_lock:
            if attempt.run_id in self._taking or self._takeovers != takeovers:
                return
            records.set_transfer(
                attempt,
                TransferState.taken_over,
                self.clock(),
                reason=str(error),
                unless=other_than(TransferState.sent),
            )
        # another window of this app can have taken the run back since the read, and recorded it
        # before this write. One that takes it back after the read below records it after too
        try:
            provider = self.provider(error.ref.machine)
            observed = provider.observe([error.ref]).get(error.ref)
        except (ProviderError, TransportError, RequestRefusedError, MachinesError):
            return
        if (
            observed is None
            or observed.holder is None
            or taken_error(error.ref, observed, provider.computer) is not None
        ):
            return
        with changed_after(records), self._takeovers_lock:
            if attempt.run_id in self._taking or self._takeovers != takeovers:
                return  # a session of this app takes it back: its job records it
            records.set_transfer(
                attempt,
                TransferState.sent,
                self.clock(),
                unless=other_than(TransferState.taken_over),
            )
            try:
                refuse_changed(self, provider)
            except (RequestRefusedError, MachinesError, UnreadableError, OSError):
                unfollow(records, attempt, TransferState.taken_over, self.clock(), str(error))

    def read_states(
        self, records: RunRecordTable, machine: str, taken_over: Callable[[Attempt], None]
    ) -> Round:
        """Read the states of the machine's runs that go on, and launch the waiting ones.

        A failed read changes the connection state only, also when the machine can't be
        reached at all, such as one removed from the list of machines. A run that another
        computer holds now is ``taken_over``: it isn't launched here, and the next round leaves
        it out. ``taken_over`` is called with its attempt at once, before the launches.
        """
        going_on = records.unfinished(machine)
        if not going_on:
            return Round(going_on=0)
        takeovers = self.takeovers()
        try:
            provider = self.provider(machine)
            runs = provider.observe([record.ref for record in going_on])
        except (ProviderError, TransportError, RequestRefusedError, MachinesError):
            for record in going_on:
                records.set_connection(record.attempt, ConnectionState.lost, self.clock())
            raise
        waits: set[str] = set()  # read waiting now: a run launched last round is read running
        for record in going_on:
            records.set_connection(record.attempt, ConnectionState.connected, self.clock())
            observed = runs.get(record.ref)
            if observed is None:
                continue
            records.observe(record.attempt, observed.state)
            # a folder without a holder is nobody else's: its run is still followed
            error = taken_error(record.ref, observed, provider.computer)
            if error is not None:
                self.taken_over(records, record.attempt, error, takeovers)
                taken_over(record.attempt)
            elif observed.state.execution is ExecutionState.waiting_for_cores:
                waits.add(record.attempt.name)
        # the line is read again once the states are written: a run moved ahead during the read
        # keeps its place. The first error that isn't a wait fails the round, after the
        # launches. A run that the user abandoned since the read stays as it is
        ahead = started_next(records, machine)
        kept_for = None if ahead is None else ahead.attempt.name
        line = [
            record.attempt
            for record in records.waiting(machine)
            if record.attempt.name in waits and _follows(records, record)
        ]
        refusal = _launch_line(
            lambda attempt: self._launch_waiting(records, provider, attempt),
            # a click between the two reads counts from the next round
            sorted(line, key=lambda attempt: attempt.name != kept_for),
            lambda attempt: note_launch(records, attempt, None),
            kept_for,
        )
        return Round(going_on=len(going_on), refusal=refusal)

    def _launch_waiting(
        self, records: RunRecordTable, provider: Provider, attempt: Attempt
    ) -> Union[WaitingForCoresError, ProviderError, BookingError, None]:
        """Launch a waiting run, as ``_try_launch`` does, and log it unless it still waits.

        Each check tries again: the log of a run that waits for hours would only say so. The
        run's record says why it can't start, until a launch starts it or finds its cores taken.
        """
        held = self.held(provider)
        waits = False
        try:
            error = _try_launch(held, attempt)
            waits = isinstance(error, WaitingForCoresError)
            # started by another app since the read: the next check reads it running
            starts = error is None or isinstance(error, StartedAlreadyError)
            note_launch(records, attempt, None if starts or waits else str(error))
            return error
        finally:
            if not waits:
                self.logged(held, attempt)


class _Checker:
    """The service's checks: a repeating task per machine that has runs going on.

    It lives on the service's thread: ComposeUI calls its methods there, one at a time.
    """

    def __init__(self, checks: RunChecks, records: RunRecordTable, jobs: Jobs) -> None:
        self._checks = checks
        self._records = records
        self._jobs = jobs
        self._tasks: dict[str, Task[int, [str], None]] = {}
        # another app on this computer writes the same file, without a ``changed`` here
        self._looking = jobs.task(_wait, every=checks.every)
        self._looking.finished.connect(self.look)
        #: whether the log says that a newer version of the app updated the records
        self._outdated = False

    def start(self) -> None:
        """Look at the records now, then every ``every`` seconds.

        The first look comes from the task's first round, which ends at once: one that raises,
        such as for machines that can't be read, is logged, and doesn't fail the service's start.
        """
        self._looking.start()

    def look(self) -> None:
        """Check each machine that has runs going on, unless it is checked already.

        The service calls it as it starts, once the records change, such as a run that a
        session has just launched, and every ``every`` seconds, for the runs of another app on
        this computer.
        """
        # machines that can't be read raise: ComposeUI logs it, and the next look reads again
        for name in [machine.name for machine in self._checks.machines()]:
            task = self._tasks.get(name)
            # a round's programming error ends the repeat without ``finished``: start it again
            if (task is None or not task.is_repeating) and self._goes_on(name):
                if task is None:
                    task = self._jobs.task(self._read_states, every=self._checks.every)
                    task.finished.connect(functools.partial(self._stop, name))
                    task.failed.connect(self._failed)
                    self._tasks[name] = task
                task.start(name)

    def _goes_on(self, machine: str) -> bool:
        """Return whether a run of ``machine`` goes on; not once the records are outdated."""
        try:
            return bool(self._records.unfinished(machine))
        except DatabaseVersionError as error:
            self._failed(error)
            return False

    def _failed(self, error: Exception) -> None:
        """End every check if ``error`` says that a newer version of the app updated the records.

        Each one would fail until the app restarts. The new version checks the runs while it is
        open.
        """
        if self._outdated or not isinstance(error, DatabaseVersionError):
            return
        self._outdated = True
        self._looking.cancel()
        for task in self._tasks.values():
            task.cancel()
        _LOGGER.warning("The app no longer checks the runs until it restarts: %s", error)

    def _read_states(self, _job: Job[int, None], machine: str) -> int:
        """Read the states of the machine's runs, and launch the waiting ones; in a job.

        Return how many runs go on.
        """
        checked = self._checks.read_states(self._records, machine, lambda _attempt: None)
        if checked.refusal is not None:
            raise checked.refusal
        return checked.going_on

    def _stop(self, machine: str, going_on: int) -> None:
        """Stop checking ``machine`` once none of its runs goes on.

        The round that read none may have read before a run started: read the records again.
        """
        if going_on > 0 or self._goes_on(machine):
            return
        self._tasks.pop(machine).cancel()


def _wait(_job: Job[None, None]) -> None:
    """Do nothing: the round of the service's look, whose end looks at the records again."""


def _follows(records: RunRecordTable, record: RunRecord) -> bool:
    """Return whether this app still follows the attempt of ``record``, as recorded now."""
    attempt = record.attempt
    now = records.attempt(attempt.run_id, attempt.number)
    return not let_go(now.transfer)


def _try_launch(
    provider: Provider, attempt: Attempt
) -> Union[WaitingForCoresError, ProviderError, BookingError, None]:
    """Launch a waiting run; return why it can't start or waits, or ``None`` when it starts."""
    try:
        provider.launch(attempt)
    except (WaitingForCoresError, ProviderError, BookingError) as error:
        return error
    return None


def _launch_line(
    launch: Callable[[Attempt], Union[WaitingForCoresError, ProviderError, BookingError, None]],
    line: Sequence[Attempt],
    skip: Callable[[Attempt], None],
    kept_for: Optional[str],
) -> Optional[Exception]:
    """Launch the waiting runs in the line's order; return the first error that isn't a wait.

    ``skip`` is called with each run that isn't tried: why its last launch failed may be over.

    Once a run waits, a run behind it is tried only when it fits in the cores that were free
    then, among those that it may use, less those of the runs launched since, and it is booked
    among them only: cores freed later go to the run ahead, at the next round. A run that can't
    start for another reason doesn't stop the others from being tried.

    ``kept_for`` names the attempt that the user started next (``started_next``), the first of the
    line, or is ``None``: once it waits, those behind it take none of the cores that it may use.
    Else small runs could pass a big one for ever, as the cores that it takes are never all free at
    once.
    """
    room: Optional[set[int]] = None  # the cores that the runs behind a waiting one may take
    errors: list[Exception] = []
    for attempt in line:
        resources = attempt.request.resources
        wanted = cores_wanted(resources)
        allowed = resources.allowed_cores
        usable = room if room is None or allowed is None else room.intersection(allowed)
        if usable is None:
            error = launch(attempt)
        elif wanted > len(usable):
            skip(attempt)
            continue
        else:
            # booked in the room only: the booking takes the lowest free cores, and a core freed
            # since could be one that the run ahead waits for. The run folder keeps its request.
            room_only = attrs.evolve(resources, allowed_cores=tuple(sorted(usable)))
            error = launch(
                attrs.evolve(attempt, request=attrs.evolve(attempt.request, resources=room_only))
            )
        if isinstance(error, WaitingForCoresError):
            left = set(error.free)
            if attempt.name == kept_for:
                left = set() if allowed is None else left.difference(allowed)
            room = left if room is None else room.intersection(left)
        elif error is not None:
            errors.append(error)
        elif room is not None and usable is not None:
            # the booking's cores: the lowest of the room, unless another app booked some of
            # them since; the room then keeps cores that this booking took, as a count did
            room.difference_update(sorted(usable)[:wanted])
    return next(iter(errors), None)

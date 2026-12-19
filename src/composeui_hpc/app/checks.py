"""The check of a machine's runs: read their states, and launch the waiting runs."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Optional, Union

import attrs

from composeui_hpc.app.records import let_go
from composeui_hpc.runner.bookings import BookingError, cores_wanted
from composeui_hpc.runner.machines import MachinesError, transport_for
from composeui_hpc.runner.model import Attempt, ConnectionState, ExecutionState, TransferState
from composeui_hpc.runner.providers.base import (
    ProviderError,
    RequestRefusedError,
    RunTakenOverError,
    WaitingForCoresError,
)
from composeui_hpc.runner.providers.plain import PlainProvider
from composeui_hpc.runner.transport.errors import TransportError
from composeui_hpc.runner.transport.remotelog import HeldTransport

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from composeui_hpc.app.records import RunRecord, RunRecordTable
    from composeui_hpc.runner.model import Machine
    from composeui_hpc.runner.transport import Transport

__all__ = ["RunChecks"]

_LOGGER = logging.getLogger(__name__)


def utc_now() -> datetime:
    """Return the time now, in UTC: the records' clock unless the app gives another."""
    return datetime.now(timezone.utc)


def other_than(transfer: TransferState) -> tuple[TransferState, ...]:
    """Return the transfer states but ``transfer``: a write that expects it skips the others."""
    return tuple(state for state in TransferState if state is not transfer)


@attrs.frozen
class Round:
    """What one check of a machine did: how many runs go on, and a refusal.

    ``refusal`` is the first error of a launch that isn't a wait, such as a booking that
    can't be read: the round fails with it.
    """

    going_on: int
    refusal: Optional[Exception] = None


class RunChecks:
    """How this computer reaches the machines and checks their runs: each ``RunJobs`` has its own.

    ``machines`` gives the machines as they are now. ``computer`` names this computer in the
    run folders: ``None`` for its network name. ``clock`` gives the time of the records.
    ``remote_log`` gives the ``remote.log`` of an attempt, or ``None`` for none.
    """

    def __init__(
        self,
        machines: Callable[[], Sequence[Machine]],
        *,
        computer: Optional[str] = None,
        clock: Callable[[], datetime] = utc_now,
        remote_log: Optional[Callable[[Attempt], Path]] = None,
    ) -> None:
        """Keep the settings of the checks."""
        self._machines = machines
        self.computer = computer
        self.clock = clock
        self._remote_log = remote_log
        # the takeovers that the jobs of the ``RunJobs`` that owns these checks start and end: a
        # holder read across one of them may be the one before it (``taken_over``)
        self._takeovers_lock = threading.Lock()
        self._takeovers = 0
        self._taking: set[str] = set()

    def provider(self, name: str) -> PlainProvider:
        """Return the provider of the machine ``name``, which acts as this app's computer.

        Raise ``RequestRefusedError`` when the machine is no longer in the list of machines,
        and ``MachinesError`` for one that this version can't reach.
        """
        machine = next((machine for machine in self._machines() if machine.name == name), None)
        if machine is None:
            msg = f"The machine {name} is no longer in the list of machines."
            raise RequestRefusedError(msg)
        return self.through(machine, transport_for(machine))

    def through(self, machine: Machine, transport: Transport) -> PlainProvider:
        """Return the provider of ``machine`` through ``transport``."""
        return PlainProvider(machine, transport, computer=self.computer, clock=self.clock)

    def held(self, provider: PlainProvider) -> PlainProvider:
        """Return ``provider`` with its commands held, for ``logged`` to write them later."""
        if self._remote_log is None:
            return provider
        return self.through(provider.machine, HeldTransport(provider.transport))

    def logged(self, provider: PlainProvider, attempt: Attempt) -> PlainProvider:
        """Return ``provider`` with its commands written to the attempt's ``remote.log``.

        The commands that ``held`` kept are written there first.
        """
        if self._remote_log is None:
            return provider
        transport = provider.transport
        held = transport if isinstance(transport, HeldTransport) else HeldTransport(transport)
        try:
            path = self._remote_log(attempt)
        except Exception:
            _LOGGER.exception("The app's remote_log failed for the run %s", attempt.name)
            return self.through(provider.machine, held.inner)
        return self.through(provider.machine, held.to_file(path))

    def start_takeover(self, run_id: str) -> None:
        """Note that a job of the ``RunJobs`` that owns these checks takes the run over now."""
        with self._takeovers_lock:
            self._taking.add(run_id)
            self._takeovers += 1

    def end_takeover(self, run_id: str) -> None:
        """Note that the takeover of the run has ended, whatever its outcome."""
        with self._takeovers_lock:
            self._taking.discard(run_id)
            self._takeovers += 1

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
        """Record that another computer holds a run that goes on, as ``error`` says.

        ``takeovers`` is ``takeovers()`` before the holder was read. If a job of the ``RunJobs``
        that owns these checks took a run over since then, or takes this one over now, the
        holder read may be the one before: nothing is written, and the next check or cancel
        reads it again. Nor is anything written over another transfer state, such as a removal.
        """
        with self._takeovers_lock:
            if attempt.run_id in self._taking or self._takeovers != takeovers:
                return
            records.set_transfer(
                attempt,
                TransferState.taken_over,
                self.clock(),
                reason=str(error),
                unless=other_than(TransferState.sent),
            )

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
            if observed.holder is not None and observed.holder != provider.computer:
                error = RunTakenOverError(record.ref, observed.holder)
                self.taken_over(records, record.attempt, error, takeovers)
                taken_over(record.attempt)
            elif observed.state.execution is ExecutionState.waiting_for_cores:
                waits.add(record.attempt.name)
        # the line is read again once the states are written: a run moved ahead during the read
        # keeps its place. The first error that isn't a wait fails the round, after the
        # launches. A run that the user abandoned since the read stays as it is
        refusal = _launch_line(
            lambda attempt: self._launch_waiting(provider, attempt),
            [
                record.attempt
                for record in records.waiting(machine)
                if record.attempt.name in waits and _follows(records, record)
            ],
        )
        return Round(going_on=len(going_on), refusal=refusal)

    def _launch_waiting(
        self, provider: PlainProvider, attempt: Attempt
    ) -> Union[WaitingForCoresError, ProviderError, BookingError, None]:
        """Launch a waiting run, as ``_try_launch`` does, and log it unless it still waits.

        Each check tries again: the log of a run that waits for hours would only say so.
        """
        held = self.held(provider)
        waits = False
        try:
            error = _try_launch(held, attempt)
            waits = isinstance(error, WaitingForCoresError)
            return error
        finally:
            if not waits:
                self.logged(held, attempt)


def _follows(records: RunRecordTable, record: RunRecord) -> bool:
    """Return whether this app still follows the attempt of ``record``, as recorded now."""
    attempt = record.attempt
    now = records.attempt(attempt.run_id, attempt.number)
    return not let_go(now.transfer)


def _try_launch(
    provider: PlainProvider, attempt: Attempt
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
) -> Optional[Exception]:
    """Launch the waiting runs in the line's order; return the first error that isn't a wait.

    Once a run waits, a run behind it is tried only when it fits in the cores that were free
    then, among those that it may use, less those of the runs launched since, and it is booked
    among them only: cores freed later go to the run ahead, at the next round. A run that can't
    start for another reason holds no other back.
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
            continue
        else:
            # booked in the room only: the booking takes the lowest free cores, and a core freed
            # since could be one that the run ahead waits for. The run folder keeps its request.
            room_only = attrs.evolve(resources, allowed_cores=tuple(sorted(usable)))
            error = launch(
                attrs.evolve(attempt, request=attrs.evolve(attempt.request, resources=room_only))
            )
        if isinstance(error, WaitingForCoresError):
            room = set(error.free) if room is None else room.intersection(error.free)
        elif error is not None:
            errors.append(error)
        elif room is not None and usable is not None:
            # the booking's cores: the lowest of the room, unless another app booked some of
            # them since; the room then keeps cores that this booking took, as a count did
            room.difference_update(sorted(usable)[:wanted])
    return next(iter(errors), None)

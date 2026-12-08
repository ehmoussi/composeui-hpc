"""Core bookings on a plain machine, under ``flock``, and the queue of the runs that wait.

The bookings of an account are kept on the machine, in ``~/.local/state/composeui-hpc/``, and
shared by every app that uses the companion (ROADMAP §9). One command books: under the lock, it
frees the stale bookings, chooses the lowest free cores and writes the new booking. Two apps
can't book the same cores. A booking ends with its run: nothing frees it explicitly.
"""

from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING, Optional, Union

import attrs

from composeui_hpc.runner.cores import format_cores
from composeui_hpc.runner.model import ALL_CORES, AllCores
from composeui_hpc.runner.serialization import UnreadableError, from_json
from composeui_hpc.runner.transport.errors import decode_output

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import PurePosixPath

    from composeui_hpc.runner.model import Resources
    from composeui_hpc.runner.transport import Transport

BOOKINGS_FOLDER = ".local/state/composeui-hpc"
"""The folder of the bookings, in the account's home folder on the machine."""

_SCRIPT = (resources.files("composeui_hpc.runner") / "bookings_remote.py").read_bytes()

# The bookings script on its standard input, under the lock. $1: the bookings folder, from the
# home folder; then the script's arguments.
_BOOK = """umask 077
state="$HOME/$1"; shift
mkdir -p -- "$state" && exec flock -- "$state/bookings.lock" python3 - "$state" "$@"
"""


_COUNT = "--count"  # the script's mode that books nothing


class BookingError(Exception):
    """The cores couldn't be booked: the bookings script failed on the machine."""


@attrs.frozen
class Booked:
    """A booking made: the run's cores, and the number of cores free before it."""

    cores: tuple[int, ...]
    free: int


@attrs.frozen
class NoFreeCores:
    """A booking refused, as too few cores are free: their number. The run waits."""

    free: int


Booking = Union[Booked, NoFreeCores]
"""The answer of a booking: its cores, or too few free cores."""


@attrs.frozen
class _Answer:
    """What the bookings script prints: the run's cores or ``None``, and the cores free."""

    cores: Optional[tuple[int, ...]] = attrs.field(
        validator=attrs.validators.optional(attrs.validators.min_len(1))
    )
    free: int = attrs.field(validator=attrs.validators.ge(0))


@attrs.frozen
class CoreCount:
    """A machine's cores that runs may use, and those that none of the user's runs holds now."""

    total: int = attrs.field(validator=attrs.validators.ge(0))
    free: int = attrs.field(validator=attrs.validators.ge(0))

    @free.validator
    def _check_free(self, _: attrs.Attribute[int], free: int) -> None:
        if free > self.total:
            msg = f"{free} cores free, more than the machine's {self.total}"
            raise ValueError(msg)


def cores_wanted(resources: Resources) -> int:
    """Return the cores a run takes: its threads, for each of its MPI ranks."""
    return resources.threads * max(resources.ranks, 1)


def book_cores(  # noqa: PLR0913 (each setting is a keyword argument)
    transport: Transport,
    folder: PurePosixPath,
    wanted: int,
    cores: Union[Sequence[int], AllCores],
    *,
    computer: str,
    timeout: float,
) -> Booking:
    """Book ``wanted`` of the machine's ``cores`` for the run in ``folder``, the lowest free ones.

    With ``ALL_CORES``, the machine's cores are those that the account's processes may use,
    read on the machine. The run's ``cores`` file holds them. Raise ``BookingError`` when the
    bookings script fails, such as without ``python3`` or ``flock``, with bookings of a newer
    companion, for a run that has started already, or for a run that takes more cores than the
    machine has.
    """
    completed = transport.run(
        [
            "sh",
            "-c",
            _BOOK,
            "sh",
            BOOKINGS_FOLDER,
            str(folder),
            str(wanted),
            ALL_CORES.value if cores is ALL_CORES else format_cores(cores),
            computer,
        ],
        timeout=timeout,
        stdin=_SCRIPT,
    )
    if completed.returncode != 0:
        msg = f"The cores of {folder} couldn't be booked: {decode_output(completed.stderr)}"
        raise BookingError(msg)
    try:
        answer = from_json(decode_output(completed.stdout), _Answer)
    except UnreadableError as exc:
        # such as a line that the account's shell startup files print before the answer
        msg = (
            f"The answer of the booking of {folder} couldn't be read: {exc}. Check that the "
            "account's shell startup files, such as ~/.bashrc, print nothing."
        )
        raise BookingError(msg) from exc
    if answer.cores is None:
        return NoFreeCores(answer.free)
    return Booked(answer.cores, answer.free)


def count_cores(
    transport: Transport, cores: Union[Sequence[int], AllCores], *, timeout: float
) -> CoreCount:
    """Count the machine's ``cores``, and those that no live booking holds, without a booking.

    The stale bookings count as free, as the next booking frees them. Raise ``BookingError``
    when the bookings script fails, as for ``book_cores``.
    """
    completed = transport.run(
        [
            "sh",
            "-c",
            _BOOK,
            "sh",
            BOOKINGS_FOLDER,
            _COUNT,
            ALL_CORES.value if cores is ALL_CORES else format_cores(cores),
        ],
        timeout=timeout,
        stdin=_SCRIPT,
    )
    if completed.returncode != 0:
        msg = f"The free cores couldn't be counted: {decode_output(completed.stderr)}"
        raise BookingError(msg)
    try:
        return from_json(decode_output(completed.stdout), CoreCount)
    except UnreadableError as exc:
        msg = (
            f"The count of the free cores couldn't be read: {exc}. Check that the account's "
            "shell startup files, such as ~/.bashrc, print nothing."
        )
        raise BookingError(msg) from exc


@attrs.frozen
class WaitingRun:
    """A run that waits for its cores: its key and the cores it takes."""

    key: str
    cores: int


def next_runs(queue: Sequence[WaitingRun], free: int) -> tuple[WaitingRun, ...]:
    """Return the waiting runs that fit in ``free`` cores, in the queue's order.

    A small run may pass a big one, so that cores aren't left idle (ROADMAP §9).
    """
    starting = []
    for run in queue:
        if run.cores <= free:
            starting.append(run)
            free -= run.cores
    return tuple(starting)


def move_to_front(queue: Sequence[WaitingRun], key: str) -> tuple[WaitingRun, ...]:
    """Return ``queue`` with the run ``key`` first: "Start next"."""
    return tuple(sorted(queue, key=lambda run: run.key != key))

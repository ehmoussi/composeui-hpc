"""The core bookings of this computer's runs on Windows, shared by every app of the user.

The watcher itself books, under the lock, and writes the run's ``pid`` before it lets the lock go
(``specs/WindowsStart.tla``): no booking waits for a start. A booking ends with its run.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import attrs

from composeui_hpc.runner.bookings import (
    BOOKINGS_FOLDER,
    Booked,
    BookingError,
    CoreCount,
    NoFreeCores,
    StartedAlreadyError,
)
from composeui_hpc.runner.bookings_remote import choose_cores
from composeui_hpc.runner.cores import format_cores, parse_cores
from composeui_hpc.runner.serialization import (
    UnreadableError,
    from_versioned_json,
    to_versioned_json,
)
from composeui_hpc.runner.windows.folder import PID, claimed, goes_on, put, read
from composeui_hpc.runner.windows.system import ProcessId

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager

    from composeui_hpc.runner.bookings import Booking
    from composeui_hpc.runner.windows.system import System


@attrs.frozen
class CoreBooking:
    """The cores of one run: ``watcher`` is its process, as ``pid`` holds it."""

    folder: str
    cores: str
    computer: str
    booked_at: float
    watcher: str


@attrs.frozen
class BookingsFile:
    """What ``bookings.json`` holds."""

    bookings: tuple[CoreBooking, ...] = ()


def bookings_folder() -> Path:
    """Return the folder of the bookings, in the user's home folder.

    Not in ``AppData``: the Python of the Microsoft Store has a copy of it for itself, and its
    apps wouldn't see the bookings of the others.
    """
    folder = Path.home() / BOOKINGS_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def bookings_lock(seconds: float) -> AbstractContextManager[None]:
    """Hold the lock of the bookings; raise ``TimeoutError`` when it isn't free in time."""
    return claimed(bookings_folder() / "bookings.lock", seconds)


def _live(system: System) -> list[CoreBooking]:
    """Return the bookings of the runs that go on."""
    path = bookings_folder() / "bookings.json"
    text = read(path)
    if text is None:
        return []
    try:
        bookings = from_versioned_json(text, BookingsFile).bookings
    except UnreadableError as error:
        msg = (
            f"The bookings in {path} can't be read: {error}. Once none of your runs is running on "
            "this computer, remove the file."
        )
        raise BookingError(msg) from error
    return [booking for booking in bookings if not _is_stale(system, booking)]


def _is_stale(system: System, booking: CoreBooking) -> bool:
    folder = Path(booking.folder)
    if not folder.is_dir() or (folder / "exit_code").exists():
        return True
    watcher = ProcessId.read(booking.watcher)
    return not (
        (watcher is not None and system.goes_on(watcher))
        # its command outlives a watcher that was killed, until Windows ends the job
        or goes_on(system, folder)
    )


def count_cores(system: System, machine: Sequence[int]) -> CoreCount:
    """Count the ``machine``'s cores and the free ones. Call it under ``bookings_lock``."""
    booked = _booked(_live(system))
    return CoreCount(total=len(machine), free=len(set(machine) - booked))


def _booked(bookings: Sequence[CoreBooking]) -> set[int]:
    return {core for booking in bookings for core in parse_cores(booking.cores)}


def book_cores(  # noqa: PLR0913 (each setting is a keyword argument)
    system: System,
    folder: Path,
    wanted: int,
    machine: Sequence[int],
    *,
    allowed: Optional[Sequence[int]],
    computer: str,
) -> Booking:
    """Book ``wanted`` of the ``machine``'s cores for the run in ``folder``, for this process.

    Call it under ``bookings_lock``, held until ``pid`` is written. Raise ``StartedAlreadyError``
    for a run that has started, and ``BookingError`` for one that takes more cores than there are.
    """
    if (folder / PID).exists():
        msg = "The run has started already: it is never launched twice."
        raise StartedAlreadyError(msg)
    usable = set(machine) if allowed is None else set(machine).intersection(allowed)
    if wanted > len(usable):
        which = "" if allowed is None else f", and may use only {len(usable)} of its cores"
        msg = (
            f"The run takes {wanted} cores, the computer has {len(machine)}{which}. "
            "Ask for fewer threads or ranks, or allow other cores."
        )
        raise BookingError(msg)
    # one that an earlier watcher of this run left, dead before its pid, is stale
    kept = _live(system)
    free = tuple(sorted(set(machine) - _booked(kept)))
    chosen = choose_cores(free, wanted, usable)
    if chosen is None:
        return NoFreeCores(free)
    cores = format_cores(chosen)
    put(folder / "cores", f"{cores}\n")
    booking = CoreBooking(
        folder=str(folder),
        cores=cores,
        computer=computer,
        booked_at=time.time(),
        watcher=system.myself().text(),
    )
    path = bookings_folder() / "bookings.json"
    put(path, to_versioned_json(BookingsFile((*kept, booking))) + "\n")
    return Booked(tuple(chosen), free)

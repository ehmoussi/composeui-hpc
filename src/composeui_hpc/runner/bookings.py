"""Core bookings on a plain machine, under ``flock``, and the queue of the runs that wait.

The bookings of an account are kept on the machine, in ``~/.local/state/composeui-hpc/``, and
shared by every app that uses the companion (ROADMAP §9). One command books, then starts the run:
under the lock, it frees the stale bookings, chooses the lowest free cores that the run may use,
writes the new booking, and runs the command that starts the run. Two apps can't book the same
cores. A booking ends with its run: nothing frees it explicitly.
"""

from __future__ import annotations

import shlex
from importlib import resources
from typing import TYPE_CHECKING, Optional, Union

import attrs

from composeui_hpc.runner.cores import format_cores
from composeui_hpc.runner.model import ALL_CORES, AllCores
from composeui_hpc.runner.runfolder import CANNOT_START, CANNOT_START_SIZE, START_DIED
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
# a script cut by a lost connection lacks it: the launch then ends, and says nothing of the run
_END = "# the end of the script"

# Under the lock, run the bookings script, print its answer, then start the run if it got cores.
# - The script comes on the standard input, and is read before the lock is taken: a computer that
#   sleeps while it sends it holds nobody back. Cut by a lost connection, it isn't run.
# - The lock is on the file descriptor 9, which the commands inherit: when this shell is killed,
#   the script still holds the lock until its end, and no other booking comes between its read
#   and its write. The command that starts the run must close it in what outlives it.
# - The answer is printed in a subshell: on a connection that has ended, printf's SIGPIPE ends
#   the subshell alone, and the run still starts.
# - Why the last launch failed goes: this one says it again if it fails too, in the run folder, for
#   every computer (chpc_fail). It does so under the lock: a slow computer never writes its reason
#   over a newer launch. run.sh may still start while launched exists: it says nothing then. A
#   full disk takes the text, written in place.
# - The script's errors come apart from its answer, which must hold nothing else.
# - A run whose earlier start died is as one never launched: its cores are booked anew. The lock
#   on the bookings keeps two launches from both seeing it.
# $1: the bookings folder, from the home folder; $2: the command that starts the run, as sh reads
# it; then the script's arguments.
_BOOK = (
    START_DIED
    + f"""umask 077
state="$HOME/$1"; start=$2; shift 2; folder=$1
chpc_fail() {{
  if [ -d "$folder" ] && [ ! -e "$folder/launched" ]; then
    why=$(printf '%s' "$2" | tr -s '\\t\\n\\v\\f\\r' ' ')
    LC_ALL=C printf '%-{CANNOT_START_SIZE}.{CANNOT_START_SIZE}s' "$why" 1<> "$folder/{CANNOT_START}"
  fi 2>/dev/null
  printf '%s\\n' "$2" >&2; exit "$1"
}}
script=$(cat)
case $script in *'{_END}') ;; *) exit 1;; esac
said=$({{ mkdir -p -- "$state" && : >> "$state/bookings.lock"; }} 2>&1) &&
  command exec 9>> "$state/bookings.lock" && said=$(flock 9 2>&1) || chpc_fail "$?" "$said"
if chpc_start_died "$folder"; then rm -f "$folder/launched" "$folder/cores"; fi
[ ! -s "$folder/{CANNOT_START}" ] ||
  printf '%{CANNOT_START_SIZE}s' '' 1<> "$folder/{CANNOT_START}"
answer=$({{
  said=$(python3 -c "$script" "$state" "$@" 2>&1 >&3 3>&-); code=$?
  if [ "$code" -eq 0 ]; then printf '%s' "$said" >&2; else printf '%s' "$said"; fi; exit "$code"
}} 3>&1) || chpc_fail "$?" "$answer"
(printf '%s\\n' "$answer") 2>/dev/null
case $answer in '{{"cores": ['[0-9]*)
  said=$(sh -c "$start" 2>&1) || chpc_fail "$?" "$said";;
esac
"""
)

EXIT_NOT_STARTED = 80
"""The exit code of a command given to ``book_cores`` that booked, and couldn't start the run."""

_COUNT = "--count"  # the script's mode that books nothing
_EXIT_STARTED = 4  # the script's exit code for a run that has been launched already


class BookingError(Exception):
    """The cores couldn't be booked: the bookings script failed on the machine."""


class StartedAlreadyError(BookingError):
    """The run has been launched already, such as by another app: it is never launched twice.

    Internal: the apps catch it as a ``BookingError``.
    """


class NotStartedError(Exception):
    """The cores are booked, and the command that starts the run failed: its error output."""


@attrs.frozen
class Booked:
    """A booking made: the run's cores, and the machine's cores free before it."""

    cores: tuple[int, ...]
    free: tuple[int, ...]


@attrs.frozen
class NoFreeCores:
    """A booking refused, as too few of the cores that the run may use are free. The run waits.

    ``free`` are the machine's free cores, those that the run may not use included.
    """

    free: tuple[int, ...]


Booking = Union[Booked, NoFreeCores]
"""The answer of a booking: its cores, or too few free cores."""


@attrs.frozen
class _Answer:
    """What the bookings script prints: the run's cores or ``None``, and the free cores."""

    cores: Optional[tuple[int, ...]] = attrs.field(
        validator=attrs.validators.optional(attrs.validators.min_len(1))
    )
    free: tuple[int, ...]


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
    then: Sequence[str],
    allowed: Optional[Sequence[int]] = None,
) -> Booking:
    """Book ``wanted`` of the machine's ``cores`` for the run in ``folder``, then start it.

    The cores are the lowest free ones. ``then`` is the command that starts the run: it runs on
    the machine once the cores are booked, under the same lock, held on the file descriptor 9: it
    closes it in what outlives it. So another booking waits for the run's start. When ``then``
    exits with ``EXIT_NOT_STARTED``, raise ``NotStartedError``: the booking stays, unless
    ``then`` removed the run's ``cores`` file, as the run can't start any more.

    With ``ALL_CORES``, the machine's cores are those that the account's processes may use,
    read on the machine. With ``allowed``, the run's cores are chosen among those of the
    machine's cores only: when too few of them are free, the run waits, even with other cores
    free. The run's ``cores`` file holds its cores. Raise ``BookingError`` when the bookings script
    fails, such as without ``python3`` or ``flock``, with bookings of a newer companion or damaged
    ones, or for a run that takes more cores than the machine has, or than it may use there. For a
    run that has started already, it is a ``StartedAlreadyError``.
    """
    completed = transport.run(
        [
            "sh",
            "-c",
            _BOOK,
            "sh",
            BOOKINGS_FOLDER,
            shlex.join(then),
            str(folder),
            str(wanted),
            ALL_CORES.value if cores is ALL_CORES else format_cores(cores),
            ALL_CORES.value if allowed is None else format_cores(allowed),
            computer,
        ],
        timeout=timeout,
        stdin=_SCRIPT + _END.encode(),
    )
    if completed.returncode == EXIT_NOT_STARTED:
        raise NotStartedError(decode_output(completed.stderr).strip())
    if completed.returncode != 0:
        why = decode_output(completed.stderr).strip()
        msg = f"The cores of {folder} couldn't be booked: {why}"
        raise (StartedAlreadyError if completed.returncode == _EXIT_STARTED else BookingError)(msg)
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
            ":",  # nothing to start: a count books nothing
            _COUNT,
            ALL_CORES.value if cores is ALL_CORES else format_cores(cores),
        ],
        timeout=timeout,
        stdin=_SCRIPT + _END.encode(),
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

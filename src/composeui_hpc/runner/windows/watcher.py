"""The watcher of a run on Windows: a process, detached from the app, that runs the command.

It books the run's cores, runs the environment's setup lines and the command in a job, and decides
alone how the run ends: by itself, at its time limit, or by a cancel, for which an app writes
``cancel_requested``. ``specs/WindowsEnd.tla`` checks the order of what it writes.
"""

from __future__ import annotations

import contextlib
import enum
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Optional

import attrs

from composeui_hpc.runner.bookings import (
    BookingError,
    NoFreeCores,
    StartedAlreadyError,
    cores_wanted,
)
from composeui_hpc.runner.cores import parse_cores
from composeui_hpc.runner.model import Attempt, Command, MemoryCap
from composeui_hpc.runner.runfolder import (
    EXIT_CANCELED_BEFORE_START,
    EXIT_EARLIER_INPUT,
    EXIT_NO_RUN_FOLDER,
    EXIT_SETUP,
    EXIT_TIME_LIMIT,
    KILL_AFTER_S,
    LOG,
    REQUEST_FORMAT,
    FolderState,
    RequestFile,
    earlier_path,
)
from composeui_hpc.runner.serialization import UnreadableError, from_versioned_json, to_json
from composeui_hpc.runner.transfers import RESULTS
from composeui_hpc.runner.windows.bookings import book_cores, bookings_lock
from composeui_hpc.runner.windows.command import Program, find_program, merged, parse_variables
from composeui_hpc.runner.windows.earlier import CopyStoppedError, EarlierError, copy_earlier
from composeui_hpc.runner.windows.folder import (
    ATTACHED,
    COMMAND_PID,
    PID,
    claimed,
    goes_on,
    lock_of,
    put,
    read,
    say_why_not_started,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from composeui_hpc.runner.windows.system import Job, System

START = "start.json"
"""The file of the run folder that says what the watcher runs."""

POLL_S = 0.1
"""How often the watcher looks for a cancel."""

LEFT_GRACE_S = 5.0
"""What a command that ended by itself left has this time to end."""

_AFTER_END_S = 10.0  # how long Windows may take to end the processes of a job
EXIT_NOT_FOUND = 127
"""The exit code of a run whose command isn't found, as a shell gives it."""
EXIT_NOT_RUN = 126
"""The exit code of a run whose command Windows can't start, as a shell gives it."""


@attrs.frozen
class StartFile:
    """What ``start.json`` holds: the environment's setup lines, then the command.

    ``path`` comes first in the ``PATH`` that the setup lines leave, and ``variables`` replace
    theirs. ``setup`` holds lines of ``cmd.exe``.
    """

    setup: tuple[str, ...]
    path: str
    variables: dict[str, str]
    command: Command
    time_limit_s: Optional[int] = None


@attrs.frozen
class Launch:
    """What an app asks a watcher: the run, and where to answer.

    ``cores`` are the machine's, in ``taskset`` syntax, or ``None`` for all those of the computer.
    ``seconds`` bounds the wait for the bookings. ``attached`` accepts a run that ends with the
    app.
    """

    folder: str
    cores: Optional[str]
    computer: str
    answer: str
    seconds: float
    attached: bool = False


class Outcome(enum.Enum):
    """What a watcher did of a launch."""

    started = "started"
    waits = "waits"
    already = "already"
    refused = "refused"
    ends_with_the_app = "ends_with_the_app"


@attrs.frozen
class Answer:
    """What the watcher answers, once, as soon as it knows whether the run starts."""

    outcome: Outcome
    free: tuple[int, ...] = ()
    why: str = ""


class EndedBy(enum.Enum):
    """What ended a command that didn't end by itself: the first of the two that came."""

    limit = "limit"
    cancel = "cancel"


def watch(system: System, launch: Launch) -> None:
    """Start the run that ``launch`` asks for, answer, then follow the run to its end."""
    folder = Path(launch.folder)
    attached = system.ends_with_its_starter()
    if attached and not launch.attached:
        _answer(launch, Answer(Outcome.ends_with_the_app))
        return
    try:
        answer = _begin(system, launch, folder)
    except StartedAlreadyError as error:
        answer = Answer(Outcome.already, why=str(error))
    except (BookingError, UnreadableError, OSError) as error:
        answer = Answer(Outcome.refused, why=str(error))
    if answer.outcome is Outcome.refused:
        say_why_not_started(folder, answer.why)
    _answer(launch, answer)
    if answer.outcome is Outcome.started:
        if attached:
            _try_put(folder / ATTACHED, "1\n")
        _Run(system, folder).follow()


def _answer(launch: Launch, answer: Answer) -> None:
    # the app can have ended meanwhile: the run goes on without it
    _try_put(Path(launch.answer), to_json(answer))


def _begin(system: System, launch: Launch, folder: Path) -> Answer:
    """Book the run's cores and write its ``pid``, under the lock of the bookings."""
    request = _attempt(folder).request
    machine = system.cores() if launch.cores is None else parse_cores(launch.cores)
    with bookings_lock(launch.seconds):
        say_why_not_started(folder, "")
        booking = book_cores(
            system,
            folder,
            cores_wanted(request.resources),
            machine,
            allowed=request.resources.allowed_cores,
            computer=launch.computer,
        )
        if isinstance(booking, NoFreeCores):
            return Answer(Outcome.waits, free=booking.free)
        # a removal takes this lock too: it finds the pid, or the watcher finds the folder gone
        with claimed(lock_of(folder), launch.seconds):
            _attempt(folder)
            put(folder / PID, system.myself().text() + "\n")
    return Answer(Outcome.started)


def _attempt(folder: Path) -> Attempt:
    text = read(folder / "request.json")
    if text is None:
        msg = "The run folder no longer exists: the run was removed as it started."
        raise FileNotFoundError(msg)
    return from_versioned_json(text, RequestFile, REQUEST_FORMAT).attempt


def _try_put(path: Path, text: str) -> None:
    """Write a file that the run can do without, such as on a full disk."""
    with contextlib.suppress(OSError):
        put(path, text)


class _EndedError(Exception):
    """The run ends before its command: its exit code, and what the log says."""

    def __init__(self, code: int, why: str) -> None:
        super().__init__(why)
        self.code = code


class _Run:
    """A run whose ``pid`` is written: its command, then its end."""

    def __init__(self, system: System, folder: Path) -> None:
        self._system = system
        self._folder = folder
        self._work = folder / RESULTS
        self._ended_by: Optional[EndedBy] = None
        # when what goes on is ended, once it got Ctrl+Break
        self._until: Optional[float] = None

    def follow(self) -> None:
        """Run the command, end what it left, and write how the run ended."""
        try:
            log = (self._work / LOG).open("ab")
        except OSError:
            code = EXIT_NOT_RUN if self._work.is_dir() else EXIT_NO_RUN_FOLDER
        else:
            with log:
                code = self._work_in_job(log)
        # last, and with no file open in the folder: from here on, an app can remove it
        _try_put(self._folder / "exit_code", f"{code}\n")
        _try_put(self._folder / "state", f"{FolderState.ended.value}\n")

    def _work_in_job(self, log: BinaryIO) -> int:
        cores = parse_cores(read(self._folder / "cores") or "")
        job = self._system.new_job(cores)
        try:
            try:
                code = self._compute(job, log)
            except _EndedError as error:
                code = error.code
                _say(log, str(error))
            except (OSError, UnreadableError) as error:  # such as a full disk
                code = EXIT_NOT_RUN
                _say(log, f"The command couldn't be started: {error}")
            if self._ended_by is EndedBy.limit:
                # whatever the command's: it can end with 0 once it has saved
                code = EXIT_TIME_LIMIT
                _try_put(self._folder / "time_limit_reached", "1\n")
            elif self._ended_by is EndedBy.cancel:
                _try_put(self._folder / "canceled", "1\n")
            _try_put(self._folder / "command_ended", f"{code}\n")
            self._end_left(job, log)
        finally:
            job.close()
        return code

    def _compute(self, job: Job, log: BinaryIO) -> int:
        """Prepare the run, then run its command; return its exit code."""
        self._system.keep_awake()
        _try_put(self._folder / "state", f"{FolderState.running.value}\n")
        attempt = _attempt(self._folder)
        if attempt.request.resources.memory_mb is not None:
            _try_put(self._folder / "memory_cap", f"{MemoryCap.uncapped.value}\n")
        start = from_versioned_json(read(self._folder / START) or "", StartFile)
        self._copy_earlier(attempt)
        environment = self._set_up(start, job, log)
        self._refuse_canceled()
        try:
            program = find_program(start.command, environment, self._work)
        except FileNotFoundError as error:
            raise _EndedError(EXIT_NOT_FOUND, str(error)) from error
        return self._run(job, program, environment, log, limit=start.time_limit_s)

    def _asked(self) -> bool:
        return (self._folder / "cancel_requested").exists()

    def _refuse_canceled(self) -> None:
        if self._ended_by is None and self._asked():
            self._ended_by = EndedBy.cancel
        if self._ended_by is not None:
            raise _EndedError(EXIT_CANCELED_BEFORE_START, "Canceled before the command started.")

    def _copy_earlier(self, attempt: Attempt) -> None:
        for earlier in dict.fromkeys(attempt.request.earlier_inputs):
            self._refuse_canceled()
            target = Path(earlier_path(attempt, earlier).as_posix())
            try:
                copy_earlier(self._system, earlier, target, self._asked)
            except CopyStoppedError:
                self._refuse_canceled()
            except (EarlierError, OSError) as error:
                why = f"An input from an earlier run couldn't be copied: {error}"
                raise _EndedError(EXIT_EARLIER_INPUT, why) from error

    def _set_up(self, start: StartFile, job: Job, log: BinaryIO) -> dict[str, str]:
        """Run the setup lines, and return the variables that they leave to the command."""
        environment = merged(os.environ, {})
        # what tells a Python of a virtual environment where it is: the watcher's, not the solver's
        environment.pop("__PYVENV_LAUNCHER__", None)
        if start.setup:
            self._refuse_canceled()
            environment = self._run_setup(start.setup, environment, job, log)
        path = os.pathsep.join(filter(None, (start.path, environment.get("PATH", ""))))
        return merged(environment, {**start.variables, "PATH": path})

    def _run_setup(
        self, setup: Sequence[str], environment: Mapping[str, str], job: Job, log: BinaryIO
    ) -> dict[str, str]:
        script, variables = self._folder / "setup.cmd", self._folder / "setup.variables"
        # the lines leave their variables in a cmd of their own: a second one, started by it,
        # prints them in UTF-16. The first would print the lines' own output so too
        lines = (
            "@echo off",
            "chcp 65001 >nul",
            *setup,
            f'cmd /u /d /c set > "{variables}"',
        )
        script.write_bytes("".join(f"{line}\r\n" for line in lines).encode())
        code = self._run(job, Program(script), environment, log)
        self._refuse_canceled()
        try:
            found = parse_variables(variables.read_text("utf-16-le"))
        except FileNotFoundError:
            why = (
                f"The environment's setup lines ended the run (exit code {code}): the command "
                'never started. A line that runs a batch file starts with "call".'
            )
            raise _EndedError(EXIT_SETUP, why) from None
        finally:
            with contextlib.suppress(OSError):
                variables.unlink()  # it can hold secrets of the environment
        return found

    def _run(
        self,
        job: Job,
        program: Program,
        environment: Mapping[str, str],
        log: BinaryIO,
        *,
        limit: Optional[float] = None,
    ) -> int:
        """Run ``program`` to its end, or end it: its Ctrl+Break, once, then the job's end."""
        try:
            command = job.start(program, environment, self._work, log)
        except (OSError, ValueError) as error:
            raise _EndedError(EXIT_NOT_RUN, f"{program.path}: {error}") from error
        # before it runs: whoever finds the watcher dead still sees what computes
        put(self._folder / COMMAND_PID, command.process.text() + "\n")
        command.resume()
        due = None if limit is None else self._system.elapsed() + limit
        while True:
            # first: a command that has ended keeps its own end
            code = command.ended(POLL_S)
            if code is not None:
                return code
            if self._until is None:
                grace = self._grace_asked(due)
                if grace is not None:
                    self._until = self._system.elapsed() + grace
                    command.interrupt()
            elif self._system.elapsed() >= self._until:
                job.end()

    def _grace_asked(self, due: Optional[float]) -> Optional[float]:
        """Return the grace of the cancel or of the time limit, or ``None`` before both."""
        if self._asked():
            self._ended_by = EndedBy.cancel
            return self._cancel_grace()
        if due is not None and self._system.elapsed() >= due:
            self._ended_by = EndedBy.limit
            return float(KILL_AFTER_S)
        return None

    def _cancel_grace(self) -> float:
        """Return the grace that the cancel gives, in seconds: what ``cancel_requested`` holds."""
        try:
            return float(read(self._folder / "cancel_requested") or "")
        except ValueError:
            return float(KILL_AFTER_S)

    def _end_left(self, job: Job, log: BinaryIO) -> None:
        """End what the command left, which would compute beside the next run on its cores.

        After a cancel or a time limit, it has the rest of the grace: a solver under a batch file,
        which ends at once, saves its results meanwhile.
        """
        elapsed = self._system.elapsed
        until = elapsed() + LEFT_GRACE_S if self._until is None else self._until
        while job.count() and elapsed() < until:
            time.sleep(POLL_S)
        if not job.count():
            return
        # not how many: Windows counts the console too
        _say(log, "The run left programs in the background: ended with it, to free its cores.")
        job.end()
        until = elapsed() + _AFTER_END_S
        while job.count() and elapsed() < until:
            time.sleep(POLL_S)


def _say(log: BinaryIO, text: str) -> None:
    with contextlib.suppress(OSError):
        log.write(f"{text}\n".encode())
        log.flush()


def follow_log(system: System, folder: Path, offset: int, out: BinaryIO) -> bool:
    """Write the run's log to ``out`` from byte ``offset`` until the run ends.

    Return whether the run folder is still there. The log is opened for each read: open, it would
    hold back the removal of the folder.
    """
    log = folder / RESULTS / LOG
    while folder.is_dir():
        # before the log: what the run wrote before its end is then read
        ends = (folder / "exit_code").exists() or not goes_on(system, folder)
        with contextlib.suppress(FileNotFoundError), log.open("rb") as file:
            file.seek(offset)
            while True:
                part = file.read(1 << 16)
                if not part:
                    break
                out.write(part)
                offset += len(part)
        out.flush()
        if ends:
            return True
        time.sleep(POLL_S)
    return False

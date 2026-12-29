"""The provider of this computer on Windows: a watcher per run, read from its run folder."""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import shutil
import stat
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional, Union

import attrs

from composeui_hpc.runner.bookings import BookingError, StartedAlreadyError
from composeui_hpc.runner.cores import format_cores
from composeui_hpc.runner.model import (
    ALL_CORES,
    WORKING_FOLDER,
    ExecutionState,
    RunRef,
    RunState,
    attempt_name,
)
from composeui_hpc.runner.providers.base import (
    SIZES_TIMEOUT_S,
    EarlierRunGoneError,
    FolderSize,
    KeptRunError,
    ObservedRun,
    ProviderError,
    RemoteCopyGoneError,
    RequestRefusedError,
    RunBusyError,
    RunResults,
    RunTakenOverError,
    StoredRun,
    StoredRuns,
    StoredSizes,
    UnreadableFolder,
    WaitingForCoresError,
)
from composeui_hpc.runner.providers.plain import CANCEL_GRACE_S, utc_now
from composeui_hpc.runner.providers.shared import (
    EXIT_KILLED,
    FORMATS,
    GONE_REASON,
    FolderFiles,
    check_cores,
    check_request,
    environment_of,
    first_attempt,
    folder_state,
    following_attempt,
    held_by_other_app,
    machine_cores,
    read_cores,
    read_memory_cap,
    read_request,
    read_retrievals,
    wait_for_end,
)
from composeui_hpc.runner.runfolder import (
    CANNOT_START,
    CANNOT_START_SIZE,
    KILL_AFTER_S,
    NEVER_SENT,
    NEVER_SENT_DAYS,
    SEND_LIMIT,
    FolderState,
    RequestFile,
    Retrieval,
    RetrievedFile,
    RunFolderError,
    RunFolderExistsError,
    app_files,
    request_format,
)
from composeui_hpc.runner.serialization import (
    UnreadableError,
    from_json,
    to_json,
    to_versioned_json,
)
from composeui_hpc.runner.transfers import (
    RESULTS,
    FileList,
    NotEnoughSpaceError,
    PartlyRetrievedError,
    RemoteFile,
    RetrievalError,
    name_problem,
    place_results,
    sync_files,
)
from composeui_hpc.runner.transport.base import FileDate, HeldContent
from composeui_hpc.runner.transport.errors import InputChangedError
from composeui_hpc.runner.windows.bookings import bookings_folder, bookings_lock, count_cores
from composeui_hpc.runner.windows.command import batch_problem, search_path
from composeui_hpc.runner.windows.earlier import (
    EarlierError,
    EarlierGoneError,
    check_earlier,
    earlier_size,
)
from composeui_hpc.runner.windows.folder import (
    ATTACHED,
    PID,
    claimed,
    copy_file,
    files_of,
    goes_on,
    is_link,
    lock_of,
    patiently,
    put,
    read,
    say_why_not_started,
)
from composeui_hpc.runner.windows.main import FOLLOW, MAIN, WATCH
from composeui_hpc.runner.windows.packaged import ROLE, executable
from composeui_hpc.runner.windows.system import ProcessId, Started, System, Way
from composeui_hpc.runner.windows.watcher import (
    START,
    Answer,
    Launch,
    Outcome,
    StartFile,
    follow_log,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from datetime import datetime

    from composeui_hpc.runner.bookings import CoreCount
    from composeui_hpc.runner.inputs import KeptStudy
    from composeui_hpc.runner.model import Attempt, EarlierInput, Machine, Resources, RunRequest
    from composeui_hpc.runner.transfers import ListedFile

_LOGGER = logging.getLogger(__name__)

_STEP_S = 0.05
_REMOVE_S = 5.0  # how long a removal waits for a file that another program holds open
_AFTER_KILL_S = 10.0  # how long Windows may take to end the job of a watcher that was killed
_CRASH = 0x80000000  # from here on, an exit code is one of Windows' own errors

ENDS_WITH_THE_APP = "Windows ends this run when the app that started it closes."
"""The reason of a run whose watcher couldn't leave the app's job."""

HUNG_AFTER_S = 15.0
"""How long after the grace, 30 s at least, a watcher that doesn't end a canceled run is killed."""


class WindowsProvider:
    """Runs on this computer, under Windows. ``provider_for`` makes it.

    The settings are those of ``PlainProvider``. ``system`` gives the calls of Windows.
    """

    def __init__(  # noqa: PLR0913 (each setting is a keyword argument with a default)
        self,
        machine: Machine,
        system: System,
        *,
        computer: Optional[str] = None,
        app: Optional[str] = None,
        timeout: float = 30,
        cancel_grace: float = CANCEL_GRACE_S,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        """Run on ``machine``, this computer."""
        self.machine = machine
        self.computer = computer if computer is not None else platform.node()
        self.app = app
        self.timeout = timeout
        self.cancel_grace = cancel_grace
        self._system = system
        self._clock = clock
        self._workspace = Path(machine.workspace.as_posix())

    def reach(self, *, timeout: Optional[float] = None) -> None:
        """Do nothing: this computer answers."""

    def cores(self) -> int:
        """Return the number of cores that runs may use."""
        return len(self._machine_cores())

    def _machine_cores(self) -> tuple[int, ...]:
        cores = machine_cores(self.machine)
        return self._system.cores() if cores is ALL_CORES else cores

    def free_cores(self) -> CoreCount:
        """Return the cores that runs may use, and those that no run of the user holds."""
        try:
            with bookings_lock(self.timeout):
                return count_cores(self._system, self._machine_cores())
        except TimeoutError as error:
            raise BookingError(str(error)) from error

    def check(self, request: RunRequest) -> None:
        """Refuse a request that this computer can't run, as ``PlainProvider.check`` does.

        The cores are those of Windows: 64 at most. A batch file refuses some arguments.
        """
        check_request(self.machine, request)
        cores = machine_cores(self.machine)
        if cores is not ALL_CORES:
            others = sorted(set(cores).difference(self._system.cores()))
            if others:
                msg = (
                    f"The cores {format_cores(others)} of the machine {self.machine.name} aren't "
                    f"cores of this computer that a run can use: "
                    f"{format_cores(self._system.cores())}."
                )
                raise RequestRefusedError(msg)
        check_cores(self.machine, request, self._machine_cores())
        problem = batch_problem(request.command.program, request.command.arguments)
        if problem is not None:
            raise RequestRefusedError(problem)

    def new_attempt(self, request: RunRequest) -> Attempt:
        """Return the first attempt of a new run of ``request``: a new run ID, and its folder."""
        return first_attempt(self.machine, request, self._clock())

    def next_attempt(self, previous: Attempt, resources: Resources) -> Attempt:
        """Return the attempt after ``previous``, with ``resources``, in a folder of its own."""
        return following_attempt(self.machine, previous, resources)

    def check_earlier(self, request: RunRequest) -> int:
        """Check that the request's inputs from earlier runs can be copied; return their bytes."""
        return sum(map(self._earlier_size, dict.fromkeys(request.earlier_inputs)))

    def _earlier_size(self, earlier: EarlierInput) -> int:
        try:
            return earlier_size(check_earlier(self._system, earlier))
        except EarlierGoneError as error:
            ref = RunRef(machine=self.machine.name, folder=earlier.folder)
            raise EarlierRunGoneError(ref) from error
        except (EarlierError, OSError) as error:
            msg = f"The inputs from earlier runs can't be copied: {error}"
            raise RequestRefusedError(msg) from error

    def start(
        self,
        attempt: Attempt,
        inputs: Optional[FileList] = None,
        progress: Optional[Callable[[int], None]] = None,
        files: Optional[Mapping[str, bytes]] = None,
    ) -> RunRef:
        """Send the attempt's run with ``send``, then ``launch`` it."""
        self.send(attempt, inputs, progress, files)
        return self.launch(attempt)

    def send(
        self,
        attempt: Attempt,
        inputs: Optional[FileList] = None,
        progress: Optional[Callable[[int], None]] = None,
        files: Optional[Mapping[str, bytes]] = None,
    ) -> None:
        """Make the attempt's run folder, with a copy of its inputs, without launching the run.

        It raises as ``PlainProvider.send`` does. The results never touch the inputs of the study.
        """
        checked = app_files(files or {})
        for name in checked:
            problem = name_problem(name, windows=True)
            if problem is not None:
                msg = f"An app's file can't be written: {problem}"
                raise ValueError(msg)
        script = self.script(attempt)
        began = self._clock()
        try:
            for made in (self._workspace, _path(self.machine.tmpdir)):
                made.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            msg = f"A folder of the machine {self.machine.name} couldn't be made: {error}"
            raise ProviderError(msg) from error
        needed = self.check_earlier(attempt.request) + (0 if inputs is None else inputs.total)
        free = shutil.disk_usage(self._workspace).free
        if free < needed:
            where = f"in {self._workspace}"
            raise NotEnoughSpaceError(where, needed, free)
        if self._clock() - began > SEND_LIMIT:  # the computer slept
            msg = f"The send of the run {attempt.name} began more than a day ago: send it again."
            raise RunFolderError(msg)
        self._make_folder(attempt, script, checked)
        folder = _path(attempt.folder)
        try:
            _copy_inputs(() if inputs is None else inputs.files, folder, progress)
            put(folder / "state", f"{FolderState.sent.value}\n")
        except BaseException:
            ref = RunRef(machine=self.machine.name, folder=attempt.folder)
            with contextlib.suppress(ProviderError, UnreadableError, OSError):
                self._remove(ref, launched=False)
            raise

    def _make_folder(
        self, attempt: Attempt, script: str, files: Mapping[PurePosixPath, bytes]
    ) -> None:
        """Make the run folder, ``request.json`` last, unless the attempt must not start."""
        folder = _path(attempt.folder)
        try:
            folder.mkdir()
        except FileExistsError as error:
            msg = f"The run folder exists already: {folder}"
            raise RunFolderExistsError(msg) from error
        except OSError as error:
            msg = f"The run folder {folder} couldn't be made: {error}"
            raise RunFolderError(msg) from error
        request_file = RequestFile(attempt=attempt, computer=self.computer)
        try:
            _check_never_sent(folder)
            (folder / WORKING_FOLDER).mkdir()
            for name, data in files.items():
                target = folder / WORKING_FOLDER / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            (folder / CANNOT_START).write_bytes(b" " * CANNOT_START_SIZE)
            put(folder / START, script)
            put(folder / "holder", f"{self.computer}\n")
            put(
                folder / "request.json",
                to_versioned_json(request_file, request_format(request_file)) + "\n",
            )
            # last, once this one can be read: of two made at once, one at least finds the other
            self._check_others(attempt)
        except BaseException as error:
            shutil.rmtree(folder, ignore_errors=True)
            if isinstance(error, OSError):
                msg = f"The run folder {folder} couldn't be made: {error}"
                raise RunFolderError(msg) from error
            raise

    def _check_others(self, attempt: Attempt) -> None:
        """Raise ``RunFolderError`` when another attempt of the run goes on, or is a later one."""
        first = self._workspace / attempt_name(attempt.run_id, 1)
        for other in (first, *self._workspace.glob(f"{attempt.run_id}.*")):
            last = other.name.rpartition(".")[2]
            number = 1 if other == first else int(last) if last.isdecimal() else None
            if number is None or not (other / "request.json").exists():
                continue
            if number > attempt.number:
                msg = (
                    f"The attempt {number} of the run is on the machine already: this one is out "
                    "of date."
                )
                raise RunFolderError(msg)
            if number < attempt.number and not self._is_over(other):
                msg = f"The attempt {number} of the run goes on: take it over to follow it."
                raise RunFolderError(msg)

    def _is_over(self, folder: Path) -> bool:
        """Return whether a run has ended, or never starts."""
        if (folder / "exit_code").exists():
            return True
        if (folder / PID).exists():
            return not goes_on(self._system, folder)
        return (folder / "cancel_requested").exists()

    def script(self, attempt: Attempt) -> str:
        """Return the ``start.json`` that ``send`` writes: what the watcher runs."""
        self.check(attempt.request)
        environment = environment_of(self.machine, attempt.request.environment)
        tmpdir = str(_path(self.machine.tmpdir))
        limits = attempt.request.resources
        start = StartFile(
            setup=environment.setup,
            path=search_path(environment),
            variables={
                "OMP_NUM_THREADS": str(limits.threads),
                "TEMP": tmpdir,
                "TMP": tmpdir,
                "TMPDIR": tmpdir,
            },
            command=attempt.request.command,
            time_limit_s=limits.time_limit_s,
        )
        return to_versioned_json(start) + "\n"

    def launch(self, attempt: Attempt) -> RunRef:
        """Start the run's watcher, detached, and wait until it has booked the cores or not.

        It raises as ``PlainProvider.launch`` does.
        """
        ref = RunRef(machine=self.machine.name, folder=attempt.folder)
        cores = machine_cores(self.machine)
        launch = Launch(
            folder=str(_path(attempt.folder)),
            cores=None if cores is ALL_CORES else format_cores(cores),
            computer=self.computer,
            answer="",
            # it can wait for the starts of other runs
            seconds=3 * self.timeout,
        )
        for way in Way:
            answer = self._ask(attrs.evolve(launch, attached=way is Way.attached), way)
            if answer is None or answer.outcome is Outcome.ends_with_the_app:
                continue
            if answer.outcome is Outcome.waits:
                raise WaitingForCoresError(ref, answer.free)
            if answer.outcome is Outcome.already:
                raise StartedAlreadyError(answer.why)
            if answer.outcome is Outcome.refused:
                raise BookingError(answer.why)
            if way is Way.attached:
                _LOGGER.warning("Windows ends the run in %s with this app.", ref.folder)
            return ref
        msg = f"The run in {ref.folder} didn't start: Windows refuses to start its watcher."
        raise ProviderError(msg)

    def _ask(self, launch: Launch, way: Way) -> Optional[Answer]:
        """Start a watcher in this ``way``, and return its answer; ``None`` if Windows refuses."""
        folder = Path(launch.folder)
        path = bookings_folder() / f"answer-{uuid.uuid4().hex}.json"
        launch = attrs.evolve(launch, answer=str(path))
        try:
            started = self._start_watcher(launch, way)
            if started is None:
                return None
            # the wait for the bookings, then the start of Python
            until = time.monotonic() + launch.seconds + self.timeout
            while True:
                ended = started.ended()  # before the answer: it answers before it ends
                text = read(path)
                if text is not None:
                    return from_json(text, Answer)
                if ended:
                    why = (
                        "The watcher ended before it started the run: is the disk full, or does an "
                        "antivirus block Python?"
                    )
                    say_why_not_started(folder, why)
                    msg = f"The run in {folder} didn't start: {why}"
                    raise ProviderError(msg)
                if time.monotonic() >= until:
                    msg = f"The run in {folder} hasn't started yet: it still may."
                    raise ProviderError(msg)
                time.sleep(_STEP_S)
        finally:
            with contextlib.suppress(OSError):
                path.unlink()

    def _start_watcher(self, launch: Launch, way: Way) -> Optional[Started]:
        try:
            return self._system.start_watcher((WATCH, to_json(launch)), way)
        except OSError as error:
            why = f"Windows can't start Python for it: {error}"
            say_why_not_started(Path(launch.folder), why)
            msg = f"The run in {launch.folder} didn't start: {why}"
            raise ProviderError(msg) from error

    def states(self, refs: Sequence[RunRef]) -> dict[RunRef, RunState]:
        """Return the execution state of each run, read from its folder."""
        return {ref: observed.state for ref, observed in self.observe(refs).items()}

    def observe(self, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        """Return the state of each run as ``states`` does, with the computer that holds it."""
        observed_at = self._clock()
        observed = ((ref, self._try_observe(ref, observed_at)) for ref in refs)
        return {ref: run for ref, run in observed if run is not None}

    def _try_observe(self, ref: RunRef, observed_at: datetime) -> Optional[ObservedRun]:
        try:
            return self._observe(_path(ref.folder), observed_at)
        except (OSError, ValueError) as error:
            _LOGGER.warning("The state of the run in %s can't be read: %s", ref.folder, error)
            return None

    def _observe(self, folder: Path, observed_at: datetime) -> ObservedRun:
        if not folder.is_dir():
            return ObservedRun(
                RunState(ExecutionState.unknown, observed_at, reason=GONE_REASON), None
            )
        # whether it goes on, then the code, then the marks (AliveFirst of WindowsEnd.tla)
        started = (folder / PID).exists()
        alive = goes_on(self._system, folder)
        code = _code(folder / "exit_code")
        if code is None and not alive:
            code = _code(folder / "command_ended")
        native = read(folder / "state")
        files = FolderFiles(
            state=None if native is None else FolderState(native.strip()),
            exit_code=code,
            cancel_requested=(folder / "cancel_requested").exists(),
            canceled=(folder / "canceled").exists(),
            out_of_memory=False,
            time_limit_reached=(folder / "time_limit_reached").exists(),
            started=started,
            alive=alive,
            launched=started,
        )
        state = attrs.evolve(
            folder_state(files, observed_at),
            cores=read_cores(read(folder / "cores") or "") if started else None,
            memory_cap=read_memory_cap(read(folder / "memory_cap") or ""),
        )
        if state.execution is ExecutionState.waiting_for_cores:
            why = (read(folder / CANNOT_START) or "").strip(" \ufffd")
            state = attrs.evolve(state, reason=why or None)
        elif state.execution is ExecutionState.running and (folder / ATTACHED).exists():
            state = attrs.evolve(state, reason=ENDS_WITH_THE_APP)
        elif state.execution is ExecutionState.failed and code is not None and code >= _CRASH:
            state = attrs.evolve(state, reason=f"The command crashed: Windows error 0x{code:08X}.")
        holder, other_app = self._holder(folder)
        return ObservedRun(state, holder, other_app)

    def _holder(self, folder: Path) -> tuple[Optional[str], bool]:
        """Return the computer that holds the run, and whether another of its apps does."""
        holder = (read(folder / "holder") or "").strip() or None
        taken_over = (read(folder / "taken_over") or "").strip()
        return holder, held_by_other_app(self.computer, self.app, holder, taken_over)

    def wait(self, ref: RunRef, *, poll: float = 1, timeout: Optional[float] = None) -> RunState:
        """Return the run's state once it has ended, or ``unknown``, reading it every ``poll`` s."""
        return wait_for_end(self, ref, poll=poll, timeout=timeout)

    def cancel(self, ref: RunRef) -> None:
        """Ask the run's watcher to end it, and return once it has ended.

        The command gets Ctrl+Break, then ``cancel_grace`` seconds to save its results. A watcher
        that doesn't answer is killed: what the command would have saved is then lost. It raises
        as ``PlainProvider.cancel`` does.
        """
        folder = _path(ref.folder)
        if not folder.is_dir():
            return
        self._check_holder(ref, no_holder=True)
        started = (folder / PID).exists()
        if (folder / "exit_code").exists() or (started and not goes_on(self._system, folder)):
            return
        try:
            put(folder / "cancel_requested", f"{self.cancel_grace:g}\n")
        except FileNotFoundError:  # removed meanwhile
            return
        except OSError as error:
            msg = f"The run in {ref.folder} couldn't be asked to stop: {error}"
            raise ProviderError(msg) from error
        # read again: the watcher writes it, then looks for the cancel
        if not (folder / PID).exists():
            return
        # steps, not a time: this computer can sleep meanwhile, and the watcher with it
        patience = max(self.cancel_grace, KILL_AFTER_S) + HUNG_AFTER_S
        for _ in range(round(patience / _STEP_S)):
            if (folder / "exit_code").exists() or not goes_on(self._system, folder):
                break
            time.sleep(_STEP_S)
        if not (folder / "exit_code").exists():
            self._end_instead(ref)

    def _end_instead(self, ref: RunRef) -> None:
        """End a run whose watcher hangs or was killed, and write its end in its place."""
        folder = _path(ref.folder)
        watcher = ProcessId.read(read(folder / PID))
        if watcher is not None:
            self._system.kill(watcher)
        for _ in range(round(_AFTER_KILL_S / _STEP_S)):
            if not goes_on(self._system, folder):
                break
            time.sleep(_STEP_S)
        else:
            msg = f"The run in {ref.folder} couldn't be canceled: Windows didn't end it."
            raise ProviderError(msg)
        if (folder / "exit_code").exists() or not folder.is_dir():
            return
        code = _code(folder / "command_ended")
        try:
            if code is None:
                put(folder / "canceled", "1\n")
                code = EXIT_KILLED
            put(folder / "exit_code", f"{code}\n")
            put(folder / "state", f"{FolderState.ended.value}\n")
        except OSError as error:
            msg = f"The run in {ref.folder} was canceled, and its end couldn't be written: {error}"
            raise ProviderError(msg) from error

    def follow_log(self, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        """Return the argv that streams the run's log from byte ``offset`` until the run ends."""
        if offset < 0:
            msg = f"A log offset counts bytes from 0, not {offset}"
            raise ValueError(msg)
        packaged = executable()
        program = (sys.executable, str(MAIN)) if packaged is None else (packaged, ROLE)
        return (*program, FOLLOW, str(_path(ref.folder)), str(offset))

    def read_log(self, ref: RunRef, offset: int, receive: Callable[[bytes], object]) -> bool:
        """Give ``receive`` what the command of ``follow_log`` prints, without another process.

        ``receive`` also gets ``b""`` several times per second: an error that it raises stops the
        read. Return whether the run folder is still there.
        """
        return follow_log(self._system, _path(ref.folder), offset, receive)

    @contextlib.contextmanager
    def _locked(self, ref: RunRef) -> Iterator[Path]:
        """Hold the lock of the run folder, which is there; raise the errors of a lock."""
        folder = _path(ref.folder)
        if not folder.is_dir():
            raise RemoteCopyGoneError(ref)
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(claimed(lock_of(folder), self.timeout))
            except TimeoutError as error:
                raise RunBusyError(ref) from error
            if not folder.is_dir():
                raise RemoteCopyGoneError(ref)
            yield folder

    def _check_holder(self, ref: RunRef, *, no_holder: bool = False) -> None:
        """Raise ``RunTakenOverError`` unless this computer, and this app, hold the run.

        ``no_holder`` accepts a run that no computer holds.
        """
        holder, other_app = self._holder(_path(ref.folder))
        if holder is None and no_holder:
            return
        if holder != self.computer:
            raise RunTakenOverError(ref, holder or "")
        if other_app:
            raise RunTakenOverError(ref, self.computer, other_app=True)

    def take_over(self, ref: RunRef) -> Attempt:
        """Make this app hold the run, and return its attempt, read from ``request.json``."""
        with self._locked(ref) as folder:
            request_file = _request_of(folder)
            if isinstance(request_file, UnreadableError):
                raise request_file
            taker = "" if self.app is None else f"{self.computer}/{self.app}"
            try:
                # before the holder: a send that fails later leaves the folder to its new holder
                put(folder / "taken_over", taker)
                put(folder / "holder", f"{self.computer}\n")
            except OSError as error:
                msg = f"The run in {ref.folder} couldn't be taken over: {error}"
                raise ProviderError(msg) from error
            return request_file.attempt

    def retrieve(
        self,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        """Copy ``files`` of the run into ``destination``, and record them as retrieved.

        It raises as ``PlainProvider.retrieve`` does.
        """
        with self._locked(ref) as folder:
            self._check_holder(ref)
            try:
                _receive(folder, files, destination, progress)
            except PartlyRetrievedError as partly:
                try:
                    self._record(folder, partly.retrieved, destination)
                except OSError as error:  # not recorded: they come again
                    _LOGGER.warning("The retrieval from %s wasn't recorded: %s", ref.folder, error)
                raise
            self._record(folder, [file.name for file in files], destination)

    def copy(
        self,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        """Copy ``files`` of a run that goes on into ``destination``, as they are now."""
        with self._locked(ref) as folder:
            self._check_holder(ref)
            _receive(folder, files, destination, progress)

    def _record(self, folder: Path, names: Sequence[PurePosixPath], destination: Path) -> None:
        """Add a retrieval of ``names`` to ``retrieved``, once they are on the disk.

        Raise ``OSError`` when the disk refuses the files. A ``retrieved`` that can't be read or
        written doesn't fail the retrieval.
        """
        retrieval = Retrieval(
            computer=self.computer, retrieved_at=self._clock(), files=tuple(names)
        )
        sync_files((destination.joinpath(*name.parts), destination) for name in names)
        retrievals, problem = read_retrievals(_field(folder / "retrieved"))
        try:
            if problem is not None:
                raise problem
            data = to_versioned_json(RetrievedFile((*retrievals, retrieval)))
            put(folder / "retrieved", f"{data}\n")
        except (UnreadableError, OSError) as error:
            _LOGGER.warning("The retrieval from %s wasn't recorded: %s", folder, error)

    def results(self, ref: RunRef) -> RunResults:
        """Return the files that the run wrote in its working folder, without the links."""
        folder = _path(ref.folder)
        if not folder.is_dir():
            raise RemoteCopyGoneError(ref)
        work = folder / RESULTS
        try:
            files = tuple(
                RemoteFile(PurePosixPath(file.relative_to(work).as_posix()), file.stat().st_size)
                for file in files_of(work)
            )
        except OSError as error:
            msg = f"The results in {ref.folder} couldn't be listed: {error}"
            raise ProviderError(msg) from error
        holder, other_app = self._holder(folder)
        retrievals, problem = read_retrievals(_field(folder / "retrieved"))
        return RunResults(
            files=tuple(sorted(files, key=lambda file: file.name)),
            holder=holder,
            retrieved=retrievals,
            problem=problem,
            other_app=other_app,
        )

    def remove(self, ref: RunRef) -> None:
        """Remove the run folder, if this computer holds the run and the run doesn't go on.

        It raises as ``PlainProvider.remove`` does, and ``ProviderError`` with the file's name when
        another program holds a file of the folder open: the folder is then kept whole.
        """
        self._remove(ref)

    def remove_failed_send(self, ref: RunRef) -> None:
        """Remove the folder that a send that didn't end well left, if its run is still its own."""
        self._remove(ref, launched=False)

    def _remove(self, ref: RunRef, *, launched: bool = True) -> None:
        """Remove the run folder; that of a run launched or taken over too, if ``launched``."""
        try:
            with self._locked(ref) as folder:
                self._check_removable(ref, folder, launched=launched)
                never = (launched or (folder / "cancel_requested").exists()) and (
                    not (folder / PID).exists() or (folder / "taken_over").exists()
                )
                moved = folder.with_name(f".removing-{folder.name}")
                if never:  # first: nothing sends the attempt again once its folder is gone
                    _leave_never_sent(folder)
                try:
                    _remove_tree(moved)  # what a removal that failed left
                    patiently(lambda: folder.rename(moved), _REMOVE_S)
                except OSError as error:
                    msg = f"The run in {folder} couldn't be removed: {_open_file(folder) or error}"
                    raise ProviderError(msg) from error
                try:
                    _remove_tree(moved)
                except OSError as error:
                    msg = f"The run in {folder} couldn't be removed whole: {error}"
                    raise ProviderError(msg) from error
        except RemoteCopyGoneError:
            self._remove_rest(ref)

    def _remove_rest(self, ref: RunRef) -> None:
        """Remove what a removal cut short left, unless another one removes it now."""
        folder = _path(ref.folder)
        rest = folder.with_name(f".removing-{folder.name}")
        if not rest.exists():
            return
        try:
            with claimed(lock_of(folder), self.timeout):
                _remove_tree(rest)
        except TimeoutError as error:
            raise RunBusyError(ref) from error
        except OSError as error:
            msg = f"The run in {folder} couldn't be removed whole: {error}"
            raise ProviderError(msg) from error

    def _check_removable(self, ref: RunRef, folder: Path, *, launched: bool) -> None:
        if isinstance(_request_of(folder), UnreadableError):
            msg = (
                f"The folder {folder} is left as it is: its request.json is missing, or not in "
                f"format {FORMATS}, so nothing proves that ComposeUI HPC made it."
            )
            raise UnreadableError(msg)
        self._check_holder(ref)
        if not launched and ((folder / PID).exists() or (folder / "taken_over").exists()):
            msg = f"The run in {folder} was launched or taken over: take it over to follow it here."
            raise KeptRunError(msg)
        if not (folder / "exit_code").exists() and goes_on(self._system, folder):
            msg = f"The run in {folder} goes on: cancel it first, then remove it."
            raise ProviderError(msg)

    def stored_runs(self) -> StoredRuns:
        """Return the run folders of the workspace, with their states."""
        runs: list[StoredRun] = []
        unreadable: list[UnreadableFolder] = []
        for folder in self._folders():
            ref = RunRef(machine=self.machine.name, folder=self.machine.workspace / folder.name)
            holder, other_app = self._holder(folder)
            retrievals, problem = read_retrievals(_field(folder / "retrieved"))
            request_file = _request_of(folder)
            if isinstance(request_file, UnreadableError):
                unreadable.append(UnreadableFolder(ref, request_file, holder, retrievals))
                continue
            runs.append(
                StoredRun(
                    ref=ref,
                    attempt=request_file.attempt,
                    computer=request_file.computer,
                    holder=holder,
                    retrieved=retrievals,
                    problem=problem,
                    other_app=other_app,
                )
            )
        states = self.states([run.ref for run in runs])
        return StoredRuns(
            runs=tuple(attrs.evolve(run, state=states.get(run.ref)) for run in runs),
            unreadable=tuple(unreadable),
        )

    def _folders(self) -> list[Path]:
        """Return the run folders of the workspace, by name; none before the first run."""
        if not self._workspace.is_dir():
            return []
        try:
            return sorted(
                entry
                for entry in self._workspace.iterdir()
                if not entry.name.startswith(".") and entry.is_dir() and not is_link(entry)
            )
        except OSError as error:
            msg = f"The runs in {self._workspace} couldn't be listed: {error}"
            raise ProviderError(msg) from error

    def stored_sizes(self, *, timeout: float = SIZES_TIMEOUT_S) -> StoredSizes:
        """Return the size of the workspace's files, and that of each folder.

        Past ``timeout``, the rest isn't counted: ``complete`` is then false.
        """
        until = time.monotonic() + timeout
        total, complete, folders = 0, True, list[FolderSize]()
        runs = {folder.name for folder in self._folders()}
        entries = sorted(self._workspace.iterdir()) if self._workspace.is_dir() else []
        for entry in entries:
            size, whole = _size(entry, until)
            total += size
            complete = complete and whole
            if whole and entry.name in runs:
                ref = RunRef(machine=self.machine.name, folder=self.machine.workspace / entry.name)
                folders.append(FolderSize(ref, size))
        return StoredSizes(total=total, folders=tuple(folders), complete=complete)

    def kept_inputs(self) -> tuple[KeptStudy, ...]:
        """Return none: this computer keeps no inputs, as a send to it is a copy already."""
        return ()

    def remove_kept_inputs(self, studies: Optional[Iterable[KeptStudy]] = None) -> None:
        """Do nothing: this computer keeps no inputs."""


def _path(path: PurePosixPath) -> Path:
    """Return a path of the machine as this computer writes it: it is this computer."""
    return Path(path.as_posix())


def _code(path: Path) -> Optional[int]:
    """Return the exit code that a file holds, or ``None`` when it is missing."""
    text = read(path)
    if text is None:
        return None
    if not text.strip().isdecimal():
        msg = f"{path.name} holds no exit code: {' '.join(text.split())}"
        raise ValueError(msg)
    return int(text)


def _field(path: Path) -> bytes:
    """Return a file as the listings of the other providers give it: ``-``, or ``+`` and it."""
    text = read(path)
    return b"-" if text is None else b"+" + text.encode()


def _request_of(folder: Path) -> Union[RequestFile, UnreadableError]:
    return read_request(_field(folder / "request.json"))


def _size(entry: Path, until: float) -> tuple[int, bool]:
    """Return the size of the files of ``entry``, and whether all of them were read in time."""
    size = 0
    try:
        for file in files_of(entry) if entry.is_dir() and not is_link(entry) else (entry,):
            if time.monotonic() >= until:
                return size, False
            size += file.stat().st_size
    except FileNotFoundError:  # it goes meanwhile
        return size, not entry.exists()
    except OSError:
        return size, False
    return size, True


def _copy_inputs(
    files: Sequence[ListedFile], folder: Path, progress: Optional[Callable[[int], None]]
) -> None:
    """Copy the inputs into the run folder, unless one changed since it was listed."""
    sent = 0

    def moved(size: int) -> None:
        nonlocal sent
        sent += size
        if progress is not None:
            progress(sent)

    for file in files:
        target = folder.joinpath(*file.name.parts)
        kept = file.kept
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(kept, HeldContent):
                target.write_bytes(kept.content)
                os.utime(target, ns=(kept.modified_ns, kept.modified_ns))
                moved(len(kept.content))
                continue
            _check_date(file.path, kept)
            copy_file(file.path, target, moved)
            _check_date(file.path, kept)  # written to while it was read
        except FileNotFoundError as error:
            # it is the copy that Windows refuses, such as a path too long
            if isinstance(kept, HeldContent) or file.path.exists():
                msg = f"The input {file.path} couldn't be copied to {target}: {error}"
                raise ProviderError(msg) from error
            raise InputChangedError(file.path) from error


def _check_date(path: Path, kept: Optional[FileDate]) -> None:
    status = path.stat()
    if kept is not None and kept != FileDate(status.st_size, status.st_mtime_ns):
        raise InputChangedError(path)


def _receive(
    folder: Path,
    files: Sequence[RemoteFile],
    destination: Path,
    progress: Optional[Callable[[int], None]],
) -> None:
    """Copy results into ``destination``: beside first, then each in its place."""
    work = folder / RESULTS
    received = 0

    def moved(size: int) -> None:
        nonlocal received
        received += size
        if progress is not None:
            progress(received)

    def fill(partial: Path) -> None:
        inside = Path(os.path.realpath(work))
        for file in files:
            source, target = work.joinpath(*file.name.parts), partial.joinpath(*file.name.parts)
            try:
                if inside not in Path(os.path.realpath(source)).parents:
                    msg = f"The result {file.name} is a link that leads out of the run's folder."
                    raise RetrievalError(msg)
                target.parent.mkdir(parents=True, exist_ok=True)
                copy_file(source, target, moved)
            except OSError as error:
                msg = f"The result {file.name} couldn't be copied: {error}"
                raise RetrievalError(msg) from error

    place_results(files, destination, folder.name, fill)


def _never_sent(folder: Path) -> Path:
    return folder.with_name(f"{NEVER_SENT}{folder.name}")


def _check_never_sent(folder: Path) -> None:
    if _never_sent(folder).exists():
        msg = "The run was canceled or removed: it isn't sent again."
        raise RunFolderError(msg)


def _leave_never_sent(folder: Path) -> None:
    """Leave the mark of an attempt never to send again, and remove those too old to matter.

    On a disk too full for a new file, a file of the folder takes its name too.
    """
    oldest = time.time() - NEVER_SENT_DAYS * 86400
    for mark in folder.parent.glob(f"{NEVER_SENT}*"):
        with contextlib.suppress(OSError):
            if mark.stat().st_mtime < oldest:
                mark.unlink()
    mark = _never_sent(folder)
    try:
        mark.touch()
    except OSError:
        with contextlib.suppress(OSError):
            os.link(folder / START, mark)
            mark.touch()


def _remove_tree(folder: Path) -> None:
    """Remove a folder and all it holds, a file that its solver made read-only too."""
    if not folder.exists():
        return
    _make_writable(folder)

    def remove() -> None:
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(folder)

    patiently(remove, _REMOVE_S)


def _make_writable(folder: Path) -> None:
    """Let the files and the folders under ``folder`` be removed, not what a link leads to."""
    for entry in folder.iterdir():
        if is_link(entry):
            continue
        mode = entry.stat().st_mode
        if not mode & stat.S_IWRITE:
            entry.chmod(mode | stat.S_IWRITE)
        if entry.is_dir():
            _make_writable(entry)


def _open_file(folder: Path) -> Optional[str]:
    """Return which file of ``folder`` another program holds open, for the user to close it."""
    held = next((file for file in files_of(folder) if _is_open(file)), None)
    return None if held is None else f"another program holds {held} open. Close it, then try again."


def _is_open(file: Path) -> bool:
    try:
        file.rename(file)
    except OSError:
        return True
    return False


__all__ = ["HUNG_AFTER_S", "WindowsProvider"]

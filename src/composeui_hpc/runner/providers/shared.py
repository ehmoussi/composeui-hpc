"""What the providers share: the rules of a request, and of the state that a run folder says.

A run has the same states whatever its machine runs on: ``PlainProvider`` and the provider of
this computer on Windows read the run folder in their own way, then decide here.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Optional, Union

import attrs

from composeui_hpc.runner.bookings import cores_wanted
from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
from composeui_hpc.runner.model import (
    ALL_CORES,
    AllCores,
    Attempt,
    ExecutionState,
    MemoryCap,
    Resources,
    RunState,
    Slurm,
    attempt_name,
    new_run_id,
)
from composeui_hpc.runner.providers.base import ProviderError, RequestRefusedError
from composeui_hpc.runner.runfolder import (
    EXIT_EARLIER_INPUT,
    EXIT_NO_RUN_FOLDER,
    EXIT_SETUP,
    EXIT_TIME_LIMIT,
    REQUEST_FORMAT,
    FolderState,
    RequestFile,
    Retrieval,
    RetrievedFile,
)
from composeui_hpc.runner.serialization import (
    FORMAT_VERSION,
    NewerFormatError,
    UnreadableError,
    from_versioned_json,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from composeui_hpc.runner.model import Environment, Machine, RunRef, RunRequest
    from composeui_hpc.runner.providers.base import Provider

EXIT_KILLED = 137
"""The exit code of a run whose command was killed: 128 + KILL."""

FORMATS = ", ".join(map(str, range(FORMAT_VERSION, REQUEST_FORMAT))) + f" or {REQUEST_FORMAT}"
"""The formats of request.json that this version reads, as a message names them."""

GONE_REASON = "The remote copy no longer exists (perhaps retrieved from another computer)."
"""The reason of the state ``unknown`` of a run whose folder is gone."""

_SUPPORTED = frozenset(field.name for field in attrs.fields(Resources))


def check_request(machine: Machine, request: RunRequest) -> None:
    """Raise ``RequestRefusedError`` for a request that ``machine``'s settings refuse.

    It may be for another machine, need an environment the machine lacks, take more cores than
    the machine's list holds, or allow cores that aren't in it.
    """
    if request.machine != machine.name:
        msg = f"The request is for the machine {request.machine}, not for {machine.name}."
        raise RequestRefusedError(msg)
    environment_of(machine, request.environment)
    if isinstance(machine.kind, Slurm):
        # SLURM chooses the cores, and only the nodes know which there are
        request.resources.check(_SUPPORTED - {"allowed_cores"})
        return
    request.resources.check(_SUPPORTED)
    cores = machine_cores(machine)
    if cores is not ALL_CORES:
        check_cores(machine, request, cores)


def machine_cores(machine: Machine) -> Union[tuple[int, ...], AllCores]:
    """Return the cores that ``machine``'s runs may use, booked between the user's apps.

    A SLURM cluster has none to book: raise ``ProviderError``. ``provider_for`` makes the provider
    of its runs.
    """
    kind = machine.kind
    if isinstance(kind, Slurm):
        msg = (
            f"{machine.name} is a SLURM cluster, which books the cores itself. Make its provider "
            "with provider_for."
        )
        raise ProviderError(msg)
    return kind.cores


def check_cores(machine: Machine, request: RunRequest, cores: Sequence[int]) -> None:
    """Refuse a request that takes more than the machine's ``cores``, or allows others."""
    wanted = cores_wanted(request.resources)
    if wanted > len(cores):
        msg = (
            f"The run takes {wanted} cores, and the machine {machine.name} has "
            f"{len(cores)}. Ask for fewer threads or ranks."
        )
        raise RequestRefusedError(msg)
    allowed = request.resources.allowed_cores
    others = () if allowed is None else sorted(set(allowed).difference(cores))
    if others:
        msg = (
            f"The allowed cores {format_cores(others)} aren't cores of the machine "
            f"{machine.name}, which runs on {format_cores(cores)}. Allow only cores of "
            "the machine."
        )
        raise RequestRefusedError(msg)


def environment_of(machine: Machine, name: str) -> Environment:
    """Return the environment ``name`` of ``machine``, or raise ``RequestRefusedError``."""
    for environment in machine.environments:
        if environment.name == name:
            return environment
    msg = (
        f"The environment {name} isn't defined on the machine {machine.name}. "
        "Add it to the machine, or choose another environment."
    )
    raise RequestRefusedError(msg)


def first_attempt(machine: Machine, request: RunRequest, now: datetime) -> Attempt:
    """Return the first attempt of a new run of ``request``, with its folder in the workspace."""
    run_id = new_run_id(now, request.label)
    return Attempt(
        run_id=run_id,
        number=1,
        request=request,
        folder=machine.workspace / attempt_name(run_id, 1),
    )


def following_attempt(machine: Machine, previous: Attempt, resources: Resources) -> Attempt:
    """Return the attempt after ``previous``, with ``resources``, in a folder of its own."""
    number = previous.number + 1
    return Attempt(
        run_id=previous.run_id,
        number=number,
        request=attrs.evolve(previous.request, resources=resources),
        folder=machine.workspace / attempt_name(previous.run_id, number),
    )


def wait_for_end(
    provider: Provider, ref: RunRef, *, poll: float, timeout: Optional[float]
) -> RunState:
    """Read the run's state every ``poll`` seconds until its end, as ``Provider.wait`` says."""
    deadline = None if timeout is None else time.monotonic() + timeout
    last: Optional[RunState] = None
    while True:
        state = provider.states([ref]).get(ref)
        if state is not None:
            last = state
            if state.execution.ended or state.execution is ExecutionState.unknown:
                return state
        if deadline is not None and time.monotonic() >= deadline:
            seen = last.execution.value if last is not None else "nothing"
            msg = (
                f"The run in {ref.folder} hasn't ended after {timeout} s, and goes on. "
                f"Last state seen: {seen}."
            )
            raise TimeoutError(msg)
        time.sleep(poll)


def held_by_other_app(
    computer: str, app: Optional[str], holder: Optional[str], taken_over: str
) -> bool:
    """Return whether another app of ``computer`` than ``app`` took over the run that it holds.

    ``taken_over`` holds ``<computer>/<app>``, or nothing: a run that no app took over is every
    app's. Without ``app``, the provider acts for the whole computer.
    """
    return (
        app is not None
        and holder == computer
        and taken_over.startswith(f"{computer}/")
        and taken_over != f"{computer}/{app}"
    )


def read_holder(field: bytes) -> Optional[str]:
    """Read a ``holder`` field of a listing, ``-`` or ``+text``: ``None`` without a holder."""
    name = field[1:].decode(errors="replace").strip() if field.startswith(b"+") else ""
    return name or None


def read_retrievals(
    field: bytes,
) -> tuple[tuple[Retrieval, ...], Optional[UnreadableError]]:
    """Read a ``retrieved`` field of a listing, ``-`` or ``+text``, or say why it can't be."""
    if not field.startswith(b"+"):
        return (), None
    try:
        text = field[1:].decode(errors="replace")
        return from_versioned_json(text, RetrievedFile).retrievals, None
    except NewerFormatError as error:
        return (), error
    except UnreadableError as error:
        return (), UnreadableError(f"retrieved: {error}")


def read_request(request: bytes) -> Union[RequestFile, UnreadableError]:
    """Read a folder's ``request.json`` from the listing, or say why it can't be read."""
    if not request.startswith(b"+"):
        return UnreadableError(
            "The folder has no request.json: ComposeUI HPC didn't make it, or its creation was cut."
        )
    try:
        return from_versioned_json(
            request[1:].decode(errors="replace"), RequestFile, REQUEST_FORMAT
        )
    except NewerFormatError as error:
        return error
    except UnreadableError as error:
        return UnreadableError(f"request.json: {error}")


@attrs.frozen
class FolderFiles:
    """What a provider read in one run folder, before it decides the run's state."""

    state: Optional[FolderState]
    exit_code: Optional[int]
    cancel_requested: bool
    canceled: bool
    out_of_memory: bool
    time_limit_reached: bool
    started: bool
    alive: bool
    launched: bool

    @property
    def native(self) -> Optional[str]:
        """The ``state`` file as it is stored, the provider's native state."""
        return None if self.state is None else self.state.value


def read_memory_cap(text: str) -> Optional[MemoryCap]:
    """Return how ``run.sh`` capped the run's memory, or ``None`` when its file says nothing known.

    A value of a newer version, as an unreadable one, doesn't hide the run's state.
    """
    try:
        return MemoryCap(text.strip())
    except ValueError:
        return None


def read_cores(text: str) -> Optional[str]:
    """Return the cores that a ``cores`` file holds, or ``None`` when they can't be read."""
    try:
        return format_cores(parse_cores(text))
    except CoreListError:
        return None


def folder_state(folder: FolderFiles, observed_at: datetime) -> RunState:
    """Return the execution state that a run folder's files say."""
    if folder.exit_code is not None:
        execution, reason = _ended(folder, folder.exit_code)
        return RunState(execution, observed_at, folder.native, reason, folder.exit_code)
    if folder.alive:
        return RunState(ExecutionState.running, observed_at, folder.native)
    if not folder.started:
        return RunState(_before_start(folder), observed_at, folder.native)
    if folder.cancel_requested:
        # killed by the cancel, before the cancel wrote exit_code
        return RunState(ExecutionState.canceled, observed_at, folder.native)
    return RunState(
        ExecutionState.machine_stopped,
        observed_at,
        folder.native,
        "The machine stopped during the run: its process is gone, with no exit code.",
    )


def _before_start(folder: FolderFiles) -> ExecutionState:
    """Return the state of a run that has no ``pid`` yet.

    A run that is sent and not launched waits for its cores. It may hold a ``cores`` file: its
    launch booked them, then was stopped on the machine before it started ``run.sh``. ``launch``
    books them again. A run whose start died, such as with the machine, isn't launched either.
    """
    if folder.cancel_requested:
        # run.sh, if it ever starts, reads the mark and never starts the command
        return ExecutionState.canceled
    if folder.state is FolderState.sent and not folder.launched:
        return ExecutionState.waiting_for_cores
    # sending, run.sh is starting, or was never started
    return ExecutionState.submitting


# the reasons of the exit codes that run.sh, or a KILL, gives a failed run
_FAILURES = {
    EXIT_NO_RUN_FOLDER: "The run's working folder run/ was missing at the start.",
    EXIT_EARLIER_INPUT: "An input from an earlier run couldn't be copied: see the log.",
    EXIT_SETUP: "The environment's setup lines ended the run: see the log.",
    # under systemd-run, the memory cap, among others: the code alone doesn't tell
    EXIT_KILLED: "The command was killed (signal KILL).",
}


def _ended(folder: FolderFiles, code: int) -> tuple[ExecutionState, Optional[str]]:
    """Return the state of a run that ended with ``code``.

    ``canceled`` says that the cancel reached the run before its command ended, and before its
    time limit. Even then, the exit code 0 wins: the command ended on its own. The time limit's
    code ``124`` doesn't: version 0.1.0 could write it for a cancel too. Without
    ``time_limit_reached``, it is the command's own. ``out_of_memory`` says
    that the kernel killed a process of the run's cgroup for its memory limit: the whole run
    then ends, and this wins over a cancel or a time limit that crossed it.
    """
    if code == 0:
        return ExecutionState.completed, None
    if folder.out_of_memory:
        return ExecutionState.out_of_memory, "The run went past its memory limit."
    if folder.canceled:
        return ExecutionState.canceled, None
    if code == EXIT_TIME_LIMIT and folder.time_limit_reached:
        return ExecutionState.timeout, "The run reached its time limit."
    return ExecutionState.failed, failure_reason(code)


def failure_reason(code: int) -> str:
    """Return why a run that ended with ``code`` failed, for a code that nothing else explains."""
    return _FAILURES.get(code, f"The command ended with exit code {code}.")

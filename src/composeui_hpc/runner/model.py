"""The domain model: machines, environments, runs and their states, as ``attrs`` classes."""

from __future__ import annotations

import enum
import re
import secrets
from datetime import datetime, timezone
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, NewType, Optional, Union

import attrs
from typing_extensions import assert_never

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet


class MachineKind(enum.Enum):
    """The kinds of machines, as ``machines.json`` stores them in a machine's ``kind``."""

    local = "local"
    ssh = "ssh"
    wsl = "wsl"
    slurm = "slurm"


class AllCores(enum.Enum):
    """All the cores of a machine, read on the machine at each booking: ``ALL_CORES``."""

    all = "all"


ALL_CORES = AllCores.all
"""All the cores that a machine's runs may use there, in place of a core list."""


def _check_cores(
    _: object,
    __: attrs.Attribute[Union[tuple[int, ...], AllCores]],
    cores: Union[tuple[int, ...], AllCores],
) -> None:
    """Refuse cores that are neither a core list nor ``ALL_CORES``, such as ``AllCores`` itself.

    A script that mypy doesn't check would otherwise fail only at the booking, once its inputs
    are sent.
    """
    value: object = cores  # what a script gives, whatever its type says
    if value is ALL_CORES:
        return
    if isinstance(value, tuple) and all(
        isinstance(core, int) and not isinstance(core, bool) for core in value
    ):
        return
    msg = f"The cores must be a tuple of core numbers, or ALL_CORES, not {value!r}."
    raise TypeError(msg)


# typed as the field, so that attrs.field takes the field's type, not the default's alone
_ALL_CORES_DEFAULT: Union[tuple[int, ...], AllCores] = ALL_CORES


@attrs.frozen
class Local:
    """The computer the app runs on: every app has it, and it is never saved.

    ``cores`` are the cores that runs may use, booked between the user's apps.
    """

    cores: Union[tuple[int, ...], AllCores] = attrs.field(
        default=_ALL_CORES_DEFAULT, validator=_check_cores
    )


@attrs.frozen
class SSH:
    """A machine reached with the system's ``ssh``.

    ``address`` is anything ``ssh`` accepts, such as ``user@host`` or a ``Host`` alias of
    ``~/.ssh/config``. ``cores`` are the cores that runs may use, booked between the user's apps:
    a core list, or ``ALL_CORES``.
    """

    address: str
    cores: Union[tuple[int, ...], AllCores] = attrs.field(validator=_check_cores)


@attrs.frozen
class WSL:
    """A WSL distribution of this computer, reached with ``wsl.exe``."""

    address: str
    cores: Union[tuple[int, ...], AllCores] = attrs.field(validator=_check_cores)


# what a SLURM option can hold: sbatch cuts a line of the script at a space or a #, and reads quotes
# and backslashes
_SLURM_VALUE = re.compile(r"[^\s\"'\\#\x00-\x1f]+")
_SLURM_OPTION = re.compile(r"--([a-z][a-z-]*)(=[^\s\"'\\#\x00-\x1f]+)?")
# what ComposeUI HPC sets itself, what would make several jobs of a run or another command than the
# run's, and what would keep the job from being found
_SLURM_KEPT = (
    "array",
    "chdir",
    "clusters",
    "error",
    "help",
    "input",
    "job-name",
    "no-requeue",
    "open-mode",
    "output",
    "parsable",
    "quiet",
    "requeue",
    "signal",
    "test-only",
    "usage",
    "version",
    "wait",
    "wrap",
)


def _check_slurm_value(
    _instance: object, attribute: attrs.Attribute[Optional[str]], value: Optional[str]
) -> None:
    """Refuse a value that would cut or change the ``#SBATCH`` line that holds it."""
    if value is not None and _SLURM_VALUE.fullmatch(value) is None:
        msg = (
            f"The {attribute.name} of a SLURM machine holds no space, quote, backslash or #, and "
            f"isn't empty: {value!r}"
        )
        raise ValueError(msg)


def _check_slurm_options(_instance: object, _attribute: object, options: tuple[str, ...]) -> None:
    for option in options:
        match = _SLURM_OPTION.fullmatch(option)
        if match is None:
            msg = (
                "An option of a SLURM machine is one long option of sbatch, with its value after "
                f"=, such as --gres=gpu:1, without a space or a quote: {option!r}"
            )
            raise ValueError(msg)
        # sbatch takes the start of a name for the whole name
        if any(kept.startswith(match[1]) for kept in _SLURM_KEPT):
            msg = f"ComposeUI HPC sets this option of sbatch itself, or needs it unset: {option}"
            raise ValueError(msg)


@attrs.frozen
class Slurm:
    """A SLURM cluster, reached with the system's ``ssh`` on its login node.

    ``address`` is the login node's, as for an ``SSH`` machine. SLURM chooses when and where each
    run goes, in the ``partition`` and with the ``account``, ``qos`` and ``constraint`` given:
    ``None`` leaves the cluster's default. ``options`` are other long options of ``sbatch``, such
    as ``--gres=gpu:1`` or ``--nodes=2``, for each run of the machine: a resource that the run
    asks for wins over them.
    """

    address: str
    partition: Optional[str] = attrs.field(default=None, validator=_check_slurm_value)
    account: Optional[str] = attrs.field(default=None, validator=_check_slurm_value)
    qos: Optional[str] = attrs.field(default=None, validator=_check_slurm_value)
    constraint: Optional[str] = attrs.field(default=None, validator=_check_slurm_value)
    options: tuple[str, ...] = attrs.field(default=(), validator=_check_slurm_options)


@attrs.frozen
class Environment:
    """A solver installation on a machine: its folder and the setup lines run before it."""

    name: str
    path: PurePosixPath
    setup: tuple[str, ...] = ()
    version: Optional[str] = None


KEEP_INPUTS_GB = 10
"""The limit of the inputs that a machine keeps, unless the user sets another one."""


@attrs.frozen
class Machine:
    """A machine that runs computations: how to reach it, where its runs go, its limits.

    ``kind`` holds what only its kind of machine has, such as the address of an ``SSH`` one.
    ``memory_cgroup`` is a cgroup v2 folder that the machine's administrator gave the account,
    such as ``/sys/fs/cgroup/runs``: each run with a memory limit is capped in a cgroup of its
    own there. Without it, ``systemd-run --user`` caps the memory, where it works: it
    needs cgroup v2. ``keep_inputs_gb`` limits the copies of big inputs that an SSH machine or a
    SLURM cluster keeps in the workspace, so that the next runs don't send them again. With 0, it
    keeps none.
    """

    name: str
    kind: Union[Local, SSH, WSL, Slurm]
    workspace: PurePosixPath
    tmpdir: PurePosixPath
    compress: bool = True
    send_confirm_mb: int = 2048
    retrieve_choose_mb: int = 2048
    remove_after_retrieval: bool = True
    workspace_warn_gb: int = 100
    environments: tuple[Environment, ...] = ()
    memory_cgroup: Optional[PurePosixPath] = None
    keep_inputs_gb: int = KEEP_INPUTS_GB


class UnsupportedResourcesError(ValueError):
    """A request sets resources that the machine's provider can't apply."""

    def __init__(self, fields: tuple[str, ...]) -> None:
        """Keep the names of the fields that can't be applied."""
        super().__init__(
            f"This machine can't apply these resources: {', '.join(fields)}. "
            "Remove them from the request, or run on another machine.",
        )
        self.fields = fields


_optional_positive = attrs.validators.optional(attrs.validators.gt(0))

# Far above any machine's core count (Linux allows 8192), low enough that a typo such as
# 0-150000000 is refused instead of building a list of millions of cores.
MAX_CORE = 65535


def _check_allowed_cores(
    resources: Resources,
    _: attrs.Attribute[Optional[tuple[int, ...]]],
    cores: Optional[tuple[int, ...]],
) -> None:
    """Refuse allowed cores out of order, out of 0 to ``MAX_CORE``, or fewer than the run takes.

    The booking chooses among them, and the run would otherwise wait forever, fail only once its
    inputs are sent, or not be read back from its ``request.json``.
    """
    if cores is None:
        return
    value: object = cores  # what a script gives, whatever its type says
    if not isinstance(value, tuple) or not all(
        isinstance(core, int) and not isinstance(core, bool) for core in value
    ):
        msg = f"The allowed cores must be a tuple of core numbers, or None, not {value!r}."
        raise TypeError(msg)
    if cores and cores[0] < 0:
        msg = f"Core {cores[0]} of the allowed cores is negative."
        raise ValueError(msg)
    if cores and cores[-1] > MAX_CORE:
        msg = f"Core {cores[-1]} of the allowed cores is above {MAX_CORE}."
        raise ValueError(msg)
    if any(later <= earlier for earlier, later in zip(cores, cores[1:])):
        msg = f"The allowed cores must be in increasing order, each once, not {cores!r}."
        raise ValueError(msg)
    wanted = resources.threads * max(resources.ranks, 1)
    if len(cores) < wanted:
        msg = (
            f"The run takes {wanted} cores, and only {len(cores)} are allowed. Allow more "
            "cores, or ask for fewer threads or ranks."
        )
        raise ValueError(msg)


@attrs.frozen
class Resources:
    """What a run may use: its threads and MPI ranks, its memory, its time, its cores.

    ``ranks`` is 0 for a program without MPI. ``None`` sets no limit. ``allowed_cores`` are the
    machine's cores among which the run's cores are booked, in increasing order: at least the
    cores that the run takes. ``None`` allows all the machine's cores.
    """

    threads: int = attrs.field(default=1, validator=attrs.validators.ge(1))
    ranks: int = attrs.field(default=0, validator=attrs.validators.ge(0))
    memory_mb: Optional[int] = attrs.field(default=None, validator=_optional_positive)
    time_limit_s: Optional[int] = attrs.field(default=None, validator=_optional_positive)
    allowed_cores: Optional[tuple[int, ...]] = attrs.field(
        default=None, validator=_check_allowed_cores
    )

    def check(self, supported: AbstractSet[str]) -> None:
        """Raise ``UnsupportedResourcesError`` for each field set but not in ``supported``.

        A field left at its default is never refused. A field set but not supported is refused,
        not dropped: the run would otherwise run without the limit that was asked for.
        """
        refused = tuple(
            field.name
            for field in attrs.fields(Resources)
            if field.name not in supported and getattr(self, field.name) != field.default
        )
        if refused:
            raise UnsupportedResourcesError(refused)


LocalPath = NewType("LocalPath", str)
"""A path on the computer that started a run, kept as the text it was written with.

A ``Path`` read on another system changes: Windows writes ``/home/user/case`` back as
``\\home\\user\\case``. Make it a ``Path`` only where the files are opened.
"""


@attrs.frozen
class Command:
    """A program and its arguments, kept as a list and never joined into one shell string."""

    program: str = attrs.field(validator=attrs.validators.min_len(1))
    arguments: tuple[str, ...] = ()


WINDOWS_DEVICES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"{name}{digit}" for name in ("COM", "LPT") for digit in "123456789"]
)
"""The names that Windows keeps for devices: no file or folder can have them, with any suffix."""

_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")


def _check_label(_instance: object, _attribute: object, label: Optional[str]) -> None:
    """Refuse a label that can't start a run's ID: the ID names a folder and a systemd unit."""
    if label is None:
        return
    if _LABEL.fullmatch(label) is None:
        msg = (
            "A run's label holds letters, digits, _, . and -, from a letter or a digit, at "
            f"most 32 of them: {label!r}"
        )
        raise ValueError(msg)
    device = label.split(".")[0]
    if device.upper() in WINDOWS_DEVICES:
        msg = f"Windows keeps the name {device} for a device: a run's label can't be {label!r}"
        raise ValueError(msg)


def _input_path_problem(path: PurePosixPath) -> Optional[str]:
    r"""Return why ``path`` can't name a file or a folder in the input folder, or ``None``.

    A path given on Windows as ``D:/x``, ``..\x`` or ``\\server\x`` reads as one part on
    Linux, but leaves the folder once Windows joins it: ``\`` and ``:`` are refused too.
    """
    if path.is_absolute() or not path.parts or ".." in path.parts:
        return (
            "A path of the inputs is relative to the input folder, inside it, such as "
            f"meshes/plate.med: {str(path)!r}"
        )
    if any("\\" in part or ":" in part for part in path.parts):
        return f"A path of the inputs uses / between its parts, without \\ or ':': {str(path)!r}"
    return None


def _check_input_paths(
    _instance: object, _attribute: object, paths: tuple[PurePosixPath, ...]
) -> None:
    for path in paths:
        problem = _input_path_problem(path)
        if problem is not None:
            raise ValueError(problem)


@attrs.frozen
class InputPaths:
    """The files and folders of the input folder to send, by their paths relative to it.

    Each is sent to the same place under the run folder's ``inputs/``: ``meshes/plate.med`` to
    ``inputs/meshes/plate.med``. Nothing else of the input folder is sent, nor read. No path
    sends nothing of it: only the external inputs.
    """

    paths: tuple[PurePosixPath, ...] = attrs.field(validator=_check_input_paths)


_FOLDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _check_earlier_folder(_instance: object, _attribute: object, folder: PurePosixPath) -> None:
    """Refuse a folder that can't be an attempt's run folder: absolute, named as a run's ID."""
    # this computer's own runs on Windows: C:/Users/me/...
    absolute = folder.is_absolute() or PureWindowsPath(str(folder)).is_absolute()
    if not absolute or ".." in folder.parts or not _FOLDER_NAME.fullmatch(folder.name):
        msg = (
            "An earlier run is named by its run folder on the machine, an absolute path whose "
            f"last part is the run's ID, as its RunRef gives it: {str(folder)!r}"
        )
        raise ValueError(msg)


def _check_earlier_path(_instance: object, _attribute: object, path: PurePosixPath) -> None:
    if path.is_absolute() or not path.parts or ".." in path.parts:
        msg = (
            "A path of an earlier run is relative to its working folder, inside it, such as "
            f"results/base: {str(path)!r}"
        )
        raise ValueError(msg)
    if any("\\" in part or ":" in part for part in path.parts):
        msg = f"A path of an earlier run uses / between its parts, without \\ or ':': {str(path)!r}"
        raise ValueError(msg)


@attrs.frozen
class EarlierInput:
    """A file or a folder that an earlier run wrote, copied on the machine into a new run.

    ``folder`` is the earlier attempt's run folder, as its ``RunRef`` gives it: the earlier run
    is on the new run's machine. ``path`` is relative to its working folder, ``run/``, such as
    ``results/base``. The new run finds it at ``earlier_path``.
    """

    folder: PurePosixPath = attrs.field(validator=_check_earlier_folder)
    path: PurePosixPath = attrs.field(validator=_check_earlier_path)


def _check_earlier_inputs(
    _instance: object, _attribute: object, inputs: tuple[EarlierInput, ...]
) -> None:
    """Refuse a path of an earlier run inside another of the same run: it would be copied twice.

    Refuse two earlier run folders of one name too: their copies would share one place.
    """
    for one in inputs:
        for other in inputs:
            if one.folder != other.folder and one.folder.name == other.folder.name:
                msg = (
                    f"Two earlier runs have the name {one.folder.name}: {one.folder} and "
                    f"{other.folder}. Their copies would go to one place."
                )
                raise ValueError(msg)
            if one.folder == other.folder and one.path in other.path.parents:
                msg = (
                    f"The path {other.path} of the earlier run {one.folder.name} is inside "
                    f"{one.path}, which is copied already: name one of them."
                )
                raise ValueError(msg)


@attrs.frozen
class RunRequest:
    """What to run, where and with what: frozen when the user clicks Run.

    ``machine`` and ``environment`` are names. ``input_folder`` and ``external_inputs`` are
    paths on the computer that started the run. ``exclusions`` are patterns of files in the
    input folder that are not sent. ``input_paths`` names the files and folders of the input
    folder to send: without it, the whole folder is sent. ``label``, such as the study's
    name, starts the run's ID,
    so that a person finds the study's runs in a workspace: letters, digits, ``_``, ``.`` and
    ``-``, from a letter or a digit, at most 32 of them. ``earlier_inputs`` are files and
    folders of earlier runs on the same machine, copied there at the start of the run.
    ``keep_on_machine`` keeps the run folder on the machine once everything is retrieved, such
    as for a later run that continues it.
    """

    machine: str
    environment: str
    command: Command
    input_folder: LocalPath
    resources: Resources = Resources()
    external_inputs: tuple[LocalPath, ...] = ()
    exclusions: tuple[str, ...] = ()
    label: Optional[str] = attrs.field(default=None, validator=_check_label)
    input_paths: Optional[InputPaths] = None
    earlier_inputs: tuple[EarlierInput, ...] = attrs.field(
        default=(), validator=_check_earlier_inputs
    )
    keep_on_machine: bool = False


@attrs.frozen
class Run:
    """A run: its stable ID, its request, and the computer that started it."""

    id: str
    request: RunRequest
    computer: str


@attrs.frozen
class Attempt:
    """One start of a run: its number from 1, its effective request, its folder on the machine.

    A retry, such as with more memory, adds an attempt and leaves the earlier ones unchanged.
    """

    run_id: str
    number: int = attrs.field(validator=attrs.validators.ge(1))
    request: RunRequest
    folder: PurePosixPath

    @property
    def name(self) -> str:
        """Return the name of the attempt's folders: the run's ID, then ``.2`` from the second."""
        return attempt_name(self.run_id, self.number)

    @property
    def working_folder(self) -> PurePosixPath:
        """Return where the command starts on the machine, and writes its log and its outputs."""
        return self.folder / WORKING_FOLDER


WORKING_FOLDER = PurePosixPath("run")
"""The run folder's working folder: where the command starts, and what it writes."""


def attempt_name(run_id: str, number: int) -> str:
    """Return the name of the folders of a run's attempt ``number``: ``<run ID>``, ``<run ID>.2``.

    The first attempt's name is the run's ID. The others follow it in a listing of the folders.
    """
    return run_id if number == 1 else f"{run_id}.{number}"


@attrs.frozen
class RunRef:
    """Where to find a started run: its machine and its folder there.

    On a SLURM cluster too: the run's SLURM job is found by its name, which holds the folder's.
    """

    machine: str
    folder: PurePosixPath


class ExecutionState(enum.Enum):
    """Where a run's computation is, normalized across providers."""

    waiting_for_cores = "waiting_for_cores"
    submitting = "submitting"
    unknown = "unknown"
    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"
    canceled = "canceled"
    timeout = "timeout"
    out_of_memory = "out_of_memory"
    machine_stopped = "machine_stopped"

    @property
    def ended(self) -> bool:
        """Whether the run has ended for good: its execution state no longer changes.

        ``unknown`` is not ended: a source may still answer for the run.
        """
        # each state is named, so that mypy refuses a new state left out of both lists
        state: ExecutionState = self
        if (
            state is ExecutionState.completed
            or state is ExecutionState.failed
            or state is ExecutionState.canceled
            or state is ExecutionState.timeout
            or state is ExecutionState.out_of_memory
            or state is ExecutionState.machine_stopped
        ):
            return True
        if (
            state is ExecutionState.waiting_for_cores
            or state is ExecutionState.submitting
            or state is ExecutionState.unknown
            or state is ExecutionState.pending
            or state is ExecutionState.running
        ):
            return False
        assert_never(state)


class MemoryCap(enum.Enum):
    """How ``run.sh`` capped the memory of a run that asked for a cap, as its folder records it.

    ``cgroup``: in a cgroup of its own, under the machine's ``memory_cgroup``. ``systemd``: under
    ``systemd-run --user``. ``uncapped``: neither limits the memory on the machine, and the run
    went on without a cap.
    """

    cgroup = "cgroup"
    systemd = "systemd"
    uncapped = "uncapped"


class TransferState(enum.Enum):
    """Where the sending of a run's inputs or the retrieval of its results is.

    ``waiting_for_choice``: the results are bigger than the machine's ``retrieve_choose_mb``,
    and wait for the user to choose the files to retrieve. ``removed``: the user removed the
    run folder from the machine, so nothing more is sent or retrieved. ``send_canceled``: the
    user canceled the run before it was launched: its folder is removed. ``abandoned``: the
    user abandoned the run, such as one whose machine no longer answers: this computer no
    longer follows it, sends or retrieves anything, and its folder stays on the machine.
    """

    waiting_to_send = "waiting_to_send"
    sending = "sending"
    sent = "sent"
    send_canceled = "send_canceled"
    waiting_for_choice = "waiting_for_choice"
    waiting_to_retrieve = "waiting_to_retrieve"
    retrieving = "retrieving"
    retrieved = "retrieved"
    partly_retrieved = "partly_retrieved"
    failed = "failed"
    destination_missing = "destination_missing"
    taken_over = "taken_over"
    removed = "removed"
    abandoned = "abandoned"


class ConnectionState(enum.Enum):
    """Whether the app reaches a run's machine. A lost connection never fails a run."""

    connected = "connected"
    reconnecting = "reconnecting"
    lost = "lost"


@attrs.frozen
class RunState:
    """One observation of a run's execution: the normalized state and what the provider read.

    ``reason`` says more of the state, such as why a run failed. For a run that waits for its
    cores, it says why its last launch failed, and is ``None`` when only its cores are missing. For
    a ``pending`` one, it says why SLURM keeps it in its queue.
    ``cores`` are those that the run got, in ``taskset`` syntax, such as ``8-15``: ``None`` until
    its launch, or when the provider couldn't read them. ``memory_cap`` says how the run's memory
    was capped: ``None`` for a run that asked for no cap, before its start, or when the provider
    couldn't read it.
    """

    execution: ExecutionState
    observed_at: datetime
    native: Optional[str] = None
    reason: Optional[str] = None
    exit_code: Optional[int] = None
    cores: Optional[str] = None
    memory_cap: Optional[MemoryCap] = None


def new_run_id(now: datetime, label: Optional[str] = None) -> str:
    """Return a new run ID, such as ``beam-20261128-142501-3f9a2c7e``: label, UTC time, random hex.

    Without ``label``, the ID starts with the time: ``20261128-142501-3f9a2c7e``. The IDs of
    one label sort in the order of their times, and read well in a listing of the workspace.
    The random part keeps two runs started in the same second apart.
    """
    if now.tzinfo is None:
        msg = f"A run ID needs a time with a timezone: {now.isoformat()}"
        raise ValueError(msg)
    stamp = f"{now.astimezone(timezone.utc):%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"
    return stamp if label is None else f"{label}-{stamp}"

"""The machines of ``machines.json``: loaded, saved, shared, and found again from a study."""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Literal, Optional, Union

import attrs
from cattrs.gen import make_dict_unstructure_fn, override
from typing_extensions import assert_never

from composeui_hpc.runner import serialization
from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
from composeui_hpc.runner.locks import lock, unlock
from composeui_hpc.runner.model import (
    ALL_CORES,
    KEEP_INPUTS_GB,
    SSH,
    WSL,
    AllCores,
    Environment,
    Local,
    Machine,
    MachineKind,
    Slurm,
)
from composeui_hpc.runner.transport import LocalTransport, SSHTransport

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
    from pathlib import Path

    from composeui_hpc.runner.transport import Transport


class MachinesError(ValueError):
    """Machines that break a rule of ``machines.json``, such as two with the same name.

    Also a machine that this version can't reach, such as a WSL machine.
    """


@attrs.frozen
class _ReadVersion:
    """The version that Test connection read of an app's environment that has none.

    It holds while the app gives the environment with the same ``path`` and ``setup``.
    """

    name: str
    path: PurePosixPath
    setup: tuple[str, ...]
    version: str


@attrs.frozen
class _LocalSettings:
    """What the user changed of the local machine that the app gives: ``None`` keeps the app's.

    ``environments`` are the user's own, and those of the app that the user edited.
    ``versions`` are those read of the app's environments that have none.
    """

    workspace: Optional[PurePosixPath] = None
    cores: Optional[Union[tuple[int, ...], AllCores]] = None
    environments: tuple[Environment, ...] = ()
    versions: tuple[_ReadVersion, ...] = ()


@attrs.frozen
class _MachinesFile:
    machines: tuple[Machine, ...] = ()
    local: _LocalSettings = attrs.Factory(_LocalSettings)


#: the format of machines.json with the local machine's settings: an older version leaves such
#: a file alone, as a newer version's. A file without them keeps the format of the others.
_LOCAL_FORMAT = serialization.FORMAT_VERSION + 1
#: the format with the versions read of the app's local environments, for the same reason
_VERSIONS_FORMAT = serialization.FORMAT_VERSION + 2
#: the format with a machine's memory cgroup, for the same reason
_CGROUP_FORMAT = serialization.FORMAT_VERSION + 3
#: the format with a SLURM cluster, for the same reason
_SLURM_FORMAT = serialization.FORMAT_VERSION + 4
#: the format with a limit of the inputs kept that isn't the default, for the same reason
_KEPT_FORMAT = serialization.FORMAT_VERSION + 5
#: the format of an export with a memory cgroup: an older version refuses it as a newer one's
_SHARED_CGROUP_FORMAT = serialization.FORMAT_VERSION + 1
#: the format of an export of a SLURM cluster, for the same reason
_SHARED_SLURM_FORMAT = serialization.FORMAT_VERSION + 2
#: the format of an export with a limit of the inputs kept that isn't the default, too
_SHARED_KEPT_FORMAT = serialization.FORMAT_VERSION + 3


# A setting left to the app isn't written, and a file without them has no "local" key.
serialization.CONVERTER.register_unstructure_hook(
    _LocalSettings,
    make_dict_unstructure_fn(_LocalSettings, serialization.CONVERTER, _cattrs_omit_if_default=True),
)
serialization.CONVERTER.register_unstructure_hook(
    _MachinesFile,
    make_dict_unstructure_fn(_MachinesFile, serialization.CONVERTER, _cattrs_omit_if_default=True),
)


def check_machines(machines: Iterable[Machine]) -> None:
    """Raise ``MachinesError`` if two machines, or two environments of one machine, share a name.

    Also raise it for cores that can't be written as a core list and read back, such as none or
    a core above ``MAX_CORE``, and for a relative workspace, temporary folder or memory cgroup.
    """
    names: set[str] = set()
    for machine in machines:
        if machine.name in names:
            msg = f"Two machines are named {machine.name!r}. Give each machine its own name."
            raise MachinesError(msg)
        names.add(machine.name)
        _check_cores(machine)
        _check_folders(machine)
        environments: set[str] = set()
        for environment in machine.environments:
            if environment.name in environments:
                msg = (
                    f"The machine {machine.name!r} has two environments named "
                    f"{environment.name!r}. Give each environment its own name."
                )
                raise MachinesError(msg)
            environments.add(environment.name)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold the lock of ``path``, a ``.lock`` file beside it that apps share and never delete.

    The system releases the lock when the app ends, even by a crash, so it is never stale.
    """
    fd = os.open(path.with_name(f"{path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        lock(fd)
        try:
            yield
        finally:
            unlock(fd)
    finally:
        os.close(fd)


def transport_for(machine: Machine, *, windows: bool = sys.platform == "win32") -> Transport:
    """Return the transport that reaches ``machine`` from this computer, as its kind says.

    A local machine runs its commands here. An ``ssh`` machine, and the login node of a SLURM
    cluster, get them through the system's ``ssh``, with the machine's ``compress``. Raise
    ``MachinesError`` for a WSL machine: this version can't
    reach it yet. Raise it also for the local machine when ``windows`` says that this computer
    runs Windows: its runs have no transport. ``provider_for`` makes its provider.
    """
    kind = machine.kind
    if isinstance(kind, Local):
        if windows:
            msg = (
                f"No transport reaches {machine.name}: it is this computer, which runs Windows. "
                f"Its runs don't need one."
            )
            raise MachinesError(msg)
        return LocalTransport()
    if isinstance(kind, (SSH, Slurm)):
        return SSHTransport(kind.address, compress=machine.compress)
    if isinstance(kind, WSL):
        msg = f"The machine {machine.name!r} is a WSL machine, which this version can't reach yet."
        raise MachinesError(msg)
    assert_never(kind)


def _built_in(machine: Machine) -> bool:
    """Return whether every app has the machine already: never saved whole, exported or imported.

    The file keeps the user's settings of it apart. A machine of any other kind is reached by
    its address.
    """
    kind = machine.kind
    if isinstance(kind, Local):
        return True
    if isinstance(kind, (SSH, WSL, Slurm)):
        return False
    assert_never(kind)


_SharedKind = Literal[MachineKind.ssh, MachineKind.wsl, MachineKind.slurm]
"""The kinds of the machines that colleagues share: all but the local one."""


def _shared_kind(kind: Union[SSH, WSL, Slurm]) -> _SharedKind:
    """Return the kind that a shared machine stores for ``kind``."""
    if isinstance(kind, SSH):
        return MachineKind.ssh
    if isinstance(kind, WSL):
        return MachineKind.wsl
    if isinstance(kind, Slurm):
        return MachineKind.slurm
    assert_never(kind)


def _cores(machine: Machine) -> Union[tuple[int, ...], AllCores]:
    """Return the machine's core list. A SLURM cluster has none."""
    return ALL_CORES if isinstance(machine.kind, Slurm) else machine.kind.cores


def _check_cores(machine: Machine) -> None:
    cores = _cores(machine)
    if cores is ALL_CORES:
        return
    try:
        parse_cores(format_cores(cores))
    except CoreListError as exc:
        msg = f"The machine {machine.name!r} has cores that can't be saved: {exc}"
        raise MachinesError(msg) from exc


def _check_folders(machine: Machine) -> None:
    """Refuse a relative folder: the machine would read it from a folder that nobody chose.

    The local machine's folders are this computer's: on Windows, they start with a drive. A
    cgroup is always the machine's, a Linux one.
    """
    local = isinstance(machine.kind, Local)
    folders = {"workspace": machine.workspace, "tmpdir": machine.tmpdir}
    for name, folder in folders.items():
        if not _is_absolute(folder, local=local):
            msg = f"The machine {machine.name!r} has a relative {name}, {folder}: {_ABSOLUTE}"
            raise MachinesError(msg)
    cgroup = machine.memory_cgroup
    if cgroup is not None and not _is_absolute(cgroup, local=False):
        msg = f"The machine {machine.name!r} has a relative memory_cgroup, {cgroup}: {_ABSOLUTE}"
        raise MachinesError(msg)


_ABSOLUTE = "a folder on the machine starts with /."


def _is_absolute(folder: PurePosixPath, *, local: bool) -> bool:
    return folder.is_absolute() or (local and PureWindowsPath(str(folder)).is_absolute())


def load_machines(path: Path, local: Machine) -> tuple[Machine, ...]:
    """Read the machines saved in ``path``, after ``local`` with the user's settings of it.

    ``local`` is the local machine as the app gives it, never saved whole. The file keeps only
    what the user changed of it: its workspace, its cores, and environments, which win over the
    app's of the same name. It also keeps the version that Test connection read of an app's
    environment without one, while the app gives it with the same path and setup. A missing
    file gives ``local`` alone. Raise ``UnreadableError`` for
    a file that can't be read, ``NewerFormatError`` for one written by a newer version, and
    ``MachinesError`` for machines that break a rule, such as one named like ``local``.
    """
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_locked(path))
        except FileNotFoundError:
            return (local,)  # no folder, so no file yet
        except OSError:
            # A file the app can't write beside, such as an administrator's for a web app:
            # no app saves it, so it is read without the lock.
            pass
        return _machines(local, _read(path, local))


def save_machines(path: Path, local: Machine, machines: Iterable[Machine]) -> None:
    """Replace the machines of ``path`` with ``machines``.

    The local machine among ``machines`` is saved as what differs from ``local``, the app's:
    see ``update_machines``. Without one, the file keeps its settings of the local machine,
    unless it can't be read: then they are lost with it. To
    change some machines and keep another app's changes to the others, use
    ``update_machines``. Raise ``MachinesError``, before writing, for machines that break a
    rule, also with ``local``, such as a remote machine named like it. Raise
    ``NewerFormatError`` for a file written by a newer version, which is left alone. A file
    that can't be read is replaced: a save is how to repair it.
    """
    machines = tuple(machines)
    _split(local, machines, _LocalSettings())  # the rules, before the file is read
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        current = _MachinesFile()
        try:
            current = _read(path, local)
        except (serialization.UnreadableError, MachinesError) as exc:
            if isinstance(exc, serialization.NewerFormatError):
                raise
        _write(path, _split(local, machines, current.local))


def update_machines(
    path: Path,
    local: Machine,
    change: Callable[[tuple[Machine, ...]], Iterable[Machine]],
) -> tuple[Machine, ...]:
    """Apply ``change`` to the machines of ``path`` as they are now, and save the result.

    ``change`` receives the machines as ``load_machines`` gives them and returns the new list.
    Two apps that change the file at once each apply their change to the other's result, so
    neither erases the other's edit. Return the saved machines, after the local one. Errors
    raised by ``change``, or by the rules of ``check_machines``, leave the file as it was.

    Of the local machine, only what differs from ``local``, the app's, is saved: its workspace,
    its cores, and its environments that the app doesn't give or that the user edited. A
    version alone, such as Test connection reads, isn't an edit: it is kept only for an
    environment that the app gives without a version, and the app's version wins. Raise
    ``MachinesError`` for another change of the local machine, such as of its name, and for an
    environment of the app that is removed: the app would give it again. Removing one that the
    user edited takes the edit away, and the app's comes back.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        current = _read(path, local)
        saved = _split(local, change(_machines(local, current)), current.local)
        _write(path, saved)
    return _machines(local, saved)


def _remote(machines: Iterable[Machine]) -> tuple[Machine, ...]:
    """Return the machines saved whole: all but the local machine, which the app gives."""
    return tuple(machine for machine in machines if not _built_in(machine))


def _machines(local: Machine, file: _MachinesFile) -> tuple[Machine, ...]:
    """Return the machines of ``file``, after ``local`` with the user's settings of it."""
    settings = file.local
    own = {environment.name: environment for environment in settings.environments}
    read = {(v.name, v.path, v.setup): v.version for v in settings.versions}
    environments = tuple(
        own.pop(environment.name)
        if environment.name in own
        else _with_read_version(environment, read)
        for environment in local.environments
    )
    merged = attrs.evolve(
        local,
        kind=local.kind if settings.cores is None else Local(cores=settings.cores),
        workspace=local.workspace if settings.workspace is None else settings.workspace,
        environments=environments + tuple(own.values()),
    )
    return (merged, *file.machines)


def _with_read_version(
    environment: Environment, read: Mapping[tuple[str, PurePosixPath, tuple[str, ...]], str]
) -> Environment:
    """Return the app's ``environment`` with the version read of it, if the app gives none."""
    if environment.version is not None:
        return environment
    version = read.get((environment.name, environment.path, environment.setup))
    return environment if version is None else attrs.evolve(environment, version=version)


def _split(local: Machine, machines: Iterable[Machine], settings: _LocalSettings) -> _MachinesFile:
    """Return the file that saves ``machines``: the remote ones whole, the local one's changes.

    Without a local machine among ``machines``, ``settings`` stay. Raise ``MachinesError`` for
    machines that break a rule.
    """
    machines = tuple(machines)
    edited = [machine for machine in machines if _built_in(machine)]
    if len(edited) > 1:
        msg = "Two local machines are given: there is one, the app's."
        raise MachinesError(msg)
    if edited:
        check_machines(edited)
        settings = _local_settings(local, edited[0], settings)
    file = _MachinesFile(_remote(machines), settings)
    check_machines(_machines(local, file))
    return file


_LOCAL_FIELDS = frozenset(("workspace", "cores", "environments"))


def _local_settings(local: Machine, edited: Machine, saved: _LocalSettings) -> _LocalSettings:
    """Return what ``edited`` changes of ``local``, the local machine that the app gives.

    An environment of the app that the user edited, in ``saved``, may be removed: the app's
    comes back.
    """
    changed = diff_machine(local, edited) - _LOCAL_FIELDS
    if changed:
        msg = (
            f"Only the workspace, the cores and the environments of the local machine "
            f"{local.name!r} can change, not its {', '.join(sorted(changed))}."
        )
        raise MachinesError(msg)
    found = {environment.name: environment for environment in local.environments}
    names = {environment.name for environment in edited.environments}
    edits = {environment.name for environment in saved.environments}
    removed = [name for name in found if name not in names and name not in edits]
    if removed:
        msg = (
            f"The app gives the environments {', '.join(removed)} of the local machine "
            f"{local.name!r}: they come back at its next start. Edit them instead."
        )
        raise MachinesError(msg)
    environments = tuple(
        environment
        for environment in edited.environments
        if environment.name not in found
        or attrs.evolve(environment, version=None)
        != attrs.evolve(found[environment.name], version=None)
    )
    own = {environment.name for environment in environments}
    return _LocalSettings(
        workspace=None if edited.workspace == local.workspace else edited.workspace,
        cores=None if _cores(edited) == _cores(local) else _cores(edited),
        environments=environments,
        # the app's version wins: a version is kept only for an app's environment without one
        versions=tuple(
            _ReadVersion(e.name, e.path, e.setup, e.version)
            for e in edited.environments
            # a name that isn't the app's is the user's own
            if e.version is not None and e.name not in own and found[e.name].version is None
        ),
    )


def _read(path: Path, local: Machine) -> _MachinesFile:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _MachinesFile()
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"{path}: {exc}"
        raise serialization.UnreadableError(msg) from exc
    try:
        file = serialization.from_versioned_json(text, _MachinesFile, _KEPT_FORMAT)
    except serialization.NewerFormatError:
        raise
    except serialization.UnreadableError as exc:
        msg = f"{path}: {exc}"
        raise serialization.UnreadableError(msg) from exc
    if any(_built_in(machine) for machine in file.machines):
        msg = (
            f"{path}: a local machine is saved. Remove it: the local machine is always added, "
            f'and "local" keeps its settings.'
        )
        raise MachinesError(msg)
    try:
        check_machines((attrs.evolve(local, environments=file.local.environments),))
        check_machines(_machines(local, file))
    except MachinesError as exc:
        msg = f"{path}: {exc}"
        raise MachinesError(msg) from exc
    return file


def _write(path: Path, saved: _MachinesFile) -> None:
    # Written beside the file, then moved over it: a reader or a crash never sees half a file.
    if any(machine.keep_inputs_gb != KEEP_INPUTS_GB for machine in saved.machines):
        version = _KEPT_FORMAT
    elif any(isinstance(machine.kind, Slurm) for machine in saved.machines):
        version = _SLURM_FORMAT
    elif any(machine.memory_cgroup is not None for machine in saved.machines):
        version = _CGROUP_FORMAT
    elif saved.local.versions:
        version = _VERSIONS_FORMAT
    elif saved.local != _LocalSettings():
        version = _LOCAL_FORMAT
    else:
        version = serialization.FORMAT_VERSION
    text = serialization.to_versioned_json(saved, version)
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        # Without fsync, a crash after the move can leave an empty file on some file systems.
        os.fsync(file.fileno())
    temporary.replace(path)


_SSH_URI = "ssh://"

#: the texts of a SLURM cluster that colleagues share: its options are a list
_SLURM_TEXTS = ("partition", "qos", "constraint")


def address_without_user(address: str) -> str:
    """Return an ``ssh`` address without its user name: ``user@server`` gives ``server``.

    An ``ssh://user@host:port`` address keeps its form: ``ssh://host:port``.
    """
    prefix = _SSH_URI if address.startswith(_SSH_URI) else ""
    return prefix + address[len(prefix) :].rpartition("@")[2]


@attrs.frozen
class SharedMachine:
    """A machine's settings that colleagues can share: no user name, workspace or cores.

    The export copies these fields only, so a field added to ``Machine`` stays out of exports
    until it is added here. Its kind is never ``local``, and its address is always set. The
    ``partition``, ``qos``, ``constraint`` and ``options`` are those of a SLURM cluster, whose
    ``account`` stays out: it is personal.
    """

    name: str
    kind: _SharedKind
    tmpdir: PurePosixPath
    address: str
    compress: bool = True
    send_confirm_mb: int = 2048
    retrieve_choose_mb: int = 2048
    remove_after_retrieval: bool = True
    workspace_warn_gb: int = 100
    environments: tuple[Environment, ...] = ()
    memory_cgroup: Optional[PurePosixPath] = None
    partition: Optional[str] = None
    qos: Optional[str] = None
    constraint: Optional[str] = None
    options: tuple[str, ...] = ()
    keep_inputs_gb: int = KEEP_INPUTS_GB

    def __attrs_post_init__(self) -> None:
        """Refuse the settings of a cluster that ``Slurm`` refuses, or on another kind."""
        if self.kind is MachineKind.slurm:
            self._slurm()
        elif self.options or any(getattr(self, name) is not None for name in _SLURM_TEXTS):
            msg = f"only a SLURM machine has {', '.join(_SLURM_TEXTS)} and options"
            raise ValueError(msg)

    def _slurm(self, address: Optional[str] = None, account: Optional[str] = None) -> Slurm:
        return Slurm(
            address=self.address if address is None else address,
            partition=self.partition,
            account=account,
            qos=self.qos,
            constraint=self.constraint,
            options=self.options,
        )

    def to_machine(
        self,
        *,
        workspace: PurePosixPath,
        cores: Union[tuple[int, ...], AllCores],
        user: Optional[str] = None,
        account: Optional[str] = None,
    ) -> Machine:
        """Return the machine, with the personal settings the user fills in after an import.

        ``user`` goes into an ``ssh`` address only, in place of any user name already there: a
        SLURM cluster's too. A cluster takes the ``account``, and leaves the ``cores`` out: SLURM
        chooses them. Another machine leaves the ``account`` out.
        """
        shared = attrs.asdict(self, recurse=False)
        for name in ("address", *_SLURM_TEXTS, "options"):
            del shared[name]
        kind = self._kind(cores, user, account)
        return Machine(**{**shared, "kind": kind, "workspace": workspace})

    def _kind(
        self,
        cores: Union[tuple[int, ...], AllCores],
        user: Optional[str],
        account: Optional[str],
    ) -> Union[SSH, WSL, Slurm]:
        address = self.address
        if user and self.kind is not MachineKind.wsl:
            host = address_without_user(address)
            prefix = _SSH_URI if host.startswith(_SSH_URI) else ""
            address = f"{prefix}{user}@{host[len(prefix) :]}"
        if self.kind is MachineKind.ssh:
            return SSH(address=address, cores=cores)
        if self.kind is MachineKind.slurm:
            return self._slurm(address, account)
        if self.kind is MachineKind.wsl:
            return WSL(address=self.address, cores=cores)
        assert_never(self.kind)


# an export without a memory cgroup, a cluster or a limit of the inputs kept is written as before:
# an older version imports it
serialization.CONVERTER.register_unstructure_hook(
    SharedMachine,
    make_dict_unstructure_fn(
        SharedMachine,
        serialization.CONVERTER,
        memory_cgroup=override(omit_if_default=True),
        partition=override(omit_if_default=True),
        qos=override(omit_if_default=True),
        constraint=override(omit_if_default=True),
        options=override(omit_if_default=True),
        keep_inputs_gb=override(omit_if_default=True),
    ),
)


def export_machine(machine: Machine) -> str:
    """Write a machine's shared settings as JSON text, for a colleague to import.

    The user name, the workspace, the cores and a SLURM account are left out: they are personal.
    Raise ``MachinesError`` for the local machine, which every app already has.
    """
    kind = machine.kind
    if isinstance(kind, Local):
        msg = "The local machine can't be exported: every app already has one."
        raise MachinesError(msg)
    of_kind = {"kind", "address", *_SLURM_TEXTS, "options"}
    names = {field.name for field in attrs.fields(SharedMachine)} - of_kind
    shared = {name: getattr(machine, name) for name in names}
    shared.update(kind=_shared_kind(kind), address=address_without_user(kind.address))
    if isinstance(kind, Slurm):
        shared.update({name: getattr(kind, name) for name in (*_SLURM_TEXTS, "options")})
    if machine.keep_inputs_gb != KEEP_INPUTS_GB:
        version = _SHARED_KEPT_FORMAT
    elif isinstance(kind, Slurm):
        version = _SHARED_SLURM_FORMAT
    elif machine.memory_cgroup is not None:
        version = _SHARED_CGROUP_FORMAT
    else:
        version = serialization.FORMAT_VERSION
    return serialization.to_versioned_json(SharedMachine(**shared), version)


def import_machine(text: str) -> SharedMachine:
    """Read a machine exported by ``export_machine``.

    Raise ``UnreadableError`` for text that isn't such a machine, ``NewerFormatError`` for one
    written by a newer version, and ``MachinesError`` for a local machine or one without an
    address.
    """
    try:
        return serialization.from_versioned_json(text, SharedMachine, _SHARED_KEPT_FORMAT)
    except serialization.NewerFormatError:
        raise
    except serialization.UnreadableError as exc:
        refused = _refused_import(text)
        if refused is None:
            raise
        raise MachinesError(refused) from exc


def _refused_import(text: str) -> Optional[str]:
    """Say why a file that ``SharedMachine`` refuses holds a machine that can't be imported.

    ``SharedMachine`` refuses these files by its type; this only words the message, and only
    when the kind or the address is the one fault: the file reads once that field is repaired.
    A local machine has no address, so its repair sets both.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("kind") == MachineKind.local.value:
        repaired = {**data, "kind": MachineKind.ssh.value, "address": "-"}
        message = "This file holds a local machine, which can't be imported: every app has one."
    elif data.get("address") is None:
        repaired = {**data, "address": "-"}
        message = f"The machine {data.get('name')!r} has no address, so it can't be reached."
    else:
        return None
    try:
        serialization.from_versioned_json(json.dumps(repaired), SharedMachine, _SHARED_KEPT_FORMAT)
    except serialization.UnreadableError:
        return None
    return message


@attrs.frozen
class EnvironmentChoice:
    """The environment a study chose: its name, and its version to find it by elsewhere."""

    name: str
    version: Optional[str] = None


@attrs.frozen
class MachineChoice:
    """The machine and environment a study chose, as it saves them to find them elsewhere.

    The host has no user name, so the choice reads the same on a colleague's computer.
    """

    machine: str
    host: Optional[str] = None
    environment: Optional[EnvironmentChoice] = None


def choose_machine(machine: Machine, environment: Optional[Environment] = None) -> MachineChoice:
    """Return what a study saves of its choice of ``machine`` and ``environment``."""
    return MachineChoice(
        machine=machine.name,
        host=_host(machine),
        environment=(
            None
            if environment is None
            else EnvironmentChoice(name=environment.name, version=environment.version)
        ),
    )


def _host(machine: Machine) -> Optional[str]:
    """Return the host of ``machine``'s address, without a user name, or ``None`` if it has none."""
    kind = machine.kind
    if isinstance(kind, Local):
        return None
    return address_without_user(kind.address)


@attrs.frozen
class ChoiceMatch:
    """The machine and environment found for a study's choice.

    ``host_differs`` is true when the machine was found by name only, on another host than the
    study's: the app asks the user before it runs there.
    """

    machine: Machine
    environment: Optional[Environment]
    host_differs: bool = False


def match_choice(choice: MachineChoice, machines: Iterable[Machine]) -> ChoiceMatch | None:
    """Find a study's machine and environment among ``machines``, which may be another user's.

    The machine is found by host, then by name; among machines with the same host, the one
    with the same name is preferred. The environment is found by name, then by version.
    Return ``None`` when no machine matches, and no environment when none matches.
    """
    machines = tuple(machines)
    same_host = [
        machine for machine in machines if choice.host is not None and _host(machine) == choice.host
    ]
    same_name = [machine for machine in machines if machine.name == choice.machine]
    both = [machine for machine in same_host if machine in same_name]
    found = next(iter(both or same_host or same_name), None)
    if found is None:
        return None
    differs = choice.host is not None and found not in same_host
    chosen = choice.environment
    if chosen is None:
        return ChoiceMatch(machine=found, environment=None, host_differs=differs)
    by_name = [env for env in found.environments if env.name == chosen.name]
    by_version = [
        env
        for env in found.environments
        if chosen.version is not None and env.version == chosen.version
    ]
    return ChoiceMatch(
        machine=found,
        environment=next(iter(by_name or by_version), None),
        host_differs=differs,
    )


def diff_machine(old: Machine, new: Machine) -> set[str]:
    """Return the names of the fields that differ between two versions of a machine.

    The fields of the kind, such as ``address`` and ``cores``, are named as fields of the
    machine. ``kind`` itself differs only when the machine changes kind. The app refuses some
    changes, such as of the address, while the machine has runs.
    """
    names = {
        field.name
        for field in attrs.fields(Machine)
        if field.name != "kind" and getattr(old, field.name) != getattr(new, field.name)
    }
    if type(old.kind) is not type(new.kind):
        return {*names, "kind"}
    return names | {
        field.name
        for field in attrs.fields(type(old.kind))
        if getattr(old.kind, field.name) != getattr(new.kind, field.name)
    }


#: the fields that find a machine's runs: a run's request and its ``RunRef`` name the machine,
#: and its run folder is in the workspace, at the address, through the kind's transport
RUN_FIELDS = ("name", "address", "workspace", "kind")


def check_change(old: Machine, new: Optional[Machine], runs: Sequence[str]) -> None:
    """Raise ``MachinesError`` if ``runs`` forbid removing ``old``, or changing it into ``new``.

    ``runs`` are the IDs of the machine's runs that go on, wait, or aren't completely
    retrieved. While there is one, the machine can't be removed (``new`` is ``None``), and its
    ``RUN_FIELDS`` can't change. Everything else may change: it applies to the runs that start
    later.
    """
    if not runs:
        return
    if new is None:
        refused = f"The machine {old.name!r} can't be removed"
    else:
        changed = [name for name in RUN_FIELDS if name in diff_machine(old, new)]
        if not changed:
            return
        refused = f"The {', '.join(changed)} of the machine {old.name!r} can't change"
    msg = (
        f"{refused} while it has runs that go on or aren't retrieved: {', '.join(runs)}. "
        "Wait for them to end and retrieve them, or remove them from the machine."
    )
    raise MachinesError(msg)


def with_versions(machine: Machine, versions: Mapping[str, str]) -> Machine:
    """Return ``machine`` with the version of each environment that ``versions`` names.

    ``versions`` maps an environment's name to the version that Test connection found. An
    environment that it doesn't name keeps its version.
    """
    environments = tuple(
        attrs.evolve(environment, version=versions.get(environment.name, environment.version))
        for environment in machine.environments
    )
    return attrs.evolve(machine, environments=environments)

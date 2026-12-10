"""The machines of ``machines.json``: loaded, saved, shared, and found again from a study."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sys
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal, Optional, Union

import attrs
from typing_extensions import assert_never

from composeui_hpc.runner import serialization
from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    WSL,
    AllCores,
    Environment,
    Local,
    Machine,
    MachineKind,
)
from composeui_hpc.runner.transport import LocalTransport, SSHTransport

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
    from pathlib import Path

    from composeui_hpc.runner.transport import Transport

if sys.platform == "win32":  # pragma: no cover (the Windows run of the tests covers it)
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        except OSError as exc:
            if exc.errno != errno.EDEADLOCK:
                raise
            return False
        return True

    def _lock(fd: int) -> None:
        # LK_LOCK gives up after about 10 s: keep waiting, as flock does.
        while not _try_lock(fd):
            pass

    def _unlock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class MachinesError(ValueError):
    """Machines that break a rule of ``machines.json``, such as two with the same name.

    Also a machine that this version can't reach, such as a WSL machine.
    """


@attrs.frozen
class _MachinesFile:
    machines: tuple[Machine, ...] = ()


def check_machines(machines: Iterable[Machine]) -> None:
    """Raise ``MachinesError`` if two machines, or two environments of one machine, share a name.

    Also raise it for cores that can't be written as a core list and read back, such as none or
    a core above ``MAX_CORE``.
    """
    names: set[str] = set()
    for machine in machines:
        if machine.name in names:
            msg = f"Two machines are named {machine.name!r}. Give each machine its own name."
            raise MachinesError(msg)
        names.add(machine.name)
        _check_cores(machine)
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
        _lock(fd)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def transport_for(machine: Machine) -> Transport:
    """Return the transport that reaches ``machine`` from this computer, as its kind says.

    A local machine runs its commands here, and an ``ssh`` one through the system's ``ssh``, with
    the machine's ``compress``. Raise ``MachinesError`` for a WSL machine: this version can't
    reach it yet.
    """
    kind = machine.kind
    if isinstance(kind, Local):
        return LocalTransport()
    if isinstance(kind, SSH):
        return SSHTransport(kind.address, compress=machine.compress)
    if isinstance(kind, WSL):
        msg = f"The machine {machine.name!r} is a WSL machine, which this version can't reach yet."
        raise MachinesError(msg)
    assert_never(kind)


def _built_in(machine: Machine) -> bool:
    """Return whether every app has the machine already: it is never saved, exported or imported.

    A machine of any other kind is reached by its address.
    """
    kind = machine.kind
    if isinstance(kind, Local):
        return True
    if isinstance(kind, (SSH, WSL)):
        return False
    assert_never(kind)


_SharedKind = Literal[MachineKind.ssh, MachineKind.wsl]
"""The kinds of the machines that colleagues share: all but the local one."""


def _shared_kind(kind: Union[SSH, WSL]) -> _SharedKind:
    """Return the kind that a shared machine stores for ``kind``."""
    if isinstance(kind, SSH):
        return MachineKind.ssh
    if isinstance(kind, WSL):
        return MachineKind.wsl
    assert_never(kind)


def _check_cores(machine: Machine) -> None:
    cores = machine.kind.cores
    if cores is ALL_CORES:
        return
    try:
        parse_cores(format_cores(cores))
    except CoreListError as exc:
        msg = f"The machine {machine.name!r} has cores that can't be saved: {exc}"
        raise MachinesError(msg) from exc


def load_machines(path: Path, local: Machine) -> tuple[Machine, ...]:
    """Read the machines saved in ``path``, after ``local``, which is never saved.

    A missing file gives ``local`` alone. Raise ``UnreadableError`` for a file that can't be
    read, ``NewerFormatError`` for one written by a newer version, and ``MachinesError`` for
    machines that break a rule, such as one named like ``local``.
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
        return _read(path, local)


def save_machines(path: Path, local: Machine, machines: Iterable[Machine]) -> None:
    """Replace the machines of ``path`` with ``machines``, leaving out the local machine.

    To change some machines and keep another app's changes to the others, use
    ``update_machines``. Raise ``MachinesError``, before writing, for machines that break a
    rule, also with ``local``, such as a remote machine named like it. Raise
    ``NewerFormatError`` for a file written by a newer version, which is left alone. A file
    that can't be read is replaced: a save is how to repair it.
    """
    saved = _remote(machines)
    check_machines((local, *saved))
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        try:
            _read(path, local)
        except (serialization.UnreadableError, MachinesError) as exc:
            if isinstance(exc, serialization.NewerFormatError):
                raise
        _write(path, saved)


def update_machines(
    path: Path,
    local: Machine,
    change: Callable[[tuple[Machine, ...]], Iterable[Machine]],
) -> tuple[Machine, ...]:
    """Apply ``change`` to the machines of ``path`` as they are now, and save the result.

    ``change`` receives the machines as ``load_machines`` gives them and returns the new list.
    Two apps that change the file at once each apply their change to the other's result, so
    neither erases the other's edit. Return the saved machines, after ``local``. Errors raised
    by ``change``, or by the rules of ``check_machines``, leave the file as it was.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        saved = _remote(change(_read(path, local)))
        check_machines((local, *saved))
        _write(path, saved)
    return (local, *saved)


def _remote(machines: Iterable[Machine]) -> tuple[Machine, ...]:
    """Return the machines to save: all but the local machine, which the app always adds."""
    return tuple(machine for machine in machines if not _built_in(machine))


def _read(path: Path, local: Machine) -> tuple[Machine, ...]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return (local,)
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"{path}: {exc}"
        raise serialization.UnreadableError(msg) from exc
    try:
        saved = serialization.from_versioned_json(text, _MachinesFile).machines
    except serialization.NewerFormatError:
        raise
    except serialization.UnreadableError as exc:
        msg = f"{path}: {exc}"
        raise serialization.UnreadableError(msg) from exc
    if any(_built_in(machine) for machine in saved):
        msg = f"{path}: a local machine is saved. Remove it: the local machine is always added."
        raise MachinesError(msg)
    machines = (local, *saved)
    try:
        check_machines(machines)
    except MachinesError as exc:
        msg = f"{path}: {exc}"
        raise MachinesError(msg) from exc
    return machines


def _write(path: Path, saved: tuple[Machine, ...]) -> None:
    # Written beside the file, then moved over it: a reader or a crash never sees half a file.
    text = serialization.to_versioned_json(_MachinesFile(saved))
    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        # Without fsync, a crash after the move can leave an empty file on some file systems.
        os.fsync(file.fileno())
    temporary.replace(path)


_SSH_URI = "ssh://"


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
    until it is added here. Its kind is never ``local``, and its address is always set.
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

    def to_machine(
        self,
        *,
        workspace: PurePosixPath,
        cores: Union[tuple[int, ...], AllCores],
        user: Optional[str] = None,
    ) -> Machine:
        """Return the machine, with the personal settings the user fills in after an import.

        ``user`` goes into an ``ssh`` address only, in place of any user name already there.
        """
        shared = attrs.asdict(self, recurse=False)
        del shared["address"]
        return Machine(**{**shared, "kind": self._kind(cores, user), "workspace": workspace})

    def _kind(
        self, cores: Union[tuple[int, ...], AllCores], user: Optional[str]
    ) -> Union[SSH, WSL]:
        if self.kind is MachineKind.ssh:
            address = self.address
            if user:
                host = address_without_user(address)
                prefix = _SSH_URI if host.startswith(_SSH_URI) else ""
                address = f"{prefix}{user}@{host[len(prefix) :]}"
            return SSH(address=address, cores=cores)
        if self.kind is MachineKind.wsl:
            return WSL(address=self.address, cores=cores)
        assert_never(self.kind)


def export_machine(machine: Machine) -> str:
    """Write a machine's shared settings as JSON text, for a colleague to import.

    The user name, the workspace and the cores are left out: they are personal. Raise
    ``MachinesError`` for the local machine, which every app already has.
    """
    kind = machine.kind
    if isinstance(kind, Local):
        msg = "The local machine can't be exported: every app already has one."
        raise MachinesError(msg)
    names = {field.name for field in attrs.fields(SharedMachine)} - {"kind", "address"}
    shared = {name: getattr(machine, name) for name in names}
    shared.update(kind=_shared_kind(kind), address=address_without_user(kind.address))
    return serialization.to_versioned_json(SharedMachine(**shared))


def import_machine(text: str) -> SharedMachine:
    """Read a machine exported by ``export_machine``.

    Raise ``UnreadableError`` for text that isn't such a machine, ``NewerFormatError`` for one
    written by a newer version, and ``MachinesError`` for a local machine or one without an
    address.
    """
    try:
        return serialization.from_versioned_json(text, SharedMachine)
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
        serialization.from_versioned_json(json.dumps(repaired), SharedMachine)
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

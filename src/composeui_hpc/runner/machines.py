"""The machines of ``machines.json``: loaded, saved, shared, and found again from a study."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sys
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal, Optional

import attrs
from typing_extensions import assert_never

from composeui_hpc.runner import serialization
from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
from composeui_hpc.runner.model import Environment, Machine, MachineKind

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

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
    """Machines that break a rule of ``machines.json``, such as two with the same name."""


@attrs.frozen
class _MachinesFile:
    machines: tuple[Machine, ...] = ()


def check_machines(machines: Iterable[Machine]) -> None:
    """Raise ``MachinesError`` if two machines, or two environments of one machine, share a name.

    Also raise it for a remote machine without an address or cores, and for cores that can't
    be written as a core list and read back, such as none or a core above ``MAX_CORE``.
    """
    names: set[str] = set()
    for machine in machines:
        if machine.name in names:
            msg = f"Two machines are named {machine.name!r}. Give each machine its own name."
            raise MachinesError(msg)
        names.add(machine.name)
        if not _built_in(machine.kind) and machine.address is None:
            msg = f"The machine {machine.name!r} has no address. Give it the address to reach it."
            raise MachinesError(msg)
        if _needs_core_list(machine.kind) and machine.cores is None:
            msg = f"The machine {machine.name!r} has no cores. Give it a core list, such as 0-15."
            raise MachinesError(msg)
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


def _built_in(kind: MachineKind) -> bool:
    """Return whether every app has the machine already: it is never saved, exported or imported.

    A machine of any other kind is reached by its address.
    """
    if kind is MachineKind.local:
        return True
    if kind is MachineKind.ssh or kind is MachineKind.wsl:
        return False
    assert_never(kind)


def _needs_core_list(kind: MachineKind) -> bool:
    """Return whether a machine of ``kind`` needs a core list to book its cores."""
    if kind is MachineKind.local:
        return False
    # the WSL stage gives WSL a slot count instead (ROADMAP §19); until then, a core list
    if kind is MachineKind.ssh or kind is MachineKind.wsl:
        return True
    assert_never(kind)


_SharedKind = Literal[MachineKind.ssh, MachineKind.wsl]
"""The kinds of the machines that colleagues share: all but the local one."""


def _shared_kind(kind: MachineKind) -> Optional[_SharedKind]:
    """Return ``kind`` as the kind of a shared machine, or ``None`` for the local one."""
    if kind is MachineKind.local:
        return None
    if kind is MachineKind.ssh or kind is MachineKind.wsl:
        return kind
    assert_never(kind)


def _user_in_address(kind: MachineKind) -> bool:
    """Return whether the address of a machine of ``kind`` may hold a user name, as for ssh."""
    if kind is MachineKind.ssh:
        return True
    # a WSL address is a distribution's name
    if kind is MachineKind.local or kind is MachineKind.wsl:
        return False
    assert_never(kind)


def _check_cores(machine: Machine) -> None:
    if machine.cores is None:
        return
    try:
        parse_cores(format_cores(machine.cores))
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
    return tuple(machine for machine in machines if not _built_in(machine.kind))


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
    if any(_built_in(machine.kind) for machine in saved):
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
        cores: tuple[int, ...],
        user: Optional[str] = None,
    ) -> Machine:
        """Return the machine, with the personal settings the user fills in after an import.

        ``user`` goes into an ``ssh`` address only, in place of any user name already there.
        """
        address = self.address
        if user and _user_in_address(self.kind):
            host = address_without_user(address)
            prefix = _SSH_URI if host.startswith(_SSH_URI) else ""
            address = f"{prefix}{user}@{host[len(prefix) :]}"
        shared = attrs.asdict(self, recurse=False)
        return Machine(**{**shared, "address": address, "workspace": workspace, "cores": cores})


def export_machine(machine: Machine) -> str:
    """Write a machine's shared settings as JSON text, for a colleague to import.

    The user name, the workspace and the cores are left out: they are personal. Raise
    ``MachinesError`` for the local machine, which every app already has.
    """
    kind = _shared_kind(machine.kind)
    if kind is None:
        msg = "The local machine can't be exported: every app already has one."
        raise MachinesError(msg)
    if machine.address is None:
        msg = f"The machine {machine.name!r} has no address, so it can't be exported."
        raise MachinesError(msg)
    shared = {field.name: getattr(machine, field.name) for field in attrs.fields(SharedMachine)}
    shared.update(kind=kind, address=address_without_user(machine.address))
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
class MachineChoice:
    """The machine and environment a study chose, as it saves them to find them elsewhere.

    The host has no user name, so the choice reads the same on a colleague's computer.
    """

    machine: str
    host: Optional[str] = None
    environment: Optional[str] = None
    version: Optional[str] = None


def choose_machine(machine: Machine, environment: Optional[Environment] = None) -> MachineChoice:
    """Return what a study saves of its choice of ``machine`` and ``environment``."""
    return MachineChoice(
        machine=machine.name,
        host=None if machine.address is None else address_without_user(machine.address),
        environment=None if environment is None else environment.name,
        version=None if environment is None else environment.version,
    )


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
        machine
        for machine in machines
        if choice.host is not None
        and machine.address is not None
        and address_without_user(machine.address) == choice.host
    ]
    same_name = [machine for machine in machines if machine.name == choice.machine]
    both = [machine for machine in same_host if machine in same_name]
    found = next(iter(both or same_host or same_name), None)
    if found is None:
        return None
    by_name = [env for env in found.environments if env.name == choice.environment]
    by_version = [
        env
        for env in found.environments
        if choice.version is not None and env.version == choice.version
    ]
    return ChoiceMatch(
        machine=found,
        environment=next(iter(by_name or by_version), None),
        host_differs=choice.host is not None and found not in same_host,
    )


def diff_machine(old: Machine, new: Machine) -> set[str]:
    """Return the names of the fields that differ between two versions of a machine.

    The app refuses some changes, such as of the address, while the machine has runs.
    """
    return {
        field.name
        for field in attrs.fields(Machine)
        if getattr(old, field.name) != getattr(new, field.name)
    }

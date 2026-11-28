"""The machines of ``machines.json``: loaded, saved, shared, and found again from a study."""

from __future__ import annotations

import os
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs

from composeui_hpc.runner import serialization
from composeui_hpc.runner.model import Environment, Machine, MachineKind

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path


class MachinesError(ValueError):
    """Machines that break a rule of ``machines.json``, such as two with the same name."""


@attrs.frozen
class _MachinesFile:
    machines: tuple[Machine, ...] = ()


def check_machines(machines: Iterable[Machine]) -> None:
    """Raise ``MachinesError`` if two machines, or two environments of one machine, share a name.

    Also raise it for a remote machine without cores: its runs need a core list.
    """
    names: set[str] = set()
    for machine in machines:
        if machine.name in names:
            msg = f"Two machines are named {machine.name!r}. Give each machine its own name."
            raise MachinesError(msg)
        names.add(machine.name)
        if machine.kind is not MachineKind.local and machine.cores is None:
            msg = f"The machine {machine.name!r} has no cores. Give it a core list, such as 0-15."
            raise MachinesError(msg)
        environments: set[str] = set()
        for environment in machine.environments:
            if environment.name in environments:
                msg = (
                    f"The machine {machine.name!r} has two environments named "
                    f"{environment.name!r}. Give each environment its own name."
                )
                raise MachinesError(msg)
            environments.add(environment.name)


def load_machines(path: Path, local: Machine) -> tuple[Machine, ...]:
    """Read the machines saved in ``path``, after ``local``, which is never saved.

    A missing file gives ``local`` alone. Raise ``UnreadableError`` for a file that can't be
    read, ``NewerFormatError`` for one written by a newer version, and ``MachinesError`` for
    machines that break a rule, such as one named like ``local``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return (local,)
    try:
        saved = serialization.from_versioned_json(text, _MachinesFile).machines
    except serialization.NewerFormatError:
        raise
    except serialization.UnreadableError as exc:
        msg = f"{path}: {exc}"
        raise serialization.UnreadableError(msg) from exc
    if any(machine.kind is MachineKind.local for machine in saved):
        msg = f"{path}: a local machine is saved. Remove it: the local machine is always added."
        raise MachinesError(msg)
    machines = (local, *saved)
    try:
        check_machines(machines)
    except MachinesError as exc:
        msg = f"{path}: {exc}"
        raise MachinesError(msg) from exc
    return machines


def save_machines(path: Path, machines: Iterable[Machine]) -> None:
    """Write the machines to ``path``, leaving out the local machine.

    The file is written beside ``path``, then moved over it, so a reader or a crash never sees
    a half-written file. Raise ``MachinesError``, before writing, for machines that break a rule.
    """
    machines = tuple(machines)
    check_machines(machines)
    saved = tuple(machine for machine in machines if machine.kind is not MachineKind.local)
    text = serialization.to_versioned_json(_MachinesFile(saved))
    path.parent.mkdir(parents=True, exist_ok=True)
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
    until it is added here.
    """

    name: str
    kind: MachineKind
    tmpdir: PurePosixPath
    address: Optional[str] = None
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
        """Return the machine, with the personal settings the user fills in after an import."""
        address = self.address
        if address is not None and user:
            prefix = _SSH_URI if address.startswith(_SSH_URI) else ""
            address = f"{prefix}{user}@{address[len(prefix) :]}"
        shared = attrs.asdict(self, recurse=False)
        return Machine(**{**shared, "address": address, "workspace": workspace, "cores": cores})


def export_machine(machine: Machine) -> str:
    """Write a machine's shared settings as JSON text, for a colleague to import.

    The user name, the workspace and the cores are left out: they are personal. Raise
    ``MachinesError`` for the local machine, which every app already has.
    """
    if machine.kind is MachineKind.local:
        msg = "The local machine can't be exported: every app already has one."
        raise MachinesError(msg)
    shared = {field.name: getattr(machine, field.name) for field in attrs.fields(SharedMachine)}
    if machine.address is not None:
        shared["address"] = address_without_user(machine.address)
    return serialization.to_versioned_json(SharedMachine(**shared))


def import_machine(text: str) -> SharedMachine:
    """Read a machine exported by ``export_machine``.

    Raise ``UnreadableError`` for text that isn't such a machine, ``NewerFormatError`` for one
    written by a newer version, and ``MachinesError`` for a local machine.
    """
    shared = serialization.from_versioned_json(text, SharedMachine)
    if shared.kind is MachineKind.local:
        msg = "This file holds a local machine, which can't be imported: every app has one."
        raise MachinesError(msg)
    return shared


@attrs.frozen
class MachineChoice:
    """The machine and environment a study chose, as it saves them to find them elsewhere.

    The host has no user name, so the choice reads the same on a colleague's computer.
    """

    machine: str
    host: Optional[str] = None
    environment: Optional[str] = None
    version: Optional[str] = None


def choose(machine: Machine, environment: Optional[Environment] = None) -> MachineChoice:
    """Return what a study saves of its choice of ``machine`` and ``environment``."""
    return MachineChoice(
        machine=machine.name,
        host=None if machine.address is None else address_without_user(machine.address),
        environment=None if environment is None else environment.name,
        version=None if environment is None else environment.version,
    )


def match_choice(
    choice: MachineChoice,
    machines: Iterable[Machine],
) -> tuple[Machine, Optional[Environment]] | None:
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
    return found, next(iter(by_name or by_version), None)


def diff_machine(old: Machine, new: Machine) -> set[str]:
    """Return the names of the fields that differ between two versions of a machine.

    The app refuses some changes, such as of the address, while the machine has runs.
    """
    return {
        field.name
        for field in attrs.fields(Machine)
        if getattr(old, field.name) != getattr(new, field.name)
    }

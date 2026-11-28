"""The machines of ``machines.json``: loaded, checked and saved."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import attrs

from composeui_hpc.runner import serialization
from composeui_hpc.runner.model import Machine, MachineKind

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

"""The domain model: machines and their environments, as frozen ``attrs`` classes."""

from __future__ import annotations

import enum
from pathlib import PurePosixPath
from typing import Optional

import attrs


class MachineKind(enum.Enum):
    """How the companion reaches a machine. The values are stored in ``machines.json``."""

    local = "local"
    ssh = "ssh"
    wsl = "wsl"


@attrs.frozen
class Environment:
    """A solver installation on a machine: its folder and the setup lines run before it."""

    name: str
    path: PurePosixPath
    setup: tuple[str, ...] = ()
    version: Optional[str] = None


@attrs.frozen
class Machine:
    """A machine that runs computations: how to reach it, where its runs go, its limits."""

    name: str
    kind: MachineKind
    workspace: PurePosixPath
    tmpdir: PurePosixPath
    address: Optional[str] = None
    cores: Optional[tuple[int, ...]] = None
    compress: bool = True
    send_confirm_mb: int = 2048
    retrieve_choose_mb: int = 2048
    remove_after_retrieval: bool = True
    workspace_warn_gb: int = 100
    environments: tuple[Environment, ...] = ()

"""The domain model: machines, environments and run states, as frozen ``attrs`` classes."""

from __future__ import annotations

import enum
import secrets
from datetime import datetime, timezone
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


class TransferState(enum.Enum):
    """Where the sending of a run's inputs or the retrieval of its results is."""

    waiting_to_send = "waiting_to_send"
    sending = "sending"
    sent = "sent"
    waiting_to_retrieve = "waiting_to_retrieve"
    retrieving = "retrieving"
    retrieved = "retrieved"
    partly_retrieved = "partly_retrieved"
    failed = "failed"
    destination_missing = "destination_missing"


class ConnectionState(enum.Enum):
    """Whether the app reaches a run's machine. A lost connection never fails a run."""

    connected = "connected"
    reconnecting = "reconnecting"
    lost = "lost"


@attrs.frozen
class RunState:
    """One observation of a run's execution: the normalized state and what the provider read."""

    execution: ExecutionState
    observed_at: datetime
    native: Optional[str] = None
    reason: Optional[str] = None
    exit_code: Optional[int] = None


def new_run_id(now: datetime) -> str:
    """Return a new run ID, such as ``20261128-142501-3f9a2c7e``: the UTC time, then random hex.

    IDs sort in the order of their times and read well in a listing of the workspace. The
    random part keeps two runs started in the same second apart.
    """
    if now.tzinfo is None:
        msg = f"A run ID needs a time with a timezone: {now.isoformat()}"
        raise ValueError(msg)
    return f"{now.astimezone(timezone.utc):%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"

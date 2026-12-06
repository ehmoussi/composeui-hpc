"""Transports: run commands on a machine and move files to and from it (ROADMAP §8)."""

from __future__ import annotations

from composeui_hpc.runner.transport.base import Completed, LocalFile, Transport
from composeui_hpc.runner.transport.errors import (
    CommandTimeoutError,
    ConnectionFailedError,
    SSHErrorKind,
    TransferError,
    TransportError,
    classify_ssh_error,
)
from composeui_hpc.runner.transport.local import LocalTransport
from composeui_hpc.runner.transport.remotelog import LoggingTransport
from composeui_hpc.runner.transport.ssh import SSHTransport

__all__ = [
    "CommandTimeoutError",
    "Completed",
    "ConnectionFailedError",
    "LocalFile",
    "LocalTransport",
    "LoggingTransport",
    "SSHErrorKind",
    "SSHTransport",
    "TransferError",
    "Transport",
    "TransportError",
    "classify_ssh_error",
]

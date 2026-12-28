"""Providers: start, follow and cancel runs on a machine (ROADMAP §9)."""

from __future__ import annotations

from composeui_hpc.runner.providers.base import (
    LOG_GONE,
    EarlierRunGoneError,
    FolderSize,
    ObservedRun,
    Provider,
    ProviderError,
    RemoteCopyGoneError,
    RequestRefusedError,
    RunBusyError,
    RunResults,
    RunTakenOverError,
    StoredRun,
    StoredRuns,
    StoredSizes,
    UnreadableFolder,
    WaitingForCoresError,
)
from composeui_hpc.runner.providers.choose import provider_for
from composeui_hpc.runner.providers.plain import PlainProvider
from composeui_hpc.runner.providers.slurm import SlurmProvider

__all__ = [
    "LOG_GONE",
    "EarlierRunGoneError",
    "FolderSize",
    "ObservedRun",
    "PlainProvider",
    "Provider",
    "ProviderError",
    "RemoteCopyGoneError",
    "RequestRefusedError",
    "RunBusyError",
    "RunResults",
    "RunTakenOverError",
    "SlurmProvider",
    "StoredRun",
    "StoredRuns",
    "StoredSizes",
    "UnreadableFolder",
    "WaitingForCoresError",
    "provider_for",
]

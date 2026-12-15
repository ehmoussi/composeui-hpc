"""Every error that ComposeUI HPC raises, in one place, as in ``hpc.errors.ProviderError``."""

from __future__ import annotations

from composeui_hpc.runner.bookings import BookingError
from composeui_hpc.runner.cores import CoreListError
from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.model import UnsupportedResourcesError
from composeui_hpc.runner.providers import (
    EarlierRunGoneError,
    ProviderError,
    RemoteCopyGoneError,
    RequestRefusedError,
    RunBusyError,
    RunTakenOverError,
    WaitingForCoresError,
)
from composeui_hpc.runner.runfolder import RunFolderError, RunFolderExistsError
from composeui_hpc.runner.serialization import NewerFormatError, UnreadableError
from composeui_hpc.runner.transfers import (
    DestinationMissingError,
    InputsError,
    NotEnoughSpaceError,
    PartlyRetrievedError,
    RetrievalError,
    UnsafeArchiveError,
)
from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    ConnectionFailedError,
    InputChangedError,
    SSHErrorKind,
    TransferError,
    TransportError,
)

__all__ = [
    "BookingError",
    "CommandTimeoutError",
    "ConnectionFailedError",
    "CoreListError",
    "DestinationMissingError",
    "EarlierRunGoneError",
    "InputChangedError",
    "InputsError",
    "MachinesError",
    "NewerFormatError",
    "NotEnoughSpaceError",
    "PartlyRetrievedError",
    "ProviderError",
    "RemoteCopyGoneError",
    "RequestRefusedError",
    "RetrievalError",
    "RunBusyError",
    "RunFolderError",
    "RunFolderExistsError",
    "RunTakenOverError",
    "SSHErrorKind",
    "TransferError",
    "TransportError",
    "UnreadableError",
    "UnsafeArchiveError",
    "UnsupportedResourcesError",
    "WaitingForCoresError",
]

"""Send long computations to a server, and get the results back later.

Import it as ``hpc``: ``import composeui_hpc as hpc``, then ``hpc.Machine``, ``hpc.PlainProvider``,
``hpc.list_results``. Every error is also in ``hpc.errors``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

# Each name is imported on its first use (PEP 562). So importing a module of the package, such
# as the worker module that runs inside the solver's own Python, never loads attrs or cattrs.
_EXPORTS = {
    "composeui_hpc.runner.bookings": (
        "BookingError",
        "CoreCount",
        "WaitingRun",
        "move_to_front",
        "next_runs",
    ),
    "composeui_hpc.runner.check": ("CheckResult", "CheckStatus", "CheckStep", "check_machine"),
    "composeui_hpc.runner.cores": ("CoreListError", "format_cores", "parse_cores"),
    "composeui_hpc.runner.hooks": ("CheckHooks", "ExtraCheck", "HelpLine"),
    "composeui_hpc.runner.machines": (
        "ChoiceMatch",
        "EnvironmentChoice",
        "MachineChoice",
        "MachinesError",
        "SharedMachine",
        "choose_machine",
        "diff_machine",
        "export_machine",
        "import_machine",
        "load_machines",
        "match_choice",
        "save_machines",
        "transport_for",
        "update_machines",
    ),
    "composeui_hpc.runner.model": (
        "ALL_CORES",
        "Attempt",
        "Command",
        "ConnectionState",
        "Environment",
        "ExecutionState",
        "Local",
        "LocalPath",
        "Machine",
        "MachineKind",
        "Resources",
        "Run",
        "RunRef",
        "RunRequest",
        "RunState",
        "SSH",
        "TransferState",
        "UnsupportedResourcesError",
        "WSL",
        "new_run_id",
    ),
    "composeui_hpc.runner.providers": (
        "PlainProvider",
        "Provider",
        "ProviderError",
        "RemoteCopyGoneError",
        "RequestRefusedError",
        "RunBusyError",
        "RunTakenOverError",
        "StoredRun",
        "StoredRuns",
        "UnreadableFolder",
        "WaitingForCoresError",
    ),
    "composeui_hpc.runner.runfolder": ("Retrieval", "RunFolderError", "RunFolderExistsError"),
    "composeui_hpc.runner.serialization": (
        "NewerFormatError",
        "UnreadableError",
        "from_json",
        "to_json",
    ),
    "composeui_hpc.runner.transfers": (
        "DestinationMissingError",
        "FileList",
        "InputsError",
        "NotEnoughSpaceError",
        "PartlyRetrievedError",
        "QueuedTransfer",
        "RemoteFile",
        "RetrievalError",
        "UnsafeArchiveError",
        "build_file_list",
        "list_results",
        "next_transfers",
    ),
    "composeui_hpc.runner.transport": (
        "CommandTimeoutError",
        "ConnectionFailedError",
        "LocalTransport",
        "LoggingTransport",
        "SSHErrorKind",
        "SSHTransport",
        "TransferError",
        "Transport",
        "TransportError",
    ),
}
_MODULE_OF = {name: module for module, names in _EXPORTS.items() for name in names}

if TYPE_CHECKING:
    from composeui_hpc import errors
    from composeui_hpc.runner.bookings import (
        BookingError,
        CoreCount,
        WaitingRun,
        move_to_front,
        next_runs,
    )
    from composeui_hpc.runner.check import CheckResult, CheckStatus, CheckStep, check_machine
    from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
    from composeui_hpc.runner.hooks import CheckHooks, ExtraCheck, HelpLine
    from composeui_hpc.runner.machines import (
        ChoiceMatch,
        EnvironmentChoice,
        MachineChoice,
        MachinesError,
        SharedMachine,
        choose_machine,
        diff_machine,
        export_machine,
        import_machine,
        load_machines,
        match_choice,
        save_machines,
        transport_for,
        update_machines,
    )
    from composeui_hpc.runner.model import (
        ALL_CORES,
        SSH,
        WSL,
        Attempt,
        Command,
        ConnectionState,
        Environment,
        ExecutionState,
        Local,
        LocalPath,
        Machine,
        MachineKind,
        Resources,
        Run,
        RunRef,
        RunRequest,
        RunState,
        TransferState,
        UnsupportedResourcesError,
        new_run_id,
    )
    from composeui_hpc.runner.providers import (
        PlainProvider,
        Provider,
        ProviderError,
        RemoteCopyGoneError,
        RequestRefusedError,
        RunBusyError,
        RunTakenOverError,
        StoredRun,
        StoredRuns,
        UnreadableFolder,
        WaitingForCoresError,
    )
    from composeui_hpc.runner.runfolder import Retrieval, RunFolderError, RunFolderExistsError
    from composeui_hpc.runner.serialization import (
        NewerFormatError,
        UnreadableError,
        from_json,
        to_json,
    )
    from composeui_hpc.runner.transfers import (
        DestinationMissingError,
        FileList,
        InputsError,
        NotEnoughSpaceError,
        PartlyRetrievedError,
        QueuedTransfer,
        RemoteFile,
        RetrievalError,
        UnsafeArchiveError,
        build_file_list,
        list_results,
        next_transfers,
    )
    from composeui_hpc.runner.transport import (
        CommandTimeoutError,
        ConnectionFailedError,
        LocalTransport,
        LoggingTransport,
        SSHErrorKind,
        SSHTransport,
        TransferError,
        Transport,
        TransportError,
    )

__all__ = [
    "ALL_CORES",
    "SSH",
    "WSL",
    "Attempt",
    "BookingError",
    "CheckHooks",
    "CheckResult",
    "CheckStatus",
    "CheckStep",
    "ChoiceMatch",
    "Command",
    "CommandTimeoutError",
    "ConnectionFailedError",
    "ConnectionState",
    "CoreCount",
    "CoreListError",
    "DestinationMissingError",
    "Environment",
    "EnvironmentChoice",
    "ExecutionState",
    "ExtraCheck",
    "FileList",
    "HelpLine",
    "InputsError",
    "Local",
    "LocalPath",
    "LocalTransport",
    "LoggingTransport",
    "Machine",
    "MachineChoice",
    "MachineKind",
    "MachinesError",
    "NewerFormatError",
    "NotEnoughSpaceError",
    "PartlyRetrievedError",
    "PlainProvider",
    "Provider",
    "ProviderError",
    "QueuedTransfer",
    "RemoteCopyGoneError",
    "RemoteFile",
    "RequestRefusedError",
    "Resources",
    "Retrieval",
    "RetrievalError",
    "Run",
    "RunBusyError",
    "RunFolderError",
    "RunFolderExistsError",
    "RunRef",
    "RunRequest",
    "RunState",
    "RunTakenOverError",
    "SSHErrorKind",
    "SSHTransport",
    "SharedMachine",
    "StoredRun",
    "StoredRuns",
    "TransferError",
    "TransferState",
    "Transport",
    "TransportError",
    "UnreadableError",
    "UnreadableFolder",
    "UnsafeArchiveError",
    "UnsupportedResourcesError",
    "WaitingForCoresError",
    "WaitingRun",
    "build_file_list",
    "check_machine",
    "choose_machine",
    "diff_machine",
    "errors",
    "export_machine",
    "format_cores",
    "from_json",
    "import_machine",
    "list_results",
    "load_machines",
    "match_choice",
    "move_to_front",
    "new_run_id",
    "next_runs",
    "next_transfers",
    "parse_cores",
    "save_machines",
    "to_json",
    "transport_for",
    "update_machines",
]


def __getattr__(name: str) -> Any:  # noqa: ANN401 (any exported object)
    """Import an exported name from its module on its first use, then keep it here."""
    if name == "errors":
        value: Any = importlib.import_module("composeui_hpc.errors")
    elif name in _MODULE_OF:
        value = getattr(importlib.import_module(_MODULE_OF[name]), name)
    else:
        msg = f"module 'composeui_hpc' has no attribute {name!r}"
        raise AttributeError(msg)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """List the exported names, for an editor's or a shell's completion."""
    return sorted({*globals(), *__all__})

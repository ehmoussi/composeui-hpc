"""Send long computations to a server or a SLURM cluster, and get the results back later.

Import it as ``hpc``: ``import composeui_hpc as hpc``, then ``hpc.Machine``, ``hpc.PlainProvider``,
``hpc.list_results``. Every error is also in ``hpc.errors``.
"""

from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING, Any

# Each name is imported on its first use (PEP 562). So importing a module of the package, such
# as the worker module that runs inside the solver's own Python, never loads attrs or cattrs.
_EXPORTS = {
    "composeui_hpc.runner.bookings": (
        "BookingError",
        "CoreCount",
    ),
    "composeui_hpc.runner.check": (
        "CheckFailed",
        "CheckResult",
        "CheckStep",
        "CheckSucceeded",
        "CheckWarning",
        "check_machine",
        "found_versions",
        "run_check_command",
    ),
    "composeui_hpc.runner.cores": ("CoreListError", "format_cores", "parse_cores"),
    "composeui_hpc.runner.hooks": ("CheckHooks", "ExtraCheck", "HelpLine", "Message"),
    "composeui_hpc.runner.inputs": ("KeptStudy",),
    "composeui_hpc.runner.keys": ("install_key",),
    "composeui_hpc.runner.login": ("LoginQuestion", "close_connection", "open_connection"),
    "composeui_hpc.runner.machines": (
        "ChoiceMatch",
        "EnvironmentChoice",
        "MachineChoice",
        "MachinesError",
        "SharedMachine",
        "check_change",
        "choose_machine",
        "diff_machine",
        "export_machine",
        "import_machine",
        "load_machines",
        "match_choice",
        "save_machines",
        "transport_for",
        "update_machines",
        "with_versions",
    ),
    "composeui_hpc.runner.model": (
        "ALL_CORES",
        "Attempt",
        "Command",
        "ConnectionState",
        "EarlierInput",
        "Environment",
        "ExecutionState",
        "InputPaths",
        "Local",
        "LocalPath",
        "Machine",
        "MachineKind",
        "MemoryCap",
        "Resources",
        "Run",
        "RunRef",
        "RunRequest",
        "RunState",
        "SSH",
        "Slurm",
        "TransferState",
        "UnsupportedResourcesError",
        "WSL",
        "new_run_id",
    ),
    "composeui_hpc.runner.providers": (
        "LOG_GONE",
        "ObservedRun",
        "PlainProvider",
        "Provider",
        "ProviderError",
        "EarlierRunGoneError",
        "FolderSize",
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
    ),
    "composeui_hpc.runner.reports": ("Metrics", "Progress", "Report"),
    "composeui_hpc.runner.runfolder": (
        "Retrieval",
        "RunFolderError",
        "RunFolderExistsError",
        "earlier_path",
    ),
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
        "machine_path",
        "next_transfers",
    ),
    "composeui_hpc.runner.transport": (
        "CommandTimeoutError",
        "ConnectionFailedError",
        "InputChangedError",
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
    )
    from composeui_hpc.runner.check import (
        CheckFailed,
        CheckResult,
        CheckStep,
        CheckSucceeded,
        CheckWarning,
        check_machine,
        found_versions,
        run_check_command,
    )
    from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
    from composeui_hpc.runner.hooks import CheckHooks, ExtraCheck, HelpLine, Message
    from composeui_hpc.runner.inputs import KeptStudy
    from composeui_hpc.runner.keys import install_key
    from composeui_hpc.runner.login import LoginQuestion, close_connection, open_connection
    from composeui_hpc.runner.machines import (
        ChoiceMatch,
        EnvironmentChoice,
        MachineChoice,
        MachinesError,
        SharedMachine,
        check_change,
        choose_machine,
        diff_machine,
        export_machine,
        import_machine,
        load_machines,
        match_choice,
        save_machines,
        transport_for,
        update_machines,
        with_versions,
    )
    from composeui_hpc.runner.model import (
        ALL_CORES,
        SSH,
        WSL,
        Attempt,
        Command,
        ConnectionState,
        EarlierInput,
        Environment,
        ExecutionState,
        InputPaths,
        Local,
        LocalPath,
        Machine,
        MachineKind,
        MemoryCap,
        Resources,
        Run,
        RunRef,
        RunRequest,
        RunState,
        Slurm,
        TransferState,
        UnsupportedResourcesError,
        new_run_id,
    )
    from composeui_hpc.runner.providers import (
        LOG_GONE,
        EarlierRunGoneError,
        FolderSize,
        ObservedRun,
        PlainProvider,
        Provider,
        ProviderError,
        RemoteCopyGoneError,
        RequestRefusedError,
        RunBusyError,
        RunResults,
        RunTakenOverError,
        SlurmProvider,
        StoredRun,
        StoredRuns,
        StoredSizes,
        UnreadableFolder,
        WaitingForCoresError,
        provider_for,
    )
    from composeui_hpc.runner.reports import Metrics, Progress, Report
    from composeui_hpc.runner.runfolder import (
        Retrieval,
        RunFolderError,
        RunFolderExistsError,
        earlier_path,
    )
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
        machine_path,
        next_transfers,
    )
    from composeui_hpc.runner.transport import (
        CommandTimeoutError,
        ConnectionFailedError,
        InputChangedError,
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
    "LOG_GONE",
    "SSH",
    "WSL",
    "Attempt",
    "BookingError",
    "CheckFailed",
    "CheckHooks",
    "CheckResult",
    "CheckStep",
    "CheckSucceeded",
    "CheckWarning",
    "ChoiceMatch",
    "Command",
    "CommandTimeoutError",
    "ConnectionFailedError",
    "ConnectionState",
    "CoreCount",
    "CoreListError",
    "DestinationMissingError",
    "EarlierInput",
    "EarlierRunGoneError",
    "Environment",
    "EnvironmentChoice",
    "ExecutionState",
    "ExtraCheck",
    "FileList",
    "FolderSize",
    "HelpLine",
    "InputChangedError",
    "InputPaths",
    "InputsError",
    "KeptStudy",
    "Local",
    "LocalPath",
    "LocalTransport",
    "LoggingTransport",
    "LoginQuestion",
    "Machine",
    "MachineChoice",
    "MachineKind",
    "MachinesError",
    "MemoryCap",
    "Message",
    "Metrics",
    "NewerFormatError",
    "NotEnoughSpaceError",
    "ObservedRun",
    "PartlyRetrievedError",
    "PlainProvider",
    "Progress",
    "Provider",
    "ProviderError",
    "QueuedTransfer",
    "RemoteCopyGoneError",
    "RemoteFile",
    "Report",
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
    "RunResults",
    "RunState",
    "RunTakenOverError",
    "SSHErrorKind",
    "SSHTransport",
    "SharedMachine",
    "Slurm",
    "SlurmProvider",
    "StoredRun",
    "StoredRuns",
    "StoredSizes",
    "TransferError",
    "TransferState",
    "Transport",
    "TransportError",
    "UnreadableError",
    "UnreadableFolder",
    "UnsafeArchiveError",
    "UnsupportedResourcesError",
    "WaitingForCoresError",
    "build_file_list",
    "check_change",
    "check_machine",
    "choose_machine",
    "close_connection",
    "diff_machine",
    "earlier_path",
    "errors",
    "export_machine",
    "format_cores",
    "found_versions",
    "from_json",
    "import_machine",
    "install_key",
    "list_results",
    "load_machines",
    "machine_path",
    "match_choice",
    "new_run_id",
    "next_transfers",
    "open_connection",
    "parse_cores",
    "provider_for",
    "run_check_command",
    "save_machines",
    "to_json",
    "transport_for",
    "update_machines",
    "with_versions",
]


# Hidden from the type checkers: they read the imports above, and a module's __getattr__ would
# make any name, such as a typo, an Any for them.
if not TYPE_CHECKING:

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


if sys.platform == "win32" and (  # pragma: no cover (in a packaged app: tests/windows makes one)
    getattr(sys, "frozen", False) or "__compiled__" in globals()
):
    # an app packaged by PyInstaller or Nuitka: its .exe also plays the watcher of its runs
    from composeui_hpc.runner.windows.packaged import play_role

    play_role()


def __dir__() -> list[str]:
    """List the exported names, for an editor's or a shell's completion."""
    return sorted({*globals(), *__all__})

"""The views of the app layer: compositions of ComposeUI's views that an app imports."""

from __future__ import annotations

from composeui_hpc.app.views.attempts import RunAttempts
from composeui_hpc.app.views.connection import TestConnection
from composeui_hpc.app.views.details import DetailRow, RunDetails
from composeui_hpc.app.views.machines import MachineDialog, MachineRow, MachinesScreen, StoredRow
from composeui_hpc.app.views.preview import SubmissionPreview
from composeui_hpc.app.views.progress import RunProgress
from composeui_hpc.app.views.resources import ResourcesDialog
from composeui_hpc.app.views.runs import RunLog, RunRow, RunTable
from composeui_hpc.app.views.selector import (
    EnvironmentRow,
    MachineSelector,
    ReachRow,
    is_tested,
    ssh_failure_label,
)
from composeui_hpc.app.views.transfers import (
    FileRow,
    RemoteFileRow,
    RemoteFiles,
    RetrieveDialog,
    SendDialog,
    confirms_send,
    size_text,
)

__all__ = [
    "DetailRow",
    "EnvironmentRow",
    "FileRow",
    "MachineDialog",
    "MachineRow",
    "MachineSelector",
    "MachinesScreen",
    "ReachRow",
    "RemoteFileRow",
    "RemoteFiles",
    "ResourcesDialog",
    "RetrieveDialog",
    "RunAttempts",
    "RunDetails",
    "RunLog",
    "RunProgress",
    "RunRow",
    "RunTable",
    "SendDialog",
    "StoredRow",
    "SubmissionPreview",
    "TestConnection",
    "confirms_send",
    "is_tested",
    "size_text",
    "ssh_failure_label",
]

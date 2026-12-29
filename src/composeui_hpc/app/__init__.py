"""The app layer: the run records, the jobs that drive the runner, and the views, on ComposeUI.

The views are in ``composeui_hpc.app.views``.
"""

from __future__ import annotations

from composeui_hpc.app.checks import RunChecks
from composeui_hpc.app.jobs import (
    LogConnection,
    LogEvent,
    LogGone,
    LogReports,
    LogStream,
    LogText,
    NotReachable,
    Reach,
    Reachable,
    RunJobs,
    always_retrieved,
    can_abandon,
    can_cancel,
    can_copy,
    can_follow_again,
    can_retrieve,
    can_retry,
    can_start_next,
    check_connection,
    check_reachable,
    read_results,
    read_stored_runs,
    stream_log,
)
from composeui_hpc.app.records import (
    AttemptTakenError,
    RetrievalChoice,
    RunIdTakenError,
    RunRecord,
    RunRecords,
    RunRecordTable,
    holds_machine,
    removed_from_machine,
)

__all__ = [
    "AttemptTakenError",
    "LogConnection",
    "LogEvent",
    "LogGone",
    "LogReports",
    "LogStream",
    "LogText",
    "NotReachable",
    "Reach",
    "Reachable",
    "RetrievalChoice",
    "RunChecks",
    "RunIdTakenError",
    "RunJobs",
    "RunRecord",
    "RunRecordTable",
    "RunRecords",
    "always_retrieved",
    "can_abandon",
    "can_cancel",
    "can_copy",
    "can_follow_again",
    "can_retrieve",
    "can_retry",
    "can_start_next",
    "check_connection",
    "check_reachable",
    "holds_machine",
    "read_results",
    "read_stored_runs",
    "removed_from_machine",
    "stream_log",
]

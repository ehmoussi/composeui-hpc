"""The views of the runs show each state apart, offer Cancel when it can work, and show the log.

They run in a main view that no toolkit shows: the run table on records written by the test, the
log on the fake solver, run for real.
"""

from __future__ import annotations

import shutil
import sys
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Callable

import attrs
import pytest
from attrs import Factory
from composeui.core.view import MainView, TextRole, define_view

from composeui_hpc.app.views import (
    RunAttempts,
    RunDetails,
    RunLog,
    RunTable,
    ssh_failure_label,
)
from composeui_hpc.app.views.attempts import AttemptDetails, attempt_rows, duration_text
from composeui_hpc.app.views.connection import result_role, step_label
from composeui_hpc.app.views.details import DetailRow, detail_rows
from composeui_hpc.app.views.machines import kind_label
from composeui_hpc.app.views.runs import connection_label, execution_label, transfer_label
from composeui_hpc.runner.check import CheckFailed, CheckStep, CheckSucceeded, CheckWarning
from composeui_hpc.runner.hooks import Message
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    WSL,
    Attempt,
    Command,
    ConnectionState,
    EarlierInput,
    ExecutionState,
    InputPaths,
    Local,
    LocalPath,
    MemoryCap,
    Resources,
    Run,
    RunRequest,
    RunState,
    TransferState,
)
from composeui_hpc.runner.transport.errors import SSHErrorKind
from composeui_hpc.runner.windows.provider import ENDS_WITH_THE_APP
from tests.app.runs import GATE, App

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from composeui_hpc.app import RunRecord, RunRecordTable
    from composeui_hpc.runner.model import Machine

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


@define_view
class RunsMainView(MainView):
    """The views of the runs, in a main view."""

    runs: RunTable = Factory(RunTable)
    log: RunLog = Factory(RunLog)


@define_view
class DetailsMainView(MainView):
    """The details of a run and its attempts, in a main view."""

    details: RunDetails = Factory(RunDetails)
    attempts: RunAttempts = Factory(RunAttempts)


def _opened(attempts: RunAttempts, number: int) -> AttemptDetails:
    """Return what the row of the attempt ``number`` opens on."""
    details = attempts.table.detail_view(number - 1)
    assert isinstance(details, AttemptDetails)
    return details


def _facts(attempts: RunAttempts, number: int) -> dict[str, str]:
    return {row.name: row.value for row in _opened(attempts, number).table.records}


def _record(
    records: RunRecordTable,
    run_id: str,
    transfer: TransferState = TransferState.sent,
    execution: ExecutionState | None = None,
) -> RunRecord:
    """Record a run of 2 threads and 3 ranks in ``transfer``, read once in ``execution``."""
    request = RunRequest(
        machine="server",
        environment="stable",
        command=Command("python3", ("solver.py",)),
        input_folder=LocalPath("/home/me/study/case"),
        resources=Resources(threads=2, ranks=3),
    )
    attempt = Attempt(run_id=run_id, number=1, request=request, folder=PurePosixPath("/w") / run_id)
    records.add(Run(id=run_id, request=request, computer="laptop"), attempt, T0)
    records.set_transfer(attempt, transfer, T0)
    if execution is not None:
        records.observe(attempt, RunState(execution, T0))
    return records.get(run_id)


def test_each_state_of_a_run_shows_in_a_column_of_its_own(records: RunRecordTable) -> None:
    """A run that goes on while its connection is lost shows both, never one merged state."""
    record = _record(records, "run-1", execution=ExecutionState.running)
    records.set_connection(record.attempt, ConnectionState.lost, T0)
    table = RunsMainView().runs

    table.show([records.get("run-1")])

    assert table.table.headers == [
        "Run",
        "Attempt",
        "Machine",
        "Environment",
        "Cores",
        "Execution",
        "Transfer",
        "Connection",
        "Last seen",
    ]
    assert table.table.rows(0, 1) == [
        (
            "run-1",
            [
                "run-1",
                "1",
                "server",
                "stable",
                "6",
                "Running",
                "Sent",
                "Connection lost",
                "2026-12-10 09:00:00",
            ],
        )
    ]


@pytest.mark.parametrize(
    "texts",
    [
        pytest.param(
            [
                *(execution_label(RunState(state, T0)) for state in ExecutionState),
                # a waiting run whose last launch failed: it doesn't wait for its cores only
                execution_label(
                    RunState(ExecutionState.waiting_for_cores, T0, reason="The disk is full")
                ),
                # a run that the end of the app loses
                execution_label(RunState(ExecutionState.running, T0, reason=ENDS_WITH_THE_APP)),
            ],
            id="execution",
        ),
        pytest.param([transfer_label(state) for state in TransferState], id="transfer"),
        pytest.param([connection_label(state) for state in ConnectionState], id="connection"),
        pytest.param(
            [step_label(CheckSucceeded(step, Message(""), subject="dev")) for step in CheckStep],
            id="step",
        ),
        pytest.param([ssh_failure_label(kind) for kind in SSHErrorKind], id="ssh_failure"),
        pytest.param(
            [
                kind_label(kind)
                for kind in (Local(), SSH(address="h", cores=ALL_CORES), WSL("d", ALL_CORES))
            ],
            id="kind",
        ),
        pytest.param(
            [
                result_role(result).name
                for result in (
                    CheckSucceeded(CheckStep.login, Message("")),
                    CheckWarning(CheckStep.login, Message("")),
                    CheckFailed(CheckStep.login, Message("")),
                )
            ],
            id="status",
        ),
    ],
)
def test_each_value_of_a_state_has_its_own_text(texts: list[str]) -> None:
    """Two values with one text would look alike on the screen."""
    assert all(texts)
    assert len(set(texts)) == len(texts)


def test_cancel_is_enabled_only_for_a_selected_run_that_can_be_canceled(
    records: RunRecordTable,
) -> None:
    """A run being sent can be canceled, not an ended one; Cancel names the run.

    A click on a button that a backend still shows enabled does nothing for such a run.
    """
    sending = _record(records, "sending", TransferState.sending)
    running = _record(records, "running", execution=ExecutionState.waiting_for_cores)
    ended = _record(records, "ended", execution=ExecutionState.completed)
    table = RunsMainView().runs
    clicked: list[str] = []
    table.cancel_clicked.connect(clicked.append)
    table.show([sending, running, ended])
    enabled: list[bool] = [table.buttons.cancel.is_enabled]

    for position in range(3):
        table.table.select_at(position)
        enabled.append(table.buttons.cancel.is_enabled)
        table.buttons.cancel.clicked.emit()

    assert enabled == [False, True, True, False]
    assert clicked == ["sending", "running"]


def test_the_selection_stays_on_its_run_when_the_records_change(
    records: RunRecordTable,
) -> None:
    """A run that ends while selected keeps its row selected, and Cancel turns off."""
    first = _record(records, "first", execution=ExecutionState.running)
    second = _record(records, "second", execution=ExecutionState.running)
    table = RunsMainView().runs
    table.show([first, second])
    table.table.select_at(1)
    assert table.buttons.cancel.is_enabled
    records.observe(second.attempt, RunState(ExecutionState.completed, T0))

    table.show([records.get("second"), first])

    assert table.selected_run == "second"
    assert not table.buttons.cancel.is_enabled


linux_only = pytest.mark.skipif(
    sys.platform != "linux", reason="run.sh needs setsid, GNU tail and timeout, and /proc"
)


@pytest.fixture
def log_app(records: RunRecordTable, machine: Machine) -> App:
    """Return an app whose main view holds the views of the runs."""
    return App(records, machine, RunsMainView())


def _log(app: App) -> RunLog:
    assert isinstance(app.main_view, RunsMainView)
    return app.main_view.log


def _log_file(app: App, run_id: str) -> str:
    return (app.folder(run_id) / "run" / "log").read_bytes().decode()


@linux_only
def test_the_log_shows_another_run_in_place_of_the_first(log_app: App) -> None:
    """The first run's stream stops; the second's log is shown from its start, alone."""
    held = log_app.run("--wait-for", f"../{GATE}")
    log_app.wait_for(held, ExecutionState.running)
    done = log_app.run("--steps", "5")
    log_app.wait_for(done, ExecutionState.completed)
    log = _log(log_app)
    log.follow(log_app.jobs.log(held))
    log_app.wait(lambda: "waiting for" in log.console.text)

    log.follow(log_app.jobs.log(done))
    log_app.wait(lambda: not log.task.is_running)

    assert log.console.text == _log_file(log_app, done)
    assert not log.notice.is_visible
    (log_app.folder(held) / GATE).touch()


@linux_only
def test_a_stopped_log_keeps_its_text_and_shows_no_error(log_app: App) -> None:
    """Stop ends the stream; the run goes on, and the text read stays."""
    run_id = log_app.run("--wait-for", f"../{GATE}")
    log_app.wait_for(run_id, ExecutionState.running)
    log = _log(log_app)
    log.follow(log_app.jobs.log(run_id))
    log_app.wait(lambda: "waiting for" in log.console.text)

    log.stop()
    log_app.wait(lambda: not log.task.is_running)

    assert "waiting for" in log.console.text
    assert not log.notice.is_visible
    assert log_app.records.get(run_id).execution == log_app.wait_for(run_id, ExecutionState.running)
    (log_app.folder(run_id) / GATE).touch()


@linux_only
@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_the_log_says_the_connection_is_lost_until_it_comes_back(
    log_app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The notice shows while the stream reconnects, and goes once the log comes again."""
    run_id = log_app.run("--wait-for", f"../{GATE}")
    log_app.wait_for(run_id, ExecutionState.running)
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    log = _log(log_app)
    log.follow(log_app.jobs.log(run_id))
    log_app.wait(lambda: log.notice.is_visible)
    assert (log.notice.role, log.notice.text) == (
        TextRole.WARNING,
        "Connection lost, reconnecting…",
    )

    monkeypatch.delenv("FAKE_SSH_FAIL")
    log_app.wait(lambda: "waiting for" in log.console.text)

    assert not log.notice.is_visible
    (log_app.folder(run_id) / GATE).touch()
    log_app.wait(lambda: not log.task.is_running)
    assert log.console.text == _log_file(log_app, run_id)


@linux_only
@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_log_stopped_while_it_reconnects_ends_at_once(
    log_app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream waits between its tries: Stop ends the wait, with no error."""
    run_id = log_app.run("--wait-for", f"../{GATE}")
    log_app.wait_for(run_id, ExecutionState.running)
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    log = _log(log_app)
    log.follow(log_app.jobs.log(run_id))
    log_app.wait(lambda: log.notice.is_visible)

    log.stop()
    log_app.wait(lambda: not log.task.is_running)

    assert log.task.error is None
    monkeypatch.delenv("FAKE_SSH_FAIL")
    (log_app.folder(run_id) / GATE).touch()


@linux_only
def test_a_log_that_stopped_for_good_says_why(
    log_app: App, on_path: Callable[[str, str], None]
) -> None:
    """The stream's error shows above the log."""
    run_id = log_app.run("--wait-for", f"../{GATE}")
    log_app.wait_for(run_id, ExecutionState.running)
    on_path("tail", "echo 'tail: broken' >&2; exit 1\n")
    log = _log(log_app)

    log.follow(log_app.jobs.log(run_id))
    log_app.wait(lambda: not log.task.is_running)

    assert log.notice.is_visible
    assert log.notice.role is TextRole.ERROR
    assert log.notice.text.startswith("The log stopped: ")
    assert "tail: broken" in log.notice.text
    (log_app.folder(run_id) / GATE).touch()


@linux_only
def test_a_log_gone_from_the_machine_and_never_retrieved_says_so(
    records: RunRecordTable, machine: Machine, tmp_path: Path
) -> None:
    """Without the run folder and without a copy here, a notice says so; it is no error."""
    log_app = App(records, machine, RunsMainView(), case=tmp_path)
    run_id = log_app.run("--steps", "1")
    log_app.wait_for(run_id, ExecutionState.completed)
    log_app.wait_for_transfer(run_id, TransferState.retrieved)
    shutil.rmtree(log_app.folder(run_id))
    (log_app.jobs.results_folder(log_app.records.get(run_id)) / "log").unlink()
    log = _log(log_app)

    log.follow(log_app.jobs.log(run_id))
    log_app.wait(lambda: not log.task.is_running)

    assert log.notice.is_visible
    assert log.notice.role is TextRole.BODY
    assert log.notice.text.startswith("No more log: the run folder is gone from the machine")
    assert log.console.text == ""


def test_the_details_show_the_run_and_its_attempt_shows_each_state_apart(
    records: RunRecordTable,
) -> None:
    """A failed run shows its exit code beside its native state, and its transfer's reason."""
    request = RunRequest(
        machine="server",
        environment="stable",
        command=Command("python3", ("solver.py", "--name", "my case")),
        input_folder=LocalPath("/home/me/study/case"),
        resources=Resources(
            threads=4, memory_mb=4096, time_limit_s=5400, allowed_cores=(0, 1, 2, 3, 8)
        ),
    )
    attempt = Attempt(run_id="run-1", number=1, request=request, folder=PurePosixPath("/w/run-1"))
    records.add(Run(id="run-1", request=request, computer="laptop"), attempt, T0)
    failed = RunState(
        ExecutionState.failed,
        T0,
        native="ended",
        reason="exit 3",
        exit_code=3,
        memory_cap=MemoryCap.uncapped,
    )
    records.observe(attempt, failed)
    records.set_transfer(attempt, TransferState.failed, T0, reason="no space left")
    records.set_connection(attempt, ConnectionState.lost, T0)
    main_view = DetailsMainView()
    details, attempts = main_view.details, main_view.attempts

    details.show(records.attempts("run-1"))
    attempts.show(records.attempts("run-1"))

    assert details.title.text == "Run run-1"
    assert details.table.records == [
        DetailRow("Started by", "laptop"),
        DetailRow("Machine", "server"),
        DetailRow("Environment", "stable"),
        DetailRow("Command", "python3 solver.py --name 'my case'"),
        DetailRow("Input folder", "/home/me/study/case"),
    ]
    assert attempts.table.rows == [
        ["1", "4: 4 threads", "4096 MB", "1 h 30 min", "Failed", "Transfer failed"]
    ]
    assert attempts.table.expanded_rows == [0]
    assert _opened(attempts, 1).table.records == [
        DetailRow("Folder", "/w/run-1"),
        DetailRow("Allowed cores", "0-3,8"),
        DetailRow("Memory cap", "Not applied: no memory cap worked when the run started"),
        DetailRow("Native state", "ended"),
        DetailRow("Reason", "exit 3"),
        DetailRow("Exit code", "3"),
        DetailRow("Last seen", "2026-12-10 09:00:00"),
        DetailRow("Transfer", "Transfer failed: no space left"),
        DetailRow("Connection", "Connection lost"),
    ]


@pytest.mark.parametrize(
    ("paths", "sent"),
    [
        ((PurePosixPath("export"), PurePosixPath("mesh")), "export, mesh"),
        ((), "None of the folder"),
    ],
)
def test_the_details_show_the_paths_of_the_input_folder_sent_when_the_app_names_them(
    records: RunRecordTable, paths: tuple[PurePosixPath, ...], sent: str
) -> None:
    """Below the input folder: without them, the whole folder was sent, and no row shows."""
    record = _record(records, "whole")
    request = attrs.evolve(record.run.request, input_paths=InputPaths(paths))
    attempt = attrs.evolve(record.attempt, run_id="named", request=request)
    records.add(Run(id="named", request=request, computer="laptop"), attempt, T0)

    rows = detail_rows(records.get("named"))
    names = [row.name for row in rows]

    assert rows[names.index("Input folder") + 1] == DetailRow("Inputs sent", sent)
    assert "Inputs sent" not in [row.name for row in detail_rows(record)]


def test_the_details_show_the_inputs_from_earlier_runs_and_a_run_kept_on_the_machine(
    records: RunRecordTable,
) -> None:
    """Each earlier input once, as its run folder's name and its path; then the kept run."""
    record = _record(records, "plain")
    base = EarlierInput(PurePosixPath("/w/plate-1.2"), PurePosixPath("results/base"))
    mesh = EarlierInput(PurePosixPath("/w/plate-0"), PurePosixPath("mesh.med"))
    request = attrs.evolve(
        record.run.request, earlier_inputs=(base, mesh, base), keep_on_machine=True
    )
    attempt = attrs.evolve(record.attempt, run_id="continued", request=request)
    records.add(Run(id="continued", request=request, computer="laptop"), attempt, T0)

    rows = detail_rows(records.get("continued"))
    names = [row.name for row in rows]

    assert rows[names.index("Input folder") + 1 :] == [
        DetailRow("Inputs from earlier runs", "plate-1.2: results/base, plate-0: mesh.med"),
        DetailRow("Kept on the machine", "Yes, after its retrieval"),
    ]
    assert "Kept on the machine" not in [row.name for row in detail_rows(record)]


@pytest.mark.parametrize(
    ("memory_cap", "text"),
    [
        (None, "Not known"),
        (MemoryCap.cgroup, "Applied, in a cgroup of the run's own"),
        (MemoryCap.systemd, "Applied, by systemd-run"),
    ],
)
def test_an_attempt_says_how_its_memory_was_capped(
    records: RunRecordTable, memory_cap: MemoryCap | None, text: str
) -> None:
    """A cap that the folder doesn't give, as before the start, is never shown as not applied."""
    record = _record(records, "capped", execution=ExecutionState.running)
    request = attrs.evolve(
        record.attempt.request, resources=Resources(threads=2, ranks=3, memory_mb=1024)
    )
    record = attrs.evolve(
        record,
        attempt=attrs.evolve(record.attempt, request=request),
        execution=RunState(ExecutionState.running, T0, memory_cap=memory_cap),
    )

    rows = {row.name: row.value for row in attempt_rows(record)}

    assert rows["Memory cap"] == text


def test_an_attempt_being_sent_has_no_execution_state_and_no_log_yet(
    records: RunRecordTable,
) -> None:
    """Before the machine is read, there is nothing to read there. The run can be canceled."""
    main_view = DetailsMainView()
    details, attempts = main_view.details, main_view.attempts
    record = _record(records, "sending", TransferState.sending)

    details.show([record])
    attempts.show([record])

    assert attempts.table.rows == [
        ["1", "6: 2 threads, 3 ranks", "No limit", "No limit", "", "Sending"]
    ]
    facts = _facts(attempts, 1)
    assert facts["Execution"] == "Not read on the machine yet"
    assert not {"Allowed cores", "Memory cap", "Exit code", "Transfer"} & set(facts)
    assert not _opened(attempts, 1).buttons.log.is_enabled
    assert details.buttons.run_again.is_enabled
    assert details.buttons.cancel.is_enabled

    details.show([])
    attempts.show([])

    assert (details.title.text, details.table.records, attempts.table.records) == ("", [], [])
    assert not details.buttons.run_again.is_enabled


def test_the_details_cancel_a_run_that_goes_on_and_run_its_request_again(
    records: RunRecordTable,
) -> None:
    """Cancel gives the run's ID, "Run again on…" its request.

    A click on a Cancel that a backend still shows enabled does nothing for an ended run.
    """
    details = DetailsMainView().details
    canceled: list[str] = []
    again: list[RunRequest] = []
    details.cancel_clicked.connect(canceled.append)
    details.run_again_clicked.connect(again.append)
    running = _record(records, "running", execution=ExecutionState.running)
    details.show([running])
    assert details.buttons.cancel.is_enabled

    details.buttons.cancel.clicked.emit()
    details.buttons.run_again.clicked.emit()
    details.show([_record(records, "ended", execution=ExecutionState.completed)])
    details.buttons.cancel.clicked.emit()

    assert canceled == ["running"]
    assert again == [running.run.request]
    assert not details.buttons.cancel.is_enabled


def test_a_late_click_on_a_run_or_an_attempt_does_nothing(records: RunRecordTable) -> None:
    """The web can still show a button that the run's last change disabled."""
    main_view = DetailsMainView()
    details, attempts = main_view.details, main_view.attempts
    clicked: list[object] = []
    details.run_again_clicked.connect(clicked.append)
    attempts.log_clicked.connect(clicked.append)
    attempts.retrieve_clicked.connect(clicked.append)
    attempts.retry_clicked.connect(clicked.append)

    attempts.show([_record(records, "sending", TransferState.sending)])
    buttons = _opened(attempts, 1).buttons
    buttons.log.clicked.emit()
    buttons.retrieve.clicked.emit()
    attempts.show([])
    buttons.log.clicked.emit()
    buttons.retrieve.clicked.emit()
    attempts.buttons.retry.clicked.emit()
    details.buttons.run_again.clicked.emit()

    assert clicked == []


def test_the_details_abandon_a_run_once_the_user_confirms_and_follow_it_again(
    records: RunRecordTable,
) -> None:
    """Abandon asks first, as it lets the machine go; Follow again comes for a run abandoned.

    Each holds while the run is in the state that allows it: a click that a backend still
    shows enabled does nothing.
    """
    details = DetailsMainView().details
    abandoned: list[str] = []
    followed: list[str] = []
    details.abandon_clicked.connect(abandoned.append)
    details.follow_again_clicked.connect(followed.append)
    details.show([_record(records, "lost", execution=ExecutionState.running)])
    assert (details.buttons.abandon.is_enabled, details.buttons.follow_again.is_enabled) == (
        True,
        False,
    )
    details.buttons.follow_again.clicked.emit()

    details.buttons.abandon.clicked.emit()
    assert details.confirm.is_visible
    assert details.confirm.title == "Abandon the run lost?"
    assert abandoned == []
    details.confirm.accept()
    assert abandoned == ["lost"]

    details.show([_record(records, "away", TransferState.abandoned, ExecutionState.running)])
    assert (details.buttons.abandon.is_enabled, details.buttons.follow_again.is_enabled) == (
        False,
        True,
    )
    details.buttons.abandon.clicked.emit()
    details.buttons.follow_again.clicked.emit()

    assert not details.confirm.is_visible
    assert (abandoned, followed) == (["lost"], ["away"])


def _tried_again(
    records: RunRecordTable,
    first: RunRecord,
    transfer: TransferState = TransferState.sent,
    execution: ExecutionState | None = None,
) -> RunRecord:
    """Record the second attempt of the run of ``first``, with 8 GB, in ``transfer``."""
    attempt = attrs.evolve(
        first.attempt,
        number=2,
        request=attrs.evolve(
            first.attempt.request,
            resources=attrs.evolve(first.attempt.request.resources, memory_mb=8192),
        ),
        folder=first.attempt.folder.with_name(f"{first.run.id}.2"),
    )
    records.add_attempt(attempt, T0)
    records.set_transfer(attempt, transfer, T0)
    if execution is not None:
        records.observe(attempt, RunState(execution, T0))
    return records.attempt(first.run.id, 2)


def test_each_attempt_opens_on_its_own_details_log_and_files(records: RunRecordTable) -> None:
    """The log and the files are those of the attempt whose button is clicked."""
    main_view = DetailsMainView()
    attempts = main_view.attempts
    logs: list[RunRecord] = []
    retrieved: list[RunRecord] = []
    attempts.log_clicked.connect(logs.append)
    attempts.retrieve_clicked.connect(retrieved.append)
    first = _record(records, "run-1", TransferState.failed, ExecutionState.out_of_memory)
    second = _tried_again(records, first, execution=ExecutionState.running)
    attempts.show(records.attempts("run-1"))
    main_view.details.show(records.attempts("run-1"))

    attempts.table.toggle_detail(0)

    assert [(row.number, row.memory, row.execution) for row in attempts.table.records] == [
        (1, "No limit", "Out of memory"),
        (2, "8192 MB", "Running"),
    ]
    assert [_facts(attempts, number)["Folder"] for number in (1, 2)] == ["/w/run-1", "/w/run-1.2"]
    buttons = [_opened(attempts, number).buttons for number in (1, 2)]
    assert [b.retrieve.is_enabled for b in buttons] == [True, False]
    for shown in buttons:
        shown.log.clicked.emit()
    buttons[0].retrieve.clicked.emit()
    assert logs == [records.attempt("run-1", 1), second]
    assert retrieved == [records.attempt("run-1", 1)]
    # the run goes on, in its last attempt
    assert not attempts.buttons.retry.is_enabled
    assert main_view.details.buttons.cancel.is_enabled


def test_the_last_attempt_opens_as_it_comes_and_the_others_stay_as_they_are(
    records: RunRecordTable,
) -> None:
    """A change of the records closes no row, and opens none that the user closed."""
    attempts = DetailsMainView().attempts
    first = _record(records, "run-1", TransferState.retrieved, ExecutionState.failed)
    attempts.show(records.attempts("run-1"))
    assert attempts.table.expanded_rows == [0]

    second = _tried_again(records, first, TransferState.sending)
    attempts.show(records.attempts("run-1"))
    assert attempts.table.expanded_rows == [0, 1]
    shown = _opened(attempts, 2)

    attempts.table.toggle_detail(0)
    records.observe(second.attempt, RunState(ExecutionState.running, T0))
    records.set_transfer(second.attempt, TransferState.sent, T0)
    attempts.show(records.attempts("run-1"))
    assert attempts.table.expanded_rows == [1]
    assert _opened(attempts, 2) is shown  # changed in place: a click on it isn't lost
    assert shown.buttons.log.is_enabled

    attempts.table.toggle_detail(1)
    attempts.show(records.attempts("run-1"))
    assert attempts.table.expanded_rows == []

    attempts.show([_record(records, "run-2", execution=ExecutionState.running)])
    assert attempts.table.expanded_rows == [0]  # another run


@pytest.mark.parametrize(
    ("transfer", "execution", "reads"),
    [
        (TransferState.waiting_to_send, None, False),
        (TransferState.sending, None, False),
        (TransferState.send_canceled, None, False),
        (TransferState.failed, None, False),  # its send
        (TransferState.failed, ExecutionState.completed, True),  # its retrieval
        (TransferState.sent, None, True),
        (TransferState.taken_over, None, True),
        (TransferState.abandoned, None, False),  # another session can still send it
        (TransferState.abandoned, ExecutionState.running, True),
    ],
)
def test_the_log_of_an_attempt_can_be_read_once_it_is_sent(
    records: RunRecordTable,
    transfer: TransferState,
    execution: ExecutionState | None,
    reads: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Before, its folder isn't on the machine: the log would say that it is gone for good."""
    attempts = DetailsMainView().attempts

    attempts.show([_record(records, "run-1", transfer, execution)])

    assert _opened(attempts, 1).buttons.log.is_enabled is reads


@pytest.mark.parametrize(
    ("transfer", "execution", "retries"),
    [
        (TransferState.retrieved, ExecutionState.failed, True),
        # its files are chosen first: the app opens the choice, then the resources
        (TransferState.waiting_for_choice, ExecutionState.timeout, True),
        (TransferState.retrieved, ExecutionState.completed, False),
        (TransferState.taken_over, ExecutionState.failed, False),
    ],
)
def test_retry_gives_the_run_that_its_last_attempt_lets_try_again(
    records: RunRecordTable,
    transfer: TransferState,
    execution: ExecutionState,
    retries: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """A click on a Retry… shown before the run's last change does nothing."""
    attempts = DetailsMainView().attempts
    clicked: list[str] = []
    attempts.retry_clicked.connect(clicked.append)
    attempts.show([_record(records, "run-1", transfer, execution)])

    attempts.buttons.retry.clicked.emit()

    assert attempts.buttons.retry.is_enabled is retries
    assert clicked == (["run-1"] if retries else [])


@pytest.mark.parametrize(
    ("seconds", "text"), [(45, "45 s"), (3600, "1 h"), (3661, "1 h 1 min 1 s"), (120, "2 min")]
)
def test_a_time_limit_shows_in_hours_minutes_and_seconds(seconds: int, text: str) -> None:
    """A unit at 0 is left out."""
    assert duration_text(seconds) == text


# ---------------------------------------------------------------------------------------------
# In the app's language


def test_the_table_of_the_runs_shows_in_the_app_s_language(
    records: RunRecordTable, speak_french: Callable[[MainView, Mapping[str, str]], None]
) -> None:
    """Each state, and the bytes of a transfer; the rows shown follow another language."""
    main_view = RunsMainView()
    catalog = {
        "Running": "En cours",
        "Sending": "Envoi",
        "{state}: {done} / {total}": "{state} : {done} sur {total}",
        "KB": "Ko",
    }
    speak_french(main_view, catalog)
    table = main_view.runs

    table.show([_record(records, "run-1", TransferState.sending, ExecutionState.running)])
    table.show_progress("run-1", 1024, 2048)

    ((_, cells),) = table.table.rows(0, 1)
    assert cells[5:7] == ["En cours", "Envoi : 1.0 Ko sur 2.0 Ko"]
    main_view.set_language("en")
    ((_, cells),) = table.table.rows(0, 1)
    assert cells[5:7] == ["Running", "Sending: 1.0 KB / 2.0 KB"]


def test_the_rows_can_be_read_again_and_again_once_the_language_changes(
    records: RunRecordTable, speak_french: Callable[[MainView, Mapping[str, str]], None]
) -> None:
    """A window reads them at each paint: before the change, then more than once after it."""
    main_view = RunsMainView()
    table = main_view.runs
    table.show([_record(records, "run-1", execution=ExecutionState.running)])
    table.table.rows(0, 1)

    speak_french(main_view, {"Running": "En cours"})

    for _paint in range(3):
        ((_, cells),) = table.table.rows(0, 1)
        assert cells[5] == "En cours"


def test_the_details_show_in_the_app_s_language(
    records: RunRecordTable, speak_french: Callable[[MainView, Mapping[str, str]], None]
) -> None:
    """The title, each fact, the attempts, and the question before a run is abandoned."""
    main_view = DetailsMainView()
    catalog = {
        "Run {run}": "Calcul {run}",
        "Transfer": "Transfert",
        "Transfer failed": "Transfert échoué",
        "{state}: {reason}": "{state} : {reason}",
        "Running": "En cours",
        "No limit": "Sans limite",
        "{cores}: {threads} threads, {ranks} ranks": "{cores} : {threads} threads, {ranks} rangs",
        "Abandon the run {run}?": "Abandonner le calcul {run} ?",
    }
    speak_french(main_view, catalog)
    record = _record(records, "run-1", execution=ExecutionState.running)
    records.set_transfer(record.attempt, TransferState.failed, T0, reason="no space left")
    details, attempts = main_view.details, main_view.attempts

    details.show(records.attempts("run-1"))
    attempts.show(records.attempts("run-1"))

    assert details.title.text == "Calcul run-1"
    rows = dict(_opened(attempts, 1).table.rows)
    assert rows["Transfert"] == "Transfert échoué : no space left"
    assert attempts.table.rows == [
        [
            "1",
            "6 : 2 threads, 3 rangs",
            "Sans limite",
            "Sans limite",
            "En cours",
            "Transfert échoué",
        ]
    ]
    details.show([_record(records, "lost", execution=ExecutionState.running)])
    details.buttons.abandon.clicked.emit()
    assert details.confirm.title == "Abandonner le calcul lost ?"
    main_view.set_language("en")
    assert attempts.table.rows[0][4] == "Running"


@linux_only
def test_the_notice_of_the_log_shows_in_the_app_s_language(
    log_app: App,
    on_path: Callable[[str, str], None],
    speak_french: Callable[[MainView, Mapping[str, str]], None],
) -> None:
    """The log stops while the app is in French: the notice is in French."""
    speak_french(log_app.main_view, {"The log stopped: {error}": "Le journal s'est arrêté."})
    run_id = log_app.run("--wait-for", f"../{GATE}")
    log_app.wait_for(run_id, ExecutionState.running)
    on_path("tail", "echo 'tail: broken' >&2; exit 1\n")
    log = _log(log_app)

    log.follow(log_app.jobs.log(run_id))
    log_app.wait(lambda: not log.task.is_running)

    assert log.notice.text == "Le journal s'est arrêté."
    (log_app.folder(run_id) / GATE).touch()

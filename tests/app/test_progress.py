"""What a solver reports in its log shows as a bar and curves, live, for the run selected.

The runs are real and detached: a Python program that reports with the worker module. The drawing
rules are checked on the view alone, in a main view that no toolkit shows.
"""

from __future__ import annotations

import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Optional

import attrs
import pytest
from attrs import Factory
from composeui.core.model import Model
from composeui.core.study import new_study
from composeui.core.view import ChartRegion, MainView, define_view
from typing_extensions import override

from composeui_hpc.app import LogConnection, LogReports, LogStream, LogText, RunJobs
from composeui_hpc.app.views import RunLog, RunProgress
from composeui_hpc.app.views import progress as progress_module
from composeui_hpc.app.views import runs as runs_module
from composeui_hpc.errors import ProviderError
from composeui_hpc.runner.model import (
    Attempt,
    Command,
    ConnectionState,
    ExecutionState,
    Local,
    LocalPath,
    Machine,
    Resources,
    Run,
    RunRef,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider, RequestRefusedError
from composeui_hpc.runner.reports import Metrics, Progress
from composeui_hpc.runner.transport import LocalTransport
from tests.app.runs import DEADLINE_S, GATE, App, end_jobs, request, stop_apps

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from composeui.core.jobs import Job

    from composeui_hpc.app import LogEvent, RunRecord, RunRecordTable
    from composeui_hpc.app.views.runs import AttemptChoice
    from composeui_hpc.runner.reports import Report

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)

linux_only = pytest.mark.skipif(
    sys.platform != "linux", reason="run.sh needs setsid, GNU tail and timeout, and /proc"
)


@define_view
class ProgressMainView(MainView):
    """The log of a run and its progress, connected as an app does."""

    log: RunLog = Factory(RunLog)
    progress: RunProgress = Factory(RunProgress)

    @override
    def __attrs_post_init__(self) -> None:
        """Connect the two views."""
        super().__attrs_post_init__()
        self.progress.follow(self.log)


@pytest.fixture
def main_view(monkeypatch: pytest.MonkeyPatch) -> Iterator[ProgressMainView]:
    """Return the two views, whose progress rests until the test's end after each drawing."""
    monkeypatch.setattr(progress_module, "DRAW_EVERY_S", 3600)
    main_view = ProgressMainView()
    yield main_view
    end_jobs(main_view)


@pytest.fixture
def view(main_view: ProgressMainView) -> RunProgress:
    """Return the progress of ``main_view``."""
    return main_view.progress


def _curves(view: RunProgress) -> dict[str, list[tuple[float, float]]]:
    return {str(series.name): list(zip(series.x, series.y)) for series in view.chart.series}


def _shown(view: RunProgress) -> tuple[str, bool, int]:
    return str(view.label.text), view.bar.is_visible, view.bar.value


def _show(view: RunProgress, *reports: Report) -> None:
    """Show ``reports`` as those of another run, which are drawn at once."""
    view.show(LogReports(reports, restarts=True))


@pytest.mark.parametrize(
    ("progress", "shown"),
    [
        (Progress(1200, 5000, "Solving"), ("1200 / 5000 · Solving", True, 24)),
        (Progress(1200), ("1200", False, 0)),
        # past what a toolkit's bar can count, and past the total
        (Progress(3 * 10**12, 4 * 10**12), ("3000000000000 / 4000000000000", True, 75)),
        (Progress(7, 5), ("7 / 5", True, 100)),
        (Progress(-1, 5), ("-1 / 5", True, 0)),
    ],
)
def test_the_bar_shows_a_percentage_only_of_a_known_total(
    view: RunProgress, progress: Progress, shown: tuple[str, bool, int]
) -> None:
    """Without a total, the step reached shows alone: nothing is guessed."""
    _show(view, progress)

    assert _shown(view) == shown
    assert not view.chart.is_visible


def test_each_metric_has_its_curve(view: RunProgress) -> None:
    """A metric can come at some steps only. Without a progress, the curves show alone."""
    _show(view, Metrics(1, {"residual": 0.1}), Metrics(2, {"residual": 0.01, "energy": 5}))

    assert _curves(view) == {"residual": [(1, 0.1), (2, 0.01)], "energy": [(2, 5)]}
    assert view.chart.is_visible
    assert _shown(view)[:2] == ("", False)


def test_a_long_curve_is_thinned_evenly_and_keeps_its_ends(view: RunProgress) -> None:
    """A run of 100,000 steps draws at most 2000 points and its last one."""
    _show(view, *(Metrics(step, {"residual": step}) for step in range(100_000)))

    steps = [step for step, _ in _curves(view)["residual"]]
    assert 1000 <= len(steps) <= 2001
    assert (steps[0], steps[-1]) == (0, 99_999)
    assert len({after - before for before, after in zip(steps, steps[1:-1])}) == 1


def test_a_solver_with_too_many_metrics_shows_the_first_ones(view: RunProgress) -> None:
    """The others are left out; those shown go on."""
    names = [f"m{number}" for number in range(25)]

    _show(view, *(Metrics(step, dict.fromkeys(names, 1.0)) for step in (1, 2)))

    curves = _curves(view)
    assert list(curves) == names[:20]
    assert all(len(points) == 2 for points in curves.values())


def test_reports_that_come_fast_are_drawn_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first is drawn at once. The others wait, and the last shows without another report."""
    monkeypatch.setattr(progress_module, "DRAW_EVERY_S", 0.2)
    main_view = ProgressMainView()
    view = main_view.progress
    drawn: set[str] = set()

    for step in range(1, 101):
        view.show(LogReports((Progress(step, 100),)))
        drawn.add(str(view.label.text))

    assert drawn == {"1 / 100"}  # the end of the rest comes to this thread, in the wait below
    main_view.jobs.wait(30)
    assert _shown(view) == ("100 / 100", True, 100)


def _run(app: App, code: str) -> str:
    """Run ``code`` in this Python, and return the run's ID."""
    assert app.case is not None
    started = attrs.evolve(
        request(input_folder=LocalPath(str(app.case))),
        command=Command(sys.executable, ("-c", code)),
    )
    run_id = app.outcome(app.jobs.run(started))
    assert isinstance(run_id, str), run_id
    return run_id


_REPORTS = f"""
import os, time
from composeui_hpc.runner.worker import report_metrics, report_progress
print("start")
for step in range(1, 5):
    report_progress(step, 4, "Solving")
    report_metrics(step, residual=10**-step)
    while step == 2 and not os.path.exists("../{GATE}"):
        time.sleep(0.01)
print("end")
"""


#: a run that reports the name of its run folder, then fails: it can be tried again
_NAMES_ITS_ATTEMPT = """
import sys
from pathlib import Path
from composeui_hpc.runner.worker import report_progress
report_progress(1, message=Path.cwd().parent.name)
sys.exit(3)
"""


@pytest.fixture
def app(records: RunRecordTable, machine: Machine, tmp_path: Path) -> Iterator[App]:
    """Return an app that shows the log and the progress of its runs."""
    case = tmp_path / "study"
    case.mkdir()
    yield App(
        records, attrs.evolve(machine, remove_after_retrieval=True), ProgressMainView(), case=case
    )
    stop_apps()


def _views(app: App) -> tuple[RunLog, RunProgress]:
    assert isinstance(app.main_view, ProgressMainView)
    return app.main_view.log, app.main_view.progress


def test_the_first_reports_of_another_run_are_drawn_at_once(view: RunProgress) -> None:
    """The view rests for an hour after the run before: its rest and its zoom don't count."""
    _show(view, Metrics(1, {"residual": 1}), Metrics(9, {"residual": 2}))
    view.show(LogReports((Progress(2, 4),)))
    assert _shown(view)[0] == ""  # it rests
    view.chart.region = ChartRegion(x=(1.0, 1.5))

    view.show(LogReports((), restarts=True))
    assert _shown(view) == ("The solver has reported no progress.", False, 0)
    assert (view.chart.is_visible, view.chart.region) == (False, None)

    view.show(LogReports((Progress(1, 4),)))
    assert _shown(view) == ("1 / 4", True, 25)
    view.show(LogReports((Progress(2, 4),)))
    assert _shown(view) == ("1 / 4", True, 25)


def _sent(records: RunRecordTable) -> RunRecord:
    """Record a run that is sent, and return its record."""
    asked = request()
    attempt = Attempt(run_id="run-1", number=1, request=asked, folder=PurePosixPath("/runs/run-1"))
    records.add(Run(id="run-1", request=asked, computer="laptop"), attempt, T0)
    records.set_transfer(attempt, TransferState.sent, T0)
    return records.get("run-1")


def _attempts(first: RunRecord, *transfers: TransferState) -> list[RunRecord]:
    """Return the records of a run whose first attempt is ``first``, then one per transfer."""
    later = [
        attrs.evolve(first, attempt=attrs.evolve(first.attempt, number=number), transfer=transfer)
        for number, transfer in enumerate(transfers, start=2)
    ]
    return [first, *later]


def _refused(_run_id: str, _number: int) -> LogStream:
    msg = "the machine is no longer in the list"
    raise RequestRefusedError(msg)


def _lists(main_view: ProgressMainView) -> list[tuple[list[str], Optional[int], bool]]:
    """Return what the list of attempts of the log shows, then that of the progress."""
    return [
        ([str(label) for label in choice.attempt.values], choice.attempt.value, choice.is_visible)
        for choice in (main_view.log.choice, main_view.progress.choice)
    ]


def _pick(choice: AttemptChoice, number: int) -> None:
    """Choose an attempt in the list, as the user does."""
    choice.attempt.value = number
    choice.attempt.value_changed.emit(number)


def test_the_log_asks_once_for_each_attempt_that_was_sent(
    main_view: ProgressMainView, records: RunRecordTable
) -> None:
    """A refusal shows, and isn't asked again at each change. A forgotten attempt gives way.

    This is what ``specs/AttemptLog.tla`` checks in every order.
    """
    log, view, first = main_view.log, main_view.progress, _sent(records)
    asked: list[int] = []

    def refused(run_id: str, number: int) -> LogStream:
        asked.append(number)
        return _refused(run_id, number)

    def follow(attempts: list[RunRecord]) -> tuple[list[int], str]:
        """Follow after two changes, and return the logs asked for and what the view says."""
        asked.clear()
        for _change in range(2):
            log.follow_attempts(attempts, refused)
        assert _shown(view)[0] == "The solver has reported no progress."  # the one before went
        _show(view, Progress(1, 4))
        assert (view.notice.text, view.notice.is_visible) == (
            log.notice.text,
            log.notice.is_visible,
        )
        return list(asked), str(log.notice.text) if log.notice.is_visible else ""

    refusal = "The log stopped: the machine is no longer in the list"
    not_sent = "No log: this attempt has not been sent."
    assert follow([first]) == ([1], refusal)
    assert follow(_attempts(first, TransferState.sending)) == ([], not_sent)
    assert follow(_attempts(first, TransferState.sent)) == ([2], refusal)
    assert follow(_attempts(first, TransferState.failed)) == ([], not_sent)
    abandoned = "No log: this run was abandoned before its state was read."
    assert follow(_attempts(first, TransferState.abandoned)) == ([], abandoned)
    assert follow([first]) == ([1], refusal)
    asked.clear()
    log.choose(1)  # the user adds the machine again, then clicks "Log…"
    assert asked == [1]
    assert follow([]) == ([], "")
    assert follow([first]) == ([1], refusal)  # the study opened again


def test_the_user_chooses_the_attempt_that_shows(
    main_view: ProgressMainView, records: RunRecordTable
) -> None:
    """The choice stays at each change of the records, until a later attempt or another run."""
    log, view, first = main_view.log, main_view.progress, _sent(records)

    def shown(attempts: list[RunRecord]) -> Optional[int]:
        log.follow_attempts(attempts, _refused)
        one, other = _lists(main_view)
        assert one == other
        return one[1]

    assert shown([first]) == 1
    assert _lists(main_view)[0] == (["Attempt 1 (last)"], 1, False)
    assert shown(_attempts(first, TransferState.sending)) == 2
    assert _lists(main_view)[0] == (["Attempt 1", "Attempt 2 (last)"], 2, True)

    for choice in (log.choice, view.choice):
        _pick(choice, 2)
        assert shown(_attempts(first, TransferState.sending)) == 2
        _pick(choice, 1)
        assert shown(_attempts(first, TransferState.sent)) == 1
    log.choose(3)  # not one of them
    assert shown([]) is None
    assert _lists(main_view)[0][2] is False
    assert shown(_attempts(first, TransferState.sent)) == 1  # the same run, such as after Open
    assert shown([first]) == 1
    assert shown(_attempts(first, TransferState.sent)) == 2  # tried again
    _pick(log.choice, 1)
    assert shown(_attempts(first, TransferState.failed, TransferState.sending)) == 3
    _pick(log.choice, 1)
    other = attrs.evolve(first, attempt=attrs.evolve(first.attempt, run_id="run-2"))
    assert shown(_attempts(other, TransferState.sent)) == 2


def test_an_attempt_forgotten_before_its_log_opens_shows_nothing(
    main_view: ProgressMainView, records: RunRecordTable
) -> None:
    """Another computer made it: the change of the records that comes shows the one before."""

    def forgotten(_run_id: str, _number: int) -> LogStream:
        raise KeyError

    main_view.log.follow_attempts([_sent(records)], forgotten)

    assert not main_view.log.notice.is_visible
    assert not main_view.log.task.is_running


def test_the_list_of_attempts_follows_the_language(
    main_view: ProgressMainView,
    records: RunRecordTable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user's choice stays."""
    (tmp_path / "fr.json").write_text('{"Attempt {number}": "Essai {number}"}', encoding="utf-8")
    monkeypatch.setattr(ProgressMainView, "translations_dir", tmp_path)
    main_view.log.follow_attempts(_attempts(_sent(records), TransferState.sent), _refused)
    main_view.log.choose(1)

    main_view.set_language("fr")

    french = (["Essai 1", "Attempt 2 (last)"], 1, True)
    assert _lists(main_view) == [french, french]


@pytest.mark.parametrize("closes", [False, True])
def test_a_stream_stopped_reports_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
    records: RunRecordTable,
    closes: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """What it reported before it saw the stop would show under a run no longer selected."""
    has_reported = threading.Event()

    def stream(job: Job[None, LogEvent], _stream: object) -> None:
        job.report_progress(LogText("late"))
        job.report_progress(LogReports((Progress(1, 4),)))
        has_reported.set()

    monkeypatch.setattr(runs_module, "stream_log", stream)
    main_view = ProgressMainView()
    main_view.log.follow_attempts([_sent(records)], lambda _run_id, _number: _stream())
    assert has_reported.wait(30)  # its reports wait for this thread

    if closes:
        main_view.log.follow_attempts([], lambda _run_id, _number: _stream())
    else:
        main_view.log.stop()
    main_view.jobs.wait(30)

    assert main_view.log.console.text == ""
    assert _shown(main_view.progress)[0] == "The solver has reported no progress."


def test_a_log_stopped_or_failed_is_read_again_only_when_chosen(
    monkeypatch: pytest.MonkeyPatch, records: RunRecordTable
) -> None:
    """A change of the records leaves it, with its text. One that goes on isn't read twice."""
    release = threading.Event()
    asked: list[int] = []

    def stream(job: Job[None, LogEvent], _stream: object) -> None:
        job.report_progress(LogText("text"))
        assert release.wait(30)
        msg = "tail: broken"
        raise ProviderError(msg)

    def log(_run_id: str, number: int) -> LogStream:
        asked.append(number)
        return _stream()

    monkeypatch.setattr(runs_module, "stream_log", stream)
    main_view = ProgressMainView()
    view, attempts = main_view.log, [_sent(records)]

    def show() -> tuple[list[int], str]:
        view.follow_attempts(attempts, log)
        main_view.jobs.wait(30, until=lambda: view.console.text == "text")
        return asked, view.console.text

    try:
        assert show() == ([1], "text")
        view.choose(1)
        assert show() == ([1], "text")
        view.stop()
        assert show() == ([1], "text")
        view.choose(1)
        assert show() == ([1, 1], "text")
        view.stop()
        release.set()
        main_view.jobs.wait(30)
        assert not view.notice.is_visible  # its error came after the stop
        view.choose(1)
        main_view.jobs.wait(30)
        assert "tail: broken" in view.notice.text
        assert show() == ([1, 1, 1], "text")
        view.choose(1)
        assert show() == ([1, 1, 1, 1], "text")
    finally:
        release.set()
        end_jobs(main_view)


def _stream() -> LogStream:
    """Return a stream that the tests' own ``stream_log`` never reads."""
    machine = Machine("local", Local(), PurePosixPath("/runs"), PurePosixPath("/runs"))
    ref = RunRef(machine.name, machine.workspace / "run")
    return LogStream(PlainProvider(machine, LocalTransport()), ref)


@pytest.mark.parametrize("stopped", [False, True])
def test_a_stream_that_fails_says_why_unless_it_was_stopped(
    monkeypatch: pytest.MonkeyPatch,
    records: RunRecordTable,
    stopped: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """The error of a run that is no longer followed would show under another one."""
    started, release = threading.Event(), threading.Event()

    def stream(_job: Job[None, LogEvent], _stream: object) -> None:
        started.set()
        assert release.wait(30)
        msg = "tail: broken"
        raise ProviderError(msg)

    monkeypatch.setattr(runs_module, "stream_log", stream)
    main_view = ProgressMainView()
    main_view.log.follow_attempts([_sent(records)], lambda _run_id, _number: _stream())
    try:
        assert started.wait(30)
        if stopped:
            main_view.log.follow_attempts([], lambda _run_id, _number: _stream())
    finally:
        release.set()
    main_view.jobs.wait(30)

    for notice in (main_view.log.notice, main_view.progress.notice):
        assert notice.is_visible is not stopped
        assert ("tail: broken" in notice.text) is not stopped


def test_a_new_study_says_nothing_of_the_log_of_the_one_before(
    monkeypatch: pytest.MonkeyPatch, records: RunRecordTable
) -> None:
    """New stops the stream: "reconnecting" would stay, though nothing reconnects.

    The same attempt, in the study opened next, is read again.
    """
    release = threading.Event()
    reads: list[int] = []

    def stream(job: Job[None, LogEvent], _stream: object) -> None:
        job.report_progress(LogConnection(ConnectionState.lost))
        assert release.wait(30)

    def log(_run_id: str, number: int) -> LogStream:
        reads.append(number)
        return _stream()

    monkeypatch.setattr(runs_module, "stream_log", stream)
    main_view = ProgressMainView()
    attempts = [_sent(records)]
    main_view.log.follow_attempts(attempts, log)
    try:
        main_view.jobs.wait(30, until=lambda: main_view.log.notice.is_visible)
        assert main_view.progress.notice.is_visible

        new_study(main_view, Model())

        assert not main_view.log.notice.is_visible
        assert not main_view.progress.notice.is_visible
        main_view.log.follow_attempts(attempts, log)
        assert reads == [1, 1]
    finally:
        release.set()
        end_jobs(main_view)


def test_the_progress_shown_isn_t_a_change_of_the_study(records: RunRecordTable) -> None:
    """Exit doesn't ask to save it, and Open doesn't show an empty bar."""
    main_view = ProgressMainView()
    before = main_view.state_data()

    main_view.log.follow_attempts(_attempts(_sent(records), TransferState.sent), _refused)
    assert main_view.progress.choice.is_visible
    _show(main_view.progress, Progress(1, 4), Metrics(1, {"residual": 1}))
    for notice in (main_view.progress.notice, main_view.log.notice):
        notice.show_connection(ConnectionState.lost)

    assert main_view.progress.bar.is_visible
    assert main_view.state_data() == before
    end_jobs(main_view)


@linux_only
@pytest.mark.parametrize("machine", ["local", "ssh"], indirect=True)
def test_a_run_shows_its_progress_live_then_from_its_retrieved_log(app: App) -> None:
    """The console leaves the reports out. Another run selected starts from nothing."""
    log, progress = _views(app)
    run_id = _run(app, _REPORTS)
    app.wait_for(run_id, ExecutionState.running)

    log.follow(app.jobs.log(run_id))
    app.wait(lambda: len(_curves(progress).get("residual", [])) == 2)
    assert _shown(progress) == ("2 / 4 · Solving", True, 50)
    (app.folder(run_id) / GATE).touch()
    app.wait(lambda: len(_curves(progress)["residual"]) == 4)
    app.wait(lambda: not log.task.is_running)
    assert log.console.text == "start\nend\n"

    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: not app.folder(run_id).exists())
    quiet = _run(app, "print('nothing to report')")
    log.follow(app.jobs.log(quiet))
    assert _shown(progress)[:2] == ("The solver has reported no progress.", False)
    app.wait(lambda: not log.task.is_running)
    assert (_curves(progress), progress.chart.is_visible) == ({}, False)

    log.follow(app.jobs.log(run_id))
    app.wait(lambda: len(_curves(progress).get("residual", [])) == 4)
    assert _shown(progress) == ("4 / 4 · Solving", True, 100)


@linux_only
def test_the_progress_goes_to_the_next_attempt_once_it_is_sent(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the attempt is sent, its folder isn't there: the log isn't read, nor said gone."""
    log, progress = _views(app)
    arrived, release = threading.Event(), threading.Event()
    send = PlainProvider.send

    def held(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's)
        if attempt.number == 2:
            arrived.set()
            assert release.wait(DEADLINE_S)
        send(provider, attempt, *args)

    monkeypatch.setattr(PlainProvider, "send", held)
    run_id = _run(app, _NAMES_ITS_ATTEMPT)
    app.records.changed.connect(
        lambda: log.follow_attempts(app.records.attempts(run_id), app.jobs.log)
    )
    log.follow_attempts([app.records.get(run_id)], app.jobs.log)
    app.wait(lambda: _shown(progress)[0] == f"1 · {run_id}")
    app.wait_for_transfer(run_id, TransferState.retrieved)

    retried = app.jobs.retry(run_id, Resources())
    try:
        app.wait(lambda: arrived.is_set() and len(app.records.attempts(run_id)) == 2)
        app.wait(lambda: _shown(progress)[0] == "The solver has reported no progress.")
        app.wait(lambda: not log.task.is_running)
        assert progress.notice.text == "No log: this attempt has not been sent."
    finally:
        release.set()
    app.outcome(retried)

    app.wait(lambda: _shown(progress)[0] == f"1 · {run_id}.2")
    assert not progress.notice.is_visible


@linux_only
@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_the_progress_says_that_the_connection_is_lost_or_the_log_gone(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its tab can show without that of the log."""
    log, progress = _views(app)
    run_id = _run(app, _NAMES_ITS_ATTEMPT)
    record = app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: not app.folder(run_id).exists())
    (app.jobs.results_folder(record) / "log").unlink()
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    log.follow_attempts([record], app.jobs.log)
    app.wait(lambda: progress.notice.is_visible)
    assert progress.notice.text == "Connection lost, reconnecting…"
    monkeypatch.delenv("FAKE_SSH_FAIL")
    app.wait(lambda: not log.task.is_running)

    assert progress.notice.text.startswith("No more log: the run folder is gone")


@linux_only
def test_a_last_report_without_a_line_end_shows(app: App) -> None:
    """A solver killed as it writes leaves one: the end of the run ends the line."""
    log, progress = _views(app)
    run_id = _run(app, """print('::chpc:: {"current": 1, "total": 2}', end="")""")

    log.follow(app.jobs.log(run_id))

    app.wait(lambda: _shown(progress) == ("1 / 2", True, 50))


@linux_only
@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_reports_cut_by_dropped_connections_come_once(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each try reads 64 bytes, then drops, often inside a report."""
    log, progress = _views(app)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=False)
    run_id = _run(app, _REPORTS.replace("step == 2", "False"))
    app.wait_for(run_id, ExecutionState.completed)
    # more than the line of the run's state, which comes through the same ssh
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=64")

    log.follow(app.jobs.log(run_id))
    app.wait(lambda: not log.task.is_running)
    app.wait(lambda: len(_curves(progress).get("residual", [])) == 4)

    assert [step for step, _ in _curves(progress)["residual"]] == [1, 2, 3, 4]
    assert log.console.text == "start\nend\n"


class _LineReader:
    """Reads the fake solver's lines, and counts them."""

    def __init__(self) -> None:
        self.count = 0

    def __call__(self, line: str) -> Optional[Report]:
        found = re.match(r"step (\d+)/(\d+)", line)
        if found is None:
            return None
        self.count += 1
        return Metrics(self.count, {"reached": int(found[1])})


@linux_only
def test_an_app_reads_the_log_of_a_solver_that_writes_only_text(app: App) -> None:
    """A run selected again counts from zero again. The lines stay in the console."""
    log, progress = _views(app)
    app.jobs = RunJobs(
        app.main_view, app.records, app.checks, app.study.append, line_reader=_LineReader
    )
    run_id = app.run("--steps", "3")

    for _ in range(2):
        log.follow(app.jobs.log(run_id))
        app.wait(lambda: not log.task.is_running)
        app.wait(lambda: len(_curves(progress).get("reached", [])) == 3)

        assert _curves(progress)["reached"] == [(1, 1), (2, 2), (3, 3)]
        assert "step 3/3" in log.console.text


@linux_only
def test_a_line_reader_that_can_t_be_made_leaves_the_log(
    app: App, caplog: pytest.LogCaptureFixture
) -> None:
    """The user still reads the log, with the lines that the solver marked."""

    class Failing(_LineReader):
        def __init__(self) -> None:
            msg = "the file of the patterns is gone"
            raise OSError(msg)

    log, progress = _views(app)
    app.jobs = RunJobs(
        app.main_view, app.records, app.checks, app.study.append, line_reader=Failing
    )
    run_id = _run(app, """print('start\\n::chpc:: {"current": 1, "total": 2}')""")

    log.follow(app.jobs.log(run_id))

    app.wait(lambda: _shown(progress) == ("1 / 2", True, 50))
    app.wait(lambda: not log.task.is_running)
    assert log.console.text == "start\n"
    assert "the file of the patterns is gone" in caplog.text


class _NeedsAnArgument(_LineReader):
    def __init__(self, pattern: str) -> None:
        super().__init__()
        self.pattern = pattern


def _new_line_reader() -> _LineReader:
    return _LineReader()


@pytest.mark.parametrize(
    "wrong",
    [_new_line_reader, object, _NeedsAnArgument],
    ids=["a function", "not callable", "needs an argument"],
)
def test_a_line_reader_that_isn_t_a_class_of_readers_is_refused_at_once(
    app: App,
    wrong: Any,  # noqa: ANN401 (the type checkers refuse these)
) -> None:
    """The app's developer sees it at the app's start, not at the first log opened."""
    with pytest.raises(TypeError, match="line_reader must be a class"):
        RunJobs(app.main_view, app.records, app.checks, app.study.append, line_reader=wrong)

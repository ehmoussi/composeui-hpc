"""What a solver reports in its log shows as a bar and curves, live, for the run selected.

The runs are real and detached: a Python program that reports with the worker module. The drawing
rules are checked on the view alone, in a main view that no toolkit shows.
"""

from __future__ import annotations

import re
import sys
import threading
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Optional

import attrs
import pytest
from attrs import Factory
from composeui.core.view import ChartRegion, MainView, define_view
from typing_extensions import override

from composeui_hpc.app import LogReports, LogStream, LogText, RunJobs
from composeui_hpc.app.views import RunLog, RunProgress
from composeui_hpc.app.views import progress as progress_module
from composeui_hpc.app.views import runs as runs_module
from composeui_hpc.runner.model import (
    Command,
    ExecutionState,
    Local,
    LocalPath,
    Machine,
    RunRef,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.reports import Metrics, Progress
from composeui_hpc.runner.transport import LocalTransport
from tests.app.runs import GATE, App, end_jobs, request, stop_apps

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from composeui.core.jobs import Job

    from composeui_hpc.app import LogEvent, RunRecordTable
    from composeui_hpc.runner.reports import Report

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
        self.log.reported.connect(self.progress.show)


@pytest.fixture
def view(monkeypatch: pytest.MonkeyPatch) -> Iterator[RunProgress]:
    """Return the progress alone, which rests until the test's end after each drawing."""
    monkeypatch.setattr(progress_module, "DRAW_EVERY_S", 3600)
    main_view = ProgressMainView()
    yield main_view.progress
    end_jobs(main_view)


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


def test_a_stream_stopped_reports_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    """What it reported before it saw the stop would show under a run no longer selected."""
    has_reported = threading.Event()

    def stream(job: Job[None, LogEvent], _stream: object) -> None:
        job.report_progress(LogText("late"))
        job.report_progress(LogReports((Progress(1, 4),)))
        has_reported.set()

    monkeypatch.setattr(runs_module, "stream_log", stream)
    main_view = ProgressMainView()
    machine = Machine("local", Local(), PurePosixPath("/runs"), PurePosixPath("/runs"))
    ref = RunRef(machine.name, machine.workspace / "run")
    main_view.log.follow(LogStream(PlainProvider(machine, LocalTransport()), ref))
    assert has_reported.wait(30)  # its reports wait for this thread

    main_view.log.stop()
    main_view.jobs.wait(30)

    assert main_view.log.console.text == ""
    assert _shown(main_view.progress)[0] == "The solver has reported no progress."


def test_the_progress_shown_isn_t_a_change_of_the_study() -> None:
    """Exit doesn't ask to save it, and Open doesn't show an empty bar."""
    main_view = ProgressMainView()
    before = main_view.state_data()

    _show(main_view.progress, Progress(1, 4), Metrics(1, {"residual": 1}))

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

"""The app layer on this computer under Windows: with the real calls there, and a fake on Linux."""

from __future__ import annotations

import sys
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Callable

import attrs
import pytest

from composeui_hpc.app import checks as checks_module
from composeui_hpc.app.jobs import LogEvent, LogGone, LogReports, LogStream, LogText, stream_log
from composeui_hpc.app.views import SubmissionPreview
from composeui_hpc.runner.model import SSH, Command, ExecutionState, TransferState
from composeui_hpc.runner.providers import PlainProvider, ProviderError
from composeui_hpc.runner.reports import Progress
from composeui_hpc.runner.transport import LocalTransport
from composeui_hpc.runner.windows.provider import WindowsProvider
from tests.app.runs import App, request, stop_apps
from tests.windows.machine import own_windows, windows_provider

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from composeui.core.jobs import Job

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.runner.model import Machine, RunRef


@pytest.fixture
def app(records: RunRecordTable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    """Return an app whose machine is this computer, and whose case holds a file."""
    if sys.platform not in {"linux", "win32"}:
        pytest.skip("the fake Windows reads /proc")
    case = tmp_path / "case"
    case.mkdir()
    (case / "case.json").write_text("{}")
    with own_windows(tmp_path, monkeypatch) as system:
        machine = windows_provider(tmp_path / "machine", system).machine
        if sys.platform != "win32":

            def here(machine: Machine, **settings: Any) -> WindowsProvider:  # noqa: ANN401
                return WindowsProvider(machine, system, **settings)

            monkeypatch.setattr(checks_module, "provider_for", here)
        yield App(records, machine, case=case)
        stop_apps()


def _follow(app: App, stream: LogStream) -> tuple[Job[None, LogEvent], list[LogEvent]]:
    events: list[LogEvent] = []
    job = app.main_view.jobs.start(stream_log, stream)
    job.progress.connect(events.append)
    return job, events


def _text(events: list[LogEvent]) -> str:
    return "".join(event.text for event in events if isinstance(event, LogText))


def test_a_run_shows_its_log_as_it_comes_and_brings_its_results_back(app: App) -> None:
    """The log's accents come whole. The run's folder goes once its files are here."""
    run_id = app.run("--steps", "2", "--wait-for", "release")
    job, events = _follow(app, app.jobs.log(run_id))
    app.wait(lambda: "waiting for release\n" in _text(events))
    log = app.jobs.log(run_id)
    folder = app.folder(run_id)

    (folder / "run" / "release").touch()

    assert app.outcome(job) is None
    assert _text(events).startswith("fake solver · 1 threads · 2 steps")
    assert _text(events).endswith("done, exit code 0\n")
    app.wait_for(run_id, ExecutionState.completed)
    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: not folder.exists())
    assert app.case is not None
    assert (app.case / "results" / run_id / "result.json").is_file()
    job, events = _follow(app, attrs.evolve(log, retrieved=None))
    app.outcome(job)
    assert events == [LogGone(log.ref)]


def test_the_reports_of_a_run_come_apart_from_its_text(app: App) -> None:
    """The solver's own standard output is the log: its reports are in it, and not shown."""
    code = "from composeui_hpc.runner.worker import *; report_progress(1, 2); print('text')"
    started = attrs.evolve(request(), command=Command(sys.executable, ("-c", code)))
    run_id = app.outcome(app.jobs.run(started))
    assert isinstance(run_id, str)

    job, events = _follow(app, app.jobs.log(run_id))

    assert app.outcome(job) is None
    assert [event for event in events if isinstance(event, LogReports)] == [
        LogReports((Progress(1, 2),))
    ]
    assert _text(events).splitlines() == ["text"]


def test_a_canceled_stream_stops_and_the_run_goes_on(app: App) -> None:
    """The view stops it when another run is selected: nothing of the log comes after."""
    run_id = app.run("--wait-for", "release")
    job, events = _follow(app, app.jobs.log(run_id))
    app.wait(lambda: "waiting for release\n" in _text(events))

    job.cancel()
    app.main_view.jobs.wait(30)
    (app.folder(run_id) / "run" / "release").touch()

    app.wait_for(run_id, ExecutionState.completed)
    assert "done" not in _text(events)


def test_a_log_that_can_t_be_read_says_why(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another program can hold the file: the stream tries again before it fails."""
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)
    tried: list[int] = []

    def held(_: WindowsProvider, __: RunRef, offset: int, ___: Callable[[bytes], object]) -> bool:
        tried.append(offset)
        raise PermissionError(13, "The file is held")

    monkeypatch.setattr(WindowsProvider, "read_log", held)
    stream = LogStream(app.jobs.provider("server"), app.jobs.log(run_id).ref, retry_delay=0.01)

    error = app.outcome(_follow(app, stream)[0])

    assert isinstance(error, ProviderError)
    assert "The file is held" in str(error)
    assert len(tried) > 1


def test_the_preview_shows_what_the_watcher_gets(app: App) -> None:
    """There is no ``run.sh`` there: the file shown and exported has its own name."""
    preview = SubmissionPreview()

    preview.preview(request("--steps", "1"), app.jobs.provider("server"))

    assert preview.content.notice.text.startswith("start.json on server.")
    assert preview.content.script.export_filename == "start.json"
    assert '"--steps"' in preview.content.script.text

    server = attrs.evolve(
        app.jobs.provider("server").machine,
        kind=SSH("user@server.example.org", cores=(0, 1)),
        workspace=PurePosixPath("/scratch"),
        tmpdir=PurePosixPath("/tmp"),  # noqa: S108 (a server's)
    )
    preview.preview(request(), PlainProvider(server, LocalTransport()))

    assert preview.content.script.export_filename == "run.sh"

"""Each run's ``remote.log`` tells what ``RunJobs`` did for it on its machine, and only that.

The fake solver runs for real, detached, on this computer or over the fake ``ssh``.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import attrs
import pytest

from composeui_hpc.runner.cores import format_cores
from composeui_hpc.runner.model import ExecutionState, Local, TransferState
from composeui_hpc.runner.providers import PlainProvider, WaitingForCoresError
from composeui_hpc.runner.transfers import build_file_list
from composeui_hpc.runner.transport import ConnectionFailedError
from tests.app.runs import DEADLINE_S, GATE, App, request

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.runner.model import Attempt, Machine, RunRef

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="run.sh needs setsid, GNU tail and timeout, and /proc"
)

# what each entry of the log did, told by a word of its script
_STEPS = {
    "check": r": true$",
    "book": r"bookings\.lock",
    "launch": r"setsid nohup",
    "cancel": r"pkill -TERM",
    "states": r"launched=0",
    "list": r"cd \"\$d/run\" \|\| exit 1",
    "send": r"^\S+ send ",
    "receive": r"^\S+ receive ",
    "remove": r"rm -rf -- \"\$t\"",
}


def _steps(log: Path) -> list[str]:
    """Return the steps of ``log``, in their order; the other commands are left out."""
    entries = re.split(
        r"^(?=\d{4}-\d\d-\d\dT\S+ (?:run|send|receive) )", log.read_text(), flags=re.MULTILINE
    )
    return [
        step
        for entry in entries
        for step, pattern in _STEPS.items()
        if re.search(pattern, entry.split("\n  exit ")[0], flags=re.MULTILINE)
    ]


@pytest.fixture
def logs(tmp_path: Path) -> Path:
    """Return the folder of the logs, a file per attempt."""
    folder = tmp_path / "logs"
    folder.mkdir()
    return folder


@pytest.fixture
def new_app(
    records: RunRecordTable, machine: Machine, tmp_path: Path
) -> Iterator[Callable[[Callable[[Attempt], Path]], App]]:
    """Return a function that makes the app with its ``remote_log``; stop its checks after."""
    study = tmp_path / "study"
    study.mkdir()
    (study / "case.json").write_text("{}")
    apps: list[App] = []

    def make(remote_log: Callable[[Attempt], Path]) -> App:
        app = App(records, machine, case=study, remote_log=remote_log)
        apps.append(app)
        return app

    yield make
    for app in apps:
        for task in app.jobs.checks.values():
            task.cancel()
        app.main_view.jobs.wait(DEADLINE_S)


@pytest.fixture
def app(new_app: Callable[[Callable[[Attempt], Path]], App], logs: Path) -> App:
    """Return the app, which writes ``logs/<attempt>.log``."""
    return new_app(lambda attempt: logs / f"{attempt.name}.log")


@pytest.mark.parametrize("machine", ["local", "ssh"], indirect=True)
def test_the_log_of_a_run_goes_from_the_machine_s_check_to_its_retrieval(
    app: App, logs: Path, tmp_path: Path
) -> None:
    """The check that came before the run had its ID is first. The states' reads aren't there."""
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)

    run_id = app.run("--steps", "1", inputs=build_file_list(tmp_path / "study"))
    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: not app.folder(run_id).exists())
    app.main_view.jobs.wait(DEADLINE_S)

    assert [path.name for path in logs.iterdir()] == [f"{run_id}.log"]
    steps = _steps(logs / f"{run_id}.log")
    assert steps == ["check", "send", "book", "launch", "list", "receive", "list", "remove"]


def test_a_cancel_and_a_copy_are_in_the_log(app: App, logs: Path) -> None:
    """A cancel reads the state that the run ended in: that read is the cancel's, and is there."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.wait((app.folder(run_id) / "run" / "log").exists)
    log = logs / f"{run_id}.log"
    assert not {"receive", "cancel", "states"} & set(_steps(log))
    files = app.jobs.provider("server").results(app.records.get(run_id).ref).files

    app.outcome(app.jobs.copy(run_id, files))
    assert _steps(log)[-1] == "receive"
    app.outcome(app.jobs.cancel(run_id))

    # in any order with the retrieval: a check can see the end before the cancel returns
    assert {"cancel", "states"} <= set(_steps(log))


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_run_refused_before_it_is_recorded_has_no_log(
    app: App, logs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its job says why: nothing of the run stays."""
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    assert isinstance(app.outcome(app.jobs.run(request())), ConnectionFailedError)

    assert list(logs.iterdir()) == []


def test_the_end_of_a_send_that_the_app_s_stop_cut_is_in_the_log(app: App, logs: Path) -> None:
    """Open removes its folder: the log says so, after what the first app wrote."""
    run_id = app.run("--steps", "1")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    cut = attrs.evolve(app.records.get(run_id).attempt, number=2)
    cut = attrs.evolve(cut, folder=cut.folder.with_name(cut.name))
    app.records.add_attempt(cut, datetime.now(timezone.utc))
    log = logs / f"{cut.name}.log"
    log.write_text("what the first app wrote\n")

    app.jobs.follow([run_id])
    app.wait_for_transfer(run_id, TransferState.failed)

    assert log.read_text().startswith("what the first app wrote\n")
    assert _steps(log) == ["remove"]


def test_a_run_that_waits_for_its_cores_logs_its_first_try_and_its_launch(
    app: App, logs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each check tries to launch it: the log of a long wait stays short."""
    core = max(os.sched_getaffinity(0))
    app.machine = attrs.evolve(app.machine, kind=Local(cores=(core,)))
    launch = PlainProvider.launch
    refused: list[str] = []

    def counted(provider: PlainProvider, attempt: Attempt) -> RunRef:
        try:
            return launch(provider, attempt)
        except WaitingForCoresError:
            refused.append(attempt.run_id)
            raise

    monkeypatch.setattr(PlainProvider, "launch", counted)
    first = app.run("--wait-for", f"../{GATE}")
    try:
        second = app.run("--steps", "1")
        app.wait(lambda: refused.count(second) > 2)  # the start's, and those of two checks
        waiting = _steps(logs / f"{second}.log")
    finally:
        (app.folder(first) / GATE).touch()
    app.wait_for(second, ExecutionState.completed)
    app.wait_for_transfer(second, TransferState.retrieved)

    assert waiting == ["check", "book"]
    assert _steps(logs / f"{second}.log")[:4] == ["check", "book", "book", "launch"]
    assert app.records.get(second).cores == format_cores([core])


@pytest.mark.parametrize("missing", ["the folder", "the path"])
def test_a_run_goes_on_without_its_log(
    new_app: Callable[[Callable[[Attempt], Path]], App],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    missing: str,
) -> None:
    """Its folder doesn't exist, or the app's function fails: a warning or an error says it."""

    def remote_log(attempt: Attempt) -> Path:
        if missing == "the path":
            raise KeyError(attempt.run_id)
        return tmp_path / "missing" / "remote.log"

    app = new_app(remote_log)

    with caplog.at_level(logging.WARNING):
        run_id = app.run("--steps", "1")
        app.wait_for_transfer(run_id, TransferState.retrieved)

    assert not (tmp_path / "missing").exists()
    said = "couldn't be written" if missing == "the folder" else "remote_log failed for the run"
    assert said in caplog.text

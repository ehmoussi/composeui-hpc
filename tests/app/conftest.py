"""The run records of a test, in a file of its own, and the app and machine that run them."""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Union

import pytest
from composeui.core.sqlitemodel import DatabaseModel, shared

from composeui_hpc.app import RunRecords
from composeui_hpc.runner.model import ALL_CORES, SSH, Environment, Local, Machine
from tests.app.runs import DEADLINE_S, App
from tests.conftest import remote_path

if TYPE_CHECKING:
    from collections.abc import Iterator

    from composeui_hpc.app import RunRecordTable


@pytest.fixture
def new_records(tmp_path: Path) -> Iterator[Callable[[], RunRecordTable]]:
    """Open the records of one file, once per call, as each start of the app does."""

    class Model(DatabaseModel):
        runs = shared(RunRecords, location=tmp_path / "runs.sqlite")

    models: list[Model] = []

    def open_records() -> RunRecordTable:
        model = Model()
        models.append(model)
        return model.runs.records

    yield open_records
    for model in models:
        model.close()


@pytest.fixture
def records(new_records: Callable[[], RunRecordTable]) -> RunRecordTable:
    """Open the records once."""
    return new_records()


@pytest.fixture
def other_records(tmp_path: Path) -> Iterator[RunRecordTable]:
    """Open the records of another computer, in a file of their own."""

    class Model(DatabaseModel):
        runs = shared(RunRecords, location=tmp_path / "other-runs.sqlite")

    model = Model()
    yield model.runs.records
    model.close()


@pytest.fixture(params=["local"])
def machine(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Machine]:
    """Return the machine, on this computer or over the fake ``ssh``; kill its runs after.

    Its runs are booked among all the cores of this computer, in the test's own bookings.
    """
    monkeypatch.setenv("HOME", str(tmp_path))  # the machine's bookings
    kind: Union[Local, SSH]
    if request.param == "ssh":
        root = request.getfixturevalue("fake_ssh")
        assert isinstance(root, Path)
        kind = SSH(address="server", cores=ALL_CORES)
    else:
        root, kind = tmp_path / "machine", Local()
        root.mkdir()
    workspace = root / "workspace"
    workspace.mkdir()
    # the run folders stay after a retrieval, for the tests that read them
    yield Machine(
        name="server",
        kind=kind,
        workspace=remote_path(workspace),
        tmpdir=remote_path(root),
        environments=(Environment(name="dev", path=PurePosixPath("/opt/solver")),),
        remove_after_retrieval=False,
    )
    # the session outlives run.sh: the solver is in it too
    for pid in workspace.glob("*/pid"):
        subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


@pytest.fixture
def app(records: RunRecordTable, machine: Machine, tmp_path: Path) -> Iterator[App]:
    """Return the app, its runs' input folder in ``study/``; stop its checking tasks after."""
    study = tmp_path / "study"
    study.mkdir()
    app = App(records, machine, case=study)
    yield app
    for task in app.jobs.checks.values():
        task.cancel()
    app.main_view.jobs.wait(DEADLINE_S)

"""The run records of a test, in a file of its own, and the app and machine that run them."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Union

import pytest
from composeui.core.sqlitemodel import DatabaseModel, shared

from composeui_hpc.app import RunRecords
from composeui_hpc.runner.model import ALL_CORES, SSH, Environment, Local, Machine
from tests.app.runs import (
    RECORDS_CLOSES,
    RECORDS_FILES,
    App,
    close_records,
    services_of_the_test,
    stop_apps,
)
from tests.conftest import remote_path

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from composeui.core.view import MainView

    from composeui_hpc.app import RunRecordTable


@pytest.fixture(autouse=True)
def services() -> Iterator[None]:
    """Run the services that the test starts, such as its apps' checks, until its end."""
    with services_of_the_test():
        yield


@pytest.fixture
def new_records(tmp_path: Path) -> Iterator[Callable[[], RunRecordTable]]:
    """Open the records of one file, once per call, as each start of the app does."""

    class Model(DatabaseModel):
        runs = shared(RunRecords, location=tmp_path / "runs.sqlite")

    models: list[Model] = []

    def open_records() -> RunRecordTable:
        model = Model()
        models.append(model)
        RECORDS_FILES[model.runs.records] = tmp_path / "runs.sqlite"
        RECORDS_CLOSES[model.runs.records] = model.close
        return model.runs.records

    yield open_records
    try:
        stop_apps()
    finally:
        for model in models:
            model.close()


@pytest.fixture
def updated_records(
    new_records: Callable[[], RunRecordTable], monkeypatch: pytest.MonkeyPatch
) -> Callable[[RunRecordTable], RunRecordTable]:
    """Close an app whose records ``update_records`` updated, and open them in the new version."""

    def restart(old: RunRecordTable) -> RunRecordTable:
        stop_apps()
        close_records(old)
        monkeypatch.setattr(RunRecords, "schema_version", RunRecords.schema_version + 1)
        return new_records()

    return restart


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
    RECORDS_FILES[model.runs.records] = tmp_path / "other-runs.sqlite"
    yield model.runs.records
    stop_apps()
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
    try:
        stop_apps()  # their checks could launch a run after the kill
    finally:
        # the session outlives run.sh: the solver is in it too
        for pid in workspace.glob("*/pid"):
            subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


@pytest.fixture
def speak_french(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[MainView, Mapping[str, str]], None]:
    """Return a function that gives an app a French catalog, and sets its language."""

    def speak(main_view: MainView, catalog: Mapping[str, str]) -> None:
        folder = tmp_path / "locales"
        folder.mkdir()
        (folder / "fr.json").write_text(json.dumps(catalog), encoding="utf-8")
        monkeypatch.setattr(type(main_view), "translations_dir", folder)
        main_view.set_language("fr")

    return speak


@pytest.fixture
def app(records: RunRecordTable, machine: Machine, tmp_path: Path) -> Iterator[App]:
    """Return the app, its runs' input folder in ``study/``; stop its checking tasks after."""
    study = tmp_path / "study"
    study.mkdir()
    app = App(records, machine, case=study)
    yield app
    stop_apps()

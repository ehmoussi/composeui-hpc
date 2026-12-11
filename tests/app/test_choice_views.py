"""The choice of a machine checks each one and weighs each version, before a run.

The views run in a main view that no toolkit shows. The machines answer for real: this
computer, the fake ``ssh``, and a WSL machine that this version can't reach.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import attrs
import pytest
from attrs import Factory
from composeui.core.jobs import JobCanceledError
from composeui.core.view import MainView, define_view

from composeui_hpc.app import jobs as jobs_module
from composeui_hpc.app.views import SubmissionPreview
from composeui_hpc.app.views.selector import EnvironmentRow, MachineSelector, is_tested
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    WSL,
    Environment,
    Local,
    LocalPath,
    Machine,
)
from tests.app.runs import DEADLINE_S, App, request

if TYPE_CHECKING:
    from collections.abc import Iterator

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.runner.model import RunRequest


@define_view
class ChoiceMainView(MainView):
    """The views before a run, in a main view."""

    selector: MachineSelector = Factory(MachineSelector)
    preview: SubmissionPreview = Factory(SubmissionPreview)


@pytest.fixture
def main_view() -> Iterator[ChoiceMainView]:
    """Return the main view; wait for its jobs after the test."""
    view = ChoiceMainView()
    yield view
    view.jobs.wait(DEADLINE_S)


def _machine(name: str, kind: Local | SSH | WSL, *environments: Environment) -> Machine:
    return Machine(
        name=name,
        kind=kind,
        workspace=PurePosixPath("/tmp/workspace"),  # noqa: S108 (never written: only true runs)
        tmpdir=PurePosixPath("/tmp"),  # noqa: S108
        environments=environments,
    )


DEV = Environment(name="dev", path=PurePosixPath("/opt/solver"))


@pytest.fixture
def machines(fake_ssh: Path) -> tuple[Machine, ...]:
    """Return this computer, a server behind the fake ``ssh``, and a WSL machine."""
    del fake_ssh  # requested for its PATH only
    return (
        _machine("local", Local(), DEV),
        _machine("server", SSH(address="server", cores=ALL_CORES), DEV),
        _machine("ubuntu", WSL(address="Ubuntu", cores=ALL_CORES), DEV),
    )


def _states(selector: MachineSelector) -> list[str]:
    return [row.state for row in selector.content.machines.records]


def _refusal(selector: MachineSelector) -> str:
    """Click the dialog's OK, and return why it stays open."""
    selector.accept()
    assert selector.is_visible
    return selector.log_view.log_message


def test_each_machine_shows_its_answer_and_one_that_doesn_t_answer_waits_for_check_again(
    main_view: ChoiceMainView, machines: tuple[Machine, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each machine is checked as the dialog opens: it can be chosen once it answers.

    A machine that doesn't answer is grayed, with its reason, and refused. "Check again"
    checks them all again.
    """
    monkeypatch.setenv("FAKE_SSH_FAIL", "host_unknown")
    selector = main_view.selector
    chosen: list[tuple[str, str]] = []
    selector.chosen.connect(lambda machine, environment: chosen.append((machine, environment)))

    selector.choose(machines)

    assert selector.is_visible
    assert _states(selector) == ["Checking…"] * 3
    main_view.jobs.wait(DEADLINE_S, until=lambda: not selector.checking.is_running)
    assert _states(selector) == [
        "Reachable",
        "Not reachable: the host is unknown",
        "Not reachable: The machine 'ubuntu' is a WSL machine, which this version can't reach yet.",
    ]
    table = selector.content.machines
    assert {row for (row, _), style in table.cell_styles.items() if not style.is_enabled} == {1, 2}
    table.selected_rows = [1]
    table.selection_changed.emit([1])
    assert "server doesn't answer: check again once it can be reached." in _refusal(selector)

    monkeypatch.delenv("FAKE_SSH_FAIL")
    selector.content.buttons.check_again.clicked.emit()
    assert _states(selector) == ["Checking…"] * 3
    assert table.selected_rows == [1]
    main_view.jobs.wait(DEADLINE_S, until=lambda: not selector.checking.is_running)
    assert _states(selector)[:2] == ["Reachable", "Reachable"]
    selector.accept()

    assert chosen == [("server", "dev")]
    assert not selector.is_visible


def test_a_machine_still_checked_can_be_chosen_and_closing_stops_its_check(
    main_view: ChoiceMainView, machines: tuple[Machine, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run checks the machine again, so a machine without its answer yet can be chosen.

    Closing the dialog cancels the check: its answer never shows.
    """
    monkeypatch.setenv("FAKE_SSH_FAIL", "hang")
    monkeypatch.setattr(jobs_module, "REACH_TIMEOUT_S", 0.5)
    selector = main_view.selector
    chosen: list[tuple[str, str]] = []
    selector.chosen.connect(lambda machine, environment: chosen.append((machine, environment)))
    selector.choose(machines[1:2])
    selector.accept()
    assert chosen == [("server", "dev")]

    selector.choose(machines[1:2])
    selector.reject()
    main_view.jobs.wait(DEADLINE_S, until=lambda: not selector.checking.is_running)

    assert isinstance(selector.checking.error, JobCanceledError)
    assert _states(selector) == ["Checking…"]


def test_each_environment_shows_its_version_and_a_warning_for_one_not_tested(
    main_view: ChoiceMainView,
) -> None:
    """A version that no pattern of the app matches has a warning, and can still be chosen.

    A version that Test connection never read says so.
    """
    machine = _machine(
        "local",
        Local(),
        attrs.evolve(DEV, name="stable", version="18.1.4"),
        attrs.evolve(DEV, version="18.2.0-beta"),
        attrs.evolve(DEV, name="old"),
    )
    selector = main_view.selector
    chosen: list[tuple[str, str]] = []
    selector.chosen.connect(lambda machine, environment: chosen.append((machine, environment)))

    selector.choose([machine], tested=("18.1.*", "17.3.2"))

    assert selector.content.title.text == "Environments on local"
    assert selector.content.environments.records == [
        EnvironmentRow("stable — 18.1.4", ""),
        EnvironmentRow("dev — 18.2.0-beta", "Not tested with this app."),
        EnvironmentRow("old — version unknown", "Test the connection to read its version."),
    ]
    assert selector.content.environments.selected_rows == [0]
    selector.content.environments.selected_rows = [1]
    selector.accept()
    assert chosen == [("local", "dev")]


@pytest.mark.parametrize(
    ("version", "tested", "expected"),
    [
        ("18.1.4", ("18.1.*",), True),
        ("18.10.0", ("18.1.*",), False),
        ("17.3.2", ("18.1.*", "17.3.2"), True),
        ("17.3.20", ("17.3.2",), False),
        ("18.2.0-beta", (), True),
    ],
)
def test_a_version_is_tested_when_a_pattern_of_the_app_matches_it(
    version: str,
    tested: tuple[str, ...],
    expected: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """``*`` stands for any text; an app with no pattern tested every version."""
    assert is_tested(version, tested) is expected


def test_a_choice_without_a_machine_or_an_environment_is_refused_with_why(
    main_view: ChoiceMainView,
) -> None:
    """A machine and one of its environments must be selected."""
    bare = _machine("bare", Local())
    selector = main_view.selector

    selector.choose([])
    assert _refusal(selector) == "- Select a machine."
    assert selector.content.environments.records == []
    assert selector.content.title.text == ""

    selector.choose([bare, _machine("local", Local(), DEV)])
    assert "bare has no environment: add one in the Machines screen." in _refusal(selector)
    selector.content.machines.selected_rows = [1]
    selector.content.machines.selection_changed.emit([1])
    selector.content.environments.selected_rows = []
    assert "Select an environment." in _refusal(selector)


#: a run ID, as ``new_run_id`` draws it: the UTC time, then random hex
_RUN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")


@pytest.fixture
def preview_app(records: RunRecordTable, machine: Machine, tmp_path: Path) -> Iterator[App]:
    """Return an app whose main view holds the views before a run, its inputs in ``study/``."""
    study = tmp_path / "study"
    study.mkdir()
    app = App(records, machine, ChoiceMainView(), case=study)
    yield app
    for task in app.jobs.checks.values():
        task.cancel()
    app.main_view.jobs.wait(DEADLINE_S)


def test_the_preview_shows_the_run_sh_that_the_run_gets_but_its_id(preview_app: App) -> None:
    """Nothing is sent before "Run"; the run that starts then differs only by its ID."""
    assert isinstance(preview_app.main_view, ChoiceMainView)
    preview = preview_app.main_view.preview
    wanted = request("--steps", "1", input_folder=LocalPath(str(preview_app.case)))
    clicked: list[RunRequest] = []
    preview.run_clicked.connect(clicked.append)

    preview.preview(wanted, preview_app.jobs.provider("server"))

    assert preview.content.notice.text == (
        "run.sh on server. The run's ID and its folder are drawn again when it starts."
    )
    shown = preview.content.script.text
    workspace = Path(preview_app.machine.workspace.as_posix())
    assert list(workspace.iterdir()) == []
    preview.accept()
    assert clicked == [wanted]
    run_id = preview_app.run("--steps", "1")
    drawn = _RUN_ID.findall(shown)
    assert drawn
    assert drawn[0] != run_id
    assert shown.replace(drawn[0], run_id) == (preview_app.folder(run_id) / "run.sh").read_text()


def test_the_preview_of_a_request_that_the_machine_refuses_says_why_and_can_t_run(
    preview_app: App,
) -> None:
    """A request for an environment that the machine lacks shows the refusal, and no script."""
    assert isinstance(preview_app.main_view, ChoiceMainView)
    preview = preview_app.main_view.preview
    clicked: list[RunRequest] = []
    preview.run_clicked.connect(clicked.append)

    preview.preview(
        attrs.evolve(request(), environment="missing"), preview_app.jobs.provider("server")
    )

    assert preview.content.notice.text.startswith(
        "This run can't start: The environment missing isn't defined on the machine server."
    )
    assert preview.content.script.text == ""
    assert not preview.is_accept_enabled
    preview.accept()
    assert preview.log_view.log_message == "- The machine refuses this run."
    assert clicked == []

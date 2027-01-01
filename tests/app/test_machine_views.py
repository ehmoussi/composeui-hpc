"""The Machines screen edits machines by the rules of their runs; Test connection shows each step.

They run in a main view that no toolkit shows, wired as an app wires them: ``machines.json`` in
a temporary folder, the records of the test, and a machine on this computer or over the fake
``ssh``, which runs the fake solver for real.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional, Union

import attrs
import pytest
from composeui.core.jobs import JobCanceledError
from composeui.core.study import new_study, open_study, save_study
from composeui.core.view import (
    FormComboBoxView,
    FormInputView,
    FormTextAreaView,
    InputView,
    LabelView,
    TextRole,
    UploadedFile,
)

from composeui_hpc.app.records import note_launch
from composeui_hpc.app.views.connection import CheckView
from composeui_hpc.app.views.machines import MachineRow
from composeui_hpc.runner.check import CheckFailed, CheckStep, CheckSucceeded
from composeui_hpc.runner.cores import format_cores
from composeui_hpc.runner.hooks import ExtraCheck, HelpLine, Message
from composeui_hpc.runner.inputs import study_text
from composeui_hpc.runner.machines import export_machine, load_machines, save_machines
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    WSL,
    Attempt,
    Command,
    Environment,
    ExecutionState,
    Local,
    LocalPath,
    Machine,
    MachineKind,
    Resources,
    Run,
    RunRef,
    RunState,
    Slurm,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.transport import SSHTransport
from composeui_hpc.runner.transport.errors import ConnectionFailedError, SSHErrorKind
from composeui_hpc.testing import FakeSSH
from tests.app.machines import MachinesApp
from tests.app.runs import DEADLINE_S, GATE, SOLVER, App, end_jobs, request
from tests.conftest import remote_path

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from composeui.core.jobs import Job
    from composeui.core.view import MainView

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.app.views import MachinesScreen, TestConnection
    from composeui_hpc.app.views.kept import KeptInputsDialog
    from composeui_hpc.app.views.machines import EnvironmentsTab

pytestmark = [
    pytest.mark.skipif(
        sys.platform != "linux", reason="run.sh and Test connection need Linux, its tools and /proc"
    ),
    pytest.mark.parametrize("machine", ["ssh"], indirect=True),
]

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
_MB = 1024 * 1024
VERSION_PROBE = Command(sys.executable, (str(SOLVER), "--version"))


class Hooks:
    """The example's hooks: the fake solver's version, and the app's own checks given."""

    caps_memory = True

    def __init__(
        self, probe: Optional[Command] = VERSION_PROBE, checks: Sequence[ExtraCheck] = ()
    ) -> None:
        """Give ``probe`` as the version probe of each environment, and ``checks``."""
        self.probe, self.checks = probe, checks

    def version_probe(self, environment: Environment) -> Optional[Command]:
        """Return the probe given."""
        del environment
        return self.probe

    def extra_checks(self, machine: Machine) -> Sequence[ExtraCheck]:
        """Return the checks given."""
        del machine
        return self.checks


@pytest.fixture
def server(machine: Machine, on_path: Callable[[str, str], None]) -> Machine:
    """Return the machine over the fake ``ssh``, ready: its environment in a folder that exists.

    ``systemd-run`` works on it: the real one would depend on this computer's session.
    """
    on_path("systemd-run", "exit 0\n")
    Path(machine.workspace.as_posix()).chmod(0o700)  # no warning: others can't open it
    environment = attrs.evolve(machine.environments[0], path=machine.tmpdir)
    return attrs.evolve(machine, environments=(environment,))


@pytest.fixture
def local(tmp_path: Path) -> Machine:
    """Return the app's local machine, which ``machines.json`` never holds."""
    return Machine(
        name="local",
        kind=Local(),
        workspace=remote_path(tmp_path / "local"),
        tmpdir=remote_path(tmp_path),
    )


@pytest.fixture
def machines_app(
    records: RunRecordTable, server: Machine, local: Machine, tmp_path: Path
) -> Iterator[MachinesApp]:
    """Return the app, with ``server`` in its ``machines.json``; stop its tasks after the test."""
    path = tmp_path / "config" / "machines.json"
    path.parent.mkdir()
    save_machines(path, local, [server])
    app = MachinesApp(records, path, local, Hooks())
    yield app
    end_jobs(app.main_view)


def _select(screen: MachinesScreen, name: str) -> None:
    screen.machines.selected_ids = [name]
    screen.machines.selection_changed.emit([name])


def _test(app: MachinesApp) -> TestConnection:
    """Wait until the test that runs has ended, and return the view."""
    connection = app.screen.connection
    app.wait(lambda: not connection.task.is_running)
    return connection


def _views(connection: TestConnection) -> dict[CheckStep, CheckView]:
    return {
        item.step: view
        for item, view in zip(connection.steps.items, connection.steps.item_views)
        if isinstance(view, CheckView)
    }


# ---------------------------------------------------------------------------------------------
# Test connection


def test_each_step_shows_as_it_passed_and_the_versions_found_are_saved(
    machines_app: MachinesApp,
) -> None:
    """The steps come in order; the version found goes to ``machines.json``, and to the table.

    The machine has no core list: the table shows the cores that the test found after ``all``.
    """
    _select(machines_app.screen, "server")
    machines_app.screen.machine_buttons.test.clicked.emit()

    connection = _test(machines_app)

    # no check of the app's own, nor of a cluster
    others = {CheckStep.extra, CheckStep.scheduler}
    steps = [step for step in CheckStep if step not in others]
    assert [result.step for result in connection.steps.items] == steps
    roles = {view.message.role for view in _views(connection).values()}
    assert roles == {TextRole.SUCCESS}
    # an empty help that shows still takes its spacing in the layout
    assert not any(view.help.is_visible for view in _views(connection).values())
    assert connection.outcome.text.startswith("ready: ")
    assert connection.outcome.text.endswith("dev — fake solver 1.0")
    assert not connection.versions.is_visible  # no version before: none changed
    assert machines_app.machines()[-1].environments[0].version == "fake solver 1.0"
    row = machines_app.screen.machines.rows(1, 2)[0][1]
    assert row[4] == "dev — fake solver 1.0"
    assert row[3] == f"all — {format_cores(sorted(os.sched_getaffinity(0)))}"


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param(SSH(address="other", cores=ALL_CORES), id="address"),
        pytest.param(SSH(address="server", cores=(0,)), id="core list"),
    ],
)
def test_the_cores_found_leave_the_table_once_the_machine_changes(
    machines_app: MachinesApp, server: Machine, local: Machine, kind: SSH
) -> None:
    """Another address may allow other cores; a core list shows alone, as the runs book it."""
    machines_app.screen.connection.start(server, Hooks())
    _test(machines_app)
    assert machines_app.screen.machines.rows(1, 2)[0][1][3].startswith("all — ")

    save_machines(machines_app.path, local, [attrs.evolve(server, kind=kind)])
    machines_app.show()

    assert machines_app.screen.machines.rows(1, 2)[0][1][3] == (
        "all" if kind.cores is ALL_CORES else "0"
    )


def test_cores_given_for_a_machine_with_a_core_list_don_t_show(
    machines_app: MachinesApp, server: Machine, local: Machine
) -> None:
    """The runs book the list itself: the table shows it alone."""
    listed = attrs.evolve(server, kind=SSH(address="server", cores=(0,)))
    save_machines(machines_app.path, local, [listed])
    machines_app.show()

    machines_app.screen.show_cores(listed, (0, 1))

    assert machines_app.screen.machines.rows(1, 2)[0][1][3] == "0"


def test_a_version_that_changed_since_the_last_test_is_shown(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The old version and the new one show, and the new one is saved."""
    environment = attrs.evolve(server.environments[0], version="0.9")
    machine = attrs.evolve(server, environments=(environment,))

    machines_app.screen.connection.start(machine, Hooks())
    connection = _test(machines_app)

    assert connection.versions.is_visible
    assert connection.versions.text.splitlines()[1:] == ["dev: 0.9 → fake solver 1.0"]


def test_an_app_without_a_version_probe_gets_no_version_to_save(
    machines_app: MachinesApp, server: Machine
) -> None:
    """Test connection passes, and the app doesn't write ``machines.json`` for nothing."""
    connection = machines_app.screen.connection
    found: list[dict[str, str]] = []
    connection.versions_found.connect(lambda _name, versions: found.append(versions))

    connection.start(server, Hooks(probe=None))
    _test(machines_app)

    assert connection.outcome.text.startswith("ready: ")
    assert found == []


def test_a_warning_shows_its_help_with_each_command_in_a_field_to_copy(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The workspace that others can open: its message, then its text and its command."""
    workspace = Path(server.workspace.as_posix())
    workspace.chmod(0o755)

    machines_app.screen.connection.start(server, Hooks())
    view = _views(_test(machines_app))[CheckStep.workspace]

    assert view.message.role is TextRole.WARNING
    assert view.help.is_visible
    lines = view.help.item_views
    assert [type(line) for line in lines] == [LabelView, InputView]
    assert isinstance(lines[1], InputView)
    assert lines[1].text == f"chmod 700 {workspace}"


def test_a_failure_ends_the_test_with_its_help_and_output(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The steps stop at the failure; its output shows, and the cores read before it."""
    environment = attrs.evolve(server.environments[0], path=PurePosixPath("/nonexistent/solver"))

    machines_app.screen.connection.start(attrs.evolve(server, environments=(environment,)))
    connection = _test(machines_app)

    assert connection.steps.items[-1].step is CheckStep.environment
    assert connection.outcome.role is TextRole.ERROR
    view = _views(connection)[CheckStep.environment]
    assert view.message.text.startswith("Environment dev: The folder of the environment dev")
    assert [line.text for line in view.help.item_views if isinstance(line, LabelView)]
    assert not view.output.is_visible  # the script says nothing: the folder is missing
    assert not connection.versions.is_visible
    assert machines_app.screen.machines.rows(1, 2)[0][1][3].startswith("all — ")


def test_the_steps_and_the_app_s_check_show_in_the_app_s_language(
    machines_app: MachinesApp,
    server: Machine,
    speak_french: Callable[[MainView, Mapping[str, str]], None],
) -> None:
    """The catalog holds the templates: the values go in their translation, a command stays.

    The language is set before the test starts: each text is written in it.
    """
    Path(server.workspace.as_posix()).chmod(0o755)
    catalog = {
        "{step}: {message}": "{step} : {message}",
        "Login": "Connexion",
        "Logged in to {machine}.": "Connecté à {machine}.",
        "Make the workspace private:": "Rendez l'espace de travail privé :",
        "Check {name}": "Vérification {name}",
        "{program} in {environment}": "{program} dans {environment}",
        "The check {name} failed on {machine}.": "La vérification {name} a échoué sur {machine}.",
        "Install {program}.": "Installez {program}.",
        "Then test again.": "Puis testez à nouveau.",
        "make install": "a command is never translated",
    }
    speak_french(machines_app.main_view, catalog)
    check = ExtraCheck(
        Message("{program} in {environment}", program="solver", environment="dev"),
        Command("false"),
        help=(
            HelpLine(Message("Install {program}.", program="solver")),
            HelpLine("make install", is_command=True),
            HelpLine("Then test again."),
        ),
    )

    machines_app.screen.connection.start(server, Hooks(checks=[check]))
    connection = _test(machines_app)

    views = _views(connection)
    assert views[CheckStep.login].message.text == "Connexion : Connecté à server."
    private, _ = views[CheckStep.workspace].help.item_views
    assert isinstance(private, LabelView)
    assert private.text == "Rendez l'espace de travail privé :"
    failed = "La vérification solver dans dev a échoué sur server."
    assert connection.outcome.text == failed
    extra = views[CheckStep.extra]
    assert extra.message.text == f"Vérification solver dans dev : {failed}"
    texts = [
        line.text for line in extra.help.item_views if isinstance(line, (LabelView, InputView))
    ]
    assert texts == ["Installez solver.", "make install", "Puis testez à nouveau."]


def test_stop_ends_the_test_once_the_step_that_runs_has_ended(
    machines_app: MachinesApp, server: Machine, tmp_path: Path
) -> None:
    """The steps shown stay; no later step runs, and the test says it stopped."""
    gate = tmp_path / GATE
    probe = Command("sh", ("-c", f"while [ ! -e {gate} ]; do sleep 0.05; done; echo 1.0"))
    connection = machines_app.screen.connection
    connection.start(server, Hooks(probe))
    machines_app.wait(lambda: any(r.step is CheckStep.tmpdir for r in connection.steps.items))

    connection.stop()
    gate.touch()
    _test(machines_app)

    assert connection.outcome.text == "Test stopped."
    assert connection.steps.items[-1].step is not CheckStep.ready


def test_a_machine_this_version_can_t_reach_says_so(machines_app: MachinesApp) -> None:
    """A WSL machine can't be tested yet: the test says why, and shows no step."""
    machine = Machine(
        name="ubuntu",
        kind=WSL(address="Ubuntu-24.04", cores=ALL_CORES),
        workspace=PurePosixPath("/home/user/my-app"),
        tmpdir=PurePosixPath("/tmp"),  # noqa: S108 (a folder of the machine)
    )

    machines_app.screen.connection.start(machine)
    connection = _test(machines_app)

    assert connection.outcome.role is TextRole.ERROR
    assert "WSL machine" in connection.outcome.text
    assert connection.steps.items == []


# ---------------------------------------------------------------------------------------------
# The machines


def test_the_actions_on_a_machine_follow_its_kind_and_its_runs(
    machines_app: MachinesApp, server: Machine, local: Machine
) -> None:
    """The local machine is never exported or removed; a machine with runs can't be removed."""
    ubuntu = attrs.evolve(server, name="ubuntu", kind=WSL(address="Ubuntu", cores=ALL_CORES))
    screen = machines_app.screen
    screen.show([local, server, ubuntu], {"server": ["run-1"]})
    buttons = screen.machine_buttons
    enabled: dict[str, tuple[bool, ...]] = {}

    for name in ("local", "server", "ubuntu"):
        _select(screen, name)
        enabled[name] = tuple(
            button.is_enabled
            for button in (buttons.edit, buttons.test, buttons.export, buttons.remove)
        )
    screen.show([local, server, ubuntu])

    assert enabled == {
        "local": (True, True, False, False),
        "server": (True, True, True, False),
        "ubuntu": (False, True, True, True),
    }
    assert buttons.remove.is_enabled  # its runs ended


def test_a_late_click_on_edit_or_test_does_nothing(
    machines_app: MachinesApp, server: Machine, local: Machine
) -> None:
    """The web can still show a button enabled after the selection changed."""
    ubuntu = attrs.evolve(server, name="ubuntu", kind=WSL(address="Ubuntu", cores=ALL_CORES))
    screen = machines_app.screen
    screen.show([local, server, ubuntu])
    _select(screen, "ubuntu")  # this version can't edit it
    screen.machine_buttons.edit.clicked.emit()
    assert not screen.editor.is_visible

    screen.machines.selected_ids = []
    screen.machines.selection_changed.emit([])
    screen.machine_buttons.edit.clicked.emit()
    screen.machine_buttons.test.clicked.emit()

    assert not screen.editor.is_visible
    assert machines_app.screen.connection.machine is None


def _fill(screen: MachinesScreen, **texts: str) -> None:
    form = screen.editor.form
    for name, text in texts.items():
        _type(getattr(form, name), text)


def _type(row: Union[FormInputView, FormTextAreaView], text: str) -> None:
    """Type ``text`` in ``row``, as the user does."""
    row.text = text
    row.text_edited.emit(text)


def _select_environment(environments: EnvironmentsTab, row: int) -> None:
    """Select the environment of ``row``, as the user does."""
    environments.table.selected_rows = [row]
    environments.table.selection_changed.emit([row])


def test_a_machine_added_is_saved_then_tested(
    machines_app: MachinesApp, server: Machine, local: Machine
) -> None:
    """The form makes an SSH machine; the app saves it, then Test connection starts on it."""
    screen = machines_app.screen
    screen.machine_buttons.add.clicked.emit()
    _fill(
        screen,
        name="cluster",
        address="server",
        workspace=server.workspace.as_posix(),
        cores="0",
        memory_cgroup=" /sys/fs/cgroup/runs ",
    )
    environments = screen.editor.form.environments
    environments.buttons.add.clicked.emit()
    environments.table.edit_cell(0, 0, "dev")
    environments.table.edit_cell(0, 1, server.tmpdir.as_posix())
    _type(environments.setup_form.setup, "export A=1\n\nexport B=2")

    screen.editor.accept()

    assert not screen.editor.is_visible
    cluster = load_machines(machines_app.path, local)[-1]
    assert cluster == Machine(
        name="cluster",
        kind=SSH(address="server", cores=(0,)),
        workspace=server.workspace,
        tmpdir=PurePosixPath("/tmp"),  # noqa: S108 (a folder of the machine)
        environments=(
            Environment(name="dev", path=server.tmpdir, setup=("export A=1", "export B=2")),
        ),
        memory_cgroup=PurePosixPath("/sys/fs/cgroup/runs"),
    )
    assert machines_app.screen.connection.machine == cluster
    _test(machines_app)
    _select(screen, "cluster")
    screen.machine_buttons.edit.clicked.emit()
    assert screen.editor.form.memory_cgroup.text == "/sys/fs/cgroup/runs"


_BROKEN = [
    pytest.param({"name": ""}, "Required.", id="no-name"),
    pytest.param({"workspace": ""}, "Required.", id="no-workspace"),
    pytest.param({"workspace": "scratch"}, "starts with /", id="relative-workspace"),
    pytest.param({"cores": "3-1"}, "3-1", id="cores"),
    pytest.param({"memory_cgroup": "runs"}, "starts with /", id="relative-memory-cgroup"),
    pytest.param({"name": "local"}, "Another machine is named local.", id="name-taken"),
]


@pytest.mark.parametrize(("texts", "message"), _BROKEN)
def test_the_dialog_keeps_a_machine_that_breaks_a_rule(
    machines_app: MachinesApp, texts: dict[str, str], message: str
) -> None:
    """OK leaves the dialog open, with why, and saves nothing."""
    screen = machines_app.screen
    screen.machine_buttons.add.clicked.emit()
    _fill(screen, name="cluster", address="server", workspace="/w", cores="all")
    _fill(screen, **texts)

    screen.editor.accept()

    assert screen.editor.is_visible
    form = screen.editor.form
    messages = [
        form.name.log_message,
        form.workspace.log_message,
        form.cores.log_message,
        form.memory_cgroup.log_message,
    ]
    messages.append(screen.editor.log_view.log_message)
    assert any(message in text for text in messages)
    assert len(machines_app.machines()) == 2


@pytest.mark.parametrize("name", ["server", "local"])
def test_a_machine_edited_after_a_refused_one_opens_without_its_errors(
    machines_app: MachinesApp, name: str
) -> None:
    """The errors of the last opening go with its values, and Save is possible.

    The local machine has no address, and its field is locked: the user couldn't correct it.
    """
    screen = machines_app.screen
    editor, form = screen.editor, screen.editor.form
    screen.machine_buttons.add.clicked.emit()
    _fill(screen, cores="")
    editor.accept()
    assert form.address.log_message == "Required."
    editor.reject()

    _select(screen, name)
    screen.machine_buttons.edit.clicked.emit()

    rows = (form.name, form.address, form.workspace, form.cores)
    assert [row.log_message for row in rows] == [""] * 4
    assert editor.can_accept


@pytest.mark.parametrize(
    ("names", "message"),
    [(["", ""], "needs a name"), (["dev", "dev"], "Two environments are named dev.")],
)
def test_the_dialog_keeps_environments_that_break_a_rule(
    machines_app: MachinesApp, names: list[str], message: str
) -> None:
    """Each environment needs its own name and a folder that starts with /."""
    screen = machines_app.screen
    _select(screen, "server")
    screen.machine_buttons.edit.clicked.emit()
    environments = screen.editor.form.environments
    environments.buttons.add.clicked.emit()
    for row, name in enumerate(names):
        environments.table.edit_cell(row, 0, name)

    screen.editor.accept()

    assert screen.editor.is_visible
    assert message in screen.editor.log_view.log_message


def test_an_environment_with_a_relative_folder_is_refused(machines_app: MachinesApp) -> None:
    """A folder of the machine starts with /."""
    screen = machines_app.screen
    _select(screen, "server")
    screen.machine_buttons.edit.clicked.emit()
    screen.editor.form.environments.table.edit_cell(0, 1, "opt/solver")

    screen.editor.accept()

    assert "The folder of the environment dev starts with /." in screen.editor.log_view.log_message


def _add_an_empty_environment(screen: MachinesScreen) -> EnvironmentsTab:
    """Open the dialog on a new machine, complete but for an environment's empty row."""
    screen.machine_buttons.add.clicked.emit()
    _fill(screen, name="cluster", address="server", workspace="/w", cores="all")
    environments = screen.editor.form.environments
    environments.buttons.add.clicked.emit()
    return environments


def test_an_environment_corrected_after_a_refused_save_lets_the_machine_be_saved(
    machines_app: MachinesApp,
) -> None:
    """The message follows each edit of the row, and goes with the last mistake."""
    editor = machines_app.screen.editor
    environments = _add_an_empty_environment(machines_app.screen)
    editor.accept()
    assert "needs a name" in editor.log_view.log_message
    assert not editor.can_accept

    environments.table.edit_cell(0, 0, "dev")
    assert "The folder of the environment dev starts with /." in editor.log_view.log_message
    environments.table.edit_cell(0, 1, "/opt/dev")

    assert editor.log_view.log_message == ""
    assert editor.can_accept
    editor.accept()
    assert machines_app.machines()[-1].environments == (
        Environment(name="dev", path=PurePosixPath("/opt/dev")),
    )


def test_an_environment_removed_after_a_refused_save_lets_the_machine_be_saved(
    machines_app: MachinesApp,
) -> None:
    """The message goes with the row at fault; a row added next shows none until Save."""
    editor = machines_app.screen.editor
    environments = _add_an_empty_environment(machines_app.screen)
    editor.accept()
    assert not editor.can_accept

    environments.buttons.remove.clicked.emit()
    assert editor.log_view.log_message == ""
    assert editor.can_accept

    environments.buttons.add.clicked.emit()
    assert editor.log_view.log_message == ""
    assert editor.can_accept


def test_an_environment_being_filled_in_shows_no_error_before_save(
    machines_app: MachinesApp,
) -> None:
    """Neither its edits nor the machine's name judge it, even while that name is refused."""
    editor = machines_app.screen.editor
    environments = _add_an_empty_environment(machines_app.screen)
    assert editor.can_accept
    environments.table.edit_cell(0, 0, "dev")
    assert editor.can_accept
    _fill(machines_app.screen, name="cluster-2")
    assert editor.can_accept
    assert editor.log_view.log_message == ""

    _fill(machines_app.screen, name="local")
    environments.buttons.add.clicked.emit()

    assert editor.log_view.log_message == "- Another machine is named local."


def test_the_dialog_opened_again_after_a_refused_save_shows_no_earlier_error(
    machines_app: MachinesApp,
) -> None:
    """The errors of the dialog closed, a name taken and an environment, go with it."""
    editor = machines_app.screen.editor
    _add_an_empty_environment(machines_app.screen)
    _fill(machines_app.screen, name="local")
    editor.accept()
    assert "Another machine is named local." in editor.log_view.log_message
    assert "needs a name" in editor.log_view.log_message
    editor.reject()

    _select(machines_app.screen, "server")
    machines_app.screen.machine_buttons.edit.clicked.emit()

    assert editor.log_view.log_message == ""
    assert not editor.has_failing_check


def test_an_edited_environment_keeps_its_version_until_its_folder_changes(
    machines_app: MachinesApp, server: Machine, local: Machine
) -> None:
    """New setup lines keep the version; a new folder drops it; Remove takes one away."""
    stable = Environment(name="stable", path=PurePosixPath("/opt/stable"), version="18.1")
    dev = attrs.evolve(server.environments[0], version="17.0")
    save_machines(machines_app.path, local, [attrs.evolve(server, environments=(dev, stable))])
    machines_app.show()
    screen = machines_app.screen
    _select(screen, "server")
    screen.machine_buttons.edit.clicked.emit()
    environments = screen.editor.form.environments
    setup = environments.setup_form.setup
    _type(setup, "module load solver")
    _select_environment(environments, 1)
    assert setup.text == ""  # the setup lines of the row selected
    environments.table.edit_cell(1, 1, "/opt/stable-2")
    environments.buttons.add.clicked.emit()
    assert environments.table.selected_rows == [2]

    environments.buttons.remove.clicked.emit()
    _select_environment(environments, 0)
    assert setup.text == "module load solver"
    screen.editor.accept()

    assert machines_app.machines()[-1].environments == (
        attrs.evolve(dev, setup=("module load solver",)),
        Environment(name="stable", path=PurePosixPath("/opt/stable-2")),
    )


def test_the_local_machine_s_workspace_cores_and_environments_are_edited(
    machines_app: MachinesApp, local: Machine, tmp_path: Path
) -> None:
    """The fields that the app gives are locked; the edit is saved over the app's machine.

    An environment that the app gives can't be removed: the dialog stays open and says why.
    """
    found = Environment(name="18.1", path=PurePosixPath("/opt/18.1"))
    machines_app.local = attrs.evolve(local, environments=(found,))
    machines_app.show()
    screen = machines_app.screen
    _select(screen, "local")
    screen.machine_buttons.edit.clicked.emit()
    form = screen.editor.form
    assert "only its workspace, its cores and its environments can change" in screen.editor.text
    fixed = (form.name, form.address, form.tmpdir, form.memory_cgroup, form.compress)
    assert [row.is_enabled for row in fixed] == [False] * 5
    assert form.workspace.is_enabled
    workspace = remote_path(tmp_path / "data")
    _fill(screen, workspace=workspace.as_posix(), cores="0")
    environments = form.environments
    environments.buttons.add.clicked.emit()
    environments.table.edit_cell(1, 0, "dev")
    environments.table.edit_cell(1, 1, "/home/user/dev")

    screen.editor.accept()

    assert not screen.editor.is_visible
    dev = Environment(name="dev", path=PurePosixPath("/home/user/dev"))
    assert machines_app.machines()[0] == attrs.evolve(
        local, kind=Local(cores=(0,)), workspace=workspace, environments=(found, dev)
    )

    _select(screen, "local")
    screen.machine_buttons.edit.clicked.emit()
    _select_environment(environments, 0)
    environments.buttons.remove.clicked.emit()
    screen.editor.accept()

    assert screen.editor.is_visible
    assert "The app gives the environments 18.1" in screen.editor.log_view.log_message
    assert machines_app.machines()[0].environments == (found, dev)
    screen.editor.reject()

    _select(screen, "server")
    screen.machine_buttons.edit.clicked.emit()
    assert form.name.is_enabled
    assert form.tmpdir.is_enabled
    assert screen.editor.text == ""


def test_the_dialog_shows_and_saves_the_limit_of_the_inputs_kept(
    machines_app: MachinesApp,
) -> None:
    """The user sets 0 for clients' data, and reads the limit again later."""
    screen = machines_app.screen
    size = screen.editor.form.tabs.transfers.form.keep_inputs_gb
    for before, after in ((10, 0), (0, 3)):
        _select(screen, "server")
        screen.machine_buttons.edit.clicked.emit()
        assert size.value == before
        size.value = after
        screen.editor.accept()

    server = next(one for one in machines_app.machines() if one.name == "server")
    assert server.keep_inputs_gb == 3


def test_the_units_of_the_transfer_sizes_follow_the_app_s_language(
    machines_app: MachinesApp, speak_french: Callable[[MainView, Mapping[str, str]], None]
) -> None:
    """The app's catalog translates the units of the dialog's size fields."""
    form = machines_app.screen.editor.form.tabs.transfers.form
    sizes = (
        form.send_confirm_mb,
        form.retrieve_choose_mb,
        form.workspace_warn_gb,
        form.keep_inputs_gb,
    )
    assert [size.unit for size in sizes] == ["MB", "MB", "GB", "GB"]

    speak_french(machines_app.main_view, {"MB": "Mo", "GB": "Go"})

    assert [size.unit for size in sizes] == ["Mo", "Mo", "Go", "Go"]


def test_the_local_machine_s_folders_may_start_with_a_drive(
    machines_app: MachinesApp, local: Machine
) -> None:
    """On Windows, the app writes this computer's folders as ``C:/...``; a server's start with /.

    The locked temporary folder isn't checked: the app gives it.
    """
    windows = attrs.evolve(
        local,
        tmpdir=PurePosixPath("C:/Users/me/app/tmp"),
        environments=(Environment(name="18.1", path=PurePosixPath("C:/solvers/18.1")),),
    )
    machines_app.local = windows
    machines_app.show()
    screen = machines_app.screen
    _select(screen, "local")
    screen.machine_buttons.edit.clicked.emit()
    _fill(screen, workspace="D:/data/workspace")

    screen.editor.accept()

    assert not screen.editor.is_visible
    assert machines_app.machines()[0].workspace == PurePosixPath("D:/data/workspace")
    _select(screen, "server")
    screen.machine_buttons.edit.clicked.emit()
    _fill(screen, workspace="D:/data/workspace")
    screen.editor.accept()
    assert screen.editor.is_visible
    assert screen.editor.form.workspace.log_message == "A folder on the machine starts with /."


def test_once_every_environment_is_removed_none_is_selected(
    machines_app: MachinesApp,
) -> None:
    """Without a row, the setup lines and Remove are off, and a late click changes nothing."""
    screen = machines_app.screen
    _select(screen, "server")
    screen.machine_buttons.edit.clicked.emit()
    environments = screen.editor.form.environments
    setup = environments.setup_form.setup

    environments.buttons.remove.clicked.emit()

    assert environments.table.rows == []
    assert not setup.is_enabled
    assert not environments.buttons.remove.is_enabled
    environments.buttons.remove.clicked.emit()  # a click from a button not yet disabled
    _type(setup, "module load solver")
    screen.editor.accept()
    assert machines_app.machines()[-1].environments == ()


def _record_run(app: App) -> str:
    """Start a run of the fake solver, held by its gate: it holds its machine."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    return run_id


def test_an_edit_of_a_machine_with_runs_locks_the_fields_that_find_them(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """The dialog names the runs; its other settings change, and the app saves them."""
    runs = App(records, server)
    run_id = _record_run(runs)
    machines_app.show()
    screen = machines_app.screen
    _select(screen, "server")

    screen.machine_buttons.edit.clicked.emit()
    form = screen.editor.form
    locked = [row.is_enabled for row in (form.name, form.address, form.workspace, form.cores)]
    _fill(screen, cores="0")
    screen.editor.accept()

    assert locked == [False, False, False, True]
    assert run_id in screen.editor.text
    assert machines_app.machines()[-1].kind == SSH(address="server", cores=(0,))
    (runs.folder(run_id) / GATE).touch()
    runs.wait_for(run_id, ExecutionState.completed)


def test_a_run_that_starts_while_the_dialog_is_open_makes_the_app_refuse(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """The fields were open: the app checks the runs again, and the dialog shows its refusal."""
    screen = machines_app.screen
    _select(screen, "server")
    screen.machine_buttons.edit.clicked.emit()
    runs = App(records, server)
    run_id = _record_run(runs)
    _fill(screen, workspace="/scratch/other")

    screen.editor.accept()

    assert screen.editor.is_visible
    assert "The workspace of the machine 'server' can't change" in (
        screen.editor.log_view.log_message
    )
    assert machines_app.machines()[-1] == server
    (runs.folder(run_id) / GATE).touch()
    runs.wait_for(run_id, ExecutionState.completed)


def test_a_machine_removed_once_the_user_confirms_leaves_the_file(
    machines_app: MachinesApp, local: Machine
) -> None:
    """The confirmation names the machine; its runs stay on it."""
    screen = machines_app.screen
    _select(screen, "server")

    screen.machine_buttons.remove.clicked.emit()
    assert screen.confirm.is_visible
    assert screen.confirm.title == "Remove server?"
    screen.confirm.accept()

    assert machines_app.machines() == (local,)
    assert screen.selected_machine is None


def test_a_removal_that_the_runs_forbid_is_refused_with_why(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """A run started since the screen showed the machine: the app refuses, and says why."""
    screen = machines_app.screen
    _select(screen, "server")
    runs = App(records, server)
    run_id = _record_run(runs)

    screen.machine_buttons.remove.clicked.emit()
    screen.confirm.accept()

    assert screen.notice.is_visible
    assert "can't be removed" in screen.notice.text
    assert machines_app.machines()[-1] == server
    assert not screen.machine_buttons.remove.is_enabled
    screen.machine_buttons.remove.clicked.emit()  # a click from a button shown before
    assert not screen.confirm.is_visible
    (runs.folder(run_id) / GATE).touch()
    runs.wait_for(run_id, ExecutionState.completed)


def test_an_export_gives_the_shared_settings(machines_app: MachinesApp, server: Machine) -> None:
    """The file holds what ``export_machine`` writes, named after the machine.

    A click from a button shown before the selection went gives no file.
    """
    screen = machines_app.screen
    screen.machine_buttons.export.clicked.emit()
    assert machines_app.main_view.downloads == []
    assert "Select the machine to export." in machines_app.main_view.notification.message
    _select(screen, "server")

    screen.machine_buttons.export.clicked.emit()

    (file,) = machines_app.main_view.downloads
    assert file.filename == "server.json"
    assert file.content == export_machine(server).encode()


def test_an_import_opens_the_dialog_for_the_personal_settings(
    machines_app: MachinesApp, server: Machine, tmp_path: Path
) -> None:
    """The shared settings fill the form; the user name, workspace and cores stay to fill in."""
    shared = attrs.evolve(server, name="cluster", kind=SSH("me@cluster", cores=(0, 1)))
    path = tmp_path / "cluster.json"
    path.write_text(export_machine(shared))
    screen = machines_app.screen

    screen.machine_buttons.import_.uploaded.emit(
        UploadedFile(name="cluster.json", size=0, media_type="", path=path, is_temporary=False)
    )

    form = screen.editor.form
    assert screen.editor.is_visible
    assert (form.name.text, form.address.text) == ("cluster", "cluster")
    assert (form.workspace.text, form.cores.text) == ("", "")
    assert "user name" in screen.editor.text


def test_a_file_that_isn_t_a_machine_isn_t_imported(
    machines_app: MachinesApp, tmp_path: Path
) -> None:
    """The screen says why, and opens no dialog."""
    path = tmp_path / "notes.json"
    path.write_text("[1, 2]")
    screen = machines_app.screen

    screen.machine_buttons.import_.uploaded.emit(
        UploadedFile(name="notes.json", size=0, media_type="", path=path, is_temporary=False)
    )

    assert not screen.editor.is_visible
    assert screen.notice.text.startswith("notes.json can't be imported: ")


# ---------------------------------------------------------------------------------------------
# The runs stored on a machine


def _stored(app: MachinesApp, name: str = "server") -> list[list[str]]:
    """Select the machine, wait for its runs; return each row's folder, run, execution, problem."""
    screen = app.screen
    if screen.selected_machine is None or screen.selected_machine.name != name:
        _select(screen, name)
    else:
        screen.refresh()
    app.wait(lambda: not screen.reading.is_running)
    return [[cells[0], cells[1], cells[5], cells[8]] for _, cells in screen.stored.rows(0, 100)]


def _select_runs(screen: MachinesScreen, *folders: str) -> None:
    screen.stored.selected_ids = list(folders)
    screen.stored.selection_changed.emit(list(folders))


def test_the_runs_show_by_folder_with_those_that_can_t_be_read(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """A folder of a newer version, or not made by the app, shows at its place, with why."""
    runs = App(records, server)
    run_id = runs.run("--steps", "1")
    runs.wait_for(run_id, ExecutionState.completed)
    workspace = Path(server.workspace.as_posix())
    (workspace / "20200101-000000-00000000").mkdir()

    rows = _stored(machines_app)

    assert rows[0][:3] == ["20200101-000000-00000000", "", ""]
    assert "no request.json" in rows[0][3]
    assert rows[1] == [run_id, run_id, "Completed", ""]
    screen = machines_app.screen
    assert screen.stored_title.text == "Runs on server"
    assert not screen.stored_notice.is_visible


def test_a_stored_run_says_why_it_can_t_start_yet_while_its_folder_says_that_it_waits(
    machines_app: MachinesApp, other_records: RunRecordTable, server: Machine
) -> None:
    """The records say why for their runs, also that nothing does, and the folder for the others.

    A run started since, by its folder, shows its state.

    The row follows the records at the next ``show``, without another read of the machine.
    """
    # records that no service checks: only the test launches their runs
    machines_app.records = records = other_records
    provider = PlainProvider(server, SSHTransport("server"), computer="laptop")
    now = datetime.now(timezone.utc)
    attempts: dict[str, Attempt] = {}
    for run_id in ("r1", "r2", "r3", "r4"):
        asked = request("--steps", "1")
        attempt = Attempt(run_id=run_id, number=1, request=asked, folder=server.workspace / run_id)
        attempts[run_id] = attempt
        provider.send(attempt)
        if run_id != "r4":
            records.add(Run(id=run_id, request=asked, computer="laptop"), attempt, now)
            records.observe(attempt, RunState(ExecutionState.waiting_for_cores, now))
    for run_id in ("r1", "r3"):
        note_launch(records, attempts[run_id], "The disk is full.")
    provider.launch(attempts["r3"])
    ref = RunRef("server", attempts["r3"].folder)
    provider.wait(ref, poll=0.05, timeout=DEADLINE_S)
    text = "setsid is missing.".ljust(1024)
    for run_id in ("r2", "r4"):
        (Path(attempts[run_id].folder.as_posix()) / "cannot_start").write_text(text)
    machines_app.show()

    assert _stored(machines_app) == [
        ["r1", "r1", "Can't start yet", "The disk is full."],
        ["r2", "r2", "Waiting for cores", ""],
        ["r3", "r3", "Completed", ""],
        ["r4", "r4", "Can't start yet", "setsid is missing."],
    ]

    note_launch(records, attempts["r1"], None)
    note_launch(records, attempts["r2"], "The disk is full.")
    machines_app.show()

    rows = machines_app.screen.stored.rows(0, 2)
    assert [[cells[5], cells[8]] for _, cells in rows] == [
        ["Waiting for cores", ""],
        ["Can't start yet", "The disk is full."],
    ]


def test_the_actions_on_the_runs_follow_who_holds_them(
    machines_app: MachinesApp,
    records: RunRecordTable,
    other_records: RunRecordTable,
    server: Machine,
) -> None:
    """The computer removes its own ended runs, and takes over the others.

    Nothing acts on a folder that can't be read, nor on a run that goes on.
    """
    mine = App(records, server)
    ended, going_on = mine.run("--steps", "1"), mine.run("--wait-for", f"../{GATE}")
    mine.wait_for(ended, ExecutionState.completed)
    mine.wait_for(going_on, ExecutionState.running)
    desktop = App(other_records, server, computer="desktop")
    theirs = desktop.run("--steps", "1")
    desktop.wait_for(theirs, ExecutionState.completed)
    (Path(server.workspace.as_posix()) / "unreadable").mkdir()
    machines_app.show()
    _stored(machines_app)
    screen = machines_app.screen
    buttons = screen.stored_buttons
    enabled: dict[str, tuple[bool, bool]] = {}

    none: list[str] = []
    for folders in ([ended], [going_on], [theirs], ["unreadable"], [ended, theirs], none):
        _select_runs(screen, *folders)
        enabled[",".join(folders)] = (buttons.remove.is_enabled, buttons.take_over.is_enabled)

    assert enabled == {
        ended: (True, False),
        going_on: (False, False),
        theirs: (False, True),
        "unreadable": (False, False),
        f"{ended},{theirs}": (False, False),
        "": (False, False),
    }
    # an app that doesn't say which runs it follows
    screen.show(machines_app.machines())
    _select_runs(screen, ended)
    assert (buttons.remove.is_enabled, buttons.take_over.is_enabled) == (True, False)
    for folders in (none, [going_on]):
        _select_runs(screen, *folders)
        for click in (buttons.remove.clicked, buttons.take_over.clicked):
            click.emit()  # clicks from buttons shown before the last change, as on the web
    assert not screen.confirm.is_visible
    assert machines_app.study == []
    (mine.folder(going_on) / GATE).touch()
    mine.wait_for(going_on, ExecutionState.completed)


def test_a_run_that_another_app_of_this_computer_took_over_can_only_be_taken_back(
    machines_app: MachinesApp,
    records: RunRecordTable,
    other_records: RunRecordTable,
    server: Machine,
) -> None:
    """The computer holds it, for the other app: the row says so."""
    mine = App(records, server)
    run_id = mine.run("--steps", "1")
    mine.wait_for(run_id, ExecutionState.completed)
    App(other_records, server).jobs.provider("server").take_over(records.get(run_id).ref)
    machines_app.show()

    ((_, _, _, problem),) = _stored(machines_app)
    _select_runs(machines_app.screen, run_id)

    assert problem == "Another app on this computer took the run over."
    buttons = machines_app.screen.stored_buttons
    assert (buttons.remove.is_enabled, buttons.take_over.is_enabled) == (False, True)


def test_runs_removed_once_the_user_confirms_leave_the_table(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """The table reads the machine again once the removal is over."""
    runs = App(records, server)
    run_id = runs.run("--steps", "1")
    runs.wait_for(run_id, ExecutionState.completed)
    _stored(machines_app)
    screen = machines_app.screen
    _select_runs(screen, run_id)

    screen.stored_buttons.remove.clicked.emit()
    assert screen.confirm.title == "Remove 1 runs from server?"
    screen.confirm.accept()
    machines_app.wait(lambda: records.get(run_id).transfer is TransferState.removed)

    assert _stored(machines_app) == []
    assert screen.stored_notice.text == "No run on this machine."


def _ended_run(records: RunRecordTable, server: Machine) -> tuple[App, str]:
    runs = App(records, server)
    run_id = runs.run("--steps", "1")
    runs.wait_for(run_id, ExecutionState.completed)
    return runs, run_id


def _shown_runs(app: MachinesApp) -> list[str]:
    return [cells[0] for _, cells in app.screen.stored.rows(0, 100)]


def test_a_run_that_starts_shows_without_refresh(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """The list was read before the run: it would say that the machine has none."""
    assert _stored(machines_app) == []
    _, run_id = _ended_run(records, server)

    machines_app.show()
    machines_app.wait(lambda: not machines_app.screen.reading.is_running)

    assert _shown_runs(machines_app) == [run_id]
    machines_app.show()  # nothing changed since
    assert not machines_app.screen.reading.is_running


def test_a_run_that_the_list_misses_is_looked_for_at_the_next_change(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """A run is recorded before its folder is on the machine: the first read misses it."""
    _, run_id = _ended_run(records, server)
    machines_app.show()
    folder = Path(records.get(run_id).ref.folder.as_posix())
    hidden = folder.rename(folder.with_name(".not-there-yet"))
    assert _stored(machines_app) == []
    hidden.rename(folder)

    machines_app.show()
    machines_app.wait(lambda: not machines_app.screen.reading.is_running)

    assert _shown_runs(machines_app) == [run_id]


def test_a_run_let_go_during_a_read_is_read_again(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """Its folder may be going as it is read: what that read says of it doesn't show."""
    _, run_id = _ended_run(records, server)
    machines_app.show()
    screen = machines_app.screen
    assert len(_stored(machines_app)) == 1
    shown: list[list[str]] = []
    screen.reading.finished.connect(lambda _stored: shown.append(_shown_runs(machines_app)))

    screen.refresh()
    records.set_transfer(
        records.get(run_id).attempt, TransferState.taken_over, datetime.now(timezone.utc)
    )
    machines_app.show()
    machines_app.wait(lambda: len(shown) == 2)

    assert shown == [[], [run_id]]  # taken over: its folder is still there


def test_a_machine_that_doesn_t_answer_isn_t_asked_at_each_change(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine, fake_ssh: Path
) -> None:
    """Each try waits for the network: the user clicks "Refresh" once it is back."""
    _ended_run(records, server)
    machines_app.show()
    FakeSSH(fake_ssh).fail("refused")
    assert _stored(machines_app) == []

    machines_app.show()

    assert not machines_app.screen.reading.is_running


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "server",
            (
                "No run folder on server now. A run leaves the machine once its results are on "
                "your computer."
            ),
        ),
        (
            "local",
            (
                "No run folder on this computer now. The folder of a run goes once its results are "
                "retrieved."
            ),
        ),
    ],
    ids=["server", "local"],
)
def test_an_empty_list_says_that_the_runs_leave_the_machine(
    machines_app: MachinesApp, server: Machine, name: str, text: str
) -> None:
    """The user looks for a run that ended: it is gone from here, not lost."""
    removes = attrs.evolve(server, remove_after_retrieval=True)
    save_machines(machines_app.path, machines_app.local, [removes])
    machines_app.show()

    assert _stored(machines_app, name) == []

    assert machines_app.screen.stored_notice.text == text


def test_the_runs_retrieved_here_are_removed_together_once_the_user_confirms(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine, tmp_path: Path
) -> None:
    """Only the runs whose results came here: not a run whose results the machine still has.

    A click from a button shown before the last change does nothing.
    """
    study = tmp_path / "study"
    study.mkdir()
    runs = App(records, server, case=study)
    retrieved = runs.run("--steps", "1")
    runs.wait_for_transfer(retrieved, TransferState.retrieved)
    runs.case = None  # its results have nowhere to go
    missing = runs.run("--steps", "1")
    runs.wait_for_transfer(missing, TransferState.destination_missing)
    machines_app.show()
    _stored(machines_app)
    screen = machines_app.screen
    assert screen.stored_buttons.remove_retrieved.is_enabled

    screen.stored_buttons.remove_retrieved.clicked.emit()
    assert screen.confirm.title == "Remove the 1 retrieved runs from server?"
    assert "no longer whole on your computer stays" in screen.confirm.text
    screen.confirm.accept()
    machines_app.wait(lambda: records.get(retrieved).transfer is TransferState.removed)

    assert [row[0] for row in _stored(machines_app)] == [missing]
    machines_app.show()
    assert not screen.stored_buttons.remove_retrieved.is_enabled
    screen.stored_buttons.remove_retrieved.clicked.emit()
    assert not screen.confirm.is_visible


def test_remove_all_retrieved_says_which_runs_stay(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine, tmp_path: Path
) -> None:
    """The results of the run were deleted here: its folder stays, and the screen says so."""
    runs = App(records, server, case=tmp_path)
    run_id = runs.run("--steps", "1")
    record = runs.wait_for_transfer(run_id, TransferState.retrieved)
    shutil.rmtree(runs.jobs.results_folder(record))
    machines_app.show()
    _stored(machines_app)
    screen = machines_app.screen

    screen.stored_buttons.remove_retrieved.clicked.emit()
    screen.confirm.accept()
    machines_app.wait(lambda: screen.notice.is_visible)

    assert run_id in screen.notice.text
    assert runs.folder(run_id).exists()


def test_remove_all_retrieved_leaves_a_later_attempt_whose_results_wait(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine, tmp_path: Path
) -> None:
    """The first attempt of a run tried again is retrieved; the second's folder stays.

    The second has ended, and its results wait for the user's choice: its folder can be
    removed, and must not be.
    """
    study = tmp_path / "study"
    study.mkdir()
    runs = App(records, server, case=study)
    run_id = runs.run("--wait-for", f"../{GATE}")
    runs.wait_for(run_id, ExecutionState.running)
    assert runs.jobs.cancel(run_id) is not None
    runs.wait_for_transfer(run_id, TransferState.retrieved)
    runs.machine = attrs.evolve(server, retrieve_choose_mb=0)  # every result waits for a choice
    assert runs.jobs.retry(run_id, Resources())
    runs.wait_for(run_id, ExecutionState.running)
    (runs.folder(run_id) / GATE).touch()
    runs.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    machines_app.show()
    _stored(machines_app)
    screen = machines_app.screen

    screen.stored_buttons.remove_retrieved.clicked.emit()
    assert screen.confirm.title == "Remove the 1 retrieved runs from server?"
    screen.confirm.accept()
    machines_app.wait(lambda: records.attempts(run_id)[0].transfer is TransferState.removed)

    assert [row[0] for row in _stored(machines_app)] == [f"{run_id}.2"]


def test_a_run_taken_over_is_held_here_once_the_table_reads_again(
    machines_app: MachinesApp, other_records: RunRecordTable, server: Machine
) -> None:
    """The run of another computer joins this app's runs and study."""
    desktop = App(other_records, server, computer="desktop")
    run_id = desktop.run("--steps", "1")
    desktop.wait_for(run_id, ExecutionState.completed)
    _stored(machines_app)
    screen = machines_app.screen
    _select_runs(screen, run_id)

    screen.stored_buttons.take_over.clicked.emit()
    machines_app.wait(lambda: screen.selected_runs[0].holder == "laptop")

    assert machines_app.study == [run_id]
    assert not screen.stored_buttons.take_over.is_enabled


def test_a_refused_removal_says_why_and_reads_the_runs_again(
    machines_app: MachinesApp, records: RunRecordTable, server: Machine
) -> None:
    """The run started again elsewhere: the machine refuses, and the screen says so."""
    runs = App(records, server)
    run_id = runs.run("--steps", "1")
    runs.wait_for(run_id, ExecutionState.completed)
    _stored(machines_app)
    screen = machines_app.screen
    _select_runs(screen, run_id)
    (runs.folder(run_id) / "holder").write_text("desktop\n")  # taken over since the read

    screen.stored_buttons.remove.clicked.emit()
    screen.confirm.accept()
    machines_app.wait(lambda: screen.notice.is_visible)

    assert "desktop" in screen.notice.text
    assert runs.folder(run_id).exists()


@pytest.mark.usefixtures("server")
def test_runs_that_can_t_be_read_say_why(
    machines_app: MachinesApp, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The machine doesn't answer: the screen says so where the runs would show.

    The log says it in a line, without the traceback of a bug.
    """
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    assert _stored(machines_app) == []

    notice = machines_app.screen.stored_notice
    assert notice.role is TextRole.ERROR
    assert notice.text == (
        "The runs couldn't be read: it refused the connection. Click “Test connection” to see why."
    )
    assert [(record.getMessage(), record.exc_info) for record in caplog.records] == [
        ("The runs of server couldn't be read: it refused the connection", None)
    ]


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize("failure", ["host_unknown", "login_refused"])
def test_a_machine_that_only_needs_a_login_shows_no_error(
    machines_app: MachinesApp, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Nothing is broken before the first login: a warning says what to do."""
    monkeypatch.setenv("FAKE_SSH_FAIL", failure)

    assert _stored(machines_app) == []

    notice = machines_app.screen.stored_notice
    assert notice.is_visible
    assert notice.role is TextRole.WARNING
    assert notice.text == "Log in to server to see its runs: click “Test connection”."


@pytest.mark.usefixtures("server")
def test_sizes_that_a_lost_connection_hides_say_why_in_a_line(
    machines_app: MachinesApp, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The connection drops once the runs are read."""

    def lost(_provider: object) -> None:
        raise ConnectionFailedError(SSHErrorKind.connection_lost, "")

    monkeypatch.setattr(PlainProvider, "stored_sizes", lost)
    _stored(machines_app)
    machines_app.wait(lambda: not machines_app.screen.sizing.is_running)

    assert machines_app.screen.stored_total.text.startswith("The sizes couldn't be read: ")
    assert [(record.getMessage(), record.exc_info) for record in caplog.records] == [
        ("The sizes on server couldn't be read: the connection was lost", None)
    ]


@pytest.mark.usefixtures("server")
def test_runs_that_another_problem_hides_say_which(
    machines_app: MachinesApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection works: Test connection wouldn't help."""

    def broken(_provider: object) -> None:
        msg = "the listing is broken"
        raise ValueError(msg)

    monkeypatch.setattr(PlainProvider, "stored_runs", broken)

    assert _stored(machines_app) == []

    text = machines_app.screen.stored_notice.text
    assert text == "The runs couldn't be read: the listing is broken"


def test_the_runs_are_read_again_once_the_test_reaches_the_machine(
    machines_app: MachinesApp,
    records: RunRecordTable,
    server: Machine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user has nothing to click, also when a later step fails. A test that fails reads none."""
    runs = App(records, server)
    run_id = runs.run("--steps", "1")
    runs.wait_for(run_id, ExecutionState.completed)
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    assert _stored(machines_app) == []
    screen = machines_app.screen
    wanted: list[str] = []
    screen.stored_runs_wanted.connect(wanted.append)
    screen.machine_buttons.test.clicked.emit()
    _test(machines_app)
    assert wanted == []
    monkeypatch.delenv("FAKE_SSH_FAIL")
    Path(server.workspace.as_posix(), "file").touch()
    monkeypatch.setattr(machines_app, "hooks", Hooks(probe=Command("false")))

    screen.machine_buttons.test.clicked.emit()
    connection = _test(machines_app)
    machines_app.wait(lambda: not screen.reading.is_running)

    assert isinstance(connection.steps.items[-1], CheckFailed)
    assert [cells[0] for _, cells in screen.stored.rows(0, 9)] == [run_id]
    assert wanted == ["server"]
    screen.machine_buttons.test.clicked.emit()  # the runs show: nothing to read again
    _test(machines_app)
    assert wanted == ["server"]


def test_runs_that_fail_after_the_test_let_the_app_in_are_read_once_more(
    machines_app: MachinesApp, server: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read was slower than the test. It stops there: the second failure shows."""
    tested = threading.Event()
    reads: list[int] = []

    def slow(_provider: object) -> None:
        reads.append(1)
        assert tested.wait(DEADLINE_S)
        raise ConnectionFailedError(SSHErrorKind.timeout, "")

    monkeypatch.setattr(PlainProvider, "stored_runs", slow)
    screen = machines_app.screen
    _select(screen, server.name)
    screen.machine_buttons.test.clicked.emit()
    _test(machines_app)
    tested.set()

    machines_app.wait(lambda: not screen.reading.is_running)

    assert len(reads) == 2
    assert screen.stored_notice.text.startswith("The runs couldn't be read: it didn't answer.")


def _tab(screen: MachinesScreen) -> str:
    """Return the title of the tab that shows."""
    tab = screen.tabs.current_tab
    assert tab is not None
    return tab.title


@pytest.mark.usefixtures("server")
def test_test_connection_opens_its_tab_which_stays_for_another_machine(
    machines_app: MachinesApp,
) -> None:
    """Its result goes with the selection, and doesn't come back: the user tests the next one."""
    screen = machines_app.screen
    _select(screen, "server")
    assert _tab(screen) == "Stored runs"
    screen.machine_buttons.test.clicked.emit()
    assert _tab(screen) == "Test connection"
    _test(machines_app)
    assert screen.connection.title.text == "Test connection: server"
    screen.tabs.current_index = 0
    screen.machine_buttons.test.clicked.emit()  # again: its tab opens again
    assert _tab(screen) == "Test connection"
    _test(machines_app)

    _select(screen, "local")

    connection = screen.connection
    assert _tab(screen) == "Test connection"
    assert (connection.title.text, connection.steps.items) == ("", [])
    assert connection.outcome.text == "Select a machine, then click “Test connection”."
    assert not connection.versions.is_visible
    _select(screen, "server")
    assert connection.steps.items == []


@pytest.mark.usefixtures("server")
def test_a_test_that_goes_on_as_the_user_selects_another_machine_shows_nothing(
    machines_app: MachinesApp,
) -> None:
    """ComposeUI hands over what a canceled job reports: it is about the other machine."""
    screen, connection = machines_app.screen, machines_app.screen.connection
    _select(screen, "server")
    screen.machine_buttons.test.clicked.emit()
    machines_app.wait(lambda: len(connection.steps.items) > 0)

    _select(screen, "local")
    assert connection.task.is_running
    _test(machines_app)

    assert connection.steps.items == []
    assert connection.outcome.text == "Select a machine, then click “Test connection”."


@pytest.mark.usefixtures("server")
def test_what_a_test_reported_before_its_machine_is_left_shows_nothing(
    machines_app: MachinesApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step on its way to the main thread, then an error: both are about the other machine."""
    screen, connection = machines_app.screen, machines_app.screen.connection
    reported, left = threading.Event(), threading.Event()

    def broken(job: Job[object, CheckSucceeded], *_args: object) -> None:
        job.report_progress(CheckSucceeded(CheckStep.ssh_client, Message("It is installed.")))
        reported.set()
        assert left.wait(DEADLINE_S)
        msg = "broken"
        raise ValueError(msg)

    monkeypatch.setattr("composeui_hpc.app.login.check_connection", broken)
    _select(screen, "server")
    screen.machine_buttons.test.clicked.emit()
    assert reported.wait(DEADLINE_S)
    _select(screen, "local")
    left.set()
    _test(machines_app)

    assert connection.steps.items == []
    assert connection.outcome.text == "Select a machine, then click “Test connection”."


@pytest.mark.parametrize(
    ("edit", "read_again"), [("address", ["server"]), ("workspace", ["server"]), ("setting", [])]
)
def test_an_edit_of_the_machine_clears_its_test(
    machines_app: MachinesApp, server: Machine, edit: str, read_again: list[str]
) -> None:
    """Its buttons would use the old settings; the runs are read again where they are now.

    The versions that the test finds change nothing.
    """
    screen = machines_app.screen
    _select(screen, "server")
    screen.machine_buttons.test.clicked.emit()
    assert _test(machines_app).steps.items != []  # its versions were saved meanwhile
    wanted: list[str] = []
    screen.stored_runs_wanted.connect(wanted.append)
    if edit == "address":
        edited = attrs.evolve(server, kind=SSH(address="elsewhere", cores=(0, 1)))
    elif edit == "workspace":
        edited = attrs.evolve(server, workspace=PurePosixPath("/elsewhere"))
    else:
        environment = attrs.evolve(server.environments[0], path=PurePosixPath("/elsewhere"))
        edited = attrs.evolve(server, environments=(environment,))

    screen.show([machines_app.local, edited])

    assert wanted == read_again
    assert screen.connection.steps.items == []
    assert _tab(screen) == "Test connection"


def test_the_test_of_a_machine_just_added_selects_it(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The app tests it at once: the table, the runs and the test are about one machine."""
    screen = machines_app.screen
    _select(screen, "local")

    screen.machine_saved.emit(None, attrs.evolve(server, name="added"))

    assert screen.selected_machine is not None
    assert screen.selected_machine.name == "added"
    assert screen.stored_title.text == "Runs on added"
    assert _tab(screen) == "Test connection"
    assert _test(machines_app).title.text == "Test connection: added"


@pytest.mark.usefixtures("server")
def test_a_login_reads_the_runs_and_leaves_the_tab_that_the_user_chose(
    machines_app: MachinesApp, fake_ssh: Path
) -> None:
    """The user looks at the runs while the test that follows the login goes on."""
    FakeSSH(fake_ssh).require_login(password="secret")  # noqa: S106 (the fake's)
    screen, connection = machines_app.screen, machines_app.screen.connection
    connection.can_log_in = True
    _stored(machines_app)
    assert screen.stored_notice.text.startswith("Log in to server to see its runs")
    screen.machine_buttons.test.clicked.emit()
    _test(machines_app)
    connection.login.log_in.clicked.emit()
    machines_app.wait(lambda: connection.answer.is_visible)
    connection.answer.content.text = "secret"
    connection.answer.accept()
    screen.tabs.current_index = 0

    _test(machines_app)
    machines_app.wait(lambda: not screen.reading.is_running)

    assert _tab(screen) == "Stored runs"
    assert screen.stored_notice.text == "No run on this machine."


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize("opens", [True, False], ids=["Open", "New"])
def test_another_study_shows_no_old_test(
    machines_app: MachinesApp, tmp_path: Path, *, opens: bool
) -> None:
    """A test that another study ends doesn't show "Testing…" for ever, nor does its study."""
    screen, study = machines_app.screen, tmp_path / "study.machines"
    _select(screen, "server")
    screen.machine_buttons.test.clicked.emit()
    _test(machines_app)
    screen.machine_buttons.test.clicked.emit()
    save_study(machines_app.main_view, None, study)

    if opens:
        open_study(machines_app.main_view, None, study)
    else:
        new_study(machines_app.main_view, None)

    assert not screen.connection.task.is_running
    assert screen.connection.steps.items == []
    assert screen.connection.outcome.text == "Select a machine, then click “Test connection”."


@pytest.mark.usefixtures("server")
@pytest.mark.parametrize("opens", [True, False], ids=["Open", "New"])
def test_another_study_keeps_the_machine_selected_with_its_runs(
    machines_app: MachinesApp, tmp_path: Path, *, opens: bool
) -> None:
    """The study was saved on another machine: the table, the runs and the test stay on one."""
    screen, study = machines_app.screen, tmp_path / "study.machines"
    _stored(machines_app, "local")
    save_study(machines_app.main_view, None, study)
    _stored(machines_app)

    if opens:
        open_study(machines_app.main_view, None, study)
    else:
        new_study(machines_app.main_view, None)

    assert screen.selected_machine is not None
    assert screen.selected_machine.name == "server"
    assert screen.stored_title.text == "Runs on server"
    assert screen.stored_notice.text == "No run on this machine."
    assert screen.stored_notice.is_visible
    assert screen.machine_buttons.test.is_enabled
    assert screen.machine_buttons.edit.is_enabled


@pytest.mark.parametrize("reads", ["the runs", "the sizes"])
def test_another_study_leaves_no_read_that_it_ended(
    machines_app: MachinesApp, server: Machine, monkeypatch: pytest.MonkeyPatch, reads: str
) -> None:
    """Nothing reads any more: "Reading…" goes, and Refresh is there."""
    release = threading.Event()

    def held(*_args: object) -> None:
        assert release.wait(DEADLINE_S)

    method = "stored_runs" if reads == "the runs" else "stored_sizes"
    monkeypatch.setattr(PlainProvider, method, held)
    screen = machines_app.screen
    _select(screen, server.name)
    shown = screen.stored_notice if reads == "the runs" else screen.stored_total
    machines_app.wait(lambda: shown.is_visible and shown.text == f"Reading {reads}…")

    try:
        new_study(machines_app.main_view, None)
        assert not shown.is_visible
        assert screen.stored_buttons.refresh.is_enabled
    finally:
        release.set()


def test_a_machine_left_while_its_runs_are_read_shows_no_error(
    machines_app: MachinesApp, server: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine doesn't answer, and the user selects none: its failure comes, unseen."""
    monkeypatch.setenv("FAKE_SSH_FAIL", "hang")
    screen = machines_app.screen
    _select(screen, "server")
    screen.read_stored(PlainProvider(server, SSHTransport("server"), timeout=0.5))
    assert screen.reading.is_running

    screen.machines.selected_ids = []
    screen.machines.selection_changed.emit([])
    machines_app.wait(lambda: not screen.reading.is_running)

    assert not screen.stored_notice.is_visible
    assert screen.stored_title.text == ""


def _sizes(screen: MachinesScreen) -> dict[str, str]:
    """Return the size in MB that each row shows, by folder."""
    return {cells[0]: cells[7] for _, cells in screen.stored.rows(0, 100)}


def _fill_folder(machine: Machine, name: str, megabytes: int) -> None:
    folder = Path(machine.workspace.as_posix()) / name
    folder.mkdir()
    (folder / "results").write_bytes(os.urandom(megabytes * _MB))


def test_the_sizes_show_by_folder_with_a_warning_above_the_machine_s_limit(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The table sorts the folders by size; a new limit of the machine applies at once."""
    _fill_folder(server, "a-big", 10)
    _fill_folder(server, "b-small", 2)
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)

    assert _sizes(screen) == {"a-big": "10.00", "b-small": "2.00"}
    assert screen.stored_total.text == "Your workspace on server holds 12.0 MB."
    roles = [screen.stored_total.role]
    screen.stored.sort_column = "size_mb"
    assert [cells[0] for _, cells in screen.stored.rows(0, 100)] == ["b-small", "a-big"]

    save_machines(
        machines_app.path, machines_app.local, [attrs.evolve(server, workspace_warn_gb=0)]
    )
    machines_app.show()

    roles.append(screen.stored_total.role)
    assert roles == [TextRole.MUTED, TextRole.WARNING]
    assert screen.stored_total.text.startswith(
        "Your workspace on server holds 12.0 MB, more than 0 GB."
    )


def _keep_inputs(machine: Machine, study: str, *files: str) -> Path:
    """Make the machine keep ``files`` for the runs of ``study``: a letter for each megabyte."""
    text = study_text(LocalPath(study), "laptop")
    store = Path(machine.workspace.as_posix()) / ".inputs"
    folder = store / hashlib.sha256(text.encode()).hexdigest()
    folder.mkdir(parents=True)
    (folder / "study.json").write_text(text)
    for file in files:
        content = file.encode() * _MB
        name = hashlib.sha256(content).hexdigest()
        there = next(store.glob(f"*/{name}"), None)
        if there is None:
            (folder / name).write_bytes(content)
        else:
            os.link(there, folder / name)
    return folder


def _choose_kept(app: MachinesApp, *rows: int) -> KeptInputsDialog:
    """Click on the button, and tick ``rows`` once the studies show."""
    dialog = app.screen.kept_inputs
    app.screen.stored_buttons.remove_kept_inputs.clicked.emit()
    app.wait(lambda: not dialog.reading.is_running)
    for row in rows:
        dialog.content.studies.edit_cell(row, 0, "True")
    return dialog


def test_the_studies_ticked_go_and_the_others_keep_their_inputs(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The user ends a study, and goes on with another that shares a mesh with it."""
    _keep_inputs(server, "/home/user/beam", "a", "bb")
    _keep_inputs(server, "/home/user/plate", "a", "ccc")
    kept = Path(server.workspace.as_posix()) / ".inputs"
    for named in kept.glob("*/study.json"):
        os.utime(named, (1_700_000_000, 1_700_000_000))
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)

    dialog = _choose_kept(machines_app)

    rows = {row.folder: number for number, row in enumerate(dialog.content.studies.records)}
    assert set(rows) == {"/home/user/beam", "/home/user/plate"}
    beam = dialog.content.studies.rows[rows["/home/user/beam"]]
    used = datetime.fromtimestamp(1_700_000_000, timezone.utc).astimezone()
    assert beam == ["False", "/home/user/beam", "3.0 MB", f"{used:%Y-%m-%d}", "laptop"]
    assert dialog.content.total.text == "Studies ticked: 0. Frees 0 bytes of 6.0 MB."
    assert not dialog.is_accept_enabled

    dialog.content.studies.edit_cell(rows["/home/user/beam"], 0, "True")
    # the mesh shared stays
    assert dialog.content.total.text == "Studies ticked: 1. Frees 2.0 MB of 6.0 MB."
    dialog.accept()
    machines_app.wait(lambda: not screen.removing.is_running)
    # before the sizes are read again
    assert screen.sizing.is_running
    assert screen.stored_total.text == (
        "Your workspace on server holds 4.0 MB, with 4.0 MB of inputs kept for the next runs."
    )
    machines_app.wait(lambda: not screen.sizing.is_running)

    dialog = _choose_kept(machines_app)
    assert [row.folder for row in dialog.content.studies.records] == ["/home/user/plate"]
    assert dialog.content.total.text == "Studies ticked: 0. Frees 0 bytes of 4.0 MB."


def test_the_inputs_kept_show_their_size_and_all_can_go(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The runs stay. The size is read again, and the button has nothing more to remove."""
    _fill_folder(server, "run", 2)
    _keep_inputs(server, "/home/user/beam", "aaa")
    kept = Path(server.workspace.as_posix()) / ".inputs"
    screen = machines_app.screen
    button = screen.stored_buttons.remove_kept_inputs
    assert not button.is_enabled
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)
    assert screen.stored_total.text == (
        "Your workspace on server holds 5.0 MB, with 3.0 MB of inputs kept for the next runs."
    )
    assert button.is_enabled

    dialog = _choose_kept(machines_app, 0)
    assert dialog.title == "Remove the inputs kept on server?"
    dialog.reject()
    assert not screen.removing.is_running
    assert kept.exists()

    _choose_kept(machines_app, 0).accept()
    assert not button.is_enabled
    machines_app.wait(lambda: not screen.removing.is_running)
    assert not button.is_enabled  # before the sizes are read again too, which can be slow
    assert screen.stored_total.text == "Your workspace on server holds 2.0 MB."
    assert screen.sizing.is_running
    machines_app.wait(lambda: not screen.sizing.is_running)

    assert not kept.exists()
    assert _sizes(screen) == {"run": "2.00"}
    assert screen.stored_total.text == "Your workspace on server holds 2.0 MB."
    assert not button.is_enabled


def test_the_warning_above_the_limit_names_the_inputs_kept(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The user can remove them, or runs."""
    _keep_inputs(server, "/home/user/beam", "aaa")
    save_machines(
        machines_app.path, machines_app.local, [attrs.evolve(server, workspace_warn_gb=0)]
    )
    machines_app.show()
    screen = machines_app.screen

    _select(screen, "server")
    machines_app.wait(lambda: not screen.reading.is_running and not screen.sizing.is_running)

    assert screen.stored_total.role is TextRole.WARNING
    assert screen.stored_total.text == (
        "Your workspace on server holds 3.0 MB, more than 0 GB, with 3.0 MB of inputs kept for "
        "the next runs. Remove the runs or the inputs that you no longer need."
    )


def test_inputs_kept_that_can_t_be_removed_show_why(
    machines_app: MachinesApp, server: Machine, on_path: Callable[[str, str], None]
) -> None:
    """They stay, and the user can try again."""
    beam = _keep_inputs(server, "/home/user/beam", "a")
    _keep_inputs(server, "/home/user/plate", "b")
    os.utime(beam / "study.json", (4_000_000_000, 4_000_000_000))  # the first of the list
    screen = machines_app.screen
    _select(screen, "server")
    machines_app.wait(lambda: not screen.reading.is_running and not screen.sizing.is_running)
    on_path("rm", "echo Read-only file system >&2; exit 1\n")

    _choose_kept(machines_app, 0).accept()
    machines_app.wait(lambda: not screen.removing.is_running)

    assert screen.notice.is_visible
    assert screen.notice.text.startswith("The inputs kept on server couldn't be removed: ")
    assert "Read-only file system" in screen.notice.text
    assert screen.sizing.is_running  # some can be gone
    machines_app.wait(lambda: not screen.sizing.is_running)
    assert screen.stored_buttons.remove_kept_inputs.is_enabled

    # the removal was cut: the list finishes it. The other study can go
    dialog = _choose_kept(machines_app)
    assert [row.folder for row in dialog.content.studies.records] == ["/home/user/plate"]
    on_path("rm", f'exec {shutil.which("rm", path=os.defpath)} "$@"\n')
    dialog.content.studies.edit_cell(0, 0, "True")
    dialog.accept()
    assert not screen.notice.is_visible
    machines_app.wait(lambda: not screen.removing.is_running)
    assert list(Path(server.workspace.as_posix()).iterdir()) == []


def test_the_inputs_kept_go_from_the_machine_that_the_question_names(
    machines_app: MachinesApp, server: Machine, tmp_path: Path
) -> None:
    """The selection can change before the answer, such as when another tab removes a machine."""
    other = attrs.evolve(server, name="other", workspace=remote_path(tmp_path / "other"))
    for machine in (server, other):
        Path(machine.workspace.as_posix()).mkdir(mode=0o700, exist_ok=True)
        _keep_inputs(machine, "/home/user/beam", "a")
    save_machines(machines_app.path, machines_app.local, [server, other])
    machines_app.show()
    screen = machines_app.screen
    _select(screen, "server")
    machines_app.wait(lambda: not screen.reading.is_running and not screen.sizing.is_running)
    dialog = _choose_kept(machines_app, 0)
    assert dialog.title == "Remove the inputs kept on server?"

    _select(screen, "other")
    dialog.accept()
    machines_app.wait(lambda: not screen.removing.is_running)

    assert not (Path(server.workspace.as_posix()) / ".inputs").exists()
    assert (Path(other.workspace.as_posix()) / ".inputs").exists()


def test_this_computer_has_no_inputs_kept_to_remove(
    machines_app: MachinesApp, on_path: Callable[[str, str], None]
) -> None:
    """Also when its sizes can't be read."""
    on_path("timeout", "exit 1\n")
    screen = machines_app.screen

    _select(screen, "local")
    machines_app.wait(lambda: not screen.reading.is_running and not screen.sizing.is_running)

    assert screen.stored_total.text.startswith("The sizes couldn't be read: ")
    assert not screen.stored_buttons.remove_kept_inputs.is_enabled


@pytest.mark.parametrize("failing", [False, True])
def test_another_machine_selected_while_the_inputs_kept_go_keeps_its_own_sizes(
    machines_app: MachinesApp,
    server: Machine,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
    *,
    failing: bool,
) -> None:
    """The removal goes on, on the machine that the user confirmed."""
    gate, reached = tmp_path / "gate", tmp_path / "reached"
    _keep_inputs(server, "/home/user/beam", "a")
    screen = machines_app.screen
    _select(screen, "server")
    machines_app.wait(lambda: not screen.reading.is_running and not screen.sizing.is_running)
    fails = "echo Read-only file system >&2; exit 1"
    rm = fails if failing else f'exec {shutil.which("rm")} "$@"'
    on_path("rm", f"touch {reached}; while [ ! -e {gate} ]; do sleep 0.02; done; {rm}\n")
    _choose_kept(machines_app, 0).accept()
    try:
        machines_app.wait(reached.exists)
        screen.stored_buttons.remove_kept_inputs.clicked.emit()  # shown before, as on the web
        assert not screen.kept_inputs.is_visible
        _select(screen, "local")
        machines_app.wait(lambda: not screen.reading.is_running and not screen.sizing.is_running)
        shown = screen.stored_total.text
    finally:
        gate.touch()
    machines_app.wait(lambda: not screen.removing.is_running)

    assert not screen.sizing.is_running
    assert screen.stored_total.text == shown
    assert screen.notice.is_visible is failing
    assert not failing or "The inputs kept on server" in screen.notice.text


def test_the_inputs_kept_can_go_when_the_sizes_can_t_be_read(
    machines_app: MachinesApp, server: Machine, on_path: Callable[[str, str], None]
) -> None:
    """A workspace too large to read in time is where they matter most."""
    _keep_inputs(server, "/home/user/beam", "a")
    on_path("timeout", "exit 1\n")
    screen = machines_app.screen
    _select(screen, "server")
    machines_app.wait(lambda: not screen.reading.is_running and not screen.sizing.is_running)
    assert screen.stored_total.text.startswith("The sizes couldn't be read: ")

    _choose_kept(machines_app, 0).accept()
    machines_app.wait(lambda: not screen.removing.is_running)

    assert not (Path(server.workspace.as_posix()) / ".inputs").exists()


def test_a_search_hides_studies_and_keeps_their_ticks(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The user finds their finished studies one search after the other, among many."""
    folders = {name: _keep_inputs(server, f"/home/user/{name}", name) for name in "abc"}
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)
    dialog = _choose_kept(machines_app)
    table = dialog.content.studies

    table.search = "user/A"
    assert [table.records[row].folder for row in table.shown_rows] == ["/home/user/a"]
    table.check_all(0, is_checked=True)
    table.search = "user/b"
    total = dialog.content.total
    assert total.text == "Studies ticked: 1, 1 hidden by the search. Frees 1.0 MB of 3.0 MB."
    table.check_all(0, is_checked=True)
    assert total.text == "Studies ticked: 2, 1 hidden by the search. Frees 2.0 MB of 3.0 MB."
    table.search = ""
    assert total.text == "Studies ticked: 2. Frees 2.0 MB of 3.0 MB."
    table.search = "user/b"
    dialog.accept()
    machines_app.wait(lambda: not screen.removing.is_running)

    assert [name for name, folder in folders.items() if folder.exists()] == ["c"]
    machines_app.wait(lambda: not screen.sizing.is_running)
    dialog = _choose_kept(machines_app)
    assert [table.records[row].folder for row in table.shown_rows] == ["/home/user/c"]


def test_the_studies_sort_by_their_size_not_by_its_text(
    machines_app: MachinesApp, server: Machine
) -> None:
    """As a text, "10.0 MB" comes before "9.0 MB". The study ticked is the one that goes."""
    folders = {
        size: _keep_inputs(server, f"/home/user/{size}", str(size) * (size // len(str(size))))
        for size in (9, 10, 2)
    }
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)
    dialog = _choose_kept(machines_app)
    table = dialog.content.studies

    table.sort_by(2)

    shown = [table.rows[row][2] for row in table.shown_rows]
    assert shown == ["2.0 MB", "9.0 MB", "10.0 MB"]
    table.edit_cell(table.shown_rows[2], 0, "True")
    dialog.accept()
    machines_app.wait(lambda: not screen.removing.is_running)
    assert [size for size, folder in folders.items() if folder.exists()] == [9, 2]


def test_a_study_added_while_the_user_chooses_stays(
    machines_app: MachinesApp, server: Machine
) -> None:
    """They ticked every study that they saw, not this one."""
    beam = _keep_inputs(server, "/home/user/beam", "a")
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)
    dialog = _choose_kept(machines_app, 0)

    plate = _keep_inputs(server, "/home/user/plate", "b")
    dialog.accept()
    machines_app.wait(lambda: not screen.removing.is_running)

    assert not beam.exists()
    assert plate.exists()


def test_inputs_kept_since_the_sizes_were_read_never_show_a_negative_size(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The removal frees more than the space that the screen knew."""
    _keep_inputs(server, "/home/user/beam", "a")
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)
    plate = _keep_inputs(server, "/home/user/plate", "bbb")
    os.utime(plate / "study.json", (4_000_000_000, 4_000_000_000))  # the first of the list

    _choose_kept(machines_app, 0).accept()
    machines_app.wait(lambda: not screen.removing.is_running)

    assert screen.sizing.is_running  # the sizes aren't read again yet
    assert screen.stored_total.text == "Your workspace on server holds 0 bytes."


def test_studies_that_can_t_be_read_show_why(
    machines_app: MachinesApp, server: Machine, on_path: Callable[[str, str], None]
) -> None:
    """Nothing can be ticked, so nothing goes."""
    _keep_inputs(server, "/home/user/beam", "a")
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)
    on_path("python3", "echo no python >&2; exit 127\n")

    dialog = _choose_kept(machines_app)

    text = "The inputs kept on server couldn't be read: no python"
    assert dialog.content.total.text.strip() == text
    assert not dialog.is_accept_enabled


def test_the_studies_of_a_dialog_closed_don_t_show(
    machines_app: MachinesApp, server: Machine, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """The reading stops with it: the user can open it again."""
    _keep_inputs(server, "/home/user/beam", "a")
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)
    gate, reached = tmp_path / "gate", tmp_path / "reached"
    on_path(
        "python3",
        f"touch {reached}; while [ ! -e {gate} ]; do sleep 0.02; done; "
        f'exec {sys.executable} "$@"\n',
    )
    dialog = screen.kept_inputs
    screen.stored_buttons.remove_kept_inputs.clicked.emit()
    try:
        machines_app.wait(reached.exists)
        assert dialog.content.total.text == "Reading the inputs kept…"
        dialog.reject()
    finally:
        gate.touch()
    machines_app.wait(lambda: not dialog.reading.is_running)
    assert dialog.content.studies.records == []

    dialog = _choose_kept(machines_app)
    assert len(dialog.content.studies.records) == 1


def test_a_machine_whose_inputs_went_meanwhile_has_none_to_remove(
    machines_app: MachinesApp, server: Machine
) -> None:
    """Another computer removed them since the sizes were read."""
    _keep_inputs(server, "/home/user/beam", "a")
    screen = machines_app.screen
    _stored(machines_app)
    machines_app.wait(lambda: not screen.sizing.is_running)
    assert screen.stored_buttons.remove_kept_inputs.is_enabled
    shutil.rmtree(Path(server.workspace.as_posix()) / ".inputs")

    dialog = _choose_kept(machines_app)

    assert dialog.content.total.text == "The machine keeps no inputs."
    assert not dialog.is_accept_enabled
    machines_app.wait(lambda: not screen.sizing.is_running)
    assert not screen.stored_buttons.remove_kept_inputs.is_enabled


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads every folder")
def test_a_size_that_can_t_be_read_shows_empty_and_the_total_as_a_minimum(
    machines_app: MachinesApp, server: Machine
) -> None:
    """The folder still shows; the total counts what could be read."""
    _fill_folder(server, "closed", 2)
    closed = Path(server.workspace.as_posix()) / "closed" / "private"
    closed.mkdir(mode=0)
    screen = machines_app.screen
    try:
        _stored(machines_app)
        machines_app.wait(lambda: not screen.sizing.is_running)
    finally:
        closed.chmod(0o700)

    assert _sizes(screen) == {"closed": ""}
    assert screen.stored_total.text == "Your workspace on server holds at least 2.0 MB."


def test_the_runs_stay_usable_while_the_sizes_are_read_and_once_they_fail(
    machines_app: MachinesApp,
    server: Machine,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
) -> None:
    """The rows and the selection stay as they are; only the line of the total says why."""
    gate, reached = tmp_path / "gate", tmp_path / "reached"
    on_path("du", f"touch {reached}; while [ ! -e {gate} ]; do sleep 0.02; done; exit 1\n")
    on_path("timeout", 'shift; "$@"; echo "no disk" >&2; exit 3\n')
    _fill_folder(server, "run", 1)
    screen = machines_app.screen
    try:
        rows = _stored(machines_app)
        machines_app.wait(reached.exists)
        assert screen.sizing.is_running
        assert [row[0] for row in rows] == ["run"]
        assert screen.stored_total.is_visible
        assert screen.stored_total.text == "Reading the sizes…"
        _select_runs(screen, "run")
    finally:
        gate.touch()
    machines_app.wait(lambda: not screen.sizing.is_running)

    assert _sizes(screen) == {"run": ""}
    assert screen.stored.selected_ids == ["run"]
    assert not screen.stored_notice.is_visible
    assert screen.stored_total.is_visible
    assert screen.stored_total.text.startswith("The sizes couldn't be read: ")
    assert "no disk" in screen.stored_total.text


def test_the_runs_read_again_while_the_sizes_are_read_start_no_second_read(
    machines_app: MachinesApp,
    server: Machine,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
) -> None:
    """One ``du`` at a time; the sizes are read again after it, as a run may have gone."""
    gate, calls = tmp_path / "gate", tmp_path / "calls"
    on_path(
        "du",
        f"echo call >> {calls}; n=$(wc -l < {calls})\n"
        f"while [ ! -e {gate} ]; do sleep 0.02; done; echo $((n * 1024))\n",
    )
    _fill_folder(server, "run", 1)
    screen = machines_app.screen
    try:
        _stored(machines_app)
        machines_app.wait(calls.exists)
        _stored(machines_app)
        _stored(machines_app)
        assert calls.read_text().splitlines() == ["call"]
    finally:
        gate.touch()
    machines_app.wait(lambda: _sizes(screen) == {"run": "2.00"})

    assert calls.read_text().splitlines() == ["call", "call"]
    assert not screen.sizing.is_running


def test_the_sizes_of_a_machine_left_never_show_under_the_next_one(
    machines_app: MachinesApp,
    server: Machine,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They come late, while the next machine's runs are still read: its total isn't theirs."""
    gate, reached = tmp_path / "gate", tmp_path / "reached"
    on_path("du", f"touch {reached}; while [ ! -e {gate} ]; do sleep 0.02; done; echo 5\n")
    _fill_folder(server, "run", 1)
    screen = machines_app.screen
    try:
        _stored(machines_app)
        machines_app.wait(reached.exists)
        assert screen.sizing.is_running
        hang = PlainProvider(machines_app.local, SSHTransport("server"), timeout=1)
        monkeypatch.setenv("FAKE_SSH_FAIL", "hang")
        screen.stored_runs_wanted.disconnect()  # the test reads
        _select(screen, "local")
        screen.read_stored(hang)
    finally:
        gate.touch()
    machines_app.wait(lambda: not screen.sizing.is_running and not screen.reading.is_running)

    assert screen.stored_title.text == "Runs on local"
    assert not screen.stored_total.is_visible


# ---------------------------------------------------------------------------------------------
# In the app's language


def test_the_machines_and_their_runs_show_in_the_app_s_language(
    machines_app: MachinesApp,
    records: RunRecordTable,
    server: Machine,
    speak_french: Callable[[MainView, Mapping[str, str]], None],
) -> None:
    """The rows of both tables, the title of the runs and the questions; the rows follow it."""
    runs = App(records, server)
    run_id = runs.run("--steps", "1")
    runs.wait_for(run_id, ExecutionState.completed)
    catalog = {
        "This computer": "Cet ordinateur",
        "Completed": "Terminé",
        "Runs on {name}": "Calculs sur {name}",
        "Reading the runs…": "Lecture des calculs…",
        "Your workspace on {name} holds {size}.": "Votre espace sur {name} occupe {size}.",
        "KB": "Ko",
        "Remove {count} runs from {name}?": "Supprimer {count} calculs de {name} ?",
        "Remove {name}?": "Supprimer {name} ?",
    }
    speak_french(machines_app.main_view, catalog)
    screen = machines_app.screen

    machines_app.show()
    _select(screen, "server")
    assert screen.stored_title.text == "Calculs sur server"
    assert screen.stored_notice.text == "Lecture des calculs…"
    assert _stored(machines_app) == [[run_id, run_id, "Terminé", ""]]
    assert screen.machines.rows(0, 1)[0][1][1] == "Cet ordinateur"
    machines_app.wait(lambda: not screen.sizing.is_running)
    assert screen.stored_total.text.startswith("Votre espace sur server occupe ")
    assert screen.stored_total.text.endswith(" Ko.")
    assert _sizes(screen)[run_id] != ""
    _select_runs(screen, run_id)
    screen.stored_buttons.remove.clicked.emit()
    assert screen.confirm.title == "Supprimer 1 calculs de server ?"
    screen.confirm.reject()

    machines_app.main_view.set_language("en")

    assert screen.machines.rows(0, 1)[0][1][1] == "This computer"
    assert screen.stored.rows(0, 1)[0][1][5] == "Completed"


def test_the_machine_s_dialog_shows_in_the_app_s_language(
    machines_app: MachinesApp, speak_french: Callable[[MainView, Mapping[str, str]], None]
) -> None:
    """Its title, its text, and why a field or an environment is refused.

    Each error follows a change of language. The dialog keeps the refusal of the environments
    until they pass: it follows too.
    """
    gives = (
        "The app gives this machine: only its workspace, its cores and its environments can "
        "change. Your environments are added to the app's, and win over one of the same name."
    )
    catalog = {
        "Edit {name}": "Modifier {name}",
        gives: "L'app fournit cette machine.",
        "Required.": "Obligatoire.",
        "A folder on the machine starts with /.": "Un dossier commence par /.",
        "A number of 0 or more is required.": "Un nombre positif est requis.",
        "Another machine is named {name}.": "Une autre machine s'appelle {name}.",
        "Each environment needs a name.": "Chaque environnement a un nom.",
        "{item} is not a core or a range of cores.": "{item} n'est pas un cœur.",
        "Write cores as taskset does, such as 0-7,32-39.": "Écrivez par exemple 0-7,32-39.",
    }
    speak_french(machines_app.main_view, catalog)
    screen = machines_app.screen
    editor, form = screen.editor, screen.editor.form

    _select(screen, "local")
    screen.machine_buttons.edit.clicked.emit()
    assert (editor.title, editor.text) == ("Modifier local", "L'app fournit cette machine.")
    editor.reject()
    _add_an_empty_environment(screen)
    _fill(screen, name="local", address="", workspace="runs", tmpdir="tmp", cores="a")
    form.send_confirm_mb.value = None
    editor.accept()

    assert form.address.log_message == "Obligatoire."
    assert form.workspace.log_message == "Un dossier commence par /."
    assert form.tmpdir.log_message == "Un dossier commence par /."
    assert form.send_confirm_mb.log_message == "Un nombre positif est requis."
    assert form.cores.log_message == "'a' n'est pas un cœur. Écrivez par exemple 0-7,32-39."
    assert editor.log_view.log_message.splitlines()[-2:] == [
        "- Une autre machine s'appelle local.",
        "- Chaque environnement a un nom.",
    ]
    machines_app.main_view.set_language("en")
    assert form.address.log_message == "Required."
    assert form.workspace.log_message == "A folder on the machine starts with /."
    assert form.tmpdir.log_message == "A folder on the machine starts with /."
    assert form.send_confirm_mb.log_message == "A number of 0 or more is required."
    assert form.cores.log_message == (
        "'a' is not a core or a range of cores. Write cores as taskset does, such as 0-7,32-39."
    )
    _fill(screen, name="local")  # the dialog writes its refusal at its next check
    assert "- Each environment needs a name." in editor.log_view.log_message


def test_a_run_held_here_that_no_record_follows_can_be_taken_over_again(
    machines_app: MachinesApp,
    other_records: RunRecordTable,
    server: Machine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The app stopped just after the machine made it the holder: nothing says so here."""
    desktop = App(other_records, server, computer="desktop")
    run_id = desktop.run("--steps", "1")
    desktop.wait_for(run_id, ExecutionState.completed)
    _stored(machines_app)
    screen = machines_app.screen
    _select_runs(screen, run_id)

    def stops(*_args: object) -> None:
        raise JobCanceledError

    with monkeypatch.context() as patch:
        patch.setattr(machines_app.records, "add", stops)  # the first write after the takeover
        screen.stored_buttons.take_over.clicked.emit()
        machines_app.wait(lambda: screen.selected_runs[0].holder == "laptop")
    assert machines_app.study == []

    assert screen.stored_buttons.take_over.is_enabled
    screen.stored_buttons.take_over.clicked.emit()

    machines_app.wait(lambda: machines_app.study == [run_id])
    machines_app.wait(lambda: run_id in machines_app.records.followed("server"))
    machines_app.show()
    assert not screen.stored_buttons.take_over.is_enabled


def test_a_cluster_is_added_edited_and_imported_with_its_own_settings(
    machines_app: MachinesApp, tmp_path: Path
) -> None:
    """The kind chosen shows its fields: the cores of an SSH machine, or SLURM's settings."""
    screen = machines_app.screen
    screen.machine_buttons.add.clicked.emit()
    form = screen.editor.form
    ssh_fields = (form.cores, form.memory_cgroup)
    slurm_fields = (form.partition, form.account, form.qos, form.constraint, form.options)
    shown = [row.is_visible for row in (*ssh_fields, *slurm_fields)]
    _choose(form.kind, MachineKind.slurm)
    _fill(screen, name="cluster", address="login", partition="two words")
    _fill(screen, workspace="/scratch/me", tmpdir="/local/tmp")
    _fill(screen, options="--gres=gpu:1 --array=3")
    screen.editor.accept()
    refused = (form.partition.log_message, form.options.log_message)
    _fill(screen, partition="long", account="beams", options="--gres=gpu:1  --exclusive")

    screen.editor.accept()

    assert shown == [True] * 2 + [False] * 5
    assert [row.is_visible for row in (*ssh_fields, *slurm_fields)] == [False] * 2 + [True] * 5
    assert refused[0] == "No space, quote, backslash or # here."
    assert "ComposeUI HPC sets the job's name" in refused[1]
    kind = Slurm(
        address="login",
        partition="long",
        account="beams",
        options=("--gres=gpu:1", "--exclusive"),
    )
    saved = machines_app.machines()[-1]
    assert (saved.name, saved.kind, saved.memory_cgroup) == ("cluster", kind, None)
    row = MachineRow.of(saved)
    assert (row.kind, row.address, row.cores) == ("SLURM", "login", "")
    screen.show_cores(saved, (0, 1))  # SLURM's cores are the nodes'
    _select(screen, "cluster")
    screen.machine_buttons.edit.clicked.emit()
    assert (form.kind.value, form.options.text) == (MachineKind.slurm, "--gres=gpu:1 --exclusive")
    screen.editor.reject()
    path = tmp_path / "cluster.json"
    path.write_text(export_machine(saved))
    screen.machine_buttons.import_.uploaded.emit(
        UploadedFile(name="cluster.json", size=0, media_type="", path=path, is_temporary=False)
    )
    assert "the account" in screen.editor.text
    assert (form.kind.value, form.partition.text, form.account.text) == (
        MachineKind.slurm,
        "long",
        "",
    )
    _fill(screen, partition="two words", workspace="/scratch/me")
    _choose(form.kind, MachineKind.ssh)
    assert form.cores.text == "all"
    _fill(screen, name="server-2")
    screen.editor.accept()
    assert machines_app.machines()[-1].kind == SSH(address="login", cores=ALL_CORES)


def _choose(row: FormComboBoxView[MachineKind], kind: MachineKind) -> None:
    """Choose a kind, as a user does."""
    row.value = kind
    row.value_changed.emit(kind)

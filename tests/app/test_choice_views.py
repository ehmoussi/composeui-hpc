"""The choice of a machine checks each one and weighs each version, before a run.

The views run in a main view that no toolkit shows. The machines answer for real: this
computer, the fake ``ssh``, and a WSL machine that this version can't reach.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional, Union

import attrs
import pytest
from attrs import Factory
from composeui.core.jobs import JobCanceledError
from composeui.core.view import MainView, define_view
from hypothesis import given
from hypothesis import strategies as st

from composeui_hpc.app import jobs as jobs_module
from composeui_hpc.app.views import ResourcesDialog, SubmissionPreview
from composeui_hpc.app.views.resources import duration_value, memory_text, memory_value, time_text
from composeui_hpc.app.views.selector import (
    EnvironmentRow,
    MachineSelector,
    environment_row,
    is_tested,
)
from composeui_hpc.runner.machines import EnvironmentChoice, MachineChoice, choose_machine
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    WSL,
    Environment,
    Local,
    LocalPath,
    Machine,
    Resources,
)
from tests.app.runs import DEADLINE_S, App, request

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.runner.model import RunRequest


@define_view
class ChoiceMainView(MainView):
    """The views before a run, in a main view."""

    selector: MachineSelector = Factory(MachineSelector)
    preview: SubmissionPreview = Factory(SubmissionPreview)
    resources: ResourcesDialog = Factory(ResourcesDialog)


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
        # Test connection reads no version of this computer on Windows
        EnvironmentRow(
            "old — version unknown",
            "" if sys.platform == "win32" else "Test the connection to read its version.",
        ),
    ]
    assert selector.content.environments.selected_rows == [0]
    selector.content.environments.selected_rows = [1]
    selector.accept()
    assert chosen == [("local", "dev")]


@pytest.mark.parametrize(
    ("kind", "note"),
    [
        (Local(), ""),
        (SSH(address="server", cores=(0,)), "Test the connection to read its version."),
    ],
)
def test_on_windows_this_computer_s_unknown_version_asks_for_no_test(
    kind: Local | SSH, note: str
) -> None:
    """Test connection reads no version of this computer on Windows: it isn't asked for there."""
    environment = Environment(name="old", path=PurePosixPath("/opt/old"))

    row = environment_row(environment, (), _machine("m", kind, environment), windows=True)

    assert row == EnvironmentRow("old — version unknown", note)


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        (MachineChoice("server", environment=EnvironmentChoice("stable")), ("server", "stable")),
        # moved to another name on the same host, and the environment renamed: its version
        (
            MachineChoice("old name", "server", EnvironmentChoice("gone", "18.1.4")),
            ("server", "stable"),
        ),
        # the machine without the environment: its first one
        (MachineChoice("server", environment=EnvironmentChoice("gone")), ("server", "dev")),
        (MachineChoice("server"), ("server", "dev")),
        # a machine not in the list: the first one
        (MachineChoice("cluster", "cluster.example.org"), ("local", "dev")),
        (None, ("local", "dev")),
    ],
)
def test_the_dialog_opens_on_the_study_s_choice_and_choose_keeps_it(
    main_view: ChoiceMainView,
    machines: tuple[Machine, ...],
    choice: Optional[MachineChoice],
    expected: tuple[str, str],
) -> None:
    """The study's machine and environment are selected: "Choose" without a click keeps them.

    Without the choice among the machines, the first machine and environment are selected.
    """
    stable = attrs.evolve(DEV, name="stable", version="18.1.4")
    shown = (machines[0], attrs.evolve(machines[1], environments=(DEV, stable)))
    selector = main_view.selector
    chosen: list[tuple[str, str]] = []
    selector.chosen.connect(lambda machine, environment: chosen.append((machine, environment)))

    selector.choose(shown, choice=choice)
    selector.accept()
    main_view.jobs.wait(DEADLINE_S, until=lambda: not selector.checking.is_running)

    assert chosen == [expected]


def test_a_refusal_is_forgotten_when_the_dialog_opens_again(
    main_view: ChoiceMainView,
) -> None:
    """The choice selected as the dialog opens again is checked: "Choose" isn't blocked."""
    local = _machine("local", Local(), DEV)
    shown = (_machine("bare", Local()), local)
    selector = main_view.selector
    selector.choose(shown)
    assert "bare has no environment" in _refusal(selector)
    selector.reject()

    selector.choose(shown, choice=choose_machine(local, DEV))

    assert selector.can_accept
    assert selector.log_view.log_message == ""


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


def _resources(app: App) -> ResourcesDialog:
    assert isinstance(app.main_view, ChoiceMainView)
    return app.main_view.resources


def test_the_resources_show_the_request_s_and_continue_gives_the_new_ones(
    preview_app: App,
) -> None:
    """Each field shows the request's own; "Continue" gives the request with the new ones.

    A field left as it was, such as the allowed cores, keeps the request's own.
    """
    dialog = _resources(preview_app)
    chosen: list[RunRequest] = []
    dialog.chosen.connect(chosen.append)
    first = attrs.evolve(
        request(),
        resources=Resources(
            threads=2, memory_mb=4096, time_limit_s=5430, allowed_cores=(0, 1, 2, 4)
        ),
    )
    provider = preview_app.jobs.provider("server")

    dialog.edit(first, provider)
    form = dialog.content
    assert form.notice.text == "On server, with dev."
    assert [form.threads.value, form.ranks.value] == [2, 0]
    assert [form.memory.text, form.time_limit.text] == ["4 GB", "1 h 30 min 30 s"]
    assert form.allowed_cores.text == "0-2,4"
    form.memory.text = "8 GB"
    form.time_limit.text = ""
    dialog.accept()
    dialog.edit(first, provider)
    form.allowed_cores.text = ""
    dialog.accept()

    assert chosen == [
        attrs.evolve(
            first, resources=Resources(threads=2, memory_mb=8192, allowed_cores=(0, 1, 2, 4))
        ),
        attrs.evolve(first, resources=attrs.evolve(first.resources, allowed_cores=None)),
    ]


@pytest.mark.parametrize(
    ("field", "text", "refusal"),
    [
        pytest.param("threads", None, "- Give the threads and the MPI ranks.", id="no-threads"),
        pytest.param(
            "threads", 0, "- These resources can't be: 'threads' must be >= 1: 0", id="0-threads"
        ),
        pytest.param(
            "threads",
            4,
            "- This run can't start: The run takes 4 cores, and the machine server has 2. "
            "Ask for fewer threads or ranks.",
            id="more-than-the-machine",
        ),
        pytest.param("memory", "8 GiB", "- Write the memory as 8 GB or 512 MB.", id="memory"),
        pytest.param(
            "time_limit",
            "2 hours",
            "- Write the time limit as 2 h, 90 min or 1 h 30 min.",
            id="time",
        ),
        pytest.param(
            "allowed_cores",
            "1-0",
            "- Write the allowed cores as taskset does, such as 0-7,32-39.",
            id="allowed-cores",
        ),
        pytest.param(
            "allowed_cores",
            "1-2",
            "- This run can't start: The allowed cores 2 aren't cores of the machine server, "
            "which runs on 0-1. Allow only cores of the machine.",
            id="allowed-cores-off-the-machine",
        ),
    ],
)
def test_resources_that_the_machine_refuses_say_why_and_can_t_continue(
    preview_app: App, field: str, text: Union[int, str, None], refusal: str
) -> None:
    """Each change is checked, by the machine last: a refused run doesn't continue."""
    preview_app.machine = attrs.evolve(preview_app.machine, kind=Local(cores=(0, 1)))
    dialog = _resources(preview_app)
    chosen: list[RunRequest] = []
    dialog.chosen.connect(chosen.append)
    dialog.edit(request(), preview_app.jobs.provider("server"))
    form = dialog.content

    if field == "threads":
        assert not isinstance(text, str)
        form.threads.value = text
    else:
        assert isinstance(text, str)
        getattr(form, field).text = text
    dialog.accept()

    assert dialog.log_view.log_message == refusal
    assert chosen == []


@pytest.mark.parametrize(
    ("text", "mb"),
    [
        ("512 MB", 512),
        ("8gb", 8192),
        (" 1.5 GB ", 1536),
        ("0.5 MB", None),
        ("0 GB", None),
        ("8", None),
        ("GB", None),
        ("-1 GB", None),
    ],
)
def test_a_memory_is_read_in_mb_or_gb(text: str, mb: Optional[int]) -> None:
    """A whole number of MB from 1, in MB or GB; 1 GB is 1024 MB."""
    if mb is None:
        with pytest.raises(ValueError, match="Not a"):
            memory_value(text)
    else:
        assert memory_value(text) == mb


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("2 h", 7200),
        ("90min", 5400),
        ("1 h 30 min 5 s", 5405),
        ("0 s", None),
        ("90", None),
        ("2 hours", None),
        ("1 h -5 min", None),
    ],
)
def test_a_time_limit_is_read_in_hours_minutes_and_seconds(
    text: str, seconds: Optional[int]
) -> None:
    """Each part has its unit; a time of 0 s sets no limit, and is refused."""
    if seconds is None:
        with pytest.raises(ValueError, match=r"Not a time|of 0 s"):
            duration_value(text)
    else:
        assert duration_value(text) == seconds


@given(st.integers(min_value=1, max_value=10**8))
def test_a_memory_shown_reads_back_the_same(mb: int) -> None:
    """The text that a field shows gives back its memory."""
    assert memory_value(memory_text(mb)) == mb


@given(st.integers(min_value=1, max_value=10**8))
def test_a_time_limit_shown_reads_back_the_same(seconds: int) -> None:
    """The text that a field shows gives back its time limit, to the second."""
    assert duration_value(time_text(seconds)) == seconds


# ---------------------------------------------------------------------------------------------
# In the app's language


def test_the_choice_of_a_machine_shows_in_the_app_s_language(
    main_view: ChoiceMainView,
    machines: tuple[Machine, ...],
    monkeypatch: pytest.MonkeyPatch,
    speak_french: Callable[[MainView, Mapping[str, str]], None],
) -> None:
    """Each state with its reason, each note, the title and the refusal; the cells follow it."""
    monkeypatch.setenv("FAKE_SSH_FAIL", "host_unknown")
    catalog = {
        "SSH": "Par SSH",
        "Not reachable: {reason}": "Injoignable : {reason}",
        "the host is unknown": "hôte inconnu",
        "Environments on {machine}": "Environnements sur {machine}",
        "{name} — version unknown": "{name} — version inconnue",
        "Test the connection to read its version.": "Testez la connexion.",
        "{machine} doesn't answer: check again once it can be reached.": (
            "{machine} ne répond pas."
        ),
    }
    speak_french(main_view, catalog)
    selector = main_view.selector

    selector.choose(machines)
    main_view.jobs.wait(DEADLINE_S, until=lambda: not selector.checking.is_running)
    content = selector.content
    content.machines.selected_rows = [1]
    content.machines.selection_changed.emit([1])

    assert content.machines.rows[1] == ["server", "Par SSH", "Injoignable : hôte inconnu"]
    assert content.title.text == "Environnements sur server"
    assert content.environments.rows == [["dev — version inconnue", "Testez la connexion."]]
    assert _refusal(selector) == "- server ne répond pas."
    main_view.set_language("en")
    assert content.machines.rows[1][2] == "Not reachable: the host is unknown"


def test_the_preview_and_the_resources_show_in_the_app_s_language(
    preview_app: App, speak_french: Callable[[MainView, Mapping[str, str]], None]
) -> None:
    """What each dialog says of the run, and why it is refused."""
    catalog = {
        "run.sh on {machine}. The run's ID and its folder are drawn again when it starts.": (
            "run.sh sur {machine}."
        ),
        "This run can't start: {error}": "Ce calcul ne peut pas démarrer : {error}",
        "The machine refuses this run.": "La machine refuse ce calcul.",
        "On {machine}, with {environment}.": "Sur {machine}, avec {environment}.",
        "Write the memory as 8 GB or 512 MB.": "Écrivez la mémoire comme 8 GB ou 512 MB.",
        "Give the threads and the MPI ranks.": "Donnez les threads et les rangs MPI.",
    }
    assert isinstance(preview_app.main_view, ChoiceMainView)
    speak_french(preview_app.main_view, catalog)
    preview, dialog = preview_app.main_view.preview, preview_app.main_view.resources
    provider = preview_app.jobs.provider("server")

    preview.preview(request(), provider)
    assert preview.content.notice.text == "run.sh sur server."
    preview.preview(attrs.evolve(request(), environment="missing"), provider)
    assert preview.content.notice.text.startswith("Ce calcul ne peut pas démarrer : ")
    preview.accept()
    assert preview.log_view.log_message == "- La machine refuse ce calcul."

    dialog.edit(request(), provider)
    assert dialog.content.notice.text == "Sur server, avec dev."
    dialog.content.memory.text = "8 GiB"
    dialog.accept()
    assert dialog.log_view.log_message == "- Écrivez la mémoire comme 8 GB ou 512 MB."
    dialog.content.threads.value = None
    dialog.accept()
    assert dialog.log_view.log_message == "- Donnez les threads et les rangs MPI."

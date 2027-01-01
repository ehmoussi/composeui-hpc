"""Record logins from Test connection, as traces of `LoginScreen.tla`.

Each trace clicks and types in the real `MachinesScreen` and its Test connection, without a toolkit.
The fake `ssh` of `composeui_hpc.testing` plays two machines, which ask for a password, then a code.
After each step, the trace reads the views: the machine selected, the question that shows, and the
one that the text typed is meant for. It writes them with the spec's variable names: a line of JSON
per step.
The user always types the right answer to the question that they read. So a machine that refuses
one got the answer to another question, which shows as `wrong`. `check_specs.py` then asks
everystate whether the spec allows each trace.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from attrs import Factory
from composeui.core.application import ModelApplication
from composeui.core.model import Model
from composeui.core.study import new_study
from composeui.core.view import MainView, define_view

from composeui_hpc.app.views import MachinesScreen
from composeui_hpc.runner.login import close_connection
from composeui_hpc.runner.model import ALL_CORES, SSH, Machine
from composeui_hpc.testing import fake_ssh

_DEADLINE_S = 60
#: what each machine asks, in order: the numbers of the spec's questions come from it
_ANSWERS = {"Password:": "secret", "Code:": "123456"}


@define_view
class _MainView(MainView):
    machines: MachinesScreen = Factory(MachinesScreen)


def _machine(name: str) -> Machine:
    return Machine(
        name=name,
        kind=SSH(address=name, cores=ALL_CORES),
        workspace=PurePosixPath("/nowhere"),
        tmpdir=PurePosixPath("/nowhere"),
    )


class _Trace:
    """The app, its user, and the lines of its trace."""

    def __init__(self) -> None:
        app = ModelApplication(build_main_view=_MainView, build_model=Model)
        self.main_view, self.model = app.main_view, app.model
        self.screen = app.main_view.machines
        self.screen.show([_machine("a"), _machine("b")])
        self.view = self.screen.connection
        self.view.can_log_in = True
        self.lines: list[dict[str, Any]] = []
        self.machine = "a"
        self.started = 0
        self.wrong = False
        self.test("a")

    def log(self) -> None:
        """Write what the user sees."""
        none = {"job": 0, "question": 0}
        shown, typed = none, none
        if self.view.answer.is_visible:
            number = list(_ANSWERS).index(self.view.answer.text) + 1
            shown = {"job": self.started, "question": number}
        if self.view.answer.content.text:
            typed = shown
        self.wrong = self.wrong or self.view.outcome.text.startswith("The login failed")
        state = {
            "screen": self.machine,
            "started": self.started,
            "shown": shown,
            "typed": typed,
            "wrong": self.wrong,
        }
        self.lines.append({"state": state})

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the job's messages to the main thread until ``until()`` is true."""
        self.main_view.jobs.wait(_DEADLINE_S, until=until)
        if not until():
            raise TimeoutError

    def ends(self) -> None:
        """Wait for the end of what runs."""
        self.wait(lambda: not self.view.task.is_running)
        self.log()

    def test(self, name: str) -> None:
        """Test the machine ``name``, which ends what goes on."""
        self.machine = name
        self.view.start(_machine(name))
        self.log()
        self.ends()

    def select(self, name: str) -> None:
        """Select the machine ``name`` in the table, without a test."""
        self.machine = name
        self.screen.machines.selected_ids = [name]
        self.screen.machines.selection_changed.emit([name])
        self.log()

    def log_in(self) -> None:
        """Click "Log in…"."""
        self.view.login.log_in.clicked.emit()
        self.started += 1
        self.log()

    def asked(self, text: str) -> None:
        """Wait for the window of the question ``text``."""
        self.wait(lambda: self.view.answer.is_visible and self.view.answer.text == text)
        self.log()

    def type(self) -> None:
        """Type the answer to the question that shows."""
        self.view.answer.content.text = _ANSWERS[self.view.answer.text]
        self.log()

    def answer(self) -> None:
        """Press "Answer", twice."""
        self.view.answer.accept()
        self.view.answer.accept()
        self.log()

    def answer_all(self) -> None:
        """Answer each question, to the end of the login and of the test after it."""
        for text in _ANSWERS:
            self.asked(text)
            self.type()
            self.answer()
        self.ends()


def _answered(trace: _Trace) -> None:
    """Log in, log out, and log in again."""
    trace.log_in()
    trace.answer_all()
    close_connection(_machine("a"))
    trace.test("a")
    trace.log_in()
    trace.answer_all()


def _canceled(trace: _Trace) -> None:
    """Cancel in the window while typing the code, then log in."""
    trace.log_in()
    trace.asked("Password:")
    trace.type()
    trace.answer()
    trace.asked("Code:")
    trace.type()
    trace.view.answer.reject()
    trace.log()
    trace.ends()
    trace.log_in()
    trace.answer_all()


def _stopped(trace: _Trace) -> None:
    """Stop before the first question shows, then log in."""
    trace.log_in()
    trace.view.stop()
    trace.log()
    trace.ends()
    trace.log_in()
    trace.answer_all()


def _other_machine(trace: _Trace) -> None:
    """Test another machine while typing the password of the first, then log in to it."""
    trace.log_in()
    trace.asked("Password:")
    trace.type()
    trace.test("b")
    trace.log_in()
    trace.answer_all()


def _left(trace: _Trace) -> None:
    """Select another machine while typing, wait for the end, then log in to the first again."""
    trace.log_in()
    trace.asked("Password:")
    trace.type()
    trace.select("b")
    trace.ends()
    trace.test("a")
    trace.log_in()
    trace.answer_all()


def _other_study(trace: _Trace) -> None:
    """Make a new study while typing, then test and log in."""
    trace.log_in()
    trace.asked("Password:")
    trace.type()
    new_study(trace.main_view, trace.model)
    trace.log()
    trace.test("a")
    trace.log_in()
    trace.answer_all()


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in (_answered, _canceled, _stopped, _other_machine, _left, _other_study):
        name = steps.__name__.strip("_")
        with fake_ssh(folder / name) as ssh:
            ssh.require_login(password="secret", code="123456")  # noqa: S106 (the fake's)
            trace = _Trace()
            steps(trace)
            trace.main_view.jobs.wait(_DEADLINE_S)
            trace.model.close()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files

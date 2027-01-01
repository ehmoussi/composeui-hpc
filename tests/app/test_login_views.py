"""The logins of Test connection: its buttons, the window of each question, and its answers.

The fake ``ssh`` plays a machine that asks for a password, or for a code after it. The main view
has no toolkit: a test answers through the dialogs, as a click does. ``specs/LoginScreen.tla``
holds the orders of these clicks.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional, cast

import attrs
import pytest
from composeui.core.application import ModelApplication
from composeui.core.jobs import Job
from composeui.core.model import Model
from composeui.core.study import new_study, open_study, save_study
from composeui.core.view import ButtonView, MainView, TextRole, child, define_view

from composeui_hpc.app.login import AskedQuestion
from composeui_hpc.app.views import TestConnection
from composeui_hpc.app.views.connection import host_key_text
from composeui_hpc.runner.check import CheckStep
from composeui_hpc.runner.hooks import ExtraCheck
from composeui_hpc.runner.login import LoginQuestion, close_connection, open_connection
from composeui_hpc.runner.model import SSH, Command, Environment, Local
from composeui_hpc.runner.transport import SSHTransport
from composeui_hpc.runner.transport.ssh import login_mark
from composeui_hpc.testing import FakeSSH
from tests.app.runs import DEADLINE_S, end_jobs

if TYPE_CHECKING:
    from collections.abc import Iterator

    from composeui_hpc.runner.model import Machine
    from composeui_hpc.testing import SSHFailure

pytestmark = [
    pytest.mark.skipif(
        sys.platform != "linux", reason="Test connection needs Linux, its tools and /proc"
    ),
    pytest.mark.parametrize("machine", ["ssh"], indirect=True),
]

PASSWORD = "hunter2-of-the-test"  # noqa: S105 (the fake's)
HOST_KEY = (
    "The authenticity of host 'server (203.0.113.7)' can't be established.\n"
    "ED25519 key fingerprint is SHA256:abc.\n"
    "Are you sure you want to continue connecting (yes/no/[fingerprint])?"
)

MOVED = (
    "Warning: the ED25519 host key for 'server' differs from the key for the IP address '::1'\n"
    "Offending key for IP in /home/user/.ssh/known_hosts:3\n"
    "Are you sure you want to continue connecting (yes/no)?"
)


@define_view
class LoginMainView(MainView):
    """An app on its user's computer: Test connection lets them log in."""

    extension = ".login"
    connection: TestConnection = child(TestConnection, can_log_in=True)


class LoginApp:
    """The main view, its Test connection, and the clicks of its user."""

    def __init__(self) -> None:
        """Build the app; nothing runs yet."""
        app = ModelApplication(build_main_view=LoginMainView, build_model=Model)
        self.main_view, self.model = app.main_view, app.model

    @property
    def view(self) -> TestConnection:
        """Return Test connection."""
        return self.main_view.connection

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the jobs' results to the main thread until ``until()`` is true."""
        self.main_view.jobs.wait(DEADLINE_S, until=until)
        assert until()

    def test(self, machine: Machine) -> None:
        """Test ``machine`` to its end."""
        self.view.start(machine)
        self.ends()

    def ends(self) -> None:
        """Wait until nothing runs: a login that works also waits for the test after it."""
        self.wait(lambda: not self.view.task.is_running)

    def click(self, button: ButtonView) -> None:
        """Click ``button``, which must show."""
        assert self.view.login.is_visible
        assert button.is_visible
        button.clicked.emit()

    def asked(self, text: Optional[str] = None) -> None:
        """Wait until the window of a question shows, with ``text``."""
        answer = self.view.answer
        self.wait(lambda: answer.is_visible and text in {None, answer.text})

    def answer(self, text: str) -> None:
        """Type ``text`` in the window of the question, and press "Answer"."""
        assert self.view.answer.is_visible
        self.view.answer.content.text = text
        self.view.answer.accept()

    def shown(self) -> list[str]:
        """Return the buttons of the login that show."""
        row = self.view.login
        buttons = {
            "log in": row.log_in,
            "install": row.install_key,
            "disconnect": row.disconnect,
        }
        return [name for name, button in buttons.items() if row.is_visible and button.is_visible]


@pytest.fixture
def app(fake_ssh: Path) -> Iterator[LoginApp]:
    """Return an app; the threads of its jobs end before the fake ``ssh`` goes."""
    del fake_ssh  # requested for its end, after the app's: a login left would reach the real one
    app = LoginApp()
    yield app
    end_jobs(app.main_view)
    app.model.close()


@pytest.fixture
def ssh(fake_ssh: Path) -> FakeSSH:
    """Return the control of the fake ``ssh``."""
    return FakeSSH(fake_ssh)


@pytest.fixture
def server(machine: Machine, ssh: FakeSSH) -> Machine:
    """Return a machine that asks for a password, and that passes its test after it."""
    ssh.require_login(password=PASSWORD)
    Path(machine.workspace.as_posix()).chmod(0o700)
    return attrs.evolve(machine, environments=())


def _passed(app: LoginApp) -> bool:
    return any(result.step is CheckStep.workspace for result in app.view.steps.items)


def test_a_login_opens_the_connection_then_the_test_starts_again(
    app: LoginApp, server: Machine
) -> None:
    """After it, the user can install their key or disconnect: the key alone isn't enough.

    The app's own checks run again too.
    """
    app.view.start(server, _Checks())
    app.ends()
    assert app.shown() == ["log in", "install"]

    app.click(app.view.login.log_in)
    assert app.view.outcome.text == "Logging in…"
    assert app.view.outcome.role is TextRole.BODY  # no longer the error of the test
    app.asked("Password:")
    assert app.view.answer.title == "Log in to server"
    assert app.shown() == []
    app.answer(PASSWORD)
    app.ends()

    assert _passed(app)
    assert "the app's own" in [getattr(result, "subject", "") for result in app.view.steps.items]
    assert app.shown() == ["install", "disconnect"]


class _Checks:
    """An app with a check of its own, which passes."""

    caps_memory = False

    def version_probe(self, environment: Environment) -> None:
        del environment

    def extra_checks(self, machine: Machine) -> tuple[ExtraCheck, ...]:
        del machine
        return (ExtraCheck(name="the app's own", command=Command("true")),)


@pytest.mark.usefixtures("machine")
def test_an_answer_given_just_before_a_stop_still_goes() -> None:
    """Else it would stay in the question, which the task keeps."""
    question = AskedQuestion(LoginQuestion("Password:", is_host_key=False))
    canceled = cast("Job[Any, Any]", _Canceled())
    question.answer(PASSWORD)

    assert question.wait(canceled) == PASSWORD
    assert question.wait(canceled) is None


def test_each_question_has_a_window_and_an_empty_field_of_its_own(
    app: LoginApp, server: Machine, ssh: FakeSSH
) -> None:
    """The code comes after the password, which has left the field."""
    ssh.require_login(password=PASSWORD, code="123456")
    app.test(server)
    app.click(app.view.login.log_in)
    app.asked("Password:")

    app.answer(PASSWORD)

    assert not app.view.answer.is_visible
    assert app.view.answer.content.text == ""
    app.asked("Code:")
    assert app.view.answer.content.text == ""
    app.answer("123456")
    app.ends()
    assert _passed(app)


def test_a_wrong_password_says_so_and_lets_the_user_try_again(
    app: LoginApp, server: Machine
) -> None:
    """``ssh`` asks three times, then the same buttons come back."""
    app.test(server)
    app.click(app.view.login.log_in)
    for _ in range(3):
        app.asked()
        app.answer("wrong")
    app.ends()

    assert app.view.outcome.role is TextRole.ERROR
    assert app.view.outcome.text.startswith("The login failed: the login was refused.\n")
    assert app.shown() == ["log in", "install"]


def test_install_my_key_leaves_no_button(app: LoginApp, server: Machine) -> None:
    """The key alone is then enough: the next test needs no person, and offers nothing."""
    app.test(server)
    app.click(app.view.login.install_key)
    assert app.view.outcome.text == "Installing your key…"
    app.asked()
    app.answer(PASSWORD)
    app.ends()

    assert _passed(app)
    assert app.shown() == []
    close_connection(server)
    app.test(server)
    assert _passed(app)


def test_a_key_that_doesn_t_replace_the_code_says_so(
    app: LoginApp, server: Machine, ssh: FakeSSH
) -> None:
    """The key is installed, the machine still asks: the connection stays, to close."""
    ssh.require_login(password=PASSWORD, code="123456", with_key=["code"])
    app.test(server)
    app.click(app.view.login.install_key)
    app.asked("Password:")
    app.answer(PASSWORD)
    app.asked("Code:")
    app.answer("123456")
    app.ends()

    assert app.view.outcome.role is TextRole.WARNING
    assert app.view.outcome.text == "The key is installed, but server still asks for a person."
    assert app.shown() == ["install", "disconnect"]


def test_a_key_that_can_t_be_installed_leaves_the_connection_to_close(
    app: LoginApp, server: Machine, fake_ssh: Path
) -> None:
    """The login worked: the user must see the connection that it left open."""
    (fake_ssh / ".ssh").touch()  # a file: no folder for the keys
    app.test(server)
    app.click(app.view.login.install_key)
    app.asked()
    app.answer(PASSWORD)
    app.ends()

    assert app.view.outcome.role is TextRole.ERROR
    assert "The key can't be installed" in app.view.outcome.text
    assert app.shown() == ["install", "disconnect"]


def test_a_connection_that_drops_before_the_key_is_there_can_open_again(
    app: LoginApp, server: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another app disconnects meanwhile: no key was installed, and nothing is open."""

    def drops(*_args: object) -> None:
        close_connection(server)
        transport = SSHTransport("server")
        transport.run(["true"], timeout=DEADLINE_S)

    monkeypatch.setattr("composeui_hpc.runner.keys._add", drops)
    app.test(server)
    app.click(app.view.login.install_key)
    app.asked()
    app.answer(PASSWORD)
    app.ends()

    assert app.view.outcome.role is TextRole.ERROR
    assert app.shown() == ["log in", "install"]


def test_a_stop_after_the_key_is_installed_says_what_was_done(
    app: LoginApp, server: Machine, ssh: FakeSSH
) -> None:
    """The user stops too late: the key is on the machine, and the connection is open."""
    ssh.require_login(password=PASSWORD, code="123456", with_key=["code"])
    app.test(server)
    app.click(app.view.login.install_key)
    app.asked("Password:")
    app.answer(PASSWORD)
    app.asked("Code:")
    app.answer("123456")
    app.view.stop()
    app.ends()

    assert app.view.outcome.text == "The key is installed, but server still asks for a person."
    assert app.shown() == ["install", "disconnect"]


def test_a_stop_of_the_test_after_a_login_shows_the_open_connection(
    app: LoginApp, server: Machine
) -> None:
    """The test stops, not the connection."""
    open_connection(server, lambda _question: PASSWORD)
    app.view.start(server)
    app.view.stop()
    app.ends()

    assert app.view.outcome.text == "Test stopped."
    assert app.shown() == ["install", "disconnect"]


@pytest.mark.parametrize("end", ["\n", "\r\n"])
def test_a_password_copied_with_the_end_of_its_line_logs_in(
    app: LoginApp, server: Machine, end: str
) -> None:
    """Qt's field keeps a line break that the user pastes."""
    app.test(server)
    app.click(app.view.login.log_in)
    app.asked()
    app.answer(PASSWORD + end)
    app.ends()

    assert _passed(app)


@pytest.mark.parametrize("answer", ["two\nlines", "\ud800"])
def test_an_answer_that_ssh_can_t_get_is_in_no_error(
    app: LoginApp, server: Machine, caplog: pytest.LogCaptureFixture, answer: str
) -> None:
    """ComposeUI would log and keep the error, whose traceback holds the answer."""
    app.test(server)
    app.click(app.view.login.log_in)
    app.asked()
    app.answer(answer)
    app.ends()

    assert app.view.outcome.text == "An answer is one line of text."
    assert app.view.task.error is None
    assert caplog.text == ""
    assert app.shown() == ["log in", "install"]


def test_a_connection_that_hangs_can_still_be_closed(
    app: LoginApp,
    server: Machine,
    on_path: Callable[[str, str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ssh`` says at once that no connection is open: one that says nothing is."""
    monkeypatch.setattr("composeui_hpc.runner.login._CHECK_S", 0.2)
    fake = _which_ssh()
    open_connection(server, lambda _question: PASSWORD)
    on_path("ssh", f'case "$*" in *"-O check"*) exec sleep 60;; esac\nexec {fake} "$@"\n')

    app.test(server)

    assert app.shown() == ["install", "disconnect"]


def test_a_test_without_ssh_keeps_its_help(
    app: LoginApp, server: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also for a machine that needs a person, whose connection ``ssh`` can't tell."""
    open_connection(server, lambda _question: PASSWORD)
    path = os.environ["PATH"]
    monkeypatch.setenv("PATH", "/nowhere")

    app.test(server)
    monkeypatch.setenv("PATH", path)

    assert app.view.outcome.text == "The ssh command isn't installed on your computer."


def test_the_test_that_a_handler_starts_has_its_own_buttons(
    app: LoginApp, server: Machine, ssh: FakeSSH
) -> None:
    """An app can test its machines in turn, each once it hears of the cores of the one before.

    The versions are those of its machine too.
    """
    open_connection(server, lambda _question: PASSWORD)
    hooks = _Versions()
    other = attrs.evolve(server, name="other", kind=SSH(address="other", cores=(0,)))
    shown: list[list[str]] = []

    def test_other(*_: object) -> None:
        if app.view.machine != other:
            ssh.fail("timeout")
            app.view.start(other)

    app.view.cores_found.connect(test_other)
    app.view.task.finished.connect(lambda _outcome: shown.append(app.shown()))
    environment = Environment(name="dev", path=PurePosixPath("/usr"), version="1")
    app.view.start(attrs.evolve(server, environments=(environment,)), hooks)
    app.ends()

    assert shown == [[], []]
    assert not app.view.versions.is_visible


class _Versions:
    """A solver that is now at the version 2."""

    caps_memory = False

    def version_probe(self, environment: Environment) -> Command:
        del environment
        return Command("echo", ("2",))

    def extra_checks(self, machine: Machine) -> tuple[()]:
        del machine
        return ()


def test_disconnect_closes_the_connection(app: LoginApp, server: Machine) -> None:
    """The steps of the test go, as they were those of the open connection."""
    open_connection(server, lambda _question: PASSWORD)
    app.test(server)
    assert _passed(app)

    app.click(app.view.login.disconnect)
    assert app.view.outcome.text == "Disconnecting…"
    app.ends()

    assert app.view.outcome.text == "Disconnected."
    assert app.view.steps.items == []
    assert app.shown() == ["log in", "install"]
    app.test(server)
    assert app.view.outcome.text == "No connection to server is open. Click “Log in…”."
    assert app.view.outcome.role is TextRole.WARNING
    assert app.shown() == ["log in", "install"]


@pytest.mark.parametrize("button", ["log_in", "install_key"])
def test_cancel_in_the_window_ends_the_login_at_once(
    app: LoginApp, server: Machine, button: str
) -> None:
    """The login waits for the user alone: nothing else would end it."""
    app.test(server)
    app.click(getattr(app.view.login, button))
    app.asked()
    app.view.answer.content.text = PASSWORD

    start = time.monotonic()
    app.view.answer.reject()
    assert app.view.answer.content.text == ""
    app.ends()

    assert time.monotonic() - start < DEADLINE_S / 2
    assert app.view.outcome.text == "Login stopped."
    assert app.shown() == ["log in", "install"]
    assert not login_mark("server").exists()


def test_a_second_click_answers_nothing(app: LoginApp, server: Machine, ssh: FakeSSH) -> None:
    """Else the code's question, which comes next, would get the password."""
    ssh.require_login(password=PASSWORD, code="123456")
    app.test(server)
    app.click(app.view.login.log_in)
    app.asked("Password:")

    app.answer(PASSWORD)
    app.view.answer.content.text = PASSWORD
    app.view.answer.accept()

    app.asked("Code:")
    app.answer("123456")
    app.ends()
    assert _passed(app)


def test_the_test_of_another_machine_closes_the_question(
    app: LoginApp, server: Machine, ssh: FakeSSH
) -> None:
    """What the user typed goes nowhere, and the login of the first machine ends."""
    app.test(server)
    app.click(app.view.login.log_in)
    app.asked()
    app.view.answer.content.text = PASSWORD

    ssh.fail("timeout")
    other = attrs.evolve(server, name="other", kind=SSH(address="other", cores=(0,)))
    app.view.start(other)

    assert not app.view.answer.is_visible
    assert app.view.answer.content.text == ""
    app.ends()
    assert app.view.title.text == "Test connection: other"
    assert app.view.outcome.text == "other didn't answer."
    assert app.shown() == []
    assert not login_mark("server").exists()


def test_a_question_that_comes_after_a_cancel_never_shows(
    app: LoginApp, server: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job posts it before the cancel, and the main thread gets it after."""
    posted = threading.Event()
    report = cast("Callable[[object, object], None]", vars(Job)["report_progress"])

    def noted(job: object, value: object) -> None:
        report(job, value)
        if isinstance(value, AskedQuestion):
            posted.set()

    monkeypatch.setattr(Job, "report_progress", noted)
    app.test(server)
    app.click(app.view.login.log_in)
    shown: list[bool] = []
    app.view.task.progress_reported.connect(lambda _: shown.append(app.view.answer.is_visible))
    # the job's thread has asked; nothing has reached the main thread, which stays here
    assert posted.wait(DEADLINE_S)

    app.view.stop()
    app.ends()

    assert shown == [False]
    assert not app.view.answer.is_visible
    assert app.view.outcome.text == "Login stopped."


@pytest.mark.parametrize("opens", [True, False], ids=["Open", "New"])
def test_another_study_closes_the_question_and_leaves_no_button(
    app: LoginApp, server: Machine, tmp_path: Path, *, opens: bool
) -> None:
    """The study is saved while the buttons show: none comes back with it."""
    app.test(server)
    study = tmp_path / "study.login"
    save_study(app.main_view, app.model, study)
    late = app.view.login.log_in
    app.click(late)
    app.asked()
    app.view.answer.content.text = PASSWORD

    if opens:
        open_study(app.main_view, app.model, study)
    else:
        new_study(app.main_view, app.model)

    assert not app.view.answer.is_visible
    assert app.view.answer.content.text == ""
    assert app.shown() == []
    late.clicked.emit()
    assert not app.view.task.is_running
    assert app.view.can_log_in


@pytest.mark.parametrize("opens", [True, False], ids=["Open", "New"])
def test_another_study_takes_the_buttons_that_show(
    app: LoginApp, server: Machine, tmp_path: Path, *, opens: bool
) -> None:
    """They are about the test before. What the app allows isn't the study's to change."""
    study = tmp_path / "study.login"
    app.view.can_log_in = False
    save_study(app.main_view, app.model, study)
    app.view.can_log_in = True
    app.test(server)
    assert app.shown() == ["log in", "install"]

    if opens:
        open_study(app.main_view, app.model, study)
    else:
        new_study(app.main_view, app.model)

    assert app.shown() == []
    assert app.view.can_log_in


def test_the_password_is_in_no_study_log_text_or_object(
    app: LoginApp, server: Machine, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Also after a login that failed, whose error ComposeUI keeps until the next run."""
    caplog.set_level(logging.DEBUG)
    study = tmp_path / "study.login"
    app.test(server)
    questions: list[AskedQuestion] = []

    def noted(progress: object) -> None:
        if isinstance(progress, AskedQuestion):
            questions.append(progress)

    app.view.task.progress_reported.connect(noted)
    app.click(app.view.login.log_in)
    app.asked()
    app.view.answer.content.text = PASSWORD
    save_study(app.main_view, app.model, study)  # while the user types
    assert PASSWORD not in repr(app.main_view)
    for _ in range(3):
        app.asked()
        app.answer(f"{PASSWORD}-wrong")
    app.ends()

    assert PASSWORD.encode() not in study.read_bytes()
    assert PASSWORD not in caplog.text
    assert PASSWORD not in app.view.outcome.text
    canceled = cast("Job[Any, Any]", _Canceled())
    assert [question.wait(canceled) for question in questions] == [None] * 3
    assert app.view.task.error is None  # its traceback would hold the answers


class _Canceled:
    """A job that the user stopped: a question gives up, unless an answer waits for it."""

    is_canceled = True


def _put_ssh_that_asks_to_trust(
    on_path: Callable[[str, str], None], fake: str, folder: Path
) -> Path:
    """Make the fake ``ssh`` ask about its host key at each new login; return its answer's file."""
    answer = folder / "trust"
    question = folder / "question"
    question.write_text(HOST_KEY)
    script = f"""case "$*" in
*BatchMode=yes*|*" -G "*|*" -O "*) exec {fake} "$@";;
esac
"$SSH_ASKPASS" "$(cat {question})" > {answer}
[ "$(cat {answer})" = yes ] || {{ echo "Host key verification failed." >&2; exit 255; }}
exec {fake} "$@"
"""
    on_path("ssh", script)
    return answer


def _which_ssh() -> str:
    for folder in os.environ["PATH"].split(os.pathsep):
        if (Path(folder) / "ssh").exists():
            return str(Path(folder) / "ssh")
    raise AssertionError


def test_an_unknown_machine_shows_its_fingerprint_before_the_user_trusts_it(
    app: LoginApp,
    server: Machine,
    on_path: Callable[[str, str], None],
    ssh: FakeSSH,
    tmp_path: Path,
) -> None:
    """Enter cancels the question; "Trust this machine" goes on, to the password here."""
    del ssh
    answer = _put_ssh_that_asks_to_trust(on_path, _which_ssh(), tmp_path)
    app.test(server)
    app.click(app.view.login.log_in)
    trust = app.view.trust
    app.wait(lambda: trust.is_visible)

    assert trust.is_destructive  # the focus, and Enter, go to Cancel
    told, _, compare = trust.text.partition("\n\n")
    assert told.splitlines() == HOST_KEY.splitlines()[:-1]  # buttons answer, not "yes" or "no"
    assert compare.startswith("Compare this fingerprint")
    assert not app.view.answer.is_visible
    trust.accept()
    app.asked("Password:")
    assert answer.read_text() == "yes\n"
    app.answer(PASSWORD)
    app.ends()
    assert _passed(app)


@pytest.mark.usefixtures("machine")
def test_a_known_machine_at_an_address_of_another_shows_no_fingerprint_to_compare() -> None:
    """``ssh`` gives none then, only the files that hold the two keys."""
    text = host_key_text(MOVED)

    assert text.splitlines()[:2] == MOVED.splitlines()[:2]
    assert "Compare" not in text
    assert "administrator" in text


def test_another_machine_closes_the_window_of_an_unknown_one(
    app: LoginApp, server: Machine, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """Its button "Trust this machine" is about the first one: it must trust no other."""
    answer = _put_ssh_that_asks_to_trust(on_path, _which_ssh(), tmp_path)
    app.test(server)
    app.click(app.view.login.log_in)
    app.wait(lambda: app.view.trust.is_visible)
    assert app.view.trust.title == "Log in to server"

    app.view.start(attrs.evolve(server, name="other", kind=SSH(address="other", cores=(0,))))

    assert not app.view.trust.is_visible
    app.ends()
    assert not answer.exists() or answer.read_text() != "yes"


def test_cancel_trusts_no_machine(
    app: LoginApp, server: Machine, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """``ssh`` gets no answer at all."""
    answer = _put_ssh_that_asks_to_trust(on_path, _which_ssh(), tmp_path)
    app.test(server)
    app.click(app.view.login.log_in)
    app.wait(lambda: app.view.trust.is_visible)

    app.view.trust.reject()
    app.ends()

    assert app.view.outcome.text == "Login stopped."
    assert answer.read_text() == ""


@pytest.mark.parametrize(
    ("failure", "shown"),
    [
        ("key_locked", ["log in"]),
        ("key_permissions", []),
        ("host_changed", []),
        ("name_not_found", []),
        ("timeout", []),
        ("refused", []),
        ("connection_lost", []),
    ],
)
def test_the_buttons_follow_why_the_login_failed(
    app: LoginApp, server: Machine, ssh: FakeSSH, failure: SSHFailure, shown: list[str]
) -> None:
    """A password helps no machine out of reach, and never goes to one whose key changed."""
    ssh.fail(failure)

    app.test(server)

    assert app.view.outcome.role is TextRole.ERROR
    assert app.shown() == shown


_NO_KEY = (
    "server accepts none of your keys. Click “Log in…” to use your password, or “Install my key…” "
    "to log in without it from then on."
)
_NEVER_SEEN = (
    "This computer has never connected to server. Click “Log in…” to check its fingerprint and "
    "log in."
)


@pytest.mark.parametrize(
    ("failure", "invitation"), [("login_refused", _NO_KEY), ("host_unknown", _NEVER_SEEN)]
)
def test_a_machine_that_only_needs_a_login_says_what_to_click(
    app: LoginApp, server: Machine, ssh: FakeSSH, failure: SSHFailure, invitation: str
) -> None:
    """Nothing is broken: no error, and no command for a terminal, as a button does it."""
    ssh.fail(failure)

    app.test(server)

    assert app.view.outcome.text == invitation
    assert app.view.outcome.role is TextRole.WARNING
    assert app.shown() == ["log in", "install"]
    assert [step.is_visible for step in app.view.steps.item_views] == [True, False]


def test_without_the_buttons_an_unknown_machine_shows_the_command(
    app: LoginApp, server: Machine, ssh: FakeSSH
) -> None:
    """On the web and on Windows, the terminal is the only way in."""
    app.view.can_log_in = False
    ssh.fail("host_unknown")

    app.test(server)

    assert app.view.outcome.text == "This computer has never connected to server."
    assert app.view.outcome.role is TextRole.ERROR
    assert app.shown() == []
    assert all(step.is_visible for step in app.view.steps.item_views)


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        pytest.param(
            "Connection closed by UNKNOWN port 65535", ["log in", "install"], id="gateway"
        ),
        pytest.param("", [], id="nothing"),
    ],
)
def test_a_gateway_that_asks_shows_the_buttons(
    app: LoginApp,
    server: Machine,
    on_path: Callable[[str, str], None],
    said: str,
    shown: list[str],
) -> None:
    """``ssh`` hides what the gateway answers, but says that the connection closed."""
    on_path("ssh", f"printf '{said}' >&2; exit 255\n")

    app.test(server)

    assert app.view.outcome.text == "ssh couldn't reach server."
    assert app.shown() == shown


def test_a_login_stopped_too_late_shows_its_connection(app: LoginApp, server: Machine) -> None:
    """The answer went before Stop: the user must see that the connection is open."""
    app.test(server)
    app.click(app.view.login.log_in)
    app.asked()
    app.answer(PASSWORD)

    app.view.stop()
    app.ends()

    assert app.shown() == ["install", "disconnect"]


def test_a_login_that_fails_after_a_stop_shows_no_error(app: LoginApp, server: Machine) -> None:
    """The user stopped it: the wrong password no longer matters."""
    app.test(server)
    app.click(app.view.login.log_in)
    for _ in range(3):
        app.asked()
        app.answer("wrong")

    app.view.stop()
    app.ends()

    assert app.view.outcome.text == "Login stopped."
    assert app.view.outcome.role is TextRole.BODY


def test_a_login_that_ssh_can_t_do_says_why(
    app: LoginApp, server: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's state folder is a file here: the machine can't be noted."""
    app.test(server)
    blocked = tmp_path / "blocked"
    blocked.touch()
    monkeypatch.setenv("XDG_STATE_HOME", str(blocked))

    app.click(app.view.login.log_in)
    app.ends()

    assert app.view.outcome.role is TextRole.ERROR
    assert "Not a directory" in app.view.outcome.text
    assert app.shown() == ["log in", "install"]


def test_no_button_shows_unless_the_app_asks_for_them(app: LoginApp, server: Machine) -> None:
    """A web app leaves ``can_log_in`` as it is: its connection would serve all its users."""
    app.view.can_log_in = False

    app.test(server)

    assert app.view.outcome.role is TextRole.ERROR
    assert app.shown() == []


def test_a_click_does_nothing_once_the_app_takes_the_login_back(
    app: LoginApp, server: Machine
) -> None:
    """An app can change ``can_log_in`` while the buttons show, such as for another user."""
    app.test(server)
    app.view.can_log_in = False

    app.click(app.view.login.log_in)

    assert not app.view.task.is_running


def test_a_machine_whose_key_changed_since_its_test_gets_no_other_login(
    app: LoginApp, server: Machine, ssh: FakeSSH
) -> None:
    """It can be an attack: the buttons go, also after a login."""
    app.test(server)
    ssh.fail("host_changed")

    app.click(app.view.login.log_in)
    app.ends()

    assert app.view.outcome.role is TextRole.ERROR
    assert app.shown() == []


def test_this_computer_has_no_button(app: LoginApp, server: Machine) -> None:
    """Its test has no login, even while a connection to another machine is open."""
    open_connection(server, lambda _question: PASSWORD)

    app.test(attrs.evolve(server, kind=Local(cores=(0,))))

    assert _passed(app)
    assert app.shown() == []

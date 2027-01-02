"""The view of Test connection: each step's result as it ends, and what to do about a problem.

It shows what the app gives it and tells the app with its signals: the app gives the machine
to test, and saves the versions that the test found (see "Structure an app" in ComposeUI's
guide).
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Optional

import attrs
from attrs import Factory
from composeui.core.signal import Signal
from composeui.core.translation import TranslatedText, join_text
from composeui.core.view import (
    OMIT,
    Align,
    ButtonVariant,
    ButtonView,
    ContentDialogView,
    DialogKind,
    DialogView,
    HorizontalView,
    InputView,
    LabelView,
    ListView,
    PasswordInputView,
    QtDialog,
    T,
    TextRole,
    VerticalView,
    View,
    child,
    define_view,
)
from typing_extensions import assert_never, override

from composeui_hpc.app.login import (
    AskedQuestion,
    Checked,
    ConnectionAction,
    ConnectionOutcome,
    ConnectionProgress,
    Disconnected,
    LoggedIn,
    LoginFailed,
    Offers,
    Stopped,
    use_connection,
)
from composeui_hpc.app.views.texts import login_invitation, ssh_failure_label
from composeui_hpc.runner.check import (
    CheckFailed,
    CheckResult,
    CheckStep,
    CheckSucceeded,
    CheckWarning,
    found_cores,
    found_versions,
)
from composeui_hpc.runner.hooks import HelpLine, Message
from composeui_hpc.runner.model import Machine

if TYPE_CHECKING:
    from composeui.core.jobs import Task

    from composeui_hpc.runner.hooks import CheckHooks

__all__ = ["TestConnection"]


def translatable(text: str) -> TranslatedText:
    """Return a text of the runner or of the app's checks as one that follows the language.

    The catalogs hold the template of a ``Message``. Its values stay as they are, unless they
    are messages too.
    """
    if not isinstance(text, Message) or not text.values:
        return T(text)
    values = {
        name: translatable(value) if isinstance(value, Message) else value
        for name, value in text.values.items()
    }
    return T(text.template).format(**values)


# one branch per step, so that mypy refuses a new step without its text
def step_label(result: CheckResult) -> str:  # noqa: C901, PLR0911
    """Return the name of the step of ``result``, with its environment or check."""
    step = result.step
    if step is CheckStep.ssh_client:
        return T("SSH client")
    if step is CheckStep.login:
        return T("Login")
    if step is CheckStep.system:
        return T("System and tools")
    if step is CheckStep.scheduler:
        return T("SLURM")
    if step is CheckStep.cores:
        return T("Cores")
    if step is CheckStep.workspace:
        return T("Workspace")
    if step is CheckStep.tmpdir:
        return T("Temporary folder")
    if step is CheckStep.environment:
        return T("Environment {name}").format(name=result.subject)
    if step is CheckStep.extra:
        return T("Check {name}").format(name=translatable(result.subject or ""))
    if step is CheckStep.memory_cap:
        return T("Memory cap")
    if step is CheckStep.ready:
        return T("Ready")
    assert_never(step)


def result_role(result: CheckResult) -> TextRole:
    """Return how the message of ``result`` shows: a success, a warning or an error."""
    if isinstance(result, CheckSucceeded):
        return TextRole.SUCCESS
    if isinstance(result, CheckWarning):
        return TextRole.WARNING
    if isinstance(result, CheckFailed):
        return TextRole.ERROR
    assert_never(result)


@define_view
class HelpLines(ListView[tuple[int, HelpLine]]):
    """The help of a warning or a failure: its text, and each command in a field to copy.

    Each line comes with its place: two lines of a help can be the same.
    """

    @override
    def build_item(self, item: tuple[int, HelpLine]) -> View:
        """Return a field that holds a command, so that the user copies it, or a label."""
        _, line = item
        if line.is_command:
            return InputView(text=line.text)
        return LabelView(text=translatable(line.text))


@define_view
class CheckView(VerticalView):
    """One step's result: its message, the help for a problem, and the command's output."""

    message: LabelView = Factory(LabelView)
    help: HelpLines = child(HelpLines, is_visible=False)
    output: LabelView = child(LabelView, role=TextRole.CAPTION, is_visible=False)

    def show(self, result: CheckResult) -> None:
        """Show ``result``; a success has no help and no output."""
        self.message.text = T("{step}: {message}").format(
            step=step_label(result), message=translatable(result.message)
        )
        self.message.role = result_role(result)
        if isinstance(result, CheckSucceeded):
            self.help.items = []
            self.output.is_visible = False
        else:
            self.help.items = list(enumerate(result.help))
            self.output.text = result.output
            self.output.is_visible = result.output != ""
        # an empty list that shows still takes its spacing in the layout
        self.help.is_visible = len(self.help.items) > 0


@define_view
class CheckList(ListView[CheckResult]):
    """The results of the steps, in the order they ended."""

    @override
    def build_item(self, item: CheckResult) -> View:
        """Return the view of one step's result."""
        view = CheckView()
        view.show(item)
        return view

    @override
    def item_key(self, item: CheckResult) -> object:
        """Return the step and its environment or check: each runs once in a test."""
        return item.step, item.subject


@define_view
class TestButtons(HorizontalView):
    """The actions on the test that runs."""

    align = Align.END

    stop: ButtonView = child(ButtonView, text=T("Stop"), is_enabled=False)


def _going_on(action: ConnectionAction) -> str:
    """Return what shows while ``action`` goes on."""
    if action is ConnectionAction.test:
        return T("Testing…")
    if action is ConnectionAction.log_in:
        return T("Logging in…")
    if action is ConnectionAction.install_key:
        return T("Installing your key…")
    if action is ConnectionAction.disconnect:
        return T("Disconnecting…")
    assert_never(action)


def _stopped(action: ConnectionAction) -> str:
    """Return what shows once the user stopped ``action``."""
    if action is ConnectionAction.test:
        return T("Test stopped.")
    if (
        action is ConnectionAction.log_in
        or action is ConnectionAction.install_key
        or action is ConnectionAction.disconnect
    ):
        return T("Login stopped.")
    assert_never(action)


@define_view
class LoginButtons(HorizontalView):
    """What the user can do about the login to the machine tested."""

    align = Align.END

    disconnect: ButtonView = child(
        ButtonView, text=T("Disconnect"), variant=ButtonVariant.SECONDARY
    )
    install_key: ButtonView = child(
        ButtonView, text=T("Install my key…"), variant=ButtonVariant.SECONDARY
    )
    log_in: ButtonView = child(ButtonView, text=T("Log in…"))


@define_view
class AnswerDialog(ContentDialogView[PasswordInputView]):
    """A question of ``ssh`` whose answer is a secret: a password, a code or a passphrase."""

    content: PasswordInputView = Factory(PasswordInputView)
    accept_text: str = T("Answer")

    @override
    def __attrs_post_init__(self) -> None:
        """Give Qt room for a long password, and for the dialog's title."""
        super().__attrs_post_init__()
        self.qt = QtDialog(size=(480, None))


def host_key_text(text: str) -> str:
    """Return what ``ssh`` says of a machine never seen before, and what the user has to do.

    Its last line, which asks for "yes", "no" or the fingerprint, goes: buttons take its place.
    """
    lines = [line for line in text.splitlines() if not line.startswith("Are you sure")]
    if "fingerprint" in text:
        advice = T(
            "Compare this fingerprint with the one that the machine's administrator gives you. "
            "Trust the machine only if they are the same."
        )
    else:  # a known machine at an address that had another key
        advice = T("Trust the machine only if its administrator tells you why the key differs.")
    return join_text("\n", [*lines, "", advice])


@define_view
class TestConnection(VerticalView):
    """Test connection of one machine: each step as it ends, and the help for a problem.

    ``start`` starts the test of a machine. Each step's result shows as it ends; the commands
    of the help show in fields, for the user to copy. Once the test passes, the versions
    that it found show beside those the machine had, and ``versions_found`` gives them, by
    environment, with the machine's name: the app saves them with the machine.
    ``cores_found`` gives the machine tested and the cores that the account may use, when it
    has no core list and its ``cores`` step passed: the app shows them with
    ``MachinesScreen.show_cores``.

    With ``can_log_in``, buttons show when a person can help: "Log in…" keeps a connection open,
    as ``open_connection`` does, "Install my key…" calls ``install_key``, and "Disconnect" calls
    ``close_connection``. Each question of ``ssh`` opens a dialog, and the test starts again once
    the login works. No answer is kept. Leave it ``False`` in a web app: the connection is the
    server's, and every user of the app would use it. On Windows, no button shows.
    """

    __test__ = False  # a view, not a class of tests for pytest

    title: LabelView = child(LabelView, role=TextRole.SUBTITLE)
    outcome: LabelView = Factory(LabelView)
    # left out of the study: its buttons are about the machine tested in this session
    login: LoginButtons = attrs.field(
        factory=partial(LoginButtons, is_visible=False), metadata={OMIT: True}
    )
    steps: CheckList = Factory(CheckList)
    versions: LabelView = child(LabelView, is_visible=False)
    buttons: TestButtons = Factory(TestButtons)
    versions_found: Signal[str, dict[str, str]] = Factory(Signal[str, dict[str, str]])
    cores_found: Signal[Machine, tuple[int, ...]] = Factory(Signal[Machine, tuple[int, ...]])
    answer: AnswerDialog = Factory(AnswerDialog)
    #: the question about a host key: Enter cancels it
    trust: DialogView = child(
        DialogView,
        kind=DialogKind.CONFIRM,
        accept_text=T("Trust this machine"),
        is_destructive=True,
    )
    #: whether the user can log in from here; a study never changes it
    can_log_in: bool = attrs.field(default=False, metadata={OMIT: True})

    @override
    def __attrs_post_init__(self) -> None:
        """Build the task that runs the test and the logins."""
        super().__attrs_post_init__()
        # one task for all: a login and a test never run at once, and the newer one replaces
        # the other
        task: Task[
            ConnectionOutcome,
            [ConnectionAction, Machine, Optional[CheckHooks]],
            ConnectionProgress,
        ] = self.build_task(use_connection, debounce=0)
        task.changed.connect(self._close_when_over)
        task.progress_reported.connect(self._show)
        task.finished.connect(self._ended)
        task.failed.connect(self._failed)
        task.cancel_with(self.buttons.stop)
        for button, action in (
            (self.login.log_in, ConnectionAction.log_in),
            (self.login.install_key, ConnectionAction.install_key),
            (self.login.disconnect, ConnectionAction.disconnect),
        ):
            button.clicked.connect(partial(self._click, button, action))
        #: the task that runs the test or a login. Not a field: the state never saves it, and its
        #: type can't be read at run time on Python 3.9
        self.task = task
        #: the machine tested last, as the app gave it
        self.machine: Optional[Machine] = None
        self._hooks: Optional[CheckHooks] = None
        self._action = ConnectionAction.test

    def start(self, machine: Machine, hooks: Optional[CheckHooks] = None) -> None:
        """Test ``machine`` with the app's ``hooks``, in place of the test shown."""
        self.machine, self._hooks = machine, hooks
        self.title.text = self.tr("Test connection: {name}").format(name=machine.name)
        self.outcome.role = TextRole.BODY
        self.outcome.text = self.tr(_going_on(ConnectionAction.test))
        self.steps.items = []
        self.versions.is_visible = False
        self._use(ConnectionAction.test, machine)

    def stop(self) -> None:
        """Stop the test once the step that runs has ended, or the login; the steps shown stay."""
        self.task.cancel()

    def _click(self, button: ButtonView, action: ConnectionAction) -> None:
        # a late click, as on the web: the button went with the login that it started, or with
        # the study
        shows = self.can_log_in and self.login.is_visible and button.is_visible
        if self.machine is None or not shows:
            return
        self.outcome.role = TextRole.BODY
        self.outcome.text = self.tr(_going_on(action))
        self._use(action, self.machine)

    def _use(self, action: ConnectionAction, machine: Machine) -> None:
        """Start ``action`` in place of what goes on, whose question closes."""
        self._close_question()
        self.login.is_visible = False
        self._action = action
        self.task.start_latest(action, machine, self._hooks)

    def _close_when_over(self) -> None:
        """Close the question once nobody waits for its answer: a cancel, an end, New or Open."""
        if not self.task.is_running or self.task.is_canceled:
            self._close_question()
            self.login.is_visible = False

    def _close_question(self) -> None:
        self.answer.forget()
        self.trust.forget()
        self.answer.content.text = ""

    def _offer(self, offers: Offers) -> None:
        """Show the buttons of ``offers``, in an app that lets its user log in."""
        self.login.log_in.is_visible = offers.log_in
        self.login.install_key.is_visible = offers.install_key
        self.login.disconnect.is_visible = offers.disconnect
        self.login.is_visible = self.can_log_in and offers != Offers()

    def _show(self, progress: ConnectionProgress) -> None:
        if self.machine is None:
            return  # as in `_ended`
        if not isinstance(progress, AskedQuestion):
            self.steps.items = [*self.steps.items, progress]
        elif not self.task.is_canceled:  # else the question came as the user canceled
            self._ask(self.machine, progress)

    def _ask(self, machine: Machine, asked: AskedQuestion) -> None:
        question = asked.question
        title = self.tr("Log in to {name}").format(name=machine.name)
        if question.is_host_key:
            self.trust.title = title
            self.trust.text = self.tr(host_key_text(question.text))
            self.trust.ask(partial(asked.answer, "yes"), self.task.cancel)
        else:
            self.answer.title = title
            self.answer.text = question.text
            self.answer.ask(partial(self._answer, asked), self.task.cancel)

    def _answer(self, asked: AskedQuestion) -> None:
        text, self.answer.content.text = self.answer.content.text, ""
        asked.answer(text.rstrip("\r\n"))  # a password is often copied with the end of its line

    def _ended(self, outcome: ConnectionOutcome) -> None:
        if self.machine is None:
            return  # the user selected another machine: see `clear_test`
        if isinstance(outcome, Checked):
            # first: what hears of the cores or the versions can test another machine
            self._offer(outcome.offers)
            self._invite(self.machine, outcome)
            self._passed_or_not(self.machine, outcome.results)
        elif isinstance(outcome, LoggedIn):
            self.start(self.machine, self._hooks)
        elif isinstance(outcome, Disconnected):
            self.steps.items = []
            self.versions.is_visible = False
            self.outcome.role = TextRole.BODY
            self.outcome.text = self.tr("Disconnected.")
            self._offer(Offers(log_in=True, install_key=True))
        elif isinstance(outcome, Stopped):
            self.outcome.role = TextRole.BODY
            self.outcome.text = self.tr(_stopped(self._action))
            self._offer(outcome.offers)
        elif isinstance(outcome, LoginFailed):
            self._offer(outcome.offers)
            self._show_failed_login(outcome)
        else:
            assert_never(outcome)

    def _show_failed_login(self, failed: LoginFailed) -> None:
        if failed.installed:
            self.outcome.role = TextRole.WARNING
            self.outcome.text = failed.text
            return
        self.outcome.role = TextRole.ERROR
        if failed.kind is None:
            self.outcome.text = self.tr(failed.text)
        else:
            reason = T("The login failed: {reason}.").format(reason=ssh_failure_label(failed.kind))
            self.outcome.text = join_text("\n", [reason, failed.text]).translated(self.tr)

    def _invite(self, machine: Machine, checked: Checked) -> None:
        """Say how the test ended, or what to click when the user has only to log in.

        The login's own step then hides: its help is for a user without the buttons, who needs a
        terminal.
        """
        last, failure = checked.results[-1], checked.login_failure
        invitation = None if failure is None else login_invitation(failure)
        if invitation is None or not self.login.is_visible:
            self.outcome.role = result_role(last)
            self.outcome.text = translatable(last.message).translated(self.tr)
            return
        self.outcome.role = TextRole.WARNING
        self.outcome.text = self.tr(invitation).format(name=machine.name)
        self.steps.item_views[-1].is_visible = False

    def _passed_or_not(self, machine: Machine, results: tuple[CheckResult, ...]) -> None:
        last = results[-1]
        found = found_versions(results) if last.step is CheckStep.ready else {}
        changes = [
            T("{name}: {old} → {new}").format(
                name=environment.name, old=environment.version, new=found[environment.name]
            )
            for environment in machine.environments
            if environment.version is not None
            and found.get(environment.name, environment.version) != environment.version
        ]
        self.versions.text = join_text(
            "\n", [T("Versions changed since the last test:"), *changes]
        ).translated(self.tr)
        self.versions.is_visible = bool(changes)
        # last: what hears of them can test another machine
        cores = found_cores(results)
        if cores is not None:  # even when a later step failed
            self.cores_found.emit(machine, cores)
        if found:
            self.versions_found.emit(machine.name, found)

    def _failed(self, error: Exception) -> None:
        if self.machine is None:
            return  # as in `_ended`
        self.outcome.role = TextRole.ERROR
        self.outcome.text = self.tr("Test connection couldn't run: {error}").format(error=error)


def clear_test(connection: TestConnection) -> None:
    """Show no test: the one shown is another machine's. A test or a login that goes on ends.

    ComposeUI still hands over what the canceled job reports. Without a machine, it shows nothing.
    """
    connection.machine = None
    connection.stop()
    connection.login.is_visible = False
    connection.title.text = ""
    connection.outcome.role = TextRole.MUTED
    connection.outcome.text = connection.tr("Select a machine, then click “Test connection”.")
    connection.steps.items = []
    connection.versions.is_visible = False

"""The view of Test connection: each step's result as it ends, and what to do about a problem.

It shows what the app gives it and tells the app with its signals: the app gives the machine
to test, and saves the versions that the test found (see "Structure an app" in ComposeUI's
guide).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from attrs import Factory
from composeui.core.jobs import JobCanceledError, Task
from composeui.core.signal import Signal
from composeui.core.translation import TranslatedText, join_text
from composeui.core.view import (
    Align,
    ButtonView,
    HorizontalView,
    InputView,
    LabelView,
    ListView,
    T,
    TextRole,
    VerticalView,
    View,
    child,
    define_view,
)
from typing_extensions import assert_never, override

from composeui_hpc.app.jobs import check_connection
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
    """

    __test__ = False  # a view, not a class of tests for pytest

    title: LabelView = child(LabelView, role=TextRole.SUBTITLE)
    outcome: LabelView = Factory(LabelView)
    steps: CheckList = Factory(CheckList)
    versions: LabelView = child(LabelView, is_visible=False)
    buttons: TestButtons = Factory(TestButtons)
    versions_found: Signal[str, dict[str, str]] = Factory(Signal[str, dict[str, str]])
    cores_found: Signal[Machine, tuple[int, ...]] = Factory(Signal[Machine, tuple[int, ...]])

    @override
    def __attrs_post_init__(self) -> None:
        """Build the task that runs the test."""
        super().__attrs_post_init__()
        task: Task[tuple[CheckResult, ...], [Machine, Optional[CheckHooks]], CheckResult] = (
            self.build_task(check_connection, debounce=0)
        )
        task.progress_reported.connect(self._show)
        task.finished.connect(self._passed_or_not)
        task.failed.connect(self._failed)
        task.cancel_with(self.buttons.stop)
        #: the task that runs the test. Not a field: the state never saves it, and its type
        #: can't be read at run time on Python 3.9
        self.task = task
        #: the machine tested last, as the app gave it
        self.machine: Optional[Machine] = None

    def start(self, machine: Machine, hooks: Optional[CheckHooks] = None) -> None:
        """Test ``machine`` with the app's ``hooks``, in place of the test shown."""
        self.machine = machine
        self.title.text = self.tr("Test connection: {name}").format(name=machine.name)
        self.outcome.role = TextRole.BODY
        self.outcome.text = self.tr("Testing…")
        self.steps.items = []
        self.versions.is_visible = False
        self.task.start_latest(machine, hooks)

    def stop(self) -> None:
        """Stop the test once the step that runs has ended; the steps shown stay."""
        self.task.cancel()

    def _show(self, result: CheckResult) -> None:
        self.steps.items = [*self.steps.items, result]

    def _passed_or_not(self, results: tuple[CheckResult, ...]) -> None:
        last = results[-1]
        self.outcome.role = result_role(last)
        self.outcome.text = translatable(last.message).translated(self.tr)
        machine = self.machine
        cores = found_cores(results)
        if machine is not None and cores is not None:  # even when a later step failed
            self.cores_found.emit(machine, cores)
        if machine is None or last.step is not CheckStep.ready:
            return
        found = found_versions(results)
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
        if found:
            self.versions_found.emit(machine.name, found)

    def _failed(self, error: Exception) -> None:
        if isinstance(error, JobCanceledError):
            self.outcome.role = TextRole.BODY
            self.outcome.text = self.tr("Test stopped.")
            return
        self.outcome.role = TextRole.ERROR
        self.outcome.text = self.tr("Test connection couldn't run: {error}").format(error=error)

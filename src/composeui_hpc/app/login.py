"""The job of Test connection: it tests a machine, logs in, installs a key, and disconnects."""

from __future__ import annotations

import contextlib
import enum
import queue
import sys
from typing import TYPE_CHECKING, Optional, Union, cast

import attrs
from composeui.core.jobs import JobCanceledError
from composeui.core.view import T
from typing_extensions import assert_never

from composeui_hpc.app.jobs import check_connection
from composeui_hpc.runner.check import CheckFailed, CheckResult, CheckStep
from composeui_hpc.runner.keys import install_key
from composeui_hpc.runner.login import (
    LoginQuestion,
    close_connection,
    is_connected,
    open_connection,
)
from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.model import WSL, Local
from composeui_hpc.runner.transport.errors import (
    ConnectionFailedError,
    SSHErrorKind,
    TransportError,
)
from composeui_hpc.runner.transport.ssh import failure_kind, needs_person

if TYPE_CHECKING:
    from composeui.core.jobs import Job

    from composeui_hpc.runner.hooks import CheckHooks
    from composeui_hpc.runner.model import Machine

# seconds between two looks at whether the login was canceled, while the user types
_POLL_S = 0.1


class ConnectionAction(enum.Enum):
    """What the user asks of the connection to a machine."""

    test = "test"
    log_in = "log_in"
    install_key = "install_key"
    disconnect = "disconnect"


@attrs.define(eq=False)
class AskedQuestion:
    """A question of ``ssh``, and the way back of its answer: to this question, and no other.

    The task that reports it keeps it: the answer leaves it as soon as the login takes it.
    """

    question: LoginQuestion
    _answers: queue.SimpleQueue[str] = attrs.field(
        factory=queue.SimpleQueue, init=False, repr=False
    )

    def answer(self, text: str) -> None:
        """Give the user's answer to the login, which waits for it in its thread."""
        self._answers.put(text)

    def wait(self, job: Job[ConnectionOutcome, ConnectionProgress]) -> Optional[str]:
        """Return the answer once the user gives it, or ``None`` once ``job`` is canceled.

        An answer given just before the cancel still goes: none stays here.
        """
        while True:
            canceled = job.is_canceled  # before the look: no answer comes after a cancel
            with contextlib.suppress(queue.Empty):
                # never `get(timeout=0)`: on Python 3.9 and 3.10, it now and then waits for ever
                return (
                    self._answers.get_nowait() if canceled else self._answers.get(timeout=_POLL_S)
                )
            if canceled:
                return None


@attrs.frozen
class Offers:
    """What the user can do about the login to a machine: a button each."""

    log_in: bool = False
    install_key: bool = False
    disconnect: bool = False


# one branch per kind, so that mypy refuses a new kind without its offers
def _offers_after(kind: SSHErrorKind) -> Offers:  # noqa: C901, PLR0911
    """Return what can help after a login that failed with ``kind``."""
    if kind is SSHErrorKind.login_refused:
        return Offers(log_in=True, install_key=True)
    if kind is SSHErrorKind.login_needed:
        return Offers(log_in=True, install_key=True)
    if kind is SSHErrorKind.key_locked:  # no key to install: the user types its passphrase
        return Offers(log_in=True)
    if kind is SSHErrorKind.key_permissions:  # the help says how to close its file
        return Offers()
    if kind is SSHErrorKind.host_unknown:
        return Offers(log_in=True, install_key=True)
    if kind is SSHErrorKind.host_changed:  # it can be an attack: never a password there
        return Offers()
    if kind is SSHErrorKind.name_not_found:
        return Offers()
    if kind is SSHErrorKind.timeout:
        return Offers()
    if kind is SSHErrorKind.refused:
        return Offers()
    if kind is SSHErrorKind.connection_lost:
        return Offers()
    if kind is SSHErrorKind.unknown:  # a gateway that asks: ssh hides its answer
        return Offers(log_in=True, install_key=True)
    assert_never(kind)


def _offers(machine: Machine, kind: Optional[SSHErrorKind]) -> Offers:
    """Return what the user can do about the login now, after a failure of ``kind`` if any.

    It asks ``ssh`` whether the connection is open: the user, another app or the network can have
    opened or closed it meanwhile.
    """
    reached = machine.kind
    # Windows' ssh keeps no connection open
    if isinstance(reached, (Local, WSL)) or sys.platform == "win32":
        return Offers()
    # without a person, a connection open is the short one that the commands share
    if needs_person(reached.address):
        with contextlib.suppress(TransportError, MachinesError, OSError):
            if is_connected(machine):
                return Offers(install_key=True, disconnect=True)
        kind = kind or SSHErrorKind.login_needed
    return Offers() if kind is None else _offers_after(kind)


def _login_failure(results: tuple[CheckResult, ...]) -> Optional[SSHErrorKind]:
    """Return why the login of a test failed, or ``None`` when it didn't, or when it isn't known."""
    login = next((result for result in results if result.step is CheckStep.login), None)
    # no output: ssh said nothing, such as when no answer came in time
    if not isinstance(login, CheckFailed) or not login.output:
        return None
    return failure_kind(login.output)


@attrs.frozen
class Checked:
    """A test that came to its end: its steps, and what the user can do about the login.

    ``login_failure`` says why the test stopped at the login, when it did and ``ssh`` told.
    """

    results: tuple[CheckResult, ...]
    offers: Offers
    login_failure: Optional[SSHErrorKind]


@attrs.frozen
class LoggedIn:
    """The machine lets the commands in: the connection is open, or the key is installed."""


@attrs.frozen
class Disconnected:
    """The connection is closed."""


@attrs.frozen
class Stopped:
    """A test or a login that the user stopped, and what they can do about the login."""

    offers: Offers


@attrs.frozen
class LoginFailed:
    """A login, a key install or a disconnection that failed, and why.

    ``kind`` is that of a failure of ``ssh``. The error itself isn't kept: its traceback holds
    what the user answered.
    """

    text: str
    kind: Optional[SSHErrorKind]
    offers: Offers

    @property
    def installed(self) -> bool:
        """Whether the key is installed, but doesn't replace the person."""
        # the same kind, without the connection: it dropped before the key was there
        return self.kind is SSHErrorKind.login_needed and self.offers.disconnect


ConnectionOutcome = Union[Checked, LoggedIn, Disconnected, Stopped, LoginFailed]
ConnectionProgress = Union[CheckResult, AskedQuestion]


def _test(
    job: Job[ConnectionOutcome, ConnectionProgress], machine: Machine, hooks: Optional[CheckHooks]
) -> Union[Checked, Stopped]:
    # its steps are a part of what this job reports
    steps = cast("Job[tuple[CheckResult, ...], CheckResult]", job)
    try:
        results = check_connection(steps, machine, hooks)
    except JobCanceledError:
        return Stopped(_offers(machine, None))
    failure = _login_failure(results)
    offers = _offers(machine, failure)
    return Checked(results, offers, failure)


def use_connection(
    job: Job[ConnectionOutcome, ConnectionProgress],
    action: ConnectionAction,
    machine: Machine,
    hooks: Optional[CheckHooks] = None,
) -> ConnectionOutcome:
    """Do ``action`` on ``machine``: the function of a job.

    It reports each step of a test, and each question of a login as an ``AskedQuestion``, whose
    answer it waits for. A cancel ends a login at once while it waits for the user, and else at its
    next question or its end.
    """
    if action is ConnectionAction.test:
        return _test(job, machine, hooks)

    def ask(question: LoginQuestion) -> Optional[str]:
        asked = AskedQuestion(question)
        job.report_progress(asked)
        return asked.wait(job)

    kind: Optional[SSHErrorKind] = None
    text = ""
    try:
        if action is ConnectionAction.log_in:
            worked = open_connection(machine, ask)
        elif action is ConnectionAction.install_key:
            worked = install_key(machine, ask)
        elif action is ConnectionAction.disconnect:
            close_connection(machine)
            return Disconnected()
        else:
            assert_never(action)
        if worked:  # also when the user stops it too late: the connection is open
            return LoggedIn()
    except ConnectionFailedError as error:
        text, kind = error.stderr.strip(), error.kind
    except (TransportError, MachinesError, OSError) as error:
        text = str(error)
    except ValueError:  # its message, or the error, can hold the answer
        text = T("An answer is one line of text.")
    # without a kind, such as after a full disk, the user can try again
    failed = LoginFailed(text, kind, _offers(machine, kind or SSHErrorKind.login_needed))
    # a key installed before the user stopped shows
    return Stopped(failed.offers) if job.is_canceled and not failed.installed else failed

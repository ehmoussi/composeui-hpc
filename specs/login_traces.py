"""Record logins to a machine that asks for a password, as traces of `Login.tla`.

Each trace opens, uses and closes the connection with the real `open_connection`,
`close_connection`, `SSHTransport` and Test connection. The fake `ssh` of `composeui_hpc.testing`
plays the machine. After each step, the trace reads from outside the code whether the connection is
open and whether the machine is noted as needing a person, and writes them with the spec's variable
names: a line of JSON per step. A command that tries to log in by itself after a person had to
answer shows as `blind`. `check_specs.py` then asks everystate whether the spec allows each trace.

The fake opens no connection for a command with a key, and has no process that stays:
`tests/sshd/test_login.py` checks these with a real `ssh`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Optional

from composeui_hpc.runner.check import check_machine
from composeui_hpc.runner.keys import install_key
from composeui_hpc.runner.login import close_connection, open_connection
from composeui_hpc.runner.model import ALL_CORES, SSH, Machine
from composeui_hpc.runner.transport import ConnectionFailedError, SSHErrorKind, SSHTransport
from composeui_hpc.runner.transport.ssh import login_mark
from composeui_hpc.testing import FakeSSH, fake_ssh

if TYPE_CHECKING:
    from composeui_hpc.runner.login import LoginQuestion

_ADDRESS = "server"
_PASSWORD = "secret"  # noqa: S105 (the fake's)
_MACHINE = Machine(
    name="server",
    kind=SSH(address=_ADDRESS, cores=ALL_CORES),
    workspace=PurePosixPath("/nowhere"),
    tmpdir=PurePosixPath("/nowhere"),
)


class _CrashError(Exception):
    """The app stops during a question."""


class _Trace:
    """The machine, and the lines of its trace."""

    def __init__(self, ssh: FakeSSH) -> None:
        self.ssh = ssh
        self.lines: list[dict[str, Any]] = []
        self.key = False
        self.answered = False
        self.blind = False
        self.takes_key(key=False)

    def log(self) -> None:
        """Write what the computer holds."""
        is_open = any(Path(os.environ["FAKE_SSH_CONNECTIONS"]).iterdir())
        state = {
            "key": self.key,
            "mark": login_mark(_ADDRESS).exists(),
            "socket": "person" if is_open else "none",
            "lost": 0,
            "blind": self.blind,
        }
        self.lines.append({"state": state})

    def takes_key(self, *, key: bool) -> None:
        """Make the machine take the user's key alone, or ask for the password."""
        self.key = key
        if key:
            self.ssh.work()
        else:
            self.ssh.require_login(password=_PASSWORD)
        self.log()

    def answer(self, _question: LoginQuestion) -> Optional[str]:
        """Give the password, as the user does."""
        self.log()
        self.answered = True
        return _PASSWORD

    def open(self) -> None:
        """Log in."""
        open_connection(_MACHINE, self.answer)
        self.answered = self.answered and not self.key
        self.log()

    def install(self) -> None:
        """Install the user's key, with the password."""
        install_key(_MACHINE, self.answer)
        self.key = True
        self.answered = False
        self.log()

    def close(self) -> None:
        """Log out."""
        close_connection(_MACHINE)
        self.log()

    def command(self) -> None:
        """Run a command, as the check of the runs does."""
        try:
            SSHTransport(_ADDRESS).run(["true"], timeout=30)
        except ConnectionFailedError as error:
            tried = error.kind is SSHErrorKind.login_refused
            self.blind = self.blind or (tried and self.answered)
        self.log()

    def test(self) -> None:
        """Run Test connection."""
        list(check_machine(_MACHINE))
        self.answered = self.answered and not self.key
        self.log()


def _one_window(trace: _Trace) -> None:
    """Log in, use the connection, and log out."""
    trace.command()
    trace.open()
    trace.command()
    trace.close()
    trace.command()
    trace.open()


def _two_windows(trace: _Trace) -> None:
    """Log in from a window while the question shows in another, which then answers too."""

    def answer_second(question: LoginQuestion) -> Optional[str]:
        trace.open()
        trace.command()
        return trace.answer(question)

    open_connection(_MACHINE, answer_second)
    trace.log()
    trace.close()
    trace.command()


def _crash(trace: _Trace) -> None:
    """Stop the app at the second question, after a wrong password."""
    asked: list[None] = []

    def answer_then_crash(_question: LoginQuestion) -> str:
        if asked:
            raise _CrashError
        asked.append(None)
        trace.log()
        trace.answered = True
        return "wrong"

    try:
        open_connection(_MACHINE, answer_then_crash)
    except _CrashError:
        trace.log()
    trace.command()
    trace.open()
    trace.command()


def _key_installed(trace: _Trace) -> None:
    """Test the connection while it is open, then with the key alone, until it stops working."""
    trace.open()
    trace.test()
    trace.close()
    trace.command()
    trace.takes_key(key=True)
    trace.command()
    trace.test()
    trace.command()
    trace.takes_key(key=False)
    trace.command()
    trace.open()
    trace.close()
    trace.command()
    trace.takes_key(key=True)
    trace.open()  # with no question: the machine no longer needs a person
    trace.close()
    trace.command()
    trace.takes_key(key=False)
    trace.open()
    trace.close()
    trace.install()  # makes the key of the user, who types the password again
    trace.close()
    trace.command()


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in (_one_window, _two_windows, _crash, _key_installed):
        name = steps.__name__.strip("_")
        with fake_ssh(folder / name) as ssh:
            trace = _Trace(ssh)
            steps(trace)
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files

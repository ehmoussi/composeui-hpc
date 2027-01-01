"""Log in to a machine that asks for a password or a code: a person answers, once.

``open_connection`` lets ``ssh`` ask its questions through the app, and keeps the connection open.
Every later command then uses it, as ``SSHTransport`` shares its connections. No answer is kept.
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
from io import FileIO
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Optional, cast

import attrs
from typing_extensions import Self, assert_never

from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.model import SSH, WSL, Local, Slurm
from composeui_hpc.runner.transport.errors import (
    CommandTimeoutError,
    ConnectionFailedError,
    SSHErrorKind,
    classify_ssh_error,
    decode_output,
)
from composeui_hpc.runner.transport.ssh import (
    SSHTransport,
    connection_options,
    key_is_enough,
    login_mark,
    needs_person,
    run_ssh,
    ssh_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from composeui_hpc.runner.model import Machine

__all__ = ["LoginQuestion", "close_connection", "open_connection"]

# seconds that a connection opened by a person stays open without use: a working day
_PERSIST_S = 8 * 3600
# seconds that the user gets to answer a gateway. "none" would leave the 15 s of the other options
_GATEWAY_S = 3600
# ssh hides what the ssh of a gateway writes, once it keeps the connection (ControlPersist)
_GATEWAY_HINT = "\nThe gateway may have refused the login: ssh doesn't show its answer."
# seconds that ssh gets to ask or end the open connection, on this computer
_CLOSE_S = 60
# seconds that it gets to say whether the connection is open: it answers from this computer
_CHECK_S = 10
# seconds between two looks at whether ssh has ended
_POLL_S = 0.1
_CHUNK = 1 << 16
# what ssh runs for each question (SSH_ASKPASS). The question and the answer go through two named
# pipes beside it: the ssh of a ProxyJump asks too, and shares no stream with the app. So no answer
# is on the disk, in an argument or in the environment. "<>" opens a pipe without a wait, and the
# program then keeps the end that it uses only: an app that crashes ends it, and no ssh waits for
# ever. The question loses the character that ends it: a machine could else write two questions in
# one, and get the answer of the second for the next question of ssh. A security key's "touch me"
# (SSH_ASKPASS_PROMPT=none) wants no answer
_ASK = """#!/bin/sh
[ "$SSH_ASKPASS_PROMPT" = none ] && exit 0
folder=${0%/*}
exec 3<>"$folder/questions" 4>"$folder/questions" 3>&-
exec 3<>"$folder/answers" 5<"$folder/answers" 3>&-
{ printf '%s' "$1" | LC_ALL=C tr -d '\\037'; printf '\\037'; } >&4
IFS= read -r answer <&5 || exit 1
printf '%s\\n' "$answer"
"""
_QUESTION_END = b"\x1f"
# what ssh asks about a host key, and asks again after another answer than yes or no. From its first
# words: a machine can write "(yes/no)" in a question of its own. The warning comes when the address
# of a known machine had another key
_HOST_KEY = re.compile(
    r"(The authenticity of host '|Warning: the \S+ host key for ').*\(yes/no|Please type 'yes'",
    re.DOTALL,
)


@attrs.frozen
class LoginQuestion:
    """A question that ``ssh`` asks to log in, such as "Password:" or "Verification code:".

    ``text`` is the question as ``ssh`` and the machine write it. ``is_host_key`` says that it asks
    whether to trust a machine never seen before, and ``text`` then holds the key's fingerprint,
    except when ``ssh`` asks again after another answer than ``yes`` or ``no``. Every other
    answer is a secret: hide it as the user types it.
    """

    text: str
    is_host_key: bool


def open_connection(
    machine: Machine, ask: Callable[[LoginQuestion], Optional[str]], *, timeout: float = 120
) -> bool:
    """Log in to ``machine``, and keep the connection open for the commands that follow.

    ``ask`` gets each question of ``ssh`` in turn, and returns the user's answer, or ``None`` to
    give up: ``open_connection`` then returns ``False``. It returns ``True`` once the connection is
    open. It blocks until then: call it in a job of a ComposeUI app.

    The connection stays open when the app closes, and ends after 8 hours without use. Once the
    user had to answer, the commands of ``machine`` never try to log in by themselves: without the
    connection, they raise ``ConnectionFailedError`` with the kind ``login_needed``. Test
    connection, ``install_key``, or a login without a question, ends this when the key is enough.

    Raise ``ConnectionFailedError`` when the login fails, or when ``ssh`` stops waiting for the
    machine. Raise ``CommandTimeoutError`` when nothing happens for ``timeout`` seconds, the user's
    time left out, and ``MachinesError`` for a
    machine that ``ssh`` doesn't reach, and on Windows, whose ``ssh`` can't keep a connection open.
    Raise ``ValueError`` for an answer of several lines, and ``OSError`` when the user's state
    folder, ``~/.local/state``, can't be written.
    """
    transport = login_transport(machine)
    options = connection_options(transport, persist=_PERSIST_S)
    hint = ""
    if {"proxyjump", "proxycommand"} & ssh_config(transport, options).keys():
        hint = _GATEWAY_HINT
        # the machine's own answer waits for the login on the gateway: the user types meanwhile
        options = ["-o", f"ConnectTimeout={_GATEWAY_S}", *options]
    was_open = _ask_connection(transport, options, "check").returncode == 0
    # "true" ends: when another login has opened the connection meanwhile, this one ends with it.
    # With -N, it would stay open, and nothing could close it
    argv = ["ssh", *options, "--", transport.target, "true"]
    mark = login_mark(transport.target)
    mark.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    answered = False
    with _Login(argv, mark.parent) as login:
        while (text := login.question(timeout)) is not None:
            question = LoginQuestion(text, is_host_key=_HOST_KEY.match(text) is not None)
            answer = ask(question)
            if answer is None:
                return False
            answered = answered or not question.is_host_key
            if not question.is_host_key:
                # before the answer: a check between the two, or a crash of the app, would
                # else leave the commands to try logins that the machine refuses
                mark.touch(mode=0o600)
            login.answer(answer)
        login.check(hint)
        # ssh goes on without sharing its connection when it can't make the socket
        shared = _ask_connection(transport, options, "check")
        if shared.returncode != 0:
            text = login.errors() + decode_output(shared.stderr)
            raise ConnectionFailedError(SSHErrorKind.unknown, text)
    if not (answered or was_open):  # the key logged in, not the connection of an earlier login
        forget_login(transport.target, timeout=timeout)
    return True


def close_connection(machine: Machine) -> None:
    """Close the connection to ``machine`` that ``open_connection`` opened, if it is open.

    A command or a transfer that uses it fails with it. The runs on the machine go on. Raise
    ``MachinesError`` as ``open_connection`` does, and ``CommandTimeoutError`` when ``ssh`` hangs.
    """
    transport = login_transport(machine)
    options = connection_options(transport)
    # ssh fails when no connection is open, which is what the caller wants
    _ask_connection(transport, options, "exit")


def is_connected(machine: Machine) -> bool:
    """Return whether a connection to ``machine`` is open, which its commands share.

    One that doesn't answer is open: without any, ``ssh`` says so at once. Raise ``MachinesError``
    as ``open_connection`` does, and ``OSError`` without the ``ssh`` command.
    """
    transport = login_transport(machine)
    argv = [*connection_options(transport), "-O", "check", "--", transport.target]
    try:
        return run_ssh(argv, timeout=_CHECK_S).returncode == 0
    except CommandTimeoutError:
        return True


def _ask_connection(
    transport: SSHTransport, options: Sequence[str], request: str
) -> subprocess.CompletedProcess[bytes]:
    """Send ``request`` to the open connection: ``ssh`` fails when there is none."""
    return run_ssh([*options, "-O", request, "--", transport.target], timeout=_CLOSE_S)


def forget_login(target: str, *, timeout: float) -> None:
    """Let the commands log in by themselves again, if the machine now takes the user's key."""
    mark = login_mark(target)
    if needs_person(target) and key_is_enough(SSHTransport(target), timeout):
        with contextlib.suppress(FileNotFoundError):  # another app did the same
            mark.unlink()


def login_transport(machine: Machine) -> SSHTransport:
    """Return the transport of a machine whose connection can stay open."""
    kind = machine.kind
    if isinstance(kind, (Local, WSL)):
        msg = f"{machine.name} isn't reached through ssh: there is no connection to open."
        raise MachinesError(msg)
    if isinstance(kind, (SSH, Slurm)):
        if sys.platform == "win32":  # pragma: no cover (the Windows run of the tests covers it)
            msg = (
                "The ssh of Windows can't keep a connection open. Install a key on "
                f"{machine.name} instead."
            )
            raise MachinesError(msg)
        return SSHTransport(kind.address, compress=machine.compress)
    assert_never(kind)


class _Login:
    """The ``ssh`` that logs in, its questions and the answers.

    It runs in a session of its own: the connection outlives the app and its terminal, and a login
    given up ends with the program that asks. A folder of its own in ``parent`` holds this
    program and its pipes.
    """

    def __init__(self, argv: Sequence[str], parent: Path) -> None:
        self._argv = argv
        self._output = b""
        self._asked = b""
        self._folder = tempfile.TemporaryDirectory(prefix=".ask-", dir=parent)
        folder = Path(self._folder.name)
        program = folder / "ask"
        program.write_text(_ASK, encoding="ascii")
        program.chmod(0o700)
        # both ends: a pipe then opens without a wait, and stays open between two questions
        self._questions, self._answers = (
            _open_pipe(folder / name) for name in ("questions", "answers")
        )
        environment = {
            # an ssh older than 8.4 doesn't know SSH_ASKPASS_REQUIRE: it asks through the program
            # when it has no terminal, as here, and a DISPLAY
            "DISPLAY": ":0",
            **os.environ,
            "SSH_ASKPASS": str(program),
            "SSH_ASKPASS_REQUIRE": "force",
        }
        self._process = subprocess.Popen(  # noqa: S603 (an argv list, no shell on this computer)
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=environment,
            start_new_session=True,
        )
        self._stderr = cast("BinaryIO", self._process.stderr)  # always: a pipe
        self._poll = select.poll()
        for stream in (self._questions, self._stderr):
            self._poll.register(stream, select.POLLIN)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        # not once it has ended: the open connection is a process of the same session
        if self._process.poll() is None:
            # it can end just before: macOS then refuses the signal
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self._process.pid, signal.SIGKILL)
            self._process.wait()
        for stream in (self._questions, self._answers, self._stderr):
            stream.close()
        self._folder.cleanup()

    def question(self, timeout: float) -> Optional[str]:
        """Wait for the next question and return it, or ``None`` once ``ssh`` has ended."""
        deadline = time.monotonic() + timeout
        while True:
            # before the read: what ssh wrote before its end is then read below
            ended = self._process.poll() is not None
            self._read(0 if ended else _POLL_S)
            text, end, rest = self._asked.partition(_QUESTION_END)
            if end:
                self._asked = rest
                return decode_output(text).strip()
            if ended:
                return None
            if time.monotonic() > deadline:
                raise CommandTimeoutError(self._argv, timeout)

    def _read(self, wait: float) -> None:
        """Add the questions, and what ``ssh`` wrote on its error output, or wait for ``wait``.

        Never to the end of the output: the open connection can keep the pipe.
        """
        while ready := self._poll.poll(wait * 1000):
            for stream, _ in ready:
                data = os.read(stream, _CHUNK)
                if stream == self._questions.fileno():
                    self._asked += data
                elif data:
                    self._output += data
                else:  # closed: ssh ends
                    self._poll.unregister(stream)
            wait = 0

    def answer(self, text: str) -> None:
        """Give the answer to the last question."""
        if "\n" in text:
            msg = "An answer is one line"
            raise ValueError(msg)
        self._answers.write(f"{text}\n".encode())

    def errors(self) -> str:
        """Return what ``ssh`` wrote on its error output."""
        return decode_output(self._output)

    def check(self, hint: str) -> None:
        """Raise ``ConnectionFailedError`` if the login failed: what ``ssh`` said, and ``hint``."""
        code = self._process.returncode
        if code == 255 or code < 0:  # noqa: PLR2004 (ssh's own exit code when it fails, or a kill)
            text = self.errors()
            raise ConnectionFailedError(classify_ssh_error(text), text + hint)


def _open_pipe(path: Path) -> FileIO:
    """Make a named pipe that only the user can open, and open both of its ends."""
    os.mkfifo(path, 0o600)
    return FileIO(path, "r+")

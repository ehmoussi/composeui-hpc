"""Log in to a real ``sshd`` with a password and a code, through the real ``ssh``.

``tests/test_login.py`` owns the order of the questions and of the notes. Only a real ``ssh``
shows that it asks through the app, that its connection stays open, and that no other one does.
"""

from __future__ import annotations

import contextlib
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest

from composeui_hpc.runner.login import LoginQuestion, close_connection, open_connection
from composeui_hpc.runner.model import ALL_CORES, SSH, Machine
from composeui_hpc.runner.transport import ConnectionFailedError, SSHErrorKind, SSHTransport
from tests.images import skip
from tests.sshd.conftest import CODE, HOST, PASSWORD

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.sshd, pytest.mark.usefixtures("real_ssh")]


@pytest.fixture(autouse=True)
def _image(sshd_config: Path) -> None:
    """Skip on a machine of the tester's: it doesn't have the accounts of the image."""
    if "Host typed" not in sshd_config.read_text():
        skip("the machine of COMPOSEUI_HPC_SSHD_CONFIG has no account that asks for a password")


def _machine(account: str) -> Machine:
    return Machine(
        name=account,
        kind=SSH(address=account, cores=ALL_CORES),
        workspace=PurePosixPath("/home", account),
        tmpdir=PurePosixPath("/home", account),
    )


@pytest.fixture
def typed(sshd_config: Path) -> Iterator[Machine]:
    """Return the account that asks for a password, never seen before, and log out at the end."""
    (sshd_config.parent / "known_hosts-typed").unlink(missing_ok=True)
    machine = _machine("typed")
    yield machine
    close_connection(machine)


def _answer(question: LoginQuestion) -> str:
    return "yes" if question.is_host_key else PASSWORD


def _wait_for_logins(account: str, count: int) -> None:
    """Wait until the machine has ``count`` connections of ``account``."""
    deadline = time.monotonic() + 60
    while True:
        seen = SSHTransport(HOST).run(["pgrep", "-c", "-u", account, "sshd"], timeout=30)
        if int(seen.stdout) == count or time.monotonic() > deadline:
            break
        time.sleep(0.1)
    assert int(seen.stdout) == count


def _readable(folder: Path) -> bytes:
    """Return what the processes and the files of the login show, whose folder is ``folder``."""
    # no pipe: a read would wait
    seen = [path.read_bytes() for path in folder.rglob("*") if path.is_file()]
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):  # another account's, or a process that has ended
            text = (process / "cmdline").read_bytes() + (process / "environ").read_bytes()
            # not the container's, which got the password from the tests
            if bytes(folder) in text:
                seen.append(text)
    return b"\n".join(seen)


def test_a_password_opens_a_connection_that_the_commands_share(typed: Machine) -> None:
    """The fingerprint, a typo, then the password; many commands at once then need no answer."""
    questions: list[LoginQuestion] = []

    def ask(question: LoginQuestion) -> str:
        questions.append(question)
        return "typo" if len(questions) == 2 else _answer(question)

    assert open_connection(typed, ask)

    host, wrong, password = questions
    assert not wrong.is_host_key
    assert host.is_host_key
    assert "SHA256:" in host.text
    assert not password.is_host_key
    assert password.text.endswith("password:")
    transport = SSHTransport("typed")
    with ThreadPoolExecutor(5) as pool:
        runs = [pool.submit(transport.run, ["whoami"], timeout=30) for _ in range(5)]
    assert [run.result().stdout for run in runs] == [b"typed\n"] * 5
    _wait_for_logins("typed", 1)


def test_a_password_then_a_code(sshd_config: Path, control_root: Path) -> None:
    """The questions of a machine with two factors come in turn, and no answer is kept."""
    (sshd_config.parent / "known_hosts-coded").unlink(missing_ok=True)
    machine = _machine("coded")
    questions: list[str] = []
    seen: list[bytes] = []

    def ask(question: LoginQuestion) -> str:
        questions.append(question.text)
        if "Verification" not in question.text:
            return _answer(question)
        seen.append(_readable(control_root))  # ssh has the password, and still waits
        return CODE

    try:
        assert open_connection(machine, ask)
        assert SSHTransport("coded").run(["whoami"], timeout=30).stdout == b"coded\n"
        seen.append(_readable(control_root))
    finally:
        close_connection(machine)

    assert "Password:" in questions[1]
    assert "Verification code:" in questions[2]
    assert b"SSH_ASKPASS_PROMPT" in seen[0]  # the program that asks: the login's files are read
    for text in seen:
        assert PASSWORD.encode() not in text
        assert CODE.encode() not in text


def test_a_gateway_asks_before_the_machine_behind_it(sshd_config: Path) -> None:
    """The ``ssh`` of a ``ProxyJump`` asks through the app too, and leaves the user the time."""
    for account in ("typed", "inside"):
        (sshd_config.parent / f"known_hosts-{account}").unlink(missing_ok=True)
    machine = _machine("inside")
    questions: list[LoginQuestion] = []

    def ask(question: LoginQuestion) -> str:
        if len(questions) == 1:  # the gateway's password: longer than ssh's own limit, 15 s
            time.sleep(35)
        questions.append(question)
        return _answer(question)

    try:
        assert open_connection(machine, ask, timeout=30)  # the user's time doesn't count
        assert SSHTransport("inside").run(["whoami"], timeout=30).stdout == b"typed\n"
    finally:
        close_connection(machine)

    assert [question.is_host_key for question in questions] == [True, False, True, False]


def test_a_login_during_another_leaves_one_connection(typed: Machine) -> None:
    """Two windows log in at once: closing the connection leaves none on the machine."""

    def ask_while_another_logs_in(question: LoginQuestion) -> str:
        if not question.is_host_key:
            open_connection(typed, _answer)
        return _answer(question)

    assert open_connection(typed, ask_while_another_logs_in)

    close_connection(typed)

    _wait_for_logins("typed", 0)


def test_no_command_reaches_the_machine_without_the_connection(typed: Machine) -> None:
    """A refused login counts against the user's address: the machine's log must show none."""
    open_connection(typed, _answer)
    close_connection(typed)

    with pytest.raises(ConnectionFailedError) as raised:
        SSHTransport("typed").run(["true"], timeout=30)

    assert raised.value.kind is SSHErrorKind.login_needed
    assert "Permission denied" not in raised.value.stderr


def test_too_many_commands_at_once_are_not_a_login_to_do_again(typed: Machine) -> None:
    """The machine takes ten commands at once on a connection: the next ones fail, as open."""
    open_connection(typed, _answer)
    argv = SSHTransport("typed").stream(["sh", "-c", "echo ready; exec cat"])
    held: list[subprocess.Popen[bytes]] = []
    try:
        for _ in range(10):
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE)  # noqa: S603 (the transport's own command)
            held.append(process)
        for process in held:
            assert process.stdout is not None
            assert process.stdout.readline() == b"ready\n"
        with pytest.raises(ConnectionFailedError) as raised:
            SSHTransport("typed").run(["true"], timeout=30)
        assert raised.value.kind is SSHErrorKind.unknown
    finally:
        for process in held:
            process.communicate()

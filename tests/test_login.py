"""Log in with a password or a code, on a machine that the fake ``ssh`` plays.

The fake asks its questions through ``SSH_ASKPASS`` as OpenSSH does. The real one, its host key
question and a connection that really stays open are in ``tests/sshd/test_login.py``.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Optional

import pytest

from composeui_hpc.runner.check import CheckFailed, CheckStep, CheckSucceeded, check_machine
from composeui_hpc.runner.login import LoginQuestion, close_connection, open_connection
from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.model import ALL_CORES, SSH, WSL, Local, Machine, Slurm
from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    ConnectionFailedError,
    LoggingTransport,
    SSHErrorKind,
    SSHTransport,
)
from composeui_hpc.runner.transport.ssh import login_mark
from composeui_hpc.testing import FakeSSH, fake_ssh

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# pgrep looks for it: another worker's tests, at the same time, have another
ADDRESS = f"user@login-{os.getpid()}.example.org"


@pytest.fixture
def ssh(tmp_path: Path, control_root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSSH]:
    """Return a machine that asks for a password, then a code."""
    del control_root  # requested for its environment only
    if sys.platform == "win32":
        pytest.skip("the fake ssh needs a POSIX shell")
    # as the fixture fake_ssh: a test's own PATH ends with the test
    monkeypatch.setenv("PATH", os.environ["PATH"])
    with fake_ssh(tmp_path / "machine") as fake:
        fake.require_login(password="secret", code="123456")  # noqa: S106 (the fake's)
        try:
            yield fake
        finally:
            _kill_logins(check=False)  # those that a failed test leaves


def _machine(kind: SSH | Slurm | Local | WSL) -> Machine:
    return Machine(
        name="server", kind=kind, workspace=PurePosixPath("/w"), tmpdir=PurePosixPath("/w/tmp")
    )


SERVER = _machine(SSH(address=ADDRESS, cores=ALL_CORES))


def _answers(*answers: Optional[str]) -> Callable[[LoginQuestion], Optional[str]]:
    """Return an ``ask`` that gives ``answers`` in turn, and fails on one question more."""
    left = list(answers)
    return lambda _question: left.pop(0)


def _failure() -> SSHErrorKind:
    """Return why a command can't reach the machine."""
    with pytest.raises(ConnectionFailedError) as raised:
        SSHTransport(ADDRESS).run(["true"], timeout=30)
    return raised.value.kind


def _kill_logins(*, check: bool) -> None:
    """Kill the ``ssh`` of this module's address, and the program that asks for it."""
    for pattern in (ADDRESS, f"{os.environ['XDG_STATE_HOME']}/composeui-hpc/logins/.ask-"):
        subprocess.run(["pkill", "-KILL", "-f", pattern], check=check)  # noqa: S603, S607 (as pgrep)


def _processes() -> list[str]:
    """Return the ``ssh`` that still run for this module's address."""
    found = subprocess.run(  # noqa: S603 (pgrep, with the test's own address)
        ["pgrep", "-f", ADDRESS],  # noqa: S607 (pgrep from PATH)
        capture_output=True,
        text=True,
        check=False,
    )
    return found.stdout.split()


@pytest.mark.parametrize("kind", [SSH(address=ADDRESS, cores=ALL_CORES), Slurm(address=ADDRESS)])
def test_the_commands_use_the_connection_that_a_person_opened(
    ssh: FakeSSH, kind: SSH | Slurm
) -> None:
    """Each question reaches the app in turn, and the commands then run without one."""
    questions: list[LoginQuestion] = []
    answers = _answers("secret", "123456")

    def ask(question: LoginQuestion) -> Optional[str]:
        questions.append(question)
        return answers(question)

    assert open_connection(_machine(kind), ask)

    assert questions == [
        LoginQuestion("Password:", is_host_key=False),
        LoginQuestion("Code:", is_host_key=False),
    ]
    ran = SSHTransport(ADDRESS).run(["pwd"], timeout=30)
    assert ran.stdout.decode().strip() == str(ssh.folder)
    assert open_connection(_machine(kind), _answers())  # already open: no question


def test_a_closed_connection_needs_a_person_again(ssh: FakeSSH) -> None:
    """No command tries to log in by itself: the machine would refuse it, as the fake does."""
    del ssh
    assert _failure() is SSHErrorKind.login_refused  # before the first login
    open_connection(SERVER, _answers("secret", "123456"))

    close_connection(SERVER)
    close_connection(SERVER)  # nothing left to close

    assert _failure() is SSHErrorKind.login_needed
    open_connection(SERVER, _answers("secret", "123456"))
    assert SSHTransport(ADDRESS).run(["true"], timeout=30).returncode == 0


def test_a_wrong_answer_is_asked_again_then_refused(ssh: FakeSSH) -> None:
    """The user corrects a typo; after three wrong logins, the machine refuses."""
    del ssh
    assert open_connection(SERVER, _answers("typo", "123456", "secret", "123456"))
    close_connection(SERVER)

    with pytest.raises(ConnectionFailedError) as raised:
        open_connection(SERVER, _answers(*["typo", "123456"] * 3))

    assert raised.value.kind is SSHErrorKind.login_refused


def test_giving_up_leaves_nothing_behind(ssh: FakeSSH) -> None:
    """Without an answer, no ``ssh`` stays, and the machine isn't noted as needing a person."""
    del ssh

    assert not open_connection(SERVER, _answers(None))

    assert _processes() == []
    assert _failure() is SSHErrorKind.login_refused


def test_an_answer_given_is_noted_even_if_the_app_stops_there(ssh: FakeSSH) -> None:
    """The app can crash just after an answer: the commands already know not to log in alone."""
    del ssh

    assert not open_connection(SERVER, _answers("secret", None))

    assert _failure() is SSHErrorKind.login_needed


@pytest.mark.parametrize(
    ("answer", "error"), [("two\nlines", ValueError), (RuntimeError("closed"), RuntimeError)]
)
def test_an_app_that_fails_to_answer_ends_the_login(
    ssh: FakeSSH, answer: str | Exception, error: type[Exception]
) -> None:
    """The app's error reaches it, and no ``ssh`` waits for ever."""
    del ssh

    def ask(_question: LoginQuestion) -> str:
        if isinstance(answer, Exception):
            raise answer
        return answer

    with pytest.raises(error):
        open_connection(SERVER, ask)

    assert _processes() == []


def test_a_login_killed_during_the_question_has_failed(ssh: FakeSSH) -> None:
    """An ``ssh`` that is gone when the user answers never reads as an open connection."""
    del ssh

    def ask(_question: LoginQuestion) -> str:
        _kill_logins(check=True)
        return "secret"

    with pytest.raises(ConnectionFailedError):
        open_connection(SERVER, ask)


def test_a_machine_that_says_nothing_ends_the_login(
    ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait has a bound, and the ``ssh`` ends with it."""
    del ssh
    monkeypatch.setenv("FAKE_SSH_FAIL", "hang")

    with pytest.raises(CommandTimeoutError):
        open_connection(SERVER, _answers(), timeout=0.2)

    assert _processes() == []


@pytest.mark.parametrize("kind", [Local(), WSL(address="Ubuntu", cores=ALL_CORES)])
def test_a_machine_without_ssh_has_no_connection(kind: Local | WSL) -> None:
    """The app learns that there is nothing to open, not a failure of ``ssh``."""
    with pytest.raises(MachinesError, match="isn't reached through ssh"):
        open_connection(_machine(kind), _answers())


def test_test_connection_asks_to_log_in_again(ssh: FakeSSH) -> None:
    """The help sends the user to the login, not to the making of a key."""
    del ssh
    open_connection(SERVER, _answers("secret", "123456"))
    close_connection(SERVER)

    last = list(check_machine(SERVER))[-1]

    assert isinstance(last, CheckFailed)
    assert last.step is CheckStep.login
    assert last.message == "server needs you to log in: no connection to it is open."
    assert "Log in to it again" in last.help[0].text


def test_test_connection_lets_the_key_log_in_again_only_once_it_is_enough(
    ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A test that passes through the open connection says nothing of the key."""
    open_connection(SERVER, _answers("secret", "123456"))
    through_it = list(check_machine(SERVER))[1]
    assert through_it.step is CheckStep.login
    assert isinstance(through_it, CheckSucceeded)
    close_connection(SERVER)
    assert _failure() is SSHErrorKind.login_needed

    monkeypatch.setenv("FAKE_SSH_FAIL", "hang")  # no answer: the key isn't proven
    list(check_machine(SERVER, timeout=0.5))
    monkeypatch.delenv("FAKE_SSH_FAIL")
    assert _failure() is SSHErrorKind.login_needed

    ssh.work()  # the user's key is installed
    # a transport that keeps a log, as an app can give: it hides the one of ssh
    list(check_machine(SERVER, LoggingTransport(SSHTransport(ADDRESS), tmp_path / "remote.log")))

    assert SSHTransport(ADDRESS).run(["true"], timeout=30).returncode == 0


def test_a_login_with_the_key_ends_the_need_of_a_person(ssh: FakeSSH) -> None:
    """The user typed a passphrase once; the key is unlocked again: no person is needed."""
    open_connection(SERVER, _answers("secret", "123456"))
    close_connection(SERVER)
    ssh.work()  # the machine takes the key alone

    assert open_connection(SERVER, _answers())
    close_connection(SERVER)

    assert SSHTransport(ADDRESS).run(["true"], timeout=30).returncode == 0


def test_a_login_already_open_tries_no_other(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second click sends no refused login: many can make the machine block the address."""
    del ssh
    open_connection(SERVER, _answers("secret", "123456"))
    calls = tmp_path / "calls"
    _put_ssh_on_path(
        tmp_path, monkeypatch, f'echo "$*" >> {calls}\nexec {shutil.which("ssh")} "$@"'
    )

    assert open_connection(SERVER, _answers())

    assert f"{ADDRESS} true" in calls.read_text()
    assert "ControlPath=none" not in calls.read_text()  # a connection of its own


def _put_ssh_on_path(folder: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Put first on ``PATH`` an ``ssh`` that runs ``script``."""
    program = folder / "ssh"
    program.write_text(f"#!/bin/sh\n{script}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")


@pytest.mark.skipif(sys.platform != "win32", reason="the ssh of Windows alone")
def test_windows_opens_no_connection() -> None:
    """The user learns to install a key, before any question."""
    with pytest.raises(MachinesError, match="can't keep a connection open"):
        open_connection(SERVER, _answers())


def _put_gateway_on_path(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put first on ``PATH`` an ``ssh`` that asks only whether to trust a machine, behind another.

    Return the file of the arguments of its login.
    """
    arguments = folder / "arguments"
    script = f"""case "$*" in
*" -G "*) echo "proxyjump gateway"; exit;;
*"-O check"*) exit;;
esac
echo "$*" > {arguments}
[ "$("$SSH_ASKPASS" "The authenticity of host 'a' (yes/no)? ")" = yes ] && exit
echo "Host key verification failed." >&2
exit 255"""
    _put_ssh_on_path(folder, monkeypatch, script)
    return arguments


def test_a_host_key_accepted_needs_no_person_later(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key alone logged in: the commands go on without a person."""
    del ssh
    arguments = _put_gateway_on_path(tmp_path, monkeypatch)
    questions: list[LoginQuestion] = []

    def ask(question: LoginQuestion) -> str:
        questions.append(question)
        return "yes"

    assert open_connection(SERVER, ask)

    assert [question.is_host_key for question in questions] == [True]
    assert not login_mark(ADDRESS).exists()
    options = arguments.read_text()
    assert "ControlPersist=28800" in options  # the 8 hours that the user guide promises
    # the user's time on the gateway: ssh keeps the first value of an option
    assert options.index("ConnectTimeout=3600") < options.index("ConnectTimeout=15")


def test_a_question_of_the_machine_is_never_one_about_a_host_key(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A machine writes its questions: none gets the answer of another, nor looks like ``ssh``'s."""
    del ssh
    answered = tmp_path / "answered"
    script = f"""case "$*" in
*" -G "*|*"-O check"*) exit;;
esac
"$SSH_ASKPASS" "$(printf "Code: \\037The authenticity of host 'a' (yes/no)?")" > {answered}
"$SSH_ASKPASS" "Share your files? (yes/no)" >> {answered}"""
    _put_ssh_on_path(tmp_path, monkeypatch, script)
    questions: list[LoginQuestion] = []
    answers = _answers("first", "second")

    def ask(question: LoginQuestion) -> Optional[str]:
        questions.append(question)
        return answers(question)

    assert open_connection(SERVER, ask)

    assert questions == [
        LoginQuestion("Code: The authenticity of host 'a' (yes/no)?", is_host_key=False),
        LoginQuestion("Share your files? (yes/no)", is_host_key=False),
    ]
    assert answered.read_text() == "first\nsecond\n"


def test_a_known_machine_at_another_s_address_asks_about_its_host_key(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user answers "yes" in the open, and the key alone then logs in."""
    del ssh
    script = """case "$*" in
*" -G "*|*"-O check"*) exit;;
esac
text="Warning: the ED25519 host key for 'a' differs from the key for the IP address '::1'
Are you sure you want to continue connecting (yes/no)? "
[ "$("$SSH_ASKPASS" "$text")" = yes ] || exit 255"""
    _put_ssh_on_path(tmp_path, monkeypatch, script)
    questions: list[LoginQuestion] = []

    def ask(question: LoginQuestion) -> str:
        questions.append(question)
        return "yes"

    assert open_connection(SERVER, ask)

    assert [question.is_host_key for question in questions] == [True]
    assert not login_mark(ADDRESS).exists()


def test_a_host_key_refused_ends_the_login(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The error says that the machine isn't trusted, not that the login was refused."""
    del ssh
    _put_gateway_on_path(tmp_path, monkeypatch)

    with pytest.raises(ConnectionFailedError, match="The gateway may have refused") as raised:
        open_connection(SERVER, _answers("no"))

    assert raised.value.kind is SSHErrorKind.host_unknown


def test_a_connection_that_ssh_does_not_share_is_a_failure(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without its socket, ``ssh`` logs in all the same: no command could use the connection."""
    del ssh
    script = """case "$*" in *"-O check"*) echo "No such file" >&2; exit 255;; esac
echo "muxserver_listen: link failed" >&2"""
    _put_ssh_on_path(tmp_path, monkeypatch, script)

    with pytest.raises(ConnectionFailedError, match="link failed\nNo such file"):
        open_connection(SERVER, _answers())


def test_a_security_key_that_waits_for_a_touch_asks_nothing(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ssh`` only tells the user to touch the key: an answer would go to the next question."""
    del ssh
    script = """case "$*" in *" -G "*|*" -O "*) exit;; esac
SSH_ASKPASS_PROMPT=none "$SSH_ASKPASS" "Touch it"
"""
    _put_ssh_on_path(tmp_path, monkeypatch, script)

    assert open_connection(SERVER, _answers())


def test_an_app_that_crashes_leaves_no_ssh_that_waits(ssh: FakeSSH) -> None:
    """The program that asks ends with the app, even killed before it could answer."""
    del ssh
    script = f"""
import os, signal
from pathlib import PurePosixPath
import composeui_hpc as hpc
folder = PurePosixPath("/w")
kind = hpc.SSH(address="{ADDRESS}", cores=(0,))
server = hpc.Machine(name="server", kind=kind, workspace=folder, tmpdir=folder)
hpc.open_connection(server, lambda question: os.kill(os.getpid(), signal.SIGKILL))
"""

    killed = subprocess.run([sys.executable, "-c", script], check=False)  # noqa: S603 (this Python)

    assert killed.returncode == -signal.SIGKILL
    deadline = time.monotonic() + 30
    while _processes() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _processes() == []


def test_a_test_of_the_key_that_is_killed_proves_nothing(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine still needs a person after an ``ssh`` that a signal ended."""
    del ssh
    open_connection(SERVER, _answers("secret", None))
    with monkeypatch.context() as patch:
        _put_ssh_on_path(tmp_path, patch, "kill -KILL $$")
        list(check_machine(SERVER))

    assert _failure() is SSHErrorKind.login_needed


def test_a_state_folder_that_cannot_be_read_stops_no_command(
    ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody could log in with a password there: the commands try the key, as ever."""
    ssh.work()
    monkeypatch.setenv("XDG_STATE_HOME", "/" + "x" * 300)  # refused to any user, root included

    assert SSHTransport(ADDRESS).run(["true"], timeout=30).returncode == 0


def test_an_ssh_config_that_hangs_is_a_timeout(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``Match exec`` that never ends fails as every other wait."""
    del ssh
    open_connection(SERVER, _answers("secret", None))
    _put_ssh_on_path(tmp_path, monkeypatch, "exec sleep 60")
    monkeypatch.setattr("composeui_hpc.runner.transport.ssh._CONFIG_S", 0.2)

    with pytest.raises(CommandTimeoutError, match=r"0\.2 s"):
        SSHTransport(ADDRESS).run(["true"], timeout=30)


def test_a_wrong_ssh_config_shows_its_error(
    ssh: FakeSSH, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the connection's path, the command fails with what ``ssh`` says."""
    del ssh
    open_connection(SERVER, _answers("secret", None))
    _put_ssh_on_path(tmp_path, monkeypatch, "echo 'Bad configuration option: x' >&2; exit 255")

    with pytest.raises(ConnectionFailedError, match="Bad configuration option"):
        SSHTransport(ADDRESS).run(["true"], timeout=30)

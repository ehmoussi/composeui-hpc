"""Install a key on a machine that the fake ``ssh`` plays, with the real ``ssh-keygen``.

The fake takes a key once the machine's ``authorized_keys`` has it. ``tests/sshd/test_keys.py``
installs one on a real ``sshd``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import TYPE_CHECKING, Optional

import pytest

from composeui_hpc.runner.keys import install_key
from composeui_hpc.runner.login import LoginQuestion, close_connection, open_connection
from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.model import ALL_CORES, SSH, Local, Machine
from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    ConnectionFailedError,
    SSHErrorKind,
    SSHTransport,
)
from composeui_hpc.runner.transport.ssh import key_is_enough
from composeui_hpc.testing import FakeSSH, fake_ssh
from tests.images import skip

if TYPE_CHECKING:
    from collections.abc import Iterator

_SECURITY_KEY = "sk-ssh-ed25519@openssh.com AAAA token"

SERVER = Machine(
    name="server",
    kind=SSH(address="server", cores=ALL_CORES),
    workspace=PurePosixPath("/w"),
    tmpdir=PurePosixPath("/w/tmp"),
)


@pytest.fixture
def ssh(tmp_path: Path, control_root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSSH]:
    """Return a machine that asks for a password."""
    del control_root  # requested for its environment only
    if sys.platform == "win32":
        pytest.skip("the fake ssh needs a POSIX shell")
    monkeypatch.setenv("PATH", os.environ["PATH"])  # a test's own PATH ends with the test
    with fake_ssh(tmp_path / "machine") as fake:
        fake.require_login(password="secret")  # noqa: S106 (the fake's)
        yield fake


def _password(_question: LoginQuestion) -> str:
    return "secret"


def _no_question(question: LoginQuestion) -> Optional[str]:
    raise AssertionError(question.text)


def _key() -> Path:
    """Return where the fake ``ssh`` looks for the user's key."""
    return Path(os.environ["FAKE_SSH_KEY"])


def _make_key(passphrase: str = "") -> str:
    """Make the user's key before the test, and return its public half."""
    _key().parent.mkdir(exist_ok=True)
    argv = ["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-C", "mine", "-f", str(_key())]
    subprocess.run(argv, check=True)  # noqa: S603 (the test's own key)
    return Path(f"{_key()}.pub").read_text()


def _accepted(ssh: FakeSSH) -> Path:
    """Return the machine's file of the keys that it accepts."""
    return ssh.folder / ".ssh" / "authorized_keys"


def _configure(*lines: str) -> None:
    """Make ``ssh -G`` print ``lines`` for the user's keys and agent."""
    real = shutil.which("ssh")
    printed = " ".join(f"'{line}'" for line in lines)
    config = f"{real} \"$@\" | grep -v ^identit; printf '%s\\n' {printed}; exit"
    _put_on_path("ssh", f'case "$*" in *" -G "*) {config};; esac\nexec {real} "$@"')


def _set_home(monkeypatch: pytest.MonkeyPatch) -> Path:
    """Give the account an empty home, and return its ``~/.ssh``. ``HOME`` says another one."""
    home = Path(os.environ["FAKE_SSH_ROOT"]).parent / "home"
    (home / ".ssh").mkdir(parents=True, mode=0o700)
    account = SimpleNamespace(pw_dir=str(home), pw_name="me")

    def the_account(_uid: int) -> SimpleNamespace:
        return account

    monkeypatch.setattr("pwd.getpwuid", the_account)
    monkeypatch.setenv("HOME", str(home.with_name("elsewhere")))
    return home / ".ssh"


def _default_configuration(monkeypatch: pytest.MonkeyPatch) -> Path:
    """Play a user who configured nothing, and return their empty ``~/.ssh``."""
    _put_on_path("ssh-add", "exit 2")  # no agent
    # what ssh -G of OpenSSH 8.9 prints
    names = ("rsa", "ecdsa", "ecdsa_sk", "ed25519", "ed25519_sk", "xmss", "dsa")
    _configure(*(f"identityfile ~/.ssh/id_{name}" for name in names), "identitiesonly no")
    return _set_home(monkeypatch)


def _is_running(pid: int) -> bool:
    """Return whether the process runs: one that has ended can wait for its parent."""
    done = subprocess.run(  # noqa: S603 (a fixed command)
        ["ps", "-o", "stat=", "-p", str(pid)],  # noqa: S607 (the system's)
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip()[:1] not in {"", "Z"}


def _put_on_path(name: str, script: str) -> None:
    """Put a program called ``name`` before the others of ``PATH``."""
    folder = Path(os.environ["FAKE_SSH_ROOT"]).parent / "programs"
    folder.mkdir(exist_ok=True)
    assert not (folder / name).exists()  # a second one would call itself without end
    (folder / name).write_text(f"#!/bin/sh\n{script}\n")
    (folder / name).chmod(0o755)
    os.environ["PATH"] = f"{folder}{os.pathsep}{os.environ['PATH']}"


def test_a_user_without_a_key_types_the_password_once(ssh: FakeSSH) -> None:
    """The key is made and installed; no command then needs a person or an open connection."""
    assert install_key(SERVER, _password)
    close_connection(SERVER)

    assert SSHTransport("server").run(["true"], timeout=30).returncode == 0
    assert _key().stat().st_mode & 0o777 == 0o600
    assert _accepted(ssh).stat().st_mode & 0o777 == 0o600
    assert _accepted(ssh).parent.stat().st_mode & 0o777 == 0o700
    assert sorted(path.name for path in _key().parent.iterdir()) == ["id_ed25519", "id_ed25519.pub"]
    assert install_key(SERVER, _no_question)


def test_the_key_of_the_user_is_installed_unchanged(ssh: FakeSSH) -> None:
    """The keys already on the machine stay, also after a last line without its end."""
    public = _make_key()
    private = _key().read_bytes()
    _accepted(ssh).parent.mkdir(mode=0o700)
    _accepted(ssh).write_text("ssh-ed25519 AAAA other")

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == f"ssh-ed25519 AAAA other\n{public}"
    assert _key().read_bytes() == private


def test_a_machine_that_also_wants_a_code_keeps_one_key(ssh: FakeSSH) -> None:
    """It keeps asking for a person: each click would add a line."""
    public = _make_key()
    ssh.require_login(password="secret", code="secret", with_key=["code"])  # noqa: S106 (the fake's)

    for _ in range(2):
        with pytest.raises(ConnectionFailedError, match="still asks for a person") as raised:
            install_key(SERVER, _password)

        assert raised.value.kind is SSHErrorKind.login_needed
    assert _accepted(ssh).read_text() == public
    assert SSHTransport("server").run(["true"], timeout=30).returncode == 0  # still open

    close_connection(SERVER)
    questions: list[str] = []

    def ask(question: LoginQuestion) -> str:
        questions.append(question.text)
        return "secret"

    assert open_connection(SERVER, ask)
    assert questions == ["Code:"]  # no longer the password


def test_installing_a_key_ends_the_need_of_a_person(ssh: FakeSSH) -> None:
    """The commands log in by themselves again, after a login with a password."""
    del ssh
    open_connection(SERVER, _password)

    assert install_key(SERVER, _password)
    close_connection(SERVER)

    assert SSHTransport("server").run(["true"], timeout=30).returncode == 0


def test_giving_up_leaves_no_key(ssh: FakeSSH) -> None:
    """Neither this computer nor the machine changes before the login."""
    assert not install_key(SERVER, lambda _question: None)

    assert not _key().exists()
    assert not _accepted(ssh).exists()


def test_a_locked_key_is_not_replaced(ssh: FakeSSH) -> None:
    """The user unlocks it with ``ssh-add``: typing the machine's password would not help."""
    del ssh
    _make_key("a passphrase")

    with pytest.raises(ConnectionFailedError) as raised:
        install_key(SERVER, _no_question)

    assert raised.value.kind is SSHErrorKind.key_locked


def test_a_key_open_to_others_says_so(ssh: FakeSSH) -> None:
    """``ssh`` ignores it too: the help is to close the file, not to unlock the key."""
    del ssh
    _make_key()
    _key().chmod(0o644)

    with pytest.raises(ConnectionFailedError) as raised:
        install_key(SERVER, _no_question)

    assert raised.value.kind is SSHErrorKind.key_permissions


def test_a_key_of_the_agent_is_installed(ssh: FakeSSH) -> None:
    """Not a security key, which waits for a touch, nor a certificate, which is no key."""
    public = _make_key("a passphrase")
    security = _key().with_name("id_ed25519_sk")
    security.touch()
    _put_on_path("ssh-keygen", f"echo {_SECURITY_KEY}")
    _put_on_path(
        "ssh-add",
        f"echo {_SECURITY_KEY}; echo ssh-ed25519-cert-v01@openssh.com BBBB c; cat {_key()}.pub",
    )
    _configure(f"identityfile {security}")

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == public


def test_a_security_key_alone_leaves_a_key_to_make(ssh: FakeSSH) -> None:
    """The runs can't wait for a touch: the user needs another key."""
    _put_on_path("ssh-add", f"echo {_SECURITY_KEY}")
    _configure(f"identityfile {_key()}")

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == Path(f"{_key()}.pub").read_text()


@pytest.mark.parametrize("name", ["id_ed25519", "id_ed25519.pub"])
def test_a_named_key_that_the_agent_holds_is_installed(ssh: FakeSSH, name: str) -> None:
    """``IdentitiesOnly`` keeps the other keys of the agent out, not the one that a file names."""
    public = _make_key("a passphrase")
    _put_on_path("ssh-add", f"echo ssh-ed25519 AAAA other; cat {_key()}.pub")
    _configure(f"identityfile {_key().with_name(name)}", "identitiesonly yes")

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == public


def test_a_locked_key_without_its_public_half_is_known_in_the_agent(ssh: FakeSSH) -> None:
    """``ssh-add`` has unlocked it: asking for that again would lead nowhere."""
    public = _make_key("a passphrase")
    Path(f"{_key()}.pub").rename(_key().with_name("held"))
    _put_on_path("ssh-add", f"cat {_key().with_name('held')}")
    _configure(f"identityfile {_key()}", "identitiesonly yes")

    with pytest.raises(ConnectionFailedError, match="still asks for a person"):
        install_key(SERVER, _password)  # the fake reads the public half in its file

    assert _accepted(ssh).read_text() == public


def test_the_agent_of_the_configuration_is_asked(
    ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A password manager is often set there: ``ssh`` then never asks the agent of the session."""
    public = _make_key("a passphrase")
    monkeypatch.setenv("MANAGER", str(tmp_path))
    _put_on_path("ssh-add", f'[ "$SSH_AUTH_SOCK" = {tmp_path}/agent ] && cat {_key()}.pub')
    _configure(f"identityfile {_key()}", "identityagent ${MANAGER}/agent")

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == public


def test_the_first_key_that_logs_in_alone_is_installed(
    ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A locked key before it, or a file that doesn't exist, is no reason to stop."""
    home = _default_configuration(monkeypatch)
    _make_key("a passphrase")
    shutil.copy(_key(), home / "id_rsa")
    _key().unlink()
    Path(f"{_key()}.pub").unlink()
    public = _make_key()
    shutil.copy(_key(), home / "id_ed25519")

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == public


def test_a_new_key_takes_the_name_of_its_type(
    ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ssh`` looks for ``id_rsa`` first, but this name says another type.

    It looks in the home of the account, also when ``HOME`` says another one.
    """
    home = _default_configuration(monkeypatch)

    with pytest.raises(ConnectionFailedError, match="still asks for a person"):
        install_key(SERVER, _password)  # the fake looks for another key than this one

    assert sorted(path.name for path in home.iterdir()) == ["id_ed25519", "id_ed25519.pub"]
    assert _accepted(ssh).read_text() == (home / "id_ed25519.pub").read_text()
    assert not Path(os.environ["HOME"]).exists()


@pytest.mark.parametrize(
    "name",
    ["none", "~/.ssh/%C", "${NOT_SET_HERE}/key", "/$HOME/key", "keys/mine", "/keys/mine.pub"],
)
def test_no_key_is_made_where_ssh_would_not_find_it(
    ssh: FakeSSH, name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The user learns it before they type: a key in the app's folder could be published."""
    monkeypatch.chdir(tmp_path)
    before = sorted(tmp_path.iterdir())
    _configure(f"identityfile {name}")

    with pytest.raises(MachinesError, match="make a key with ssh-keygen"):
        install_key(SERVER, _no_question)

    assert {path.name for path in tmp_path.iterdir()} - {path.name for path in before} == {
        "programs"
    }
    assert not _accepted(ssh).exists()


@pytest.mark.parametrize("name", ["%d/.ssh/%u-%r_key", "~//.ssh/me-you_key", "~me/.ssh/me-you_key"])
def test_a_key_named_as_ssh_allows_is_found(
    ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Such as a key for each account: a second one would be made beside it."""
    public = _make_key()
    home = _set_home(monkeypatch)
    shutil.copy(_key(), home / "me-you_key")

    def the_account(_name: str) -> SimpleNamespace:
        return SimpleNamespace(pw_dir=str(home.parent))

    monkeypatch.setattr("pwd.getpwnam", the_account)
    _configure(f"identityfile {name}", "user you")

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == public


@pytest.mark.parametrize(
    "line", ["pubkeyauthentication false", "preferredauthentications password"]
)
def test_a_configuration_without_keys_says_so_before_the_password(ssh: FakeSSH, line: str) -> None:
    """``ssh`` would never offer the key that the user installs."""
    _make_key()
    _configure(f"identityfile {_key()}", line)

    with pytest.raises(MachinesError, match="told to use no key"):
        install_key(SERVER, _no_question)

    assert not _accepted(ssh).exists()


def test_a_login_by_a_ticket_does_not_replace_the_key(ssh: FakeSSH) -> None:
    """A Kerberos ticket ends: the commands would then fail, though the app said all is well."""
    public = _make_key()
    real = shutil.which("ssh")
    _put_on_path(
        "ssh",
        'case "$*" in *GSSAPIAuthentication=no*) ;; *ControlPath=none*) exit 0;; esac\n'
        f'exec {real} "$@"',
    )

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == public


def test_a_machine_that_takes_only_tickets_says_so(ssh: FakeSSH) -> None:
    """It asks for nobody: the commands go on with the ticket."""
    public = _make_key()
    real = shutil.which("ssh")
    _put_on_path(
        "ssh",
        'case "$*" in *GSSAPIAuthentication=no*) exit 255;; *ControlPath=none*) exit 0;; esac\n'
        f'exec {real} "$@"',
    )

    with pytest.raises(MachinesError, match="doesn't accept it: you log in another way"):
        install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == public


def test_the_ssh_of_a_gateway_asks_nothing_and_ends(
    ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It doesn't know ``BatchMode``: it would ask in the terminal of the app, and stay there."""
    del ssh
    monkeypatch.setenv("DISPLAY", ":0")
    seen = tmp_path / "seen"
    _put_on_path(
        "ssh",
        f'echo "$SSH_ASKPASS_REQUIRE,$DISPLAY,$SSH_ASKPASS" > {seen}\n'
        f"sleep 60 & echo $! >> {seen}; wait",
    )

    for timeout in (1, 5, 30):  # until the program had the time to write
        assert not key_is_enough(SSHTransport("server"), timeout)
        if seen.exists() and len(seen.read_text().split()) == 2:
            break

    asks, pid = seen.read_text().split()
    assert asks == "never,,"
    deadline = time.monotonic() + 30
    while _is_running(int(pid)):
        assert time.monotonic() < deadline, "the ssh of the gateway still runs"
        time.sleep(0.05)


@pytest.mark.parametrize("named", [True, False])
def test_a_key_accepted_already_only_needs_the_trust_in_the_machine(
    ssh: FakeSSH, tmp_path: Path, *, named: bool
) -> None:
    """The first login to a new machine asks about its host key alone: nothing is added."""
    public = _make_key()
    _accepted(ssh).parent.mkdir(mode=0o700)
    _accepted(ssh).write_text(public)
    file = _key() if named else "none"
    trusted = tmp_path / "trusted"
    real = shutil.which("ssh")
    # ssh refuses an unknown machine without a question, or asks when a person logs in
    unknown = "echo 'Host key verification failed.' >&2; exit 255"
    ask = '[ "$("$SSH_ASKPASS" "The authenticity of host \'a\' (yes/no)? ")" = yes ]'
    _put_on_path(
        "ssh",
        f"""case "$*" in
*" -G "*) {real} "$@" | grep -v ^identityfile; echo identityfile {file}; exit;;
*" -O "*) ;;
*BatchMode=yes*) [ -e {trusted} ] || {{ {unknown}; }};;
*) [ -e {trusted} ] || {{ {ask} && touch {trusted}; }} || {{ {unknown}; }};;
esac
exec {real} "$@\"""",
    )
    questions: list[LoginQuestion] = []

    def ask_person(question: LoginQuestion) -> str:
        questions.append(question)
        return "yes"

    assert install_key(SERVER, ask_person)

    assert [question.is_host_key for question in questions] == [True]
    assert _accepted(ssh).read_text() == public


def test_a_public_half_alone_is_not_replaced(ssh: FakeSSH) -> None:
    """An agent or a card can hold the other half: a new key would make it useless."""
    del ssh
    _make_key()
    _key().unlink()

    with pytest.raises(MachinesError, match="make a key with ssh-keygen"):
        install_key(SERVER, _no_question)

    assert not _key().exists()


def test_a_key_made_meanwhile_by_another_window_is_kept(ssh: FakeSSH) -> None:
    """Two clicks at once: the second never writes over the key that the first installed."""
    made: list[str] = []

    def ask(_question: LoginQuestion) -> str:
        made.extend([_make_key(), _key().read_text()])
        return "secret"

    assert install_key(SERVER, ask)

    assert [Path(f"{_key()}.pub").read_text(), _key().read_text()] == made
    assert _accepted(ssh).read_text() == made[0]


def test_a_machine_that_cannot_keep_the_key_says_why(ssh: FakeSSH) -> None:
    """Such as a home that is full or read-only."""
    _accepted(ssh).parent.touch()

    with pytest.raises(MachinesError, match=r"can't be installed in ~/\.ssh on server: mkdir: "):
        install_key(SERVER, _password)


def test_a_computer_that_cannot_make_a_key_says_why(ssh: FakeSSH) -> None:
    """The error of ``ssh-keygen`` reaches the user."""
    del ssh
    _put_on_path("ssh-keygen", "echo 'No space left on device' >&2; exit 1")

    with pytest.raises(MachinesError, match="made no key: No space left"):
        install_key(SERVER, _password)


def test_a_locked_key_made_meanwhile_is_not_taken_for_installed(ssh: FakeSSH) -> None:
    """Its public half can't be read without the passphrase: nothing goes to the machine."""

    def ask(_question: LoginQuestion) -> str:
        _make_key("a passphrase")
        return "secret"

    with pytest.raises(MachinesError, match="made no key: "):
        install_key(SERVER, ask)

    assert not _accepted(ssh).exists()


@pytest.fixture
def closed(tmp_path: Path) -> Iterator[Path]:
    """Return a folder that the user can neither read nor write."""
    if os.geteuid() == 0:
        skip("root can write everywhere")
    folder = tmp_path / "closed"
    folder.mkdir(mode=0o000)
    yield folder
    folder.chmod(0o700)


def test_a_closed_folder_is_no_place_for_a_key(ssh: FakeSSH, closed: Path) -> None:
    """The user learns it before they type a password."""
    del ssh
    _configure(f"identityfile {closed}/folder/key", "identityagent none")

    with pytest.raises(MachinesError, match="make a key with ssh-keygen"):
        install_key(SERVER, _no_question)


def test_a_closed_folder_leaves_the_next_name(ssh: FakeSSH, closed: Path) -> None:
    """Such as a key of the administrator, which the system's configuration names first."""
    _configure(f"identityfile {closed}/key", f"identityfile {_key()}", "identityagent none")

    assert install_key(SERVER, _password)

    assert _accepted(ssh).read_text() == Path(f"{_key()}.pub").read_text()


def test_a_folder_lost_meanwhile_says_why(ssh: FakeSSH, tmp_path: Path) -> None:
    """Such as a disk that is full once the user has typed the password."""
    _configure(f"identityfile {tmp_path}/new/key", "identityagent none")

    def ask(_question: LoginQuestion) -> str:
        (tmp_path / "new").touch()
        return "secret"

    with pytest.raises(MachinesError, match=r"No key can be made in .*new: "):
        install_key(SERVER, ask)

    assert not _accepted(ssh).exists()


def test_a_missing_ssh_add_is_named(ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch) -> None:
    """The help is to install the OpenSSH client."""
    del ssh
    # a login that asks for a password; the other commands fail, as without a connection
    _put_on_path(
        "ssh",
        'case "$*" in *" -G "*) exit 0;; *BatchMode=yes*|*" -O "*) exit 255;; esac\n'
        'exec "$SSH_ASKPASS" "password: "',
    )
    monkeypatch.setenv("PATH", os.environ["PATH"].split(os.pathsep)[0])

    with pytest.raises(MachinesError, match="ssh-add isn't installed"):
        install_key(SERVER, _no_question)


def test_an_open_connection_does_not_hide_that_no_key_can_be_made(ssh: FakeSSH) -> None:
    """The login then asks nothing: the reason must still reach the user."""
    del ssh
    assert open_connection(SERVER, _password)
    _configure("identityfile none")

    with pytest.raises(MachinesError, match="make a key with ssh-keygen"):
        install_key(SERVER, _no_question)


def test_a_program_that_hangs_is_a_timeout(ssh: FakeSSH, monkeypatch: pytest.MonkeyPatch) -> None:
    """``ssh-keygen`` can wait for a disk that doesn't answer."""
    del ssh
    _make_key()
    _put_on_path("ssh-keygen", "exec sleep 60")
    monkeypatch.setattr("composeui_hpc.runner.keys._KEYGEN_S", 0.2)

    with pytest.raises(CommandTimeoutError, match=r"0\.2 s"):
        install_key(SERVER, _no_question)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows installs no key")
def test_a_machine_without_ssh_takes_no_key() -> None:
    """The app learns that there is nothing to install."""
    local = Machine(
        name="here", kind=Local(), workspace=PurePosixPath("/w"), tmpdir=PurePosixPath("/w/tmp")
    )

    with pytest.raises(MachinesError, match="isn't reached through ssh"):
        install_key(local, _no_question)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows alone")
def test_windows_points_to_the_command() -> None:
    """The user can install the key by hand there."""
    with pytest.raises(MachinesError, match="Test connection shows the command"):
        install_key(SERVER, _no_question)

"""Install the user's key on a machine: the password or the code is then asked once, not each day.

``install_key`` logs in as ``open_connection`` does, then adds the public half of a key to the
account's ``~/.ssh/authorized_keys``, as ``ssh-copy-id`` does.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Union

from composeui_hpc.runner.login import login_transport, open_connection
from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.transport.errors import (
    CommandTimeoutError,
    ConnectionFailedError,
    SSHErrorKind,
    classify_ssh_error,
    decode_output,
)
from composeui_hpc.runner.transport.ssh import (
    connection_options,
    key_is_enough,
    login_mark,
    ssh_config,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from composeui_hpc.runner.login import LoginQuestion
    from composeui_hpc.runner.model import Machine
    from composeui_hpc.runner.transport.ssh import SSHTransport

__all__ = ["install_key"]

# the key that this module makes, among the names that ssh looks for by default
_NEW_KEY = "id_ed25519"
# the end of the name of a public half
_PUBLIC = ".pub"
# the other default names say another type: a key of this module's never takes one
_OTHER_TYPES = ("id_rsa", "id_ecdsa", "id_ecdsa_sk", "id_ed25519_sk", "id_xmss", "id_dsa")
# keys that can't log in alone: a security key waits for a touch, and servers refuse DSA
_NOT_ALONE = ("sk-", "ssh-dss")
# seconds that ssh-keygen and ssh-add get, on this computer
_KEYGEN_S = 60
# adds the line of the standard input once. The file can end without a line break, and SELinux
# wants its own label on it, as ssh-copy-id knows
_ADD = """umask 077
cd && mkdir -p .ssh || exit
key=$(cat)
file=.ssh/authorized_keys
grep -qxF -- "$key" "$file" 2>/dev/null && exit
if [ -s "$file" ] && [ -n "$(tail -c 1 "$file")" ]; then key="
$key"; fi
printf '%s\\n' "$key" >> "$file" || exit
if command -v restorecon >/dev/null 2>&1; then restorecon -F .ssh "$file" 2>/dev/null; fi
exit 0
"""


def install_key(
    machine: Machine, ask: Callable[[LoginQuestion], Optional[str]], *, timeout: float = 120
) -> bool:
    """Install a key on ``machine``, so that the commands log in without a person.

    ``ask`` answers the questions of ``ssh``, and ``timeout`` bounds the wait, as for
    ``open_connection``. Return ``False`` when ``ask`` gives up, and ``True`` once the key alone
    logs in. When it does already, nothing is asked or changed.

    It installs the key that ``ssh`` offers already: a file without a passphrase, or a key of the
    agent. Without any key, it makes one, without a passphrase, in ``~/.ssh/id_ed25519``, or where
    the user's ``IdentityFile`` says. It never changes a key that exists. When there is no key to
    install, it raises before the user types a password or a code.

    Raise ``ConnectionFailedError`` as ``open_connection`` does, and with these kinds:
    ``key_locked`` when the only keys have a passphrase and no agent holds them,
    ``key_permissions`` when other users can read them, and ``login_needed`` when the key is
    installed but the machine still asks for a person. The connection then stays open. Raise
    ``MachinesError`` for a machine that ``ssh`` doesn't reach, on Windows, when the user's
    configuration turns keys off, and when no key can be made or installed. Raise
    ``CommandTimeoutError``, ``ValueError`` and ``OSError`` as ``open_connection`` does.
    """
    if sys.platform == "win32":  # pragma: no cover (tests/test_keys.py covers it on Windows)
        msg = (
            f"The key of {machine.name} can't be installed from Windows here. Test connection "
            "shows the command that installs it."
        )
        raise MachinesError(msg)
    transport = login_transport(machine)
    if not key_is_enough(transport, timeout, key_only=True) and not _log_in_and_add(
        machine, transport, ask, timeout
    ):
        return False
    with contextlib.suppress(OSError):  # no mark, or a folder that the user can't read
        login_mark(transport.target).unlink()
    return True


def _log_in_and_add(
    machine: Machine,
    transport: SSHTransport,
    ask: Callable[[LoginQuestion], Optional[str]],
    timeout: float,
) -> bool:
    """Log in with a person, and add the key; return ``False`` when they give up."""
    key: Union[str, Path, ConnectionFailedError, MachinesError]
    try:
        key = _find_key(ssh_config(transport, connection_options(transport)))
    except (ConnectionFailedError, MachinesError) as error:
        key = error
    asked: list[LoginQuestion] = []

    def ask_with_a_key(question: LoginQuestion) -> Optional[str]:
        # without a key to install, the user would type for nothing. But a machine never seen
        # before can take a key that only ssh finds: its question about the host key goes on
        if isinstance(key, Exception) and not question.is_host_key:
            raise key
        asked.append(question)
        return ask(question)

    if not open_connection(machine, ask_with_a_key, timeout=timeout):
        return False
    if (
        asked
        and all(question.is_host_key for question in asked)
        and key_is_enough(transport, timeout, key_only=True)
    ):
        return True  # only the trust in the machine was missing
    if isinstance(key, Exception):
        raise key
    # made only now: a user who gives up keeps their computer as it was
    _add(machine, transport, _make_key(key) if isinstance(key, Path) else key, timeout)
    if not key_is_enough(transport, timeout, key_only=True):
        if key_is_enough(transport, timeout):
            msg = (
                f"The key is installed, but {machine.name} doesn't accept it: you log in another "
                "way, such as with a Kerberos ticket."
            )
            raise MachinesError(msg)
        msg = f"The key is installed, but {machine.name} still asks for a person."
        raise ConnectionFailedError(SSHErrorKind.login_needed, msg)
    return True


def _find_key(config: dict[str, tuple[str, ...]]) -> Union[str, Path]:
    """Return the public half of a key that ``ssh`` offers and that logs in without a person.

    Or, when the user has no key, the file where ``ssh`` looks for one. Raise when the user has one
    that can't be used, or when no key can be made.
    """
    ways = config.get("preferredauthentications", ("publickey",))[0].split(",")
    if (
        config.get("pubkeyauthentication", ("yes",))[0] in {"no", "false"}
        or "publickey" not in ways
    ):
        msg = (
            "Your ssh is told to use no key for this machine: change PubkeyAuthentication or "
            "PreferredAuthentications in ~/.ssh/config."
        )
        raise MachinesError(msg)
    names = [name for name in config.get("identityfile", ()) if name != "none"]
    files = [_expand(name, config) for name in names]
    refused = []
    for file in files:
        # a public half names a key of the agent: ssh-keygen would ask to hide it from the others
        if file.suffix != _PUBLIC and _is_file(file):
            # an empty passphrase: it fails on a locked key, and never asks
            done = _run(["ssh-keygen", "-y", "-P", "", "-f", str(file)])
            line = decode_output(done.stdout).strip()
            if done.returncode != 0:
                refused.append(decode_output(done.stderr))
            elif not line.startswith(_NOT_ALONE):
                return line
    if lines := _agent_keys(config, files):
        return lines[0]
    if refused:
        text = "".join(refused)
        kind = classify_ssh_error(text)
        if kind is not SSHErrorKind.key_permissions:
            kind = SSHErrorKind.key_locked
        raise ConnectionFailedError(kind, text)
    return _free_file(files)


def _free_file(files: Sequence[Path]) -> Path:
    """Return the first of ``files`` that a new key can take, or raise ``MachinesError``."""
    for file in files:
        if (
            file.name not in _OTHER_TYPES
            and file.suffix != _PUBLIC
            # a token or a variable that only ssh knows
            and not set("%$") & set(str(file))
            and file.is_absolute()
            and not os.path.lexists(file)
            # alone, it can belong to a key that an agent or a card holds
            and not os.path.lexists(_public(file))
            and _can_be_made(file)
        ):
            return file
    named = ", ".join(map(str, files)) or "none"
    msg = f"No key can be made where ssh looks for one ({named}): make a key with ssh-keygen."
    raise MachinesError(msg)


def _agent_keys(config: dict[str, tuple[str, ...]], files: Sequence[Path]) -> list[str]:
    """Return the keys of the agent that ``ssh`` asks, those that log in without a person."""
    (agent,) = config.get("identityagent", ("SSH_AUTH_SOCK",))
    if agent == "none":
        return []
    environment = dict(os.environ)
    if agent != "SSH_AUTH_SOCK":
        # the path of its socket, or the name of a variable that holds it
        variable = re.fullmatch(r"\$(\w+)", agent)
        environment["SSH_AUTH_SOCK"] = (
            os.environ.get(variable[1], "") if variable else str(_expand(agent, config))
        )
    # it fails without an agent, or with an empty one
    lines = decode_output(_run(["ssh-add", "-L"], environment).stdout).splitlines()
    usable = [
        line
        for line in lines
        if line.startswith(("ssh-", "ecdsa-"))
        and not line.startswith(_NOT_ALONE)
        and "-cert-v01@" not in line.split()[0]  # a certificate: authorized_keys takes none
    ]
    if config.get("identitiesonly") != ("yes",):
        return usable
    # ssh then offers only the keys that a file names: a public half, or a private one with a
    # passphrase, whose public half can be read
    named = set()
    halves = {half for file in files for half in (file, _public(file)) if _is_file(half)}
    for half in halves:
        done = _run(["ssh-keygen", "-l", "-E", "sha256", "-f", str(half)])
        named.update(decode_output(done.stdout).split()[1:2])
    return [line for line in usable if _fingerprint(line) in named]


def _expand(name: str, config: dict[str, tuple[str, ...]]) -> Path:
    """Return the path that ``ssh`` reads in its configuration, with its variables and tokens.

    As ``ssh`` does, it takes the home of the account, not ``HOME``. What it doesn't know stays.
    """
    import pwd  # noqa: PLC0415 (Windows has none)

    account = pwd.getpwuid(os.getuid())
    tokens = {"d": account.pw_dir, "u": account.pw_name, "%": "%"}
    for token, option in (("h", "hostname"), ("r", "user"), ("p", "port")):
        tokens[token] = config.get(option, (f"%{token}",))[0]

    def value(found: re.Match[str]) -> str:
        if found[1]:
            return os.environ.get(found[1], found[0])
        return tokens.get(found[2], found[0])

    path = re.sub(r"\$\{(\w+)\}|%(.)", value, name)
    if path.startswith("~/"):
        return Path(account.pw_dir, path[2:].lstrip("/"))
    return Path(os.path.expanduser(path))  # noqa: PTH111 (it leaves an unknown ~name as it is)


def _fingerprint(line: str) -> str:
    """Return the fingerprint of a public half, as ``ssh-keygen -l`` prints it."""
    digest = hashlib.sha256(base64.b64decode(line.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _is_file(path: Path) -> bool:
    # Path.is_file raises for a folder that the user can't read
    return os.path.isfile(path)  # noqa: PTH113


def _can_be_made(file: Path) -> bool:
    """Return whether the user can write in the folder of ``file``, or make this folder."""
    folder = file.parent
    while not os.path.lexists(folder):  # or in a folder that the user can't read
        folder = folder.parent
    return os.access(folder, os.W_OK | os.X_OK) and folder.is_dir()


def _public(file: Path) -> Path:
    """Return the file of the public half of the key ``file``, which can be this half."""
    return file if file.suffix == _PUBLIC else file.with_name(f"{file.name}{_PUBLIC}")


def _make_key(file: Path) -> str:
    """Make a key in ``file``, or take the one that another app made there meanwhile."""
    comment = f"composeui-hpc@{socket.gethostname()}"
    try:
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".chpc-", dir=file.parent) as folder:
            new = Path(folder, _NEW_KEY)
            _keygen("-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(new))
            # whole, and never over another key: a link fails when the name is taken
            with contextlib.suppress(FileExistsError):
                os.link(new, file)
                os.link(_public(new), _public(file))
    except OSError as error:
        msg = f"No key can be made in {file.parent}: {error.strerror}"
        raise MachinesError(msg) from None
    return _keygen("-y", "-P", "", "-f", str(file))


def _keygen(*options: str) -> str:
    """Run ``ssh-keygen`` and return its output, or raise ``MachinesError`` with its error."""
    done = _run(["ssh-keygen", *options])
    if done.returncode != 0:
        msg = f"ssh-keygen made no key: {decode_output(done.stderr).strip()}"
        raise MachinesError(msg)
    return decode_output(done.stdout).strip()


def _add(machine: Machine, transport: SSHTransport, line: str, timeout: float) -> None:
    """Add ``line`` to the keys that the account of ``machine`` accepts."""
    done = transport.run(["sh", "-c", _ADD], timeout=timeout, stdin=line.encode())
    if done.returncode != 0:
        reason = decode_output(done.stderr).strip()
        msg = f"The key can't be installed in ~/.ssh on {machine.name}: {reason}"
        raise MachinesError(msg)


def _run(
    argv: Sequence[str], environment: Optional[dict[str, str]] = None
) -> subprocess.CompletedProcess[bytes]:
    """Run a program of OpenSSH on this computer, with no input, whatever its exit code."""
    try:
        return subprocess.run(  # noqa: S603 (an argv list, no shell)
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_KEYGEN_S,
            env=environment,
            check=False,
        )
    except FileNotFoundError:
        msg = f"{argv[0]} isn't installed on your computer: install the OpenSSH client."
        raise MachinesError(msg) from None
    except subprocess.TimeoutExpired:
        raise CommandTimeoutError(argv, _KEYGEN_S) from None

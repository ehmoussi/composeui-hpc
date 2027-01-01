"""The transport of an ``ssh`` machine: the system's OpenSSH client, run as a process."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shlex
import signal
import stat
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from typing_extensions import override

from composeui_hpc.runner.transport.errors import (
    CommandTimeoutError,
    ConnectionFailedError,
    SSHErrorKind,
    TransportError,
    classify_ssh_error,
    decode_output,
)
from composeui_hpc.runner.transport.process import ProcessTransport

if TYPE_CHECKING:
    from collections.abc import Sequence

# ssh's own exit code when it fails; the companion's remote commands never use it
_SSH_FAILED = 255
# a Unix socket's path: 104 bytes on macOS, 108 on Linux, its last byte a NUL
_SOCKET_PATH_LIMIT = 104
# seconds that a shared connection stays open without use
_PERSIST_S = 60
# ssh's %C: the SHA-1 of the connection, in hex
_HASH_LENGTH = 40
# seconds that ssh gets to read its configuration, with no connection
_CONFIG_S = 15
# what NEVER_DIRECT writes on ssh's error output: no version of OpenSSH writes it
_LOGIN_NEEDED = "composeui-hpc: a person must log in"
# what ssh writes when the machine takes no more command on a connection (MaxSessions)
_TOO_MANY = "Session open refused by peer"
NEVER_DIRECT = f"ProxyCommand=sh -c 'echo \"{_LOGIN_NEEDED}\" >&2; exit 1'"
"""The option of a machine that needs a person: ``ssh`` uses the connection that is open, or fails.

It never reaches the machine by itself: many refused logins can make a machine block the address.
``ssh`` runs a ``ProxyCommand`` in place of a new connection, and only then."""


def control_folder() -> Optional[Path]:
    """Return the private folder of the shared connections' sockets, made if missing.

    ``None`` on Windows, whose OpenSSH has no ``ControlMaster``. A Unix socket's path is
    limited to about 104 bytes: the folder is short, and ``%C`` names each socket by a hash.
    The folder is in ``XDG_RUNTIME_DIR`` when it exists and is short enough, else in ``/tmp``.
    Raise ``TransportError`` when the folder exists but isn't private to this account.
    """
    if sys.platform == "win32":  # pragma: no cover (the Windows run of the tests covers it)
        return None
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    # a runtime folder that is gone, such as after WSL ends the account's session, isn't used
    folder = Path(runtime, "chpc") if runtime and Path(runtime).is_dir() else None
    if folder is None or len(os.fsencode(folder)) + len("/") + _HASH_LENGTH >= _SOCKET_PATH_LIMIT:
        # /tmp, not the temporary folder, which is too long on macOS; checked private below
        folder = Path(f"/tmp/chpc-{os.getuid()}")  # noqa: S108
    folder.mkdir(mode=0o700, exist_ok=True)
    status = folder.lstat()
    if (
        not stat.S_ISDIR(status.st_mode)
        or status.st_uid != os.getuid()
        or stat.S_IMODE(status.st_mode) & 0o077
    ):
        msg = (
            f"The folder of the shared SSH connections, {folder}, must be a folder of this "
            "account that only it can open (mode 700). Remove it, or make it so."
        )
        raise TransportError(msg)
    return folder


def login_mark(target: str) -> Path:
    """Return the file that says that ``target`` needs a person to log in.

    It outlives a restart of this computer, unlike the connections: the machine then still needs
    a person.
    """
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    name = hashlib.sha256(target.encode()).hexdigest()
    return Path(state, "composeui-hpc", "logins", name)


def needs_person(target: str) -> bool:
    """Return whether ``target`` is noted as needing a person to log in."""
    try:
        login_mark(target).stat()
    except OSError:  # no mark, or a folder that the user can't read: no login could write there
        return False
    return True


def failure_kind(text: str) -> SSHErrorKind:
    """Return why ``ssh``, run with the options of ``SSHTransport``, failed with ``text``."""
    # a machine that has too many commands at once on the open connection refuses one:
    # ssh then tries a connection of its own too, but the user has nothing to do
    if _LOGIN_NEEDED in text and _TOO_MANY not in text:
        return SSHErrorKind.login_needed
    return classify_ssh_error(text)


class SSHTransport(ProcessTransport):
    """Runs each command on a machine through ``ssh``, with no prompt ever.

    ``target`` is anything ``ssh`` accepts, such as a ``Host`` alias of ``~/.ssh/config``.
    """

    def __init__(self, target: str, *, compress: bool = True, verbose: bool = False) -> None:
        """Reach ``target``; ``compress`` turns on ``ssh -C``, and ``verbose`` ``ssh -v``.

        ``ssh -v`` tells a key locked by a passphrase from a refused login.
        """
        if not target:
            msg = "An SSH machine needs an address"
            raise ValueError(msg)
        self.target = target
        self.compress = compress
        self.verbose = verbose

    def options(self) -> list[str]:
        """Return the options that every ``ssh`` of this transport gets.

        Once a person had to log in to the machine, with ``open_connection``, ``ssh`` only uses
        the connection that is open: it never connects by itself.
        """
        # never a prompt: no password, no passphrase, no host key accepted for the user
        options = ["-o", "BatchMode=yes", *connection_options(self)]
        # Windows shares no connection: nobody can open one there
        if sys.platform != "win32" and needs_person(self.target):
            # first, as ssh keeps the first value of an option. The path as ssh works it out
            # without NEVER_DIRECT, which would change the hash of a machine behind a ProxyJump
            path = ssh_config(self, options)["controlpath"][0].replace("%", "%%")
            # ControlPersist hides what a ProxyCommand writes on the error output
            own = (NEVER_DIRECT, f"ControlPath={path}", "ControlMaster=no", "ControlPersist=no")
            options = [word for option in own for word in ("-o", option)] + options
        return options

    @override
    def _argv(self, command: Sequence[str]) -> list[str]:
        if not command:
            msg = "A command needs at least a program"
            raise ValueError(msg)
        # ssh joins its arguments with spaces and the remote shell parses them again: send one
        # line, each argument quoted. "--" keeps a target that starts with "-" from being read
        # as an option.
        return ["ssh", *self.options(), "--", self.target, shlex.join(command)]

    @override
    def _check_connection(self, argv: Sequence[str], returncode: int, stderr: bytes) -> None:
        if returncode == _SSH_FAILED:
            text = decode_output(stderr)
            raise ConnectionFailedError(failure_kind(text), text)


def run_ssh(args: Sequence[str], *, timeout: float) -> subprocess.CompletedProcess[bytes]:
    """Run ``ssh`` with ``args`` and no input, whatever its exit code."""
    argv = ["ssh", *args]
    try:
        return subprocess.run(  # noqa: S603 (an argv list, no shell on this computer)
            argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        raise CommandTimeoutError(argv, timeout) from None


def ssh_config(transport: SSHTransport, options: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """Return what ``ssh`` reads for the machine, with ``options`` first.

    Each name, in lower case, has its values: ``identityfile`` can have several.
    """
    done = run_ssh([*options, "-G", "--", transport.target], timeout=_CONFIG_S)
    if done.returncode != 0:
        raise ConnectionFailedError(SSHErrorKind.unknown, decode_output(done.stderr))
    config: dict[str, tuple[str, ...]] = {}
    for line in decode_output(done.stdout).splitlines():
        name, _, value = line.partition(" ")
        config[name] = (*config.get(name, ()), value)
    return config


def connection_options(transport: SSHTransport, *, persist: int = _PERSIST_S) -> list[str]:
    """Return the options of a connection, kept for ``persist`` seconds without use."""
    options = [
        "-o",
        "ConnectTimeout=15",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
    ]
    folder = control_folder()
    # None on Windows only, where no test runs ssh
    if folder is not None:  # pragma: no branch
        # ssh expands "%" in the path: only %C, the hash of the connection, is ours
        socket = str(folder).replace("%", "%%") + "/%C"
        options += [
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={socket}",
            "-o",
            f"ControlPersist={persist}",
        ]
    if transport.compress:
        options.append("-C")
    if transport.verbose:
        options.append("-v")
    return options


def key_is_enough(transport: SSHTransport, timeout: float, *, key_only: bool = False) -> bool:
    """Return whether the machine lets the user in without a person, by a new connection.

    The connection that a person opened is left out: it would answer for the key. ``key_only``
    leaves out the other ways to log in without a person, such as a Kerberos ticket, which ends.
    """
    options = ["-o", "BatchMode=yes", "-o", "ControlPath=none", *connection_options(transport)]
    if key_only:
        options = ["-o", "GSSAPIAuthentication=no", "-o", "HostbasedAuthentication=no", *options]
    argv = ["ssh", *options, "--", transport.target, "true"]
    # the ssh of a gateway doesn't know BatchMode: without a terminal or a program to ask with, it
    # fails, instead of asking where the app doesn't see it. Versions before 8.4 need the last two
    environment = {**os.environ, "SSH_ASKPASS_REQUIRE": "never"}
    for name in ("SSH_ASKPASS", "DISPLAY"):
        environment.pop(name, None)
    process = subprocess.Popen(  # noqa: S603 (an argv list, no shell on this computer)
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=environment,
        start_new_session=True,
    )
    try:
        return process.wait(timeout) == 0
    except subprocess.TimeoutExpired:
        return False
    finally:
        if process.poll() is None:
            # with the ssh of its gateway. macOS refuses the signal when it has just ended
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()

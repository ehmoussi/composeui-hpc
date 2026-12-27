"""The transport of an ``ssh`` machine: the system's OpenSSH client, run as a process."""

from __future__ import annotations

import os
import shlex
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from typing_extensions import override

from composeui_hpc.runner.transport.errors import (
    ConnectionFailedError,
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
# ssh's %C: the SHA-1 of the connection, in hex
_HASH_LENGTH = 40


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
        """Return the options that every ``ssh`` of this transport gets."""
        options = [
            # never a prompt: no password, no passphrase, no host key accepted for the user
            "-o",
            "BatchMode=yes",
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
                "ControlPersist=60",
            ]
        if self.compress:
            options.append("-C")
        if self.verbose:
            options.append("-v")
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
            raise ConnectionFailedError(classify_ssh_error(text), text)

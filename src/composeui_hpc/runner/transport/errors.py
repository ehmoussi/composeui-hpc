"""The errors of a transport, and the kinds of ``ssh`` failures read from its error output."""

from __future__ import annotations

import enum
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


class SSHErrorKind(enum.Enum):
    """Why ``ssh`` couldn't run a command. Each kind has its own help."""

    login_refused = "login_refused"
    login_needed = "login_needed"
    key_locked = "key_locked"
    key_permissions = "key_permissions"
    host_unknown = "host_unknown"
    host_changed = "host_changed"
    name_not_found = "name_not_found"
    timeout = "timeout"
    refused = "refused"
    connection_lost = "connection_lost"
    unknown = "unknown"


# In order: the first match wins. A changed host key also prints "Host key verification
# failed.", and a key ignored for its permissions or locked also prints "Permission denied".
# OpenSSH writes these lines in English on Linux and on Windows; only the system's reason after
# "Could not resolve hostname" is translated there, so it is never matched.
_PATTERNS: tuple[tuple[SSHErrorKind, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(pattern, re.MULTILINE))
    for kind, pattern in (
        (SSHErrorKind.host_changed, r"^@ +WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! +@$"),
        (SSHErrorKind.host_unknown, r"^Host key verification failed\.$"),
        (SSHErrorKind.key_permissions, r"^@ +WARNING: UNPROTECTED PRIVATE KEY FILE! +@$"),
        # only ``ssh -v`` tells it: the server accepts the key, but ssh can't sign without the
        # passphrase, and BatchMode never asks for it
        (SSHErrorKind.key_locked, r"^debug1: Server accepts key: "),
        (SSHErrorKind.login_refused, r": Permission denied \([\w,-]+\)\.$"),
        (SSHErrorKind.name_not_found, r"^ssh: Could not resolve hostname "),
        (SSHErrorKind.timeout, r"^ssh: connect to host .+: Connection timed out$"),
        (SSHErrorKind.refused, r"^ssh: connect to host .+: Connection refused$"),
        (SSHErrorKind.connection_lost, r"^Connection to .+ closed by remote host\.$"),
    )
)


def classify_ssh_error(stderr: str) -> SSHErrorKind:
    """Return the kind of failure that ``ssh``'s error output tells, or ``unknown``."""
    text = stderr.replace("\r\n", "\n")
    for kind, pattern in _PATTERNS:
        if pattern.search(text):
            return kind
    return SSHErrorKind.unknown


def decode_output(data: bytes) -> str:
    """Return a command's output as text: UTF-8, or a replacement for what isn't.

    Windows' OpenSSH writes the system's messages in the console's code page.
    """
    return data.decode("utf-8", errors="replace")


class TransportError(Exception):
    """A command or a transfer that the transport couldn't bring to its end."""


class CommandTimeoutError(TransportError):
    """A command still running at its timeout. It was stopped on this computer."""

    def __init__(self, argv: Sequence[str], timeout: float) -> None:
        """Keep the command and its timeout."""
        super().__init__(f"No answer after {timeout:g} s: {argv[0]}")
        self.argv = tuple(argv)
        self.timeout = timeout


class ConnectionFailedError(TransportError):
    """``ssh`` couldn't reach the machine, log in, or keep the connection.

    A failed connection says nothing of the runs on the machine: they go on.
    """

    def __init__(self, kind: SSHErrorKind, stderr: str) -> None:
        """Keep the kind of failure and ``ssh``'s error output."""
        super().__init__(f"ssh failed ({kind.value}): {stderr.strip()}")
        self.kind = kind
        self.stderr = stderr


class TransferError(TransportError):
    """The ``tar`` that sends or reads the files failed on the machine."""

    def __init__(self, message: str, returncode: int, stderr: str) -> None:
        """Keep ``tar``'s exit code and error output."""
        text = f"{message} (tar exited with {returncode})"
        super().__init__(f"{text}: {stderr.strip()}" if stderr.strip() else text)
        self.returncode = returncode
        self.stderr = stderr


class InputChangedError(Exception):
    """An input changed or removed while the run waited for its send: it isn't sent.

    It is no ``TransportError``: the same send, tried again, would fail again.
    """

    def __init__(self, path: Path) -> None:
        """Keep the file's path."""
        super().__init__(
            f"{path} was changed or removed before it was sent. "
            "Start the run again to send the inputs as they are now."
        )
        self.path = path

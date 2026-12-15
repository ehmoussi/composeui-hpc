"""Test what an app does over SSH, without an SSH server.

``fake_ssh`` puts a fake ``ssh`` first on ``PATH``: it runs each command on your computer, in a
folder that plays the machine, and fails as OpenSSH does when a test asks for it. It needs
neither ComposeUI nor a test framework.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Optional

import attrs

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["FakeSSH", "SSHFailure", "fake_ssh"]

SSHFailure = Literal[
    "login_refused",
    "key_locked",
    "key_permissions",
    "host_unknown",
    "host_changed",
    "name_not_found",
    "timeout",
    "refused",
]
"""A failure of ``ssh`` before the command runs, named as its ``SSHErrorKind``."""

_FAILURE = "FAKE_SSH_FAIL"


@attrs.frozen
class FakeSSH:
    """The fake ``ssh`` while it is on ``PATH``; ``folder`` plays the machine."""

    folder: Path

    def fail(self, failure: SSHFailure) -> None:
        """Make each later ``ssh`` fail with ``failure``, until ``work``; no command runs.

        ``ssh`` prints what OpenSSH prints, and exits with 255. ``timeout`` fails at once, with
        the message of a machine that didn't answer.
        """
        os.environ[_FAILURE] = failure

    def work(self) -> None:
        """Make each later ``ssh`` reach the machine again."""
        os.environ.pop(_FAILURE, None)


@contextlib.contextmanager
def fake_ssh(folder: Path) -> Iterator[FakeSSH]:
    """Put a fake ``ssh`` first on ``PATH``, and take it away at the end.

    Every address reaches ``folder``, made if missing. The commands run there with ``sh``, as
    your account and with ``folder`` as their ``HOME``. They see your computer's files, programs
    and cores: give the machine a workspace inside ``folder``. A run still going at the end goes
    on: cancel it or wait for it first.

    It changes ``PATH`` for the whole process, and puts it back. Raise
    ``RuntimeError`` on Windows, which has no ``sh``.
    """
    if sys.platform == "win32":  # pragma: no cover (the Windows run of the tests covers it)
        msg = "The fake ssh needs a POSIX shell: skip the tests that use it on Windows."
        raise RuntimeError(msg)
    folder = folder.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="chpc-test-") as tools:
        program = Path(tools, "ssh")
        # this Python, not the PATH's, which a test may change; -I: none of the app's modules
        command = shlex.join([sys.executable, "-I", str(Path(__file__).with_name("_ssh.py"))])
        # written here: an installed package can lose a script's permission to run
        program.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        program.chmod(0o755)
        variables: dict[str, Optional[str]] = {
            "PATH": os.pathsep.join([tools, os.environ.get("PATH", os.defpath)]),
            "FAKE_SSH_ROOT": str(folder),
            _FAILURE: None,
        }
        with _environment(variables):
            yield FakeSSH(folder)


@contextlib.contextmanager
def _environment(variables: dict[str, Optional[str]]) -> Iterator[None]:
    """Set the environment's ``variables``, ``None`` for none, then put back what they were."""
    before = {name: os.environ.get(name) for name in variables}
    _set(variables)
    try:
        yield
    finally:
        _set(before)


def _set(variables: dict[str, Optional[str]]) -> None:
    for name, value in variables.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

"""A fake ``ssh``: runs the command with ``sh -c`` in ``$FAKE_SSH_ROOT``, which plays the machine.

``composeui_hpc.testing.fake_ssh`` puts it on ``PATH``. The folder is also the command's
``HOME``, as a login starts in the account's home: its core bookings go there.

It skips the options up to ``--`` and the target after it, then joins the command's words with
spaces, as OpenSSH does, so that the shell parses the line again, as a remote shell would.

``$FAKE_SSH_FAIL`` makes it fail as OpenSSH does: it prints the real error output of
``ssh_errors/linux-<kind>.txt`` and exits with 255. With ``-v``, it prints the
verbose sample, ``linux-<kind>-verbose.txt``, where there is one. ``$FAKE_SSH_SYSTEM=windows``
prints the samples of Windows' OpenSSH instead.

- ``login_refused``, ``key_locked``, ``key_permissions``, ``host_unknown``, ``host_changed``,
  ``name_not_found``, ``timeout``, ``refused``: before the command runs.
- ``hang``: never answers, as a machine behind a firewall that drops the packets.
- ``drop_after=<bytes>``: the command runs, and the connection drops once that many bytes have
  passed, standard input and output together. The command's process group gets ``HUP``, as
  ``sshd`` sends it; a process that left the group, such as a detached run, goes on.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NoReturn

SAMPLES = Path(__file__).resolve().parent / "ssh_errors"
_CHUNK = 1 << 16


def sample(kind: str, *, verbose: bool = False) -> bytes:
    """Return OpenSSH's error output for ``kind``: the verbose one with ``-v``, if any."""
    system = os.environ.get("FAKE_SSH_SYSTEM", "linux")
    path = SAMPLES / f"{system}-{kind}-verbose.txt"
    if not (verbose and path.exists()):
        path = SAMPLES / f"{system}-{kind}.txt"
    return path.read_bytes()


def fail(kind: str, *, verbose: bool = False) -> NoReturn:
    """Print OpenSSH's error output for ``kind``, and exit with ssh's own 255."""
    sys.stderr.buffer.write(sample(kind, verbose=verbose))
    sys.stderr.flush()
    os._exit(255)


class DroppedSession:
    """A command whose connection drops once ``limit`` bytes have passed, both ways together."""

    def __init__(self, line: str, limit: int) -> None:
        """Start ``line`` in a process group of its own."""
        self._child = subprocess.Popen(  # noqa: S603 (the command of the test)
            ["sh", "-c", line],  # noqa: S607 (the PATH of the test)
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        self._left = limit
        self._lock = threading.Lock()
        self._dropping = threading.Event()

    def run(self) -> int:
        """Relay the command's input and output until it ends or the connection drops."""
        threading.Thread(target=self._relay_input, daemon=True).start()
        if self._child.stdout is not None:  # always: a pipe
            while data := os.read(self._child.stdout.fileno(), _CHUNK):
                sys.stdout.buffer.write(data[: self._allow(len(data))])
                sys.stdout.flush()
                self._drop_at_limit()
        code = self._child.wait()
        if self._dropping.is_set():
            time.sleep(3600)  # the dropping thread exits with 255
        return code if code >= 0 else 128 - code

    def _relay_input(self) -> None:
        stdin = self._child.stdin
        if stdin is None:  # never: a pipe
            return
        with contextlib.suppress(BrokenPipeError):
            while data := os.read(0, _CHUNK):
                allowed = self._allow(len(data))
                # a command that ended reads no more: the input stops there
                stdin.write(data[:allowed])
                stdin.flush()
                self._drop_at_limit()
        with contextlib.suppress(BrokenPipeError):
            stdin.close()

    def _allow(self, size: int) -> int:
        """Return how many of ``size`` bytes may still pass."""
        with self._lock:
            allowed = min(size, self._left)
            self._left -= allowed
            return allowed

    def _drop_at_limit(self) -> None:
        """End the session as ``sshd`` does when the connection drops, once at the limit."""
        if self._left > 0:
            return
        # the other thread sees the command end, and must not exit before ssh's message
        self._dropping.set()
        sys.stderr.buffer.write(sample("connection_lost"))
        sys.stderr.flush()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._child.pid, signal.SIGHUP)
        os._exit(255)


def main(args: list[str]) -> None:
    """Run the command of ``ssh``'s arguments, or fail as the environment says."""
    if "--" not in args:
        sys.exit("fake ssh: ComposeUI HPC always ends its options with --")
    end = args.index("--")
    command = " ".join(args[end + 2 :])
    root = os.environ["FAKE_SSH_ROOT"]
    os.chdir(root)
    os.environ["HOME"] = root
    failure = os.environ.get("FAKE_SSH_FAIL", "")
    if failure == "hang":
        time.sleep(3600)
    if failure.startswith("drop_after="):
        sys.exit(DroppedSession(command, int(failure.split("=", 1)[1])).run())
    if failure:
        fail(failure, verbose="-v" in args[:end])
    os.execvp("sh", ["sh", "-c", command])  # noqa: S606, S607 (the command and PATH of the test)


if __name__ == "__main__":
    main(sys.argv[1:])

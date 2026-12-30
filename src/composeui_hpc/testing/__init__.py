"""Test what an app does over SSH or on a SLURM cluster, without a server or a cluster.

``fake_ssh`` puts a fake ``ssh`` first on ``PATH``: it runs each command on your computer, in a
folder that plays the machine, and fails as OpenSSH does when a test asks for it. ``fake_slurm``
puts the commands of a fake SLURM there: its jobs run on your computer. They need neither
ComposeUI nor a test framework.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Optional

import attrs

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from composeui_hpc.testing import _slurm

__all__ = ["FakeSSH", "FakeSlurm", "SSHFailure", "fake_slurm", "fake_ssh"]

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
_LOGIN = "FAKE_SSH_LOGIN"


@attrs.frozen
class FakeSSH:
    """The fake ``ssh`` while it is on ``PATH``; ``folder`` plays the machine."""

    folder: Path

    def fail(self, failure: SSHFailure) -> None:
        """Make each later ``ssh`` fail with ``failure``, until ``work``; no command runs.

        ``ssh`` prints what OpenSSH prints, and exits with 255. ``timeout`` fails at once, with
        the message of a machine that didn't answer. A connection that ``hpc.open_connection``
        opened goes on. Once it had to ask, a command without the connection fails with
        ``login_needed`` instead: the failure then shows in ``hpc.open_connection``.
        """
        os.environ[_FAILURE] = failure

    def require_login(self, *, with_key: Sequence[str] = (), **answers: str) -> None:
        """Make the machine ask for these answers at each new login, in their order.

        ``require_login(password="secret", code="123456")`` asks for a password, then a code: use
        ``hpc.open_connection``. The machine takes no key alone, until ``hpc.install_key`` installs
        one: a command before the first login fails with ``login_refused``. After it, a command
        without the connection fails with ``login_needed``: ``hpc.close_connection`` plays a
        connection that drops. ``work`` makes the machine ask nothing again.

        ``with_key`` names the answers that the machine still asks for once it has the key, such as
        ``["code"]``: ``hpc.install_key`` then installs the key, and raises ``login_needed``.
        """
        os.environ[_LOGIN] = json.dumps(
            {"answers": answers, "with_key": {name: answers[name] for name in with_key}}
        )

    def work(self) -> None:
        """Make each later ``ssh`` reach the machine again, with no question.

        A machine that had to ask stays noted as needing a person, until Test connection or
        ``hpc.open_connection`` logs in with nothing to ask.
        """
        os.environ.pop(_FAILURE, None)
        os.environ.pop(_LOGIN, None)


@contextlib.contextmanager
def fake_ssh(folder: Path) -> Iterator[FakeSSH]:
    """Put a fake ``ssh`` first on ``PATH``, and take it away at the end.

    Every address reaches ``folder``, made if missing. The commands run there with ``sh``, as
    your account and with ``folder`` as their ``HOME``. They see your computer's files, programs
    and cores: give the machine a workspace inside ``folder``. A run still going at the end goes
    on: cancel it or wait for it first.

    It changes ``PATH`` for the whole process, and ``XDG_STATE_HOME``, where ComposeUI HPC notes
    the machines that need a person to log in. It puts both back. Raise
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
            _LOGIN: None,
            "FAKE_SSH_KEY": str(Path(tools, "keys", "id_ed25519")),
            "FAKE_SSH_CONNECTIONS": str(Path(tools, "connections")),
            "XDG_STATE_HOME": str(Path(tools, "state")),
        }
        Path(tools, "connections").mkdir()
        with _environment(variables):
            yield FakeSSH(folder)


@attrs.frozen
class FakeSlurm:
    """The fake SLURM while its commands are on ``PATH``; ``folder`` holds its jobs.

    A run's job is named ``chpc-`` and the name of its run folder: ``end`` takes this folder's name.
    """

    folder: Path

    def hold(self, reason: str = "Priority") -> None:
        """Keep each new job in the queue, for ``reason``, one of SLURM's words, until ``go``."""
        self._set(held=reason)

    def go(self) -> None:
        """Start the jobs that wait, and each later one at once."""
        self._set(held=None)

    def refuse(self, message: str) -> None:
        """Make ``sbatch`` refuse each job with ``message``, until ``work``."""
        self._set(refuses=message)

    def lose_answers(self) -> None:
        """Make ``sbatch`` take each job, then fail as when its answer is lost, until ``work``."""
        self._set(loses=True)

    def stop(self) -> None:
        """Make every command fail but ``sacct``, as without a controller, until ``work``."""
        self._set(down=True)

    def work(self) -> None:
        """Make the commands answer again, and ``sbatch`` take the jobs."""
        self._set(refuses=None, loses=False, down=False)

    def forget_ended_jobs(self) -> None:
        """Take the jobs that have ended out of ``squeue``, as SLURM does after a while."""
        self._set(forgets=True)

    def account(self, accounts: Literal["ok", "late", "down", "disabled"]) -> None:
        """Choose what ``sacct`` says of the jobs.

        ``ok``: their state. ``late``: nothing, as just after their end. ``down``: an error, as when
        its database doesn't answer. ``disabled``: that the cluster keeps no accounts.
        """
        self._set(accounts=accounts)

    def end(self, run_folder: str, state: str) -> None:
        """End the job of a run as SLURM does, with ``state``, such as ``TIMEOUT``."""
        cluster = self._cluster()
        jobs = cluster.jobs().items()
        for number in [number for number, job in jobs if job["name"] == f"chpc-{run_folder}"]:
            cluster.end(number, state)

    def options(self, run_folder: str) -> tuple[str, ...]:
        """Return the ``#SBATCH`` options of a run's job, or none without a job."""
        jobs = self._cluster().jobs().values()
        given = [job["options"] for job in jobs if job["name"] == f"chpc-{run_folder}"]
        return tuple(given[-1]) if given else ()

    def _cluster(self) -> _slurm.Cluster:
        from composeui_hpc.testing import _slurm  # noqa: PLC0415 (it needs fcntl)

        return _slurm.Cluster(self.folder)

    def _set(self, **settings: object) -> None:
        with self._cluster().changing() as data:
            data["settings"].update(settings)


@contextlib.contextmanager
def fake_slurm(folder: Path) -> Iterator[FakeSlurm]:
    """Put a fake SLURM first on ``PATH``, and take it away at the end.

    With ``fake_ssh``, a machine of the kind ``Slurm`` runs its jobs on your computer. Its one
    partition is ``main``, and nothing limits a job's cores, memory or time: end a job yourself with
    ``FakeSlurm.end``. ``folder``, made if missing, holds the jobs. Those still there at the end are
    killed. Raise ``RuntimeError`` on a system other than Linux.
    """
    if sys.platform != "linux":  # pragma: no cover (only a run on another system reaches it)
        msg = "The fake SLURM needs Linux: skip the tests that use it on another system."
        raise RuntimeError(msg)
    slurm = FakeSlurm(folder.resolve())
    slurm.work()
    script = str(Path(__file__).with_name("_slurm.py"))
    with tempfile.TemporaryDirectory(prefix="chpc-test-") as tools:
        for name in ("sbatch", "squeue", "sacct", "scancel", "sinfo", "scontrol"):
            command = shlex.join([sys.executable, "-I", script, name])
            Path(tools, name).write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
            Path(tools, name).chmod(0o755)
        variables: dict[str, Optional[str]] = {
            "PATH": os.pathsep.join([tools, os.environ.get("PATH", os.defpath)]),
            "FAKE_SLURM": str(slurm.folder),
        }
        with _environment(variables):
            try:
                yield slurm
            finally:
                cluster = slurm._cluster()  # noqa: SLF001 (this module's)
                for number in cluster.jobs():
                    cluster.end(number, "NODE_FAIL")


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

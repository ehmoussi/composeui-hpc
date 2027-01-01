"""Fixtures shared by the tests: the fake ``ssh`` and the machine it plays."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest
from hypothesis import settings

from composeui_hpc import testing
from composeui_hpc.runner import check, runfolder
from composeui_hpc.runner.transport import LocalTransport, SSHTransport

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from composeui_hpc.runner.transport import Transport

# the app layer's tests and the reference app's need ComposeUI, in the `ui` extra: without it,
# they are left out
collect_ignore: list[str] = (
    []
    if importlib.util.find_spec("composeui")
    else ["app", "sshd/test_example.py", "sshd/test_login_views.py"]
)

# A property test checks a rule, not a time: on a runner slowed by an antivirus or by parallel
# workers, one slow example fails a deadline once, and its replay passes.
settings.register_profile("composeui-hpc", deadline=None)
settings.load_profile("composeui-hpc")

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs sh, tar and the fake ssh")


@pytest.fixture
def control_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point ``XDG_RUNTIME_DIR`` at a short private folder of the test, removed after it.

    ``XDG_STATE_HOME`` too: the notes of the machines that need a person are the test's own.

    The sockets' folder must stay short (``control_folder``): a test's ``tmp_path`` is too long.
    """
    # Windows has no such socket
    short = None if sys.platform == "win32" else "/tmp"  # noqa: S108 (private: mkdtemp makes it)
    root = Path(tempfile.mkdtemp(prefix="chpc-test-", dir=short))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    try:
        yield root
    finally:
        shutil.rmtree(root)


@pytest.fixture
def fake_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control_root: Path) -> Iterator[Path]:
    """Put the fake ``ssh`` first on ``PATH``, and return the folder that plays the machine.

    The folder's real path serves as the remote one too, so that absolute paths work.
    """
    del control_root  # requested for its environment only
    if sys.platform == "win32":
        pytest.skip("the fake ssh needs a POSIX shell")
    # monkeypatch ends after this fixture: it must put back the PATH from before the fake ssh,
    # even when the test changes PATH again
    monkeypatch.setenv("PATH", os.environ["PATH"])
    with testing.fake_ssh(tmp_path / "machine") as ssh:
        yield ssh.folder


@pytest.fixture(params=["local", "ssh"])
def transport(request: pytest.FixtureRequest) -> Transport:
    """Return each transport: the ssh one reaches the fake ssh's folder."""
    if request.param == "ssh":
        request.getfixturevalue("fake_ssh")
        return SSHTransport("server")
    return LocalTransport()


def remote_path(path: Path) -> PurePosixPath:
    """Return ``path`` as the machine names it: the fake machine shares this file system."""
    return PurePosixPath(path.as_posix())


def has_waiter(lock: Path) -> bool:
    """Return whether a ``flock`` command waits for ``lock``, which is held, as descriptor 9.

    ``/proc/locks`` leaves out a lock whose first process has ended, as the shell's ``flock 9``.
    """
    for process in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):  # it has ended meanwhile, or isn't the user's
            # bytes: the name of another test's process can be cut inside a character
            is_flock = (process / "comm").read_bytes() == b"flock\n"
            if is_flock and (process / "fd" / "9").resolve() == lock.resolve():
                return True
    return False


@pytest.fixture
def on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    """Return a function that puts a fake tool, a shell script, first on ``PATH``.

    The machine's commands find it too: the fake ``ssh`` and ``run.sh`` inherit ``PATH``.
    """
    tools = tmp_path / "tools"
    tools.mkdir()
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")

    def put(name: str, script: str) -> None:
        (tools / name).write_text(f"#!/bin/sh\n{script}")
        (tools / name).chmod(0o755)

    return put


#: a fake ``systemd-run`` that caps memory: it says so when it is tried, then runs a run's command,
#: after its options up to ``--``. The real one would depend on this computer's session.
CAPS_MEMORY = """case " $* " in *" --unit="*) ;; *) exit 0;; esac
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
"""


@pytest.fixture
def scope(
    on_path: Callable[[str, str], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str, dict[str, str]], None]:
    """Give ``systemd-run`` a scope of this test's, and return the function that describes it.

    It takes the lines of ``/proc/self/cgroup``, and the files of ``/sys/fs/cgroup`` by their path:
    the check of the memory limit reads them in ``tmp_path``, not this computer's.
    """
    cgroups, sample = tmp_path / "sys-fs-cgroup", tmp_path / "proc-self-cgroup"
    probe = runfolder.MEMORY_PROBE.replace("/sys/fs/cgroup", str(cgroups))
    probe = probe.replace("/proc/self/cgroup", str(sample))
    monkeypatch.setattr(runfolder, "MEMORY_PROBE", probe)
    monkeypatch.setattr(check, "MEMORY_PROBE", probe)
    skip_options = 'while [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n'
    on_path("systemd-run", f'[ "$1" != --help ] || exit 0\n{skip_options}')

    def show(lines: str, files: dict[str, str]) -> None:
        sample.write_text(lines)
        for name, text in files.items():
            (cgroups / name).parent.mkdir(parents=True, exist_ok=True)
            (cgroups / name).write_text(text)

    return show


#: a program that goes on once its main thread has ended: Linux then shows it as a zombie, with more
#: than one thread. Its name is cut inside a character. It ignores ``TERM``, writes the file of
#: its argument, and ends by itself after a minute
MAIN_THREAD_ENDED = """
import ctypes, pathlib, signal, sys, threading, time
def go_on():
    me = pathlib.Path("/proc/self/stat")
    while me.read_text(errors="replace").rpartition(")")[2].split()[0] != "Z":
        time.sleep(0.01)
    pathlib.Path(sys.argv[1]).touch()
    time.sleep(60)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path("/proc/self/comm").write_bytes(b"abcdefghijklmn\\xc3")
threading.Thread(target=go_on).start()
ctypes.CDLL(None).pthread_exit(None)
"""


def kill_starting(folder: Path, signal: str = "KILL") -> None:
    """Kill the session of the ``run.sh`` of ``folder``, which has no ``pid`` yet, and wait."""
    found = subprocess.run(  # noqa: S603
        ["pgrep", "-f", f"{folder}/run.sh"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    session = found.stdout.split()[0]
    deadline = time.monotonic() + 30
    # its flock, a child, goes too: it holds the launch's lock as well
    while subprocess.run(["pkill", f"-{signal}", "-s", session], check=False).returncode == 0:  # noqa: S603, S607
        assert time.monotonic() < deadline, f"the session {session} goes on"
        time.sleep(0.02)

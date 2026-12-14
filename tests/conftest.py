"""Fixtures shared by the tests: the fake ``ssh`` and the machine it plays."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest
from hypothesis import settings

from composeui_hpc.runner.transport import LocalTransport, SSHTransport

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from composeui_hpc.runner.transport import Transport

# the app layer's tests and the reference app's need ComposeUI, in the `ui` extra: without it,
# they are left out
collect_ignore: list[str] = (
    [] if importlib.util.find_spec("composeui") else ["app", "sshd/test_example.py"]
)

# A property test checks a rule, not a time: on a runner slowed by an antivirus or by parallel
# workers, one slow example fails a deadline once, and its replay passes.
settings.register_profile("composeui-hpc", deadline=None)
settings.load_profile("composeui-hpc")

FAKE_FOLDER = Path(__file__).resolve().parent / "fake"

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="runs sh, tar and the fake ssh, a script without extension"
)


@pytest.fixture
def control_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point ``XDG_RUNTIME_DIR`` at a short private folder of the test, removed after it.

    The sockets' folder must stay short (``control_folder``): a test's ``tmp_path`` is too long.
    """
    root = Path(tempfile.mkdtemp(prefix="chpc-test-", dir="/tmp"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    try:
        yield root
    finally:
        shutil.rmtree(root)


@pytest.fixture
def fake_ssh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, control_root: Path) -> Path:
    """Put the fake ``ssh`` first on ``PATH``, and return the folder that plays the machine.

    The folder's real path serves as the remote one too, so that absolute paths work.
    """
    del control_root  # requested for its environment only
    machine = tmp_path / "machine"
    machine.mkdir()
    monkeypatch.setenv("PATH", f"{FAKE_FOLDER}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SSH_ROOT", str(machine))
    return machine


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

"""The real machine of the end-to-end tests: the ``sshd`` image, or a machine of the tester's.

``COMPOSEUI_HPC_SSHD_CONFIG`` names an ``ssh`` config file whose ``Host composeui-hpc-sshd``
reaches a Linux machine: the tests then run there. Otherwise they start the image of this
folder with Docker, and log in with a key they generate. Without either, they are skipped.
The image runs systemd, so its container is privileged: it listens on ``127.0.0.1`` only, and
takes only the key's login, as an unprivileged user.
``COMPOSEUI_HPC_SSHD_BASE`` names the image's system, such as ``ubuntu:26.04``: Debian by default.

The tests' ``ssh`` reads only that config file: never the tester's ``~/.ssh/config``, keys or
agent.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, NoReturn

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

HOST = "composeui-hpc-sshd"
"""The ``Host`` of the config file that reaches the machine."""

IMAGE = "composeui-hpc-sshd"
_BASE = "COMPOSEUI_HPC_SSHD_BASE"
DEADLINE_S = 60
_HERE = Path(__file__).resolve().parent


def skip(reason: str) -> NoReturn:
    """Skip the test: ``pytest.skip`` as every type checker of the tests reads it."""
    raise pytest.skip.Exception(reason)


def _docker(*args: str, timeout: float = 600) -> str:
    completed = subprocess.run(  # noqa: S603 (docker, with the tests' own arguments)
        ["docker", *args],  # noqa: S607 (docker from PATH, as a tester runs it)
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    return completed.stdout.strip()


def _docker_works() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        _docker("info", timeout=30)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return True


def _wait_for_login(config: Path) -> None:
    """Wait until ``sshd`` takes logins: the container starts it after the host keys."""
    deadline = time.monotonic() + DEADLINE_S
    while True:
        completed = subprocess.run(  # noqa: S603 (the system's ssh, with the tests' config)
            ["ssh", "-F", str(config), "-o", "BatchMode=yes", HOST, "true"],  # noqa: S607
            capture_output=True,
            check=False,
        )
        if completed.returncode == 0:
            return
        if time.monotonic() > deadline:
            msg = f"sshd took no login: {completed.stderr.decode(errors='replace')}"
            raise AssertionError(msg)
        time.sleep(0.2)


def _build(lock: Path) -> str:
    """Build the image, one worker at a time, and return its tag.

    Two builds of one tag at once fail: the second finds the image "already exists". The
    workers of ``pytest-xdist`` share the folder of ``lock``.
    """
    import fcntl  # noqa: PLC0415 (POSIX only: the tests skip on Windows before)

    base = os.environ.get(_BASE, "")
    # a tag per system: two systems' tests can run at once
    image = f"{IMAGE}:{re.sub(r'[^A-Za-z0-9_.-]', '-', base)}" if base else IMAGE
    build_arg = ["--build-arg", f"BASE={base}"] if base else []
    with lock.open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        _docker("build", "--tag", image, *build_arg, str(_HERE))
    return image


@pytest.fixture(scope="session")
def sshd_config(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Return an ``ssh`` config file whose ``Host composeui-hpc-sshd`` reaches the machine."""
    given = os.environ.get("COMPOSEUI_HPC_SSHD_CONFIG", "")
    if given:
        yield Path(given)
        return
    if sys.platform == "win32" or not _docker_works():
        skip("no sshd: Docker isn't running, and COMPOSEUI_HPC_SSHD_CONFIG isn't set")
    folder = tmp_path_factory.mktemp("sshd")
    key = folder / "key"
    subprocess.run(  # noqa: S603 (ssh-keygen, with the tests' own arguments)
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],  # noqa: S607
        check=True,
    )
    image = _build(tmp_path_factory.getbasetemp().parent / "sshd-build.lock")
    container = _docker(
        "run",
        "--detach",
        "--rm",
        # systemd as on a server: it reaps the processes of the runs that ended (implementation
        # guide, step 5), and gives each login the user's systemd, which caps a run's memory
        "--privileged",
        "--cgroupns=private",
        "--tmpfs=/run",
        "--tmpfs=/run/lock",
        "--publish",
        "127.0.0.1::22",
        "--env",
        f"AUTHORIZED_KEY={key.with_suffix('.pub').read_text().strip()}",
        image,
    )
    try:
        port = _docker("port", container, "22/tcp").splitlines()[0].rpartition(":")[2]
        config = folder / "config"
        config.write_text(
            f"Host {HOST}\n"
            "  HostName 127.0.0.1\n"
            f"  Port {port}\n"
            "  User user\n"
            f"  IdentityFile {key}\n"
            "  IdentitiesOnly yes\n"
            "  IdentityAgent none\n"
            f"  UserKnownHostsFile {folder / 'known_hosts'}\n"
            "  StrictHostKeyChecking accept-new\n"
        )
        _wait_for_login(config)
        yield config
    finally:
        _docker("rm", "--force", container, timeout=60)


@pytest.fixture
def real_ssh(
    sshd_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control_root: Path
) -> None:
    """Put first on ``PATH`` an ``ssh`` that reads the tests' config file alone."""
    del control_root  # requested for its environment only: the shared connections' sockets
    system_ssh = shutil.which("ssh")
    assert system_ssh is not None
    tools = tmp_path / "ssh-tools"
    tools.mkdir()
    (tools / "ssh").write_text(f'#!/bin/sh\nexec {system_ssh} -F "{sshd_config}" "$@"\n')
    (tools / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")


def unique_folder(home: PurePosixPath) -> PurePosixPath:
    """Return a folder of the machine's home that no other test uses, even in parallel."""
    return home / "composeui-hpc-tests" / uuid.uuid4().hex

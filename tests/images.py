"""The Docker images of the end-to-end tests: real machines that the tests reach with ``ssh``."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, NoReturn

import pytest

if TYPE_CHECKING:
    from pathlib import Path

DEADLINE_S = 60


def skip(reason: str) -> NoReturn:
    """Skip the test: ``pytest.skip`` as every type checker of the tests reads it."""
    raise pytest.skip.Exception(reason)


def docker(*args: str, timeout: float = 600) -> str:
    """Run a ``docker`` command, and return its output."""
    completed = subprocess.run(  # noqa: S603 (docker, with the tests' own arguments)
        ["docker", *args],  # noqa: S607 (docker from PATH, as a tester runs it)
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    return completed.stdout.strip()


def docker_works() -> bool:
    """Return whether Docker runs, for a POSIX computer."""
    if sys.platform == "win32" or shutil.which("docker") is None:
        return False
    try:
        docker("info", timeout=30)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return True


def build(folder: Path, image: str, lock: Path, *options: str) -> None:
    """Build the image of ``folder``, one worker at a time.

    Two builds of one tag at once fail: the second finds the image "already exists". The
    workers of ``pytest-xdist`` share the folder of ``lock``.
    """
    import fcntl  # noqa: PLC0415 (POSIX only: the tests skip on Windows before)

    with lock.open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        docker("build", "--tag", image, *options, str(folder))


def make_key(folder: Path) -> tuple[Path, str]:
    """Make a key for the logins, and return its path and its public text."""
    key = folder / "key"
    subprocess.run(  # noqa: S603 (ssh-keygen, with the tests' own arguments)
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],  # noqa: S607
        check=True,
    )
    return key, key.with_suffix(".pub").read_text().strip()


def login_config(folder: Path, host: str, container: str, key: Path) -> Path:
    """Return an ``ssh`` config file whose ``host`` reaches the container, once it takes logins."""
    port = docker("port", container, "22/tcp").splitlines()[0].rpartition(":")[2]
    config = folder / "config"
    config.write_text(
        f"Host {host}\n"
        "  HostName 127.0.0.1\n"
        f"  Port {port}\n"
        "  User user\n"
        f"  IdentityFile {key}\n"
        "  IdentitiesOnly yes\n"
        "  IdentityAgent none\n"
        f"  UserKnownHostsFile {folder / 'known_hosts'}\n"
        "  StrictHostKeyChecking accept-new\n"
    )
    _wait_for_login(config, host)
    return config


def _wait_for_login(config: Path, host: str) -> None:
    """Wait until ``sshd`` takes logins: the container starts it after the host keys."""
    deadline = time.monotonic() + DEADLINE_S
    while True:
        completed = subprocess.run(  # noqa: S603 (the system's ssh, with the tests' config)
            ["ssh", "-F", str(config), "-o", "BatchMode=yes", host, "true"],  # noqa: S607
            capture_output=True,
            check=False,
        )
        if completed.returncode == 0:
            return
        if time.monotonic() > deadline:
            msg = f"sshd took no login: {completed.stderr.decode(errors='replace')}"
            raise AssertionError(msg)
        time.sleep(0.2)


def put_ssh_on_path(config: Path, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put first on ``PATH`` an ``ssh`` that reads ``config`` alone."""
    system_ssh = shutil.which("ssh")
    assert system_ssh is not None
    tools = folder / "ssh-tools"
    tools.mkdir()
    (tools / "ssh").write_text(f'#!/bin/sh\nexec {system_ssh} -F "{config}" "$@"\n')
    (tools / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")

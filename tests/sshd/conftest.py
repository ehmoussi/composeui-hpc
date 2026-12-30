"""The real machine of the end-to-end tests: the ``sshd`` image, or a machine of the tester's.

``COMPOSEUI_HPC_SSHD_CONFIG`` names an ``ssh`` config file whose ``Host composeui-hpc-sshd``
reaches a Linux machine: the tests then run there. Otherwise they start the image of this
folder with Docker, and log in with a key they generate. Without either, they are skipped.
The image runs systemd, so its container is privileged: it listens on ``127.0.0.1`` only, and
takes only the logins of unprivileged users: ``user`` with the key, ``typed`` with a password that
the tests generate, and ``coded`` with this password and a code.
``COMPOSEUI_HPC_SSHD_BASE`` names the image's system, such as ``ubuntu:26.04``: Debian by default.

The tests' ``ssh`` reads only that config file: never the tester's ``~/.ssh/config``, keys or
agent.
"""

from __future__ import annotations

import os
import re
import secrets
import uuid
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest

from tests.images import build, docker, docker_works, login_config, make_key, put_ssh_on_path, skip

if TYPE_CHECKING:
    from collections.abc import Iterator

HOST = "composeui-hpc-sshd"
"""The ``Host`` of the config file that reaches the machine."""

PASSWORD = secrets.token_hex(12)
"""The password of the accounts ``typed`` and ``coded`` of the image."""

CODE = f"{10**7 + secrets.randbelow(9 * 10**7)}"
"""The code that ``coded`` asks for after its password. It works once."""

IMAGE = "composeui-hpc-sshd"
_BASE = "COMPOSEUI_HPC_SSHD_BASE"
_HERE = Path(__file__).resolve().parent


def _build(lock: Path) -> str:
    """Build the image, and return its tag."""
    base = os.environ.get(_BASE, "")
    # a tag per system: two systems' tests can run at once
    image = f"{IMAGE}:{re.sub(r'[^A-Za-z0-9_.-]', '-', base)}" if base else IMAGE
    build(_HERE, image, lock, *(["--build-arg", f"BASE={base}"] if base else []))
    return image


@pytest.fixture(scope="session")
def sshd_config(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Return an ``ssh`` config file whose ``Host composeui-hpc-sshd`` reaches the machine."""
    given = os.environ.get("COMPOSEUI_HPC_SSHD_CONFIG", "")
    if given:
        yield Path(given)
        return
    if not docker_works():
        skip("no sshd: Docker isn't running, and COMPOSEUI_HPC_SSHD_CONFIG isn't set")
    folder = tmp_path_factory.mktemp("sshd")
    key, public = make_key(folder)
    image = _build(tmp_path_factory.getbasetemp().parent / "sshd-build.lock")
    container = docker(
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
        f"AUTHORIZED_KEY={public}",
        "--env",
        f"LOGIN_PASSWORD={PASSWORD}",
        "--env",
        f"LOGIN_CODE={CODE}",
        image,
    )
    try:
        config = login_config(folder, HOST, container, key)
        port = docker("port", container, "22/tcp").splitlines()[0].rpartition(":")[2]
        with config.open("a") as hosts:
            for account in ("typed", "coded"):
                # no key, and an ssh that asks whether to trust the machine
                hosts.write(
                    f"Host {account}\n"
                    "  HostName 127.0.0.1\n"
                    f"  Port {port}\n"
                    f"  User {account}\n"
                    "  IdentityFile none\n"
                    "  IdentityAgent none\n"
                    f"  UserKnownHostsFile {folder / f'known_hosts-{account}'}\n"
                )
            # an account that asks for a password until the tests install a key of their own
            hosts.write(
                "Host keyed\n"
                "  HostName 127.0.0.1\n"
                f"  Port {port}\n"
                "  User typed\n"
                f"  IdentityFile {folder / 'keyed' / 'id_ed25519'}\n"
                "  IdentitiesOnly yes\n"
                "  IdentityAgent none\n"
                f"  UserKnownHostsFile {folder / 'known_hosts-keyed'}\n"
            )
            # the same machine through itself, as a cluster behind a gateway
            hosts.write(
                "Host inside\n"
                "  HostName 127.0.0.1\n"
                "  Port 22\n"
                "  User typed\n"
                "  ProxyJump typed\n"
                "  IdentityFile none\n"
                "  IdentityAgent none\n"
                f"  UserKnownHostsFile {folder / 'known_hosts-inside'}\n"
            )
        yield config
    finally:
        docker("rm", "--force", container, timeout=60)


@pytest.fixture
def real_ssh(
    sshd_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control_root: Path
) -> None:
    """Put first on ``PATH`` an ``ssh`` that reads the tests' config file alone."""
    del control_root  # requested for its environment only: the shared connections' sockets
    put_ssh_on_path(sshd_config, tmp_path, monkeypatch)


def unique_folder(home: PurePosixPath) -> PurePosixPath:
    """Return a folder of the machine's home that no other test uses, even in parallel."""
    return home / "composeui-hpc-tests" / uuid.uuid4().hex

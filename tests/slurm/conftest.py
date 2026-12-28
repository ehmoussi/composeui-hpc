"""The real cluster of these tests: the SLURM of this folder's image, in one container.

They run only when ``COMPOSEUI_HPC_SLURM`` is set, as in their CI job: the image takes minutes to
build. The container has ``SYS_ADMIN`` and ``SYS_NICE``, which ``slurmd`` needs. It listens on
``127.0.0.1`` only, and takes only the key's login, as an unprivileged user.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.images import build, docker, docker_works, login_config, make_key, put_ssh_on_path, skip

if TYPE_CHECKING:
    from collections.abc import Iterator

HOST = "composeui-hpc-slurm"
"""The ``Host`` of the config file that reaches the login node, and the image's name."""


@pytest.fixture(scope="session")
def slurm_container(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, Path]]:
    """Start the cluster; return its container, and an ``ssh`` config file that reaches it."""
    if not os.environ.get("COMPOSEUI_HPC_SLURM", ""):
        skip("no real SLURM: COMPOSEUI_HPC_SLURM isn't set")
    if not docker_works():
        # the variable asks for these tests: their CI job must not pass without them
        # not pytest.fail: ty 1.2 misreads the decorator pytest wraps it in
        msg = "no real SLURM: Docker isn't running"
        raise AssertionError(msg)
    folder = tmp_path_factory.mktemp("slurm")
    key, public = make_key(folder)
    build(Path(__file__).parent, HOST, tmp_path_factory.getbasetemp().parent / "slurm-build.lock")
    container = docker(
        "run",
        "--detach",
        "--rm",
        "--hostname=ctl",  # the name of the nodes' host in slurm.conf
        "--cap-add=SYS_ADMIN",
        "--cap-add=SYS_NICE",
        "--publish",
        "127.0.0.1::22",
        "--env",
        f"AUTHORIZED_KEY={public}",
        HOST,
    )
    try:
        yield container, login_config(folder, HOST, container, key)
    finally:
        docker("rm", "--force", container, timeout=60)


@pytest.fixture
def cluster(
    slurm_container: tuple[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    control_root: Path,
) -> str:
    """Make ``ssh`` reach the cluster; return its container, for what only its root can do."""
    del control_root  # requested for its environment only: the shared connections' sockets
    container, config = slurm_container
    put_ssh_on_path(config, tmp_path, monkeypatch)
    return container

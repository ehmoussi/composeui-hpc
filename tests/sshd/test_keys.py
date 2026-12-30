"""Install a key on a real ``sshd``: only it says that the key then logs in alone.

``tests/test_keys.py`` owns the choice of the key and the errors, on the fake ``ssh``.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from composeui_hpc.runner.keys import install_key
from composeui_hpc.runner.login import LoginQuestion, close_connection
from composeui_hpc.runner.model import ALL_CORES, SSH, Machine
from composeui_hpc.runner.transport import SSHTransport
from tests.images import skip
from tests.sshd.conftest import PASSWORD

pytestmark = [pytest.mark.sshd, pytest.mark.usefixtures("real_ssh")]


def test_one_password_installs_a_key_that_logs_in_alone(sshd_config: Path) -> None:
    """The account has no ``~/.ssh`` yet: ``sshd`` refuses a key in a folder open to others."""
    if "Host keyed" not in sshd_config.read_text():
        skip("the machine of COMPOSEUI_HPC_SSHD_CONFIG has no account that asks for a password")
    machine = Machine(
        name="keyed",
        kind=SSH(address="keyed", cores=ALL_CORES),
        workspace=PurePosixPath("/home/typed"),
        tmpdir=PurePosixPath("/tmp"),  # noqa: S108 (a path of the machine)
    )
    questions: list[LoginQuestion] = []

    def ask(question: LoginQuestion) -> str:
        questions.append(question)
        return "yes" if question.is_host_key else PASSWORD

    try:
        assert install_key(machine, ask)
        close_connection(machine)

        assert [question.is_host_key for question in questions] == [True, False]
        assert SSHTransport("keyed").run(["whoami"], timeout=30).stdout == b"typed\n"
    finally:
        close_connection(machine)  # other tests count the connections of this account

"""An app tests what it does over SSH with ``composeui_hpc.testing``, its environment put back.

The transport's, Test connection's and the provider's tests run over the same fake ``ssh``:
what each failure prints, and a run from its start to its retrieval, are tested there.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import get_args

import pytest

from composeui_hpc.runner.transport import ConnectionFailedError, SSHErrorKind, SSHTransport
from composeui_hpc.testing import SSHFailure, fake_ssh
from tests.conftest import posix_only


@posix_only
def test_the_commands_run_in_the_machine_s_folder_and_home(tmp_path: Path) -> None:
    """The machine's files, its bookings included, stay out of the user's home."""
    home = os.environ["HOME"]
    with fake_ssh(tmp_path / "a machine") as ssh:
        completed = SSHTransport("server").run(["sh", "-c", 'pwd; echo "$HOME"'], timeout=30)

        assert completed.stdout.decode().splitlines() == [str(ssh.folder)] * 2
        assert os.environ["HOME"] == home  # the app's own files don't move


@posix_only
@pytest.mark.parametrize("failure", get_args(SSHFailure))
def test_a_failure_lasts_until_the_machine_works_again(tmp_path: Path, failure: SSHFailure) -> None:
    """Each failure that a test can choose stops the command, with the kind of its name."""
    with fake_ssh(tmp_path / "machine") as ssh:
        # -v, as Test connection's second try: without it, a locked key reads as a refused login
        transport = SSHTransport("server", verbose=True)
        ssh.fail(failure)
        with pytest.raises(ConnectionFailedError) as raised:
            transport.run(["touch", "ran"], timeout=30)
        assert raised.value.kind is SSHErrorKind(failure)
        assert not (ssh.folder / "ran").exists()

        ssh.work()
        assert transport.run(["touch", "ran"], timeout=30).returncode == 0
        assert (ssh.folder / "ran").exists()


@posix_only
def test_the_environment_is_put_back_after_a_test_that_fails(tmp_path: Path) -> None:
    """Neither the fake nor the failure chosen reaches the next test, and no file stays."""
    before = dict(os.environ)
    programs: list[Path] = []

    def fails() -> None:
        with fake_ssh(tmp_path / "machine") as ssh:
            programs.append(Path(shutil.which("ssh") or ""))
            assert programs[0].is_file()
            ssh.fail("refused")
            msg = "the app's test failed"
            raise AssertionError(msg)

    with pytest.raises(AssertionError, match="the app's test failed"):
        fails()

    assert dict(os.environ) == before
    assert not programs[0].parent.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="the refusal on Windows")
def test_windows_is_refused_with_the_reason(tmp_path: Path) -> None:
    """The module imports on Windows, and tells an app's developer to skip these tests there."""
    with pytest.raises(RuntimeError, match="skip the tests"), fake_ssh(tmp_path / "machine"):
        pass

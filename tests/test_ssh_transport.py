"""The ``ssh`` command line, the folder of the shared connections, and a failed connection."""

from __future__ import annotations

import os
import tarfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

import pytest

from composeui_hpc.runner.transport import (
    ConnectionFailedError,
    LocalFile,
    LocalTransport,
    SSHErrorKind,
    SSHTransport,
    TransportError,
)
from composeui_hpc.runner.transport.ssh import control_folder
from tests.conftest import posix_only, remote_path

pytestmark = posix_only


def test_the_command_line_never_prompts_and_shares_the_connection(control_root: Path) -> None:
    """One line reaches the remote shell, after ``--`` and the target, each word quoted."""
    argv = SSHTransport("user@server").stream(["tail", "-c", "+1", "run/my log"])

    assert argv == (
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=15",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=4",
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={control_root}/chpc/%C",
        "-o",
        "ControlPersist=60",
        "-C",
        "--",
        "user@server",
        "tail -c +1 'run/my log'",
    )


def test_compression_follows_the_machine(control_root: Path) -> None:
    """A machine with ``compress`` off gets no ``-C``."""
    del control_root
    assert "-C" not in SSHTransport("server", compress=False).stream(["true"])


def test_a_percent_in_the_folder_is_not_expanded(
    control_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenSSH expands ``%`` tokens in ``ControlPath``: only the ``%C`` of the hash is meant."""
    (control_root / "50%").mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(control_root / "50%"))

    assert f"ControlPath={control_root}/50%%/chpc/%C" in SSHTransport("server").stream(["true"])


@pytest.mark.parametrize(
    ("failure", "kind"),
    [("refused", SSHErrorKind.refused), ("name_not_found", SSHErrorKind.name_not_found)],
)
def test_a_failed_connection_raises_its_kind(
    fake_ssh: Path, monkeypatch: pytest.MonkeyPatch, failure: str, kind: SSHErrorKind
) -> None:
    """The exit code 255 of ssh is a connection failure, never a result of the command."""
    del fake_ssh
    monkeypatch.setenv("FAKE_SSH_FAIL", failure)

    with pytest.raises(ConnectionFailedError) as raised:
        SSHTransport("server").run(["true"], timeout=30)

    assert raised.value.kind is kind


def test_a_connection_dropped_while_sending_is_not_a_tar_error(
    fake_ssh: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The machine's tar never refused the files: the connection dropped under it."""
    big = tmp_path / "big.bin"
    big.write_bytes(b"\x01" * 2_000_000)
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=100000")

    with pytest.raises(ConnectionFailedError) as raised:
        SSHTransport("server").send_tar(
            [LocalFile(big, PurePosixPath("big.bin"))], remote_path(fake_ssh)
        )

    assert raised.value.kind is SSHErrorKind.connection_lost


def test_a_connection_dropped_while_receiving_is_not_a_damaged_archive(
    fake_ssh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream cut by the drop makes the consumer fail: the drop is the error the caller gets."""
    (fake_ssh / "big.bin").write_bytes(b"\x02" * 2_000_000)
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=100000")

    def read_all(stream: BinaryIO) -> None:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                content = tar.extractfile(member)
                assert content is not None
                content.read()

    with pytest.raises(ConnectionFailedError) as raised:
        SSHTransport("server").receive_tar(
            [PurePosixPath("big.bin")], remote_path(fake_ssh), read_all
        )

    assert raised.value.kind is SSHErrorKind.connection_lost


def test_a_local_command_that_exits_with_255_is_its_result() -> None:
    """Only ssh's 255 means a connection: a local command's 255 is its own exit code."""
    assert LocalTransport().run(["sh", "-c", "exit 255"], timeout=30).returncode == 255


@pytest.mark.parametrize("transport", [LocalTransport(), SSHTransport("server")])
def test_an_empty_command_is_refused(transport: LocalTransport | SSHTransport) -> None:
    """A command needs a program: an empty one would run the remote login shell."""
    with pytest.raises(ValueError, match="at least a program"):
        transport.stream([])


def test_an_empty_address_is_refused() -> None:
    """An ssh machine without an address can't be reached."""
    with pytest.raises(ValueError, match="needs an address"):
        SSHTransport("")


def test_the_folder_of_the_sockets_is_private(control_root: Path) -> None:
    """The sockets give access to open connections: only this account may reach them."""
    folder = control_folder()

    assert folder is not None
    assert folder == control_root / "chpc"
    assert folder.stat().st_mode & 0o777 == 0o700


def test_a_folder_that_others_can_open_is_refused(control_root: Path) -> None:
    """Another account could use the connections through a socket in a shared folder."""
    (control_root / "chpc").mkdir(mode=0o755)
    (control_root / "chpc").chmod(0o755)

    with pytest.raises(TransportError, match="mode 700"):
        control_folder()


@pytest.mark.parametrize("runtime", [None, "/run/user/" + "x" * 80, "/nonexistent-runtime-dir"])
def test_without_a_short_runtime_folder_tmp_is_used(
    monkeypatch: pytest.MonkeyPatch, runtime: str | None
) -> None:
    """A socket's path is limited to 104 bytes, and a runtime folder that is gone isn't used."""
    if runtime is None:
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)

    assert control_folder() == Path(f"/tmp/chpc-{os.getuid()}")  # noqa: S108 (the folder it chooses)

"""The ``ssh`` command line, the folder of the shared connections, and a failed connection."""

from __future__ import annotations

import os
import shlex
from pathlib import Path

import pytest

from composeui_hpc.runner.transport import (
    ConnectionFailedError,
    LocalTransport,
    SshErrorKind,
    SshTransport,
    TransportError,
)
from composeui_hpc.runner.transport.ssh import control_folder
from tests.conftest import posix_only

pytestmark = posix_only

SAMPLES = Path(__file__).resolve().parent / "data" / "ssh_errors"


def test_the_command_line_never_prompts_and_shares_the_connection(control_root: Path) -> None:
    """One line reaches the remote shell, after ``--`` and the target, each word quoted."""
    argv = SshTransport("user@server").stream(["tail", "-c", "+1", "run/my log"])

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
    assert "-C" not in SshTransport("server", compress=False).stream(["true"])


def test_a_percent_in_the_folder_is_not_expanded(
    control_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenSSH expands ``%`` tokens in ``ControlPath``: only the ``%C`` of the hash is meant."""
    (control_root / "50%").mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(control_root / "50%"))

    assert f"ControlPath={control_root}/50%%/chpc/%C" in SshTransport("server").stream(["true"])


@pytest.mark.parametrize(
    ("sample", "kind"),
    [
        ("linux-refused", SshErrorKind.refused),
        ("windows-name_not_found", SshErrorKind.name_not_found),
    ],
)
def test_a_failed_connection_raises_its_kind(
    fake_ssh: Path, sample: str, kind: SshErrorKind
) -> None:
    """The exit code 255 of ssh is a connection failure, never a result of the command."""
    del fake_ssh
    script = f"cat {shlex.quote(str(SAMPLES / f'{sample}.txt'))} >&2; exit 255"

    with pytest.raises(ConnectionFailedError) as raised:
        SshTransport("server").run(["sh", "-c", script], timeout=30)

    assert raised.value.kind is kind


def test_a_local_command_that_exits_with_255_is_its_result() -> None:
    """Only ssh's 255 means a connection: a local command's 255 is its own exit code."""
    assert LocalTransport().run(["sh", "-c", "exit 255"], timeout=30).returncode == 255


@pytest.mark.parametrize("transport", [LocalTransport(), SshTransport("server")])
def test_an_empty_command_is_refused(transport: LocalTransport | SshTransport) -> None:
    """A command needs a program: an empty one would run the remote login shell."""
    with pytest.raises(ValueError, match="at least a program"):
        transport.stream([])


def test_an_empty_address_is_refused() -> None:
    """An ssh machine without an address can't be reached."""
    with pytest.raises(ValueError, match="needs an address"):
        SshTransport("")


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


@pytest.mark.parametrize("runtime", [None, "/run/user/" + "x" * 80])
def test_without_a_short_runtime_folder_tmp_is_used(
    monkeypatch: pytest.MonkeyPatch, runtime: str | None
) -> None:
    """A socket's path is limited to 104 bytes: a long runtime folder is not used."""
    if runtime is None:
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)

    assert control_folder() == Path(f"/tmp/chpc-{os.getuid()}")  # noqa: S108 (the folder it chooses)

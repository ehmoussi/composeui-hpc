"""``ssh``'s error output is sorted into the kinds that Test connection explains.

The samples in ``composeui_hpc/testing/ssh_errors/`` are the bytes that OpenSSH wrote on its
standard error, from OpenSSH 8.9p1 on Ubuntu and OpenSSH_for_Windows 9.5p2, each case made for
real against an ``sshd``. Only the user name, the paths, the computer's name and a SID were
replaced. Windows writes its lines with CRLF, and translates the system's reason, in its code page.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from composeui_hpc import testing
from composeui_hpc.runner.transport import SSHErrorKind, classify_ssh_error
from composeui_hpc.runner.transport.errors import decode_output

SAMPLES = Path(testing.__file__).resolve().parent / "ssh_errors"

KINDS = {
    "connection_lost": SSHErrorKind.connection_lost,
    "host_changed": SSHErrorKind.host_changed,
    "host_unknown": SSHErrorKind.host_unknown,
    # with BatchMode, a key locked by a passphrase prints what a refused key prints; only the
    # verbose output tells them apart
    "key_locked": SSHErrorKind.login_refused,
    "key_locked-verbose": SSHErrorKind.key_locked,
    "key_permissions": SSHErrorKind.key_permissions,
    "login_refused": SSHErrorKind.login_refused,
    "login_refused-verbose": SSHErrorKind.login_refused,
    "name_not_found": SSHErrorKind.name_not_found,
    "refused": SSHErrorKind.refused,
    "timeout": SSHErrorKind.timeout,
}


def _samples() -> list[Path]:
    return sorted(SAMPLES.glob("*.txt"))


@pytest.mark.parametrize("sample", _samples(), ids=lambda path: path.stem)
def test_each_sample_gives_its_kind(sample: Path) -> None:
    """Each real error output gives the kind of failure that made it, on Linux and Windows."""
    case = sample.stem.split("-", 1)[1]
    assert classify_ssh_error(decode_output(sample.read_bytes())) is KINDS[case]


def test_each_system_has_a_sample_of_each_case() -> None:
    """A case sampled on one system only would leave the other's wording untested."""
    cases = {path.stem.split("-", 1)[1] for path in _samples()}
    assert {(system, case) for system in ("linux", "windows") for case in cases} == {
        tuple(path.stem.split("-", 1)) for path in _samples()
    }
    assert cases == set(KINDS)


@pytest.mark.parametrize(
    "stderr",
    [
        # a remote command's own refusal is not ssh's
        "mkdir: cannot create directory \u2018/root/x\u2019: Permission denied\n",
        "",
    ],
)
def test_other_output_is_unknown(stderr: str) -> None:
    """Output that no ssh failure writes is ``unknown``, never a kind with the wrong help."""
    assert classify_ssh_error(stderr) is SSHErrorKind.unknown

"""The claims of files: one holder at a time, also in one process, and none after a crash."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import pytest

from composeui_hpc.runner.locks import try_claim

if TYPE_CHECKING:
    from pathlib import Path

#: seconds that the system has to release the claim of a process killed: Windows may take a
#: moment (``LockFile``'s documentation)
_RELEASE_S = 30.0

_HOLD = """
import sys
from pathlib import Path
from composeui_hpc.runner.locks import try_claim

claim = try_claim(Path(sys.argv[1]))
print("held" if claim is not None else "refused", flush=True)
sys.stdin.read()
"""


def test_a_claim_of_another_process_is_refused_until_it_crashes(tmp_path: Path) -> None:
    """Another app holds the claim: none is taken here. Killed, it releases it without a word."""
    path = tmp_path / "run.lock"
    child = subprocess.Popen(  # noqa: S603 (the test's own Python and script)
        [sys.executable, "-c", _HOLD, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == "held\n"

        assert try_claim(path) is None
    finally:
        child.kill()  # no code of the child runs: as a crash
        child.wait()

    deadline = time.monotonic() + _RELEASE_S
    claim = try_claim(path)
    while claim is None and time.monotonic() < deadline:
        time.sleep(0.05)  # polls the system's release, in a bounded loop
        claim = try_claim(path)
    assert claim is not None, f"the claim of a killed process is still held after {_RELEASE_S} s"
    claim.release()


def test_a_claim_held_here_is_refused_here_too_until_released(tmp_path: Path) -> None:
    """Two sessions of one app are one process: the second one's claim is refused all the same.

    The file goes with the release.
    """
    path = tmp_path / "run.lock"
    claim = try_claim(path)
    assert claim is not None

    assert try_claim(path) is None
    claim.release()
    claim.release()  # once only

    assert not path.exists()
    again = try_claim(path)
    assert again is not None
    again.release()


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows refuses to remove an open file: no such race"
)
@pytest.mark.parametrize("meanwhile", ["removed", "made again"])
def test_a_file_removed_as_it_is_locked_is_claimed_again_at_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    """The holder before removed the file as it released it, and maybe another app made it again.

    The lock taken on the removed file holds nothing: the claim is taken on the file at the path.
    """
    path = tmp_path / "run.lock"
    open_file = os.open
    opens: list[int] = []

    def raced(name: str, flags: int, mode: int = 0o777) -> int:
        fd = open_file(name, flags, mode)
        if not opens:  # between the open and the lock, as the race falls
            path.unlink()
            if meanwhile == "made again":
                # not with ``touch``: from Python 3.11, it calls ``os.open``, patched here
                os.close(open_file(str(path), os.O_RDWR | os.O_CREAT, 0o600))
        opens.append(fd)
        return fd

    monkeypatch.setattr(os, "open", raced)
    claim = try_claim(path)
    monkeypatch.undo()
    assert claim is not None

    assert len(opens) == 2
    assert try_claim(path) is None
    claim.release()
    assert not path.exists()

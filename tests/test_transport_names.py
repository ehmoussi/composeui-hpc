"""A name sent or asked for in a tar stream never leads outside the run's folder."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from composeui_hpc.runner.transport import LocalFile, LocalTransport

OUTSIDE = ["/etc/passwd", "../up.txt", "a/../../up.txt", "."]


@pytest.mark.parametrize("name", OUTSIDE)
def test_a_file_to_send_needs_a_name_inside_its_folder(name: str) -> None:
    """A file named outside the destination is refused before anything is sent."""
    with pytest.raises(ValueError, match="must be relative"):
        LocalFile(Path("case.json"), PurePosixPath(name))


@pytest.mark.parametrize("name", OUTSIDE)
def test_a_file_to_receive_needs_a_name_inside_its_folder(name: str) -> None:
    """A file named outside the run's folder is refused before any command runs."""

    def consume(_stream: object) -> None:
        # not pytest.fail: ty 1.2 misreads the decorator pytest wraps it in
        msg = "no stream for a refused name"
        raise AssertionError(msg)

    with pytest.raises(ValueError, match="must be relative"):
        LocalTransport().receive_tar([PurePosixPath(name)], PurePosixPath("/srv/run"), consume)

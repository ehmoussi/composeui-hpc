"""Log in from Test connection to a real ``sshd``, whose questions the real ``ssh`` asks.

``tests/app/test_login_views.py`` owns the clicks. Only a real ``ssh`` shows that its question about
the host key is the one that the window expects, with the line that the buttons replace.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Callable

import pytest
from composeui.core.application import ModelApplication
from composeui.core.model import Model
from composeui.core.view import MainView, child, define_view

from composeui_hpc.app.views import TestConnection
from composeui_hpc.runner.login import close_connection
from composeui_hpc.runner.model import ALL_CORES, SSH, Machine
from tests.app.runs import DEADLINE_S
from tests.images import skip
from tests.sshd.conftest import PASSWORD

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.sshd, pytest.mark.usefixtures("real_ssh")]


@define_view
class _MainView(MainView):
    connection: TestConnection = child(TestConnection, can_log_in=True)


def test_a_login_from_the_window_of_a_machine_never_seen(sshd_config: Path) -> None:
    """The fingerprint, the password, then a test that passes the login, and "Disconnect"."""
    if "Host typed" not in sshd_config.read_text():
        skip("the machine of COMPOSEUI_HPC_SSHD_CONFIG has no account that asks for a password")
    (sshd_config.parent / "known_hosts-typed").unlink(missing_ok=True)
    machine = Machine(
        name="typed",
        kind=SSH(address="typed", cores=ALL_CORES),
        workspace=PurePosixPath("/home/typed/workspace"),
        tmpdir=PurePosixPath("/tmp"),  # noqa: S108 (the machine's)
    )
    app = ModelApplication(build_main_view=_MainView, build_model=Model)
    view = app.main_view.connection

    def wait(until: Callable[[], bool]) -> None:
        app.main_view.jobs.wait(DEADLINE_S, until=until)
        assert until()

    try:
        view.start(machine)
        wait(lambda: not view.task.is_running)
        assert view.login.is_visible
        assert view.login.log_in.is_visible

        view.login.log_in.clicked.emit()
        wait(lambda: view.trust.is_visible)
        assert "SHA256:" in view.trust.text
        assert "yes/no" not in view.trust.text
        view.trust.accept()
        wait(lambda: view.answer.is_visible)
        assert view.answer.text.endswith("password:")
        view.answer.content.text = PASSWORD
        view.answer.accept()
        wait(lambda: not view.task.is_running)
        assert view.login.disconnect.is_visible

        view.login.disconnect.clicked.emit()
        wait(lambda: not view.task.is_running)
        assert view.outcome.text == "Disconnected."
    finally:
        view.stop()
        app.main_view.jobs.wait(DEADLINE_S)
        close_connection(machine)
        app.model.close()

"""The reference app of ``examples/app.py``, built and driven as a user drives it, for the tests.

It runs in a main view that no toolkit shows: the tests click its buttons and dialogs, and wait
for the jobs' results.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Callable, Optional

from composeui.core.application import ModelApplication

from examples import app as example
from tests.app.runs import DEADLINE_S, end_jobs

if TYPE_CHECKING:
    from collections.abc import Sequence

    from composeui_hpc.app import RunRecord
    from composeui_hpc.runner.model import TransferState


def close_apps(apps: Sequence[Example]) -> None:
    """Close the apps still open, each one also when another one's close fails."""
    with contextlib.ExitStack() as closing:
        for app in apps:
            if not app.is_closed:
                closing.callback(app.close)


class Example:
    """The app, as a user sees it: its main view, its model and what it wires."""

    def __init__(self) -> None:
        """Start the app, in the folder that ``COMPOSEUI_HPC_EXAMPLE_HOME`` names."""
        application = ModelApplication(
            build_main_view=example.ExampleMainView,
            build_model=example.Model,
            setup_model=example.connect,
        )
        self.main_view = application.main_view
        self.model = application.model
        app = self.main_view.app
        assert app is not None
        self.app = app
        self.is_closed = False

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the jobs' results to the main thread until ``until()`` is true."""
        self.main_view.jobs.wait(DEADLINE_S, until=until)

    def run(self, machine: str, *, time_limit_s: Optional[int] = None, **case: float) -> str:
        """Fill in the case, click Run, choose ``machine``, and return the run started."""
        form = self.main_view.case.form
        for name, value in case.items():
            getattr(form, name).value = value
        self.main_view.case.run.clicked.emit()
        selector = self.main_view.selector
        names = [m.name for m in self.app.machines()]
        selector.content.machines.selected_rows = [names.index(machine)]
        selector.accept()
        self.main_view.resources.content.time_limit.value = time_limit_s
        self.main_view.resources.accept()
        before = set(self.model.study.runs.ids())
        self.main_view.preview.accept()
        return self.started(before)

    def started(self, before: set[str]) -> str:
        """Wait until a run that isn't among ``before`` is launched, and return its ID."""

        def new() -> list[str]:
            ids = [run_id for run_id in self.model.study.runs.ids() if run_id not in before]
            return [run_id for run_id in ids if self.record(run_id).execution is not None]

        self.wait(lambda: bool(new()))
        return new()[0]

    def record(self, run_id: str) -> RunRecord:
        """Return the run's record."""
        return self.model.runs.records.get(run_id)

    def wait_for_transfer(self, run_id: str, *wanted: TransferState) -> RunRecord:
        """Wait until the run's last attempt is in one of the transfer states ``wanted``."""
        self.wait(lambda: self.record(run_id).transfer in wanted)
        return self.record(run_id)

    def select(self, run_id: str) -> None:
        """Select the run in the run table, as a click does."""
        table = self.main_view.pages.runs.runs.table
        table.selected_ids = [run_id]
        table.selection_changed.emit([run_id])

    def close(self) -> None:
        """Close the app: its jobs end, its runs go on."""
        end_jobs(self.main_view)
        self.model.close()
        self.is_closed = True

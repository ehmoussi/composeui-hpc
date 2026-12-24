"""The app of the Machines screen's tests: ``machines.json``, the records, and the wiring.

It does what an app does with the screen's signals: it saves the machines under the rules of
their runs, tests them, saves the versions found, and acts on the runs stored on a machine.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from attrs import Factory
from composeui.core.application import Application
from composeui.core.model import RefusedError
from composeui.core.view import MainView, define_view

from composeui_hpc.app import RunJobs
from composeui_hpc.app.views import MachinesScreen, TestConnection
from composeui_hpc.runner.machines import (
    MachinesError,
    check_change,
    load_machines,
    update_machines,
    with_versions,
)
from composeui_hpc.runner.providers import RequestRefusedError
from tests.app.runs import DEADLINE_S, follow_records, run_checks

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from composeui.core.jobs import Job

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.runner.hooks import CheckHooks
    from composeui_hpc.runner.model import Machine
    from composeui_hpc.runner.providers import StoredRun


@define_view
class MachinesMainView(MainView):
    """The Machines screen and Test connection, in a main view."""

    machines: MachinesScreen = Factory(MachinesScreen)
    connection: TestConnection = Factory(TestConnection)


class MachinesApp:
    """The Machines screen of an app that keeps its machines in ``path``, after ``local``."""

    def __init__(
        self,
        records: RunRecordTable,
        path: Path,
        local: Machine,
        hooks: Optional[CheckHooks] = None,
    ) -> None:
        """Show the machines of ``path``, and act on the screen's signals."""
        self.records, self.path, self.local, self.hooks = records, path, local, hooks
        self.main_view = Application(build_main_view=MachinesMainView).main_view
        self.study: list[str] = []
        follow_records(self.main_view)
        self.jobs = RunJobs(
            self.main_view, records, run_checks(records, self.machines), self.study.append
        )
        screen = self.screen = self.main_view.machines
        screen.machine_saved.connect(self._save)
        screen.machine_removed.connect(self._remove)
        screen.test_clicked.connect(self._test)
        screen.stored_runs_wanted.connect(self._read_stored)
        screen.remove_runs_clicked.connect(lambda runs: self._then_read(self.jobs.remove(runs)))
        screen.remove_retrieved_clicked.connect(
            lambda runs: self._then_read(self.jobs.remove_retrieved(runs))
        )
        screen.take_over_clicked.connect(self._take_over)
        self.main_view.connection.versions_found.connect(self._save_versions)
        self.main_view.connection.cores_found.connect(screen.show_cores)
        self.show()

    def machines(self) -> tuple[Machine, ...]:
        """Return the machines as ``machines.json`` has them now."""
        return load_machines(self.path, self.local)

    def show(self) -> None:
        """Show the machines, with the runs that hold each one."""
        machines = self.machines()
        self.screen.show(
            machines,
            {m.name: self.records.holding(m.name) for m in machines},
            {m.name: self.records.retrieved(m.name) for m in machines},
            cannot_start_yet={m.name: self.records.cannot_start_yet(m.name) for m in machines},
            followed={m.name: self.records.followed(m.name) for m in machines},
        )

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the jobs' results to the main thread until ``until()`` is true."""
        self.main_view.jobs.wait(DEADLINE_S, until=until)

    def _save(self, old: Optional[str], machine: Machine) -> None:
        def change(machines: tuple[Machine, ...]) -> list[Machine]:
            if old is None:
                return [*machines, machine]
            # the rules apply to the machine as the file has it now, with the runs as they are
            current = next(m for m in machines if m.name == old)
            check_change(current, machine, self.records.holding(old))
            return [machine if m.name == old else m for m in machines]

        try:
            update_machines(self.path, self.local, change)
        except MachinesError as error:
            raise RefusedError(str(error)) from error
        self.show()
        if old is None:
            self._test(machine)

    def _remove(self, name: str) -> None:
        def change(machines: tuple[Machine, ...]) -> list[Machine]:
            current = next(m for m in machines if m.name == name)
            check_change(current, None, self.records.holding(name))
            return [m for m in machines if m.name != name]

        try:
            update_machines(self.path, self.local, change)
        except MachinesError as error:
            self.screen.show_error(str(error))
        self.show()

    def _test(self, machine: Machine) -> None:
        self.main_view.connection.start(machine, self.hooks)

    def _save_versions(self, name: str, versions: dict[str, str]) -> None:
        def change(machines: tuple[Machine, ...]) -> Sequence[Machine]:
            return [with_versions(m, versions) if m.name == name else m for m in machines]

        update_machines(self.path, self.local, change)
        self.show()

    def _read_stored(self, name: str) -> None:
        try:
            provider = self.jobs.provider(name)
        except (RequestRefusedError, MachinesError) as error:
            self.screen.show_error(str(error))  # such as a WSL machine, not reached yet
            return
        self.screen.read_stored(provider)

    def _take_over(self, run: StoredRun) -> None:
        self._then_read(self.jobs.take_over(run, self.path.parent))

    def _then_read(self, job: Job[Any, None]) -> None:
        """Read the runs again once ``job`` is over; show why it failed, if it did."""
        job.finished.connect(lambda _: self.show())  # as an app that follows the records' changes
        job.finished.connect(lambda _result: self.screen.refresh())
        job.failed.connect(self._failed)

    def _failed(self, error: Exception) -> None:
        self.screen.show_error(str(error))
        self.screen.refresh()

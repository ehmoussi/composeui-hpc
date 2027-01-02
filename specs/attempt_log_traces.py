"""Record how the real views read the log of a run tried again, as traces of `AttemptLog.tla`.

Each trace tries a canceled run again on the computer `laptop`. It shows the attempts in the real
`RunAttempts` and `RunLog`, without a toolkit, as an app does at each change of
its records. At each step, it reads the records and the views, and writes them with the spec's
variable names: a line of JSON per step. `check_specs.py` then asks everystate whether the spec
allows each trace.
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import threading
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable
from unittest import mock

from attrs import Factory
from bookings_traces import DEADLINE_S, UNTIL_END, own_home, wait_until
from composeui.core.view import MainView, define_view
from records_traces import Computer, expect, transfer_name

from composeui_hpc.app.views import RunAttempts, RunLog
from composeui_hpc.app.views.attempts import AttemptDetails
from composeui_hpc.errors import ProviderError
from composeui_hpc.runner.model import (
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider

if TYPE_CHECKING:
    from composeui_hpc.app import RunRecord
    from composeui_hpc.runner.model import Attempt


@define_view
class _MainView(MainView):
    attempts: RunAttempts = Factory(RunAttempts)
    log: RunLog = Factory(RunLog)


class _Trace:
    """A run whose first attempt has ended, the views that show it, and the lines of its trace."""

    def __init__(self, home: Path) -> None:
        self.workspace = home / "workspace"
        self.workspace.mkdir()
        machine = Machine(
            name="machine",
            kind=Local(),
            workspace=PurePosixPath(self.workspace),
            tmpdir=PurePosixPath(home),
            environments=(Environment(name="any", path=PurePosixPath("/usr")),),
        )
        self.view = _MainView()
        self.laptop = Computer("laptop", home, lambda: machine, main_view=self.view)
        self.desk = Computer("desk", home, lambda: machine)
        self.lines: list[dict[str, Any]] = []
        self.was_recorded = False
        self.run_id = ""

    def start(self) -> None:
        """Run the first attempt to its end, and show it."""
        request = RunRequest(
            machine="machine",
            environment="any",
            command=Command("sh", ("-c", f"echo started; {UNTIL_END}")),
            input_folder=LocalPath(str(self.laptop.folder)),
            keep_on_machine=True,
        )
        self.laptop.done(self.laptop.jobs.run(request))
        self.run_id = self.laptop.study[0]
        log = self.workspace / self.run_id / "run" / "log"
        # canceled before its command starts, the attempt would have an empty log
        wait_until(lambda: log.exists() and "started" in log.read_text("utf-8"))
        self.laptop.done(self.laptop.jobs.cancel(self.run_id))
        self.wait(lambda: self.laptop.records.get(self.run_id).transfer is TransferState.retrieved)
        self.show()
        self.wait(lambda: not self.view.log.task.is_running)
        self.log()
        self.laptop.records.changed.connect(self.changed)
        self.view.attempts.log_clicked.connect(self.choose)

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the jobs' messages to the main thread until `until()` is true."""
        self.view.jobs.wait(DEADLINE_S, until=until)

    def show(self) -> None:
        """Show the attempts as the records have them now, as an app does."""
        records = self.laptop.records.attempts(self.run_id)
        self.view.attempts.show(records)
        self.view.log.follow_attempts(records, self.laptop.jobs.log)

    def changed(self) -> None:
        """Write a line before and after the views show a change of the records."""
        self.log()
        self.show()
        self.log()

    def choose(self, record: RunRecord) -> None:
        """Show the log of an attempt, as an app does."""
        self.view.log.choose(record.attempt.number)

    def _record(self) -> str:
        """Return the spec's name of the second attempt in the records."""
        records = self.laptop.records.attempts(self.run_id)
        if len(records) == 1:
            return "forgotten" if self.was_recorded else "none"
        self.was_recorded = True
        transfer = records[1].transfer
        if transfer is TransferState.failed or transfer is TransferState.send_canceled:
            return "failed"
        return "sending" if transfer_name(records[1]) == "sending" else "sent"

    def _stream(self) -> str:
        """Return the spec's name of the state of the stream of the log."""
        log = self.view.log
        if log.notice.is_visible:
            return "waiting" if "has not been sent" in log.notice.text else "gone"
        return "shown" if log.console.text else "reading"

    def log(self) -> None:
        """Write what the records and the views hold, if it changed."""
        rows = {row.number: row for row in self.view.attempts.table.records}
        last, shown = rows[max(rows)], self.view.log.choice.attempt.value
        if shown is None:
            msg = "no attempt shows"
            raise RuntimeError(msg)
        state = {
            "record": self._record(),
            "last": last.number,
            "readable": last.can_read_log,
            "logOf": shown,
            "stream": self._stream(),
        }
        # the spec has no step that changes nothing, such as a click on a disabled button
        if not self.lines or self.lines[-1]["state"] != state:
            self.lines.append({"state": state})

    def click_log(self, number: int, *, is_enabled: bool = True) -> None:
        """Click "Log..." of the attempt `number`, and wait for its log.

        Without `is_enabled`, its button is disabled, and the click changes nothing.
        """
        details = self.view.attempts.table.detail_view(number - 1)
        if not isinstance(details, AttemptDetails):
            msg = f"the attempt {number} isn't open"
            raise TypeError(msg)
        before = self.view.log.choice.attempt.value
        details.buttons.log.clicked.emit()
        shown = self.view.log.choice.attempt.value
        if shown != (number if is_enabled else before):
            msg = f"the log of the attempt {shown} shows"
            raise RuntimeError(msg)
        self.log()
        self.wait(lambda: self._stream() != "reading")
        self.log()

    def retry(self, meanwhile: Callable[[], None], *, refuses: bool = False) -> object:
        """Try the run again, and return the outcome of its job.

        The send waits until the views show the attempt, then until `meanwhile` is done. With
        `refuses`, the machine then refuses it.
        """
        send, release = PlainProvider.send, threading.Event()

        def held(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's)
            if provider.computer == "laptop":
                if not release.wait(DEADLINE_S):
                    msg = "the held send was never released"
                    raise TimeoutError(msg)
                if refuses:
                    msg = "no space left"
                    raise ProviderError(msg)
            send(provider, attempt, *args)

        with mock.patch.object(PlainProvider, "send", held):
            job = self.laptop.jobs.retry(self.run_id, Resources())
            try:
                self.wait(lambda: self.view.attempts.table.records[-1].number != 1)
                self.click_log(2, is_enabled=False)  # its button waits for the send
                meanwhile()
            finally:
                release.set()
            return self.laptop.outcome(job)

    def stop(self) -> None:
        """Close the two apps, and end what the trace left."""
        with contextlib.ExitStack() as stack:  # each is done, also when one before fails
            stack.callback(self._kill)
            for computer in (self.laptop, self.desk):
                stack.callback(computer.close)

    def _kill(self) -> None:
        for pid in self.workspace.glob("*/pid"):
            subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


def _sent(trace: _Trace) -> None:
    """Try the run again: its log goes to the attempt, and is read once it is sent."""
    outcome = trace.retry(lambda: None)
    if isinstance(outcome, Exception):
        raise outcome
    trace.click_log(1)
    trace.click_log(2)


def _sent_as_the_first_shows(trace: _Trace) -> None:
    """Choose the first attempt again while the second is sent: its log stays."""
    outcome = trace.retry(lambda: trace.click_log(1))
    if isinstance(outcome, Exception):
        raise outcome
    if trace.view.log.choice.attempt.value != 1:
        msg = "the choice of the user is lost"
        raise RuntimeError(msg)


def _not_sent(trace: _Trace) -> None:
    """Try the run again on a machine that refuses the send: the attempt has no log."""
    expect(trace.retry(lambda: None, refuses=True), "no space left")
    trace.click_log(2, is_enabled=False)


def _made_by_the_other_computer(trace: _Trace) -> None:
    """Try the run again as the desk does the same first: the attempt is forgotten here."""
    desk = trace.desk

    def meanwhile() -> None:
        desk.done(desk.jobs.take_over(desk.provider.stored_runs().runs[0], desk.folder))
        desk.done(desk.jobs.retry(trace.run_id, Resources()))

    expect(trace.retry(meanwhile), "started the attempt 2")
    trace.click_log(1)


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    # ComposeUI logs the error of each job that fails: here, those that a trace expects
    logging.getLogger("COMPOSEUI").setLevel(logging.CRITICAL)
    files = []
    for steps in (_sent, _sent_as_the_first_shows, _not_sent, _made_by_the_other_computer):
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home:
            trace = _Trace(home)
            try:
                trace.start()
                steps(trace)
            finally:
                trace.stop()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files

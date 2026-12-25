"""A job that writes a run's state never waits for the page while it holds a lock of the app.

On the web, a job that emits ``changed`` waits for the session's lock, which a request holds while
it handles a click. A click that waits for the job's lock meanwhile would freeze the page.
``changed`` then comes after the write: these tests also hold what an error of its slots does.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from typing import TYPE_CHECKING, Any, Callable, Optional

import attrs
import pytest
from composeui.core.renderer import Renderer
from composeui.core.view import MainView
from composeui.webcore.rendertarget import FieldIds, RenderTarget, call_in_session
from typing_extensions import override

from composeui_hpc.app import RunRecordTable
from composeui_hpc.runner.model import ExecutionState, Resources, TransferState
from composeui_hpc.runner.providers import (
    PlainProvider,
    ProviderError,
    RequestRefusedError,
    RunTakenOverError,
)
from tests.app.runs import DEADLINE_S, GATE, App, request
from tests.conftest import posix_only

if TYPE_CHECKING:
    from pathlib import Path

    from composeui_hpc.app import RunRecord
    from composeui_hpc.runner.model import Attempt, RunRef

pytestmark = posix_only

#: seconds that a click may take: one that waits for a job that waits for the page never ends
CLICK_S = 5


class _WebPage(Renderer[MainView, None]):
    """What the web's renderer does with the jobs' callbacks, without the web's libraries."""

    def __init__(self, view: MainView) -> None:
        super().__init__(view)
        self.session = RenderTarget(FieldIds(view), view)

    @override
    def render(self) -> None:
        """Draw nothing."""

    @override
    def call_on_main_thread(self, callback: Callable[[], None]) -> None:
        call_in_session(self.session, callback)


def _ended(app: App) -> RunRecord:
    """Run the solver to its end, its results waiting for the user's choice."""
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=0)
    run_id = app.run("--steps", "1", "--exit-code", "3")
    return app.wait_for_transfer(run_id, TransferState.waiting_for_choice)


class _Click:
    """A click in another thread, waited for ``CLICK_S`` at most."""

    def __init__(self, click: Callable[[], object]) -> None:
        self._error: Optional[Exception] = None
        self._thread = threading.Thread(target=self._act, args=(click,), daemon=True)
        self._thread.start()
        self._thread.join(CLICK_S)
        self._in_time = not self._thread.is_alive()

    def _act(self, click: Callable[[], object]) -> None:
        try:
            click()
        except RequestRefusedError:
            pass  # an answer too
        except Exception as error:  # noqa: BLE001 (raised again in the test's thread)
            self._error = error

    def check(self) -> None:
        """Fail if the click waited or raised, once what it may have waited for is free."""
        self._thread.join(DEADLINE_S)
        assert not self._thread.is_alive()
        if self._error is not None:
            raise self._error
        assert self._in_time, "the click waited for a lock held by one that waits for the page"


def _web_page(app: App) -> _WebPage:
    """Show the app's main view on a page: its jobs then call back in their own threads."""
    page = _WebPage(app.main_view)
    assert isinstance(page, _WebPage)  # ComposeUI's metaclass hides the type
    app.main_view.renderer = page
    app.main_view.jobs.hand_over_to(page)
    return page


def _raise_once(error: Exception) -> Callable[[], None]:
    """Give a slot with a bug, which raises once: a late ``changed`` must not end the teardown."""
    errors = [error]

    def slot() -> None:
        if errors:
            raise errors.pop()

    return slot


def _click_during_the_write(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    state: TransferState,
    start: Callable[[], object],
    click: Callable[[], object],
) -> None:
    """Start a job, hold it as it writes ``state``, then click while a request holds the page."""
    page = _web_page(app)
    writes, page_held = threading.Event(), threading.Event()
    set_transfer = RunRecordTable.set_transfer

    def held(
        records: RunRecordTable,
        attempt: Attempt,
        now: TransferState,
        *args: Any,  # noqa: ANN401 (set_transfer's own)
        **kwargs: Any,  # noqa: ANN401 (set_transfer's own)
    ) -> None:
        if now is state and not writes.is_set():
            writes.set()
            assert page_held.wait(DEADLINE_S)
        set_transfer(records, attempt, now, *args, **kwargs)

    monkeypatch.setattr(RunRecordTable, "set_transfer", held)
    start()
    assert writes.wait(DEADLINE_S), f"no job wrote {state}"
    # the write's emission waits for the page until the block ends
    with page.session.lock:
        page_held.set()
        clicked = _Click(click)
    clicked.check()


def test_a_click_on_retrieve_as_a_retrieval_ends_doesn_t_freeze_the_page(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retrieval writes its last state and lets the run go in one step."""
    record = _ended(app)
    files = app.jobs.provider("server").results(record.ref).files

    def retrieve() -> object:
        return app.jobs.retrieve(record.attempt, files)

    _click_during_the_write(app, monkeypatch, TransferState.retrieved, retrieve, retrieve)


@pytest.mark.parametrize("state", [TransferState.taken_over, TransferState.sent])
def test_a_click_on_take_over_as_a_cancel_finds_the_holder_doesn_t_freeze_the_page(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: TransferState
) -> None:
    """The cancel writes ``taken_over``, then ``sent`` again: this computer holds the run anew."""
    run_id = app.run("--wait-for", f"../{GATE}")  # held: the cancel comes before its end
    app.wait_for(run_id, ExecutionState.running)
    (stored,) = app.jobs.provider("server").stored_runs().runs

    def taken(_provider: PlainProvider, ref: RunRef) -> None:
        raise RunTakenOverError(ref, "desktop")

    monkeypatch.setattr(PlainProvider, "cancel", taken)
    _click_during_the_write(
        app,
        monkeypatch,
        state,
        lambda: app.jobs.cancel(run_id),
        lambda: app.jobs.take_over(stored, tmp_path),
    )


def test_a_click_as_a_send_fails_doesn_t_freeze_the_page(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send writes ``failed`` and lets the run go in one step."""

    def fails(*_args: object) -> None:
        msg = "The disk is full."
        raise ProviderError(msg)

    monkeypatch.setattr(PlainProvider, "send", fails)
    _click_during_the_write(
        app,
        monkeypatch,
        TransferState.failed,
        lambda: app.jobs.run(request()),
        lambda: app.jobs.cancel(app.study[0]),
    )


def test_a_click_as_a_retry_is_refused_doesn_t_freeze_the_page(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry finds that another computer holds the run, and writes it."""
    run_id = _ended(app).run.id
    record = app.records.get(run_id)
    files = app.jobs.provider("server").results(record.ref).files
    app.outcome(app.jobs.retrieve(record.attempt, files))

    def taken(_provider: PlainProvider, _attempt: object, _resources: object) -> None:
        raise RunTakenOverError(record.ref, "desktop")

    monkeypatch.setattr(PlainProvider, "next_attempt", taken)
    _click_during_the_write(
        app,
        monkeypatch,
        TransferState.taken_over,
        lambda: app.jobs.retry(run_id, Resources()),
        lambda: app.jobs.cancel(run_id),
    )


@pytest.mark.parametrize("action", ["relocate", "abandon"])
def test_the_app_can_act_on_a_run_as_it_hears_of_its_change(
    app: App, tmp_path: Path, action: str
) -> None:
    """``changed`` comes once the locks of the action are free, also on the main thread."""
    run_id = _ended(app).run.id
    clicks: list[_Click] = []

    def act() -> None:
        # in a thread: here, an action that waits for the lock of this thread never ends
        clicks.append(_Click(lambda: app.jobs.cancel(run_id)))

    app.records.changed.connect(act)
    if action == "relocate":
        app.jobs.relocate(run_id, tmp_path)
    else:
        app.jobs.abandon(run_id)

    (clicked,) = clicks
    clicked.check()


@pytest.mark.parametrize("error", [ValueError("a bug"), sqlite3.OperationalError("no such table")])
def test_a_click_gets_the_error_of_the_app_s_slot(app: App, error: Exception) -> None:
    """The run is abandoned all the same: its state was written before."""
    run_id = _ended(app).run.id
    app.records.changed.connect(_raise_once(error))

    with pytest.raises(type(error), match=str(error)):
        app.jobs.abandon(run_id)

    assert app.records.get(run_id).transfer is TransferState.abandoned


def test_a_job_keeps_its_own_error_after_the_one_of_the_app_s_slot(
    app: App, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The send says why it failed, though the app's slot raised in the job's thread."""

    def full(*_args: object) -> None:
        msg = "The disk is full."
        raise ProviderError(msg)

    fails = _raise_once(ValueError("a bug"))

    def fails_once_the_send_failed() -> None:
        if app.study and app.records.get(app.study[0]).transfer is TransferState.failed:
            fails()

    errors: list[Exception] = []
    over = threading.Event()

    def failed(error: Exception) -> None:
        errors.append(error)
        over.set()

    monkeypatch.setattr(PlainProvider, "send", full)
    app.records.changed.connect(fails_once_the_send_failed)
    page = _web_page(app)
    with page.session.lock:  # a request holds the page: the job's end waits for the connection
        app.jobs.run(request()).failed.connect(failed)

    assert over.wait(DEADLINE_S)
    assert [type(error) for error in errors] == [ProviderError]
    assert app.ended == [(app.study[0], TransferState.failed)]
    assert "showing it failed" in caplog.text


def test_a_change_that_can_t_be_shown_is_written_all_the_same(
    app: App, caplog: pytest.LogCaptureFixture
) -> None:
    """The disk refuses the write that tells the views: the action is done, and the log says it."""
    run_id = _ended(app).run.id
    with app.records.connection() as db:
        db.execute(
            "CREATE TEMP TRIGGER full BEFORE INSERT ON runs"
            " BEGIN SELECT json('{'); END"  # an error of SQLite's own, as a full disk's
        )

    with caplog.at_level(logging.ERROR, "composeui_hpc"):
        app.jobs.abandon(run_id)

    assert app.records.get(run_id).transfer is TransferState.abandoned
    assert "showing it failed" in caplog.text

"""How far the solver of a run is: its progress, and the curves of its metrics."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

import attrs
from attrs import Factory
from composeui.core.translation import T
from composeui.core.view import (
    OMIT,
    Axis,
    ChartView,
    LabelView,
    LineSeries,
    ProgressBarView,
    Series,
    VerticalView,
    child,
    define_view,
    field,
)
from typing_extensions import assert_never, override

from composeui_hpc.app.views.runs import AttemptChoice, LogNotice
from composeui_hpc.runner.reports import Metrics, Progress

if TYPE_CHECKING:
    from composeui.core.jobs import Job, Task

    from composeui_hpc.app.jobs import LogReports
    from composeui_hpc.app.views.runs import RunLog

__all__ = ["RunProgress"]

#: the most points that a curve keeps: past it, one point out of two goes
POINTS_KEPT = 2000
#: the most metrics with a curve: a chart of more isn't readable, and slows the app
CURVES_SHOWN = 20
#: the least seconds between two drawings of the reports, which can come a thousand times a second
DRAW_EVERY_S = 1.0


class _Curve:
    """The points of one metric, evenly thinned past ``POINTS_KEPT``, and its last point."""

    def __init__(self) -> None:
        self._points: list[tuple[float, float]] = []
        self._last = (0.0, 0.0)
        self._every = 1
        self._count = 0

    def add(self, step: float, value: float) -> None:
        self._last = (step, value)
        if self._count % self._every == 0:
            self._points.append(self._last)
        self._count += 1
        if len(self._points) == POINTS_KEPT:
            self._points = self._points[::2]
            self._every *= 2

    def series(self, name: str) -> LineSeries:
        """Return the curve to draw, up to the last point."""
        is_kept = (self._count - 1) % self._every == 0
        points = self._points if is_kept else [*self._points, self._last]
        return Series.line(name, [step for step, _ in points], [value for _, value in points])


def _rest(job: Job[None, Any]) -> None:
    job.sleep(DRAW_EVERY_S)


@define_view
class RunProgress(VerticalView):
    """How far the solver of a run is, as it reports it: a bar, and a curve per metric.

    Call ``follow`` once with the ``RunLog`` of the run selected, which reads the log for both. With
    several attempts, the same list as above the log chooses the one to show.

    The bar shows only when the solver gives its total: no percentage is guessed. A curve keeps at
    most 2000 points: past that, one out of two goes. The first 20 metrics have a curve. Set the
    axes of ``chart``, such as ``chart.y = Axis(scale=Scale.LOG)`` for residuals.
    """

    choice: AttemptChoice = field(child(AttemptChoice, is_visible=False), omit=True)
    notice: LogNotice = field(child(LogNotice, is_visible=False), omit=True)
    label: LabelView = child(LabelView, text=T("The solver has reported no progress."))
    # what the run reported, not study data
    bar: ProgressBarView = attrs.field(
        default=Factory(lambda: ProgressBarView(is_visible=False)), metadata={OMIT: True}
    )
    chart: ChartView = attrs.field(
        default=Factory(lambda: ChartView(x=Axis(T("Step")), is_visible=False)),
        metadata={OMIT: True},
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Build the task that spaces out the drawings."""
        super().__attrs_post_init__()
        self._progress: Optional[Progress] = None
        self._curves: dict[str, _Curve] = {}
        self._is_drawn = True
        self._is_new = True  # nothing is drawn yet of the run
        #: it runs for a while after each drawing. What comes meanwhile is drawn at its end
        self._resting: Task[None, [], Any] = self.build_task(_rest, debounce=0)
        self._resting.finished.connect(self._rested)

    def follow(self, log: RunLog) -> None:
        """Show what the solver reports in ``log``, with the same attempt chosen; call it once.

        The two lists of attempts go together: a choice in one shows in the other.
        """
        log.reported.connect(self.show)
        log.notice.changed.connect(lambda: self.notice.copy(log.notice))
        log.choice.changed.connect(lambda: self.choice.copy(log.choice))
        self.choice.attempt.value_changed.connect(log.choose)

    def show(self, event: LogReports) -> None:
        """Add what the solver reported, or start again for another log."""
        if event.restarts:
            self._progress = None
            self._curves = {}
            self._is_new = True
            self.chart.region = None  # the zoom on the run before
            self._draw()
        if not event.reports:
            return
        for report in event.reports:
            if isinstance(report, Progress):
                self._progress = report
            elif isinstance(report, Metrics):
                self._add(report)
            else:
                assert_never(report)
        self._is_drawn = False
        # the first reports of a run don't wait: another run's drawing started the rest
        if self._is_new or not self._resting.is_running:
            self._is_new = False
            self._draw()
            self._resting.start()

    def _add(self, metrics: Metrics) -> None:
        for name, value in metrics.values:
            if name in self._curves or len(self._curves) < CURVES_SHOWN:
                self._curves.setdefault(name, _Curve()).add(metrics.step, value)

    def _rested(self, _result: None) -> None:
        if not self._is_drawn:
            self._draw()
            self._resting.start()

    def _draw(self) -> None:
        self._is_drawn = True
        progress = self._progress
        self.label.text = self._text(progress)
        total = None if progress is None else progress.total
        self.bar.is_visible = total is not None
        if progress is not None and total is not None:
            # a percentage: a toolkit's bar can't count as far as a solver
            self.bar.value = max(0, min(100, 100 * progress.current // total))
        self.chart.series = [curve.series(name) for name, curve in self._curves.items()]
        self.chart.is_visible = bool(self._curves)

    def _text(self, progress: Optional[Progress]) -> str:
        if progress is None:
            if self._curves:
                return ""
            return self.tr("The solver has reported no progress.")
        reached = (
            str(progress.current)
            if progress.total is None
            else f"{progress.current} / {progress.total}"
        )
        return f"{reached} · {progress.message}" if progress.message else reached

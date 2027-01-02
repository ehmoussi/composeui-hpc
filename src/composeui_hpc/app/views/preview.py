"""The preview of a request: the script that starts it on its machine, before anything is sent.

It shows what the app gives it and tells the app with its signal: the app gives the request
and its machine's provider, and starts the run once the user clicks "Run" (see "Structure an
app" in ComposeUI's guide).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import attrs
from attrs import Factory
from composeui.core.signal import Signal
from composeui.core.view import (
    OMIT,
    ContentDialogView,
    LabelView,
    PageWidth,
    QtDialog,
    T,
    TextEditorView,
    TextRole,
    TextualDialog,
    VerticalView,
    WebDialog,
    child,
    define_view,
)
from typing_extensions import override

from composeui_hpc.runner.model import RunRequest, UnsupportedResourcesError
from composeui_hpc.runner.providers.base import RequestRefusedError
from composeui_hpc.runner.windows.provider import WindowsProvider

if TYPE_CHECKING:
    from composeui_hpc.runner.providers.base import Provider

__all__ = ["SubmissionPreview"]


@define_view
class PreviewContent(VerticalView):
    """What the preview says of the script, and the script, to read and copy."""

    notice: LabelView = child(LabelView, role=TextRole.CAPTION)
    script: TextEditorView = child(
        TextEditorView,
        is_read_only=True,
        export_filename="run.sh",
        # 25 rows in a terminal, which would else show the buttons below the screen
        height=400,
        can_enlarge=True,  # with a height, it doesn't follow its window on Qt
    )


@define_view
class SubmissionPreview(ContentDialogView[PreviewContent]):
    """The script that would start a request on its machine: ``run.sh`` on a plain machine.

    On your computer under Windows, it is ``start.json``, which says what starts.

    ``preview`` shows it; nothing is sent, and nothing runs on the machine. The run's ID, and
    its folder, are drawn again when the run starts: only they differ. "Run" emits
    ``run_clicked`` with the request: the app starts the run.
    """

    content: PreviewContent = Factory(PreviewContent)
    run_clicked: Signal[RunRequest] = Factory(Signal[RunRequest])
    #: the request shown, ``None`` when its machine refuses it
    _request: Optional[RunRequest] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Name the dialog, and check the request before it runs."""
        super().__attrs_post_init__()
        self.qt = QtDialog(size=(1000, None))
        self.textual = TextualDialog(width=140)
        self.web = WebDialog(width=PageWidth.FULL)
        self.title = T("Preview of the run")
        self.accept_text = T("Run")
        self.reject_text = T("Close")
        self.add_check(self._check_request)
        self.accepting.connect(self._run)

    def preview(self, request: RunRequest, provider: Provider) -> None:
        """Open the dialog on the script of ``request``, written by its machine's ``provider``.

        A request that the machine refuses, such as for an environment it lacks, shows why,
        and can't run.
        """
        try:
            script = provider.script(provider.new_attempt(request))
        except (RequestRefusedError, UnsupportedResourcesError) as error:
            self._request = None
            self.content.notice.role = TextRole.ERROR
            self.content.notice.text = self.tr("This run can't start: {error}").format(error=error)
            self.content.script.text = ""
        else:
            self._request = request
            self.content.notice.role = TextRole.CAPTION
            if isinstance(provider, WindowsProvider):
                notice = self.tr(
                    "start.json on {machine}. The run's ID and its folder are drawn again when it "
                    "starts."
                )
                self.content.script.export_filename = "start.json"
            else:
                notice = self.tr(
                    "run.sh on {machine}. The run's ID and its folder are drawn again when it "
                    "starts."
                )
                self.content.script.export_filename = "run.sh"
            self.content.notice.text = notice.format(machine=request.machine)
            self.content.script.text = script
        self.is_accept_enabled = self._request is not None
        self.open()

    def _check_request(self) -> Optional[str]:
        if self._request is None:
            return self.tr("The machine refuses this run.")
        return None

    def _run(self) -> None:
        if self._request is not None:  # pragma: no branch (the check refuses it without one)
            self.run_clicked.emit(self._request)

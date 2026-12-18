"""The resources of a run before it starts: threads, MPI ranks, memory, time limit and cores.

It shows what the app gives it and tells the app with its signal: the app gives the request and
its machine's provider, such as after "Run again on…" and the choice of a machine, and starts
the run with the request that "Continue" gives (see "Structure an app" in ComposeUI's guide).
"""

from __future__ import annotations

import re
from typing import Optional, Union

import attrs
from attrs import Factory
from composeui.core.signal import Signal
from composeui.core.view import (
    OMIT,
    ContentDialogView,
    LabelRowIntInputView,
    LabelRowParsedInputView,
    LabelView,
    T,
    TextRole,
    VerticalView,
    child,
    define_view,
)
from typing_extensions import override

from composeui_hpc.runner.cores import format_cores, parse_cores
from composeui_hpc.runner.model import Resources, RunRequest, UnsupportedResourcesError
from composeui_hpc.runner.providers.base import RequestRefusedError
from composeui_hpc.runner.providers.plain import PlainProvider

__all__ = ["ResourcesDialog", "duration_value", "memory_text", "memory_value", "time_text"]

_MB_PER_GB = 1024
_MEMORY = re.compile(r"(\d+(?:\.\d+)?)\s*(mb|gb)", re.IGNORECASE)
_DURATION_PART = re.compile(r"(\d+)\s*(h|min|s)")
_DURATION = re.compile(rf"(?:{_DURATION_PART.pattern}\s*)+")
_SECONDS = {"h": 3600, "min": 60, "s": 1}


def memory_value(text: str) -> int:
    """Return the megabytes of a memory, such as "8 GB" or "512 MB"; 1 GB is 1024 MB.

    Raise ``ValueError`` for another text, or for a memory that isn't a whole number of MB
    from 1.
    """
    match = _MEMORY.fullmatch(text.strip())
    if match is None:
        msg = f"Not a memory: {text!r}"
        raise ValueError(msg)
    number, unit = match.groups()
    mb = float(number) * (_MB_PER_GB if unit.lower() == "gb" else 1)
    if mb < 1 or not mb.is_integer():
        msg = f"Not a whole number of MB from 1: {text!r}"
        raise ValueError(msg)
    return int(mb)


def memory_text(mb: int) -> str:
    """Return a memory as ``memory_value`` reads it: in GB when it is a whole number of them."""
    gb, rest = divmod(mb, _MB_PER_GB)
    return f"{gb} GB" if gb and not rest else f"{mb} MB"


def duration_value(text: str) -> int:
    """Return the seconds of a time limit, such as "2 h", "90 min" or "1 h 30 min".

    Raise ``ValueError`` for another text, or for a time of 0 s.
    """
    text = text.strip()
    if _DURATION.fullmatch(text) is None:
        msg = f"Not a time: {text!r}"
        raise ValueError(msg)
    seconds = sum(int(n) * _SECONDS[unit] for n, unit in _DURATION_PART.findall(text))
    if seconds == 0:
        msg = f"A time limit of 0 s: {text!r}"
        raise ValueError(msg)
    return seconds


def time_text(seconds: int) -> str:
    """Return a time limit as ``duration_value`` reads it, such as "1 h 30 min"."""
    hours, rest = divmod(seconds, _SECONDS["h"])
    minutes, seconds = divmod(rest, _SECONDS["min"])
    parts = ((hours, "h"), (minutes, "min"), (seconds, "s"))
    return " ".join(f"{value} {unit}" for value, unit in parts if value)


@define_view
class ResourcesForm(VerticalView):
    """The fields of a run's resources; an empty memory, time or allowed cores sets no limit."""

    notice: LabelView = child(LabelView, role=TextRole.CAPTION)
    threads: LabelRowIntInputView = child(LabelRowIntInputView, label=T("Threads"), minimum=1)
    ranks: LabelRowIntInputView = child(
        LabelRowIntInputView, label=T("MPI ranks (0 without MPI)"), minimum=0
    )
    memory: LabelRowParsedInputView[int] = child(
        LabelRowParsedInputView[int],
        label=T("Memory, such as 8 GB or 512 MB; empty for no limit"),
        parse=memory_value,
        format=memory_text,
    )
    time_limit: LabelRowParsedInputView[int] = child(
        LabelRowParsedInputView[int],
        label=T("Time limit, such as 2 h or 1 h 30 min; empty for no limit"),
        parse=duration_value,
        format=time_text,
    )
    allowed_cores: LabelRowParsedInputView[tuple[int, ...]] = child(
        LabelRowParsedInputView[tuple[int, ...]],
        label=T("Allowed cores, such as 40-55; empty for all the machine's cores"),
        parse=parse_cores,
        format=format_cores,
    )

    def resources(self) -> Union[Resources, str]:
        """Return the resources that the fields give, or why they can't be."""
        threads, ranks = self.threads.value, self.ranks.value
        if threads is None or ranks is None:
            return self.tr("Give the threads and the MPI ranks.")
        memory, time_limit, allowed = self.memory, self.time_limit, self.allowed_cores
        # an empty field sets no limit; a text that can't be read has no value either
        if memory.value is None and memory.text.strip():
            return self.tr("Write the memory as 8 GB or 512 MB.")
        if time_limit.value is None and time_limit.text.strip():
            return self.tr("Write the time limit as 2 h, 90 min or 1 h 30 min.")
        if allowed.value is None and allowed.text.strip():
            return self.tr("Write the allowed cores as taskset does, such as 0-7,32-39.")
        try:
            return Resources(
                threads=threads,
                ranks=ranks,
                memory_mb=memory.value,
                time_limit_s=time_limit.value,
                allowed_cores=allowed.value,
            )
        except ValueError as error:
            return self.tr("These resources can't be: {error}").format(error=error)


@attrs.frozen
class _Editing:
    """The request whose resources the dialog shows, and its machine's provider."""

    request: RunRequest
    provider: PlainProvider


@define_view
class ResourcesDialog(ContentDialogView[ResourcesForm]):
    """The resources of a request, to change before it runs: as asked first, or after a failure.

    ``edit`` shows the request's resources. Its machine checks each change: a run that it
    refuses, such as one that takes more cores than it has, says why, and can't continue.
    "Continue" emits ``chosen`` with the request and its new resources: the app previews it or
    starts it.
    """

    content: ResourcesForm = Factory(ResourcesForm)
    chosen: Signal[RunRequest] = Factory(Signal[RunRequest])
    _editing: Optional[_Editing] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Name the dialog, and check the resources at each change."""
        super().__attrs_post_init__()
        self.title = T("Resources of the run")
        self.accept_text = T("Continue")
        content = self.content
        self.add_check(
            self._check,
            content.threads.text_changed,
            content.ranks.text_changed,
            content.memory.text_changed,
            content.time_limit.text_changed,
            content.allowed_cores.text_changed,
        )
        self.accepting.connect(self._choose)

    def edit(self, request: RunRequest, provider: PlainProvider) -> None:
        """Open the dialog on the resources of ``request``, for its machine's ``provider``."""
        self._editing = _Editing(request, provider)
        resources = request.resources
        content = self.content
        content.notice.text = self.tr("On {machine}, with {environment}.").format(
            machine=request.machine, environment=request.environment
        )
        content.threads.value = resources.threads
        content.ranks.value = resources.ranks
        content.memory.value = resources.memory_mb
        content.time_limit.value = resources.time_limit_s
        content.allowed_cores.value = resources.allowed_cores
        self.open()

    def _new_request(self) -> Union[RunRequest, str]:
        """Return the request with the resources shown, or why the machine can't run it."""
        editing = self._editing
        if editing is None:  # pragma: no cover (the dialog opens from ``edit`` only)
            return self.tr("No run to change.")
        resources = self.content.resources()
        if isinstance(resources, str):
            return resources
        request = attrs.evolve(editing.request, resources=resources)
        try:
            editing.provider.check(request)
        except (RequestRefusedError, UnsupportedResourcesError) as error:
            return self.tr("This run can't start: {error}").format(error=error)
        return request

    def _check(self) -> Optional[str]:
        request = self._new_request()
        return request if isinstance(request, str) else None

    def _choose(self) -> None:
        request = self._new_request()
        # the checks passed before "Continue": the request is one that the machine accepts
        if isinstance(request, RunRequest):  # pragma: no branch
            self.chosen.emit(request)

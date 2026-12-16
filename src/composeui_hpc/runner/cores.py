"""Core lists in ``taskset`` syntax, such as ``0-7,32-39``: read and written."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from typing_extensions import override

from composeui_hpc.runner.hooks import Message

if TYPE_CHECKING:
    from collections.abc import Iterable

_ITEM = re.compile(r"([0-9]+)(?:-([0-9]+))?")
_HELP = Message("Write cores as taskset does, such as 0-7,32-39.")
# Far above any machine's core count (Linux allows 8192), low enough that a typo such as
# 0-150000000 is refused instead of building a list of millions of cores.
MAX_CORE = 65535


class CoreListError(ValueError):
    """A core list that can't be read, or a list of cores that can't be written.

    ``message`` says what is wrong, and ``help``, empty when the message is enough, how to write
    a core list. A view translates each one; ``str`` gives both, in English.
    """

    def __init__(self, message: str, help_text: str = "") -> None:
        """Keep the message and the help apart."""
        super().__init__(message, help_text)
        self.message = message
        self.help = help_text

    @override
    def __str__(self) -> str:
        """Return the message, then the help."""
        return f"{self.message} {self.help}" if self.help else str(self.message)


def parse_cores(text: str) -> tuple[int, ...]:
    """Read a core list such as ``0-7,32-39`` as its cores, in increasing order.

    Raise ``CoreListError`` for an empty list or item, a reversed range, a core listed twice,
    or a core above ``MAX_CORE``.
    """
    if not text.strip():
        raise CoreListError(Message("The core list is empty."), _HELP)
    cores: set[int] = set()
    for item in text.split(","):
        match = _ITEM.fullmatch(item.strip())
        if match is None:
            msg = Message("{item} is not a core or a range of cores.", item=repr(item.strip()))
            raise CoreListError(msg, _HELP)
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if last < first:
            msg = Message(
                "The range {range} is reversed: write {reversed}.",
                range=item.strip(),
                reversed=f"{last}-{first}",
            )
            raise CoreListError(msg)
        if last > MAX_CORE:
            msg = Message(
                "Core {core} is above {maximum}: check the core list {cores}.",
                core=last,
                maximum=MAX_CORE,
                cores=repr(text.strip()),
            )
            raise CoreListError(msg)
        listed = cores.intersection(range(first, last + 1))
        if listed:
            msg = Message(
                "Core {core} is listed twice in {cores}.",
                core=min(listed),
                cores=repr(text.strip()),
            )
            raise CoreListError(msg)
        cores.update(range(first, last + 1))
    return tuple(sorted(cores))


def format_cores(cores: Iterable[int]) -> str:
    """Write cores as a core list, with ranges for consecutive cores: ``0-7,32-39``.

    Raise ``CoreListError`` for no cores, a negative core, or a core given twice.
    """
    ordered = sorted(cores)
    if not ordered:
        msg = "There are no cores to write."
        raise CoreListError(msg)
    if ordered[0] < 0:
        msg = f"Core {ordered[0]} is negative."
        raise CoreListError(msg)
    items: list[str] = []
    first = previous = ordered[0]
    for core in [*ordered[1:], None]:
        if core == previous:
            msg = f"Core {core} is given twice."
            raise CoreListError(msg)
        if core is not None and core == previous + 1:
            previous = core
            continue
        items.append(str(first) if first == previous else f"{first}-{previous}")
        if core is not None:
            first = previous = core
    return ",".join(items)

"""Core lists in ``taskset`` syntax, such as ``0-7,32-39``: read and written."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

_ITEM = re.compile(r"([0-9]+)(?:-([0-9]+))?")
_HELP = "Write cores as taskset does, such as 0-7,32-39."
# Far above any machine's core count (Linux allows 8192), low enough that a typo such as
# 0-150000000 is refused instead of building a list of millions of cores.
MAX_CORE = 65535


class CoreListError(ValueError):
    """A core list that can't be read, or a list of cores that can't be written."""


def parse_cores(text: str) -> tuple[int, ...]:
    """Read a core list such as ``0-7,32-39`` as its cores, in increasing order.

    Raise ``CoreListError`` for an empty list or item, a reversed range, a core listed twice,
    or a core above ``MAX_CORE``.
    """
    if not text.strip():
        msg = f"The core list is empty. {_HELP}"
        raise CoreListError(msg)
    cores: set[int] = set()
    for item in text.split(","):
        match = _ITEM.fullmatch(item.strip())
        if match is None:
            msg = f"{item.strip()!r} is not a core or a range of cores. {_HELP}"
            raise CoreListError(msg)
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if last < first:
            msg = f"The range {item.strip()} is reversed: write {last}-{first}."
            raise CoreListError(msg)
        if last > MAX_CORE:
            msg = f"Core {last} is above {MAX_CORE}: check the core list {text.strip()!r}."
            raise CoreListError(msg)
        listed = cores.intersection(range(first, last + 1))
        if listed:
            msg = f"Core {min(listed)} is listed twice in {text.strip()!r}."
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

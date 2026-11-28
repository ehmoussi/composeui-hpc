"""The one ``cattrs`` converter: the domain model to JSON text and back."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import TypeVar

import cattrs

T = TypeVar("T")


class UnreadableError(ValueError):
    """Stored JSON that doesn't describe the expected class: what is wrong, and where."""


def _structure_path(value: str, _: type) -> PurePosixPath:
    return PurePosixPath(value)  # a non-str raises TypeError, reported by cattrs


def _unstructure_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        # A naive time has no zone: written as UTC it could be hours off.
        msg = f"A time without a timezone can't be stored: {value.isoformat()}"
        raise ValueError(msg)
    return value.astimezone(timezone.utc).isoformat()


def _structure_datetime(value: str, _: type) -> datetime:
    result = datetime.fromisoformat(value)  # a non-str raises TypeError, reported by cattrs
    if result.tzinfo is None:
        msg = f"the time has no timezone: {value}"
        raise ValueError(msg)
    return result


CONVERTER = cattrs.Converter(forbid_extra_keys=True)
CONVERTER.register_unstructure_hook(PurePosixPath, str)
CONVERTER.register_structure_hook(PurePosixPath, _structure_path)
CONVERTER.register_unstructure_hook(datetime, _unstructure_datetime)
CONVERTER.register_structure_hook(datetime, _structure_datetime)


def to_json(obj: object) -> str:
    """Write a domain object as indented JSON text."""
    return json.dumps(CONVERTER.unstructure(obj), indent=2)


def from_json(text: str, cls: type[T]) -> T:
    """Read JSON text as an instance of ``cls``, or raise ``UnreadableError``."""
    try:
        return CONVERTER.structure(json.loads(text), cls)
    except cattrs.BaseValidationError as exc:
        raise UnreadableError("; ".join(cattrs.transform_error(exc))) from exc

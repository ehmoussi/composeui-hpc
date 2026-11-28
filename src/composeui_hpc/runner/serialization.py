"""The one ``cattrs`` converter: the domain model to JSON text and back, with format versions."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import TypeVar

import cattrs

T = TypeVar("T")

FORMAT_VERSION = 1
"""The format version of the files the companion writes, such as ``request.json``."""


class UnreadableError(ValueError):
    """Stored JSON that doesn't describe the expected class: what is wrong, and where."""


class NewerFormatError(UnreadableError):
    """A file written by a newer version of the companion, in a format this version can't read."""

    def __init__(self, version: int) -> None:
        """Keep the file's format version for the app to show."""
        super().__init__(
            f"Written by a newer version, in format {version}: this version reads format "
            f"{FORMAT_VERSION}. Update the app to read it.",
        )
        self.version = version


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
    return _structure(json.loads(text), cls)


def _structure(data: object, cls: type[T]) -> T:
    try:
        return CONVERTER.structure(data, cls)
    except cattrs.BaseValidationError as exc:
        raise UnreadableError("; ".join(cattrs.transform_error(exc))) from exc


def to_versioned_json(obj: object) -> str:
    """Write a domain object as indented JSON text, with ``format_version`` as its first key."""
    data = CONVERTER.unstructure(obj)
    return json.dumps({"format_version": FORMAT_VERSION, **data}, indent=2)


def from_versioned_json(text: str, cls: type[T]) -> T:
    """Read JSON text written by ``to_versioned_json`` as an instance of ``cls``.

    The format version is checked before the rest, so a file from a newer version raises
    ``NewerFormatError`` even when its other keys are unknown here. Other errors raise
    ``UnreadableError``.
    """
    data = json.loads(text)
    if not isinstance(data, dict):
        msg = f"expected a JSON object, not {type(data).__name__}"
        raise UnreadableError(msg)
    version = data.pop("format_version", None)
    # bool is an int in Python: refuse ``true`` explicitly.
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        msg = f"format_version must be a whole number from 1, not {version!r}"
        raise UnreadableError(msg)
    if version > FORMAT_VERSION:
        raise NewerFormatError(version)
    return _structure(data, cls)

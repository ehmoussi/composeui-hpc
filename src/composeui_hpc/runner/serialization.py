"""The one ``cattrs`` converter: the domain model to JSON text and back."""

from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import TypeVar

import cattrs

T = TypeVar("T")


class UnreadableError(ValueError):
    """Stored JSON that doesn't describe the expected class: what is wrong, and where."""


def _structure_path(value: str, _: type) -> PurePosixPath:
    return PurePosixPath(value)  # a non-str raises TypeError, reported by cattrs


CONVERTER = cattrs.Converter(forbid_extra_keys=True)
CONVERTER.register_unstructure_hook(PurePosixPath, str)
CONVERTER.register_structure_hook(PurePosixPath, _structure_path)


def to_json(obj: object) -> str:
    """Write a domain object as indented JSON text."""
    return json.dumps(CONVERTER.unstructure(obj), indent=2)


def from_json(text: str, cls: type[T]) -> T:
    """Read JSON text as an instance of ``cls``, or raise ``UnreadableError``."""
    try:
        return CONVERTER.structure(json.loads(text), cls)
    except cattrs.BaseValidationError as exc:
        raise UnreadableError("; ".join(cattrs.transform_error(exc))) from exc

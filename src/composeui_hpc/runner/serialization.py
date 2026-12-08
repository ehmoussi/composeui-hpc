"""The one ``cattrs`` converter: the domain model to JSON text and back, with format versions."""

from __future__ import annotations

import enum
import json
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Callable, Literal, TypeVar, get_args, get_origin

import attrs
import cattrs
from cattrs.cols import homogenous_tuple_structure_factory
from cattrs.gen import make_dict_structure_fn, make_dict_unstructure_fn, override
from cattrs.v import format_exception

from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
from composeui_hpc.runner.model import Machine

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


def _structure_cores(value: object, _: type) -> tuple[int, ...] | None:
    if value is None:
        return None
    if not isinstance(value, str):
        msg = f"expected a core list such as 0-7,32-39, not {value!r}"
        raise CoreListError(msg)
    return parse_cores(value)


def _unstructure_cores(value: tuple[int, ...] | None) -> str | None:
    return None if value is None else format_cores(value)


def _structure_str(value: object, _: type) -> str:
    if not isinstance(value, str):
        msg = f"expected text, not {value!r}"
        raise TypeError(msg)
    return value


def _structure_bool(value: object, _: type) -> bool:
    if not isinstance(value, bool):
        msg = f"expected true or false, not {value!r}"
        raise TypeError(msg)
    return value


def _structure_int(value: object, _: type) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        msg = f"expected a whole number, not {value!r}"
        raise TypeError(msg)
    return value


def _is_homogeneous_tuple(cls: object) -> bool:
    return get_origin(cls) is tuple and get_args(cls)[1:] == (Ellipsis,)


def _strict_tuple_hook(cls: type) -> Callable[[object, type], tuple[object, ...]]:
    structure = homogenous_tuple_structure_factory(cls, CONVERTER)

    def hook(value: object, cls: type) -> tuple[object, ...]:
        # cattrs would read any iterable: "module load x" would become one line per character.
        if not isinstance(value, list):
            msg = f"expected a list, not {value!r}"
            raise TypeError(msg)
        result: tuple[object, ...] = structure(value, cls)
        return result

    return hook


def _is_enum_literal(cls: object) -> bool:
    args = get_args(cls)
    return get_origin(cls) is Literal and all(isinstance(arg, enum.Enum) for arg in args)


def _structure_enum_literal(value: object, cls: object) -> enum.Enum:
    """Read a value of a ``Literal`` of enum members, such as a shared machine's kind."""
    members: tuple[enum.Enum, ...] = get_args(cls)
    for member in members:
        if value == member.value:
            return member
    expected = ", ".join(str(member.value) for member in members)
    msg = f"expected one of {expected}, not {value!r}"
    raise ValueError(msg)


def _format_exception(exc: BaseException, cls: type | None) -> str:
    # cattrs replaces the message of a ValueError or TypeError: it says what to fix.
    if isinstance(exc, (ValueError, TypeError)) and str(exc):
        return str(exc)
    if isinstance(exc, AttributeError):
        return "expected a JSON object"  # cattrs reads an object's keys
    return format_exception(exc, cls)


CONVERTER = cattrs.Converter(forbid_extra_keys=True)
# cattrs would call str(), bool() and int() on any value: "false" would read as True.
CONVERTER.register_structure_hook(str, _structure_str)
CONVERTER.register_structure_hook(bool, _structure_bool)
CONVERTER.register_structure_hook(int, _structure_int)
CONVERTER.register_structure_hook_factory(_is_homogeneous_tuple, _strict_tuple_hook)
# cattrs's own check of a Literal gives no message that a user can read
CONVERTER.register_structure_hook_func(_is_enum_literal, _structure_enum_literal)
CONVERTER.register_unstructure_hook(PurePosixPath, str)
CONVERTER.register_structure_hook(PurePosixPath, _structure_path)
CONVERTER.register_unstructure_hook(datetime, _unstructure_datetime)
CONVERTER.register_structure_hook(datetime, _structure_datetime)
# machines.json keeps cores in taskset syntax, which is easier to edit by hand than a list.
CONVERTER.register_structure_hook(
    Machine,
    make_dict_structure_fn(
        Machine,
        CONVERTER,
        _cattrs_forbid_extra_keys=True,
        cores=override(struct_hook=_structure_cores),
    ),
)
CONVERTER.register_unstructure_hook(
    Machine,
    make_dict_unstructure_fn(Machine, CONVERTER, cores=override(unstruct_hook=_unstructure_cores)),
)


def to_json(obj: object) -> str:
    """Write a domain object as indented JSON text."""
    return json.dumps(CONVERTER.unstructure(obj), indent=2)


def from_json(text: str, cls: type[T]) -> T:
    """Read JSON text as an instance of ``cls``, or raise ``UnreadableError``."""
    return _structure(_load(text), cls)


def _load(text: str) -> object:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        msg = f"not valid JSON: {exc}"
        raise UnreadableError(msg) from exc


def _structure(data: object, cls: type[T]) -> T:
    if attrs.has(cls) and not isinstance(data, dict):
        msg = f"expected a JSON object, not {type(data).__name__}"
        raise UnreadableError(msg)
    try:
        return CONVERTER.structure(data, cls)
    except cattrs.BaseValidationError as exc:
        messages = cattrs.transform_error(exc, format_exception=_format_exception)
        raise UnreadableError("; ".join(messages)) from exc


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
    data = _load(text)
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

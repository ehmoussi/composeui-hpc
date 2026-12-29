"""The one ``cattrs`` converter: the domain model to JSON text and back, with format versions."""

from __future__ import annotations

import enum
import json
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Callable, Literal, NoReturn, Optional, TypeVar, Union, get_args, get_origin

import attrs
import cattrs
from cattrs.cols import homogenous_tuple_structure_factory
from cattrs.errors import AttributeValidationNote, ClassValidationError
from cattrs.gen import make_dict_structure_fn, make_dict_unstructure_fn, override
from cattrs.v import format_exception
from typing_extensions import TypeAlias, assert_never

from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    WSL,
    AllCores,
    Local,
    Machine,
    MachineKind,
    Resources,
    RunRequest,
    Slurm,
)

T = TypeVar("T")

FORMAT_VERSION = 1
"""The format version of the files the companion writes, such as ``request.json``."""


class UnreadableError(ValueError):
    """Stored JSON that doesn't describe the expected class: what is wrong, and where."""


class NewerFormatError(UnreadableError):
    """A file written by a newer version of the companion, in a format this version can't read."""

    def __init__(self, version: int, newest: int = FORMAT_VERSION) -> None:
        """Keep the file's format version for the app to show; ``newest`` is the one read here."""
        super().__init__(
            f"Written by a newer version, in format {version}: this version reads format "
            f"{newest}. Update the app to read it.",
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


def _structure_cores(value: object) -> Union[tuple[int, ...], AllCores]:
    if value == ALL_CORES.value:
        return ALL_CORES
    if not isinstance(value, str):
        msg = f"expected a core list such as 0-7,32-39, or {ALL_CORES.value}, not {value!r}"
        raise CoreListError(msg)
    return parse_cores(value)


def _unstructure_cores(value: Union[tuple[int, ...], AllCores]) -> str:
    return ALL_CORES.value if value is ALL_CORES else format_cores(value)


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

_OptionalCores: TypeAlias = Optional[Union[tuple[int, ...], AllCores]]
"""Cores that a setting may leave to a default, such as the local machine's in machines.json."""


def _structure_optional_cores(value: object, _: type) -> _OptionalCores:
    return None if value is None else _structure_cores(value)


def _unstructure_optional_cores(value: _OptionalCores) -> Optional[str]:
    return None if value is None else _unstructure_cores(value)


CONVERTER.register_structure_hook_func(lambda cls: cls == _OptionalCores, _structure_optional_cores)
CONVERTER.register_unstructure_hook_func(
    lambda cls: cls == _OptionalCores, _unstructure_optional_cores
)


def _identity(value: object, _: type) -> object:
    return value


# The kind's fields are read apart, by _structure_machine.
_structure_machine_fields = make_dict_structure_fn(
    Machine, CONVERTER, _cattrs_forbid_extra_keys=True, kind=override(struct_hook=_identity)
)
_KIND_KEYS = ("kind", "address", "cores")
_SLURM_KEYS = tuple(field.name for field in attrs.fields(Slurm))
_unstructure_slurm = make_dict_unstructure_fn(Slurm, CONVERTER, _cattrs_omit_if_default=True)


def _structure_machine(value: object, cls: type) -> Machine:
    """Read a machine from ``machines.json``, where its kind's fields sit beside the others.

    The file stays as a user writes it by hand: ``"kind": "ssh", "address": ...``.
    """
    if not isinstance(value, dict):
        msg = f"expected a JSON object, not {value!r}"
        raise TypeError(msg)
    # a field of a cluster is unknown to a machine of another kind, and is refused there
    slurm_keys = _SLURM_KEYS if value.get("kind") == MachineKind.slurm.value else ()
    fields = {key: item for key, item in value.items() if key not in (*_KIND_KEYS, *slurm_keys)}
    errors: list[Exception] = []
    if "kind" in value:  # else the fields' structure says that it is missing
        fields["kind"] = None  # in place of a kind that can't be read
        try:
            fields["kind"] = _structure_kind(value)
        except ClassValidationError as exc:
            errors.extend(exc.exceptions)
    try:
        machine = _structure_machine_fields(fields, cls)
    except ClassValidationError as exc:
        errors.extend(exc.exceptions)
    else:
        if not errors:
            return machine
    msg = f"While structuring {cls.__name__}"
    raise ClassValidationError(msg, errors, cls)


def _fail(key: str, exc: Exception) -> NoReturn:
    """Raise ``exc`` as cattrs does for a field, so that its message names ``key``'s path."""
    note = AttributeValidationNote(f"Structuring class Machine @ attribute {key}", key, Machine)
    # Python 3.11 adds __notes__: before it, mypy refuses the attribute; from it, the ignore is
    # unused
    exc.__notes__ = [note]  # type: ignore[attr-defined,unused-ignore]
    msg = "While structuring Machine"
    raise ClassValidationError(msg, [exc], Machine)


def _structure_kind(value: dict[str, object]) -> Union[Local, SSH, WSL, Slurm]:
    try:
        kind = MachineKind(value["kind"])
    except (ValueError, TypeError):
        expected = ", ".join(member.value for member in MachineKind)
        _fail("kind", ValueError(f"expected one of {expected}, not {value['kind']!r}"))
    address = value.get("address")
    if kind is MachineKind.local:
        if address is not None:
            _fail("address", ValueError("a local machine has no address"))
        return Local(cores=_kind_cores(value)) if "cores" in value else Local()
    if kind is MachineKind.ssh or kind is MachineKind.wsl or kind is MachineKind.slurm:
        if address is None:
            _fail("address", ValueError(f"required for a machine of kind {kind.value}"))
        if not isinstance(address, str):
            _fail("address", TypeError(f"expected text, not {address!r}"))
        if kind is MachineKind.slurm:
            return _structure_slurm(value)
        if "cores" not in value:
            msg = (
                f"required for a machine of kind {kind.value}: a core list such as 0-15, "
                f"or {ALL_CORES.value}"
            )
            _fail("cores", ValueError(msg))
        cores = _kind_cores(value)
        if kind is MachineKind.ssh:
            return SSH(address=address, cores=cores)
        return WSL(address=address, cores=cores)
    assert_never(kind)


def _kind_cores(value: dict[str, object]) -> Union[tuple[int, ...], AllCores]:
    try:
        return _structure_cores(value["cores"])
    except (ValueError, TypeError) as exc:
        _fail("cores", exc)


def _structure_slurm(value: dict[str, object]) -> Slurm:
    """Return the cluster of a machine's fields: SLURM books the cores, so it has none."""
    if "cores" in value:
        _fail("cores", ValueError("a SLURM machine has no cores: SLURM chooses those of each run"))
    return CONVERTER.structure({key: value[key] for key in _SLURM_KEYS if key in value}, Slurm)


def _unstructure_kind(kind: Union[Local, SSH, WSL, Slurm]) -> dict[str, object]:
    if isinstance(kind, Slurm):
        return {"kind": MachineKind.slurm.value, **_unstructure_slurm(kind)}
    cores = _unstructure_cores(kind.cores)
    if isinstance(kind, Local):
        return {"kind": MachineKind.local.value, "cores": cores}
    if isinstance(kind, SSH):
        return {"kind": MachineKind.ssh.value, "address": kind.address, "cores": cores}
    if isinstance(kind, WSL):
        return {"kind": MachineKind.wsl.value, "address": kind.address, "cores": cores}
    assert_never(kind)


# a machine without a memory cgroup, and with the default limit of the inputs kept, is written as
# before: an older version reads it
_unstructure_machine_fields = make_dict_unstructure_fn(
    Machine,
    CONVERTER,
    kind=override(omit=True),
    memory_cgroup=override(omit_if_default=True),
    keep_inputs_gb=override(omit_if_default=True),
)


def _unstructure_machine(machine: Machine) -> dict[str, object]:
    """Write the fields of the machine's kind after its name, as a user reads the file."""
    fields: dict[str, object] = _unstructure_machine_fields(machine)
    return {"name": fields.pop("name"), **_unstructure_kind(machine.kind), **fields}


# machines.json keeps cores in taskset syntax, which is easier to edit by hand than a list.
CONVERTER.register_structure_hook(Machine, _structure_machine)
CONVERTER.register_unstructure_hook(Machine, _unstructure_machine)


def _structure_allowed_cores(value: object, _: type) -> tuple[int, ...]:
    # never null: unset allowed cores are left out
    if not isinstance(value, str):
        msg = f"expected a core list such as 0-7,32-39, not {value!r}"
        raise CoreListError(msg)
    return parse_cores(value)


def _unstructure_allowed_cores(value: Optional[tuple[int, ...]]) -> Optional[str]:
    return None if value is None else format_cores(value)


# The allowed cores as a core list, as a machine's cores are written; left out when unset, so
# that an older version reads the request.
CONVERTER.register_structure_hook(
    Resources,
    make_dict_structure_fn(
        Resources,
        CONVERTER,
        _cattrs_forbid_extra_keys=True,
        allowed_cores=override(struct_hook=_structure_allowed_cores),
    ),
)
CONVERTER.register_unstructure_hook(
    Resources,
    make_dict_unstructure_fn(
        Resources,
        CONVERTER,
        allowed_cores=override(omit_if_default=True, unstruct_hook=_unstructure_allowed_cores),
    ),
)
# A request that leaves the fields of a later format unset is written as format 1 wrote it, so
# that an older version reads it.
CONVERTER.register_unstructure_hook(
    RunRequest,
    make_dict_unstructure_fn(
        RunRequest,
        CONVERTER,
        label=override(omit_if_default=True),
        input_paths=override(omit_if_default=True),
        earlier_inputs=override(omit_if_default=True),
        keep_on_machine=override(omit_if_default=True),
    ),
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


def to_versioned_json(obj: object, version: int = FORMAT_VERSION) -> str:
    """Write a domain object as indented JSON text, with ``format_version`` as its first key.

    A file whose format grew writes a higher ``version`` only when it uses what is new, so
    that an older version still reads the others.
    """
    data = CONVERTER.unstructure(obj)
    return json.dumps({"format_version": version, **data}, indent=2)


def from_versioned_json(text: str, cls: type[T], newest: int = FORMAT_VERSION) -> T:
    """Read JSON text written by ``to_versioned_json`` as an instance of ``cls``.

    The format version is checked before the rest, so a file from a newer version than
    ``newest`` raises ``NewerFormatError`` even when its other keys are unknown here. Other
    errors raise ``UnreadableError``.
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
    if version > newest:
        raise NewerFormatError(version, newest)
    return _structure(data, cls)

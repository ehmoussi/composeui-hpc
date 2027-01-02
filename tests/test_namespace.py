"""The package's namespace, as in ``import composeui_hpc as hpc``: every public name, found."""

from __future__ import annotations

import inspect

import pytest

import composeui_hpc as hpc
from composeui_hpc.runner import model


@pytest.mark.parametrize("name", hpc.__all__)
def test_each_exported_name_is_found(name: str) -> None:
    """Each name of ``__all__`` resolves, the same object at each access."""
    assert getattr(hpc, name) is getattr(hpc, name)


def test_a_name_is_the_object_of_its_module() -> None:
    """``hpc.Machine`` is the class of ``composeui_hpc.runner.model``, not a copy."""
    assert hpc.Machine is model.Machine


@pytest.mark.parametrize("name", hpc.errors.__all__)
def test_each_error_is_also_at_the_top(name: str) -> None:
    """``hpc.errors`` gathers the errors that the package also exports, the same objects."""
    error = getattr(hpc.errors, name)
    assert getattr(hpc, name) is error
    assert name == "SSHErrorKind" or (inspect.isclass(error) and issubclass(error, Exception))


def test_hpc_errors_is_the_errors_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """``hpc.errors`` needs no import of its own: it is the module ``composeui_hpc.errors``."""
    # as before its first use: a test that imports the module sets the name too
    monkeypatch.delattr(hpc, "errors", raising=False)
    assert hpc.errors.__name__ == "composeui_hpc.errors"


def test_an_unknown_name_is_an_attribute_error() -> None:
    """A typo fails as on any module, and names the package.

    The type checkers refuse it too: if they saw the package's ``__getattr__``, the typo would be
    an ``Any`` for them, and mypy and ty would report these ignores as unused.
    """
    with pytest.raises(AttributeError, match="module 'composeui_hpc' has no attribute 'Machin'"):
        # the access alone is what the test checks: B018 sees a useless expression
        hpc.Machin  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]  # noqa: B018


def test_completion_lists_every_exported_name() -> None:
    """An editor's or a shell's completion on ``hpc.`` shows each name, used yet or not."""
    assert set(hpc.__all__) <= set(dir(hpc))


def test_all_names_every_name_that_the_package_imports_on_use() -> None:
    """A name added to a module's exports is in ``__all__`` too, and the other way round."""
    lazy = {name for names in vars(hpc)["_EXPORTS"].values() for name in names}

    assert set(hpc.__all__) == lazy | {"errors"}

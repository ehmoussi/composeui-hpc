"""The runner never imports ComposeUI or the app layer."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "src" / "composeui_hpc"
RUNNER_ROOT = PACKAGE_ROOT / "runner"
FORBIDDEN = ("composeui", "composeui_hpc.app")


def _module_parts(path: Path) -> list[str]:
    """Return the dotted parts of the module at ``path``, ``__init__`` giving its package."""
    parts = ["composeui_hpc", *path.relative_to(PACKAGE_ROOT).with_suffix("").parts]
    if parts[-1] == "__init__":
        parts.pop()
    return parts


def _imported_modules(source: str, path: Path) -> list[str]:
    """Return every absolute module name that ``source``, the module at ``path``, imports."""
    tree = ast.parse(source, filename=str(path))
    package = _module_parts(path)
    if path.name != "__init__.py":
        package.pop()
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - node.level + 1]
                module = ".".join([*base, node.module] if node.module is not None else base)
            else:
                module = node.module or ""
            names.append(module)
            # `from composeui_hpc import app` imports the module composeui_hpc.app
            names.extend(f"{module}.{alias.name}" for alias in node.names)
    return names


def _is_forbidden(module: str) -> bool:
    return any(module == name or module.startswith(f"{name}.") for name in FORBIDDEN)


def _runner_files() -> list[Path]:
    return sorted(RUNNER_ROOT.rglob("*.py"))


def test_runner_has_files() -> None:
    """The walk finds the runner, so the boundary test below can't pass on nothing."""
    assert _runner_files(), f"no module found under {RUNNER_ROOT}"


@pytest.mark.parametrize("path", _runner_files(), ids=lambda p: str(p.relative_to(PACKAGE_ROOT)))
def test_runner_does_not_import_composeui_or_app(path: Path) -> None:
    """No runner module imports ``composeui`` or ``composeui_hpc.app``."""
    imported = _imported_modules(path.read_text(encoding="utf-8"), path)
    forbidden = sorted({name for name in imported if _is_forbidden(name)})
    assert not forbidden, f"{path.relative_to(PACKAGE_ROOT)} imports {', '.join(forbidden)}"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import composeui", True),
        ("import composeui.mvc as mvc", True),
        ("from composeui import mvc", True),
        ("from composeui_hpc.app import jobs", True),
        ("from composeui_hpc import app", True),
        ("from .. import app", True),
        ("from ..app.jobs import Job", True),
        ("import composeui_hpc.runner", False),
        ("from composeui_hpc import runner", False),
        ("from . import model", False),
        ("import composeuix", False),
    ],
)
def test_detection(source: str, expected: bool) -> None:  # noqa: FBT001
    """Each way of writing a forbidden import is caught, and allowed ones are not.

    The source is read as if in composeui_hpc/runner/, so relative imports resolve from there.
    """
    imported = _imported_modules(source, RUNNER_ROOT / "probe.py")
    assert any(_is_forbidden(name) for name in imported) is expected

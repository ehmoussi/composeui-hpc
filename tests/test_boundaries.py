"""The package outside ``app/`` never imports ComposeUI or the app layer."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent / "src" / "composeui_hpc"
RUNNER_ROOT = PACKAGE_ROOT / "runner"
APP_ROOT = PACKAGE_ROOT / "app"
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


def _files_without_ui() -> list[Path]:
    """Return every module of the package outside ``app/``: the runner, and the package's own."""
    return sorted(path for path in PACKAGE_ROOT.rglob("*.py") if APP_ROOT not in path.parents)


def test_the_walk_finds_the_runner_and_the_package_s_modules() -> None:
    """The walk finds them, so the boundary test below can't pass on nothing."""
    found = _files_without_ui()
    assert RUNNER_ROOT / "model.py" in found
    assert PACKAGE_ROOT / "__init__.py" in found


@pytest.mark.parametrize(
    "path", _files_without_ui(), ids=lambda p: str(p.relative_to(PACKAGE_ROOT))
)
def test_no_module_outside_app_imports_composeui_or_app(path: Path) -> None:
    """No module outside ``app/``, the package's own included, imports ComposeUI or the app."""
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


def test_importing_the_package_loads_no_library() -> None:
    """``import composeui_hpc`` loads neither attrs, cattrs nor ComposeUI: each name comes on use.

    So a module of the package that runs inside the solver's own Python, such as the worker
    module, needs the standard library alone.
    """
    code = (
        "import sys, composeui_hpc; "
        "print(' '.join(sorted(n for n in ('attrs', 'cattrs', 'composeui') if n in sys.modules)))"
    )
    completed = subprocess.run(  # noqa: S603 (this Python, a fixed script)
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert completed.stdout.strip() == ""


def test_the_worker_module_imports_only_the_standard_library() -> None:
    """A solver's Python runs it alone, as a copied file: neither a library nor the package."""
    path = RUNNER_ROOT / "worker.py"
    code = f"""
import runpy, sys
before = set(sys.modules)
runpy.run_path({str(path)!r})
print(" ".join(sorted(name.partition(".")[0] for name in set(sys.modules) - before)))
"""
    completed = subprocess.run(  # noqa: S603 (this Python, without site-packages)
        [sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, check=True
    )
    assert "json" in completed.stdout.split()
    assert "composeui_hpc" not in completed.stdout

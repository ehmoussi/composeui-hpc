"""The skill that users install for their coding agents, ``docs/_site/skills/``.

``tests/test_docs.py`` runs its samples, and the documentation's build checks its links.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

import composeui_hpc as hpc

FOLDER = Path(__file__).resolve().parent.parent / "docs" / "_site" / "skills" / "composeui-hpc"
TEXT = (FOLDER / "SKILL.md").read_text(encoding="utf-8")


def test_an_agent_can_load_the_skill() -> None:
    """The header has the folder's name, and a description of at most 1024 characters."""
    found = re.match(r'---\nname: (.+)\ndescription: "([^"\n]+)"\n---\n', TEXT)
    assert found is not None
    assert found[1] == FOLDER.name
    assert len(found[2]) <= 1024


def test_the_names_of_the_skill_exist() -> None:
    """A name that the library no longer has would lead the agents of its users astray."""
    names = set(re.findall(r"\bhpc\.([A-Za-z]\w*)", TEXT))
    assert "RunRequest" in names
    assert names - {*hpc.__all__} == set()
    assert set(re.findall(r"\bprovider\.(\w+)", TEXT)) <= {*dir(hpc.Provider)}


def test_the_names_of_the_app_layer_exist() -> None:
    """The names that the skill imports from the app layer are there."""
    pytest.importorskip("composeui", reason="the app layer needs the ui extra")
    imports = re.findall(r"^from (composeui_hpc\.app\S*) import (.+)$", TEXT, re.MULTILINE)
    assert len(imports) == 2
    for module, names in imports:
        assert set(names.split(", ")) <= {*dir(importlib.import_module(module))}
    jobs = importlib.import_module("composeui_hpc.app").RunJobs
    assert set(re.findall(r"\bjobs\.(\w+)", TEXT)) <= {*dir(jobs)}

"""The site's ``llms.txt`` has an entry for each page of the documentation and each API module."""

from __future__ import annotations

import re
from pathlib import Path

DOCS = Path(__file__).resolve().parent.parent / "docs"
TEXT = (DOCS / "_site" / "llms.txt").read_text(encoding="utf-8")


def test_each_page_has_an_entry() -> None:
    """An entry links to each page. The API reference has one entry, for all its pages."""
    linked = re.findall(
        r"^- \[[^\]]+\]\(https://ehmoussi\.github\.io/composeui-hpc/([^)]+)\.html\): ",
        TEXT,
        re.MULTILINE,
    )
    pages = [path.relative_to(DOCS) for path in DOCS.rglob("*.md")]
    names = [
        page.with_suffix("").as_posix()
        for page in pages
        if page.parts[0] not in {"_build", "_site", "api"}
    ]
    assert sorted(linked) == sorted([*names, "api/index"])


def test_the_api_entry_names_each_page_of_the_reference() -> None:
    """The entry of the API reference names the module of each of its pages."""
    (listed,) = re.findall(r"built from the docstrings \(([^)]+)\)", TEXT)
    pages = {page.stem for page in (DOCS / "api").glob("*.md")} - {"index"}
    assert listed.split(", ") == sorted(pages)

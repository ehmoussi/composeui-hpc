"""Check the links to the site by its full address, which Sphinx doesn't check.

The README, which PyPI shows too, the changelog, `llms.txt` and the guides can link to the site's
pages by their address. Each link must reach a page of the built site, and its anchor. A broken
link is a warning, which `make docs` makes an error. The built pages' anchors count, not GitHub's:
a heading with an apostrophe, such as "row's", gives `row-s`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from sphinx.util import logging

if TYPE_CHECKING:
    from sphinx.application import Sphinx

LOGGER = logging.getLogger(__name__)

#: the files outside the guides that link to the site, from the repository's root
OUTSIDE_FILES = ("README.md", "CHANGELOG.md", "docs/_site/llms.txt")
#: a link to the site, to the pages of main or to the stable ones: both are checked in main's
SITE_LINK = re.compile(r"https://ehmoussi\.github\.io/composeui-hpc/(?:stable/)?([^\s)`\"'<>]*)")


def broken_links(root: Path, site: Path) -> list[str]:
    """List each link to the site, in the files under `root`, that the built `site` lacks."""
    docs = root / "docs"
    guides = sorted(
        path for path in docs.rglob("*.md") if path.relative_to(docs).parts[0] != "_build"
    )
    broken = []
    for file in [*(root / name for name in OUTSIDE_FILES), *guides]:
        lines = file.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, start=1):
            for match in SITE_LINK.finditer(line):
                # a link that ends a sentence
                address = match[1].rstrip(".,;:")
                problem = _problem(site, address)
                if problem is not None:
                    name = file.relative_to(root).as_posix()
                    broken.append(f"{name}:{number}: {address}: {problem}")
    return broken


def _problem(site: Path, address: str) -> Optional[str]:
    """Say why the `site` lacks the page of `address` or its anchor, or None when it has them."""
    path, _, anchor = address.partition("#")
    page = site / (path or "index.html")
    if page.is_dir():
        page /= "index.html"
    if not page.is_file():
        return "no such page"
    if anchor and f'id="{anchor}"' not in page.read_text(encoding="utf-8"):
        return "no such anchor"
    return None


def _check(app: Sphinx, exception: Optional[Exception]) -> None:
    if exception is not None or app.builder.format != "html":
        return
    for link in broken_links(Path(app.srcdir).parent, Path(app.outdir)):
        LOGGER.warning("a link to the site has no target: %s", link)


def setup(app: Sphinx) -> dict[str, Any]:
    """Check the links once the site is built."""
    app.connect("build-finished", _check)
    return {"parallel_read_safe": True, "parallel_write_safe": True}

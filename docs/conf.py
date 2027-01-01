"""Sphinx configuration of the ComposeUI HPC documentation (`make docs`)."""

from __future__ import annotations

import posixpath
import re
import sys
from importlib.metadata import version as package_version
from os import environ
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sphinx.application import Sphinx

# the local extension: the check of the links to the site
sys.path.insert(0, str(Path(__file__).parent / "_ext"))

project = "ComposeUI HPC"
author = "El Hadi Moussi"
project_copyright = f"%Y, {author}"
release = package_version("composeui-hpc")
version = release

# The site holds two versions: `main` at its root, and the latest release under `stable/`.
# `make docs_release` builds the release with this file, not with the release's own.
_DOCS_REF = environ.get("COMPOSEUI_HPC_DOCS_REF", "main")
_SITE_ROOT = "https://ehmoussi.github.io/composeui-hpc/"

extensions = [
    "myst_parser",
    "sphinx.ext.autodoc",
    "sphinx.ext.intersphinx",
    "sphinx.ext.viewcode",
    "sphinx_sitemap",
]
# a release keeps the links of its day
if _DOCS_REF == "main":
    extensions.append("sitelinks")

source_suffix = {".md": "markdown"}
exclude_patterns = ["_build", "_site"]

# the guides link to their sections as `#core-concepts`, as GitHub does
myst_heading_anchors = 3

autodoc_default_options = {
    "members": True,
    "undoc-members": True,
    "show-inheritance": True,
    "member-order": "bysource",
}
autodoc_typehints = "description"
autodoc_class_signature = "separated"

intersphinx_mapping = {"python": ("https://docs.python.org/3", None)}

html_theme = "furo"
html_static_path = ["_static"]
templates_path = ["_templates"]
# copied as it is to the site's root: llms.txt, for language models (https://llmstxt.org), and the
# skill that users install for their coding agents (skills/composeui-hpc/SKILL.md). Both describe
# `main`, so stable/ has neither
html_extra_path = ["_site"] if _DOCS_REF == "main" else []
# images.js opens each image in a popup that changes its size, on a click
# (images.js and its style are those of ComposeUI's docs: change them there first)
html_js_files = ["images.js", "versions.js"]
html_css_files = ["images.css", "github.css", "versions.css"]
html_favicon = "_static/composeui-icon.svg"
html_sidebars = {
    "**": [
        "sidebar/brand.html",
        "sidebar/github.html",
        "sidebar/versions.html",
        "sidebar/search.html",
        "sidebar/scroll-start.html",
        "sidebar/navigation.html",
        "sidebar/ethical-ads.html",
        "sidebar/scroll-end.html",
        "sidebar/variant-selector.html",
    ],
}
# the logos already hold the name, so the sidebar doesn't repeat it under them; the colors are
# those of ComposeUI's site
html_theme_options = {
    "light_logo": "composeui-hpc-logo-light.svg",
    "dark_logo": "composeui-hpc-logo-dark.svg",
    "sidebar_hide_name": True,
    "light_css_variables": {"color-brand-primary": "#141615", "color-brand-content": "#2f5f8a"},
    "dark_css_variables": {"color-brand-primary": "#f1f3f0", "color-brand-content": "#86aad6"},
}
# short enough for the header of a phone, which shows it on two lines
# the pages of v0.2.0, which has no SLURM, take this file too: remove its case once it isn't the
# latest release
_PLACES = "SSH" if _DOCS_REF == "v0.2.0" else "SSH or SLURM"
html_title = f"ComposeUI HPC: long runs over {_PLACES} ({_DOCS_REF})"
html_baseurl = _SITE_ROOT + ("" if _DOCS_REF == "main" else "stable/")
sitemap_url_scheme = "{link}"
# Sphinx asks the search engines to leave out its search page
sitemap_excludes = ["search.html"]

# The guides link to the repository's files (`../ROADMAP.md`, `../examples/solver.py`), which
# the site does not hold: those links go to the files in the repository.
REPOSITORY_URL = environ.get(
    "COMPOSEUI_HPC_REPOSITORY_URL", "https://github.com/ehmoussi/composeui-hpc"
)
html_context = {
    "repository_url": REPOSITORY_URL,
    "docs_ref": _DOCS_REF,
    "docs_latest_tag": environ.get("COMPOSEUI_HPC_DOCS_LATEST_TAG", ""),
}
_RELATIVE_LINK = re.compile(r"\]\((\.\./[^)\s]*)\)")


def _link_repository_files(_app: Sphinx, docname: str, source: list[str]) -> None:
    def replace(match: re.Match[str]) -> str:
        path = posixpath.normpath(posixpath.join("docs", posixpath.dirname(docname), match[1]))
        if path.startswith("docs/"):
            return match[0]
        return f"]({REPOSITORY_URL}/blob/{_DOCS_REF}/{path})"

    source[0] = _RELATIVE_LINK.sub(replace, source[0])


# proves to Google Search Console who owns the site: it reads the home page
_GOOGLE_SITE_VERIFICATION = (
    '<meta name="google-site-verification" content="0MoGkjpMyCBgk-B3bGTadusOhKy6XVJNqYBvi3MVI9k" />'
)


def _add_site_verification(
    _app: Sphinx, pagename: str, _template: str, context: dict[str, Any], _doctree: object
) -> None:
    if pagename == "index":
        context["metatags"] = context.get("metatags", "") + _GOOGLE_SITE_VERIFICATION + "\n"


def setup(app: Sphinx) -> None:
    """Connect the rewrite of the links to the repository's files, and Google's tag."""
    app.connect("source-read", _link_repository_files)
    app.connect("html-page-context", _add_site_verification)

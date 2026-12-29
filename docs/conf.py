"""Sphinx configuration of the ComposeUI HPC documentation (`make docs`)."""

from __future__ import annotations

import posixpath
import re
from importlib.metadata import version as package_version
from os import environ
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sphinx.application import Sphinx

project = "ComposeUI HPC"
author = "El Hadi Moussi"
project_copyright = f"%Y, {author}"
release = package_version("composeui-hpc")
version = release

extensions = [
    "myst_parser",
    "sphinx.ext.autodoc",
    "sphinx.ext.intersphinx",
    "sphinx.ext.viewcode",
]

source_suffix = {".md": "markdown"}
exclude_patterns = ["_build"]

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
# each image opens at its own size in a popup, on a click
html_js_files = ["images.js"]
html_css_files = ["images.css", "github.css"]
html_favicon = "_static/composeui-icon.svg"
html_sidebars = {
    "**": [
        "sidebar/brand.html",
        "sidebar/github.html",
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
html_title = "ComposeUI HPC: send long computations to a server, and get the results back later"

# The guides link to the repository's files (`../ROADMAP.md`, `../examples/solver.py`), which
# the site does not hold: those links go to the files in the repository.
_DOCS_REF = environ.get("COMPOSEUI_HPC_DOCS_REF", "main")
REPOSITORY_URL = environ.get(
    "COMPOSEUI_HPC_REPOSITORY_URL", "https://github.com/ehmoussi/composeui-hpc"
)
html_context = {"repository_url": REPOSITORY_URL}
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

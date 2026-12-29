"""The built site: the pages of ``main``, and those of the latest release under ``stable/``.

``make docs docs_release`` builds both. Then ``COMPOSEUI_HPC_DOCS_SITE`` names their folder, from
the repository's root: without it, the tests that read the site skip.
"""

from __future__ import annotations

import importlib
import sys
from html.parser import HTMLParser
from os import environ
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

import pytest
from typing_extensions import override

ROOT = Path(__file__).resolve().parent.parent
SITE_URL = "https://ehmoussi.github.io/composeui-hpc/"

built = pytest.mark.skipif(
    "COMPOSEUI_HPC_DOCS_SITE" not in environ,
    reason="set COMPOSEUI_HPC_DOCS_SITE to the folder of the built site",
)
each_version = pytest.mark.parametrize("version", ["", "stable"])


class _Page(HTMLParser):
    """What a page loads, the choices of its version menu, and whether it refuses indexing."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.folder = path.parent
        self.loaded: list[str] = []
        self.versions: list[str] = []
        self.selected: list[str] = []
        self.verified = False
        self.noindex = False
        self.feed(path.read_text(encoding="utf-8"))

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        if tag == "link" and {"stylesheet", "icon"} & {*attributes.get("rel", "").split()}:
            self.loaded.append(attributes["href"])
        elif tag in {"script", "img"} and "src" in attributes:
            self.loaded.append(attributes["src"])
        elif tag == "option":
            self.versions.append(attributes["value"])
            if "selected" in attributes:
                self.selected.append(attributes["value"])
        elif tag == "meta" and attributes.get("name") == "robots":
            self.noindex = "noindex" in attributes["content"]
        elif tag == "meta" and attributes.get("name") == "google-site-verification":
            self.verified = True

    def target(self, link: str) -> Path:
        return (self.folder / unquote(urlsplit(link).path)).resolve()


@pytest.fixture
def site() -> Path:
    """Give the folder of the built site."""
    return (ROOT / environ["COMPOSEUI_HPC_DOCS_SITE"]).resolve()


@built
@each_version
def test_a_page_finds_its_styles_its_scripts_and_its_images(site: Path, version: str) -> None:
    """The home page of each version finds the files that it loads, the logos included."""
    page = _Page(site / version / "index.html")
    local = [link for link in page.loaded if not urlsplit(link).netloc]
    assert any("composeui-hpc-logo-dark.svg" in link for link in local)
    assert [link for link in local if not page.target(link).is_file()] == []


@built
@each_version
@pytest.mark.parametrize("name", ["index.html", "user-guide/runs.html"])
def test_the_version_menu_leads_to_both_versions(site: Path, version: str, name: str) -> None:
    """The menu of a page, in a folder or not, opens each version, and shows the page's own."""
    page = _Page(site / version / name)
    homes = [site / "index.html", site / "stable" / "index.html"]
    assert [page.target(link) for link in page.versions] == homes
    assert [page.target(link) for link in page.selected] == [site / version / "index.html"]


@built
def test_google_finds_its_tag_on_the_home_page(site: Path) -> None:
    """Google Search Console reads the tag that proves who owns the site."""
    assert _Page(site / "index.html").verified


@built
def test_the_sitemap_lists_the_indexed_pages_of_both_versions(site: Path) -> None:
    """The sitemap has each page of both versions once, without the search page."""
    tree = ET.parse(site / "sitemap.xml")  # noqa: S314 (a local build)
    locations = [
        element.text or ""
        for element in tree.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")
    ]
    indexed = [page for page in site.rglob("*.html") if not _Page(page).noindex]
    addresses = [SITE_URL + page.relative_to(site).as_posix() for page in indexed]
    assert f"{SITE_URL}stable/index.html" in addresses
    assert sorted(locations) == sorted(addresses)


def test_a_link_to_the_site_without_a_target_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The build names each link to the site whose page or anchor doesn't exist."""
    pytest.importorskip("sphinx")
    monkeypatch.setattr(sys, "path", [str(ROOT / "docs" / "_ext"), *sys.path])
    sitelinks = importlib.import_module("sitelinks")
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<h1>Home</h1>", encoding="utf-8")
    (site / "runs.html").write_text('<h2 id="start">Start</h2>', encoding="utf-8")
    (tmp_path / "docs" / "_site").mkdir(parents=True)
    (tmp_path / "docs" / "_site" / "llms.txt").write_text("", encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text("", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        f"See <{SITE_URL}>, or {SITE_URL}runs.html.\n[a]({SITE_URL}stable/runs.html#start)\n"
        f"[b]({SITE_URL}runs.html#stop)\n",
        encoding="utf-8",
    )
    (tmp_path / "docs" / "guide.md").write_text(f"[c]({SITE_URL}gone.html)\n", encoding="utf-8")

    assert sitelinks.broken_links(tmp_path, site) == [
        "README.md:3: runs.html#stop: no such anchor",
        "docs/guide.md:1: gone.html: no such page",
    ]

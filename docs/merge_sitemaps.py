"""Add the pages of the latest release to the sitemap of the site's root (`make docs_release`).

Google is given one sitemap, at the root. Each of the two builds writes only its own pages.
"""

from __future__ import annotations

import sys
from pathlib import Path
from xml.etree import ElementTree as ET

NAMESPACE = "http://www.sitemaps.org/schemas/sitemap/0.9"


def merge(site: Path) -> None:
    """Add the entries of `site`/stable/sitemap.xml to `site`/sitemap.xml, each once."""
    ET.register_namespace("", NAMESPACE)
    root = ET.parse(site / "sitemap.xml")  # noqa: S314 (a file that the build has just written)
    stable = ET.parse(site / "stable" / "sitemap.xml")  # noqa: S314 (the same)
    loc = f"{{{NAMESPACE}}}loc"
    known = {entry.findtext(loc) for entry in root.getroot()}
    for entry in stable.getroot():
        if entry.findtext(loc) not in known:
            root.getroot().append(entry)
    root.write(site / "sitemap.xml", encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    merge(Path(sys.argv[1]))

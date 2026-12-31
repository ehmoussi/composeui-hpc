"""The rules for the agents that work on this repository: ``AGENTS.md`` and ``.agents/skills/``.

An agent reads ``AGENTS.md`` whole in each session, and a skill once it loads it. The build of
the documentation checks the links of the site's pages only.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTS = ROOT / "AGENTS.md"
PAGES = sorted((ROOT / ".agents" / "skills").glob("**/*.md"))
SKILLS = [page for page in PAGES if page.name == "SKILL.md"]

# in characters
AGENTS_MAX_LENGTH = 21_000
SKILL_MAX_LENGTH = 20_000


def _without_fences(page: Path) -> str:
    """Give a page's text without its blocks of code, whose lines are no heading and no link."""
    text = page.read_text(encoding="utf-8")
    return re.sub(r"^ *(```|~~~)[^`\n]*\n.*?^ *\1 *$", "", text, flags=re.MULTILINE | re.DOTALL)


def _links(page: Path) -> list[tuple[str, str]]:
    """Give the file and the anchor of each link of a page to this repository."""
    # a code span can go on after the end of a line, not after the end of a paragraph
    text = re.sub(r"`(?:[^`\n]|\n(?!\s*\n))*`", "", _without_fences(page))
    links = re.finditer(r"\]\((?!https?:)([^)#\s]*)(?:#([^)\s]+))?(?:\s[^)]*)?\)", text)
    return [(link[1], link[2] or "") for link in links]


def _anchors(page: Path) -> set[str]:
    """Give the anchors that GitHub makes from a page's headings."""
    headings = re.findall(r"^#{1,6} (.+)$", _without_fences(page), re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


def test_agents_md_stays_short() -> None:
    """``AGENTS.md`` holds what most tasks need: each session reads it whole."""
    length = len(AGENTS.read_text(encoding="utf-8"))
    assert length <= AGENTS_MAX_LENGTH, (
        "move a rule that few tasks need to the skill of its subject"
    )


def test_each_skill_stays_short() -> None:
    """A skill holds what each of its tasks needs, and links the rest."""
    lengths = {page.parent.name: len(page.read_text(encoding="utf-8")) for page in SKILLS}
    long = {name: length for name, length in lengths.items() if length > SKILL_MAX_LENGTH}
    assert not long, "move a long table, or a part that few tasks need, to a file beside SKILL.md"


def test_agents_md_says_when_to_load_each_skill() -> None:
    """The table names each skill: one that it leaves out holds rules that nobody may read."""
    text = AGENTS.read_text(encoding="utf-8")
    table = text[text.index("\n## Skills\n") : text.index("\n## Architecture rules\n")]
    named = re.findall(r"^\| \w.* \| `([\w-]+)` \|$", table, re.MULTILINE)
    assert sorted(named) == sorted(page.parent.name for page in SKILLS)


def test_an_agent_can_load_each_skill() -> None:
    """The header of a skill has its folder's name, and says when to use it."""
    for page in SKILLS:
        header = r'---\nname: (.+)\ndescription: "[^"\n]+"\n---\n'
        found = re.match(header, page.read_text(encoding="utf-8"))
        assert found is not None, page.parent.name
        assert found[1] == page.parent.name


def test_each_link_leads_somewhere() -> None:
    """A link of the instructions gives a file that exists, and a heading of this file."""
    broken: list[str] = []
    for page in [AGENTS, *PAGES]:
        for file, anchor in _links(page):
            target = page.parent / file if file else page
            if not target.is_file() or (anchor and anchor not in _anchors(target)):
                broken.append(f"{page.relative_to(ROOT).as_posix()}: {file}#{anchor}")
    assert broken == []


def test_each_file_beside_a_skill_is_linked_from_it() -> None:
    """An agent loads ``SKILL.md`` alone: it finds the files beside it by their links."""
    for page in SKILLS:
        linked = {(page.parent / file).resolve() for file, _ in _links(page)}
        beside = {other.resolve() for other in page.parent.glob("**/*.md")} - {page.resolve()}
        assert beside - linked == set()

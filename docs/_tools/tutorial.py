"""Tutorial metadata and anchored glossary definitions."""

import re
from html import escape
from pathlib import Path
from typing import Any


def open_parts(source: str) -> str:
    """Show the pages of both parts in one list instead of folding each part."""
    start = re.compile(
        r'<li class="md-nav__item([^"]*) md-nav__item--nested">(?:(?!</?li|<nav).)*'
        r'<nav class="md-nav" data-md-level="2"[^>]*>\s*<label class="md-nav__title"'
        r"(?:(?!</label>).)*?</span>\s*(Part [^<]*?)\s*</label>",
        re.DOTALL,
    )
    while match := start.search(source):
        depth = 1
        for tag in re.finditer(r"<nav\b|</nav>", source[match.end() :]):
            depth += 1 if tag[0] != "</nav>" else -1
            if not depth:
                break
        else:
            raise ValueError("a tutorial part does not end")
        end = match.end() + tag.start()
        source = (
            f'{source[: match.start()]}<li class="md-nav__item{match[1]} awere-nav-group">'
            f'<div class="awere-nav-title">{match[2]}</div>'
            f"{source[match.end() : end]}{source[end + len('</nav>') :]}"
        )
    return source


def first_mentions(docs: Path, config: Path) -> dict[str, str]:
    """The tutorial page, in reading order, whose first mention of a term needs a hint.

    A term in bold is explained by the sentence around it, so it has none.
    """
    first: dict[str, str] = {}
    for page in re.findall(r": (tutorial/[\w-]+)\.md$", config.read_text(), re.M):
        for bold, key in re.findall(
            r"(\*\*)?\[[^\[\]]+\]\([./]*guide/glossary\.md#([\w-]+)",
            (docs / f"{page}.md").read_text(),
        ):
            first.setdefault(key, "" if bold else page.removesuffix("/index"))
    return first


def steps(source: str, page: str, config: str) -> str:
    """End a tutorial page with links to the steps before and after it."""
    found = re.findall(
        r"^ +- (?:'([^']+)'|([^:\n]+)): tutorial/([\w-]+)\.md$", config, re.M
    )
    order = [(quoted or plain, name) for quoted, plain, name in found]
    here = [name for _, name in order].index(page)
    links = ""
    for place, rel, label in (
        (here - 1, "prev", "Previous"),
        (here + 1, "next", "Next"),
    ):
        if 0 <= place < len(order):
            title, name = order[place]
            href = f"{name}.md"
            links += (
                f'<a href="{href}" rel="{rel}"><span>{label}</span>{escape(title)}</a>'
            )
    nav = f'<nav class="awere-steps" aria-label="Tutorial steps">{links}</nav>'
    return f"{source.rstrip()}\n\n{nav}\n"


def annotate(
    source: str, terms: dict[str, str], page: str, first: dict[str, str]
) -> str:
    """Mark glossary links, and show the definition where `first` asks for it."""
    explained: set[str] = set()

    def link(match: re.Match[str]) -> str:
        key = match[1]
        if key not in terms:
            raise ValueError(f"{page}: no glossary entry for {key}")
        description = "Opens in a new tab."
        if first.get(key) == page and key not in explained:
            explained.add(key)
            description = f"{escape(terms[key])} {description}"
        return (
            match[0][:-1] + ' class="awere-term" target="_blank" rel="noopener"'
            f' aria-description="{description}">'
        )

    return re.sub(r'<a href="(?:\.\.?/)*(?:guide/)?glossary/#([^"]+)">', link, source)


def results(source: str, output: Path) -> str:
    """Replace expected results with transcripts once a host session has run."""

    def recorded(match: re.Match[str]) -> str:
        path = output / f"{match[1]}.txt"
        if path.is_file():
            return f'```text\n--8<-- "docs/_snippets/out/{path.name}"\n```'
        return f'<p class="awere-expected">Expected result · {escape(match[2])}</p>'

    return re.sub(r"<!-- result ([\w-]+) -->\n([^\n]+)", recorded, source)


def introduction(source: str, metadata: dict[str, Any], page: Path) -> str:
    if page.stem == "index":
        return source
    minutes = metadata.get("minutes")
    prerequisite = metadata.get("prerequisite")
    download = metadata.get("download")
    if (
        type(minutes) is not int
        or minutes < 1
        or not isinstance(prerequisite, str)
        or not re.fullmatch(r"none|start|\d+\.\d+", prerequisite)
        or not isinstance(download, str)
        or not download
    ):
        raise ValueError(f"{page}: supply minutes, prerequisite and download")
    details = [f"About {minutes} minutes"]
    if prerequisite == "start":
        details.append("after Before you start")
    elif prerequisite != "none":
        details.append(f"after step {prerequisite}")
    if download != "none":
        details.append(escape(download))
    line = '<p class="awere-reading">' + " · ".join(details) + "</p>"
    return re.sub(r"^# .*", lambda m: m[0] + "\n\n" + line, source, count=1, flags=re.M)

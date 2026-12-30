"""Check links in rendered article bodies, including snippets and API docs."""

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

CONCEPTS = {
    "guide",
    "guide/components",
    "guide/components/dynamic-instances",
    "guide/time",
    "guide/state",
    "guide/projects",
    "guide/projects/lock",
    "guide/runs",
    "guide/runs/failures",
    "guide/evidence",
    "guide/sandbox",
    "guide/reproducibility",
    "guide/testing",
    "guide/migrate",
}


def layer(page: str) -> str:
    root = page.partition("/")[0]
    if root in {"reference", "spec"}:
        return "Reference"
    if root == "guide":
        return "Guide"
    return "Tutorial"


class ArticleLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a" and (href := dict(attrs).get("href")):
            self.links.append(href)


def check_links(page: str, article: str) -> None:
    source = layer(page)
    # Only the single-link paragraph immediately after the title qualifies.
    background = re.match(
        r'\s*<p>Background: <a href="([^"]+)">[^<>\n]+</a></p>',
        article.partition("</h1>")[2],
    )
    parser = ArticleLinks()
    parser.feed(article)
    base = f"https://awere.dev/{page}".rstrip("/") + "/"
    for href in parser.links:
        url = urlsplit(urljoin(base, href))
        if url.hostname != "awere.dev" or url.scheme not in {"http", "https"}:
            continue
        target = unquote(url.path).strip("/").removesuffix(".md")
        target = target.removesuffix("/index.html").removesuffix("/index")
        target = re.sub(r"^(?:latest|\d+\.\d+)(?:/|$)", "", target)
        if target.partition("/")[0] not in {
            "",
            "index.html",
            "index",
            "examples",
            "tutorial",
            "guide",
            "reference",
            "spec",
        }:
            continue  # Local assets and downloads.
        dest = layer(target)
        if source == dest or (source, dest) in {
            ("Tutorial", "Guide"),
            ("Guide", "Reference"),
        }:
            continue
        if source == "Reference" and dest == "Guide":
            if background and href == background[1] and target in CONCEPTS:
                background = None
                continue
            rule = "Reference may link to Guide only once, as Background immediately below the title, to a concept page"
        elif source == "Tutorial":
            rule = "Tutorial must reach Reference through Guide"
        else:
            rule = f"{source} must not link up to Tutorial"
        raise ValueError(f"{page or 'index'} -> {target or 'index'} ({href}): {rule}")


def check_targets(site: Path) -> None:
    """Resolve rendered links as a browser would on a versioned site."""
    problems = []
    for path in site.rglob("index.html"):
        page = path.parent.relative_to(site).as_posix()
        base = urljoin("https://awere.dev/latest/", path.relative_to(site).as_posix())
        parser = ArticleLinks()
        parser.feed(path.read_text(encoding="utf-8"))
        for href in set(parser.links):
            url = urlsplit(urljoin(base, href))
            if url.hostname != "awere.dev" or url.scheme not in {"https", "http"}:
                continue
            target = unquote(url.path)
            if target in {"/", "/versions.json"}:
                continue
            relative = target.removeprefix("/latest/")
            if (
                target.startswith("/latest/")
                and not relative.startswith("/")
                and ".." not in Path(relative).parts
            ):
                file = site / relative
                if file.is_file() or (file / "index.html").is_file():
                    continue
            problems.append(f"{page} -> {href} ({target})")
    if problems:
        raise ValueError("Broken site links:\n" + "\n".join(sorted(problems)))

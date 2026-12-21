"""Compare the published specification with CommonMark plus GitHub tables."""

import sys
from html.parser import HTMLParser
from pathlib import Path

from markdown_it import MarkdownIt  # ty: ignore[unresolved-import]  # isolated uv tool


class Outline(HTMLParser):
    """Keep list boundaries, actual numbering and blocks inside each item."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []
        self.counters: list[int] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in ("ol", "ul"):
            self.counters.append(int(attributes.get("start") or 1))
        if tag == "li":
            number = int(attributes.get("value") or self.counters[-1])
            self.events.append(f"li {number}")
            self.counters[-1] = number + 1
        elif tag in ("ol", "ul", "table", "blockquote", "pre"):
            self.events.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("ol", "ul"):
            self.counters.pop()
        if tag in ("ol", "ul", "li", "table", "blockquote", "pre"):
            self.events.append("/" + tag)


def outline(text: str) -> list[str]:
    parser = Outline()
    parser.feed(text)
    parser.close()
    return parser.events


def check(site: Path) -> None:
    parser = MarkdownIt("commonmark").enable("table")
    root = Path("spec")
    for path in sorted(root.rglob("*.md")):
        folder = site / "spec" / path.parent.relative_to(root)
        if path.stem != "README":
            folder /= path.stem
        html = (folder / "index.html").read_text().split("<article ", 1)[1]
        actual = outline(html.split("</article>", 1)[0])
        expected = outline(parser.render(path.read_text()))
        if expected != actual:
            for index in range(max(len(actual), len(expected))):
                a, b = expected[index : index + 1], actual[index : index + 1]
                if a != b:
                    raise AssertionError(
                        f"{path} block {index}: CommonMark {a}, site {b}"
                    )


if __name__ == "__main__":
    check(Path(sys.argv[1]))

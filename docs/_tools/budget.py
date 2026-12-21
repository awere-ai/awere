"""Warn when rendered Tutorial or Guide pages exceed their budgets."""

from __future__ import annotations

import argparse
import re
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path

if __package__:
    from .layers import CONCEPTS
else:
    from layers import CONCEPTS

BUDGETS = {"tutorial": (1400, 40), "guide": (700, 40)}
ARTICLE = '<article class="md-content__inner md-typeset"'


class ArticleBudget(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.prose: list[str] = []
        self.blocks: list[int] = []
        self.code: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "pre":
            self.code = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "pre" and self.code is not None:
            self.blocks.append(len("".join(self.code).strip("\n").splitlines()))
            self.code = None

    def handle_data(self, data: str) -> None:
        if self.code is None:
            self.prose.append(data)
        else:
            self.code.append(data)


def warnings(site: Path) -> Iterator[str]:
    for path in sorted(site.rglob("index.html")):
        location = path.parent.relative_to(site).as_posix()
        limits = BUDGETS.get(location.split("/")[0])
        if location in CONCEPTS:
            limits = (1000, 10)
        if limits is None:
            continue
        source = path.read_text(encoding="utf-8")
        _, marker, article = source.partition(ARTICLE)
        if not marker:
            continue
        count = ArticleBudget()
        count.feed(article.split(">", 1)[1].split("</article>", 1)[0])
        words = len(re.findall(r"\b[\w’'-]+\b", " ".join(count.prose)))
        word_limit, line_limit = limits
        if words > word_limit:
            yield f"{location}: {words} prose words (limit {word_limit})"
        for index, lines in enumerate(count.blocks, 1):
            if lines > line_limit:
                yield f"{location}: code block {index} has {lines} lines (limit {line_limit})"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path, help="Rendered site directory")
    for message in warnings(parser.parse_args().site):
        print(f"Documentation budget: {message}")


if __name__ == "__main__":
    main()

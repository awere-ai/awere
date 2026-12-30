"""Build the current documentation with Zensical in a temporary project."""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from mkdocs.utils import is_markdown_file
from mkdocs.utils.meta import get_data
from yaml import safe_load

if __package__:
    from .blocks import (
        TURN_AGENT_INCLUDE,
        blocks,
        highlighted_edits,
        highlighted_outputs,
        inline_options,
        load_edit_lines,
        turn_agent_snippet,
    )
    from .glossary import (
        GLOSSARY,
        definitions,
        link_to_terms,
        read_glossary,
        stage_glossary,
    )
    from .layers import check_links, check_targets
    from .output_colours import coloured_outputs
    from .scenes import catalogue
    from .tutorial import (
        annotate,
        first_mentions,
        introduction,
        open_parts,
        results,
        steps,
    )
else:
    from blocks import (
        TURN_AGENT_INCLUDE,
        blocks,
        highlighted_edits,
        highlighted_outputs,
        inline_options,
        load_edit_lines,
        turn_agent_snippet,
    )
    from glossary import (
        GLOSSARY,
        definitions,
        link_to_terms,
        read_glossary,
        stage_glossary,
    )
    from layers import check_links, check_targets
    from output_colours import coloured_outputs
    from scenes import catalogue
    from tutorial import (
        annotate,
        first_mentions,
        introduction,
        open_parts,
        results,
        steps,
    )

ROOT = Path(__file__).resolve().parents[2]
TOOLS = Path(__file__).resolve().parent
ARTICLE = '<article class="md-content__inner md-typeset"'
SPEC_DESCRIPTION = "Use the AWERE contracts and test vectors to implement a host, SDK or independent verifier."


def index_with_pagefind(
    site: Path,
    coloured: dict[str, str],
    archive_media_types: dict[str, str],
    glossary_pages: dict[str, str],
    terms: dict[str, str],
) -> None:
    first = first_mentions(ROOT / "docs", ROOT / "mkdocs.yml")

    def archive_link(match: re.Match[str]) -> str:
        target = urlsplit(html.unescape(match[1]))
        media_type = archive_media_types.get(Path(target.path).suffix)
        if target.scheme or target.netloc or media_type is None:
            return match[0]
        return f'{match[0]} type="{html.escape(media_type)}"'

    for path in site.rglob("*.html"):
        if path.name == "404.html":
            continue
        source = path.read_text(encoding="utf-8")
        if ARTICLE not in source:
            continue
        article = source.split(ARTICLE, 1)[1].split(">", 1)[1].split("</article>", 1)[0]
        page = path.parent.relative_to(site).as_posix()
        check_links("" if page == "." else page, article)
        source = highlighted_outputs(source, coloured)
        source = re.sub(r'<a href="([^"]+)"', archive_link, source)
        source = annotate(highlighted_edits(open_parts(source)), terms, page, first)
        source = link_to_terms(source, terms, page)
        source = inline_options(source)
        if page == GLOSSARY:
            path.write_text(source, encoding="utf-8")
            continue
        parents = path.relative_to(site).parent.parts
        section = parents[0] if parents else "home"
        attributes = (
            ' data-pagefind-body data-pagefind-meta="section[data-section]"'
            f' data-section="{html.escape(section)}"'
        )
        if section == "spec":
            attributes += ' data-pagefind-weight="0.3"'
        if page in glossary_pages:
            title = html.escape(glossary_pages[page].lower())
            attributes += f' data-pagefind-filter="glossary-term:{title}"'
        path.write_text(
            source.replace(ARTICLE, ARTICLE + attributes, 1), encoding="utf-8"
        )
    check_targets(site)
    subprocess.run((sys.executable, "-m", "pagefind", "--site", str(site)), check=True)


def build(destination: Path, *, site_url: str | None) -> None:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    with TemporaryDirectory(prefix="awere-zensical-") as directory:
        stage = Path(directory)
        for source, target in (
            ("docs", "docs"),
            ("spec", "docs/spec"),
            ("packages/awere-sdk/src", "packages/awere-sdk/src"),
        ):
            shutil.copytree(
                ROOT / source,
                stage / target,
                ignore=shutil.ignore_patterns("__pycache__"),
            )

        docs = stage / "docs"
        (stage / TURN_AGENT_INCLUDE).write_text(
            turn_agent_snippet(stage), encoding="utf-8"
        )
        config = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
        entries = read_glossary(docs / f"{GLOSSARY}.md")
        glossary_pages = stage_glossary(docs, entries)
        examples = catalogue(docs / "assets/explorer")
        output = docs / "_snippets/out"
        edit_lines = load_edit_lines(output)
        coloured = coloured_outputs(output)
        # Remove drafts before Zensical generates pages, search inputs and the sitemap.
        for page in docs.rglob("*"):
            if page.is_file() and is_markdown_file(page.name):
                source = page.read_text(encoding="utf-8")
                _, metadata = get_data(source)
                if "draft" in metadata:
                    page.unlink()
                else:
                    if page == docs / "spec/README.md":
                        # GitHub would show front matter in the source as a table.
                        source = f"---\nseo_title: AWERE specification\ndescription: {SPEC_DESCRIPTION}\n---\n\n{source}"
                    if page.parent == docs / "spec":
                        # The staged chapters sit beside reference/ under docs/.
                        source = source.replace(
                            "](../docs/reference/", "](../reference/"
                        )
                    if page.parent == docs / "tutorial":
                        source = introduction(source, metadata, page)
                        source = steps(source, page.stem, config)
                        source = results(source, output)
                    source = blocks(
                        source, page.relative_to(docs), stage, edit_lines, coloured
                    )
                    page.write_text(source, encoding="utf-8")

        shutil.copytree(ROOT / "docs/_theme/overrides", stage / "overrides")
        # The logo is part of each page, so it cannot arrive after the text.
        shutil.copy(
            ROOT / "docs/_theme/brand/awere-horizontal-reverse.svg",
            stage / "overrides/partials/logo.html",
        )
        if site_url is not None:
            config = config.replace(
                "site_url: https://awere.dev/", f"site_url: {json.dumps(site_url)}"
            )
        (stage / "mkdocs.yml").write_text(config, encoding="utf-8")
        subprocess.run(
            (
                sys.executable,
                "-m",
                "zensical",
                "build",
                "-f",
                "mkdocs.yml",
                "--strict",
            ),
            cwd=stage,
            check=True,
        )

        site = stage / "site"
        # Keep the SVG, JSON and shell commands out of Markdown's list
        # and code parsers. Both pages ship with real, accessible stills.
        for page, root in (("index.html", ""), ("examples/index.html", "../")):
            page = site / page
            source = page.read_text()
            source = source.replace(
                '<div id="example-catalogue"></div>',
                examples.replace('<a href="', f'<a href="{root}'),
            )
            if 'class="study-player"' not in source:
                raise ValueError(f"{page}: missing explorer")
            page.write_text(source)
        # Zensical emits an empty search.json even with native search disabled.
        (site / "search.json").unlink(missing_ok=True)
        # The staged spec lives under docs/, but its edit links target the source tree.
        for path in (site / "spec").rglob("index.html"):
            source = path.read_text(encoding="utf-8")
            path.write_text(
                source.replace("/edit/main/docs/spec/", "/edit/main/spec/"),
                encoding="utf-8",
            )
        subprocess.run(
            (sys.executable, str(TOOLS / "budget.py"), str(site)), check=True
        )
        index_with_pagefind(
            site,
            coloured,
            safe_load(config)["extra"]["archive_media_types"],
            glossary_pages,
            definitions(entries),
        )
        shutil.copytree(site, destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--site-dir", required=True, type=Path, help="New output directory"
    )
    parser.add_argument(
        "--site-url", help="Canonical URL, including any version prefix"
    )
    args = parser.parse_args()
    build(args.site_dir, site_url=args.site_url)


if __name__ == "__main__":
    main()

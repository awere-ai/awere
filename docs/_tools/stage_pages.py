"""Assemble the GitHub Pages artifact for a stable documentation series."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import struct
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

SERIES = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SITE_URL = "https://awere.dev/"
LATEST_URL = f"{SITE_URL}latest/"
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
CANONICAL = re.compile(r'<link rel="canonical" href="[^"]+">')
NOINDEX = '<meta name="robots" content="noindex">'

PAGE_STYLE = """\
<style>
  html {
    background: #fbfaf8;
    background: color-mix(in srgb, #f6f4ef 45%, white);
    color: #12151c;
    font-family: system-ui, sans-serif;
  }
  a { color: #0b6da6; }
  @media (prefers-color-scheme: dark) {
    html { background: #12151c; color: #f6f4ef; }
    a { color: #5bc2e7; }
  }
</style>
"""


def _page(title: str, body: str, *, extra_head: str = "") -> str:
    return f"""\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="darkreader-lock">
<title>{title}</title>
{PAGE_STYLE}{extra_head}</head>
<body>
{body}
</body>
</html>
"""


def series_key(version: str) -> tuple[int, int]:
    match = SERIES.fullmatch(version)
    if match is None:
        raise ValueError(f"expected a stable series like 0.9, got {version!r}")
    return int(match[1]), int(match[2])


def _write_sitemap(path: Path, group: str, entry: str, urls: list[str]) -> None:
    locations = "\n".join(
        f"  <{entry}><loc>{escape(url)}</loc></{entry}>" for url in urls
    )
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<{group} xmlns="{SITEMAP_NS}">\n{locations}\n</{group}>\n',
        encoding="utf-8",
    )


def _stage_crawl_metadata(pages: Path, series: list[str], newest: str) -> None:
    latest = pages / "latest"
    latest_urls = []
    for mount in ["latest", *series]:
        directory = pages / mount
        missing = directory / "404.html"
        if missing.is_file():
            source = missing.read_text(encoding="utf-8")
            if mount == "latest":
                # Zensical emits root-relative assets and navigation for 404 pages.
                source = source.replace(f'"/{newest}/', '"/latest/').replace(
                    f'"/{newest}"', '"/latest"'
                )
            if NOINDEX not in source:
                source = source.replace("</head>", f"{NOINDEX}\n</head>", 1)
            missing.write_text(source, encoding="utf-8")

        for path in directory.rglob("*.html"):
            if path == missing:
                continue
            source = path.read_text(encoding="utf-8")
            head, end, body = source.partition("</head>")
            if not end or CANONICAL.search(head) is None:
                continue
            relative = path.relative_to(directory)
            slug = relative.as_posix()
            if relative.name == "index.html":
                slug = slug.removesuffix("index.html")
            canonical_mount = "latest" if (latest / relative).is_file() else mount
            url = f"{SITE_URL}{canonical_mount}/{quote(slug)}"
            if not slug and canonical_mount == "latest":
                url = SITE_URL
                if 'property="og:url"' not in head:
                    head += f'<meta property="og:url" content="{SITE_URL}">\n'
            head = CANONICAL.sub(
                f'<link rel="canonical" href="{escape(url)}">', head, count=1
            )
            updated = head + end + body
            if updated != source:
                path.write_text(updated, encoding="utf-8")
            if mount == "latest":
                latest_urls.append(url)

    # The version selector still needs each series' sitemap for page-to-page switches.
    _write_sitemap(latest / "sitemap.xml", "urlset", "url", sorted(latest_urls))
    _write_sitemap(
        pages / "sitemap.xml", "sitemapindex", "sitemap", [f"{LATEST_URL}sitemap.xml"]
    )
    (pages / "robots.txt").write_text(
        f"User-agent: *\nDisallow:\nSitemap: {SITE_URL}sitemap.xml\n", encoding="utf-8"
    )


def stage_pages(previous: Path | None, site: Path, output: Path, version: str) -> None:
    version, _, patch_text = version.rpartition(".")
    series_key(version)
    if not re.fullmatch(r"0|[1-9][0-9]*", patch_text):
        raise ValueError("expected a stable patch release")
    patch = int(patch_text)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    if any(
        output.resolve().is_relative_to(root.resolve())
        for root in (previous, site)
        if root is not None
    ):
        raise ValueError("keep the output directory outside the inputs")
    if not (site / "index.html").is_file():
        raise ValueError("the Zensical site must contain index.html")

    versions = {version: patch}
    if previous is not None:
        history = json.loads((previous / "versions.json").read_text(encoding="utf-8"))
        for entry in history:
            series, previous_patch = entry["version"], entry["patch"]
            if type(previous_patch) is not int or previous_patch < 0:
                raise ValueError("missing or invalid patch provenance")
            if series == version and previous_patch > patch:
                raise ValueError(
                    f"refusing to replace {series}.{previous_patch} with {series}.{patch}"
                )
            versions.setdefault(series, previous_patch)
    ordered = sorted(versions, key=series_key, reverse=True)
    newest = ordered[0]
    manifest = [
        {
            "version": item,
            "patch": versions[item],
            "title": item,
            "aliases": ["latest"] if item == newest else [],
        }
        for item in ordered
    ]

    with TemporaryDirectory(dir=output.parent, prefix="awere-pages-") as directory:
        pages = Path(directory) / "pages"
        shutil.copytree(site, pages / version)
        if previous is not None:
            for item in ordered:
                if item != version:
                    shutil.copytree(previous / item, pages / item)
        shutil.copytree(pages / newest, pages / "latest")
        _stage_crawl_metadata(pages, ordered, newest)
        (pages / "versions.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        (pages / ".nojekyll").touch()
        # Keep assets, search and navigation together under the latest mount.
        home = (pages / "latest/index.html").read_text(encoding="utf-8")
        website = json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "WebSite",
                "name": "AWERE",
                "url": SITE_URL,
            }
        )
        home = home.replace("<head>", '<head><base href="/latest/">', 1)
        home = home.replace(
            "</head>",
            f'<script type="application/ld+json">{website}</script></head>',
            1,
        )
        home = home.replace('href="#', 'href="/#')
        (pages / "index.html").write_text(home, encoding="utf-8")
        icon = pages / "latest/_theme/brand/search-48.png"
        if icon.is_file():
            data = icon.read_bytes()
            # ICO directory with one embedded PNG.
            header = struct.pack(
                "<HHHBBBBHHII", 0, 1, 1, 48, 48, 0, 0, 1, 32, len(data), 22
            )
            (pages / "favicon.ico").write_bytes(header + data)
        (pages / "404.html").write_text(
            _page(
                "Page not found | AWERE",
                '<h1>Page not found</h1>\n<a href="/latest/">Latest documentation</a>',
                extra_head=f"{NOINDEX}\n",
            ),
            encoding="utf-8",
        )
        pages.rename(output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, help="Previously deployed Pages site")
    parser.add_argument("--site", type=Path, required=True, help="Built Zensical site")
    parser.add_argument("--output", type=Path, required=True, help="New Pages artifact")
    parser.add_argument(
        "--version", required=True, help="Stable release, including patch, e.g. 0.9.2"
    )
    args = parser.parse_args()
    stage_pages(args.previous, args.site, args.output, args.version)


if __name__ == "__main__":
    main()

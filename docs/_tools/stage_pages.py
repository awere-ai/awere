"""Assemble the GitHub Pages artifact for a stable documentation series."""

from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

SERIES = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def series_key(version: str) -> tuple[int, int]:
    match = SERIES.fullmatch(version)
    if match is None:
        raise ValueError(f"expected a stable series like 0.9, got {version!r}")
    return int(match[1]), int(match[2])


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
        (pages / "versions.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        (pages / ".nojekyll").touch()
        (pages / "index.html").write_text(
            '<!doctype html><meta charset="utf-8"><title>AWERE</title>\n'
            '<meta http-equiv="refresh" content="0; url=latest/">\n'
            '<a href="latest/">Latest documentation</a>\n',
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

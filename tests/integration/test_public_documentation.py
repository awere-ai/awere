"""Strict public-documentation, workflow, and packaging checks."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
from collections.abc import Iterator, Mapping
from html import unescape
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

import pytest

from awere.export.experiment_export import EXPERIMENT_EXPORT_VERSION
from docs._tools.blocks import TURN_AGENT_INCLUDE, turn_agent_snippet
from examples.__main__ import awere_sdk, example_source, pack_tree, packed_example
from tests.integration.test_sdk_studies import host_socket as host_socket
from tests.support.git_checkout import require_git_checkout
from tests.unit.api_baseline import STABLE_MODULES
from tests.unit.test_api_stability import _public_members

PROJECT_ROOT = Path(__file__).parents[2]
API_MODULES = tuple(name for name in STABLE_MODULES if name.startswith("awere_sdk")) + (
    "awere_sdk.dynamic_instances",
    "awere_sdk.probe",
)
_LOCAL_LINK = re.compile(r"\[[^]]+\]\((?!https?://|#)([^)]+)\)")
_INTERNAL_MODULES = sorted(
    path.stem
    for path in (Path(__file__).parents[2] / "src" / "awere").iterdir()
    if path.name not in {"__init__.py", "__main__.py", "py.typed", "__pycache__"}
)
_PRIVATE_MODULE = re.compile(
    r"\b(?:from|import)\s+awere\.(?:" + "|".join(_INTERNAL_MODULES) + r")\b"
)
_FORBIDDEN_IMPORTS = (
    "awere.assembly",
    "awere.authoring",
    "awere.values",
    "awere.experiment",
    "awere.operator",
    "awere.runtime",
    "awere.storage",
    "awere.viewing",
)
_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_INTERNAL_TEXT = {
    "an internal study name": re.compile(
        r"\b[a-z]\d_[a-z]{2}_[a-z]+\d\b", re.IGNORECASE
    ),
    "a test-support command": re.compile(r"\btests\.support\b"),
    "a dated decision": re.compile(rf"\b\d{{1,2}} (?:{_MONTHS}) 20\d\d\b"),
    "an owner decision": re.compile(
        r"\bowner(?:'s)? decision\b|\(owner\b", re.IGNORECASE
    ),
    "the CI uv override": re.compile(r"AWERE_UV_EXECUTABLE"),
}


def _uv(environment: Mapping[str, str]) -> str:
    candidate = environment.get("AWERE_UV_EXECUTABLE")
    if candidate:
        resolved = shutil.which(candidate, path=environment.get("PATH"))
        if resolved is None:
            path = Path(candidate).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                resolved = str(path.resolve())
    else:
        resolved = shutil.which("uv", path=environment.get("PATH"))
    if resolved is None:
        raise AssertionError(
            "uv is required; put it on PATH or set AWERE_UV_EXECUTABLE"
        )
    return str(Path(resolved).resolve())


@pytest.fixture(scope="module")
def uv_environment(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """The environment of the documented commands: their `uv` is the first on PATH.

    The pages and snippets call plain `uv`. A CI machine without uv on PATH names it
    with `AWERE_UV_EXECUTABLE`; the test, not the documentation, puts that program on
    PATH under the name `uv`."""
    environment = os.environ.copy()
    executable = Path(_uv(environment)).resolve()
    shim = tmp_path_factory.mktemp("uv-on-path")
    (shim / "uv").symlink_to(executable)
    environment["PATH"] = os.pathsep.join(
        (str(shim), str(Path(sys.executable).parent), environment.get("PATH", ""))
    )
    environment["UV_PYTHON"] = sys.executable
    return environment


def _run_shell(
    path: Path,
    *,
    cwd: Path,
    environment: Mapping[str, str],
    arguments: tuple[str, ...] = (),
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ("bash", "-eu", str(path), *arguments),
        cwd=cwd,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _strict_build(
    root: Path,
    site: Path,
    environment: Mapping[str, str],
    *,
    site_url: str = "https://awere.dev/0.9/",
) -> None:
    build_environment = dict(environment)
    build_environment.pop("UV_FROZEN", None)
    completed = _run_shell(
        root / "docs/_snippets/build_docs.sh",
        cwd=root,
        environment=build_environment,
        arguments=("--site-dir", str(site), "--site-url", site_url),
        timeout=180,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert (site / "index.html").is_file()
    assert (site / "reference/python-api/index.html").is_file()
    assert not (site / "_snippets").exists()
    assert not (site / "_tools").exists()
    assert not (site / "_theme/overrides").exists()
    for filename in ("SOURCE.md", "TRADEMARKS.md"):
        assert not (site / "_theme/brand" / filename).exists()
        assert not (site / "_theme/brand" / Path(filename).stem).exists()
    assert not (site / "_sessions").exists()
    assert (site / "guide/migrate/index.html").is_file()
    _check_draft_exclusion(root, site, site_url)


def _check_draft_exclusion(root: Path, site: Path, site_url: str) -> None:
    mount = urlsplit(site_url).path

    def page_url(url: str) -> str:
        path = unquote(urlsplit(url).path).removeprefix(mount).strip("/")
        if path in {".", "index.html"}:
            return ""
        return path.removesuffix("/index.html")

    # Pagefind 1.6 stores a page's URL and metadata in its compressed fragment.
    indexed = {
        page_url(
            json.loads(
                gzip.decompress(fragment.read_bytes()).removeprefix(b"pagefind_dcd")
            )["url"]
        )
        for fragment in (site / "pagefind/fragment").glob("*.pf_fragment")
    }
    sitemap = ElementTree.parse(site / "sitemap.xml")
    mapped = {page_url(item.text or "") for item in sitemap.findall(".//{*}loc")}
    assert "guide/components/grades" in indexed and "guide/components/grades" in mapped
    for directory, prefix in ((root / "docs", Path()), (root / "spec", Path("spec"))):
        for page in directory.rglob("*"):
            if not page.is_file() or page.suffix.lower() not in {
                ".md",
                ".markdown",
                ".mkd",
                ".mkdn",
                ".mdown",
            }:
                continue
            front_matter = re.match(
                r"---\n(.*?)\n(?:---|\.\.\.)\n", page.read_text(encoding="utf-8"), re.S
            )
            if front_matter is None or not re.search(
                r"^draft\s*:", front_matter[1], re.M
            ):
                continue
            relative = prefix / page.relative_to(directory)
            slug = (
                relative.parent
                if relative.stem.lower() in {"index", "readme"}
                else relative.with_suffix("")
            )
            flat = relative.with_suffix(".html")
            assert not (site / slug / "index.html").exists(), page
            assert not (site / flat).exists(), page
            urls = {page_url(slug.as_posix()), page_url(flat.as_posix())}
            assert urls.isdisjoint(indexed), ("Pagefind", page)
            assert urls.isdisjoint(mapped), ("sitemap", page)


def _fenced_code(markdown: str) -> tuple[str, ...]:
    blocks: list[str] = []
    current: list[str] | None = None
    for line in markdown.splitlines():
        if line.startswith("```"):
            if current is None:
                current = []
            else:
                blocks.append("\n".join(current))
                current = None
        elif current is not None:
            current.append(line)
    return tuple(blocks)


def _copy_tracked_files(source: Path, target: Path) -> None:
    """Copy the files git tracks or would track, and nothing else, so a scratch
    directory inside the checkout (a pytest base directory) is never copied into itself."""
    listed = subprocess.run(
        ("git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"),
        cwd=source,
        check=True,
        capture_output=True,
    ).stdout
    for name in listed.decode().split("\0"):
        path = source / name
        if name and path.is_file():
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination, follow_symlinks=False)


def test_strict_documentation_builds_from_source_and_clean_copy(
    tmp_path: Path,
    uv_environment: dict[str, str],
) -> None:
    require_git_checkout(PROJECT_ROOT)
    site = tmp_path / "site-source"
    _strict_build(PROJECT_ROOT, site, uv_environment)
    _check_rendered_api(site)
    _check_built_site(site)
    pages = tmp_path / "pages"
    staged = _stage_pages(site, pages, "0.9.2")
    assert staged.returncode == 0, staged.stderr
    home = (pages / "index.html").read_text()
    assert home.partition("</head>")[2] == (
        pages / "latest/index.html"
    ).read_text().partition("</head>")[2].replace('href="#', 'href="/#')
    assert '<meta name="color-scheme" content="light dark">' in home
    assert 'rel="icon"' in home and 'rel="apple-touch-icon"' in home
    _check_guide_and_concept_budgets(site)

    checkout = tmp_path / "checkout"
    _copy_tracked_files(PROJECT_ROOT, checkout)
    (checkout / "docs" / "draft-probe.markdown").write_text(
        "---\ndraft: awaiting review\n---\n\n# Publication probe\n", encoding="utf-8"
    )
    (checkout / "spec" / "draft-probe.md").write_text(
        "---\ndraft: false\n---\n\n# Specification publication probe\n",
        encoding="utf-8",
    )
    latest = tmp_path / "site-clean"
    _strict_build(
        checkout, latest, uv_environment, site_url="https://awere.dev/latest/"
    )
    assert not (checkout / ".venv").exists()


def _check_built_site(site: Path) -> None:
    home = (site / "index.html").read_text()
    assert 'rel="canonical" href="https://awere.dev/0.9/"' in home
    _check_search_metadata(site)
    assert "fonts.googleapis.com" not in home
    examples = (site / "spec/vectors/index.html").read_text()
    for suffix in ("awere-run", "awere-ckpt", "awere-exp"):
        assert re.search(rf'href="[^"]+\.{suffix}" type="application/zip"', examples)
    chapter = (site / "spec/S1-data-model/index.html").read_text()
    for page in (home, chapter, (site / "404.html").read_text()):
        head = page.split("</head>", 1)[0]
        assert '<meta name="color-scheme" content="light dark">' in head
        assert '<meta name="darkreader-lock">' in head
    _check_built_brand(site, home, chapter)
    refusals = (site / "reference/refusal-codes/index.html").read_text()
    source = (PROJECT_ROOT / "docs/reference/refusal-codes.md").read_text()
    headings = re.findall(r'^<h3 class="awere-refusal".*$', source, re.M)
    assert re.findall(r'^<h3 class="awere-refusal".*$', refusals, re.M) == headings
    assert refusals.count('<p class="awere-refusal-source">') == len(headings)
    assert refusals.count("<strong>Fix</strong>") == source.count("**Fix**")
    assert "/edit/main/spec/S1-data-model.md" in chapter
    assert 'data-pagefind-weight="0.3"' in chapter
    vector = "spec/vectors/lock-1-resolution.json"
    assert (site / vector).read_bytes() == (PROJECT_ROOT / vector).read_bytes()
    assert 'data-section="home"' in home
    assert 'data-section="spec"' in chapter
    assert not (site / "search.json").exists()
    assert not (site / "tutorial/sessions").exists()
    assert 'data-md-component="source"' not in home
    assert "--8&lt;--" not in home
    plain = unescape(re.sub(r"<[^>]+>", "", home))
    assert "pip install -q awere awere-sdk awere-verify" in plain
    assert "awere-sdk example meeting my-meeting" in plain
    assert "awere-sdk pack meeting" in plain
    assert "awere install meeting/build/" in plain
    assert "awere derive meeting-setup cp-1-1 -c ben-forgets" in plain
    assert 'class="awere-spec-link" href="./spec/"' in home
    tabs = re.findall(r'class="md-tabs__link">\s*([^<]+?)\s*</a>', home)
    assert tabs == ["Tutorial", "Guide", "Reference"]
    assert "md-tabs__item--active" not in home
    assert "TRADEMARKS.md" not in home
    assert re.search(r'<a href="(?:\./)?"[^>]+class="md-header__button md-logo"', home)
    assert (
        'href="../.." title="AWERE" class="md-header__button md-logo"'
        in (site / "tutorial/before-you-start/index.html").read_text()
    )
    assert "awere-terminal" not in home and "Three reproducibility layers" not in plain
    assert re.findall(r"<h3[^>]*>([^<]*)</h3>", home) == [
        "Reproducible",
        "Sandboxed",
        "Verifiable",
        "Packaged",
    ]
    plain = unescape(re.sub(r"<[^>]+>", "", home.split('class="awere-intro"')[1]))
    assert (
        plain.index("Install")
        < plain.index("Reproducible")
        < plain.index("How AWERE works")
        < plain.index("Can all six packages arrive?")
    )
    assert "Agent World Experiment & Reproducibility Engine" in plain
    assert home.count('id="how-awere-works-title"') == 1
    assert (
        '<desc id="how-awere-works-desc">The world and the agent exchange messages through AWERE.'
        in home
    )
    guide = (site / "guide/index.html").read_text()
    assert 'id="component-network-title"' in guide
    assert "a simulator, an agent and a service" in guide
    for landing in (home, guide, (site / "tutorial/index.html").read_text()):
        assert "AI agents" in landing
    assert (site / "pagefind/pagefind-entry.json").is_file()
    assert (site / "guide/migrate/index.html").is_file()
    templates = (site / "guide/migrate/templates/index.html").read_text()
    assert "awere-sdk init --list-templates" in unescape(
        re.sub(r"<[^>]+>", "", templates)
    )
    assert (site / "tutorial/write-an-agent/index.html").is_file()
    assert "data-pagefind-body" not in (site / "404.html").read_text()
    assert not (site / "_tools").exists()
    assert not (site / "_snippets").exists()

    start = (site / "tutorial/before-you-start/index.html").read_text()
    assert '<h2 id="install">Install</h2>' in start
    assert "Linux, or Windows with WSL2 · Python 3.12.3 or newer" in home
    assert "Use Linux, or Windows with WSL2, and Python 3.12.3 or newer." in start
    assert (site / "tutorial/run-in-a-sandbox/index.html").is_file()


def _check_search_metadata(site: Path) -> None:
    fallback = "AWERE is a framework for reproducible experiments with AI agents."
    pages = {
        "": "AWERE: reproducible experiments with AI agents",
        "tutorial/": "Tutorial - AWERE",
        "guide/": "Guide to experiments",
        "guide/projects/lock/": "The lock - AWERE",
        "guide/glossary/": "Glossary - AWERE",
        "guide/glossary/checkpoint/": "Checkpoint - AWERE",
        "reference/": "Reference - AWERE",
        "reference/cli/awere/": "awere - AWERE",
        "reference/refusal-codes/": "Refusal codes - AWERE",
        "examples/": "Examples - AWERE",
        "spec/": "AWERE specification",
        "spec/S1-data-model/": None,
    }
    titles = set()
    for page in site.rglob("index.html"):
        head = page.read_text().partition("</head>")[0]
        title = re.search(r"<title>(.*?)</title>", head)
        assert title and title[1] not in titles, page
        titles.add(title[1])
        parts = page.relative_to(site).parts
        if parts[0] in {"tutorial", "reference"} or (
            parts[0] == "guide" and len(parts) <= 3
        ):
            description = re.search(r'<meta name="description" content="([^"]+)"', head)
            assert description and description[1] != fallback, page
    descriptions = set()
    for path, expected_title in pages.items():
        head, _, body = (site / path / "index.html").read_text().partition("</head>")
        title = re.findall(r"<title>(.*?)</title>", unescape(head))
        assert len(title) == 1
        if expected_title is not None:
            assert title == [expected_title]
        assert f'<meta property="og:title" content="{title[0]}">' in unescape(head)
        descriptions_found = re.findall(
            r'<meta name="description" content="([^"]+)"', head
        )
        assert len(descriptions_found) == 1, path
        description = unescape(descriptions_found[0])
        assert f'<meta property="og:description" content="{description}">' in unescape(
            head
        )
        if expected_title is None:
            assert description == fallback
        else:
            assert description != fallback and description not in descriptions, path
            descriptions.add(description)
        if path == "guide/glossary/checkpoint/":
            # The definition is also the visible text of this generated page.
            assert description.startswith("A checkpoint is ")
        else:
            assert description not in unescape(body)
    missing = (site / "404.html").read_text().split("</head>", 1)[0]
    assert '<meta name="robots" content="noindex">' in missing


def _check_built_brand(site: Path, *pages: str) -> None:
    theme = site / "_theme"
    preview = "brand/og-image-dark.png"
    assert (theme / preview).read_bytes() == (
        PROJECT_ROOT / "docs/_theme" / preview
    ).read_bytes()
    for page in pages:
        assert (
            f'property="og:image" content="https://awere.dev/0.9/_theme/{preview}"'
            in unescape(page)
        )
        assert 'name="twitter:card" content="summary_large_image"' in page

    fonts = theme / "fonts"
    weights = {
        "jost": (500,),
        "ibm-plex-sans": (400, 600),
        "ibm-plex-mono": (400, 500),
    }
    expected = {
        f"{family}-latin-{weight}-normal.woff2"
        for family, family_weights in weights.items()
        for weight in family_weights
    }
    css = (theme / "brand.css").read_text()
    faces = re.findall(r"@font-face\s*\{([^}]+)\}", css)
    assert len(faces) == len(expected)
    assert all("font-display: swap;" in face for face in faces)
    assert set(re.findall(r'url\("fonts/([^"/]+)"\)', css)) == expected
    assert {path.name for path in fonts.glob("*.woff2")} == expected
    for name in expected:
        assert (fonts / name).read_bytes().startswith(b"wOF2")
    for family in weights:
        assert (
            "SIL Open Font License, Version 1.1"
            in (fonts / f"{family}-OFL.txt").read_text()
        )


@pytest.mark.parametrize(
    ("page_name", "addition", "diagnostic"),
    [
        (
            "tutorial/where-next.md",
            "```unclassified\ntext\n```",
            "unknown tutorial code block",
        ),
        (
            "tutorial/where-next.md",
            "[Skip the Guide](../reference/index.md)",
            "Tutorial must reach Reference through Guide",
        ),
        ("tutorial/where-next.md", "[Missing page](absent.md)", "page does not exist"),
        (
            "tutorial/where-next.md",
            "[Missing definition](../guide/glossary.md#missing-term)",
            "anchor does not exist",
        ),
        (
            "tutorial/where-next.md",
            "[Missing heading](before-you-start.md#absent-anchor)",
            "anchor does not exist",
        ),
        (
            "guide/glossary.md",
            "[Missing heading](time/time.md#absent-anchor)",
            "anchor does not exist",
        ),
        (
            "tutorial/where-next.md",
            '```text\n--8<-- "docs/_snippets/absent.txt"\n```',
            "absent.txt",
        ),
    ],
)
def test_strict_documentation_rejects_broken_references(
    tmp_path: Path,
    uv_environment: dict[str, str],
    page_name: str,
    addition: str,
    diagnostic: str,
) -> None:
    for name in ("docs", "spec", "packages/awere-sdk/src"):
        shutil.copytree(PROJECT_ROOT / name, tmp_path / name)
    shutil.copyfile(PROJECT_ROOT / "mkdocs.yml", tmp_path / "mkdocs.yml")
    page = tmp_path / "docs" / page_name
    page.write_text(page.read_text() + "\n" + addition + "\n")
    site = tmp_path / "site"
    completed = _run_shell(
        tmp_path / "docs/_snippets/build_docs.sh",
        cwd=tmp_path,
        environment=uv_environment,
        arguments=("--site-dir", str(site)),
    )
    assert completed.returncode != 0
    assert diagnostic in completed.stdout + completed.stderr
    assert not site.exists()


def test_brand_css_uses_the_exported_tokens_and_assets_match_provenance() -> None:
    brand = PROJECT_ROOT / "docs/_theme/brand"
    css = (brand.parent / "brand.css").read_text()
    declarations = dict(re.findall(r"--brand-([a-z-]+): ([^;]+);", css))
    assert declarations == json.loads((brand / "brand.json").read_text())
    assert set(declarations) == set(re.findall(r"var\(--brand-([a-z-]+)\)", css))
    assert not re.search(r"#[0-9A-Fa-f]{6}\b", re.sub(r"--brand-[^;]+;", "", css))
    provenance = dict(
        re.findall(
            r"\| `([^`]+)` \| `[^`]+` \| `([0-9a-f]{64})` \|",
            (brand / "SOURCE.md").read_text(),
        )
    )
    assert set(provenance) == {path.name for path in brand.iterdir()} - {
        "SOURCE.md",
        "TRADEMARKS.md",
    }
    policy = (
        "https://github.com/awere-ai/awere/blob/main/docs/_theme/brand/TRADEMARKS.md"
    )
    assert (brand / "TRADEMARKS.md").is_file()
    for package in (".", "packages/awere-sdk", "packages/awere-verify"):
        assert (PROJECT_ROOT / package / "NOTICE").read_text().count(policy) == 1
    for name, digest in provenance.items():
        assert hashlib.sha256((brand / name).read_bytes()).hexdigest() == digest


def test_doc_budgets_count_rendered_code_separately_and_warn(tmp_path: Path) -> None:
    concepts = tmp_path / "guide/time"
    tutorial = tmp_path / "tutorial/example"
    for page in (concepts, tutorial):
        page.mkdir(parents=True)
    (concepts / "index.html").write_text(
        '<article class="md-content__inner md-typeset">'
        "<p>Short concept.</p><pre><code>"
        + "<span>many code words </span>" * 500
        + "\nword" * 10
        + "</code></pre></article>"
    )
    for name, words in (
        ("projects/lock", 1001),
        ("runs/control", 701),
        ("state", 1000),
    ):
        page = tmp_path / "guide" / name
        page.mkdir(parents=True)
        (page / "index.html").write_text(
            '<article class="md-content__inner md-typeset"><p>'
            + "word " * words
            + "</p></article>"
        )
    (tutorial / "index.html").write_text(
        '<article class="md-content__inner md-typeset"><p>'
        + "word " * 1401
        + "</p></article>"
    )
    result = subprocess.run(
        (sys.executable, "docs/_tools/budget.py", str(tmp_path)),
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        "Documentation budget: guide/projects/lock: 1001 prose words (limit 1000)",
        "Documentation budget: guide/runs/control: 701 prose words (limit 700)",
        "Documentation budget: guide/time: code block 1 has 11 lines (limit 10)",
        "Documentation budget: tutorial/example: 1401 prose words (limit 1400)",
    ]


def _stage_pages(
    site: Path, output: Path, version: str, *, previous: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (
            sys.executable,
            "docs/_tools/stage_pages.py",
            "--site",
            str(site),
            "--output",
            str(output),
            "--version",
            version,
            *(("--previous", str(previous)) if previous is not None else ()),
        ),
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_pages_stages_the_first_public_release(tmp_path: Path) -> None:
    site = tmp_path / "site"
    (site / "pagefind").mkdir(parents=True)
    (site / "index.html").write_text(
        _page_with_canonical("0.9", "First public release")
    )
    (site / "guide").mkdir()
    (site / "guide/index.html").write_text(
        _page_with_canonical("0.9/guide", '<a href="../">Guide</a>')
    )
    (site / "sitemap.xml").write_text(
        "<urlset><url><loc>https://awere.dev/0.9/</loc></url>"
        "<url><loc>https://awere.dev/0.9/guide/</loc></url></urlset>"
    )
    (site / "404.html").write_text('<head></head><a href="/0.9/">AWERE</a>')
    (site / "pagefind/pagefind.js").write_text("search bundle")
    output = tmp_path / "pages"

    rejected = _stage_pages(site, output, "../0.9")
    assert rejected.returncode != 0
    assert not output.exists()

    completed = _stage_pages(site, output, "0.9.0")
    assert completed.returncode == 0, completed.stderr
    assert {path.name for path in output.iterdir()} == {
        "0.9",
        "latest",
        "versions.json",
        "index.html",
        "404.html",
        "robots.txt",
        "sitemap.xml",
        ".nojekyll",
    }
    for mount in ("0.9", "latest"):
        assert (output / mount / "index.html").read_text() == _page_with_canonical(
            "", "First public release"
        ).replace(
            "</head>", '<meta property="og:url" content="https://awere.dev/">\n</head>'
        )
        assert (
            output / mount / "guide/index.html"
        ).read_text() == _page_with_canonical("latest/guide", '<a href="../">Guide</a>')
        assert (output / mount / "pagefind/pagefind.js").read_text() == "search bundle"
        error = (output / mount / "404.html").read_text()
        assert '<meta name="robots" content="noindex">' in error
        assert f'href="/{mount}/"' in error
    assert (output / "robots.txt").read_text() == (
        "User-agent: *\nDisallow:\nSitemap: https://awere.dev/sitemap.xml\n"
    )
    assert _sitemap_urls(output / "sitemap.xml") == {
        "https://awere.dev/latest/sitemap.xml"
    }
    assert _sitemap_urls(output / "latest/sitemap.xml") == {
        "https://awere.dev/",
        "https://awere.dev/latest/guide/",
    }
    assert _sitemap_urls(output / "0.9/sitemap.xml") == {
        "https://awere.dev/0.9/",
        "https://awere.dev/0.9/guide/",
    }
    assert json.loads((output / "versions.json").read_text()) == [
        {"version": "0.9", "patch": 0, "title": "0.9", "aliases": ["latest"]},
    ]
    home = (output / "index.html").read_text()
    assert "First public release" in home
    assert 'rel="canonical" href="https://awere.dev/"' in home
    assert '<base href="/latest/">' in home
    assert 'property="og:url" content="https://awere.dev/"' in home
    assert '"@type": "WebSite"' in home
    assert '"name": "AWERE"' in home
    assert "location.replace" not in home and "http-equiv" not in home
    assert "First public release" in home.split("</head>")[1]
    missing = (output / "404.html").read_text()
    assert '<meta name="robots" content="noindex">' in missing
    assert 'href="/latest/"' in missing
    assert "Page not found" in missing
    assert "location.replace" not in missing and "http-equiv" not in missing
    assert '<meta name="color-scheme" content="light dark">' in missing
    assert "prefers-color-scheme: dark" in missing
    assert "#f6f4ef" in missing.lower() and "#12151c" in missing.lower()


def _page_with_canonical(path: str, body: str) -> str:
    url = "https://awere.dev/" + (path + "/" if path else "")
    return f'<head><link rel="canonical" href="{url}"></head>{body}'


def _sitemap_urls(path: Path) -> set[str | None]:
    return {entry.text for entry in ElementTree.parse(path).findall(".//{*}loc")}


@pytest.mark.parametrize("version", ["0.9", "0.10"])
def test_pages_updates_latest_only_for_the_newest_stable_series(
    tmp_path: Path, version: str
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    page = site / "index.html"
    page.write_text("First public release")
    (site / "classic").mkdir()
    classic = site / "classic/index.html"
    classic.write_text(_page_with_canonical("0.9/classic", "First-series guide"))
    (site / "shared").mkdir()
    shared = site / "shared/index.html"
    shared.write_text(_page_with_canonical("0.9/shared", "First-series reference"))
    first = tmp_path / "first"
    completed = _stage_pages(site, first, "0.9.0")
    assert completed.returncode == 0, completed.stderr

    page.write_text("Second public series")
    classic.unlink()
    shared.write_text(_page_with_canonical("0.10/shared", "Second-series reference"))
    previous = tmp_path / "previous"
    completed = _stage_pages(site, previous, "0.10.0", previous=first)
    assert completed.returncode == 0, completed.stderr
    assert (previous / "latest/index.html").read_text() == "Second public series"
    assert (previous / "0.9/classic/index.html").read_text() == _page_with_canonical(
        "0.9/classic", "First-series guide"
    )
    assert (previous / "0.9/shared/index.html").read_text() == _page_with_canonical(
        "latest/shared", "First-series reference"
    )
    assert _sitemap_urls(previous / "latest/sitemap.xml") == {
        "https://awere.dev/latest/shared/"
    }

    page.write_text("Patched docs")
    shared.write_text(_page_with_canonical(f"{version}/shared", "Patched reference"))
    output = tmp_path / "pages"
    completed = _stage_pages(site, output, version + ".1", previous=previous)
    assert completed.returncode == 0, completed.stderr
    assert (output / version / "index.html").read_text() == "Patched docs"
    assert (output / version / "shared/index.html").read_text() == _page_with_canonical(
        "latest/shared", "Patched reference"
    )
    assert json.loads((output / "versions.json").read_text()) == [
        {
            "version": "0.10",
            "patch": int(version == "0.10"),
            "title": "0.10",
            "aliases": ["latest"],
        },
        {
            "version": "0.9",
            "patch": int(version == "0.9"),
            "title": "0.9",
            "aliases": [],
        },
    ]
    if version == "0.9":
        assert (output / "latest/index.html").read_text() == "Second public series"
        assert (output / "0.10/index.html").read_text() == "Second public series"
    else:
        assert (output / "latest/index.html").read_text() == "Patched docs"
        assert (output / "0.9/index.html").read_text() == "First public release"


def test_quickstart_snippet_plans_runs_and_inspects_an_example(
    tmp_path: Path,
) -> None:
    """The quickstart's commands, as a wheel user types them: `awere` and `awere-sdk`
    are the commands of this interpreter's environment, and no checkout is involved."""
    environment = os.environ.copy()
    environment["PATH"] = os.pathsep.join(
        (str(Path(sys.executable).parent), environment.get("PATH", ""))
    )
    completed = _run_shell(
        PROJECT_ROOT / "docs/_snippets/quickstart.sh",
        cwd=tmp_path,
        environment=environment,
    )
    assert completed.returncode == 0, completed.stderr
    assert "planned: 2 instances, 2 connections" in completed.stdout
    assert ": succeeded" in completed.stdout
    assert "ended at 2 s (time limit)" in completed.stdout
    assert "attempt 1 (fresh): succeeded" in completed.stdout
    assert completed.stdout.count('"instance":"agent"') == 6


def test_cli_from_python_snippet_gives_the_documented_summary(
    uv_environment: dict[str, str],
) -> None:
    completed = subprocess.run(
        (_uv(uv_environment), "run", "python", "docs/_snippets/cli_from_python.py"),
        cwd=PROJECT_ROOT,
        env={**uv_environment, "UV_PROJECT_ENVIRONMENT": sys.prefix},
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {
        "evidence": 6,
        "lock": True,
        "outputs": 11,
        "state": "succeeded",
    }


def _awere(
    *arguments: str | Path, cwd: Path = PROJECT_ROOT, expect: int = 0
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        (sys.executable, "-m", "awere", *map(str, arguments)),
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == expect, completed.stdout + completed.stderr
    return completed


def _json(*arguments: str | Path, expect: int = 0) -> dict[str, object]:
    completed = _awere(*arguments, "--json", expect=expect)
    return json.loads(completed.stdout)


def test_named_input_guide_session(
    tmp_path: Path, uv_environment: dict[str, str], host_socket: None
) -> None:
    completed = _run_shell(
        PROJECT_ROOT / "docs/_snippets/guides/project.sh",
        cwd=tmp_path,
        environment=uv_environment,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert f"experiment export {EXPERIMENT_EXPORT_VERSION}" in completed.stdout
    for name in ("my-setup", "recovered-setup"):
        saved = tmp_path / "copy/.awere/specs" / f"{name}.json"
        assert (
            saved.read_bytes()
            == (tmp_path / "study/drafts/meeting-setup.json").read_bytes()
        )
    assert not (tmp_path / "copy/drafts").exists()


def test_rebind_guide_restores_with_an_installed_version(
    tmp_path: Path, host_socket: None
) -> None:
    awere_sdk("example", "meeting", "study", cwd=tmp_path)
    study = tmp_path / "study"
    awere_sdk("pack", "meeting", cwd=study)
    _awere("install", "meeting/build/", cwd=study)
    _awere("run", "drafts/meeting-setup.json", "--save", "my-setup", cwd=study)

    awere_sdk(
        "pack",
        "meeting",
        "--component",
        "meeting.attendee:Attendee",
        "--release-version",
        "0.1.1",
        cwd=study,
    )
    _awere("install", "meeting/build/", cwd=study)
    changes = "drafts/rebind-ben.json"
    shutil.copyfile(
        PROJECT_ROOT / "docs/_snippets/guides/rebind-ben.json", study / changes
    )
    restored = _awere("restore", "my-setup", "cp-1-1", "--changes", changes, cwd=study)
    assert ": succeeded" in restored.stdout
    summary = _awere("read", "summary", "my-setup", "--json", cwd=study)
    assert "patched" in json.loads(summary.stdout)["tags"]


def test_share_release_guide_session(
    tmp_path: Path, uv_environment: dict[str, str]
) -> None:
    snippet = "docs/_snippets/guides/share-release.sh"
    guide = (PROJECT_ROOT / "docs/guide/projects/pack-and-release.md").read_text()
    for section in ("publish", "receive", "install"):
        assert f'--8<-- "{snippet}:{section}"' in guide
    assert "../sandbox/index.md" in guide
    completed = _run_shell(
        PROJECT_ROOT / snippet, cwd=tmp_path, environment=uv_environment
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    digests = re.findall(r"^checked .* (sha256:[0-9a-f]{64})$", completed.stdout, re.M)
    assert len(digests) == 2 and digests[0] == digests[1]
    assert f"installed: release {digests[0]}" in completed.stdout


def test_data_protection_guide_session(
    tmp_path: Path, uv_environment: dict[str, str]
) -> None:
    completed = _run_shell(
        PROJECT_ROOT / "docs/_snippets/guides/data.sh",
        cwd=tmp_path,
        environment=uv_environment,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    guide = (PROJECT_ROOT / "docs/guide/reproducibility/data-protection.md").read_text()
    from docs.tutorial.sessions.edit import split_edit

    block = "docs/_snippets/guides/protect.edit"
    assert f'--8<-- "{block}"' in guide
    edit = (PROJECT_ROOT / block).read_text()
    before, after = split_edit(edit)
    descriptor = tmp_path / "study/.awere/experiment.json"
    assert json.loads(before) == {"format": "awere.experiment", "version": 1}
    assert after == descriptor.read_text()
    assert "/instances/user/data_bindings/script" in completed.stdout
    assert f"experiment export {EXPERIMENT_EXPORT_VERSION}" in completed.stdout
    assert "referenced (protected)" in completed.stdout


def test_documented_run_workflow_is_executable(tmp_path: Path) -> None:
    """The commands of the running guides, in order, on a turn-based example."""
    example = tmp_path / "turn-based"
    pack_tree(example_source("turn-based"), example)
    spec = example / "run-spec.json"
    document = json.loads(spec.read_text(encoding="utf-8"))
    document["options"]["checkpoints"] = ["1"]
    spec.write_text(json.dumps(document), encoding="utf-8")
    study, other = tmp_path / "study", tmp_path / "other"

    created = _json("init", study, "--name", "docs")
    assert created["format"] == "awere.cli.init"
    imported = _json("install", example / "build", "-e", study)
    assert imported["kind"] == "release"
    components = imported["components"]
    assert isinstance(components, list)
    assert {row["name"] for row in components} == {
        "turn-based-world",
        "turn-based-agent",
        "turn-based-task-agent",
    }
    pool = study / ".awere" / "components"
    installed = set(pool.iterdir())
    assert len(installed) == 3
    first = _json("run", spec, "-e", study, "--name", "first")
    run = str(first["run_id"])
    assert first["state"] == "succeeded"
    assert run.endswith("-first")
    assert (study / ".awere" / "runs" / run).is_dir()
    assert set(pool.iterdir()) == installed
    assert "first  succeeded" in _awere("list", "-e", study).stdout

    summary = _awere("read", "summary", run, "-e", study).stdout
    assert "checkpoint cp-1-1  at " in summary
    checkpoint = _awere("read", "checkpoints", run, "cp-1-1", "-e", study).stdout
    assert "agent: author" in checkpoint

    restored = _awere("restore", run, "-e", study, "cp-1-1")
    assert ": succeeded" in restored.stdout
    after = _awere("read", "summary", run, "-e", study).stdout
    assert "attempt 2 (restored): succeeded" in after

    changes = tmp_path / "arm-b.json"
    changes.write_text(
        json.dumps(
            {
                "format": "awere.change-set",
                "version": 1,
                "changes": [
                    {
                        "kind": "set_config",
                        "instance": "agent",
                        "config": {"agent_id": "bob"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    arm = _json(
        "derive",
        run,
        "-e",
        study,
        "cp-1-1",
        "--changes",
        changes,
    )
    derived = str(arm["run_id"])
    assert arm["state"] == "succeeded"
    assert derived.endswith("-arm-b")
    lineage = _json("read", "lineage", derived, "-e", study)
    assert lineage["partial"] is False
    levels = lineage["levels"]
    assert isinstance(levels, list)
    assert len(levels) == 1

    exported, checkpoint_file = (
        tmp_path / "run.awere-run",
        tmp_path / "cp.awere-ckpt",
    )
    assert (
        _json("export", "run", run, "-e", study, "--out", exported)["kind"]
        == "run_export"
    )
    _awere("init", other)
    imported = _json("import", exported, "-e", other)
    assert imported["added"] is True
    assert _json("import", exported, "-e", other)["added"] is False
    # An imported run is never continued, and its packages are not in the pool.
    _awere("restore", run, "-e", other, "cp-1-1", expect=2)
    refused = _awere("derive", run, "-e", other, "cp-1-1", "--json", expect=2)
    assert "component_not_found" in refused.stdout
    for package in ("turn-based-world", "turn-based-agent"):
        installed = _json(
            "install", example / "build" / "components" / package, "-e", other
        )
        assert installed["kind"] == "component"
    schemas = _json("install", example / "build", "-e", other)
    assert schemas["kind"] == "release"
    again = _json(
        "derive", run, "-e", other, "cp-1-1", "--name", "arm-c", "--allow-no-sandbox"
    )
    assert again["state"] == "succeeded"
    onward = _json("read", "lineage", str(again["run_id"]), "-e", other)
    assert onward["partial"] is False

    _awere("export", "checkpoint", run, "cp-1-1", "-e", study, "--out", checkpoint_file)
    summary = _json("read", "summary", "--path", checkpoint_file)
    assert summary["kind"] == "checkpoint_file"
    assert summary["state"] == "checkpoint"
    again = _json("rerun", run, "-e", study, "--name", "again")
    assert again["state"] == "succeeded"
    assert "nothing to delete" in _awere("gc", "-e", study).stdout
    assert _json("gc", "-e", study)["deleted"] is False


def test_conformance_commands_of_the_documentation_run(tmp_path: Path) -> None:
    component = _awere(
        "component", "check", packed_example("turn-based") / "conformance.json",
        "--schemas", packed_example("turn-based") / "build",
    )  # fmt: skip
    assert "20 passed, 0 failed" in component.stdout
    # The SDK's route of the installation page: `awere-sdk probe DIR`, then the
    # protocol suite on the launcher it wrote.
    probe = tmp_path / "check-probe"
    written = subprocess.run(
        (sys.executable, "-m", "awere_sdk._authoring.cli", "probe", str(probe)),
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert written.returncode == 0, written.stderr
    assert f"--command {probe.resolve() / 'awere-host'}" in written.stdout
    protocol = _awere(
        "protocol",
        "check",
        "--command",
        probe.resolve() / "awere-host",
        "--bundle",
        probe,
        "--case",
        "handshake/hello",
    )
    assert "0 failed" in protocol.stdout


def _site_target(page: Path, destination: str) -> Path:
    """The file a local link of a page names; the site serves `spec/` beside `docs/`."""
    base = PROJECT_ROOT if page.parent == PROJECT_ROOT else page.parent
    target = (base / destination.split("#", 1)[0]).resolve()
    site_spec = (PROJECT_ROOT / "docs" / "spec").resolve()
    if target.is_relative_to(site_spec):
        return PROJECT_ROOT / "spec" / target.relative_to(site_spec)
    return target


def test_public_links_navigation_code_and_paths_use_public_contracts() -> None:
    configuration = (PROJECT_ROOT / "mkdocs.yml").read_text()
    nav = configuration.split("\nnav:\n", 1)[1]
    assert re.findall(r"^  - ([^:]+):", nav, re.M) == [
        "Home",
        "Tutorial",
        "Guide",
        "Reference",
    ]
    tutorial = nav.split("  - Guide:", 1)[0]
    assert nav.startswith("  - Home: index.md\n  - Tutorial:")
    assert "    - Home: index.md" not in tutorial
    assert "    - Examples: examples.md" in tutorial
    steps = re.findall(r"^ +- (\d+\.\d+) [^:]+: (tutorial/.*\.md)$", tutorial, re.M)
    expected = [(1, 5), (2, 5), (3, 1)]
    assert [number for number, _ in steps] == [
        f"{part}.{step}" for part, count in expected for step in range(1, count + 1)
    ]
    for number, path in steps:
        assert f"\n# {number} " in (PROJECT_ROOT / "docs" / path).read_text()
    guides = nav.split("  - Guide:\n", 1)[1].split("  - Reference:", 1)[0]
    assert re.findall(r"^    - ([^:]+):", guides, re.M) == [
        "Overview",
        "Glossary",
        "Components",
        "Time",
        "State and data",
        "Projects and locks",
        "Runs",
        "Evidence",
        "Sandbox and network",
        "Reproducibility",
        "Testing",
        "Migrate",
    ]
    guide_paths = re.findall(r": (guide/[^\s]+\.md)$", guides, re.M)
    for label, path in re.findall(r"^ +- (.+): (guide/\S+\.md)$", guides, re.M):
        heading = next(
            line
            for line in (PROJECT_ROOT / "docs" / path).read_text().splitlines()
            if line.startswith("# ")
        )
        assert label.strip('"') == heading.removeprefix("# ").split(" {")[0], path
    assert len(guide_paths) == len(set(guide_paths))
    assert set(guide_paths) == {
        page.relative_to(PROJECT_ROOT / "docs").as_posix()
        for page in (PROJECT_ROOT / "docs/guide").rglob("*.md")
    }
    assert re.findall(r": guide/migrate/([^\s]+)\.md$", guides, re.M) == [
        "index",
        "templates",
        "checklist",
    ]
    reference = nav.split("  - Reference:\n", 1)[1]
    assert re.findall(r"^    - ([^:]+):", reference, re.M) == [
        "Reference",
        "Command line",
        "Python API",
        "Formats",
        "Evidence records",
        "Schemas",
        "Conformance",
        "Hosts",
        "Network",
        "Refusal codes",
        "Guarantees and status",
        "API stability",
        "SDK state format",
        "Troubleshooting",
        "Specification",
    ]
    assert re.findall(r": reference/cli/([^\s]+)\.md$", reference, re.M) == [
        "awere",
        "awere-sdk",
        "awere-verify",
    ]
    assert len(re.findall(r": reference/(?:api/|python-api)", reference)) == 8
    assert "    - Specification:\n      - Overview: spec/README.md\n" in reference
    assert "check_paths: true" in configuration
    assert "provider: mike" in configuration

    paths = (
        PROJECT_ROOT / "README.md",
        PROJECT_ROOT / "CONTRIBUTING.md",
        PROJECT_ROOT / "RELEASING.md",
        *sorted((PROJECT_ROOT / "docs").rglob("*.md")),
    )
    for path in paths:
        text = path.read_text()
        assert "Both unresolved paths" not in text
        for destination in _LOCAL_LINK.findall(text):
            target = _site_target(path, destination)
            assert target.exists(), f"broken link in {path}: {destination}"
        for block in _fenced_code(text):
            assert not any(value in block for value in _FORBIDDEN_IMPORTS)
            assert _PRIVATE_MODULE.search(block) is None, (path, block)
        # A page mentions a specification file by a link into the mounted specification.
        if path.is_relative_to(PROJECT_ROOT / "docs"):
            assert re.search(r"`spec/[^`]*\.md`", text) is None, path

    readme = (PROJECT_ROOT / "README.md").read_text()
    assert len(readme.splitlines()) < 125


def test_readme_examples_match_the_tutorial_sessions_and_attendee() -> None:
    readme = (PROJECT_ROOT / "README.md").read_text()
    _install, commands, handler = _fenced_code(readme)
    sessions = PROJECT_ROOT / "docs/tutorial/sessions"
    tutorial = {
        line
        for path in sessions.glob("[1-4].sh")
        for line in path.read_text().splitlines()
    }
    assert {
        line for line in commands.splitlines() if line and not line.startswith("#")
    } <= tutorial
    attendee = example_source("meeting") / "src/meeting/attendee.py"
    # The README shows the method dedented; the class body indents it by four spaces.
    assert textwrap.indent(handler, "    ") in attendee.read_text()


def _public_files() -> list[Path]:
    """The README, every page and snippet of the site, and the specification."""
    candidates = [
        PROJECT_ROOT / "README.md",
        *(PROJECT_ROOT / "docs").rglob("*"),
        *(PROJECT_ROOT / "spec").rglob("*"),
    ]
    tools = PROJECT_ROOT / "docs" / "_tools"
    return sorted(
        path
        for path in candidates
        if path.is_file()
        and path.suffix in {".md", ".sh", ".py", ".json"}
        and not path.is_relative_to(tools)
    )


def test_public_pages_hold_no_internal_text() -> None:
    """No internal study names, test-support commands, dated or owner
    decisions, or the CI's uv override in anything the site or the README shows."""
    found = []
    for path in _public_files():
        name = path.relative_to(PROJECT_ROOT).as_posix()
        text = path.read_text(errors="replace")
        for kind, pattern in _INTERNAL_TEXT.items():
            for number, line in enumerate(text.splitlines(), 1):
                match = pattern.search(line)
                if match:
                    found.append(f"{name}:{number}: {kind}: {match.group(0)!r}")
    assert not found, "\n".join(found)


def test_documentation_tooling_is_nonruntime(
    tmp_path: Path,
    uv_environment: dict[str, str],
) -> None:
    pyproject = (PROJECT_ROOT / "pyproject.toml").read_text()
    metadata = tomllib.loads(pyproject)
    assert metadata["project"]["dependencies"] == ["cryptography>=44"]
    requirements = (PROJECT_ROOT / "docs/_tools/zensical-requirements.txt").read_text()
    assert {"zensical==0.1.3", "pagefind-bin==1.6.0", "mkdocstrings==1.0.8"} <= set(
        requirements.splitlines()
    )

    output = tmp_path / "dist"
    completed = subprocess.run(
        (_uv(uv_environment), "build", "--wheel", "--out-dir", str(output)),
        cwd=PROJECT_ROOT,
        env=uv_environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    wheel = next(output.glob("*.whl"))
    environment = dict(uv_environment)
    environment["PYTHONPATH"] = str(wheel)
    probe = subprocess.run(
        (sys.executable, "-c", "import awere; print(awere.__file__)"),
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    assert wheel.name in probe.stdout


def _sdk_exports() -> set[str]:
    return {
        f"{module_name}.{name}"
        for module_name in API_MODULES
        for name in importlib.import_module(module_name).__all__
    }


def _reference_pages() -> dict[str, set[str]]:
    pages = {}
    for page in sorted((PROJECT_ROOT / "docs/reference/api").glob("*.md")):
        names = set()
        for directive in re.split(r"(?m)^::: ", page.read_text())[1:]:
            path, _, options = directive.partition("\n")
            if path in API_MODULES:
                # Every module directive has an explicit list of public exports.
                names.update(
                    f"{path}.{name}"
                    for name in re.findall(r"(?m)^        - (\w+)$", options)
                )
            else:
                names.add(path)
        pages[page.stem] = names
    return pages


def _check_rendered_api(site: Path) -> None:
    for page, names in _reference_pages().items():
        html = (site / f"reference/api/{page}/index.html").read_text()
        ids = set(re.findall(r'\bid="([^"]+)"', html))
        assert names <= ids, (page, sorted(names - ids))
        assert not re.search(
            r"\b_(Declaration|Bound|Fetches|SyncFetches|Output)\b", html
        )
        assert "__post_init__" not in html


def test_api_reference_lists_only_public_exports() -> None:
    overview = (PROJECT_ROOT / "docs/reference/python-api.md").read_text()
    assert "The public Python interface is `awere_sdk`" in overview
    assert "The Python modules of the `awere` package are\n**internal**" in overview
    names = set().union(*_reference_pages().values())
    exports = _sdk_exports()
    assert exports <= names
    for name in names - exports:
        owner, _, member = name.rpartition(".")
        assert owner in exports
        module, _, target = owner.rpartition(".")
        value = getattr(importlib.import_module(module), target)
        assert member in dict(_public_members(value))


def test_public_sdk_docstrings_start_with_one_sentence() -> None:
    import griffe

    loader = griffe.GriffeLoader(
        search_paths=[PROJECT_ROOT / "packages/awere-sdk/src"],
        allow_inspection=False,
    )
    loader.load("awere_sdk")
    loader.resolve_aliases()
    missing = []

    def check(path: str, docstring: str | None) -> None:
        lines = inspect.cleandoc(docstring or "").splitlines()
        # Inline code can contain punctuation, including abbreviated examples.
        summary = re.sub(r"`[^`]*`", "", lines[0]) if lines else ""
        if not summary.endswith(".") or re.search(r"[.!?] +[A-Z]", summary):
            missing.append(path)
        elif len(lines) > 1 and lines[1]:
            missing.append(path)

    for module_name in API_MODULES:
        module = importlib.import_module(module_name)
        for name in module.__all__:
            path = f"{module_name}.{name}"
            item = loader.modules_collection[path]
            item = item.final_target if isinstance(item, griffe.Alias) else item
            # CLI document models and codecs are covered by the generator's check.
            if item.module.path == "awere_sdk._runs.cli_1":
                continue
            check(path, item.docstring.value if item.docstring else None)
            value = getattr(module, name)
            if inspect.isclass(value):
                for member_name, member in _public_members(value):
                    check(f"{path}.{member_name}", getattr(member, "__doc__", None))

    from awere_sdk.testing import Driver

    check("awere_sdk.testing.Driver.__init__", Driver.__init__.__doc__)
    assert not missing, missing


def _parser_commands(parser: argparse.ArgumentParser) -> Iterator[str]:
    yield parser.prog
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _parser_commands(child)


def test_cli_reference_is_complete_and_current(monkeypatch: pytest.MonkeyPatch) -> None:
    from awere_sdk._authoring.cli import parser as sdk_parser
    from awere_verify.cli import main

    from awere.cli.parser import build_parser

    class ParserCaptured(Exception):
        pass

    parsers = [build_parser(), sdk_parser()]

    def save_parser(parser: argparse.ArgumentParser, *args: object) -> None:
        parsers.append(parser)
        raise ParserCaptured

    with monkeypatch.context() as patch:
        patch.setattr(argparse.ArgumentParser, "parse_args", save_parser)
        with pytest.raises(ParserCaptured):
            main([])

    completed = subprocess.run(
        (sys.executable, "-m", "docs._tools.generate_reference", "--check"),
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    for parser in parsers:
        page = (PROJECT_ROOT / f"docs/reference/cli/{parser.prog}.md").read_text()
        headings = re.findall(r"^## `([^`]+)`$", page, re.M)
        assert list(_parser_commands(parser)) == [parser.prog, *headings]


def test_refusal_reference_matches_codes_the_programs_emit(tmp_path: Path) -> None:
    from docs._tools.generate_reference import check_refusal_codes, refusal_codes
    from docs._tools.refusal_notes import CASES, NOTES, PROTOCOL_CODES

    page = (PROJECT_ROOT / "docs/reference/refusal-codes.md").read_text()
    expected = set(refusal_codes(PROJECT_ROOT))
    assert set(NOTES) | set(CASES) | PROTOCOL_CODES <= expected
    assert not NOTES.keys() & CASES.keys()
    _awere("init", cwd=tmp_path)
    runtime = _awere("show", "spec", "absent", "--json", cwd=tmp_path, expect=2)
    assert json.loads(runtime.stdout)["refusals"][0]["code"] == "spec_not_found"
    assert {
        "spec_not_found",
        "experiment_journal_invalid",
        "component_version_conflict",
        "spec_path_reference",
        "snapshot_unavailable",
        "component_import_failed",
        "project_name_invalid",
        "schema_name_clash",
        "awere_document_missing",
        "awere_document_unexpected",
        "awere_stream_incomplete",
        "config_check_failed",
        "output_below_lower_bound",
    } <= expected
    check_refusal_codes(page, expected)


def test_recorded_reply_documentation_uses_ordered_lists() -> None:
    docs = PROJECT_ROOT / "docs"
    for folder in ("guide", "reference"):
        for path in (docs / folder).rglob("*.md"):
            text = path.read_text().lower()
            assert not re.search(
                r"denies miss|denied miss|without a match is denied", text
            ), path
    for path in (PROJECT_ROOT / "CHANGELOG.md", PROJECT_ROOT / "notes/VOCABULARY.md"):
        assert "awere export recording" not in path.read_text()
    for path in (
        docs / "guide/runs/failures.md",
        docs / "reference/cli/awere.md",
        PROJECT_ROOT / "spec/S7-persistence.md",
        PROJECT_ROOT / "spec/S10-run-control.md",
    ):
        assert (
            "`recording_miss` ends the attempt as failed under every preset"
            in path.read_text()
        )


def test_network_conditions_have_public_refusal_diagnoses() -> None:
    import time
    from types import SimpleNamespace
    from unittest.mock import Mock

    from awere.network import broker, upstream
    from docs._tools.generate_reference import explain, refusal_registry

    emitted = set()
    for data in (
        b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nA",
        b"invalid status\r\n",
    ):
        channel = Mock()
        channel.recv.side_effect = [data, b""]
        result = upstream.exchange(
            channel,
            scheme="http",
            host="service.test",
            request=b"GET / HTTP/1.1\r\n\r\n",
            method="GET",
            max_body=1024,
            deadline=time.monotonic() + 1,
            context=None,
        )
        assert isinstance(result, upstream.Denied)
        emitted.add(result.code)
    broker_stub = SimpleNamespace(_close_query=Mock(), _end_lookup=Mock())
    for resolved in (False, True):
        stub_lookup = Mock(attempts=[], resolved=resolved)
        broker.Broker._ask(broker_stub, stub_lookup)  # ty: ignore[invalid-argument-type]
        emitted.add(broker_stub._end_lookup.call_args.args[1])
    assert emitted == {
        "upstream_response_truncated",
        "upstream_status_line_invalid",
        "name_unresolved",
        "address_refused",
    }
    registry = refusal_registry(PROJECT_ROOT)
    for code in emitted:
        assert explain(code, registry[code][1])


def test_refusal_reference_uses_readable_placeholders() -> None:
    from docs._tools.generate_reference import refusal_page

    page = unescape(refusal_page())
    assert "the standard error output" in page
    assert not re.search(r"\{[A-Z][A-Z0-9_]*\}", page)
    assert " / " not in page
    assert "{id, version}" in page  # Literal notation, not a runtime value.
    entries = page.split('<h3 class="awere-refusal" id="')[1:]
    codes = [entry.partition('"')[0] for entry in entries]
    assert codes == sorted(codes)
    for code, entry in zip(codes, entries, strict=True):
        assert f'<a href="#{code}"><code>{code}</code></a>' in entry
        diagnosis, source = entry.split("\nSource · ")
        assert "**Fix**" in diagnosis and "**Fix**" not in source
        assert "https://github.com/" in source
    running = entries[codes.index("attempt_running")]
    assert running.count("**Fix**") == 1
    assert running.count("\n- ") == 3


def test_refusal_causes_stay_with_their_fixes(tmp_path: Path) -> None:
    from docs._tools.generate_reference import explain
    from docs._tools.refusal_sources import refusal_messages

    source = tmp_path / "runtime.py"
    source.write_text(
        "refuse('test_code', 'reading', 'wrong mode', 'repack')\n"
        "BundleError('test_code', 'duplicate name', 'repack')\n"
        "PoolError('test_code', 'no access', 'check permissions')\n"
        "refuse('test_code', 'reading', 'wrong mode', 'check permissions')\n"
    )
    messages = refusal_messages(tmp_path)["test_code"]["runtime.py"]
    assert explain("test_code", messages) == {
        "Repack.": ["Duplicate name.", "Wrong mode."],
        "Check permissions.": ["No access.", "Wrong mode."],
    }
    assert explain("example", {("reading", "failed", "check {DIRECTORY}")}) == {
        "Check the directory.": ["Failed."]
    }
    with pytest.raises(ValueError, match="example.*refusal_notes"):
        explain("example", {("reading", "{WHY}", "repack")})


def test_refusal_reference_distinguishes_http_and_protocol_chunks() -> None:
    page = (PROJECT_ROOT / "docs/reference/refusal-codes.md").read_text()
    entry = page.split('id="chunk_invalid"', 1)[1].split("Source ·", 1)[0]
    http, protocol = entry.split('<div class="awere-diagnosis" markdown="1">')[1:]
    assert "HTTP" in http and "Content-Length" in http
    assert "host protocol" in protocol and "32-byte digest" in protocol


def test_documented_diagnostic_codes_are_in_the_reference() -> None:
    from docs._tools.generate_reference import check_documented_refusals

    check_documented_refusals(PROJECT_ROOT)


def test_a_documented_diagnostic_must_have_a_reference_entry(tmp_path: Path) -> None:
    from docs._tools.generate_reference import (
        check_documented_refusals,
        refusal_heading,
    )

    reference = tmp_path / "docs/reference"
    (reference / "cli").mkdir(parents=True)
    (reference / "cli/awere-sdk.md").write_text("")
    (reference / "refusal-codes.md").write_text(refusal_heading("known_code"))
    (reference / "troubleshooting.md").write_text(
        "| `known_code` or `unlisted_code` | See the diagnosis. |\n"
    )
    with pytest.raises(ValueError, match="unlisted_code"):
        check_documented_refusals(tmp_path)


def test_guide_includes_parse_without_numeric_line_ranges() -> None:
    from textwrap import dedent

    for page in (PROJECT_ROOT / "docs/guide").rglob("*.md"):
        for include in re.findall(r'--8<-- "([^"]+)"', page.read_text()):
            name, _, section = include.partition(":")
            source = PROJECT_ROOT / name
            if source.suffix == ".svg":
                continue  # Rendered artwork has no code lines.
            text = (
                turn_agent_snippet(PROJECT_ROOT)
                if Path(name) == TURN_AGENT_INCLUDE
                else source.read_text()
            )
            lines = text.splitlines()
            if section:
                assert not re.match(r"\d", section), (page, include)
                starts = [
                    i for i, line in enumerate(lines) if f"[start:{section}]" in line
                ]
                ends = [i for i, line in enumerate(lines) if f"[end:{section}]" in line]
                assert len(starts) == len(ends) == 1, (page, include)
                assert starts[0] < ends[0], (page, include)
                lines = lines[starts[0] + 1 : ends[0]]
            snippet = dedent("\n".join(lines)).strip("\n")
            assert 0 < len(snippet.splitlines()) <= 40, (page, include)
            if source.suffix == ".json":
                assert isinstance(json.loads(snippet), dict), (page, include)
            elif source.suffix == ".py":
                compile(snippet, include, "exec")
            elif source.suffix == ".sh":
                subprocess.run(("bash", "-n"), input=snippet, text=True, check=True)
            elif source.suffix == ".toml":
                tomllib.loads(snippet)

    snippets = PROJECT_ROOT / "docs/_snippets/guides"
    meeting = (
        PROJECT_ROOT
        / "packages/awere-sdk/src/awere_sdk/_authoring/examples/meeting/drafts/meeting-setup.json"
    )
    assert json.loads((snippets / "meeting-components.json").read_text()) == {
        "components": json.loads(meeting.read_text())["components"]
    }
    for name in (
        "chess_agent.py",
        "chess_world.py",
        "chess_schemas.py",
        "gateway_agent.py",
    ):
        path = snippets / name
        compile(path.read_text(), str(path), "exec")


def test_hypotheses_guide_reports_the_fresh_run_vector() -> None:
    verifier = Path(sys.executable).with_name("awere-verify")
    result = subprocess.run(
        (
            str(verifier),
            "spec/vectors/exports/run-export-turn-based-fresh.awere-run",
        ),
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    actual = "\n".join(line.rstrip() for line in result.stdout.splitlines()) + "\n"
    assert actual == (PROJECT_ROOT / "docs/_snippets/out/hypotheses.txt").read_text()


def test_guide_runs_the_in_process_network_fake() -> None:
    subprocess.run(
        (sys.executable, "docs/_snippets/guides/route_fake.py"),
        cwd=PROJECT_ROOT,
        check=True,
    )


def test_offline_route_guide_packs_a_release(tmp_path: Path) -> None:
    fixture = PROJECT_ROOT / "docs/_snippets/guides/offline"
    source = tmp_path / "src/offline"
    source.mkdir(parents=True)
    (source / "__init__.py").touch()
    for name in ("fetcher.py", "schemas.py"):
        shutil.copyfile(fixture / name, source / name)
    shutil.copyfile(fixture / "project.toml", tmp_path / "pyproject.toml")

    sdk = Path(sys.executable).with_name("awere-sdk")
    subprocess.run(
        (str(sdk), "pack", "--component", "offline.fetcher:Fetcher"),
        cwd=tmp_path,
        check=True,
    )
    assert (tmp_path / "build/components/fetcher/manifest.json").is_file()
    assert (tmp_path / "build/schemas/example.offline.config/1.0.json").is_file()
    _awere("release", "check", "build", cwd=tmp_path)
    _awere("init", cwd=tmp_path)
    _awere("install", "build", cwd=tmp_path)
    shutil.copyfile(fixture / "run-spec.json", tmp_path / "run-spec.json")
    _awere("run", "--plan", "run-spec.json", cwd=tmp_path)


def test_schema_sync_guide_records_the_generated_binding(
    tmp_path: Path, uv_environment: dict[str, str]
) -> None:
    snippets = PROJECT_ROOT / "docs/_snippets"
    completed = _run_shell(
        snippets / "guides/schema-sync.sh",
        cwd=tmp_path,
        environment=uv_environment,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    actual = [
        line
        for line in completed.stdout.splitlines()
        if line.startswith(("cached ", "wrote src/"))
    ]
    assert actual == (snippets / "out/schema-sync.txt").read_text().splitlines()
    binding = "turn_based_observation_v1_0.py"
    assert (tmp_path / "demo/src/demo/external" / binding).read_bytes() == (
        snippets / "guides" / binding
    ).read_bytes()
    subprocess.run(
        (
            sys.executable,
            "-c",
            "from demo.external.turn_based_observation_v1_0 import SCHEMA as Observation"
            "\nassert Observation.__name__ == 'Root'",
        ),
        cwd=tmp_path / "demo/src",
        check=True,
    )


def test_schema_versions_guide_packs_and_installs_both_minors(tmp_path: Path) -> None:
    source = PROJECT_ROOT / "docs/_snippets/guides/schema-versions"
    project = tmp_path / "messages"
    shutil.copytree(source, project)
    (project / "src/messages/__init__.py").touch()
    awere_sdk("pack", cwd=project)
    build = project / "build"
    assert not (build / "components").exists()
    schemas = build / "schemas/bob.messages.notice"
    assert {schema.name for schema in schemas.iterdir()} == {"1.0.json", "1.1.json"}
    _awere("release", "check", build, cwd=project)
    _awere("init", cwd=tmp_path)
    _awere("install", build, cwd=tmp_path)
    for version in ("1.0", "1.1"):
        _awere("show", "schema", f"bob.messages.notice@{version}", cwd=tmp_path)


def test_refusal_reference_rejects_a_missing_and_a_stale_code(tmp_path: Path) -> None:
    from docs._tools.generate_reference import (
        check_refusal_codes,
        explain,
        refusal_heading,
    )
    from docs._tools.refusal_sources import refusal_messages

    source = tmp_path / "runtime.py"
    source.write_text(
        "from awere.base.refusing import refuse as stop\n"
        "stop('at_import', 'stop', 'why', 'fix')\n"
        "def run():\n"
        "    stop('new_code', 'stop', 'why', 'fix')\n"
    )
    messages = refusal_messages(tmp_path)
    expected = set(messages)
    assert expected == {"at_import", "new_code"}
    assert explain("new_code", messages["new_code"]["runtime.py"]) == {"Fix.": ["Why."]}
    page = refusal_heading("at_import") + "\n" + refusal_heading("old_code")
    with pytest.raises(ValueError, match="Duplicate refusal code"):
        check_refusal_codes(page + "\n" + refusal_heading("old_code"), expected)
    with pytest.raises(
        ValueError,
        match=r"Missing refusal codes: .*new_code.*Stale refusal codes: .*old_code",
    ):
        check_refusal_codes(page, expected)


def _check_guide_and_concept_budgets(site: Path) -> None:
    from docs._tools.budget import warnings

    messages = [w for w in warnings(site) if w.startswith("guide/")]
    assert not messages, messages


def test_the_status_page_names_the_command_as_the_only_interface() -> None:
    import awere

    assert awere.__all__ == ["__version__"]
    status = (PROJECT_ROOT / "docs/reference/guarantees-and-status.md").read_text()
    assert "The `awere` command is the only external interface" in status
    assert "`awere_sdk.__version__`" in status


def test_pages_refuses_an_older_patch(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("new")
    previous = tmp_path / "previous"
    assert _stage_pages(site, previous, "0.9.12").returncode == 0
    (site / "index.html").write_text("old")
    output = tmp_path / "out"
    assert _stage_pages(site, output, "0.9.9", previous=previous).returncode != 0
    assert not output.exists()


def _wheel_smoke(tmp_path: Path, path: str) -> subprocess.CompletedProcess[str]:
    workflow = (PROJECT_ROOT / ".github/workflows/build.yml").read_text()
    invocation = next(
        line.strip() for line in workflow.splitlines() if "wheel_smoke.sh" in line
    )
    # Exercise the workflow's commands with the checkout's entry points. Keep
    # uv in that environment even after entering the generated meeting project.
    return subprocess.run(
        ["bash", "-ec", invocation.removeprefix("uv run ")],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_WORKSPACE": str(PROJECT_ROOT),
            "PATH": path,
            "UV_NO_SYNC": "1",
            "UV_PYTHON": sys.executable,
            "UV_PROJECT_ENVIRONMENT": sys.prefix,
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_wheel_smoke_stops_on_failed_plan(tmp_path: Path) -> None:
    drafts = tmp_path / "demo/drafts"
    drafts.mkdir(parents=True)
    (drafts / "turn-based-setup.json").touch()
    for name in ("awere", "awere-sdk"):
        command = tmp_path / name
        command.write_text(
            "#!/bin/bash\nif [[ $1 == pack ]]; then\n"
            '  mkdir -p "$2/build"\n  touch "$2/build/awere-release.json"\nfi\n'
            'if [[ $1 == run && " $* " == *" --plan "* ]]; then\n'
            '  echo "run --plan"\n  exit 2\nfi\necho "$1"\n'
        )
        command.chmod(0o755)
    result = _wheel_smoke(tmp_path, str(tmp_path) + ":" + os.environ["PATH"])
    assert result.returncode == 2
    assert result.stdout.splitlines() == ["example", "pack", "install"]
    assert (tmp_path / "demo/plan.json").read_text() == "run --plan\n"
    assert not (tmp_path / "demo/result.json").exists()


def test_stable_pages_depend_on_publication_and_replay() -> None:
    workflows = PROJECT_ROOT / ".github/workflows"
    docs = (workflows / "docs.yml").read_text()
    assert "deploy-pages@" not in docs
    assert "workflow_call:" in docs
    assert docs.count("tools/check.sh step docs") == 1
    release = (workflows / "release.yml").read_text()
    publication, deploy = release.split("\n  documentation:")
    assert (
        "uses: ./.github/workflows/docs.yml" in publication.split("\n  docs-checks:")[1]
    )
    assert "needs: [build, docs-checks]" in publication.split("\n  attest:")[1]
    assert "needs: [prepare, publish]" in publication.split("\n  github-release:")[1]
    assert "needs: [prepare, github-release]" in deploy
    assert "if: needs.prepare.outputs.prerelease == 'false'" in deploy
    assert "test_public_documentation.py" not in release
    assert "release=${GITHUB_REF_NAME#v}" in deploy and '--version "$release"' in deploy

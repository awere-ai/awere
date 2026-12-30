"""Check the visual documentation in the same versioned build readers receive."""

from __future__ import annotations

import gzip
import json
import re
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import pytest

from docs._tools.blocks import INCLUDE
from docs._tools.glossary import definitions, read_glossary
from tests.docs.test_tutorial import PAGES, file_excerpts, included_excerpt
from tests.integration import test_public_documentation as documentation

pytestmark = pytest.mark.integration
uv_environment = documentation.uv_environment
DIAGRAMS = documentation.PROJECT_ROOT / "docs/assets/diagrams"


@pytest.fixture(scope="module")
def site(
    tmp_path_factory: pytest.TempPathFactory, uv_environment: dict[str, str]
) -> Path:
    output = tmp_path_factory.mktemp("visuals") / "site"
    documentation._strict_build(documentation.PROJECT_ROOT, output, uv_environment)
    return output


class PageAssets(HTMLParser):
    """Collect automatically loaded resources, excluding navigation and social metadata."""

    def __init__(self) -> None:
        super().__init__()
        self.resources: list[str] = []
        self.diagrams: list[tuple[str, str]] = []
        self.policy: dict[str, set[str]] = {}
        self.figure_description = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {key: value or "" for key, value in attrs}
        classes = a.get("class", "").split()
        if "awere-figure" in classes and a.get("role") == "img":
            self.figure_description = a.get("aria-labelledby", "")
        if tag == "svg" and "awere-drawing" in classes:
            assert self.figure_description and self.figure_description == a.get(
                "aria-describedby"
            )
            self.diagrams.append(
                (a["aria-labelledby"].removesuffix("-title"), self.figure_description)
            )
            self.figure_description = ""
        if tag == "img" and "assets/diagrams/" in a.get("src", ""):
            self.diagrams.append((Path(a["src"]).stem, a.get("alt", "").strip()))
        if "src" in a:
            self.resources.append(a["src"])
        if tag in {"source", "img"} and "srcset" in a:
            self.resources.extend(
                item.strip().split()[0] for item in a["srcset"].split(",")
            )
        if tag == "link" and set(a.get("rel", "").split()) & {
            "stylesheet",
            "icon",
            "apple-touch-icon",
            "preload",
            "modulepreload",
            "prefetch",
            "preconnect",
            "dns-prefetch",
            "manifest",
        }:
            self.resources.append(a["href"])
        if (
            tag == "meta"
            and a.get("http-equiv", "").lower() == "content-security-policy"
        ):
            for rule in a["content"].split(";"):
                name, *values = rule.split()
                self.policy[name] = set(values)

    def handle_endtag(self, tag: str) -> None:
        if tag == "div":
            self.figure_description = ""


def local(url: str) -> bool:
    parts = urlsplit(url)
    return not parts.netloc and parts.scheme in {"", "data", "blob"}


def test_diagram_titles_descriptions_and_text_alternatives(site: Path) -> None:
    drawings = set()
    for path in DIAGRAMS.glob("*.svg"):
        svg = ElementTree.parse(path).getroot()
        for element, attribute in (
            ("title", "aria-labelledby"),
            ("desc", "aria-describedby"),
        ):
            child = svg.find(f"{{*}}{element}")
            assert child is not None and (child.text or "").strip(), path
            assert child.get("id") and child.get("id") == svg.get(attribute), path
        drawings.add(path.stem)
    used = set()
    for path in site.rglob("*.html"):
        page = PageAssets()
        page.feed(path.read_text())
        for name, alt in page.diagrams:
            assert name in drawings and alt, (path, name, alt)
            used.add(name)
    assert used == drawings and used


def test_site_resources_stay_local(site: Path) -> None:
    for path in site.rglob("*.html"):
        page = PageAssets()
        page.feed(path.read_text())
        assert all(local(url) for url in page.resources), (path, page.resources)
        # Also cover dynamically generated URLs, including fetch, workers and modules.
        assert page.policy.get("default-src") == {"'self'"}, path
        for sources in page.policy.values():
            assert sources <= {
                "'self'",
                "'unsafe-inline'",
                "'wasm-unsafe-eval'",
                "data:",
                "blob:",
            }, (path, sources)
    for path in site.rglob("*.css"):
        css = path.read_text()
        urls = re.findall(r"""url\(\s*['"]?([^)'"]+)""", css)
        urls.extend(re.findall(r"""@import\s+['"]([^'"]+)""", css))
        assert all(local(url) for url in urls), path


def test_section_cards(site: Path) -> None:
    for section in ("tutorial", "guide/migrate", "reference"):
        page = (site / section / "index.html").read_text()
        cards = page.split('class="awere-directory">', 1)[1].split("</ul>", 1)[0]
        assert cards.count("<li>") >= 3
        assert 'class="awere-reading"' not in page
        if section == "tutorial":
            assert not re.search(r'<a href="[^"]+">\d+ ', cards)
            assert 'class="awere-term"' not in cards
        if section == "reference":
            assert all(
                '<a href="' in card
                for card in re.findall(r"<li>(.*?)</li>", cards, re.S)
            )
        else:
            assert cards.count("<li>") == cards.count("<a href=") - cards.count(
                'class="awere-term"'
            )


def test_recorded_output_disclosures(site: Path) -> None:
    html = (site / "tutorial/restore-and-derive/index.html").read_text()
    disclosures = re.findall(
        r'<details class="awere-output"([^>]*)>(.*?)</details>', html, re.S
    )
    assert len(disclosures) == 3
    assert all(re.search(r"\bopen\b", attributes) for attributes, _ in disclosures)
    blocks = [
        unescape(re.sub(r"<[^>]*>", "", block)).splitlines()
        for _, section in disclosures
        if "<summary>" in section
        for block in re.findall(r"<code>(.*?)</code>", section, re.S)
    ]
    for name in ("3-restore.txt", "3-lineage.txt", "3-evidence.txt"):
        source = documentation.PROJECT_ROOT / "docs/_snippets/out" / name
        assert source.read_text().splitlines() in blocks, name


def test_glossary_pages(site: Path) -> None:
    source = (documentation.PROJECT_ROOT / "docs/guide/glossary.md").read_text()
    _, *parts = re.split(r"^## (.+) \{ #([\w-]+) \}$", source, flags=re.M)
    expected = sorted(
        zip(parts[::3], parts[1::3], parts[2::3], strict=True),
        key=lambda entry: entry[0].casefold(),
    )
    root = "/guide/glossary/"
    index_file = site / "guide/glossary/index.html"
    index = index_file.read_text()
    article = index.split("<article", 1)[1].split("</article>", 1)[0]
    groups = re.findall(
        r'<p class="awere-glossary-letter"[^>]*>([A-Z])</p>(.*?)</section>',
        article,
        re.S,
    )
    assert [letter for letter, _ in groups] == sorted(
        {term[0].upper() for term, _, _ in expected}
    )
    assert len(re.findall(r"<li><a ", article)) == len(expected)
    for letter, group in groups:
        links = re.findall(
            r'<li><a href="([^"]+)" id="([^"]+)">([^<]+)</a></li>', group
        )
        assert [
            (urljoin(root, href), key, unescape(term)) for href, key, term in links
        ] == [
            (f"{root}{key}/", key, term)
            for term, key, _ in expected
            if term[0].upper() == letter
        ]
    assert "<details" not in article and "More in " not in article
    assert 'src="../../_theme/glossary.js"' in index
    assert "location.replace(term.href)" in (site / "_theme/glossary.js").read_text()
    assert {file.parent.name for file in index_file.parent.glob("*/index.html")} == {
        key for _, key, _ in expected
    }

    for term, key, body in expected:
        page = (index_file.parent / key / "index.html").read_text()
        assert f"<title>{escape(term)} - AWERE</title>" in page
        assert 'docs/guide/glossary.md" title="Edit this page"' in page
        article = page.split("<article", 1)[1].split("</article>", 1)[0]
        assert f'<h1 id="{key}">{escape(term)}</h1>' in article
        paragraphs = re.findall(r"<p>(.*?)</p>", article, re.S)
        prose = [
            " ".join(unescape(re.sub(r"<[^>]+>", "", paragraph)).split())
            for paragraph in paragraphs
        ]
        source_paragraphs = [
            " ".join(
                re.sub(r"^\[([^]]+)\]\([^)]+\)$", r"\1", paragraph)
                .replace("`", "")
                .split()
            )
            for paragraph in body.strip().split("\n\n")
        ]
        assert prose == [*source_paragraphs, "Back to glossary"], key
        more, back = (
            re.findall(r'href="([^"]+)"', paragraph)[0] for paragraph in paragraphs[-2:]
        )
        more_in = urlsplit(urljoin(f"{root}{key}/", more))
        assert (site / more_in.path.lstrip("/") / "index.html").is_file()
        assert urljoin(f"{root}{key}/", back) == root

    for file in site.rglob("*.html"):
        assert not re.search(
            r'href="[^"#]*glossary/(?:index\.html)?#', file.read_text()
        ), file

    indexed = {}
    for file in (site / "pagefind/fragment").glob("*.pf_fragment"):
        fragment = json.loads(
            gzip.decompress(file.read_bytes()).removeprefix(b"pagefind_dcd")
        )
        url = urlsplit(fragment["url"]).path.removeprefix("/0.9")
        if url.startswith(root):
            indexed[url] = fragment["meta"]["title"]
    assert indexed == {f"{root}{key}/": term for term, key, _ in expected}


def test_readme_lockups_use_public_assets() -> None:
    root = documentation.PROJECT_ROOT
    prefix = "https://raw.githubusercontent.com/awere-ai/awere/main/"
    for path in [root / "README.md", *root.glob("packages/*/README.md")]:
        header = re.match(
            r'(?:<div align="center">\s*)?<picture>(.*?)</picture>',
            path.read_text(),
            re.S,
        )
        assert header, path
        picture = header[1]
        assert 'media="(prefers-color-scheme: dark)"' in picture
        assert 'alt="AWERE"' in picture
        for attr, variant in (("srcset", "reverse"), ("src", "color")):
            asset = f"docs/_theme/brand/awere-horizontal-{variant}.svg"
            urls = [prefix + asset]
            if path == root / "README.md":
                urls.append(asset)  # The root README can use relative asset links.
            assert any(f'{attr}="{url}"' in picture for url in urls)
            assert (root / asset).is_file()


def test_browser_requests_stay_on_site(site: Path) -> None:
    pytest.importorskip(
        "playwright.sync_api", reason="Browser audit requires Playwright and Chromium"
    )
    from tests.docs.visual_browser import check_browser

    check_browser(site)


def test_narrow_browser_layout(site: Path) -> None:
    pytest.importorskip(
        "playwright.sync_api", reason="Narrow layout audit requires Chromium"
    )
    from tests.docs.visual_browser import check_narrow_browser

    check_narrow_browser(site)


def test_glossary_in_browser(site: Path) -> None:
    pytest.importorskip(
        "playwright.sync_api", reason="Glossary audit requires Chromium"
    )
    from tests.docs.visual_browser import check_glossary_browser

    check_glossary_browser(site)


def test_mark_in_browser(site: Path) -> None:
    pytest.importorskip("playwright.sync_api", reason="Mark audit requires Chromium")
    from tests.docs.visual_browser import check_mark_browser

    check_mark_browser(site)


def test_home_icons(site: Path) -> None:
    home = (site / "index.html").read_text()
    icons = {"search.svg": "any"}
    for size in (48, 96, 192):
        icons[f"search-{size}.png"] = f"{size}x{size}"
    for name, size in icons.items():
        assert f'_theme/brand/{name}" sizes="{size}"' in home
        assert (site / "_theme/brand" / name).is_file()
    assert home.index("search.svg") < home.index("favicon.svg")


def test_blocks_and_icons(site: Path) -> None:
    page = (site / "tutorial/change-a-parameter/index.html").read_text()
    for kind, title in (
        ("command", "Terminal"),
        ("file", "drafts/meeting-setup.json"),
        ("output", "Output"),
    ):
        copy = {"command": " copy", "file": " awere-edit", "output": ""}[kind]
        assert (
            f'class="awere-{kind}{copy} highlight"><span class="filename">{title}</span>'
            in page
        )
    assert 'class="edit-removed"' in page and 'class="edit-added"' in page
    assert 'class="awere-visually-hidden">Removed ' in page
    assert 'class="awere-visually-hidden">Added ' in page
    assert 'class="awere-reading">About 5 minutes · after step 1.1' in page
    assert 'class="awere-term" target="_blank" rel="noopener"' in page
    model = (site / "tutorial/use-a-language-model/index.html").read_text()
    credential = definitions(read_glossary(PAGES.parent / "guide/glossary.md"))[
        "credential"
    ]
    assert f'aria-description="{escape(credential)} Opens in a new tab."' in model
    branch = (site / "tutorial/restore-and-derive/index.html").read_text()
    assert branch.count('id="meeting-runs-title"') == 1
    assert "run-timeline-title" not in branch
    assert "from the start" in branch
    assert "Ben remembers 1 message" in branch
    assert "Ben is free on Wednesday" in branch
    out = documentation.PROJECT_ROOT / "docs/_snippets/out"
    cut, _, time, *_ = (out / "3-checkpoints.txt").read_text().split()
    said = (out / "1-evidence.txt").read_text().splitlines()
    before = sum(float(line.split()[0]) < float(time) for line in said)
    assert f"checkpoint {cut}<" in branch
    assert f"Checkpoint {cut} is saved after message {before}," in branch
    for step in ("3-restore", "3-derive", "3-calendar"):
        transcript = (out / f"{step}.txt").read_text()
        name = transcript.split("started run ")[1].splitlines()[0]
        assert name in branch
    for evidence in ("1-evidence", "3-evidence", "3-calendar"):
        result = json.loads(
            (out / f"{evidence}.txt").read_text().splitlines()[-1].split("room  ")[1]
        )
        assert f"{result['day']} · {result['messages']} messages" in branch
    help_page = (site / "reference/cli/awere/index.html").read_text()
    assert (
        'class="awere-help highlight"><span class="filename">Help</span>' in help_page
    )
    assert 'class="awere-output highlight"' not in help_page
    guide = (site / "guide/components/component/index.html").read_text()
    assert (
        'class="awere-layout highlight"><span class="filename">Project layout' in guide
    )
    assert page.count('rel="icon"') == 2
    assert 'favicon.ico" sizes="32x32"' in page
    assert 'favicon.svg"' in page


def test_edit_copy_and_line_numbers_match_the_session(site: Path) -> None:
    from docs._tools.blocks import load_edit_lines
    from docs._tools.sessions import OUTPUT
    from docs.tutorial.sessions.edit import EDIT, TUTORIAL, split_edit

    starts = load_edit_lines(OUTPUT)
    docs = TUTORIAL.parent
    for page in (*TUTORIAL.glob("*.md"), docs / "guide/projects/author-loop.md"):
        expected = EDIT.findall(page.read_text())
        if not expected:
            continue
        html = (
            site / page.relative_to(docs).with_suffix("") / "index.html"
        ).read_text()
        blocks = re.findall(
            r'<div class="awere-file awere-edit highlight">.*?<code>(.*?)</code>',
            html,
            re.S,
        )
        for block, (name, _, edit, source) in zip(blocks, expected, strict=True):
            before, result = split_edit(source) if edit else (source, source)
            number = starts[name]
            # Follow the copy button's selection of whole highlighted lines.
            lines = []
            for line, row in zip(block.splitlines(), source.splitlines(), strict=True):
                numbers = re.findall(
                    r'class="edit-line-number" aria-hidden="true" data-line="(\d+)"',
                    line,
                )
                if not edit or not before or not row.startswith("+"):
                    assert numbers == [str(number)], (page, name)
                    number += 1
                else:
                    assert not numbers, (page, name)
                if line.startswith('<span class="edit-removed">'):
                    continue
                line = line.replace(
                    '<span class="awere-visually-hidden">Added </span>', ""
                )
                lines.append(unescape(re.sub("<[^>]+>", "", line)))
            assert "\n".join(lines) + "\n" == result, page

    excerpt_page = (site / "tutorial/how-a-component-works/index.html").read_text()
    assert "edit-line-number" not in excerpt_page


def test_output_colours_keep_the_transcript_text(site: Path) -> None:
    from docs._tools.sessions import OUTPUT

    page = (site / "tutorial/restore-and-derive/index.html").read_text()
    blocks = re.findall(
        r'<div class="awere-output highlight">.*?<code>(.*?)</code>', page, re.S
    )
    table = next(block for block in blocks if "CHECKPOINTS" in block)
    assert '<span class="awere-sgr-bold">' in table
    assert '<span class="awere-sgr-green">succeeded</span>' in table
    assert unescape(re.sub("<[^>]+>", "", table)) == (OUTPUT / "3-runs.txt").read_text()

    page = (site / "tutorial/export-and-verify/index.html").read_text()
    blocks = re.findall(
        r'<div class="awere-output highlight">.*?<code>(.*?)</code>', page, re.S
    )
    for name in ("4-verify-run.txt", "4-verify-experiment.txt"):
        assert (OUTPUT / name).read_text() in [
            unescape(re.sub("<[^>]+>", "", block))
            for block in blocks
            if "awere-sgr-" not in block
        ]
    for path in ("guide/projects/author-loop", "reference/cli/awere"):
        assert "awere-sgr-" not in (site / path / "index.html").read_text()


def test_edit_requires_a_recorded_line(tmp_path: Path) -> None:
    from docs._tools.blocks import blocks

    page = Path("tutorial/example.md")
    for suffix in ("", " edit"):
        text = (
            f'<!-- edit example -->\n```python title="example.py"{suffix}\n+x = 1\n```'
        )
        with pytest.raises(
            ValueError, match="missing recorded line for edit 'example'"
        ):
            blocks(text, page, tmp_path, {})


def test_each_numbered_step_shows_command_results(site: Path) -> None:
    tutorial = site / "tutorial"
    pages = {
        path: html
        for path in sorted(tutorial.glob("*/index.html"))
        if re.search(r"<h1[^>]*>\s*[1-9]\d*(?:\.\d+)*\s", html := path.read_text())
    }
    assert pages, "No numbered tutorial pages found"
    model_page = tutorial / "use-a-language-model/index.html"
    assert model_page in pages
    live_command = False
    quiet = ("cd ", "mkdir ", "cp ", "pip install -q ", "uv pip install -q ")

    for path, html in pages.items():
        boxes = [
            (m[1] or "expected", unescape(re.sub(r"<[^>]*>", "", m[2] or m[3] or "")))
            for m in re.finditer(
                r'<div class="awere-(command|file|output)[^"]* highlight">.*?<code>(.*?)</code>'
                r'|<p class="awere-expected">(.*?)</p>',
                html,
                re.S,
            )
        ]
        assert any(kind == "command" for kind, _ in boxes), path
        for index, (kind, body) in enumerate(boxes):
            if kind != "command":
                continue
            commands = body.splitlines()
            assert commands, path
            if all(line.startswith(quiet) for line in commands):
                continue
            if path == model_page and any(
                " --credential " in command for command in commands
            ):
                live_command = True
            assert index + 1 < len(boxes) and boxes[index + 1][0] in {
                "output",
                "expected",
            }, (
                path,
                commands,
            )
            result = boxes[index + 1][1]
            assert result.removeprefix("Expected result ·").strip(), (path, commands)
    assert live_command, model_page


def test_tutorial_outputs_have_readings(site: Path) -> None:
    seen = 0
    for path in (site / "tutorial").glob("*/index.html"):
        html = path.read_text()
        outputs = re.finditer(
            r'<div class="awere-output[^"]* highlight">.*?</pre>\s*</div>',
            html,
            re.S,
        )
        for output in outputs:
            seen += 1
            following = html[output.end() :]
            assert re.match(r"\s*(?:</details>\s*)?<p>\S", following), (
                path.parent.name,
                output[0],
            )
    assert seen


def test_spec_lists_match_commonmark(
    site: Path, uv_environment: dict[str, str]
) -> None:
    import subprocess

    subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "--with",
            "markdown-it-py==4.3.0",
            "python",
            "tests/docs/spec_lists.py",
            str(site),
        ],
        cwd=documentation.PROJECT_ROOT,
        env=uv_environment,
        check=True,
    )


def test_tutorial_line_lengths(site: Path) -> None:
    # The code blocks wrap these commands visually while keeping each on one shell line.
    long_commands = re.compile(
        r"awere derive meeting-setup cp-1-1 -c ben-forgets --name ben-copy --allow-no-sandbox"
        r"|awere install docker\.io/library/python@sha256:[0-9a-f]{64}"
        r"|awere run drafts/model-live\.json --name my-live --credential provider=OPENROUTER_API_KEY"
    )
    for page in (site / "tutorial").glob("*/index.html"):
        # Verbatim excerpts keep their original width and indentation.
        original_lines = set()
        for _, body in file_excerpts(PAGES / f"{page.parent.name}.md"):
            snippet = INCLUDE.fullmatch(body.strip())
            original_lines.update(
                (included_excerpt(snippet) if snippet else body).splitlines()
            )
        for kind, code in re.findall(
            r'<div class="awere-(command|file)[^"]* highlight">.*?<code>(.*?)</code>',
            page.read_text(),
            re.S,
        ):
            code = re.sub(r'<span class="awere-visually-hidden">.*?</span>', "", code)
            for line in unescape(re.sub(r"<[^>]*>", "", code)).splitlines():
                assert (
                    len(line) <= 72
                    or (kind == "file" and line in original_lines)
                    or (kind == "command" and long_commands.fullmatch(line))
                ), (page, line)

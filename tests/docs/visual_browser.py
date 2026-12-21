"""Audit a built site in headless Chromium or capture its visual review pages."""

from __future__ import annotations

import argparse
import mimetypes
import os
from importlib import import_module
from pathlib import Path
from urllib.parse import unquote, urlsplit

ORIGIN = "https://awere.test"
MOUNT = "/0.9/"
REVIEW = {
    "home": "",
    "tutorial": "tutorial/restore-and-derive/",
    "component": "guide/components/schemas-and-config/",
    "spec": "spec/S7-persistence/",
    "guide": "guide/projects/",
    "concepts": "guide/time/",
}


def check_glossary(page) -> None:
    url = ORIGIN + MOUNT + "guide/glossary/"
    page.goto(url)
    assert page.locator(".awere-glossary a").count() > 0
    assert page.locator(".md-sidebar--secondary").is_hidden()
    columns = page.locator(".awere-glossary-group ul").first
    measure = "el => getComputedStyle(el).gridTemplateColumns.split(' ').length"
    assert columns.evaluate(measure) > 2
    page.set_viewport_size({"width": 390, "height": 844})
    assert columns.evaluate(measure) in (1, 2)
    page.set_viewport_size({"width": 1440, "height": 1000})

    page.get_by_role("link", name="Seed", exact=True).press("Enter")
    page.wait_for_url(url + "seed/")
    assert page.get_by_role("heading", name="Seed", exact=True).is_visible()
    sidebar = page.locator(".md-nav--primary")
    assert sidebar.locator("a.md-nav__link--active").inner_text().strip() == "Glossary"
    assert sidebar.get_by_role("link", name="Seed", exact=True).count() == 0
    page.get_by_role("link", name="Back to glossary").click()
    page.wait_for_url(url)
    page.goto(url + "#seed")
    page.wait_for_url(url + "seed/")
    page.goto(url + "#run")
    page.wait_for_url(url + "run/")

    for term in ("seed", "run"):
        page.locator(".md-header .awere-header-search").click()
        page.locator("#awere-search input").fill(term)
        link = page.locator(f'.awere-search-results a[href="{url}{term}/"]')
        link.click()
        page.wait_for_url(f"{url}{term}/")


def check_glossary_browser(site: Path) -> None:
    playwright = import_module("playwright.sync_api")
    external: set[str] = set()
    serve = site_handler(site, external)
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("AWERE_CHROMIUM"))
        page = browser.new_page(
            viewport={"width": 1440, "height": 1000}, reduced_motion="reduce"
        )
        page.route("**/*", serve)
        check_glossary(page)
        static = browser.new_page(java_script_enabled=False)
        static.route("**/*", serve)
        url = ORIGIN + MOUNT + "guide/glossary/"
        static.goto(url + "#seed")
        static.wait_for_url(url + "#seed")
        static.get_by_role("link", name="Seed", exact=True).click()
        static.wait_for_url(url + "seed/")
        assert static.get_by_role("heading", name="Seed", exact=True).is_visible()
        browser.close()
    assert not external, external


def check_explorer(page) -> None:
    """Check the same timeline on the landing page and in the Tutorial."""
    page.set_viewport_size({"width": 1440, "height": 900})
    assert not page.locator(".md-tabs__item--active, .md-sidebar:visible").count()
    overview = page.locator(".awere-install .awere-command:visible")
    assert overview.evaluate("el => el.getBoundingClientRect().bottom <= innerHeight")
    motion = Path(__file__).with_name("explorer_browser.js").read_text()
    warehouse = page.locator('.awere-explorer [data-example="warehouse"]')
    assert warehouse.locator(".study-view:visible").count() == 1
    play = warehouse.locator("[data-play]")
    play.click()
    assert play.inner_text() == "Pause"
    page.wait_for_function(
        """() => document.querySelector('.study-rail [role=slider]').ariaValueNow !== '1'""",
        timeout=6000,
    )
    play.click()
    assert play.inner_text() == "Play"
    for location in ("", "examples/"):
        if location:
            page.goto(ORIGIN + MOUNT + location, wait_until="networkidle")
        for width, height in ((1440, 900), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            for name in ("warehouse", "meeting", "chess"):
                page.get_by_role("tab", name=name.title(), exact=True).click()
                panel = page.locator(f'.awere-explorer [data-example="{name}"]')
                # A story starts with one line. The branch gets its own slider.
                original = panel.locator("[role=slider]").first
                branch = panel.locator("[role=slider]").last
                panel.locator(".study-lines svg").wait_for()
                original.press("Home")
                original.press("ArrowRight")
                assert original.get_attribute("aria-valuenow") == "2"
                original.press("ArrowLeft")
                assert original.get_attribute("aria-valuenow") == "1"
                assert branch.is_hidden()
                # A click beyond the steps already run does nothing.
                rail = panel.locator(".study-rail").bounding_box()
                page.mouse.click(rail["x"] + rail["width"] - 20, rail["y"] + 27)
                assert original.get_attribute("aria-valuenow") == "1"
                original.press("End")
                original.press("ArrowRight")
                assert branch.is_visible()
                assert branch.evaluate("el => el === document.activeElement")
                assert "Changed" in branch.get_attribute("aria-label")
                branch.press("End")
                original.scroll_into_view_if_needed()
                for run, slider, other in (
                    (0, original, branch),
                    (1, branch, original),
                ):
                    before = other.get_attribute("aria-valuenow")
                    nodes = panel.locator(f'[data-line="{run}"] rect[data-index]')
                    start, end = (
                        node.bounding_box() for node in (nodes.first, nodes.last)
                    )
                    page.mouse.move(start["x"] + 2, start["y"] + 2)
                    page.mouse.down()
                    first = int(nodes.first.get_attribute("data-index"))
                    assert slider.get_attribute("aria-valuenow") == str(first + 1)
                    # A drag stays with its line, even over the other one.
                    page.mouse.move(end["x"] + 4, start["y"] + 60 - 120 * run, steps=12)
                    page.mouse.up()
                    assert slider.get_attribute(
                        "aria-valuenow"
                    ) == slider.get_attribute("aria-valuemax")
                    assert other.get_attribute("aria-valuenow") == before
                # The script follows the story from a fresh page.
                modes = ["reduce"]
                if width == 1440 and not location:
                    modes.append("no-preference")
                for mode in modes:
                    page.emulate_media(reduced_motion=mode)
                    page.reload(wait_until="networkidle")
                    page.get_by_role("tab", name=name.title(), exact=True).click()
                    panel.locator(".study-lines svg").wait_for()
                    panel.evaluate(motion)
                page.emulate_media(reduced_motion="reduce")
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= innerWidth"
                )
    page.set_viewport_size({"width": 1440, "height": 900})


def check_review_layout(page) -> None:
    page.goto(ORIGIN + MOUNT + REVIEW["guide"], wait_until="networkidle")
    page.evaluate("document.fonts.ready")
    link = page.locator(".md-header__source a")
    assert link.is_visible() and link.inner_text().strip() == "awere-ai/awere"
    assert link.locator("span").last.evaluate("el => el.scrollWidth <= el.clientWidth")
    directory = page.locator(".awere-drawing text").filter(has_text="experiment.json")
    ratio = directory.evaluate("""el => {
        const body = getComputedStyle(el.closest("article")).fontSize;
        return parseFloat(getComputedStyle(el).fontSize) * el.getScreenCTM().a / parseFloat(body);
    }""")
    assert 0.8 <= ratio <= 1.15, ratio

    page.goto(ORIGIN + MOUNT + REVIEW["home"], wait_until="networkidle")
    check_explorer(page)
    page.emulate_media(reduced_motion="no-preference")
    page.goto(ORIGIN + MOUNT + REVIEW["home"], wait_until="networkidle")
    # The mark in the header is not part of the link to Home.
    page.goto(ORIGIN + MOUNT + REVIEW["guide"], wait_until="networkidle")
    drawn = page.locator(".md-header .md-logo svg g").first.bounding_box()
    page.mouse.move(drawn["x"] + 4, drawn["y"] + 4)
    page.mouse.down()
    page.wait_for_timeout(600)
    page.mouse.up()
    page.locator(".awere-mark-motion canvas[data-moving]").wait_for()
    page.mouse.click(drawn["x"] + 4, drawn["y"] + 4)
    page.wait_for_timeout(300)
    assert page.url.endswith(REVIEW["guide"])
    name = page.locator(".md-header .md-logo").bounding_box()
    page.mouse.click(name["x"] + name["width"] - 30, name["y"] + name["height"] / 2)
    page.wait_for_url(ORIGIN + MOUNT + REVIEW["home"])
    page.wait_for_load_state("networkidle")
    large = page.locator(".awere-mark button")
    pixels = "el => el.querySelector('canvas').toDataURL()"
    at_rest = large.evaluate(pixels)
    large.hover()
    page.mouse.down()
    page.wait_for_timeout(600)
    page.mouse.up()
    page.wait_for_timeout(300)
    assert large.evaluate(pixels) != at_rest
    page.wait_for_timeout(4500)
    assert large.evaluate(pixels) == at_rest
    page.emulate_media(reduced_motion="reduce")
    page.goto(ORIGIN + MOUNT + REVIEW["home"], wait_until="networkidle")
    assert page.locator(".awere-mark svg").is_visible() and not large.count()

    page.goto(ORIGIN + MOUNT + REVIEW["tutorial"], wait_until="networkidle")
    page.evaluate("document.fonts.ready")
    figure = page.locator('[aria-labelledby="meeting-runs-title"]')
    assert figure.is_visible()
    page.goto(ORIGIN + MOUNT + REVIEW["component"], wait_until="networkidle")
    sidebar = page.locator(".md-nav--primary")
    assert sidebar.locator("a.md-nav__link--active").first.is_visible()
    group = sidebar.locator('label[role="button"][aria-expanded="false"]:visible').first
    control = page.locator("#" + group.get_attribute("id"))
    control.press("Enter")
    assert control.get_attribute("aria-expanded") == "true"
    control.press("Space")
    assert control.get_attribute("aria-expanded") == "false"

    page.set_viewport_size({"width": 390, "height": 844})
    for location, selector in [
        (REVIEW["home"], ".awere-install pre:visible"),
        (REVIEW["tutorial"], "article pre:visible"),
    ]:
        page.goto(ORIGIN + MOUNT + location, wait_until="networkidle")
        block = page.locator(selector).first
        block.locator(".md-code__nav").wait_for()
        assert block.evaluate("""pre => {
            const code = pre.querySelector("code").getBoundingClientRect();
            return code.right <= pre.querySelector(".md-code__nav").getBoundingClientRect().left;
        }""")
    assert figure.is_visible()
    assert figure.evaluate("el => el.getBoundingClientRect().right <= innerWidth")
    edit = page.locator("article [rel~=edit]")
    assert edit.get_attribute("target") == "_blank"
    assert "opens in a new tab" in edit.get_attribute("aria-label")
    assert not edit.locator(".awere-new-tab").count()
    for box in page.locator(
        ".highlight.awere-file, .highlight.awere-output:visible"
    ).all():
        assert box.evaluate("""el => {
            const title = el.querySelector(".filename");
            const pre = el.querySelector("pre");
            return [title, pre].every(child => {
                const style = getComputedStyle(child);
                return style.marginTop === "0px" && style.marginBottom === "0px";
            });
        }""")
    external = page.locator("article a[href*='guide/runs/']").first
    assert external.get_attribute("target") == "_blank"
    assert "noopener" in external.get_attribute("rel").split()
    assert "opens in a new tab" in external.text_content()
    assert not page.locator("article a[href*='export-and-verify']").first.get_attribute(
        "target"
    )
    assert not page.locator(".awere-output .md-code__nav").count()
    page.locator('.md-header label[for="__drawer"]').first.click()
    sidebar.locator(".awere-nav-title").last.wait_for()
    assert sidebar.locator(".awere-nav-title:visible").count() == 2
    page.locator(".md-overlay").click(position={"x": 330, "y": 400})
    disclosure = page.locator("details").filter(has_text="Where the branch started")
    disclosure.locator("summary").click()
    for code in disclosure.locator("pre > code").all():
        assert code.evaluate("el => el.scrollWidth <= el.clientWidth + 1")


def site_handler(site: Path, external: set[str]):
    def serve(route) -> None:
        url = urlsplit(route.request.url)
        if url.scheme in {"data", "blob"}:
            route.continue_()
        elif url.scheme != "https" or url.netloc != "awere.test":
            external.add(route.request.url)
            route.abort()
        elif url.path == "/versions.json":
            route.fulfill(
                json=[{"version": "0.9", "title": "0.9", "aliases": ["latest"]}]
            )
        elif url.path.startswith(MOUNT):
            path = site / unquote(url.path.removeprefix(MOUNT))
            if path.is_dir():
                path /= "index.html"
            if path.is_file() and path.resolve().is_relative_to(site.resolve()):
                mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
                route.fulfill(path=path, content_type=mime)
            else:
                route.fulfill(status=404, body="Missing page")
        else:
            route.fulfill(status=404, body="Unknown mount")

    return serve


def check_browser(site: Path, screenshots: Path | None = None) -> None:
    """Serve the build from disk at a versioned test origin, intercepting every request."""
    external: set[str] = set()
    serve = site_handler(site, external)

    playwright = import_module("playwright.sync_api")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("AWERE_CHROMIUM"))
        modes = [("light", "light", 1440, 1000)]
        if screenshots:
            screenshots.mkdir(parents=True, exist_ok=True)
            modes.extend([("dark", "dark", 1440, 1000), ("phone", "light", 390, 844)])
        for mode, scheme, width, height in modes:
            context = browser.new_context(
                viewport={"width": width, "height": height},
                color_scheme=scheme,
                reduced_motion="reduce",
                service_workers="block",
            )
            context.route("**/*", serve)
            page = context.new_page()
            if screenshots:
                pages = REVIEW.items()
            else:
                pages = [
                    (str(p), p.relative_to(site).as_posix())
                    for p in site.rglob("*.html")
                ]
            for name, location in pages:
                page.goto(ORIGIN + MOUNT + location, wait_until="networkidle")
                page.evaluate("document.fonts.ready")
                if screenshots:
                    page.screenshot(
                        path=screenshots / f"{name}-{mode}.png", animations="disabled"
                    )
            if not screenshots:
                page.goto(ORIGIN + MOUNT, wait_until="networkidle")
                page.locator(".md-header .awere-header-search").click()
                page.locator("#awere-search input").fill("checkpoint")
                page.locator(".awere-search-results a").first.wait_for()
                check_review_layout(page)
            context.close()
        browser.close()
    # Every page resource must be served from the built site.
    if external:
        raise AssertionError(f"External site requests: {sorted(external)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    check_browser(args.site, args.screenshots)

"""Audit a built site in headless Chromium or capture its visual review pages."""

from __future__ import annotations

import argparse
import mimetypes
import os
from datetime import UTC, datetime, timedelta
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
NARROW_REVIEW = (
    "",
    "examples/",
    "tutorial/",
    "tutorial/how-a-component-works/",
    "tutorial/restore-and-derive/",
    "tutorial/use-a-language-model/",
    "guide/",
    "guide/components/",
    "guide/components/dynamic-instances/",
    "guide/components/schemas-and-config/",
    "guide/evidence/",
    "guide/projects/",
    "guide/projects/lock/",
    "guide/projects/run-specs/",
    "guide/reproducibility/",
    "guide/runs/",
    "guide/runs/failures/",
    "guide/runs/plan-and-run/",
    "guide/runs/restore-derive-rerun/",
    "guide/sandbox/",
    "guide/sandbox/routes-and-credentials/",
    "guide/time/",
    "reference/cli/awere/",
    "reference/refusal-codes/",
    "spec/S7-persistence/",
)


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
                for run, slider, other in (
                    (0, original, branch),
                    (1, branch, original),
                ):
                    slider.evaluate(
                        "el => el.scrollIntoView({block: 'center', behavior: 'instant'})"
                    )
                    before = other.get_attribute("aria-valuenow")
                    nodes = panel.locator(f'[data-line="{run}"] rect[data-index]')
                    start, end = (
                        node.bounding_box() for node in (nodes.first, nodes.last)
                    )
                    page.mouse.move(
                        start["x"] + start["width"] / 2,
                        start["y"] + start["height"] / 2,
                    )
                    page.mouse.down()
                    first = int(nodes.first.get_attribute("data-index"))
                    assert slider.get_attribute("aria-valuenow") == str(first + 1), (
                        location,
                        width,
                        name,
                        run,
                    )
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
    assert figure.evaluate("""el => {
        const frame = el.closest(".awere-figure");
        return frame.getBoundingClientRect().right <= innerWidth &&
            (el.clientWidth <= frame.clientWidth || getComputedStyle(frame).overflowX === "auto");
    }""")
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
    external = page.get_by_role("link", name="Choose between restore, derive and rerun")
    assert external.get_attribute("target") == "_blank"
    assert "noopener" in external.get_attribute("rel").split()
    assert "opens in a new tab" in external.text_content()
    next_step = page.locator(".awere-steps a[rel=next]")
    assert next_step.get_attribute("href") == "../export-and-verify/"
    assert not next_step.get_attribute("target")
    assert not page.locator(".awere-output .md-code__nav").count()
    page.locator('.md-header label[for="__drawer"]').first.click()
    sidebar.locator(".awere-nav-title").last.wait_for()
    assert sidebar.locator(".awere-nav-title:visible").all_text_contents() == [
        "Part 1 · Run a study",
        "Part 2 · Build an agent",
        "Part 3 · Your own study",
    ]
    page.locator(".md-overlay").click(position={"x": 330, "y": 400})
    disclosure = page.locator("details").filter(has_text="Where the branch started")
    disclosure.locator("summary").click()
    assert disclosure.get_attribute("open") is None
    disclosure.locator("summary").click()
    assert disclosure.get_attribute("open") is not None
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


def check_narrow_examples(page) -> None:
    for example in ("Warehouse", "Meeting", "Chess"):
        page.get_by_role("tab", name=example, exact=True).click()
        stage = page.locator(".study-stage:visible")
        original = stage.get_by_role("slider", name="Original run")
        original.wait_for()
        measure = """el => {
            const box = selector => el.querySelector(selector).getBoundingClientRect();
            const board = box('.study-view svg');
            const view = box('.study-view');
            return {
                before: board.top - view.top, after: view.bottom - board.bottom,
                board: board.top - el.getBoundingClientRect().top, height: board.height,
                play: box('[data-play]').top - el.getBoundingClientRect().top,
                timeline: box('.study-rail').top - el.getBoundingClientRect().top,
            };
        }"""
        start = stage.evaluate(measure)
        assert 0 < start["height"] and start["before"] <= 26 and start["after"] <= 26, (
            example,
            start,
        )
        assert start["play"] <= 65, (example, start)
        assert stage.locator(".study-rail").bounding_box()["height"] <= 56, example
        original.press("ArrowRight")
        assert stage.evaluate(measure) == start, example
        original.press("End")
        original.press("ArrowRight")
        stage.get_by_role("slider", name="Changed", exact=False).press("End")
        stage.locator(".study-view:nth-child(2)").wait_for()
        assert stage.evaluate(measure) == start, example


def check_mark_browser(site: Path) -> None:
    playwright = import_module("playwright.sync_api")
    audit = Path(__file__).with_name("mark_browser.js").read_text()
    external: set[str] = set()
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("AWERE_CHROMIUM"))
        page = browser.new_page(
            viewport={"width": 1440, "height": 1000}, reduced_motion="no-preference"
        )
        page.route("**/*", site_handler(site, external))
        start = datetime(2025, 1, 1, tzinfo=UTC)
        page.clock.install(time=start)
        page.clock.pause_at(start + timedelta(seconds=2))
        page.goto(ORIGIN + MOUNT, wait_until="networkidle")
        page.evaluate("document.fonts.ready")
        page.clock.run_for(100)
        # The first track strikes the left wall at 67 ms.
        page.evaluate("Math.random = () => 0")
        for selector in (".awere-mark-motion", ".awere-mark button"):
            button = page.locator(selector)
            button.evaluate(audit)
            for keyboard in (False, True):
                check_mark_frames(page, button, keyboard)
        browser.close()
    assert not external, external


def check_mark_frames(page, button, keyboard: bool) -> None:
    def press() -> None:
        button.focus()
        if keyboard:
            page.keyboard.down("Space")
        else:
            box = button.bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.mouse.down()

    def release() -> None:
        if keyboard:
            page.keyboard.up("Space")
        else:
            page.mouse.up()

    def frame():
        page.clock.run_for(16)
        frames = page.evaluate("window.markFrames.splice(0)")
        assert frames and all(f["moving"] for f in frames), frames
        return frames[-1]

    def settle() -> None:
        page.clock.run_for(200)
        assert not button.locator("canvas").evaluate(
            "el => el.hasAttribute('data-moving')"
        )
        page.evaluate("window.markFrames.length = 0")

    press()
    page.clock.run_for(304)
    charged = frame()
    assert charged["scale"] < 0.9
    release()
    relaxing = frame()
    assert charged["scale"] < relaxing["scale"] < charged["scale"] + 0.02
    settle()

    for action in ("interrupt", "blur", "scheme"):
        press()
        page.clock.run_for(480)
        release()
        page.clock.run_for(96)
        before = frame()
        assert before["x"] < 30
        if action == "interrupt":
            press()
        elif action == "blur":
            button.evaluate("el => el.blur()")
        else:
            scheme = page.locator("body").get_attribute("data-md-color-scheme")
            target = "default" if scheme == "slate" else "slate"
            page.locator(
                f'[data-md-component="palette"] input[data-md-color-scheme="{target}"]'
            ).last.evaluate("el => el.click()")
            assert page.locator("body").get_attribute("data-md-color-scheme") == target
        after = frame()
        assert abs(after["x"] - before["x"]) < 5
        assert abs(after["y"] - before["y"]) < 5
        assert abs(after["angle"] - before["angle"]) < 0.4
        assert abs(after["scale"] - before["scale"]) < 0.06
        if action == "interrupt":
            for effect in ("kick", "glow"):
                assert 0 < before[effect] * 0.8 < after[effect] < before[effect]
            release()
            settle()
        else:
            # The shot keeps travelling even after the 150 ms relaxation time.
            page.clock.run_for(192)
            assert frame()["x"] != after["x"]
            page.clock.run_for(3600)
            settle()


def check_narrow_browser(site: Path) -> None:
    playwright = import_module("playwright.sync_api")
    audit = Path(__file__).with_name("narrow_browser.js").read_text()
    external: set[str] = set()
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("AWERE_CHROMIUM"))
        for width in (360, 390, 768):
            for scheme in ("light", "dark"):
                page = browser.new_page(
                    viewport={"width": width, "height": 844},
                    color_scheme=scheme,
                    is_mobile=True,
                    has_touch=True,
                    reduced_motion="reduce",
                    service_workers="block",
                )
                page.route("**/*", site_handler(site, external))
                for location in NARROW_REVIEW:
                    response = page.goto(ORIGIN + MOUNT + location)
                    assert response.status == 200, location
                    page.evaluate("document.fonts.ready")
                    issues = page.evaluate(
                        audit, {"width": width, "location": location}
                    )
                    assert not issues, (location, width, scheme, issues)
                    if location == "examples/":
                        check_narrow_examples(page)
                page.context.close()
        browser.close()
    assert not external, external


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
                # The review below separately waits for the interactive resources.
                page.goto(ORIGIN + MOUNT + location, wait_until="load")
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

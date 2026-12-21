"""The reading order applies to article links, including the home page."""

import pytest

from docs._tools.layers import check_links

TITLE = "<h1>Time</h1>"
BACKGROUND = '<p>Background: <a href="../../guide/time/">Logical time</a></p>'


@pytest.mark.parametrize(
    ("source", "article", "target", "rule"),
    [
        ("", '<a href="./reference/">commands</a>', "reference", "through Guide"),
        (
            "tutorial/start",
            '<a href="https://awere.dev/0.9/reference/cli/awere/#read">read</a>',
            "reference/cli/awere",
            "through Guide",
        ),
        (
            "guide/runs",
            '<a href="/examples.md">examples</a>',
            "examples",
            "up to Tutorial",
        ),
        ("examples", '<a href="../spec/">rules</a>', "spec", "through Guide"),
        ("guide/runs", '<a href="../../">home</a>', "index", "up to Tutorial"),
        ("guide", '<a href="../examples/">examples</a>', "examples", "up to Tutorial"),
        ("spec", '<a href="/latest/tutorial/">start</a>', "tutorial", "up to Tutorial"),
        ("reference/api", "<p>Other text</p>" + BACKGROUND, "guide/time", "Background"),
        ("reference/api", BACKGROUND * 2, "guide/time", "only once"),
        (
            "spec/time",
            BACKGROUND.replace("time/", "time/tasks/"),
            "guide/time/tasks",
            "concept",
        ),
        (
            "reference/api",
            BACKGROUND.replace("Background:", "See"),
            "guide/time",
            "Background",
        ),
    ],
)
def test_forbidden_links(source: str, article: str, target: str, rule: str) -> None:
    with pytest.raises(ValueError) as error:
        check_links(source, TITLE + article)
    assert f"{source or 'index'} -> {target}" in str(error.value)
    assert rule in str(error.value)


def test_allowed_links() -> None:
    check_links("reference/api", TITLE + BACKGROUND + '<a href="../../spec/">spec</a>')
    check_links(
        "guide/time", '<a href="../state/">state</a><a href="../../reference/">API</a>'
    )
    check_links(
        "tutorial",
        '<a href="../guide/">guide</a><a href="https://example.org/">external</a>',
    )

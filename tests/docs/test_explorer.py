"""Check the explorer recordings and both pages that load the player."""

import json
import re
import tomllib
from datetime import date
from pathlib import Path

import pytest

from docs._tools.explorer import (
    ASSETS,
    EXAMPLES,
    ROOT,
    SIZE_LIMIT,
    Explorer,
    commands_for,
    encoded,
    first_change,
)
from docs._tools.sessions import command
from tests.integration import test_public_documentation

pytestmark = pytest.mark.integration
uv_environment = test_public_documentation.uv_environment


@pytest.fixture(scope="module")
def explorer(tmp_path_factory: pytest.TempPathFactory) -> Explorer:
    return Explorer(tmp_path_factory.mktemp("explorer"))


@pytest.mark.parametrize("example", EXAMPLES)
def test_explorer_recording(example: str, explorer: Explorer) -> None:
    published = ASSETS / f"{example}.json"
    assert published.is_file(), (
        "Run python docs/_tools/explorer.py to publish recordings."
    )
    actual = explorer.record(example)
    expected = json.loads(published.read_bytes())
    assert "recorded_on" in expected, "Publish with python -m docs._tools.explorer"
    # Each replay has a new UTC date. The date in the published caption is retained.
    assert date.fromisoformat(expected["recorded_on"]) <= date.fromisoformat(
        actual["recorded_on"]
    )
    actual["recorded_on"] = expected["recorded_on"]
    assert encoded(actual) == published.read_bytes()
    assert published.stat().st_size <= SIZE_LIMIT
    assert actual["digests"]["run"] == actual["digests"]["restore"]
    assert actual["frames"]["run"][-1] == actual["frames"]["restore"][-1]
    assert actual["frames"]["run"][-1] != actual["frames"]["derive"][-1]


def test_explorer_built_pages(tmp_path: Path, uv_environment: dict[str, str]) -> None:
    site = tmp_path / "site"
    test_public_documentation._strict_build(ROOT, site, uv_environment)
    for location, prefix in (
        ("index.html", "./"),
        ("examples/index.html", "../"),
    ):
        page = (site / location).read_text()
        assert "data-awere-explorer" in page
        order = list(EXAMPLES)
        assert re.findall(r'data-example="(\w+)"', page) == order
        assert page.count('data-motion=""') == len(order)
        assert page.count('<details class="study-details">') == 3
        assert "&lt;div class=&quot;awere-file" not in page
        assert page.count('role="slider"') == 6
        root = prefix.removeprefix("./")
        for example in order:
            assert f'<a href="{root}examples/#{example}">Run it yourself' in page
        assert f'<a href="{root}tutorial/run-a-study/">Start the tutorial' in page
        assert "pip install python-chess" in page
        assert "awere read trajectory meeting-setup --digest --json" in page
        assert page.count('data-status="" role="status"') == 3
        assert page.count('class="study-track">Original') == 3
        assert len(set(re.findall(r'<g id="([^"]+)"', page))) == page.count('<g id="')
        assert f'src="{prefix}_theme/explorer.js"' in page
        assert f'href="{prefix}_theme/explorer.css"' in page
        assert "awere restore meeting-setup cp-1-1" in page
        assert "awere derive meeting-setup cp-1-1 -c ben-forgets" in page
    assert (site / "_theme/explorer.js").is_file()
    assert (site / "_theme/explorer.css").is_file()
    assert not (site / "assets/explorer/fallback.inc").exists()
    for example in EXAMPLES:
        filename = f"{example}.json"
        assert (site / "assets/explorer" / filename).read_bytes() == (
            ASSETS / filename
        ).read_bytes()

        frames = site / "assets/explorer" / f"{example}.frames.json"
        assert frames.stat().st_size <= SIZE_LIMIT
        show = json.loads(frames.read_text())
        recording = json.loads((ASSETS / filename).read_bytes())
        checkpoint = recording["checkpoint"]["cut"]["time"] / 1e9
        assert show["times"][show["cut"]] < show["checkpoint_time"] == checkpoint
        assert all(row["alt"] for track in show["tracks"] for row in track)


def test_explorer_rejects_oversize_and_unchanged_recordings() -> None:
    with pytest.raises(ValueError, match="over 200000 bytes"):
        encoded({"example": "chess", "payload": "x" * SIZE_LIMIT})
    with pytest.raises(ValueError, match="did not change a message"):
        first_change([], [])


def test_explorer_marks_the_first_different_output() -> None:
    common = {"position": [1, 0], "sender": "world", "port": "observation", "value": 1}
    original = {"position": [2, 0], "sender": "agent", "port": "action", "value": 2}
    changed = {**original, "value": 3}
    run = [{"part": "outputs", "record": item} for item in (common, original)]
    derive = [{"part": "outputs", "record": item} for item in (common, changed)]
    assert first_change(run, derive) == {"run": original, "derive": changed}


@pytest.mark.parametrize("example", EXAMPLES)
def test_explorer_example_registers_inputs(
    example: str, explorer: Explorer, tmp_path: Path
) -> None:
    spec, change, _ = EXAMPLES[example]
    commands = commands_for(example)
    result = command(commands["setup"], tmp_path, explorer.env)
    assert result.returncode == 0, result.stdout
    project = tmp_path / f"my-{example}"
    assert not (project / example / "build").exists()
    for kind, name in (("spec", spec), ("change", change)):
        result = command(["awere", "show", kind, name], project, explorer.env)
        assert result.returncode == 0, result.stdout
        assert json.loads(result.stdout) == json.loads(
            (project / "drafts" / f"{name}.json").read_bytes()
        )
    for key in ("pack", "install"):
        result = command(commands[key], project, explorer.env)
        assert result.returncode == 0, result.stdout
    result = command(["awere", "run", "--plan", spec], project, explorer.env)
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("example", ["chess", "warehouse"])
def test_explorer_draft_run_matches_path_spec(example: str) -> None:
    project = ROOT / "packages/awere-sdk/src/awere_sdk/_authoring/examples" / example
    version = tomllib.loads((project / "pyproject.toml").read_text())["project"][
        "version"
    ]
    for path in project.glob("run-spec*.json"):
        spec = json.loads(path.read_bytes())
        name = "text-player" if path.stem == "run-spec-text" else f"{example}-setup"
        draft = json.loads((project / "drafts" / f"{name}.json").read_bytes())
        names = {
            key: f"{example}.{Path(ref['path']).name}"
            for key, ref in spec["components"].items()
        }
        spec["components"] = dict.fromkeys(names.values(), version)
        for subject in [
            *spec["instances"].values(),
            *spec.get("dynamic_instances", []),
        ]:
            subject["component"] = names[subject["component"]]
        assert draft == spec


@pytest.mark.parametrize(
    ("name", "index", "before", "after"),
    [
        ("warehouse", 3, "6 of 6 delivered", "2 of 6 delivered"),
        ("chess", 4, "White wins by checkmate", "Draw at the move limit"),
        ("meeting", 4, "Friday in 7 messages", "Friday in 11 messages"),
    ],
)
def test_scene_comparison(name: str, index: int, before: str, after: str) -> None:
    from xml.etree import ElementTree

    from docs._tools.scenes import storyboard

    recording = json.loads((ASSETS / f"{name}.json").read_bytes())
    scene, show = storyboard(recording)
    assert show["cut"] < index == show["difference"]
    original, changed = show["tracks"]
    cut = recording["checkpoint"]["cut"]["time"] / 1e9
    times = show["times"]
    assert times[show["cut"]] < cut <= times[show["cut"] + 1]
    assert show["checkpoint"] == recording["checkpoint"]["name"]
    assert (
        times[index] >= recording["first_changed_message"]["run"]["position"][0] / 1e9
    )
    for frames, key in ((original, "run"), (changed, "derive")):
        assert times[len(frames) - 1] == recording["frames"][key][-1]["t"] / 1e9
    assert original[-1]["score"] == before and changed[-1]["score"] == after
    assert original[index]["alt"] != changed[index]["alt"]
    for is_changed, track in enumerate((original, changed)):
        for i, row in enumerate(track):
            svg = ElementTree.fromstring(scene.svg(row))
            assert svg.get("aria-label") == row["alt"]
            ids = {node.get("id") for node in svg.iter()}
            for node in svg.iter():
                if ref := node.get("href"):
                    assert ref[1:] in ids
            assert ("focus" in row["objects"]) == (is_changed and i == index)
    if name == "meeting":
        assert changed[show["cut"]]["objects"]["ben-0"][0] == "memory"
        assert "ben-0" not in changed[index]["objects"]
        assert original[index]["objects"]["ben-0"][0] == "memory"
        for frames, source in ((original, "run"), (changed, "derive")):
            for row in recording["frames"][source][:-1]:
                i = times.index(row["t"] / 1e9)
                assert row["state"]["text"] in frames[i]["alt"]
                messages = [
                    obj
                    for key, obj in frames[i]["objects"].items()
                    if key.startswith("message-")
                ]
                assert len(messages) <= 3
                assert messages[-1][2] == max(obj[2] for obj in messages)


def test_meeting_fills_the_window_before_scrolling() -> None:
    from xml.etree import ElementTree

    from docs._tools.scenes import storyboard

    scene, show = storyboard(json.loads((ASSETS / "meeting.json").read_bytes()))
    for track in show["tracks"]:
        for i, frame in enumerate(track):
            svg = ElementTree.fromstring(scene.svg(frame, "meeting-"))
            assert "Meeting" in svg.itertext()
            assert "Ana · Ben · Chloe" in svg.itertext()
            chat = svg.find("./{*}g[@data-chat]")
            assert chat is not None
            assert chat.get("clip-path") == "url(#meeting-chat-window)"
            clip = svg.find(".//{*}clipPath[@id='meeting-chat-window']/{*}rect")
            assert clip is not None
            top = int(clip.attrib["y"])
            bottom = top + int(clip.attrib["height"])
            keys = [node.attrib["data-object"] for node in chat]
            assert keys == [f"message-{j}" for j in range(max(0, i - 2), i + 1)]
            rows = [frame["objects"][key][2] for key in keys]
            assert top <= rows[0] < top + 10
            assert rows[-1] + 52 <= bottom
            assert all(b - a == 56 for a, b in zip(rows, rows[1:], strict=False))


@pytest.mark.parametrize(
    ("example", "participants", "count", "setting"),
    [
        ("warehouse", "Three robots and a floor.", 4, '"mode": "wait"'),
        ("chess", "Two players and a board.", 3, '"strategy": "first"'),
        ("meeting", "Three attendees and a room.", 4, '"memory": 1'),
    ],
)
def test_tool_shows_the_project_files(
    example: str, participants: str, count: int, setting: str
) -> None:
    from docs._tools.scenes import panel, storyboard

    recording = json.loads((ASSETS / f"{example}.json").read_bytes())
    html = panel(*storyboard(recording), recording)
    drafts = ROOT / "packages/awere-sdk/src/awere_sdk/_authoring/examples" / example
    spec, change, _ = EXAMPLES[example]
    setup = json.loads((drafts / f"drafts/{spec}.json").read_bytes())
    assert len(setup["instances"]) == count
    assert f'<div class="study-tool"><p>{participants} ' in html
    # Every line of the excerpt stands in the file, in the same order.
    title = f'<span class="filename">drafts/{change}.json</span><pre><code>'
    excerpt = re.sub("<[^>]+>", "", html.split(title)[1].split("</code>")[0])
    assert setting in excerpt
    lines = iter((drafts / f"drafts/{change}.json").read_text().splitlines())
    for row in excerpt.splitlines():
        if row.strip() != "…":
            assert any(line.strip() == row.strip() for line in lines), row

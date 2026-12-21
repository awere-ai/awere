"""Replay the Tutorial pages and compare the normalized CLI output."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from docs._tools.blocks import FENCE, INCLUDE
from docs._tools.output_colours import (
    coloured_outputs,
    load_manifest,
    record,
    write_manifest,
)
from docs._tools.sessions import OUTPUT, STAGES, Tutorial, Unavailable, user_image_store

pytestmark = pytest.mark.integration

PAGES = Path(__file__).parents[2] / "docs/tutorial"


def test_tutorial_session_commands_can_be_typed() -> None:
    snippets = re.compile(
        r"^[ \t]*# --8<-- \[start:([^\]]+)\][ \t]*\n(.*?)"
        r"^[ \t]*# --8<-- \[end:\1\]",
        re.M | re.S,
    )
    forbidden = re.compile(
        r"<<|\$\(|\\\n|(?<![\w-])(?:sed|awk)(?=\s|[;&|<>]|$)"
        r"|\bpython(?:3(?:\.\d+)?)?[ \t]+-c\b|\bcat\b[^\n|;&]*>"
    )
    for session in sorted((PAGES / "sessions").glob("*.sh")):
        for name, commands in snippets.findall(session.read_text(encoding="utf-8")):
            match = forbidden.search(commands)
            assert match is None, f"{session.name}:{name} uses {match[0]!r}"


def file_excerpts(page: Path) -> Iterator[tuple[str, str]]:
    for edit, _, info, body in FENCE.findall(page.read_text(encoding="utf-8")):
        title = re.search(r'title="([^"]+)"', info)
        if (
            not edit
            and not info.endswith(" edit")
            and title
            and not title[1].endswith("/")
        ):
            yield title[1], body


def included_excerpt(snippet: re.Match[str]) -> str:
    source = (PAGES.parents[1] / snippet[1]).read_text(encoding="utf-8")
    if snippet[2] is None:
        return source
    lines = source.splitlines(keepends=True)
    first, last = map(int, snippet[2].split(":"))
    assert 0 < first <= last <= len(lines)
    return "".join(lines[first - 1 : last])


def test_tutorial_file_excerpts_match_the_files(tmp_path: Path) -> None:
    from awere_sdk._authoring.template import init

    examples = PAGES.parents[1] / "packages/awere-sdk/src/awere_sdk/_authoring/examples"
    starter = tmp_path / "memory-bot"
    init(starter, None, None, kind="dialogue")
    sources = {
        "run-a-study": examples / "meeting",
        "restore-and-derive": examples / "meeting",
        "how-a-component-works": examples,
        "write-an-agent": starter,
        "test-and-check": examples / "memory-bot",
        "use-a-language-model": examples / "model-bot",
        "bring-your-data": examples,
    }
    paths = {
        (
            "bring-your-data",
            "inputs/paris/lines.txt",
        ): "memory-bot/inputs/paris/lines.txt",
        (
            "how-a-component-works",
            "drafts/meeting-setup.json",
        ): "meeting/drafts/meeting-setup.json",
        (
            "use-a-language-model",
            "model-bot/src/model_bot/bot.py",
        ): "src/model_bot/bot.py",
    }
    for page in sorted(PAGES.glob("*.md")):
        for title, body in file_excerpts(page):
            filename = title.partition(" · ")[0]
            path = sources[page.stem] / paths.get((page.stem, filename), filename)
            snippet = INCLUDE.fullmatch(body.strip())
            if snippet:
                assert (PAGES.parents[1] / snippet[1]).resolve() == path.resolve()
                body = included_excerpt(snippet)
                if title.endswith(" · respond"):
                    assert body.startswith("    @hears.handler\n")
                    assert body.endswith(
                        "        ctx.emit(self.says, Message(text=text))\n"
                    )
            source = path.read_text(encoding="utf-8")
            assert body and "\n" + body in "\n" + source, f"{page.name}: {title}"


@pytest.fixture(scope="module")
def tutorial(tmp_path_factory: pytest.TempPathFactory) -> Tutorial:
    return Tutorial(tmp_path_factory.mktemp("tutorial"))


@pytest.mark.parametrize("stage", [9, 10])
def test_model_recording_is_required_before_l2_setup(
    stage: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docs._tools import sessions

    monkeypatch.setattr(sessions, "RECORDING", tmp_path / "missing.awere-run")
    with pytest.raises(FileNotFoundError, match="model recording is missing"):
        Tutorial.__new__(Tutorial).run(stage)


def test_model_recording_publication_rolls_back_on_replacement_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docs._tools.record_reply_publication import publish

    recording = tmp_path / "recording"
    transcript = tmp_path / "transcript"
    obsolete = tmp_path / "obsolete"
    staged = tmp_path / "staged"
    for path in (recording, transcript, obsolete):
        path.write_text(path.name)
    staged.write_text("updated")
    original = Path.replace

    def replace(path: Path, destination: Path) -> Path:
        if path.name == "updated" and destination == transcript:
            raise OSError("replacement failed")
        return original(path, destination)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(OSError, match="replacement failed"):
        publish({recording: staged, obsolete: None, transcript: staged})
    for path in (recording, transcript, obsolete):
        assert path.read_text() == path.name
    assert not list(tmp_path.glob(".model-live-*"))


@pytest.mark.parametrize("stage", STAGES)
def test_tutorial(stage: int, tutorial: Tutorial) -> None:
    try:
        actual = tutorial.run(stage)
    except Unavailable as error:
        pytest.skip(str(error))
    expected = {
        path.name: path.read_text(encoding="utf-8")
        for path in OUTPUT.glob(f"{stage}-*.txt")
    }
    assert actual == expected, (
        f"Review the diff and run python docs/_tools/sessions.py --update --stage {stage}."
    )
    assert tutorial.colours(actual) == load_manifest(OUTPUT).get(str(stage), {}), (
        "Refresh matching transcripts with "
        f"python docs/_tools/sessions.py --update-colours --stage {stage}."
    )


def test_tutorial_uses_the_user_image_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWERE_IMAGE_STORE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    assert user_image_store() == tmp_path / ".cache/awere/images"

    cache = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    assert user_image_store() == cache / "awere/images"

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWERE_IMAGE_STORE", "images")
    assert user_image_store() == tmp_path / "images"


def test_missing_or_stale_colour_record_fails_the_build(tmp_path: Path) -> None:
    name = "8-example.txt"
    plain = "ok <run-id>\n"
    path = tmp_path / name
    path.write_text(plain)
    write_manifest(tmp_path, {})
    with pytest.raises(ValueError, match="missing or obsolete output colour records"):
        coloured_outputs(tmp_path)
    write_manifest(
        tmp_path, {"8": {name: record(plain, "\x1b[32mok\x1b[0m <run-id>\n", str)}}
    )
    assert coloured_outputs(tmp_path)["8-example"] == (
        '<span class="awere-sgr-green">ok</span> &lt;run-id&gt;\n'
    )
    path.write_text("ok again\n")
    with pytest.raises(ValueError, match="stale output colour record"):
        coloured_outputs(tmp_path)
    write_manifest(tmp_path, {"8": {}})
    with pytest.raises(ValueError, match="missing or obsolete output colour records"):
        coloured_outputs(tmp_path)


def test_page_edits_build_the_finished_projects(tmp_path: Path) -> None:
    import json
    import shutil
    import subprocess
    import sys
    import tomllib

    from awere_sdk._authoring.studies import example_drafts, template_drafts
    from awere_sdk._authoring.template import init

    from docs._tools.sessions import ROOT, SESSIONS
    from docs.tutorial.sessions.edit import apply

    examples = ROOT / "packages/awere-sdk/src/awere_sdk/_authoring/examples"
    meeting = tmp_path / "meeting"
    shutil.copytree(examples / "meeting/drafts", meeting / "drafts")
    draft = meeting / "drafts/meeting-setup.json"
    original = json.loads(draft.read_text())
    for name in ("busy", "memory"):
        apply(meeting, name)
        config = original["instances"]["chloe"]["config"]
        config.update({"busy": []} if name == "busy" else {"memory": 0})
        assert json.loads(draft.read_text()) == original

    edit = json.loads((meeting / "drafts/ben-free.json").read_text())["changes"]
    assert edit == [
        {"kind": "set_config", "instance": "ben", "set": {"busy": ["Thursday"]}}
    ]
    experiment = tmp_path / "bot-study"
    root = experiment / "memory-bot"
    init(root, None, None, kind="dialogue")
    drafts = experiment / "drafts"
    drafts.mkdir()
    for filename, text in template_drafts("dialogue", "memory-bot").items():
        (drafts / filename).write_text(text)
    finished = examples / "memory-bot"
    apply(root, "bot", "test")
    for filename in (
        "src/memory_bot/bot.py",
        "src/memory_bot/user.py",
        "src/memory_bot/schemas.py",
        "data/script/README.txt",
        "tests/test_world.py",
    ):
        assert (root / filename).read_bytes() == (finished / filename).read_bytes()
    bot = root / "src/memory_bot/bot.py"
    by_path = drafts / "by-path.json"
    shutil.copy(drafts / "study-setup.json", by_path)
    apply(experiment, "path")
    apply(root, "comment")
    expected = json.loads((drafts / "study-setup.json").read_text())
    expected["components"].pop("memory-bot.user")
    expected["components"]["user"] = {"path": "../memory-bot/build/components/user"}
    expected["instances"]["user"]["component"] = "user"
    assert json.loads(by_path.read_text()) == expected
    assert (
        bot.read_text().replace("    # Remember facts between turns.\n", "")
        == (finished / "src/memory_bot/bot.py").read_text()
    )
    shutil.copy(finished / "src/memory_bot/bot.py", bot)
    apply(root, "missing", "outside")
    assert "self.state.facts" not in bot.read_text()
    assert bot.read_text().count("self.facts") == 3
    broken = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert broken.returncode == 1
    assert "'Bot' object has no attribute 'facts'" in broken.stdout
    shutil.copy(finished / "src/memory_bot/bot.py", bot)
    main = drafts / "study-setup.json"
    original_setup = main.read_text()
    apply(experiment, "start")
    expected = json.loads(original_setup)
    expected["instances"]["user"]["config"]["start"] = 4
    assert json.loads(main.read_text()) == expected
    main.write_text(original_setup)
    apply(experiment, "paris_binding")
    paris = json.loads(main.read_text())
    assert paris == json.loads((finished / "drafts/memory-bot-data.json").read_text())
    apply(experiment, "rome_binding")
    paris["instances"]["user"]["data_bindings"]["script"]["name"] = "rome-script"
    assert json.loads(main.read_text()) == paris
    main.write_text(original_setup)

    def check_draft(filename: str, reference: str, version: str) -> None:
        expected = json.loads((finished / "drafts" / reference).read_text())
        expected["components"] = {
            key: version if key.startswith("memory-bot.") else value
            for key, value in expected["components"].items()
        }
        expected["options"]["isolation"] = "L2"
        assert json.loads((drafts / filename).read_text()) == expected
        project = tomllib.loads((root / "pyproject.toml").read_text())
        assert project["project"]["version"] == version
        settings = project["tool"]["awere-sdk"]
        assert settings["image-reference"].endswith("@" + settings["image"])
        assert "awere install " + settings["image-reference"] in (
            SESSIONS / "8.sh"
        ).read_text().replace("\\\n", "")

    apply(root, "version", "image")
    apply(experiment, "release", "sandbox")
    check_draft("study-setup.json", "memory-bot-setup.json", "0.2.0")
    model_drafts = example_drafts(examples / "model-bot")
    assert set(model_drafts) == {"model-recorded.json", "model-live.json"}
    study = json.loads(main.read_text())
    for text in model_drafts.values():
        draft = json.loads(text)
        assert draft["components"] == {
            "memory-bot.user": study["components"]["memory-bot.user"],
            "model-bot.bot": "0.1.0",
        }
        assert draft["instances"]["user"] == study["instances"]["user"]
        assert draft["instances"]["bot"]["component"] == "model-bot.bot"
        assert draft["connections"] == study["connections"]
        assert draft["options"] == study["options"]
    llm = drafts / "model-recorded.json"
    llm.write_text(model_drafts[llm.name])
    miss = drafts / "model-miss.json"
    shutil.copy(llm, miss)
    apply(experiment, "miss")
    assert miss.read_text() == llm.read_text().replace("Ana.", "Jo.")
    data_draft = json.loads((finished / "drafts/memory-bot-data.json").read_text())
    assert data_draft["instances"]["user"].pop("data_bindings") == {
        "script": {"name": "paris-script"}
    }
    assert data_draft == json.loads(
        (finished / "drafts/memory-bot-setup.json").read_text()
    )


def test_study_timer_and_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import importlib
    import json
    import runpy
    from fractions import Fraction
    from types import SimpleNamespace

    from awere_sdk import runs
    from awere_sdk.testing import Driver

    from docs.tutorial.sessions.edit import apply

    project = tmp_path / "lunch"
    apply(
        project,
        "project",
        "types",
        "agents",
        "test_agent",
        "chat",
        "choice_import",
        "choice_test",
    )
    apply(tmp_path, "race")
    monkeypatch.syspath_prepend(str(project / "src"))
    lunch = importlib.import_module("lunch")
    setup = json.loads((tmp_path / "drafts/lunch-setup.json").read_text())
    script = tmp_path / "compare.py"
    assert not script.exists()
    tests = runpy.run_path(str(project / "tests/test_lunch.py"))
    tests["test_suggestion"]()
    tests["test_first_idea"]()
    cut = Fraction(setup["options"]["checkpoints"][0])
    end = Fraction(setup["options"]["end"]["logical_end"])
    assert cut < 1

    def post(config, change=None):
        with Driver(lunch.Suggest, config=lunch.Settings.from_json(config)) as agent:
            agent.run_until(cut)
            assert not agent.outputs(lunch.Suggest.post)
            if change is None:
                agent.run_until(end)
                (sent,) = agent.outputs(lunch.Suggest.post)
            else:
                with agent.restored(
                    agent.capture(), config=lunch.Settings.from_json(change)
                ) as restored:
                    restored.run_until(end)
                    (sent,) = restored.outputs(lunch.Suggest.post)
            return sent

    def choose(ana, ben):
        assert ana.time != ben.time
        earlier = min(ana, ben, key=lambda idea: idea.time)
        with (
            Driver(lunch.Choose, config=lunch.Settings()) as chloe,
            Driver(lunch.Chat, config=lunch.Settings()) as room,
        ):
            for idea in (ana, ben):
                chloe.inject(lunch.Choose.inbox, idea.value, at=idea.time)
            chloe.run_until(end)
            (chosen,) = chloe.outputs(lunch.Choose.pick)
            assert chosen.time == earlier.time
            room.inject(lunch.Chat.choice, chosen.value, at=chosen.time)
            room.run_until(end)
            assert room.evidence == [
                {"name": earlier.value.name, "place": earlier.value.place}
            ]
            return SimpleNamespace(state="succeeded", record=room.evidence[0])

    class Project:
        def run(self, spec, *, name):
            draw = spec["instances"]["ana"]["config"]["seed"]
            assert name == f"usual-{draw}"
            for friend in ("ana", "ben"):
                setup["instances"][friend]["config"]["seed"] = draw
            assert spec == setup
            ana = post(spec["instances"]["ana"]["config"])
            ben = post(spec["instances"]["ben"]["config"])
            for sent in (ana, ben):
                assert 1 < sent.time <= 3
                assert (1000 * sent.time).denominator == 1
            original = choose(ana, ben)
            original.posts = (ana, ben)
            return original

        def derive(self, run, checkpoint, *, changes, name):
            assert checkpoint == "cp-1-1"
            config = setup["instances"]["ben"]["config"]
            assert name == f"late-{config['seed']}"
            assert changes == [
                {
                    "kind": "set_config",
                    "instance": "ben",
                    "set": {"delay": 1},
                }
            ]
            ana, ben = run.posts
            delayed = post(config, config | changes[0]["set"])
            assert delayed.time == ben.time + 1
            return choose(ana, delayed)

        def read_evidence(self, run):
            return [run]

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runs, "Experiment", lambda path: Project())
    apply(tmp_path, "compare")
    comparison = runpy.run_path(str(script), run_name="__main__")
    header, *rows = capsys.readouterr().out.splitlines()
    assert header.split() == ["Seed", "Usual", "Ben", "waits"]
    draws, usual, late = zip(*(row.split() for row in rows), strict=True)
    assert list(map(int, draws)) == list(range(1, 11))
    assert (usual.count("Ben"), late.count("Ben")) == (2, 0)
    with pytest.raises(RuntimeError, match="run-broken failed"):
        comparison["winner"](
            Project(), SimpleNamespace(state="failed", run_id="run-broken")
        )
    monkeypatch.setattr(
        runs, "Experiment", lambda path: pytest.fail("opened on import")
    )
    runpy.run_path(str(script))


def test_time_guide_orders_senders() -> None:
    import json

    from awere.lock.runspec import RunSpec
    from docs._tools.sessions import ROOT

    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"node": {"path": "node"}},
        "instances": {
            name: {"component": "node", "config": {}, "launch": {"launcher": "local"}}
            for name in ("primary", "backup", "collector")
        },
        "connections": [
            {"from": f"{sender}.out", "to": "collector.inbox"}
            for sender in ("primary", "backup")
        ],
    }
    guide = (ROOT / "docs/guide/time/time.md").read_text()
    excerpt = re.search(r'```json title="Run spec excerpt"\n(.*?)```', guide, re.S)
    receiver = re.search(
        r'```json title="Value of options.same_instant_order"\n(.*?)```', guide, re.S
    )
    assert excerpt and receiver
    default_options = json.loads(excerpt[1])["options"]
    run = {**spec, "options": {"isolation": "debug", **default_options}}
    order = RunSpec.from_document(run).options.same_instant_order
    assert order is not None
    assert order.default.kind == "priority"
    assert order.default.priority == ("primary", "backup")

    run["options"]["same_instant_order"] = json.loads(receiver[1])
    order = RunSpec.from_document(run).options.same_instant_order
    assert order is not None
    assert order.default.kind == "seeded_shuffle"
    assert order.receivers["collector"].kind == "priority"
    assert order.receivers["collector"].priority == ("primary", "backup")


def test_comparison_preserves_real_digest_prefixes(tmp_path: Path) -> None:
    import json

    from docs._tools.explorer import ASSETS
    from docs._tools.sessions import normalize

    digests = json.loads((ASSETS / "meeting.json").read_text())["digests"]
    pair = "\n".join(digests[name][:19] for name in ("run", "restore")) + "\n"
    assert normalize(pair, tmp_path, keep_digests=True) == pair
    assert normalize(pair, tmp_path).count("<digest>") == 2


def test_edits_refuse_stale_context_and_removed_lines(tmp_path: Path) -> None:
    from docs._tools.sessions import ROOT
    from docs.tutorial.sessions.edit import apply

    draft = Path("drafts/meeting-setup.json")
    original = (
        ROOT / "packages/awere-sdk/src/awere_sdk/_authoring/examples/meeting" / draft
    ).read_text()
    (tmp_path / "drafts").mkdir()
    for old in ('"Monday"', '"memory": 10'):
        changed = original.replace(old, "null")
        (tmp_path / draft).write_text(changed)
        with pytest.raises(ValueError, match="expected one match"):
            apply(tmp_path, "busy")
        assert (tmp_path / draft).read_text() == changed


def test_tutorial_requires_reading_details_and_terms() -> None:
    from docs._tools.tutorial import annotate, introduction

    page = Path("tutorial/example.md")
    details = {"minutes": 5, "prerequisite": "1.1", "download": "none"}
    for field in details:
        with pytest.raises(ValueError, match="supply minutes"):
            introduction(
                "# Example", {k: v for k, v in details.items() if k != field}, page
            )
    with pytest.raises(ValueError, match="no glossary entry"):
        annotate(
            '<a href="../../guide/glossary/#missing">term</a>', {}, "tutorial/x", {}
        )


def test_a_term_is_explained_at_its_first_mention_only() -> None:
    from docs._tools.tutorial import annotate, first_mentions

    first = first_mentions(PAGES.parent, PAGES.parents[1] / "mkdocs.yml")
    assert first["study"] == "tutorial"
    assert first["credential"] == "tutorial/use-a-language-model"
    assert first["component"] == ""  # bold: the sentence explains it
    link = '<a href="../../guide/glossary/#credential">credential</a>'
    terms = {"credential": "A key."}
    page = annotate(link + link, terms, "tutorial/use-a-language-model", first)
    assert page.count('aria-description="A key. Opens') == 1
    for later in ("tutorial/where-next", "guide/runs"):
        linked = annotate(link, terms, later, first)
        assert 'aria-description="Opens in a new tab."' in linked


def test_image_download_counts_compressed_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from docs._tools.sessions import image_size

    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path))
    digest = "f" * 64
    directory = tmp_path / f"rootfs-sha256-{digest}"
    directory.mkdir()
    (directory / "manifest.json").write_text(
        '{"layers":[{"size":2000000},{"size":500000}]}'
    )
    assert image_size(f"sha256:{digest} linux/amd64 2 layers 10000000 bytes") == (
        "Python image · 2.5 MB download, 10 MB unpacked"
    )


def test_host_recording_replaces_the_expected_result(tmp_path: Path) -> None:
    from docs._tools.tutorial import results

    source = "<!-- result 11-first -->\nOne record."
    assert (
        results(source, tmp_path)
        == '<p class="awere-expected">Expected result · One record.</p>'
    )
    (tmp_path / "11-first.txt").write_text("One record.\n")
    assert (
        results(source, tmp_path)
        == '```text\n--8<-- "docs/_snippets/out/11-first.txt"\n```'
    )

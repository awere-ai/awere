"""Study template and shipped example sessions through the SDK and framework CLIs."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import tomllib
from copy import deepcopy
from pathlib import Path

import pytest
from awere_sdk import runs, testing
from awere_sdk._authoring.studies import TEMPLATES

from awere.image.store import Store
from awere.runs.history import open_run
from tests.support.network_servers import Authority, Destination
from tests.support.sandbox_image import install_host_image, needs_network_backend

AWERE = (sys.executable, "-m", "awere")
SDK = (sys.executable, "-m", "awere_sdk._authoring.cli")
PROVIDER = "openrouter.ai"
STUDIES = TEMPLATES[1:]
WITH_OPPONENT = tuple(kind for kind in STUDIES if kind != "dialogue")


def invoke(
    command: tuple[str, ...], cwd: Path, *args: str | Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*command, *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def ok(command: tuple[str, ...], cwd: Path, *args: str | Path) -> str:
    result = invoke(command, cwd, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def sdk(cwd: Path, *args: str | Path) -> str:
    return ok(SDK, cwd, *args, "--awere", shlex.join(AWERE))


@pytest.fixture(params=TEMPLATES)
def template_project(
    request: pytest.FixtureRequest, tmp_path: Path
) -> tuple[str, Path]:
    kind = request.param
    # Hyphenated kinds name hyphenated projects: package tool_use, release tool-use.
    experiment = tmp_path / "study"
    ok(AWERE, tmp_path, "init", experiment)
    project = experiment / kind
    sdk(tmp_path, "init", project, "--template", kind)
    return kind, project


@pytest.fixture
def host_socket() -> None:
    # Hosts connect to the framework through a Unix socket. Surface EPERM before
    # a launch watchdog elapses in a restricted test environment.
    with tempfile.TemporaryDirectory(prefix="sock-") as directory:
        address = str(Path(directory) / "host")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(address)
            listener.listen(1)
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(address)


def test_list_and_refuse_unavailable_templates(tmp_path: Path) -> None:
    assert ok(SDK, tmp_path, "init", "--list-templates").splitlines() == list(TEMPLATES)
    invalid = invoke(SDK, tmp_path, "init", "--template", "unknown", "demo")
    assert invalid.returncode == 64
    assert all(kind in invalid.stderr for kind in TEMPLATES)
    assert not (tmp_path / "demo").exists()
    ok(SDK, tmp_path, "init", "implicit", "--awere", "missing-awere")
    assert not (tmp_path / "implicit/.awere").exists()


@pytest.mark.parametrize("kind", TEMPLATES)
def test_source_only_and_generated_world_tests(tmp_path: Path, kind: str) -> None:
    project = tmp_path / "study"
    ok(
        SDK,
        tmp_path,
        "init",
        "--template",
        kind,
        "--source-only",
        "--awere",
        "missing-awere",
        project,
    )
    assert not (project / ".awere").exists() and not (project / "build").exists()
    if kind != "blank":
        readme = (project / "README.md").read_text()
        assert (
            "[Tutorial 2.1](https://awere.dev/latest/tutorial/write-an-agent/)"
            in readme
        )
        assert "[Migrate](https://awere.dev/latest/guide/migrate/)" in readme
        assert not (project / "drafts").exists()
        assert (project / ".gitignore").read_text().splitlines() == [
            "build/",
            ".venv/",
            "__pycache__/",
        ]
    passed = ok(
        (sys.executable, "-m", "pytest"),
        project,
        "-q",
        "-p",
        "no:cacheprovider",
        "tests",
    )
    assert "1 passed" in passed


def test_template_bootstrap_names_and_release(
    template_project: tuple[str, Path],
) -> None:
    kind, project = template_project
    assert not (project / "build").exists()
    assert not (project / ".awere").exists()
    assert not (project / "drafts").exists()
    exp = runs.Experiment(project.parent)
    if kind == "blank":
        assert not exp.list_specs().documents
        assert not exp.list_changes().documents
        return
    assert [row.name for row in exp.list_specs().documents] == ["study-setup"]
    assert [row.name for row in exp.list_changes().documents] == (
        [] if kind == "dialogue" else ["swap-agent"]
    )
    with pytest.raises(runs.Refused) as absent:
        exp.plan("study-setup")
    assert absent.value.refusal.code == "component_unknown"
    assert "awere install" in absent.value.refusal.fix

    sdk(project, "pack")
    release = project / "build"
    exp.install(release)
    components = {"user", "bot"} if kind == "dialogue" else {"world", "agent"}
    assert {path.name for path in (release / "components").iterdir()} == components
    for component in components:
        assert (release / "components" / component / "conformance.json").is_file()
    schemas = list((release / "schemas").glob("*/1.0.json"))
    assert schemas and all(path.parent.name.startswith(f"{kind}.") for path in schemas)
    plan = exp.plan("study-setup")
    assert {ref.reference for ref in plan.references} == {"0.1.0"}
    assert {ref.pointer.removeprefix("/components/") for ref in plan.references} == {
        f"{kind}.{component}" for component in components
    }
    assert all(ref.digest.startswith("sha256:") for ref in plan.references)

    assert_git_status(project.parent, with_change=kind != "dialogue")


def assert_git_status(project: Path, *, with_change: bool = True) -> None:
    ok(("git",), project, "init", "-q")
    status = ok(("git",), project, "status", "--porcelain", "--untracked-files=all")
    tracked_awere = {
        line[3:] for line in status.splitlines() if line[3:].startswith(".awere/")
    }
    assert tracked_awere == {
        ".awere/.gitignore",
        ".awere/experiment.json",
        ".awere/index.json",
        ".awere/specs/study-setup.json",
        *({".awere/changes/swap-agent.json"} if with_change else set()),
    }
    assert not any("/build/" in line[3:] for line in status.splitlines())


def test_scratch_release_and_in_memory_named_documents(tmp_path: Path) -> None:
    experiment = tmp_path / "source"
    ok(AWERE, tmp_path, "init", experiment)
    project = experiment / "study"
    sdk(experiment, "init", "--template", "turn-based", "--publisher", "lab", project)
    exp = testing.scratch_experiment(tmp_path / "scratch", project=project)
    spec = json.loads((experiment / "drafts/study-setup.json").read_text())
    assert spec["components"]["lab.study.world"] == "0.1.0"
    exp.add_spec("baseline", spec)
    named = exp.plan("baseline")
    assert exp.plan(spec, base=project).lock_digest == named.lock_digest
    for field, references in (
        (
            "digest",
            {key: item.component for key, item in named.instances.items()},
        ),
        (
            "path",
            {
                key: f"scratch/build/components/{row['component'].rsplit('.', 1)[1]}"
                for key, row in spec["instances"].items()
            },
        ),
    ):
        same = {
            **spec,
            "components": {key: {field: value} for key, value in references.items()},
            "instances": {
                key: {**row, "component": key} for key, row in spec["instances"].items()
            },
        }
        assert exp.plan(same, base=tmp_path).lock_digest == named.lock_digest

    change = json.loads((project.parent / "drafts/swap-agent.json").read_text())
    exp.add_change("swap", change)
    change_text = exp.show_change("swap").documents[0].text
    assert change_text is not None
    assert json.loads(change_text)["changes"] == [
        {"kind": "set_config", "instance": "agent", "set": {"last": True}}
    ]

    assert "Resolved to" not in ok(
        AWERE, project, "run", "baseline", "--plan", "-e", exp.path
    )
    mixed = json.loads(json.dumps(spec))
    mixed["components"]["player"] = runs.component_reference(
        "lab.study", "agent", "0.1.0"
    )
    del mixed["components"]["lab.study.agent"]
    mixed["instances"]["agent"]["component"] = "player"
    exp.add_spec("mixed", mixed)
    display = ok(AWERE, project, "run", "mixed", "--plan", "-e", exp.path)
    assert "Resolved to" in display and "lab.study.agent@0.1.0" in display
    assert "lab.study.world@0.1.0" not in display
    assert {row.resolved for row in exp.plan("mixed").references} == {
        "lab.study.agent@0.1.0",
        "lab.study.world@0.1.0",
    }

    sdk(project, "pack", "--release-version", "0.2.0")
    exp.install(project / "build")
    del spec["components"]["lab.study.world"]
    spec["components"]["world"] = {"component": "lab.study.world"}
    spec["instances"]["world"]["component"] = "world"
    with pytest.raises(runs.Refused) as ambiguous:
        exp.plan(spec)
    assert ambiguous.value.refusal.code == "component_version_ambiguous"
    assert "explicit version" in ambiguous.value.refusal.fix


@pytest.mark.parametrize(
    ("name", "primary", "changes"),
    [
        ("meeting", "meeting-setup", ("ben-forgets", "ben-free")),
        ("memory-bot", "memory-bot-setup", ()),
    ],
)
def test_example_writes_source_and_names_its_drafts(
    tmp_path: Path, name: str, primary: str, changes: tuple[str, ...]
) -> None:
    source = tmp_path / "source"
    ok(
        SDK,
        tmp_path,
        "example",
        name,
        source,
        "--source-only",
        "--awere",
        "missing-awere",
    )
    assert not (source / "build").exists() and not (source / ".awere").exists()
    project = tmp_path / "my-study"
    assert sdk(tmp_path, "example", name, project).splitlines() == [
        f"wrote the {name} example into my-study/{name}",
        "next:",
        "  cd my-study",
        f"  awere-sdk pack {name}",
        f"  awere install {name}/build/",
    ]
    exp = runs.Experiment(project)
    component_project = project / name
    assert not (component_project / "build").exists()
    assert not json.loads(ok(AWERE, project, "list", "components", "--json"))["entries"]
    assert (component_project / "pyproject.toml").is_file()
    assert not (component_project / "drafts").exists()
    assert not (component_project / ".awere").exists()
    assert not (project / "pyproject.toml").exists()
    assert {row.name for row in exp.list_specs().documents} == (
        {primary} if name == "meeting" else {primary, "memory-bot-data"}
    )
    assert tuple(row.name for row in exp.list_changes().documents) == changes
    sdk(project, "pack", name)
    ok(AWERE, project, "install", f"{name}/build/")
    assert exp.plan(primary).references
    if name == "memory-bot":
        doc = json.loads((project / "drafts/memory-bot-data.json").read_text())
        with pytest.raises(runs.Refused, match="paris-script"):
            exp.plan(doc)
        ok(
            AWERE,
            project,
            "install",
            "--data",
            "memory-bot/inputs/paris",
            "--name",
            "paris-script",
        )
        assert any(
            ref.reference == {"name": "paris-script"}
            for ref in exp.plan(doc).references
        )


@pytest.fixture
def model_experiment(tmp_path: Path) -> Path:
    project = tmp_path / "bot-study"
    sdk(tmp_path, "example", "memory-bot", project)
    memory = project / "memory-bot"
    model = project / "model-bot"
    source = tmp_path / "model-source"
    sdk(tmp_path, "example", "model-bot", source, "--source-only")
    image = tomllib.loads((source / "pyproject.toml").read_text())["tool"]["awere-sdk"]
    sdk(
        memory,
        "pack",
        "--release-version",
        "0.2.0",
        "--image",
        image["image"],
        "--image-reference",
        image["image-reference"],
    )
    exp = runs.Experiment(project)
    exp.install(memory / "build")
    assert "  cd ..\n  awere-sdk pack model-bot\n" in sdk(
        memory, "example", "model-bot"
    )
    for name in ("model-live", "model-recorded"):
        assert (project / "drafts" / f"{name}.json").read_bytes() == (
            source / "drafts" / f"{name}.json"
        ).read_bytes()
    assert {row.name for row in exp.list_specs().documents} == {
        "memory-bot-setup",
        "memory-bot-data",
        "model-live",
        "model-recorded",
    }
    sdk(project, "pack", "model-bot")
    exp.install(model / "build")
    schema = "build/schemas/memory-bot.message/1.0.json"
    assert json.loads((model / schema).read_bytes()) == json.loads(
        (memory / schema).read_bytes()
    )
    assert not (memory / "cache").exists()
    return project


def test_pack_uses_schema_from_enclosing_experiment(tmp_path: Path) -> None:
    experiment = tmp_path / "bot-study"
    ok(AWERE, tmp_path, "init", experiment, "--protect-data")
    sdk(tmp_path, "example", "memory-bot", experiment)
    sdk(experiment, "pack", "memory-bot")
    ok(AWERE, experiment, "install", "memory-bot/build/")
    project = experiment / "model-bot"
    sdk(tmp_path, "example", "model-bot", project, "--source-only")
    sdk(tmp_path, "pack", "bot-study/model-bot", "-o", "result")
    schema = "schemas/memory-bot.message/1.0.json"
    built = tmp_path / "result" / schema
    assert built.read_bytes() == (experiment / "memory-bot/build" / schema).read_bytes()
    assert not (project / "build").exists()
    assert not (project / "cache").exists()
    exp = runs.Experiment(experiment)
    shown = exp.show_schema("memory-bot.message")
    assert shown.document == json.loads(built.read_bytes())
    assert shown.digest == next(
        entry.digest
        for entry in exp.list_schemas().schemas
        if entry.id == "memory-bot.message"
    )


def test_model_plan_checks_model_configuration(model_experiment: Path) -> None:
    project = model_experiment
    exp = runs.Experiment(project)
    draft = json.loads((project / "drafts/model-live.json").read_text())
    replay = json.loads((project / "drafts/model-recorded.json").read_text())
    config = draft["instances"]["bot"]["config"]
    assert (
        config
        == replay["instances"]["bot"]["config"]
        == {
            "model": "openai/gpt-4.1-mini",
            "path": "/api/v1/chat/completions",
            "system": "Remember facts. Reply briefly.",
        }
    )
    for spec in (draft, replay):
        assert spec["instances"]["bot"]["network_bindings"] == {
            "provider": "openrouter.ai"
        }
        assert spec["credential_identities"]["provider"]["scope"] == (
            "openrouter.ai" + config["path"]
        )
    assert draft["network"]["routes"][PROVIDER]["paths"] == [config["path"]]
    with open_run(project / "model-bot/model-live.awere-run") as source:
        run_id = source.run_id
    assert replay["network"]["routes"][PROVIDER] == {
        "target": {"recording": {"run": run_id}},
        "duration_source": {"kind": "declared", "duration": "1/10"},
        "credentials": ["provider"],
    }

    credentials = {"provider": "fixture-chat-secret"}
    with pytest.warns(runs.AwereNotice) as notices:
        assert exp.plan(draft, credentials=credentials).references
    assert any("key provider → openrouter.ai" in str(item.message) for item in notices)
    del config["model"]
    with pytest.raises(runs.Refused) as invalid:
        exp.plan(draft, credentials=credentials)
    assert invalid.value.refusal.code == "config_invalid"
    assert "model" in invalid.value.refusal.why


def test_model_bot_replays_the_shipped_recording(
    model_experiment: Path, host_socket: None
) -> None:
    experiment = model_experiment
    exp = runs.Experiment(experiment, allow_environment_mismatch=True)
    spec = json.loads((experiment / "drafts/model-recorded.json").read_text())
    spec["options"]["isolation"] = "debug"
    ok(AWERE, experiment, "import", "model-bot/model-live.awere-run")
    run = exp.run(spec)
    testing.assert_succeeded(run)
    evidence = list(exp.read_evidence(run))
    assert len(evidence) == 3
    expected = exp.read_evidence("model-live")
    assert [item.record for item in evidence] == [item.record for item in expected]


def test_example_requires_an_experiment_when_dir_is_omitted(tmp_path: Path) -> None:
    absent = invoke(SDK, tmp_path, "example", "meeting")
    assert absent.returncode == 64
    assert "supply DIR" in absent.stderr
    assert not list(tmp_path.iterdir())
    directory = tmp_path / "existing"
    directory.mkdir()
    absent = invoke(SDK, tmp_path, "example", "meeting", directory)
    assert absent.returncode == 2
    assert not list(directory.iterdir())


def test_example_adds_to_an_existing_experiment(tmp_path: Path) -> None:
    experiment = tmp_path / "study"
    ok(AWERE, tmp_path, "init", experiment)
    note = experiment / "notes.txt"
    note.write_text("experiment notes")
    draft = experiment / "drafts/work-in-progress.json"
    draft.parent.mkdir()
    draft.write_text("unfinished input")
    sdk(tmp_path, "example", "meeting", experiment)
    assert note.read_text() == "experiment notes"
    assert draft.read_text() == "unfinished input"
    assert (experiment / "meeting/pyproject.toml").is_file()
    assert not (experiment / "meeting/build").exists()
    assert [row.name for row in runs.Experiment(experiment).list_specs().documents] == [
        "meeting-setup"
    ]


def test_init_template_outside_an_experiment(tmp_path: Path) -> None:
    project = tmp_path / "components"
    output = sdk(tmp_path, "init", project, "--template", "dialogue")
    assert "The template's run spec needs an experiment." in output.splitlines()[-1]
    assert (project / "src/components/bot.py").is_file()
    for path in (project, tmp_path):
        assert not (path / ".awere").exists()
        assert not (path / "drafts").exists()


@pytest.mark.parametrize("occupied", ["project", "draft", "saved-spec", "saved-change"])
def test_example_preserves_existing_project_and_inputs(
    tmp_path: Path, occupied: str
) -> None:
    experiment = tmp_path / "study"
    ok(AWERE, tmp_path, "init", experiment)
    destination = experiment / "meeting"
    if occupied in {"project", "draft"}:
        path = (
            destination / "README.md"
            if occupied == "project"
            else experiment / "drafts/meeting-setup.json"
        )
        path.parent.mkdir()
        path.write_text("keep this")
    else:
        kind, name = (
            ("spec", "meeting-setup")
            if occupied == "saved-spec"
            else ("change", "ben-free")
        )
        path = tmp_path / "input.json"
        path.write_text(
            json.dumps(
                {
                    "format": "awere.run-spec",
                    "version": 1,
                    "components": {},
                    "instances": {},
                    "options": {"isolation": "debug"},
                }
                if kind == "spec"
                else {"format": "awere.change-set", "version": 1, "changes": []}
            )
        )
        ok(AWERE, experiment, "add", kind, name, path)
    rejected = invoke(SDK, experiment, "example", "meeting")
    assert rejected.returncode == 2 and "destination_not_empty" in rejected.stderr
    assert not (destination / "pyproject.toml").exists()
    if occupied in {"project", "draft"}:
        assert path.read_text() == "keep this"
    else:
        assert ok(AWERE, experiment, "show", kind, name) == path.read_text()


def test_init_template_preserves_existing_draft(tmp_path: Path) -> None:
    ok(AWERE, tmp_path, "init")
    draft = tmp_path / "drafts/study-setup.json"
    draft.parent.mkdir()
    draft.write_text("keep this")
    rejected = invoke(SDK, tmp_path, "init", "bot", "--template", "dialogue")
    assert rejected.returncode == 2 and "destination_not_empty" in rejected.stderr
    assert draft.read_text() == "keep this"
    assert not (tmp_path / "bot").exists()


def test_an_unknown_example_name_is_a_usage_error(tmp_path: Path) -> None:
    refused = invoke(SDK, tmp_path, "example", "tutorial", "study", "--source-only")
    assert refused.returncode == 64, refused.stderr
    assert "unknown example 'tutorial'" in refused.stderr
    assert "meeting" in refused.stderr
    assert not (tmp_path / "study").exists()


def test_example_and_template_refuse_a_missing_framework(tmp_path: Path) -> None:
    missing = invoke(
        SDK, tmp_path, "example", "meeting", "study", "--awere", "missing-awere"
    )
    assert missing.returncode == 2 and "awere_not_found" in missing.stderr
    assert "why:" in missing.stderr and "fix:" in missing.stderr
    assert not (tmp_path / "study").exists()
    missing = invoke(
        SDK,
        tmp_path,
        "init",
        "--template",
        "turn-based",
        "study",
        "--awere",
        "missing-awere",
    )
    assert missing.returncode == 2 and "awere_not_found" in missing.stderr
    assert not (tmp_path / "study").exists()

    project = tmp_path / "example"
    sdk(tmp_path, "example", "turn-based", project)
    exp = runs.Experiment(project)
    assert [row.name for row in exp.list_specs().documents] == [
        "turn-based-setup",
        "turn-based-tasks",
    ]
    sdk(project, "pack", "turn-based")
    ok(AWERE, project, "install", "turn-based/build/")
    assert exp.plan("turn-based-setup").references
    assert exp.plan("turn-based-tasks").references


@pytest.mark.parametrize("kind", TEMPLATES)
def test_template_component_check(tmp_path: Path, kind: str, host_socket: None) -> None:
    project = tmp_path / "study"
    sdk(tmp_path, "init", "--template", kind, "--source-only", project)
    entries = {
        "blank": ("study.study:Study",),
        "dialogue": ("study.user:User", "study.bot:Bot"),
    }.get(kind, ("study.world:World", "study.agent:Agent"))
    for entry in entries:
        report = sdk(project, "check", entry, "--timeout", "12")
        assert "grade: 3 Deterministic" in report


def verify(project: Path, run: str, expected: tuple[bool, bool, bool]) -> None:
    archive = f"{run}.awere-run"
    ok(AWERE, project, "export", "run", run, "-o", archive)
    report = json.loads(
        ok((sys.executable, "-m", "awere_verify"), project, archive, "--json")
    )
    assert report["verdict"] == "valid", report
    assert (
        tuple(
            report["layers"][key]["claimable"]
            for key in ("replay", "reexecution", "continuation")
        )
        == expected
    )


@pytest.mark.parametrize("kind", WITH_OPPONENT)
def test_debug_template_run_derive_and_verify(
    tmp_path: Path, kind: str, host_socket: None
) -> None:
    experiment = tmp_path / "study"
    ok(AWERE, tmp_path, "init", experiment)
    project = experiment / "components"
    sdk(experiment, "init", "--template", kind, project)
    sdk(project, "pack")
    exp = runs.Experiment(experiment)
    exp.install(project / "build")
    first = exp.run("study-setup", name="first")
    testing.assert_succeeded(first)
    verify(experiment, "first", (True, False, False))
    changed = exp.derive(first, "cp-1-1", changes="swap-agent", name="swapped")
    testing.assert_succeeded(changed)
    changes = json.loads((project.parent / "drafts/swap-agent.json").read_text())[
        "changes"
    ]
    testing.assert_succeeded(
        exp.derive(first, "cp-1-1", changes=changes, base=project, name="inline")
    )
    assert_git_status(experiment)


def test_mid_game_derive_changes_the_opponents_choice(
    tmp_path: Path, host_socket: None
) -> None:
    experiment = tmp_path / "study"
    ok(AWERE, tmp_path, "init", experiment)
    project = experiment / "turns"
    sdk(experiment, "init", "--template", "turn-based", project)
    sdk(project, "pack")
    exp = runs.Experiment(experiment)
    exp.install(project / "build")
    spec = json.loads((experiment / "drafts/study-setup.json").read_text())
    spec["options"]["checkpoints"] = ["2"]
    first = exp.run(spec, name="first")
    testing.assert_succeeded(first)
    kept = exp.derive(first, "cp-1-1", name="kept")
    changed = exp.derive(first, "cp-1-1", changes="swap-agent", name="changed")
    for run in (kept, changed):
        testing.assert_succeeded(run)
    actual = [row.record for row in exp.read_evidence(first)]
    assert [row.record for row in exp.read_evidence(kept)] == actual[1:]
    assert next(exp.read_evidence(changed)).record == {
        "turn": 2,
        "heaps": [2, 4, 2],
        "taken": 3,
        "score": 3,
    }


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    base = tmp_path_factory.mktemp("study-image")
    store = Store(base / "images")
    return store.root, install_host_image(store, base)


@needs_network_backend
@pytest.mark.parametrize("kind", STUDIES)
def test_l2_template_verifies_all_layers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    host_socket: None,
    image: tuple[Path, str],
) -> None:
    path, digest = image
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(path))
    experiment = tmp_path / "study"
    ok(AWERE, tmp_path, "init", experiment)
    project = experiment / "components"
    sdk(experiment, "init", "--template", kind, project)
    sdk(project, "pack", "--image", digest, "--release-version", "0.2.0")
    exp = runs.Experiment(experiment)
    exp.install(project / "build")
    spec = json.loads((experiment / "drafts/study-setup.json").read_text())
    spec["options"]["isolation"] = "L2"
    spec["components"] = dict.fromkeys(spec["components"], "0.2.0")
    testing.assert_succeeded(exp.run(spec, name="l2"))
    verify(experiment, "l2", (True, True, True))


def reply(request: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
    assert request["method"] == "POST"
    assert request["path"] == "/api/v1/chat/completions"
    headers = request["headers"]
    assert isinstance(headers, list)
    assert ["authorization", "Bearer fixture-chat-secret"] in headers
    body = json.loads(str(request["body"]))
    assert body["model"] == "openai/gpt-4.1-mini"
    answer = (
        "Your name is Ana." if body["messages"][-1]["content"].endswith("?") else "OK."
    )
    return (
        200,
        [("content-type", "application/json")],
        json.dumps({"choices": [{"message": {"content": answer}}]}).encode(),
    )


def test_model_bot_runs_against_recording_made_from_the_fake_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_experiment: Path,
    host_socket: None,
) -> None:
    project = model_experiment
    exp = runs.Experiment(project, allow_environment_mismatch=True)
    draft = json.loads((project / "drafts/model-recorded.json").read_text())
    draft["options"]["isolation"] = "debug"
    live = json.loads((project / "drafts/model-live.json").read_text())
    live["options"]["isolation"] = "debug"
    authority = Authority(tmp_path)
    ca_path = tmp_path / "test-ca.pem"
    ca_path.write_text(authority.pem)
    server = Destination(reply, tls=authority, names=(PROVIDER,))
    try:
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_path))
        live["network"]["routes"][PROVIDER]["pin"] = {
            "address": "127.0.0.1",
            "port": server.port,
        }
        testing.assert_succeeded(
            exp.run(
                live,
                name="model-live",
                credentials={"provider": "fixture-chat-secret"},
            )
        )
        recording = tmp_path / "model-live.awere-run"
        ok(AWERE, project, "export", "run", "model-live", "-o", recording)
    finally:
        server.close()

    from awere.runs.history import source_recording

    with open_run(recording) as history:
        draft["network"]["routes"][PROVIDER]["target"]["recording"]["run"] = (
            history.run_id
        )
        copied = source_recording(history, PROVIDER)
        assert sum(row["phase"] == "intent" for _, row in history.iter_network()) == 3
    entries = copied.entries(PROVIDER)
    assert len(entries) == 3
    for entry in entries:
        assert entry.request is not None
        headers = entry.request["headers"]
        assert isinstance(headers, list)
        assert ["authorization", "Bearer awere-provider-placeholder"] in headers
    assert b"fixture-chat-secret" not in copied.data

    replay = tmp_path / "replay"
    ok(AWERE, tmp_path, "init", replay)
    for component in ("memory-bot", "model-bot"):
        ok(AWERE, replay, "install", project / component / "build")
    ok(AWERE, replay, "import", recording)
    exp = runs.Experiment(replay, allow_environment_mismatch=True)
    testing.assert_succeeded(exp.run(draft, name="model-recorded"))
    evidence = [row.record for row in exp.read_evidence("model-recorded")]
    assert evidence == [row.record for row in exp.read_evidence("model-live")]
    assert evidence[-1] == {
        "prompt": "What is my name?",
        "reply": "Your name is Ana.",
    }
    verify(replay, "model-recorded", (True, False, False))

    no_credential = deepcopy(draft)
    del no_credential["credential_identities"]
    del no_credential["instances"]["bot"]["credentials"]
    del no_credential["network"]["routes"][PROVIDER]["credentials"]
    with pytest.raises(runs.Refused) as missing:
        exp.plan(no_credential)
    assert missing.value.refusal.code == "credential_grant_missing"

    drop_content_type = deepcopy(draft)
    drop_content_type["network"]["routes"][PROVIDER]["request_headers"] = []
    mismatch = exp.run(drop_content_type, name="different-headers")
    assert mismatch.state == "failed"
    (failure,) = mismatch.failures.values()
    assert failure.code == "recording_miss"
    assert "request 1" in failure.message and "header" in failure.message

    draft["instances"]["user"]["config"]["lines"][0] = "My name is Jo."
    mismatch = exp.run(draft, name="model-miss")
    assert mismatch.state == "failed"
    (failure,) = mismatch.failures.values()
    assert failure.code == "recording_miss"
    assert "request 1" in failure.message and "/messages/1/content" in failure.message

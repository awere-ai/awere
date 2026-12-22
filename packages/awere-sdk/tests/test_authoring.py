"""The `awere-sdk` command: the template, pack, check, schema sync, the
probe and the refusals. `awere` is a development dependency of these tests: the
command runs it as a user's environment would."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import textwrap
import tomllib
from pathlib import Path

import pytest

from awere_sdk import __version__
from awere_sdk._authoring import framework
from awere_sdk._refusal import Refused

HERE = Path(__file__).resolve().parent
FEATURES = HERE / "projects" / "features"
AWERE = f"{sys.executable} -m awere"

pytestmark = pytest.mark.integration


def sdk(
    *arguments: str,
    cwd: Path,
    awere: bool = True,
    awere_command: str = AWERE,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `awere-sdk ARGUMENTS` in `cwd` (with this interpreter's `awere`, or the
    command `awere_command`)."""
    extra = ["--awere", awere_command] if awere else []
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
    return subprocess.run(
        [sys.executable, "-B", "-m", "awere_sdk._authoring.cli", *arguments, *extra],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=environment,
    )


def refused(result: subprocess.CompletedProcess[str], code: str) -> None:
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert result.stderr.startswith(f"{code}: "), result.stderr


@pytest.mark.parametrize("attached", [False, True])
def test_framework_without_json_keeps_only_the_redacted_diagnostic(
    attached: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    literal = "PRIVATE-test-credential"
    value = f"api={literal}"
    args = [f"--credential={value}"] if attached else ["--credential", value]
    monkeypatch.setattr(
        framework.subprocess,
        "run",
        lambda command, **_: subprocess.CompletedProcess(
            command, 64, "", f"awere: error: invalid argument {value!r} ({literal})"
        ),
    )
    with pytest.raises(Refused) as raised:
        framework.Awere(("awere",), __version__).run(
            "component", "check", *args, stopped="checking the component"
        )
    (item,) = raised.value.refusals
    assert "invalid argument" in item.why and "exited 64" in item.why
    assert literal not in str(item)


def test_readme_probe_leaves_the_packed_release_installable(tmp_path: Path) -> None:
    def command(cwd: Path, *words: str) -> str:
        done = subprocess.run(
            [sys.executable, "-m", "awere", *words],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout

    command(tmp_path, "init", "study")
    study = tmp_path / "study"
    created = sdk("init", "chess", "--publisher", "bob", cwd=study)
    assert created.returncode == 0, created.stderr
    chess = study / "chess"
    for words in (("pack",), ("probe", "probe/")):
        result = sdk(*words, cwd=chess, awere=words[0] == "pack")
        assert result.returncode == 0, result.stderr
    assert (chess / "probe" / "awere-host").is_file()
    command(study, "install", "chess/build/")
    assert "bob.chess.chess" in command(study, "list", "components")


def test_init_help_describes_the_blank_template_option(tmp_path: Path) -> None:
    help_text = " ".join(sdk("init", "--help", cwd=tmp_path).stdout.split())
    assert "blank template only" in help_text
    assert "--cache" not in help_text
    invalid = sdk(
        "init", "chess", "--component", "custom", "--template", "dialogue", cwd=tmp_path
    )
    assert invalid.returncode != 0 and "blank" in invalid.stderr


def test_dialogue_init_writes_scripts_with_its_draft(tmp_path: Path) -> None:
    subprocess.run(
        [sys.executable, "-m", "awere", "init", "study"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    study = tmp_path / "study"
    for cwd, mode in ((tmp_path, ()), (study, ("--source-only",))):
        created = sdk("init", "sources", "--template", "dialogue", *mode, cwd=cwd)
        assert created.returncode == 0, created.stderr
        assert "input scripts" not in created.stdout
        assert not (cwd / "inputs").exists()
        assert not (cwd / "drafts").exists()
        assert not (cwd / "sources/inputs").exists()

    paris = study / "inputs/paris/lines.txt"
    rome = study / "inputs/rome/lines.txt"
    rome.parent.mkdir(parents=True)
    rome.write_text("An existing script.\n")
    refused(
        sdk("init", "bot", "--template", "dialogue", cwd=study), "destination_not_empty"
    )
    assert rome.read_text() == "An existing script.\n"
    assert not paris.exists()
    assert not (study / "bot").exists()
    assert not (study / "drafts").exists()
    rome.unlink()

    created = sdk("init", "study/bot", "--template", "dialogue", cwd=tmp_path)
    assert created.returncode == 0, created.stderr
    assert (
        "wrote its input scripts to study/inputs/paris/lines.txt"
        " and study/inputs/rome/lines.txt"
    ) in created.stdout.splitlines()
    assert (study / "drafts/study-setup.json").is_file()
    assert not (study / "bot/inputs").exists()
    for path in (paris, rome):
        source = EXAMPLES / "memory-bot" / path.relative_to(study)
        assert path.read_bytes() == source.read_bytes()
    assert paris.read_text() == "My name is Jo.\nMy city is Paris.\nWhat is my city?\n"
    assert rome.read_text() == paris.read_text().replace("Paris", "Rome")


def test_refusal_colour_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    (tmp_path / "failed-project").write_text("already here")
    args = ("init", "failed-project", "--publisher", "bob")
    plain = sdk(*args, cwd=tmp_path, awere=False)
    assert plain.returncode == 2 and "\x1b" not in plain.stderr
    forced = sdk(*args, cwd=tmp_path, awere=False, env={"FORCE_COLOR": "1"})
    assert forced.returncode == 2
    assert re.match(r"\x1b\[31m\w+\x1b\[0m:", forced.stderr)
    assert "  \x1b[1mfix:" in forced.stderr
    assert "failed-project" in forced.stderr
    assert re.sub(r"\x1b\[\d+m", "", forced.stderr) == plain.stderr
    disabled = sdk(
        *args, cwd=tmp_path, awere=False, env={"FORCE_COLOR": "1", "NO_COLOR": "1"}
    )
    assert disabled.returncode == plain.returncode and disabled.stderr == plain.stderr


@pytest.fixture
def chess(tmp_path: Path) -> Path:
    result = sdk("init", "chess", "--publisher", "bob", cwd=tmp_path, awere=False)
    assert result.returncode == 0, result.stderr
    return tmp_path / "chess"


def test_the_template_passes_check_and_its_unit_test(chess: Path) -> None:
    assert sorted(
        str(p.relative_to(chess)) for p in chess.rglob("*") if p.is_file()
    ) == [
        ".gitignore",
        "conformance.py",
        "pyproject.toml",
        "src/chess/__init__.py",
        "src/chess/chess.py",
        "src/chess/schemas.py",
        "tests/test_chess.py",
    ]
    project = tomllib.loads((chess / "pyproject.toml").read_text())
    assert project["dependency-groups"]["dev"] == [
        f"awere=={__version__}",
        f"awere-verify=={__version__}",
        "pytest",
    ]
    checked = sdk("check", "chess.chess:Chess", cwd=chess)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert checked.stdout.splitlines()[-1] == "ok"
    tested = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=chess,
        capture_output=True,
        text=True,
    )
    assert tested.returncode == 0, tested.stdout + tested.stderr


def test_check_runs_only_declared_spawn_targets(chess: Path) -> None:
    module = chess / "src/chess/chess.py"
    source, handler, _ = module.read_text().partition("    @action.handler")
    assert handler
    source += """    @action.handler
    async def on_action(self, ctx, item):
        ctx.spawn(self.add, item.value.value)

    @sdk.task
    async def add(self, ctx, value):
        self.state.total += value * self.state.scale
        ctx.emit(self.observation, Observation(total=self.state.total), after="1/10")
"""
    module.write_text(source)
    checked = sdk("check", "chess.chess:Chess", cwd=chess)
    assert checked.returncode == 0, checked.stdout + checked.stderr

    module.write_text(source.replace("    @sdk.task\n", ""))
    checked = sdk("check", "chess.chess:Chess", cwd=chess)
    assert checked.returncode != 0
    assert "add @sdk.task" in checked.stdout + checked.stderr


def _packed_manifest(directory: Path) -> dict[str, object]:
    manifests = list(directory.rglob("manifest.json"))
    if manifests:
        return json.loads(manifests[0].read_text())
    (bundle,) = list(directory.glob("*.tar*")) or list(directory.rglob("*.pkg"))
    with tarfile.open(bundle) as archive:
        member = next(m for m in archive if m.name.endswith("manifest.json"))
        extracted = archive.extractfile(member)
        assert extracted is not None
        return json.loads(extracted.read())


def test_the_image_digest_may_come_from_the_project_or_the_command(chess: Path) -> None:
    """The digest is written into the manifest; a conflict is refused."""
    first, second = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    packed = sdk(
        "pack", "--component", "chess.chess:Chess", "--image", first, "--image-reference", "r/x:1",
        cwd=chess,
    )  # fmt: skip
    assert packed.returncode == 0, packed.stderr
    found = _packed_manifest(chess / "build" / "components" / "chess")
    assert found["image"] == {"digest": first, "reference": "r/x:1"}
    pyproject = chess / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            "[tool.awere-sdk]", f'[tool.awere-sdk]\nimage = "{second}"', 1
        )
    )
    again = sdk("pack", "--component", "chess.chess:Chess", cwd=chess)
    assert again.returncode == 0, again.stderr
    assert _packed_manifest(chess / "build" / "components" / "chess")["image"] == {
        "digest": second
    }
    module = chess / "src" / "chess" / "chess.py"
    text = module.read_text()
    module.write_text(
        re.sub(
            r"(class Chess\(sdk\.Component\[[^\n]*\n)",
            lambda m: m.group(1) + f'    image = sdk.Image("{first}")\n',
            text,
            count=1,
        )
    )
    refused(
        sdk("pack", "--component", "chess.chess:Chess", cwd=chess),
        "component_declaration_invalid",
    )
    assert (
        sdk(
            "pack", "--component", "chess.chess:Chess", "--image", first, cwd=chess
        ).returncode
        == 0
    )


def test_add_and_pack_write_a_release(tmp_path: Path) -> None:
    init = sdk("init", "meeting", "--component", "room", cwd=tmp_path, awere=False)
    assert init.returncode == 0, init.stderr
    project = tmp_path / "meeting"
    added = sdk("add", "attendee", cwd=project, awere=False)
    assert added.returncode == 0, added.stderr
    pyproject = tomllib.loads((project / "pyproject.toml").read_text())
    assert pyproject["tool"]["awere-sdk"]["components"] == [
        "meeting.room:Room",
        "meeting.attendee:Attendee",
    ]
    packed = sdk("pack", cwd=project)
    assert packed.returncode == 0, packed.stderr
    build = project / "build"
    assert sorted(p.name for p in (build / "components").iterdir()) == [
        "attendee",
        "room",
    ]
    assert sorted(path.name for path in (build / "schemas").iterdir()) == [
        "meeting.action",
        "meeting.attendee-config",
        "meeting.config",
        "meeting.observation",
    ]
    descriptor = json.loads((build / "awere-release.json").read_text())
    assert descriptor["format"] == "awere.release" and descriptor["name"] == "meeting"
    assert descriptor["release_version"] == "0.1.0"
    assert set(descriptor["components"]) == {"attendee", "room"}
    assert len(descriptor["schemas"]) == 4
    package = build / "components" / "room"
    manifest = json.loads((package / "manifest.json").read_text())
    assert manifest["entry"] == "meeting.room:Room"
    assert manifest["host"] == {"command": ["awere-host"]}
    assert manifest["config_schema"] == {"id": "meeting.config", "version": "1.0"}
    assert {p["name"]: p["direction"] for p in manifest["ports"]} == {
        "action": "in",
        "observation": "out",
    }
    with tarfile.open(package / "bundle.tar") as bundle:
        names = set(bundle.getnames())
    assert "awere-host" in names and "meeting/room.py" in names
    assert "awere_sdk/__init__.py" in names and "awere_sdk/host.py" in names
    assert not [n for n in names if n.startswith("awere_sdk/_authoring")]
    # The run layer is caller tooling too (`awere_sdk.runs`, its generated documents).
    assert not [n for n in names if n.startswith("awere_sdk/_runs")]
    assert "awere_sdk/runs.py" not in names
    assert "awere_sdk/testing.py" in names
    assert not [n for n in names if "__pycache__" in n or n.endswith(".pyc")]
    assert not (build / ".stage").exists()
    scenario = json.loads((package / "conformance.json").read_text())
    assert scenario["deterministic"] is True and len(scenario["injections"]) == 2


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            '[other]\r\ncomponents = ["other:Other"]\r\n'
            '[tool . "awere-sdk"] # keep\r\n'
            "'components'  = [\r\n  'chess.chess:Chess', # first\r\n] # defaults\r\n",
            '[other]\r\ncomponents = ["other:Other"]\r\n'
            '[tool . "awere-sdk"] # keep\r\n'
            "'components'  = [\r\n  'chess.chess:Chess', # first\r\n"
            '  "chess.referee:Referee",\r\n] # defaults\r\n',
        ),
        (
            "[tool.awere-sdk]\ncomponents = [\n\t'chess.chess:Chess' # first\n]\n",
            "[tool.awere-sdk]\ncomponents = [\n\t'chess.chess:Chess', # first\n"
            '\t"chess.referee:Referee"\n]\n',
        ),
        (
            '[tool.awere-sdk] # missing list\nname = "bob.chess"\n',
            '[tool.awere-sdk] # missing list\ncomponents = ["chess.referee:Referee"]\n'
            'name = "bob.chess"\n',
        ),
        (
            'tool.awere-sdk = { components = ["chess.chess:Chess"] }\n',
            'tool.awere-sdk = { components = ["chess.chess:Chess", "chess.referee:Referee"] }\n',
        ),
        (
            'tool.awere-sdk = { name = "bob.chess" }\n',
            'tool.awere-sdk = { components = ["chess.referee:Referee"], name = "bob.chess" }\n',
        ),
        (
            '[tool.awere-sdk]\ncomponents = ["chess.referee:Referee"]\n',
            '[tool.awere-sdk]\ncomponents = ["chess.referee:Referee"]\n',
        ),
    ],
)
def test_add_preserves_pyproject_formatting(
    chess: Path, before: str, after: str
) -> None:
    pyproject = chess / "pyproject.toml"
    pyproject.write_bytes(before.encode())
    added = sdk("add", "referee", cwd=chess, awere=False)
    assert added.returncode == 0, added.stderr
    assert pyproject.read_bytes() == after.encode()


@pytest.mark.parametrize(
    "entry",
    [
        "features.timers:Timers",
        "features.mounted:Mounted",
        "features.asking:Client",
        "features.asking:Server",
        "features.pictures:Pictures",
        "features.jsonform:Json",
        "features.workdir:Workdir",
        "features.dynamic_instances:Census",
    ],
)
def test_every_feature_fixture_passes_check(entry: str, tmp_path: Path) -> None:
    project = tmp_path / "features"
    shutil.copytree(
        FEATURES, project, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    checked = sdk("check", entry, cwd=project)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert checked.stdout.splitlines()[-1] == "ok"


def test_a_package_scenario_holds_json_values_for_the_json_form(tmp_path: Path) -> None:
    """A package scenario of a component with a `json=True` input, a
    `json=True` served request and a `sdk.JsonValue` configuration holds plain JSON
    values; `check` passes and runs the determinism check, and `pack` writes them."""
    project = tmp_path / "features"
    shutil.copytree(
        FEATURES, project, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    checked = sdk("check", "features.jsonform:Json", "--verbose", cwd=project)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert "PASS determinism [subject]" in checked.stdout.splitlines()
    packed = sdk("pack", "--component", "features.jsonform:Json", cwd=project)
    assert packed.returncode == 0, packed.stderr
    scenario = json.loads(
        (project / "build" / "components" / "json" / "conformance.json").read_text()
    )
    assert scenario["config"] == {"period": 1}
    assert scenario["injections"][0]["value"] == {"source": "e2", "target": "e4"}
    assert scenario["requests"][0]["value"] == {"source": "c1", "target": "c2"}


def test_check_relays_the_summary_and_a_scenario_may_say_deterministic(
    tmp_path: Path,
) -> None:
    """`awere-sdk check` prints the skipped checks with their
    reasons and the suite's summary, and `--verbose` every check. the
    scenario's `deterministic=True` runs the determinism check for a class that does not
    declare `deterministic`, whose manifest stays `deterministic: false`."""
    project = tmp_path / "features"
    shutil.copytree(
        FEATURES, project, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    checked = sdk("check", "features.scripted:Scripted", cwd=project)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    lines = checked.stdout.splitlines()
    assert lines[-1] == "ok"
    summary = [line for line in lines if " checks of subject " in line]
    assert summary and "(checked as deterministic)" in summary[0], lines
    assert re.search(r": \d+ passed, 0 failed, \d+ skipped$", summary[0]), summary
    assert not [line for line in lines if line.startswith("PASS")]
    assert "SKIP lookahead [subject]: declares lookahead 0" in lines
    verbose = sdk("check", "features.scripted:Scripted", "--verbose", cwd=project)
    assert verbose.returncode == 0, verbose.stdout + verbose.stderr
    assert "PASS determinism [subject]" in verbose.stdout.splitlines()
    assert "PASS capture_every_boundary [subject]" in verbose.stdout
    assert "grade: 2 Continuable" in verbose.stdout.splitlines()
    packed = sdk("pack", "--component", "features.scripted:Scripted", cwd=project)
    assert packed.returncode == 0, packed.stderr
    manifest = json.loads(
        (project / "build" / "components" / "scripted" / "manifest.json").read_text()
    )
    assert manifest["deterministic"] is False


def test_a_package_runs_with_eager_or_deferred_annotations(chess: Path) -> None:
    """Schema classes without postponed annotations also work with PEP 649."""
    schemas = chess / "src" / "chess" / "schemas.py"
    text = schemas.read_text()
    assert "from __future__" not in text
    schemas.write_text(
        text.replace(
            "    value: int\n",
            "    value: int\n"
            '    note: str = sdk.field(default="", doc="Free text.")\n'
            "    tags: list[str] = []\n",
            1,
        )
    )
    checked = sdk("check", "chess.chess:Chess", cwd=chess)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert checked.stdout.splitlines()[-1] == "ok"


EXAMPLES = HERE.parent / "src/awere_sdk/_authoring/examples"


def _example_classes() -> list[object]:
    import re

    found = []
    for project in sorted(EXAMPLES.glob("*/pyproject.toml")):
        source = project.parent / "src"
        for module in sorted(source.rglob("*.py")):
            for name in re.findall(
                r"^class (\w+)\(sdk\.Component\[", module.read_text(), re.M
            ):
                dotted = ".".join(module.relative_to(source).with_suffix("").parts)
                found.append(
                    pytest.param(
                        project.parent.name, f"{dotted}:{name}", id=f"{dotted}:{name}"
                    )
                )
    return found


@pytest.mark.parametrize(("example", "entry"), _example_classes())
def test_every_example_class_passes_check(
    example: str, entry: str, tmp_path: Path
) -> None:
    project = tmp_path / example
    shutil.copytree(
        EXAMPLES / example,
        project,
        ignore=shutil.ignore_patterns("build", "__pycache__"),
    )
    if example == "model-bot":
        memory = tmp_path / "memory-bot"
        shutil.copytree(EXAMPLES / "memory-bot", memory)
        packed = sdk("pack", cwd=memory)
        assert packed.returncode == 0, packed.stdout + packed.stderr
        cache = str(tmp_path / "schema-cache")
        synced = sdk(
            "schema",
            "sync",
            "--from",
            str(memory / "build"),
            "--cache",
            cache,
            cwd=project,
        )
        assert synced.returncode == 0, synced.stdout + synced.stderr
        checked = sdk(
            "check",
            entry,
            "--cache",
            cache,
            "--allow-environment-mismatch",
            cwd=project,
        )
    else:
        checked = sdk("check", entry, cwd=project)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert checked.stdout.splitlines()[-1] == "ok"
    assert not (project / "build").exists()


def test_the_probe_passes_the_protocol_suite(tmp_path: Path) -> None:
    written = sdk("probe", "probe", cwd=tmp_path, awere=False)
    assert written.returncode == 0, written.stderr
    probe = tmp_path / "probe"
    assert sorted(p.name for p in probe.iterdir()) == [
        "awere-host",
        "awere_probe.py",
        "awere_sdk",
    ]
    checked = subprocess.run(
        [
            sys.executable,
            "-m",
            "awere",
            "protocol",
            "check",
            "--command",
            str(probe / "awere-host"),
            "--bundle",
            str(probe),
            "--jobs",
            "4",
            "--json",
        ],
        capture_output=True,
        text=True,
    )
    document = json.loads(checked.stdout)
    failed = [c for c in document["report"]["cases"] if c["status"] == "fail"]
    assert checked.returncode == 0 and document["ok"] and not failed, failed


# schema sync -----------------------------------------------------------------------


def _others(directory: Path, text: str = "one") -> Path:
    """A release of the acme.chat schema."""
    path = directory / "schemas/acme.chat.message/1.0.json"
    path.parent.mkdir(parents=True)
    (directory / "awere-release.json").write_text(
        json.dumps(
            {
                "format": "awere.release",
                "version": 1,
                "name": "acme.chat",
                "release_version": "1.0.0",
            }
        )
    )
    document = {
        "format": "awere.schema",
        "format_version": 1,
        "id": "acme.chat.message",
        "version": "1.0",
        "root": {"type": "Message"},
        "types": {
            "Message": {
                "type": "struct",
                "description": text,
                "fields": {"text": {"type": "string", "min_length": 1}},
            }
        },
    }
    path.write_text(json.dumps(document))
    return directory


def test_schema_sync_caches_and_generates(chess: Path, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    stale = sdk("schema", "sync", "--check", "--cache", str(cache), cwd=chess)
    assert stale.returncode == 0 and not (chess / "build").exists()
    schemas = _others(tmp_path / "acme")
    cold = sdk(
        "schema",
        "sync",
        "--from",
        str(schemas),
        "--check",
        "--cache",
        str(cache),
        cwd=chess,
    )
    assert cold.returncode == 1, cold.stderr
    assert "would cache acme.chat.message@1.0" in cold.stdout
    assert not cache.exists()
    synced = sdk(
        "schema",
        "sync",
        "acme.chat.message@1.0",
        "--from",
        str(schemas),
        "--cache",
        str(cache),
        cwd=chess,
    )
    assert synced.returncode == 0, synced.stderr
    assert not (chess / "build").exists()
    module = chess / "src" / "chess" / "external" / "acme_chat_message_v1_0.py"
    text = module.read_text()
    assert "# awere-sdk: id=acme.chat.message version=1.0 digest=sha256:" in text
    assert "class Message(_sdk.Struct):" in text
    assert '@_sdk.schema(id="acme.chat.message", version="1.0",' in text
    current = sdk("schema", "sync", "--check", "--cache", str(cache), cwd=chess)
    assert current.returncode == 0, current.stdout + current.stderr

    # A published (id, version) never changes: in the cache, and in a generated module.
    changed = sdk(
        "schema",
        "sync",
        "--from",
        str(_others(tmp_path / "acme2", "two")),
        "--cache",
        str(cache),
        cwd=chess,
    )
    refused(changed, "schema_conflict")
    shutil.rmtree(next(cache.iterdir()))
    sdk(
        "schema",
        "sync",
        "--from",
        str(tmp_path / "acme2"),
        "--cache",
        str(cache),
        cwd=chess,
    )
    regenerated = sdk("schema", "sync", "--cache", str(cache), cwd=chess)
    refused(regenerated, "schema_conflict")


def test_pack_uses_a_cached_schema_and_refuses_an_uncached_one(
    chess: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "cache"
    source = _others(tmp_path / "acme")
    vectors = source / "vectors/acme.chat.message/1.0.json"
    vectors.parent.mkdir(parents=True)
    vectors.write_text('{"format":"awere.schema-vectors","version":1,"cases":[]}\n')
    assert (
        sdk(
            "schema",
            "sync",
            "acme.chat.message@1.0",
            "--from",
            str(source),
            "--cache",
            str(cache),
            cwd=chess,
        ).returncode
        == 0
    )
    (chess / "src" / "chess" / "talker.py").write_text(
        textwrap.dedent("""\
        import awere_sdk as sdk
        from chess.external.acme_chat_message_v1_0 import Message
        from chess.schemas import Config


        class Talker(sdk.Component[Config, None]):
            said = sdk.Out(Message)

            def initialize(self, ctx: sdk.Context, config: Config) -> None:
                return None
        """)
    )
    packed = sdk(
        "pack", "--component", "chess.talker:Talker", "--cache", str(cache), cwd=chess
    )
    assert packed.returncode == 0, packed.stderr
    release = chess / "build"
    foreign = Path("schemas/acme.chat.message/1.0.json")
    assert (release / foreign).read_bytes() == (source / foreign).read_bytes()
    assert (release / vectors.relative_to(source)).read_bytes() == vectors.read_bytes()
    refused(
        sdk(
            "pack",
            "--component",
            "chess.talker:Talker",
            "--cache",
            str(tmp_path / "empty"),
            cwd=chess,
        ),
        "schema_not_cached",
    )


# Refusals -------------------------------------------------------------------------


def test_init_refusals(tmp_path: Path) -> None:
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "x").write_text("")
    refused(sdk("init", "full", cwd=tmp_path, awere=False), "destination_not_empty")
    refused(sdk("init", "My-Game", cwd=tmp_path, awere=False), "project_name_invalid")
    lives = sdk("init", "9-lives", cwd=tmp_path, awere=False)
    refused(lives, "project_name_invalid")
    assert "hyphens" in lives.stderr
    refused(
        sdk("init", "game", "--publisher", "Bob", cwd=tmp_path, awere=False),
        "publisher_invalid",
    )


def test_a_hyphenated_name_keeps_hyphens_outside_python(tmp_path: Path) -> None:
    created = sdk("init", "memory-bot", "--publisher", "bob", cwd=tmp_path, awere=False)
    assert created.returncode == 0, created.stderr
    assert "awere-sdk check memory_bot.memory_bot:MemoryBot" in created.stdout
    root = tmp_path / "memory-bot"
    settings = tomllib.loads((root / "pyproject.toml").read_text())
    assert settings["project"]["name"] == "memory-bot"
    assert settings["build-system"]["requires"] == ["uv_build>=0.13.7,<0.14.0"]
    assert settings["tool"]["awere-sdk"] == {
        "name": "bob.memory-bot",
        "components": ["memory_bot.memory_bot:MemoryBot"],
    }
    # uv_build finds the package by the distribution's name: no module-name.
    assert "uv" not in settings["tool"]
    assert (root / "src/memory_bot/memory_bot.py").is_file()
    added = sdk("add", "helper", cwd=root, awere=False)
    assert added.returncode == 0, added.stderr
    packed = sdk("pack", cwd=root)
    assert packed.returncode == 0, packed.stderr
    release = json.loads((root / "build/awere-release.json").read_text())
    assert release["name"] == "bob.memory-bot"
    assert {path.name for path in (root / "build/schemas").iterdir()} == {
        "bob.memory-bot.action",
        "bob.memory-bot.config",
        "bob.memory-bot.helper-config",
        "bob.memory-bot.observation",
    }
    synced = sdk("schema", "sync", "--check", "--cache", str(tmp_path / "c"), cwd=root)
    assert synced.returncode == 0, synced.stderr


def test_project_and_framework_refusals(chess: Path, tmp_path: Path) -> None:
    refused(sdk("pack", "--component", "a:B", cwd=tmp_path), "project_not_found")
    legacy = sdk("pack", "chess.chess:Chess", cwd=chess)
    assert legacy.returncode == 64
    assert "use --component chess.chess:Chess" in legacy.stderr
    refused(sdk("add", "chess", cwd=chess, awere=False), "component_exists")
    nowhere = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "awere_sdk._authoring.cli",
            "pack",
            "--component",
            "chess.chess:Chess",
            "--awere",
            str(tmp_path / "no-such-awere"),
        ],
        cwd=chess,
        capture_output=True,
        text=True,
    )
    refused(nowhere, "awere_not_found")
    other = tmp_path / "other-awere"
    other.write_text("#!/bin/sh\necho 'awere 1.0.0'\n")
    other.chmod(0o755)
    incompatible = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "awere_sdk._authoring.cli",
            "pack",
            "--component",
            "chess.chess:Chess",
            "--awere",
            str(other),
        ],
        cwd=chess,
        capture_output=True,
        text=True,
    )
    refused(incompatible, "awere_version_unsupported")
    refused(
        sdk("pack", "--component", "chess.chess:Chess", "-o", "src/out", cwd=chess),
        "destination_inside_source",
    )


def _write(chess: Path, relative: str, text: str) -> None:
    path = chess / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))


@pytest.mark.parametrize(
    ("files", "entry", "code"),
    [
        ({}, "chess", "entry_invalid"),
        ({}, "chess.chess:Nothing", "component_class_not_found"),
        (
            {"src/chess/broken.py": "raise RuntimeError('no')\n"},
            "chess.broken:X",
            "component_import_failed",
        ),
        (
            {
                "src/chess/invalid.py": """\
                    import awere_sdk as sdk

                    class Invalid(sdk.Component[int, None]):
                        pass
                    """
            },
            "chess.invalid:Invalid",
            "component_declaration_invalid",
        ),
        *[
            (
                {
                    "src/chess/reserved.py": f"""\
                        import awere_sdk as sdk
                        from chess.schemas import Config

                        class Reserved(sdk.Component[Config, None]):
                            {name} = sdk.Out(Config)

                            def initialize(self, ctx, config):
                                return None
                        """
                },
                "chess.reserved:Reserved",
                "component_declaration_invalid",
            )
            for name in ("config", "state")
        ],
        (
            {
                "src/chess/elsewhere.py": """\
                    import awere_sdk as sdk
                    from chess.schemas import Config

                    @sdk.schema(id="bob.chess.elsewhere", version="1.0")
                    class Elsewhere(sdk.Struct):
                        n: int

                    class Uses(sdk.Component[Config, None]):
                        out = sdk.Out(Elsewhere)

                        def initialize(self, ctx, config):
                            return None
                    """
            },
            "chess.elsewhere:Uses",
            "schema_outside_schemas_module",
        ),
        (
            {
                "src/chess/schemas.py": """\
                    import awere_sdk as sdk

                    @sdk.schema(id="other.config", version="1.0")
                    class Config(sdk.Struct):
                        n: int = 1
                    """,
                "src/chess/chess.py": """\
                    import awere_sdk as sdk
                    from chess.schemas import Config

                    class Chess(sdk.Component[Config, None]):
                        def initialize(self, ctx, config):
                            return None
                    """,
            },
            "chess.chess:Chess",
            "schema_id_outside_release",
        ),
        (
            {
                "src/chess/schemas.py": """\
                    import awere_sdk as sdk

                    @sdk.schema(id="bob.chess.config", version="1.0")
                    class Config(sdk.Struct):
                        n: tuple[int, str] = (1, "a")
                    """,
                "src/chess/chess.py": """\
                    import awere_sdk as sdk
                    from chess.schemas import Config

                    class Chess(sdk.Component[Config, None]):
                        def initialize(self, ctx, config):
                            return None
                    """,
            },
            "chess.chess:Chess",
            "schema_python_invalid",
        ),
        (
            {
                "src/chess/mounted.py": """\
                    import awere_sdk as sdk
                    from chess.schemas import Config

                    class Mounted(sdk.Component[Config, None]):
                        maps = sdk.Data(mount="maps")

                        def initialize(self, ctx, config):
                            return None
                    """
            },
            "chess.mounted:Mounted",
            "data_directory_missing",
        ),
        (
            {"src/chess/manifest.json": "{}"},
            "chess.chess:Chess",
            "source_reserved_name",
        ),
        # The other reserved names.
        *[
            ({name: "{}"}, "chess.chess:Chess", "source_reserved_name")
            for name in (
                "src/awere-host",
                "src/awere_sdk/readme.txt",
                "src/schemas/move-1.0.json",
                "src/chess/conformance.json",
            )
        ],
        (
            {"src/chess/plain.py": "class Plain:\n    ports = []\n"},
            "chess.plain:Plain",
            "component_class_not_found",
        ),
        *[
            (
                {
                    "src/chess/odd.py": f"""\
                        import awere_sdk as sdk
                        from chess.schemas import Config

                        class Odd(sdk.Component[Config, None]):
                            {declaration}

                            def initialize(self, ctx, config):
                                return None
                        """
                },
                "chess.odd:Odd",
                "component_declaration_invalid",
            )
            for declaration in (
                'lookahead = "soon"',
                "lookahead = -1",
                'deterministic = "yes"',
                'retry = "always"',
            )
        ],
        (
            {
                "conformance.py": """\
                import awere_sdk as sdk
                from chess.chess import Chess
                from chess.schemas import Config

                one = sdk.Scenario(Chess, config=Config(), end=1)
                two = sdk.Scenario(Chess, config=Config(), end=2)
                """
            },
            "chess.chess:Chess",
            "scenario_ambiguous",
        ),
    ],
)
def test_pack_refusals(
    chess: Path, files: dict[str, str], entry: str, code: str
) -> None:
    for relative, text in files.items():
        _write(chess, relative, text)
    refused(sdk("pack", "--component", entry, cwd=chess), code)


def test_data_and_link_refusals(chess: Path) -> None:
    _write(
        chess,
        "src/chess/mounted.py",
        """\
        import awere_sdk as sdk
        from chess.schemas import Config

        class Mounted(sdk.Component[Config, None]):
            maps = sdk.Data(mount="maps")

            def initialize(self, ctx, config):
                return None
        """,
    )
    (chess / "data" / "maps").mkdir(parents=True)
    refused(
        sdk("pack", "--component", "chess.mounted:Mounted", cwd=chess),
        "data_directory_empty",
    )
    (chess / "data" / "maps" / "map.txt").write_text("x")
    assert (
        sdk("pack", "--component", "chess.mounted:Mounted", cwd=chess).returncode == 0
    )
    (chess / "src" / "chess" / "link.py").symlink_to(
        chess / "src" / "chess" / "chess.py"
    )
    refused(
        sdk("pack", "--component", "chess.chess:Chess", cwd=chess),
        "source_link_present",
    )


def test_links_under_data_and_directory_links_are_refused(chess: Path) -> None:
    """Every link in `src/` or `data/` is refused, a directory's too."""
    _write(
        chess,
        "src/chess/mounted.py",
        """\
        import awere_sdk as sdk
        from chess.schemas import Config

        class Mounted(sdk.Component[Config, None]):
            maps = sdk.Data(mount="maps")

            def initialize(self, ctx, config):
                return None
        """,
    )
    maps = chess / "data" / "maps"
    maps.mkdir(parents=True)
    (maps / "map.txt").write_text("x")
    (maps / "link.txt").symlink_to(maps / "map.txt")
    refused(
        sdk("pack", "--component", "chess.mounted:Mounted", cwd=chess),
        "source_link_present",
    )
    (maps / "link.txt").unlink()
    (maps / "inner").symlink_to(maps, target_is_directory=True)
    refused(
        sdk("pack", "--component", "chess.mounted:Mounted", cwd=chess),
        "source_link_present",
    )
    (maps / "inner").unlink()
    (chess / "src" / "chess" / "folder").symlink_to(
        chess / "data", target_is_directory=True
    )
    refused(
        sdk("pack", "--component", "chess.chess:Chess", cwd=chess),
        "source_link_present",
    )


def test_the_packed_launcher_runs_the_python3_on_path(
    chess: Path, tmp_path: Path
) -> None:
    """Check the executable bit, contents, environment and arguments of awere-host."""
    from awere_sdk._authoring.build import LAUNCHER_TEXT
    from awere_sdk._version import __version__

    assert sdk("pack", "--component", "chess.chess:Chess", cwd=chess).returncode == 0
    with tarfile.open(chess / "build" / "components" / "chess" / "bundle.tar") as tar:
        member = tar.getmember("awere-host")
        extracted = tar.extractfile(member)
        assert extracted is not None
        text = extracted.read().decode("ascii")
    assert member.mode & 0o111 == 0o111
    assert text == LAUNCHER_TEXT
    assert __version__ in text
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    launcher = bundle / "awere-host"
    launcher.write_text(text)
    launcher.chmod(0o755)
    fake = tmp_path / "bin" / "python3"
    fake.parent.mkdir()
    fake.write_text(
        "#!/bin/sh\n"
        'echo "$PYTHONPATH|$PYTHONHASHSEED|$PYTHONUNBUFFERED|$PYTHONSAFEPATH|$*"\n'
    )
    fake.chmod(0o755)
    bootstrap = tmp_path / "bootstrap.json"
    completed = subprocess.run(
        [str(launcher), str(bootstrap)],
        env={
            "PATH": f"{fake.parent}:/usr/bin:/bin",
            "PYTHONPATH": "/extra",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert completed.stdout == (
        f"|0|1|1|-B -S {bundle}/awere_sdk/host.py /extra {bootstrap}\n"
    )


@pytest.mark.parametrize("version", ["3.11.9", "3.12.2"])
def test_the_sdk_reports_the_interpreter_when_python_is_below_the_floor(
    version: str,
) -> None:
    from awere_sdk import __file__ as sdk_init

    script = (
        "import runpy, sys\n"
        f"sys.version = {version!r}\n"
        "sys.version_info = tuple(map(int, sys.version.split('.')))\n"
        "runpy.run_path(sys.argv[1])\n"
    )
    completed = subprocess.run(
        [sys.executable, "-B", "-c", script, sdk_init],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 2
    assert completed.stderr == (
        f"awere-sdk: {sys.executable} is running Python {version}. "
        "Python 3.12.3 or later is required. "
        "Activate the environment that has the component's dependencies or set "
        "launch.environment.PATH in the run spec.\n"
    )


def test_schema_sync_generates_modules_before_it_imports_the_project(
    chess: Path, tmp_path: Path
) -> None:
    """conformance.py and the own schemas may import a module that the sync is about
    to generate."""
    _write(
        chess,
        "src/chess/talker.py",
        """\
        import awere_sdk as sdk
        from chess.external.acme_chat_message_v1_0 import Message
        from chess.schemas import Config

        class Talker(sdk.Component[Config, None]):
            said = sdk.Out(Message)

            def initialize(self, ctx, config):
                return None
        """,
    )
    schemas = chess / "src" / "chess" / "schemas.py"
    schemas.write_text(
        "from chess.external.acme_chat_message_v1_0 import Message  # noqa: F401\n"
        + schemas.read_text()
    )
    _write(chess, "conformance.py", "import chess.talker  # noqa: F401\n")
    synced = sdk(
        "schema",
        "sync",
        "acme.chat.message@1.0",
        "--from",
        str(_others(tmp_path / "acme")),
        "--cache",
        str(tmp_path / "cache"),
        cwd=chess,
    )
    assert synced.returncode == 0, synced.stderr
    assert (chess / "src/chess/external/acme_chat_message_v1_0.py").is_file()
    assert not (chess / "build").exists()


def test_an_entry_outside_the_project_is_refused(chess: Path) -> None:
    """Pack copies only src/: a class importable from the environment is refused."""
    outside = sdk("pack", "--component", "awere_sdk.probe:Probe", cwd=chess)
    refused(outside, "entry_invalid")
    assert "outside the project's" in outside.stderr
    assert not (chess / "build" / "components").exists()


@pytest.mark.parametrize("command", ["init", "probe"])
@pytest.mark.parametrize(
    ("destination", "accepted"),
    [("missing", True), ("empty", True), ("occupied", False), ("file", False)]
    + [("link", False), ("dangling", False)],
)
def test_init_and_probe_destinations(
    tmp_path: Path, command: str, destination: str, accepted: bool
) -> None:
    """A new or empty directory only; a link is refused, not written through."""
    target = tmp_path / "game"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if destination == "empty":
        target.mkdir()
    elif destination == "occupied":
        target.mkdir()
        (target / "x").write_text("")
    elif destination == "file":
        target.write_text("")
    elif destination == "link":
        target.symlink_to(elsewhere, target_is_directory=True)
    elif destination == "dangling":
        target.symlink_to(tmp_path / "nowhere")
    result = sdk(command, "game", cwd=tmp_path, awere=False)
    if accepted:
        assert result.returncode == 0, result.stderr
        assert any(target.iterdir())
    else:
        refused(result, "destination_not_empty")
    assert list(elsewhere.iterdir()) == []


def test_an_edited_generated_module_is_refused(chess: Path, tmp_path: Path) -> None:
    """A generated module whose classes export another digest than it records."""
    cache = tmp_path / "cache"
    assert (
        sdk(
            "schema",
            "sync",
            "acme.chat.message@1.0",
            "--from",
            str(_others(tmp_path / "acme")),
            "--cache",
            str(cache),
            cwd=chess,
        ).returncode
        == 0
    )
    _write(
        chess,
        "src/chess/talker.py",
        """\
        import awere_sdk as sdk
        from chess.external.acme_chat_message_v1_0 import Message
        from chess.schemas import Config

        class Talker(sdk.Component[Config, None]):
            said = sdk.Out(Message)

            def initialize(self, ctx, config):
                return None
        """,
    )
    assert (
        sdk(
            "pack",
            "--component",
            "chess.talker:Talker",
            "--cache",
            str(cache),
            cwd=chess,
        ).returncode
        == 0
    )
    module = chess / "src/chess/external/acme_chat_message_v1_0.py"
    module.write_text(
        module.read_text().replace("    text: ", "    extra: int = 0\n    text: ")
    )
    edited = sdk(
        "pack", "--component", "chess.talker:Talker", "--cache", str(cache), cwd=chess
    )
    refused(edited, "schema_conflict")
    assert "never edited" in edited.stderr


def test_two_classes_with_one_name_are_refused(chess: Path) -> None:
    """Both would be build/components/chess."""
    _write(chess, "src/chess/other/__init__.py", "")
    _write(
        chess,
        "src/chess/other/chess.py",
        """\
        import awere_sdk as sdk
        from chess.schemas import Config

        class Chess(sdk.Component[Config, None]):
            def initialize(self, ctx, config):
                return None
        """,
    )
    twice = sdk(
        "pack",
        "--component",
        "chess.chess:Chess",
        "--component",
        "chess.other.chess:Chess",
        cwd=chess,
    )
    refused(twice, "component_declaration_invalid")
    assert "package name chess" in twice.stderr


@pytest.mark.parametrize("command", ["pack", "check"])
def test_a_refusal_leaves_no_staging_directory(chess: Path, command: str) -> None:
    """A refusal after staging began removes the stage directory."""
    _write(
        chess,
        "conformance.py",
        """\
        import awere_sdk as sdk
        from chess.chess import Chess
        from chess.schemas import Config

        chess = sdk.Scenario(Chess, config=Config(), end=1)
        """,
    )
    _write(
        chess,
        "src/chess/chess.py",
        (chess / "src/chess/chess.py")
        .read_text()
        .replace(
            "    observation = ",
            '    maps = sdk.Data(mount="maps")\n    observation = ',
        ),
    )
    entry = "chess.chess:Chess"
    selection = ("--component", entry) if command == "pack" else (entry,)
    result = sdk(command, *selection, cwd=chess)
    refused(result, "data_directory_missing")
    assert not list(chess.glob(".build.stage-*"))


def test_two_checks_in_one_project_do_not_collide(chess: Path) -> None:
    """Each check stages in a directory of its own, so concurrent runs, or a check
    during a pack, keep their files."""
    from awere_sdk._authoring import build

    out = chess / "build"
    with build._staging(out, chess, "testing pack", []) as first:
        with build._staging(out, chess, "testing pack", []) as second:
            assert (
                first != second
                and first.parent == second.parent == out.parent.resolve()
            )
            assert first.is_dir() and second.is_dir()
            (first / "kept").write_text("x")
        assert (first / "kept").is_file()
        assert not second.exists()
    command = [
        sys.executable,
        "-B",
        "-m",
        "awere_sdk._authoring.cli",
        "check",
        "chess.chess:Chess",
        "--awere",
        AWERE,
    ]
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    runs = [
        subprocess.Popen(
            command,
            cwd=chess,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
        )
        for _ in range(2)
    ]
    outcomes = [run.communicate() for run in runs]
    for run, (out_text, err_text) in zip(runs, outcomes, strict=True):
        assert run.returncode == 0, out_text + err_text
        assert out_text.splitlines()[-1] == "ok"
    assert not out.exists()


def test_check_names_a_missing_scenario(chess: Path) -> None:
    """A class without an sdk.Scenario: the refusal names conformance.py and the
    class, not a JSON file."""
    added = sdk("add", "noter", cwd=chess, awere=False)
    assert added.returncode == 0, added.stderr
    conformance = chess / "conformance.py"
    conformance.write_text(
        conformance.read_text().split("import awere_sdk as sdk  # noqa: E402")[0]
    )
    missing = sdk("check", "chess.noter:Noter", cwd=chess)
    refused(missing, "scenario_missing")
    assert "no sdk.Scenario for Noter" in missing.stderr
    assert ".json" not in missing.stderr
    assert not (chess / "build").exists()


def _toolkit_fixture(directory: Path) -> Path:
    """A toolkit's schema-only release."""
    (directory / "schemas/toolkit-fixture.note").mkdir(parents=True)
    (directory / "awere-release.json").write_text(
        json.dumps(
            {
                "format": "awere.release",
                "version": 1,
                "name": "toolkit-fixture",
                "release_version": "1.0.0",
            }
        )
    )
    document = {
        "format": "awere.schema",
        "format_version": 1,
        "id": "toolkit-fixture.note",
        "version": "1.0",
        "root": {"type": "Note"},
        "types": {"Note": {"type": "struct", "fields": {"text": {"type": "string"}}}},
    }
    (directory / "schemas/toolkit-fixture.note/1.0.json").write_text(
        json.dumps(document)
    )
    return directory


@pytest.mark.parametrize("command", ["pack", "check"])
def test_a_toolkit_schema_comes_from_the_cache(
    chess: Path, tmp_path: Path, command: str
) -> None:
    """The toolkit's schema is forwarded from the cache."""
    from awere_sdk._authoring.build import BUILT_IN

    builtin = {
        json.loads(path.read_text())["id"]
        for path in (HERE.parents[2] / "spec/schema/awere/schemas").glob("*.json")
    }
    assert set(BUILT_IN) == builtin
    cache = tmp_path / "cache"
    toolkit = _toolkit_fixture(tmp_path / "toolkit")
    synced = sdk(
        "schema",
        "sync",
        "toolkit-fixture.note@1.0",
        "--from",
        str(toolkit),
        "--cache",
        str(cache),
        cwd=chess,
    )
    assert synced.returncode == 0, synced.stderr
    _write(
        chess,
        "src/chess/noting.py",
        """\
        import awere_sdk as sdk
        from chess.external.toolkit_fixture_note_v1_0 import Note
        from chess.schemas import Config

        class Noting(sdk.Component[Config, list[str]]):
            notes = sdk.In(Note)

            def initialize(self, ctx, config):
                return []

            @notes.handler
            def on_note(self, ctx, input):
                self.state.append(input.value.text)
        """,
    )
    conformance = chess / "conformance.py"
    conformance.write_text(
        conformance.read_text()
        + textwrap.dedent("""\

        from chess.external.toolkit_fixture_note_v1_0 import Note  # noqa: E402
        from chess.noting import Noting  # noqa: E402

        noting = sdk.Scenario(
            Noting,
            config=Config(),
            end=2,
            injections=[sdk.inject(Noting.notes, Note(text="hi"), at=0)],
        )
        """)
    )
    entry = "chess.noting:Noting"
    selection = ("--component", entry) if command == "pack" else (entry,)
    result = sdk(command, *selection, "--cache", str(cache), cwd=chess)
    assert result.returncode == 0, result.stdout + result.stderr
    build = chess / "build"
    if command == "pack":
        schema = "schemas/toolkit-fixture.note/1.0.json"
        assert (build / schema).read_bytes() == (toolkit / schema).read_bytes()
    else:
        assert not build.exists()


@pytest.mark.parametrize("version", ["1.0.0", "1.0.0rc1", "1.0.0rc5", "1.0.1"])
def test_awere_sdk_requires_the_awere_of_its_own_version(
    chess: Path, tmp_path: Path, version: str
) -> None:
    """Lockstep: awere-sdk X runs only awere X, and the
    refusal names the version it needs."""
    from awere_sdk._version import __version__

    other = tmp_path / "other-awere"
    other.write_text(f"#!/bin/sh\necho 'awere {version}'\n")
    other.chmod(0o755)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "awere_sdk._authoring.cli",
            "pack",
            "--component",
            "chess.chess:Chess",
            "--awere",
            str(other),
        ],
        cwd=chess,
        capture_output=True,
        text=True,
    )
    refused(result, "awere_version_unsupported")
    assert f"awere-sdk {__version__} requires" in result.stderr
    assert f"install awere {__version__}" in result.stderr


def test_pack_writes_current_manifest_with_or_without_bound_network(
    chess: Path,
) -> None:
    first = sdk("pack", "--component", "chess.chess:Chess", cwd=chess)
    assert first.returncode == 0, first.stderr
    output = chess / "build" / "components" / "chess"
    assert _packed_manifest(output)["version"] == 1
    module = chess / "src" / "chess" / "chess.py"
    module.write_text(
        module.read_text()
        + '\nimport awere_sdk as sdk\nChess.network = (sdk.Need("provider", bound=True),)\n'
    )
    second = sdk("pack", "--component", "chess.chess:Chess", cwd=chess)
    assert second.returncode == 0, second.stderr
    packed = _packed_manifest(output)
    assert packed["version"] == 1
    assert packed["network"] == [{"name": "provider", "bound": True}]


def test_pack_bound_data_required_and_optional_parts(chess: Path) -> None:
    module = chess / "src" / "chess" / "chess.py"
    text = module.read_text()
    text = re.sub(
        r"(class Chess\(sdk\.Component\[[^\n]*\n)",
        lambda m: (
            m.group(1)
            + '    corpus = sdk.Data(mount="/data/corpus", mode="ro", bound=True)\n'
        ),
        text,
        count=1,
    )
    module.write_text(text)
    packed = sdk("pack", "--component", "chess.chess:Chess", cwd=chess)
    assert packed.returncode == 0, packed.stderr
    package = chess / "build" / "components" / "chess"
    assert json.loads((package / "manifest.json").read_text())["version"] == 1
    assert not (package / "data").exists()
    part = chess / "data" / "corpus"
    part.mkdir(parents=True)
    (part / "file").write_text("default")
    refused(
        sdk("pack", "--component", "chess.chess:Chess", cwd=chess),
        "data_part_undeclared",
    )
    module.write_text(text.replace("bound=True)", "bound=True, optional=True)"))
    packed = sdk("pack", "--component", "chess.chess:Chess", cwd=chess)
    assert packed.returncode == 0, packed.stderr
    assert (package / "data" / "corpus.tar").is_file()
    shutil.rmtree(part)
    refused(
        sdk("pack", "--component", "chess.chess:Chess", cwd=chess),
        "data_directory_missing",
    )


def test_repacking_preserves_hidden_files_with_owner_writable_directories(
    chess: Path,
) -> None:
    first = sdk("pack", cwd=chess)
    assert first.returncode == 0, first.stderr
    kept = chess / "build" / ".notes"
    nested = kept / "nested"
    nested.mkdir(parents=True)
    file = nested / "note"
    file.write_text("kept")
    file.chmod(0o444)
    nested.chmod(0o555)
    kept.chmod(0o555)

    rebuilt = sdk("pack", cwd=chess)
    assert rebuilt.returncode == 0, rebuilt.stderr
    assert file.read_text() == "kept" and stat.S_IMODE(file.stat().st_mode) == 0o444
    assert all(path.stat().st_mode & stat.S_IWUSR for path in (kept, nested))


def test_a_refused_pack_keeps_another_packs_stage(
    chess: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere_sdk._authoring import build
    from awere_sdk._authoring.framework import Awere
    from awere_sdk._authoring.project import find_project

    run = Awere.run
    out = chess / "build"
    stale = out.parent / ".build.stage-old"
    stale.mkdir(parents=True)
    (stale / "old").touch()
    build._mark_owned(stale, build._STAGE_MARKER)
    killed = out.parent / ".build.stage-killed"
    killed.mkdir()
    (killed / "old").touch()
    build._mark_owned(killed, build._STAGE_MARKER)

    def interleave(self: Awere, *args: str | Path, stopped: str):
        if args[:2] == ("release", "pack"):
            refused(
                sdk("pack", "--component", "chess.chess:Missing", cwd=chess),
                "component_class_not_found",
            )
            assert Path(args[2]).is_dir()
        return run(self, *args, stopped=stopped)

    monkeypatch.setattr(Awere, "run", interleave)
    packages, schemas, _ = build.pack(
        find_project(chess, "testing pack"),
        ["chess.chess:Chess"],
        chess / "build",
        Awere((sys.executable, "-m", "awere"), ""),
        chess / "cache",
        gzip=False,
    )
    (package,) = packages
    assert (package / "manifest.json").is_file()
    assert schemas == chess / "build" / "schemas"
    assert not list(chess.glob(".build.stage-*"))


def test_pack_warns_about_stale_stages_it_cannot_remove(
    chess: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere_sdk._authoring import build, cli

    out = chess / "build"
    stale = out.parent / ".build.stage-denied"
    stale.mkdir(parents=True)
    build._mark_owned(stale, build._STAGE_MARKER)
    remove = build.shutil.rmtree

    def refuse_stale(path: Path, *args, **kwargs) -> None:
        if path == stale:
            raise PermissionError("test directory cannot be removed")
        remove(path, *args, **kwargs)

    monkeypatch.setattr(build.shutil, "rmtree", refuse_stale)
    monkeypatch.chdir(chess)
    assert cli.main(["pack", "--component", "chess.chess:Chess", "--awere", AWERE]) == 0
    captured = capsys.readouterr()
    assert f"warning could not remove stale stage {stale}" in captured.err
    assert stale.is_dir()
    assert (chess / "src/chess/chess.py").is_file()
    assert (out / "components/chess/manifest.json").is_file()


@pytest.mark.parametrize(
    ("module", "fix"),
    [
        ("awere_test_missing_dependency", "install it in the environment of awere-sdk"),
        ("chess.awere_missing", "check the project's imports and module names in src/"),
    ],
)
@pytest.mark.parametrize(
    ("relative", "append"),
    [
        ("src/chess/chess.py", True),
        ("src/chess/schemas.py", True),
        ("conformance.py", False),
    ],
)
def test_a_missing_import_names_the_module_and_environment(
    chess: Path, relative: str, append: bool, module: str, fix: str
) -> None:
    path = chess / relative
    previous = path.read_text() if append else ""
    path.write_text(previous + f"\nimport {module}\n")
    result = sdk("check", "chess.chess:Chess", cwd=chess)
    refused(result, "component_import_failed")
    assert f"missing Python module {module!r}" in result.stderr
    assert f"fix: {fix}" in result.stderr


def test_a_pack_refused_after_schema_validation_keeps_the_published_build(
    chess: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere_sdk._authoring import build
    from awere_sdk._authoring.framework import Awere
    from awere_sdk._authoring.project import find_project, refusal
    from awere_sdk._refusal import Refused

    entry = "chess.chess:Chess"
    result = sdk("pack", "--component", entry, cwd=chess)
    assert result.returncode == 0, result.stderr
    out = chess / "build"
    published = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    schemas = chess / "src" / "chess" / "schemas.py"
    schemas.write_text(schemas.read_text().replace("sdk.Min(1)", "sdk.Min(0)"))
    config_schema = Path("schemas/bob.chess.config/1.0.json")
    run = Awere.run

    def refuse_package(self: Awere, *args: str | Path, stopped: str):
        if args[:2] == ("schema", "check"):
            assert (Path(args[2]) / config_schema).read_bytes() != published[
                out / config_schema
            ]
        if args[:2] == ("release", "pack"):
            raise refusal("package_invalid", stopped, "test refusal", "retry the pack")
        return run(self, *args, stopped=stopped)

    monkeypatch.setattr(Awere, "run", refuse_package)
    with pytest.raises(Refused, match="test refusal"):
        build.pack(
            find_project(chess, "testing pack"),
            [entry],
            out,
            Awere((sys.executable, "-m", "awere"), ""),
            chess / "cache",
            gzip=False,
        )
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == published
    assert not list(out.parent.glob(".build.stage-*"))


@pytest.mark.parametrize(
    "schema_only", [False, True], ids=["component", "schemas-only"]
)
def test_pack_checks_namespace_and_in_place_schema_version(
    chess: Path, schema_only: bool
) -> None:
    schemas = chess / "src" / "chess" / "schemas.py"
    base = schemas.read_text()
    schemas.write_text(
        base + "\n@sdk.schema\nclass Probe(sdk.Struct):\n    value: int = 1\n"
    )
    entries = ("--component", "chess.chess:Chess")
    if schema_only:
        project = chess / "pyproject.toml"
        project.write_text(
            re.sub(r"(?m)^components = .*", "components = []", project.read_text())
        )
        entries = ()
    rejected = sdk("pack", *entries, cwd=chess)
    refused(rejected, "schema_namespace_mismatch")
    assert 'sdk.namespace("bob.chess")' in rejected.stderr
    (chess / "src" / "chess" / "__init__.py").write_text(
        'import awere_sdk as sdk\nsdk.namespace("bob.chess")\n'
    )
    packed = sdk("pack", *entries, cwd=chess)
    assert packed.returncode == 0, packed.stderr
    build = chess / "build"
    release = json.loads((build / "awere-release.json").read_text())
    assert set(release["components"]) == (set() if schema_only else {"chess"})
    document = build / "schemas" / "bob.chess.probe" / "1.0.json"
    published = document.read_bytes()
    schemas.write_text(schemas.read_text().replace("value: int = 1", "value: int = 2"))
    rejected = sdk("pack", *entries, cwd=chess)
    refused(rejected, "schema_conflict")
    assert "give Probe a new minor version" in rejected.stderr
    assert document.read_bytes() == published
    clean = sdk("pack", *entries, "-o", str(chess / "other"), cwd=chess)
    assert clean.returncode == 0, clean.stderr
    schemas.write_text(
        schemas.read_text().replace(
            "@sdk.schema\nclass Probe", '@sdk.schema(version="1.1")\nclass Probe'
        )
    )
    bumped = sdk("pack", *entries, cwd=chess)
    assert bumped.returncode == 0, bumped.stderr
    assert document.with_name("1.1.json").is_file()


@pytest.mark.parametrize(
    ("pattern", "refuse"),
    [
        (r"^[0-9]+", True),
        (r"foo$", True),
        (r"foo\\$", True),
        (r"foo\$", False),
        (r"\^foo[$]", False),
    ],
)
def test_pack_lints_own_pattern_anchors(
    chess: Path, pattern: str, refuse: bool
) -> None:
    schemas = chess / "src" / "chess" / "schemas.py"
    schemas.write_text(
        schemas.read_text()
        + "\nfrom typing import Annotated\n"
        + '@sdk.schema(id="bob.chess.probe", version="1.0")\n'
        + "class Probe(sdk.Struct):\n"
        + f"    token: Annotated[str, sdk.Pattern({pattern!r})]\n"
    )
    result = sdk("pack", "--component", "chess.chess:Chess", cwd=chess)
    if refuse:
        refused(result, "schema_python_invalid")
        assert "a pattern matches the whole string and has no anchors" in result.stderr
    else:
        assert result.returncode == 0, result.stderr


def test_synced_pattern_with_literal_anchors_remains_byte_equal() -> None:
    from typing import Annotated

    import awere_sdk as sdk_module
    from awere_sdk._authoring.introspect import export
    from awere_sdk._schemas import root_of

    schema = sdk_module.alias(
        "example.test",
        "1.0",
        Annotated[str, sdk_module.Pattern("^hello$")],
        source_digest="sha256:" + "0" * 64,
    )
    assert root_of(schema) is schema
    assert sdk_module.canonical.canonical_bytes(
        export(schema, "example")
    ) == sdk_module.canonical.canonical_bytes(schema.document())


@pytest.mark.parametrize("name", ["awere", "awere.toolkit"])
def test_pack_refuses_the_reserved_release_namespace(chess: Path, name: str) -> None:
    pyproject = chess / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace('name = "bob.chess"', f'name = "{name}"')
    )
    packed = sdk("pack", cwd=chess)
    refused(packed, "release_name_reserved")
    assert "reserved segment 'awere'" in packed.stderr
    assert "choose a different first segment for [tool.awere-sdk] name" in packed.stderr
    assert not (chess / "build").exists()


def test_sdk_release_selection_and_version_priority(chess: Path) -> None:
    assert sdk("add", "referee", cwd=chess, awere=False).returncode == 0
    path = chess / "pyproject.toml"
    path.write_text(
        path.read_text().replace(
            "[tool.awere-sdk]\n",
            '[tool.awere-sdk]\nversion = "1.2.3-rc.1"\n',
        )
    )
    default = sdk("pack", cwd=chess)
    assert default.returncode == 0, default.stderr
    assert "component bob.chess.chess@1.2.3-rc.1" in default.stdout
    manifest = chess / "build/awere-release.json"
    release = json.loads(manifest.read_text())
    assert release["release_version"] == "1.2.3-rc.1"
    assert set(release["components"]) == {"chess", "referee"}
    chosen = sdk(
        "pack",
        "--component",
        "chess.referee:Referee",
        "--release-version",
        "2.0.0",
        cwd=chess,
    )
    assert chosen.returncode == 0, chosen.stderr
    assert "component bob.chess.referee@2.0.0" in chosen.stdout
    published = manifest.read_text()
    release = json.loads(published)
    assert release["release_version"] == "2.0.0"
    assert set(release["components"]) == {"referee"}
    assert not (chess / "build/components/chess").exists()
    invalid = sdk("pack", "--release-version", "2.0.0+build", cwd=chess)
    refused(invalid, "release_version_invalid")
    assert "set [tool.awere-sdk] version" in invalid.stderr
    assert manifest.read_text() == published


@pytest.mark.parametrize("key", ["schema-package", "typo"])
def test_sdk_refuses_unknown_project_options(chess: Path, key: str) -> None:
    path = chess / "pyproject.toml"
    path.write_text(
        path.read_text().replace(
            "[tool.awere-sdk]\n", f'[tool.awere-sdk]\n{key} = "x"\n'
        )
    )
    result = sdk("pack", cwd=chess)
    refused(result, "project_option_unknown")
    assert result.stderr.splitlines() == [
        "project_option_unknown: running awere-sdk pack",
        f"  why: [tool.awere-sdk] has unknown keys: {key}",
        "  fix: use only these [tool.awere-sdk] keys: components, image, image-reference, name, package, version",
    ]


def test_pack_preserves_unowned_stage(chess: Path) -> None:
    notes = chess / ".build.stage-notes" / "notes.txt"
    notes.parent.mkdir()
    notes.write_text("handwritten")
    result = sdk("pack", cwd=chess)
    assert notes.read_text() == "handwritten"
    refused(result, "destination_not_empty")
    assert not (chess / "build").exists()


@pytest.mark.parametrize("release_shaped", [False, True])
def test_pack_preserves_unowned_output(chess: Path, release_shaped: bool) -> None:
    output = chess / "build"
    output.mkdir()
    if release_shaped:
        source = output / "components" / "handwritten.py"
        source.parent.mkdir()
        source.write_text("handwritten")
    result = sdk("pack", cwd=chess)
    refused(result, "destination_not_empty")
    # Refused before the work, not when publishing.
    assert result.stderr.startswith("destination_not_empty: packing bob.chess\n")
    if release_shaped:
        assert source.read_text() == "handwritten"
    else:
        assert not list(output.iterdir())


def test_pack_refuses_the_build_of_a_copied_project(chess: Path) -> None:
    assert sdk("pack", cwd=chess).returncode == 0
    copy = chess.with_name("copy")
    shutil.copytree(chess, copy)
    result = sdk("pack", cwd=copy)
    refused(result, "destination_not_empty")
    assert "a build/ copied with its project can be deleted" in result.stderr
    shutil.rmtree(copy / "build")
    assert sdk("pack", cwd=copy).returncode == 0


@pytest.mark.parametrize("root", ["src", "data"])
@pytest.mark.parametrize("dangling", [False, True])
def test_pack_refuses_linked_source_root(
    chess: Path, root: str, dangling: bool
) -> None:
    original = chess / root
    original.mkdir(exist_ok=True)
    target = original.rename(chess / f"{root}-real")
    if dangling:
        shutil.rmtree(target)
    original.symlink_to(target, target_is_directory=True)
    refused(sdk("pack", cwd=chess), "source_link_present")


@pytest.mark.parametrize("root", ["src", "data"])
def test_pack_refuses_special_source_files(chess: Path, root: str) -> None:
    source = chess / root
    source.mkdir(exist_ok=True)
    os.mkfifo(source / "pipe")
    refused(sdk("pack", cwd=chess), "source_special_file")


@pytest.mark.parametrize("copy_kind", ["_copy_tree", "_copy_data"])
def test_pack_executability_comes_from_owner_bit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_kind: str
) -> None:
    import stat

    from awere_sdk._authoring import build

    source = tmp_path / "source"
    source.mkdir()
    (source / "group").touch()
    (source / "group").chmod(0o654)
    (source / "owner").touch()
    (source / "owner").chmod(0o744)
    monkeypatch.setattr(build.os, "access", lambda path, mode: path.name == "group")
    output = tmp_path / "output"
    getattr(build, copy_kind)(source, output)
    assert not (output / "group").stat().st_mode & stat.S_IXUSR
    assert (output / "owner").stat().st_mode & stat.S_IXUSR


def test_schema_sync_keeps_distinct_colliding_ids(chess: Path, tmp_path: Path) -> None:
    release = _others(tmp_path / "acme")
    descriptor = release / "awere-release.json"
    descriptor.write_text(descriptor.read_text().replace('"acme.chat"', '"acme"'))
    old = release / "schemas/acme.chat.message/1.0.json"
    for identity in ("acme.foo-bar", "acme.foo.bar"):
        schema = old.parent.parent / identity / old.name
        schema.parent.mkdir()
        schema.write_text(old.read_text().replace("acme.chat.message", identity))
    shutil.rmtree(old.parent)
    cache = tmp_path / "cache"
    wanted = ("acme.foo-bar@1.0", "acme.foo.bar@1.0")
    result = sdk(
        "schema",
        "sync",
        *wanted,
        "--from",
        str(release),
        "--cache",
        str(cache),
        cwd=chess,
    )
    assert result.returncode == 0, result.stderr
    bindings = list((chess / "src/chess/external").glob("*.py"))
    for identity in wanted:
        name, version = identity.split("@")
        assert (
            sum(f"id={name} version={version}" in file.read_text() for file in bindings)
            == 1
        )
    checked = sdk(
        "schema", "sync", *wanted, "--check", "--cache", str(cache), cwd=chess
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr


@pytest.mark.parametrize(
    ("name", "extra"), [("schemas", ()), ("study", ("--component", "schemas"))]
)
def test_blank_template_supports_component_named_schemas(
    tmp_path: Path, name: str, extra: tuple[str, ...]
) -> None:
    result = sdk("init", name, *extra, cwd=tmp_path, awere=False)
    assert result.returncode == 0, result.stderr
    result = sdk("pack", cwd=tmp_path / name)
    assert result.returncode == 0, result.stderr


def test_pack_validates_the_scenario_values_in_one_awere_call(tmp_path: Path) -> None:
    from awere_sdk._authoring.build import validate_values
    from awere_sdk._authoring.framework import Awere
    from awere_sdk._refusal import Refused

    calls: list[tuple[str, ...]] = []

    class Validating(Awere):
        def run(
            self, *arguments: object, stopped: str, cwd: Path | None = None
        ) -> tuple[int, dict]:
            calls.append((stopped, *map(str, arguments)))
            # The last value is invalid.
            return 1, {
                "ok": False,
                "pointer": "/n",
                "error": "not an int",
                "value": str(arguments[-1]),
            }

    values = [
        {"id": "bob.chess.move", "version": "1.0", "value": {"n": 1}, "what": "a"},
        {"id": "awere.cli", "version": "1.0", "value": {}, "what": "built in"},
    ]
    other = [{"id": "bob.chess.board", "version": "1.0", "value": {}, "what": "b"}]
    components = [
        {"name": "chess", "entry": "chess.chess:Chess", "values": values},
        {"name": "board", "entry": "chess.board:Board", "values": other},
    ]
    with pytest.raises(Refused) as caught:
        validate_values(
            Validating(("awere",), __version__),
            components,
            tmp_path / "schemas",
            tmp_path,
        )
    stage = str(tmp_path)
    assert calls == [
        (
            "checking the scenario of chess.chess:Chess",
            "schema",
            "validate",
            f"{stage}/schemas",
            "bob.chess.move",
            "1.0",
            f"{stage}/chess-value-0.json",
            "bob.chess.board",
            "1.0",
            f"{stage}/board-value-0.json",
        )
    ]
    refusal = caught.value.refusals[0]
    assert refusal.code == "scenario_value_invalid"
    assert refusal.stopped == "checking the scenario of chess.board:Board"
    assert refusal.why.startswith("b does not conform to bob.chess.board 1.0 at /n")
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.parametrize("body", [{"ok": True, "documents": [], "extra": True}, {}])
def test_authoring_refuses_malformed_framework_document(body: dict) -> None:
    with pytest.raises(Refused, match="awere_document_unsupported"):
        framework.check_document(
            {"format": "awere.cli.schema-check", "version": 1, **body},
            "checking schemas",
        )


@pytest.mark.parametrize("command", [AWERE, "awere"])
def test_stable_framework_module(tmp_path, command):
    parent = tmp_path / "parent"
    parent.mkdir()
    marker = tmp_path / "marker"
    (parent / "awere.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    result = sdk(
        "init",
        "parent/game",
        "--template",
        "turn-based",
        cwd=tmp_path,
        awere_command=command,
        env={"PYTHONPATH": "."},
    )
    assert not marker.exists()
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("setting", "expected"), [("1", True), (None, False)])
def test_the_framework_module_keeps_the_callers_no_bytecode_setting(
    monkeypatch, setting, expected
):
    from awere_sdk._authoring import framework

    if setting is None:
        monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    else:
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", setting)
    monkeypatch.setattr(framework, "_CHECKED", {})
    ran: list[list[str]] = []

    def run(command, **_):
        ran.append(list(command))
        return subprocess.CompletedProcess(
            command, 0, f"awere {framework.REQUIRED}\n", ""
        )

    monkeypatch.setattr(framework.subprocess, "run", run)
    found = framework.find_awere([sys.executable, "-m", "awere"], "checking")
    assert ("-B" in found.command) is expected
    assert "-I" in found.command
    assert ran == [[*found.command, "--version"]]


@pytest.mark.parametrize(
    "relative",
    [
        "pyproject.toml",
        "conformance.py",
        "src/chess",
        "src/chess/schemas.py",
        "src/chess/new.py",
        "tests",
        "tests/test_new.py",
    ],
)
def test_add_refuses_linked_project_paths(chess, tmp_path, relative):
    link = chess / relative
    outside = tmp_path / "outside"
    if link.exists():
        link.rename(outside)
    link.symlink_to(outside)

    def contents():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = contents()
    result = sdk("add", "new", cwd=chess, awere=False)
    assert contents() == before
    refused(result, "source_link_present")


@pytest.mark.parametrize(
    "relative", ["src/chess", "src/chess/external", "src/chess/external/__init__.py"]
)
def test_sync_refuses_linked_bindings(chess, tmp_path, relative):
    link = chess / relative
    link.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    if link.exists():
        link.rename(outside)
    elif not relative.endswith(".py"):
        outside.mkdir()
    link.symlink_to(outside)
    result = sdk(
        "schema",
        "sync",
        "acme.chat.message@1.0",
        "--from",
        str(_others(tmp_path / "acme")),
        "--cache",
        str(tmp_path / "cache"),
        cwd=chess,
    )
    refused(result, "source_link_present")
    assert not outside.is_file()
    assert not (tmp_path / "cache").exists()
    assert not list(tmp_path.rglob("acme_chat_message_v1_0.py"))


def test_add_scenario_keeps_the_world(tmp_path):
    from awere_sdk._authoring import project, template

    root = tmp_path / "game"
    template.init(root, None, None, kind="turn-based")
    template.add(project.find_project(root, "add"), "scenario")
    made = project.find_project(root, "pack")
    result = project.introspect(made, list(made.components), "pack")
    assert all(c["scenario"] is not None for c in result["components"])


@pytest.mark.parametrize("name", ["awere", "awere-sdk", "awere_sdk"])
def test_init_refuses_unpackable_names(name, tmp_path):
    result = sdk("init", name, cwd=tmp_path, awere=False)
    assert result.returncode == 2 and not (tmp_path / name).exists()


@pytest.mark.parametrize("resource", [True, False])
def test_unreserved_resources_and_helpers_pack(chess, resource):
    source = chess / "src/chess"
    names = ["awere-manifest.json", "awere-conformance.json"]
    if resource:
        for name in names:
            (source / name).write_text("{}")
    else:
        module = source / "chess.py"
        module.write_text(
            module.read_text().replace(
                "class Chess(sdk.",
                "class Helpers:\n    entry = credentials = 1\n    def ports(self): pass\n    def timer(self): pass\n\nclass Chess(Helpers, sdk.",
            )
        )
    result = sdk("pack", cwd=chess)
    assert result.returncode == 0, result.stderr
    if resource:
        with tarfile.open(chess / "build/components/chess/bundle.tar") as tar:
            assert all(f"chess/{name}" in tar.getnames() for name in names)


def test_help_describes_imports_only_for_pack_and_check(chess):
    (chess / "src/chess/__init__.py").write_text("raise RuntimeError('imported')\n")
    for args in [("add", "extra"), ("schema", "sync")]:
        result = sdk(*args, cwd=chess, awere=args[0] == "schema")
        assert result.returncode == 0, result.stderr
        assert (
            "imports your project"
            not in sdk(*args, "--help", cwd=chess, awere=False).stdout
        )


def test_pack_refuses_linked_conformance(chess, tmp_path):
    outside = tmp_path / "outside.py"
    marker = tmp_path / "marker"
    outside.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    path = chess / "conformance.py"
    path.unlink()
    path.symlink_to(outside)
    result = sdk("pack", cwd=chess)
    assert not marker.exists()
    refused(result, "source_link_present")


@pytest.mark.parametrize("entry", [False, True])
def test_external_package_is_never_imported(chess, tmp_path, monkeypatch, entry):
    from awere_sdk._authoring import introspect

    marker = tmp_path / "marker"
    _write(
        tmp_path,
        "marker_package/__init__.py",
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n",
    )
    monkeypatch.syspath_prepend(tmp_path)
    with pytest.raises(introspect.Stop):
        introspect.describe(
            dict(
                src=str(chess / "src"),
                package="chess" if entry else "marker_package",
                entries=["marker_package.example:Thing"] if entry else [],
                release_name="game",
            )
        )
    assert not marker.exists()


def test_pack_reads_source_over_bytecode(chess, tmp_path):
    import py_compile

    marker = tmp_path / "marker"
    path = chess / "src/chess/__init__.py"
    path.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    py_compile.compile(
        str(path), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH
    )
    path.write_text("")
    result = sdk("pack", cwd=chess)
    assert result.returncode == 0, result.stderr
    assert not marker.exists()


def test_suggested_shell_arguments_round_trip(tmp_path):
    import shlex

    root = tmp_path / "test & sample's"
    for command in ("init", "probe"):
        path = root / command
        result = sdk(command, str(path), cwd=tmp_path, awere=False)
        assert result.returncode == 0, result.stderr
        line = result.stdout.splitlines()[1]
        if command == "init":
            assert shlex.split(line.split("cd ", 1)[1])[0] == str(path)
        else:
            host, option, bundle = shlex.split(line)[-3:]
            assert shlex.split(host) == [str(path / "awere-host")]
            assert (option, bundle) == ("--bundle", str(path))


def test_terminal_controls_are_visible(capsys):
    from awere_sdk._authoring import build, cli, project
    from awere_sdk._authoring._colour import PLAIN

    marker = "bad\x1b[0m\rtext"
    cli._print_refusal(
        project.refusal("test", marker, marker, marker).refusals[0], PLAIN
    )
    report = {"results": [{"status": "fail", "message": marker}]}
    for rendered in (
        capsys.readouterr().err,
        "\n".join(build.describe_report({"report": report})),
    ):
        assert marker not in rendered and r"\x1b" in rendered


def test_pack_publishes_and_replaces_a_build_without_the_rename_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An NFS mount answers EINVAL to both flags of `renameat2`."""
    import ctypes
    import errno

    from awere_sdk._authoring import build

    class Flagless:
        def __init__(self, name: object, use_errno: bool = False) -> None:
            pass

        def renameat2(self, *arguments: object) -> int:
            ctypes.set_errno(errno.EINVAL)
            return -1

    monkeypatch.setattr(build.ctypes, "CDLL", Flagless)
    out = tmp_path / "build"
    for text in ("first", "second"):
        packed = tmp_path / "stage" / "packed"
        packed.mkdir(parents=True)
        (packed / "awere-release.json").write_text(text)
        build._publish(packed, out, {})
        assert (out / "awere-release.json").read_text() == text
        shutil.rmtree(tmp_path / "stage")

    packed = tmp_path / "stage" / "packed"
    packed.mkdir(parents=True)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "mine").touch()
    with pytest.raises(Refused):
        build._rename_release(0, packed, foreign, "packing", replace=False)
    assert (foreign / "mine").exists() and packed.exists()

    def refused(self: Path, target: Path) -> Path:
        if self == packed:
            raise PermissionError(errno.EACCES, "Permission denied")
        return rename(self, target)

    rename = Path.rename
    monkeypatch.setattr(Path, "rename", refused)
    with pytest.raises(Refused):
        build._rename_release(0, packed, out, "packing", replace=True)
    assert (out / "awere-release.json").read_text() == "second"

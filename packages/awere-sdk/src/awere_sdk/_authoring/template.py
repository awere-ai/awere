"""`awere-sdk init` and `awere-sdk add`.

The template is a small example that passes `awere-sdk check` and `pytest` without
edits: three schemas, one component with an input, an output, a handler and a state,
one scenario and one unit test. Other features (timers, data mounts, requests and
replies, objects, snapshots of files) are shown in the SDK's examples.
"""

from __future__ import annotations

import json
import keyword
import re
import symtable
import tomllib
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from awere_sdk._authoring import studies
from awere_sdk._authoring.project import (
    Project,
    check_destination,
    check_file,
    check_release_name,
    kebab,
    refusal,
    refuse_source_link,
    write_edits,
)
from awere_sdk._version import __version__

if TYPE_CHECKING:
    from awere_sdk._authoring.framework import Awere

_PUBLISHER = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_PACKAGE = re.compile(r"[a-z_][a-z0-9_]*")
_COMPONENTS = re.compile(
    r"""(?<![\w-])(?:components|"(?:\\.|[^"\\\r\n])*"|'[^'\r\n]*')[ \t]*=[ \t]*\["""
)
_ARRAY_TOKEN = re.compile(
    r"""
      "{3}(?:\\[\s\S]|[^"\\]|"(?!["]{2}))*?"{3,5}
    | '{3}(?:[^']|'(?!''))*?'{3,5}
    | "(?:\\.|[^"\\\r\n])*" | '[^'\r\n]*'
    | [ \t\r\n]+ | \#[^\r\n]* | , | \]
    """,
    re.VERBOSE,
)
_SDK_TABLE = re.compile(
    r"""^[ \t]*\[[ \t]*(?:tool|"tool"|'tool')"""
    r"""(?P<sdk>[ \t]*\.[ \t]*(?:awere-sdk|"awere-sdk"|'awere-sdk'))?"""
    r"""[ \t]*\][ \t]*(?:#[^\r\n]*)?(?:\r?\n|\Z)""",
    re.MULTILINE,
)
PROJECT_GITIGNORE = "build/\n__pycache__/\n.venv/\n*.egg-info/\n"


def camel(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_") if part)


@dataclass(frozen=True)
class Created:
    root: Path
    package: str
    component: str
    entry: str


def _check_name(
    name: str,
    code: str,
    stopped: str,
    what: str,
    fix: str = "use lower-case letters, digits and underscores, starting with a letter",
) -> None:
    if (
        _PACKAGE.fullmatch(name) is None
        or keyword.iskeyword(name)
        or name.startswith("_")
    ):
        raise refusal(
            code, stopped, f"{name!r} is not a Python package name ({what})", fix
        )


def init(
    directory: Path,
    publisher: str | None,
    component: str | None,
    *,
    kind: str = "blank",
    experiment: tuple[Path, Awere] | None = None,
) -> Created:
    """Write a new project into the missing or empty `directory`."""
    stopped = f"creating the project {directory}"
    project = directory.name
    # The directory, distribution and release keep hyphens; the package has
    # underscores, as `uv init` names it.
    package = project.replace("-", "_")
    _check_name(
        package,
        "project_name_invalid",
        stopped,
        f"the package of the project {project}",
        "name the project with lower-case letters, digits, hyphens and underscores,"
        " starting with a letter",
    )
    if publisher is not None and _PUBLISHER.fullmatch(publisher) is None:
        raise refusal(
            "publisher_invalid",
            stopped,
            f"{publisher!r} is not a kebab-case segment",
            "use lower-case letters, digits and single dashes (for example bob or acme-labs)",
        )
    if kind != "blank" and component is not None:
        raise refusal(
            "template_component_fixed",
            stopped,
            f"the {kind} template chooses its own component names",
            "omit --component, or use the blank template",
        )
    name = component or {"blank": package, "dialogue": "user"}.get(kind, "world")
    _check_name(name, "project_name_invalid", stopped, "the component's name")
    prefix = (f"{publisher}." if publisher else "") + kebab(package)
    check_release_name(prefix, stopped)
    if package == "awere_sdk":
        raise refusal(
            "source_reserved_name",
            stopped,
            "src/awere_sdk is reserved for the SDK",
            "choose another project name",
        )
    default_module = package
    if package == "schemas":
        package = "schemas_component"
    cls = camel(name)
    module = "component" if name == "schemas" else name
    files = {
        "pyproject.toml": PYPROJECT.format(
            project=project,
            version=__version__,
            release_name=prefix,
            package=package,
            name=module,
            cls=cls,
        ),
        ".gitignore": PROJECT_GITIGNORE,
    }
    if kind == "blank":
        files.update(
            {
                f"src/{package}/__init__.py": f'"""The {project} project\'s components."""\n',
                f"src/{package}/schemas.py": SCHEMAS.format(
                    project=package, prefix=prefix
                ),
                f"src/{package}/{module}.py": COMPONENT.format(
                    project=package, name=name, cls=cls
                ),
                "conformance.py": CONFORMANCE.format(
                    project=package, name=module, cls=cls
                ),
                f"tests/test_{name}.py": TEST.format(
                    project=package, name=module, cls=cls
                ),
            }
        )
    else:
        files["pyproject.toml"] = (
            files["pyproject.toml"].split("components = ", 1)[0]
            + "components = "
            + json.dumps(studies.entries(package, kind))
            + "\n"
        )
        files[".gitignore"] = "build/\n.venv/\n__pycache__/\n"
        files.update(studies.files(kind, project, package, prefix))
    if package != default_module:
        files["pyproject.toml"] += (
            f'\n[tool.uv.build-backend]\nmodule-name = "{package}"\n'
        )
    with studies.authoring(experiment[0]) if experiment is not None else nullcontext():
        check_destination(directory, stopped)
        scripts = {}
        if experiment is not None:
            root, awere = experiment
            drafts = studies.template_drafts(kind, prefix)
            kinds = studies.check_drafts(root, drafts, awere)
            if kind == "dialogue" and drafts:
                scripts = studies.dialogue_inputs(root)
        for relative, text in files.items():
            path = directory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as file:
                file.write(text)
        if experiment is not None:
            studies.save_drafts(root, drafts, kinds, awere)
            studies.save_input_scripts(scripts)
    return Created(directory, package, cls, f"{package}.{module}:{cls}")


def _append_array(text: str, start: int, value: str, newline: str) -> str | None:
    """Insert into an array of strings while retaining its comments and whitespace."""
    offset = start
    last = start
    trailing = False
    indent = None
    while token := _ARRAY_TOKEN.match(text, offset):
        part = token[0]
        if part == "]":
            break
        if part == ",":
            trailing = True
            last = token.end()
        elif part[0] in "\"'":
            trailing = False
            last = token.end()
            indent = text[text.rfind("\n", 0, offset) + 1 : offset]
        offset = token.end()
    else:
        return None

    line_start = text.rfind("\n", 0, offset) + 1
    closing_indent = text[line_start:offset]
    if line_start >= start and not closing_indent.strip():
        if indent is None or indent.strip():
            indent = closing_indent + "    "
        comma = "," if trailing else ""
        addition = indent + value + comma + newline
        separator = "," if last > start and not trailing else ""
        return (
            text[:last]
            + separator
            + text[last:line_start]
            + addition
            + text[line_start:]
        )

    if last == start:
        addition = value
    elif trailing:
        addition = " " + value + ","
    else:
        addition = ", " + value
    return text[:last] + addition + text[last:]


def _component_edits(text: str, entry: str, *, existing: bool) -> Iterator[str]:
    value = json.dumps(entry)
    newline = "\r\n" if "\r\n" in text else "\n"
    if existing:
        for match in _COMPONENTS.finditer(text):
            if (edited := _append_array(text, match.end(), value, newline)) is not None:
                yield edited
        return

    assignment = f"components = [{value}]"
    for header in _SDK_TABLE.finditer(text):
        end = header.end()
        prefix = "" if header.group("sdk") else "awere-sdk."
        separator = "" if header[0].endswith("\n") else newline
        yield text[:end] + separator + prefix + assignment + newline + text[end:]
    for table in re.finditer(r"\{[ \t]*", text):
        end = table.end()
        separator = "" if text[end : end + 1] == "}" else ", "
        yield text[:end] + assignment + separator + text[end:]
    yield "tool.awere-sdk." + assignment + newline + text
    separator = "" if text.endswith("\n") else newline
    yield (
        text + separator + newline + "[tool.awere-sdk]" + newline + assignment + newline
    )


def _with_component(text: str, entry: str, stopped: str) -> str:
    settings = tomllib.loads(text)["tool"]["awere-sdk"]
    entries = settings.get("components", [])
    if entry in entries:
        return text
    expected = [*entries, entry]
    for edited in _component_edits(text, entry, existing="components" in settings):
        # A similarly named key in another table or a string may look the same.
        try:
            candidate = tomllib.loads(edited)["tool"]["awere-sdk"]
        except tomllib.TOMLDecodeError:
            continue
        if candidate.get("components") == expected:
            return edited
    raise refusal(
        "project_not_found",
        stopped,
        "could not update the SDK component list in pyproject.toml",
        "write components as an array under [tool.awere-sdk]",
    )


def add(project: Project, name: str) -> Created:
    """Add the component `name` to the project."""
    stopped = f"adding the component {name}"
    _check_name(name, "project_name_invalid", stopped, "the component's name")
    cls = camel(name)
    package = project.src / project.package
    module = package / f"{name}.py"
    check_file(project.root, module, stopped)
    refuse_source_link(package / "schemas", stopped)
    schemas = project.schemas_module
    refuse_source_link(schemas, stopped)
    if not schemas.exists():
        raise refusal(
            "schemas_module_missing",
            stopped,
            f"{project.package}.schemas does not exist",
            f"create src/{project.package}/schemas.py",
        )
    schemas_file = schemas if schemas.suffix == ".py" else schemas / "__init__.py"
    check_file(project.root, schemas_file, stopped)
    for path in package.glob("*.py"):
        check_file(project.root, path, stopped)
    existing = schemas_file.read_text(encoding="utf-8")
    class_pattern = re.compile(rf"^class ({cls}|{cls}Config)\b", re.MULTILINE)
    if (
        module.exists()
        or (package / name).exists()
        or class_pattern.search(existing)
        or any(
            class_pattern.search(path.read_text(encoding="utf-8"))
            for path in package.glob("*.py")
        )
    ):
        raise refusal(
            "component_exists",
            stopped,
            f"src/{project.package} has a module {name} or a class {cls} or {cls}Config",
            "choose another name",
        )
    entry = f"{project.package}.{name}:{cls}"
    pyproject = project.root / "pyproject.toml"
    original = pyproject.read_bytes().decode("utf-8")
    updated = _with_component(original, entry, stopped)
    prefix = project.name
    conformance = project.conformance
    test = project.root / "tests" / f"test_{name}.py"
    check_file(project.root, conformance, stopped)
    check_file(project.root, test, stopped)
    before = conformance.read_text(encoding="utf-8") if conformance.exists() else ""
    try:
        bound = symtable.symtable(before, str(conformance), "exec").get_identifiers()
    except SyntaxError as error:
        raise refusal(
            "component_import_failed", stopped, str(error), "correct conformance.py"
        ) from None
    binding = name
    while binding in bound or binding == "sdk":
        binding += "_scenario"
    edits = {
        module: ADDED.format(project=project.package, name=name, cls=cls),
        schemas_file: existing.rstrip("\n")
        + "\n\n\n"
        + ADDED_SCHEMA.format(cls=cls, prefix=prefix, id_name=kebab(name)),
        conformance: before.rstrip("\n")
        + ("\n\n\n" if before else "")
        + ADDED_SCENARIO.format(
            project=project.package, name=name, cls=cls, binding=binding
        ),
    }
    if not test.exists():
        edits[test] = ADDED_TEST.format(project=project.package, name=name, cls=cls)
    if updated != original:
        edits[pyproject] = updated
    write_edits(project.root, edits, stopped)
    return Created(project.root, project.package, cls, entry)


PYPROJECT = """\
[project]
name = "{project}"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["awere-sdk=={version}"]

[dependency-groups]
dev = ["awere=={version}", "awere-verify=={version}", "pytest"]

[build-system]
requires = ["uv_build>=0.11.25,<0.12.0"]
build-backend = "uv_build"

[tool.pytest.ini_options]
pythonpath = ["src", "."]

[tool.awere-sdk]
name = "{release_name}"
components = ["{package}.{name}:{cls}"]
"""

SCHEMAS = '''\
"""The schemas of {project}: the project's own, written in Python.

`awere-sdk pack` includes them in the release in `build/`.
"""

from typing import Annotated

import awere_sdk as sdk


@sdk.schema(id="{prefix}.action", version="1.0")
class Action(sdk.Struct):
    """What the component is told."""

    value: int


@sdk.schema(id="{prefix}.observation", version="1.0")
class Observation(sdk.Struct):
    """What the component answers: the running total."""

    total: int


@sdk.schema(id="{prefix}.config", version="1.0")
class Config(sdk.Struct):
    """The component's configuration."""

    scale: Annotated[int, sdk.Min(1)] = 1
'''

COMPONENT = '''\
"""The {name} component reports the running total after each action."""

from dataclasses import dataclass

import awere_sdk as sdk
from {project}.schemas import Action, Config, Observation


@dataclass
class State:
    scale: int
    total: int = 0


class {cls}(sdk.Component[Config, State]):
    lookahead = "1/10"
    deterministic = True

    action = sdk.In(Action)
    observation = sdk.Out(Observation)

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        return State(scale=config.scale)

    # To accept set_config in a derive, apply the new scale while keeping the total.
    # def restore(
    #     self, ctx: sdk.Context, config: Config, state: State, *, previous: Config
    # ) -> State:
    #     return State(scale=config.scale, total=state.total)

    @action.handler
    def on_action(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.state.total += input.value.value * self.state.scale
        ctx.emit(self.observation, Observation(total=self.state.total), after="1/10")
'''

CONFORMANCE = '''\
"""How `awere-sdk check` exercises each component of the project alone."""

import awere_sdk as sdk
from {project}.{name} import {cls}
from {project}.schemas import Action, Config

{name} = sdk.Scenario(
    {cls},
    config=Config(),
    end=3,
    injections=[
        sdk.inject({cls}.action, Action(value=1), at=0),
        sdk.inject({cls}.action, Action(value=2), at=1),
    ],
    deterministic=True,
)
'''

TEST = '''\
"""A unit test of the {name} component with the SDK's in-process driver."""

from awere_sdk.testing import Driver
from {project}.{name} import {cls}
from {project}.schemas import Action, Config, Observation


def test_{name}_answers_with_the_total() -> None:
    with Driver({cls}, config=Config(scale=2)) as driver:
        driver.inject({cls}.action, Action(value=1), at=0)
        driver.inject({cls}.action, Action(value=2), at=1)
        driver.run_until(2)
        assert [o.value for o in driver.outputs({cls}.observation)] == [
            Observation(total=2),
            Observation(total=6),
        ]
        assert driver.restored(driver.capture()).state == driver.state
'''

ADDED = '''\
"""The {name} component."""

from dataclasses import dataclass

import awere_sdk as sdk
from {project}.schemas import {cls}Config


@dataclass
class {cls}State:
    ticks: int = 0


class {cls}(sdk.Component[{cls}Config, {cls}State]):
    deterministic = True

    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: {cls}Config) -> {cls}State:
        ctx.set_timer(self.tick, after=config.period)
        return {cls}State()

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.ticks += 1
        ctx.evidence({{"ticks": self.state.ticks}})
        ctx.set_timer(self.tick, after=1)
'''

ADDED_SCHEMA = '''\
@sdk.schema(id="{prefix}.{id_name}-config", version="1.0")
class {cls}Config(sdk.Struct):
    """The configuration of {cls}."""

    period: int = 1
'''

ADDED_SCENARIO = """\
import awere_sdk as sdk  # noqa: E402
from {project}.{name} import {cls}  # noqa: E402
from {project}.schemas import {cls}Config  # noqa: E402

{binding} = sdk.Scenario({cls}, config={cls}Config(), end=3, deterministic=True)
"""

ADDED_TEST = '''\
"""A unit test of the {name} component."""

from awere_sdk.testing import Driver
from {project}.{name} import {cls}
from {project}.schemas import {cls}Config


def test_{name}_ticks() -> None:
    with Driver({cls}, config={cls}Config()) as driver:
        driver.run_until(3)
        assert driver.evidence == [{{"ticks": 1}}, {{"ticks": 2}}, {{"ticks": 3}}]
'''

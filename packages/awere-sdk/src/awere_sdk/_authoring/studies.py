"""Template sources and the editable inputs of an experiment."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

from awere_sdk._authoring import build
from awere_sdk._authoring.framework import Awere
from awere_sdk._authoring.project import (
    check_destination,
    find_project,
    kebab,
    refusal,
)
from awere_sdk._refusal import Refused
from awere_sdk.canonical import parse_json_bytes

TEMPLATES = ("blank", "turn-based", "dialogue", "tool-use", "gym")
VERSION = "0.1.0"
DIALOGUE_INPUTS = ("inputs/paris/lines.txt", "inputs/rome/lines.txt")


def files(kind: str, project: str, package: str, release: str) -> dict[str, str]:
    """Render the components and tests of a study template."""
    source = Path(__file__).with_name("templates") / kind
    components = ("user", "bot") if kind == "dialogue" else ("world", "agent")
    files = {}
    for filename, relative in (
        *((f"{name}.py", f"src/{package}/{name}.py") for name in components),
        ("schemas.py", f"src/{package}/schemas.py"),
        ("conformance.py", "conformance.py"),
        ("test_world.py", "tests/test_world.py"),
    ):
        files[relative] = (
            (source / f"{filename}.tmpl")
            .read_text(encoding="utf-8")
            .replace("template_project", package)
        )
    files[f"src/{package}/__init__.py"] = (
        f'import awere_sdk as sdk\n\nsdk.namespace("{release}")\n'
    )
    if kind == "dialogue":
        files["data/script/README.txt"] = (source / "script-readme.txt").read_text(
            encoding="utf-8"
        )

    files["README.md"] = readme(kind, project, package)
    return files


def template_drafts(kind: str, release: str) -> dict[str, str]:
    files = {"study-setup.json": json.dumps(draft(kind, release), indent=2) + "\n"}
    if kind != "dialogue":
        change = {
            "format": "awere.change-set",
            "version": 1,
            "changes": [
                {
                    "kind": "set_config",
                    "instance": "agent",
                    "set": {"answer": "41"}
                    if kind == "tool-use"
                    else {"last": kind == "turn-based"},
                },
            ],
        }
        files["swap-agent.json"] = json.dumps(change, indent=2) + "\n"
    return files


def dialogue_inputs(root: Path) -> dict[Path, bytes]:
    """Read the shipped scripts and check their experiment destinations."""
    source = Path(__file__).with_name("examples") / "memory-bot"
    scripts = {}
    for filename in DIALOGUE_INPUTS:
        relative = Path(filename)
        path = root / relative
        for parent in reversed(relative.parents[:-1]):
            directory = root / parent
            if directory.is_symlink() or (
                directory.exists() and not directory.is_dir()
            ):
                raise _input_collision(directory)
        if path.exists() or path.is_symlink():
            raise _input_collision(path)
        scripts[path] = (source / relative).read_bytes()
    return scripts


def _input_collision(path: Path) -> Refused:
    return refusal(
        "destination_not_empty",
        "writing the dialogue input scripts",
        f"{path} is already in use",
        "move it or choose another experiment",
    )


def save_input_scripts(scripts: dict[Path, bytes]) -> None:
    for path, content in scripts.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("xb") as file:
                file.write(content)
        except FileExistsError:
            raise _input_collision(path) from None


def draft(kind: str, release: str) -> dict[str, Any]:
    dialogue = kind == "dialogue"
    world, agent = ("user", "bot") if dialogue else ("world", "agent")
    world_config = {
        "turn-based": {"heaps": [3, 4, 5]},
        "dialogue": {
            "start": 1,
            "lines": ["My name is Ana.", "My city is Lima.", "What is my name?"],
        },
    }.get(kind, {})
    world_component = f"{release}.{world}"
    agent_component = f"{release}.{agent}"
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {world_component: VERSION, agent_component: VERSION},
        "instances": {
            world: {
                "component": world_component,
                **({"config": world_config} if world_config else {}),
                "run_ending": True,
            },
            agent: {
                "component": agent_component,
                **({"config": {"last": True}} if kind == "gym" else {}),
            },
        },
        "connections": (
            [
                {"from": "user.says", "to": "bot.hears"},
                {"from": "bot.says", "to": "user.hears"},
            ]
            if dialogue
            else [
                {"from": "world.observation", "to": "agent.observation"},
                {"from": "agent.decision", "to": "world.decision"},
            ]
        ),
        "options": {
            "isolation": "debug",
            "seed": 1,
            "end": {"logical_end": "30"},
            "checkpoints": ["1/2"],
            "failure_preset": "strict",
        },
    }


def readme(kind: str, project: str, package: str) -> str:
    introduction = {
        "turn-based": "Edit the game state, choices, move handler and evidence in `src/"
        f"{package}/world.py`.",
        "dialogue": f"Edit the reply in `src/{package}/bot.py`.",
        "tool-use": "Edit the task, local tools and grading in `src/"
        f"{package}/world.py`.",
        "gym": f"Implement your environment's `reset(seed)` and `step(action)` in `src/{package}/world.py`.",
    }[kind]
    check = "bot:Bot" if kind == "dialogue" else "world:World"
    derive = (
        "" if kind == "dialogue" else "awere derive study-setup cp-1-1 -c swap-agent\n"
    )
    text = f"""# {project}

{introduction} After each edit, run the unit test and the conformance checks
from this directory.

```sh
pytest
awere-sdk check {package}.{check}
```

The template's components pass at grade 3 (Deterministic).
See [Component grades](https://awere.dev/latest/guide/components/grades/).

Pack the release in this directory. If `awere-sdk init` saved `study-setup`
in the experiment one level up, install the release and start the run there.

```sh
awere-sdk pack
cd ..
awere install {project}/build/
awere run study-setup
{derive}```

`study-setup` is the run spec that `awere-sdk init` saves when you create
the project in an experiment. If the project is nested more deeply, go to the
experiment directory and use the path to this project's `build/` when installing.

To try a change, edit `drafts/study-setup.json` in the experiment and run
`awere run drafts/study-setup.json`. Add `--save NAME` to save a copy under a name.

After you change code that is already installed, raise `version` under
`[project]` in `pyproject.toml` and update the component versions in your
drafts. Then pack and install again.

If your editor cannot find `{package}`, run `pip install -e .` in this
project directory using the editor's environment. With uv, use
`uv pip install -e .`. Runs use the packed copy.

[Tutorial 2.1](https://awere.dev/latest/tutorial/write-an-agent/) · [Migrate](https://awere.dev/latest/guide/migrate/)
"""
    if kind == "gym":
        return (
            text
            + """
Restore rebuilds the environment by calling `reset(seed)` and replaying the
saved actions. This requires determinism given the seed and actions. Restore
costs O(N) steps, and repeated checkpoints throughout a long episode can cost
O(N²) steps in total. If your environment can serialize its state, save that
state directly in `self.state`.
"""
        )
    return text


def example_drafts(source: Path) -> dict[str, str]:
    """Author named references for shipped examples that have path-based demos."""
    drafts = source / "drafts"
    if drafts.is_dir():
        return {
            path.name: path.read_text(encoding="utf-8")
            for path in sorted(drafts.glob("*.json"))
        }
    project = find_project(source, f"reading the example in {source}")
    files = {}
    assert project.version is not None
    for path in sorted(source.glob("run-spec*.json")):
        document = cast(dict[str, Any], parse_json_bytes(path.read_bytes()))
        installed = {
            key: f"{project.name}.{Path(ref['path']).name}"
            for key, ref in document["components"].items()
            if isinstance(ref, dict) and "path" in ref
        }
        document["components"] = {
            installed.get(key, key): project.version if key in installed else ref
            for key, ref in document["components"].items()
        }
        for subject in [
            *document["instances"].values(),
            *document.get("dynamic_instances", []),
        ]:
            component = subject["component"]
            subject["component"] = installed.get(component, component)
        suffix = path.stem.removeprefix("run-spec").removeprefix("-")
        name = f"{kebab(project.name)}-{suffix or 'setup'}"
        files[f"{name}.json"] = json.dumps(document, indent=2) + "\n"
    return files


def prepare_example(
    source: Path,
    root: Path,
    awere: Awere,
    gitignore: str,
) -> Path:
    """Write a shipped example and save its experiment inputs."""
    destination = root / source.name
    stopped = f"writing the example into {destination}"
    drafts = example_drafts(source)
    with authoring(root):
        check_destination(destination, stopped)
        kinds = check_drafts(root, drafts, awere)
        with tempfile.TemporaryDirectory(
            prefix=".awere-sdk-example-", dir=root
        ) as temp:
            path = Path(temp) / source.name
            build._copy_tree(source, path, skip_top=("build", "drafts"))
            (path / ".gitignore").write_text(gitignore, encoding="utf-8")
            check_destination(destination, stopped)
            path.rename(destination)
        save_drafts(root, drafts, kinds, awere)
    return destination


@contextmanager
def authoring(root: Path) -> Iterator[None]:
    """Serialize SDK scaffolding for an experiment directory."""
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _draft_kind(text: str) -> str:
    format_id = cast(dict[str, Any], parse_json_bytes(text.encode("utf-8")))["format"]
    return {"awere.run-spec": "spec", "awere.change-set": "change"}[format_id]


def _draft_collision(path: Path) -> Refused:
    return refusal(
        "destination_not_empty",
        f"writing drafts into {path.parent}",
        f"{path} or its saved name is already in use",
        "move the existing draft or choose another experiment",
    )


def check_drafts(root: Path, drafts: dict[str, str], awere: Awere) -> dict[str, str]:
    if not drafts:
        return {}
    directory = root / "drafts"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise _draft_collision(directory)

    def saved_names(kind: str) -> set[str]:
        _, document = awere.run(
            "list",
            f"{kind}s",
            "--experiment",
            root,
            stopped=f"checking saved {kind}s in {root}",
        )
        return {row["name"] for row in document["documents"]}

    by_file = {filename: _draft_kind(text) for filename, text in drafts.items()}
    kinds = tuple(dict.fromkeys(by_file.values()))
    if len(kinds) == 1:
        existing = {kinds[0]: saved_names(kinds[0])}
    else:
        with ThreadPoolExecutor(len(kinds)) as workers:
            existing = dict(zip(kinds, workers.map(saved_names, kinds), strict=True))
    for filename, kind in by_file.items():
        path = directory / filename
        if path.exists() or path.is_symlink() or path.stem in existing[kind]:
            raise _draft_collision(path)
    return by_file


def save_drafts(
    root: Path, drafts: dict[str, str], kinds: dict[str, str], awere: Awere
) -> None:
    for filename, text in drafts.items():
        path = root / "drafts" / filename
        path.parent.mkdir(exist_ok=True)
        try:
            with path.open("x", encoding="utf-8") as file:
                file.write(text)
        except FileExistsError:
            raise _draft_collision(path) from None
        awere.run(
            "add",
            kinds[filename],
            path.stem,
            path,
            "--experiment",
            root,
            stopped=f"saving {path}",
        )


def entries(package: str, kind: str) -> list[str]:
    """Return the project classes that make up a template."""
    if kind == "dialogue":
        return [f"{package}.user:User", f"{package}.bot:Bot"]
    return [f"{package}.world:World", f"{package}.agent:Agent"]

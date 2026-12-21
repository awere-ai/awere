"""``python -m examples NAME [--experiment DIR]``: run one example and print a summary.

The runner packs SDK projects with `awere-sdk`. It uses `awere` to pack the
other components, install releases and run the studies. It reads `--json`
and `--jsonl` output from `awere`."""

from __future__ import annotations

import argparse
import atexit
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

COMMAND_TIMEOUT = 600
"""Seconds an `awere` or `awere-sdk` command may take before the runner gives up on it."""
SOURCE = Path(__file__).resolve().parent
"""The examples that live at the top level of the repository."""
SDK_SOURCE = SOURCE.parent / "packages/awere-sdk/src/awere_sdk/_authoring/examples"
"""The SDK projects shipped as package data."""
EXAMPLES = (
    "turn-based",
    "simultaneous",
    "timer-driven",
    "mixed-timing",
    "chess",
    "warehouse",
    "meeting",
    "memory-bot",
)
DRAFT_SPECS = {
    "meeting": "drafts/meeting-setup.json",
    "memory-bot": "drafts/memory-bot-setup.json",
}
HOST_EXAMPLES = ("minimal_host", "own_host")
"""Examples whose component brings its own host program (S2 2.3 `host`). Each host
uses `#!/usr/bin/env python3` to find Python on `PATH`."""
MANIFEST_FILE = "manifest.json"
"""The manifest of a component development directory (`awere component pack`)."""
RELEASE_MANIFEST = "awere-release.json"
BUILD = "build"
"""Where `awere-sdk pack` writes a release. The run specs name its component packages."""
AWERE = (sys.executable, "-m", "awere")
"""The `awere` command: the one of this interpreter's environment."""


def example_source(name: str) -> Path:
    """The source directory of a checkout example."""
    return (SDK_SOURCE if name in EXAMPLES else SOURCE) / name


def is_sdk_project(source: Path) -> bool:
    """Whether `source` is an SDK project: its `pyproject.toml` has `[tool.awere-sdk]`."""
    pyproject = source / "pyproject.toml"
    if not pyproject.is_file():
        return False
    document = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return "awere-sdk" in document.get("tool", {})


def pack_tree(source: Path, target: Path) -> Path:
    """Copy the directory `source` to `target`, packing each component in it, and return
    `target`.

    An SDK project is packed with `awere-sdk pack -o TARGET/build`. Its drafts and
    top-level JSON files are copied into the target. A component that brings its own
    host is a development directory (`manifest.json` and `bundle/`), packed with `awere
    component pack`. Schema release sources are packed with `awere release pack`.
    Other directories are copied, byte-code and `build/` left out, with the same rules
    for what they hold."""
    if (source / MANIFEST_FILE).is_file() and (source / "bundle").is_dir():
        awere("component", "pack", source, "-o", target)
        return target
    release = source / RELEASE_MANIFEST
    if release.is_file() and not {"components", "schemas"}.intersection(
        json.loads(release.read_text(encoding="utf-8"))
    ):
        awere("release", "pack", source, "-o", target)
        return target
    if is_sdk_project(source):
        target.mkdir(parents=True, exist_ok=True)
        awere_sdk(
            "pack",
            "-o",
            target.resolve() / BUILD,
            "--awere",
            shlex.join(AWERE),
            cwd=source,
        )
        for path in sorted(source.glob("*.json")):
            shutil.copy2(path, target / path.name)
        if (source / "drafts").is_dir():
            shutil.copytree(source / "drafts", target / "drafts", dirs_exist_ok=True)
        return target
    target.mkdir(parents=True, exist_ok=True)
    for child in sorted(source.iterdir()):
        if child.name in ("__pycache__", BUILD) or child.suffix in (".pyc", ".pyo"):
            continue
        if child.is_dir():
            pack_tree(child, target / child.name)
        else:
            shutil.copy2(child, target / child.name)
    return target


@cache
def _packing_directory() -> Path:
    base = Path(tempfile.mkdtemp(prefix="awere-examples-"))
    atexit.register(shutil.rmtree, base, True)
    return base


@cache
def packed_example(name: str) -> Path:
    """Pack one example on first use and keep it for the life of the process."""
    base = _packing_directory()
    destination = base / name
    with tempfile.TemporaryDirectory(prefix="pack-", dir=base) as directory:
        staged = pack_tree(example_source(name), Path(directory) / "example")
        staged.rename(destination)
    return destination


def packed_root() -> Path:
    """The examples with every component packed, in a temporary directory that is
    removed at exit (made on first use)."""
    for name in (*EXAMPLES, *HOST_EXAMPLES):
        packed_example(name)
    return _packing_directory()


def spec_path(name: str, spec: str | None = None) -> Path:
    """The run spec of an example, next to its packed components."""
    return packed_example(name) / (spec or DRAFT_SPECS.get(name, "run-spec.json"))


def awere(
    *arguments: str | Path, ok: tuple[int, ...] = (0,), cwd: Path | None = None
) -> str:
    """Run one `awere` command, as a user's script would, and return its standard output.
    An exit status outside `ok` raises `RuntimeError` with the command's standard error."""
    return _run("awere", [*AWERE, *map(str, arguments)], ok=ok, cwd=cwd)


def awere_sdk(*arguments: str | Path, cwd: Path) -> str:
    """Run one `awere-sdk` command in the directory `cwd` (the command finds its project
    from there) and return its standard output: the `awere-sdk` script of this
    interpreter's environment, else the one on `PATH`."""
    script = Path(sys.executable).parent / "awere-sdk"
    if not script.is_file():
        found = shutil.which("awere-sdk")
        if found is None:
            raise RuntimeError("there is no awere-sdk command: install awere-sdk")
        script = Path(found)
    return _run("awere-sdk", [str(script), *map(str, arguments)], cwd=cwd)


def _run(
    name: str,
    command: list[str],
    *,
    ok: tuple[int, ...] = (0,),
    cwd: Path | None = None,
) -> str:
    completed = subprocess.run(
        command, capture_output=True, text=True, timeout=COMMAND_TIMEOUT, cwd=cwd
    )
    if completed.returncode not in ok:
        arguments = command[len(AWERE) if name == "awere" else 1 :]
        raise RuntimeError(
            f"{name} {' '.join(arguments)} exited {completed.returncode}:\n"
            f"{completed.stdout}{completed.stderr}"
        )
    return completed.stdout


def jsonl(text: str) -> list[dict[str, Any]]:
    """Decode a stream of JSON lines (`--jsonl`)."""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@dataclass(frozen=True)
class ExampleRun:
    """What the `awere` command reports about one run of an example: the document of
    `awere run --json`, and the records of `awere read trajectory|evidence --jsonl`."""

    document: dict[str, Any]
    trajectory: list[dict[str, Any]]
    """The `awere.cli.trajectory` lines of `--batches`: `part` and `record`, in order,
    batches included."""
    evidence: list[dict[str, Any]]
    """The `awere.cli.evidence` lines, in journal order: `instance` and `record`."""

    @property
    def run_id(self) -> str:
        return str(self.document["run_id"])

    @property
    def state(self) -> str:
        return str(self.document["state"])

    @property
    def failures(self) -> dict[str, Any]:
        return dict(self.document["failures"])

    @property
    def hold(self) -> dict[str, Any] | None:
        """The hold the run stopped at, if it did."""
        return self.document.get("hold")

    @property
    def end(self) -> dict[str, Any] | None:
        """The run end: `ends` (`component`, `condition`, `outcome`, `reason`)."""
        return self.document.get("end")

    @property
    def condition(self) -> str | None:
        """The condition that ended the run: that of the first of its ends."""
        end = self.end
        return None if end is None else str(end["ends"][0]["condition"])

    @property
    def outputs(self) -> list[dict[str, Any]]:
        """The output records of the trajectory (`sender`, `port`, `position`, `value`)."""
        return [line["record"] for line in self.trajectory if line["part"] == "outputs"]

    def records(self, instance: str) -> list[Any]:
        """The evidence records of one instance, in order."""
        return [
            line["record"] for line in self.evidence if line["instance"] == instance
        ]


def release_path(spec: Path) -> Path | None:
    """The packed SDK or schema release beside a run spec."""
    root = spec.parent.parent if spec.parent.name == "drafts" else spec.parent
    for release in (root / BUILD, *sorted(root.glob("*-schemas"))):
        if (release / RELEASE_MANIFEST).is_file():
            return release
    return None


def run_spec(spec: Path, experiment: Path) -> ExampleRun:
    """Run a run spec file with `awere run SPEC --json` (the experiment directory
    `experiment` is created with `awere init` when it is not one yet, and the example's
    release is installed into it) and read the run back with
    `awere read trajectory --batches --jsonl` and `awere read evidence --jsonl`."""
    spec = spec.resolve()
    if not (experiment / ".awere" / "experiment.json").exists():
        awere("init", experiment)
    package = release_path(spec)
    if package is not None:
        awere("install", package, cwd=experiment)
    document = json.loads(awere("run", spec, "--json", ok=(0, 1), cwd=experiment))
    run = str(document["run_id"])
    return ExampleRun(
        document,
        jsonl(awere("read", "trajectory", run, "--batches", "--jsonl", cwd=experiment)),
        jsonl(awere("read", "evidence", run, "--jsonl", cwd=experiment)),
    )


def run_example(name: str, experiment: Path, spec: str | None = None) -> ExampleRun:
    """Run one example's run spec in the experiment directory `experiment` with the
    `awere` command (`run_spec`)."""
    return run_spec(spec_path(name, spec), experiment)


def check_example(
    name: str, scenario: str = "conformance.json", *, work: Path
) -> dict[str, Any]:
    """Run the component conformance suite on an example's scenario with `awere component
    check SCENARIO --schemas DIR --work DIR --json`, and return the report of the
    document."""
    path = spec_path(name, scenario)
    package = release_path(path)
    document = json.loads(
        awere(
            "component",
            "check",
            path,
            *(() if package is None else ("--schemas", package)),
            "--work",
            work,
            "--json",
            ok=(0, 1),
        )
    )
    return dict(document["report"])


def summary(result: ExampleRun) -> dict[str, object]:
    """What a run shows: how it ended, and what each instance said."""
    outputs: dict[str, int] = {}
    for output in result.outputs:
        outputs[output["sender"]] = outputs.get(output["sender"], 0) + 1
    end = result.end
    return {
        "state": result.state,
        "end": None
        if end is None
        else {"condition": result.condition, "ends": end["ends"]},
        "outputs": outputs,
        "evidence_records": len(result.evidence),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", choices=[*EXAMPLES, *HOST_EXAMPLES])
    parser.add_argument("--spec", help="the run spec file of the example")
    parser.add_argument(
        "--experiment",
        type=Path,
        metavar="DIR",
        help="run in this experiment directory (made by `awere init` when absent) and"
        " keep it; by default a temporary one is used and removed",
    )
    parser.add_argument(
        "--pack",
        type=Path,
        metavar="DIR",
        help="write the packed example into the new or empty DIR and print the"
        " path of its run spec",
    )
    options = parser.parse_args()
    draft = Path(options.spec or DRAFT_SPECS.get(options.name, "run-spec.json"))
    if draft.is_absolute() or ".." in draft.parts:
        parser.error("--spec must be a path relative to the example")
    if options.pack is not None:
        destination = options.pack
        if destination.is_symlink() or (
            destination.exists()
            and (not destination.is_dir() or any(destination.iterdir()))
        ):
            parser.error("--pack requires a new or empty directory")
        source = example_source(options.name)
        source_spec = source / draft
        if (
            not source_spec.resolve().is_relative_to(source.resolve())
            or not source_spec.is_file()
        ):
            parser.error(f"no run spec in the example at {draft}")
        try:
            document = json.loads(source_spec.read_text(encoding="utf-8"))
        except (ValueError, OSError) as error:
            parser.error(f"cannot read run spec {draft}: {error}")
        if not isinstance(document, dict) or document.get("format") != "awere.run-spec":
            parser.error(f"{draft} is not a run spec")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="awere-pack-", dir=destination.parent
        ) as directory:
            staged = pack_tree(source, Path(directory) / "example")
            if not (staged / draft).is_file():
                parser.error(f"the packed example is missing the run spec at {draft}")
            try:
                staged.rename(destination)
            except OSError as error:
                parser.error(f"cannot publish packed example: {error}")
        print(destination / draft)
        return 0
    with tempfile.TemporaryDirectory(prefix="awere-example-") as directory:
        # Only this example is packed, beside the default experiment directory.
        spec = pack_tree(example_source(options.name), Path(directory) / options.name)
        experiment = options.experiment or Path(directory) / "study"
        result = run_spec(spec / draft, experiment)
    print(json.dumps(summary(result), indent=2, sort_keys=True))
    return 0 if result.state == "succeeded" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as error:
        raise SystemExit(str(error)) from None

"""The `awere-sdk` command: init, example, add, pack, check, schema sync, probe and
completion.

Text output only. Exit 0 ok, 1 a failed check or an out-of-date `--check`, 2 refused
(`code: stopped` / `why` / `fix`), 64 usage, 70 internal.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import awere_sdk
from awere_sdk._authoring import completion
from awere_sdk._authoring._arguments import ArgumentParser
from awere_sdk._authoring.build import (
    CALLER_TOOLING,
    LAUNCHER_NAME,
    LAUNCHER_TEXT,
    _copy_tree,
    visible,
)
from awere_sdk._authoring.project import (
    check_destination,
    default_cache,
    find_project,
)
from awere_sdk._refusal import Refusal, Refused

if TYPE_CHECKING:
    from awere_sdk._authoring._colour import Colour

FORWARDED_FLAGS = {
    "--thorough": "also test a middle bound for each call during bound invariance checks",
    "--verbose": "list every check, passed ones included",
    "--allow-environment-mismatch": "allow a component with an image to run at debug"
    " in the local environment and tag the run",
}
FORWARDED_VALUES = {
    "--check": ("NAME", "run a named check (repeatable, default: all)"),
    "--isolation": (
        "LEVEL",
        "run at debug (default, no sandbox) or L2 (needs a component image)",
    ),
    "--backend": ("NAME", "choose bubblewrap or apptainer for L2"),
    "--credential": (
        "NEED=ENV",
        "use the environment variable ENV for a credential need (default: synthetic value)",
    ),
    "--seed": (
        "SEED",
        "seed the order of calls at the same logical instant (default: 1)",
    ),
    "--timeout": (
        "SECONDS",
        "limit each run to this many wall-clock seconds (default: 900)",
    ),
    "--restore-points": (
        "N",
        "test restores at up to N call boundaries per instance (default: 5, minimum: 2)",
    ),
    "--work": ("DIR", "keep the suite's experiment directory and runs in DIR"),
}
EXAMPLES = (
    "chess",
    "meeting",
    "memory-bot",
    "mixed-timing",
    "model-bot",
    "simultaneous",
    "timer-driven",
    "turn-based",
    "warehouse",
)
COMMAND_GROUPS = (
    ("Start a project", ("init", "example", "add")),
    ("Check and pack", ("check", "pack", "schema")),
    ("Implementers", ("probe",)),
    ("Shell", ("completion",)),
)


class _Parser(ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(64, f"{self.prog}: error: {message}\n")


class _MainParser(_Parser):
    def format_help(self) -> str:
        formatter = self._get_formatter()
        formatter.add_usage(self.usage, self._actions, self._mutually_exclusive_groups)
        formatter.add_text(self.description)
        formatter.start_section(self._optionals.title)
        formatter.add_arguments(self._optionals._group_actions)
        formatter.end_section()
        commands = next(
            action
            for action in self._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        entries = {entry.dest: entry for entry in commands._choices_actions}
        assert tuple(entries) == tuple(
            name for _, names in COMMAND_GROUPS for name in names
        )
        for title, names in COMMAND_GROUPS:
            formatter.start_section(title)
            formatter.add_arguments(entries[name] for name in names)
            formatter.end_section()
        formatter.add_text(self.epilog)
        return formatter.format_help()


def _awere_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--awere",
        metavar="CMD",
        help="the awere command to run (default: beside this Python interpreter, then on PATH)",
    )


def _framework_options(parser: argparse.ArgumentParser) -> None:
    _awere_option(parser)
    parser.add_argument(
        "--cache",
        type=Path,
        metavar="DIR",
        help="the cache of releases (default:"
        " ${XDG_CACHE_HOME:-~/.cache}/awere-sdk/schemas)",
    )


IMPORTS_PROJECT = "pack and check import your project's modules, so they run its code."


def parser() -> _Parser:
    from awere_sdk._authoring.studies import TEMPLATES

    main = _MainParser(
        prog="awere-sdk",
        description="Write, check and pack AWERE components in Python.",
        epilog=IMPORTS_PROJECT,
    )
    main.add_argument(
        "--version",
        action="version",
        version=f"awere-sdk {awere_sdk.__version__}",
        help="print the version and exit",
    )
    commands = main.add_subparsers(
        dest="command", required=True, metavar="COMMAND", parser_class=_Parser
    )

    purpose = "create a component project from a template"
    create = commands.add_parser(
        "init",
        usage="awere-sdk init PROJECT [--template NAME] [--publisher P]"
        " [--component NAME]\n"
        "                      [--source-only] [--awere CMD]\n"
        "       awere-sdk init --list-templates",
        help=purpose,
        description=purpose,
    )
    create.add_argument(
        "project",
        type=Path,
        nargs="?",
        metavar="PROJECT",
        help="the new or empty directory; its name names the project, and with"
        " hyphens as underscores its Python package",
    )
    create.add_argument(
        "--publisher",
        metavar="P",
        help="prefix the schema ids with P. (otherwise they are private)",
    )
    create.add_argument(
        "--component",
        metavar="NAME",
        help="the first component's module name (blank template only, default: the package's name)",
    )

    templates = create.add_mutually_exclusive_group()
    templates.add_argument(
        "--template", choices=TEMPLATES, help="choose a starter project"
    )
    templates.add_argument(
        "--list-templates",
        action="store_true",
        help="list the available starter projects",
    )
    create.add_argument(
        "--source-only", action="store_true", help="write source files only"
    )
    create.set_defaults(init_parser=create)
    _awere_option(create)

    purpose = "write a shipped example project into an experiment"
    example = commands.add_parser(
        "example",
        usage="awere-sdk example NAME [DIR] | awere-sdk example --list",
        help=purpose,
        description=purpose,
    )
    example.add_argument(
        "name",
        nargs="?",
        metavar="NAME",
        help="the example name from --list",
    )
    example.add_argument(
        "directory",
        nargs="?",
        type=Path,
        metavar="DIR",
        help="the experiment directory (default: enclosing experiment)",
    )
    example.add_argument(
        "--list", action="store_true", help="list the shipped examples and exit"
    )
    example.add_argument(
        "--source-only",
        action="store_true",
        help="copy the shipped source tree directly into DIR",
    )
    example.set_defaults(example_parser=example)
    _awere_option(example)

    purpose = "add a component to the project in the current directory"
    added = commands.add_parser(
        "add",
        help=purpose,
        description=purpose,
        epilog="This command edits files without importing your project.",
    )
    added.add_argument(
        "name", metavar="NAME", help="the module name of the new component"
    )

    purpose = "run the conformance checks on a component class"
    checking = commands.add_parser(
        "check",
        help=purpose,
        description=purpose,
        epilog="This command imports your project.",
    )
    checking.add_argument("entry", metavar="MODULE:CLASS", help="the component class")
    for flag, help_text in FORWARDED_FLAGS.items():
        checking.add_argument(flag, action="store_true", help=help_text)
    for option, (metavar, help_text) in FORWARDED_VALUES.items():
        checking.add_argument(
            option,
            action="append",
            default=None,
            metavar=metavar,
            help=help_text,
        )
    _framework_options(checking)

    purpose = "build the project's release in build/"
    packing = commands.add_parser(
        "pack",
        help=purpose,
        description=purpose,
        epilog="This command imports your project.",
    )
    packing.add_argument(
        "directory",
        type=Path,
        nargs="?",
        metavar="DIR",
        help="the project directory (default: enclosing project)",
    )
    packing.add_argument(
        "--component",
        dest="entries",
        action="append",
        metavar="MODULE:CLASS",
        help="a component class (repeatable, default: [tool.awere-sdk] components)",
    )
    packing.add_argument(
        "-o",
        "--out",
        type=Path,
        default=None,
        metavar="DIR",
        help="the output directory relative to the current directory (default: DIR/build/)",
    )
    packing.add_argument(
        "--release-version",
        metavar="V",
        help="override the release version from pyproject.toml",
    )
    packing.add_argument(
        "--image",
        metavar="DIGEST",
        help="the component image digest (sha256:...); overrides the project digest."
        " A conflicting class digest is refused.",
    )
    packing.add_argument(
        "--image-reference",
        metavar="REF",
        help="where to fetch the image; overrides the project reference."
        " A conflicting class reference is refused.",
    )
    packing.add_argument(
        "--gzip", action="store_true", help="compress the bundles and data parts"
    )
    packing.set_defaults(pack_parser=packing)
    _framework_options(packing)

    purpose = "generate Python classes from another release's schemas"
    schema = commands.add_parser("schema", help=purpose, description=purpose)
    schema_commands = schema.add_subparsers(dest="schema_command", required=True)
    purpose = "cache releases and generate Python bindings for their schemas"
    syncing = schema_commands.add_parser(
        "sync",
        help=purpose,
        description=purpose,
        epilog="This command generates bindings without importing your project.",
    )
    syncing.add_argument(
        "schemas",
        nargs="*",
        metavar="ID@VERSION",
        help="others' schemas to generate Python for",
    )
    syncing.add_argument(
        "--from",
        dest="sources",
        action="append",
        default=[],
        type=Path,
        metavar="RELEASE_DIR",
        help="put a release into the cache (repeatable)",
    )
    syncing.add_argument(
        "--check",
        action="store_true",
        help="write nothing; exit 1 if anything would change",
    )
    _framework_options(syncing)

    purpose = "write the SDK's protocol probe to a directory"
    probing = commands.add_parser(
        "probe",
        help=purpose,
        description=purpose,
    )
    probing.add_argument(
        "directory", type=Path, metavar="DIR", help="a new or empty directory"
    )

    purpose = "print the script that lets Tab complete commands"
    shells = commands.add_parser("completion", help=purpose, description=purpose)
    shells.add_argument(
        "shell", choices=("bash", "zsh"), metavar="SHELL", help="bash or zsh"
    )
    return main


def _values(position: completion.Position) -> completion.Answer | None:
    """Example names and the project's component classes; files for paths."""
    dest = position.action.dest if position.action else ""
    if dest == "name" and position.parser.prog.endswith(" example"):
        return completion.Answer([(name, "") for name in EXAMPLES])
    if dest in ("entry", "entries"):
        directories = position.given.get("directory", [])
        try:
            project = find_project(
                Path(directories[0]) if directories else Path.cwd(),
                "completing a component class",
                enclosing=not directories,
            )
        except Refused:
            return None
        return completion.Answer([(entry, "") for entry in project.components])
    return None


def write_probe(directory: Path) -> Path:
    check_destination(directory, f"writing the probe into {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    launcher = directory / LAUNCHER_NAME
    launcher.write_text(LAUNCHER_TEXT, encoding="ascii")
    launcher.chmod(0o755)
    _copy_tree(
        Path(awere_sdk.__file__ or "").resolve().parent,
        directory / "awere_sdk",
        skip_top=CALLER_TOOLING,
    )
    (directory / "awere_probe.py").write_text(
        '"""The SDK\'s conformance probe (spec/conformance/probe.md)."""\n\n'
        'from awere_sdk.probe import Probe\n\n__all__ = ["Probe"]\n',
        encoding="utf-8",
    )
    return directory


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == [completion.HIDDEN]:
        return completion.main(parser(), arguments[1:], _values)
    options = parser().parse_args(arguments)

    from awere_sdk._authoring._colour import Colour

    try:
        return _run(options)
    except Refused as error:
        colour = Colour.for_stream(sys.stderr)
        for item in error.refusals:
            _print_refusal(item, colour)
        return 2
    except Exception as error:  # noqa: BLE001 - report an internal failure
        print(
            Colour.for_stream(sys.stderr).failure(
                f"awere-sdk: internal error: {error!r}"
            ),
            file=sys.stderr,
        )
        return 70


def _print_refusal(item: Refusal, colour: Colour) -> None:
    print(
        f"{colour.failure(visible(item.code))}: {visible(item.stopped)}\n  why: {visible(item.why)}\n  "
        + colour.bold(f"fix: {visible(item.fix)}"),
        file=sys.stderr,
    )


def _run(options: argparse.Namespace) -> int:
    from awere_sdk._authoring import build, studies, sync, template
    from awere_sdk._authoring._colour import Colour
    from awere_sdk._authoring.framework import find_awere

    if options.command == "init":
        if options.list_templates:
            if options.project is not None:
                options.init_parser.error("--list-templates takes no PROJECT")
            print("\n".join(studies.TEMPLATES))
            return 0
        if options.project is None:
            options.init_parser.error("supply PROJECT, or use --list-templates")
        kind = options.template or "blank"
        experiment = None
        needs_drafts = kind != "blank" and not options.source_only
        if needs_drafts:
            awere = find_awere(
                options.awere, f"finding an experiment for {options.project}"
            )
            parent = options.project.resolve().parent
            while not parent.exists():
                parent = parent.parent
            if (found := awere.installed_schemas(parent)) is not None:
                experiment = (found, awere)
        created = template.init(
            options.project,
            options.publisher,
            options.component,
            kind=kind,
            experiment=experiment,
        )
        cd = visible(shlex.join(["cd", str(created.root)]))
        check = shlex.join(["awere-sdk", "check", created.entry])
        print(
            f"created the project {visible(created.root)}\n"
            f"  check the component: {cd} && {check}\n"
            f"  run its unit test:   {cd} && pytest\n"
            "  With a separate uv project, use uv run inside it."
        )
        if experiment is not None:
            setup = os.path.relpath(experiment[0] / "drafts" / "study-setup.json")
            print(f"wrote its run spec to {visible(setup)} and saved it as study-setup")
            if kind == "dialogue":
                paris, rome = (
                    os.path.relpath(experiment[0] / path)
                    for path in studies.DIALOGUE_INPUTS
                )
                print(
                    f"wrote its input scripts to {visible(paris)} and {visible(rome)}"
                )
        elif needs_drafts:
            print(
                "The template's run spec needs an experiment. Create one with awere init."
            )
        return 0
    if options.command == "example":
        example_parser: _Parser = options.example_parser
        if options.list:
            if options.name is not None or options.directory is not None:
                example_parser.error("--list takes no NAME or DIR")
            print("\n".join(EXAMPLES))
            return 0
        if options.name is None:
            example_parser.error("supply NAME, or use --list")
        directory = options.directory
        stopped = f"adding the {options.name} example"
        if options.name not in EXAMPLES:
            example_parser.error(
                f"unknown example {options.name!r}, choose from {', '.join(EXAMPLES)}"
            )
        source = Path(__file__).resolve().parent / "examples" / options.name
        if options.source_only:
            if directory is None:
                example_parser.error("supply DIR with --source-only")
            check_destination(directory, stopped)
            _copy_tree(source, directory, skip_top=("build",))
            with (directory / ".gitignore").open("x", encoding="utf-8") as file:
                file.write(template.PROJECT_GITIGNORE)
        else:
            awere = find_awere(options.awere, stopped)
            if directory is None:
                found = awere.installed_schemas(Path.cwd())
                if found is None:
                    example_parser.error("supply DIR or run inside an experiment")
                directory = found
            elif directory.exists() or directory.is_symlink():
                awere.installed_schemas(directory, explicit=True)
            else:
                awere.run(
                    "init",
                    directory,
                    stopped=f"initializing the experiment in {directory}",
                )
            project_dir = studies.prepare_example(
                source,
                directory.resolve(),
                awere,
                template.PROJECT_GITIGNORE,
            )
            experiment = os.path.relpath(project_dir.parent)
            commands = [["awere-sdk", "pack", options.name]]
            commands.append(["awere", "install", f"{options.name}/build/"])
            if experiment != ".":
                commands.insert(0, ["cd", experiment])
            print(
                f"wrote the {options.name} example into {visible(os.path.relpath(project_dir))}",
                "next:",
                *(f"  {visible(shlex.join(command))}" for command in commands),
                sep="\n",
            )
            return 0
        print(f"wrote the {options.name} example into {visible(directory)}")
        return 0
    if options.command == "completion":
        sys.stdout.write(completion.script("awere-sdk", options.shell))
        return 0
    if options.command == "probe":
        directory = write_probe(options.directory)
        # The framework parses --command as a second command line.
        host = shlex.join([str(directory.resolve() / LAUNCHER_NAME)])
        command = shlex.join(
            [
                "awere",
                "protocol",
                "check",
                "--command",
                host,
                "--bundle",
                str(directory.resolve()),
            ]
        )
        print(f"wrote the SDK's probe into {visible(directory)}\n  {visible(command)}")
        return 0
    stopped = f"running awere-sdk {options.command}"
    directory = options.directory if options.command == "pack" else None
    if (
        directory is not None
        and re.fullmatch(r"[\w.]+:\w+", str(directory))
        and not directory.is_dir()
    ):
        options.pack_parser.error(f"use --component {directory} to select a class")
    project = find_project(
        directory if directory is not None else Path.cwd(),
        stopped,
        enclosing=directory is None,
    )
    if options.command == "add":
        created = template.add(project, options.name)
        print(f"added {created.entry}\n  check it: awere-sdk check {created.entry}")
        return 0
    cache: Path = options.cache or default_cache()
    awere = find_awere(options.awere, f"running awere-sdk {options.command}")
    if options.command == "pack":
        out = options.out if options.out is not None else project.root / "build"
        version = (
            options.release_version
            if options.release_version is not None
            else project.version
        )
        if options.image is not None or options.image_reference is not None:
            project = replace(
                project,
                image=options.image or project.image,
                image_reference=options.image_reference or project.image_reference,
            )
        written, schemas, warnings = build.pack(
            project,
            list(options.entries or project.components),
            out,
            awere,
            cache,
            gzip=options.gzip,
            release_version=version,
        )
        for warning in warnings:
            print(f"warning {visible(warning)}", file=sys.stderr)
        print(f"packed release {visible(out.resolve())}")
        for path in written:
            print(
                f"  component {project.name}.{path.name}@{visible(version)} at {visible(path)}"
            )
        if schemas is not None:
            print(f"schemas {visible(schemas)}")
        return 0
    if options.command == "check":
        forwarded: list[str] = []
        for flag in FORWARDED_FLAGS:
            if getattr(options, flag[2:].replace("-", "_")):
                forwarded.append(flag)
        for option in FORWARDED_VALUES:
            for value in getattr(options, option[2:].replace("-", "_")) or ():
                forwarded += [option, value]
        document = build.check(project, options.entry, awere, cache, forwarded)
        for line in build.describe_report(
            document,
            verbose=options.verbose,
            colour=Colour.for_stream(sys.stdout),
        ):
            print(line)
        return 0 if document.get("ok") else 1
    synced = sync.sync(
        project,
        awere,
        cache,
        wanted=list(options.schemas),
        sources=list(options.sources),
        check=options.check,
    )
    for name in synced.cached:
        print(f"{'would cache' if options.check else 'cached'} {name}")
    action = (
        Colour.for_stream(sys.stdout).failure("out of date")
        if options.check
        else "wrote"
    )
    for path in synced.changed:
        print(f"{action} {visible(os.path.relpath(path))}")
    return 1 if options.check and synced.changed else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""The `awere` command grammar used by the generated reference
(`docs/reference/cli/awere.md`) and the handler for each command.

A handler is named as `MODULE:FUNCTION` in `awere.cli` and imported only for the
command that runs, so help, `--version` and usage errors import none of the run engine.
The few values here that other modules own are repeated, and a test keeps them equal.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from typing import Any, NoReturn

from awere.base.digest import is_digest
from awere.cli._arguments import ArgumentParser
from awere.cli.output import EXIT_USAGE

KEY_HELP = (
    "a key as ENV: the environment variable holds the 256-bit key as 64"
    " hexadecimal digits; it is never printed or recorded"
)
COMPONENT_CHECKS = (
    "declarations",
    "run",
    "snapshot_round_trip",
    "capture_every_boundary",
    "bound_invariance",
    "policy_invariance",
    "non_causal_handles",
    "lookahead",
    "obligations",
    "determinism",
)
"""As `awere.component_conformance.CHECKS`."""
PROBE_ENTRY = "awere_probe:Probe"
"""As `awere.protocol_conformance.PROBE_ENTRY`."""
SANDBOX_BACKENDS = "bubblewrap, apptainer"
"""As `awere.sandbox.check.backend_names()`."""
IMAGE_MAX_BYTES = 8 << 30
"""As `awere.image.store.DEFAULT_MAX_BYTES` and `awere.base.limits.DEFAULT_MAX_BYTES`."""
NAMED_COMMANDS = {"run_spec": "spec", "change_set": "change"}
"""As `awere.experiment.named.COMMANDS`."""
VIEW_KINDS = {"specs": "run_spec", "changes": "change_set"}
"""The `list` views of the named documents and their kinds."""
COMMAND_GROUPS = (
    ("Run a study", ("init", "run", "rerun", "restore", "derive")),
    ("Look at results", ("list", "read")),
    ("Run specs, components and data", ("add", "show", "install", "remove", "gc")),
    ("Share results", ("export", "import")),
    ("Sandbox", ("containment",)),
    ("Write components", ("component", "release", "schema")),
    ("Implementers", ("protocol",)),
    ("Shell", ("completion",)),
)
READ_GROUPS = (
    (
        "What happened",
        ("summary", "evidence", "trajectory", "views", "network", "progress"),
    ),
    ("Going back", ("checkpoints", "lineage")),
    ("What went in", ("spec",)),
    ("Low level", ("records", "object")),
)


type CommandGroups = tuple[tuple[str, tuple[str, ...]], ...]


class _Parser(ArgumentParser):
    """An argument parser whose usage errors exit with 64: 2 means refused. Options are
    never abbreviated, so `--json` is not taken for `--jsonl`."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, raw_help=True, **kwargs)
        self._command_groups: CommandGroups = ()

    def group_commands(
        self, subcommands: argparse._SubParsersAction, groups: CommandGroups
    ) -> None:
        """Use the same command order in help and in consumers of the parser."""
        self._command_groups = groups
        names = [name for _, commands in groups for name in commands]
        choices = subcommands.choices
        assert len(names) == len(choices) and set(names) == choices.keys()
        ordered = {name: choices[name] for name in names}
        choices.clear()
        choices.update(ordered)

    def parse_known_args(
        self,
        args: Iterable[str] | None = None,
        namespace: Any = None,
    ) -> tuple[Any, list[str]]:
        arguments = list(sys.argv[1:] if args is None else args)
        private = set()
        for index, argument in enumerate(arguments):
            option, equals, attached = argument.partition("=")
            if option not in ("--credential", "--key", "--source-key"):
                continue
            value = (
                attached
                if equals
                else (arguments[index + 1] if index + 1 < len(arguments) else "")
            )
            private.add(value)
            if option == "--credential":
                private.add(value.partition("=")[2])
        self._private_values = sorted(private - {""}, key=len, reverse=True)
        return super().parse_known_args(arguments, namespace)

    def error(self, message: str) -> NoReturn:
        # argparse can include values in errors for unknown options or extra
        # arguments. These options take environment names, but a mistaken literal
        # must remain private even when the command itself is malformed.
        for value in getattr(self, "_private_values", ()):
            for spelling in (repr(value)[1:-1], ascii(value)[1:-1], value):
                message = message.replace(spelling, "<redacted>")
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")

    def format_help(self) -> str:
        if not self._command_groups:
            return super().format_help()

        formatter = self._get_formatter()
        formatter.add_usage(self.usage, self._actions, self._mutually_exclusive_groups)
        formatter.add_text(self.description)
        for group in self._action_groups:
            actions = [
                action
                for action in group._group_actions
                if not isinstance(action, argparse._SubParsersAction)
            ]
            formatter.start_section(group.title)
            formatter.add_text(group.description)
            formatter.add_arguments(actions)
            formatter.end_section()
        subcommands = next(
            action
            for action in self._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        entries = {entry.dest: entry for entry in subcommands._choices_actions}
        for title, names in self._command_groups:
            formatter.start_section(title)
            formatter.add_arguments(entries[name] for name in names)
            formatter.end_section()
        return formatter.format_help()


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="awere",
        description="AWERE runs studies made of components, keeps a full record, "
        "and lets you go back to any checkpoint.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="print the version and exit",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    for define in (
        _experiment_commands,
        _run_commands,
        _spec_commands,
        _exchange_commands,
        _read_commands,
        _schema_commands,
        _tool_commands,
        _remove_commands,
        _containment_commands,
    ):
        define(commands, partial(add_command, commands))
    shells = add_command(
        commands,
        "completion",
        "completion_commands:_completion",
        "print the script that lets Tab complete commands",
        json=False,
    )
    shells.add_argument(
        "shell", choices=("bash", "zsh"), metavar="SHELL", help="bash or zsh"
    )
    parser.group_commands(commands, COMMAND_GROUPS)
    return parser


# Arguments and options that several commands share ---------------------------------


def run_id_argument(text: str) -> str:
    """A run selector, never a path or a special selector."""
    if re.fullmatch(r"[A-Za-z0-9._-]+", text) is None:
        raise argparse.ArgumentTypeError(
            "RUN must be a full id, an exact name suffix or a unique id prefix"
        )
    return text


def input_argument(text: str) -> Path | str:
    """Parse an authored input as a path or name using its spelling alone."""
    return Path(text) if "/" in text or text.endswith(".json") else text


def root_argument(text: str) -> str:
    """A content root: `sha256:` and 64 lowercase hexadecimal digits."""
    if not is_digest(text):
        raise argparse.ArgumentTypeError("DIGEST must be sha256:<64 hex digits>")
    return text


def attempt_number(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(
            "the attempt number must be a positive integer"
        )
    return number


def add_command(
    commands: Any,
    name: str,
    handler: str,
    help_text: str,
    *,
    jsonl: bool = False,
    json: bool = True,
    parent: Any = None,
) -> argparse.ArgumentParser:
    """Add the command `name` to `parent` (default `commands`) with its output options;
    `handler` is `MODULE:FUNCTION` in `awere.cli`."""
    command = (commands if parent is None else parent).add_parser(
        name, help=help_text, description=help_text
    )
    command.set_defaults(handler=handler)
    if json:
        output_options(command, jsonl=jsonl)
    elif jsonl:
        command.add_argument(
            "--jsonl", action="store_true", help="write a stream of JSON lines"
        )
    return command


type Add = Callable[..., argparse.ArgumentParser]
"""`add_command` with the top-level commands bound."""


def output_options(command: argparse.ArgumentParser, *, jsonl: bool = False) -> None:
    """`--json` (one document) and, for streams, `--jsonl` (JSON lines)."""
    group = command.add_mutually_exclusive_group()
    group.add_argument("--json", action="store_true", help="write one JSON document")
    if jsonl:
        group.add_argument(
            "--jsonl", action="store_true", help="write a stream of JSON lines"
        )


def experiment_option(
    command: argparse.ArgumentParser,
    *,
    help_text: str = "the experiment directory (default: nearest .awere above cwd)",
) -> None:
    command.add_argument(
        "-e",
        "--experiment",
        type=Path,
        required=False,
        metavar="DIR",
        help=help_text,
    )


def size_option(command: argparse.ArgumentParser, what: str) -> None:
    command.add_argument(
        "--max-size",
        type=int,
        metavar="BYTES",
        help=f"limit {what} (default: {IMAGE_MAX_BYTES})",
    )


def expect_root_option(command: argparse.ArgumentParser, what: str) -> None:
    command.add_argument(
        "--expect-root",
        type=root_argument,
        metavar="DIGEST",
        help=f"refuse {what} unless its content root is DIGEST (sha256:<64 hex>)",
    )


def key_option(command: argparse.ArgumentParser, help_text: str) -> None:
    command.add_argument("--key", metavar="ENV", help=help_text)


def target(
    command: argparse.ArgumentParser,
    *extra: str,
    names_help: str | None = None,
    checkpoints: bool = True,
) -> None:
    """The run selector of a command: RUN, `-e`, `--path`, `--key`, `--expect-root`."""
    command.add_argument(
        "names",
        nargs="*",
        metavar=" ".join(("RUN", *extra)),
        help=names_help
        or ("the run selector" + (", then " + ", ".join(extra) if extra else "")),
    )
    command.add_argument(
        "-e",
        "--experiment",
        type=Path,
        metavar="DIR",
        help="the experiment directory (default: nearest .awere above cwd)",
    )
    command.add_argument(
        "--path",
        type=Path,
        metavar="P",
        help=(
            "a run directory, run export (.awere-run) or checkpoint file (.awere-ckpt), instead of RUN"
            if checkpoints
            else "a run directory or run export (.awere-run), instead of RUN"
        ),
    )
    file = "run export or checkpoint file" if checkpoints else "run export"
    key_option(command, f"opens an encrypted {file}; " + KEY_HELP)
    expect_root_option(command, f"a {file}")


def follow_option(
    command: argparse.ArgumentParser, help_text: str | None = None
) -> None:
    command.add_argument(
        "--follow",
        action="store_true",
        help=help_text
        or "keep reading a run in progress and print what commits, ending with the"
        " `ended` line of its attempt (a run directory only)",
    )


def network_options(
    parser: argparse.ArgumentParser, *, effects: bool = True, keep_source: bool = False
) -> None:
    """`--source` and `--acknowledge-effects` (S7 7.12.1, S10 10.6.1)."""
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        metavar="ROUTE=MODE",
        help="select live, recorded or cached for each real route at most once. "
        + (
            "Default: keep the lock's sources. "
            if keep_source
            else "Default: live for real routes. "
        )
        + "cached goes live on a miss. recorded stops the run on a miss.",
    )
    if effects:
        parser.add_argument(
            "--acknowledge-effects",
            action="store_true",
            help="acknowledge the network effects after the checkpoint, recorded in"
            " the attempt",
        )


# The commands ------------------------------------------------------------------------


def _experiment_commands(commands: Any, add: Add) -> None:
    """`init` and `list` (with its views)."""
    create = add(
        "init",
        "experiment_commands:_create",
        "create an experiment, optionally from an export",
    )
    create.add_argument(
        "directory", type=Path, nargs="?", default=Path("."), metavar="DIR"
    )
    create.add_argument(
        "--protect-data",
        action="store_true",
        help="protect experiment data and run exports",
    )
    create.add_argument(
        "--from",
        dest="experiment_export",
        type=Path,
        metavar="FILE",
        help="load an experiment export (.awere-exp)",
    )
    create.add_argument(
        "--trusted",
        action="store_true",
        help="treat an experiment loaded with --from as your own"
        " (use for your own export or one you trust)",
    )
    create.add_argument("-n", "--name", metavar="N", help="the experiment's name")
    create.add_argument("--description", metavar="D", help="what it is about")
    key_option(create, "opens encrypted run exports with --from; " + KEY_HELP)
    create.add_argument(
        "--source-key",
        metavar="ENV",
        help="opens sealed sources with --from (defaults to --key); " + KEY_HELP,
    )
    expect_root_option(create, "the experiment export of --from")
    size_option(create, "decoded and materialized bytes with --from")

    # `list` alone is `list runs`; the views are subcommands, as those of `read`.
    listing = add(
        "list",
        "experiment_commands:_list",
        "list runs, run specs, change sets, components, data, schemas or images",
    )
    experiment_option(listing)
    views = listing.add_subparsers(dest="view", metavar="VIEW", required=False)
    for view, handler, purpose in (
        ("runs", "experiment_commands:_list", "the runs and sources (the default)"),
        ("specs", "spec_commands:_list", "the saved run specs"),
        ("changes", "spec_commands:_list", "the saved change sets"),
        ("components", "experiment_commands:_list_pool", "the component packages"),
        ("data", "experiment_commands:_list_pool", "the data trees"),
        ("schemas", "experiment_commands:_list_schemas", "the schema pool"),
        ("images", "image_commands:_list", "the images of this machine's image store"),
    ):
        command = views.add_parser(view, help=purpose, description=purpose)
        command.set_defaults(handler=handler)
        if view in VIEW_KINDS:
            command.set_defaults(input_kind=VIEW_KINDS[view])
        # Defaults stay with `list`: an option given before the view is kept.
        command.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="write one JSON document",
        )
        if view != "images":
            command.add_argument(
                "-e",
                "--experiment",
                type=Path,
                default=argparse.SUPPRESS,
                metavar="DIR",
                help="the experiment directory (default: nearest .awere above cwd)",
            )


def _run_commands(commands: Any, add: Add) -> None:
    """The commands that start an attempt, each with a read-only plan."""

    def live(command: argparse.ArgumentParser) -> None:
        command.add_argument_group(
            "Console",
            "While the run is going, type pause, resume, checkpoint, stop or stop --now\n"
            "in this terminal, one command per line.",
        )
        size_option(command, "decoded bytes per package")
        command.add_argument(
            "--plan",
            action="store_true",
            help="check the invocation and show what would run without starting it",
        )
        command.add_argument(
            "--views",
            default="all",
            metavar="all|off|sync=K",
            help="what to keep of the views the components emit: all (default), off,"
            " or sync=K, the first sync view at least K logical seconds after the"
            " last kept, per instance and format; recorded in the run",
        )
        command.add_argument(
            "--credential",
            action="append",
            default=[],
            metavar="ID=ENV",
            help="bind a credential id to an environment variable (its value is never"
            " printed or recorded)",
        )
        command.add_argument(
            "--allow-no-sandbox",
            action="store_true",
            help="allow this imported setup to run without a sandbox, with your file"
            " and network access, for this command",
        )
        command.add_argument(
            "--allow-path",
            type=Path,
            action="append",
            default=[],
            metavar="PATH",
            help="allow this imported setup to use a data path outside the experiment"
            " for this command (repeatable)",
        )
        command.add_argument(
            "--backend",
            metavar="NAME",
            help="the sandbox backend, instead of the first available one (recorded in"
            " the attempt, not in the lock)",
        )
        command.add_argument(
            "--allow-environment-mismatch",
            action="store_true",
            help="run a component that declares an image at `debug`, in this machine's"
            " environment; the run is tagged",
        )
        command.add_argument(
            "--accept-probe-failure",
            action="append",
            default=[],
            metavar="ID",
            help="accept one failed containment probe by its exact id; repeat for each"
            " probe; the attempt records the failures and the run is tagged",
        )
        command.add_argument(
            "--commands",
            type=Path,
            metavar="FILE",
            help="read the console commands (pause, resume, checkpoint, stop, stop --now)"
            " from FILE instead of standard input",
        )

    def run_name(command: argparse.ArgumentParser, default: str = "") -> None:
        command.add_argument(
            "-n",
            "--name",
            metavar="NAME",
            help="a name appended to the new run's id (1-64 characters; starts with a-z or 0-9, then a-z 0-9 . _ -)"
            + default,
        )

    def in_memory_input(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--in-memory-input",
            action="store_true",
            help="the file is a temporary copy of an in-memory document: no source name and no default name",
        )

    run = add(
        "run",
        "run_commands:_run",
        "start a run from a saved run spec or a file",
        jsonl=True,
    )
    run.add_argument(
        "spec",
        type=input_argument,
        metavar="SPEC",
        help="a saved run spec by name or a JSON file. Set options.isolation to debug (no sandbox)"
        " or L2. L2 needs bubblewrap or Apptainer and an image for each component.",
    )
    experiment_option(run)
    run_name(run, "; default: the name of the run spec")
    run.add_argument(
        "--save",
        metavar="NAME",
        help="save the run spec file under this name after planning",
    )
    key_option(run, "opens an encrypted recording source; " + KEY_HELP)
    in_memory_input(run)
    run.add_argument(
        "-s", "--seed", type=int, help="the run-wide seed, if options.seed is absent"
    )
    live(run)

    rerun = add(
        "rerun",
        "run_commands:_rerun",
        "start a new run from a source run's lock",
        jsonl=True,
    )
    rerun.add_argument("run", type=run_id_argument, metavar="RUN")
    experiment_option(rerun)
    run_name(rerun)
    live(rerun)
    network_options(rerun, effects=False)
    key_option(rerun, "opens an encrypted source; " + KEY_HELP)

    restore = add(
        "restore",
        "run_commands:_restore",
        "continue a run from one of its checkpoints",
        jsonl=True,
    )
    restore.add_argument(
        "run", type=run_id_argument, metavar="RUN", help="the run selector"
    )
    experiment_option(restore)
    restore.add_argument(
        "checkpoint",
        metavar="CHECKPOINT",
        help="a checkpoint name or digest",
    )
    restore.add_argument(
        "-c",
        "--changes",
        type=input_argument,
        metavar="CHANGE",
        help="a named change set or a JSON file",
    )
    in_memory_input(restore)
    live(restore)
    network_options(restore, keep_source=True)

    derive = add(
        "derive",
        "run_commands:_derive",
        "start a new run from an existing checkpoint",
        jsonl=True,
    )
    derive.add_argument(
        "run", type=run_id_argument, metavar="RUN", help="the source run selector"
    )
    experiment_option(derive)
    derive.add_argument(
        "checkpoint",
        nargs="?",
        metavar="CHECKPOINT",
        help="a checkpoint name or digest (none for a run that is one checkpoint file)",
    )
    derive.add_argument(
        "-c",
        "--changes",
        type=input_argument,
        metavar="CHANGE",
        help="a named change set or a JSON file",
    )
    in_memory_input(derive)
    run_name(derive, "; default: the name of the change set")
    live(derive)
    network_options(derive)
    key_option(derive, "opens an encrypted source; " + KEY_HELP)


def _spec_commands(commands: Any, add: Add) -> None:
    for action, purpose in (
        ("add", "save a run spec or change set under a name"),
        ("show", "print an installed schema, run spec or change set"),
    ):
        group = commands.add_parser(action, help=purpose, description=purpose)
        kinds = group.add_subparsers(dest="kind", required=True, metavar="KIND")
        for kind, name in NAMED_COMMANDS.items():
            document = "run spec" if kind == "run_spec" else "change set"
            parser = add(name, f"spec_commands:_{action}", document, parent=kinds)
            parser.set_defaults(input_kind=kind)
            experiment_option(parser)
            parser.add_argument("name", metavar="NAME")
            if action == "add":
                parser.add_argument("file", type=Path, metavar="FILE", nargs="?")
                parser.add_argument("--from-run", type=run_id_argument, metavar="RUN")
                key_option(parser, "opens an encrypted source; " + KEY_HELP)
                if kind == "change_set":
                    parser.add_argument("--attempt", type=attempt_number, metavar="N")
        if action == "show":
            parser = add(
                "schema",
                "experiment_commands:_show_schema",
                "installed schema document",
                parent=kinds,
            )
            experiment_option(parser)
            parser.add_argument(
                "schema_selector",
                metavar="ID[@VERSION]",
                help="the schema ID and version, or an ID with one installed version",
            )


def _exchange_commands(commands: Any, add: Add) -> None:
    installing = add(
        "install",
        "install_commands:_install",
        "install a release, component package, data tree or image",
    )
    installing.description = (
        "install a release, component package, data tree or image. Images are kept in the image store shared by all experiments on this machine"
        " ($XDG_CACHE_HOME/awere/images or $AWERE_IMAGE_STORE)."
    )
    installing.add_argument(
        "path",
        metavar="PACKAGE_OR_IMAGE",
        help="a release, component package, data tree, SIF, OCI layout, docker save"
        " file, or [HOST/]NAME[:TAG]@sha256:<hex>; an existing path wins",
    )
    installing.add_argument(
        "--component",
        action="append",
        default=[],
        metavar="NAME",
        help="install only the named release components and their required schemas",
    )
    installing.add_argument(
        "--data",
        action="store_true",
        help="PACKAGE is a directory of data: copy it into the data pool, where a"
        " `data_bindings` source names it by digest",
    )
    installing.add_argument(
        "--name", metavar="NAME", help="assign a name to an installed data tree"
    )
    experiment_option(installing)
    size_option(installing, "decoded package bytes or decompressed image layers")
    images = installing.add_argument_group("image options")
    images.add_argument(
        "--digest", metavar="DIGEST", help="select one manifest from an OCI layout"
    )
    images.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="set or override an image environment variable (repeatable, SIF only)",
    )
    images.add_argument(
        "--no-image-environment",
        action="store_true",
        help="take the SIF environment only from --env",
    )
    importing = add(
        "import",
        "exchange_commands:_import",
        "bring a run or checkpoint into an experiment",
    )
    importing.add_argument(
        "path",
        type=Path,
        metavar="FILE",
        help="a run export (.awere-run) or checkpoint file (.awere-ckpt)",
    )
    experiment_option(importing)
    key_option(importing, "opens an encrypted file; " + KEY_HELP)
    expect_root_option(importing, "a run export or checkpoint file")
    size_option(importing, "decoded bytes of the export")

    export = commands.add_parser(
        "export",
        help="write results and data to share or use again",
        description="write runs, checkpoints, directories, or experiments",
    )
    exports = export.add_subparsers(dest="unit", required=True, metavar="UNIT")
    export_run = add(
        "run",
        "exchange_commands:_export_run",
        "write the export of one run",
        parent=exports,
    )
    export_run.add_argument("run", type=run_id_argument, metavar="RUN")
    export_run.add_argument(
        "--views",
        action="store_true",
        help="add the run's view files as an optional inventory; they take the"
        " protection the run's data gives the export",
    )
    export_run.add_argument(
        "--with-source",
        action="store_true",
        help="export locally available ancestors beside FILE as <run name>.awere-run."
        " Supply other source exports separately.",
    )
    export_checkpoint = add(
        "checkpoint",
        "exchange_commands:_export_checkpoint",
        "write one checkpoint of a run as a checkpoint file",
        parent=exports,
    )
    export_checkpoint.add_argument("run", type=run_id_argument, metavar="RUN")
    export_checkpoint.add_argument("checkpoint", metavar="CHECKPOINT")
    export_directory = add(
        "directory",
        "exchange_commands:_export_directory",
        "write an output directory of an instance as a deterministic tar file",
        parent=exports,
    )
    export_directory.add_argument("run", type=run_id_argument, metavar="RUN")
    export_directory.add_argument("instance", metavar="INSTANCE")
    export_directory.add_argument("path", metavar="PATH")
    experiment_option(export_directory)
    export_directory.add_argument(
        "-o",
        "--out",
        type=Path,
        required=True,
        metavar="FILE.tar",
        help="the tar file to write; it must not exist",
    )
    key_option(export_directory, "opens an encrypted imported run export; " + KEY_HELP)
    export_experiment = add(
        "experiment",
        "exchange_commands:_export_experiment",
        "write the experiment export and dependency inventory",
        parent=exports,
    )
    export_experiment.add_argument(
        "--attach",
        action="append",
        default=[],
        type=Path,
        metavar="PATH",
        help="carry a file, or a directory of files, as an attachment (never unpacked"
        " or run by AWERE); repeatable",
    )
    export_experiment.add_argument(
        "--data", action="store_true", help="carry eligible data trees"
    )
    export_experiment.add_argument(
        "--complete",
        action="store_true",
        help="require closure of the dependency inventory",
    )
    export_experiment.add_argument(
        "--accept-carriers",
        action="store_true",
        help="accept plaintext package files, named documents, attachments and source exports",
    )
    export_experiment.add_argument(
        "--source-key",
        metavar="ENV",
        help="opens sealed sources (defaults to --key); " + KEY_HELP,
    )
    for unit, suffix in (
        (export_run, ".awere-run"),
        (export_checkpoint, ".awere-ckpt"),
        (export_experiment, ".awere-exp"),
    ):
        experiment_option(unit)
        unit.add_argument(
            "-o",
            "--out",
            type=Path,
            required=True,
            metavar="FILE",
            help=f"the file to write ({suffix})",
        )
        key_option(
            unit,
            (
                "seals newly written run exports; imported sources retain their original protection; "
                if unit is export_experiment
                else "encrypts the output; "
            )
            + KEY_HELP,
        )
        unit.add_argument(
            "--allow-unencrypted",
            action="store_true",
            help="accept a plaintext export containing protected data or a stored host log",
        )
    export_checkpoint.add_argument(
        "--source-key",
        metavar="ENV",
        help="opens an encrypted imported run export; " + KEY_HELP,
    )
    gc = add(
        "gc",
        "exchange_commands:_gc",
        "sweep unused files and leftovers from interrupted work",
    )
    experiment_option(gc)
    modes = gc.add_mutually_exclusive_group()
    modes.add_argument(
        "--reconcile-journal",
        action="store_true",
        help="recover an interrupted install and remove abandoned staging files",
    )
    modes.add_argument(
        "--confirm",
        action="store_true",
        help="delete unused files (ordinary collection previews by default)",
    )


def _read_commands(commands: Any, add: Add) -> None:
    """`read` and its subcommands."""
    read = commands.add_parser(
        "read",
        help="see what went into a run and what happened",
        description="read a run of an experiment (RUN -e DIR) or a file (--path P)",
    )
    reads = read.add_subparsers(dest="what", required=True, metavar="WHAT")

    summary = add(
        "summary",
        "read:_summary",
        "see the state and contents of a run",
        parent=reads,
    )
    target(summary)
    spec = add(
        "spec", "read:_spec", "see the input that set up a run attempt", parent=reads
    )
    target(spec)
    spec.add_argument("--attempt", type=attempt_number, metavar="N")
    checkpoints = add(
        "checkpoints",
        "read:_checkpoints",
        "list checkpoints or see what one checkpoint saved",
        parent=reads,
    )
    target(
        checkpoints,
        "[CKPT]",
        names_help="the run selector and optional checkpoint name or digest",
    )
    trajectory = add(
        "trajectory",
        "read:_trajectory",
        "all outputs and ends in order, or compare runs by digest",
        jsonl=True,
        parent=reads,
    )
    trajectory.usage = (
        "%(prog)s (RUN [-e DIR] | --path P) [--key ENV] [--expect-root DIGEST]\n"
        "                             [--batches] [--follow | --lineage] [--jsonl]\n"
        "       %(prog)s (RUN [-e DIR] | --path P) --digest [--lineage] [--json | --jsonl]\n"
        "                             [--key ENV] [--expect-root DIGEST]"
    )
    target(trajectory)
    trajectory.add_argument(
        "--batches", action="store_true", help="also stream every call's batch"
    )
    trajectory.add_argument(
        "--digest",
        action="store_true",
        help="show a digest prefix (full document with --json or --jsonl). Required"
        " for --json. Incompatible with --batches and --follow.",
    )
    follow_option(
        trajectory,
        "wait for the attempt to end, then print the trajectory and one ended line"
        " (run directory only). For live output, use read records --follow.",
    )
    records = add(
        "records",
        "read:_records",
        "read the run's journal in order",
        json=False,
        jsonl=True,
        parent=reads,
    )
    target(records)
    follow_option(records)
    evidence = add(
        "evidence",
        "read:_evidence",
        "read the evidence components reported, in order",
        json=False,
        jsonl=True,
        parent=reads,
    )
    target(evidence)
    follow_option(evidence)
    evidence.add_argument(
        "--instance", metavar="I", help="only the records this instance sent"
    )
    evidence.add_argument(
        "--from",
        dest="from_time",
        metavar="SECONDS",
        help="only the records at or after this logical time (n or n/d seconds)",
    )
    network = add(
        "network",
        "read:_network",
        "read the run's network exchanges in order",
        json=False,
        jsonl=True,
        parent=reads,
    )
    target(network)
    network.add_argument(
        "--instance", metavar="I", help="only the requests of this instance"
    )
    views = add(
        "views",
        "read:_views",
        "see the views components produced, in order",
        json=False,
        jsonl=True,
        parent=reads,
    )
    target(views)
    follow_option(views)
    views.add_argument("--instance", metavar="I", help="only this instance's views")
    views.add_argument(
        "--format", dest="view_format", metavar="F", help="only views of this format"
    )
    progress = add(
        "progress",
        "read:_progress",
        "see how far a run got or follow its progress live",
        jsonl=True,
        parent=reads,
    )
    progress.usage = (
        "%(prog)s (RUN [-e DIR] | --path P) [--key ENV] [--expect-root DIGEST]\n"
        "                           [--json | --jsonl]\n"
        "       %(prog)s (RUN [-e DIR] | --path P) --follow [--jsonl]\n"
        "                           [--key ENV] [--expect-root DIGEST]"
    )
    target(progress, checkpoints=False)
    follow_option(
        progress,
        "stream progress through the ended line (run directory only). Use --jsonl"
        " for JSON output.",
    )
    item = add(
        "object",
        "read:_object",
        "save a stored object from a run to a file",
        parent=reads,
    )
    target(item, "DIGEST")
    item.add_argument(
        "-o",
        "--out",
        type=Path,
        required=True,
        metavar="FILE",
        help="the file to write",
    )
    lineage = add(
        "lineage",
        "read:_lineage",
        "trace a run back through the checkpoints it came from",
        parent=reads,
    )
    lineage.add_argument("run", type=run_id_argument, metavar="RUN")
    experiment_option(lineage)
    key_option(lineage, "opens encrypted sources; " + KEY_HELP)
    trajectory.add_argument(
        "--lineage",
        action="store_true",
        help="join the trajectory with its sources up to the derivation checkpoints."
        " Requires RUN. Incompatible with --follow.",
    )
    read.group_commands(reads, READ_GROUPS)


def _schema_commands(commands: Any, add: Add) -> None:
    """`schema` with its two subcommands."""
    del add
    schema = commands.add_parser(
        "schema",
        help="check schema documents and validate a value",
        description="Tools for authors of schemas and releases.",
    )
    actions = schema.add_subparsers(dest="action", required=True, metavar="ACTION")

    def action(name: str, handler: str, help_text: str) -> argparse.ArgumentParser:
        parser = actions.add_parser(name, help=help_text, description=help_text)
        parser.set_defaults(handler="schema:" + handler)
        parser.add_argument(
            "--json", action="store_true", help="write one JSON document"
        )
        return parser

    check = action(
        "check",
        "_check",
        "check schema documents or the schemas of a release: format, names, constraints,"
        " defaults, layout, ids, minor versions and vectors;"
        " print each digest",
    )
    check.add_argument(
        "documents",
        nargs="+",
        type=Path,
        metavar="SCHEMA",
        help="a schema document or a release directory (source or packed)",
    )
    validate = action(
        "validate",
        "_validate",
        "validate JSON values against a type of a schema in a release"
        " (defaults applied)",
    )
    validate.add_argument(
        "release",
        type=Path,
        metavar="RELEASE_DIR",
        help="the release directory (source or packed)",
    )
    validate.add_argument("schema_id", metavar="ID", help="the schema's id")
    validate.add_argument(
        "schema_version", metavar="VERSION", help="the schema's version, MAJOR.MINOR"
    )
    validate.add_argument("value", metavar="VALUE", help="the JSON file")
    validate.add_argument(
        "more",
        nargs="*",
        metavar="ID VERSION VALUE",
        help="further values, each with its schema",
    )
    validate.add_argument(
        "--type",
        metavar="NAME",
        help="the type to validate against (default: the root)",
    )


def _tool_commands(commands: Any, add: Add) -> None:
    """`release`, `component` and `protocol` with their subcommands."""
    release = commands.add_parser("release", help="pack or check a release")
    actions = release.add_subparsers(dest="action", required=True, metavar="ACTION")
    for name, handler, purpose in (
        ("pack", "_release_pack", "pack a release"),
        ("check", "_release_check", "verify a packed release"),
    ):
        action = actions.add_parser(name, help=purpose, description=purpose)
        action.set_defaults(handler="tool_commands:" + handler)
        action.add_argument("directory", type=Path, metavar="DIR")
        action.add_argument(
            "--json", action="store_true", help="write one JSON document"
        )
        if name != "check":
            action.add_argument("-o", "--out", type=Path, required=True, metavar="OUT")
        if name == "pack":
            action.add_argument(
                "--gzip",
                action="store_true",
                help="compress development bundles and data parts",
            )

    component_tools = commands.add_parser(
        "component",
        help="author and check component packages",
        description="Author and check component packages.",
    )
    component_actions = component_tools.add_subparsers(
        dest="component_action", required=True
    )
    creating = add(
        "init",
        "tool_commands:_component_init",
        "create a development directory for a component whose host program"
        " you write yourself: a manifest, bundle/ with a template host"
        " program, an example data entry and a scenario",
        parent=component_actions,
    )
    creating.add_argument("directory", type=Path, metavar="DIR")
    creating.add_argument(
        "--schemas",
        type=Path,
        metavar="RELEASE_DIR",
        help="the release source that receives the component's schemas (default: a"
        " new release DIR-schemas beside the component)",
    )
    creating.add_argument(
        "--release-name", metavar="NAME", help="the namespace of the new release source"
    )
    packing = add(
        "pack",
        "tool_commands:_component_pack",
        "make the package of a development directory: its manifest, bundle/ as"
        " bundle.tar, each data/<name>/ as data/<name>.tar, and its scenario with"
        " conformance-objects.tar",
        parent=component_actions,
    )
    packing.add_argument(
        "directory",
        type=Path,
        metavar="DIR",
        help="the development directory",
    )
    packing.add_argument(
        "-o",
        "--out",
        type=Path,
        required=True,
        metavar="OUT",
        help="the new or empty package directory, outside DIR",
    )
    packing.add_argument(
        "--gzip",
        action="store_true",
        help="write the bundle and the data parts compressed, as .tar.gz",
    )
    checking = add(
        "check",
        "tool_commands:_component",
        "check a component (a package or a development directory) or a scenario"
        " against the specification",
        parent=component_actions,
    )
    checking.add_argument(
        "target",
        nargs="?",
        type=Path,
        metavar="DIR|SCENARIO",
        help="a component package, a development directory, or a conformance scenario"
        " file (including a run-spec scenario)",
    )
    checking.add_argument(
        "--schemas",
        action="append",
        default=[],
        type=Path,
        metavar="DIR",
        help="a release whose schemas the check uses (repeatable); inside an"
        " experiment directory its schema pool is used as well",
    )
    checking.add_argument(
        "-e",
        "--experiment",
        type=Path,
        metavar="DIR",
        help="also use this experiment's schema pool (default: the pool of the nearest"
        " .awere above cwd, if any; the report names the schema sources used)",
    )
    checking.add_argument(
        "--subject",
        action="append",
        default=[],
        metavar="NAME",
        help="check this instance of a scenario's run spec (repeatable; default: all)",
    )
    checking.add_argument(
        "--check",
        action="append",
        default=[],
        choices=COMPONENT_CHECKS,
        help="run this check (repeatable; default: all; `--list` names them)",
    )
    checking.add_argument(
        "--work",
        type=Path,
        metavar="DIR",
        help="use DIR as the suite's experiment directory: its component pool and runs"
        " are written there and kept (default: a temporary directory, removed); an"
        " experiment's schema pool in DIR is left as it is",
    )
    checking.add_argument(
        "-s",
        "--seed",
        type=int,
        default=1,
        help="the run-wide seed, if options.seed is absent (default: 1)",
    )
    checking.add_argument(
        "--timeout", type=float, default=900.0, help="seconds per run (default: 900)"
    )
    checking.add_argument(
        "--restore-points",
        type=int,
        default=5,
        metavar="N",
        help="restore each instance from at most N of its call boundaries, spread"
        " evenly, always the first and the last (default: 5; at least 2)",
    )
    checking.add_argument(
        "--thorough",
        action="store_true",
        help="also run bound invariance with a middle bound for every call, besides"
        " the largest and the smallest",
    )
    checking.add_argument(
        "--credential",
        action="append",
        default=[],
        metavar="NEED=ENV",
        help="give the need a real value from the environment variable ENV (default: "
        "a synthetic value; the environment is never read otherwise)",
    )
    checking.add_argument(
        "--pin",
        action="append",
        default=[],
        metavar="ROUTE=ADDRESS:PORT",
        help="connect a live route to loopback for this check (repeatable; IPv6:"
        " ROUTE=[::1]:PORT)",
    )
    checking.add_argument(
        "--test-ca",
        type=Path,
        metavar="FILE",
        help="also trust the PEM certificates in FILE for this check's live runs",
    )
    checking.add_argument(
        "--isolation",
        choices=("debug", "L1", "L2", "L3", "L4"),
        default=None,
        metavar="LEVEL",
        help="run the components of the check at this isolation level: debug, L1, L2,"
        " L3 or L4 (default: debug for a component, and the run spec's own for a run-spec"
        " scenario). L2 runs a component with an image in a sandbox made from it; the"
        " requester and the stub instances of the check stay outside it",
    )
    checking.add_argument(
        "--backend",
        metavar="NAME",
        default=None,
        help="the sandbox backend to use instead of the first available one",
    )
    checking.add_argument(
        "--allow-environment-mismatch",
        action="store_true",
        help='run a component that declares an image at debug, tagged "environment'
        ' not as declared"',
    )
    checking.add_argument(
        "--verbose", action="store_true", help="show the passed checks too"
    )
    checking.add_argument(
        "--list", action="store_true", help="list the checks and exit"
    )

    protocol_tools = commands.add_parser(
        "protocol",
        help="check host protocol implementations",
        description="Check host protocol implementations.",
    )
    protocol_actions = protocol_tools.add_subparsers(
        dest="protocol_action", required=True
    )
    protocol = add(
        "check",
        "tool_commands:_protocol",
        "test a host implementation against host protocol 1.0",
        parent=protocol_actions,
    )
    protocol.add_argument(
        "--command",
        metavar="CMD",
        help="the host program (required); the suite appends the bootstrap file's path",
    )
    protocol.add_argument(
        "--bundle",
        type=Path,
        metavar="DIR",
        help="the code directory of the host implementation's probe component"
        " (required), given to the host as the bootstrap file's bundle",
    )
    protocol.add_argument(
        "--entry",
        default=PROBE_ENTRY,
        metavar="ENTRY",
        help="the probe component's entry, written into the bootstrap file (default"
        f" {PROBE_ENTRY}, the entry of spec/conformance/probe-manifest.json)",
    )
    protocol.add_argument(
        "--environment",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="a variable for the host (repeatable), such as PATH",
    )
    # Without the option, the suite's own vectors.
    protocol.add_argument(
        "--vectors",
        type=Path,
        metavar="DIR",
        help="read the protocol message, frame and snapshot vectors from DIR"
        " (default: the shipped vectors)",
    )
    protocol.add_argument(
        "--case",
        action="append",
        default=[],
        metavar="ID",
        help="run cases whose id contains ID",
    )
    protocol.add_argument("--jobs", type=int, default=4)
    protocol.add_argument(
        "--patience",
        type=float,
        default=1.0,
        help="multiply receive, call and exit grace waits (default: 1). The case"
        " limit is 240 seconds.",
    )
    protocol.add_argument("--verbose", action="store_true")
    protocol.add_argument("--list", action="store_true", help="list the cases and exit")


def _remove_commands(commands: Any, add: Add) -> None:
    purpose = "remove runs, run specs, change sets, components, data, schemas or images"
    remove = commands.add_parser(
        "remove",
        help=purpose,
        description="Remove items from an experiment or images from the shared image store."
        " Run and source removal previews the results and size unless given --confirm.",
    )
    kinds = remove.add_subparsers(dest="kind", required=True, metavar="KIND")
    for kind, help_text in (
        ("run", "remove local runs"),
        ("source", "remove imported copies of runs"),
        ("spec", "remove saved run specs"),
        ("change", "remove saved change sets"),
        ("component", "remove installed components"),
        ("schema", "remove schemas by ID@VERSION"),
        ("data", "remove data by name or digest"),
        ("image", "remove images from the store shared by all experiments"),
        ("views", "remove the stored views of local runs"),
    ):
        command = add(kind, "remove_commands:_remove", help_text, parent=kinds)
        experiment_option(command)
        command.set_defaults(kind=kind)
        command.add_argument("selectors", metavar="NAME", nargs="+")
        if kind in ("run", "source"):
            command.add_argument(
                "--confirm", action="store_true", help="delete the selected results"
            )
        if kind in ("run", "source", "component", "schema", "data", "image"):
            key_option(
                command,
                "opens encrypted sources when checking dependencies; " + KEY_HELP,
            )


def _containment_commands(commands: Any, add: Add) -> None:
    """`containment check`: sandbox and package probes (S9 9.16.1)."""
    containment = commands.add_parser(
        "containment",
        help="check a sandbox or a network package",
        description="check a sandbox or a network package without starting a run",
    )
    actions = containment.add_subparsers(dest="containment_action", required=True)
    checking = add(
        "check",
        "containment_commands:_check",
        "test how a sandbox isolates its contents, or check a network package",
        parent=actions,
    )
    experiment_option(
        checking,
        help_text="an experiment directory (the check needs no experiment state)",
    )
    mode = checking.add_mutually_exclusive_group()
    mode.add_argument(
        "--level",
        choices=("L1", "L2", "L3", "L4"),
        metavar="{L2}",
        default="L2",
        help="the isolation level to check (default: L2)",
    )
    mode.add_argument(
        "--network-package",
        type=Path,
        metavar="DIR",
        help="start the package in its L2 sandbox, wait until it is ready, and run its probes",
    )
    checking.add_argument(
        "--resource",
        metavar="NAME=VALUE",
        action="append",
        default=[],
        help="request cpu, gpu or memory_mib as in launch.resources. Repeat once per name. The default check requests no device. Cannot be used with --network-package.",
    )
    checking.add_argument(
        "--backend",
        metavar="NAME",
        help=f"the backend to check ({SANDBOX_BACKENDS}). Defaults to the first available backend.",
    )

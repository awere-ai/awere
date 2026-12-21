"""`main`: parse the command line, then import and run the chosen command's handler
(spec S11). The command table is in `parser`; the handlers are in the `*_commands`
modules, `read` and `schema`."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import os
import sys
from collections.abc import Sequence

from awere.base.refusal import Refused
from awere.cli.output import (
    EXIT_INTERNAL,
    EXIT_REFUSED,
    EXIT_SUCCESS,
    EXIT_USAGE,
    Handler,
    Mode,
    Output,
    UsageError,
)
from awere.cli.parser import build_parser
from awere.version import __version__


def _mode(options: argparse.Namespace) -> Mode:
    if getattr(options, "jsonl", False):
        return "jsonl"
    if getattr(options, "json", False):
        return "json"
    return "text"


def handler(name: str) -> Handler:
    """The handler `MODULE:FUNCTION` of the command table, imported now."""
    module, _, function = name.partition(":")
    return getattr(importlib.import_module(f"awere.cli.{module}"), function)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line; return the exit status (see `awere.cli`)."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == ["--version"]:
        print(f"awere {__version__}", flush=True)
        return EXIT_SUCCESS
    if arguments[:1] == ["__complete"]:
        from awere.cli.completion_commands import complete

        return complete(arguments[1:])
    parser = build_parser()
    try:
        options, extra = parser.parse_known_args(arguments)
        if extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        if getattr(options, "plan", False) and getattr(options, "jsonl", False):
            parser.error("--plan writes one document and cannot be used with --jsonl")
        # `options.command` is not the subcommand: `component check --command` and
        # `protocol check --command` reuse the name; a chosen leaf sets `handler`.
        chosen = hasattr(options, "handler")
        if not chosen and not options.version:
            parser.error("the following arguments are required: COMMAND")
        if options.version and chosen:
            parser.error("--version takes no command")
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else EXIT_USAGE
    if options.version:
        print(f"awere {__version__}", flush=True)
        return EXIT_SUCCESS
    out = Output(_mode(options))
    options.notify = out.notice
    try:
        run = handler(options.handler)
        from awere.base.progress import terminal_progress

        with contextlib.ExitStack() as reading:
            reading.enter_context(terminal_progress(sys.stderr, text=not out.json))
            if (limit := getattr(options, "max_size", None)) is not None:
                from awere.base.limits import max_decoded_bytes

                if limit < 1:
                    raise UsageError("--max-size BYTES requires a positive integer")
                reading.callback(max_decoded_bytes.reset, max_decoded_bytes.set(limit))
            options.reading = reading
            if options.handler == "experiment_commands:_list" or (
                hasattr(options, "run")
                and options.handler.startswith(("read:", "exchange_commands:_export"))
            ):
                from awere.cli.args import experiment_of
                from awere.experiment.directory import directory_lock

                reading.enter_context(
                    directory_lock(experiment_of(options).root, "shared")
                )
            if hasattr(options, "run"):
                from awere.cli.args import experiment_of, resolve_run

                options.run = resolve_run(
                    experiment_of(options), options.run, out.notice
                )
            return run(options, out)
    except BrokenPipeError:
        # The reader closed standard output (`| head`): stop quietly.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return EXIT_SUCCESS
    except Refused as refused:
        out.refused(refused)
        return EXIT_REFUSED
    except UsageError as error:
        out.error(out.stderr.failure(f"awere: error: {error}"))
        return EXIT_USAGE
    except Exception as error:
        out.error(
            out.stderr.failure(
                f"awere: internal error: {type(error).__name__}: {error}"
            )
        )
        return EXIT_INTERNAL

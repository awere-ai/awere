"""Commands for the named run specs and change sets of an experiment."""

from __future__ import annotations

import argparse
from typing import cast

from awere.cli.args import (
    experiment_of,
    key_value,
    resolve_run,
)
from awere.cli.output import (
    EXIT_SUCCESS,
    Output,
    UsageError,
    experiment_title,
    listing_text,
)
from awere.experiment import named
from awere.experiment.named import InputKind


def _add(options: argparse.Namespace, out: Output) -> int:
    if (options.file is None) == (options.from_run is None):
        raise UsageError("give either FILE or --from-run RUN")
    attempt = getattr(options, "attempt", None)
    if options.from_run is None and (options.key is not None or attempt is not None):
        raise UsageError("--key and --attempt require --from-run")
    kind = cast(InputKind, options.input_kind)
    experiment = experiment_of(options)
    name = options.name
    named.check_name(name)
    with experiment.lock("exclusive"):
        if options.from_run is None:
            data = named.read_file(options.file, kind)
        else:
            from awere.experiment.history import open_run

            key = key_value(options.key)
            source = resolve_run(experiment, options.from_run, out.notice)
            with open_run(experiment, source, key=key) as history:
                item = named.recorded(history, attempt=attempt, kind=kind)
            data = item.text.encode("utf-8")
        named.validate(kind, data)
        try:
            notice = named.save(experiment.root, kind, name, data)
        except OSError as error:
            named.unavailable(f"saving named document {name!r}", error)
    if notice is not None:
        out.notice(notice)
    _report(out, kind, [{"name": name, "digest": named.digest(data)}], f"saved {name}")
    return EXIT_SUCCESS


def _list(options: argparse.Namespace, out: Output) -> int:
    """`list specs` and `list changes`."""
    kind = cast(InputKind, options.input_kind)
    experiment = experiment_of(options)
    with experiment.lock("shared"):
        try:
            documents = named.listing(experiment.root, kind)
        except OSError as error:
            named.unavailable("listing named documents", error)
    rows = [("NAME", "DIGEST"), *((row["name"], row["digest"]) for row in documents)]
    title = experiment_title(experiment.path, experiment.name)
    _report(out, kind, documents, listing_text(title, rows, out.stdout))
    return EXIT_SUCCESS


def _show(options: argparse.Namespace, out: Output) -> int:
    kind = cast(InputKind, options.input_kind)
    experiment = experiment_of(options)
    with experiment.lock("shared"):
        data = named.read(experiment.root, kind, options.name)
    if out.json:
        try:
            original = data.decode("utf-8")
        except UnicodeDecodeError as error:
            named.unavailable(f"showing named document {options.name!r}", error)
        _report(
            out,
            kind,
            [{"name": options.name, "digest": named.digest(data), "text": original}],
            None,
        )
    else:
        out.raw(data)
    return EXIT_SUCCESS


def _report(
    out: Output, kind: InputKind, documents: list[dict[str, str]], text: str | None
) -> None:
    out.document("specs", {"kind": kind, "documents": documents}, text)

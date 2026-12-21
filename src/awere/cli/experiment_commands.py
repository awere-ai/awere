"""The `init` and `list` commands: an experiment directory and what it holds (spec S11)."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from typing import TYPE_CHECKING, Any

from awere.base.refusal import Refusal, Refused
from awere.cli.args import (
    experiment_of,
)
from awere.cli.output import (
    EXIT_SUCCESS,
    Output,
    UsageError,
    experiment_title,
    listing_text,
    short_digest,
    short_run,
)
from awere.experiment.directory import (
    Entry,
    Experiment,
)
from awere.experiment.ids import RUN_ID_PATTERN

if TYPE_CHECKING:
    from awere.runs.views import Summary


def _create(options: argparse.Namespace, out: Output) -> int:
    if options.experiment_export is not None:
        if options.name is not None or options.description is not None:
            raise UsageError("--from keeps the exported name and description")
        from awere.cli.exchange_commands import load_experiment_export

        return load_experiment_export(options, out)
    if options.trusted:
        raise UsageError("--trusted requires --from FILE")
    if options.key is not None:
        raise UsageError("--key requires --from FILE")
    if options.source_key is not None:
        raise UsageError("--source-key requires --from FILE")
    if options.max_size is not None:
        raise UsageError("--max-size requires --from FILE")
    if options.expect_root is not None:
        raise UsageError("--expect-root requires --from FILE")
    initialized = Experiment.create(
        options.directory,
        name=options.name,
        description=options.description,
        protect_data=options.protect_data,
    )
    kind = "repaired" if initialized.repaired else "created"
    out.document(
        "init",
        {
            "kind": kind,
            "path": str(initialized.path),
            "name": initialized.name,
            "description": initialized.description.get("description"),
        },
        f"{kind} the experiment directory {initialized.path}",
    )
    return EXIT_SUCCESS


def _entry_doc(entry: Entry) -> tuple[dict[str, Any], Summary | None]:
    """The entry's document and its summary (None when it cannot be read)."""
    found: dict[str, Any] = {
        "run_id": entry.run_id,
        "place": entry.place,
        "kind": entry.kind,
        "path": str(entry.path),
        "checkpoint": entry.checkpoint,
        "readable": True,
        "problem": None,
        "state": None,
        "end": None,
        "checkpoints": None,
        "origin": None,
    }
    from awere.runs.history import inspect

    try:
        summary = inspect(entry.path)
    except Refused as refused:
        found.update(readable=False, problem=refused.refusal.why)
        return found, None
    origin = summary.origin
    found.update(
        state=summary.state,
        end=None if summary.end is None else summary.end.condition,
        checkpoints=len(summary.checkpoints),
        origin=None
        if origin is None
        else {
            "source_run_id": origin.source_run_id,
            "source_checkpoint": origin.source_checkpoint,
        },
    )
    return found, summary


def _started(run_id: str) -> str:
    match = RUN_ID_PATTERN.fullmatch(run_id)
    if match is None:
        return "-"
    time = match["time"]
    return f"{time[:4]}-{time[4:6]}-{time[6:8]} {time[9:11]}:{time[11:13]}"


def _rows(
    entries: list[dict[str, Any]], summaries: list[Summary | None]
) -> list[tuple[str, ...]]:
    """The header, then one row per run: name, status, start, checkpoints, the source
    run and checkpoint of a derived run; imported sources are marked. A run whose name
    another run shares is shown by its full id, which is what a command needs then."""
    names = Counter(short_run(entry["run_id"]) for entry in entries)

    def selector(run: str) -> str:
        name = short_run(run)
        return name if names[name] == 1 else run

    checkpoints = {
        (entry["run_id"], info.content_digest): info.name
        for entry, summary in zip(entries, summaries, strict=True)
        if summary is not None
        for info in summary.checkpoints
    }
    rows = [("NAME", "STATUS", "STARTED", "CHECKPOINTS", "FROM")]
    for entry in entries:
        status = entry["state"] if entry["readable"] else "unreadable"
        if entry["place"] == "sources":
            status += " (imported)"
        origin = entry["origin"]
        source = "-"
        if origin is not None:
            run, digest = origin["source_run_id"], origin["source_checkpoint"]
            source = f"{selector(run)} {checkpoints.get((run, digest), short_digest(digest))}"
        count = entry["checkpoints"]
        rows.append(
            (
                selector(entry["run_id"]),
                status,
                _started(entry["run_id"]),
                "-" if count is None else str(count),
                source,
            )
        )
    return rows


def _list(options: argparse.Namespace, out: Output) -> int:
    experiment = experiment_of(options)
    found = experiment.renamed()
    gone = {directory for directory, _ in found}
    # A renamed directory is invalid, not a run named after the directory.
    read = (
        _entry_doc(entry) for entry in experiment.entries() if entry.path not in gone
    )
    entries = []
    summaries = []
    for doc, summary in read:
        entries.append(doc)
        if not out.json:
            summaries.append(summary)
    renamed = [
        {"directory": str(directory), "run_id": run_id} for directory, run_id in found
    ]
    body = {"experiment": str(experiment.path), "runs": entries, "renamed": renamed}
    if out.json:
        out.document("list", body, None)
        return EXIT_SUCCESS
    title = experiment_title(experiment.path, experiment.name)
    lines = [
        listing_text(
            title,
            _rows(entries, summaries),
            out.stdout,
            run_list=True,
        )
    ]
    lines += [
        f"  {out.stdout.dim(entry['run_id'])} is {out.stdout.failure('unreadable')}: {entry['problem']}"
        for entry in entries
        if not entry["readable"]
    ]
    lines += [
        f"  renamed: {item['directory']} holds run {out.stdout.dim(item['run_id'])}; rename it back"
        for item in renamed
    ]
    out.document("list", body, "\n".join(lines))
    return EXIT_SUCCESS


def _list_schemas(options: argparse.Namespace, out: Output) -> int:
    from awere.schemas.pool import SchemaPoolError, refusal_class

    experiment = experiment_of(options)
    try:
        with experiment.lock("shared"):
            entries = experiment.schema_pool.entries()
    except SchemaPoolError as error:
        klass = refusal_class(error.code)
        raise Refused(
            Refusal(
                error.code,
                f"listing the schema pool of {experiment.path}",
                error.why,
                error.fix,
                klass,
            )
        ) from None
    schemas = [
        {"id": entry.id, "version": entry.version, "digest": entry.digest}
        for entry in entries
    ]
    rows = [("ID", "VERSION", "DIGEST")]
    rows += [(entry.id, entry.version, entry.digest) for entry in entries]
    out.document(
        "schemas",
        {"experiment": str(experiment.path), "schemas": schemas},
        listing_text(
            experiment_title(experiment.path, experiment.name), rows, out.stdout
        ),
    )
    return EXIT_SUCCESS


def _show_schema(options: argparse.Namespace, out: Output) -> int:
    from awere.schemas.pool import SchemaPoolError, schema_refusal

    experiment = experiment_of(options)
    selector = options.schema_selector
    try:
        with experiment.lock("shared"):
            entry, document = experiment.schema_pool.select(selector)
    except SchemaPoolError as error:
        raise Refused(
            schema_refusal(
                error.code, f"showing schema {selector}", error.why, error.fix
            )
        ) from None
    if out.json:
        out.document(
            "schema-document", {"digest": entry.digest, "document": document}, None
        )
    else:
        text = json.dumps(document, ensure_ascii=False, indent=2)
        out.raw(f"{text}\n".encode())
    return EXIT_SUCCESS


def _component_rows(entries: list[dict[str, Any]]) -> list[tuple[str, ...]]:
    """Show one row per installed component name or unnamed package."""
    return [
        ("COMPONENT", "VERSION", "STATE", "DIGEST"),
        *(
            (
                entry.get("name", "-"),
                entry.get("version", "-"),
                entry["state"],
                short_digest(entry["digest"]),
            )
            for entry in entries
        ),
    ]


def _data_rows(entries: list[dict[str, Any]]) -> list[tuple[str, ...]]:
    """The header, then one row per data tree: its names, state and digest."""
    return [
        ("NAME", "STATE", "DIGEST"),
        *((", ".join(e["names"]) or "-", e["state"], e["digest"]) for e in entries),
    ]


def _list_pool(options: argparse.Namespace, out: Output) -> int:
    from awere.experiment.pools import list_pool

    experiment = experiment_of(options)
    entries = list_pool(experiment, options.view)
    rows = (_component_rows if options.view == "components" else _data_rows)(entries)
    out.document(
        options.view,
        {"experiment": str(experiment.path), "entries": entries},
        listing_text(
            experiment_title(experiment.path, experiment.name), rows, out.stdout
        ),
    )
    return EXIT_SUCCESS

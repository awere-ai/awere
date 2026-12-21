"""The commands that move runs and packages in and out of an experiment: `install`, `import`,
`export` and `gc` (spec S11)."""

from __future__ import annotations

import argparse
import contextlib
import shlex
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import awere.runs as runs
from awere.base.refusal import Notice, Refused
from awere.cli._colour import Colour
from awere.cli.args import (
    experiment_of,
    key_value,
    resolve_run,
)
from awere.cli.output import (
    EXIT_SUCCESS,
    Output,
)
from awere.experiment import exchange, operations
from awere.experiment.directory import Experiment
from awere.schemas.documents import name_display


def _import(options: argparse.Namespace, out: Output) -> int:
    experiment = experiment_of(options)
    imported = experiment.import_path(
        options.path, key=key_value(options.key), expect_root=options.expect_root
    )
    verb = "imported" if imported.added else "already present"
    run_id = imported.run_id
    run = out.stdout.dim(run_id) if run_id is not None else "None"
    out.document(
        "import",
        {
            "kind": imported.kind,
            "path": str(imported.path),
            "added": imported.added,
            "run_id": imported.run_id,
            "digest": imported.digest,
            "note": imported.note,
        },
        f"{verb}: {imported.kind} of run {run}\n  in {imported.path}"
        + ("" if imported.note is None else f"\n  {imported.note}"),
    )
    return EXIT_SUCCESS


def _export_document(exported: runs.Exported, run_id: str) -> dict[str, Any]:
    return {
        "kind": exported.kind,
        "path": str(exported.path),
        "content_root": exported.content_root,
        "run_id": run_id,
        "checkpoint": exported.checkpoint,
    }


def _export_text(exported: runs.Exported, run_id: str, colour: Colour) -> str:
    return (
        f"wrote {exported.kind} export {exported.path}\n"
        f"  content root: {colour.dim(exported.content_root)}\n  run: {colour.dim(run_id)}"
        + (
            ""
            if exported.checkpoint is None
            else f"\n  checkpoint: {exported.checkpoint}"
        )
    )


def _exported(out: Output, exported: runs.Exported, run_id: str) -> int:
    out.document(
        "export",
        _export_document(exported, run_id),
        _export_text(exported, run_id, out.stdout),
    )
    return EXIT_SUCCESS


WEAKER_SETTING_APPLIED = "weaker_setting_applied"


@contextlib.contextmanager
def weaker_settings(out: Output) -> Iterator[None]:
    """Report the weaker setting an unencrypted export applies (a `UserWarning` of
    the export) as a line, not as a Python warning with a source line."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield
    for item in caught:
        if issubclass(item.category, UserWarning):
            if out.json:  # the invocation notice of S11 11.2 item 8
                out.notice(Notice(WEAKER_SETTING_APPLIED, str(item.message)))
            else:
                out.error(f"awere: warning: {item.message}")
        else:
            warnings.warn_explicit(
                item.message, item.category, item.filename, item.lineno
            )


def _export_run(options: argparse.Namespace, out: Output) -> int:
    experiment = experiment_of(options)
    arguments = {
        "key": key_value(options.key),
        "allow_unencrypted": options.allow_unencrypted,
        "views": options.views,
    }
    if options.with_source:
        return _export_with_source(experiment, options, out, arguments)
    with weaker_settings(out):
        exported = operations.export_run(
            experiment, options.run, options.out, **arguments
        )
    status = _exported(out, exported, options.run)
    _lineage_hint(out, experiment, options, exported.path, arguments["key"])
    return status


def _export_with_source(
    experiment: Experiment,
    options: argparse.Namespace,
    out: Output,
    arguments: dict[str, Any],
) -> int:
    with weaker_settings(out):
        written, left_out = operations.export_with_sources(
            experiment, options.run, options.out, **arguments
        )
    for source in left_out:
        out.notice(
            Notice(
                SOURCE_NOT_EXPORTED,
                f"{_name(experiment, source)} is not a run of this experiment, so its"
                " export was not written",
                (source,),
            )
        )
    (run_id, exported), sources = written[0], written[1:]
    document = _export_document(exported, run_id)
    document["sources"] = [
        {"run_id": source, "path": str(e.path), "content_root": e.content_root}
        for source, e in sources
    ]
    out.document(
        "export",
        document,
        "\n".join(_export_text(e, source, out.stdout) for source, e in written),
    )
    return EXIT_SUCCESS


LINEAGE_SOURCE_NEEDED = "lineage_source_needed"
SOURCE_NOT_EXPORTED = "source_not_exported"


def _name(experiment: Experiment, run_id: str) -> str:
    """The run's name, or its full id when the name selects no run or another one."""
    name = operations.run_name(run_id)
    try:
        return name if resolve_run(experiment, name) == run_id else run_id
    except Refused:
        return run_id


def _lineage_hint(
    out: Output,
    experiment: Experiment,
    options: argparse.Namespace,
    path: Path,
    key: str | None,
) -> None:
    """The notice that a derived run's export alone does not give its lineage: the
    source run's export is needed beside it (S11 11.3.3, with stderr transport
    in S11 11.2 item 8)."""
    with operations.open_run(experiment, options.run) as history:
        origin, run_id = history.origin, history.run_id
        if origin is None:
            return
        source = origin.source_run_id
        try:
            parent = history.lineage(
                locate=lambda run, cut: (
                    experiment.locate(run, cut) if run == source else ()
                ),
                key=key,
            )[0].source
        except Refused:
            parent = None
    name, source_name = _name(experiment, run_id), _name(experiment, source)
    message = f"{name} branches off from {source_name}"
    details: list[str] = []
    key_args = ["--key", options.key] if options.key is not None else []
    source_path = path.parent / f"{operations.run_name(source)}.awere-run"
    source_export: Path | None = None
    if (
        parent is not None
        and parent.is_dir()
        and source_path != path
        and not source_path.exists()
        and not source_path.is_symlink()
    ):
        source_export = source_path
        command = [
            "awere",
            "export",
            "run",
            source,
            "-e",
            str(experiment.path),
            "-o",
            str(source_export),
            *key_args,
        ]
        if options.allow_unencrypted:
            command.append("--allow-unencrypted")
        details.extend(
            ("export the local source, then verify the branch", shlex.join(command))
        )
    elif parent is not None and parent.suffix == ".awere-run":
        details.append("supply the existing source export separately")
        source_export = parent
    else:
        details.append(f"supply a run export of {source_name} separately with --source")
    if source_export is not None:
        command = ["awere-verify", "--source", str(source_export), *key_args]
        details.append(shlex.join([*command, "--", str(path)]))
    out.notice(Notice(LINEAGE_SOURCE_NEEDED, message, (source,)), *details)


def _export_checkpoint(options: argparse.Namespace, out: Output) -> int:
    with weaker_settings(out):
        exported = operations.export_checkpoint(
            experiment_of(options),
            options.run,
            options.checkpoint,
            options.out,
            key=key_value(options.key),
            source_key=key_value(options.source_key, "--source-key"),
            allow_unencrypted=options.allow_unencrypted,
        )
    return _exported(out, exported, options.run)


def _export_directory(options: argparse.Namespace, out: Output) -> int:
    tree, report = operations.export_directory(
        experiment_of(options),
        options.run,
        options.instance,
        options.path,
        options.out,
        key=key_value(options.key),
    )
    out.document(
        "export",
        {
            "kind": "output_directory",
            "path": str(options.out),
            "content_root": tree,
            "run_id": options.run,
            "instance": options.instance,
            "directory": options.path,
            "files": report.files,
            "directories": report.directories,
            "bytes": report.bytes,
            "tar": report.tar,
            "omitted": [dict(item) for item in report.omitted],
        },
        f"wrote output directory {options.path} of {options.instance} to {options.out}"
        f"\n  tree: {out.stdout.dim(tree)}\n  tar: {out.stdout.dim(report.tar)}"
        f"\n  {report.files} files, {report.directories} directories, {report.bytes} bytes"
        + "".join(
            f"\n  left out: {item['kind']} {item['path']}"
            + (f" -> {name_display(item['target'])}" if "target" in item else "")
            for item in report.omitted
        ),
    )
    return EXIT_SUCCESS


def _export_experiment(options: argparse.Namespace, out: Output) -> int:
    with weaker_settings(out):
        exported = exchange.export_experiment(
            experiment_of(options),
            options.out,
            attach=options.attach,
            key=key_value(options.key),
            source_key=key_value(options.source_key, "--source-key"),
            data=options.data,
            complete=options.complete,
            accept_carriers=options.accept_carriers,
            allow_unencrypted=options.allow_unencrypted,
        )
    for notice in exported.notices:
        out.notice(notice)
    portability = []
    for doc in exported.portability:
        portability.append(f"  {doc['path']}")
        for ref in cast("list[dict[str, object]]", doc["references"]):
            status = "portable" if ref["portable"] else "unavailable"
            portability.append(f"    {ref['pointer']}  {status}")
    out.document(
        "export",
        {
            "kind": "experiment_export",
            "path": str(exported.path),
            "content_root": exported.content_root,
            "runs": list(exported.runs),
            "packages": list(exported.packages),
            "schemas": [_schema_entry(item) for item in exported.schemas],
            "sources": list(exported.sources),
            "attachments": list(exported.attachments),
            "inventory": exported.inventory,
            "portability": exported.portability,
        },
        f"wrote experiment export {exported.path}\n  content root: "
        f"{out.stdout.dim(exported.content_root)}\n  {len(exported.runs)} runs, "
        f"{len(exported.packages)} packages, {len(exported.schemas)} schemas, "
        f"{len(exported.sources)} sources, "
        f"{len(exported.attachments)} attachments"
        + ("\n" + "\n".join(portability) if portability else ""),
    )
    return EXIT_SUCCESS


def _schema_entry(item: exchange.SchemaItem) -> dict[str, str]:
    """A schema of a pool as every CLI document gives it (`SchemaEntry`)."""
    return {"id": item.id, "version": item.version, "digest": item.digest}


def load_experiment_export(options: argparse.Namespace, out: Output) -> int:
    loaded = exchange.load_experiment(
        options.experiment_export,
        options.directory,
        trusted=options.trusted,
        key=key_value(options.key),
        expect_root=options.expect_root,
        protect_data=options.protect_data,
        source_key=key_value(options.source_key, "--source-key"),
    )
    out.document(
        "init",
        {
            "kind": "loaded",
            "path": str(loaded.path),
            "content_root": loaded.content_root,
            "name": loaded.name,
            "runs": list(loaded.runs),
            "packages": list(loaded.packages),
            "schemas": [_schema_entry(item) for item in loaded.schemas],
            "sources": list(loaded.sources),
            "attachments": list(loaded.attachments),
        },
        f"loaded the experiment into {loaded.path}\n  content root: "
        f"{out.stdout.dim(loaded.content_root)}\n  {len(loaded.runs)} runs, "
        f"{len(loaded.packages)} packages, {len(loaded.schemas)} schemas, "
        f"{len(loaded.sources)} sources"
        + (
            f"\n  {len(loaded.attachments)} attachments stay in {options.experiment_export}"
            if loaded.attachments
            else ""
        ),
    )
    return EXIT_SUCCESS


def _gc(options: argparse.Namespace, out: Output) -> int:
    experiment = experiment_of(options)
    if options.reconcile_journal:
        recovery = operations.reconcile_journal(experiment)
        actions = ["no install journal is present"]
        if recovery.journal == "prepared":
            actions = [
                f"rolled back the prepared install ({recovery.rolled_back_entries} pool entries removed)"
            ]
        elif recovery.journal == "committed":
            actions = ["finished the committed install"]
        if recovery.next_index is not None:
            actions.append(f"{recovery.next_index} index.next.json")
        actions.append(
            f"removed {recovery.abandoned_entries} abandoned staging entries"
        )
        out.document(
            "gc",
            {
                "deleted": False,
                "objects": 0,
                "view_files": 0,
                "bytes": 0,
                "runs": [],
                "packages": [],
                "data": [],
                "kept": [],
                "reconciled": recovery.journal is not None,
                "recovery": {
                    "journal": recovery.journal or "absent",
                    "rolled_back_entries": recovery.rolled_back_entries,
                    "next_index": recovery.next_index or "unchanged",
                    "abandoned_entries": recovery.abandoned_entries,
                },
            },
            "\n".join(actions),
        )
        return EXIT_SUCCESS
    report = operations.gc(experiment, confirm=options.confirm)
    if report.deleted:
        verdict = "deleted"
    elif (report.objects or report.packages or report.data) and not options.confirm:
        verdict = "nothing deleted. Run with --confirm to delete them"
    else:
        verdict = "nothing to delete"
    lines = [
        f"{report.objects} unreferenced objects ({report.bytes} bytes),"
        f" {len(report.packages)} unused packages, {len(report.data)} unused data trees: {verdict}"
    ]
    lines += [f"  kept: {why}" for why in report.kept]
    out.document(
        "gc",
        {
            "deleted": report.deleted,
            "objects": report.objects,
            "view_files": 0,
            "bytes": report.bytes,
            "runs": [
                {
                    "run_id": item.run_id,
                    "objects": item.objects,
                    "view_files": item.view_files,
                    "bytes": item.bytes,
                }
                for item in report.runs
            ],
            "packages": list(report.packages),
            "data": list(report.data),
            "kept": list(report.kept),
        },
        "\n".join(lines),
    )
    return EXIT_SUCCESS

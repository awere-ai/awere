"""What the command line prints: exit codes, documents, refusals and text.

Without `--json` or `--jsonl` the output is for people: text on standard output,
refusals and errors on standard error. With `--json` a command writes one JSON
document to standard output; with `--jsonl` it writes a stream of JSON lines, one
document each. Every document has a `format` (`awere.cli.<name>`) and a `version`
(spec S11); a refusal is the document `awere.cli.refusal`. Large object bytes go to
files, never to standard output.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import shlex
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import fields, is_dataclass, replace
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Literal, cast

from awere.base.refusal import Notice, Refusal, Refused
from awere.base.refusing import SchemaPackageRefusal
from awere.base.terminal import visible_controls
from awere.cli._colour import Colour
from awere.experiment.ids import RUN_ID_PATTERN

if TYPE_CHECKING:
    import awere.runs as runs

EXIT_SUCCESS = 0
EXIT_FAILED = 1
"""The run failed, stopped or held; or a conformance check failed."""
EXIT_REFUSED = 2
EXIT_USAGE = 64
EXIT_INTERNAL = 70
EXIT_INTERRUPTED = 130

DOCUMENT_PREFIX = "awere.cli."
DOCUMENT_VERSION = 1


type Mode = Literal["text", "json", "jsonl"]


class UsageError(Exception):
    """The command line is wrong in a way the parser cannot see."""


type Handler = Callable[[argparse.Namespace, Output], int]
"""A command's handler: the parsed options and the output, returning the exit status."""


_JSON_SCALARS = frozenset({str, int, float, bool, type(None)})


def plain(value: object) -> Any:
    """`value` as plain JSON data: mappings, sequences and dataclasses unfolded."""
    # A journal has millions of these values, nearly all of them exact JSON types.
    kind = type(value)
    if kind in _JSON_SCALARS:
        return value
    if kind is list:
        return [plain(item) for item in cast(list[object], value)]
    if kind is dict or isinstance(value, Mapping):
        return {
            str(key): plain(item)
            for key, item in cast(Mapping[object, object], value).items()
        }
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Fraction):
        return str(value)
    if isinstance(value, Sequence) and not isinstance(value, bytes):
        return [plain(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: plain(getattr(value, f.name))
            for f in fields(value)
            if f.name != "record"
        }
    return str(value)


VERBATIM = frozenset(
    {
        "completeness",
        "component_diagnosis",
        "counts",
        "cut",
        "data",
        "document",
        "end",
        "engineering",
        "excluded",
        "lock",
        "changes",
        "origin",
        "payload",
        "reason",
        "record",
        "recording",
        "refusal",
        "refusals",
        "report",
        "start",
        "state",
        "notices",
        "warnings",
    }
)
"""Members whose value is a record, a stored document or another format's value: they
are written as they are, `null` members included (S11 11.4 item 2)."""


# Map keys are user names, even when they spell a record field.
_MAPS = frozenset(
    {
        "nodes",
        "directories",
        "refused",
        "failures",
        "logs",
        "inventory",
        "components",
        "entries",
        "runs",
        "instances",
        "reference",
        "routes",
    }
)


def absent_left_out(value: Any, *, named: bool = False) -> Any:
    """`value` with every member whose value is null left out of the mappings that
    the command line builds; the values of `VERBATIM` members are kept as they are."""
    if isinstance(value, dict):
        return {
            key: item
            if not named and key in VERBATIM
            else absent_left_out(item, named=not named and key in _MAPS)
            for key, item in value.items()
            if item is not None or (not named and key == "data")
        }
    if isinstance(value, list):
        return [absent_left_out(item) for item in value]
    return value


def document(name: str, body: Mapping[str, object]) -> dict[str, Any]:
    """The document `awere.cli.<name>` with `body`'s members; a member without a value
    is left out."""
    return {
        "format": DOCUMENT_PREFIX + name,
        "version": DOCUMENT_VERSION,
        **absent_left_out(plain(body)),
    }


class _OutputColour(Colour):
    """Mark styling supplied by the renderer until the terminal write."""

    def __init__(self, enabled: bool = False) -> None:
        super().__init__(enabled)
        self._marker = f"awere-sgr-{secrets.token_hex(16)}-" if enabled else ""

    def style(self, text: str, sgr: int) -> str:
        if self.enabled and text:
            return f"{self._marker}{sgr}m{visible_controls(text)}{self._marker}0m"
        return text

    def render(self, text: str) -> str:
        escaped = visible_controls(text, multiline=True)
        if self.enabled:
            return re.sub(
                self._marker + r"([0-9]+)m", lambda match: f"\x1b[{match[1]}m", escaped
            )
        return escaped


class Output:
    """Writes documents and refusals as text, one JSON document, or JSON lines."""

    def __init__(self, mode: Mode) -> None:

        self.mode = mode
        self.stdout = _OutputColour(
            Colour.for_stream(sys.stdout, text=mode == "text").enabled
        )
        self.stderr = _OutputColour(
            Colour.for_stream(sys.stderr, text=mode == "text").enabled
        )

    @property
    def json(self) -> bool:
        """Whether the output is JSON (one document or lines)."""
        return self.mode != "text"

    def _write(self, value: Mapping[str, object]) -> None:
        print(
            json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ),
            flush=True,
        )

    def document(self, name: str, body: Mapping[str, object], text: str | None) -> None:
        """The command's document (`--json`, `--jsonl`), or its text."""
        if self.json:
            self._write(document(name, body))
        elif text is not None:
            print(self.stdout.render(text), flush=True)

    def table_document(
        self, name: str, body: Mapping[str, object], rows: Iterable[Sequence[str]]
    ) -> None:
        """Write a document or its tab-separated listing, escaping each field."""
        if self.json:
            self.document(name, body, None)
        else:
            text = "\n".join("\t".join(map(visible_controls, row)) for row in rows)
            print(text, flush=True)

    def verbatim(self, body: Mapping[str, object], text: str | None) -> None:
        """A document that is not an `awere.cli` one (the containment report), written
        as it is with `--json` or `--jsonl`."""
        if self.json:
            self._write(body)
        elif text is not None:
            print(self.stdout.render(text), flush=True)

    def line(self, name: str, body: Mapping[str, object], text: str | None) -> None:
        """One line of a stream: written with `--jsonl` only (and as text without
        JSON); `--json` keeps standard output for the final document."""
        if self.mode == "jsonl":
            self._write(document(name, body))
        elif self.mode == "text" and text is not None:
            print(self.stdout.render(text), flush=True)

    def text(self, text: str) -> None:
        """Text for people only."""
        if self.mode == "text":
            print(self.stdout.render(text), flush=True)

    def raw(self, data: bytes) -> None:
        """Write UTF-8 text without adding a newline."""
        if not self.json:
            # A raw document preserves its original CRLF record delimiters.
            text = data.decode("utf-8", "backslashreplace")
            data = "\r\n".join(map(self.stdout.render, text.split("\r\n"))).encode()
        stream = getattr(sys.stdout, "buffer", None)
        if stream is None:
            sys.stdout.write(data.decode("utf-8"))
            sys.stdout.flush()
        else:
            stream.write(data)
            stream.flush()

    def error(self, text: str) -> None:
        print(self.stderr.render(text), file=sys.stderr, flush=True)

    def notice(self, notice: Notice, *details: str) -> None:
        """A notice about the invocation, on standard error: text, or the document
        `awere.cli.notice` with `--json` and `--jsonl`. Standard output keeps the
        command's own document unchanged. Each detail is a separate line."""
        lines = (notice.message, *details)
        if self.json:
            body = notice.to_document()
            body["message"] = "\n".join(lines)
            text = json.dumps(
                document("notice", {"notices": [body]}),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            print(text, file=sys.stderr, flush=True)
        else:
            text = "\n  ".join(map(visible_controls, lines))
            self.error(self.stderr.status("note:") + " " + text)

    def refused(self, refused: Refused) -> None:
        if self.json:
            self._write(
                document(
                    "refusal",
                    {"refusals": [r.to_document() for r in refused.refusals]},
                )
            )
            return
        packages: dict[str, list[str]] = {}
        first = refused.refusal
        shared_fix = len(refused.refusals) > 1 and all(
            r.stopped == first.stopped
            and r.fix == first.fix
            and not isinstance(r, SchemaPackageRefusal)
            for r in refused.refusals
        )
        for refusal in refused.refusals:
            if isinstance(refusal, SchemaPackageRefusal):
                packages.setdefault(refusal.package_directory, []).append(
                    refusal.stopped.removeprefix("schema ")
                )
        for refusal in refused.refusals:
            if isinstance(refusal, SchemaPackageRefusal):
                package = refusal.package_directory
                schemas = packages.pop(package, None)
                if schemas is None:
                    continue
                refusal = replace(
                    refusal,
                    stopped=f"resolving schemas from {package}",
                    why=f"these schemas are missing from the schema pool: {', '.join(schemas)}",
                    fix=f"install the release: `awere install {shlex.quote(package)}`",
                )
            lines = [
                f"{self.stderr.status('refused')} [{refusal.refusal_class.value}] {visible_controls(refusal.code)}",
                f"  stopped: {visible_controls(refusal.stopped)}",
                f"  why: {visible_controls(refusal.why)}",
            ]
            if not shared_fix:
                lines.append(
                    "  " + self.stderr.bold(f"fix: {visible_controls(refusal.fix)}")
                )
            if refusal.pointer is not None:
                lines.append(f"  pointer: {visible_controls(refusal.pointer or '/')}")
            self.error("\n".join(lines))
        if shared_fix:
            self.error("  " + self.stderr.bold(f"fix: {visible_controls(first.fix)}"))


def refusal_text(refusal: Refusal) -> str:
    """A refusal in one line, for the report of a console command."""
    return visible_controls(
        f"{refusal.code}: stopped: {refusal.stopped}; why: {refusal.why}; fix: {refusal.fix}"
    )


# Documents -----------------------------------------------------------------------


def position_doc(position: runs.Position | None) -> list[int] | None:
    return None if position is None else [position.t_ticks, position.microstep]


def hold_doc(hold: runs.Hold | None) -> dict[str, object] | None:
    if hold is None:
        return None
    return {
        "kind": hold.kind,
        "resumable": hold.resumable,
        "instance": hold.instance,
        "failure": hold.failure,
        "reason": hold.reason.to_document(),
        "log": list(hold.log),
        "timeout": hold.timeout,
    }


def compact_end_doc(end: runs.EndRecord | None) -> dict[str, object] | None:
    if end is None:
        return None
    return {
        "condition": end.condition,
        "position": position_doc(end.position),
        "ends": [e.to_json() for e in end.ends],
    }


def checkpoint_doc(info: runs.CheckpointInfo) -> dict[str, object]:
    return {
        "name": info.name,
        "content_digest": info.content_digest,
        "kind": info.kind,
        "attempt": info.attempt,
        "sequence": info.sequence,
        "cut": plain(info.cut),
    }


def attempt_doc(attempt: runs.AttemptInfo) -> dict[str, object]:
    return {
        "id": attempt.id,
        "number": attempt.number,
        "state": attempt.state,
        "start": plain(attempt.start),
        "end": compact_end_doc(attempt.end),
        "hold": hold_doc(attempt.hold),
        "tags": list(attempt.tags),
        "engineering": plain(attempt.engineering),
        "framework_version": attempt.framework_version,
        "framework_digest": attempt.framework_digest,
        "hosts": [plain(host) for host in attempt.hosts],
        "outputs": [plain(output) for output in attempt.outputs],
    }


def origin_doc(origin: runs.Origin | None) -> dict[str, object] | None:
    """The origin record of a derived run, as recorded (`awere.origin`)."""
    return None if origin is None else plain(origin.to_document())


def summary_doc(summary: runs.Summary) -> dict[str, object]:
    return {
        "kind": summary.kind,
        "run_id": summary.run_id,
        "lock_digest": summary.lock_digest,
        "state": summary.state,
        "end": compact_end_doc(summary.end),
        "holds": [hold_doc(h) for h in summary.holds],
        "attempts": [attempt_doc(a) for a in summary.attempts],
        "checkpoints": [checkpoint_doc(c) for c in summary.checkpoints],
        "tags": list(summary.tags),
        "origin": origin_doc(summary.origin),
        "protect_data": summary.protect_data,
        "content_root": summary.content_root,
        "source_export_root": summary.source_export_root,
        "framework_version": summary.framework_version,
        "framework_digest": summary.framework_digest,
        "rerun_of": plain(summary.rerun_of),
        "completeness": plain(summary.completeness),
        "warnings": None if summary.warnings is None else plain(summary.warnings),
        "counts": plain(summary.counts),
        "notices": [plain(notice) for notice in summary.notices],
        "failed_calls": plain(summary.failed_calls),
    }


def entry_doc(entry_id: str, entry: runs.Entry | None) -> dict[str, object]:
    """One snapshot entry of the listing: its id, and its kind, media type, size
    and digest."""
    if entry is None:
        return {"id": entry_id}
    return {
        "id": entry_id,
        "kind": entry.kind,
        "media_type": entry.media_type,
        "size": entry.size,
        "digest": entry.digest,
    }


def view_doc(view: runs.CheckpointView) -> dict[str, object]:
    def entries(name: str, capture: runs.Capture) -> dict[str, object]:
        found = view.snapshot(name) if capture.entries else {}
        return {
            key: entry_doc(entry_id, found.get(key))
            for key, entry_id in sorted(capture.entries.items())
        }

    return {
        "checkpoint": checkpoint_doc(view.info),
        "lock_digest": view.lock_digest,
        "state": plain(view.state),
        "components": {
            name: {
                "kind": capture.kind,
                "snapshot_digest": capture.snapshot_digest,
                "entries": entries(name, capture),
                "directories": {
                    path: {"digest": digest, "nodes": view.directory(name, path)}
                    for path, digest in sorted(capture.directories.items())
                },
            }
            for name, capture in sorted(view.components.items())
        },
        "recording": plain(view.recording),
        "excluded": plain(view.excluded),
    }


def failure_doc(failure: runs.Failure) -> dict[str, object]:
    """A failure as the record of S5 5.12 (`Failure` in `awere.cli`): its names, and no
    member without a value."""
    document: dict[str, object] = {
        "class": failure.failure_class,
        "finder": failure.finder,
        "message": failure.message,
    }
    document["conditions"] = plain(failure.conditions)
    if failure.code is not None:
        document["code"] = failure.code
    if failure.call is not None:
        call = {"kind": failure.call}
        if failure.execution is not None:
            call["execution"] = failure.execution
        document["call"] = call
    if failure.diagnosis is not None:
        document["component_diagnosis"] = failure.diagnosis
    if failure.detail is not None:
        document["detail"] = failure.detail
    return document


LOG_TAIL_LINES = 20
"""Lines of a failed host's standard error that the report shows (S5 5.2.1 item 5)."""


def log_tail(result: runs.RunResult, name: str) -> tuple[int | None, list[str]] | None:
    """The exit status and the last lines of standard error of the failed host of
    `name`, or None if it left no log. The attempt directory is wiped once the logs
    are collected, so this is the only place a CLI operator can see them.

    A hold on `name` names the failed host's stored log (exit status not shown);
    a later host of it, such as a catch-up after a failure-boundary checkpoint,
    is not the one that failed. Otherwise the failed host is the latest.
    """
    hold = result.hold
    if hold is not None and hold.instance == name and hold.log:
        return None, list(hold.log)[-LOG_TAIL_LINES:]
    logs = result.logs.get(name)
    if not logs:
        return None
    last = logs[-1]
    lines = last.stderr.splitlines()
    return last.exit_status, lines[-LOG_TAIL_LINES:]


def result_doc(run_id: str, result: runs.RunResult) -> dict[str, object]:
    batches, outputs = result.counts()
    return {
        "run_id": run_id,
        "state": result.state,
        "path": None if result.root is None else str(result.root),
        "lock_digest": result.lock.digest,
        "end": None if result.end is None else result.end.to_json(),
        "hold": hold_doc(result.hold),
        "failures": {n: failure_doc(f) for n, f in sorted(result.failures.items())},
        "logs": {
            name: {"exit_status": tail[0], "stderr_tail": tail[1]}
            for name in sorted(result.failures)
            if (tail := log_tail(result, name)) is not None
        },
        "counts": {
            "batches": batches,
            "outputs": outputs,
            "evidence": len(result.evidence),
        },
        "notices": [n.to_document() for n in result.notices],
    }


# Text ------------------------------------------------------------------------------


def _named_network(code: object, diagnosis: object) -> object:
    if code == "network_condition" and isinstance(diagnosis, Mapping):
        return diagnosis.get("network")
    return None


def _condition_lines(
    conditions: Sequence[Mapping[str, object]], named_network: object = None
) -> list[str]:
    return [
        f"    AWERE condition: {c['code']}; network {c['network']}; route {c['route']}"
        + (
            " ← named by the failure"
            if named_network is not None and c["network"] == named_network
            else ""
        )
        for c in conditions
    ]


def hold_text(hold: runs.Hold) -> str:
    where = "" if hold.instance is None else f" on {hold.instance}"
    cause = "" if hold.failure is None else f" ({hold.failure})"
    return visible_controls(
        f"held{where}{cause}: {hold.reason.why}; fix: {hold.reason.fix}"
        + ("" if hold.resumable else " [not resumable]")
    )


def short_run(run_id: str) -> str:
    """Prefer a name, retaining an unnamed id so it can be used as a selector."""
    match = RUN_ID_PATTERN.fullmatch(run_id)
    return match["name"] if match and match["name"] else run_id


def short_digest(value: str) -> str:
    return value[: len("sha256:") + 12]


def _plain_colour() -> Colour:
    from awere.cli._colour import PLAIN

    return PLAIN


def run_label(run_id: str, colour: Colour, *, full: bool = False) -> str:
    label = run_id if full else short_run(run_id)
    shown = visible_controls(label)
    return colour.dim(shown) if label == run_id else shown


def _differences(before: object, after: object, path: str = "") -> list[str]:
    """`member old -> new` for each member that differs, objects member by member."""
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        found: list[str] = []
        for name in sorted(before.keys() | after.keys()):
            member = f"{path}.{name}" if path else str(name)
            if name not in after:
                found.append(f"{member} {_compact_json(before[name])} -> (absent)")
            elif name not in before:
                found.append(f"{member} (absent) -> {_compact_json(after[name])}")
            else:
                found += _differences(before[name], after[name], member)
        return found
    if before == after:
        return []
    return [
        f"{path or 'configuration'} {_compact_json(before)} -> {_compact_json(after)}"
    ]


def change_lines(
    changes: Sequence[object],
    configs: Mapping[str, object] | None,
    *,
    colour: Colour | None = None,
    previous: runs.Lock | None = None,
    previous_hold_timeout: float | None = None,
) -> list[str]:
    """One short line for each recorded change of a derived run; a configuration
    names only the members that differ from the source lock (`configs`)."""
    colour = colour or _plain_colour()
    lines: list[str] = []
    for item in changes:
        change = cast(Mapping[str, Any], item)
        kind = change.get("kind")
        if kind == "set_config":
            instance = change["instance"]
            if configs is None or instance not in configs:
                lines.append(f"{instance}: new configuration")
                continue
            found = _differences(configs[instance], change["config"])
            lines.append(f"{instance}: " + (", ".join(found) or "configuration kept"))
        elif kind == "rebind":
            digest = change["component"]["package_digest"]
            instance = change["instance"]
            if previous is None:
                lines.append(
                    f"{instance}: rebound to {colour.dim(short_digest(digest))}"
                )
            else:
                old = previous.instances[instance].component.package_digest
                lines.append(
                    f"{instance}: component {colour.dim(short_digest(old))}"
                    f" -> {colour.dim(short_digest(digest))}"
                )
        elif kind == "inject":
            at = f" at {change['at']} s" if "at" in change else ""
            lines.append(
                f"input injected into {change['instance']}.{change['port']}{at}"
            )
        elif kind == "replace_pending":
            what = [f"at {change['at']} s"] if "at" in change else []
            what += ["new value"] if "value" in change else []
            lines.append(
                f"pending input {change['input']} replaced: {', '.join(what) or 'as it was'}"
            )
        elif kind == "settings" and previous is not None:
            old_settings: dict[str, object] = {
                "durability": previous.durability,
                "failure_preset": previous.failure_preset,
                "recording": previous.recording_messages,
                "hold_timeout": previous_hold_timeout,
            }
            if "retry" in change:
                old_settings["retry"] = {
                    name: previous.instances[name].retry for name in change["retry"]
                }
            if "watchdog" in change:
                old_settings["watchdog"] = {
                    name: {
                        call: previous.instances[name].watchdog.get(call)
                        for call in limits
                    }
                    for name, limits in change["watchdog"].items()
                }
            new_settings = {
                key: value for key, value in change.items() if key != "kind"
            }
            before = {key: old_settings[key] for key in new_settings}
            found = _differences(before, new_settings)
            lines.append("settings: " + (", ".join(found) or "settings kept"))
        else:
            members = sorted(set(change) - {"kind"})
            lines.append(
                "settings: "
                + ", ".join(f"{name} {_compact_json(change[name])}" for name in members)
            )
    return lines


def columns(
    rows: Sequence[tuple[str, ...]],
    colour: Colour | None = None,
    *,
    header: bool = False,
    run_list: bool = False,
) -> list[str]:
    """Align a small table without adding trailing whitespace."""
    rows = [tuple(map(visible_controls, row)) for row in rows]
    widths = [max(map(len, col)) for col in zip(*rows, strict=True)]

    def align(row: tuple[str, ...], styled: Sequence[str]) -> str:
        return "  ".join(
            cell + " " * (width - len(plain_cell))
            for plain_cell, cell, width in zip(row, styled, widths, strict=True)
        ).rstrip()

    if not header or not rows or colour is None or not colour.enabled:
        return [align(row, row) for row in rows]
    labels, *body = rows
    return [
        colour.bold(align(labels, labels)),
        *(
            align(
                row,
                [
                    _table_cell(label, cell, colour, run_list)
                    for label, cell in zip(labels, row, strict=True)
                ],
            )
            for row in body
        ),
    ]


def _table_cell(label: str, cell: str, colour: Colour, run_list: bool) -> str:
    if label in ("STATUS", "STATE"):
        status, suffix, imported = cell.partition(" (")
        return colour.status(status) + suffix + imported
    if label == "DIGEST":
        return colour.dim(cell)
    if run_list and label in ("NAME", "FROM"):
        run, space, checkpoint = cell.partition(" ")
        if RUN_ID_PATTERN.fullmatch(run):
            run = colour.dim(run)
        if checkpoint.startswith("sha256:"):
            checkpoint = colour.dim(checkpoint)
        return run + space + checkpoint
    return cell


def experiment_title(path: object, name: str | None) -> str:
    """The title line of what `list` writes about an experiment."""
    return visible_controls(
        f"experiment {path}" + ("" if name is None else f" ({name})")
    )


def listing_text(
    title: str,
    rows: Sequence[tuple[str, ...]],
    colour: Colour,
    *,
    run_list: bool = False,
) -> str:
    """What `list` writes as text: a title line, then a table whose first row is the
    header, or `none` when the table has no other row."""
    body = (
        columns(rows, colour, header=True, run_list=run_list)
        if len(rows) > 1
        else ["none"]
    )
    return "\n".join([title, *(f"  {line}" for line in body)])


def checkpoint_rows(
    checkpoints: Sequence[runs.CheckpointInfo], timebase: int | None
) -> list[str]:
    rows = []
    for info in checkpoints:
        time = info.cut.get("time")
        when = (
            f"at {seconds_text(time, timebase)}"
            if isinstance(time, int)
            else cut_text(info.cut, timebase)
        )
        number = info.attempt.rsplit(":attempt-", 1)[-1]
        rows.append((info.name, when, info.kind.replace("_", " "), f"attempt {number}"))
    return columns(rows)


def end_text(end: runs.EndRecord, timebase: int | None) -> str:
    at = (
        ""
        if end.position is None
        else f" at {seconds_text(end.position.t_ticks, timebase)}"
    )
    reason = {
        "quiescence": "no more messages or timers",
        "end_time": "time limit",
    }.get(end.condition, end.condition.replace("_", " "))
    return f"  ended{at} ({reason})"


def result_text(
    run_id: str,
    result: runs.RunResult,
    *,
    multiple_attempts: bool = False,
    show_hold: bool = True,
    timebase: int | None = None,
    colour: Colour | None = None,
) -> str:
    colour = colour or _plain_colour()
    lines = [f"run {run_label(run_id, colour)}: {colour.status(result.state)}"]
    if result.end is not None:
        lines.append(end_text(result.end, timebase))
    count = len(result.evidence)
    unit = "record" if count == 1 else "records"
    scope = " across all attempts" if multiple_attempts else ""
    lines.append(f"  {count} evidence {unit}{scope}")
    lines.extend(
        f"  {notice.message}"
        for notice in result.notices
        if notice.code == "recording_progress"
    )
    for name, failure in sorted(result.failures.items()):
        label = (
            failure.code if failure.code == "recording_miss" else failure.failure_class
        )
        lines.append(
            "  "
            + colour.failure(f"{_failed(result, name)}: {label}: {failure.message}")
        )
        lines.extend(
            _condition_lines(
                failure.conditions, _named_network(failure.code, failure.diagnosis)
            )
        )
        tail = log_tail(result, name)
        if tail is not None and tail[1]:
            status = "" if tail[0] is None else f", exit status {tail[0]}"
            lines.append(f"  standard error of {name} (last lines{status}):")
            lines.extend("    " + line for line in tail[1])
    if show_hold and result.hold is not None:
        lines.append("  " + hold_text(result.hold))
        if result.hold.resumable:
            lines.append("  the run ended after the hold; resume needs a console")
    return "\n".join(map(visible_controls, lines))


def _failed(result: runs.RunResult, name: str) -> str:
    """The failure of `name`, or in a run that succeeded, that it was retried: each
    retry started a new host, so the hosts beyond the first count the failures."""
    if result.state != "succeeded":
        return f"failure of {name}"
    times = len(result.logs.get(name, ())) - 1
    counted = {1: " once", 2: " twice"}.get(
        times, f" {times} times" if times > 2 else ""
    )
    return f"{name} failed{counted} and was retried"


def seconds_text(ticks: int, timebase: int | None) -> str:
    """Show terminating decimals exactly, retaining fractions for recurring ones."""
    if timebase is None:
        return f"{ticks} ticks"
    seconds = Fraction(ticks, timebase)
    denominator = seconds.denominator
    scale = 1
    while denominator > 1:
        factor = 10 if denominator % 10 == 0 else 2 if denominator % 2 == 0 else 5
        if denominator % factor:
            return f"{seconds} s"
        denominator //= factor
        scale *= 10
    if scale == 1:
        return f"{seconds} s"
    digits = str(abs(seconds.numerator) * scale // seconds.denominator).zfill(
        len(str(scale))
    )
    point = 1 - len(str(scale))
    return f"{'-' if ticks < 0 else ''}{digits[:point]}.{digits[point:]} s"


def cut_text(cut: Mapping[str, object], timebase: int | None) -> str:
    """A checkpoint's cut in one line: its kind, the time of a single-time cut and
    each component's position, in seconds (S4 4.11)."""
    try:
        parts = []
        for name, component in sorted(
            cast(Mapping[str, Any], cut["components"]).items()
        ):
            tau = component["tau"]
            if tau is None:
                parts.append(f"{name} infinity")
                continue
            ticks, microstep = tau
            at = f"{name} {seconds_text(ticks, timebase)}"
            parts.append(at if not microstep else f"{at}, microstep {microstep}")
        time = cut.get("time")
        head = str(cut["kind"]) + (
            "" if time is None else f" at {seconds_text(cast(int, time), timebase)}"
        )
        return f"{head} ({'; '.join(parts)})"
    except (KeyError, TypeError, ValueError, AttributeError):
        return json.dumps(plain(cut), sort_keys=True)


def _compact_json(value: object) -> str:
    return json.dumps(plain(value), sort_keys=True, separators=(",", ":"))


def _containment_lines(attempt: runs.AttemptInfo) -> list[str]:
    """Each instance's level and backend, from the attempt record's `containment`."""
    instances = plain(attempt.containment.get("instances"))
    if not isinstance(instances, dict):
        return []
    lines = []
    for name, entry in sorted(instances.items()):
        if not isinstance(entry, dict):
            continue
        backend = entry.get("backend")
        where = "" if backend is None else f", backend {backend}"
        for device in entry.get("devices", []):
            label = device.get("model", device["kind"])
            version = device.get("driver_version")
            where += f", {label} ({device['driver']}{' ' + version if version else ''})"
        lines.append(f"    containment {name}: {entry.get('level', '?')}{where}")
    return lines


def _output_lines(attempt: runs.AttemptInfo, colour: Colour) -> list[str]:
    """The output directories that each instance left when its host ended."""
    lines = []
    for output in attempt.outputs:
        directories = plain(output["directories"])
        refused = plain(output["refused"])
        assert isinstance(directories, dict) and isinstance(refused, dict)
        for path, tree in sorted(directories.items()):
            counts = ", ".join(
                f"{count} {kind}" for kind, count in sorted(tree["nodes"].items())
            )
            lines.append(
                f"    output {output['instance']} {visible_controls(path)}: {counts or 'empty'},"
                f" {colour.dim(short_digest(tree['digest']))} ({output['reason']})"
            )
        for path, why in sorted(refused.items()):
            lines.append(
                f"    output {output['instance']} {visible_controls(path)}: {colour.status('refused')},"
                f" {why['code']}: {why['message']}"
            )
    return lines


def _completeness_text(completeness: Mapping[str, Any]) -> str:
    """The completeness of a run export in words; every member is in `--json`."""
    upto = {
        "terminal_evidence": "the run up to its end",
        "checkpoint_boundary": "the run up to a checkpoint",
    }.get(str(completeness.get("classification")), "part of a run that has not ended")
    streams = completeness.get("payload_coverage_streams", [])
    gaps = sum(stream.get("message_gaps", 0) for stream in streams)
    contents = {
        "full": "with the content of every message",
        "unknown": "but its lock is missing, so nobody can tell if a message is too",
    }.get(
        str(completeness.get("payload_coverage")),
        f"without the content of {gaps} messages",
    )
    return f"{upto}, {contents}"


def _warning_text(warning: Mapping[str, Any], colour: Colour) -> str:
    if warning.get("kind") == "external_object_reference":
        digest = str(warning.get("object", {}).get("digest", ""))
        return f"object {colour.dim(short_digest(digest))} is not in the export"
    return _compact_json(warning)


def summary_text(
    summary: runs.Summary,
    timebase: int | None = None,
    *,
    history: runs.RunHistory | None = None,
    colour: Colour | None = None,
) -> str:
    colour = colour or _plain_colour()
    lines = [
        f"run {run_label(summary.run_id, colour)}: {colour.status(summary.state)}",
        f"  lock: {colour.dim(short_digest(summary.lock_digest))}",
    ]
    if summary.framework_version is not None:
        lines.append(visible_controls(f"  AWERE version: {summary.framework_version}"))
    if summary.rerun_of is not None:
        lines.append(
            f"  rerun of run {run_label(str(summary.rerun_of['run_id']), colour)}"
        )
    if summary.content_root is not None:
        lines.append(
            f"  content root: {colour.dim(short_digest(summary.content_root))}"
        )
    if summary.source_export_root is not None:
        lines.append(
            f"  cut from the run export: {colour.dim(short_digest(summary.source_export_root))}"
        )
    if summary.completeness is not None:
        lines.append(f"  contains: {_completeness_text(summary.completeness)}")
    if summary.counts is not None:
        counts = cast(Mapping[str, int], summary.counts)
        lines.append(
            f"  records: {counts['journal_records']} in the journal,"
            f" {counts['embedded_objects']} objects, {counts['metadata']} of metadata"
            + (
                f" and {counts['external_objects']} outside the export"
                if counts["external_objects"]
                else ""
            )
        )
    if summary.warnings is not None:
        lines.append(
            "  warnings: "
            + (
                "; ".join(
                    _warning_text(warning, colour) for warning in summary.warnings
                )
                or "none"
            )
        )
    if summary.end is not None:
        lines.append(end_text(summary.end, timebase))
    if summary.origin is not None:
        origin = summary.origin
        lines.append(
            f"  derived from run {run_label(origin.source_run_id, colour)}, checkpoint "
            f"{colour.dim(short_digest(origin.source_checkpoint))}"
        )
    if summary.tags:
        lines.append(visible_controls("  tags: " + ", ".join(summary.tags)))
    for notice in summary.notices:
        details = " ".join(
            f"{key}={_compact_json(value)}"
            for key, value in sorted(notice.items())
            if key != "code"
        )
        lines.append(f"  notice {notice.get('code')}: {details}")
    if summary.protect_data:
        lines.append("  data protection: enabled")
    for attempt in summary.attempts:
        start = attempt.start.get("kind", "?")
        ran = (
            ""
            if attempt.framework_version is None
            else f", AWERE {attempt.framework_version}"
        )
        lines.append(
            f"  attempt {attempt.number} ({start}): {colour.status(attempt.state)}{ran}"
        )
        lines.extend(_containment_lines(attempt))
        lines.extend(_output_lines(attempt, colour))
        if attempt.hold is not None:
            lines.append("    " + hold_text(attempt.hold))
            if attempt.hold.log:
                lines.append(f"    standard error of {attempt.hold.instance}:")
                lines.extend("      " + line for line in attempt.hold.log)
    # Failed-call summaries omit the component diagnosis. Read it from the original
    # failure records for text only, without adding members to the JSON document.
    named: dict[tuple[object, object, object], object] = {}
    if history is not None:
        for attempt in {str(call["attempt"]) for call in summary.failed_calls}:
            for _, record in history.iter_records(attempt):
                if record.record_type != "run.failed":
                    continue
                failure = record.payload
                position = failure.get("position")
                if isinstance(position, Mapping):
                    named[
                        (
                            attempt,
                            failure.get("instance"),
                            position.get("failed_execution"),
                        )
                    ] = _named_network(failure.get("code"), failure.get("diagnosis"))
    for call in summary.failed_calls:
        lines.append(
            "  "
            + colour.failure(
                f"failed call of {call['instance']}: {call['execution']}"
                f" (attempt {call['attempt']}): {call['class']}: {call['message']}"
            )
        )
        lines.extend(
            _condition_lines(
                cast(Sequence[Mapping[str, object]], call["conditions"]),
                named.get((call["attempt"], call["instance"], call["execution"])),
            )
        )
    lines.extend(
        f"  checkpoint {row}" for row in checkpoint_rows(summary.checkpoints, timebase)
    )
    return "\n".join(map(visible_controls, lines))


def _nodes_text(nodes: list[Mapping[str, Any]]) -> str:
    """How much a snapshot directory holds. A tree without nodes is one that did not
    exist; its root is not counted."""
    if not nodes:
        return "absent"
    counts: dict[str, int] = {}
    for node in nodes:
        if node["path"] != ".":
            counts[node["kind"]] = counts.get(node["kind"], 0) + 1
    size = sum(node["object"]["size"] for node in nodes if node["kind"] == "file")
    return (
        ", ".join(f"{count} {kind}" for kind, count in sorted(counts.items()))
        or "empty"
    ) + f", {size} bytes"


def view_text(
    view: runs.CheckpointView,
    timebase: int | None = None,
    *,
    colour: Colour | None = None,
) -> str:
    colour = colour or _plain_colour()
    info = view.info
    lines = [
        f"checkpoint {info.name} [{info.kind}] {colour.dim(info.content_digest)}",
        f"  attempt {info.attempt}"
        + (f", sequence {info.sequence}" if info.sequence else "")
        + f", lock {colour.dim(view.lock_digest)}",
        f"  cut: {cut_text(info.cut, timebase)}",
    ]
    for name, capture in sorted(view.components.items()):
        lines.append(
            f"  {name}: {capture.kind}, snapshot {colour.digest(capture.snapshot_digest)},"
            f" entries {', '.join(sorted(capture.entries)) or '-'}"
        )
        lines += [
            f"    directory {visible_controls(path)}: {_nodes_text(view.directory(name, path))}, {colour.dim(digest)}"
            for path, digest in sorted(capture.directories.items())
        ]
    if view.excluded:
        lines.append(f"  excluded from the capture: {len(view.excluded)}")
    return "\n".join(map(visible_controls, lines))

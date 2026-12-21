"""`awere read`: summaries, checkpoints, trajectories, records, evidence, objects and
lineage of a run (S11).

A run selector is a full id, exact name suffix or unique id prefix in the explicit
or discovered experiment directory (a run of `runs/` or source of `sources/`). A run
directory, run export or checkpoint file can instead be named by path (`--path P`). Lineage is looked up in an experiment directory only. Every listing is
streamed: JSON lines with `--jsonl`, one line per record, so reading a long run
keeps memory flat. Object bytes go to a file (`--out`), never to standard output.
"""

from __future__ import annotations

import argparse
import os
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from awere.base.duration import DurationError, parse_duration, to_ticks
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.cli._colour import Colour
from awere.cli.args import experiment_from, key_value, resolve_run
from awere.cli.output import (
    EXIT_SUCCESS,
    Output,
    UsageError,
    change_lines,
    checkpoint_doc,
    checkpoint_rows,
    document,
    origin_doc,
    plain,
    run_label,
    seconds_text,
    short_digest,
    short_run,
    summary_doc,
    summary_text,
    view_doc,
    view_text,
)
from awere.cli.parser import run_id_argument
from awere.experiment import history as experiment_history
from awere.experiment import named
from awere.experiment.directory import (
    AWERE_DIRECTORY,
    RUNS,
    SOURCES,
    directory_lock,
    refuse_root,
)

if TYPE_CHECKING:
    import awere.runs as runs
    from awere.runs.views import Locate

PARTS: tuple[runs.TrajectoryPart, ...] = (
    "outputs",
    "drops",
    "ends",
    "dynamic_instances",
    "cuts",
)
"""The trajectory parts `read trajectory` streams; `--batches` adds the batches."""


def open_target(
    options: argparse.Namespace, extra: int = 0
) -> tuple[runs.RunHistory, list[str]]:
    """The opened run that the options of `target` name, and the further positional
    names."""
    names: list[str] = list(options.names)
    key = key_value(options.key)
    if options.path is not None:
        if options.experiment is not None:
            raise UsageError("give RUN -e DIR or --path P, not both")
        if len(names) != extra:
            raise UsageError("with --path, give no run id")
        if reading := getattr(options, "reading", None):
            location = Path(options.path).absolute()
            for parent in location.parents:
                if parent.name == AWERE_DIRECTORY and location.relative_to(
                    parent
                ).parts[0] in (RUNS, SOURCES):
                    reading.enter_context(directory_lock(parent, "shared"))
                    break
        from awere.runs.history import open_run

        return _expected(options, open_run(options.path, key=key)), names
    if len(names) != extra + 1:
        raise UsageError("give the run id, then the arguments of the command")
    try:
        run_id = run_id_argument(names[0])
    except argparse.ArgumentTypeError as error:
        raise UsageError(str(error)) from None
    experiment = experiment_from(options.experiment)
    if reading := getattr(options, "reading", None):
        reading.enter_context(directory_lock(experiment.root, "shared"))
    return _expected(
        options,
        experiment_history.open_run(
            experiment,
            resolve_run(experiment, run_id, getattr(options, "notify", None)),
            key=key,
        ),
    ), names[1:]


def _expected(options: argparse.Namespace, history: runs.RunHistory) -> runs.RunHistory:
    """`history`, after checking its content root against `--expect-root`."""
    expected = getattr(options, "expect_root", None)
    if expected is not None and history.content_root != expected:
        actual = history.content_root
        history.close()
        refuse_root(
            f"reading {history.path}",
            expected,
            actual if actual is not None else "none (a run directory is not an export)",
        )
    return history


def _timebase(history: runs.RunHistory) -> int:
    """Ticks per second of the run's lock, for times in seconds."""
    return history.lock().timebase


def _spec(options: argparse.Namespace, out: Output) -> int:
    history, _ = open_target(options)
    with history:
        item = named.recorded(history, attempt=options.attempt)
    if out.json:
        out.document("input", item.document(), None)
    else:
        out.raw(item.text.encode("utf-8"))
    return EXIT_SUCCESS


def _summary(options: argparse.Namespace, out: Output) -> int:
    history, _ = open_target(options)
    with history:
        from awere.runs.history import summarize_history

        summary = summarize_history(history)
        document = summary_doc(summary)
        text = summary_text(
            summary,
            _timebase(history),
            history=None if out.json else history,
            colour=out.stdout,
        )
        if history.kind != "checkpoint_file":
            # The tags that the records give, computed as the run is read (S9 9.16.3).
            found = history.network_tags()
            document["record_tags"] = found
            if found:
                text += "\n  record tags: " + ", ".join(map(_tag_text, found))
        out.document("summary", document, text)
    return EXIT_SUCCESS


def _tag_text(tag: Mapping[str, object]) -> str:
    """`name (member value, ...)` of one record-derived tag."""
    members = ", ".join(f"{k} {v}" for k, v in tag.items() if k != "tag")
    return f"{tag['tag']} ({members})" if members else str(tag["tag"])


def _checkpoints(options: argparse.Namespace, out: Output) -> int:
    run_names = int(options.path is None)
    has_checkpoint = len(options.names) > run_names
    history, names = open_target(options, int(has_checkpoint))
    with history:
        if names:
            view = history.checkpoint(names[0])
            out.document(
                "checkpoint",
                {"run_id": history.run_id, **view_doc(view)},
                view_text(view, _timebase(history), colour=out.stdout),
            )
            return EXIT_SUCCESS
        found = history.checkpoints()
        out.document(
            "checkpoints",
            {
                "run_id": history.run_id,
                "checkpoints": [checkpoint_doc(c) for c in found],
            },
            "\n".join(checkpoint_rows(found, _timebase(history))) or "no checkpoints",
        )
    return EXIT_SUCCESS


def _stream(
    out: Output,
    name: str,
    items: Iterator[dict[str, Any]],
    text: Callable[[dict[str, Any]], str],
) -> int:
    for item in items:
        if out.mode == "jsonl":
            out.line(name, item, None)
        else:
            out.text(text(item))
    return EXIT_SUCCESS


def _compact(item: dict[str, Any], *, ascii_only: bool = True) -> str:
    import json

    return json.dumps(
        plain(item), ensure_ascii=ascii_only, sort_keys=True, separators=(",", ":")
    )


def _trajectory_lines(
    history: runs.RunHistory, parts: tuple[runs.TrajectoryPart, ...]
) -> Iterator[dict[str, Any]]:
    # One fold of the journals serves every part and the end.
    records, ended = history.iter_trajectory_parts(parts)
    for part, record in records:
        yield {
            "part": "component_ends" if part == "ends" else part,
            "record": record.to_json(),
        }
    end = ended()
    yield {"part": "run_end", "record": None if end is None else end.to_json()}


def _trajectory_digest(
    history: runs.RunHistory,
    options: argparse.Namespace,
    out: Output,
    *,
    locate: Locate | None = None,
) -> int:
    digest, ended = history.trajectory_digest_and_end(
        lineage=options.lineage, locate=locate, key=key_value(options.key)
    )
    body = {
        "run_id": history.run_id,
        "lineage": options.lineage,
        "ended": ended,
        "digest": digest,
    }
    result = document("trajectory-digest", body)
    label = "lineage trajectory" if options.lineage else "trajectory"
    suffix = "" if ended else " (in progress)"
    out.verbatim(
        result, f"{label} digest: {out.stdout.dim(short_digest(digest))}{suffix}"
    )
    return EXIT_SUCCESS


def _trajectory(options: argparse.Namespace, out: Output) -> int:
    from awere.cli.follow import follow

    if options.follow and options.lineage:
        raise UsageError(
            "--lineage cannot be combined with --follow. Wait for the run to end, then use --lineage."
        )
    if options.follow and out.mode == "json":
        raise UsageError("--follow requires --jsonl for JSON output")
    if out.mode == "json" and not options.digest:
        raise UsageError(
            "--json requires --digest, use --jsonl to stream the trajectory"
        )
    if options.digest and (options.batches or options.follow):
        raise UsageError("--digest cannot be combined with --batches or --follow")
    if options.lineage:
        if options.path is not None:
            raise UsageError("--lineage requires RUN in an experiment directory")
        if len(options.names) != 1:
            raise UsageError("give the run id")
        experiment = experiment_from(options.experiment)
        options.run = resolve_run(
            experiment, options.names[0], getattr(options, "notify", None)
        )
        if options.expect_root is not None:
            # The pin is on the run read, before its sources are followed.
            opened = experiment_history.open_run(
                experiment, options.run, key=key_value(options.key)
            )
            with _expected(options, opened):
                pass
        if options.digest:
            with _expected(
                options,
                experiment_history.open_run(
                    experiment, options.run, key=key_value(options.key)
                ),
            ) as history:
                return _trajectory_digest(
                    history, options, out, locate=experiment.locate
                )
        return _lineage_trajectory(options, out)
    history, _ = open_target(options)
    parts = (("batches",) if options.batches else ()) + PARTS
    with history:
        if options.digest:
            return _trajectory_digest(history, options, out)
        if options.follow:
            return follow(
                history,
                out,
                lambda: _trajectory_lines(history, parts),
                "trajectory",
                _compact,
                final_only=True,
            )
        return _stream(out, "trajectory", _trajectory_lines(history, parts), _compact)


def _record_lines(history: runs.RunHistory) -> Iterator[dict[str, Any]]:
    for attempt in history.attempts():
        for sequence, record in history.iter_records(attempt):
            yield {
                "attempt": attempt.id,
                "sequence": sequence,
                "record_type": record.record_type,
                "kind": record.kind.value,
                "payload": record.payload,
            }


def _records(options: argparse.Namespace, out: Output) -> int:
    from awere.cli.follow import follow

    history, _ = open_target(options)
    with history:
        if options.follow:
            return follow(history, out, _records_poll(history), "record", _compact)
        return _stream(out, "record", _record_lines(history), _compact)


def _records_poll(history: runs.RunHistory) -> Callable[[], list[dict[str, Any]]]:
    """The records that came since the last call: each attempt from where it stood."""
    next_sequence: dict[str, int] = {}

    def poll() -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for attempt in history.attempts():
            for sequence, record in history.iter_records(
                attempt, next_sequence.get(attempt.id, 1)
            ):
                next_sequence[attempt.id] = sequence + 1
                found.append(
                    {
                        "attempt": attempt.id,
                        "sequence": sequence,
                        "record_type": record.record_type,
                        "kind": record.kind.value,
                        "payload": record.payload,
                    }
                )
        return found

    return poll


def _evidence_lines(
    history: runs.RunHistory, instance: str | None = None, start: int = 0
) -> Iterator[dict[str, Any]]:
    for item in history.iter_evidence():
        if (instance is not None and item.instance != instance) or item.t < start:
            continue
        yield {
            "attempt": item.attempt,
            "instance": item.instance,
            "execution": item.execution,
            "sequence": item.sequence,
            "t": item.t,
            "tag": item.tag,
            "record": plain(item.record),
        }


def _evidence(options: argparse.Namespace, out: Output) -> int:
    from awere.cli.follow import counted_poll, follow

    history, _ = open_target(options)
    with history:
        start = 0
        if options.from_time is not None:
            start = _ticks(history, options.from_time)
        lines = lambda: _evidence_lines(history, options.instance, start)  # noqa: E731
        timebase = None if out.json else _timebase(history)

        def describe(item: dict[str, Any]) -> str:
            when = seconds_text(item["t"], timebase)
            number = item["attempt"].rsplit(":attempt-", 1)[-1]
            return f"{when}  attempt {number}  {item['instance']}  {_compact(item['record'], ascii_only=False)}"

        if options.follow:
            return follow(history, out, counted_poll(lines), "evidence", describe)
        return _stream(out, "evidence", lines(), describe)


def _network_lines(
    history: runs.RunHistory, instance: str | None = None
) -> Iterator[dict[str, Any]]:
    for attempt, payload in history.iter_network():
        if instance is not None and payload.get("source") != instance:
            continue
        t = payload.get("t")
        yield {
            "attempt": attempt,
            "t": t if isinstance(t, int) else 0,
            "record": plain(payload),
        }


def _network(options: argparse.Namespace, out: Output) -> int:
    history, _ = open_target(options)
    with history:
        return _stream(
            out, "network", _network_lines(history, options.instance), _compact
        )


def _ticks(history: runs.RunHistory, text: str) -> int:
    """A logical time in seconds (`n` or `n/d`) as ticks of the run's timebase."""
    timebase = _timebase(history)
    try:
        seconds = parse_duration(text)
    except (DurationError, ValueError):
        raise UsageError(
            f"--from {text!r} is no time: write seconds as n or n/d"
        ) from None
    if history.kind == "checkpoint_file":
        raise UsageError("a checkpoint file has no evidence to read from a time")
    return to_ticks(seconds, timebase).ticks


def _views(options: argparse.Namespace, out: Output) -> int:
    from awere.cli.follow import follow, views_poll
    from awere.runs.observe import view_body, view_items

    history, _ = open_target(options)
    with history:
        if options.follow:
            return follow(
                history,
                out,
                views_poll(
                    history, instance=options.instance, format=options.view_format
                ),
                "views",
                _compact,
            )
        return _stream(
            out,
            "views",
            (
                view_body(item)
                for item in view_items(
                    history, instance=options.instance, format=options.view_format
                )
            ),
            _compact,
        )


def _progress_text(body: dict[str, Any], timebase: int | None, colour: Colour) -> str:
    scale = timebase or 1
    lines = [
        f"{colour.dim(body['run_id'])}: {colour.status(body['state'])} at {body['t'] / scale:g} s, "
        f"{body['commits']} commits, {body['messages']} messages"
    ]
    for name, entry in sorted(body["instances"].items()):
        lines.append(
            f"  {name}: {entry['commits']} commits, at {entry['t'] / scale:g} s"
        )
    if body["views_dropped"]:
        lines.append(f"  {body['views_dropped']} views dropped")
    return "\n".join(lines)


def _progress(options: argparse.Namespace, out: Output) -> int:
    from awere.cli.follow import PROGRESS_SECONDS, follow, require_run_directory

    if options.follow and out.mode == "json":
        raise UsageError("--follow requires --jsonl for JSON output")
    history, _ = open_target(options)
    with history:
        if options.follow:
            require_run_directory(history)
        if history.kind == "checkpoint_file":
            raise UsageError("a checkpoint file has no history to show progress of")
        from awere.runs.observe import Progress

        state = Progress()
        timebase = _timebase(history)
        if not options.follow:
            state.advance(history)
            body = state.body(history)
            out.document("progress", body, _progress_text(body, timebase, out.stdout))
            return EXIT_SUCCESS
        last = [0.0]

        def poll() -> list[dict[str, Any]]:
            # The follower's `follow` advances its own state to learn the end; this
            # one is the document: at most once a second, and at the end.
            state.advance(history)
            if state.ended is None and time.monotonic() - last[0] < PROGRESS_SECONDS:
                return []
            last[0] = time.monotonic()
            return [state.body(history)]

        return follow(
            history,
            out,
            poll,
            "progress",
            lambda body: _progress_text(body, timebase, out.stdout),
        )


def output_exists(target: Path) -> Refused:
    """The refusal of a file to write that exists already."""
    return Refused(
        Refusal(
            "output_exists",
            f"writing the object to {target}",
            "the file exists already",
            "choose a new file name, or remove the file",
            RefusalClass.ENGINEERING,
        )
    )


def output_unwritable(target: Path, error: OSError) -> Refused:
    """The refusal of a file that cannot be written."""
    return Refused(
        Refusal(
            "output_unwritable",
            f"writing the object to {target}",
            str(error),
            "choose a writable location",
            RefusalClass.ENGINEERING,
        )
    )


def _object(options: argparse.Namespace, out: Output) -> int:
    history, names = open_target(options, 1)
    digest = names[0]
    target: Path = options.out
    with history:
        size = history.object_size(digest)
        if size is None:
            raise Refused(
                Refusal(
                    "object_unknown",
                    f"reading the object {digest}",
                    "the run holds no object with this digest",
                    "name an object of the run by its digest (sha256:<hex>), as an"
                    " object reference in an output's value gives it; a checkpoint"
                    " entry's digest is at `components.<instance>.entries.<entry>.digest`"
                    " in `awere read checkpoints RUN CKPT --json`",
                    RefusalClass.VALIDITY,
                )
            )
        if target.exists() or target.is_symlink():
            raise output_exists(target)
        # Streamed into a temporary file beside the target, which becomes the
        # target only when every byte is verified: a failed read leaves nothing.
        try:
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".part", dir=target.parent
            )
        except OSError as error:
            raise output_unwritable(target, error) from None
        try:
            with os.fdopen(descriptor, "wb") as stream:
                history.copy_object({"digest": digest, "size": size}, stream.write)
            try:
                os.link(temporary, target)
            except FileExistsError:
                raise output_exists(target) from None
        except OSError as error:
            raise output_unwritable(target, error) from None
        finally:
            Path(temporary).unlink(missing_ok=True)
    out.document(
        "object",
        {"digest": digest, "size": size, "out": str(target)},
        f"wrote {size} bytes of {out.stdout.dim(digest)} to {target}",
    )
    return EXIT_SUCCESS


def _lineage(options: argparse.Namespace, out: Output) -> int:
    experiment = experiment_from(options.experiment)
    chain = experiment_history.lineage(
        experiment, options.run, key=key_value(options.key)
    )
    changes = [
        change_lines(d.origin.change_set, d.source_configs, colour=out.stdout)
        for d in chain
    ]
    levels = [
        {
            "level": level + 1,
            "origin": origin_doc(derivation.origin),
            "source": None if derivation.source is None else str(derivation.source),
            "problem": derivation.problem,
            "changes": changes[level],
        }
        for level, derivation in enumerate(chain)
    ]
    partial = bool(chain) and chain[-1].source is None
    ids = [options.run, *(item.origin.source_run_id for item in chain)]
    names = [short_run(run_id) for run_id in ids]

    def label(run_id: str) -> str:
        name = short_run(run_id)
        return run_label(run_id, out.stdout, full=names.count(name) > 1)

    lines = [f"run {label(options.run)}" + (": started fresh" if not chain else "")]
    for derivation, lines_of_changes in zip(chain, changes, strict=True):
        origin = derivation.origin
        where = (
            ""
            if derivation.source is not None
            else f"cannot be used: {derivation.problem}"
            if derivation.problem is not None
            else "not in the experiment"
        )
        lines.append(
            f"  derived from run {label(origin.source_run_id)}, checkpoint"
            f" {out.stdout.dim(short_digest(origin.source_checkpoint))}"
            + (f" ({where})" if where else "")
        )
        lines.extend(f"    {line}" for line in lines_of_changes)
    if partial:
        problems = [d.problem for d in chain if d.problem is not None]
        lines.append(
            "  the chain is partial: "
            + (
                "open or repair the source named above to follow it"
                if problems
                else "import the missing source to follow it"
            )
        )
    out.document(
        "lineage",
        {"run_id": options.run, "partial": partial, "levels": levels},
        "\n".join(lines),
    )
    return EXIT_SUCCESS


def _lineage_trajectory(options: argparse.Namespace, out: Output) -> int:
    experiment = experiment_from(options.experiment)
    trajectory = experiment_history.lineage_trajectory(
        experiment, options.run, key=key_value(options.key)
    )

    def lines() -> Iterator[dict[str, Any]]:
        for part in (("batches",) if options.batches else ()) + PARTS:
            for record in getattr(trajectory, part):
                yield {
                    "part": "component_ends" if part == "ends" else part,
                    "record": record.to_json(),
                }
        end = trajectory.end
        yield {"part": "run_end", "record": None if end is None else end.to_json()}

    return _stream(out, "trajectory", lines(), _compact)

"""Select and read runs and their lineage in an experiment."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from awere.base.refusal import Notice, RefusalClass
from awere.base.refusing import refuse
from awere.experiment.ids import RUN_ID_PATTERN
from awere.runs.support import source_kind

if TYPE_CHECKING:
    import awere.runs as runs
    from awere.experiment.directory import Experiment, Place
    from awere.runs.history import RunHistory
    from awere.runs.views import Derivation


NAME_SHADOWS_ID_PREFIX = "run_name_shadows_id_prefix"
"""The notice of a selector that names a run exactly and is an id prefix of others."""


def resolve_run(
    experiment: Experiment,
    selector: str,
    notify: Callable[[Notice], None] | None = None,
    *,
    place: Place | None = None,
) -> str:
    """Resolve once before a command acts; records and output keep the full id.

    A full id wins; then a run whose name is exactly the selector (S11 11.2 item 2).
    When that name is also a prefix of other runs' ids, `notify` receives a notice
    that names their full ids; the selected run's data is not changed.

    The directory names decide first: only the stores of the run directories that the
    selector matches are opened, to check that each holds the run it is named after.
    When none matches, or one was renamed, the run id recorded in every run directory
    decides, so that a run whose directory was renamed by hand is still selected by its
    id, and the command refuses it (S11 11.5 item 3)."""
    available = (
        experiment.entries(include_starting=True)
        if place == "runs"
        else experiment.entries()
    )
    entries = [e for e in available if place is None or e.place == place]
    ids = {entry.run_id for entry in entries}
    matching = {run_id for run_id in ids if _matches(run_id, selector)}
    if not matching or any(
        experiment.recorded_id(entry.path) not in (None, entry.run_id)
        for entry in entries
        if entry.place == "runs" and entry.run_id in matching
    ):
        renamed = experiment.renamed() if place != "sources" else []
        invalid = {directory for directory, _ in renamed}
        ids = {entry.run_id for entry in entries if entry.path not in invalid}
        ids.update(recorded for _, recorded in renamed)
    if selector in ids:
        return selector
    named = sorted(run_id for run_id in ids if _name(run_id) == selector)
    prefixed = sorted(run_id for run_id in ids if run_id.startswith(selector))
    if len(named) == 1:
        others = [run_id for run_id in prefixed if run_id != named[0]]
        if others and notify is not None:
            notify(
                Notice(
                    NAME_SHADOWS_ID_PREFIX,
                    f"{selector} selects the run named {selector}, {named[0]}; it is "
                    "also an id prefix of " + ", ".join(others) + "; give a longer "
                    "id prefix or the full id to select one of those",
                    tuple(others),
                )
            )
        return named[0]
    candidates = sorted({*named, *prefixed})
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        refuse(
            "run_ambiguous",
            f"selecting run {selector}",
            "the selector matches multiple runs: " + ", ".join(candidates),
            "use a full run id or a unique id prefix",
        )
    experiment.unknown(selector, "selecting")


def _name(run_id: str) -> str | None:
    match = RUN_ID_PATTERN.fullmatch(run_id)
    return None if match is None else match["name"]


def _matches(run_id: str, selector: str) -> bool:
    """Whether `selector` selects `run_id` as its id, its name or an id prefix."""
    return run_id.startswith(selector) or _name(run_id) == selector


def check_recorded_id(source: Path, run_id: str, recorded: str) -> None:
    """Refuse a `sources/` file that holds another run than its name says, as `runs/`
    refuses a renamed directory."""
    if recorded != run_id:
        refuse(
            "source_renamed",
            f"use of the source {source.name}",
            f"the file is named for run {run_id} and holds run {recorded}",
            f"preview with `awere remove source {run_id}`, repeat with `--confirm`, then import the correct export",
            RefusalClass.VALIDITY,
        )


def open_run(
    experiment: Experiment, run_id: str, *, key: str | None = None
) -> RunHistory:
    """Open the most complete copy of the run `run_id` for reading."""
    from awere.runs.history import open_run as open_history

    path = experiment.source(run_id, "reading")
    if source_kind(path) == "run_directory":
        return open_history(path)
    history = open_history(path, key=key)
    try:
        check_recorded_id(path, run_id, history.run_id)
    except BaseException:
        history.close()
        raise
    return history


def lineage(
    experiment: Experiment, run_id: str, *, key: str | None = None
) -> tuple[Derivation, ...]:
    """The origin chain of the run `run_id`, looked up in `runs/` and `sources/`;
    partial when a source is not in the directory."""
    with open_run(experiment, run_id, key=key) as history:
        return history.lineage(locate=experiment.locate, key=key)


def lineage_trajectory(
    experiment: Experiment, run_id: str, *, key: str | None = None
) -> runs.Trajectory:
    """The run `run_id` as if it had not been derived.

    Raises:
        Refused: a source of its lineage is not in the directory (`source_not_found`).
    """
    with open_run(experiment, run_id, key=key) as history:
        return history.lineage_trajectory(locate=experiment.locate, key=key)

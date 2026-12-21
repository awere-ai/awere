"""The single-run layer for planning, running, reading and exporting runs.

Import from the modules that own the operations. The internal facade also exposes
run operations and lower-layer types used by the experiment and command-line layers.
"""

# ruff: noqa: F401 - TYPE_CHECKING imports describe the lazy exports.

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from awere.attempt.netrecovery import NetworkChoice, credential_destinations
    from awere.attempt.trajectory_stream import Part as TrajectoryPart
    from awere.base.lock.selectors import ComponentName
    from awere.localrun.options import AttemptOptions
    from awere.lock.lock import Lock
    from awere.logical_time.position import Position
    from awere.runs.changes import (
        KEEP,
        Change,
        Inject,
        MergeConfig,
        Rebind,
        ReplacePending,
        read_changes,
    )
    from awere.runs.engineering import Engineering
    from awere.runs.exporting import Exported, GarbageReport, export, gc
    from awere.runs.history import RunHistory, inspect, open_run
    from awere.runs.running import (
        Plan,
        Run,
        derive,
        plan,
        rerun,
        restore,
        run,
        source_lock,
        start,
    )
    from awere.runs.spec import read_spec
    from awere.runs.values import Capture, Entry, Failure, Hold, HostLog, RunResult
    from awere.runs.views import (
        AttemptInfo,
        CheckpointInfo,
        CheckpointRef,
        CheckpointView,
        Derivation,
        Origin,
        Summary,
    )
    from awere.sandbox.planning import SandboxRequest
    from awere.schedule.records import EndRecord, Trajectory

_EXPORTS = {
    "AttemptOptions": ("awere.localrun.options", "AttemptOptions"),
    "NetworkChoice": ("awere.attempt.netrecovery", "NetworkChoice"),
    "credential_destinations": ("awere.attempt.netrecovery", "credential_destinations"),
    "TrajectoryPart": ("awere.attempt.trajectory_stream", "Part"),
    "Trajectory": ("awere.schedule.records", "Trajectory"),
    "Position": ("awere.logical_time.position", "Position"),
    "Lock": ("awere.lock.lock", "Lock"),
    "EndRecord": ("awere.schedule.records", "EndRecord"),
    "AttemptInfo": ("awere.runs.views", "AttemptInfo"),
    "Capture": ("awere.runs.values", "Capture"),
    "Change": ("awere.runs.changes", "Change"),
    "CheckpointInfo": ("awere.runs.views", "CheckpointInfo"),
    "CheckpointRef": ("awere.runs.views", "CheckpointRef"),
    "CheckpointView": ("awere.runs.views", "CheckpointView"),
    "ComponentName": ("awere.base.lock.selectors", "ComponentName"),
    "Derivation": ("awere.runs.views", "Derivation"),
    "derive": ("awere.runs.running", "derive"),
    "Engineering": ("awere.runs.engineering", "Engineering"),
    "Entry": ("awere.runs.values", "Entry"),
    "export": ("awere.runs.exporting", "export"),
    "Exported": ("awere.runs.exporting", "Exported"),
    "Failure": ("awere.runs.values", "Failure"),
    "GarbageReport": ("awere.runs.exporting", "GarbageReport"),
    "gc": ("awere.runs.exporting", "gc"),
    "Hold": ("awere.runs.values", "Hold"),
    "HostLog": ("awere.runs.values", "HostLog"),
    "Inject": ("awere.runs.changes", "Inject"),
    "inspect": ("awere.runs.history", "inspect"),
    "KEEP": ("awere.runs.changes", "KEEP"),
    "MergeConfig": ("awere.runs.changes", "MergeConfig"),
    "open_run": ("awere.runs.history", "open_run"),
    "Origin": ("awere.runs.views", "Origin"),
    "Plan": ("awere.runs.running", "Plan"),
    "plan": ("awere.runs.running", "plan"),
    "read_changes": ("awere.runs.changes", "read_changes"),
    "read_spec": ("awere.runs.spec", "read_spec"),
    "Rebind": ("awere.runs.changes", "Rebind"),
    "ReplacePending": ("awere.runs.changes", "ReplacePending"),
    "rerun": ("awere.runs.running", "rerun"),
    "restore": ("awere.runs.running", "restore"),
    "Run": ("awere.runs.running", "Run"),
    "SandboxRequest": ("awere.sandbox.planning", "SandboxRequest"),
    "run": ("awere.runs.running", "run"),
    "RunHistory": ("awere.runs.history", "RunHistory"),
    "RunResult": ("awere.runs.values", "RunResult"),
    "source_lock": ("awere.runs.running", "source_lock"),
    "start": ("awere.runs.running", "start"),
    "Summary": ("awere.runs.views", "Summary"),
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> object:
    try:
        module, original = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(module), original)
    globals()[name] = value
    return value

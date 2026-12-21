"""Trajectory values read back from documents, and the names of a trajectory's parts.

The trajectory and the end record are the scheduling engine's records
(`awere.schedule.records`), which also reads their stored forms (a position's `[t, m]`
and the end record that `EndRecord.to_json` wrote); this module names them for the
runs layer.
"""

from __future__ import annotations

from awere.schedule.records import (
    BatchRecord,
    ComponentEndRecord,
    CutRecord,
    DropRecord,
    DynamicInstanceRecord,
    OutputRecord,
    end_from_document,
    position_of,
    run_end_from_document,
)

type TrajectoryRecord = (
    BatchRecord
    | OutputRecord
    | DropRecord
    | ComponentEndRecord
    | DynamicInstanceRecord
    | CutRecord
)
"""A record of a trajectory part."""

__all__ = [
    "TrajectoryRecord",
    "end_from_document",
    "position_of",
    "run_end_from_document",
]

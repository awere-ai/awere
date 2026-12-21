"""The restore lists of open tasks (spec S7 7.12.5, S5 5.7.4, S10 10.6.1).

A host of protocol 1.0 names in `advanced.task_steps` the tasks that ran in a call, and
`run.committed` keeps them; it names in `captured.open_tasks` the tasks open at a
capture. For each open task, the capture takes the executions it ran in, in order, and
their network exchanges, and the checkpoint's component record holds them as its
`network` list, an `awere.replay-list`. The part before the instance's previous
checkpoint is carried from that checkpoint's list while the task stays open, so a list
needs no journal of earlier attempts and a checkpoint file carries it whole.

An exchange belongs to a task only if that task alone ran in its execution. An
execution of an open task that has exchanges and that another task or a plain handler
shared is recorded as unattributed: the capture succeeds, and a restore, a derive or a
catch-up from the checkpoint is refused (`network_restore_ambiguous`). A restore serves
the lists strictly in sequence; a request that differs, or an entry unserved when the
host answers `restored`, is `task_diverged`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import cast

from awere.attempt.checkpoints import Checkpoint
from awere.attempt.records import CATCH_UP, COMMIT, NETWORK
from awere.attempt.store import RunStore
from awere.base.refusal import Refusal, RefusalClass
from awere.network.replay import (
    Body,
    Entry,
    Ignore,
    TaskList,
    entries,
    lists_of,
    overlapped,
    per_execution,
    restore_sequence,
)
from awere.schemas.documents import REPLAY_LIST_FORMAT, read_document
from awere.values.common import CitedObjectReference

type ReadJson = Callable[[CitedObjectReference], object]

AMBIGUOUS_FIX = (
    "derive from a checkpoint between tasks, or from one where each task that used the"
    " network ran alone in its calls"
)


def journal_steps(
    store: RunStore,
    attempt_id: str,
    name: str,
    after: int,
    body: Body,
    ignore: Callable[[str], Ignore],
    *,
    digests: bool = False,
) -> tuple[list[tuple[str, Sequence[str] | None]], dict[str, list[Entry]]]:
    """The `task_steps` of each execution of `name` that `attempt_id` committed after
    journal sequence `after`, in order, and the exchanges of those executions. The
    replies a catch-up served again (between its `run.caught_up` start and end) and
    those a restore served (no execution) are not new exchanges. With `digests`, the
    records of a digest recording count, their bodies read by `body` from what the
    attempt holds (S7 7.6.1 item 7)."""
    steps: list[tuple[str, Sequence[str] | None]] = []
    held: list[tuple[str, Mapping[str, object]]] = []
    catching_up = False
    for _, record in store.iterate(
        attempt_id, after + 1, only={COMMIT, NETWORK, CATCH_UP}
    ):
        payload = record.payload
        if record.record_type == CATCH_UP:
            if payload.get("instance") == name:
                catching_up = payload.get("phase") == "started"
        elif record.record_type == COMMIT:
            if payload.get("instance") == name:
                ran = payload.get("task_steps")
                steps.append(
                    (
                        str(payload["execution"]),
                        None if ran is None else tuple(cast(list[str], ran)),
                    )
                )
        elif payload.get("source") == name and not catching_up:
            held.append((attempt_id, payload))
    committed = {execution for execution, _ in steps}
    found = per_execution(entries(held, body, ignore, digests=digests))
    return steps, {key: value for key, value in found.items() if key in committed}


def read_lists(read: ReadJson, ref: CitedObjectReference | None) -> dict[str, TaskList]:
    """The task lists of a checkpoint's component `network`, by task id."""
    if ref is None:
        return {}
    return lists_of(read_document(REPLAY_LIST_FORMAT, read(ref)))


def ambiguous(
    checkpoint: Checkpoint, read: ReadJson, what: str, only: str | None = None
) -> list[Refusal]:
    """Refuse a restore, a derive or a catch-up from a checkpoint whose lists hold an
    execution that cannot be attributed to one task (S7 7.12.5); of the instance
    `only`, when it is given."""
    refusals = []
    for name, capture in sorted(checkpoint.components.items()):
        if only is not None and name != only:
            continue
        for task in read_lists(read, capture.network).values():
            if task.unattributed:
                refusals.append(ambiguous_refusal(name, checkpoint.name, task, what))
    return refusals


def ambiguous_refusal(name: str, checkpoint: str, task: TaskList, what: str) -> Refusal:
    return Refusal(
        "network_restore_ambiguous",
        f"{what} of {name} from checkpoint {checkpoint}",
        f"the open task {task.task} of {name} made network calls in"
        f" {len(task.unattributed)} call(s) that another task or a plain handler also"
        f" ran in, first {task.unattributed[0]}: its replies cannot be attributed to"
        " the task, so a re-execution could receive a reply that was not its own",
        AMBIGUOUS_FIX,
        RefusalClass.VALIDITY,
    )


def diverged_refusal(name: str, checkpoint: str, missed: int, unserved: int) -> Refusal:
    if missed:
        why = (
            f"restoring {name} sent {missed} network request(s) that the"
            " checkpoint's list does not hold, in order"
        )
    else:
        why = (
            f"{name} restored with {unserved} request(s) of its open tasks' list not"
            " made again"
        )
    return Refusal(
        "task_diverged",
        f"restore of {name} from checkpoint {checkpoint}",
        why + ": a task repeats its network calls on restore, and these do not repeat"
        " what it did",
        "make the task's requests follow from its trigger and state (a volatile"
        " field can be left out with the route's match_ignore), or derive from a"
        " checkpoint between tasks",
        RefusalClass.ENGINEERING,
    )


def sequence_of(
    read: ReadJson,
    ref: CitedObjectReference | None,
    body: Body,
    ignore: Callable[[str], Ignore],
) -> list[Entry]:
    """What a restore of the instance serves, strictly in order."""
    return restore_sequence(read_lists(read, ref).values(), body, ignore)


def overlaps(
    checkpoint: Checkpoint, read: ReadJson, body: Body, ignore: Callable[[str], Ignore]
) -> int:
    """The equal overlapping requests with different replies in the lists of a
    checkpoint, per task (`restore_duplicates_overlapped`)."""
    count = 0
    for capture in checkpoint.components.values():
        for task in read_lists(read, capture.network).values():
            count += overlapped(restore_sequence([task], body, ignore))
    return count

"""The captures of an attempt's components and the replay and restore lists that go with
them (S2 2.7, S7 7.12.5, S10 10.6).

`Captures` owns what the attempt knows about its captures: each instance's last author
capture and the journal sequence of the record that published it, the commits since,
and the number of restores served from a replay list. It captures a host it is given
and stores the snapshot and the open tasks' replay list (`capture`, `task_list`);
restores a host it is given, serving the checkpoint's list to the mediator (`restore`);
and assembles the exchanges a catch-up or a retry serves again (`exchanges`).

It never launches or ends a host and never journals: the hosts belong to the operation
that asked (a start, a catch-up, a checkpoint), which ends the host on a failure, and the
network records of a restore are journaled by the mediator's writer. The checkpoint
itself, its publication and the failure handling around a capture stay with the
controller (`RunController._take_checkpoint`); it reports each publication here
(`published`).

A lost mediator during a restore or a catch-up settles its open intents and raises
`MediatorGone` (`mediated`), whose refusal is the hold.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Mapping, Sequence
from typing import Any, cast

from awere.attempt.bodies import NetworkBodies
from awere.attempt.checkpoints import Checkpoint, ComponentCapture, Published
from awere.attempt.fold import Fold
from awere.attempt.hosts import Captured, HostFailure, Hosts, Restored, RestoreRefused
from awere.attempt.records import CATCH_UP, NETWORK, pos
from awere.attempt.snapshots import Entries as SnapshotEntries
from awere.attempt.snapshots import SnapshotViolation, resolve
from awere.attempt.store import RunStore
from awere.attempt.tasklists import (
    ambiguous,
    diverged_refusal,
    journal_steps,
    read_lists,
    sequence_of,
)
from awere.attempt.values import Slot
from awere.base.refusal import Refusal
from awere.network.attempt import NetworkAttempt, Serving, lost_refusal
from awere.network.mediator import MediatorLost
from awere.network.replay import (
    BODY_DIGEST,
    NO_IGNORE,
    Entry,
    Sequence_,
    TaskList,
    entries,
    list_document,
    per_execution,
    task_lists,
)
from awere.storage.record_roles import REPLAY_LIST_MEDIA_TYPE
from awere.values.common import CitedObjectReference


class MediatorGone(Exception):
    """The mediator was lost during a catch-up or a restore: its open intents are
    settled, and `refusal` is the hold that cannot be resumed (S10 10.3)."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.why)
        self.refusal = refusal


def mediator_lost(network: NetworkAttempt, lost: MediatorLost) -> Refusal:
    """The hold of a lost mediator, after a `mediator_lost` settlement of every
    open intent (S7 7.7.1 item 5)."""
    network.settle_lost()
    return lost_refusal(lost)


async def mediated[T](network: NetworkAttempt, step: Awaitable[T]) -> T:
    """`step`, a `begin` or `end` of a catch-up or a restore; a lost mediator
    settles its open intents and raises `MediatorGone`."""
    try:
        return await step
    except MediatorLost as lost:
        raise MediatorGone(mediator_lost(network, lost)) from None


def serving(network: NetworkAttempt | None, name: str) -> NetworkAttempt | None:
    """The attempt's mediator if it serves `name` (the instance has routes)."""
    return network if network and network.serves(name) else None


def cut_document(fold: Fold, cut: Mapping[str, object] | None) -> dict[str, object]:
    """A checkpoint's `cut`: the scheduled cut `cut`, else an immediate mixed-time one
    of `fold` (S4 4.11.2)."""
    scheduler = fold.scheduler
    if cut is not None:
        components = cast(Mapping[str, Mapping[str, object]], cut["components"])
        return {
            "kind": "single",
            "time": cut["time"],
            "components": {
                name: {
                    "tau": value["tau"],
                    "busy_until": value["busy_until"],
                    "status": value["status"],
                }
                for name, value in sorted(components.items())
            },
        }
    return {
        "kind": "mixed",
        "time": None,
        "components": {
            name: {
                "tau": pos(value.tau),
                "busy_until": None,
                "status": value.status,
            }
            for name, value in sorted(scheduler.cut().items())
        },
    }


class Captures:
    """The captures of one attempt and their replay and restore lists.

    Args:
        store: the run's working store: the attempt's journal and the objects.
        attempt_id: the attempt.
        pool: the hosts, for `capture`, `captured_ok` and `restore`.
        bodies: the attempt's network bodies.
        network: the attempt's mediator, or None.
        full: whether the attempt records network bodies in full.
    """

    def __init__(
        self,
        store: RunStore,
        attempt_id: str,
        pool: Hosts[Any],
        bodies: NetworkBodies,
        network: NetworkAttempt | None,
        *,
        full: bool,
    ) -> None:
        self._store = store
        self._attempt_id = attempt_id
        self._pool = pool
        self._bodies = bodies
        self._network = network
        self._full = full
        self.last: dict[str, tuple[Published, int]] = {}
        """Each instance's last author capture: the checkpoint and the journal
        sequence of the record that published it (1 for the start checkpoint)."""
        self._commits_since: dict[str, int] = {}
        """Commits of each instance since its last capture in this attempt."""
        self._restores = 0
        """Restores served from a replay list in this attempt, for their ids."""

    # What the attempt reports --------------------------------------------------------

    def started_from(self, start: Published) -> None:
        """The attempt starts from `start`: its author captures are the last ones."""
        for name, capture in start.checkpoint.components.items():
            if capture.capture == "author" and capture.snapshot is not None:
                self.last[name] = (start, 1)

    def committed(self, name: str) -> None:
        """`name` committed a call."""
        self._commits_since[name] = self._commits_since.get(name, 0) + 1

    def published(
        self,
        published: Published,
        sequence: int,
        components: Mapping[str, ComponentCapture],
    ) -> None:
        """The checkpoint `published` was journaled at `sequence` with `components`."""
        for name, capture in components.items():
            if capture.capture == "author":
                self.last[name] = (published, sequence)
                self._commits_since[name] = 0
                self._bodies.captured(name)

    def unchanged(self, name: str) -> ComponentCapture | None:
        """The last capture of `name` if it has not committed since, else None."""
        if self._commits_since.get(name, 0) == 0:
            captured = self.last.get(name)
            if captured is not None:
                return captured[0].checkpoint.components[name]
        return None

    # Capture -------------------------------------------------------------------------

    async def capture(self, name: str, slot: Slot) -> ComponentCapture:
        """Capture the host of `slot` and store its snapshot against the slot's
        baseline, with the replay list of its open tasks.

        Raises:
            HostFailure: the capture failed, or the snapshot violates the protocol.
        """
        assert slot.host is not None
        captured_answer: Captured = await self._pool.capture(slot.host)
        try:
            found = resolve(
                captured_answer.entries, slot.baseline, slot.stored.entry_id
            )
        except SnapshotViolation as error:
            raise HostFailure(
                "protocol_violation", str(error), finder="framework"
            ) from None
        manifest = slot.stored.store(self._store.storage.objects, found)
        await self._pool.captured_ok(slot.host)
        slot.baseline = found
        slot.manifest = manifest
        return ComponentCapture(
            "author",
            manifest,
            slot.stored.entry_ids(found),
            captured_answer.directories,
            self.task_list(name, captured_answer.open_tasks),
        )

    def task_list(
        self, name: str, open_tasks: Sequence[str]
    ) -> CitedObjectReference | None:
        """The `awere.replay-list` of the open tasks of `name` at a capture: what its
        previous checkpoint carried for each, then the exchanges of each execution
        the task ran in since. None when no open task has an exchange."""
        network = serving(self._network, name)
        if network is None or not open_tasks:
            return None
        published, after = self.last.get(name, (None, 0))
        carried = {}
        if published is not None:
            capture = published.checkpoint.components.get(name)
            carried = read_lists(
                self._store.get_json, None if capture is None else capture.network
            )
        held = self._bodies.of_instance(name)

        def body(ref: Mapping[str, object]) -> bytes:
            if BODY_DIGEST in ref:  # not an exchange of a list when not held
                return held.get(str(ref[BODY_DIGEST]), b"")
            return self._bodies.stored(ref)

        steps, exchanges = journal_steps(
            self._store,
            self._attempt_id,
            name,
            after,
            body,
            lambda key: network.ignore.get(key, NO_IGNORE),
            digests=not self._full,
        )
        lists = task_lists(open_tasks, carried, steps, exchanges)
        if not any(item.exchanges or item.unattributed for item in lists):
            return None
        if not self._full:
            # A checkpoint's lists are stored exactly at every level (7.6.1 item 7).
            lists = tuple(
                TaskList(
                    item.task,
                    tuple(
                        self._bodies.stored_exchange(e, held) for e in item.exchanges
                    ),
                    item.unattributed,
                )
                for item in lists
            )
        return self._store.put_json(list_document(lists), REPLAY_LIST_MEDIA_TYPE)

    # Restore and the exchanges served again ------------------------------------------

    async def restore(
        self,
        name: str,
        host: object,
        snapshot: SnapshotEntries,
        tau: int,
        checkpoint: Checkpoint,
    ) -> Restored | RestoreRefused | Refusal:
        """`restore`, with the requests of the open tasks that the host re-executes
        served strictly in sequence from the checkpoint's list, which is empty unless
        the host named open tasks (S7 7.12.5); a Refusal when the checkpoint's list
        cannot be attributed or the re-execution diverged from it.

        Raises:
            HostFailure: the restore failed (the caller ends the host).
            MediatorGone: the mediator was lost.
        """
        network = serving(self._network, name)
        if network is None:
            return await self._pool.restore(host, snapshot, tau)
        refused = ambiguous(checkpoint, self._store.get_json, "restore", name)
        if refused:
            return refused[0]
        capture = checkpoint.components.get(name)
        listed = sequence_of(
            self._store.get_json,
            None if capture is None else capture.network,
            self._bodies.stored,
            lambda key: network.ignore.get(key, NO_IGNORE),
        )
        self._restores += 1
        execution = f"restore-{self._restores}"
        serving_list = Serving("restore", Sequence_(deque(listed)), self._bodies.stored)
        await mediated(network, network.begin(name, execution, None, serving_list))
        try:
            answer = await self._pool.restore(host, snapshot, tau)
        except HostFailure:
            await mediated(network, network.end(name, execution, "failed"))
            network.fenced.pop(execution, None)
            raise
        await mediated(network, network.end(name, execution, "restored"))
        fenced = network.fenced.pop(execution, None)
        missed = 0 if fenced is None else fenced.missed
        unserved = cast(Sequence_, serving_list.listed).unserved
        # S7 7.12.5: a request outside the checkpoint's list during a restore is
        # task_diverged, whoever sent it and whatever the host then answered; an
        # entry left unserved is one only when the host reports the restore done.
        # A refusal of the framework's own stands.
        framework = isinstance(answer, RestoreRefused) and answer.framework
        if (missed and not framework) or (isinstance(answer, Restored) and unserved):
            return diverged_refusal(name, checkpoint.name, missed, unserved)
        return answer

    def exchanges(self, name: str) -> dict[str, list[Entry]]:
        """The exchanges of each journaled execution of `name`, in every attempt: what
        a catch-up and a retry serve again (S7 7.12.5). The replies an earlier
        catch-up served again (between its `run.caught_up` start and end) carry the
        execution they repeat and are not its exchanges."""
        network = self._network
        assert network is not None
        found: list[tuple[str, Mapping[str, object]]] = []
        for attempt_id, _ in self._store.attempts():
            catching_up = False
            for _, record in self._store.iterate(attempt_id, only=(NETWORK, CATCH_UP)):
                payload = record.payload
                if record.record_type == CATCH_UP:
                    if payload.get("instance") == name:
                        catching_up = payload.get("phase") == "started"
                elif payload.get("source") == name and not catching_up:
                    found.append((attempt_id, payload))
        listed = entries(
            found, self._bodies.stored, lambda key: network.ignore.get(key, NO_IGNORE)
        )
        return per_execution(listed)

"""The execution of a catch-up script (S10 10.5-10.6, S7 7.12.5).

`attempt.catchup` builds the script of an instance from the journal: the snapshot it
starts from, if any, and the calls to make again with their journaled results.
`CatchUpRunner` runs it against a fresh host: it launches the host, restores the
snapshot, initializes and calls it with the tag `caught_up`, each call's network
requests served from the exchanges of its journaled execution only, and compares every
result with the journal's. It journals `run.caught_up` when it starts and once when it
ends: `finished`, `failed` or `diverged`.

The host belongs to the catch-up until it finishes: the runner launches it into the
instance's slot (through the controller's `launch`, which journals `run.host_started`)
and, when the catch-up fails, diverges or its snapshot is refused, ends it (through the
controller's `terminate`) before the record that says so. What a failed catch-up means
for the attempt (a hold, a refused capture) is the caller's: the runner raises
`NoCatchUp`, `Diverged`, `CatchUpFailed`, `CatchUpRefused` or `MediatorGone`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, cast

from awere.attempt.bodies import NetworkBodies
from awere.attempt.captures import Captures, MediatorGone, mediated, serving
from awere.attempt.catchup import (
    Initialize,
    Replay,
    Script,
    Segment,
    build_script,
    chain,
)
from awere.attempt.hosts import HostFailure, Hosts, RestoreRefused
from awere.attempt.policy import InstancePolicy, RunPolicy
from awere.attempt.records import CATCH_UP, Record, result_difference
from awere.attempt.store import RunStore
from awere.attempt.values import Slot
from awere.base.refusal import Refusal, RefusalClass
from awere.network.attempt import NetworkAttempt, Serving
from awere.network.replay import Entry, Occurrences
from awere.schedule.model import CallRequest
from awere.values.common import CitedObjectReference

CAUGHT_UP_TAG = "caught_up"

UNAVAILABLE_FIX = (
    "an object of the stored snapshot is missing from the working store: restore from "
    "another checkpoint, or derive from a run export or checkpoint file that holds it"
)


class Diverged(Exception):
    """A catch-up call's result, or its network requests, differ from the journal."""

    def __init__(
        self,
        instance: str,
        execution: str | None,
        what: str,
        refusal: Refusal | None = None,
    ) -> None:
        super().__init__(f"{instance}: replay diverged at {execution}: {what}")
        self.instance = instance
        self.execution = execution
        self.what = what
        self.refusal = refusal
        """The hold, when it is not "replay diverged" (a restore from the
        checkpoint that the catch-up starts from was refused, S7 7.12.5)."""


class CatchUpFailed(Exception):
    """The host failed during the catch-up."""

    def __init__(self, failure: HostFailure) -> None:
        super().__init__(str(failure))
        self.failure = failure


class CatchUpRefused(Exception):
    """The host or framework refused to start catch-up."""

    def __init__(self, reason: str, *, framework: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.framework = framework


def diverged_reason(name: str, diverged: Diverged) -> Refusal:
    """The hold of a catch-up of `name` that diverged."""
    if diverged.refusal is not None:
        return diverged.refusal
    return Refusal(
        "replay_diverged",
        f"catch-up of {name}",
        f"replay diverged at {diverged.execution}: {diverged.what} differ from "
        f"the journal; {name} is flagged as not deterministic",
        "restore from a checkpoint (with a rebind to a deterministic version), "
        "or derive",
        RefusalClass.ENGINEERING,
    )


def snapshot_refused_reason(name: str, why: str, *, framework: bool = False) -> Refusal:
    """The hold of a catch-up of `name` whose snapshot was refused."""
    if framework:
        # The component asked for an object that the framework could not serve
        # (S5 5.10.2 item 5): not the component's refusal.
        return Refusal(
            "snapshot_unavailable",
            f"catch-up of {name}",
            f"the framework could not supply an object of the snapshot to {name}: "
            f"{why}",
            UNAVAILABLE_FIX,
            RefusalClass.ENGINEERING,
        )
    return Refusal(
        "snapshot_refused",
        f"catch-up of {name}",
        f"the component refused its snapshot: {why}",
        "restore with a rebind, or derive with a set_config that its restore() applies",
        RefusalClass.ENGINEERING,
    )


def _missed(network: NetworkAttempt, name: str, execution: str) -> Diverged | None:
    """The divergence of a catch-up call whose fence counted requests that the replay
    list of its execution does not hold, else None; the fence is taken."""
    fenced = network.fenced.pop(execution, None)
    if fenced is not None and fenced.missed:
        return Diverged(
            name,
            execution,
            f"{fenced.missed} network request(s) that the replay list of the "
            "execution does not hold (replay diverged)",
        )
    return None


def _caught_up(
    phase: str,
    name: str,
    executions: Sequence[str],
    divergence: Mapping[str, object] | None = None,
) -> Record:
    """The `run.caught_up` record that ends a catch-up of `name`."""
    return Record(
        CATCH_UP,
        {
            "phase": phase,
            "instance": name,
            "tag": CAUGHT_UP_TAG,
            **(divergence or {}),
            "executions": list(executions),
        },
    )


class CatchUpRunner:
    """Catch the fresh host of an instance up to a position of its journal.

    Args:
        store: the run's working store: the journals of the run's attempts and the
            snapshot objects.
        attempt_id: the attempt.
        policy: the run-control policy (the instances' fidelity).
        policy_of: an instance's effective policy (whether it has snapshots).
        pool: the hosts, for `initialize` and `call`.
        slots: the attempt's host slots; the runner sets the slot of the instance.
        dynamic_instances: the launch facts of the attempt's dynamic instances; a
            script that initializes one adds its facts before its launch.
        captures: the attempt's captures: the snapshot to start from, the restore
            and the exchanges served again.
        bodies: the attempt's network bodies, read to serve exchanges again.
        network: the attempt's mediator, or None.
        journal: journals records (the controller's journal).
        launch: launches the host of an instance with its snapshot directories.
        terminate: ends the host of an instance.
    """

    def __init__(
        self,
        *,
        store: RunStore,
        attempt_id: str,
        policy: RunPolicy,
        policy_of: Callable[[str], InstancePolicy],
        pool: Hosts[Any],
        slots: dict[str, Slot],
        dynamic_instances: dict[str, dict[str, object]],
        captures: Captures,
        bodies: NetworkBodies,
        network: NetworkAttempt | None,
        journal: Callable[[Sequence[Record]], int],
        launch: Callable[
            [str, Mapping[str, CitedObjectReference] | None], Awaitable[Any]
        ],
        terminate: Callable[[str], Awaitable[None]],
    ) -> None:
        self._store = store
        self._attempt_id = attempt_id
        self._policy = policy
        self._policy_of = policy_of
        self._pool = pool
        self._slots = slots
        self._dynamic_instances = dynamic_instances
        self._captures = captures
        self._bodies = bodies
        self._network = network
        self._journal = journal
        self._launch = launch
        self._terminate = terminate

    async def catch_up(self, name: str, stop: int) -> None:
        """Bring a fresh host of `name` to its state at its last commit, at
        sequence `stop` of this attempt."""
        await self.execute(name, self.script(name, stop))

    def script(self, name: str, stop: int) -> Script:
        """The catch-up script of `name` up to sequence `stop` of this attempt."""
        captured = self._captures.last.get(name)
        policy = self._policy_of(name)
        fidelity = {
            n: dict(p.fidelity) for n, p in self._policy.instances.items() if p.fidelity
        }
        if policy.snapshot and captured is not None:
            published, sequence = captured
            checkpoint = published.checkpoint
            segments = [
                Segment(
                    self._attempt_id,
                    sequence + 1 if sequence > 1 else 1,
                    stop,
                    checkpoint,
                    reissue=checkpoint.attempt_id == self._attempt_id,
                )
            ]
            return build_script(
                self._store, name, segments, snapshot=checkpoint, fidelity=fidelity
            )
        attempts = dict(self._store.attempts())
        segments = chain(self._store, attempts, self._attempt_id, stop, name)
        return build_script(
            self._store, name, segments, snapshot=None, fidelity=fidelity
        )

    async def execute(self, name: str, script: Script) -> None:
        """Run `script` against a fresh host of `name`."""
        self._journal(
            [
                Record(
                    CATCH_UP,
                    {
                        "phase": "started",
                        "instance": name,
                        "tag": CAUGHT_UP_TAG,
                        "snapshot": None
                        if script.snapshot is None
                        else script.snapshot.name,
                        "attempts": list(script.attempts),
                        "calls": script.calls,
                    },
                )
            ]
        )
        slot = self._slots.setdefault(name, Slot())
        executions: list[str] = []
        exchanges = (
            self._captures.exchanges(name) if serving(self._network, name) else {}
        )
        try:
            first = script.steps[0] if script.steps else None
            if isinstance(first, Initialize) and first.group is not None:
                self._dynamic_instances.setdefault(
                    name,
                    {
                        "group": first.group,
                        "name": first.name,
                        "config": first.config,
                        "add_time": first.t0,
                    },
                )
            capture = (
                None if script.snapshot is None else script.snapshot.components[name]
            )
            host = await self._launch(
                name, None if capture is None else capture.directories
            )
            slot.host = host
            if capture is not None and script.snapshot is not None:
                assert capture.snapshot is not None
                entries = slot.stored.load(
                    self._store.storage.objects, capture.snapshot
                )
                cut = cast(
                    Mapping[str, Mapping[str, object]],
                    script.snapshot.cut["components"],
                )
                answer = await self._captures.restore(
                    name,
                    host,
                    entries,
                    cast(list[int], cut[name]["tau"])[0],
                    script.snapshot,
                )
                if isinstance(answer, Refusal):
                    raise Diverged(name, None, answer.why, answer)
                if isinstance(answer, RestoreRefused):
                    await self._terminate(name)
                    raise CatchUpRefused(answer.reason, framework=answer.framework)
                slot.baseline = entries
                slot.manifest = capture.snapshot
            for step in script.steps:
                if isinstance(step, Initialize):
                    timers = await self._pool.initialize(host, step.t0)
                    if sorted((t.id, t.at) for t in timers) != sorted(
                        (t.id, t.at) for t in step.timers
                    ):
                        raise Diverged(name, None, "initialize timers")
                    continue
                assert isinstance(step, Replay)
                answer = await self._replay(name, host, step.request, exchanges)
                difference = result_difference(step.expected, answer.result)
                if difference is not None:
                    raise Diverged(name, step.request.execution, difference)
                executions.append(step.request.execution)
        except (HostFailure, MediatorGone) as error:
            # The same record for a failed host and a lost mediator; the caller
            # tells them apart by what is raised.
            await self._terminate(name)
            self._journal([_caught_up("failed", name, executions)])
            if isinstance(error, HostFailure):
                raise CatchUpFailed(error) from None
            raise
        except Diverged as error:
            await self._terminate(name)
            self._journal(
                [
                    _caught_up(
                        "diverged",
                        name,
                        executions,
                        {"execution": error.execution, "differs": error.what},
                    )
                ]
            )
            raise
        self._journal([_caught_up("finished", name, executions)])

    async def _replay(
        self,
        name: str,
        host: object,
        request: CallRequest,
        exchanges: Mapping[str, list[Entry]],
    ) -> Any:
        """One catch-up call, its network requests served from the exchanges of its
        journaled execution only (S10 10.6 item 1.3): a request they do not hold is
        denied, and the catch-up has diverged."""
        network = serving(self._network, name)
        execution = request.execution
        if network is not None:
            await mediated(
                network,
                network.begin(
                    name,
                    execution,
                    request.t,
                    Serving(
                        "catch_up",
                        Occurrences.of(exchanges.get(execution, [])),
                        self._bodies.stored,
                    ),
                ),
            )
        try:
            answer = await self._pool.call(host, request, tag=CAUGHT_UP_TAG)
        except HostFailure:
            if network is not None:
                await mediated(network, network.end(name, execution, "failed"))
                missed = _missed(network, name, execution)
                if missed is not None:
                    raise missed from None
            raise
        if network is not None:
            await mediated(network, network.end(name, execution, "advanced"))
            missed = _missed(network, name, execution)
            if missed is not None:
                raise missed
        return answer

"""Real hosts for the checks: a process pool whose handles can be varied, and the
re-execution of the calls that a run journaled.

A run's journal holds, for each component, the calls it made and the results it gave
(S10 10.6). `scripts` rebuilds them; `Execution` runs one script on fresh hosts of the
same component, through the same `ProcessHosts` and host protocol as a run, and
compares every result with the journaled one. With `capture`, it captures after
`initialize` and after every call; `from_boundary` restores a fresh host from such a
capture, captures it again (the second capture must equal the first) and runs the rest
of the script on it.
"""

from __future__ import annotations

import hashlib
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import zip_longest
from pathlib import Path
from typing import cast

from awere.attempt.catchup import Initialize, Replay, Script, build_script, chain
from awere.attempt.hosts import (
    EvidenceSink,
    HostFailure,
    Launch,
    ObjectStore,
    RestoreRefused,
)
from awere.attempt.records import result_difference
from awere.attempt.snapshots import (
    BinaryEntry,
    Entries,
    Entry,
    JsonEntry,
    entry_cited_object,
    snapshot_entry_ids,
)
from awere.attempt.store import RunStore
from awere.base.canonical import canonical_bytes
from awere.base.generated import host_protocol_1 as wire
from awere.component_conformance.jobs import finish_on_cancel
from awere.component_conformance.run import SuiteLauncher
from awere.directories.capture import Budget
from awere.directories.tree import DirectoryRefused, object_of, raw_name, read_hierarchy
from awere.localrun.hosts import ProcessHost, ProcessHosts
from awere.localrun.network import ServedAgain
from awere.schedule.model import CallRequest, InputView, Result
from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError, ObjectNotFoundError

TAG = "conformance"
GZIP_MEDIA_TYPE = "application/gzip"
"""The media type of compressed binary entries in the Python state format.

The conformance search reads decompressed bytes.
"""


class _Search:
    """Finds any of several texts in bytes that arrive in chunks."""

    def __init__(self, texts: Sequence[str]) -> None:
        self._needles = {text.encode("utf-8"): text for text in texts}
        self._keep = max(len(needle) for needle in self._needles) - 1
        self._carry = b""
        self.found: set[str] = set()

    def feed(self, data: bytes) -> None:
        if not data:
            return
        window = self._carry + data
        for needle, text in self._needles.items():
            if text not in self.found and needle in window:
                self.found.add(text)
        self._carry = window[-self._keep :] if self._keep else b""


@dataclass(frozen=True)
class Variant:
    """Non-causal handles to vary (S4 4.14): none of them may change a result."""

    execution_prefix: str = ""
    workspace: Mapping[str, str] = field(default_factory=dict)
    scratch_suffix: str = ""
    rename_inputs: bool = False

    @property
    def varied(self) -> bool:
        return bool(self.execution_prefix or self.workspace or self.rename_inputs)


VARIED = Variant(
    execution_prefix="other-",
    workspace={"data": "/conformance/workspace"},
    rename_inputs=True,
)


def _discard(evidence: object) -> None:
    return None


@dataclass
class ConformanceHosts(ProcessHosts):
    """The run's process pool, with an environment that a check can vary."""

    variant: Variant = field(default_factory=Variant)

    async def _bundle(self, package_digest: str) -> tuple[Path, Path]:
        # Unpacking runs in a thread. Join it before removing a pool's code.
        return await finish_on_cancel(super()._bundle(package_digest))

    async def launch(self, launch: Launch) -> ProcessHost:
        try:
            return await super().launch(launch)
        except HostFailure:
            raise
        except BaseException:
            if isinstance(self.launcher, SuiteLauncher):
                await finish_on_cancel(self.launcher.cleanup())
            raise

    async def _end(self, host: ProcessHost) -> None:
        try:
            await finish_on_cancel(super()._end(host))
        except Exception:
            if isinstance(self.launcher, SuiteLauncher):
                await finish_on_cancel(self.launcher.cleanup())
            raise

    def attach(
        self, objects: ObjectStore, evidence: EvidenceSink | None = None
    ) -> None:
        """Use `objects` for the objects that hosts exchange. The evidence of the
        re-executed calls is not kept: the run's own journal has the original."""
        super().attach(objects, evidence or _discard)

    def _environment(self, host: ProcessHost) -> wire.Environment:
        return wire.Environment(
            scratch=host.handle.component_scratch,
            workspace=dict(self.variant.workspace),
        )


def scripts(store: RunStore, names: Sequence[str]) -> dict[str, Script]:
    """The journaled calls of each instance, from the last attempt of a run."""
    attempts = dict(store.attempts())
    attempt_id, _ = store.attempts()[-1]
    records = store.read(attempt_id)
    stop = records[-1][0]
    return {
        name: build_script(
            store,
            name,
            chain(store, attempts, attempt_id, stop, name),
            snapshot=None,
            fidelity={},
        )
        for name in names
    }


@dataclass
class Boundary:
    """The state between two calls: a capture and the component's τ there."""

    index: int
    """0 is right after `initialize`; k is after the k-th call."""
    entries: Entries
    tau: int
    directories: Mapping[str, CitedObjectReference] = field(default_factory=dict)


@dataclass
class Outcome:
    """What running a script showed: the first difference or failure, and captures."""

    problem: str | None = None
    """A host failure, or the first result that differs from the journaled one."""
    capture_problem: str | None = None
    """A `capture` that failed (the run of the script stops there)."""
    boundaries: list[Boundary] = field(default_factory=list)
    calls: int = 0
    leak: str | None = None
    """A capture that holds a non-causal handle of a varied run (S4 4.14)."""


def text_of(failure: HostFailure) -> str:
    detail = f" ({failure.code})" if failure.code else ""
    return f"{failure.failure_class}{detail}: {failure.message}"


def _input_id(identifier: str) -> str:
    return "n-" + hashlib.sha256(identifier.encode()).hexdigest()[:16]


def varied_request(
    request: CallRequest, variant: Variant
) -> tuple[CallRequest, dict[str, str]]:
    """The call with other non-causal handles: another execution id, other input ids."""
    renamed = {item.id: _input_id(item.id) for item in request.inputs}
    inputs: tuple[InputView, ...] = request.inputs
    if variant.rename_inputs:
        inputs = tuple(replace(item, id=renamed[item.id]) for item in request.inputs)
    execution = variant.execution_prefix + request.execution
    return replace(request, execution=execution, inputs=inputs), {
        new: old for old, new in renamed.items()
    }


def restore_reply_ids(result: Result, original: Mapping[str, str]) -> Result:
    """A reply names the input it answers; map renamed ids back before comparing."""
    if not original:
        return result
    outputs = tuple(
        replace(output, reply_to=original.get(output.reply_to, output.reply_to))
        if output.reply_to is not None
        else output
        for output in result.outputs
    )
    return replace(result, outputs=outputs)


class Execution:
    """Runs a script on fresh hosts through one pool."""

    def __init__(
        self,
        pool: ConformanceHosts,
        launch: Launch,
        script: Script,
        network: ServedAgain | None = None,
    ) -> None:
        self.pool = pool
        self.network = network if network and network.serves(launch.instance) else None
        """The subject run's network, served again from its records: each call's
        requests get the exchanges of the execution it repeats."""
        self.launch = launch if self.network is None else self.network.launch(launch)
        self.script = script
        self.renamed: dict[str, str] = {}
        """New input id -> journaled input id, over the calls made so far."""
        self.handles: set[str] = set()
        """The execution ids that the varied calls so far used. Input ids are not
        among them: a reply names the input it answers, so state may hold one."""

    async def _end(self, host: ProcessHost | None, *, graceful: bool) -> None:
        if host is None:
            return
        if graceful:
            await self.pool.close(host, TAG)
        else:
            await self.pool.terminate(host)

    async def run(self, *, capture: bool = False, compare: bool = True) -> Outcome:
        """Initialize a fresh host and run every journaled call on it.

        With `capture`, capture after `initialize` and after every call. Without
        `compare`, a result that differs from the journaled one is not a problem.
        """
        return await self._run(restore_from=None, capture=capture, compare=compare)

    async def from_boundary(self, boundary: Boundary, *, rest: bool = True) -> Outcome:
        """Restore a fresh host from `boundary`, capture it again (the capture must
        equal `boundary`'s) and, with `rest`, run the calls that follow it."""
        return await self._run(
            restore_from=boundary, capture=False, compare=True, rest=rest
        )

    async def _run(
        self,
        *,
        restore_from: Boundary | None,
        capture: bool,
        compare: bool,
        rest: bool = True,
    ) -> Outcome:
        outcome = Outcome()
        host: ProcessHost | None = None
        graceful = False
        try:
            launch = self.launch
            if restore_from is not None:
                launch = replace(launch, directories=restore_from.directories)
            host = await self.pool.launch(launch)
            if self.network is not None:
                await self.network.launched(self.launch.instance, host)
            start = 0
            if restore_from is not None:
                answer = await self.pool.restore(
                    host, restore_from.entries, restore_from.tau
                )
                if isinstance(answer, RestoreRefused):
                    outcome.problem = (
                        f"restore refused its own snapshot: {answer.reason}"
                    )
                    return outcome
                start = restore_from.index + 1
                outcome.problem = await self._recapture(host, restore_from)
                if outcome.problem is not None or not rest:
                    graceful = outcome.problem is None
                    return outcome
            tau = 0
            for index, step in enumerate(self.script.steps):
                if index < start:
                    continue
                if isinstance(step, Initialize):
                    tau = step.t0
                    timers = await self.pool.initialize(host, step.t0)
                    if sorted((t.id, t.at) for t in timers) != sorted(
                        (t.id, t.at) for t in step.timers
                    ):
                        outcome.problem = (
                            "initialize returned other timers: "
                            f"{[(t.id, t.at) for t in timers]} against "
                            f"{[(t.id, t.at) for t in step.timers]}"
                        )
                        return outcome
                else:
                    assert isinstance(step, Replay)
                    tau = (
                        step.expected.t_end
                        if step.expected.t_end is not None
                        else step.request.t
                    )
                    problem = await self._call(host, step)
                    if problem is not None and compare:
                        outcome.problem = problem
                        return outcome
                    outcome.calls += 1
                if capture:
                    try:
                        captured = await self.pool.capture(host)
                        await self.pool.captured_ok(host)
                    except HostFailure as failure:
                        outcome.capture_problem = text_of(failure)
                        return outcome
                    entries = cast(Entries, dict(captured.entries))
                    outcome.boundaries.append(
                        Boundary(index, entries, tau, dict(captured.directories))
                    )
                    if outcome.leak is None and self.pool.variant.varied:
                        outcome.leak = self._leak(host, outcome.boundaries[-1])
            graceful = True
        except HostFailure as failure:
            outcome.problem = text_of(failure)
        finally:
            await self._end(host, graceful=graceful)
        return outcome

    async def _recapture(self, host: ProcessHost, boundary: Boundary) -> str | None:
        """Capture the restored host: the capture must be that of `boundary`."""
        try:
            captured = await self.pool.capture(host)
            await self.pool.captured_ok(host)
        except HostFailure as failure:
            return f"capture after restore: {text_of(failure)}"
        second = cast(Entries, dict(captured.entries))
        difference = entries_difference(boundary.entries, second)
        if difference is None:
            difference = self._directory_difference(
                boundary.directories, captured.directories
            )
        if difference is None:
            return None
        return (
            f"a second capture, after the restore, differs from the first: {difference}"
        )

    def _directory_difference(
        self,
        first: Mapping[str, CitedObjectReference],
        second: Mapping[str, CitedObjectReference],
    ) -> str | None:
        for path in sorted(first.keys() | second.keys()):
            before, after = first.get(path), second.get(path)
            if before == after:
                continue
            if before is None or after is None:
                return f"the captured directory {path!r} is present in only one capture"
            assert self.pool.objects is not None
            try:
                # Restore deliberately omits socket nodes (S5 5.7.4).
                a = read_hierarchy(self.pool.objects, before)
                b = read_hierarchy(self.pool.objects, after)
                kept_a = (node for node in a.nodes() if node["kind"] != "socket")
                kept_b = (node for node in b.nodes() if node["kind"] != "socket")
                if any(
                    canonical_bytes(left) != canonical_bytes(right)
                    for left, right in zip_longest(kept_a, kept_b)
                ):
                    return f"the contents or permissions of directory {path!r} changed"
            except (
                DirectoryRefused,
                ObjectNotFoundError,
                ObjectIntegrityError,
                OSError,
            ) as error:
                return f"could not compare directory {path!r}: {error}"
        return None

    def _leak(self, host: ProcessHost, boundary: Boundary) -> str | None:
        """A non-causal handle of this varied run that the capture holds: another
        execution id, workspace path or scratch directory."""
        variant = self.pool.variant
        handles = set(self.handles) | set(variant.workspace.values())
        handles.update((str(host.handle.scratch), host.handle.component_scratch))
        needles = sorted(handle for handle in handles if handle)
        index = boundary.index
        for key, entry in sorted(boundary.entries.items()):
            try:
                found = self._handle_in(entry, needles)
            except Exception:  # noqa: BLE001 - any failure to read means the check cannot run
                return (
                    f"the capture after call {index} holds the entry {key!r}, "
                    "which cannot be read to check it for non-causal handles"
                )
            if found is not None:
                return (
                    f"the capture after call {index} holds the non-causal "
                    f"handle {found!r} in its entry {key!r}"
                )
        if not boundary.directories or not needles:
            return None
        budget = Budget(self.pool.lock.snapshot_directory_bytes)
        for path, reference in sorted(boundary.directories.items()):
            try:
                found = self._directory_handle(reference, needles, budget)
            except (
                DirectoryRefused,
                ObjectNotFoundError,
                ObjectIntegrityError,
                OSError,
            ):
                return (
                    f"the capture after call {index} holds directory {path!r}, "
                    "which cannot be read to check it for non-causal handles"
                )
            if found is not None:
                return (
                    f"the capture after call {index} holds the non-causal "
                    f"handle {found!r} in its directory {path!r}"
                )
        return None

    def _directory_handle(
        self, reference: CitedObjectReference, handles: Sequence[str], budget: Budget
    ) -> str | None:
        """Search the validated tree without following links or joining file streams."""
        assert self.pool.objects is not None
        tree = read_hierarchy(self.pool.objects, reference)
        needles = [(handle.encode(), handle) for handle in handles]
        for node in tree.nodes():
            path = str(node["path"])
            for text in (path, str(node.get("target", ""))):
                data = raw_name(text)
                for needle, handle in needles:
                    if needle in data:
                        return handle
            if node["kind"] == "file":
                file = object_of(node)
                assert file.size is not None
                budget.spend(path, file.size)
                search = _Search(handles)
                with self.pool.objects.open(file) as reader:
                    for chunk in reader.chunks():
                        search.feed(chunk)
                if search.found:
                    return min(search.found)
        return None

    def _handle_in(self, entry: Entry, handles: Sequence[str]) -> str | None:
        """The first of `handles` that the content of `entry` holds, or None.

        A binary entry is read in a stream, never whole. The content of a gzip
        entry (a host may pack small payloads into gzip-compressed groups) is
        searched decompressed as well as raw.
        """
        if not handles:
            return None
        if isinstance(entry, JsonEntry):
            text = canonical_bytes(entry.value).decode("utf-8", "replace")
            return next((handle for handle in handles if handle in text), None)
        assert isinstance(entry, BinaryEntry) and self.pool.objects is not None
        raw = _Search(handles)
        unpacked = _Search(handles) if entry.media_type == GZIP_MEDIA_TYPE else None
        inflate = zlib.decompressobj(16 + zlib.MAX_WBITS)
        cited_object = entry_cited_object(entry.digest, entry.size, entry.media_type)
        with self.pool.objects.open(cited_object) as reader:
            for chunk in reader.chunks():
                raw.feed(chunk)
                if unpacked is None:
                    continue
                try:
                    for offset in range(0, len(chunk), 65536):
                        data = chunk[offset : offset + 65536]
                        while data:
                            if inflate.eof:
                                data = data.lstrip(b"\0")
                                if not data:
                                    break
                                inflate = zlib.decompressobj(16 + zlib.MAX_WBITS)
                            unpacked.feed(inflate.decompress(data, 1 << 20))
                            data = (
                                inflate.unused_data
                                if inflate.eof
                                else inflate.unconsumed_tail
                            )
                except zlib.error:
                    unpacked = None  # not gzip after all: the raw search stands
        found = raw.found | (set() if unpacked is None else unpacked.found)
        return min(found) if found else None

    async def _call(self, host: ProcessHost, step: Replay) -> str | None:
        request, original = varied_request(step.request, self.pool.variant)
        self.handles.add(request.execution)
        # A reply may name an input of an earlier call: keep every renaming.
        self.renamed.update(original)
        network, name = self.network, self.launch.instance
        if network is None:
            answer = await self.pool.call(host, request, tag=TAG)
        else:
            await network.begin(
                name, request.execution, step.request.execution, request.t
            )
            try:
                answer = await self.pool.call(host, request, tag=TAG)
            except HostFailure:
                diverged = await network.end(name, request.execution, "failed")
                if diverged is not None:
                    return f"call {step.request.execution} at {step.request.t} ticks: {diverged}"
                raise
            diverged = await network.end(name, request.execution, "advanced")
            if diverged is not None:
                return f"call {step.request.execution} at {step.request.t} ticks: {diverged}"
        result = restore_reply_ids(answer.result, self.renamed)
        difference = result_difference(step.expected, result)
        if difference is None:
            return None
        return (
            f"call {step.request.execution} at {step.request.t} ticks gave another "
            f"{difference}: {_result_text(result, difference)} against the journaled "
            f"{_result_text(step.expected, difference)}"
        )


def entries_difference(first: Entries, second: Entries) -> str | None:
    """How two captures differ (by entry id), or None if they are identical."""
    before, after = snapshot_entry_ids(first), snapshot_entry_ids(second)
    if before == after:
        return None
    added = sorted(set(after) - set(before))
    missing = sorted(set(before) - set(after))
    changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
    parts = [
        f"{role} {names[:5]}{' ...' if len(names) > 5 else ''}"
        for role, names in (
            ("entries changed:", changed),
            ("entries only in the second:", added),
            ("entries only in the first:", missing),
        )
        if names
    ]
    return "; ".join(parts)


def _result_text(result: Result, member: str) -> str:
    value = {
        "outputs": [(o.port, o.value) for o in result.outputs],
        "timers": [(t.id, t.at) for t in result.timers],
        "cancel": list(result.cancel),
        "wake_on": result.wake_on,
        "end": result.end,
        "t_end": result.t_end,
    }[member]
    text = str(value)
    return text if len(text) <= 120 else text[:117] + "..."


def spool_directory(work: Path, name: str) -> Path:
    directory = work / name
    directory.mkdir(parents=True, exist_ok=True)
    return directory

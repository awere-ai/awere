"""Archive fixtures built from real contract 1.0 runs (switch-over step 5).

`real_run` drives SDK host processes through `run_local`: scheduled checkpoints,
a component failure that the run retries after catch-up, objects passed between
hosts and evidence that carries a marker. Tests can enable data protection.
`paged_run` drives the in-process harness through the run controller; its hosts
capture binary entries (large objects that change a little between captures).

Both leave a working store (`Fixture.store`) that `create_run_export`
turns into an archive, plain or encrypted.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, cast

from awere.attempt.hosts import Captured
from awere.attempt.snapshots import BinaryEntry
from awere.attempt.store import RunStore, cited_object_doc
from awere.attempt.values import AttemptEngineering
from awere.base.canonical import canonical_bytes
from awere.base.experiment_layout import STORE
from awere.evidence import EvidenceKind, EvidenceReader
from awere.localrun.run import RunResult, derive_from_file, run_local
from awere.values.common import Sha256Digest
from awere.values.keys import ExportKey, LocalKeyBindings
from tests.support.export_manifest import collapse, expand
from tests.support.run_fakes import FakeHost, FakePool
from tests.support.run_runs import durations_of, pool_for, start_scenario
from tests.support.sdk_examples import resolver as sdk_resolver
from tests.unit.test_sched_properties import FAMILIES

MARKER = "participant-7f3a-name-Erika-Müstermann"
"""Evidence text with a marker that sealing keeps out of plaintext."""
KEY = "5e" * 32
OTHER_KEY = "a7" * 32
TIMEOUT = 120


def export_key(value: str = KEY, slot: str = "export-key") -> ExportKey:
    """The master key of encrypted archives, read from a machine-local binding."""
    return ExportKey(slot, LocalKeyBindings({slot: lambda: value}))


@dataclass(frozen=True)
class Fixture:
    """A finished run: its working store and what the run reported."""

    root: Path
    run_id: str
    result: RunResult | None = None

    @property
    def store(self) -> Path:
        return self.root / STORE


def _instance(component: str, config: object = None, **fields: Any) -> dict[str, Any]:
    return {
        "component": component,
        "config": {} if config is None else config,
        "launch": {"launcher": "local"},
        **fields,
    }


def real_spec(
    marker_file: Path,
    *,
    note: str = MARKER,
    checkpoints: tuple[str, ...] = ("2", "5"),
    fail_at: int = 4,
    end: str = "6",
    annotations: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """chaos fails once, noter records evidence, and source sends objects to sink."""
    config = {"mode": "error", "at": fail_at, "marker": str(marker_file)}
    extra = {} if annotations is None else {"annotations": annotations}
    return {
        "format": "awere.run-spec",
        "version": 1,
        **extra,
        "components": {
            "chaos": {"path": "chaos"},
            "noter": {"path": "noter"},
            "source": {"path": "blob_source"},
            "sink": {"path": "blob_sink"},
        },
        "instances": {
            "chaos": _instance("chaos", config, watchdog={"advance": 1}),
            "noter": _instance("noter", {"name": note}),
            "source": _instance("source"),
            "sink": _instance("sink"),
        },
        "connections": [{"from": "source.blob", "to": "sink.blob"}],
        "options": {
            "isolation": "debug",
            "end": {"logical_end": end},
            "checkpoints": list(checkpoints),
        },
    }


def real_run(
    root: Path,
    run_id: str = "run",
    *,
    protect_data: bool = False,
    **options: Any,
) -> Fixture:
    """A run of real hosts with checkpoints, one failure and retry, objects and evidence."""
    spec = real_spec(root / "fault-marker", **options)
    result = asyncio.run(
        asyncio.wait_for(
            run_local(
                spec,
                sdk_resolver(),
                root,
                run_id=run_id,
                seed=7,
                engineering=AttemptEngineering(backoff_base=0.0),
                protect_data=protect_data,
            ),
            TIMEOUT,
        )
    )
    assert result.state == "succeeded", result.hold
    return Fixture(root, run_id, result)


PAGE = 4096
"""The size of the fixture's pages; the protocol allows up to 8 MiB."""


type FirstCall = Callable[[RunStore, str, str, str], None]


class PagedPool(FakePool):
    """A harness pool whose first instance also captures two binary entries.

    The binary entry `weights` holds three blocks; the first two never change and
    the last changes at every capture (unless `vary` is false), so each capture
    stores a new object; `note` never changes.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.objects: Any = None
        self.captures = 0
        self.owner = ""
        self.vary = True
        self.first_call: FirstCall | None = None
        self.store: RunStore
        self.attempt: str

    async def _call(self, host: FakeHost, request: Any, *, tag: str | None):
        if self.first_call is not None:
            self.first_call(
                self.store, self.attempt, host.launch.instance, request.execution
            )
            self.first_call = None
        return await super()._call(host, request, tag=tag)

    def attach(self, objects: object, evidence: object) -> None:
        self.objects = objects

    async def _capture(self, host: FakeHost) -> Captured:
        captured = await super()._capture(host)
        if host.launch.instance != self.owner:
            return captured
        self.captures += 1
        weights = (
            b"a" * PAGE
            + b"b" * PAGE
            + bytes([self.captures if self.vary else 0]) * PAGE
        )
        stored = self.objects.put(weights, media_type="application/octet-stream")
        blob = b"the byte entry"
        note = self.objects.put(blob, media_type="text/plain")
        entries = dict(captured.entries)
        entries["weights"] = BinaryEntry(stored.digest, len(weights))
        entries["note"] = BinaryEntry(note.digest, len(blob), "text/plain")
        return Captured(entries)


def paged_run(
    root: Path,
    run_id: str = "paged",
    *,
    checkpoints: int = 3,
    vary: bool = True,
    first_call: FirstCall | None = None,
    **growth: int,
) -> Fixture:
    """A harness run with `checkpoints` on-demand checkpoints and paged snapshots."""
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    paged = PagedPool(scenario.make, scenario.groups, durations=durations_of(scenario))
    paged.owner = scenario.spec.instances[0].name
    paged.vary = vary

    async def main() -> None:
        controller = await start_scenario(
            root / STORE, scenario, paged, run_id=run_id, snapshot=names
        )
        paged.store, paged.attempt = controller.store, controller.attempt_id
        if growth:
            assert first_call is None
            paged.first_call = partial(grow, **growth)
        else:
            paged.first_call = first_call
        task = asyncio.create_task(controller.run())
        for _ in range(checkpoints):
            await asyncio.sleep(0)
            await controller.checkpoint()
        await task
        controller.store.close()

    asyncio.run(main())
    return Fixture(root, run_id)


# Archives as files ------------------------------------------------------------------


def members_of(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path, "r") as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def write_members(path: Path, members: dict[str, bytes]) -> Path:
    """Write members as a stored archive, as the exporter does."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in members.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            archive.writestr(info, data)
    return path


def rewrite_content(source: Path, target: Path, change: Any) -> Path:
    """Copy an archive after `change(content)` edited its expanded manifest content.

    The content root is recomputed, so the result is internally consistent: only
    verification of the changed meaning can refuse it.
    """
    import json

    members = members_of(source)
    root = json.loads(members["run-export.json"])
    expand(members, root["content"])
    change(root["content"])
    collapse(members, root["content"])
    root["content_root"] = Sha256Digest.from_bytes(
        canonical_bytes(root["content"])
    ).value
    members["run-export.json"] = canonical_bytes(root)
    return write_members(target, members)


def paused_run(
    root: Path,
    run_id: str = "paused",
    *,
    snapshot: bool = True,
    checkpoint: bool = True,
) -> Fixture:
    """A run paused after a checkpoint and then lost: its journal ends with the checkpoint.

    With `checkpoint` false it is lost right after the pause. With `snapshot` false no component has the `snapshot` capability, so the
    checkpoint holds no state of any instance and a restore refuses it.
    """
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances} if snapshot else set()

    async def main() -> None:
        controller = await start_scenario(
            root / STORE,
            scenario,
            pool_for(scenario),
            run_id=run_id,
            snapshot=names,
        )
        task = asyncio.create_task(controller.run())
        for _ in range(6):
            await asyncio.sleep(0)
        controller.pause()
        await asyncio.sleep(0.01)
        if checkpoint:
            await controller.checkpoint()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        controller.store.close()

    asyncio.run(main())
    return Fixture(root, run_id)


def journal_documents(evidence: EvidenceReader, **filters: Any) -> list[Any]:
    """The documents of an archive's journal records, as untyped nested data."""
    return [
        cast(Any, record.document)
        for record in evidence.records(kind=EvidenceKind.JOURNAL_RECORD, **filters)
    ]


def derive_run(source: Path, target: Path, run_id: str) -> Fixture:
    """Derive a run from a checkpoint file, drive it to its end and leave its store."""

    async def main() -> None:
        run = await derive_from_file(source, target, run_id, sdk_resolver())
        await asyncio.wait_for(run.drive(), TIMEOUT)
        await run.finish()

    asyncio.run(main())
    return Fixture(target, run_id)


def many_checkpoints(root: Path, run_id: str = "many", *, count: int = 20) -> Fixture:
    """A harness run paused and checkpointed `count` times, whose paged state changes each time."""
    scenario = FAMILIES["graph"](2)
    names = {d.name for d in scenario.spec.instances}
    pool = PagedPool(scenario.make, scenario.groups, durations=durations_of(scenario))
    pool.owner = scenario.spec.instances[0].name

    async def main() -> None:
        controller = await start_scenario(
            root / STORE, scenario, pool, run_id=run_id, snapshot=names
        )
        task = asyncio.create_task(controller.run())
        for _ in range(6):
            await asyncio.sleep(0)
        controller.pause()
        await asyncio.sleep(0.01)
        for _ in range(count):
            await controller.checkpoint()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        controller.store.close()

    asyncio.run(main())
    return Fixture(root, run_id)


def lost_twice(root: Path, run_id: str = "twice") -> Fixture:
    """A run lost after a checkpoint, restored from it, and lost again before another.

    Its first attempt's journal ends with the checkpoint, its second attempt's
    does not: two journal streams of one run, with different cuts.
    """
    first = paused_run(root, run_id)

    async def main() -> None:
        controller = await restore_paged(first.store)
        task = asyncio.create_task(controller.run())
        for _ in range(8):
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        controller.store.close()

    asyncio.run(main())
    return first


def starting_restore(store: RunStore) -> dict[str, object]:
    """Metadata for a restore cut before its first journal record."""
    from awere.attempt.preparation import list_checkpoints

    published = list_checkpoints(store)[0].published
    _, payload = store.attempts()[0]
    for key in ("end", "retried", "tags", "violations"):
        payload.pop(key, None)
    payload.update(
        state="starting",
        start={
            "kind": "restored",
            "checkpoint": cited_object_doc(published.object),
            "name": published.checkpoint.name,
            "content_digest": published.content_digest,
        },
    )
    return payload


async def restore_paged(store: Path):
    """Continue a graph fixture from its first checkpoint in a new attempt."""
    from awere.attempt.lockspec import scheduler_spec
    from awere.attempt.preparation import restore_run
    from tests.support.run_fakes import fake_lock, fake_planner, fake_policy

    scenario = FAMILIES["graph"](2)
    spec = scheduler_spec(fake_lock(scenario.spec))
    names = {d.name for d in scenario.spec.instances}
    return await restore_run(
        store,
        _first_checkpoint(store),
        fake_planner(
            spec,
            fake_policy(scenario.spec, snapshot=names),
            pool_for(scenario),
        ),
        sleep=_no_sleep,
    )


async def _no_sleep(seconds: float) -> None:
    del seconds


def _first_checkpoint(store: Path) -> str:
    from awere.attempt.preparation import list_checkpoints

    with RunStore(store, read_only=True) as opened:
        return list_checkpoints(opened)[0].published.checkpoint.name


def grow(
    store: RunStore,
    attempt: str,
    instance: str,
    execution: str,
    *,
    records: int = 0,
    evidence: int = 0,
    object_bytes: int = 0,
    padding: int = 512,
) -> None:
    """Write filler and evidence records during one open advance.

    `evidence` records each own a small record object and, when `object_bytes`
    is positive, one random object of that size. The records are well formed
    for archiving and meaningless for folding: they exist to make journals and
    object tables large.
    """
    from awere.attempt.records import EVIDENCE, PAUSED, Record
    from awere.attempt.store import EVIDENCE_MEDIA

    written = 0
    while written < records:
        count = min(1_000, records - written)
        store.append(
            attempt,
            [
                # A non-normative type: its payload is not decoded (S7B 7B.1).
                Record(PAUSED, {"index": written + i, "body": "x" * padding})
                for i in range(count)
            ],
        )
        written += count
    pending: list[Record] = []
    for index in range(evidence):
        attached = []
        if object_bytes:
            stored = store.storage.objects.put(
                os.urandom(object_bytes), media_type="application/octet-stream"
            )
            attached = ["/page"]
            record = store.put_json(
                {
                    "i": index,
                    "page": {
                        "digest": stored.digest,
                        "media_type": "application/octet-stream",
                        "size": object_bytes,
                    },
                },
                EVIDENCE_MEDIA,
            )
        else:
            record = store.put_json({"i": index}, EVIDENCE_MEDIA)
        pending.append(
            Record(
                EVIDENCE,
                {
                    "instance": instance,
                    "execution": execution,
                    "sequence": index + 1,
                    "tag": None,
                    "record": cited_object_doc(record),
                    "object_pointers": attached,
                },
            )
        )
        if len(pending) == 500:
            store.append(attempt, pending)
            pending = []
    store.append(attempt, pending)


def tree_state(root: Path) -> tuple[tuple[str, str, int, int], ...]:
    """Every file below `root` with its digest, mode and modification time.

    The shared-memory index of a SQLite database is touched by every reader, so
    only its content counts."""
    return tuple(
        (
            str(path.relative_to(root)),
            hashlib.sha256(path.read_bytes()).hexdigest(),
            path.stat().st_mode,
            0 if path.name.endswith("-shm") else path.stat().st_mtime_ns,
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    )

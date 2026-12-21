"""Planning, starting and controlling one run: `read_spec`, `plan`, `start`, `run`,
`restore`, `derive`, `rerun` and the live `Run` (S6 6.6, S10 10.2).

This is the single-run layer: each call names the run directory and the component
pool. The experiment layer (`awere.experiment`) mints run ids and keeps runs,
sources and the pool in an experiment directory.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import TracebackType
from typing import cast

from awere.attempt.changes import replan_result
from awere.attempt.checkpoints import Published
from awere.attempt.preparation import (
    DeriveSource,
    claim_restore,
    latest_lock,
    record_refused_restore,
)
from awere.attempt.recordings import (
    RecordingObjects,
    ResolveRecording,
    load_recordings,
    lock_recordings,
    select_recordings,
)
from awere.attempt.records import CHECKPOINT_PUBLISHED, RecordError
from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from awere.attempt.values import Hold as ControllerHold
from awere.attempt.views import ViewSettingError, parse_views
from awere.base.canonical import JsonValue
from awere.base.experiment_layout import STORE
from awere.base.lock.selectors import NameIndex, NoNames
from awere.base.refusal import Notice, Refusal, RefusalClass, Refused
from awere.base.refusing import refuse
from awere.directories.sources import data_entry
from awere.export.checkpoint_file import open_checkpoint_file
from awere.export.run_export import RunExportError
from awere.export_key import export_key
from awere.localrun.component_pool import PackageResolver
from awere.localrun.credentials import check_credential_overrides
from awere.localrun.options import AttemptOptions
from awere.localrun.plan import commit_components, lock_manifests, release_support
from awere.localrun.run import (
    LocalDerive,
    LocalRestore,
    LocalRun,
    PreparedFresh,
    begin_local_derive,
    begin_local_restore,
    begin_start,
    checkpoint_file_source,
    prepare_local_derive,
    prepare_local_restore,
    prepare_start,
    store_lock,
)
from awere.localrun.run import (
    RunResult as LocalResult,
)
from awere.lock.check_context import DeclaredName
from awere.lock.lock import Lock
from awere.lock.planning import ReferenceResolution
from awere.lock.planning import plan as plan_spec
from awere.lock.runspec import RunSpec
from awere.lock.tags import probe_failure_tags
from awere.runs.changes import Change, engine_changes
from awere.runs.components import PoolLike, resolver_for
from awere.runs.engineering import Engineering, attempt_engineering, spec_engineering
from awere.runs.history import (
    RunHistory,
    open_export_history,
    open_run,
    recording_reader_for,
)
from awere.runs.network import failed_conditions
from awere.runs.spec import read_spec as read_spec
from awere.runs.support import (
    reading,
    run_directory,
    source_kind,
    store_directory,
    version_refusal,
)
from awere.runs.values import (
    Hold,
    RunResult,
    Status,
    failure_of,
    hold_of,
    log_of,
    status_of,
)
from awere.runs.views import CheckpointInfo
from awere.sandbox.planning import missing_image_refusals

type SpecLike = RunSpec | Path | str | Mapping[str, JsonValue]
"""A run spec, or what `read_spec` reads."""


def _views(views: str) -> str:
    """The `--views` setting (S8 8.2), or a refusal."""
    try:
        return parse_views(views).text
    except ViewSettingError as error:
        refuse(
            "views_invalid",
            f"use of the views setting {views!r}",
            str(error),
            "use all, off or sync=K",
        )


@dataclass(frozen=True, slots=True)
class Plan:
    """A planned run: the lock a run spec resolves to, and the planning notices."""

    lock: Lock
    notices: tuple[Notice, ...]
    engineering: Engineering
    """The attempt settings the run spec asks for (S6 6.5); `start` uses them
    unless it is given others."""
    resolver: PackageResolver = field(repr=False, compare=False)
    """Where the lock's packages are: the pool they were copied into."""
    network: tuple[DeclaredName, ...] = ()
    """What each instance and group declares on the network: name, route and target,
    needs, their positions and where their placeholders go (S9 9.6.2)."""
    references: tuple[ReferenceResolution, ...] = ()
    _recordings: Mapping[str, RecordingObjects] = field(
        default_factory=dict, repr=False, compare=False
    )


def _base(spec: SpecLike, base: Path | str | None) -> Path | None:
    """The directory that the spec's component paths are relative to: `base`, else
    the directory of the spec file."""
    if base is not None:
        return Path(base)
    if isinstance(spec, (str, Path)):
        return Path(spec).resolve().parent
    return None


def plan(
    spec: SpecLike,
    pool: PoolLike,
    *,
    base: Path | str | None = None,
    seed: int | None = None,
    credential_ids: Collection[str] = (),
) -> Plan:
    """Plan a run spec into a lock (S6 6.2); nothing is started.

    Component paths are relative to `base`, by default the spec file's directory;
    each package they name is copied into `pool` (the `components/` directory of an
    experiment directory). A component named by digest must be in the pool. Without a
    pool, paths are planned in place and digests are refused. Planning resolves schemas
    from the built-ins and the experiment’s schema pool.

    `seed` fixes the same-instant seed when the spec sets none (it is refused when
    the spec sets one); otherwise one is drawn and recorded in the lock.

    `credential_ids` checks override ids against grants without reading values.

    Raises:
        Refused: the run spec breaks its format (see `read_spec`), `seed` is given
            and the spec sets one, or planning
            refused it; each refusal says what was stopped, why, the fix and its
            class (S10 10.12). Planning refuses a `real_time` clock.
    """
    return plan_specification(
        spec, pool, base=base, seed=seed, credential_ids=credential_ids
    )


def plan_specification(
    spec: SpecLike,
    pool: PoolLike,
    *,
    base: Path | str | None = None,
    seed: int | None = None,
    credential_ids: Collection[str] = (),
    read_index: Callable[[], NameIndex] = NoNames,
    resolve_recording: ResolveRecording | None = None,
    publish: bool = True,
) -> Plan:
    read = spec if isinstance(spec, RunSpec) else read_spec(spec)
    if seed is not None and read.options.seed is not None:
        refuse(
            "seed_ignored",
            f"planning with seed {seed}",
            f"the run spec sets options.seed ({read.options.seed}), and a "
            "seed given here would be ignored",
            "leave out --seed, or remove options.seed from the run spec",
        )
    if read.options.clock.kind == "real_time":
        refuse(
            "real_time_unsupported",
            "planning a run with the real_time clock",
            "real-time runs are not implemented",
            "use the logical clock",
        )
    resolver = resolver_for(pool, _base(spec, base))
    planned = plan_spec(
        read,
        resolver,
        support=release_support(),
        seed_source=None if seed is None else (lambda: seed),
        read_index=read_index,
    )
    if planned.lock is None:
        raise Refused(*planned.refusals)
    lock, recordings = lock_recordings(planned.lock, resolve_recording)
    check_credential_overrides(lock, credential_ids)
    missing_images = missing_image_refusals(planned.lock, resolver.manifests())
    if missing_images:
        raise Refused(*missing_images)
    _check_pool_data(lock, resolver)
    if publish:
        commit_components(resolver)
    return Plan(
        lock,
        planned.notices,
        spec_engineering(planned.engineering),
        resolver,
        planned.network,
        planned.references,
        recordings,
    )


def _check_pool_data(lock: Lock, resolver: PackageResolver) -> None:
    targets = {
        str(source["digest"])
        for item in (*lock.instances.values(), *lock.dynamic_instances)
        for source in item.data_bindings.values()
        if "path" not in source
    }
    if not targets:
        return
    pool = resolver.data_view()
    for digest in sorted(targets):
        entry = data_entry(pool, digest)
        try:
            present = entry is not None and not entry.is_symlink() and entry.is_dir()
        except OSError:
            present = False
        if not present:
            refuse(
                "data_unavailable",
                "checking the run's data",
                f"{digest} is not in the experiment's data pool",
                "add the directory with `awere install --data DIR`",
            )


class Run:
    """One live attempt of a run, in this process (S10 10.2).

    `start`, `restore` and `derive` return one. `drive` runs the attempt until
    it ends or holds; the other commands may be called while `drive` is awaited,
    for example from a console task. End with `finish`, which closes the store.

    A `Run` is an asynchronous context manager: leaving the block ends the
    attempt (`finish`), and leaving it with an error first stops the calls in
    flight at once, so that a failure does not orphan the hosts.
    """

    _local: LocalRun
    _result: RunResult | None

    def __init__(self) -> None:
        raise TypeError("a Run is returned by start, restore or derive")

    @classmethod
    def from_local(cls, local: LocalRun) -> Run:
        """The run that drives `local` (the library's constructor)."""
        run = object.__new__(cls)
        run._local = local
        run._result = None
        return run

    async def __aenter__(self) -> Run:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._result is not None:
            return
        if exc is None:
            await self.finish()
            return
        if self.end_state is None:
            with contextlib.suppress(Refused):
                self.stop(now=True)
        with contextlib.suppress(Exception):
            await self.finish()

    @property
    def run_id(self) -> str:
        return self._local.controller.run_id

    @property
    def root(self) -> Path:
        """The run directory."""
        return self._local.root

    @property
    def lock(self) -> Lock:
        return self._local.lock

    @property
    def notices(self) -> tuple[Notice, ...]:
        """The planning notices (empty for a restore or derive)."""
        return self._local.notices

    @property
    def hold(self) -> Hold | None:
        """The hold the attempt is in, if any."""
        return hold_of(self._local.controller.hold)

    @property
    def end_state(self) -> str | None:
        """`succeeded`, `failed` or `stopped` once the attempt ended, else None."""
        return self._local.controller.end_state

    async def drive(self, on_hold: Callable[[Hold], None] | None = None) -> Hold | None:
        """Drive the attempt until it ends (None; see `end_state`) or holds (the hold).

        A hold is resolved with `resume`, or ended with `stop`. A hold that
        expires (the `unattended` preset, S10 10.4) is not returned: `drive` goes on
        until it is resumed or its time passes and the attempt ends as failed.
        `on_hold` is called with each hold as the attempt comes to rest in it.
        """
        notify = None
        if on_hold is not None:
            callback = on_hold

            def notify(hold: ControllerHold) -> None:
                callback(cast(Hold, hold_of(hold)))

        await self._local.drive(notify)
        return self.hold if self.end_state is None else None

    def pause(self) -> None:
        """Stop dispatching; calls in flight complete."""
        self._local.controller.pause()

    async def resume(self) -> None:
        """Continue a paused or held attempt (a failed call is retried).

        Raises:
            Refused: nothing to resume, or the hold cannot be resumed.
        """
        await self._local.controller.resume()

    async def checkpoint(self) -> CheckpointInfo:
        """Take an on-demand checkpoint now (S4 4.11.2).

        Raises:
            Refused: the attempt ended, or a component failed while captured.
        """
        controller = self._local.controller
        published = await controller.checkpoint()
        checkpoint = published.checkpoint
        sequence = 0
        for number, record in controller.store.iterate(
            checkpoint.attempt_id, cast(int, checkpoint.journal.get("sequence", 1))
        ):
            if (
                record.record_type == CHECKPOINT_PUBLISHED
                and record.payload["content_digest"] == published.content_digest
            ):
                sequence = number
                break
        return CheckpointInfo(
            name=checkpoint.name,
            content_digest=published.content_digest,
            kind=checkpoint.kind,
            attempt=checkpoint.attempt_id,
            sequence=sequence,
            cut=checkpoint.cut,
        )

    def stop(self, *, now: bool = False) -> None:
        """End the attempt with a user stop; no checkpoint is taken. `now` ends
        the calls in flight instead of waiting for them."""
        self._local.controller.stop(now=now)

    def status(self) -> Status:
        """The frontier, holds, pending ends and violations of the attempt."""
        return status_of(self._local.controller.inspect())

    async def finish(self, *, abandon: bool = False) -> RunResult:
        """Stop a held attempt, close the store and report what the run left.

        With `abandon`, a held attempt that nobody is left to resume ends as
        failed (class `hold_abandoned`, after a failure-boundary checkpoint)
        instead of as a user stop. Calling it again returns the same result."""
        if self._result is None:
            self._result = _result_of(await self._local.finish(abandon=abandon))
        return self._result


def _result_of(result: LocalResult) -> RunResult:
    """The value of a local run's result."""
    failures = {name: failure_of(f) for name, f in result.failures.items()}
    if failures and result.root is not None:
        with open_run(result.root) as history:
            attempts = history.attempts()
            latest = attempts[-1].id if attempts else None
            pairs = {
                (name, f.execution)
                for name, f in failures.items()
                if f.execution is not None
            }
            settlements = failed_conditions(
                (p for a, p in history.iter_network() if a == latest), pairs
            )
            failures = {
                name: replace(f, conditions=settlements.get((name, f.execution), ()))
                for name, f in failures.items()
            }
    return RunResult(
        state=result.state,
        lock=result.lock,
        notices=result.notices,
        stored=result.stored,
        end=result.end,
        evidence=tuple(result.evidence),
        failures=failures,
        logs={
            name: tuple(log_of(c) for c in logs) for name, logs in result.logs.items()
        },
        hold=hold_of(result.hold),
        root=result.root,
        code_changed=result.code_changed,
    )


def _new_directory(run_dir: Path | str) -> Path:
    root = Path(run_dir)
    if store_directory(root) is not None:
        refuse(
            "run_exists",
            f"start of a run in {root}",
            "the directory already holds a run, and a directory holds one run",
            "choose a new directory, or `restore` or `derive` from this one",
        )
    return root


def _default_run_id(root: Path, command: str = "start") -> str:
    name = root.resolve().name
    if not name:
        refuse(
            "run_id_invalid",
            f"{command} of a run in {root}",
            "the directory has no name to take the run id from",
            "pass `run_id`",
        )
    return name


def _check_seed(spec_or_plan: SpecLike | Plan, seed: int | None) -> None:
    if isinstance(spec_or_plan, Plan) and seed is not None:
        refuse(
            "seed_fixed",
            "start of a planned run with a seed",
            "the seed is fixed when the run is planned and recorded in the lock",
            "plan with `seed=`, or start the spec with `seed=`",
            RefusalClass.VALIDITY,
        )


async def start(
    spec_or_plan: SpecLike | Plan,
    run_dir: Path | str,
    *,
    pool: PoolLike = None,
    base: Path | str | None = None,
    run_id: str | None = None,
    seed: int | None = None,
    engineering: Engineering | None = None,
    options: AttemptOptions = AttemptOptions(),
) -> Run:
    """Plan (unless given a `Plan`) and start the first attempt of a run in `run_dir`.

    `run_dir` is the run directory: it receives the run's working store and the
    hosts' working files, and holds exactly one run. `run_id` defaults to the
    directory's name. A spec is planned with `pool` and `base` as `plan` does; a
    `Plan` runs the packages it was planned with. `engineering` defaults to the run spec's settings
    (S6 6.5).
    `seed` applies when planning a spec. `options` are the invocation's credential
    values, sandbox request and views setting (`all`, `off` or `sync=K`, K the least
    logical seconds between two `sync` views kept per instance and format, S8 8.2).

    Raises:
        Refused: the run spec or planning was refused, the directory holds a
            run, or `seed` is given with a `Plan` (its seed is fixed).
    """
    root = _new_directory(run_dir)
    _, prepared = prepare_run(
        spec_or_plan,
        root,
        pool=pool,
        base=base,
        seed=seed,
        engineering=engineering,
        options=options,
    )
    local = await begin_start(
        prepared,
        root,
        _default_run_id(root) if run_id is None else run_id,
    )
    return Run.from_local(local)


def prepare_run(
    spec_or_plan: SpecLike | Plan,
    root: Path,
    *,
    pool: PoolLike = None,
    base: Path | str | None = None,
    seed: int | None = None,
    engineering: Engineering | None = None,
    options: AttemptOptions = AttemptOptions(),
    read_index: Callable[[], NameIndex] = NoNames,
    plan_only: bool = False,
    resolve_recording: ResolveRecording | None = None,
) -> tuple[Plan, PreparedFresh]:
    _check_seed(spec_or_plan, seed)
    options = replace(options, views=_views(options.views))
    if isinstance(spec_or_plan, Plan):
        planned = spec_or_plan
        _check_pool_data(planned.lock, planned.resolver)
    else:
        planned = plan_specification(
            spec_or_plan,
            pool,
            base=base,
            seed=seed,
            read_index=read_index,
            publish=False,
            resolve_recording=resolve_recording,
        )
    attempt = attempt_engineering(
        planned.engineering if engineering is None else engineering,
        planned.lock.timebase,
    )
    assert attempt is not None
    prepared = prepare_start(
        planned.lock,
        planned.notices,
        attempt,
        planned.resolver,
        root,
        options=options,
        plan_only=plan_only,
        recording_objects=planned._recordings,
    )
    return planned, prepared


def run(
    spec_or_plan: SpecLike | Plan,
    run_dir: Path | str,
    *,
    pool: PoolLike = None,
    base: Path | str | None = None,
    run_id: str | None = None,
    seed: int | None = None,
    engineering: Engineering | None = None,
    timeout: float | None = None,
    options: AttemptOptions = AttemptOptions(),
) -> RunResult:
    """Plan, start and drive a run to its end or a hold, then report (blocking).

    A hold stops the run (`RunResult.hold`). Use `start` to resume holds or to
    control the run. Not callable from a running event loop. Arguments as for
    `start`.

    Raises:
        Refused: as for `start`.
        TimeoutError: `timeout` seconds passed before the attempt ended or held;
            the attempt was stopped.
    """
    _check_seed(spec_or_plan, seed)

    async def main() -> RunResult:
        async with await start(
            spec_or_plan,
            run_dir,
            pool=pool,
            base=base,
            run_id=run_id,
            seed=seed,
            engineering=engineering,
            options=options,
        ) as live:
            await asyncio.wait_for(live.drive(), timeout)
            return await live.finish(abandon=True)

    return asyncio.run(main())


async def restore(
    run_dir: Path | str,
    *,
    checkpoint: str,
    pool: PoolLike,
    changes: Sequence[Change] = (),
    engineering: Engineering | None = None,
    options: AttemptOptions = AttemptOptions(),
) -> Run:
    """Start a new attempt of the run in `run_dir` from one of its checkpoints.

    `options.network_choice` holds the source modes of routes and the acknowledgement
    of effects after the checkpoint (S10 10.6.1). `options.views` is the new attempt's
    own setting (S8 8.2); it is not inherited.

    `checkpoint` is a name or a content digest. `changes` is a restore change set
    (S10 10.8): strict rebinds, resolved against `pool`, and non-causal
    settings. It applies to the lock of the latest attempt, and the changed lock
    is planned again with every planning check (S6 6.6), so the new attempt
    records and runs exactly that lock. `engineering` defaults to the settings
    the latest attempt journaled.

    Raises:
        Refused: an earlier attempt still runs, the checkpoint is unknown, a
            change is not allowed on a restore, a restore check fails, or a
            package of the run is not in `pool`.
    """
    options = replace(options, views=_views(options.views))
    root = run_directory(Path(run_dir))
    resolver = resolver_for(pool)
    with reading(f"reading the run in {root}"):
        lock = store_lock(root)
    resolved = engine_changes(changes, resolver, lock)
    attempt = attempt_engineering(engineering, lock.timebase)
    store = RunStore(root / STORE)
    try:
        claim_restore(store, checkpoint)
        with reading(f"reading checkpoint {checkpoint} in {root}"):
            prepared = prepare_local_restore(
                store,
                checkpoint,
                resolver,
                root,
                resolved,
                attempt,
                options,
                on_refused=lambda published, refusals: record_refused_restore(
                    store, published, refusals
                ),
            )
        local = await begin_local_restore(prepared, store, root)
    except BaseException as error:
        store.close()
        if isinstance(error, (RecordError, ValueError)):
            older = version_refusal(error, f"restoring the run in {root}")
            if older is not None:
                raise older from error
        raise
    return Run.from_local(local)


async def derive(
    source: Path | str,
    run_dir: Path | str,
    *,
    checkpoint: str | None = None,
    pool: PoolLike,
    changes: Sequence[Change] = (),
    run_id: str | None = None,
    key: str | None = None,
    engineering: Engineering | None = None,
    options: AttemptOptions = AttemptOptions(),
) -> Run:
    """Create a new run in `run_dir` from a checkpoint of another run.

    `options.network_choice` holds the source modes of routes and the acknowledgement
    of effects after the checkpoint (S10 10.6.1); a `recorded` route serves the
    source's records. `options.views` is the new run's setting (S8 8.2).

    `source` is the run directory of a working store, a checkpoint file, or an
    run export of one run; `checkpoint` names (or gives the digest of) the checkpoint,
    and is `None` only for a checkpoint file, which holds exactly one. The source's
    packages must be in `pool`. `changes` is a derive change set (S10 10.8),
    resolved against `pool`; it applies to the lock the checkpoint was taken under,
    and the changed lock is planned again with every planning check (S6 6.6), so
    the new run records and runs exactly that lock. The new run has a new `run_id`
    (default: the name of `run_dir`, as for `start`); its origin records the
    source. `key` (64 hexadecimal digits) opens an encrypted run export or checkpoint
    file. `engineering` defaults to the settings the checkpoint's attempt journaled
    (`Engineering()` for a checkpoint file).

    Raises:
        Refused: the checkpoint is unknown or not carried, a change is not
            allowed, the run id is the source's, the target holds a run, or a
            package of the run is not in `pool`.
    """
    target = _new_directory(run_dir)
    new_id = _default_run_id(target, "derive") if run_id is None else run_id
    with preparing_derive(
        source,
        target,
        checkpoint=checkpoint,
        pool=pool,
        changes=changes,
        run_id=new_id,
        key=key,
        engineering=engineering,
        options=options,
    ) as prepared:
        local = await begin_local_derive(prepared, target, new_id)
    return Run.from_local(local)


@contextlib.contextmanager
def preparing_derive(
    source: Path | str,
    target: Path,
    *,
    checkpoint: str | None = None,
    pool: PoolLike,
    changes: Sequence[Change] = (),
    run_id: str | None = None,
    key: str | None = None,
    engineering: Engineering | None = None,
    options: AttemptOptions = AttemptOptions(),
    plan_only: bool = False,
) -> Iterator[LocalDerive]:
    options = replace(options, views=_views(options.views))
    origin = Path(source)
    master = export_key(key)
    kind = source_kind(origin)
    if key is not None and kind == "run_directory":
        refuse(
            "key_ignored",
            f"derive from {origin} with a key",
            "a working store is not encrypted, so the key would not be used",
            "leave the key out; it opens an encrypted run export or checkpoint file",
        )
    resolver = resolver_for(pool)

    def prepare(
        derived: DeriveSource, journaled: AttemptEngineering | None = None
    ) -> LocalDerive:
        return prepare_local_derive(
            derived,
            target,
            run_id,
            resolver,
            engine_changes(changes, resolver, derived.lock),
            attempt_engineering(engineering, derived.lock.timebase) or journaled,
            options,
            plan_only=plan_only,
        )

    if kind == "checkpoint_file":
        try:
            with open_checkpoint_file(origin, master) as mounted:
                if checkpoint is not None and checkpoint not in (
                    mounted.name,
                    mounted.content_digest,
                ):
                    refuse(
                        "checkpoint_unknown",
                        f"derive from checkpoint {checkpoint}",
                        f"the checkpoint file holds {mounted.name}",
                        "give that name or digest, or no checkpoint",
                    )
                with reading(f"reading checkpoint file {origin}"):
                    derived = checkpoint_file_source(mounted)
                yield prepare(derived)
        except RunExportError as error:
            raise _checkpoint_file_refusal(error, origin) from error
        return
    if checkpoint is None:
        refuse(
            "checkpoint_required",
            f"derive from {origin}",
            "a working store or a run export holds several checkpoints",
            "name the checkpoint (`awere read checkpoints` lists them)",
        )
    # A working store and an archive give the same source: the checkpoint, its
    # objects and the lock of the attempt that took it.
    with (
        open_run(run_directory(origin))
        if kind == "run_directory"
        else open_export_history(origin, key)
    ) as history:
        derived, journaled = history.derive_source(checkpoint)
        yield prepare(derived, journaled)


def prepare_restoration(
    store: RunStore,
    root: Path,
    checkpoint: str,
    *,
    pool: PoolLike,
    changes: Sequence[Change] = (),
    engineering: Engineering | None = None,
    options: AttemptOptions = AttemptOptions(),
    plan_only: bool = False,
    on_refused: Callable[[Published, Sequence[Refusal]], None] | None = None,
) -> LocalRestore:
    options = replace(options, views=_views(options.views))
    claim_restore(store, checkpoint, inspect=True)
    resolver = resolver_for(pool)
    with reading(f"reading the run in {root}"):
        lock = latest_lock(store)
    with reading(f"reading checkpoint {checkpoint} in {root}"):
        return prepare_local_restore(
            store,
            checkpoint,
            resolver,
            root,
            engine_changes(changes, resolver, lock),
            attempt_engineering(engineering, lock.timebase),
            options,
            plan_only=plan_only,
            on_refused=on_refused,
        )


def _checkpoint_file_refusal(error: RunExportError, origin: Path) -> Refused:
    older = version_refusal(error, f"opening checkpoint file {origin}")
    if older is not None:
        return older
    return Refused(
        Refusal(
            "checkpoint_file_unreadable",
            f"opening checkpoint file {origin}",
            str(error),
            "check the file; an encrypted file needs its key (`--key`)",
            RefusalClass.ENGINEERING,
        )
    )


def source_lock(
    source: Path | str, *, key: str | None = None
) -> tuple[Lock, str, bool]:
    """The lock that a rerun of `source` plans again, the source's run id and its
    recorded protection: the lock of the latest attempt of a run directory or a run export,
    or the lock of a checkpoint file."""
    origin = Path(source)
    master = export_key(key)
    if source_kind(origin) == "checkpoint_file":
        try:
            with open_checkpoint_file(origin, master) as mounted:
                with reading(f"reading checkpoint file {origin}"):
                    derived = checkpoint_file_source(mounted)
                    return derived.lock, derived.run_id, derived.protect_data
        except RunExportError as error:
            raise _checkpoint_file_refusal(error, origin) from error
    with open_run(origin, key=key) as history:
        return history.lock(), history.run_id, history.protect_data


async def rerun(
    source: Path | str,
    run_dir: Path | str,
    *,
    pool: PoolLike,
    run_id: str | None = None,
    key: str | None = None,
    engineering: Engineering | None = None,
    options: AttemptOptions = AttemptOptions(),
) -> Run:
    """Start a new run in `run_dir` from the lock of another run (`source`: a run
    directory, a run export or a checkpoint file), planned again with the packages
    of `pool` and every planning check (S6 6.6). The timebase and the same-instant
    seed are the lock's. The new run starts fresh; it is not derived, so it has no
    origin; its run record names the source in `rerun_of` (`run_id` and `lock_digest`),
    and lineage does not follow it. It inherits the source's protection.

    Raises:
        Refused: the source cannot be read or uses an unsupported format version,
            a package of its lock is missing from `pool`, or the lock no longer plans.
    """
    root = _new_directory(run_dir)
    prepared, inherited = prepare_rerun(
        source, root, pool=pool, key=key, engineering=engineering, options=options
    )
    local = await begin_start(
        prepared,
        root,
        _default_run_id(root) if run_id is None else run_id,
        protect_data=inherited,
    )
    return Run.from_local(local)


def prepare_rerun(
    source: Path | str,
    root: Path,
    *,
    pool: PoolLike,
    key: str | None = None,
    engineering: Engineering | None = None,
    options: AttemptOptions = AttemptOptions(),
    plan_only: bool = False,
    verify_import: Callable[[Lock, str], None] | None = None,
) -> tuple[PreparedFresh, bool]:
    """Prepare a fresh attempt and verify an immutable run export once."""
    export_key(key)
    imported = source_kind(Path(source)) == "run_export"
    checks = ()
    with contextlib.ExitStack() as lifetime:
        if imported:
            history = lifetime.enter_context(open_run(source, key=key))
            lock, source_id, inherited = (
                history.lock(),
                history.run_id,
                history.protect_data,
            )
            if verify_import is not None:
                verify_import(lock, source_id)
        else:
            lock, source_id, inherited = source_lock(source, key=key)
            history = lifetime.enter_context(open_run(source, key=key))
        read = recording_reader_for(history, lock=lock if imported else None)
        inherited_tags = probe_failure_tags(history.tags)
        selected, new_lists = select_recordings(
            lock,
            "rerun",
            options.network_choice,
            source_id,
            history.created(),
            lambda route, mode: read(route, mode == "cached"),
        )
        recordings = load_recordings(selected, history.body, skip=new_lists) | new_lists
        if imported and lock.network:
            checks = _history_checks(history)
    if not imported and lock.network:
        checks = source_checks(source, key=key)
    resolver = resolver_for(pool)
    lock_manifests(lock, resolver, publish=False)
    resolved = replan_result(selected, (), resolver, release_support())
    planned = resolved.lock
    assert planned is not None
    attempt = attempt_engineering(engineering or Engineering(), planned.timebase)
    assert attempt is not None
    options = replace(options, views=_views(options.views))
    return prepare_start(
        planned,
        resolved.notices,
        attempt,
        resolver,
        root,
        rerun_of={"run_id": source_id, "lock_digest": lock.digest},
        inherited_containment_tags=inherited_tags,
        network_checks=checks,
        network_listing=resolved.network,
        options=options,
        plan_only=plan_only,
        recording_objects=recordings,
    ), inherited


def source_checks(
    source: Path | str, *, key: str | None = None
) -> tuple[tuple[str, Mapping[str, str]], ...]:
    """The `substitution_checks` of a rerun's source, of each attempt (S9 9.8), or
    those that its checkpoint file carries."""
    origin = Path(source)
    if source_kind(origin) == "checkpoint_file":
        with open_checkpoint_file(origin, export_key(key)) as mounted:
            return (("the source checkpoint file", dict(mounted.substitution_checks)),)
    with open_run(origin, key=key) as history:
        return _history_checks(history)


def _history_checks(history: RunHistory) -> tuple[tuple[str, Mapping[str, str]], ...]:
    return tuple(
        (f"attempt {attempt} of the source run", checks)
        for attempt, checks in history.substitution_checks()
    )

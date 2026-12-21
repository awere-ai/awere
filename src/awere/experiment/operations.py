"""The experiment layer's commands: run, rerun, restore, derive, read, export, gc (S11
11.3, S7 7.4).

Each command names runs by id within an experiment directory (`Experiment`). New
runs get minted ids and are created in `runs/`; restore continues runs of
`runs/` only; derive and rerun take their source from `runs/` or `sources/`, and
need the source's packages in the directory's component pool. Below this layer the
single-run layer (`awere.runs`) does the work in one run directory.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path

import awere.runs as runs
from awere.attempt.changes import change_document
from awere.attempt.checkpoints import Published
from awere.attempt.policy import HOLD_TIMEOUT as HOLD_TIMEOUT
from awere.attempt.preparation import (
    claim_restore,
    find_checkpoint,
    latest_lock,
    record_refused_restore,
)
from awere.attempt.recordings import ResolveRecording
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import AttemptEngineering
from awere.base.digest import file_digest, is_digest
from awere.base.refusal import Notice, Refusal, RefusalClass, Refused
from awere.base.refusing import refuse
from awere.base.schema import schema_digest
from awere.base.schema.model import parse_version
from awere.directories.tree_tar import TarReport
from awere.experiment import named, transaction
from awere.experiment.directory import (
    IMPORT_MARKER,
    Experiment,
    directory_lock,
)
from awere.experiment.history import (
    check_recorded_id,
    open_run,
)
from awere.experiment.history import (
    lineage as lineage,
)
from awere.experiment.history import (
    lineage_trajectory as lineage_trajectory,
)
from awere.experiment.ids import NAME_PATTERN, RUN_ID_PATTERN, mint_run_id
from awere.experiment.index import (
    Index,
    read_index,
)
from awere.experiment.installing import _missing_package
from awere.experiment.installing import install as install
from awere.experiment.installing import install_tree as install_tree
from awere.experiment.pools import _data_digests, held_view
from awere.experiment.pools import list_pool as list_pool
from awere.experiment.walk import dependencies, index_dependencies
from awere.localrun.component_pool import (
    ComponentPool,
    PackageResolver,
    PoolError,
    pool_name,
)
from awere.localrun.plan import commit_components
from awere.localrun.run import (
    LocalDerive,
    LocalRestore,
    PreparedFresh,
    PreparedLocal,
    begin_local_derive,
    begin_local_restore,
    begin_start,
    check_derive_input,
    check_fresh_input,
)
from awere.lock.check_context import DeclaredName
from awere.lock.lock import Lock
from awere.lock.runspec import RunSpec
from awere.runs.changes import resolve_rebinds
from awere.runs.history import source_recording
from awere.runs.running import (
    plan_specification,
    prepare_rerun,
    prepare_restoration,
    prepare_run,
    preparing_derive,
)
from awere.runs.support import source_kind, store_directory
from awere.schemas.builtin import builtin_document
from awere.schemas.pool import SchemaPoolError, refusal_class
from awere.values.errors import StorageError


def _index_snapshot(experiment: Experiment) -> Callable[[], Index]:
    view = held_view(experiment)
    return cache(lambda: read_index(experiment.root, view))


def _recording_resolver(
    experiment: Experiment, key: str | None = None
) -> ResolveRecording:
    def resolve(run_id: str, route: str, mode: str):
        with open_run(experiment, run_id, key=key) as history:
            if (
                history.protect_data or history.export_project_protection
            ) and not experiment.protect_data:
                refuse(
                    "protection_required",
                    f"copying the recording of route {route} in run {run_id}",
                    "the source run is protected",
                    "use an experiment with protect_data enabled",
                )
            return (
                run_id,
                history.created(),
                source_recording(history, route, cached=mode == "cached"),
            )

    return resolve


async def _in_new_directory(
    experiment: Experiment,
    name: str | None,
    begin: Callable[[str, Path], Awaitable[runs.Run]],
) -> runs.Run:
    """Mint a run id, create its directory and begin the run there; a refused start
    leaves no directory behind."""
    with experiment.starting_run(name) as (run_id, directory):
        try:
            return await begin(run_id, directory)
        except BaseException:
            experiment.discard(directory)
            raise


def verify_packages(
    experiment: Experiment,
    source: Path,
    key: str | None = None,
    run_id: str | None = None,
) -> None:
    """Refuse when a pool package that the lock of `source` names was modified, before
    anything starts (a missing one is refused when the lock is resolved). With
    `run_id`, a source file that holds another run is refused first."""
    lock, recorded, _ = runs.source_lock(source, key=key)
    if run_id is not None and source_kind(source) != "run_directory":
        check_recorded_id(source, run_id, recorded)
    _verify_locked_packages(experiment, lock)


def _verify_locked_packages(experiment: Experiment, lock: Lock) -> None:
    package_digests = dependencies([lock]).packages
    for digest in sorted(package_digests):
        if experiment.pool.path(digest) is None:
            continue
        try:
            experiment.pool.verify(digest)
        except PoolError as error:
            refuse(
                error.code,
                f"use of the package {digest}",
                error.why,
                error.fix,
                RefusalClass.VALIDITY,
            )


def plan(
    spec: Path | str | named.Name,
    *,
    experiment: Experiment | None = None,
    seed: int | None = None,
    credential_ids: Collection[str] = (),
) -> runs.Plan:
    """Plan a run spec file. With an experiment, its packages are copied into the
    pool and digests are looked up there; without one, paths are planned in place."""
    if isinstance(spec, named.Name):
        if experiment is None:
            refuse(
                "experiment_not_found",
                f"planning named run spec {spec.value!r}",
                "a named run spec belongs to an experiment",
                "provide an experiment or plan a run-spec file",
            )
        with experiment.lock("shared"):
            data = named.read(experiment.root, "run_spec", spec.value)
            return plan_specification(
                named.spec(data, named=True),
                experiment.pool,
                seed=seed,
                credential_ids=credential_ids,
                read_index=_index_snapshot(experiment),
                resolve_recording=_recording_resolver(experiment),
            )
    read = runs.read_spec(spec)
    base = Path(spec).resolve().parent
    if experiment is None:
        return runs.plan(
            read, None, base=base, seed=seed, credential_ids=credential_ids
        )
    if not _has_paths(read):
        with experiment.lock("shared"):
            return plan_specification(
                read,
                experiment.pool,
                base=base,
                seed=seed,
                credential_ids=credential_ids,
                read_index=_index_snapshot(experiment),
                resolve_recording=_recording_resolver(experiment),
            )
    with ExitStack() as lifetime:
        with experiment.lock("shared"):
            staged = _staging_plan(
                experiment, lifetime, read, base, seed, credential_ids
            )
        with experiment.lock("exclusive"):
            planned, publication = staged
            notice = publication.publish()
            if notice is not None:
                planned = replace(planned, notices=(*planned.notices, notice))
            return planned


def _has_paths(spec: RunSpec) -> bool:
    return any(ref.path is not None for ref in spec.components.values())


def _staging_pool(experiment: Experiment, workspace: Path) -> ComponentPool:
    pool = experiment.pool
    pool.staging_directory = workspace
    return pool


@dataclass
class _PathPublication:
    experiment: Experiment
    workspace: Path
    before: transaction.View
    resolver: PackageResolver
    packages: set[str]
    schemas: set[tuple[str, str]]
    data: dict[str, bool]
    notice: Notice | None = None

    @classmethod
    def staged(
        cls,
        experiment: Experiment,
        workspace: Path,
        resolver: PackageResolver,
        *locks: Lock,
    ) -> _PathPublication:
        before = held_view(experiment)
        before.index_bytes(experiment.root)
        roots = dependencies(locks)
        packages = roots.packages | set(resolver.resolved_digests())
        for digest in packages - set(resolver.placed):
            _missing_package(experiment, digest, "staging the run's packages")
        return cls(
            experiment,
            workspace,
            before,
            resolver,
            packages,
            roots.schemas,
            {digest: _has_data(experiment, digest) for digest in roots.data},
        )

    def revalidate(self) -> dict[transaction.Entry, Path]:
        experiment = self.experiment
        root = experiment.root
        after = held_view(experiment)
        transaction.revalidate_index(root, self.before, after)
        stopped = "publishing the run's staged packages"
        staged = set(self.resolver.placed)
        entries = {}
        for digest in sorted(self.packages):
            missing = _missing_package(experiment, digest, stopped)
            if digest in staged:
                entry = transaction.Entry("components", pool_name(digest))
                if not missing:
                    transaction.changed(
                        root, f"package {digest} appeared during staging"
                    )
                entries[entry] = entry.target(self.workspace)
            elif missing:
                transaction.changed(
                    root, f"package {digest} disappeared during staging"
                )
        for key, expected in sorted(self.schemas):
            schema_id, _, version = key.rpartition("@")
            parsed = parse_version(version)
            try:
                document = builtin_document(schema_id, parsed)
                if document is None:
                    document = experiment.schema_pool.get(schema_id, parsed)
            except SchemaPoolError as error:
                refuse(
                    error.code, stopped, error.why, error.fix, refusal_class(error.code)
                )
            if document is None or schema_digest(document) != expected:
                transaction.changed(root, f"schema {key} changed during staging")
        for digest, existed in self.data.items():
            if _has_data(experiment, digest) != existed:
                transaction.changed(root, f"data tree {digest} changed during staging")
        return entries

    def publish(self) -> Notice | None:
        entries = self.revalidate()
        experiment = self.experiment
        root = experiment.root
        after = held_view(experiment)
        stopped = "publishing the run's staged packages"
        try:
            notice = transaction.publish(
                root, self.workspace, entries, after.index, after.index
            )
        except OSError as error:
            refuse(
                "pool_write_failed",
                stopped,
                str(error),
                "check the experiment and try again",
            )
        self.resolver.adopt_pool(experiment.pool)
        if notice is not None:
            self.notice = Notice(
                notice, "The next experiment writer will finish cleanup."
            )
        return self.notice

    def before_record(self) -> None:
        self.publish()

    def with_notice(self, result: runs.Run) -> runs.Run:
        if self.notice is not None:
            result._local.notices += (self.notice,)
        return result


def _staging_plan(
    experiment: Experiment,
    lifetime: ExitStack,
    read: RunSpec,
    base: Path,
    seed: int | None,
    credential_ids: Collection[str] = (),
    *,
    read_index: Callable[[], Index] | None = None,
) -> tuple[runs.Plan, _PathPublication]:
    workspace = lifetime.enter_context(transaction.staging(experiment.root))
    planned = plan_specification(
        read,
        _staging_pool(experiment, workspace),
        base=base,
        seed=seed,
        credential_ids=credential_ids,
        read_index=_index_snapshot(experiment) if read_index is None else read_index,
        resolve_recording=_recording_resolver(experiment),
    )
    return planned, _PathPublication.staged(
        experiment, workspace, planned.resolver, planned.lock
    )


def _has_data(experiment: Experiment, digest: str) -> bool:
    entry = transaction.Entry("data", pool_name(digest))
    return not held_view(experiment).excludes(entry.pool, entry.path) and entry.present(
        experiment.root
    )


def _default_name(
    source: Path | named.Name, *, in_memory_input: bool, save: str | None = None
) -> str | None:
    """The name a run takes from its run spec or change set: the saved name, or the
    file's lowercased stem when that is a valid run name (S11 11.3)."""
    if isinstance(source, named.Name):
        return source.value
    if in_memory_input:
        return None
    if save is not None:
        return save
    stem = source.stem.lower()
    return stem if NAME_PATTERN.fullmatch(stem) else None


@dataclass(frozen=True, slots=True)
class StartPlan:
    """The report shared by the four commands' read-only preparations."""

    attempt: PreparedFresh | LocalDerive | LocalRestore
    spec: runs.Plan | None = None

    @property
    def lock(self) -> Lock:
        return self.local.planned.lock

    @property
    def local(self) -> PreparedLocal:
        if isinstance(self.attempt, PreparedFresh):
            return self.attempt.local
        assert self.attempt.planner.local is not None
        return self.attempt.planner.local

    @property
    def network(self) -> tuple[DeclaredName, ...]:
        return self.local.network_listing if self.spec is None else self.spec.network

    @property
    def engineering(self) -> AttemptEngineering:
        return self.attempt.engineering

    @property
    def base_lock(self) -> Lock | None:
        if isinstance(self.attempt, LocalDerive):
            return self.attempt.source.lock
        if isinstance(self.attempt, LocalRestore):
            return self.attempt.prepared.base_lock
        return None

    @property
    def checkpoint(self) -> tuple[str, str] | None:
        if isinstance(self.attempt, LocalDerive):
            published = self.attempt.source.published
        elif isinstance(self.attempt, LocalRestore):
            published = self.attempt.prepared.listed.published
        else:
            return None
        return published.checkpoint.name, published.content_digest

    @property
    def changes(self) -> list[dict[str, object]]:
        if isinstance(self.attempt, LocalDerive):
            return self.attempt.prepared.recorded
        if isinstance(self.attempt, LocalRestore):
            return [dict(change) for change in change_document(self.attempt.changes)]
        return []


def _start_options(
    experiment: Experiment, options: runs.AttemptOptions, source: Path | None = None
) -> runs.AttemptOptions:
    imported = (experiment.root / IMPORT_MARKER).exists() or (
        source is not None and source.parent == experiment.sources_directory
    )
    return replace(options, imported_experiment=experiment.path if imported else None)


def _prepare_run(
    experiment: Experiment,
    spec: Path | named.Name,
    name: str | None,
    seed: int | None,
    options: runs.AttemptOptions,
    save: str | None,
    in_memory_input: bool,
    *,
    plan_only: bool,
    source_key: str | None = None,
) -> tuple[StartPlan, str | None, bytes]:
    if save is not None:
        if isinstance(spec, named.Name):
            refuse(
                "spec_file_required",
                f"saving a run spec as {save!r}",
                "--save takes a run spec file",
                "give a path for SPEC, for example ./baseline.json",
                RefusalClass.VALIDITY,
            )
        named.check_name(save)
    if name is None:
        name = _default_name(spec, in_memory_input=in_memory_input, save=save)
    experiment.validate_run_name(name)
    if isinstance(spec, named.Name):
        data = named.read(experiment.root, "run_spec", spec.value, bounded=True)
        source, base = spec.value, None
    else:
        data = named.read_file(spec, "run_spec", bounded=True)
        source, base = (None if in_memory_input else spec.name), spec.resolve().parent
    options = replace(
        _start_options(experiment, options),
        authored_input=named.capture("run_spec", source, data),
    )
    read = named.spec(data, named=base is None or save is not None)
    if save is not None:
        named.check_save(experiment.root, "run_spec", save)
    planned, prepared = prepare_run(
        read,
        experiment.runs_directory,
        pool=experiment.pool,
        base=base,
        seed=seed,
        read_index=_index_snapshot(experiment),
        options=options,
        resolve_recording=_recording_resolver(experiment, source_key),
        plan_only=plan_only,
    )
    check_fresh_input(prepared, mint_run_id(name))
    return StartPlan(prepared, planned), name, data


def plan_run(
    experiment: Experiment,
    spec: Path | str | named.Name,
    *,
    name: str | None = None,
    seed: int | None = None,
    options: runs.AttemptOptions = runs.AttemptOptions(),
    save: str | None = None,
    in_memory_input: bool = False,
    source_key: str | None = None,
) -> StartPlan:
    with experiment.lock("shared"):
        return _prepare_run(
            experiment,
            Path(spec) if isinstance(spec, str) else spec,
            name,
            seed,
            options,
            save,
            in_memory_input,
            plan_only=True,
            source_key=source_key,
        )[0]


def _stage_publication(
    experiment: Experiment,
    lifetime: ExitStack,
    resolver: PackageResolver,
    *locks: Lock,
) -> _PathPublication | None:
    if not resolver.has_pending:
        return None
    workspace = lifetime.enter_context(transaction.staging(experiment.root))
    assert resolver.pool is not None
    resolver.pool.staging_directory = workspace
    commit_components(resolver)
    return _PathPublication.staged(experiment, workspace, resolver, *locks)


async def start(
    experiment: Experiment,
    spec: Path | str | named.Name,
    *,
    name: str | None = None,
    seed: int | None = None,
    options: runs.AttemptOptions = runs.AttemptOptions(),
    save: str | None = None,
    notify: Callable[[Notice], None] | None = None,
    in_memory_input: bool = False,
    source_key: str | None = None,
) -> runs.Run:
    """Prepare the run spec and start a new run under the experiment hold."""
    spec = Path(spec) if isinstance(spec, str) else spec
    with ExitStack() as lifetime:
        async with experiment.async_lock("shared"):
            report, name, data = _prepare_run(
                experiment,
                spec,
                name,
                seed,
                options,
                save,
                in_memory_input,
                plan_only=False,
                source_key=source_key,
            )
            prepared = report.attempt
            assert isinstance(prepared, PreparedFresh)
            report.local.fetch_images()
            publication = _stage_publication(
                experiment,
                lifetime,
                report.local.hosts.resolver,
                report.lock,
            )

            async def begin(run_id: str, root: Path) -> runs.Run:
                before_record = (
                    None if publication is None else publication.before_record
                )
                save_attempted = False

                def save_document() -> None:
                    nonlocal save_attempted
                    assert save is not None
                    save_attempted = True
                    try:
                        notice = named.save(experiment.root, "run_spec", save, data)
                    except OSError as error:
                        named.unavailable(f"saving the run spec as {save!r}", error)
                    if notice is not None and notify is not None:
                        notify(notice)

                def launch_failed() -> None:
                    if save is not None and notify is not None:
                        notify(
                            Notice(
                                "spec_saved_run_failed",
                                f"saved {save}, but the run failed to launch",
                                (save,),
                            )
                        )

                try:
                    live = runs.Run.from_local(
                        await begin_start(
                            prepared,
                            root,
                            run_id=run_id,
                            protect_data=experiment.protect_data,
                            before_record=save_document
                            if save is not None
                            else before_record,
                        )
                    )
                except Exception as error:
                    if save is not None and not (
                        isinstance(error, Refused)
                        and any(
                            r.code in ("input_too_large", "spec_unavailable")
                            for r in error.refusals
                        )
                    ):
                        if not save_attempted:
                            save_document()
                        launch_failed()
                    raise
                if save is not None:
                    hold = live.hold
                    if live.status().state == "failed" or (
                        hold is not None and hold.kind == "start"
                    ):
                        launch_failed()
                return live

            if publication is None and save is None:
                return await _in_new_directory(experiment, name, begin)
            before = held_view(experiment)
            before.index_bytes(experiment.root)
        async with experiment.async_lock("exclusive"):
            transaction.revalidate_index(experiment.root, before, held_view(experiment))
            if publication is not None:
                publication.revalidate()
            if save is not None:
                named.check_save(experiment.root, "run_spec", save)
            result = await _in_new_directory(experiment, name, begin)
            return result if publication is None else publication.with_notice(result)


def _authored_changes(
    experiment: Experiment,
    argument: Path | named.Name,
    options: runs.AttemptOptions,
    *,
    in_memory_input: bool,
) -> tuple[Sequence[runs.Change], runs.AttemptOptions]:
    if isinstance(argument, named.Name):
        source, base = argument.value, None
        data = named.read(experiment.root, "change_set", source, bounded=True)
    else:
        source, base = None if in_memory_input else argument.name, argument.parent
        data = named.read_file(argument, "change_set", bounded=True)
    authored = named.capture("change_set", source, data)
    changes = named.changes(data, named=base is None, base=base)
    return changes, replace(options, authored_input=authored)


def _prepare_again(
    experiment: Experiment,
    source: str,
    name: str | None,
    key: str | None,
    options: runs.AttemptOptions,
    *,
    plan_only: bool,
) -> tuple[PreparedFresh, bool]:
    experiment.validate_run_name(name)
    path = experiment.source(source, "rerun")
    kind = source_kind(path)
    if kind != "run_export":
        verify_packages(
            experiment, path, None if kind == "run_directory" else key, source
        )

    def verify_import(lock: Lock, recorded: str) -> None:
        check_recorded_id(path, source, recorded)
        _verify_locked_packages(experiment, lock)

    return prepare_rerun(
        path,
        experiment.runs_directory,
        pool=experiment.pool,
        key=key,
        options=_start_options(experiment, options, path),
        plan_only=plan_only,
        verify_import=verify_import,
    )


def plan_again(
    experiment: Experiment,
    source: str,
    *,
    name: str | None = None,
    key: str | None = None,
    options: runs.AttemptOptions = runs.AttemptOptions(),
) -> StartPlan:
    with experiment.lock("shared"):
        prepared, _ = _prepare_again(
            experiment, source, name, key, options, plan_only=True
        )
        return StartPlan(prepared)


async def again(
    experiment: Experiment,
    source: str,
    *,
    name: str | None = None,
    key: str | None = None,
    options: runs.AttemptOptions = runs.AttemptOptions(),
) -> runs.Run:
    """Prepare a fresh attempt of the source lock, then start it in a new directory."""
    async with experiment.async_lock("shared"):
        prepared, inherited = _prepare_again(
            experiment, source, name, key, options, plan_only=False
        )
        prepared.local.fetch_images()

        async def begin(run_id: str, root: Path) -> runs.Run:
            return runs.Run.from_local(
                await begin_start(
                    prepared,
                    root,
                    run_id=run_id,
                    protect_data=experiment.protect_data or inherited,
                )
            )

        return await _in_new_directory(experiment, name, begin)


@dataclass(frozen=True)
class _RestoreBase:
    latest_attempt: str
    latest_lock: str
    latest_sequence: int
    checkpoint: str
    checkpoint_lock: str


def _base(store: RunStore, checkpoint: str) -> _RestoreBase:
    latest = store.attempts()[-1][0]
    listed = find_checkpoint(store, checkpoint)
    published = listed.published
    attempt = store.attempt(listed.attempt_id)
    lock = Lock.from_document(store.get_json(cited_object_from(attempt["lock"])))
    return _RestoreBase(
        latest,
        latest_lock(store).digest,
        store.last_sequence(latest),
        published.content_digest,
        lock.digest,
    )


def _store_path(directory: Path) -> Path:
    store = store_directory(directory)
    assert store is not None
    return store


def _prepare_restore(
    experiment: Experiment,
    run_id: str,
    checkpoint: str,
    changes: Sequence[runs.Change],
    options: runs.AttemptOptions,
    change_input: Path | named.Name | None,
    in_memory_input: bool,
    *,
    plan_only: bool,
) -> tuple[LocalRestore, Path, _RestoreBase]:
    if change_input is not None:
        changes, options = _authored_changes(
            experiment,
            change_input,
            options,
            in_memory_input=in_memory_input,
        )
    directory = experiment.run_directory(run_id, command="restore")
    verify_packages(experiment, directory)
    changes = resolve_rebinds(changes, _index_snapshot(experiment))
    store_path = _store_path(directory)
    refused: tuple[_RestoreBase, Published, Sequence[Refusal]] | None = None

    def remember_refusal(published: Published, refusals: Sequence[Refusal]) -> None:
        nonlocal refused
        if any(
            r.code
            in (
                "credential_unavailable",
                "credential_not_granted",
                "sandbox_required",
                "path_consent_required",
                "image_install_required",
            )
            for r in refusals
        ):
            return
        refused = _base(store, checkpoint), published, refusals

    try:
        with (
            RunStore(store_path, read_only=True) as store,
            store.storage.read_snapshot(),
        ):
            local = prepare_restoration(
                store,
                directory,
                checkpoint,
                pool=experiment.pool,
                changes=changes,
                options=_start_options(experiment, options),
                plan_only=plan_only,
                on_refused=None if plan_only else remember_refusal,
            )
            return local, directory, _base(store, checkpoint)
    except Refused:
        if refused is not None:
            base, published, reasons = refused
            with RunStore(store_path) as writer:
                claim_restore(writer, checkpoint)
                if _base(writer, checkpoint) == base:
                    record_refused_restore(writer, published, reasons)
        raise


def plan_restore(
    experiment: Experiment,
    run_id: str,
    *,
    checkpoint: str,
    changes: Sequence[runs.Change] = (),
    options: runs.AttemptOptions = runs.AttemptOptions(),
    change_input: Path | named.Name | None = None,
    in_memory_input: bool = False,
) -> StartPlan:
    with experiment.lock("shared"):
        local, _, _ = _prepare_restore(
            experiment,
            run_id,
            checkpoint,
            changes,
            options,
            change_input,
            in_memory_input,
            plan_only=True,
        )
        return StartPlan(local)


async def restore(
    experiment: Experiment,
    run_id: str,
    *,
    checkpoint: str,
    changes: Sequence[runs.Change] = (),
    options: runs.AttemptOptions = runs.AttemptOptions(),
    change_input: Path | named.Name | None = None,
    in_memory_input: bool = False,
) -> runs.Run:
    """Prepare and then restore one of the run's checkpoints."""
    with ExitStack() as lifetime:
        async with experiment.async_lock("shared"):
            local, directory, base = _prepare_restore(
                experiment,
                run_id,
                checkpoint,
                changes,
                options,
                change_input,
                in_memory_input,
                plan_only=False,
            )
            local.planner.fetch_images()
            publication = _stage_publication(
                experiment,
                lifetime,
                local.planner.resolver,
                local.prepared.base_lock,
                local.prepared.planned.lock,
            )

            async def begin() -> runs.Run:
                store = RunStore(_store_path(directory))
                try:
                    claim_restore(store, checkpoint)
                    if _base(store, checkpoint) != base:
                        transaction.changed(
                            experiment.root, "the restore base changed during staging"
                        )
                    return runs.Run.from_local(
                        await begin_local_restore(
                            local,
                            store,
                            directory,
                            protect_data=experiment.protect_data,
                            before_record=None
                            if publication is None
                            else publication.before_record,
                        )
                    )
                except BaseException:
                    store.close()
                    raise

            if publication is None:
                return await begin()
        async with experiment.async_lock("exclusive"):
            experiment.run_directory(run_id, command="restore")
            publication.revalidate()
            return publication.with_notice(await begin())


def _carries(path: Path, checkpoint: str, key: str | None) -> bool:
    """Whether the run copy at `path` has the checkpoint (by name or digest)."""
    try:
        with runs.open_run(path, key=key) as history:
            return any(
                checkpoint in (info.name, info.content_digest)
                for info in history.checkpoints()
            )
    except Refused:
        return False


def derive_source(
    experiment: Experiment, run_id: str, checkpoint: str | None, key: str | None
) -> Path:
    """The copy of the run `run_id` to derive from: the most complete one that has
    `checkpoint`; without a checkpoint, the run's only checkpoint file."""
    experiment.check_run(run_id, "derive")
    found = experiment.candidates(run_id)
    if not found:
        experiment.unknown(run_id, "derive")
    if checkpoint is None:
        if len(found) == 1 and source_kind(found[0]) == "checkpoint_file":
            return found[0]
        refuse(
            "checkpoint_required",
            f"derive from run {run_id}",
            "no checkpoint was named, and the run is not a single checkpoint file",
            "name CHECKPOINT after RUN (`awere read checkpoints` lists them)",
        )
    for path in found:
        if _carries(path, checkpoint, key):
            return path
    refuse(
        "checkpoint_unknown",
        f"derive from checkpoint {checkpoint} of run {run_id}",
        "no copy of the run in the experiment has a checkpoint of that name or digest",
        "name a checkpoint that `awere read checkpoints` lists",
    )


@contextmanager
def _preparing_derive(
    experiment: Experiment,
    source: str,
    checkpoint: str | None,
    changes: Sequence[runs.Change],
    name: str | None,
    key: str | None,
    options: runs.AttemptOptions,
    change_input: Path | named.Name | None,
    in_memory_input: bool,
    *,
    plan_only: bool,
) -> Iterator[tuple[LocalDerive, Path, str | None, _RestoreBase | str | None]]:
    if change_input is not None:
        if name is None:
            name = _default_name(change_input, in_memory_input=in_memory_input)
        changes, options = _authored_changes(
            experiment,
            change_input,
            options,
            in_memory_input=in_memory_input,
        )
    experiment.validate_run_name(name)
    path = derive_source(experiment, source, checkpoint, key)
    kind = source_kind(path)
    effective_key = None if kind == "run_directory" else key
    verify_packages(experiment, path, effective_key, source)
    changes = resolve_rebinds(changes, _index_snapshot(experiment))
    base: _RestoreBase | str | None = None
    if not plan_only and any(
        isinstance(change, runs.Rebind) and not is_digest(str(change.component))
        for change in changes
    ):
        if kind == "run_directory":
            assert checkpoint is not None
            with (
                RunStore(_store_path(path), read_only=True) as store,
                store.storage.read_snapshot(),
            ):
                base = _base(store, checkpoint)
        else:
            base = file_digest(path)
    with preparing_derive(
        path,
        experiment.runs_directory,
        pool=experiment.pool,
        checkpoint=None if kind == "checkpoint_file" else checkpoint,
        changes=changes,
        key=effective_key,
        options=_start_options(experiment, options, path),
        plan_only=plan_only,
    ) as local:
        check_derive_input(local, mint_run_id(name))
        yield local, path, name, base


def plan_derive(
    experiment: Experiment,
    source: str,
    *,
    checkpoint: str | None = None,
    changes: Sequence[runs.Change] = (),
    name: str | None = None,
    key: str | None = None,
    options: runs.AttemptOptions = runs.AttemptOptions(),
    change_input: Path | named.Name | None = None,
    in_memory_input: bool = False,
) -> StartPlan:
    with (
        experiment.lock("shared"),
        _preparing_derive(
            experiment,
            source,
            checkpoint,
            changes,
            name,
            key,
            options,
            change_input,
            in_memory_input,
            plan_only=True,
        ) as (local, _, _, _),
    ):
        return StartPlan(local)


async def derive(
    experiment: Experiment,
    source: str,
    *,
    checkpoint: str | None = None,
    changes: Sequence[runs.Change] = (),
    name: str | None = None,
    key: str | None = None,
    options: runs.AttemptOptions = runs.AttemptOptions(),
    change_input: Path | named.Name | None = None,
    in_memory_input: bool = False,
) -> runs.Run:
    """Prepare and then start a new run from the source checkpoint."""
    with ExitStack() as lifetime:
        async with experiment.async_lock("shared"):
            local, path, name, base = lifetime.enter_context(
                _preparing_derive(
                    experiment,
                    source,
                    checkpoint,
                    changes,
                    name,
                    key,
                    options,
                    change_input,
                    in_memory_input,
                    plan_only=False,
                )
            )
            kind = source_kind(path)
            local.planner.fetch_images()
            publication = _stage_publication(
                experiment,
                lifetime,
                local.planner.resolver,
                local.source.lock,
                local.prepared.planned.lock,
            )

            async def begin(run_id: str, root: Path) -> runs.Run:
                return runs.Run.from_local(
                    await begin_local_derive(
                        local,
                        root,
                        run_id,
                        protect_data=experiment.protect_data,
                        before_record=None
                        if publication is None
                        else publication.before_record,
                    )
                )

            if publication is None:
                return await _in_new_directory(experiment, name, begin)
            assert base is not None
        async with experiment.async_lock("exclusive"):
            if derive_source(experiment, source, checkpoint, key) != path:
                transaction.changed(
                    experiment.root, "the derive source changed during staging"
                )
            if kind == "run_directory":
                assert checkpoint is not None
                store = lifetime.enter_context(RunStore(_store_path(path)))
                claim_restore(store, checkpoint)
                rechecked = _base(store, checkpoint)
            else:
                rechecked = file_digest(path)
            if rechecked != base:
                transaction.changed(
                    experiment.root, "the derive base changed during staging"
                )
            publication.revalidate()
            return publication.with_notice(
                await _in_new_directory(experiment, name, begin)
            )


def _new_output(out: Path | str) -> None:
    if Path(out).exists():
        refuse(
            "output_exists",
            f"export to {out}",
            "the file exists already",
            "choose a new file name, or remove the file",
        )


def export_run(
    experiment: Experiment,
    run_id: str,
    out: Path | str,
    *,
    key: str | None = None,
    allow_unencrypted: bool = False,
    views: bool = False,
) -> runs.Exported:
    """Write the export of the run `run_id` of `runs/` (a run export of one run)."""
    directory = experiment.run_directory(run_id, command="export")
    _new_output(out)
    return runs.export(
        directory,
        out,
        key=key,
        allow_unencrypted=allow_unencrypted,
        views=views,
        project_protect_data=experiment.protect_data,
    )


def run_name(run_id: str) -> str:
    """The name of a run, or its id when it has none."""
    match = RUN_ID_PATTERN.fullmatch(run_id)
    return match["name"] if match and match["name"] else run_id


def export_with_sources(
    experiment: Experiment,
    run_id: str,
    out: Path | str,
    *,
    key: str | None = None,
    allow_unencrypted: bool = False,
    views: bool = False,
) -> tuple[list[tuple[str, runs.Exported]], list[str]]:
    """Write the export of the run `run_id` to `out` and, beside it, the export of
    each run of its lineage, level by level, as `<run name>.awere-run`: the runs
    and their exports, and the source runs that were not written because they are
    not runs of `runs/` (the first one missing from the experiment ends the
    lineage).

    Raises:
        Refused: a file to write exists, or two runs would be written to one file
            (`output_exists`), before anything is written.
    """
    out = Path(out)
    targets = [(run_id, out)]
    left_out: list[str] = []
    for derivation in lineage(experiment, run_id, key=key):
        source = derivation.origin.source_run_id
        directory = experiment.runs_directory / source
        if derivation.source is None or derivation.source.resolve() != (
            directory.resolve()
        ):
            left_out.append(source)
            continue
        targets.append((source, out.parent / f"{run_name(source)}.awere-run"))
    paths = [path for _, path in targets]
    for path in paths:
        _new_output(path)
        if paths.count(path) > 1:
            refuse(
                "output_exists",
                f"export to {path}",
                "two runs of the lineage have the same name",
                "export them one by one with `awere export run RUN -o FILE`",
            )
    written = [
        (
            source,
            export_run(
                experiment,
                source,
                path,
                key=key,
                allow_unencrypted=allow_unencrypted,
                views=views,
            ),
        )
        for source, path in targets
    ]
    return written, left_out


def export_directory(
    experiment: Experiment,
    run_id: str,
    instance: str,
    path: str,
    out: Path | str,
    *,
    key: str | None = None,
) -> tuple[str, TarReport]:
    """Write an output directory of the run `run_id` as a tar file (S11 11.3.3); the
    digest of its tree, and the report."""
    _new_output(out)
    with open_run(experiment, run_id, key=key) as history:
        reference, report = history.export_output_directory(instance, path, out)
    return str(reference.digest), report


def export_checkpoint(
    experiment: Experiment,
    run_id: str,
    checkpoint: str,
    out: Path | str,
    *,
    key: str | None = None,
    source_key: str | None = None,
    allow_unencrypted: bool = False,
) -> runs.Exported:
    """Write one checkpoint of the run `run_id` (from `runs/`, or an imported run
    export) as a checkpoint file."""
    _new_output(out)
    path = derive_source(experiment, run_id, checkpoint, source_key)
    if source_kind(path) == "checkpoint_file":
        refuse(
            "checkpoint_file_already_exported",
            f"export of checkpoint {checkpoint} of run {run_id}",
            f"the experiment has it as the checkpoint file {path.name} already",
            "copy that file",
        )
    return runs.export(
        path,
        out,
        checkpoint=checkpoint,
        key=key,
        source_key=None if source_kind(path) == "run_directory" else source_key,
        allow_unencrypted=allow_unencrypted,
        project_protect_data=experiment.protect_data,
    )


@dataclass(frozen=True, slots=True)
class RunGarbage:
    run_id: str
    objects: int
    bytes: int
    view_files: int = 0


@dataclass(frozen=True, slots=True)
class GarbageReport:
    """What `gc` removed, or would remove."""

    deleted: bool
    """Whether anything was deleted: only `confirm` deletes."""
    runs: tuple[RunGarbage, ...]
    """Unreferenced objects per run of `runs/`."""
    packages: tuple[str, ...]
    """Pool packages that no lock of a run or source names."""
    kept: tuple[str, ...]
    """Reasons collection retained objects or pools."""
    data: tuple[str, ...] = ()

    @property
    def objects(self) -> int:
        return sum(item.objects for item in self.runs)

    @property
    def bytes(self) -> int:
        return sum(item.bytes for item in self.runs)


def reconcile_journal(experiment: Experiment) -> transaction.Recovery:
    """Run the repair entry point without passing the ordinary journal gate."""
    with directory_lock(experiment.root, "exclusive"):
        return transaction.reconcile(experiment.root)


def gc(experiment: Experiment, *, confirm: bool = False) -> GarbageReport:
    """Collect unreferenced run objects, component packages and data trees."""
    with experiment.lock("exclusive" if confirm else "shared"):
        view = held_view(experiment)
        found: list[RunGarbage] = []
        unreadable: list[str] = []
        kept: list[str] = []
        deleted = False
        packages: set[str] = set()
        data: set[str] = set()
        lock_data: set[str] = set()
        index: Index | None = None
        try:
            index = read_index(experiment.root, view)
            indexed = index_dependencies(index)
            packages |= indexed.packages
            data |= indexed.data
        except Refused as error:
            unreadable.append(f"index.json: {error.refusal.why}")
        try:
            entries = list(experiment.entries(include_starting=True))
        except (OSError, Refused) as error:
            unreadable.append(f"runs or sources: {error}")
            entries = []
        for entry in entries:
            try:
                with ExitStack() as opened:
                    try:
                        history = opened.enter_context(runs.open_run(entry.path))
                    except Refused as error:
                        if not (
                            confirm
                            and entry.place == "runs"
                            and error.refusal.code == "store_needs_recovery"
                        ):
                            raise
                        with RunStore(_store_path(entry.path)):
                            pass  # Opening for writing recovers SQLite's committed log.
                        history = opened.enter_context(runs.open_run(entry.path))
                    if history.run_id != entry.run_id:
                        raise ValueError(f"the entry holds run {history.run_id}")
                    locks = (
                        history.attempt_locks()
                        if history.kind != "checkpoint_file"
                        else []
                    )
                    roots = dependencies(locks or [history.lock()])
                    packages |= roots.packages
                    data |= roots.data
                    lock_data |= roots.data
            except (
                Refused,
                OSError,
                ValueError,
                StorageError,
                KeyError,
                TypeError,
            ) as error:
                if (
                    entry.place == "runs"
                    and experiment.start_status(entry.path, remove=confirm)
                    == "abandoned"
                ):
                    deleted |= confirm
                    continue
                why = error.refusal.why if isinstance(error, Refused) else str(error)
                unreadable.append(f"{entry.path.name}: {why}")
                continue
            if entry.place != "runs":
                continue
            try:
                report = runs.gc(entry.path, confirm=confirm)
            except (
                Refused,
                OSError,
                ValueError,
                StorageError,
                KeyError,
                TypeError,
            ) as error:
                why = error.refusal.why if isinstance(error, Refused) else str(error)
                destination = (
                    kept
                    if isinstance(error, Refused)
                    and error.refusal.code == "attempt_running"
                    else unreadable
                )
                destination.append(f"{entry.path.name}: {why}")
                continue
            deleted |= report.deleted
            found.append(RunGarbage(entry.run_id, report.objects, report.bytes))

        unused = tuple(d for d in experiment.pool.packages() if d not in packages)
        unused_data = tuple(sorted(_data_digests(experiment, view) - data))
        if confirm and not unreadable:
            for digest in unused:
                transaction.collect(
                    experiment.root, transaction.Entry("components", pool_name(digest))
                )
            for digest in unused_data:
                transaction.collect(
                    experiment.root, transaction.Entry("data", pool_name(digest))
                )
            deleted |= bool(unused or unused_data)
            if index is not None:
                prune = {
                    digest
                    for digest, row in index.data.items()
                    if not row.names and digest not in lock_data
                }
                if prune:
                    updated = replace(
                        index,
                        data={
                            digest: row
                            for digest, row in index.data.items()
                            if digest not in prune
                        },
                    )
                    with transaction.staging(experiment.root) as workspace:
                        transaction.publish(
                            experiment.root,
                            workspace,
                            {},
                            view.index,
                            updated.to_bytes(),
                        )
                    deleted = True
        return GarbageReport(
            deleted, tuple(found), unused, tuple(unreadable + kept), unused_data
        )

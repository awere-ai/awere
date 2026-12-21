"""Plan and apply explicit removals under one exclusive experiment hold."""

from __future__ import annotations

import fcntl
import os
import re
import stat
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, cast

from awere.base.canonical import JsonValue
from awere.base.lock.selectors import (
    INSTALLED_COMPONENT_NAME,
    RELEASE_VERSION_PATTERN,
    ComponentName,
    release_reserved,
)
from awere.base.refusal import Refused
from awere.base.refusing import RemovalRefusal, refuse
from awere.base.viewfiles import VIEWS_DIRECTORY
from awere.experiment import named, transaction
from awere.experiment.directory import (
    Entry,
    Experiment,
    directory_lock,
)
from awere.experiment.index import DataRow, Index, read_index
from awere.experiment.layout import entry_mode
from awere.experiment.pools import _data_digests, held_view
from awere.experiment.walk import Dependencies, dependencies
from awere.localrun.component_pool import pool_name
from awere.runs.support import store_directory
from awere.schemas.pool import SchemaPoolError
from awere.values.errors import StorageError

type Kind = Literal[
    "run", "source", "views", "component", "data", "schema", "spec", "change"
]
_HISTORY_ERRORS = (Refused, OSError, ValueError, StorageError, KeyError, TypeError)


@dataclass(frozen=True)
class Target:
    name: str
    paths: tuple[Path, ...] = ()
    digest: str | None = None
    component: tuple[str, str] | None = None
    data_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class Removed:
    name: str
    digest: str | None
    files: int
    bytes: int


@dataclass
class Uses:
    packages: dict[str, set[str]] = field(default_factory=dict)
    data: dict[str, set[str]] = field(default_factory=dict)
    schemas: dict[str, set[str]] = field(default_factory=dict)
    lineage: dict[str, set[tuple[Path, str]]] = field(default_factory=dict)
    component_names: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    data_names: dict[str, set[str]] = field(default_factory=dict)
    unreadable: dict[Path, tuple[str, str]] = field(default_factory=dict)


def _track[K](values: dict[K, set[str]], keys: Collection[K], label: str) -> None:
    for key in keys:
        values.setdefault(key, set()).add(label)


def _locks(uses: Uses, roots: Dependencies, label: str) -> None:
    _track(uses.packages, roots.packages, label)
    _track(uses.data, roots.data, label)
    _track(uses.schemas, {key for key, _ in roots.schemas}, label)


def _history_uses(
    experiment: Experiment, entries: list[Entry], kind: Kind, key: str | None
) -> Uses:
    from awere.runs.history import open_run

    found = Uses()
    for entry in entries:
        label = (
            f"run {entry.run_id}"
            if entry.place == "runs"
            else f"source {entry.path.name}"
        )
        if entry.place == "runs" and experiment.start_status(entry.path) == "abandoned":
            continue
        try:
            with open_run(
                entry.path,
                key=key if entry.place == "sources" else None,
                run_id=entry.run_id,
            ) as history:
                if kind in ("run", "source"):
                    origin = history.origin
                    rerun = history.rerun_of
                    parent = (
                        origin.source_run_id
                        if origin is not None
                        else (rerun.get("run_id") if rerun is not None else None)
                    )
                    if isinstance(parent, str):
                        found.lineage.setdefault(parent, set()).add((entry.path, label))
                else:
                    _locks(
                        found,
                        dependencies(history.attempt_locks() or [history.lock()]),
                        label,
                    )
        except _HISTORY_ERRORS as error:
            why = error.refusal.why if isinstance(error, Refused) else str(error)
            found.unreadable[entry.path] = (label, why)
    return found


def _document_uses(experiment: Experiment, index: Index, found: Uses) -> None:
    from awere.runs.changes import Rebind

    def component(ref: ComponentName | str, label: str) -> None:
        if isinstance(ref, str):
            _track(found.packages, (ref,), label)
        else:
            version = ref.version
            if version is None:
                versions = [v for n, v in index.components if n == ref.name]
                if len(versions) != 1:
                    return
                (version,) = versions
            _track(found.component_names, ((ref.name, version),), label)

    def data(binding: Mapping[str, JsonValue], label: str) -> None:
        name, digest = binding.get("name"), binding.get("digest")
        if isinstance(name, str):
            _track(found.data_names, (name,), label)
        if isinstance(digest, str):
            _track(found.data, (digest,), label)

    for path, raw in named.export_files(experiment.root, "run_spec"):
        label = f"spec {Path(path).stem}"
        spec = named.spec(raw, named=True)
        for ref in spec.components.values():
            if ref.named is not None:
                component(ref.named, label)
            elif ref.digest is not None:
                component(ref.digest, label)
        for subject in (*spec.instances.values(), *spec.dynamic_instances):
            for binding in subject.data_bindings.values():
                data(binding, label)
        for package in cast(
            Mapping[str, Mapping[str, str]], spec.network.get("packages", {})
        ).values():
            component(package["package"], label)

    for path, raw in named.export_files(experiment.root, "change_set"):
        for change in named.changes(raw, named=True):
            if isinstance(change, Rebind) and not isinstance(change.component, Path):
                component(change.component, f"change {Path(path).stem}")


def _schema_uses(experiment: Experiment, index: Index, found: Uses) -> None:
    from awere.package.pack import read_package_manifest
    from awere.release.reader import required_schemas

    packages: dict[str, set[str]] = {
        digest: set() for digest in experiment.pool.packages()
    }
    for row in index.components.values():
        packages.setdefault(row.digest, set()).add(
            f"component {row.name}@{row.version}"
        )
    for digest, labels in sorted(packages.items()):
        path = experiment.root / "components" / pool_name(digest)
        manifest = read_package_manifest(path, "checking schema dependencies")
        for ref in required_schemas(manifest):
            found.schemas.setdefault(f"{ref.id}@{ref.version}", set()).update(
                labels or {f"component {digest}"}
            )


def _prefix(selector: str, digests: Collection[str], kind: str) -> str:
    prefix = "sha256:" + selector.removeprefix("sha256:")
    candidates = sorted(d for d in digests if d.startswith(prefix))
    if len(candidates) == 1:
        return candidates[0]
    refuse(
        ("component_ambiguous" if candidates else "component_unknown")
        if kind == "component"
        else ("data_ambiguous" if candidates else "data_unknown"),
        f"removing {kind} {selector}",
        "the digest matches " + ", ".join(candidates)
        if candidates
        else "no digest matches",
        f"choose a digest from `awere list {'components' if kind == 'component' else kind}`",
    )


def _component(experiment: Experiment, index: Index, selector: str) -> Target:
    if re.fullmatch(r"(sha256:)?[0-9a-f]{1,64}", selector):
        digest = _prefix(
            selector,
            set(experiment.pool.packages()) - index.package_digests(),
            "component",
        )
        return Target(digest, digest=digest)
    name, at, version = selector.partition("@")
    if (
        not INSTALLED_COMPONENT_NAME.fullmatch(name)
        or release_reserved(name)
        or (at and not RELEASE_VERSION_PATTERN.fullmatch(version))
    ):
        refuse(
            "component_reference_invalid",
            f"removing component {selector}",
            "expected an installed component name, NAME@VERSION, or an unnamed package digest",
            "choose a component shown by `awere list components`",
        )
    selected, digest = index.resolve_component(
        ComponentName(name, version if at else None), f"removing component {selector}"
    )
    return Target(f"{name}@{selected}", digest=digest, component=(name, selected))


def _data(experiment: Experiment, index: Index, selector: str) -> Target:
    if row := index.data_named(selector):
        return Target(selector, digest=row.digest, data_names=(selector,))
    if re.fullmatch(r"(sha256:)?[0-9a-f]{1,64}", selector):
        digest = _prefix(
            selector,
            index.data.keys() | _data_digests(experiment, held_view(experiment)),
            "data",
        )
        row = index.data.get(digest, DataRow(digest))
        return Target(digest, digest=digest, data_names=row.names)
    refuse(
        "data_name_unknown",
        f"removing data {selector}",
        "no data tree has that name",
        "choose a name or digest shown by `awere list data`",
    )


def _schema(experiment: Experiment, selector: str) -> Target:
    try:
        row, _ = experiment.schema_pool.select(selector)
    except SchemaPoolError as error:
        refuse(error.code, f"removing schema {selector}", error.why, error.fix)
    return Target(row.key, (row.path,), row.digest)


def _run_idle(experiment: Experiment, path: Path, holds: ExitStack) -> None:
    from awere.base.experiment_layout import CLAIM_FILE

    """Check both the startup hold and the attempt claim without opening a writer."""
    busy = experiment.start_status(path) == "live"
    store = store_directory(path)
    if not busy and store is not None:
        claim = store / CLAIM_FILE
        if entry_mode(claim) is not None:
            fd = os.open(claim, os.O_RDONLY | os.O_NOFOLLOW)
            holds.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                busy = True
    if busy:
        refuse(
            "attempt_running",
            f"removing {path.name}",
            "the run is being written",
            "stop the running attempt first",
        )


def _run_target(
    experiment: Experiment, kind: Kind, run_id: str, entries: list[Entry]
) -> Target:
    experiment.check_run(run_id, "removal")
    place = "sources" if kind == "source" else "runs"
    paths = tuple(
        entry.path
        for entry in entries
        if entry.run_id == run_id and entry.place == place
    )
    if not paths:
        refuse(
            "source_unknown" if kind == "source" else "run_unknown",
            f"removing {kind} {run_id}",
            f"the experiment has no {kind} matching {run_id}",
            "choose an id shown by `awere list runs`",
        )
    if kind == "views":
        views = paths[0] / VIEWS_DIRECTORY
        mode = entry_mode(views)
        if mode is not None and not stat.S_ISDIR(mode):
            refuse(
                "remove_failed",
                f"removing views of {run_id}",
                f"{views} is not a real directory",
                "check the run and retry",
            )
        paths = (views,) if mode is not None else ()
    return Target(run_id, paths)


def _remaining(index: Index, kind: Kind, targets: Collection[Target]) -> Index:
    if kind == "component":
        removed = {target.component for target in targets}
        return replace(
            index,
            components={
                key: row for key, row in index.components.items() if key not in removed
            },
        )
    if kind == "data":
        names = {name for target in targets for name in target.data_names}
        digests = {target.digest for target in targets}
        rows = dict(index.data)
        for digest in digests & rows.keys():
            assert digest is not None
            left = tuple(name for name in rows[digest].names if name not in names)
            if left:
                rows[digest] = DataRow(digest, left)
            else:
                del rows[digest]
        return replace(index, data=rows)
    return index


def _dependants(kind: Kind, target: Target, uses: Uses, delete_bytes: bool) -> set[str]:
    digest = target.digest or ""
    if kind in ("run", "source"):
        return {
            label
            for path, label in uses.lineage.get(target.name, ())
            if path not in target.paths
        }
    if kind == "component":
        selectors = (
            uses.component_names.get(target.component, set())
            if target.component is not None
            else set()
        )
        return selectors | (uses.packages.get(digest, set()) if delete_bytes else set())
    if kind == "data":
        labels = set().union(
            *(uses.data_names.get(name, set()) for name in target.data_names)
        )
        return labels | uses.data.get(digest, set())
    return uses.schemas.get(target.name, set())


def _size(path: Path) -> Iterator[int]:
    mode = path.lstat()
    if stat.S_ISDIR(mode.st_mode):
        for entry in path.iterdir():
            yield from _size(entry)
    else:
        yield mode.st_size


def remove(
    experiment: Experiment,
    kind: Kind,
    selectors: Collection[str],
    *,
    confirm: bool = False,
    key: str | None = None,
    select_run: Callable[[str], str] | None = None,
) -> tuple[list[Removed], str | None]:
    """Resolve and check the whole request before publishing its removals."""
    stopped = f"removing {kind} from {experiment.path}"
    preview = kind in ("run", "source") and not confirm
    try:
        # A follower holds a shared read lock. Check the attempt before waiting
        # for that reader to finish, then check again under the exclusive hold.
        if kind in ("run", "views") and not preview:
            with experiment.lock("shared"), ExitStack() as checks:
                if select_run is not None:
                    selectors = tuple(map(select_run, selectors))
                    select_run = None
                for run_id in dict.fromkeys(selectors):
                    experiment.check_run(run_id, "removal")
                    _run_idle(experiment, experiment.runs_directory / run_id, checks)
        with (
            experiment.lock("shared" if preview else "exclusive"),
            ExitStack() as holds,
        ):
            view = held_view(experiment)
            index = (
                read_index(experiment.root, view)
                if kind in ("component", "data", "schema")
                else Index()
            )
            entries = (
                list(experiment.entries(include_starting=True))
                if kind not in ("spec", "change")
                else []
            )

            def resolve(selector: str) -> Target:
                if kind in ("run", "source", "views"):
                    return _run_target(
                        experiment,
                        kind,
                        select_run(selector) if select_run else selector,
                        entries,
                    )
                if kind == "component":
                    return _component(experiment, index, selector)
                if kind == "data":
                    return _data(experiment, index, selector)
                if kind == "schema":
                    return _schema(experiment, selector)
                doc_kind = "run_spec" if kind == "spec" else "change_set"
                named.check_name(selector)
                raw = named.read(experiment.root, doc_kind, selector)
                path = (
                    experiment.root / named.DIRECTORIES[doc_kind] / f"{selector}.json"
                )
                return Target(selector, (path,), named.digest(raw))

            targets = {target.name: target for target in map(resolve, selectors)}
            if kind in ("run", "views"):
                for target in targets.values():
                    _run_idle(
                        experiment, experiment.runs_directory / target.name, holds
                    )
            if kind in ("run", "source", "component", "schema", "data"):
                uses = _history_uses(experiment, entries, kind, key)
            else:
                uses = Uses()
            if kind in ("component", "data"):
                _document_uses(experiment, index, uses)
            if kind == "schema":
                _schema_uses(experiment, index, uses)

            updated = _remaining(index, kind, targets.values())
            retained = (
                updated.package_digests()
                if kind == "component"
                else updated.data.keys()
            )
            paths: set[Path] = set()
            report: list[Removed] = []
            refusals = []
            for target in targets.values():
                deleting = (
                    kind in ("component", "data") and target.digest not in retained
                )
                given = _dependants(kind, target, uses, deleting)
                if kind != "component" or deleting:
                    given.update(
                        f"{label} (could not check: {why})"
                        for path, (label, why) in uses.unreadable.items()
                        if path not in target.paths
                    )
                if given:
                    refusals.append(RemovalRefusal.needed(kind, target.name, given))
                    continue
                selected = set(target.paths)
                if deleting:
                    assert target.digest is not None
                    pool = "components" if kind == "component" else "data"
                    entry = transaction.Entry(pool, pool_name(target.digest))
                    if entry.present(experiment.root):
                        selected.add(entry.target(experiment.root))
                sizes = [
                    size for path in sorted(selected - paths) for size in _size(path)
                ]
                report.append(
                    Removed(target.name, target.digest, len(sizes), sum(sizes))
                )
                paths.update(selected)
            if refusals:
                raise Refused(*refusals)
            if preview:
                return report, None

            notice = None
            if updated != index:
                with transaction.staging(experiment.root) as workspace:
                    notice = transaction.publish(
                        experiment.root, workspace, {}, view.index, updated.to_bytes()
                    )
            for path in sorted(paths):
                if kind == "data":
                    transaction.collect(
                        experiment.root, transaction.Entry("data", path.name)
                    )
                else:
                    transaction.discard(path)
            return report, notice
    except (OSError, ValueError) as error:
        refuse("remove_failed", stopped, str(error), "check the experiment and retry")


def image_users(
    experiment: Experiment, digests: Collection[str], key: str | None
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """The runs that use each image, and why a run could not be checked."""
    from awere.package.pack import read_package_manifest
    from awere.runs.history import open_run

    users: dict[str, list[str]] = {digest: [] for digest in digests}
    unread: dict[str, str] = {}
    manifests: dict[str, str | None] = {}

    def packaged(package: str) -> str | None:
        if package not in manifests:
            path = experiment.pool.path(package)
            image = (
                read_package_manifest(path, "checking image use").image
                if path
                else None
            )
            manifests[package] = image.digest if image is not None else None
        return manifests[package]

    with directory_lock(experiment.root, "shared"):
        for entry in experiment.entries():
            used: set[str | None] = set()
            try:
                with open_run(
                    entry.path,
                    key=key if entry.place == "sources" else None,
                    run_id=entry.run_id,
                ) as history:
                    for attempt in history.attempts():
                        instances = attempt.containment.get("instances")
                        if isinstance(instances, Mapping):
                            for info in instances.values():
                                if isinstance(info, Mapping) and isinstance(
                                    image := info.get("image"), str
                                ):
                                    used.add(image)
                    locks = history.attempt_locks() or [history.lock()]
                    used.update(map(packaged, dependencies(locks).packages))
            except _HISTORY_ERRORS as error:
                why = error.refusal.why if isinstance(error, Refused) else str(error)
                unread[entry.path.name] = why
            for digest, found in users.items():
                if digest in used and entry.run_id not in found:
                    found.append(entry.run_id)
    return users, unread

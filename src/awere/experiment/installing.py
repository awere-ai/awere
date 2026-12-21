"""Verify and install components, releases and data in an experiment."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast

from awere.base.canonical import canonical_bytes
from awere.base.lock.selectors import (
    COMPONENT_NAME,
)
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.base.schema import Schema, schema_digest
from awere.directories.sources import SourceRefused, install_data, walk
from awere.experiment import transaction
from awere.experiment.directory import (
    Experiment,
    Installed,
)
from awere.experiment.index import (
    ComponentRow,
    DataRow,
    Index,
    parse_index,
)
from awere.experiment.layout import entry_mode
from awere.experiment.pools import held_view
from awere.localrun.component_pool import (
    ComponentPool,
    PoolError,
    pool_name,
)
from awere.package.content import read_manifest_bytes
from awere.package.inspection import (
    PACK_FIX,
    PackageError,
    is_development,
    read_package_header,
)
from awere.package.layout import MANIFEST_FILE
from awere.release.manifest import FILE as RELEASE_FILE
from awere.release.reader import Component, Release
from awere.release.reader import verify as verify_release
from awere.runs.refusals import version_refusal
from awere.schemas.builtin import builtin_document
from awere.schemas.pool import Added, SchemaPoolError, refusal_class


def _package_copy(
    pool: ComponentPool, location: Path, stopped: str, *, ignore_dots: bool = False
) -> tuple[str, Path]:
    try:
        digest, placed, _ = pool.place(location, ignore_dots=ignore_dots)
    except PoolError as error:
        refuse(error.code, stopped, error.why, error.fix)
    return digest, placed


def _missing_package(experiment: Experiment, digest: str, stopped: str) -> bool:
    entry = transaction.Entry("components", pool_name(digest))
    if held_view(experiment).excludes(entry.pool, entry.path):
        return True
    try:
        if not entry.present(experiment.root):
            return True
        experiment.pool.verify(digest)
    except PoolError as error:
        refuse(error.code, stopped, error.why, error.fix)
    except ValueError as error:
        refuse("package_modified", stopped, str(error), "repair the component pool")
    return False


def install(
    experiment: Experiment, location: Path, *, components: tuple[str, ...] = ()
) -> Installed:
    """Install a release or one package after staging and revalidation."""
    stopped = f"install of {location}"
    for _ in range(3):
        try:
            installed = _install(experiment, location, components, stopped)
        except OSError as error:
            refuse(
                "install_failed", stopped, str(error), "check the experiment and retry"
            )
        if installed is not None:
            return installed
    transaction.changed(experiment.root, "the index changed repeatedly during staging")


def _install(
    experiment: Experiment, location: Path, components: tuple[str, ...], stopped: str
) -> Installed | None:
    with ExitStack() as lifetime:
        with experiment.lock("shared"):
            before = held_view(experiment)
            raw_index = before.index_bytes(experiment.root)
            index = parse_index(experiment.root, raw_index)
            if not location.is_dir():
                refuse(
                    "package_not_installable",
                    stopped,
                    "it is not a directory",
                    "install a release or component package directory, or import a run with `awere import FILE`",
                )
            if not components and entry_mode(location / RELEASE_FILE) is None:
                digest, source, missing = _stage_bare(
                    experiment, location, lifetime, stopped
                )
                release = None
            else:
                release = verify_release(location, spool_directory=experiment.root)
                selected = _select_components(release, components, stopped)
                required = {
                    (ref.id, ref.version)
                    for component in selected.values()
                    for ref in component.required_schemas
                }
                schemas = [
                    schema
                    for schema in release.schemas.schemas()
                    if not components or (schema.id, schema.version) in required
                ]
                new_index, existed = _installed_components(
                    index, release, selected, stopped
                )
                external = _required_schemas(experiment, selected, schemas, stopped)
                workspace = lifetime.enter_context(transaction.staging(experiment.root))
                staged = _stage_release(
                    experiment, workspace, selected, schemas, stopped
                )

        with experiment.lock("exclusive"):
            after = held_view(experiment)
            if release is None:
                transaction.revalidate_index(experiment.root, before, after)
                still_missing = _missing_package(experiment, digest, stopped)
                if not missing and still_missing:
                    transaction.changed(
                        experiment.root, f"package {digest} was removed"
                    )
                target = experiment.pool.directory / pool_name(digest)
                if still_missing:
                    transaction.publish_one(source, target, experiment.root)
                return Installed("package", target, still_missing, digest=digest)

            if after.index_bytes(experiment.root) != raw_index:
                return None
            updated = new_index.to_bytes() if new_index != index else raw_index
            if _required_schemas(experiment, selected, schemas, stopped) != external:
                transaction.changed(
                    experiment.root, "a required schema changed during staging"
                )
            schema_items = _schema_plan(experiment, schemas, stopped)
            missing_packages = {
                digest
                for digest in {component.digest for component in selected.values()}
                if _missing_package(experiment, digest, stopped)
            }
            rows = tuple(
                (name, component.digest, component.digest in missing_packages)
                for name, component in sorted(selected.items())
            )
            missing_entries = {
                transaction.Entry("components", pool_name(digest))
                for digest in missing_packages
            } | {
                transaction.Entry("schemas", f"{item.id}/{item.version}.json")
                for item in schema_items
                if item.added
            }
            notice = transaction.publish(
                experiment.root,
                workspace,
                {entry: staged[entry] for entry in missing_entries},
                raw_index,
                updated,
                journalled=True,
            )
            changed = bool(missing_entries) or updated != raw_index
            state: Literal["installed", "completed", "unchanged"] = (
                ("completed" if existed else "installed") if changed else "unchanged"
            )
            return Installed(
                "release",
                experiment.root,
                changed,
                release.digest,
                tuple(schema_items),
                state,
                rows,
                notice,
            )


def _stage_bare(
    experiment: Experiment,
    location: Path,
    lifetime: ExitStack,
    stopped: str,
) -> tuple[str, Path, bool]:
    if is_development(location):
        refuse(
            "package_not_installable",
            stopped,
            "it is a development directory",
            f"{PACK_FIX}, and install the package",
        )
    if not (location / MANIFEST_FILE).is_file():
        refuse(
            "package_not_installable",
            stopped,
            f"the directory has neither {RELEASE_FILE} nor {MANIFEST_FILE}",
            "install a release or component package directory",
        )
    workspace = lifetime.enter_context(transaction.staging(experiment.root))
    digest, source = _package_copy(
        ComponentPool(workspace / "components"), location, stopped
    )
    try:
        read_package_header(read_manifest_bytes(source / MANIFEST_FILE))
    except PackageError as error:
        refuse(error.code, stopped, error.why, error.fix or PACK_FIX)
    except ValueError as error:
        if version := version_refusal(error, stopped):
            raise version from error
        refuse(
            "manifest_invalid",
            stopped,
            str(error),
            f"correct the manifest and {PACK_FIX}",
            RefusalClass.VALIDITY,
        )
    return digest, source, _missing_package(experiment, digest, stopped)


def _stage_release(
    experiment: Experiment,
    workspace: Path,
    selected: dict[str, Component],
    schemas: Sequence[Schema],
    stopped: str,
) -> dict[transaction.Entry, Path]:
    _schema_plan(experiment, schemas, stopped)
    staged: dict[transaction.Entry, Path] = {}
    pool = ComponentPool(workspace / "components")
    for component in selected.values():
        digest, path = _package_copy(pool, component.path, stopped, ignore_dots=True)
        if digest != component.digest:
            refuse(
                "package_changed",
                stopped,
                f"{component.path} changed during staging",
                "repack the release",
            )
        staged[transaction.Entry("components", path.name)] = path
        _missing_package(experiment, digest, stopped)
    for schema in schemas:
        entry = transaction.Entry("schemas", f"{schema.id}/{schema.version}.json")
        path = entry.target(workspace)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(canonical_bytes(schema.document))
        path.chmod(0o444)
        staged[entry] = path
    return staged


def _select_components(
    release: Release, names: tuple[str, ...], stopped: str
) -> dict[str, Component]:
    if not names:
        return release.components
    missing = sorted(set(names) - release.components.keys())
    if missing:
        refuse(
            "release_component_unknown",
            stopped,
            f"unknown component {missing[0]!r}",
            "select component names listed in the release",
        )
    return {name: release.components[name] for name in sorted(set(names))}


def _required_schemas(
    experiment: Experiment,
    selected: dict[str, Component],
    schemas: Sequence[Schema],
    stopped: str,
) -> dict[str, str]:
    carried = {(schema.id, schema.version) for schema in schemas}
    external = {}
    refs = {
        ref for component in selected.values() for ref in component.required_schemas
    }
    for ref in sorted(refs, key=str):
        if (ref.id, ref.version) in carried or builtin_document(
            ref.id, ref.version
        ) is not None:
            continue
        try:
            held = experiment.schema_pool.get(ref.id, ref.version)
        except SchemaPoolError as error:
            refuse(error.code, stopped, error.why, error.fix, refusal_class(error.code))
        if held is None:
            refuse(
                "schema_unresolved",
                stopped,
                f"required schema {ref} is missing",
                "install the release that provides the schema",
            )
        external[str(ref)] = schema_digest(held)
    return external


def _schema_plan(
    experiment: Experiment, schemas: Sequence[Schema], stopped: str
) -> list[Added]:
    try:
        return experiment.schema_pool.plan(schemas, stopped)
    except SchemaPoolError as error:
        refuse(error.code, stopped, error.why, error.fix, refusal_class(error.code))


def _installed_components(
    index: Index, release: Release, selected: dict[str, Component], stopped: str
) -> tuple[Index, bool]:
    project = cast(str, release.manifest["name"])
    version = cast(str, release.manifest["release_version"])
    rows = dict(index.components)
    existed = False
    for short_name, component in sorted(selected.items()):
        name = f"{project}.{short_name}"
        key = name, version
        old = rows.get(key)
        if old is not None:
            existed = True
            if old.digest != component.digest:
                refuse(
                    "component_version_conflict",
                    stopped,
                    f"{name}@{version} tracks {old.digest}, and the release has {component.digest}",
                    "give the changed component a new version",
                )
        rows[key] = ComponentRow(name, version, component.digest)
    return replace(index, components=rows), existed


def _check_data_name(name: str, stopped: str) -> None:
    if not COMPONENT_NAME.fullmatch(name):
        refuse(
            "data_name_invalid",
            stopped,
            f"{name!r} is not a valid data name",
            "use a name matching [a-z][a-z0-9-]*",
        )


def _data_index(index: Index, digest: str, name: str | None, stopped: str) -> Index:
    if name is None:
        return index
    old = index.data_named(name)
    if old is not None and old.digest != digest:
        refuse(
            "data_name_conflict",
            stopped,
            f"{name!r} already names {old.digest}, not {digest}",
            f"choose another name or run `awere remove data {name}` first",
        )
    row = index.data.get(digest, DataRow(digest))
    updated = DataRow(digest, tuple(sorted({*row.names, name})))
    return replace(index, data={**index.data, digest: updated})


def install_tree(
    experiment: Experiment,
    location: Path,
    *,
    name: str | None = None,
) -> Installed:
    """Copy and verify a data tree under the shared hold before publishing it."""
    stopped = f"install of the data {location}"
    if name is not None:
        _check_data_name(name, stopped)
    try:
        with ExitStack() as lifetime:
            with experiment.lock("shared"):
                before = held_view(experiment)
                raw_index = before.index_bytes(experiment.root)
                index = parse_index(experiment.root, raw_index)
                if not location.is_dir():
                    refuse(
                        "package_not_installable",
                        stopped,
                        "it is not a directory",
                        "name the directory that holds the data",
                    )
                if experiment.temporary_directory.resolve().is_relative_to(
                    location.resolve()
                ):
                    refuse(
                        "data_source_overlap",
                        stopped,
                        "the data source contains the experiment's staging directory",
                        "name a data subdirectory or copy the data to a separate directory",
                    )
                workspace = lifetime.enter_context(transaction.staging(experiment.root))
                digest, source, _ = install_data(workspace / "data", location)
                updated = _data_index(index, digest, name, stopped)
                entry = transaction.Entry("data", source.name)
                was_present = not before.excludes(
                    entry.pool, entry.path
                ) and entry.present(experiment.root)
            with experiment.lock("exclusive"):
                after = held_view(experiment)
                transaction.revalidate_index(experiment.root, before, after)
                target = entry.target(experiment.root)
                present = entry.present(experiment.root)
                if was_present and not present:
                    transaction.changed(
                        experiment.root, f"data tree {digest} was removed"
                    )
                if present and walk(target, check_writable=False) != digest:
                    refuse(
                        "data_modified",
                        stopped,
                        f"the data tree {digest} was modified",
                        "restore the data tree",
                    )
                notice = transaction.publish(
                    experiment.root,
                    workspace,
                    {} if present else {entry: source},
                    raw_index,
                    updated.to_bytes() if index != updated else raw_index,
                    journalled=digest in updated.data,
                )
                return Installed(
                    "data",
                    target,
                    not present or index != updated,
                    digest=digest,
                    notice=notice,
                    name=name,
                )
    except SourceRefused as error:
        refuse(
            error.problem.code,
            stopped,
            error.problem.why,
            "keep regular files, directories and links in data",
        )
    except (OSError, ValueError) as error:
        refuse("install_failed", stopped, str(error), "check the experiment and retry")

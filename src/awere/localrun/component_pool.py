"""The component pool of an experiment directory, and resolution from it.

- `ComponentPool` is the `components/` directory of an experiment directory: one
  directory `sha256-<hex>` per package version, named by its package digest
  (S6 6.2, S7 7.4.1), holding exactly the package's files (`manifest.json`, the
  bundle, the data parts and the optional scenario files), read-only. A package enters it by a
  copy that is verified and renamed into place in one step; a development directory
  is packed into it the same way. A run verifies it again when it unpacks it.
- `PackageResolver` resolves the components of a run spec and their schemas: a
  component named by path is a package or a development directory relative to the
  spec's directory, copied (or packed) into the pool; one named by digest is looked up
  in the pool. A schema is resolved from the built-ins, then from the experiment's
  schema pool (`awere.schemas`). A component carries no schema: one whose bundle
  holds a `schemas/` directory or a schema document is refused
  (`component_schema_present`).
"""

from __future__ import annotations

import os
import secrets
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.experiment_layout import DATA, SCHEMAS, sibling_pool
from awere.base.filesystem import remove_tree
from awere.base.lock.manifest import Manifest, manifest_digest
from awere.base.refusal import Refused
from awere.base.schema.compat import SchemaRef
from awere.base.tar import open_regular
from awere.directories.sources import DataPool
from awere.lock.resolver import ResolutionError, ResolvedComponent
from awere.lock.runspec import ComponentRef
from awere.package.content import read_manifest_bytes
from awere.package.inspection import (
    INSTALL_FIX,
    PACK_FIX,
    POOL_PREFIX,
    PackageError,
    bundle_schema_content,
    is_development,
    is_pool_package,
    package_digest,
    package_files,
    pool_digest,
)
from awere.package.layout import MANIFEST_FILE
from awere.package.pack import COMPONENT_SCHEMA_FIX, pack
from awere.release.manifest import FILE as RELEASE_MANIFEST
from awere.release.manifest import read_manifest as read_release_manifest
from awere.schemas.builtin import builtin_document, builtin_schemas, is_builtin
from awere.schemas.package import release_document_path
from awere.schemas.pool import INSTALL_FIX as SCHEMA_INSTALL_FIX
from awere.schemas.pool import SchemaPool, SchemaPoolError
from awere.workspace import process_alive

__all__ = ["MANIFEST_FILE"]

SCHEMAS_DIRECTORY = "schemas"
"""The directory name that a component package must not have (schemas live in schema
packages), and the schema pool's directory beside `components/`."""
TEMPORARY_PREFIX = "awere-tmp-"
"""A copy on its way into the pool: this prefix, the copying process and a random part."""


class PoolError(ValueError):
    """A package cannot enter the pool, or a pool package is not what its name says.

    `code`, `why` and `fix` are the parts of the refusal that a caller raises."""

    def __init__(self, code: str, why: str, fix: str) -> None:
        super().__init__(why)
        self.code = code
        self.why = why
        self.fix = fix


def schema_content(
    directory: Path, *, ignore_dots: bool = False, spool_directory: Path | None = None
) -> str | None:
    """What makes the package `directory` carry a schema: its bundle's `schemas/`
    directory or the first schema document among the bundle's files, found by content
    whatever the file's name (also one of a schema language that is no longer read).

    Raises:
        PoolError: `directory` is not a component package.
    """
    try:
        return bundle_schema_content(
            directory, ignore_dots=ignore_dots, spool_directory=spool_directory
        )
    except PackageError as error:
        raise PoolError(error.code, error.why, package_fix(error)) from None


def package_fix(error: PackageError) -> str:
    """The fix of a directory that is not a component in either form."""
    if error.fix is not None:
        return error.fix
    if error.code == "package_too_large":
        return "use a smaller package or a reader with a larger limit"
    if error.code in ("package_entry_unknown", "package_invalid"):
        return (
            "remove what neither a package nor a development directory holds, or pack"
            f" the development directory again ({PACK_FIX})"
        )
    if error.code in ("data_part_missing", "data_part_undeclared"):
        return (
            "make the manifest's `data` entries and the data parts agree, and pack"
            " again"
        )
    return f"pack the component again ({PACK_FIX})"


def refuse_schema_content(
    directory: Path, *, ignore_dots: bool = False, spool_directory: Path | None = None
) -> None:
    """Raise `PoolError` `component_schema_present` when the package carries a schema."""
    found = schema_content(
        directory, ignore_dots=ignore_dots, spool_directory=spool_directory
    )
    if found is not None:
        raise PoolError(
            "component_schema_present",
            f"the component package {directory} carries {found}: a component package"
            " holds no schemas, only {id, version} references to them",
            COMPONENT_SCHEMA_FIX,
        )


def pool_name(digest: str) -> str:
    """The pool directory name of the package with package digest `digest`."""
    algorithm, _, hexdigest = digest.partition(":")
    if algorithm != "sha256" or pool_digest(POOL_PREFIX + hexdigest) is None:
        raise PoolError(
            "digest_invalid",
            f"{digest!r} is not a package digest",
            "give a digest of the form sha256:<64 hex digits>",
        )
    return POOL_PREFIX + hexdigest


def _read_only(root: Path) -> None:
    """Make the files of a package read-only. The directories keep their owner's write
    permission, so that an experiment directory can be deleted like any other
    directory; a file added to a package is found by the verification, as a changed
    one is."""
    for name in package_files(root).names:
        (root / name).chmod(0o444)


def _copy(source: Path, target: Path, *, ignore_dots: bool) -> None:
    """Copy the files of the package `source`, or pack the development directory
    `source`, into the new directory `target`.

    Raises:
        PoolError: the development directory cannot be packed.
    """
    if is_development(source):
        try:
            pack(source, target)
        except Refused as refused:
            refusal = refused.refusal
            raise PoolError(refusal.code, refusal.why, refusal.fix) from None
        return
    target.mkdir()
    for name in package_files(source, ignore_dots=ignore_dots).names:
        if "/" in name:
            (target / name).parent.mkdir(exist_ok=True)
        with (
            open_regular(source / name) as incoming,
            (target / name).open("wb") as outgoing,
        ):
            shutil.copyfileobj(incoming, outgoing)


class ComponentPool:
    """The `components/` directory of an experiment directory."""

    def __init__(
        self,
        directory: Path,
        *,
        data_directory: Path | None = None,
        schemas_directory: Path | None = None,
        hidden: frozenset[str] = frozenset(),
        hidden_schemas: frozenset[str] = frozenset(),
        hidden_data: frozenset[str] = frozenset(),
        staging_directory: Path | None = None,
    ) -> None:
        self.directory = directory
        self.hidden = hidden
        self.hidden_schemas = hidden_schemas
        self.hidden_data = hidden_data
        self.staging_directory = staging_directory
        self.data_directory = (
            data_directory
            if data_directory is not None
            else sibling_pool(directory, DATA)
        )
        self.schemas_directory = (
            schemas_directory
            if schemas_directory is not None
            else sibling_pool(directory, SCHEMAS)
        )

    def path(self, digest: str) -> Path | None:
        """The pool directory of the package with this package digest, if present."""
        try:
            found = self.directory / pool_name(digest)
        except PoolError:
            return None
        return found if found.name not in self.hidden and found.is_dir() else None

    def packages(self) -> list[str]:
        """The package digests of the packages in the pool, sorted."""
        if not self.directory.is_dir():
            return []
        return sorted(
            digest
            for entry in self.directory.iterdir()
            if entry.name not in self.hidden
            and entry.is_dir()
            and (digest := pool_digest(entry.name)) is not None
        )

    def clean(self) -> list[Path]:
        """Remove the copies that a process left behind when it ended before it
        renamed them into place; return what was removed."""
        removed: list[Path] = []
        if not self.directory.is_dir():
            return removed
        for entry in sorted(self.directory.iterdir()):
            if not entry.name.startswith(TEMPORARY_PREFIX):
                continue
            pid_text = entry.name[len(TEMPORARY_PREFIX) :].partition("-")[0]
            if pid_text.isdigit() and process_alive(int(pid_text)):
                continue
            remove_tree(entry)
            removed.append(entry)
        return removed

    def place(
        self, source: Path, *, ignore_dots: bool = False
    ) -> tuple[str, Path, bool]:
        """Copy the package `source` into the pool, or pack the development directory
        `source` into it, unless its version is there already: (its package digest,
        its pool directory, whether it was added). The copy goes to a temporary
        directory in the pool, is verified against the source's digest, made
        read-only and renamed into place.

        Raises:
            PoolError: `source` is not a package, cannot be digested, or changed
                while it was copied; or the copy in the pool was modified.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            digest = package_digest(
                source, ignore_dots=ignore_dots, spool_directory=self.directory
            )
        except PackageError as error:
            raise PoolError(error.code, error.why, package_fix(error)) from None
        except OSError as error:
            raise PoolError(
                "package_unreadable", str(error), "repair the package directory"
            ) from None
        refuse_schema_content(
            source, ignore_dots=ignore_dots, spool_directory=self.directory
        )
        found = self.path(digest)
        if found is not None:
            self.verify(digest)  # a copy that is there is used only if it is intact
            return digest, found, False
        temporary = (
            self.directory / f"{TEMPORARY_PREFIX}{os.getpid()}-{secrets.token_hex(4)}"
        )
        try:
            _copy(source, temporary, ignore_dots=ignore_dots)
            try:
                copied = package_digest(temporary)
            except PackageError as error:
                raise PoolError(error.code, error.why, package_fix(error)) from None
            if copied != digest:
                raise PoolError(
                    "package_changed",
                    f"{source} changed while it was copied into the pool",
                    "leave the package unchanged while a run starts, and start again",
                )
            _read_only(temporary)
            target = self.directory / pool_name(digest)
            try:
                temporary.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
                remove_tree(temporary)  # another process placed it first
                return digest, target, False
            return digest, target, True
        except BaseException:
            remove_tree(temporary)
            raise

    def verify(self, digest: str) -> Path:
        """The pool directory of `digest`, after checking that its content still has
        that digest.

        Raises:
            PoolError: the package is not in the pool, or it was modified.
        """
        found = self.path(digest)
        if found is None:
            raise PoolError(
                "component_not_found",
                f"the package {digest} is not in the component pool {self.directory}",
                f"install it: `{INSTALL_FIX}`",
            )
        try:
            actual = package_digest(found)
        except PackageError as error:
            if error.code == "package_too_large":
                raise PoolError(error.code, error.why, package_fix(error)) from None
            raise PoolError(
                "package_modified",
                f"the pool package {found} was modified: {error.why}",
                f"delete it and install it again: `{INSTALL_FIX}`",
            ) from None
        except OSError as error:
            actual = f"unreadable ({error})"
        if actual != digest:
            raise PoolError(
                "package_modified",
                f"the pool package {found} was modified: its content has the digest "
                f"{actual}",
                f"delete it and install it again: `{INSTALL_FIX}`",
            )
        return found

    def remove(self, digest: str) -> None:
        """Delete one package from the pool."""
        found = self.path(digest)
        if found is not None:
            remove_tree(found)


def _resolution_error(prefix: str, error: PoolError) -> ResolutionError:
    """The resolution error of a pool error: a fault of the component (its form, its
    content, a pool copy that was modified) keeps its code and fix; a missing package
    or a fault of the pool itself is a resolution error with the fix in its text."""
    if error.code in (
        "component_not_found",
        "digest_invalid",
        "package_changed",
        "package_unreadable",
        "pool_write_failed",
    ):
        return ResolutionError(f"{prefix}{error.why}; {error.fix}")
    return ResolutionError(f"{prefix}{error.why}", code=error.code, fix=error.fix)


@dataclass
class PackageResolver:
    """Resolves components and schemas for planning, restore, derive and launch.

    A component named by path is the packed package directory at that path relative
    to `base` (the run spec's directory); it is copied into `pool` and resolved to
    its pool directory. A component named by package digest is found in `pool`
    only: there is no search. Without a pool (planning outside an experiment
    directory), a path resolves to the package directory in place and a digest is
    refused.

    A schema is resolved from the built-ins (`awere.schemas.builtin`), then from
    `schemas`, the schema pool: by default the `schemas/` directory beside the
    component pool, that is the experiment's. Without either pool there are only the
    built-ins. A package that carries a schema is refused (`component_schema_present`).
    """

    pool: ComponentPool | None
    base: Path | None = None
    schemas: SchemaPool | None = None
    _paths: dict[str, Path] = field(default_factory=dict)
    _manifests: dict[str, Manifest] = field(default_factory=dict)
    placed: list[str] = field(default_factory=list)
    """The digests this resolver copied into the pool, in order."""
    _pending: dict[str, Path] = field(default_factory=dict)
    """Package directories resolved in place that `commit` has yet to copy into the
    pool, by package digest."""
    _schema_packages: set[Path] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.schemas is None and self.pool is not None:
            self.schemas = SchemaPool(
                self.pool.schemas_directory, hidden=self.pool.hidden_schemas
            )

    def component(self, ref: ComponentRef) -> ResolvedComponent:
        if ref.digest is not None:
            try:
                found = self.pooled(ref.digest)
            except PoolError as error:
                raise _resolution_error(f"{ref}: ", error) from None
            if found is None:
                where = (
                    f"the component pool {self.pool.directory}"
                    if self.pool is not None
                    else "a component pool: this planning has no experiment directory"
                )
                raise ResolutionError(
                    f"{ref}: no package with this package digest is in {where}; "
                    f"install it with `{INSTALL_FIX}`"
                )
            return self.register(found, ref.digest)
        assert ref.path is not None
        if self.base is None:
            raise ResolutionError(
                f"{ref.path}: a component path is relative to the run spec's "
                "directory, and this run spec was given as a document without one"
            )
        directory = self.base / ref.path
        if directory.parent.name == "components":
            self._schema_packages.add(directory.parent.parent.resolve())
        return self.add(directory)

    def add(self, directory: Path) -> ResolvedComponent:
        """Resolve the package directory `directory` (a spec path or a rebind's new
        version).

        Nothing is written: a package that the pool does not hold yet is resolved in
        place and waits in `_pending`, so that a refused plan leaves the pool as it
        was. `commit` copies it into the pool (`lock_manifests` and `plan` call it
        once the plan is accepted); a version that the pool holds is verified and
        resolved to the pool's copy. Without a pool the package stays in place.
        """
        directory = directory.resolve()
        if (
            self.pool is not None
            and directory.parent == self.pool.directory.resolve()
            and directory.name in self.pool.hidden
        ):
            raise ResolutionError(f"{directory}: package not in the committed pool")
        try:
            digest = package_digest(
                directory,
                spool_directory=self.pool.directory.parent if self.pool else None,
            )
        except PackageError as error:
            raise ResolutionError(
                f"{directory}: {error.why}",
                code=error.code,
                fix=package_fix(error),
            ) from None
        except OSError as error:
            raise ResolutionError(f"{directory}: {error}") from None
        if self.pool is None:
            return self.register(directory, digest)
        if self.pool.path(digest) is None:
            self._pending[digest] = directory
            return self.register(directory, digest)
        try:
            found = self.pool.verify(digest)  # a copy that is there is used if intact
        except PoolError as error:
            raise _resolution_error(f"{directory}: ", error) from None
        return self.register(found, digest)

    def commit(self) -> None:
        """Copy the packages that wait (`add`) into the pool, verified.

        Raises:
            PoolError: a package is not what it was when it was resolved, or cannot
                be copied.
        """
        assert self.pool is not None or not self._pending
        if not self._pending:
            return
        assert self.pool is not None
        destination = self.pool
        if self.pool.staging_directory is not None:
            destination = ComponentPool(self.pool.staging_directory / "components")
        for digest in sorted(self._pending):
            directory = self._pending[digest]
            try:
                placed_digest, placed, added = destination.place(directory)
            except OSError as error:
                raise PoolError(
                    "pool_write_failed",
                    f"{directory}: copying it into the component pool failed: {error}",
                    "check the experiment directory, then start again",
                ) from None
            if placed_digest != digest:
                raise PoolError(
                    "package_changed",
                    f"{directory} changed after it was planned",
                    "leave the package unchanged while a run starts, and start again",
                )
            if added:
                self.placed.append(digest)
            self._paths[digest] = placed
            del self._pending[digest]

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)

    def resolved_digests(self) -> set[str]:
        """Packages resolved from path or read from the pool."""
        return set(self._paths)

    def adopt_pool(self, pool: ComponentPool) -> None:
        """Use the published pool after a transaction moves staged packages."""
        self.pool = pool
        self.schemas = SchemaPool(pool.schemas_directory, hidden=pool.hidden_schemas)
        for digest in self.placed:
            self._paths[digest] = pool.directory / pool_name(digest)

    def pooled(self, digest: str, *, verify: bool = True) -> Path | None:
        """The package directory of `digest`: one resolved already, or the pool's,
        which is verified first (`verify=False` leaves that to the caller).

        Raises:
            PoolError: the pool's copy was modified.
        """
        known = self._paths.get(digest)
        if known is not None:
            return known
        if self.pool is None or self.pool.path(digest) is None:
            return None
        if not verify:
            return self.pool.path(digest)
        return self.pool.verify(digest)

    def register(self, directory: Path, digest: str) -> ResolvedComponent:
        """Resolve the package directory `directory` whose package digest is
        `digest`, with its manifest and schemas."""
        try:
            document = parse_json_bytes(read_manifest_bytes(directory / MANIFEST_FILE))
        except PackageError as error:
            raise ResolutionError(
                error.why, code=error.code, fix=package_fix(error)
            ) from None
        except (OSError, ValueError) as error:
            raise ResolutionError(f"{directory / MANIFEST_FILE}: {error}") from None
        if digest not in self._paths and not is_pool_package(directory):
            # A pool package was checked when it was placed; its digest is verified
            # before it runs.
            try:
                refuse_schema_content(
                    directory,
                    spool_directory=self.pool.directory.parent if self.pool else None,
                )
            except PoolError as error:
                raise _resolution_error("", error) from None
        self._paths[digest] = directory
        try:
            self._manifests[manifest_digest(document)] = Manifest.from_document(
                document
            )
        except ValueError:
            pass  # planning refuses the invalid manifest
        return ResolvedComponent(digest, document)

    def schema(self, ref: SchemaRef) -> JsonValue:
        """The document of `ref`: a built-in, else the schema pool's.

        Raises:
            ResolutionError: neither has it (`schema_unresolved`), or the pool's
                document is damaged.
        """
        found = builtin_document(ref.id, ref.version)
        if found is not None:
            return found
        if self.schemas is not None:
            try:
                found = self.schemas.get(ref.id, ref.version)
            except SchemaPoolError as error:
                raise ResolutionError(
                    error.why, code=error.code, fix=error.fix
                ) from None
        if found is not None:
            return found
        if is_builtin(ref.id):
            published = ", ".join(
                str(schema.version)
                for schema in builtin_schemas()
                if schema.id == ref.id
            )
            raise ResolutionError(
                f"no schema {ref}: the framework publishes {ref.id} only at"
                f" {published}, and a built-in id is never imported",
                code="schema_unresolved",
                fix=f"declare a published version of {ref.id}",
            )
        where = (
            f"the schema pool {self.schemas.directory}"
            if self.schemas is not None
            else "a schema pool: this planning has no experiment directory"
        )
        raise ResolutionError(
            f"no schema {ref}: it is not built in, and it is not in {where}",
            code="schema_unresolved",
            fix=SCHEMA_INSTALL_FIX,
            schema_package=self._schema_package_for(ref),
        )

    def _schema_package_for(self, ref: SchemaRef) -> str | None:
        """Find the release of a path-based component for the install hint."""
        matches = []
        for directory in self._schema_packages:
            if not (directory / RELEASE_MANIFEST).is_file():
                continue
            try:
                manifest = read_release_manifest(directory)
            except Refused:
                continue
            if (
                "schemas" in manifest
                and release_document_path(
                    directory / SCHEMAS_DIRECTORY, ref.id, ref.version
                ).is_file()
            ):
                matches.append(directory)
        return str(matches[0]) if len(matches) == 1 else None

    def network_package(self, digest: str) -> JsonValue:
        """The manifest of the network package `digest` (S9 9.6.9), found in the pool
        only, as a component named by digest is; its directory is then known.

        Raises:
            ResolutionError: it is not in the pool, or it was modified.
        """
        try:
            found = self.pooled(digest)
        except PoolError as error:
            raise _resolution_error(f"network package {digest}: ", error) from None
        if found is None:
            raise ResolutionError(
                f"network package {digest}: it is not in the component pool",
                code="component_not_found",
                fix=f"install it: `{INSTALL_FIX}`",
            )
        try:
            document = parse_json_bytes((found / MANIFEST_FILE).read_bytes())
        except (OSError, ValueError) as error:
            raise ResolutionError(f"{found / MANIFEST_FILE}: {error}") from None
        self._paths[digest] = found
        return cast(JsonValue, document)

    def locate(self, digests: set[str]) -> None:
        """Resolve the packages of a lock from the pool, by package digest."""
        for digest in sorted(digests - set(self._paths)):
            found = self.pooled(digest, verify=False)
            if found is not None:
                self.register(found, digest)

    def data_pool(self) -> Path | None:
        """The experiment's data pool, beside the component pool."""
        return None if self.pool is None else self.pool.data_directory

    def data_view(self) -> Path | DataPool | None:
        """The data pool as seen by the holder of the experiment read lock."""
        if self.pool is not None and self.pool.hidden_data:
            return DataPool(self.pool.data_directory, self.pool.hidden_data)
        return self.data_pool()

    def package_path(self, digest: str) -> Path | None:
        """The directory a host is launched from: the pool's copy. A package that
        still waits for `commit` has none."""
        return None if digest in self._pending else self._paths.get(digest)

    def directory_of(self, digest: str) -> Path | None:
        """Where the package was resolved, also while it waits for `commit`."""
        return self._paths.get(digest)

    def manifest(self, digest: str) -> Manifest:
        """A resolved manifest by its manifest digest."""
        return self._manifests[digest]

    def manifests(self) -> dict[str, Manifest]:
        """Every resolved manifest, by manifest digest."""
        return dict(self._manifests)

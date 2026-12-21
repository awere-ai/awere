"""The experiment export container (S7 7.4.9): runs, the pools, sources and attachments.

An experiment export (`awere.experiment-export`) is a ZIP file that holds one experiment
directory's content as members, each named and described by the root member
`experiment-export.json`:

- `runs/<run-id>.awere-run`: one run export per run of `runs/`, byte for byte as `export run`
  writes it (and sealed under the export key, when one was given);
- `components/sha256-<hex>/<file>`: the files of every package of the component pool
  (`manifest.json`, the bundle and the scenario files), so that the package digest can be
  recomputed;
- `schemas/<id>/<major>.<minor>.json`: every document of the schema pool;
- `sources/<name>`: the imported run exports and checkpoint files of `sources/`, as they are;
- `attachments/<path>`: files the exporter chose to carry. AWERE never unpacks, reads or runs
  them: they are verified as bytes and left in the export.

The container carries code (component packages) and loading never executes any of it.
This module writes and verifies the container; `awere.experiment.exchange` gathers the
content of a directory and creates the directory of a load.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, cast

from awere.base.canonical import (
    JsonValue,
    canonical_bytes,
    require_canonical_json,
)
from awere.base.limits import SIZE_FIX, max_decoded_bytes, size_limit_reason
from awere.base.lock.selectors import release_reserved
from awere.base.schema import Version, parse_schema, validate
from awere.base.tar import BundleError, TarBudget
from awere.base.versions import check_version
from awere.export.container import (
    CHUNK,
    STRUCTURAL_LIMIT,
    decoded_zip_size,
    safe_member,
    validated_members,
    zip_info,
)
from awere.export.publication import (
    export_parent,
    publish_export,
    remove_temporary,
    staging,
)
from awere.package.content import PackedContent, content_digest
from awere.package.inspection import read_package_header
from awere.package.layout import MANIFEST_FILE, check_data, check_names, declared_data
from awere.schemas.builtin import builtin_schema
from awere.values.common import Sha256Digest
from awere.version import __version__

EXPERIMENT_EXPORT_FORMAT = "awere.experiment-export"
EXPERIMENT_EXPORT_VERSION = 1
ROOT_PATH = "experiment-export.json"
"""The root member; its presence tells an experiment export from a run export."""
RUNS = "runs/"
COMPONENTS = "components/"
SCHEMAS = "schemas/"
SOURCES = "sources/"
ATTACHMENTS = "attachments/"
RUN_SUFFIX = ".awere-run"
POOL_PREFIX = "sha256-"

_ROOT_FIELDS = {"format", "version", "creation", "content", "content_root"}
_CONTENT_FIELDS = {
    "experiment",
    "runs",
    "components",
    "schemas",
    "sources",
    "attachments",
}
INVENTORY_FIELDS = (
    "unread_sources",
    "packages_missing",
    "schemas_missing",
    "component_names",
    "data",
    "images",
    "externals",
)
DOCUMENT_KINDS = ("specs", "changes")


def tree_member(digest: str) -> str:
    return f"data/trees/{POOL_PREFIX}{digest.removeprefix('sha256:')}.json"


def blob_member(digest: str) -> str:
    return f"data/blobs/{POOL_PREFIX}{digest.removeprefix('sha256:')}"


_FILE_FIELDS = {"path", "digest", "size"}
_RUN_FIELDS = {"run_id", "path", "digest", "size", "content_root"}
_PACKAGE_FIELDS = {"package_digest", "files"}
_PACKAGE_FILE_FIELDS = {"path", "digest", "size"}
_DESCRIPTOR_FIELDS = {"name", "description", "protect_data"}


class ExperimentExportError(ValueError):
    """The container is malformed, altered or not an experiment export."""


class ExperimentExportTooLarge(ExperimentExportError):
    """The reader reached an engineering limit."""

    def __init__(self, why: str, fix: str | None = None) -> None:
        super().__init__(why)
        self.fix = fix or "use a reader with a larger limit"


@dataclass(frozen=True, slots=True)
class PackageSource:
    """A component package to carry: its package digest and its directory."""

    package_digest: str
    directory: Path
    files: tuple[str, ...]
    """The names of the package's files, sorted."""


@dataclass(frozen=True, slots=True)
class ExportContent:
    """What an experiment export carries, as files on disk."""

    descriptor: Mapping[str, str | bool]
    runs: Sequence[tuple[str, Path, str]] = ()
    """`(run id, run export file, its content root)`."""
    packages: Sequence[PackageSource] = ()
    schemas: Sequence[tuple[str, Path]] = ()
    """`(path inside schemas/, file)`: `<id>/<major>.<minor>.json`."""
    sources: Sequence[Path] = ()
    attachments: Sequence[tuple[str, Path]] = ()
    """`(path inside attachments/, file)`."""
    inventory: Mapping[str, object] = field(default_factory=dict)
    trees: Mapping[str, bytes] = field(default_factory=dict)
    blobs: Mapping[str, Path] = field(default_factory=dict)
    documents: Mapping[str, bytes] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExportReport:
    """What `write_experiment_export` wrote."""

    content_root: str
    runs: tuple[str, ...]
    packages: tuple[str, ...]
    schemas: tuple[str, ...]
    """The paths inside `schemas/`."""
    sources: tuple[str, ...]
    attachments: tuple[str, ...]
    inventory: Mapping[str, object]


def package_member_prefix(package_digest: str) -> str:
    """The member prefix of a package: `components/sha256-<hex>/`."""
    return f"{COMPONENTS}{POOL_PREFIX}{package_digest.removeprefix('sha256:')}/"


def _copy_member(archive: zipfile.ZipFile, path: str, source: Path) -> tuple[str, int]:
    """Copy `source` into the member `path`; return its digest and size."""
    info = zip_info(ExperimentExportError, path, compression=zipfile.ZIP_STORED)
    hasher = hashlib.sha256()
    size = 0
    with (
        source.open("rb") as stream,
        archive.open(info, "w", force_zip64=True) as target,
    ):
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            target.write(chunk)
            hasher.update(chunk)
            size += len(chunk)
    return f"sha256:{hasher.hexdigest()}", size


def _regular(path: Path) -> None:
    """Refuse anything but a regular file (no link, no special file)."""
    if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
        raise ExperimentExportError(f"{path} is not a regular file")


def attachment_files(
    paths: Sequence[Path],
) -> list[tuple[str, Path]]:
    """The attachments `(path inside attachments/, file)` of the files and directories
    in `paths`: a file is carried under its name, a directory under its name with its
    regular files below it. Links and special files are refused; two attachments of one
    name are refused.

    Raises:
        ExperimentExportError: a path is missing, is a link or a special file, or
            two attachments would have one name.
    """

    def unreadable(error: OSError) -> None:
        raise ExperimentExportError(f"unreadable attachment: {error}") from error

    found: dict[str, Path] = {}
    for path in paths:
        if not path.exists() and not path.is_symlink():
            raise ExperimentExportError(f"the attachment {path} does not exist")
        if path.is_symlink():
            raise ExperimentExportError(f"the attachment {path} is a link")
        if path.is_dir():
            for directory, names, files in os.walk(
                path, followlinks=False, onerror=unreadable
            ):
                names.sort()
                for name in names:
                    if (Path(directory) / name).is_symlink():
                        raise ExperimentExportError(
                            f"{Path(directory) / name} is a link"
                        )
                for name in sorted(files):
                    file = Path(directory) / name
                    _regular(file)
                    relative = PurePosixPath(
                        path.name, *file.relative_to(path).parts
                    ).as_posix()
                    _add_attachment(found, relative, file)
            continue
        _regular(path)
        _add_attachment(found, path.name, path)
    return sorted(found.items())


def _add_attachment(found: dict[str, Path], relative: str, file: Path) -> None:
    safe_member(ExperimentExportError, ATTACHMENTS + relative)
    if relative in found:
        raise ExperimentExportError(
            f"two attachments would be named {relative}; rename one"
        )
    found[relative] = file


def write_experiment_export(output: Path, content: ExportContent) -> ExportReport:
    """Write the experiment export `output` (failure-atomic: it appears whole or not at
    all). The output must not exist.

    Raises:
        ExperimentExportError: the output exists, or a file to carry is not a regular
            file.
    """
    if output.exists() or output.is_symlink():
        raise ExperimentExportError("the experiment export output exists already")
    project_protected = content.descriptor.get("protect_data") is True
    protect_data = content.inventory.get("protect_data", project_protected)
    if type(protect_data) is not bool or (project_protected and not protect_data):
        raise ExperimentExportError("experiment inventory contradicts protect_data")
    if protect_data and (content.trees or content.blobs):
        raise ExperimentExportError("protect_data forbids carrying trees and blobs")
    parent = export_parent(ExperimentExportError, output)
    final = parent / output.name
    workspace = staging(parent)
    temporary = Path(workspace.name) / "experiment-export.partial"
    try:
        temporary.touch(mode=0o600, exist_ok=False)
        report = _write(temporary, content)
        publish_export(ExperimentExportError, temporary, final, parent)
        return report
    except BaseException:
        remove_temporary(ExperimentExportError, temporary)
        raise
    finally:
        workspace.cleanup()


def _write(path: Path, content: ExportContent) -> ExportReport:
    runs: list[dict[str, object]] = []
    packages: list[dict[str, object]] = []
    schemas: list[dict[str, object]] = []
    sources: list[dict[str, object]] = []
    attachments: list[dict[str, object]] = []
    with zipfile.ZipFile(
        path, "w", compression=zipfile.ZIP_STORED, allowZip64=True
    ) as archive:
        for run_id, file, root in sorted(content.runs):
            _regular(file)
            member = f"{RUNS}{run_id}{RUN_SUFFIX}"
            digest, size = _copy_member(archive, member, file)
            runs.append(
                {
                    "run_id": run_id,
                    "path": member,
                    "digest": digest,
                    "size": size,
                    "content_root": root,
                }
            )
        for package in sorted(content.packages, key=lambda item: item.package_digest):
            prefix = package_member_prefix(package.package_digest)
            files: list[dict[str, object]] = []
            for name in sorted(package.files):
                member = prefix + name
                source = package.directory / name
                _regular(source)
                if name == MANIFEST_FILE:
                    # Validate the exact bytes being published, even if the package
                    # changed since the image inventory was assembled.
                    with source.open("rb") as stream:
                        raw = _bounded(member, stream.read(STRUCTURAL_LIMIT + 1))
                    manifest_image(raw)
                    archive.writestr(
                        zip_info(
                            ExperimentExportError,
                            member,
                            compression=zipfile.ZIP_STORED,
                        ),
                        raw,
                    )
                    digest, size = Sha256Digest.from_bytes(raw).value, len(raw)
                else:
                    digest, size = _copy_member(archive, member, source)
                files.append({"path": name, "digest": digest, "size": size})
            packages.append({"package_digest": package.package_digest, "files": files})
        for relative, file in sorted(content.schemas):
            _regular(file)
            member = SCHEMAS + relative
            with file.open("rb") as stream:
                raw = _bounded(member, stream.read(STRUCTURAL_LIMIT + 1))
            try:
                schema = parse_schema(raw)
            except ValueError as error:
                raise ExperimentExportError(f"{member}: {error}") from error
            if relative != f"{schema.id}/{schema.version}.json":
                raise ExperimentExportError(
                    f"{member} holds {schema.id} {schema.version}"
                )
            data = _bounded(member, canonical_bytes(schema.document))
            archive.writestr(
                zip_info(ExperimentExportError, member, compression=zipfile.ZIP_STORED),
                data,
            )
            schemas.append(
                {
                    "path": member,
                    "digest": Sha256Digest.from_bytes(data).value,
                    "size": len(data),
                }
            )
        for file in sorted(content.sources, key=lambda item: item.name):
            _regular(file)
            digest, size = _copy_member(archive, SOURCES + file.name, file)
            sources.append(
                {"path": SOURCES + file.name, "digest": digest, "size": size}
            )
        for relative, file in sorted(content.attachments):
            _regular(file)
            digest, size = _copy_member(archive, ATTACHMENTS + relative, file)
            attachments.append(
                {"path": ATTACHMENTS + relative, "digest": digest, "size": size}
            )
        body: dict[str, object] = {
            "experiment": dict(content.descriptor),
            "runs": runs,
            "components": packages,
            "schemas": schemas,
            "sources": sources,
            "attachments": attachments,
        }
        inventory = {
            "protect_data": content.descriptor.get("protect_data") is True,
            **{key: [] for key in INVENTORY_FIELDS},
            **content.inventory,
        }
        body.update(inventory)

        def write_bytes(member: str, data: bytes) -> dict[str, object]:
            archive.writestr(
                zip_info(ExperimentExportError, member, compression=zipfile.ZIP_STORED),
                _bounded(member, data),
            )
            return {
                "path": member,
                "digest": Sha256Digest.from_bytes(data).value,
                "size": len(data),
            }

        for digest, document in sorted(content.trees.items()):
            row = write_bytes(tree_member(digest), document)
            if row["digest"] != digest:
                raise ExperimentExportError("the tree document differs from its digest")
        blobs = []
        for expected, file in sorted(content.blobs.items()):
            member = blob_member(expected)
            _regular(file)
            digest, size = _copy_member(archive, member, file)
            if digest != expected:
                raise ExperimentExportError(f"the data blob {expected} changed")
            blobs.append({"path": member, "digest": digest, "size": size})
        body["blobs"] = blobs
        for kind in DOCUMENT_KINDS:
            body[kind] = [
                write_bytes(member, data)
                for member, data in sorted(content.documents.items())
                if member.startswith(kind + "/")
            ]

        root = Sha256Digest.from_bytes(canonical_bytes(body)).value
        document = {
            "format": EXPERIMENT_EXPORT_FORMAT,
            "version": EXPERIMENT_EXPORT_VERSION,
            "creation": {
                "created_at_unix_ns": time.time_ns(),
                "producer": "awere",
                "producer_version": __version__,
            },
            "content": body,
            "content_root": root,
        }
        archive.writestr(
            zip_info(ExperimentExportError, ROOT_PATH, compression=zipfile.ZIP_STORED),
            _bounded(ROOT_PATH, canonical_bytes(document)),
        )
    return ExportReport(
        root,
        tuple(cast(str, item["run_id"]) for item in runs),
        tuple(cast(str, item["package_digest"]) for item in packages),
        tuple(cast(str, item["path"]).removeprefix(SCHEMAS) for item in schemas),
        tuple(PurePosixPath(cast(str, item["path"])).name for item in sources),
        tuple(
            cast(str, item["path"]).removeprefix(ATTACHMENTS) for item in attachments
        ),
        inventory,
    )


def _bounded(member: str, raw: bytes) -> bytes:
    if len(raw) > STRUCTURAL_LIMIT:
        raise ExperimentExportTooLarge(f"{member} exceeds {STRUCTURAL_LIMIT} bytes")
    return raw


# Reading ------------------------------------------------------------------------------


def _mapping(value: object, role: str, fields: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != fields:
        raise ExperimentExportError(f"{role} fields are not exact")
    return cast(dict[str, object], value)


def _list(value: object, role: str) -> list[object]:
    if not isinstance(value, list):
        raise ExperimentExportError(f"{role} must be a list")
    return value


def _text(value: object, role: str) -> str:
    if not isinstance(value, str) or not value:
        raise ExperimentExportError(f"{role} must be text")
    return value


def _size(value: object, role: str) -> int:
    if type(value) is not int or value < 0:
        raise ExperimentExportError(f"{role} must be a count of bytes")
    return value


def _digest(value: object, role: str) -> str:
    try:
        return Sha256Digest(cast(str, value)).value
    except (TypeError, ValueError):
        raise ExperimentExportError(f"{role} is not a SHA-256 digest") from None


@dataclass(frozen=True, slots=True)
class RunMember:
    run_id: str
    path: str
    content_root: str


@dataclass(frozen=True, slots=True)
class PackageMember:
    package_digest: str
    files: tuple[str, ...]
    """The names of the package's files, sorted; the member is `prefix + name`."""

    @property
    def prefix(self) -> str:
        return package_member_prefix(self.package_digest)


@dataclass(frozen=True, slots=True)
class Verified:
    """The verified content of an experiment export."""

    content_root: str
    descriptor: Mapping[str, str | bool]
    runs: tuple[RunMember, ...]
    packages: tuple[PackageMember, ...]
    schemas: tuple[str, ...]
    """The paths inside `schemas/` (`<id>/<major>.<minor>.json`)."""
    sources: tuple[str, ...]
    """The names in `sources/`."""
    attachments: tuple[str, ...]
    """The paths inside `attachments/`; never unpacked."""
    created_at_unix_ns: int = field(default=0, compare=False)
    version: int = EXPERIMENT_EXPORT_VERSION
    inventory: Mapping[str, Any] = field(default_factory=dict)
    nodes: Mapping[str, list[dict[str, Any]]] = field(default_factory=dict)
    documents: tuple[str, ...] = ()


class ExperimentExport:
    """An opened experiment export, verified in full: every member against its
    digest and size, the member set against the manifest, and every package against
    its package digest. Reading a member never writes anywhere."""

    def __init__(
        self,
        path: Path,
        *,
        budget: TarBudget | None = None,
        spool_directory: Path | None = None,
    ) -> None:
        self.path = path
        self._spool_directory = (
            spool_directory if spool_directory is not None else path.parent
        )
        self._budget = budget or TarBudget()
        self._limit = max_decoded_bytes.get()
        self._expanded = 0
        try:
            descriptor = os.open(
                path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
            )
        except OSError as error:
            raise ExperimentExportError(
                "the experiment export must be one regular non-symlink file"
            ) from error
        try:
            self._file: BinaryIO = os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise
        try:
            if not stat.S_ISREG(os.fstat(self._file.fileno()).st_mode):
                raise ExperimentExportError(
                    "the experiment export must be one regular non-symlink file"
                )
            try:
                self._zip = zipfile.ZipFile(self._file, "r")
            except (UnicodeError, zipfile.BadZipFile, EOFError) as error:
                raise ExperimentExportError(
                    "the experiment export is truncated or malformed"
                ) from error
            self._infos = validated_members(ExperimentExportError, self._zip)
            if decoded_zip_size(self._infos.values(), sealed=False) > self._limit:
                raise ExperimentExportTooLarge(
                    size_limit_reason(
                        "decoded experiment ZIP member bytes", self._limit
                    ),
                    SIZE_FIX,
                )
            self.verified = self._verify_checked()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> ExperimentExport:
        return self

    def charge_expanded(self, size: int, what: str) -> None:
        """Bound expanded package tars, evidence and tree files across this load."""
        self._expanded += size
        if self._expanded + self._budget.tar_bytes > self._limit:
            raise ExperimentExportTooLarge(
                size_limit_reason(what + " and other expanded bytes", self._limit),
                SIZE_FIX,
            )

    def __exit__(self, *unused: object) -> None:
        self.close()

    def close(self) -> None:
        zip_file = getattr(self, "_zip", None)
        if zip_file is not None:
            zip_file.close()
        self._file.close()

    def open(self, member: str) -> BinaryIO:
        """The bytes of a member, read as a stream."""
        return cast(BinaryIO, self._zip.open(self._infos[member], "r"))

    def copy_to(self, member: str, target: Path) -> None:
        """Copy a member to the new file `target`."""
        with self.open(member) as source, target.open("xb") as destination:
            for chunk in iter(lambda: source.read(CHUNK), b""):
                destination.write(chunk)

    def structural_bytes(self, member: str) -> bytes:
        if self._infos[member].file_size > STRUCTURAL_LIMIT:
            raise ExperimentExportTooLarge(f"{member} exceeds {STRUCTURAL_LIMIT} bytes")
        with self.open(member) as stream:
            return stream.read()

    def _hash(self, member: str) -> tuple[str, int]:
        hasher = hashlib.sha256()
        size = 0
        with self.open(member) as stream:
            for chunk in iter(lambda: stream.read(CHUNK), b""):
                hasher.update(chunk)
                size += len(chunk)
        return f"sha256:{hasher.hexdigest()}", size

    def _file_member(self, entry: dict[str, object], seen: set[str]) -> str:
        member = safe_member(ExperimentExportError, _text(entry["path"], "member path"))
        if member in seen:
            raise ExperimentExportError(f"the member {member} is listed twice")
        seen.add(member)
        info = self._infos.get(member)
        if info is None:
            raise ExperimentExportError(f"the member {member} is absent")
        if info.file_size != _size(entry["size"], "member size"):
            raise ExperimentExportError(f"the member {member} has another size")
        digest, size = self._hash(member)
        if (
            digest != _digest(entry["digest"], "member digest")
            or size != info.file_size
        ):
            raise ExperimentExportError(f"the member {member} has another digest")
        return member

    def _verify_checked(self) -> Verified:
        try:
            return self._verify()
        except ExperimentExportError:
            raise
        except (
            KeyError,
            TypeError,
            ValueError,
            RecursionError,
            zipfile.BadZipFile,
            EOFError,
        ) as error:
            raise ExperimentExportError(
                f"the experiment export is invalid or damaged: {error}"
            ) from error

    def _verify(self) -> Verified:
        info = self._infos.get(ROOT_PATH)
        if info is None:
            raise ExperimentExportError(
                "the file is not an experiment export (no "
                f"{ROOT_PATH}); pass a file written by `awere export experiment`"
            )
        root = require_canonical_json(self.structural_bytes(ROOT_PATH))
        if not isinstance(root, dict):
            raise ExperimentExportError("the root is not an object")
        check_version(
            root,
            EXPERIMENT_EXPORT_FORMAT,
            ExperimentExportError,
            highest=EXPERIMENT_EXPORT_VERSION,
        )
        root = _mapping(root, "the root", _ROOT_FIELDS)
        version = cast(int, root["version"])
        fields = set(_CONTENT_FIELDS)
        if any(
            info.compress_type != zipfile.ZIP_STORED for info in self._infos.values()
        ):
            raise ExperimentExportError(
                "experiment export version 1 requires stored members"
            )
        schema = builtin_schema(EXPERIMENT_EXPORT_FORMAT, Version(1, 0))
        assert schema is not None
        validate(schema, cast(JsonValue, root))
        fields.update((*INVENTORY_FIELDS, "protect_data", "blobs", *DOCUMENT_KINDS))
        body = _mapping(root["content"], "the content", fields)
        creation = _mapping(
            root["creation"],
            "the creation record",
            {"created_at_unix_ns", "producer", "producer_version"},
        )
        # As the run export's reader and the schema: the producer is `awere` and the
        # version is nonempty text (S7A 7A.1).
        if creation["producer"] != "awere":
            raise ExperimentExportError("the creation record's producer is not awere")
        _text(creation["producer_version"], "the creation record's producer version")
        declared = _digest(root["content_root"], "the content root")
        if declared != Sha256Digest.from_bytes(canonical_bytes(body)).value:
            raise ExperimentExportError("the content root differs from the content")
        seen: set[str] = {ROOT_PATH}
        descriptor = body["experiment"]
        if (
            not isinstance(descriptor, dict)
            or not set(descriptor) <= _DESCRIPTOR_FIELDS
        ):
            raise ExperimentExportError("the experiment descriptor is malformed")
        if any(
            type(value) is not (bool if key == "protect_data" else str)
            for key, value in descriptor.items()
        ):
            raise ExperimentExportError("the experiment descriptor is malformed")

        runs: list[RunMember] = []
        for raw in _list(body["runs"], "runs"):
            entry = _mapping(raw, "a run", _RUN_FIELDS)
            run_id = _text(entry["run_id"], "run id")
            member = self._file_member(entry, seen)
            if member != f"{RUNS}{run_id}{RUN_SUFFIX}":
                raise ExperimentExportError(f"the run {run_id} is at another member")
            runs.append(
                RunMember(
                    run_id, member, _digest(entry["content_root"], "content root")
                )
            )
        if [r.run_id for r in runs] != sorted({r.run_id for r in runs}):
            raise ExperimentExportError("the runs are duplicated or not in order")

        packages: list[PackageMember] = []
        manifests: dict[str, tuple[str, str | None] | None] = {}
        for raw in _list(body["components"], "components"):
            entry = _mapping(raw, "a package", _PACKAGE_FIELDS)
            package_digest = _digest(entry["package_digest"], "package digest")
            prefix = package_member_prefix(package_digest)
            files = [
                _mapping(f, "a package file", _PACKAGE_FILE_FIELDS)
                for f in _list(entry["files"], "package files")
            ]
            names = [_text(item["path"], "path") for item in files]
            if names != sorted(set(names)):
                raise ExperimentExportError(
                    f"the files of package {package_digest} are duplicated or unordered"
                )
            try:
                layout = check_names(f"the package {package_digest}", names)
            except BundleError as error:
                raise ExperimentExportError(error.why) from None
            for item in files:
                self._file_member({**item, "path": prefix + str(item["path"])}, seen)
            try:
                actual = content_digest(
                    PackedContent(
                        layout,
                        lambda name, prefix=prefix: self.open(prefix + name),
                        budget=self._budget,
                        spool_directory=self._spool_directory,
                    )
                )
            except BundleError as error:
                if error.code == "package_too_large":
                    raise ExperimentExportTooLarge(error.why, error.fix) from error
                raise ExperimentExportError(
                    f"the package {package_digest} is damaged: {error.why}"
                ) from None
            if actual != package_digest:
                raise ExperimentExportError(
                    f"the files of package {package_digest} do not have that digest"
                )
            # Its data parts are those its manifest declares, as in a pool.
            manifest = self.structural_bytes(prefix + MANIFEST_FILE)
            entries = declared_data(manifest)
            manifests[package_digest] = manifest_image(manifest)
            if entries is not None:
                try:
                    check_data(
                        f"the package {package_digest}", layout.data_names, entries
                    )
                except BundleError as error:
                    raise ExperimentExportError(error.why) from None
            packages.append(PackageMember(package_digest, tuple(names)))
        if [p.package_digest for p in packages] != sorted(
            {p.package_digest for p in packages}
        ):
            raise ExperimentExportError("the packages are duplicated or not in order")

        schemas: list[str] = []
        for raw in _list(body["schemas"], "schemas"):
            entry = _mapping(raw, "a schema", _FILE_FIELDS)
            member = self._file_member(entry, seen)
            relative = member.removeprefix(SCHEMAS)
            parts = relative.split("/")
            if (
                not member.startswith(SCHEMAS)
                or len(parts) != 2
                or not parts[1].endswith(".json")
            ):
                raise ExperimentExportError(
                    f"{member} is not a document {SCHEMAS}<id>/<major>.<minor>.json"
                )
            schemas.append(relative)
        if schemas != sorted(set(schemas)):
            raise ExperimentExportError("the schemas are duplicated or not in order")

        sources: list[str] = []
        for raw in _list(body["sources"], "sources"):
            entry = _mapping(raw, "a source", _FILE_FIELDS)
            member = self._file_member(entry, seen)
            name = member.removeprefix(SOURCES)
            if not member.startswith(SOURCES) or "/" in name:
                raise ExperimentExportError(f"{member} is not a file of {SOURCES}")
            sources.append(name)
        if sources != sorted(set(sources)):
            raise ExperimentExportError("the sources are duplicated or not in order")

        attachments: list[str] = []
        for raw in _list(body["attachments"], "attachments"):
            entry = _mapping(raw, "an attachment", _FILE_FIELDS)
            member = self._file_member(entry, seen)
            if not member.startswith(ATTACHMENTS):
                raise ExperimentExportError(f"{member} is not in {ATTACHMENTS}")
            attachments.append(member.removeprefix(ATTACHMENTS))
        if attachments != sorted(set(attachments)):
            raise ExperimentExportError(
                "the attachments are duplicated or not in order"
            )

        inventory = {key: body[key] for key in (*INVENTORY_FIELDS, "protect_data")}
        nodes, documents = self._verify_v2(cast(dict[str, Any], body), seen, manifests)
        if set(self._infos) != seen:
            raise ExperimentExportError("the export holds members the manifest omits")
        created = creation["created_at_unix_ns"]
        return Verified(
            declared,
            descriptor,
            tuple(runs),
            tuple(packages),
            tuple(schemas),
            tuple(sources),
            tuple(attachments),
            _size(created, "creation time"),
            version,
            inventory,
            nodes,
            documents,
        )

    def _verify_v2(
        self,
        body: dict[str, Any],
        seen: set[str],
        manifests: Mapping[str, tuple[str, str | None] | None],
    ) -> tuple[dict[str, list[dict[str, Any]]], tuple[str, ...]]:
        for section, keys in (
            ("packages_missing", ("package_digest",)),
            ("schemas_missing", ("id", "version")),
            ("component_names", ("name", "version")),
            ("data", ("digest",)),
            ("images", ("digest",)),
            ("externals", ("origin", "subject", "entry")),
            ("unread_sources", ("path",)),
        ):
            _ordered([tuple(row[k] for k in keys) for row in body[section]], section)
        unread = {row["path"] for row in body["unread_sources"]}
        if not unread <= {row["path"] for row in body["sources"]} or (
            (unread or body["experiment"].get("protect_data") is True)
            and not body["protect_data"]
        ):
            raise ExperimentExportError(
                "unread sources or project protection contradict the outer protect_data decision"
            )

        documents = []
        for kind in DOCUMENT_KINDS:
            paths = [self._file_member(row, seen) for row in body[kind]]
            _ordered(paths, kind)
            if any(
                not path.startswith(kind + "/") or path.count("/") != 1
                for path in paths
            ):
                raise ExperimentExportError(f"invalid {kind} member path")
            documents.extend(paths)
        blobs = {}
        for row in body["blobs"]:
            if self._file_member(row, seen) != blob_member(row["digest"]):
                raise ExperimentExportError("blob member path differs from its digest")
            blobs[row["digest"]] = row["size"]
        _ordered(list(blobs), "blobs")
        nodes = self._verify_trees(body, blobs, seen)
        _verify_images(body, manifests)
        return nodes, tuple(documents)

    def _verify_trees(
        self, body: dict[str, Any], blobs: Mapping[str, int], seen: set[str]
    ) -> dict[str, list[dict[str, Any]]]:
        rows = body["data"]
        protected = body["protect_data"]
        carried = any(row["state"] == "carried" for row in rows)
        used: set[str] = set()
        names: set[str] = set()
        trees = {}
        for row in rows:
            label = f"tree {row['digest']}"
            state = row["state"]
            required = {"digest", "state"}
            if not protected:
                required.add("names")
                if state != "missing":
                    required.update(("size", "files"))
            if state == "referenced":
                required.add("reason")
            if state == "carried":
                required.add("member")
            if row.keys() != required or (state == "carried" and protected):
                raise ExperimentExportError(
                    f"{label}: fields or availability contradict protect_data"
                )
            if not protected:
                _ordered(row["names"], f"{label} names")
                if names.intersection(row["names"]):
                    raise ExperimentExportError(f"{label}: a data name is listed twice")
                names.update(row["names"])
            if state == "referenced":
                reason = row["reason"]
                if (reason == "protected") != protected or (
                    reason == "not_requested" and carried
                ):
                    raise ExperimentExportError(
                        f"{label}: inconsistent reason {reason}"
                    )
            if state != "carried":
                continue
            member = self._file_member(row["member"], seen)
            if (
                member != tree_member(row["digest"])
                or row["member"]["digest"] != row["digest"]
            ):
                raise ExperimentExportError(f"{label}: node document identity differs")
            nodes = _tree_nodes(
                require_canonical_json(self.structural_bytes(member)), blobs
            )
            files = [node for node in nodes if node["kind"] == "file"]
            if (sum(node["size"] for node in files), len(files)) != (
                row["size"],
                row["files"],
            ):
                raise ExperimentExportError(f"{label}: node document totals differ")
            self.charge_expanded(row["size"], "materialized tree bytes")
            used.update(node["digest"] for node in files)
            trees[row["digest"]] = nodes
        if used != blobs.keys():
            raise ExperimentExportError(
                "the blob inventory differs from the carried trees"
            )
        return trees


def _ordered(values: Sequence[Any], label: str) -> None:
    if list(values) != sorted(set(values)):
        raise ExperimentExportError(f"{label} is duplicated or out of order")


def _tree_nodes(value: object, blobs: Mapping[str, int]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    directories = {""}
    prior = ""
    for raw in _list(value, "tree nodes"):
        if not isinstance(raw, dict):
            raise ExperimentExportError("a tree node must be an object")
        node = cast(dict[str, Any], raw)
        path = _text(node.get("path"), "tree node path")
        if (
            "\0" in path
            or any(p in ("", ".", "..") for p in path.split("/"))
            or path <= prior
            or path.rpartition("/")[0] not in directories
        ):
            raise ExperimentExportError(
                f"invalid tree path, order or parent at {path!r}"
            )
        prior = path
        if node.get("kind") == "directory" and node.keys() == {"path", "kind"}:
            directories.add(path)
        elif node.get("kind") == "file" and node.keys() == {
            "path",
            "kind",
            "digest",
            "size",
            "executable",
        }:
            digest = _digest(node["digest"], "tree file digest")
            if type(node["executable"]) is not bool or blobs.get(digest) != _size(
                node["size"], "tree file size"
            ):
                raise ExperimentExportError(
                    f"invalid executable flag, missing blob or wrong blob size at {path!r}"
                )
        else:
            raise ExperimentExportError(f"invalid carried tree node at {path!r}")
        nodes.append(node)
    return nodes


def manifest_image(raw: bytes) -> tuple[str, str | None] | None:
    """Read the image identity contributed by a package manifest."""
    try:
        manifest = read_package_header(raw)
    except ValueError as error:
        raise ExperimentExportError(f"invalid package manifest: {error}") from error
    image = manifest.get("image")
    if image is None:
        return None
    if not isinstance(image, dict):
        raise ExperimentExportError("package manifest image must be an object")
    reference = (
        _text(image["reference"], "image reference") if "reference" in image else None
    )
    return _digest(image.get("digest"), "image digest"), reference


def _verify_images(
    body: dict[str, Any], manifests: Mapping[str, tuple[str, str | None] | None]
) -> None:
    missing = {row["package_digest"] for row in body["packages_missing"]}
    if missing & manifests.keys():
        raise ExperimentExportError("carried and missing packages overlap")
    packages = missing | manifests.keys()
    for row in body["component_names"]:
        if release_reserved(row["name"]) or row["digest"] not in packages:
            raise ExperimentExportError(
                f"invalid component inventory row for {row['name']}@{row['version']}"
            )
    by_digest = {}
    for row in body["images"]:
        digest, listed = row["digest"], row["packages"]
        _ordered(listed, f"{digest} image packages")
        _ordered(row["references"], f"{digest} image references")
        if not listed or not set(listed) <= packages:
            raise ExperimentExportError(f"{digest} image names an unlisted package")
        by_digest[digest] = set(listed)
        refs = set()
        for package in set(listed) & manifests.keys():
            image = manifests[package]
            if image is None or image[0] != digest:
                raise ExperimentExportError(
                    f"{digest} image differs from package {package}"
                )
            if image[1] is not None:
                refs.add(image[1])
        given = set(row["references"])
        if not refs <= given or (not missing.intersection(listed) and refs != given):
            raise ExperimentExportError(
                f"{digest} image references differ from package manifests"
            )
    for package, image in manifests.items():
        if image is not None and package not in by_digest.get(image[0], ()):
            raise ExperimentExportError(f"package {package} lacks its image row")

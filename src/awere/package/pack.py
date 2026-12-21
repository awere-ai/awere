"""`awere component pack`: the package of a development directory (S2 2.3, S11 11.3).

`pack` reads the development directory as the content of its package
(`awere.package.development`) and writes that package: the manifest's bytes unchanged,
`bundle/` as the bundle, each `data/<name>/` as the part `data/<name>.tar`, and the
scenario in the package form with `conformance-objects.tar`. Entries whose names start
with `.` are never packed. It refuses, before anything is written:

- a directory that is not a development directory, or one with an unknown entry;
- a declared data entry without its directory, and a data directory without an entry;
- a manifest that is not valid, and a host program that is not a regular, executable
  file of `bundle/`;
- links and special files, and schema documents in `bundle/` (a component package
  carries no schemas);
- a scenario that is not in the package form (it names `package` or `run_spec`), or
  whose request objects cannot be read.

A run that names a development directory, and `awere component check`, pack it the
same way into the component pool.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from awere.base.canonical import parse_json_bytes
from awere.base.lock.manifest import Manifest
from awere.base.lock.netpackage import (
    NetworkPackage,
    is_network_package,
    read_network_package,
)
from awere.base.lock.reading import DeclarationError
from awere.base.refusing import refused
from awere.base.schema_package import carried_schema
from awere.base.tar import (
    BundleError,
    Entry,
    path_problem,
    source_entries,
    write_tar_file,
)
from awere.package.authoring import prepare_destination, remove_destination
from awere.package.content import DevelopmentContent, read_manifest_bytes
from awere.package.development import development_content
from awere.package.layout import (
    BUNDLE_DIRECTORY,
    BUNDLE_FILE,
    BUNDLE_GZIP_FILE,
    DATA_DIRECTORY,
    MANIFEST_FILE,
    OBJECTS_FILE,
    SCENARIO_FILE,
    is_development_directory,
    is_dot_entry,
)

COMPONENT_SCHEMA_FIX = (
    "move the schemas into a release (a directory with awere-release.json),"
    " use the release with `awere component check --schemas DIR`, and keep only"
    " the {id, version} references in the component"
)


@dataclass(frozen=True, slots=True)
class Packed:
    """A package that `pack` wrote."""

    path: Path
    bundle: str
    """`bundle.tar` or `bundle.tar.gz`."""
    data: tuple[str, ...]
    """The data parts, `data/<name>.tar` (or `.tar.gz`), sorted."""
    manifest: Manifest | NetworkPackage
    """A component's manifest, or a network package's (S9 9.6.9)."""

    @property
    def command(self) -> tuple[str, ...]:
        """The host command, or a network package's `start`."""
        if isinstance(self.manifest, NetworkPackage):
            return self.manifest.start
        return self.manifest.host.command


def _fix(error: BundleError) -> str:
    if error.fix is not None:
        return error.fix
    return {
        "source_link_present": "replace the link by the file or directory it names,"
        " or remove it",
        "package_entry_unknown": "remove it, or move it into bundle/ or data/<name>/"
        " (an entry whose name starts with '.' is ignored)",
        "data_part_missing": "add the data directory, or remove the entry from the"
        " manifest's `data`",
        "data_part_undeclared": "declare the entry in the manifest's `data` with its"
        ' mount, {"<name>": {"mount": "<location>"}}, or remove the directory',
        "data_part_empty": "put the data files into the directory (a README will do),"
        " or remove the entry and its directory",
    }.get(error.code, "correct the development directory and pack it again")


def read_package_manifest(root: Path, stopped: str) -> Manifest | NetworkPackage:
    """Read the manifest of a component or network package."""
    path = root / MANIFEST_FILE
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"{path} must be a regular file")
        document = parse_json_bytes(read_manifest_bytes(path))
        if is_network_package(document):
            return read_network_package(document)
        return Manifest.from_document(document)
    except OSError as error:
        raise refused(
            "manifest_invalid",
            stopped,
            f"the manifest {path} cannot be read: {error.strerror or error}",
            "write the component's manifest as manifest.json",
        ) from None
    except (ValueError, DeclarationError) as error:
        raise refused(
            getattr(error, "code", "manifest_invalid"),
            stopped,
            f"{path} is not a valid manifest: {error}",
            getattr(
                error,
                "fix",
                "correct the manifest (awere.manifest, version 1, with `host`)",
            ),
        ) from None


def check_host(bundle: Path, manifest: Manifest | NetworkPackage, stopped: str) -> None:
    """The manifest's host program, or a network package's `start` program, is a
    regular, executable file of `bundle`."""
    program = (
        manifest.start[0]
        if isinstance(manifest, NetworkPackage)
        else manifest.host.command[0]
    )
    problem = path_problem(program)
    if problem is not None or is_dot_entry(program):
        raise refused(
            "host_program_outside",
            stopped,
            f"the host program {program!r} is not a path inside {BUNDLE_DIRECTORY}/:"
            f" {problem or 'an entry whose name starts with . is never packed'}",
            f"name the host program by its path relative to {BUNDLE_DIRECTORY}/",
        )
    path = bundle.joinpath(*program.split("/"))
    try:
        mode: int | None = path.lstat().st_mode
    except OSError:
        mode = None
    if mode is None or not stat.S_ISREG(mode):
        raise refused(
            "host_program_missing",
            stopped,
            f"{BUNDLE_DIRECTORY}/ has no regular file {program}, which the manifest's"
            " `host` names",
            f"put the host program in {BUNDLE_DIRECTORY}/ at that path, or correct"
            " `host`",
        )
    if not mode & stat.S_IXUSR:
        raise refused(
            "host_program_not_executable",
            stopped,
            f"{BUNDLE_DIRECTORY}/{program} is not executable",
            f"make it executable (chmod +x {path}) and pack again",
        )


def check_development(
    root: Path, stopped: str
) -> tuple[DevelopmentContent, Manifest | NetworkPackage]:
    """The content and manifest of the development directory `root`, with everything
    `pack` refuses checked.

    Raises:
        Refused: see the module docstring.
    """
    if not is_development_directory(root):
        packed = any(
            os.path.lexists(root / name) for name in (BUNDLE_FILE, BUNDLE_GZIP_FILE)
        )
        raise refused(
            "package_invalid",
            stopped,
            "it is a package already: pack takes a development directory"
            if packed
            else f"it is not a development directory (a directory with {MANIFEST_FILE}"
            f" and {BUNDLE_DIRECTORY}/; a symbolic link does not count)",
            "name the development directory; `awere component init DIR` writes one",
        )
    try:
        content = development_content(root)
    except BundleError as error:
        raise refused(error.code, stopped, error.why, _fix(error)) from None
    manifest = read_package_manifest(root, stopped)
    bundle = root / BUNDLE_DIRECTORY
    check_host(bundle, manifest, stopped)
    try:
        found = carried_schema(bundle)
    except BundleError as error:
        raise refused(error.code, stopped, error.why, _fix(error)) from None
    if found is not None:
        raise refused(
            "component_schema_present",
            stopped,
            f"{BUNDLE_DIRECTORY}/ holds {found}: a component package carries no"
            " schemas, only {id, version} references to them",
            COMPONENT_SCHEMA_FIX,
        )
    return content, manifest


def _entries(root: Path, below: str) -> list[Entry]:
    return source_entries(root, lambda path, _: not is_dot_entry(path), below=below)


def pack(root: Path, out: Path, *, compress: bool = False) -> Packed:
    """Write the package of the development directory `root` into `out`, which does
    not exist or is empty. With `compress` the bundle and the data parts are gzipped.

    Raises:
        Refused: see the module docstring; or `out` is not free. Nothing is left in
            `out` then.
    """
    stopped = f"packing {root}"
    content, manifest = check_development(root, stopped)
    suffix = ".tar.gz" if compress else ".tar"
    bundle = BUNDLE_GZIP_FILE if compress else BUNDLE_FILE
    data = tuple(f"{DATA_DIRECTORY}/{name}{suffix}" for name in content.data_names)
    try:
        bundle_entries = _entries(root, BUNDLE_DIRECTORY)
        parts = [
            _entries(root, f"{DATA_DIRECTORY}/{name}") for name in content.data_names
        ]
    except BundleError as error:
        raise refused(error.code, stopped, error.why, _fix(error)) from None
    for name, entries in zip(content.data_names, parts, strict=True):
        if not entries:
            error = BundleError(
                "data_part_empty",
                f"{root / DATA_DIRECTORY / name} holds no file; a data part holds files",
            )
            raise refused(error.code, stopped, error.why, _fix(error))
    created = prepare_destination(root, out)
    try:
        (out / MANIFEST_FILE).write_bytes((root / MANIFEST_FILE).read_bytes())
        os.chmod(out / MANIFEST_FILE, 0o644)
        write_tar_file(out / bundle, bundle_entries, compress=compress)
        if data:
            (out / DATA_DIRECTORY).mkdir(mode=0o755)
        for part, entries in zip(data, parts, strict=True):
            write_tar_file(out / part, entries, compress=compress)
        if content.scenario_bytes is not None:
            (out / SCENARIO_FILE).write_bytes(content.scenario_bytes)
            os.chmod(out / SCENARIO_FILE, 0o644)
            if content.objects:
                write_tar_file(
                    out / OBJECTS_FILE,
                    [
                        Entry(name, False, bytes_)
                        for name, bytes_ in sorted(content.objects.items())
                    ],
                )
    except BundleError as error:
        remove_destination(out, created)
        raise refused(
            error.code, stopped, error.why, "rename or remove that file and pack again"
        ) from None
    except BaseException:
        remove_destination(out, created)
        raise
    return Packed(out, bundle, data, manifest)

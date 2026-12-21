"""The two forms of a component and the names in them (spec S2 2.3, S5 5.2.1).

A component is authored as a development directory and travels as a package:

| Development directory            | Package                                       |
|----------------------------------|-----------------------------------------------|
| `manifest.json`                  | `manifest.json`                               |
| `bundle/`                        | `bundle.tar` or `bundle.tar.gz`               |
| `data/<name>/`, one per entry    | `data/<name>.tar` or `data/<name>.tar.gz`     |
| `conformance.json` (optional)    | `conformance.json` (optional)                 |
| `conformance-objects/` (optional)| `conformance-objects.tar` (optional)          |

Nothing else belongs in either form (`package_entry_unknown`). In a development directory
every entry whose name starts with `.` (`.git`, `.gitignore`) is ignored, at every level,
and never packed. The manifest's `data` member declares the data entries; each has its
part, and each part its entry (`data_part_missing`, `data_part_undeclared`). A part
holds at least one file (`data_part_empty`).
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from awere.base.canonical import parse_json_bytes
from awere.base.tar import BundleError

MANIFEST_FILE = "manifest.json"


BUNDLE_FILE = "bundle.tar"


BUNDLE_GZIP_FILE = "bundle.tar.gz"


SCENARIO_FILE = "conformance.json"


OBJECTS_FILE = "conformance-objects.tar"


DATA_DIRECTORY = "data"
"""The directory of the data parts, in both forms."""


PACKAGE_FILES = (
    MANIFEST_FILE,
    BUNDLE_FILE,
    BUNDLE_GZIP_FILE,
    SCENARIO_FILE,
    OBJECTS_FILE,
)
"""Every name at a package's root besides `data/`; nothing else belongs in one."""


BUNDLE_DIRECTORY = "bundle"
"""The bundle of a development directory: a directory of the component's files."""


OBJECTS_DIRECTORY = "conformance-objects"
"""The directory of a development directory that holds the files its scenario's request
objects name."""


DEVELOPMENT_ENTRIES = (
    MANIFEST_FILE,
    BUNDLE_DIRECTORY,
    DATA_DIRECTORY,
    SCENARIO_FILE,
    OBJECTS_DIRECTORY,
)
"""Every name at a development directory's root (besides dot entries)."""


DATA_NAME = re.compile(r"[a-z][a-z0-9-]*")
"""The name of a data entry."""


SCENARIO_FRAME = "/" + SCENARIO_FILE
"""The framed path of a package's scenario in the package digest."""


OBJECTS_FRAME = "/conformance-objects/"
"""The prefix of the framed paths of a scenario's objects in the package digest."""


DATA_FRAME = "/data/"
"""The prefix of the framed paths of the data parts, `/data/<name>/<path>`."""


BUNDLE_PART = "bundle"
"""The part name of the bundle, for `Content.part` and `OnFile`."""


OBJECTS_PART = "conformance-objects"
"""The part name of a scenario's objects, for `Content.part`."""


OBJECTS_FIX = (
    f"{OBJECTS_FILE} holds the bytes of the scenario's request objects, one regular"
    " member sha256-<hex> per object: pack the development directory again to write"
    f" it, or remove it with the requests' objects of {SCENARIO_FILE}"
)
"""The fix of a scenario's objects tar that is not in the bundle form."""


def data_part(name: str) -> str:
    """The part name of the data entry `name`: `data/<name>`."""
    return f"{DATA_DIRECTORY}/{name}"


def named(entries: list[str]) -> str:
    shown = ", ".join(entries[:3])
    return shown + (f" and {len(entries) - 3} more" if len(entries) > 3 else "")


def is_dot_entry(path: str) -> bool:
    """Whether a path of a development directory has a segment that starts with `.`:
    such an entry is ignored, at every level, and never packed."""
    return any(segment.startswith(".") for segment in path.split("/"))


@dataclass(frozen=True, slots=True)
class Layout:
    """The files of a package, checked (`check_names`)."""

    bundle: str
    """`bundle.tar` or `bundle.tar.gz`."""
    data: tuple[tuple[str, str], ...]
    """The data parts, `(name, file)` sorted by name; the file is `data/<name>.tar` or
    `data/<name>.tar.gz`."""
    scenario: bool
    objects: bool

    @property
    def data_names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.data)

    @property
    def names(self) -> tuple[str, ...]:
        """Every file of the package by its path in the package, sorted."""
        found = [MANIFEST_FILE, self.bundle, *(file for _, file in self.data)]
        if self.scenario:
            found.append(SCENARIO_FILE)
        if self.objects:
            found.append(OBJECTS_FILE)
        return tuple(sorted(found))


def _data_name(path: str) -> str | None:
    """The data entry that the package file `path` is the part of, or None."""
    directory, _, rest = path.partition("/")
    if directory != DATA_DIRECTORY or "/" in rest:
        return None
    for suffix in (".tar.gz", ".tar"):
        if rest.endswith(suffix):
            name = rest[: -len(suffix)]
            return name if DATA_NAME.fullmatch(name) else None
    return None


def check_names(where: str, names: Iterable[str]) -> Layout:
    """Check the files of a package, each named by its path in the package (`data/`
    parts included).

    Raises:
        BundleError: an unknown file (`package_entry_unknown`), or a manifest, a bundle,
            a data part or a scenario missing or doubled (`package_invalid`).
    """
    present = set(names)
    if MANIFEST_FILE not in present and not present & {BUNDLE_FILE, BUNDLE_GZIP_FILE}:
        raise BundleError(
            "package_invalid",
            f"{where} is neither a component package nor a development directory: it"
            f" has no {MANIFEST_FILE}, no bundle and no {BUNDLE_DIRECTORY}/",
        )
    unknown: list[str] = []
    data: dict[str, str] = {}
    for path in sorted(present):
        if "/" not in path:
            if path not in PACKAGE_FILES:
                unknown.append(path)
            continue
        name = _data_name(path)
        if name is None:
            unknown.append(path)
        elif name in data:
            raise BundleError(
                "package_invalid",
                f"{where} has both {data[name]} and {path}: a data entry has exactly"
                " one part",
            )
        else:
            data[name] = path
    if unknown:
        raise BundleError(
            "package_entry_unknown",
            f"{where} holds {named(unknown)}, which no component package has: a"
            f" package holds only {', '.join(PACKAGE_FILES)} and its data parts"
            f" {DATA_DIRECTORY}/<name>.tar (or .tar.gz)",
        )
    if MANIFEST_FILE not in present:
        raise BundleError("package_invalid", f"{where} has no {MANIFEST_FILE}")
    bundles = sorted(present & {BUNDLE_FILE, BUNDLE_GZIP_FILE})
    if len(bundles) != 1:
        raise BundleError(
            "package_invalid",
            f"{where} has {'both bundles' if bundles else 'no bundle'}: a package has"
            f" exactly one of {BUNDLE_FILE} and {BUNDLE_GZIP_FILE}",
        )
    scenario, objects = SCENARIO_FILE in present, OBJECTS_FILE in present
    if objects and not scenario:
        raise BundleError(
            "package_invalid",
            f"{where} has {OBJECTS_FILE} but no {SCENARIO_FILE}: the objects belong"
            " to a scenario's requests",
            f"put the scenario back as {SCENARIO_FILE}, or remove {OBJECTS_FILE} with"
            " it (a package without a scenario holds no objects)",
        )
    return Layout(bundles[0], tuple(sorted(data.items())), scenario, objects)


@dataclass(frozen=True, slots=True)
class DevelopmentLayout:
    """The entries of a development directory, checked (`development_layout`)."""

    data_names: tuple[str, ...]
    """The data directories `data/<name>/`, sorted by name."""
    scenario: bool
    objects: bool
    """Whether it has `conformance-objects/`."""


def _kind(path: Path) -> str:
    try:
        mode = path.lstat().st_mode
    except OSError:
        return "missing"
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISREG(mode):
        return "file"
    return "special"


def is_development_directory(root: Path) -> bool:
    """Whether `root` is in the development form: a directory with a `bundle/`
    directory (a package has a bundle file instead)."""
    return _kind(root) == "directory" and _kind(root / BUNDLE_DIRECTORY) == "directory"


def development_layout(root: Path) -> DevelopmentLayout:
    """Check the entries of the development directory `root`; entries whose names
    start with `.` are ignored.

    Raises:
        BundleError: an unknown entry (`package_entry_unknown`), a missing manifest or
            bundle, an entry of the wrong kind (`package_invalid`), or a link
            (`source_link_present`).
    """
    names = sorted(name for name in os.listdir(root) if not name.startswith("."))
    unknown = sorted(set(names) - set(DEVELOPMENT_ENTRIES))
    if unknown:
        raise BundleError(
            "package_entry_unknown",
            f"{root} holds {named(unknown)}, which no development directory has: it"
            f" holds only {MANIFEST_FILE}, {BUNDLE_DIRECTORY}/, {DATA_DIRECTORY}/,"
            f" {SCENARIO_FILE} and {OBJECTS_DIRECTORY}/ (and entries whose names start"
            " with '.', which are ignored)",
        )
    expected = {
        MANIFEST_FILE: "file",
        BUNDLE_DIRECTORY: "directory",
        DATA_DIRECTORY: "directory",
        SCENARIO_FILE: "file",
        OBJECTS_DIRECTORY: "directory",
    }
    for name in names:
        kind = _kind(root / name)
        if kind == "link":
            raise BundleError(
                "source_link_present",
                f"{root / name} is a symbolic link; a development directory holds"
                " regular files and directories only",
            )
        if kind != expected[name]:
            raise BundleError(
                "package_invalid",
                f"{root / name} is not a {expected[name]}",
            )
    for name in (MANIFEST_FILE, BUNDLE_DIRECTORY):
        if name not in names:
            raise BundleError(
                "package_invalid", f"the development directory {root} has no {name}"
            )
    if OBJECTS_DIRECTORY in names and SCENARIO_FILE not in names:
        raise BundleError(
            "package_invalid",
            f"{root} has {OBJECTS_DIRECTORY}/ but no {SCENARIO_FILE}: the objects"
            " belong to a scenario's requests",
            f"write the scenario as {SCENARIO_FILE}, or remove {OBJECTS_DIRECTORY}/"
            " (only a scenario's requests have objects)",
        )
    data: list[str] = []
    if DATA_DIRECTORY in names:
        directory = root / DATA_DIRECTORY
        for name in sorted(os.listdir(directory)):
            if name.startswith("."):
                continue
            kind = _kind(directory / name)
            if kind == "link":
                raise BundleError(
                    "source_link_present",
                    f"{directory / name} is a symbolic link; a development directory"
                    " holds regular files and directories only",
                )
            if kind != "directory" or not DATA_NAME.fullmatch(name):
                raise BundleError(
                    "package_entry_unknown",
                    f"{directory / name} is not a data directory: {DATA_DIRECTORY}/"
                    " holds one directory for each data entry, named as the entry"
                    " ([a-z][a-z0-9-]*)",
                )
            data.append(name)
    return DevelopmentLayout(
        tuple(data), SCENARIO_FILE in names, OBJECTS_DIRECTORY in names
    )


def declared_data(manifest: bytes) -> tuple[str, ...] | None:
    """The names of the data entries that the manifest's bytes declare, sorted; None
    when the manifest is not a JSON object with a well-formed `data` member (its reader
    refuses it with the reason)."""
    try:
        document = parse_json_bytes(manifest)
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    data = document.get("data", {})
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        return None
    return tuple(
        sorted(
            key
            for key, entry in data.items()
            if not (
                isinstance(entry, dict)
                and entry.get("bound") is True
                and entry.get("optional") is not True
            )
        )
    )


def check_data(where: str, present: Iterable[str], declared: Iterable[str]) -> None:
    """Each declared data entry has its part, and each part its entry.

    Raises:
        BundleError: `data_part_missing` or `data_part_undeclared`.
    """
    have, want = set(present), set(declared)
    missing = sorted(want - have)
    if missing:
        raise BundleError(
            "data_part_missing",
            f"{where} has no data part for the data entry {missing[0]} that its"
            f" manifest declares: the part is {DATA_DIRECTORY}/{missing[0]}/ in a"
            f" development directory and {DATA_DIRECTORY}/{missing[0]}.tar in a"
            " package",
        )
    extra = sorted(have - want)
    if extra:
        raise BundleError(
            "data_part_undeclared",
            f"{where} has the data part {DATA_DIRECTORY}/{extra[0]}, which its"
            " manifest does not declare",
        )

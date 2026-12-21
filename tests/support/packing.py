"""Component packages for tests.

The in-tree SDK fixture components are component SOURCE directories: a module with
one `sdk.Component` class, and optionally the package-form scenario `conformance.json`
with `conformance-objects.tar`. Their schema classes live in the group's shared
module `fixture_schemas.py` beside the source directories (generated from the group's
JSON schema packages, which stay the schemas the framework's tests install).
`pack_sdk(source, target)` makes the package of such a source as `awere-sdk pack`
makes one: the manifest derived from the class (in a fresh interpreter), and a bundle
with the `awere-host` launcher, the SDK's runtime and the source's modules.

`packed(source)` and `packed_tree(root)` pack once per process into a directory that is
removed at exit; the result is read-only by convention (copy it to change it).
`pack_tree` packs into a directory the caller owns. `with_host` makes the current
manifest document of a source document, for tests that build manifests in code, and
`write_package` packs a directory of code that a test wrote, in place, with such a
manifest. `bundle_files`, `change_bundle` and `unpacked` read, change and unpack the
bundle of a package (`manifest.json` and `bundle.tar`).
"""

from __future__ import annotations

import atexit
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import awere_sdk
from awere_sdk._authoring.build import CALLER_TOOLING, LAUNCHER_NAME, LAUNCHER_TEXT

from awere.base.tar import Entry, TarReader, source_entries, write_tar_file
from awere.package.layout import (
    BUNDLE_FILE,
    BUNDLE_GZIP_FILE,
    MANIFEST_FILE,
    OBJECTS_FILE,
    SCENARIO_FILE,
)

LAUNCHER_COMMAND = (LAUNCHER_NAME,)
SHARED_MODULE = "fixture_schemas.py"
"""The group module of schema classes that every fixture source of a group imports."""
_COMPONENT = re.compile(r"^class (\w+)\(sdk\.Component\[", re.MULTILINE)
_SDK_ROOT = Path(awere_sdk.__file__ or "").resolve().parent

_cache: dict[Path, Path] = {}
_base: Path | None = None


def _directory() -> Path:
    global _base
    if _base is None:
        _base = Path(tempfile.mkdtemp(prefix="awere-packed-"))
        atexit.register(shutil.rmtree, _base, True)
    return _base


def sdk_runtime_entries(prefix: str = "") -> list[Entry]:
    """The `awere-host` launcher and the SDK runtime, as `awere-sdk pack` bundles them."""
    entries = [Entry(prefix + LAUNCHER_NAME, True, LAUNCHER_TEXT.encode("ascii"))]
    for path in sorted(_SDK_ROOT.rglob("*")):
        relative = path.relative_to(_SDK_ROOT)
        if (
            not path.is_file()
            or relative.parts[0] in CALLER_TOOLING
            or "__pycache__" in relative.parts
            or path.suffix in (".pyc", ".pyo")
        ):
            continue
        entries.append(
            Entry(f"{prefix}awere_sdk/{relative.as_posix()}", False, path.read_bytes())
        )
    return entries


def component_entry(source: Path) -> str | None:
    """`module:Class` of the one component class of an SDK source directory."""
    found = [
        (path.stem, name)
        for path in sorted(source.glob("*.py"))
        for name in _COMPONENT.findall(path.read_text(encoding="utf-8"))
    ]
    if not found:
        return None
    if len(found) > 1:
        raise ValueError(f"{source} has several component classes: {found}")
    return f"{found[0][0]}:{found[0][1]}"


def derived_manifest(code: Path, entry: str) -> dict:
    """The manifest that the SDK derives from the class `entry`, imported from the
    directory `code` in a fresh interpreter."""
    script = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from awere_sdk._load import component_class\n"
        "from awere_sdk._manifest import manifest_document\n"
        "print(json.dumps(manifest_document(component_class(sys.argv[2]), sys.argv[2])))\n"
    )
    environment: dict[str, str] = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    environment.pop("PYTHONPATH", None)
    completed = subprocess.run(
        [sys.executable, "-B", "-P", "-c", script, str(code), entry],
        capture_output=True,
        text=True,
        env=environment,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"deriving the manifest of {entry} in {code}: {completed.stderr}"
        )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _code(source: Path, staging: Path) -> None:
    """The source's code (and its group's shared module) in `staging`."""
    for child in sorted(source.iterdir()):
        if child.name == "__pycache__" or child.name in (SCENARIO_FILE, OBJECTS_FILE):
            continue
        if child.is_dir():
            shutil.copytree(
                child,
                staging / child.name,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        elif child.suffix not in (".pyc", ".pyo"):
            shutil.copy2(child, staging / child.name)
    shared = source.parent / SHARED_MODULE
    if shared.is_file() and not (staging / SHARED_MODULE).exists():
        shutil.copy2(shared, staging / SHARED_MODULE)


def pack_sdk(source: Path, target: Path, *, compress: bool = False) -> Path:
    """The package of the SDK source directory `source`, written into the new or empty
    directory `target`, as `awere-sdk pack` would write it. Return `target`."""
    entry = component_entry(source)
    if entry is None:
        raise ValueError(f"{source} declares no sdk.Component class")
    staging = Path(tempfile.mkdtemp(prefix="awere-sdk-source-"))
    try:
        _code(source, staging)
        manifest = derived_manifest(staging, entry)
        target.mkdir(parents=True, exist_ok=True)
        entries = [*source_entries(staging), *sdk_runtime_entries()]
        bundle = BUNDLE_GZIP_FILE if compress else BUNDLE_FILE
        write_tar_file(target / bundle, entries, compress=compress)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    (target / MANIFEST_FILE).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    for name in (SCENARIO_FILE, OBJECTS_FILE):
        if (source / name).is_file():
            shutil.copyfile(source / name, target / name)
    return target


def pack_tree(source: Path, target: Path) -> Path:
    """Copy the directory `source` to `target`, packing each component source in it
    (`pack_sdk`, or `awere component pack` for a development directory) and copying
    the rest, byte-code left out. Return `target`."""
    if (source / MANIFEST_FILE).is_file() and (source / "bundle").is_dir():
        subprocess.run(
            [
                sys.executable,
                "-m",
                "awere",
                "component",
                "pack",
                str(source),
                "-o",
                str(target),
            ],
            check=True,
            capture_output=True,
        )
        return target
    if component_entry(source) is not None:
        return pack_sdk(source, target)
    target.mkdir(parents=True, exist_ok=True)
    for child in sorted(source.iterdir()):
        if child.name == "__pycache__" or child.suffix in (".pyc", ".pyo"):
            continue
        if child.is_dir():
            pack_tree(child, target / child.name)
        else:
            shutil.copy2(child, target / child.name)
    return target


def packed(source: Path) -> Path:
    """The package that `pack_sdk` makes of the component source directory `source`
    (or, for a directory of sources, the same tree with each packed)."""
    key = source.resolve()
    if key not in _cache:
        _cache[key] = pack_tree(key, _directory() / f"{len(_cache)}" / key.name)
    return _cache[key]


packed_tree = packed
"""Alias that reads better for a directory of component sources."""


def with_host(document: dict, host: list[str] | None = None) -> dict:
    """Add the declared host to a current manifest."""
    result = copy.deepcopy(document)
    result["version"] = 1
    result["host"] = {"command": list(host or LAUNCHER_COMMAND)}
    return result


def write_package(
    directory: Path, document: dict, host: list[str] | None = None
) -> Path:
    """Pack the directory `directory` in place: the files it holds become the bundle
    (with the SDK launcher and runtime when the host is the generated one), and
    `document` its manifest with a `host`. Write the code first."""
    directory.mkdir(parents=True, exist_ok=True)
    entries = source_entries(directory)
    if host is None:
        entries += sdk_runtime_entries()
    staging = Path(tempfile.mkdtemp(prefix="awere-bundle-"))
    try:
        write_tar_file(staging / BUNDLE_FILE, entries)
        for child in list(directory.iterdir()):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        shutil.move(staging / BUNDLE_FILE, directory / BUNDLE_FILE)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    (directory / MANIFEST_FILE).write_text(json.dumps(with_host(document, host)))
    return directory


def bundle_name(package: Path) -> str:
    """The bundle's file name in `package`."""
    return BUNDLE_GZIP_FILE if (package / BUNDLE_GZIP_FILE).exists() else BUNDLE_FILE


def bundle_files(package: Path) -> dict[str, tuple[bool, bytes]]:
    """The files of the bundle of `package`: `(executable, bytes)` by path."""
    name = bundle_name(package)
    with (package / name).open("rb") as stream:
        with TarReader(stream, compressed=name.endswith(".gz")) as reader:
            return {m.path: (m.executable, reader.read(m)) for m in reader.members}


def change_bundle(
    package: Path, changes: dict[str, tuple[bool, bytes] | bytes | str | None]
) -> Path:
    """Write the bundle of `package` again with `changes`: a file's new bytes (text,
    bytes, or `(executable, bytes)`), or None to remove it. A read-only file of the
    package is replaced all the same. Return `package`."""
    files = bundle_files(package)
    for path, change in changes.items():
        if change is None:
            files.pop(path, None)
        elif isinstance(change, tuple):
            files[path] = change
        else:
            data = change.encode() if isinstance(change, str) else change
            files[path] = (files.get(path, (False, b""))[0], data)
    name = bundle_name(package)
    target = package / name
    os.chmod(package, 0o755)
    target.unlink()
    write_tar_file(
        target,
        [Entry(path, executable, data) for path, (executable, data) in files.items()],
        compress=name.endswith(".gz"),
    )
    return package


def unpacked(package: Path, target: Path) -> Path:
    """The bundle of `package` written into the new directory `target` with a copy of
    its manifest, as a source tree that tests load in-process."""
    target.mkdir(parents=True)
    for path, (executable, data) in bundle_files(package).items():
        file = target.joinpath(*path.split("/"))
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        file.chmod(0o755 if executable else 0o644)
    shutil.copyfile(package / MANIFEST_FILE, target / MANIFEST_FILE)
    return target

"""The root that the probes run in (S9 9.16.1): a read-only directory made from this
machine's own interpreter, so that the probe suite needs no registry and fetches no code.

It holds the interpreter that runs `awere`, without its site packages, and the libraries
that the interpreter and its extension modules link, at their own paths. It is built
once, into a cache beside the image store, and named by the digest of its files; that
digest is `image` of the probe record. The sandbox binds it read-only like any image.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from dataclasses import dataclass
from pathlib import Path

from awere.base.digest import PREFIX, file_digest, sha256_text
from awere.image.store import store_path

PYTHON_ROOT = "opt/python"
INTERPRETER = "/opt/python/bin/python3"
SKIPPED = {"test", "ensurepip", "idlelib", "tkinter", "site-packages", "__pycache__"}
SKIPPED_SUFFIXES = (".a", ".pyc", ".o")
DIGEST_FILE = ".probe-root-digest"
ROOT_REVISION = 2
"""A root of an earlier revision is made again.  Revision 2 holds `sys`."""
MOUNT_POINTS = ("proc", "dev", "tmp", "sys", "awere")


@dataclass(frozen=True)
class ProbeRoot:
    path: Path
    digest: str


class ProbeRootError(RuntimeError):
    """The root could not be made on this machine."""


def cache_directory() -> Path:
    return store_path().with_name("probe-root")


def _libraries(program: str) -> list[str]:
    try:
        listed = subprocess.run(
            ["ldd", program], capture_output=True, text=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ProbeRootError(f"ldd cannot be run: {error}") from None
    return [
        word for line in listed.splitlines() for word in line.split() if word[0] == "/"
    ]


def _files() -> dict[str, str]:
    """The files of the root: its path (no leading slash) and the file on this machine."""
    interpreter = os.path.realpath(sys.executable)
    prefix = Path(sys.base_prefix)
    stdlib = Path(sysconfig.get_path("stdlib"))
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    files: dict[str, str] = {
        f"{PYTHON_ROOT}/bin/python3": interpreter,
        f"{PYTHON_ROOT}/bin/{version}": interpreter,
    }
    programs = [interpreter]
    for directory, inner, names in os.walk(stdlib):
        inner[:] = [name for name in inner if name not in SKIPPED]
        relative = Path(directory).relative_to(stdlib)
        for name in names:
            if name.endswith(SKIPPED_SUFFIXES):
                continue
            source = os.path.join(directory, name)
            files[
                f"{PYTHON_ROOT}/lib/{version}/{relative}/{name}".replace("/./", "/")
            ] = source
            if name.endswith(".so") and "lib-dynload" in str(relative):
                programs.append(source)
    for name in os.listdir(prefix / "lib"):
        if name.startswith("libpython") and ".so" in name:
            files[f"{PYTHON_ROOT}/lib/{name}"] = str(prefix / "lib" / name)
    for program in programs:
        for library in _libraries(program):
            files[library.lstrip("/")] = os.path.realpath(library)
    return files


def _build(target: Path) -> str:
    """Write the root into `target` and return its digest."""
    files = _files()
    lines: list[str] = []
    for name, source in sorted(files.items()):
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        mode = 0o755 if os.access(source, os.X_OK) else 0o644
        destination.chmod(mode)
        lines.append(f"{name} {mode:o} {file_digest(destination).removeprefix(PREFIX)}")
    for point in MOUNT_POINTS:
        (target / point).mkdir(exist_ok=True)
    (target / "usr" / "bin").mkdir(parents=True, exist_ok=True)
    (target / "usr" / "bin" / "python3").symlink_to("/opt/python/bin/python3")
    lines.append("usr/bin/python3 -> /opt/python/bin/python3")
    return sha256_text("\n".join(lines).encode())


def probe_root() -> ProbeRoot:
    """The root, made on first use.

    Raises:
        ProbeRootError: it cannot be made here (no `ldd`, or the disk is full).
    """
    interpreter = os.path.realpath(sys.executable)
    info = os.stat(interpreter)
    key = hashlib.sha256(
        f"{ROOT_REVISION} {interpreter} {info.st_size} {info.st_mtime_ns} {sys.version}".encode()
    ).hexdigest()[:16]
    cache = cache_directory()
    place = cache / f"python-{key}"
    marker = place / DIGEST_FILE
    if marker.is_file():
        return ProbeRoot(place, marker.read_text().strip())
    try:
        cache.mkdir(parents=True, exist_ok=True)
        building = Path(tempfile.mkdtemp(prefix=".building-", dir=cache))
    except OSError as error:
        raise ProbeRootError(
            f"the probe root cannot be made in {cache}: {error}"
        ) from None
    try:
        digest = _build(building)
        (building / DIGEST_FILE).write_text(digest + "\n")
        try:
            building.rename(place)
        except OSError:
            # Another process made it first.
            shutil.rmtree(building, ignore_errors=True)
            if not marker.is_file():
                raise
    except OSError as error:
        shutil.rmtree(building, ignore_errors=True)
        raise ProbeRootError(f"the probe root cannot be made: {error}") from None
    except BaseException:
        shutil.rmtree(building, ignore_errors=True)
        raise
    return ProbeRoot(place, marker.read_text().strip())

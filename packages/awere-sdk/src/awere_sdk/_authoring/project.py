"""An SDK project and the cache of others' schemas.

A project is the nearest directory at or above the current one whose `pyproject.toml`
has a `[tool.awere-sdk]` table. Its code lives in `src/<pkg>/` (own schemas
in `<pkg>.schemas`, generated modules of others' schemas in `<pkg>.external`),
with data parts in `data/<name>/` and scenarios in `conformance.py`. The source
tree reserves generated filenames such as `manifest.json` and `conformance.json`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from awere_sdk._lang.document import schema_digest
from awere_sdk._refusal import Refusal, RefusalClass, Refused
from awere_sdk._schemas.declarations import RELEASE_NAME
from awere_sdk.canonical import JsonValue, parse_json_bytes

RELEASE_MANIFEST = "awere-release.json"
RELEASE_FORMAT = "awere.release"


def kebab(name: str) -> str:
    """Normalize a Python package or module name for a release namespace."""
    return re.sub(r"_+", "-", name.lower()).strip("-")


def component_reference(
    name: str, component: str, version: str
) -> dict[str, JsonValue]:
    """Build a versioned selector for a rebind or a run spec's component label."""
    return {"component": f"{name}.{component}", "version": version}


def refusal(code: str, stopped: str, why: str, fix: str) -> Refused:
    return Refused(Refusal(code, stopped, why, fix, RefusalClass.ENGINEERING))


def check_destination(directory: Path, stopped: str) -> None:
    """Refuse a destination that is not a new or empty directory: a file, an
    occupied directory, or a symbolic link (whose target would be written)."""
    if directory.is_symlink() or (
        directory.exists() and (not directory.is_dir() or any(directory.iterdir()))
    ):
        raise refusal(
            "destination_not_empty",
            stopped,
            f"{directory} "
            + (
                "is a symbolic link"
                if directory.is_symlink()
                else "exists and is not an empty directory"
            ),
            "name a new or empty directory",
        )


def refuse_source_link(path: Path, stopped: str) -> None:
    if path.is_symlink():
        raise refusal(
            "source_link_present",
            stopped,
            f"{path} is a symbolic link; a package holds regular files and directories only",
            "replace the link by the file or directory it names",
        )


def check_release_name(name: str, stopped: str) -> None:
    if name.partition(".")[0] == "awere":
        raise refusal(
            "release_name_reserved",
            stopped,
            f"the release name {name!r} starts with the reserved segment 'awere'",
            "choose a different first segment for [tool.awere-sdk] name and update the project's schema ids to match",
        )


@contextmanager
def _parent(root: Path, path: Path) -> Iterator[int]:
    """Open or create the parent beneath the project without following links."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    current = os.open(root, flags)
    try:
        for part in path.relative_to(root).parts[:-1]:
            try:
                child = os.open(part, flags, dir_fd=current)
            except FileNotFoundError:
                os.mkdir(part, dir_fd=current)
                child = os.open(part, flags, dir_fd=current)
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


def check_file(root: Path, path: Path, stopped: str) -> None:
    """Preflight a project file before reading it or planning an edit."""
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        refuse_source_link(current, stopped)
        if current.exists() and not (
            current.is_file() if current == path else current.is_dir()
        ):
            raise refusal(
                "source_special_file",
                stopped,
                f"{path} requires a regular file beneath project directories",
                "use directories and regular files only",
            )


def write_edits(root: Path, edits: dict[Path, str], stopped: str) -> None:
    """Check all destinations first. Replace existing files without modifying aliases."""
    modes = {}
    for path in edits:
        check_file(root, path, stopped)
        modes[path] = stat.S_IMODE(path.lstat().st_mode) if path.exists() else None
    for path, text in edits.items():
        with _parent(root, path) as directory:
            mode = modes[path]
            name = path.name if mode is None else ".awere-" + secrets.token_hex(12)
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o666,
                dir_fd=directory,
            )
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(text.encode("utf-8"))
                    if mode is not None:
                        os.fchmod(fd, mode & 0o777)
                if mode is not None:
                    os.replace(
                        name, path.name, src_dir_fd=directory, dst_dir_fd=directory
                    )
            except BaseException:
                os.unlink(name, dir_fd=directory)
                raise


@dataclass(frozen=True)
class Project:
    root: Path
    src: Path
    package: str
    name: str
    version: str | None
    components: tuple[str, ...]
    image: str | None = None
    """The image digest that `[tool.awere-sdk] image` or `pack --image` supplies."""
    image_reference: str | None = None
    """Where to fetch it (`image-reference`, `pack --image-reference`)."""

    @property
    def conformance(self) -> Path:
        return self.root / "conformance.py"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def schemas_module(self) -> Path:
        base = self.src / self.package / "schemas"
        return base if base.is_dir() else base.with_suffix(".py")

    @property
    def external(self) -> Path:
        return self.src / self.package / "external"


def find_project(start: Path, stopped: str, *, enclosing: bool = True) -> Project:
    here = start.resolve()
    directories = (here, *here.parents) if enclosing else (here,)
    for directory in directories:
        pyproject = directory / "pyproject.toml"
        refuse_source_link(pyproject, stopped)
        if not pyproject.is_file():
            continue
        try:
            document = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise refusal(
                "project_not_found",
                stopped,
                f"{pyproject} cannot be read: {error}",
                "correct pyproject.toml",
            ) from None
        settings = document.get("tool", {}).get("awere-sdk")
        if settings is None:
            continue
        if not isinstance(settings, dict):
            raise refusal(
                "project_not_found",
                stopped,
                f"[tool.awere-sdk] of {pyproject} is not a table",
                "write [tool.awere-sdk] as a table",
            )
        return _project(
            directory, settings, document.get("project", {}).get("version"), stopped
        )
    raise refusal(
        "project_not_found",
        stopped,
        "no pyproject.toml with a [tool.awere-sdk] table "
        + (f"at or above {here}" if enclosing else f"in {here}"),
        "run the command inside an SDK project (`awere-sdk init PROJECT` makes one)"
        if enclosing
        else "give the directory containing the SDK project's pyproject.toml",
    )


def _project(
    root: Path, settings: dict[str, Any], project_version: str | None, stopped: str
) -> Project:
    accepted = {"components", "image", "image-reference", "name", "package", "version"}
    unknown = settings.keys() - accepted
    if unknown:
        raise refusal(
            "project_option_unknown",
            stopped,
            f"[tool.awere-sdk] has unknown keys: {', '.join(sorted(unknown))}",
            "use only these [tool.awere-sdk] keys: " + ", ".join(sorted(accepted)),
        )
    src = root / "src"
    refuse_source_link(src, stopped)
    package = settings.get("package")
    if package is None:
        found = sorted(
            child.name
            for child in (src.iterdir() if src.is_dir() else ())
            if child.is_dir() and (child / "__init__.py").is_file()
        )
        if len(found) != 1:
            raise refusal(
                "project_not_found",
                stopped,
                f"{src} holds {len(found)} Python packages ({', '.join(found) or 'none'})",
                'name the project\'s package with [tool.awere-sdk] package = "NAME"',
            )
        package = found[0]
    if not isinstance(package, str) or not package.isidentifier():
        raise refusal(
            "project_not_found",
            stopped,
            f"[tool.awere-sdk] package {package!r} is not a Python package name",
            "name the package in src/ that holds the components",
        )
    refuse_source_link(src / package, stopped)
    name = settings.get("name", kebab(package))
    if not isinstance(name, str) or RELEASE_NAME.fullmatch(name) is None:
        raise refusal(
            "release_invalid",
            stopped,
            f"[tool.awere-sdk] name {name!r} is not a release name",
            'write name = "publisher.project" in [tool.awere-sdk]',
        )
    components = settings.get("components", [])
    if not isinstance(components, list) or not all(
        isinstance(item, str) for item in components
    ):
        raise refusal(
            "project_not_found",
            stopped,
            "[tool.awere-sdk] components must be a list of strings",
            'write components = ["module:Class"]',
        )
    image = settings.get("image")
    reference = settings.get("image-reference")
    for key, value in (("image", image), ("image-reference", reference)):
        if value is not None and not isinstance(value, str):
            raise refusal(
                "project_not_found",
                stopped,
                f"[tool.awere-sdk] {key} is not text",
                f'write {key} = "sha256:..."'
                if key == "image"
                else f'write {key} = "docker.io/library/python:3.12-slim"',
            )
    return Project(
        root,
        src,
        package,
        name,
        settings.get("version", project_version),
        tuple(components),
        image,
        reference,
    )


def introspect(project: Project, entries: list[str], stopped: str) -> dict[str, Any]:
    """Run `awere_sdk._authoring.introspect` on the project in a fresh interpreter."""
    request = {
        "src": str(project.src),
        "package": project.package,
        "release_name": project.name,
        "image": project.image,
        "image_reference": project.image_reference,
        "entries": entries,
        "conformance": str(project.conformance)
        if project.conformance.is_file()
        else None,
    }
    environment = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "VIRTUAL_ENV")
        if name in os.environ
    }
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-P",
            "-m",
            "awere_sdk._authoring.introspect",
            json.dumps(request),
        ],
        capture_output=True,
        text=True,
        cwd=project.root,
        env=environment,
    )
    lines = completed.stdout.strip().splitlines()
    try:
        result = json.loads(lines[-1])
    except (ValueError, IndexError):
        raise refusal(
            "component_import_failed",
            stopped,
            f"reading the project's code failed (exit {completed.returncode}):"
            f" {completed.stderr.strip()[-3000:]}",
            "make the project's modules importable",
        ) from None
    if "refused" in result:
        raise Refused(
            *(
                Refusal(
                    item["code"],
                    item["stopped"],
                    item["why"],
                    item["fix"],
                    RefusalClass.ENGINEERING,
                )
                for item in result["refused"]
            )
        )
    return result


def decoded_objects(objects: dict[str, str]) -> dict[str, bytes]:
    return {name: base64.b64decode(data) for name, data in objects.items()}


# The cache of others' schemas -------------------------------------------------------


def default_cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "awere-sdk" / "schemas"


@dataclass(frozen=True)
class Cached:
    release: Path
    path: Path
    id: str
    version: str
    digest: str


def cached_documents(cache: Path) -> list[Cached]:
    """The schema documents of the cached releases."""
    if not cache.is_dir():
        return []
    return [
        doc
        for release in sorted(cache.iterdir())
        if not release.name.startswith(".")
        for doc in release_documents(release)
    ]


def release_documents(release: Path) -> list[Cached]:
    """Read a release's schema documents by their pool-shaped paths."""
    if not (release / RELEASE_MANIFEST).is_file():
        return []
    found: list[Cached] = []
    for path in sorted((release / "schemas").glob("*/*.json")):
        if path.parent.name.startswith(".") or path.name.startswith("."):
            continue
        try:
            document = parse_json_bytes(path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(document, dict):
            continue
        schema_id = str(document.get("id"))
        version = str(document.get("version"))
        if schema_id != path.parent.name or f"{version}.json" != path.name:
            continue
        found.append(Cached(release, path, schema_id, version, schema_digest(document)))  # type: ignore[arg-type]
    return found

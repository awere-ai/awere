"""`awere component init`, and what the authoring commands share.

`init` writes a development directory (`awere.package.layout`):

- `manifest.json`, whose `host` names the template's host program and which declares
  one data entry, `example`, mounted at `data/example`;
- `bundle/host`, the host program: a working host for the template's component, written
  with the Python standard library only, which the author changes or replaces;
- `data/example/README.md`, the data entry's part (a part is never empty);
- `conformance.json`, a scenario that injects one value.

The template passes `awere component check` as it is. An author who does not want the
example data deletes `data/example/` and the manifest's `data` entry.

A component carries no schemas: `init` writes the component's message and config
schemas into the release source named by `--schemas RELEASE_DIR` or a new one
beside the component (`<DIR>-schemas`).
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.refusing import refused
from awere.package.layout import (
    BUNDLE_DIRECTORY,
    DATA_DIRECTORY,
    MANIFEST_FILE,
    SCENARIO_FILE,
)


def check_empty(directory: Path) -> None:
    """Refuse a link, a file or a nonempty directory where a new directory goes."""
    if directory.is_symlink() or (
        directory.exists() and (not directory.is_dir() or any(directory.iterdir()))
    ):
        raise Refused(
            Refusal(
                "destination_not_empty",
                f"initializing {directory}",
                "the destination is not an empty directory",
                "choose a missing or empty directory",
                RefusalClass.ENGINEERING,
            )
        )


def empty_directory(directory: Path) -> None:
    """Create a missing directory; refuse links, files and nonempty directories."""
    check_empty(directory)
    directory.mkdir(parents=True, exist_ok=True)


def write_json(path: Path, document: object) -> None:
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def _write_scenario(directory: Path) -> None:
    write_json(
        directory / SCENARIO_FILE,
        {
            "format": "awere.conformance-scenario",
            "version": 1,
            "config": {},
            "end": "2",
            "injections": [{"at": "0", "port": "input", "value": "hello"}],
        },
    )


def prepare_destination(root: Path, out: Path) -> bool:
    """Check that `out` is free; whether it was made here (so a failure removes it)."""
    real_out = Path(os.path.realpath(out))
    real_root = Path(os.path.realpath(root))
    if real_out == real_root or real_root in real_out.parents:
        raise refused(
            "destination_inside_source",
            f"packing {root} into {out}",
            "the output directory is the source directory or lies inside it",
            "write the package outside its source directory",
        )
    if real_out in real_root.parents:
        raise refused(
            "destination_contains_source",
            f"packing {root} into {out}",
            "the output directory contains the source directory",
            "write the package outside its source directory",
        )
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise refused(
            "destination_not_empty",
            f"packing into {out}",
            "it exists and is not a directory",
            "name a directory that does not exist yet, or an empty one",
        )
    if out.exists():
        if any(out.iterdir()):
            raise refused(
                "destination_not_empty",
                f"packing into {out}",
                "the directory is not empty; pack does not overwrite",
                "name a directory that does not exist yet, or an empty one",
            )
        return False
    out.mkdir(parents=True)
    return True


def remove_destination(out: Path, created: bool) -> None:
    if created:
        shutil.rmtree(out, ignore_errors=True)
        return
    for child in out.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


HOST_PROGRAM = "host"
"""The template's host program, in `bundle/`."""
EXAMPLE_DATA = "example"
"""The template's data entry."""
EXAMPLE_README = """# The data entry `example`

This directory is the part of the data entry `example` that manifest.json declares.
`awere component pack` packs it as data/example.tar. In every attempt of a run, each
instance of the component gets a fresh, writable copy of it at its mount, data/example
below the instance's working directory.

A component that needs no data deletes this directory and the `data` member of
manifest.json.
"""
_TEMPLATE_HOST = Path(__file__).with_name("template_host")


def template_manifest(value_schema: str, config_schema: str) -> dict[str, object]:
    """The template's manifest."""
    return {
        "format": "awere.manifest",
        "version": 1,
        "entry": "echo",
        "host": {"command": [HOST_PROGRAM]},
        "ports": [
            {
                "name": "input",
                "direction": "in",
                "schema": {"id": value_schema, "version": "1.0"},
            }
        ],
        "config_schema": {"id": config_schema, "version": "1.0"},
        "lookahead": "0",
        "snapshot": False,
        "deterministic": True,
        "data": {EXAMPLE_DATA: {"mount": f"{DATA_DIRECTORY}/{EXAMPLE_DATA}"}},
        "protocol": {
            "versions": {"1": {"minor_min": 0, "minor_max": 0}},
            "features": [],
        },
    }


def template_host(manifest: dict[str, object]) -> str:
    """The template's host program, restating the declarations of `manifest`."""
    import pprint

    from awere.base.generated import host_protocol_1 as wire
    from awere.base.launch.declarations import declarations_from_manifest
    from awere.base.lock.manifest import Manifest

    declarations = wire.BINDING.to_value(
        declarations_from_manifest(Manifest.from_document(manifest), 1)
    )
    text = _TEMPLATE_HOST.read_text(encoding="utf-8")
    return text.replace(
        "__DECLARATIONS__", pprint.pformat(declarations, sort_dicts=True, width=72)
    )


def write_component(directory: Path, value_schema: str, config_schema: str) -> None:
    """Write the component template, which references the given schema ids."""
    empty_directory(directory)
    manifest = template_manifest(value_schema, config_schema)
    write_json(directory / MANIFEST_FILE, manifest)
    bundle = directory / BUNDLE_DIRECTORY
    bundle.mkdir()
    host = bundle / HOST_PROGRAM
    host.write_text(template_host(manifest), encoding="utf-8")
    host.chmod(0o755)
    example = directory / DATA_DIRECTORY / EXAMPLE_DATA
    example.mkdir(parents=True)
    (example / "README.md").write_text(EXAMPLE_README, encoding="utf-8")
    _write_scenario(directory)

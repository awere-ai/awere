"""Install releases, component packages, data trees and images."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from awere.base.refusal import Notice
from awere.base.refusing import refuse
from awere.cli import image_commands
from awere.cli.args import experiment_of
from awere.cli.output import EXIT_SUCCESS, Output, UsageError


def _install(options: argparse.Namespace, out: Output) -> int:
    source = options.path
    path = Path(source)
    if (
        not options.data
        and re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*://", source)
        and not (path.exists() or path.is_symlink())
    ):
        refuse(
            "package_not_installable",
            f"install of {source}",
            "components cannot be installed from a link",
            "download and unpack the release, compare its digest with `awere release check DIR`, then install the directory with `awere install DIR`",
        )
    image = image_commands.install_kind(path) if not options.data else None
    if image is not None:
        return image_commands.install(options, out, path, image)
    if options.digest is not None or options.env or options.no_image_environment:
        raise UsageError("--digest, --env and --no-image-environment apply to images")
    experiment = experiment_of(options)
    if options.data:
        if options.max_size is not None:
            raise UsageError("--max-size applies to packages, releases and images")
        if options.component:
            raise UsageError("--component selects components of a release")
        installed = experiment.install_data(
            path,
            name=options.name,
        )
    else:
        if options.name is not None:
            raise UsageError("--name applies to `install --data`")
        installed = experiment.install_path(path, components=tuple(options.component))
    if installed.notice is not None:
        out.notice(
            Notice(installed.notice, "The next experiment writer will finish cleanup.")
        )
    verb = "installed" if installed.added else "already present"
    digest = out.stdout.digest(installed.digest)
    what = (
        f"data {digest}" + (f" as {installed.name}" if installed.name else "")
        if installed.kind == "data"
        else f"release {digest}"
        if installed.kind == "release"
        else f"package {digest}"
    )
    schemas = [
        {
            "id": item.id,
            "version": item.version,
            "digest": item.digest,
            "added": item.added,
        }
        for item in installed.schemas
    ]
    out.document(
        "install",
        {
            "kind": {
                "data": "data",
                "package": "component",
                "release": "release",
            }[installed.kind],
            "path": str(installed.path),
            "added": installed.added,
            "digest": installed.digest,
            "schemas": schemas if installed.kind == "release" else None,
            "name": installed.name,
            **(
                {
                    "state": installed.state,
                    "components": [
                        {"name": name, "digest": digest, "added": added}
                        for name, digest, added in installed.components
                    ],
                }
                if installed.kind == "release"
                else {}
            ),
        },
        f"{installed.state or verb}: {what}\n  in {installed.path}"
        + "".join(
            f"\n  {item['id']} {item['version']}"
            f" {'added' if item['added'] else 'already present'}"
            for item in schemas
        ),
    )
    return EXIT_SUCCESS

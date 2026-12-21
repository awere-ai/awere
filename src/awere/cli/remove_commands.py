"""The CLI for explicit removal from experiments and the shared image store."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import cast

from awere.base.refusal import Notice, Refused
from awere.cli.args import experiment_if_any, experiment_of, key_value, resolve_run
from awere.cli.output import EXIT_SUCCESS, Output
from awere.experiment import removal


def _remove(options: argparse.Namespace, out: Output) -> int:
    kind = options.kind
    key = key_value(getattr(options, "key", None))
    confirm = getattr(options, "confirm", False)
    preview = kind in ("run", "source") and not confirm
    users: dict[str, list[str]] = {}
    if kind == "image":
        items, users = _images(options.experiment, options.selectors, key, out)
    else:
        experiment = experiment_of(options)
        items, notice = removal.remove(
            experiment,
            cast(removal.Kind, kind),
            options.selectors,
            confirm=confirm,
            key=key,
            select_run=lambda name: resolve_run(
                experiment,
                name,
                out.notice,
                place="sources" if kind == "source" else "runs",
            ),
        )
        if notice is not None:
            out.notice(
                Notice(notice, "The next experiment writer will finish cleanup.")
            )

    verb = "would remove" if preview else "removed"
    lines = [
        f"{verb} {kind} {item.name} ({item.files} file{'' if item.files == 1 else 's'}, {item.bytes} bytes)"
        for item in items
    ]
    for digest, dependants in users.items():
        if dependants:
            lines.append(f"  {digest} is used by runs {', '.join(dependants)}")
    if preview:
        lines.append("Run with --confirm to remove the listed results.")
    out.document(
        "remove",
        {
            "kind": kind,
            "deleted": not preview,
            "items": [
                {
                    "name": item.name,
                    **({"digest": item.digest} if item.digest is not None else {}),
                    "files": item.files,
                    "bytes": item.bytes,
                    "used_by": users.get(item.name, []),
                }
                for item in items
            ],
        },
        "\n".join(lines),
    )
    return EXIT_SUCCESS


def _images(
    location: Path | None, selectors: list[str], key: str | None, out: Output
) -> tuple[list[removal.Removed], dict[str, list[str]]]:
    from awere.image.oci import check_digest
    from awere.image.store import Store

    store = Store()
    digests = dict.fromkeys(check_digest(selector) for selector in selectors)
    users: dict[str, list[str]] = {digest: [] for digest in digests}
    unread: dict[str, str] = {}
    try:
        if experiment := experiment_if_any(location):
            users, unread = removal.image_users(experiment, digests, key)
    except (Refused, OSError) as error:
        why = error.refusal.why if isinstance(error, Refused) else str(error)
        unread = {"the experiment": why}
    for name, why in unread.items():
        out.notice(
            Notice(
                "image_use_unavailable", f"Could not check image use by {name}. {why}"
            )
        )
    images = store.remove_many(tuple(digests))
    return [
        removal.Removed(i.digest, i.digest, i.entries, i.bytes) for i in images
    ], users

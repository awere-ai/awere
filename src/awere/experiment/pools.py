"""Read the visible components and data of an experiment."""

from typing import Literal

from awere.base.canonical import JsonValue
from awere.base.lock.selectors import version_order
from awere.experiment import transaction
from awere.experiment.directory import Experiment
from awere.experiment.index import Index, read_index
from awere.package.inspection import pool_digest


def held_view(experiment: Experiment) -> transaction.View:
    view = transaction.current(experiment.root)
    assert view is not None
    return view


def _data_digests(experiment: Experiment, view: transaction.View) -> set[str]:
    directory = experiment.data_directory
    if not directory.is_dir():
        return set()
    return {
        digest
        for path in directory.iterdir()
        if not path.is_symlink()
        and path.is_dir()
        and (digest := pool_digest(path.name)) is not None
        and not view.excludes("data", path.name)
    }


def list_pool(
    experiment: Experiment, pool: Literal["components", "data"]
) -> list[dict[str, JsonValue]]:
    """List visible pool objects and tracked entries whose bytes are absent."""
    with experiment.lock("shared"):
        view = held_view(experiment)
        index = read_index(experiment.root, view)
        if pool == "components":
            return _list_components(index, set(experiment.pool.packages()))
        names = {digest: list(row.names) for digest, row in index.data.items()}
        present = _data_digests(experiment, view)
        return [
            {
                "digest": digest,
                "names": sorted(names.get(digest, [])),
                "state": "present" if digest in present else "absent",
            }
            for digest in sorted(present | names.keys())
        ]


def _list_components(index: Index, present: set[str]) -> list[dict[str, JsonValue]]:
    entries: list[dict[str, JsonValue]] = [
        {
            "name": row.name,
            "version": row.version,
            "digest": row.digest,
            "state": "present" if row.digest in present else "absent",
        }
        for row in sorted(
            index.components.values(),
            key=lambda row: (row.name, version_order(row.version)),
        )
    ]
    entries.extend(
        {"digest": digest, "state": "present"}
        for digest in sorted(present - index.package_digests())
    )
    return entries

"""Where a Python entry name must resolve (docs/reference/api/declarations.md, Python packing).

The default Python SDK host puts the bundle root, where the framework unpacked the
package's bundle, on its import path and imports the manifest's `entry`
(`module:attr`). The package digest covers only the bundle, so the entry's module has
to be a file inside it. A module that Python finds elsewhere on its import path (an
installed copy of the same name) is code that the digest does not cover.
"""

from __future__ import annotations

import os
from pathlib import Path

FIX = (
    "make the entry resolve inside the bundle, for example 'component:ModelGateway' for "
    "a source directory that holds component.py, and pack the source root that holds "
    "the module's top-level package"
)


def inside(path: Path | str, directory: Path | str) -> bool:
    """Whether the real path of `path` lies inside the real path of `directory`."""
    root = os.path.realpath(directory)
    return os.path.commonpath([root, os.path.realpath(path)]) == root


def entry_module_problem(entry: str, root: Path) -> str | None:
    """Why the entry's module is not a file inside the directory `root` (a source or a
    bundle root), or None (no import).

    The module `a.b` has to be `<root>/a/b.py` or `<root>/a/b/__init__.py`.
    """
    module_name = entry.partition(":")[0]
    parts = module_name.split(".")
    if not module_name or not all(part.isidentifier() for part in parts):
        return None  # a malformed entry is refused where it is parsed
    base = root.joinpath(*parts)
    for candidate in (base.with_name(base.name + ".py"), base / "__init__.py"):
        if candidate.is_file() and inside(candidate, root):
            return None
    return (
        f"entry {entry!r} does not resolve inside {root}: there is no "
        f"{base.with_name(base.name + '.py')} and no {base / '__init__.py'}. Python "
        f"would import module {module_name!r} from elsewhere on its import path, and "
        f"the package digest does not cover that code"
    )

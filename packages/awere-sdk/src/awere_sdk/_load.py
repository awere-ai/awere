"""Loading a component through its entry name (spec S5 5.2.2 item 3, S2 2.13).

The entry name is `module:Class`. A host launched by the framework is given the root of
the unpacked bundle (`bundle`), which holds the project's code and this SDK: the entry's
module and the SDK must both be loaded from inside it (docs/reference/api/declarations.md, Python packing), because the
package digest covers the bundle only. The manifest is derived from the class, as
`awere-sdk pack` derived it, and the framework checks the declarations that the host
restates in `hello` against the locked manifest. Loaded without a bundle (in-process,
by the test driver and tools) the same class is used as it is.
"""

from __future__ import annotations

import importlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import awere_sdk
from awere_sdk._component import Component
from awere_sdk._errors import AuthorError
from awere_sdk._launch.entry import FIX, entry_module_problem, inside
from awere_sdk._manifest import manifest_document
from awere_sdk.canonical import JsonValue


class ComponentLoadError(Exception):
    """The component cannot be loaded, or its declarations are invalid."""


@dataclass(frozen=True)
class Loaded:
    component: Component[Any, Any]
    manifest: dict[str, JsonValue]
    root: Path | None


def component_class(entry: str) -> type[Component[Any, Any]]:
    """Import the class that `entry` (`module:Class`) names."""
    module_name, _, attribute = entry.partition(":")
    if not module_name or not attribute:
        raise ComponentLoadError(f"entry {entry!r} is not 'module:Class'")
    try:
        module = importlib.import_module(module_name)
    except Exception as error:  # noqa: BLE001 - the component's import failed
        raise ComponentLoadError(
            f"cannot import {module_name!r}: {error!r}. The host runs under"
            f" {sys.executable}. Activate the environment that has the component's"
            " dependencies or set launch.environment.PATH in the run spec."
        ) from None
    target: object = module
    for part in attribute.split("."):
        target = getattr(target, part, None)
        if target is None:
            raise ComponentLoadError(f"{module_name!r} has no {attribute!r}")
    if not (
        isinstance(target, type)
        and issubclass(target, Component)
        and target is not Component
    ):
        raise ComponentLoadError(f"{entry} is not an sdk.Component class")
    return target


def load_component(entry: str, bundle: Path | None = None) -> Loaded:
    """Import `entry`, create the component and derive its manifest.

    With `bundle`, the bundle root the host was launched for (S5 5.2.2), the import
    prefers it, and the entry's module and the SDK must lie inside it.
    """
    root: Path | None = None
    if bundle is not None:
        root = Path(os.path.realpath(bundle))
        problem = entry_module_problem(entry, root)
        if problem is not None:
            raise ComponentLoadError(f"{problem}; fix: {FIX}")
        sdk_file = awere_sdk.__file__ or ""
        if not inside(sdk_file, root):
            raise ComponentLoadError(
                f"the SDK was loaded from {os.path.realpath(sdk_file)}, outside the"
                f" launched bundle {root}. The host MUST NOT run code from outside the"
                " bundle: start it with the bundle's awere-host launcher, which puts the"
                " bundle first on the import path"
            )
        if sys.path[:1] != [str(root)]:
            sys.path.insert(0, str(root))
        importlib.invalidate_caches()
    cls = component_class(entry)
    module = sys.modules[cls.__module__]
    module_file = getattr(module, "__file__", None)
    if root is not None and (module_file is None or not inside(module_file, root)):
        raise ComponentLoadError(
            f"the entry module {cls.__module__!r} was loaded from "
            f"{module_file and os.path.realpath(module_file)}, outside the launched"
            f" bundle {root}. The host MUST NOT run code from outside the bundle; fix:"
            f" {FIX}"
        )
    try:
        manifest = manifest_document(cls, entry)
    except AuthorError as error:
        raise ComponentLoadError(f"invalid class declarations: {error}") from None
    try:
        component = cls()
    except Exception as error:  # noqa: BLE001
        raise ComponentLoadError(f"cannot create {entry}: {error!r}") from None
    return Loaded(component, manifest, root)


def purge(module_name: str) -> None:
    """Forget an imported module (tests load several packages of one name)."""
    for name in [
        n for n in sys.modules if n == module_name or n.startswith(module_name + ".")
    ]:
        del sys.modules[name]

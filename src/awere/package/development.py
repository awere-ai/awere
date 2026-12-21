"""A development directory read as the content of its package.

`development_content` checks the entries of a development directory, its data
directories against the manifest's data entries, and turns its scenario into the
package form (`awere.package.scenario`), so that the package digest of the directory
is the digest of the package that packing it writes.
"""

from __future__ import annotations

from pathlib import Path

from awere.base.tar import BundleError, source_entries
from awere.package.content import DevelopmentContent, read_manifest_bytes
from awere.package.layout import (
    MANIFEST_FILE,
    OBJECTS_DIRECTORY,
    SCENARIO_FILE,
    check_data,
    declared_data,
    development_layout,
    is_dot_entry,
)
from awere.package.scenario import ScenarioFault, development_scenario


def scenario_error(path: Path, fault: ScenarioFault) -> BundleError:
    """A scenario fault of a development directory as a package error."""
    where = f"the scenario {path}"
    if fault.pointer:
        where += f" at {fault.pointer}"
    return BundleError(fault.code, f"{where}: {fault.why}", fault.fix)


def development_content(root: Path) -> DevelopmentContent:
    """The content of the development directory `root`.

    `conformance-objects/` is walked as `bundle/` is: entries whose names start with
    `.` are ignored, and a link or a special file anywhere in it is refused, whether a
    request names it or not.

    Raises:
        BundleError: an entry is unknown or of the wrong kind, a data entry has no
            directory or a directory no entry, `conformance-objects/` holds a link, a
            special file or something that cannot be read, or the scenario is not one
            that packing can write (its code then is the scenario fault's, and `fix`
            says what to do).
        OSError: a file cannot be read.
    """
    layout = development_layout(root)
    if layout.objects:
        source_entries(
            root, lambda path, _: not is_dot_entry(path), below=OBJECTS_DIRECTORY
        )
    declared = declared_data(read_manifest_bytes(root / MANIFEST_FILE))
    if declared is not None:
        check_data(str(root), layout.data_names, declared)
    scenario: bytes | None = None
    objects: dict[str, bytes] = {}
    if layout.scenario:
        path = root / SCENARIO_FILE
        try:
            scenario, objects = development_scenario(path)
        except ScenarioFault as fault:
            raise scenario_error(path, fault) from None
    return DevelopmentContent(root, layout.data_names, scenario, objects)

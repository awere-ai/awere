"""A scenario's request objects in both forms, and the scenario as packing writes it.

A request's objects are in the message form (S5 5.7.2) in a package: `value` holds the
reference `{digest, size, media_type}` at each place of an object, and
`object_pointers` lists the places, as sorted JSON pointers (RFC 6901, none inside
another); the bytes are the members `sha256-<hex>` of `conformance-objects.tar` beside
the scenario. In the development form (a development directory, or a scenario file
outside a package) a request puts `null` at the place and its `objects` are
`{pointer, file, media_type}`, with `file` a path below the scenario's directory (in a
development directory, below `conformance-objects/`). `development_scenario` turns the
scenario of a development directory into its package form: the bytes of
`conformance.json` and the members of `conformance-objects.tar`, as `awere component
pack` writes them and as the package digest frames them.

A scenario fault is a `ScenarioFault`: it carries a code, the JSON pointer of the faulty
member (the request, the object), the reason and the fix.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, canonical_json_bytes, parse_json_bytes
from awere.base.digest import is_digest, sha256_text
from awere.base.pointer import PointerError, tokens
from awere.base.tar import open_regular
from awere.base.versions import RUN_SPEC_FORMAT, version_fix, version_message
from awere.package.layout import OBJECTS_DIRECTORY, OBJECTS_FILE, is_dot_entry
from awere.package.objects import (
    MAX_OBJECT_BYTES,
    MAX_TOTAL_BYTES,
    UnsafeFile,
    object_file,
    read_below,
    read_object,
)


class ScenarioFault(ValueError):
    """A scenario that the suite refuses to run, or packing refuses to pack.

    Attributes:
        code: the stable identifier of the kind of fault.
        pointer: the JSON pointer, in the scenario file, of the member at fault; ``""``
            is the whole file and None means the fault is not in a member (a target
            that does not exist, for example).
        why: what is wrong, naming the request or object when there is one.
        fix: what to change.
    """

    def __init__(self, code: str, pointer: str | None, why: str, fix: str) -> None:
        super().__init__(f"{why}; fix: {fix}")
        self.code = code
        self.pointer = pointer
        self.why = why
        self.fix = fix


SCENARIO_FORMAT = "awere.conformance-scenario"
SCENARIO_FORMAT_VERSION = 1


def invalid(pointer: str, why: str, fix: str) -> ScenarioFault:
    return ScenarioFault("scenario_invalid", pointer, why, fix)


def check_head(scenario: Mapping[str, JsonValue]) -> None:
    """Refuse a scenario that is not the current format of this suite."""

    def required(member: str) -> JsonValue:
        if member not in scenario:
            raise invalid(
                f"/{member}",
                f"the scenario names no `{member}`: every scenario says which format "
                "and version it is, so that a later suite can tell it from its own",
                f"write the format and version {SCENARIO_FORMAT_VERSION}: "
                f'"format": "{SCENARIO_FORMAT}", "version": {SCENARIO_FORMAT_VERSION}',
            )
        return scenario[member]

    declared = required("format")
    if declared == RUN_SPEC_FORMAT:
        raise ScenarioFault(
            "scenario_is_run_spec",
            "/format",
            "the file is a run spec, and the suite is driven by a scenario",
            'write a scenario that names it, {"format": "'
            f'{SCENARIO_FORMAT}", "version": {SCENARIO_FORMAT_VERSION}, "run_spec": '
            '"<the run spec file, relative to the scenario>", "deterministic": false}, '
            "and check that file",
        )
    if declared != SCENARIO_FORMAT:
        raise invalid(
            "/format",
            f"the scenario's format is {declared!r}; this suite reads {SCENARIO_FORMAT!r}",
            f'set "format": "{SCENARIO_FORMAT}"',
        )
    version = required("version")
    if type(version) is not int or version != SCENARIO_FORMAT_VERSION:
        raise ScenarioFault(
            "version_unsupported",
            "/version",
            version_message(SCENARIO_FORMAT, version),
            version_fix(SCENARIO_FORMAT),
        )


def pointer_steps(pointer: str) -> list[str]:
    """The reference tokens of a JSON pointer (RFC 6901)."""
    try:
        return tokens(pointer)
    except PointerError as error:
        if error.problem == "start":
            raise ValueError(
                "a JSON pointer (RFC 6901) is empty or starts with /"
            ) from None
        raise ValueError(
            "in a JSON pointer (RFC 6901) every ~ is followed by 0 (for ~) or 1 (for /)"
        ) from None


def lookup(value: JsonValue, steps: Sequence[str]) -> tuple[bool, JsonValue]:
    """Whether the pointer's steps name an existing member of `value`, and that member."""
    for step in steps:
        if isinstance(value, dict) and step in value:
            value = value[step]
        elif (
            isinstance(value, list)
            and step.isascii()
            and step.isdigit()
            and str(int(step)) == step
            and int(step) < len(value)
        ):
            value = value[int(step)]
        else:
            return False, None
    return True, value


def replace_at(value: JsonValue, steps: Sequence[str], leaf: JsonValue) -> JsonValue:
    """`value` with `leaf` at the member that the reference tokens `steps` name."""
    if not steps:
        return leaf
    step, rest = steps[0], steps[1:]
    if isinstance(value, list):
        copy = list(value)
        copy[int(step)] = replace_at(copy[int(step)], rest, leaf)
        return copy
    assert isinstance(value, dict)
    return {**value, step: replace_at(value[step], rest, leaf)}


@dataclass
class Budget:
    """The bytes of objects that a scenario may still hold."""

    left: int


@dataclass(frozen=True)
class ObjectBytes:
    pointer: str
    media_type: str
    data: bytes
    file: str | None = None
    """The path as written, for an object of the development form."""
    ref: dict[str, JsonValue] = field(default_factory=dict)


DEVELOPMENT_FIX = (
    "a request object names its file only in a development directory (or in a scenario"
    " file outside a package); packing the development directory (`awere component"
    f" pack DIR -o OUT`) puts the bytes into {OBJECTS_FILE} and the reference into the"
    " request"
)


def _file_parts(here: str, pointer: str, name: JsonValue) -> list[str]:
    if not isinstance(name, str) or not name:
        raise invalid(
            pointer,
            f"{here}: `file` is not a path",
            "give `file` as a path below the scenario's directory",
        )
    if "\0" in name:
        raise invalid(
            pointer, f"{here}: `file` {name!r} has a NUL character", "remove the NUL"
        )
    if name.startswith("/"):
        raise invalid(
            pointer,
            f"{here}: `file` {name!r} is an absolute path",
            "give a relative path, below the scenario's directory",
        )
    parts = name.split("/")
    if "" in parts or "." in parts or ".." in parts:
        raise invalid(
            pointer,
            f"{here}: `file` {name!r} is not a plain path below the scenario's "
            "directory (it has an empty part, `.` or `..`)",
            "write the path from the scenario's directory down, for example data/a.png",
        )
    return parts


def read_objects(
    index: int,
    request: Mapping[str, JsonValue],
    directory: Path,
    development: bool,
    budget: Budget,
) -> tuple[list[ObjectBytes], JsonValue]:
    """The `object_pointers` of one request, checked, with their bytes, and the request's value
    with a reference at each place (the development form puts it there)."""
    where = f"request {index}"
    base = f"/requests/{index}"
    member_name = "objects" if "objects" in request else "object_pointers"
    listed = request[member_name]
    if not isinstance(listed, list):
        raise invalid(
            f"{base}/{member_name}",
            f"{where}: `{member_name}` is not a list",
            "write `object_pointers` as a list of pointers to the objects in `value`",
        )
    value = request["value"]
    found: list[ObjectBytes] = []
    taken: list[str] = []
    forms: set[str] = set()
    for number, entry in enumerate(listed):
        here = f"{where}, object {number}"
        pointer = f"{base}/{member_name}/{number}"
        if isinstance(entry, str):
            at: JsonValue = entry
            forms.add("default")
        elif isinstance(entry, dict):
            at = entry.get("pointer")
            forms.add("development")
        else:
            raise invalid(
                pointer,
                f"{here} is neither a pointer nor an object with `pointer`, `file` and "
                "`media_type`",
                "list the JSON pointers of the objects in `value`, for example "
                '["/image"]',
            )
        if len(forms) > 1:
            raise invalid(
                pointer,
                f"{here}: the objects of one request are all pointers or all "
                "`{pointer, file, media_type}`, and this list has both",
                f"use one form; {DEVELOPMENT_FIX}",
            )
        if "development" in forms and not development:
            raise ScenarioFault(
                "scenario_needs_development",
                f"{pointer}/file",
                f"{here} names a file, and only the development form does that",
                DEVELOPMENT_FIX,
            )
        if isinstance(entry, dict) and set(entry) != {"pointer", "file", "media_type"}:
            raise invalid(
                pointer,
                f"{here} has the members at, file and media_type",
                "give exactly those three members, or list pointers",
            )
        if not isinstance(at, str):
            raise invalid(
                pointer,
                f"{here}: `pointer` is a JSON pointer written as text",
                'write the pointer as text, for example "/image"',
            )
        try:
            steps = pointer_steps(at)
        except ValueError as error:
            raise invalid(
                pointer,
                f"{here}: `pointer` {at!r}: {error}",
                "write a JSON pointer (RFC 6901)",
            ) from None
        exists, member = lookup(value, steps)
        if not exists:
            raise invalid(
                pointer,
                f"{here}: `pointer` {at!r} names no member of the request's `value`; the "
                "object stands in an existing member",
                "put the reference there"
                + (
                    ", or a null placeholder for the development form"
                    if development
                    else ""
                ),
            )
        if taken and at <= taken[-1]:
            raise invalid(
                pointer,
                f"{here}: `pointer` {at!r} is not after {taken[-1]!r}; the objects are "
                "sorted by `pointer` (by code point) without repeats",
                "sort the list by `pointer` and name each place once",
            )
        for earlier in taken:
            if earlier == "" or at.startswith(earlier + "/"):
                raise invalid(
                    pointer,
                    f"{here}: `pointer` {at!r} is inside the object at {earlier!r}, which "
                    "is a reference, whose members are not places for objects",
                    "name the outer place only",
                )
        taken.append(at)
        limit = min(MAX_OBJECT_BYTES, budget.left)
        if isinstance(entry, str):
            made = _default_object(here, pointer, directory, at, member, limit)
        else:
            if member is not None:
                raise invalid(
                    f"{base}/value{at}",
                    f"{here}: the member of `value` at {at!r} must be null, the "
                    "placeholder of an object that comes from a file",
                    "write null there",
                )
            made = _file_object(here, pointer, directory, entry, limit)
            value = replace_at(value, steps, made.ref)
        budget.left -= len(made.data)
        found.append(made)
    if forms == {"development"} and member_name != "objects":
        raise invalid(
            f"{base}/{member_name}",
            "object descriptions belong in objects",
            "use objects for development descriptions",
        )
    if forms == {"default"} and member_name != "object_pointers":
        raise invalid(
            f"{base}/{member_name}",
            "pointer lists belong in object_pointers",
            "use object_pointers for a list of pointers",
        )
    return found, value


def unavailable(here: str, pointer: str, why: str, fix: str) -> ScenarioFault:
    return ScenarioFault("scenario_object_unavailable", pointer, f"{here}: {why}", fix)


def _default_object(
    here: str, pointer: str, directory: Path, at: str, member: JsonValue, limit: int
) -> ObjectBytes:
    base = pointer.rsplit("/object_pointers/", 1)[0]
    ref = member
    if (
        not isinstance(ref, dict)
        or set(ref) != {"digest", "size", "media_type"}
        or not isinstance(ref["digest"], str)
        or not is_digest(ref["digest"])
        or not isinstance(ref["size"], int)
        or isinstance(ref["size"], bool)
        or ref["size"] < 0
        or not isinstance(ref["media_type"], str)
        or not ref["media_type"]
    ):
        raise invalid(
            f"{base}/value{at}",
            f"{here}: the member of `value` at {at!r} is not an object reference "
            "{digest, size, media_type} (S5 5.10.1)",
            "write the reference there: its digest as sha256:<64 hex digits>, its size "
            "in bytes and its media type; packing a development directory"
            " (`awere component pack`) writes it from a file",
        )
    digest, size = ref["digest"], ref["size"]
    where = f"{base}/value{at}"
    name = object_file(digest)
    if size > limit:
        raise unavailable(
            here,
            where,
            f"the reference says {size} bytes, over the {limit} that the scenario may "
            f"still hold (at most {MAX_OBJECT_BYTES} an object, {MAX_TOTAL_BYTES} in all)",
            "use smaller objects",
        )
    try:
        data = read_object(directory, name, limit)
    except UnsafeFile as error:
        raise unavailable(
            here,
            where,
            f"the bytes of {digest} cannot be read: {error}",
            f"put the bytes as the member {name} of {OBJECTS_FILE} beside the scenario"
            " file, a regular file with one link; packing a development directory"
            " (`awere component pack`) does it for a scenario that names files",
        ) from None
    if len(data) != size or sha256_text(data) != digest:
        raise unavailable(
            here,
            where,
            f"{OBJECTS_FILE} member {name} holds {len(data)} bytes with the digest "
            f"{sha256_text(data)}, not the {size} bytes of {digest} that the reference "
            "says",
            "replace the member with the right bytes, or correct the reference",
        )
    return ObjectBytes(at, cast(str, ref["media_type"]), data, None, dict(ref))


def _file_object(
    here: str, pointer: str, directory: Path, entry: Mapping[str, JsonValue], limit: int
) -> ObjectBytes:
    at, media_type = cast(str, entry["pointer"]), entry["media_type"]
    if not isinstance(media_type, str) or not media_type:
        raise invalid(
            f"{pointer}/media_type",
            f"{here}: `media_type` is not text",
            "give the object's media type, for example image/png",
        )
    parts = _file_parts(here, f"{pointer}/file", entry["file"])
    name = "/".join(parts)
    try:
        data = read_below(directory, parts, limit)
    except UnsafeFile as error:
        raise unavailable(
            here,
            f"{pointer}/file",
            f"`file` {name!r} cannot be read: {error}",
            "name a regular file with one link below the scenario's directory, "
            "reached through no link",
        ) from None
    ref: dict[str, JsonValue] = {
        "digest": sha256_text(data),
        "size": len(data),
        "media_type": media_type,
    }
    return ObjectBytes(at, media_type, data, name, ref)


def _read_development(path: Path) -> tuple[bytes, dict[str, JsonValue]]:
    try:
        with open_regular(path) as stream:
            data = stream.read()
    except OSError as error:
        raise ScenarioFault(
            "scenario_unreadable",
            None,
            f"the scenario {path} cannot be read: {error.strerror or error}",
            "make conformance.json a regular file",
        ) from None
    try:
        document = parse_json_bytes(data)
    except ValueError as error:
        raise ScenarioFault(
            "scenario_unreadable",
            "",
            f"the scenario {path} is not JSON: {error}",
            "write the scenario as one JSON object",
        ) from None
    if not isinstance(document, dict):
        raise ScenarioFault(
            "scenario_unreadable",
            "",
            f"the scenario {path} is not a JSON object",
            "write the scenario as one JSON object",
        )
    return data, document


def development_scenario(path: Path) -> tuple[bytes, dict[str, bytes]]:
    """The scenario file `path` of a development directory as packing writes it into
    the package, and the members of the package's `conformance-objects.tar` by name.

    A scenario whose requests name no file is written unchanged. Otherwise each request
    object that names a file gets its reference in the request's `value` and its
    pointer in `object_pointers`, and the scenario is written again as canonical JSON
    (awere-json-1, S1); the bytes become the member `sha256-<hex>`.

    Raises:
        ScenarioFault: the scenario cannot be read, names a `package` or a `run_spec`
            (it is not in package form), has an object that is not a file below
            `conformance-objects/`, or an object that cannot be read.
    """
    data, document = _read_development(path)
    check_head(document)
    for member in ("package", "run_spec"):
        if member in document:
            raise invalid(
                f"/{member}",
                f"the scenario of a component names `{member}`: it exercises the"
                " component it belongs to, so it is in the package form",
                f"remove `{member}`; a scenario that names a package or a run spec is"
                " a file of its own, outside the component: check it with `awere"
                " component check SCENARIO`",
            )
    requests = document.get("requests")
    if not isinstance(requests, list):
        return data, {}
    directory = path.parent
    budget = Budget(MAX_TOTAL_BYTES)
    objects: dict[str, bytes] = {}
    rewritten = list(requests)
    changed = False
    for index, request in enumerate(requests):
        if not isinstance(request, dict):
            continue  # the check refuses it with its reason
        if "object_pointers" in request:
            raise invalid(
                f"/requests/{index}/object_pointers",
                f"request {index} lists object pointers, but in a development"
                " directory a request object names its file",
                "write `objects` as [{pointer, file, media_type}], each file below"
                f" {OBJECTS_DIRECTORY}/, and null at the object's place in `value`",
            )
        listed = request.get("objects")
        if listed is None:
            continue
        for number, entry in enumerate(listed if isinstance(listed, list) else []):
            named = entry.get("file") if isinstance(entry, dict) else None
            if isinstance(named, str) and is_dot_entry(named):
                raise invalid(
                    f"/requests/{index}/objects/{number}/file",
                    f"request {index}, object {number}: `file` {named!r} names an entry"
                    " whose name starts with '.', which a development directory"
                    " ignores and packing leaves out",
                    "rename the file or its directory so that no name starts with '.'",
                )
            if isinstance(named, str) and not named.startswith(OBJECTS_DIRECTORY + "/"):
                raise invalid(
                    f"/requests/{index}/objects/{number}/file",
                    f"request {index}, object {number}: `file` {named!r} is not below"
                    f" {OBJECTS_DIRECTORY}/",
                    f"put the file below {OBJECTS_DIRECTORY}/ in the development"
                    " directory and name it from there, for example"
                    f" {OBJECTS_DIRECTORY}/image.png",
                )
        if "value" not in request:
            raise invalid(
                f"/requests/{index}",
                f"request {index} has no `value`",
                "give the request its `value`, with null where an object goes",
            )
        found, value = read_objects(index, request, directory, True, budget)
        for item in found:
            objects[object_file(sha256_text(item.data))] = item.data
        rewritten[index] = {
            **{key: item for key, item in request.items() if key != "objects"},
            "value": value,
            "object_pointers": [item.pointer for item in found],
        }
        changed = True
    if not changed:
        return data, {}
    return canonical_json_bytes({**document, "requests": rewritten}), objects

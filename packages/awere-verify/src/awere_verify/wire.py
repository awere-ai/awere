"""Document shapes and ZIP checks used for the S7A experiment reader."""

import json
import re
from contextvars import ContextVar
from functools import cache
from importlib.resources import files

from . import canonical, records

MAX_BYTES = 8 << 30
max_decoded_bytes = ContextVar("max_decoded_bytes", default=MAX_BYTES)

DIRECTORY = files(__package__)
SCHEMA_VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
_RELEASE_NUMBER = r"(?:0|[1-9][0-9]*)"
_PRERELEASE = rf"(?:{_RELEASE_NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
RELEASE_VERSION = rf"{_RELEASE_NUMBER}\.{_RELEASE_NUMBER}\.{_RELEASE_NUMBER}(?:-{_PRERELEASE}(?:\.{_PRERELEASE})*)?"
NAME = r"[A-Za-z][A-Za-z0-9_-]*"
DATA_NAME = r"[a-z][a-z0-9-]*"
COMPONENT_NAME = rf"[a-z0-9]+(?:[.-][a-z0-9]+)*\.{DATA_NAME}"


class Invalid(ValueError):
    """A failed check on a supported document or a member of its inventory."""


class EngineeringRefusal(Exception):
    """Verification requires an unavailable resource or capability."""


class TooLarge(EngineeringRefusal):
    """A reader limit, distinct from a validity verdict."""


def size_refusal(what):
    return TooLarge(
        f"export_too_large: {what} exceed {max_decoded_bytes.get()} bytes; raise the limit with `--max-size BYTES` for trusted input"
    )


def as_dict(value):
    """Read a possibly malformed map defensively."""
    return value if type(value) is dict else {}


def require(condition, message):
    """Refuse a failed validity check."""
    if not condition:
        raise Invalid(message)


def matches(pattern, value):
    """A text matching the whole spelling."""
    return type(value) is str and re.fullmatch(pattern, value) is not None


def component_name_ok(value):
    """An installed component name in a project namespace."""
    return matches(COMPONENT_NAME, value) and value.partition(".")[0] != "awere"


def credential_identities(identities, label):
    """Check credential keys and scope values in run specs and locks."""
    for name, identity in identities.items():
        token = name.replace("~", "~0").replace("/", "~1")
        where = f"{label}/credential_identities/{token}"
        require(matches(DATA_NAME, name), f"{where}: invalid id")
        if "scope" in identity:
            scope = identity["scope"]
            require(
                type(scope) in (str, dict) and bool(scope),
                f"{where}/scope: invalid scope",
            )


def form_check(form, value, label):
    if detail := records.form_problem(form, value):
        raise Invalid(f"{label}: {detail}")


def ordered(items, label):
    require(
        all(a < b for a, b in zip(items, items[1:])),
        f"{label}: rows are not in ascending order without repeats",
    )


def path_ok(path):
    """The flat data-tree path encoding. ZIP paths also forbid backslashes."""
    return "\0" not in path and all(p not in ("", ".", "..") for p in path.split("/"))


def digest_name(digest):
    """The filename spelling of a digest."""
    return "sha256-" + digest[7:]


def decode(data, label, *, strictly=True):
    """Decode a document and give the member name on failure."""
    try:
        return (canonical.decode_canonical if strictly else canonical.decode)(data)
    except canonical.DecodeError as error:
        raise Invalid(f"{label}: {error}") from None


@cache
def schema_catalog():
    """The canonical identities of the published built-in schema documents."""
    return json.loads((DIRECTORY / "schema_catalog.json").read_bytes())


UNKNOWN_BUILTIN = "not checked: a built-in this verifier does not know"


def unknown_builtin(key):
    """Whether a locked schema is in the built-in namespace but absent from the catalog."""
    return key.startswith("awere.") and key not in schema_catalog()


@cache
def _document_forms():
    return json.loads((DIRECTORY / "document_forms.json").read_bytes())


SCALARS = {
    "any": (),
    "bool": (bool,),
    "string": (str,),
    "int": (int,),
    "number": (int, float),
    "float": (float,),
}
_VALUE_TYPES = (
    SCALARS
    | {"enum": (str,)}
    | dict.fromkeys(("struct", "union", "map"), (dict,))
    | dict.fromkeys(("list", "set"), (list,))
)


def value_bounds(node, value, pointer):
    """Validate a schema node against its portable value."""
    minimum, maximum = node.get("min"), node.get("max")
    if (minimum is not None and value < minimum) or (
        maximum is not None and value > maximum
    ):
        raise Invalid(f"invalid at {pointer or '/'}")
    length_min, length_max = node.get("min_length"), node.get("max_length")
    if (length_min is not None and len(value) < length_min) or (
        length_max is not None and len(value) > length_max
    ):
        raise Invalid(f"invalid at {pointer or '/'}")


def _fields(fields, value, types, pointer):
    required = {name for name, rule in fields.items() if not rule.get("optional")}
    if extra := sorted(value.keys() - fields.keys()):
        raise Invalid(f"unknown member at {pointer}/{extra[0]}")
    if absent := sorted(required - value.keys()):
        raise Invalid(f"missing member at {pointer}/{absent[0]}")
    for name, item in value.items():
        _shape(fields[name], item, types, f"{pointer}/{name}")


def _shape(node, value, types, pointer=""):
    kind = node["type"]
    if value is None and node.get("nullable"):
        return
    if kind in types:
        return _shape(types[kind], value, types, pointer)
    if kind == "any":
        return
    expect = f"invalid at {pointer or '/'}"
    require(type(value) in _VALUE_TYPES[kind], expect)
    value_bounds(node, value, pointer)
    if kind == "struct":
        _fields(node["fields"], value, types, pointer)
    elif kind == "union":
        tag = node["by"]
        variant = value.get(tag)
        require(
            type(variant) is str and variant in node["variants"],
            f"invalid at {pointer}/{tag}",
        )
        _fields(
            node.get("common", {}) | node["variants"][variant]["fields"],
            {k: v for k, v in value.items() if k != tag},
            types,
            pointer,
        )
    elif kind == "map":
        for key, item in value.items():
            _shape(node["of"], item, types, f"{pointer}/{key}")
    elif kind in ("list", "set"):
        if kind == "set":
            require(len({canonical.encode(v) for v in value}) == len(value), expect)
        for index, item in enumerate(value):
            _shape(node["of"], item, types, f"{pointer}/{index}")
    elif kind == "enum":
        require(value in node["values"], expect)
    elif kind == "string" and "pattern" in node:
        require(matches(node["pattern"], value), expect)


def validate_document(form, value, label, *, root=None):
    """Check a published document shape with labeled JSON pointers."""
    schema = _document_forms()[form]
    try:
        _shape({"type": root} if root else schema["root"], value, schema["types"])
    except Invalid as error:
        raise Invalid(f"{label}: {error}") from None

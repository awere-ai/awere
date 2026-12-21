"""The deliberate copies of shared code in `awere` and `awere_sdk` do not drift.

`awere` depends on no SDK and the SDK on no `awere`, so the host protocol, the schema
runtime, canonical JSON, versions, durations, refusals, the bootstrap reader and the
generated protocol bindings exist twice. Each pair is compared after normalising what
may differ without changing behaviour: imports, docstrings (they may name the SDK on
one side only) and formatting. A pair is either identical or listed in `_DIFFERENCES`
with the digest of its normalised difference and the reason it differs; any other change
on either side fails the test, so a change made to one copy is made to the other or the
difference is reviewed and recorded here.

Print the differences with `uv run python -m tests.unit.test_shared_copies`.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[2]
_FRAMEWORK = _ROOT / "src" / "awere"
_SDK = _ROOT / "packages" / "awere-sdk" / "src" / "awere_sdk"

_DIRECTORIES = (
    ("base/protocol", "_protocol"),
    ("base/schema", "_lang"),
)
_FILES = (
    ("base/generated/host_protocol_1.py", "_wire/host_protocol_1.py"),
    ("base/launch/bootstrap.py", "_launch/bootstrap.py"),
    ("base/refusal.py", "_refusal.py"),
    ("base/duration.py", "_duration.py"),
    ("base/canonical.py", "canonical.py"),
    ("base/versions.py", "_versions.py"),
    ("cli/_colour.py", "_authoring/_colour.py"),
    ("cli/_arguments.py", "_authoring/_arguments.py"),
    ("cli/completion.py", "_authoring/completion.py"),
    ("tests/support/bindings.py", "_authoring/wire_generate.py"),
)

_UNPAIRED = {
    # Modules that exist on one side only, with the reason they have no copy.
    "base/schema/compat.py": "schema compatibility is the framework's (planning and schema checks)",
    "_lang/wire.py": "the SDK's runtime for its generated wire classes",
    "_protocol/filestore.py": "the SDK host keeps objects as files; the framework stores them in its store",
}

_DIFFERENCES: dict[str, tuple[str, str]] = {
    "tests/support/bindings.py": (
        "fbccbdb4ac3d593d",
        "the SDK generates its typed wire forms, including JsonValue; the framework "
        "generator also emits schema and fixture bindings",
    ),
    "base/protocol/host.py": (
        "190499ef6599e6d8",
        "two refusal texts name `sdk.Object` and the Python SDK's state entries, and the SDK's "
        "copy casts `component_diagnosis`, `record`, a view's data and a snapshot entry's value to "
        "`JsonValue`, which its wire classes require (the framework's type them `object`)",
    ),
    "base/protocol/objects.py": (
        "4d62dadc9cd69146",
        "the framework's copy casts an output value (typed `object` in its wire classes) to "
        "`JsonValue` for `find_objects`; the SDK's wire classes already type it",
    ),
    "base/schema/bindings.py": (
        "4a07a4d11686e036",
        "one TypeError message says `ObjectLike` or `sdk.Object` in the SDK",
    ),
    "base/generated/host_protocol_1.py": (
        "6e62be3b325d5664",
        "the free members (`record`, `config`, `value`, `component_diagnosis`) are typed "
        "`object` in the framework's bindings and `JsonValue` in the SDK's, whose runtime "
        "defines it; the two generators are `tests.support.bindings` and "
        "`awere_sdk._authoring.wire_generate`",
    ),
    "base/canonical.py": (
        "a16d7d8d0a6485e8",
        "the framework builds its strict `json.JSONDecoder` once; the SDK calls `json.loads` "
        "with the hooks (the performance fix is not carried over)",
    ),
    "base/versions.py": (
        "627754f8ed089039",
        "The framework describes authored documents. The SDK describes its own state "
        "and how to produce it again.",
    ),
}


def _normalised(path: Path) -> ast.Module:
    """The module without imports and string statements."""
    tree = ast.parse(path.read_text(encoding="utf-8"))

    def clean(body: list[ast.stmt]) -> list[ast.stmt]:
        kept: list[ast.stmt] = []
        for node in body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                continue
            for field in ("body", "orelse", "finalbody"):
                inner = getattr(node, field, None)
                if isinstance(inner, list) and inner and isinstance(inner[0], ast.stmt):
                    setattr(node, field, clean(inner) or [ast.Pass()])
            for handler in getattr(node, "handlers", []):
                handler.body = clean(handler.body) or [ast.Pass()]
            kept.append(node)
        return kept

    tree.body = clean(tree.body)
    return tree


def _structure(value: object) -> object:
    if isinstance(value, ast.AST):
        return [
            type(value).__name__,
            {
                name: _structure(field)
                for name, field in ast.iter_fields(value)
                if field is not None
            },
        ]
    if isinstance(value, list):
        return [_structure(item) for item in value]
    return ascii(value)


def _difference(framework: str, sdk: str, *, display: bool = False) -> list[str]:
    path = (_ROOT if framework.startswith("tests/") else _FRAMEWORK) / framework
    if framework in ("cli/_arguments.py", "cli/_colour.py", "cli/completion.py"):
        assert path.read_bytes() == (_SDK / sdk).read_bytes()

    def normalized_lines(source: Path) -> list[str]:
        tree = _normalised(source)
        if display:
            return ast.unparse(tree).splitlines()
        # Unparse changes across Python builds, including quote selection for
        # f-strings with strings inside replacement expressions.
        return [json.dumps(_structure(node), sort_keys=True) for node in tree.body]

    lines = difflib.unified_diff(
        normalized_lines(path),
        normalized_lines(_SDK / sdk),
        lineterm="",
        n=0,
    )
    return [
        line
        for line in lines
        if line[:1] in "+-" and not line.startswith(("+++", "---"))
    ]


def _digest(difference: list[str]) -> str:
    return hashlib.sha256("\n".join(difference).encode()).hexdigest()[:16]


def _pairs() -> list[tuple[str, str]]:
    pairs = [
        (f"{framework}/{path.name}", f"{sdk}/{path.name}")
        for framework, sdk in _DIRECTORIES
        for path in sorted((_SDK / sdk).glob("*.py"))
        if path.name != "__init__.py" and (_FRAMEWORK / framework / path.name).exists()
    ]
    return pairs + list(_FILES)


@pytest.mark.parametrize(("framework", "sdk"), _pairs())
def test_a_copy_is_identical_or_differs_as_recorded(framework: str, sdk: str) -> None:
    difference = _difference(framework, sdk)
    if framework not in _DIFFERENCES:
        assert difference == [], (
            f"{framework} and {sdk} must stay the same code: apply the change to both "
            "copies, or record the difference and its reason in _DIFFERENCES"
        )
        return
    digest, reason = _DIFFERENCES[framework]
    assert reason
    assert _digest(difference) == digest, (
        f"the difference between {framework} and {sdk} changed (digest "
        f"{_digest(difference)}); recorded reason: {reason}\n"
        + "\n".join(_difference(framework, sdk, display=True))
    )


def test_every_difference_belongs_to_a_pair_that_differs() -> None:
    assert set(_DIFFERENCES) <= {framework for framework, _ in _pairs()}
    for framework, sdk in _pairs():
        assert (framework in _DIFFERENCES) == bool(_difference(framework, sdk)), (
            framework
        )


def test_unpaired_modules_are_exactly_the_recorded_ones() -> None:
    paired = {path for pair in _pairs() for path in pair}
    present = {
        str(path.relative_to(base))
        for base, directories in (
            (_FRAMEWORK, [d for d, _ in _DIRECTORIES]),
            (_SDK, [d for _, d in _DIRECTORIES]),
        )
        for directory in directories
        for path in (base / directory).glob("*.py")
        if path.name != "__init__.py"
    }
    assert present - paired == set(_UNPAIRED)


def test_recent_is_one_value() -> None:
    from awere_sdk._protocol import objects as sdk

    from awere.base.protocol import objects as framework

    assert framework.RECENT == sdk.RECENT


def main() -> None:
    for framework, sdk in _pairs():
        difference = _difference(framework, sdk)
        print(
            f"{framework} <-> {sdk}: {len(difference)} lines, digest {_digest(difference)}"
        )
        print("\n".join(_difference(framework, sdk, display=True)))


if __name__ == "__main__":
    main()

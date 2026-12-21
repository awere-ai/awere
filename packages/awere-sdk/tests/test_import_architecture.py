"""`awere_sdk` is self-contained: no `awere`, no third-party code, an acyclic layered
graph, and a bundled runtime without the authoring tools."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

_SOURCE_ROOT = Path(__file__).parents[1] / "src"
_PACKAGE_ROOT = _SOURCE_ROOT / "awere_sdk"

_UNIT_DEPENDENCIES: dict[str, set[str]] = {
    "_authoring": {
        "_component",
        "_declarations",
        "_errors",
        "_lang",
        "_manifest",
        "_refusal",
        "_runs.cli_1",
        "_scenario",
        "_schemas",
        "_version",
        "_versions",
        "awere_sdk",
        "canonical",
    },
    "_blobs": {"_errors", "_protocol", "_wire", "_state"},
    "_capture": {
        "_blobs",
        "_errors",
        "_plan",
        "_protocol",
        "_state",
        "_tasks",
        "_values",
        "_versions",
        "_wire",
        "canonical",
    },
    "_component": {
        "_declarations",
        "_errors",
        "_network",
        "_schemas",
        "_values",
        "canonical",
    },
    "_declarations": {"_errors", "_schemas", "canonical"},
    "_duration": set(),
    "_engine": {
        "_blobs",
        "_capture",
        "_component",
        "_declarations",
        "_duration",
        "_errors",
        "_lang",
        "_manifest",
        "_network",
        "_plan",
        "_protocol",
        "_wire",
        "_schemas",
        "_state",
        "_tasks",
        "_values",
        "_versions",
        "canonical",
    },
    "_errors": {"canonical"},
    "_handler": {"_engine", "_errors", "_protocol", "_wire"},
    "_lang": {"_versions", "canonical"},
    "_launch": {"_versions", "canonical"},
    "_loop": {"_errors"},
    "_network": {"_errors", "canonical"},
    "_transports": {"_component", "_errors", "_network"},
    "_load": {
        "_component",
        "_errors",
        "_launch",
        "_manifest",
        "awere_sdk",
        "canonical",
    },
    "_manifest": {
        "_component",
        "_declarations",
        "_duration",
        "_errors",
        "_network",
        "_protocol",
        "_wire",
        "canonical",
    },
    "_plan": set(),
    "_probe_schemas": {"awere_sdk"},
    "_protocol": {"_lang", "_refusal", "_wire", "_versions", "canonical"},
    "_refusal": {"canonical"},
    "_scenario": {
        "_component",
        "_declarations",
        "_duration",
        "_errors",
        "_schemas",
        "_values",
        "canonical",
    },
    "_runs": {"_authoring", "_refusal", "_runs.cli_1", "_versions", "canonical"},
    "_runs.cli_1": {"_lang"},
    "_schemas": {"_errors", "_lang", "_values", "canonical"},
    "_state": {"_errors", "_values", "canonical"},
    "_tasks": {
        "_blobs",
        "_component",
        "_declarations",
        "_duration",
        "_errors",
        "_loop",
        "_network",
        "_plan",
        "_wire",
        "_schemas",
        "_state",
        "_values",
        "canonical",
    },
    "_values": {"_duration", "_errors", "canonical"},
    "_version": set(),
    "_versions": {"_version"},
    "_wire": {"_lang"},
    "awere_sdk": {
        "_component",
        "_errors",
        "_network",
        "_scenario",
        "_schemas",
        "_transports",
        "_values",
        "_version",
        "canonical",
    },
    "canonical": set(),
    "host": {
        "_engine",
        "_handler",
        "_launch",
        "_load",
        "_manifest",
        "_protocol",
        "_wire",
        "_version",
    },
    "dynamic_instances": {"awere_sdk"},
    "probe": {
        "_engine",
        "_plan",
        "_probe_schemas",
        "_schemas",
        "awere_sdk",
        "canonical",
    },
    "runs": {"_authoring", "_refusal", "_runs", "_runs.cli_1"},
    "_testing_directories": {"_blobs", "_errors", "_protocol"},
    "testing": {
        "_testing_directories",
        "_authoring",
        "_component",
        "_declarations",
        "_duration",
        "_engine",
        "_errors",
        "_network",
        "_protocol",
        "_runs",
        "_runs.cli_1",
        "_schemas",
        "_wire",
        "_tasks",
        "_values",
        "canonical",
    },
}
_LANG_EDGES = {
    ("awere_sdk._lang.bindings", "awere_sdk._lang.model"),
    ("awere_sdk._lang.bindings", "awere_sdk._lang.validate"),
    ("awere_sdk._lang.document", "awere_sdk._lang.iregexp"),
    ("awere_sdk._lang.document", "awere_sdk._lang.model"),
    ("awere_sdk._lang.document", "awere_sdk._lang.validate"),
    ("awere_sdk._lang.validate", "awere_sdk._lang.iregexp"),
    ("awere_sdk._lang.validate", "awere_sdk._lang.model"),
    ("awere_sdk._lang.wire", "awere_sdk._lang.bindings"),
    ("awere_sdk._lang.wire", "awere_sdk._lang.document"),
}
_SCHEMAS_EDGES = {
    ("awere_sdk._schemas", "awere_sdk._schemas.conversion"),
    ("awere_sdk._schemas", "awere_sdk._schemas.declarations"),
    ("awere_sdk._schemas", "awere_sdk._schemas.metadata"),
    ("awere_sdk._schemas.conversion", "awere_sdk._schemas.metadata"),
    ("awere_sdk._schemas.declarations", "awere_sdk._schemas.conversion"),
    ("awere_sdk._schemas.declarations", "awere_sdk._schemas.export"),
    ("awere_sdk._schemas.declarations", "awere_sdk._schemas.metadata"),
    ("awere_sdk._schemas.export", "awere_sdk._schemas.conversion"),
    ("awere_sdk._schemas.export", "awere_sdk._schemas.metadata"),
}
_PROTOCOL_EDGES = {
    ("awere_sdk._protocol.codec", "awere_sdk._protocol.catalogue"),
    ("awere_sdk._protocol.codec", "awere_sdk._protocol.errors"),
    ("awere_sdk._protocol.codec", "awere_sdk._protocol.objects"),
    ("awere_sdk._protocol.connection", "awere_sdk._protocol.codec"),
    ("awere_sdk._protocol.connection", "awere_sdk._protocol.constants"),
    ("awere_sdk._protocol.connection", "awere_sdk._protocol.errors"),
    ("awere_sdk._protocol.connection", "awere_sdk._protocol.framing"),
    ("awere_sdk._protocol.connection", "awere_sdk._protocol.objects"),
    ("awere_sdk._protocol.filestore", "awere_sdk._protocol.objects"),
    ("awere_sdk._protocol.framing", "awere_sdk._protocol.errors"),
    ("awere_sdk._protocol.handshake", "awere_sdk._protocol.constants"),
    ("awere_sdk._protocol.handshake", "awere_sdk._protocol.errors"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.codec"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.connection"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.constants"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.errors"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.framing"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.handshake"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.objects"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.redaction"),
    ("awere_sdk._protocol.host", "awere_sdk._protocol.snapshot"),
    ("awere_sdk._protocol.objects", "awere_sdk._protocol.errors"),
    ("awere_sdk._protocol.snapshot", "awere_sdk._protocol.errors"),
}


def _modules() -> dict[str, Path]:
    result: dict[str, Path] = {}
    examples = _PACKAGE_ROOT / "_authoring" / "examples"
    for path in sorted(_PACKAGE_ROOT.rglob("*.py")):
        if path.is_relative_to(examples):
            continue  # source data copied by awere-sdk example
        parts = path.relative_to(_SOURCE_ROOT).with_suffix("").parts
        result[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path
    return result


def _imports(tree: ast.Module, *, load_time: bool) -> list[ast.Import | ast.ImportFrom]:
    """The import statements of a module; load time leaves out functions and TYPE_CHECKING."""
    if not load_time:
        return [
            n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
        ]
    found: list[ast.Import | ast.ImportFrom] = []

    def visit(statements: list[ast.stmt]) -> None:
        for statement in statements:
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                found.append(statement)
            elif isinstance(statement, ast.If):
                test = statement.test
                if not (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING"):
                    visit(statement.body)
                visit(statement.orelse)
            elif isinstance(statement, ast.Try):
                visit(statement.body)
                for handler in statement.handlers:
                    visit(handler.body)
                visit(statement.orelse)
                visit(statement.finalbody)

    visit(tree.body)
    return found


def _graph(*, load_time: bool) -> dict[str, set[str]]:
    modules = _modules()
    graph: dict[str, set[str]] = {name: set() for name in modules}
    for owner, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for statement in _imports(tree, load_time=load_time):
            if isinstance(statement, ast.Import):
                targets = [alias.name for alias in statement.names]
            else:
                assert statement.level == 0, f"{owner}: relative import"
                module = statement.module or ""
                targets = [module] + [
                    f"{module}.{alias.name}"
                    for alias in statement.names
                    if f"{module}.{alias.name}" in modules
                ]
            for target in targets:
                while target and target not in modules:
                    target = target.rpartition(".")[0]
                if target and target != owner:
                    graph[owner].add(target)
    return graph


def _cyclic(graph: dict[str, set[str]]) -> list[str]:
    """The modules that lie on an import cycle."""
    on_cycle: list[str] = []
    for start in graph:
        seen: set[str] = set()
        stack = list(graph[start])
        while stack:
            node = stack.pop()
            if node == start:
                on_cycle.append(start)
                break
            if node not in seen:
                seen.add(node)
                stack.extend(graph.get(node, ()))
    return on_cycle


def _unit(module: str) -> str:
    if module == "awere_sdk._runs.cli_1":
        return "_runs.cli_1"
    parts = module.split(".")
    return parts[1] if len(parts) > 1 else parts[0]


def test_awere_sdk_never_imports_awere() -> None:
    """The SDK depends on no framework code: it keeps its own
    implementation of the spec, and its authoring tools run the `awere` command."""
    violations: list[str] = []
    for owner, path in _modules().items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for statement in _imports(tree, load_time=False):
            names = (
                [alias.name for alias in statement.names]
                if isinstance(statement, ast.Import)
                else [statement.module or ""]
            )
            for name in names:
                if name == "awere" or name.startswith("awere."):
                    violations.append(f"{owner}:{statement.lineno}: {name}")
    assert violations == []


def test_awere_sdk_imports_only_the_standard_library() -> None:
    """The distribution has no dependencies."""
    outside: set[str] = set()
    for path in _modules().values():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for statement in _imports(tree, load_time=False):
            names = (
                [alias.name for alias in statement.names]
                if isinstance(statement, ast.Import)
                else [statement.module or ""]
            )
            for name in names:
                top = name.partition(".")[0]
                if top != "awere_sdk" and top not in sys.stdlib_module_names:
                    outside.add(name)
    # `TypeForm` (PEP 747) of `sdk.alias`, imported only under TYPE_CHECKING;
    # `annotationlib` is the standard library's from Python 3.14, imported only there.
    newer = {"annotationlib"} - set(sys.stdlib_module_names)
    assert outside <= {"typing_extensions", *newer}


def test_the_public_modules_import_with_awere_blocked() -> None:
    """The component API, the host, the driver, the probe and the
    authoring command run without `awere` importable."""
    program = (
        "import sys; sys.modules['awere'] = None; "
        "import awere_sdk, awere_sdk.host, awere_sdk.testing; "
        "import awere_sdk.probe, awere_sdk.dynamic_instances, awere_sdk._authoring.cli; "
        "import awere_sdk.runs; "
        "assert callable(awere_sdk.Component) and callable(awere_sdk.schema); "
        "assert not [n for n in sys.modules if n.startswith('awere.')]"
    )
    completed = subprocess.run(
        (sys.executable, "-B", "-P", "-c", program),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("load_time", [True, False])
def test_module_graph_is_acyclic(load_time: bool) -> None:
    assert _cyclic(_graph(load_time=load_time)) == []


def test_unit_edges_follow_the_intended_direction() -> None:
    forbidden = {
        (owner, target)
        for owner, targets in _graph(load_time=False).items()
        for target in targets
        if _unit(owner) != _unit(target)
        and _unit(target) not in _UNIT_DEPENDENCIES.get(_unit(owner), set())
    }
    assert not forbidden, sorted(forbidden)


def test_the_author_facing_modules_stay_light() -> None:
    """`import awere_sdk` loads the schema classes and the component API, not the
    protocol, the engine or the authoring tools."""
    program = (
        "import sys, awere_sdk; "
        "heavy = [n for n in sys.modules if n.startswith(('awere_sdk._protocol', "
        "'awere_sdk._engine', 'awere_sdk._authoring', 'awere_sdk._blobs', "
        "'awere_sdk._wire.'))]; "
        "assert not heavy, heavy"
    )
    completed = subprocess.run(
        (sys.executable, "-B", "-P", "-c", program), capture_output=True, text=True
    )
    assert completed.returncode == 0, completed.stderr
    graph = _graph(load_time=False)
    assert graph["awere_sdk._plan"] == set()
    assert {
        owner for owner, targets in graph.items() if "awere_sdk.host" in targets
    } == set()


def _is_tooling(module: str) -> bool:
    return module == "awere_sdk.runs" or module.startswith(
        ("awere_sdk._authoring", "awere_sdk._runs")
    )


def test_the_bundled_runtime_never_imports_the_caller_tooling() -> None:
    """Pack copies the SDK into the bundle without `_authoring` and
    without the run layer. The test helpers of `awere_sdk.testing` reach them only
    inside functions, so the bundled `testing` still imports."""
    users = {
        owner
        for owner, targets in _graph(load_time=True).items()
        if not _is_tooling(owner) and any(_is_tooling(t) for t in targets)
    }
    assert users == set()
    anywhere = {
        owner
        for owner, targets in _graph(load_time=False).items()
        if not _is_tooling(owner) and any(_is_tooling(t) for t in targets)
    }
    assert anywhere <= {"awere_sdk.testing"}


def test_language_package_respects_its_dependency_boundaries() -> None:
    graph = _graph(load_time=False)
    inside = {
        owner: {t for t in targets if t.startswith("awere_sdk._lang")}
        for owner, targets in graph.items()
        if owner.startswith("awere_sdk._lang")
    }
    assert {(o, t) for o, targets in inside.items() for t in targets} <= _LANG_EDGES
    for owner in inside:
        outside = graph[owner] - inside[owner]
        assert outside <= {"awere_sdk.canonical", "awere_sdk._versions"}, owner


def test_schema_dependencies_follow_the_intended_direction() -> None:
    """Metadata, then conversion, then export, then what an author writes."""
    graph = _graph(load_time=False)
    edges = {
        (owner, target)
        for owner, targets in graph.items()
        if owner.startswith("awere_sdk._schemas")
        for target in targets
        if target.startswith("awere_sdk._schemas")
    }
    assert edges <= _SCHEMAS_EDGES


def test_generated_wire_bindings_import_their_runtime_only() -> None:
    graph = _graph(load_time=False)
    assert graph["awere_sdk._wire.host_protocol_1"] <= {"awere_sdk._lang.wire"}
    for name in (
        "awere_sdk.dynamic_instances",
        "awere_sdk._probe_schemas",
    ):
        assert graph[name] <= {"awere_sdk"}


def test_protocol_package_respects_its_dependency_boundaries() -> None:
    graph = _graph(load_time=False)
    package = "awere_sdk._protocol."
    inside = {
        owner: {t for t in targets if t.startswith(package)}
        for owner, targets in graph.items()
        if owner.startswith(package)
    }
    assert {(o, t) for o, targets in inside.items() for t in targets} <= _PROTOCOL_EDGES
    allowed = {"awere_sdk.canonical", "awere_sdk._refusal", "awere_sdk._versions"}
    for owner in inside:
        outside = graph[owner] - inside[owner]
        assert all(
            t in allowed or t.startswith(("awere_sdk._wire", "awere_sdk._lang"))
            for t in outside
        ), (owner, outside)


def test_only_the_protocol_and_its_users_import_the_generated_bindings() -> None:
    users = {
        owner
        for owner, targets in _graph(load_time=False).items()
        if "awere_sdk._wire.host_protocol_1" in targets
        and not owner.startswith(("awere_sdk._protocol.", "awere_sdk._wire."))
    }
    assert users <= {
        "awere_sdk._blobs",
        "awere_sdk._capture",
        "awere_sdk._engine",
        "awere_sdk._handler",
        "awere_sdk._manifest",
        "awere_sdk._tasks",
        "awere_sdk.host",
        "awere_sdk.testing",
    }


def test_a_bundle_without_the_caller_tooling_imports_the_runtime(
    tmp_path: Path,
) -> None:
    """The bundle's copy of the SDK has neither `_authoring` nor the run layer, and its
    runtime, `awere_sdk.testing` included, still imports."""
    import shutil

    shutil.copytree(
        _PACKAGE_ROOT,
        tmp_path / "awere_sdk",
        ignore=shutil.ignore_patterns("__pycache__", "_authoring", "_runs", "runs.py"),
    )
    program = (
        "import awere_sdk, awere_sdk.host, awere_sdk.testing, awere_sdk.probe; "
        "import awere_sdk.testing as t; "
        "assert callable(t.pack) and callable(t.assert_succeeded)"
    )
    completed = subprocess.run(
        (sys.executable, "-B", "-P", "-c", program),
        check=False,
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert completed.returncode == 0, completed.stderr

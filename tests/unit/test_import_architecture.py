"""Regression tests for focused, acyclic production imports."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

_SOURCE_ROOT = Path(__file__).parents[2] / "src"
_PACKAGE_ROOT = _SOURCE_ROOT / "awere"
_STORAGE_ROOT = _PACKAGE_ROOT / "storage"
_EXPORT_ROOT = _PACKAGE_ROOT / "export"
_EXPORT_LAYOUT = {
    "__init__.py",
    "completeness.py",
    "checkpoint_file.py",
    "construction.py",
    "container.py",
    "documents.py",
    "experiment_export.py",
    "entry_objects.py",
    "identify.py",
    "protection.py",
    "publication.py",
    "references.py",
    "roles.py",
    "run_export.py",
    "sealing.py",
    "verification.py",
    "views.py",
}
_EXPORT_EDGES = {
    ("awere.export.checkpoint_file", "awere.export.container"),
    ("awere.export.checkpoint_file", "awere.export.entry_objects"),
    ("awere.export.checkpoint_file", "awere.export.protection"),
    ("awere.export.checkpoint_file", "awere.export.publication"),
    ("awere.export.checkpoint_file", "awere.export.references"),
    ("awere.export.checkpoint_file", "awere.export.roles"),
    ("awere.export.checkpoint_file", "awere.export.run_export"),
    ("awere.export.checkpoint_file", "awere.export.sealing"),
    ("awere.export.completeness", "awere.export.container"),
    ("awere.export.completeness", "awere.export.run_export"),
    ("awere.export.completeness", "awere.export.sealing"),
    ("awere.export.construction", "awere.export.completeness"),
    ("awere.export.construction", "awere.export.container"),
    ("awere.export.construction", "awere.export.documents"),
    ("awere.export.construction", "awere.export.protection"),
    ("awere.export.construction", "awere.export.publication"),
    ("awere.export.construction", "awere.export.references"),
    ("awere.export.construction", "awere.export.roles"),
    ("awere.export.construction", "awere.export.run_export"),
    ("awere.export.construction", "awere.export.sealing"),
    ("awere.export.container", "awere.export.run_export"),
    ("awere.export.container", "awere.export.sealing"),
    ("awere.export.entry_objects", "awere.export.sealing"),
    ("awere.export.experiment_export", "awere.export.container"),
    ("awere.export.experiment_export", "awere.export.publication"),
    ("awere.export.identify", "awere.export.checkpoint_file"),
    ("awere.export.identify", "awere.export.container"),
    ("awere.export.identify", "awere.export.experiment_export"),
    ("awere.export.identify", "awere.export.run_export"),
    ("awere.export.identify", "awere.export.sealing"),
    ("awere.export.protection", "awere.export.sealing"),
    ("awere.export.publication", "awere.export.sealing"),
    ("awere.export.references", "awere.export.completeness"),
    ("awere.export.references", "awere.export.run_export"),
    ("awere.export.verification", "awere.export.completeness"),
    ("awere.export.verification", "awere.export.container"),
    ("awere.export.verification", "awere.export.documents"),
    ("awere.export.verification", "awere.export.entry_objects"),
    ("awere.export.verification", "awere.export.protection"),
    ("awere.export.verification", "awere.export.references"),
    ("awere.export.verification", "awere.export.roles"),
    ("awere.export.verification", "awere.export.run_export"),
    ("awere.export.verification", "awere.export.sealing"),
    ("awere.export.verification", "awere.export.views"),
    ("awere.export.construction", "awere.export.views"),
    ("awere.export.views", "awere.export.container"),
    ("awere.export.views", "awere.export.run_export"),
    ("awere.export.views", "awere.export.sealing"),
}
_TIME_ROOT = _PACKAGE_ROOT / "logical_time"
_TIME_LAYOUT = {"__init__.py", "position.py"}
_PROTOCOL_ROOT = _PACKAGE_ROOT / "protocol"
_PROTOCOL_LAYOUT = {
    "__init__.py",
    "evidence.py",
    "failures.py",
    "framework.py",
    "store_backend.py",
}
_PROTOCOL_EDGES = {
    ("awere.protocol.framework", "awere.protocol.evidence"),
    ("awere.protocol.framework", "awere.protocol.failures"),
}
_LOCK_ROOT = _PACKAGE_ROOT / "lock"
_LOCK_LAYOUT = {
    "__init__.py",
    "check_context.py",
    "component_checks.py",
    "graph.py",
    "lock.py",
    "network_checks.py",
    "package_checks.py",
    "planning.py",
    "resolver.py",
    "runspec.py",
    "tags.py",
}
_LOCK_EDGES = {
    ("awere.lock.check_context", "awere.lock.resolver"),
    ("awere.lock.check_context", "awere.lock.runspec"),
    ("awere.lock.component_checks", "awere.lock.check_context"),
    ("awere.lock.component_checks", "awere.lock.graph"),
    ("awere.lock.component_checks", "awere.lock.runspec"),
    ("awere.lock.lock", "awere.lock.runspec"),
    ("awere.lock.network_checks", "awere.lock.check_context"),
    ("awere.lock.network_checks", "awere.lock.runspec"),
    ("awere.lock.package_checks", "awere.lock.check_context"),
    ("awere.lock.package_checks", "awere.lock.runspec"),
    ("awere.lock.planning", "awere.lock.check_context"),
    ("awere.lock.planning", "awere.lock.component_checks"),
    ("awere.lock.planning", "awere.lock.network_checks"),
    ("awere.lock.planning", "awere.lock.package_checks"),
    ("awere.lock.planning", "awere.lock.lock"),
    ("awere.lock.planning", "awere.lock.resolver"),
    ("awere.lock.planning", "awere.lock.runspec"),
    ("awere.lock.resolver", "awere.lock.runspec"),
}
_SCHED_ROOT = _PACKAGE_ROOT / "schedule"
_SCHED_LAYOUT = {
    "__init__.py",
    "changes.py",
    "engine.py",
    "model.py",
    "network.py",
    "order.py",
    "policy.py",
    "records.py",
    "safetime.py",
    "state.py",
}
_SCHED_EDGES = {
    ("awere.schedule.changes", "awere.schedule.safetime"),
    ("awere.schedule.engine", "awere.schedule.changes"),
    ("awere.schedule.engine", "awere.schedule.model"),
    ("awere.schedule.engine", "awere.schedule.order"),
    ("awere.schedule.engine", "awere.schedule.policy"),
    ("awere.schedule.engine", "awere.schedule.records"),
    ("awere.schedule.engine", "awere.schedule.safetime"),
    ("awere.schedule.engine", "awere.schedule.state"),
    ("awere.schedule.state", "awere.schedule.model"),
    ("awere.schedule.state", "awere.schedule.records"),
    ("awere.schedule.state", "awere.schedule.safetime"),
    ("awere.schedule.order", "awere.schedule.model"),
    ("awere.schedule.records", "awere.schedule.model"),
}
_ATTEMPT_ROOT = _PACKAGE_ROOT / "attempt"
_ATTEMPT_LAYOUT = {
    "__init__.py",
    "evidence.py",
    "lockspec.py",
    "payloads.py",
    "netrecovery.py",
    "tasklists.py",
    "bodies.py",
    "captures.py",
    "catchup.py",
    "catchup_run.py",
    "changes.py",
    "change_values.py",
    "checkpoints.py",
    "controller.py",
    "fold.py",
    "history.py",
    "hosts.py",
    "inputs.py",
    "policy.py",
    "recordings.py",
    "records.py",
    "preparation.py",
    "recovery.py",
    "replay_checks.py",
    "snapshots.py",
    "specdoc.py",
    "store.py",
    "stream_checks.py",
    "trajectory_stream.py",
    "values.py",
    "viewreader.py",
    "views.py",
}
_ATTEMPT_EDGES = {
    ("awere.attempt.evidence", "awere.attempt.records"),
    ("awere.attempt.evidence", "awere.attempt.store"),
    ("awere.attempt.hosts", "awere.attempt.views"),
    ("awere.attempt.catchup_run", "awere.attempt.bodies"),
    ("awere.attempt.catchup_run", "awere.attempt.captures"),
    ("awere.attempt.catchup_run", "awere.attempt.catchup"),
    ("awere.attempt.catchup_run", "awere.attempt.hosts"),
    ("awere.attempt.catchup_run", "awere.attempt.policy"),
    ("awere.attempt.catchup_run", "awere.attempt.records"),
    ("awere.attempt.catchup_run", "awere.attempt.store"),
    ("awere.attempt.catchup_run", "awere.attempt.values"),
    ("awere.attempt.controller", "awere.attempt.catchup_run"),
    ("awere.attempt.captures", "awere.attempt.bodies"),
    ("awere.attempt.captures", "awere.attempt.checkpoints"),
    ("awere.attempt.captures", "awere.attempt.fold"),
    ("awere.attempt.captures", "awere.attempt.hosts"),
    ("awere.attempt.captures", "awere.attempt.records"),
    ("awere.attempt.captures", "awere.attempt.snapshots"),
    ("awere.attempt.captures", "awere.attempt.store"),
    ("awere.attempt.captures", "awere.attempt.tasklists"),
    ("awere.attempt.captures", "awere.attempt.values"),
    ("awere.attempt.controller", "awere.attempt.captures"),
    ("awere.attempt.catchup", "awere.attempt.checkpoints"),
    ("awere.attempt.catchup", "awere.attempt.fold"),
    ("awere.attempt.catchup", "awere.attempt.history"),
    ("awere.attempt.catchup", "awere.attempt.records"),
    ("awere.attempt.changes", "awere.attempt.policy"),
    ("awere.attempt.changes", "awere.attempt.change_values"),
    ("awere.attempt.changes", "awere.attempt.fold"),
    ("awere.attempt.checkpoints", "awere.attempt.records"),
    ("awere.attempt.checkpoints", "awere.attempt.store"),
    ("awere.attempt.controller", "awere.attempt.catchup"),
    ("awere.attempt.controller", "awere.attempt.checkpoints"),
    ("awere.attempt.controller", "awere.attempt.fold"),
    ("awere.attempt.controller", "awere.attempt.hosts"),
    ("awere.attempt.bodies", "awere.attempt.netrecovery"),
    ("awere.attempt.controller", "awere.attempt.bodies"),
    ("awere.attempt.controller", "awere.attempt.policy"),
    ("awere.attempt.controller", "awere.attempt.records"),
    ("awere.attempt.controller", "awere.attempt.recovery"),
    ("awere.attempt.controller", "awere.attempt.specdoc"),
    ("awere.attempt.controller", "awere.attempt.store"),
    ("awere.attempt.controller", "awere.attempt.values"),
    ("awere.attempt.fold", "awere.attempt.records"),
    ("awere.attempt.history", "awere.attempt.checkpoints"),
    ("awere.attempt.history", "awere.attempt.lockspec"),
    ("awere.attempt.history", "awere.attempt.fold"),
    ("awere.attempt.history", "awere.attempt.records"),
    ("awere.attempt.history", "awere.attempt.replay_checks"),
    ("awere.attempt.history", "awere.attempt.specdoc"),
    ("awere.attempt.history", "awere.attempt.store"),
    ("awere.attempt.hosts", "awere.attempt.snapshots"),
    ("awere.attempt.netrecovery", "awere.attempt.records"),
    # A rerun serves the committed history, the chain of restored attempts.
    ("awere.attempt.netrecovery", "awere.attempt.viewreader"),
    ("awere.attempt.recovery", "awere.attempt.policy"),
    ("awere.attempt.replay_checks", "awere.attempt.fold"),
    ("awere.attempt.replay_checks", "awere.attempt.recordings"),
    ("awere.attempt.replay_checks", "awere.attempt.records"),
    ("awere.attempt.replay_checks", "awere.attempt.stream_checks"),
    ("awere.attempt.stream_checks", "awere.attempt.netrecovery"),
    ("awere.attempt.stream_checks", "awere.attempt.records"),
    ("awere.attempt.preparation", "awere.attempt.changes"),
    ("awere.attempt.preparation", "awere.attempt.checkpoints"),
    ("awere.attempt.preparation", "awere.attempt.controller"),
    ("awere.attempt.preparation", "awere.attempt.netrecovery"),
    ("awere.attempt.preparation", "awere.attempt.tasklists"),
    ("awere.attempt.tasklists", "awere.attempt.checkpoints"),
    ("awere.attempt.tasklists", "awere.attempt.records"),
    ("awere.attempt.tasklists", "awere.attempt.store"),
    ("awere.attempt.preparation", "awere.attempt.hosts"),
    ("awere.attempt.preparation", "awere.attempt.policy"),
    ("awere.attempt.preparation", "awere.attempt.records"),
    ("awere.attempt.preparation", "awere.attempt.recordings"),
    ("awere.attempt.recordings", "awere.attempt.netrecovery"),
    ("awere.attempt.recordings", "awere.attempt.records"),
    ("awere.attempt.preparation", "awere.attempt.store"),
    ("awere.attempt.preparation", "awere.attempt.values"),
    ("awere.attempt.specdoc", "awere.attempt.records"),
    ("awere.attempt.store", "awere.attempt.inputs"),
    ("awere.attempt.store", "awere.attempt.payloads"),
    ("awere.attempt.store", "awere.attempt.records"),
    ("awere.attempt.lockspec", "awere.attempt.records"),
    ("awere.attempt.lockspec", "awere.attempt.specdoc"),
    ("awere.attempt.payloads", "awere.attempt.records"),
    ("awere.attempt.trajectory_stream", "awere.attempt.checkpoints"),
    ("awere.attempt.trajectory_stream", "awere.attempt.history"),
    ("awere.attempt.trajectory_stream", "awere.attempt.records"),
    ("awere.attempt.values", "awere.attempt.snapshots"),
    ("awere.attempt.values", "awere.attempt.store"),
    ("awere.attempt.controller", "awere.attempt.views"),
    ("awere.attempt.viewreader", "awere.attempt.store"),
    ("awere.attempt.values", "awere.attempt.views"),
    ("awere.attempt.viewreader", "awere.attempt.checkpoints"),
}
# Reading checkpoint metadata does not load replay. Creation and restore still
# depend on the fold's state digest.
_ATTEMPT_LAZY_EDGES = {
    ("awere.attempt.checkpoints", "awere.attempt.fold"),
}
_STORAGE_LAYOUT = {
    "core": {"codec.py", "ownership.py"},
    "backend": {"sqlite.py"},
    "repositories": {"history_index.py", "journal.py", "metadata.py"},
    "composition": {"local.py"},
    "objects": {"store.py"},
    "inspection": {"report.py"},
}
_STORAGE_FLAT = {
    "closure.py",
    "record_roles.py",
    "retention.py",
}
_STORAGE_DEPENDENCIES = {
    "inspection": {"composition", "repositories"},
    "composition": {"repositories", "backend", "objects"},
    "repositories": {"core"},
    "backend": set(),
    "objects": {"backend"},
    "core": set(),
    "closure": set(),
    "record_roles": {"core", "objects"},
    "retention": {"composition", "objects", "record_roles"},
}


def _modules() -> dict[str, Path]:
    result: dict[str, Path] = {}
    for path in sorted(_PACKAGE_ROOT.rglob("*.py")):
        parts = path.relative_to(_SOURCE_ROOT).with_suffix("").parts
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        result[name] = path
    return result


def _load_time_imports(statements: Iterable[ast.stmt]) -> Iterable[ast.stmt]:
    for statement in statements:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            yield statement
        elif isinstance(statement, ast.If):
            type_only = (
                isinstance(statement.test, ast.Name)
                and statement.test.id == "TYPE_CHECKING"
            )
            if not type_only:
                yield from _load_time_imports(statement.body)
                yield from _load_time_imports(statement.orelse)
        elif isinstance(statement, (ast.Try, ast.TryStar)):
            yield from _load_time_imports(statement.body)
            for handler in statement.handlers:
                yield from _load_time_imports(handler.body)
            yield from _load_time_imports(statement.orelse)
            yield from _load_time_imports(statement.finalbody)


def _resolve_import(owner: str, path: Path, statement: ast.ImportFrom) -> str | None:
    module = statement.module or ""
    if statement.level:
        package = owner if path.name == "__init__.py" else owner.rpartition(".")[0]
        prefix = package.split(".")
        prefix = prefix[: len(prefix) - statement.level + 1]
        module = ".".join((*prefix, *module.split("."))) if module else ".".join(prefix)
    return module or None


def _import_targets(
    owner: str,
    path: Path,
    statement: ast.Import | ast.ImportFrom,
    modules: dict[str, Path],
) -> list[str]:
    """The modules an import statement names.

    `from awere import X` and `from . import X` import the module `awere.X` when `X`
    is one, so that edge counts as well as the one to `awere` itself.
    """
    if isinstance(statement, ast.Import):
        return [alias.name for alias in statement.names]
    target = _resolve_import(owner, path, statement)
    if target is None:
        return []
    return [
        target,
        *(
            f"{target}.{alias.name}"
            for alias in statement.names
            if f"{target}.{alias.name}" in modules
        ),
    ]


def _graph(*, load_time: bool = True) -> dict[str, set[str]]:
    modules = _modules()
    graph = {name: set() for name in modules}
    for owner, path in modules.items():
        tree = ast.parse(path.read_text(), filename=str(path))
        statements = (
            _load_time_imports(tree.body)
            if load_time
            else (
                node
                for node in ast.walk(tree)
                if isinstance(node, (ast.Import, ast.ImportFrom))
            )
        )
        for statement in statements:
            assert isinstance(statement, (ast.Import, ast.ImportFrom))
            for target in _import_targets(owner, path, statement, modules):
                while target and target not in modules:
                    target = target.rpartition(".")[0]
                if target in modules and target != owner:
                    graph[owner].add(target)
    return graph


def _cyclic_components(graph: dict[str, set[str]]) -> tuple[tuple[str, ...], ...]:
    indexes: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    active: set[str] = set()
    result: list[tuple[str, ...]] = []

    def visit(node: str) -> None:
        indexes[node] = low[node] = len(indexes)
        stack.append(node)
        active.add(node)
        for target in sorted(graph[node]):
            if target not in indexes:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in active:
                low[node] = min(low[node], indexes[target])
        if low[node] == indexes[node]:
            component: list[str] = []
            while True:
                target = stack.pop()
                active.remove(target)
                component.append(target)
                if target == node:
                    break
            if len(component) > 1:
                result.append(tuple(sorted(component)))

    for node in sorted(graph):
        if node not in indexes:
            visit(node)
    return tuple(sorted(result))


def test_the_values_unit_has_no_aggregate() -> None:
    """Its names are imported from the focused module that defines them."""
    assert (_PACKAGE_ROOT / "values" / "__init__.py").read_text() == ""


def test_production_load_time_module_graph_is_acyclic() -> None:
    graph = _graph()
    assert _cyclic_components(graph) == ()


def test_list_specs_does_not_load_run_or_package_engines(tmp_path: Path) -> None:
    from awere.experiment.directory import Experiment

    Experiment.create(tmp_path)
    script = """\
import sys

from awere.cli.entry import main

assert main(["list", "specs", "--experiment", sys.argv[1]]) == 0
heavy = (
    "awere.attempt.store",
    "awere.base.generated",
    "awere.export",
    "awere.launch.local",
    "awere.localrun",
    "awere.network",
    "awere.package.authoring",
    "awere.runs.history",
    "awere.runs.running",
    "awere.sandbox",
)
loaded = sorted(
    name for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in heavy)
)
assert not loaded, loaded
"""
    subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=True)


# Intended dependency direction between awere's top-level units (notes/ARCHITECTURE.md
# section 3 describes it): the pure layers (time, lock, scheduler) at the bottom, the
# launcher, storage and run control above them, archives and the evidence reader beside
# them, and the local runner, the public run layer and the command line on top. The
# language-neutral formats (canonical JSON, schema, host protocol, manifest reader, the
# package format) are `_base`, which every unit may use and which uses no other; `awere`
# depends on no other AWERE distribution. A unit is a top-level
# module or package (``awere`` is the root initializer). Every edge counts, whether it
# is imported at load time, inside a function ("lazy"), or only for type
# checking ("type"). Arrows point from a consumer to the lower unit it may use.
_PACKAGE_DEPENDENCIES: dict[str, set[str]] = {
    # The language-neutral formats that the framework owns: no dependencies.
    "base": set(),
    # Component packages in their two forms: the development directory, its scenario's
    # objects, pack and the init template.
    "package": {"base"},
    "release": {"base", "package", "schemas"},
    # Positions: pure, no dependencies (S4 4.1-4.2).
    "logical_time": set(),
    # The host protocol of the framework end: the evidence ledger, failure checks and the
    # object-store backend; the protocol itself is `awere.base.protocol`.
    "protocol": {"base", "values"},
    # The master key of encrypted archives as the public API takes it (64 hex digits).
    "export_key": {"base", "values"},
    # The image store (S9 9.4.9): hostile-input unpacking, standard library only.
    "image": {"base"},
    # Snapshot directories (S7 7.11.1): a walk and a write-back on data an agent
    # controls, and the rules of a stored tree.
    "directories": {"base", "schemas", "values"},
    # Sandboxes (S9 9.4.4 and 9.4.9): profiles, backends, the filter and containment
    # planning, which reads the lock and finds images.
    "sandbox": {"base", "directories", "image", "lock", "schemas"},
    # Network policy (S9 9.6) and the reference mediator processes, wire forms and
    # confinement (Architecture §7). The attempt charges calls through `schedule`.
    "network": {"base", "schedule"},
    # The contract 1.0 run spec, lock and planning (S6): pure, no I/O.
    "lock": {"base"},
    # The pure scheduling engine of contract 1.0 (S4): positions and the
    # same-instant order only.
    "schedule": {"base", "logical_time"},
    # Launching hosts: package digest, the local-process launcher (S5 5.2).
    "launch": {
        "values",
        "directories",
        "network",
        "sandbox",
        "base",
        "package",
    },
    # The host protocol conformance suite (S5 5.16): the framework end of a connection
    # to a host under test, with the host's own probe component as its test subject.
    "protocol_conformance": {"base", "protocol"},
    # The component conformance suite (S2 2.13): runs and re-executes journals through
    # the local runner, the run controller and the scheduler's trajectory.
    "component_conformance": {
        "release",
        "launch",
        "localrun",
        "attempt",
        "directories",
        "sandbox",
        "schedule",
        "schemas",
        "storage",
        "values",
        "base",
        "package",
        "version",
    },
    # The single-run layer wraps the local runner, attempt control, lock and
    # planner, exports and the working store.
    "runs": {
        "directories",
        "sandbox",
        "export_key",
        "launch",
        "package",
        "localrun",
        "lock",
        "attempt",
        "schedule",
        "schemas",
        "logical_time",
        "values",
        "evidence",
        "export",
        "storage",
        "base",
    },
    # The experiment layer uses the single-run layer for experiment directories,
    # run IDs, the component pool, import and lineage lookup.
    "experiment": {
        "directories",
        "package",
        "localrun",
        "lock",
        "attempt",
        "runs",
        "export",
        "schemas",
        "release",  # Verify a packed release before publishing its entries.
        "values",  # Hold unreadable GC roots.
        "export_key",  # Validate export and source keys in exchange operations.
        "base",
    },
    # The command line, AWERE's experimenter interface (S11): the experiment and run
    # layers and the two conformance suites only, and the package digest that
    # `awere-sdk pack` reports.
    "cli": {
        "release",
        "experiment",
        "image",
        "launch",
        "runs",
        "sandbox",
        "schemas",
        "version",
        "component_conformance",
        "protocol_conformance",
        "base",
        "package",
    },
    # The local runner combines the planner, launcher, protocol and run store.
    # It reads checkpoint files through the export facade and builds the
    # attempt's network mediator from the lock.
    "localrun": {
        "release",
        "network",
        "directories",
        "sandbox",
        "launch",
        "lock",
        "protocol",
        "attempt",
        "schedule",
        "schemas",
        "version",
        "values",
        "export",
        "workspace",
        "base",
        "package",
    },
    # Attempt control uses the scheduler, lock, refusals and storage (S10, S7).
    "attempt": {
        "framework_digest",
        "lock",
        "network",
        "schedule",
        "logical_time",
        "version",
        "values",
        "storage",
        # The built-in journal-record schema decodes payloads strictly (S7B 7B.1).
        "schemas",
        "base",
    },
    # The format registry resolves version constants through importlib only
    # when the table is rendered, so it has no static edge.
    "formats": set(),
    # The digest of the `awere` package files, recorded beside the version (S7 7.3.2).
    "framework_digest": set(),
    "values": {"base"},
    "workspace": {"base"},
    # The top level names the version only.
    "awere": {"version"},
    "version": set(),
    "storage": {"base", "schemas", "values"},
    "export": {
        # The verifier checks change(source state, change set) through the pure fold.
        "attempt",
        "lock",
        "package",
        "values",
        "schemas",
        "storage",
        "version",
        "workspace",
        "base",
    },
    # The schema layer: schema packages, the built-in
    # schemas and an experiment's schema pool, over `awere.base.schema` only.
    "schemas": {"base"},
    "evidence": {
        "export_key",
        "values",
        "export",
        "storage",
        "base",
    },
    "__main__": {"cli"},
}


def _scoped_imports(
    statements: Iterable[ast.stmt], scope: str
) -> Iterable[tuple[str, ast.Import | ast.ImportFrom]]:
    for statement in statements:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            yield scope, statement
        elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _scoped_imports(statement.body, "lazy")
        elif (
            isinstance(statement, ast.If)
            and isinstance(statement.test, ast.Name)
            and statement.test.id == "TYPE_CHECKING"
        ):
            yield from _scoped_imports(statement.body, "type")
            yield from _scoped_imports(statement.orelse, scope)
        else:
            for child in ast.iter_child_nodes(statement):
                if isinstance(child, ast.ExceptHandler):
                    yield from _scoped_imports(child.body, scope)
                elif isinstance(child, ast.stmt):
                    yield from _scoped_imports((child,), scope)


def _package_unit(module: str) -> str:
    parts = module.split(".")
    return parts[1] if len(parts) > 1 else parts[0]


def _package_edges() -> dict[tuple[str, str], set[str]]:
    modules = _modules()
    edges: dict[tuple[str, str], set[str]] = {}
    for owner, path in modules.items():
        tree = ast.parse(path.read_text(), filename=str(path))
        for scope, statement in _scoped_imports(tree.body, "load"):
            for target in _import_targets(owner, path, statement, modules):
                while target and target not in modules:
                    target = target.rpartition(".")[0]
                if not target or target == owner:
                    continue
                edge = (_package_unit(owner), _package_unit(target))
                if edge[0] != edge[1]:
                    edges.setdefault(edge, set()).add(scope)
    return edges


def test_package_dependency_table_is_an_acyclic_dag() -> None:
    units = {_package_unit(name) for name in _modules()}
    assert set(_PACKAGE_DEPENDENCIES) == units
    for owner, targets in _PACKAGE_DEPENDENCIES.items():
        assert owner not in targets
        assert targets <= units
    assert _cyclic_components(_PACKAGE_DEPENDENCIES) == ()


def test_package_imports_respect_the_intended_dag() -> None:
    observed = set(_package_edges())
    allowed = {
        (owner, target)
        for owner, targets in _PACKAGE_DEPENDENCIES.items()
        for target in targets
    }
    assert observed == allowed


def test_run_facade_type_checking_imports_match_exports() -> None:
    from awere import runs

    tree = ast.parse((_PACKAGE_ROOT / "runs" / "__init__.py").read_text())
    block = next(
        node
        for node in tree.body
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING"
    )
    imports = {
        alias.asname or alias.name: (node.module, alias.name)
        for node in block.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert imports == runs._EXPORTS
    assert list(runs._EXPORTS) == runs.__all__


def test_export_package_is_exact_and_acyclic() -> None:
    assert {path.name for path in _EXPORT_ROOT.glob("*.py")} == _EXPORT_LAYOUT
    initializer = _EXPORT_ROOT / "__init__.py"
    assert initializer.read_text() == ""

    internal = {
        f"awere.export.{path.stem}"
        for path in _EXPORT_ROOT.glob("*.py")
        if path.name != "__init__.py"
    }
    for load_time in (True, False):
        graph = _graph(load_time=load_time)
        export_graph = {
            owner: {target for target in targets if target.startswith("awere.export.")}
            for owner, targets in graph.items()
            if owner.startswith("awere.export.")
        }
        assert _cyclic_components(export_graph) == ()
        assert {
            (owner, target)
            for owner, targets in export_graph.items()
            for target in targets
        } == _EXPORT_EDGES

    for owner in internal:
        tree = ast.parse(_modules()[owner].read_text())
        targets: set[str] = set()
        for statement in ast.walk(tree):
            if isinstance(statement, ast.Import):
                targets.update(alias.name for alias in statement.names)
            elif isinstance(statement, ast.ImportFrom):
                target = _resolve_import(owner, _modules()[owner], statement)
                if target is not None:
                    targets.add(target)
        assert "awere" not in targets
        assert "awere.export" not in targets


def test_time_package_is_exact_and_pure() -> None:
    assert {path.name for path in _TIME_ROOT.glob("*.py")} == _TIME_LAYOUT
    assert (_TIME_ROOT / "__init__.py").read_text() == ""
    for load_time in (True, False):
        for owner, targets in _graph(load_time=load_time).items():
            if owner.startswith("awere.logical_time"):
                assert targets == set(), (owner, targets)


def test_protocol_package_is_exact_acyclic_and_bounded() -> None:
    assert {path.name for path in _PROTOCOL_ROOT.glob("*.py")} == _PROTOCOL_LAYOUT
    assert (_PROTOCOL_ROOT / "__init__.py").read_text() == ""
    for load_time in (True, False):
        graph = _graph(load_time=load_time)
        own = {
            owner: {t for t in targets if t.startswith("awere.protocol.")}
            for owner, targets in graph.items()
            if owner.startswith("awere.protocol.")
        }
        assert _cyclic_components(own) == ()
        assert {
            (o, t) for o, targets in own.items() for t in targets
        } == _PROTOCOL_EDGES
        for owner, targets in graph.items():
            if not owner.startswith("awere.protocol."):
                continue
            outside = {
                t
                for t in targets
                if not t.startswith(("awere.protocol.", "awere.base."))
            }
            if owner == "awere.protocol.store_backend":
                assert outside <= {
                    "awere.values.common",
                    "awere.values.errors",
                    "awere.values.storage",
                }, (owner, outside)
            else:
                assert outside == set(), (owner, outside)


def test_lock_package_is_exact_acyclic_and_pure() -> None:
    """Lock modules depend on logical time and base code, with designated importers."""
    assert {path.name for path in _LOCK_ROOT.glob("*.py")} == _LOCK_LAYOUT
    assert (_LOCK_ROOT / "__init__.py").read_text() == ""
    for load_time in (True, False):
        graph = _graph(load_time=load_time)
        inside = {
            owner: {t for t in targets if t.startswith("awere.lock.")}
            for owner, targets in graph.items()
            if owner.startswith("awere.lock.")
        }
        assert _cyclic_components(inside) == ()
        assert {(o, t) for o, targets in inside.items() for t in targets} == _LOCK_EDGES
        for owner in inside:
            outside = {
                t
                for t in graph[owner]
                if not t.startswith(
                    ("awere.lock.", "awere.logical_time.", "awere.base.")
                )
            }
            assert outside == set(), (owner, outside)
    users = {
        owner
        for owner, targets in _graph(load_time=False).items()
        for target in targets
        if target.startswith("awere.lock.")
        # These packages use the lock and planner types.
        and not owner.startswith(
            (
                "awere.lock.",
                "awere.protocol.",
                "awere.launch.",
                "awere.localrun",
                "awere.sandbox.",
                "awere.attempt.",
                "awere.export.",
                "awere.protocol_conformance.",
                "awere.runs",
                "awere.experiment",
                "awere.evidence",
                "awere.export_key",
            )
        )
    }
    assert users == set()


def test_sched_package_is_exact_acyclic_and_depends_on_time_only() -> None:
    """Check scheduler dependencies and which packages use the scheduler."""
    assert {path.name for path in _SCHED_ROOT.glob("*.py")} == _SCHED_LAYOUT
    assert (_SCHED_ROOT / "__init__.py").read_text() == ""
    allowed = ("awere.schedule.", "awere.logical_time.", "awere.base.")
    for load_time in (True, False):
        graph = _graph(load_time=load_time)
        sched_graph = {
            owner: {t for t in targets if t.startswith("awere.schedule.")}
            for owner, targets in graph.items()
            if owner.startswith("awere.schedule.")
        }
        assert _cyclic_components(sched_graph) == ()
        assert {
            (owner, target)
            for owner, targets in sched_graph.items()
            for target in targets
        } == _SCHED_EDGES
        for owner, targets in graph.items():
            if owner.startswith("awere.schedule."):
                outside = {t for t in targets if not t.startswith(allowed)}
                assert outside == set(), (owner, outside)
    graph = _graph(load_time=False)
    users = {
        owner
        for owner, targets in graph.items()
        if not owner.startswith(
            (
                "awere.schedule.",
                "awere.localrun",
                "awere.attempt.",
                "awere.component_conformance.",
                "awere.runs",
                "awere.network.attempt",  # the charge of a call (S4 4.5.6)
            )
        )
        for target in targets
        if target.startswith("awere.schedule")
    }
    assert users == set()


def test_launch_layout_is_exact_and_acyclic() -> None:
    layout = {
        "__init__.py",
        "interface.py",
        "local.py",
        "netpackage.py",
        "process.py",
        "unpack.py",
    }
    probes = {
        "__init__.py",
        "network.py",
        "latency.py",
        "pools.py",
        "hostile_model.py",
        "support.py",
    }
    root = _PACKAGE_ROOT / "launch"
    assert {path.name for path in root.glob("*.py")} == layout
    assert {path.name for path in (root / "probes").glob("*.py")} == probes
    assert {path.name for path in root.iterdir() if path.is_dir()} - {
        "__pycache__"
    } == {"probes"}
    assert (root / "__init__.py").read_text() == ""
    for load_time in (True, False):
        graph = _graph(load_time=load_time)
        own = {
            owner: {t for t in targets if t.startswith("awere.launch.")}
            for owner, targets in graph.items()
            if owner.startswith("awere.launch.")
        }
        assert _cyclic_components(own) == ()


def test_run_package_is_exact_acyclic_and_reaches_hosts_through_an_interface() -> None:
    """Check the attempt module graph and keep host protocol imports outside it."""
    assert {path.name for path in _ATTEMPT_ROOT.glob("*.py")} == _ATTEMPT_LAYOUT
    assert (_ATTEMPT_ROOT / "__init__.py").read_text() == ""
    for load_time in (True, False):
        graph = _graph(load_time=load_time)
        inside = {
            owner: {t for t in targets if t.startswith("awere.attempt.")}
            for owner, targets in graph.items()
            if owner.startswith("awere.attempt.")
        }
        assert _cyclic_components(inside) == ()
        expected = _ATTEMPT_EDGES if load_time else _ATTEMPT_EDGES | _ATTEMPT_LAZY_EDGES
        assert {(o, t) for o, targets in inside.items() for t in targets} == expected
        for owner in inside:
            outside = {t for t in graph[owner] if not t.startswith("awere.attempt.")}
            assert not {t for t in outside if t.startswith("awere.protocol")}, owner


def test_export_names_keep_their_origins_identity_type_hints_and_pickle() -> None:
    script = "\n".join(
        [
            "import importlib",
            "import pickle",
            "from typing import get_type_hints",
            "module = importlib.import_module('awere.export.run_export')",
            "construction = importlib.import_module('awere.export.construction')",
            "evidence = importlib.import_module('awere.evidence')",
            "verification = importlib.import_module('awere.export.verification')",
            "assert module.RunExportError.__module__ == 'awere.export.run_export'",
            "assert module.RunExportReport.__module__ == 'awere.export.run_export'",
            "assert construction.create_run_export.__module__ == 'awere.export.construction'",
            "assert verification.inspect_run_export.__module__ == 'awere.export.verification'",
            "assert evidence.VerifiedRunExport is verification.VerifiedRunExport",
            "assert evidence.open_verified_run_export is verification.open_verified_run_export",
            "assert pickle.loads(pickle.dumps(module.RunExportError)) is module.RunExportError",
            "assert pickle.loads(pickle.dumps(module.RunExportReport)) is module.RunExportReport",
            "assert pickle.loads(pickle.dumps(construction.create_run_export)) is construction.create_run_export",
            "assert pickle.loads(pickle.dumps(verification.inspect_run_export)) is verification.inspect_run_export",
            "assert get_type_hints(module.RunExportReport)['completeness'] is module.FrozenMap",
            "assert get_type_hints(construction.create_run_export)['return'] is module.RunExportReport",
            "assert get_type_hints(verification.inspect_run_export)['return'] is module.RunExportReport",
        ]
    )
    subprocess.run([sys.executable, "-c", script], check=True)


def _storage_graph(*, load_time: bool) -> dict[str, set[str]]:
    return {
        owner: {
            target
            for target in targets
            if target == "awere.storage" or target.startswith("awere.storage.")
        }
        for owner, targets in _graph(load_time=load_time).items()
        if owner == "awere.storage" or owner.startswith("awere.storage.")
    }


def test_storage_hierarchy_is_exact() -> None:
    assert {path.name for path in _STORAGE_ROOT.glob("*.py")} == {
        "__init__.py",
        *_STORAGE_FLAT,
    }
    for package, expected in _STORAGE_LAYOUT.items():
        root = _STORAGE_ROOT / package
        assert {path.name for path in root.glob("*.py")} == {
            "__init__.py",
            *expected,
        }


def test_storage_load_time_imports_are_acyclic() -> None:
    assert _cyclic_components(_storage_graph(load_time=True)) == ()


def test_storage_lazy_imports_are_acyclic_and_respect_the_package_dag() -> None:
    assert _cyclic_components(_storage_graph(load_time=False)) == ()

    graph = _graph(load_time=False)
    observed: set[tuple[str, str]] = set()
    violations: list[tuple[str, str, str, str]] = []
    for owner, targets in graph.items():
        if not owner.startswith("awere.storage."):
            continue
        owner_package = owner.split(".")[2]
        for target in targets:
            if not target.startswith("awere.storage."):
                continue
            target_package = target.split(".")[2]
            if owner_package == target_package:
                continue
            observed.add((owner_package, target_package))
            if target_package not in _STORAGE_DEPENDENCIES[owner_package]:
                violations.append((owner, target, owner_package, target_package))
    assert violations == []
    assert observed == {
        ("inspection", "composition"),
        ("inspection", "repositories"),
        ("composition", "repositories"),
        ("composition", "backend"),
        ("composition", "objects"),
        ("objects", "backend"),
        ("repositories", "core"),
        ("record_roles", "core"),
        ("record_roles", "objects"),
        ("retention", "composition"),
        ("retention", "objects"),
        ("retention", "record_roles"),
    }


# The units of the run layer: they reach SQLite only through awere.storage.
_SQLITE_FREE_UNITS = frozenset(
    {
        "cli",
        "export",
        "launch",
        "localrun",
        "lock",
        "protocol",
        "attempt",
        "schedule",
        "component_conformance",
        "protocol_conformance",
        "experiment",
        "runs",
    }
)


# The modules of `_export` that use a private scratch database of their own, in a
# private temporary file or in-memory database: `self._db` only, and
# `verification.py` catches `sqlite3.Error` of those scratch databases.
_SCRATCH_SQLITE = {
    "export/container.py",
    "export/roles.py",
    "export/verification.py",
}


# Shell completion uses a read-only connection with zero timeout so Tab can
# suggest names without importing the storage package or waiting on a live run.
_COMPLETION_SQLITE = "cli/completion_commands.py"


def test_production_reaches_sqlite_only_through_named_stores() -> None:
    """EXPERIMENT-10: SQL and SQLite connections stay behind awere.storage."""
    violations: list[str] = []
    for path in sorted(_PACKAGE_ROOT.rglob("*.py")):
        relative = path.relative_to(_PACKAGE_ROOT)
        if relative.parts[0] not in _SQLITE_FREE_UNITS:
            continue
        scratch = relative.as_posix() in _SCRATCH_SQLITE
        completion = relative.as_posix() == _COMPLETION_SQLITE
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            location = f"{path.relative_to(_SOURCE_ROOT)}:{getattr(node, 'lineno', 0)}"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "connect"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "sqlite3"
                and not completion
                and not (
                    scratch
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value in {"", ":memory:"}
                )
            ):
                violations.append(location)
            elif (
                isinstance(node, ast.Import)
                and not (scratch or completion)
                and any(
                    alias.name.partition(".")[0] == "sqlite3" for alias in node.names
                )
            ):
                violations.append(location)
            elif isinstance(node, ast.ImportFrom) and (
                (node.module or "").partition(".")[0] == "sqlite3"
            ):
                violations.append(location)
            elif isinstance(node, ast.Attribute) and node.attr == "sqlite_connection":
                # Store owners expose their SQLite connection under this name.
                violations.append(location)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"execute", "executemany", "executescript"}
                and node.args
                and isinstance(node.args[0], (ast.Constant, ast.JoinedStr, ast.BinOp))
                and not (
                    scratch
                    and isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == "_db"
                )
                and not (
                    completion
                    and node.func.attr == "execute"
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value.startswith("SELECT ")
                )
            ):
                violations.append(location)
    assert violations == []


def test_production_never_imports_internal_storage_package_aggregates() -> None:
    aggregates = {f"awere.storage.{name}" for name in _STORAGE_LAYOUT}
    allowed = {
        ("awere.storage", "awere.storage.inspection"),
        ("awere.storage", "awere.storage.objects"),
    }
    violations: list[str] = []
    for owner, path in _modules().items():
        tree = ast.parse(path.read_text(), filename=str(path))
        for statement in ast.walk(tree):
            if isinstance(statement, ast.Import):
                targets = {alias.name for alias in statement.names}
            elif isinstance(statement, ast.ImportFrom):
                target = _resolve_import(owner, path, statement)
                targets = {target} if target is not None else set()
            else:
                continue
            for target in targets & aggregates:
                if (owner, target) not in allowed:
                    violations.append(
                        f"{path.relative_to(_SOURCE_ROOT)}:{statement.lineno}:{target}"
                    )
    assert violations == []

    for package in ("core", "backend", "repositories", "composition"):
        initializer = _STORAGE_ROOT / package / "__init__.py"
        tree = ast.parse(initializer.read_text(), filename=str(initializer))
        assert not any(
            isinstance(statement, (ast.Import, ast.ImportFrom))
            for statement in tree.body
        )


@pytest.mark.parametrize(
    "modules",
    [
        (
            "awere.storage",
            "awere.storage.inspection",
            "awere.storage.composition.local",
            "awere.storage.objects",
        ),
        (
            "awere.storage.inspection.report",
            "awere.storage.composition.local",
            "awere.storage.objects.store",
            "awere.storage",
        ),
        (
            "awere.storage.objects",
            "awere.storage.composition.local",
            "awere.storage.inspection",
            "awere.storage",
        ),
    ],
)
def test_storage_import_order_preserves_expert_paths_and_type_hints(
    modules: tuple[str, ...],
) -> None:
    script = "\n".join(
        [
            "import importlib",
            "from typing import get_type_hints",
            *(f"importlib.import_module({name!r})" for name in modules),
            "from awere.storage import LocalObjectStore, LocalStorage, StorageInspectionReport, StorageInspector, StorageTransaction, inspect_storage",
            "from awere.storage.composition.local import LocalStorage as ImplementedStorage",
            "from awere.storage.inspection import StorageInspectionReport as OriginReport",
            "from awere.storage.inspection import StorageInspector as OriginInspector",
            "from awere.storage.inspection import inspect_storage as OriginInspect",
            "from awere.storage.inspection.report import StorageInspector as ImplementedInspector",
            "from awere.storage.objects import LocalObjectStore as OriginObjectStore",
            "from awere.storage.objects.store import LocalObjectStore as ImplementedObjectStore",
            "assert LocalStorage is ImplementedStorage",
            "assert StorageInspectionReport is OriginReport",
            "assert StorageInspector is OriginInspector is ImplementedInspector",
            "assert inspect_storage is OriginInspect",
            "assert LocalObjectStore is OriginObjectStore is ImplementedObjectStore",
            "assert get_type_hints(StorageInspector.__init__)['storage'] is LocalStorage",
            "expected = {",
            "LocalObjectStore: ('awere.storage.objects', 'awere.storage.objects.store'),",
            "LocalStorage: ('awere.storage', 'awere.storage.composition.local'),",
            "StorageInspectionReport: ('awere.storage.inspection', 'awere.storage.inspection.report'),",
            "StorageInspector: ('awere.storage.inspection', 'awere.storage.inspection.report'),",
            "StorageTransaction: ('awere.storage', 'awere.storage.composition.local'),",
            "inspect_storage: ('awere.storage.inspection', 'awere.storage.inspection.report'),",
            "}",
            "for value, (path, owner) in expected.items():",
            "    assert value.__module__ == owner",
            "    assert getattr(importlib.import_module(path), value.__name__) is value",
        ]
    )
    subprocess.run([sys.executable, "-c", script], check=True)


def test_awere_depends_on_no_sdk() -> None:
    """`awere` imports nothing from an SDK, and names none:
    what it shares with the Python SDK is its own copy in `awere.base`. No file of
    the package, its schemas, generated bindings and vectors included, spells "SDK" in
    any case: not `awere_sdk` or `awere-sdk`, not an implementation name such as
    `awere-python-sdk`, not a description such as "host program (SDK)"."""
    spelling = re.compile(rb"sdk", re.IGNORECASE)
    mentions = sorted(
        str(path.relative_to(_SOURCE_ROOT))
        for path in _PACKAGE_ROOT.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and spelling.search(path.read_bytes())
    )
    assert mentions == []


def test_experiment_helpers_are_imported_from_their_owners() -> None:
    owners = {
        "entry_mode": "layout",
        "rename_new": "layout",
        "root_descriptor": "discovery",
    }
    for path in (_PACKAGE_ROOT / "experiment").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in owners:
                        assert node.module == "awere.experiment." + owners[alias.name]
                        assert alias.asname is None

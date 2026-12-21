"""Find the stable codes emitted by the AWERE framework's refusal constructors."""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

# Refusal constructors and the structured errors that forward codes into them.
FIRST_ARGUMENT = {
    "Refusal",
    "RemovalRefusal",
    "SchemaPackageRefusal",
    "refuse",
    "refused",
    "engineering",
    "validity",
    "schema_refusal",
    "BundleError",
    "ChangeError",
    "DirectoryRefused",
    "FramingError",
    "MessageError",
    "PackageError",
    "PoolError",
    "ProtocolViolation",
    "ScenarioFault",
    "SchemaPackageError",
    "SchemaPoolError",
    "SourceProblem",
}
KEYWORD_ONLY = {
    "AwereError",
    "HostFailure",
    "invalid_index",
    "ResolutionError",
    "StorageError",
    "StoreLayoutError",
    "StorageRecoveryRequiredError",
}
LOCAL_WRAPPERS = {
    "cli/args.py": {"from_environment": 2},
    "launch/netpackage.py": {"_failure": 0},
    "schemas/package.py": {"Problem": 0, "_run_vectors": None},
    "directories/tree.py": {"PathBudget": 0},
    "_authoring/introspect.py": {"Stop": 0},
    "_authoring/project.py": {"refusal": 0},
    "_authoring/template.py": {"_check_name": 1},
    "_engine.py": {"Fail": 1},
    "_handler.py": {"ComponentFailure": 1},
    "network/attempt.py": {"self._deny": 3},
    "network/broker.py": {"self._answer": 2, "self._end_lookup": 1, "self._finish": 1},
    "network/http.py": {"Refused": 0},
    "network/parsing.py": {
        "Denied": 0,
        "self._deny": 5,
        "self._deny_in": 2,
        "state.condition": 0,
    },
    "network/policy.py": {"Denied": 0, "_Deny": 0},
    "network/upstream.py": {"Denied": 0},
}
CODE = re.compile(r"[a-z][a-z0-9_]*\Z")


def _bindings(nodes: list[ast.AST]) -> dict[str, list[ast.expr]]:
    values = defaultdict(list)
    for node in nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id].append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                values[node.target.id].append(node.value)
    return values


def _expressions(
    node: ast.expr,
    bindings: dict[str, list[ast.expr]],
    seen: frozenset[str] = frozenset(),
) -> list[ast.expr]:
    """Expand the local forms used to assemble a finite set of codes."""
    if isinstance(node, ast.IfExp):
        return _expressions(node.body, bindings, seen) + _expressions(
            node.orelse, bindings, seen
        )
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return [
            choice
            for item in node.values
            for choice in _expressions(item, bindings, seen)
        ]
    if isinstance(node, ast.Name) and node.id in bindings and node.id not in seen:
        return [
            choice
            for item in bindings[node.id]
            for choice in _expressions(item, bindings, seen | {node.id})
        ]
    if isinstance(node, ast.Starred) and isinstance(node.value, ast.Name):
        return [
            choice
            for value in bindings.get(node.value.id, [])
            if isinstance(value, ast.Tuple) and value.elts
            for choice in _expressions(value.elts[0], bindings, seen)
        ] or [node]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "getattr" and len(node.args) == 3:
            if isinstance(node.args[1], ast.Constant) and node.args[1].value == "code":
                return [
                    ast.Attribute(value=node.args[0], attr="code"),
                    *_expressions(node.args[2], bindings, seen),
                ]
    return [node]


def _constructors(relative: str, tree: ast.Module) -> dict[str, int | None]:
    constructors: dict[str, int | None] = (
        {"Refusal": 0, "SchemaPythonError": 1}
        if relative.startswith(("_authoring/", "_schemas/"))
        else {name: 0 for name in FIRST_ARGUMENT}
    )
    constructors.update(dict.fromkeys(KEYWORD_ONLY))
    constructors.update(LOCAL_WRAPPERS.get(relative, {}))
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"awere.base.refusal", "awere.base.refusing"}:
                    constructors.update(
                        {
                            f"{alias.asname or alias.name}.{name}": 0
                            for name in (
                                "Refusal",
                                "RemovalRefusal",
                                "SchemaPackageRefusal",
                                "refuse",
                                "refused",
                                "engineering",
                                "validity",
                            )
                        }
                    )
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if node.module == "awere.image.errors" and alias.name == "fail":
                    constructors[alias.asname or "fail"] = 0
                elif (
                    node.module == "awere_sdk._authoring.project"
                    and alias.name == "refusal"
                ):
                    constructors[alias.asname or "refusal"] = 0
                elif alias.asname and alias.name in constructors:
                    constructors[alias.asname] = constructors[alias.name]
    if relative == "protocol_conformance/violations.py":
        # This module's same-named coroutine asserts a response from a probe.
        constructors.pop("refused")
    return constructors


# Each non-literal operand either forwards a code already inventoried at its
# producer or is listed at its finite origin below. Unresolved new expressions
# fail generation instead of disappearing from the reference.
FORWARDED = {
    "attempt/preparation.py": {"error.code"},
    "_authoring/framework.py": {
        "str(item.get('code') or 'awere_refusal_empty')",
        "refusal.code",
    },
    "_authoring/project.py": {"code", "item['code']"},
    "_authoring/template.py": {"code"},
    "_authoring/introspect.py": {"error.code", "problem.code"},
    "_handler.py": {"error.code"},
    "_runs/_live.py": {"None"},
    "_runs/_process.py": {"item.code"},
    "base/refusing.py": {"code"},
    "base/schema_package.py": {"error.code"},
    "cli/args.py": {"code"},
    "cli/experiment_commands.py": {"error.code"},
    "cli/tool_commands.py": {"fault.code"},
    "component_conformance/scenario.py": {"error.code", "refusal.code"},
    "directories/tree.py": {"code", "self.code"},
    "experiment/exchange.py": {"error.code"},
    "experiment/index.py": {"code"},
    "experiment/removal.py": {"error.code"},
    "experiment/installing.py": {"error.code", "error.problem.code"},
    "experiment/operations.py": {"error.code"},
    "image/errors.py": {"code"},
    "launch/local.py": {"error.code"},
    "launch/netpackage.py": {"code"},
    "localrun/component_pool.py": {"error.code", "refusal.code"},
    "localrun/hosts.py": {"error.code", "failure.code", "refusal.code", "refused.code"},
    "localrun/plan.py": {"error.code"},
    "localrun/run.py": {"error.code"},
    "network/parsing.py": {
        "asked_for.text('code')",
        "clean.code",
        "code",
        "denial.code",
        "denied.code",
        "effective.code",
        "found.code",
        "pooled[0]",
        "refused.code",
        "reply.text('code')",
        "response.code",
        "self.broker.connect(route, max(0.0, deadline - time.monotonic()), "
        "lambda: execution.ended, authority=(effective.scheme, effective.host, effective.port))",
        "tag.code",
    },
    "network/broker.py": {
        "check(self.table, message, self.channels[channel])",
        "code",
        "None",
    },
    "network/policy.py": {"code"},
    "network/upstream.py": {"f'upstream_{refused.code}'"},
    "lock/planning.py": {"error.code"},
    "package/content.py": {"error.code"},
    "package/development.py": {"fault.code"},
    "package/pack.py": {"error.code"},
    "protocol/framework.py": {"violation.code"},
    "release/manifest.py": {"error.code"},
    "release/packing.py": {"problem.code"},
    "release/reader.py": {"problem.code", "error.code"},
    "runs/components.py": {"error.code"},
    "sandbox/planning.py": {"failed.problem.code"},
    "schemas/package.py": {"document.code", "error.code", "invalid"},
    "schemas/pool.py": {"code", "problem.code"},
}


def _scope_nodes(statements: list[ast.stmt]) -> list[ast.AST]:
    nodes: list[ast.AST] = []
    pending: list[ast.AST] = list(statements)
    while pending:
        node = pending.pop()
        nodes.append(node)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            pending.extend(ast.iter_child_nodes(node))
    return nodes


def _scopes(
    name: str, body: list[ast.stmt], inherited: dict[str, list[ast.expr]]
) -> Iterator[tuple[str, list[ast.AST], dict[str, list[ast.expr]]]]:
    nodes = _scope_nodes(body)
    bindings = {**inherited, **_bindings(nodes)}
    yield name, nodes, bindings
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from _scopes(node.name, node.body, bindings)


def _late_codes(nodes: list[ast.AST]) -> list[str]:
    # times_after_the_end builds its two sets of cases from tuples whose
    # first element is the kind that prefixes the refusal code.
    kinds = []
    for node in nodes:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AugAssign):
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id == "late":
            if not isinstance(value, ast.ListComp) or not isinstance(
                value.elt, ast.Tuple
            ):
                raise ValueError("Expected a tuple comprehension for late cases")
            kind = value.elt.elts[0]
            if not isinstance(kind, ast.Constant) or not isinstance(kind.value, str):
                raise ValueError("A late case needs a literal kind")
            kinds.append(f"{kind.value}_after_end")
    return kinds


def _code_args(
    node: ast.AST, constructors: dict[str, int | None]
) -> Iterator[ast.expr]:
    if not isinstance(node, ast.Call):
        return
    target = ast.unparse(node.func)
    if target not in constructors:
        return
    for keyword in node.keywords:
        if keyword.arg == "code":
            yield keyword.value
            return
    position = constructors[target]
    if position is not None and len(node.args) > position:
        yield node.args[position]


def _identifier(name: str, fallback: str) -> str:
    label = re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")
    return label if label and label[0].isalpha() else fallback


def _label(node: ast.expr) -> str:
    """Name a runtime value without reproducing the expression that computes it."""
    match node:
        case ast.Name(id=name):
            return _identifier(name, "VALUE")
        case ast.Attribute(value=ast.Name(id="self"), attr=field):
            return _identifier(field, "VALUE")
        case ast.Attribute(value=owner, attr=field):
            return f"{_label(owner)}_{_identifier(field, 'VALUE')}"
        case ast.Subscript(value=owner, slice=ast.Constant(value=str() as key)):
            return f"{_label(owner)}_{_identifier(key, 'ITEM')}"
        case ast.Subscript(value=owner, slice=ast.Constant(value=int() as index)):
            return f"{_label(owner)}_{index + 1}"
        case ast.Subscript(value=owner):
            return _label(owner)
        case ast.Call(func=ast.Name(id="len"), args=[value]):
            return f"{_label(value)}_COUNT"
        case ast.Call(func=ast.Name(id="sorted" | "str"), args=[value]):
            return _label(value)
        case ast.Call(
            func=ast.Attribute(attr="fsdecode" | "join" | "quote"), args=[value]
        ):
            return _label(value)
        case ast.Call(
            func=ast.Attribute(value=owner, attr="strip" | "encode" | "hexdigest")
        ):
            return _label(owner)
        case ast.Call(func=callee):
            return _label(callee)
        case ast.BoolOp(op=ast.Or(), values=[value, *_]):
            return _label(value)
        case ast.IfExp(body=value):
            return _label(value)
        case ast.BinOp(op=ast.Div()):
            return "PATH"
        case _:
            return "VALUE"


def _text(node: ast.expr, bindings: dict[str, list[ast.expr]]) -> str:
    """Render a message template while leaving runtime values as placeholders."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            "{" + _label(part.value) + "}"
            if isinstance(part, ast.FormattedValue)
            else _text(part, bindings)
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _text(node.left, bindings) + _text(node.right, bindings)
    if isinstance(node, (ast.IfExp, ast.Name)):
        choices = _expressions(node, bindings)
        if all(isinstance(item, (ast.Constant, ast.JoinedStr)) for item in choices):
            # A conditional can change both reason and fix. Ask for the pairs
            # in refusal_notes instead of joining the two fields independently.
            values = {_text(item, {}) for item in choices}
            return values.pop() if len(values) == 1 else "{ALTERNATIVES}"
    return "{" + _label(node) + "}"


def _message(
    call: ast.Call, position: int | None, bindings: dict[str, list[ast.expr]]
) -> tuple[str, str, str]:
    keywords = {kw.arg: kw.value for kw in call.keywords}
    target = ast.unparse(call.func)
    if target in {"Fail", "ComponentFailure", "SchemaPythonError"}:
        return "", _text(call.args[0], bindings), ""
    # These exceptions carry a reason and an optional remedy. Their caller
    # supplies the stopped operation when it turns them into a refusal.
    if target in {"BundleError", "PackageError", "PoolError", "SchemaPoolError"}:
        fix = keywords.get("fix") or (call.args[2] if len(call.args) > 2 else None)
        return "", _text(call.args[1], bindings), _text(fix, bindings) if fix else ""
    if target in {"DirectoryRefused", "SourceProblem"}:
        return "", _text(call.args[1], bindings), ""
    if target == "Problem":
        return "", _text(call.args[2], bindings), ""  # The last argument is a pointer.
    if target == "HostFailure":
        return "", _text(call.args[1], bindings), ""
    if target in {
        "Denied",
        "_Deny",
        "Refused",
        "self._deny",
        "self._deny_in",
        "state.condition",
    }:
        return "", "", ""
    if target in {"FramingError", "MessageError", "ProtocolViolation"}:
        return "", _text(call.args[1], bindings), ""
    parts = []
    for index, name in enumerate(("stopped", "why", "fix"), 1):
        argument = keywords.get(name)
        if (
            argument is None
            and position is not None
            and len(call.args) > position + index
        ):
            argument = call.args[position + index]
        if (
            argument is None
            and target in {"AwereError", "ResolutionError"}
            and name == "why"
        ):
            argument = call.args[0]
        parts.append(_text(argument, bindings) if argument is not None else "")
    return parts[0], parts[1], parts[2]


def refusal_messages(source: Path) -> dict[str, dict[str, set[tuple[str, str, str]]]]:
    """Collect codes and fail on new code expressions that cannot be resolved."""
    sites: dict[str, dict[str, set[tuple[str, str, str]]]] = defaultdict(
        lambda: defaultdict(set)
    )
    unresolved: set[tuple[str, str, str]] = set()
    modules = {
        path.relative_to(source).as_posix(): ast.parse(
            path.read_text(encoding="utf-8"), filename=str(path)
        )
        for path in sorted(source.rglob("*.py"))
    }
    directory_codes = (
        _bindings(list(modules["directories/tree.py"].body))
        if "directories/tree.py" in modules
        else {}
    )
    for relative, tree in modules.items():
        constructors = _constructors(relative, tree)
        imported = (
            directory_codes
            if relative in {"directories/capture.py", "directories/restore.py"}
            else {}
        )
        for name, nodes, bindings in _scopes("<module>", tree.body, imported):
            if relative == "schedule/model.py" and name == "ViolationKind":
                for values in _bindings(nodes).values():
                    for value in values:
                        if not isinstance(value, ast.Constant) or not isinstance(
                            value.value, str
                        ):
                            raise ValueError("Scheduler violations need literal codes")
                        sites[value.value][relative].add(("", "", ""))
            for node in nodes:
                if (
                    relative == "network/broker.py"
                    and name == "check"
                    and isinstance(node, ast.Return)
                    and node.value is not None
                ):
                    for choice in _expressions(node.value, bindings):
                        if isinstance(choice, ast.Constant) and isinstance(
                            choice.value, str
                        ):
                            sites[choice.value][relative].add(("", "", ""))
                if relative in {"_tasks.py", "_engine.py"} and isinstance(
                    node, ast.JoinedStr
                ):
                    lead = node.values[0]
                    if isinstance(lead, ast.Constant) and isinstance(lead.value, str):
                        code, separator, _ = lead.value.partition(": ")
                        if separator and "_" in code and CODE.fullmatch(code):
                            sites[code][relative].add(("", _text(node, bindings), ""))
                for arg in _code_args(node, constructors):
                    for choice in _expressions(arg, bindings):
                        if (
                            isinstance(choice, ast.Constant)
                            and isinstance(choice.value, str)
                            and CODE.fullmatch(choice.value)
                        ):
                            assert isinstance(node, ast.Call)
                            message = _message(
                                node, constructors[ast.unparse(node.func)], bindings
                            )
                            sites[choice.value][relative].add(message)
                            continue
                        expression = ast.unparse(choice)
                        if (
                            name == "times_after_the_end"
                            and expression == "f'{kind}_after_end'"
                        ):
                            for code in _late_codes(nodes):
                                sites[code][relative].add(("", "", ""))
                        elif (
                            relative == "network/parsing.py"
                            and name == "_answered"
                            and expression == "None"
                        ):
                            # No denial was selected, so neither refusal call runs.
                            continue
                        elif expression not in FORWARDED.get(relative, set()):
                            unresolved.add((relative, name, expression))
    if unresolved:
        lines = ["Unresolved refusal code expressions:"]
        lines.extend(
            f"{path} {function}: {value}"
            for path, function, value in sorted(unresolved)
        )
        raise ValueError("\n".join(lines))
    if "network/http.py" in modules:
        for code in _response_codes(modules["network/http.py"]):
            sites[f"upstream_{code}"]["network/upstream.py"].add(("", "", ""))
    return dict(sites)


def _response_codes(tree: ast.Module) -> set[str]:
    """Follow the response parser's local calls to find the broker-facing codes."""
    functions = {
        node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
    }
    pending = {"parse_response"}
    seen = set()
    codes = set()
    while pending:
        name = pending.pop()
        seen.add(name)
        for node in ast.walk(functions[name]):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            called = node.func.id
            if called in functions and called not in seen:
                pending.add(called)
            if called == "Refused":
                (code,) = node.args
                assert isinstance(code, ast.Constant) and isinstance(code.value, str)
                codes.add(code.value)
    return codes

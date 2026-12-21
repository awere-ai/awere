"""Every run-control refusal site states stopped, why, fix and class (S10 10.12).

The sites are `Refusal(...)` and the constructors of `awere.base.refusing`, in the run
layer, the local runner, the public `awere.runs` and the command line.
"""

from __future__ import annotations

import ast
from pathlib import Path

_AWERE = Path(__file__).parents[2] / "src" / "awere"
_DIRECTORIES = ("attempt", "localrun", "runs", "experiment", "cli")


def _modules() -> list[Path]:
    return [
        path
        for directory in _DIRECTORIES
        for path in sorted((_AWERE / directory).glob("*.py"))
    ]


def _calls(name: str) -> list[tuple[str, ast.Call]]:
    found = []
    for path in _modules():
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == name
            ):
                found.append((f"{path.parent.name}/{path.name}:{node.lineno}", node))
    return found


def _check_texts(where: str, arguments: list[ast.expr]) -> None:
    for text in arguments[:4]:
        if isinstance(text, ast.Constant):
            assert isinstance(text.value, str) and text.value.strip(), where


def test_every_refusal_site_carries_stopped_why_fix_and_class() -> None:
    sites = 0
    for where, node in _calls("Refusal"):
        sites += 1
        arguments = list(node.args) + [k.value for k in node.keywords]
        assert len(arguments) in (5, 6), where  # a pointer is optional
        _check_texts(where, arguments)
        klass = arguments[4]
        assert isinstance(klass, (ast.Name, ast.Attribute)), where
    assert sites > 20


def test_every_public_refuse_call_states_code_stopped_why_and_fix() -> None:
    """`refuse(code, stopped, why, fix, class?, pointer?)` and the other constructors of
    `awere.base.refusing` (`refused`, `engineering`, `validity`); the class defaults to
    engineering or is the constructor's, so a call states the first four."""
    sites = 0
    calls = [
        site
        for name in ("refuse", "refused", "engineering", "validity")
        for site in _calls(name)
    ]
    for where, node in calls:
        sites += 1
        arguments = list(node.args) + [k.value for k in node.keywords]
        assert len(arguments) >= 4, where
        _check_texts(where, arguments)
    assert sites > 20

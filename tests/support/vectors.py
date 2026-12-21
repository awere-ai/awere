"""Load language-neutral test vectors from ``spec/vectors`` for pytest.

A vector file is a JSON object with ``description``, ``layout`` and ``cases``. Each
case has a ``name``, an ``input`` and an ``expected`` member:

    @pytest.mark.parametrize("case", vector_cases("time-1.json"))
    def test_vectors(case: VectorCase) -> None:
        assert run(case.input) == case.expected

Files are read with the standard JSON decoder, which keeps integers and floats apart
by their literal form. Vectors may hold integers outside the portable range on purpose,
so the canonical decoder, which refuses them, is not used.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

VECTOR_DIRECTORY = Path(__file__).resolve().parents[2] / "spec" / "vectors"


@dataclass(frozen=True)
class VectorCase:
    """One vector: a name, an input and the expected result."""

    name: str
    input: dict[str, object]
    expected: object


def load_vector_document(filename: str) -> dict[str, object]:
    """The whole decoded vector file, for members besides ``cases``."""
    document = json.loads((VECTOR_DIRECTORY / filename).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def load_vector_cases(filename: str) -> list[VectorCase]:
    """Read ``spec/vectors/<filename>`` and return its cases in file order."""
    document = load_vector_document(filename)
    cases = document["cases"]
    assert isinstance(cases, list)
    result: list[VectorCase] = []
    for item in cases:
        assert isinstance(item, dict)
        name, value = item["name"], item["input"]
        assert isinstance(name, str) and isinstance(value, dict)
        result.append(VectorCase(name, value, item["expected"]))
    assert len({case.name for case in result}) == len(result), "case names repeat"
    return result


def vector_cases(filename: str) -> list[object]:
    """`pytest.param` entries, one per case, identified by the case name."""
    return [pytest.param(case, id=case.name) for case in load_vector_cases(filename)]

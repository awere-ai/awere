"""S1 against vectors/canonical-awere-json-1.json."""

import json
import struct

import pytest
from conftest import VECTORS

from awere_verify import canonical as c

DATA = json.loads((VECTORS / "canonical-awere-json-1.json").read_text())


def build(node):
    ((kind, x),) = node.items()
    if kind == "integer":
        return int(x)
    if kind == "float":
        return struct.unpack(">d", bytes.fromhex(x))[0]
    if kind == "list":
        return [build(n) for n in x]
    if kind == "map":
        return {k: build(n) for k, n in x}
    return x


def tag(v):
    """The vector's tagged tree of a decoded value, with maps keyed for comparison."""
    if v is None:
        return {"null": None}
    if type(v) is bool:
        return {"boolean": v}
    if type(v) is int:
        return {"integer": str(v)}
    if type(v) is float:
        return {"float": struct.pack(">d", v).hex()}
    if type(v) is str:
        return {"string": v}
    if type(v) is list:
        return {"list": [tag(x) for x in v]}
    return {"map": sorted([k, tag(x)] for k, x in v.items())}


def normal(node):
    ((kind, x),) = node.items()
    if kind == "list":
        return {"list": [normal(n) for n in x]}
    if kind == "map":
        return {"map": sorted([k, normal(n)] for k, n in x)}
    return node


def raw(case):
    return (
        bytes.fromhex(case["input_hex"])
        if "input_hex" in case
        else case["input"].encode("utf-8")
    )


def test_encoding_is_awere_json_1():
    assert DATA["encoding"] == "awere-json-1"


@pytest.mark.parametrize("case", DATA["valid"], ids=lambda x: x["id"])
def test_valid(case):
    expected = case["canonical"].encode("utf-8")
    assert c.encode(build(case["value"])) == expected
    assert c.digest_bytes(expected) == case["sha256"] == c.digest(build(case["value"]))
    assert tag(c.decode_canonical(expected)) == normal(case["value"])


@pytest.mark.parametrize("case", DATA["invalid"], ids=lambda x: x["id"])
def test_invalid(case):
    with pytest.raises(c.DecodeError) as refused:
        c.decode(raw(case))
    assert refused.value.reason == case["reason"]


@pytest.mark.parametrize("case", DATA["noncanonical"], ids=lambda x: x["id"])
def test_noncanonical(case):
    assert c.encode(c.decode(raw(case))) == case["canonical"].encode("utf-8")
    with pytest.raises(c.DecodeError):
        c.decode_canonical(raw(case))


def test_host_equality_is_not_value_equality():
    assert (
        not c.same(1, 1.0)
        and not c.same(1, True)
        and not c.same(0.0, -0.0)
        and c.same({"a": [1]}, {"a": [1]})
    )

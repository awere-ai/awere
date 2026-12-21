"""The lock reader enforces what the run spec reader enforces for the same members.

A lock is written by planning, but another implementation or a hand edit may produce
one. Check positive sampling periods and sorted lists without repeats.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from awere.base.lock.reading import DeclarationError
from awere.base.schema import read_schema, validate
from awere.base.schema.validate import ValidationError
from awere.lock.lock import Lock
from awere.lock.runspec import RunSpec

SPEC = Path(__file__).resolve().parents[2] / "spec"


def full_lock() -> dict[str, Any]:
    text = (SPEC / "S6B-lock-format.md").read_text(encoding="utf-8")
    match = re.search(
        r"<!-- fixture: lock full [^>]*-->\n```json\n(.*?)\n```", text, re.S
    )
    assert match is not None
    return json.loads(match[1])


def sampled_instance(lock: dict[str, Any]) -> str:
    return next(
        name
        for name, body in lock["instances"].items()
        if body["input_acceptance"]["kind"] == "sampled"
    )


def refused_at(document: dict[str, Any], pointer: str) -> None:
    with pytest.raises(DeclarationError) as raised:
        Lock.from_document(document)
    assert raised.value.pointer == pointer, raised.value


def test_the_full_lock_is_accepted() -> None:
    lock = full_lock()
    assert Lock.from_document(lock).to_document() == lock


def test_dynamic_group_rejects_an_unknown_member() -> None:
    lock = full_lock()
    lock["dynamic_instances"][0]["extra"] = []
    refused_at(lock, "/dynamic_instances/0/extra")


def test_a_sampling_period_is_positive_as_in_a_run_spec() -> None:
    lock = full_lock()
    name = sampled_instance(lock)
    lock["instances"][name]["input_acceptance"]["period"] = {
        "seconds": "0",
        "ticks": 0,
    }
    refused_at(lock, f"/instances/{name}/input_acceptance/period")


def test_checkpoints_are_ascending_without_repeats() -> None:
    lock = full_lock()
    first, second = lock["checkpoints"]
    for unordered in ([second, first], [first, copy.deepcopy(first)]):
        lock["checkpoints"] = unordered
        refused_at(lock, "/checkpoints")


def test_the_run_spec_reader_agrees_on_the_same_members() -> None:
    """The members that the lock reader now checks are the ones a run spec refuses."""
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"w": {"path": "w"}},
        "instances": {
            "x": {
                "component": "w",
                "input_acceptance": {"kind": "sampled", "period": "0"},
            }
        },
        "connections": [],
        "options": {"isolation": "debug"},
    }
    with pytest.raises(ValueError):
        RunSpec.from_document(spec)


def _blank_spec() -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {},
        "instances": {},
        "options": {"isolation": "debug"},
    }


@pytest.mark.parametrize("field", ["network", "names"])
@pytest.mark.parametrize(
    ("value", "element"),
    [(True, ""), (123, ""), ("string", ""), ([""], "/0"), (["a", 123], "/1")],
)
def test_both_declaration_readers_validate_network_package_lists(
    field: str, value: Any, element: str
) -> None:
    for document, reader in (
        (_blank_spec(), RunSpec.from_document),
        (full_lock(), Lock.from_document),
    ):
        package = {
            "package": "sha256:" + "1" * 64,
            "network": ["example.org"],
            "names": ["example.org"],
        }
        document["network"] = {"packages": {"pkg": package}}
        assert reader(document).network["packages"] == {"pkg": package}
        schema_name = "lock" if reader == Lock.from_document else "run-spec"
        schema = read_schema(SPEC / f"schema/awere/schemas/{schema_name}-1.0.json")
        package[field] = value
        with pytest.raises(DeclarationError) as error:
            reader(document)
        assert error.value.pointer == f"/network/packages/pkg/{field}{element}"
        with pytest.raises(ValidationError) as schema_error:
            validate(schema, document)
        assert schema_error.value.pointer == error.value.pointer


@pytest.mark.parametrize(
    ("name", "part"), [("a/b", "a~1b"), ("a~b", "a~0b"), ("a~/b", "a~0~1b")]
)
def test_bad_keys_are_escaped_once(name: str, part: str) -> None:
    for section, value in (
        ("instances", {name: {}}),
        ("components", {name: {"path": "w"}}),
    ):
        document = _blank_spec()
        document[section] = value
        with pytest.raises(DeclarationError) as error:
            RunSpec.from_document(document)
        assert error.value.pointer == f"/{section}/{part}"
    document = _blank_spec()
    document["network"] = {"packages": {name: {"package": "sha256:" + "1" * 64}}}
    with pytest.raises(DeclarationError) as error:
        RunSpec.from_document(document)
    assert error.value.pointer == f"/network/packages/{part}"


def test_run_spec_options_report_errors_in_table_order() -> None:
    document = _blank_spec()
    options = document["options"]
    options.update(timebase=0, checkpoints=[0], recording=False, isolation="no")
    for member in ("timebase", "checkpoints", "recording", "isolation"):
        with pytest.raises(DeclarationError) as error:
            RunSpec.from_document(document)
        assert error.value.pointer == f"/options/{member}" + (
            "/0" if member == "checkpoints" else ""
        )
        del options[member]


@pytest.mark.parametrize("use", ["http_header", "http_query"])
def test_lock_refuses_retired_credential_uses(use: str) -> None:
    lock = full_lock()
    lock["credential_identities"]["old"] = {"use": use, "scope": "test"}
    refused_at(lock, "/credential_identities/old/use")


@pytest.mark.parametrize("version", ["other", "01.0", "1.01", "1.0\n"])
def test_lock_protocol_version_requires_canonical_decimal(version: str) -> None:
    from awere_verify import wire
    from awere_verify.run_lock import read_lock

    lock = full_lock()
    lock["protocol"]["version"] = version
    with pytest.raises(wire.Invalid, match="/protocol/version"):
        read_lock(lock, "lock")
    with pytest.raises(ValidationError) as error:
        validate(read_schema(SPEC / "schema/awere/schemas/lock-1.0.json"), lock)
    assert error.value.pointer == "/protocol/version"
    refused_at(lock, "/protocol/version")


def test_read_lock_keeps_the_digest_of_empty_extension_maps() -> None:
    from dataclasses import replace

    from awere.base.canonical import canonical_bytes, sha256_text

    lock = full_lock()
    lock.update(metadata={}, annotations={})
    parsed = Lock.from_document(lock)
    assert parsed.digest == sha256_text(canonical_bytes(lock))
    assert parsed.canonical_bytes() == canonical_bytes(lock)
    changed = replace(parsed, protocol_version="1.99")
    assert changed.digest == sha256_text(canonical_bytes(changed.to_document()))
    assert changed.digest != parsed.digest


def test_lock_preserves_empty_fixed_arguments_and_requires_a_program() -> None:
    from awere_verify import wire
    from awere_verify.run_lock import read_lock

    document = full_lock()
    name = next(iter(document["instances"]))
    launch = document["instances"][name]["launch"]
    launch["host"] = ["bin/host", "", "--flag"]
    assert Lock.from_document(document).instances[name].launch.host == (
        "bin/host",
        "",
        "--flag",
    )
    assert read_lock(document, "lock") == document
    launch["host"] = []
    refused_at(document, f"/instances/{name}/launch/host")
    with pytest.raises(wire.Invalid, match="/launch/host"):
        read_lock(document, "lock")


def test_parsed_lock_detaches_nested_values_from_its_documents() -> None:
    from awere.base.canonical import canonical_bytes, sha256_text

    document = full_lock()
    name = next(iter(document["instances"]))
    document["instances"][name]["config"] = {"nested": ["kept"]}
    document["injections"][0]["value"] = {"nested": ["injected"]}
    document["annotations"] = {"org.test/tag": {"nested": ["tagged"]}}
    saved = copy.deepcopy(document)
    lock = Lock.from_document(document)
    document["instances"][name]["config"]["nested"][0] = "changed"
    document["injections"][0]["value"]["nested"].clear()
    document["annotations"]["org.test/tag"]["nested"].append("changed")
    assert lock.instances[name].config == {"nested": ["kept"]}
    assert lock.injections[0].value == {"nested": ["injected"]}
    assert lock.annotations == {"org.test/tag": {"nested": ["tagged"]}}
    assert lock.canonical_bytes() == canonical_bytes(saved)
    assert lock.digest == sha256_text(canonical_bytes(saved))
    copy_of_lock: Any = lock.to_document()
    copy_of_lock["instances"][name]["config"]["nested"].clear()
    assert lock.to_document() == saved


@pytest.mark.parametrize("reader", ["framework", "verifier"])
def test_locked_fixed_argument_refuses_nul_at_its_index(reader: str) -> None:
    from awere_verify import wire
    from awere_verify.run_lock import read_lock

    document = full_lock()
    name = next(iter(document["instances"]))
    document["instances"][name]["launch"]["host"] = ["bin/host", "", "a\0b"]
    pointer = f"/instances/{name}/launch/host/2"
    if reader == "framework":
        refused_at(document, pointer)
    else:
        with pytest.raises(wire.Invalid, match=pointer):
            read_lock(document, "lock")

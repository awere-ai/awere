"""The conformance suite's data: package data and its copies of the spec's files."""

from __future__ import annotations

import json
from pathlib import Path

import awere.protocol_conformance
from awere.base.lock.manifest import Manifest
from awere.protocol_conformance import DEFAULT_VECTORS, PROBE_DIRECTORY, all_cases
from tests.support.packing import derived_manifest
from tests.support.sdk_probe import SDK_PROBE

_SPEC = Path(__file__).parents[2] / "spec" / "conformance"


def _normalized(document: dict) -> dict:
    result = Manifest.from_document(document).to_document()
    ports = result["ports"]
    assert isinstance(ports, list)
    result["ports"] = sorted(ports, key=lambda port: port["name"])
    return result


def test_the_probe_manifest_of_the_spec_is_the_packaged_one() -> None:
    packaged = (PROBE_DIRECTORY / "manifest.json").read_bytes()
    assert (_SPEC / "probe-manifest.json").read_bytes() == packaged, (
        "copy spec/conformance/probe-manifest.json over "
        "src/awere/protocol_conformance/probe/manifest.json (or the reverse)"
    )
    assert (_SPEC / "probe.md").is_file()
    # The Python SDK's probe (a test component of the framework) declares exactly the
    # contract's manifest: the one that the SDK derives from the probe class (compared
    # as the framework reads both: defaults written out, ports in name order).
    derived = _normalized(derived_manifest(SDK_PROBE, "awere_probe:Probe"))
    assert _normalized(json.loads(packaged)) == derived


def test_the_packaged_vectors_are_the_specs_host_protocol_vectors() -> None:
    spec = Path(__file__).parents[2] / "spec" / "vectors"
    expected = sorted(path.name for path in spec.glob("host-protocol-1-*.json"))
    assert expected
    assert sorted(path.name for path in DEFAULT_VECTORS.glob("*.json")) == expected
    for name in expected:
        assert (DEFAULT_VECTORS / name).read_bytes() == (spec / name).read_bytes(), (
            f"copy spec/vectors/{name} into src/awere/protocol_conformance/vectors/"
        )


def test_the_default_vectors_and_the_probe_are_inside_the_package() -> None:
    package = Path(awere.protocol_conformance.__file__).resolve().parent
    assert DEFAULT_VECTORS.resolve().parent == package
    assert PROBE_DIRECTORY.resolve().parent == package
    assert any(c.name.startswith("vector/") for c in all_cases(DEFAULT_VECTORS))

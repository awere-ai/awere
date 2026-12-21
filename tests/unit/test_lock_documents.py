"""Manifest and run spec documents of framework contract 1.0 (S2 2.3, S6 6.1, S0 0.6)."""

from __future__ import annotations

import copy
from fractions import Fraction
from typing import Any

import pytest

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.lock.manifest import MANIFEST_FORMAT, Manifest
from awere.base.lock.reading import ANNOTATION_LIMIT, DeclarationError
from awere.lock.runspec import RunSpec
from tests.support.lock_fixtures import instance, manifest, port, run_spec


def _refused(document: object, path: str) -> None:
    with pytest.raises(DeclarationError) as raised:
        Manifest.from_document(document)
    assert raised.value.pointer == path, raised.value


def test_minimal_manifest_applies_the_declared_defaults() -> None:
    parsed = Manifest.from_document(manifest())
    assert parsed.category == "causal"
    assert parsed.driving == "advance"
    assert parsed.duration_source == "declared"
    assert parsed.lookahead == 0
    assert parsed.snapshot is False
    assert parsed.deterministic is True
    assert parsed.retry is None
    assert parsed.credentials == ()
    assert [p.role for p in parsed.ports] == ["data", "data"]
    assert parsed.config_schema.id == "test.config"


def test_manifest_round_trips_with_defaults_written_explicitly() -> None:
    document = manifest(
        lookahead="1/3",
        snapshot=True,
        deterministic=False,
        retry="none",
        credentials=[
            {
                "name": "token",
                "use": "insecure_plaintext",
                "scope": "external-resource",
            },
            {"name": "key", "use": "insecure_plaintext", "scope": "external-resource"},
        ],
        category="causal",
        metadata={"description": "d", "authors": ["a"], "keywords": ["k"]},
        annotations={"org.example-lab/condition": {"arm": 2}},
    )
    parsed = Manifest.from_document(document)
    written = parsed.to_document()
    assert [need.name for need in parsed.credentials] == ["key", "token"]
    assert written["lookahead"] == "1/3"
    assert written["driving"] == "advance"
    assert Manifest.from_document(written) == parsed
    assert Manifest.from_document(written).to_document() == written


def test_manifest_digest_ignores_member_order_and_tracks_content() -> None:
    first = manifest()
    reordered = dict(reversed(list(first.items())))
    assert (
        Manifest.from_document(first).digest()
        == Manifest.from_document(reordered).digest()
    )
    changed = manifest(lookahead="1")
    assert (
        Manifest.from_document(changed).digest()
        != Manifest.from_document(first).digest()
    )
    assert Manifest.from_document(first).digest().startswith("sha256:")


def test_annotations_are_part_of_the_manifest_digest() -> None:
    plain = Manifest.from_document(manifest())
    tagged = Manifest.from_document(manifest(annotations={"org.lab/study": "s1"}))
    assert plain.digest() != tagged.digest()


@pytest.mark.parametrize(
    ("change", "path"),
    [
        ({"format": "awere.unknown-document"}, "/format"),
        ({"version": 0}, "/version"),
        ({"extensions": {}}, "/extensions"),
        ({"category": "monitor"}, "/category"),
        ({"driving": "live"}, "/driving"),
        ({"lookahead": "-1"}, "/lookahead"),
        ({"lookahead": "0.5"}, "/lookahead"),
        ({"snapshot": "yes"}, "/snapshot"),
        ({"retry": "twice"}, "/retry"),
        (
            {
                "credentials": [
                    {
                        "name": "a",
                        "use": "insecure_plaintext",
                        "scope": "external-resource",
                    }
                ]
                * 2
            },
            "/credentials",
        ),
        ({"entry": ""}, "/entry"),
        ({"config_schema": {"id": "x"}}, "/config_schema/version"),
        ({"config_schema": {"id": "x", "version": "1"}}, "/config_schema/version"),
        ({"protocol": {"versions": {}}}, "/protocol/versions"),
        (
            {"protocol": {"versions": {"1": {"minor_min": 2, "minor_max": 1}}}},
            "/protocol/versions/1",
        ),
        (
            {"protocol": {"versions": {"011": {"minor_min": 2, "minor_max": 2}}}},
            "/protocol/versions/011",
        ),
        ({"annotations": {"awere/x": 1}}, "/annotations/awere~1x"),
        ({"annotations": {"noslash": 1}}, "/annotations/noslash"),
        ({"metadata": {"price": "free"}}, "/metadata/price"),
    ],
)
def test_manifest_refuses_unknown_and_malformed_members(
    change: dict[str, JsonValue], path: str
) -> None:
    document = manifest()
    document.update(change)
    _refused(document, path)


def test_manifest_refuses_missing_members_and_bad_ports() -> None:
    document = manifest()
    del document["config_schema"]
    _refused(document, "/config_schema")
    _refused(manifest(ports=[port("a", "in"), port("a", "out")]), "/ports")
    _refused(manifest(ports=[port("a", "sideways")]), "/ports/0/direction")
    _refused(manifest(ports=[port("a", "out", role="control")]), "/ports/0/role")
    _refused(manifest(ports=[port("a.b", "in")]), "/ports/0/name")
    _refused(manifest(ports=[{**port("a", "in"), "extra": 1}]), "/ports/0/extra")


def test_a_reader_names_the_format_and_versions_it_cannot_read() -> None:
    document = manifest(version=7)
    with pytest.raises(DeclarationError) as raised:
        Manifest.from_document(document)
    assert MANIFEST_FORMAT in str(raised.value)
    assert "7" in str(raised.value)
    assert "reads version 1" in str(raised.value)


def test_annotations_are_size_limited_and_preserved_exactly() -> None:
    big = {"org.lab/blob": "x" * (ANNOTATION_LIMIT + 1)}
    _refused(manifest(annotations=big), "/annotations")
    document = manifest(annotations={"org.lab/z": [3, 1], "org.lab/a": {"k": None}})
    assert Manifest.from_document(document).to_document()["annotations"] == {
        "org.lab/z": [3, 1],
        "org.lab/a": {"k": None},
    }


# Run spec ---------------------------------------------------------------------


def _spec(**fields: Any) -> dict[str, Any]:
    return run_spec({"x": instance("a")}, **fields)


def _bad_spec(document: JsonValue, path: str) -> None:
    with pytest.raises(DeclarationError) as raised:
        RunSpec.from_document(document)
    assert raised.value.pointer == path, raised.value


def test_minimal_run_spec_parses_with_defaults() -> None:
    spec = RunSpec.from_document(run_spec({"x": {"component": "a"}}))
    assert spec.options.clock.kind == "logical"
    assert spec.options.failure_preset is None
    assert spec.options.same_instant_order is None
    assert spec.options.seed is None
    assert spec.options.checkpoints == ()
    assert spec.engineering.eager_advance.policy == "never"
    assert spec.instances["x"].launch.cpu == 1
    assert spec.instances["x"].launch.launcher == "local"
    assert spec.instances["x"].config == {}
    assert spec.instances["x"].sampled_period is None


def test_run_spec_reads_every_option_variant() -> None:
    spec = RunSpec.from_document(
        _spec(
            options={
                "timebase": 1000,
                "clock": {"kind": "real_time", "pacing": "1/20"},
                "failure_preset": "strict",
                "end": {
                    "logical_end": "10",
                    "max_messages": {"total": 5, "per_instance": 2},
                    "max_microsteps_per_instant": 100,
                },
                "seed": 3,
                "same_instant_order": {
                    "default": {"kind": "priority", "senders": ["x"]},
                    "receivers": {"x": {"kind": "seeded_shuffle"}},
                },
                "checkpoints": ["5", "1/2"],
                "injections": [
                    {"at": "1", "instance": "x", "port": "in", "value": {"text": "a"}}
                ],
                "watchdog": {"advance": 60, "queue": None},
                "recording": {"messages": "digest"},
                "durability": "strict",
            }
        )
    )
    options = spec.options
    assert options.clock.pacing == Fraction(1, 20)
    assert options.end.max_messages_per_instance == 2
    assert options.checkpoints == (Fraction(1, 2), Fraction(5))
    assert options.same_instant_order is not None
    assert options.seed == 3
    assert options.same_instant_order.default.priority == ("x",)
    assert options.watchdog == {"advance": 60, "queue": None}
    assert options.recording_messages == "digest"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("lab.worker", "1.2.0-rc.1"),
        ("lab-stock", {"component": "lab.worker", "version": "1.2.0-rc.1"}),
        ("lab-stock", {"component": "lab.worker"}),
        ("worker", {"path": "worker"}),
        ("worker", {"digest": "sha256:" + "0" * 64}),
    ],
)
def test_component_forms(key: str, value: JsonValue) -> None:
    document = _spec()
    document["components"] = {key: value}
    document["instances"]["x"]["component"] = key
    spec = RunSpec.from_document(document)
    assert spec.components[key].document(key) == value


@pytest.mark.parametrize(
    ("key", "value", "example"),
    [
        ("lab.worker", {"path": "worker"}, '"lab.worker": "0.1.0"'),
        ("lab.worker", {"digest": "sha256:" + "0" * 64}, '"lab.worker": "0.1.0"'),
        ("lab.worker", {"component": "lab.worker"}, '"lab.worker": "0.1.0"'),
        (
            "lab.worker",
            {"component": "lab.worker", "version": "1.2.0"},
            '"lab.worker": "0.1.0"',
        ),
        ("lab.worker", 1, '"lab.worker": "0.1.0"'),
        ("lab.worker", "latest", '"lab.worker": "0.1.0"'),
        ("worker", "1.2.0", '{"path": "DIR"}'),
        ("worker", {"version": "1.2.0"}, '{"path": "DIR"}'),
    ],
)
def test_component_key_and_value_must_agree(
    key: str, value: JsonValue, example: str
) -> None:
    document = _spec()
    document["components"] = {key: value}
    with pytest.raises(DeclarationError) as error:
        RunSpec.from_document(document)
    assert error.value.pointer == f"/components/{key}"
    assert example in error.value.reason


def test_old_spellings_say_how_to_update_the_spec() -> None:
    document = _spec()
    document["components"] = {"meeting.room": "0.1.0"}
    with pytest.raises(DeclarationError, match="Use the full installed name") as error:
        RunSpec.from_document(document)
    assert error.value.pointer == "/instances/x/component"


@pytest.mark.parametrize("extra", [True, False])
def test_order_reports_the_first_unknown_member(extra: bool) -> None:
    document = _spec()
    document["options"]["same_instant_order"] = {
        "seed": 1,
        **({"extra": 1} if extra else {}),
    }
    with pytest.raises(DeclarationError) as error:
        RunSpec.from_document(document)
    assert error.value.pointer == "/options/same_instant_order/" + (
        "extra" if extra else "seed"
    )
    assert "move the seed" not in error.value.reason


@pytest.mark.parametrize(
    ("change", "path"),
    [
        (
            {
                "options": {
                    "isolation": "debug",
                    "clock": {"kind": "logical", "pacing": "1"},
                }
            },
            "/options/clock/pacing",
        ),
        (
            {
                "options": {
                    "isolation": "debug",
                    "clock": {"kind": "real_time", "pacing": "0"},
                }
            },
            "/options/clock/pacing",
        ),
        (
            {"options": {"isolation": "debug", "clock": {"kind": "wall"}}},
            "/options/clock/kind",
        ),
        (
            {"options": {"isolation": "debug", "failure_preset": "pause"}},
            "/options/failure_preset",
        ),
        (
            {"options": {"isolation": "debug", "end": {"logical_end": "1.5"}}},
            "/options/end/logical_end",
        ),
        (
            {"options": {"isolation": "debug", "end": {"max_messages": {"total": 0}}}},
            "/options/end/max_messages/total",
        ),
        (
            {"options": {"isolation": "debug", "checkpoints": ["1", "1"]}},
            "/options/checkpoints",
        ),
        ({"options": {"isolation": "debug", "timebase": 0}}, "/options/timebase"),
        (
            {"options": {"isolation": "debug", "watchdog": {"boot": 5}}},
            "/options/watchdog/boot",
        ),
        (
            {
                "options": {
                    "isolation": "debug",
                    "same_instant_order": {"default": {"kind": "priority"}},
                }
            },
            "/options/same_instant_order/default",
        ),
        (
            {
                "options": {
                    "isolation": "debug",
                    "same_instant_order": {
                        "default": {"kind": "seeded_shuffle", "senders": []}
                    },
                }
            },
            "/options/same_instant_order/default",
        ),
        (
            {"options": {"isolation": "debug", "seed": -1}},
            "/options/seed",
        ),
        ({"options": {"isolation": "debug", "extensions": {}}}, "/options/extensions"),
        (
            {"engineering": {"eager_advance": {"policy": "threshold"}}},
            "/engineering/eager_advance",
        ),
        ({"engineering": {"log_verbosity": "loud"}}, "/engineering/log_verbosity"),
        ({"connections": [{"from": "x.out", "to": "nobody.in"}]}, "/connections/0"),
        ({"connections": [{"from": "x", "to": "x.in"}]}, "/connections/0/from"),
        ({"annotations": {"awere.core/x": 1}}, "/annotations/awere.core~1x"),
        ({"format": "awere.unknown-document"}, "/format"),
    ],
)
def test_run_spec_refuses_malformed_settings(
    change: dict[str, JsonValue], path: str
) -> None:
    document = _spec()
    document.update(change)
    _bad_spec(document, path)


def test_run_spec_refuses_bad_instances_and_components() -> None:
    for reserved in ("awere", "instance"):
        _bad_spec(run_spec({reserved: instance("a")}), f"/instances/{reserved}")
    document = _spec()
    document["components"] = {"a": {"path": "p", "digest": "sha256:" + "0" * 64}}
    _bad_spec(document, "/components/a")
    document["components"] = {"a": {}}
    _bad_spec(document, "/components/a")
    document["components"] = {}
    _bad_spec(document, "/instances/x/component")
    for change, path in (
        ({"input_acceptance": {"kind": "sampled"}}, "/instances/x/input_acceptance"),
        (
            {"input_acceptance": {"kind": "sampled", "period": "0"}},
            "/instances/x/input_acceptance/period",
        ),
        (
            {"input_acceptance": {"kind": "continuous", "period": "1"}},
            "/instances/x/input_acceptance",
        ),
        (
            {"duration_source": {"kind": "declared", "concurrency_limit": 2}},
            "/instances/x/duration_source/concurrency_limit",
        ),
        ({"launch": {}}, "/instances/x/launch/launcher"),
        (
            {"launch": {"launcher": "local", "resources": {"cpu": 0}}},
            "/instances/x/launch/resources/cpu",
        ),
        ({"watchdog": {"advance": 0}}, "/instances/x/watchdog/advance"),
    ):
        document = _spec()
        document["instances"] = {"x": {**instance("a"), **change}}
        _bad_spec(document, path)


def test_dynamic_groups_parse_and_are_checked_for_form() -> None:
    group = {
        "id": "crowd",
        "component": "a",
        "connections": [{"from": "instance.out", "to": "x.in"}],
        "max_instances": 0,
        "managers": ["x"],
    }
    spec = RunSpec.from_document(_spec(dynamic_instances=[group]))
    assert spec.dynamic_instances[0].max_instances == 0  # planning refuses it (S6 6.6)
    for change, path in (
        (
            {"connections": [{"from": "x.out", "to": "x.in"}]},
            "/dynamic_instances/0/connections/0",
        ),
        (
            {"connections": [{"from": "instance.out", "to": "nobody.in"}]},
            "/dynamic_instances/0/connections/0",
        ),
        ({"extra": []}, "/dynamic_instances/0/extra"),
    ):
        _bad_spec(_spec(dynamic_instances=[{**group, **change}]), path)
    unknown = _spec(dynamic_instances=[{**group, "component": "zzz"}])
    unknown["components"].pop("zzz")
    _bad_spec(unknown, "/dynamic_instances/0/component")


def test_run_spec_documents_are_not_modified_by_reading() -> None:
    document = _spec(options={"checkpoints": ["2", "1"]})
    before = copy.deepcopy(document)
    RunSpec.from_document(document)
    assert canonical_bytes(document) == canonical_bytes(before)


@pytest.mark.parametrize("member", ["protect_data", "private_evidence"])
def test_data_protection_is_neither_a_run_spec_option_nor_a_lock_member(
    member: str,
) -> None:
    from awere.lock.lock import Lock
    from tests.unit.test_lock_reader_rules import full_lock

    _bad_spec(_spec(options={member: True}), f"/options/{member}")
    document = {**full_lock(), member: True}
    with pytest.raises(DeclarationError) as refused:
        Lock.from_document(document)
    assert refused.value.pointer == f"/{member}"


# The host declaration (S2 2.3) ---------------------------------------------------


def test_a_manifest_declares_its_host_command() -> None:
    document = manifest(host={"command": ["bin/host", "--fast"]})
    parsed = Manifest.from_document(document)
    assert parsed.host.command == ("bin/host", "--fast")
    written = parsed.to_document()
    assert written["version"] == 1
    assert written["host"] == {"command": ["bin/host", "--fast"]}
    assert Manifest.from_document(written) == parsed
    assert Manifest.from_document(written).to_document() == written
    # The host is part of the document, hence of the manifest digest.
    assert parsed.digest() != Manifest.from_document(manifest()).digest()


def test_the_host_is_required() -> None:
    document = manifest()
    del document["host"]
    _refused(document, "/host")


@pytest.mark.parametrize("version", [5, 7])
def test_an_unsupported_manifest_version_is_refused_before_other_members(
    version: int,
) -> None:
    document = manifest(version=version)
    del document["host"]
    with pytest.raises(DeclarationError) as raised:
        Manifest.from_document(document)
    assert raised.value.pointer == "/version"
    assert f"version {version}" in str(raised.value)
    assert raised.value.reason == (
        f"version {version} of awere.manifest; this release reads version 1."
    )
    assert "write awere.manifest version 1 as described in S2 2.3" in getattr(
        raised.value, "fix"
    )


def test_an_own_host_manifest_of_an_earlier_version_is_refused() -> None:
    document = manifest(version=0, host={"command": ["bin/host"]})
    with pytest.raises(DeclarationError) as raised:
        Manifest.from_document(document)
    assert raised.value.pointer == "/version"
    assert "reads version 1" in str(raised.value)
    assert "Fix: run `awere-sdk pack" not in str(raised.value)


@pytest.mark.parametrize(
    "command",
    [
        [],
        [""],
        ["/usr/bin/python3"],
        ["../host"],
        ["bin/../host"],
        ["./host"],
        ["bin//host"],
        ["bin/"],
        ["bin\\host"],
        [3],
    ],
)
def test_a_host_program_is_a_plain_relative_path_inside_the_package(
    command: list[Any],
) -> None:
    with pytest.raises(DeclarationError) as raised:
        Manifest.from_document(manifest(host={"command": command}))
    assert raised.value.pointer.startswith("/host/command")


def test_the_host_declaration_has_no_other_member() -> None:
    _refused(manifest(host={"command": ["h"], "env": {}}), "/host/env")
    _refused(manifest(host={}), "/host/command")
    _refused(manifest(host=["h"]), "/host")


def test_host_command_preserves_an_empty_fixed_argument() -> None:
    document = manifest(host={"command": ["bin/host", "", "--fast"]})
    parsed = Manifest.from_document(document)
    assert parsed.host.command == ("bin/host", "", "--fast")
    assert parsed.to_document()["host"] == document["host"]


def test_manifest_fixed_argument_refuses_nul_at_its_index() -> None:
    _refused(
        manifest(host={"command": ["bin/host", "", "a\0b"]}),
        "/host/command/2",
    )

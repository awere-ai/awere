"""Planning: run spec to lock, every refusal and notice of S6 6.6."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import replace
from fractions import Fraction
from typing import Any, cast

import pytest

from awere.base.canonical import JsonValue, canonical_bytes, sha256_text
from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.base.refusal import Refusal, RefusalClass
from awere.lock.lock import Lock
from awere.lock.planning import PlanResult, plan
from awere.lock.resolver import (
    CURRENT_SUPPORT,
    FrameworkSupport,
    KnownBadEntry,
    KnownBadList,
    NoKnownBad,
    ResolutionError,
)
from awere.lock.runspec import RunSpec
from tests.support.lock_fixtures import (
    SPEC_SUPPORT,
    StubResolver,
    digest_of,
    instance,
    manifest,
    port,
    run_spec,
    stub_resolver,
)

VALIDITY = RefusalClass.VALIDITY
ENGINEERING = RefusalClass.ENGINEERING
REAL: dict[str, JsonValue] = {
    "target": "real",
    "timeout": "30",
    "limits": {"requests": "none", "bytes": "none"},
    "side_effects": False,
}
"""The members that every `real` route states (S9 9.6.2 item 5) but its time."""


def planned(
    instances: dict[str, dict[str, JsonValue]],
    *,
    connections: Sequence[tuple[str, str]] = (),
    options: dict[str, JsonValue] | None = None,
    resolver: StubResolver | None = None,
    support: FrameworkSupport = SPEC_SUPPORT,
    known_bad: KnownBadList | None = None,
    **extra: Any,
) -> PlanResult:
    """Plan with component `pkg/<alias>`; unspecified aliases get the default manifest."""
    resolver = resolver or stub_resolver()
    for alias in {str(i["component"]) for i in instances.values()}:
        if f"pkg/{alias}" not in resolver.components:
            resolver.add_component(f"pkg/{alias}", manifest())
    spec = RunSpec.from_document(
        run_spec(instances, connections=list(connections), options=options, **extra)
    )
    return plan(
        spec,
        resolver,
        support=support,
        known_bad=known_bad,
        seed_source=lambda: 7,
    )


def codes(result: PlanResult) -> list[str]:
    return [refusal.code for refusal in result.refusals]


def notice_codes(result: PlanResult) -> list[str]:
    return [notice.code for notice in result.notices]


def only_refusal(result: PlanResult, code: str) -> Refusal:
    assert result.lock is None
    assert codes(result) == [code], [str(r) for r in result.refusals]
    return result.refusals[0]


def pair(
    sender: tuple[str, str] = ("test.msg", "1.0"),
    receiver: tuple[str, str] = ("test.msg", "1.0"),
) -> PlanResult:
    resolver = stub_resolver(
        tx=manifest([port("out", "out", schema=sender[0], version=sender[1])]),
        rx=manifest([port("in", "in", schema=receiver[0], version=receiver[1])]),
    )
    return planned(
        {"a": instance("tx"), "b": instance("rx")},
        connections=[("a.out", "b.in")],
        resolver=resolver,
    )


# Resolution and defaults ---------------------------------------------------------


def test_minimal_run_resolves_to_a_lock_with_every_default_explicit() -> None:
    result = planned({"x": instance("a")})
    assert result.ok and result.refusals == ()
    lock = result.lock
    assert lock is not None
    assert lock.clock == "logical" and lock.pacing is None
    assert lock.timebase == 10**9
    assert lock.failure_preset == "hold"
    assert lock.recording_messages == "full"
    assert lock.durability == "consistent_prefix"
    assert lock.same_instant_order.seed == 7
    assert lock.same_instant_order.default.kind == "seeded_shuffle"
    assert (lock.end.logical_end, lock.checkpoints, lock.injections) == (None, (), ())
    inst = lock.instances["x"]
    assert inst.run_ending is False
    assert inst.sampled_period is None
    assert inst.retry == "single_step"
    assert inst.credentials == {}
    assert inst.duration_source == "declared" and inst.concurrency_limit is None
    assert inst.lookahead.ticks == 0
    assert inst.watchdog == {
        "launch": 600,
        "queue": None,
        "initialize": 600,
        "restore": 1800,
        "advance": 3600,
        "capture": 1800,
        "close": 300,
        "transfer_progress": 300,
    }
    assert inst.launch.package_digest == inst.component.package_digest
    assert inst.launch.cpu == 1 and inst.launch.gpu == 0
    assert inst.config == {"name": "x", "scale": 1}  # the schema default is applied
    assert lock.protocol_version == "1.0" and lock.protocol_features == ()


def test_lock_names_components_by_cited_object_and_manifest_and_schemas_by_digest() -> (
    None
):
    resolver = stub_resolver(a=manifest())
    result = planned({"x": instance("a")}, resolver=resolver)
    lock = result.lock
    assert lock is not None
    resolved = resolver.components["pkg/a"]
    assert lock.instances["x"].component.package_digest == resolved.package_digest
    assert lock.instances["x"].component.manifest == sha256_text(
        canonical_bytes(resolved.manifest)
    )
    assert set(lock.schemas) == {"test.config@1.0", "test.msg@1.0"}
    assert all(d.startswith("sha256:") for d in lock.schemas.values())


def test_components_can_be_named_by_digest() -> None:
    resolver = stub_resolver()
    cited_object = resolver.add_component("pkg/a", manifest())
    document = run_spec({"x": instance("a")})
    document["components"] = {"a": {"digest": cited_object}}
    result = plan(RunSpec.from_document(document), resolver, seed_source=lambda: 1)
    assert result.ok


def test_a_role_is_an_unknown_member_of_a_manifest_and_a_run_spec() -> None:
    """Roles are not framework concepts: `role` is refused like any unknown member."""
    with pytest.raises(DeclarationError, match="role"):
        Manifest.from_document(manifest(role="agent"))
    with pytest.raises(DeclarationError, match="role") as caught:
        RunSpec.from_document(run_spec({"x": instance("a", role="agent")}))

    assert "Accepted members: " in caught.value.fix and "run_ending" in caught.value.fix


def test_run_level_settings_are_made_explicit() -> None:
    result = planned(
        {"x": instance("a", run_ending=True)},
        options={
            "end": {"logical_end": "10", "max_messages": {"total": 5}},
            "checkpoints": ["5", "2"],
            "recording": {"messages": "digest"},
            "durability": "strict",
            "failure_preset": "strict",
            "seed": 99,
            "watchdog": {"advance": 100},
        },
    )
    lock = result.lock
    assert lock is not None
    assert lock.end.logical_end is not None and lock.end.logical_end.ticks == 10 * 10**9
    assert lock.end.max_messages_total == 5
    assert [c.seconds for c in lock.checkpoints] == [2, 5]
    assert lock.recording_messages == "digest" and lock.durability == "strict"
    assert lock.failure_preset == "strict"
    assert lock.same_instant_order.seed == 99
    assert lock.instances["x"].watchdog["advance"] == 100
    assert lock.instances["x"].watchdog["launch"] == 600


def test_instance_watchdog_overrides_the_run_default() -> None:
    result = planned(
        {"x": instance("a", watchdog={"advance": 5, "queue": 9})},
        options={"watchdog": {"advance": 100, "close": 7}},
    )
    assert result.lock is not None
    watchdog = result.lock.instances["x"].watchdog
    assert (watchdog["advance"], watchdog["queue"], watchdog["close"]) == (5, 9, 7)


def test_the_order_seed_is_chosen_at_planning_when_absent() -> None:
    spec = RunSpec.from_document(run_spec({"x": instance("a")}))
    resolver = stub_resolver(a=manifest())
    first = plan(spec, resolver)
    second = plan(spec, resolver)
    assert first.lock is not None and second.lock is not None
    assert first.lock.same_instant_order.seed != second.lock.same_instant_order.seed
    assert first.lock.digest != second.lock.digest


# Digest, round trip, engineering ----------------------------------------------------


def _two_instance_run(**fields: Any) -> PlanResult:
    return planned(
        {"x": instance("a"), "y": instance("b")},
        connections=[("x.out", "y.in")],
        **fields,
    )


def test_lock_round_trips_and_its_digest_is_stable() -> None:
    result = _two_instance_run(
        options={"end": {"logical_end": "3/7"}, "checkpoints": ["1/3"]}
    )
    assert result.lock is not None
    document = result.lock.to_document()
    again = Lock.from_document(copy.deepcopy(document))
    assert again == result.lock
    assert again.to_document() == document
    assert again.digest == result.lock.digest
    assert result.lock.digest == sha256_text(canonical_bytes(document))
    reordered = dict(reversed(list(document.items())))
    assert Lock.from_document(reordered).digest == result.lock.digest
    assert _two_instance_run().lock is not None


def test_the_digest_changes_with_every_causal_input() -> None:
    base = _two_instance_run().lock
    assert base is not None
    other_config = planned(
        {"x": instance("a", config={"name": "other"}), "y": instance("b")},
        connections=[("x.out", "y.in")],
    ).lock
    other_end = _two_instance_run(options={"end": {"logical_end": "2"}}).lock
    other_order = _two_instance_run(options={"seed": 8}).lock
    digests = {
        lock.digest for lock in (base, other_config, other_end, other_order) if lock
    }
    assert len(digests) == 4


def test_engineering_settings_are_outside_the_lock_and_its_digest() -> None:
    base = _two_instance_run()
    tuned = _two_instance_run(
        engineering={
            "eager_advance": {"policy": "threshold", "delta_min": "1/10"},
            "workers": 8,
        }
    )
    assert base.lock is not None and tuned.lock is not None
    assert base.lock.digest == tuned.lock.digest
    assert base.engineering.to_document() == {"eager_advance": {"policy": "never"}}
    assert tuned.engineering.to_document() == {
        "eager_advance": {"policy": "threshold", "delta_min": "1/10"},
        "workers": 8,
    }
    text = canonical_bytes(base.lock.to_document()).decode()
    assert "eager_advance" not in text and "workers" not in text


@pytest.mark.parametrize(
    "setting", ["connections", "log_verbosity", "object_cache", "listen"]
)
def test_engineering_settings_that_nothing_uses_are_refused(setting: str) -> None:
    """A setting that does nothing is not accepted until it works."""
    document = run_spec({"x": instance("a")}, engineering={setting: 1})
    with pytest.raises(DeclarationError) as refused:
        RunSpec.from_document(document)
    assert refused.value.pointer == f"/engineering/{setting}"


def test_annotations_and_metadata_are_carried_into_the_digest() -> None:
    base = _two_instance_run()
    tagged = _two_instance_run(
        annotations={"org.lab/arm": "B"}, metadata={"description": "pilot"}
    )
    assert base.lock is not None and tagged.lock is not None
    assert tagged.lock.annotations == {"org.lab/arm": "B"}
    assert tagged.lock.digest != base.lock.digest
    assert Lock.from_document(tagged.lock.to_document()) == tagged.lock


def test_a_lock_reader_refuses_tampering() -> None:
    result = _two_instance_run(options={"end": {"logical_end": "1/3"}})
    assert result.lock is not None
    document: Any = result.lock.to_document()
    bad = copy.deepcopy(document)
    bad["end"]["logical_end"]["ticks"] += 1
    with pytest.raises(DeclarationError, match="ticks"):
        Lock.from_document(bad)
    extra = copy.deepcopy(document)
    extra["extensions"] = {}
    with pytest.raises(DeclarationError):
        Lock.from_document(extra)
    dangling = copy.deepcopy(document)
    dangling["connections"][0]["to"] = "ghost.in"
    with pytest.raises(DeclarationError, match="ghost"):
        Lock.from_document(dangling)
    wrong = copy.deepcopy(document)
    wrong["version"] = 6
    with pytest.raises(DeclarationError, match="reads version 1"):
        Lock.from_document(wrong)


def test_lock_reader_refuses_concurrency_limit_for_declared_duration() -> None:
    result = planned({"x": instance("a")})
    assert result.lock is not None
    document: Any = result.lock.to_document()
    assert document["instances"]["x"]["duration_source"]["kind"] == "declared"
    document["instances"]["x"]["duration_source"]["concurrency_limit"] = 2

    with pytest.raises(DeclarationError) as raised:
        Lock.from_document(document)
    assert raised.value.pointer == "/instances/x/duration_source/concurrency_limit"


# Timebase ---------------------------------------------------------------------------


def test_timebase_extends_to_the_lcm_of_declared_denominators() -> None:
    resolver = stub_resolver(a=manifest(lookahead="1/3"), b=manifest(lookahead="1/7"))
    result = planned(
        {"x": instance("a"), "y": instance("b")},
        resolver=resolver,
        options={"end": {"logical_end": "5/9"}},
    )
    assert result.lock is not None
    assert result.lock.timebase == 63 * 10**9
    assert result.lock.instances["x"].lookahead.ticks == 21 * 10**9
    assert result.lock.instances["x"].lookahead.seconds == Fraction(1, 3)


def test_explicit_timebase_rounds_up_and_the_lock_records_both_values() -> None:
    resolver = stub_resolver(a=manifest(lookahead="1/3"))
    result = planned({"x": instance("a")}, resolver=resolver, options={"timebase": 10})
    assert result.lock is not None
    lookahead = result.lock.instances["x"].lookahead
    assert result.lock.timebase == 10
    assert (lookahead.seconds, lookahead.ticks) == (Fraction(1, 3), 4)
    document: Any = result.lock.to_document()
    assert document["instances"]["x"]["lookahead"] == {"seconds": "1/3", "ticks": 4}


def test_timebase_range_shorter_than_the_end_time_is_an_engineering_refusal() -> None:
    result = planned(
        {"x": instance("a")}, options={"end": {"logical_end": "20000000000"}}
    )
    refusal = only_refusal(result, "timebase_range")
    assert refusal.refusal_class is ENGINEERING


def test_timebase_range_shorter_than_a_year_without_an_end_time() -> None:
    resolver = stub_resolver(a=manifest(lookahead="1/1000000007"))
    result = planned({"x": instance("a")}, resolver=resolver)
    assert only_refusal(result, "timebase_range").refusal_class is ENGINEERING


def test_an_explicit_timebase_skips_the_range_check_but_not_overflow() -> None:
    ok = planned(
        {"x": instance("a")},
        options={"timebase": 10**9, "end": {"logical_end": "20000000000"}},
    )
    refusal = only_refusal(ok, "timebase_overflow")
    assert refusal.refusal_class is ENGINEERING
    fine = planned({"x": instance("a")}, options={"timebase": 10**9})
    assert fine.ok


# Schema compatibility -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("sender", "receiver", "compatible"),
    [
        (("test.msg", "1.0"), ("test.msg", "1.0"), True),
        (("test.msg", "1.0"), ("test.msg", "1.2"), True),
        (("test.msg", "1.1"), ("test.msg", "1.1"), True),
        (("test.msg", "1.2"), ("test.msg", "1.0"), False),
        (("test.msg", "1.0"), ("test.msg", "2.0"), False),
        (("test.msg", "2.0"), ("test.msg", "1.0"), False),
        (("test.msg", "1.0"), ("test.other", "1.0"), False),
    ],
)
def test_schema_compatibility_per_connection(
    sender: tuple[str, str], receiver: tuple[str, str], compatible: bool
) -> None:
    result = pair(sender, receiver)
    if compatible:
        assert result.ok, [str(r) for r in result.refusals]
    else:
        refusal = only_refusal(result, "schema_incompatible")
        assert refusal.refusal_class is VALIDITY
        assert "a.out" in refusal.stopped and refusal.fix


def _msg(
    version: str, fields: dict[str, JsonValue], **definitions: JsonValue
) -> dict[str, JsonValue]:
    return {
        "format": "awere.schema",
        "format_version": 1,
        "id": "test.msg",
        "version": version,
        "root": {"type": "Msg"},
        "types": {"Msg": {"type": "struct", "fields": fields}, **definitions},
    }


def _minor_pair(older: dict[str, JsonValue], newer: dict[str, JsonValue]) -> PlanResult:
    resolver = stub_resolver(
        tx=manifest([port("out", "out", version=str(older["version"]))]),
        rx=manifest([port("in", "in", version=str(newer["version"]))]),
    )
    resolver.add_schema(older)
    resolver.add_schema(newer)
    return planned(
        {"a": instance("tx"), "b": instance("rx")},
        connections=[("a.out", "b.in")],
        resolver=resolver,
    )


_TEXT: dict[str, JsonValue] = {"type": "string", "pattern": "[a-z]+", "min_length": 1}


@pytest.mark.parametrize(
    "newer",
    [
        {"text": _TEXT, "more": {"type": "int", "optional": True}},
        {"text": {**_TEXT, "description": "now documented"}},
        {
            "text": _TEXT,
            "tags": {"type": "enum", "values": ["a", "b"], "optional": True},
        },
    ],
)
def test_a_newer_minor_that_only_adds_is_accepted(newer: dict[str, JsonValue]) -> None:
    result = _minor_pair(_msg("1.0", {"text": _TEXT}), _msg("1.1", newer))
    assert result.ok, [str(r) for r in result.refusals]


@pytest.mark.parametrize(
    ("newer", "reason"),
    [
        ({"text": {"type": "int"}}, "/types/Msg/fields/text: the type changes"),
        ({}, "/types/Msg/fields/text: the field is removed"),
        (
            {"text": {**_TEXT, "pattern": "[a-z]*"}},
            "/types/Msg/fields/text: the constraints change",
        ),
        (
            {"text": {"type": "string", "pattern": "[a-z]+"}},
            "/types/Msg/fields/text: the constraints change",
        ),
        (
            {"text": _TEXT, "more": {"type": "int"}},
            "/types/Msg/fields/more: a new field must be optional",
        ),
        (
            {"text": {**_TEXT, "optional": True}},
            "/types/Msg/fields/text: optional changes",
        ),
    ],
)
def test_a_newer_minor_that_changes_more_is_refused(
    newer: dict[str, JsonValue], reason: str
) -> None:
    result = _minor_pair(_msg("1.0", {"text": _TEXT}), _msg("1.1", newer))
    refusal = only_refusal(result, "schema_incompatible")
    assert refusal.refusal_class is VALIDITY
    assert "a.out" in refusal.stopped and "test.msg 1.1" in refusal.stopped
    assert (
        "is not a valid minor of test.msg 1.0" in refusal.why and reason in refusal.why
    )
    assert "new major version" in refusal.fix


def test_the_minor_check_follows_names_enums_and_unions() -> None:
    enum = {"type": "enum", "values": ["a", "b"]}
    union = {
        "type": "union",
        "by": "kind",
        "variants": {"x": {"fields": {"n": {"type": "int"}}}},
    }
    fields: dict[str, JsonValue] = {"e": {"type": "E"}, "u": {"type": "U"}}
    older = _msg("1.0", fields, E=enum, U=union)
    wider = _msg(
        "1.1",
        fields,
        E={"type": "enum", "values": ["a", "b", "c"]},
        U={
            **union,
            "variants": {
                "x": {
                    "fields": {
                        "n": {"type": "int"},
                        "m": {"type": "int", "optional": True},
                    }
                },
                "y": {"fields": {"required": {"type": "string"}}},
            },
        },
    )
    assert _minor_pair(older, wider).ok
    narrower = _msg("1.1", fields, E={"type": "enum", "values": ["a"]}, U=union)
    result = _minor_pair(older, narrower)
    assert (
        "/types/E: the values b are removed"
        in only_refusal(result, "schema_incompatible").why
    )
    fewer = _msg("1.1", fields, E=enum, U={**union, "variants": {"z": {"fields": {}}}})
    result = _minor_pair(older, fewer)
    assert (
        "/types/U/variants/x: the variant is removed"
        in only_refusal(result, "schema_incompatible").why
    )
    renamed = _msg("1.1", fields, E=enum, U={**union, "by": "type"})
    result = _minor_pair(older, renamed)
    assert "/types/U/by" in only_refusal(result, "schema_incompatible").why


def test_the_same_version_and_older_receivers_are_not_compared() -> None:
    """Only a receiver with a newer minor is compared; a sender above the receiver is
    refused by the version rule alone."""
    result = _minor_pair(
        _msg("1.1", {"text": _TEXT}), _msg("1.0", {"text": {"type": "int"}})
    )
    refusal = only_refusal(result, "schema_incompatible")
    assert "valid minor" not in refusal.why


def test_connection_structure_is_checked() -> None:
    resolver = stub_resolver(a=manifest())
    cases = {
        ("x.in", "y.in"): "input port",
        ("x.out", "y.out"): "output port",
        ("x.nothing", "y.in"): "no port",
        ("x.out", "x.in"): "different instances",
    }
    for connection, text in cases.items():
        result = planned(
            {"x": instance("a"), "y": instance("a")},
            connections=[connection],
            resolver=resolver,
        )
        refusal = only_refusal(result, "connection_invalid")
        assert text in refusal.why, refusal


# Clock, failure preset, real components -----------------------------------------------


def _real(**fields: Any) -> StubResolver:
    return stub_resolver(
        robot=manifest(
            driving="real", protocol={**_PROTOCOL, "features": ["real_component"]}
        ),
        **{"sim": manifest(**fields)},
    )


_PROTOCOL: dict[str, JsonValue] = {
    "versions": {"1": {"minor_min": 0, "minor_max": 0}},
    "features": [],
}


def test_real_component_in_a_logical_run_is_a_validity_refusal() -> None:
    result = planned({"r": instance("robot")}, resolver=_real())
    refusal = only_refusal(result, "real_component_in_logical_run")
    assert refusal.refusal_class is VALIDITY


def test_real_component_in_a_real_time_run_is_accepted_and_defaults_to_unattended() -> (
    None
):
    result = planned(
        {"r": instance("robot"), "s": instance("sim")},
        resolver=_real(),
        options={"clock": {"kind": "real_time"}},
    )
    assert result.lock is not None
    assert result.lock.failure_preset == "unattended"
    assert result.lock.protocol_features == ("real_component",)
    assert result.lock.pacing is not None and result.lock.pacing.seconds == Fraction(
        1, 10
    )


def test_hold_in_a_real_time_run_with_a_real_component_is_an_engineering_refusal() -> (
    None
):
    result = planned(
        {"r": instance("robot")},
        resolver=_real(),
        options={"clock": {"kind": "real_time"}, "failure_preset": "hold"},
    )
    refusal = only_refusal(result, "hold_with_real_component")
    assert refusal.refusal_class is ENGINEERING
    assert "unattended" in refusal.fix and "strict" in refusal.fix


@pytest.mark.parametrize("preset", ["unattended", "strict"])
def test_other_presets_are_allowed_with_a_real_component(preset: str) -> None:
    result = planned(
        {"r": instance("robot")},
        resolver=_real(),
        options={"clock": {"kind": "real_time"}, "failure_preset": preset},
    )
    assert result.lock is not None and result.lock.failure_preset == preset


def test_hold_remains_the_default_without_a_real_component() -> None:
    result = planned(
        {"s": instance("sim")},
        resolver=_real(),
        options={"clock": {"kind": "real_time"}},
    )
    assert result.lock is not None and result.lock.failure_preset == "hold"
    explicit = planned(
        {"s": instance("sim")},
        resolver=_real(),
        options={"clock": {"kind": "real_time"}, "failure_preset": "hold"},
    )
    assert explicit.ok


def test_real_time_pacing_defaults_to_the_smallest_positive_lookahead_or_period() -> (
    None
):
    resolver = stub_resolver(a=manifest(lookahead="1/4"), b=manifest(lookahead="0"))
    options: dict[str, JsonValue] = {"clock": {"kind": "real_time"}}
    result = planned(
        {
            "x": instance("a"),
            "y": instance("b", input_acceptance={"kind": "sampled", "period": "1/8"}),
        },
        resolver=resolver,
        options=options,
    )
    assert result.lock is not None and result.lock.pacing is not None
    assert result.lock.pacing.seconds == Fraction(1, 8)
    explicit = planned(
        {"x": instance("a")},
        resolver=resolver,
        options={"clock": {"kind": "real_time", "pacing": "1/2"}},
    )
    assert explicit.lock is not None and explicit.lock.pacing is not None
    assert explicit.lock.pacing.seconds == Fraction(1, 2)
    assert explicit.lock.pacing.ticks == 5 * 10**8


# Retry --------------------------------------------------------------------------------


def _retry_of(resolver: StubResolver, **fields: Any) -> str:
    result = planned({"x": instance("a", **fields)}, resolver=resolver)
    assert result.lock is not None, [str(r) for r in result.refusals]
    return result.lock.instances["x"].retry


def test_retry_default_resolution() -> None:
    assert _retry_of(stub_resolver(a=manifest())) == "single_step"
    assert _retry_of(stub_resolver(a=manifest(deterministic=False))) == "none"
    assert _retry_of(stub_resolver(a=manifest(retry="none"))) == "none"


def test_retry_may_be_lowered_to_none_but_never_raised_above_the_manifest() -> None:
    """S6 6.3.2 allows an override to `none` only."""
    assert _retry_of(stub_resolver(a=manifest()), retry="none") == "none"
    assert (
        _retry_of(stub_resolver(a=manifest(deterministic=False)), retry="none")
        == "none"
    )
    for resolver in (
        stub_resolver(a=manifest(deterministic=False)),
        stub_resolver(a=manifest(retry="none")),
    ):
        refused = planned({"x": instance("a", retry="single_step")}, resolver=resolver)
        assert refused.lock is None
        assert only_refusal(refused, "retry_above_manifest").refusal_class is VALIDITY


# Protocol -----------------------------------------------------------------------------


def test_a_component_with_no_supported_protocol_version_is_refused() -> None:
    old = manifest(protocol={"versions": {"10": {"minor_min": 0, "minor_max": 12}}})
    result = planned({"x": instance("a")}, resolver=stub_resolver(a=old))
    refusal = only_refusal(result, "version_unsupported")
    assert refusal.refusal_class is ENGINEERING
    newer_minor = manifest(
        protocol={"versions": {"1": {"minor_min": 3, "minor_max": 4}}}
    )
    only_refusal(
        planned({"x": instance("a")}, resolver=stub_resolver(a=newer_minor)),
        "version_unsupported",
    )


def test_a_component_needing_a_feature_its_manifest_lacks_is_refused() -> None:
    result = planned(
        {"x": instance("a")},
        resolver=stub_resolver(a=manifest(duration_source="measured")),
    )
    refusal = only_refusal(result, "protocol_feature_unsupported")
    assert refusal.refusal_class is ENGINEERING and "measured" in refusal.stopped


def test_a_feature_the_framework_lacks_is_refused() -> None:
    measured = manifest(
        duration_source="measured", protocol={**_PROTOCOL, "features": ["measured"]}
    )
    resolver = stub_resolver(a=measured)
    assert planned({"x": instance("a")}, resolver=resolver).ok
    limited = FrameworkSupport(versions={1: (0, 0)}, features=frozenset())
    result = planned({"x": instance("a")}, resolver=resolver, support=limited)
    refusal = only_refusal(result, "protocol_feature_unsupported")
    assert "framework" in refusal.why


def test_measured_components_are_planned_and_real_components_refused() -> None:
    """S5 5.6.1: support measured duration and refuse real components."""
    measured = stub_resolver(
        a=manifest(
            protocol={**_PROTOCOL, "features": ["measured"]},
            duration_source="measured",
        )
    )
    assert planned({"x": instance("a")}, resolver=measured, support=CURRENT_SUPPORT).ok
    real = stub_resolver(
        a=manifest(
            protocol={**_PROTOCOL, "features": ["real_component"]}, driving="real"
        )
    )
    options: dict[str, JsonValue] = {"clock": {"kind": "real_time"}}
    result = planned(
        {"x": instance("a")}, resolver=real, options=options, support=CURRENT_SUPPORT
    )
    refusal = only_refusal(result, "protocol_feature_unsupported")
    assert refusal.refusal_class is ENGINEERING
    assert "does not implement real_component" in refusal.why
    assert "real components are not implemented" in refusal.fix
    # The specification's planner accepts it.
    assert planned({"x": instance("a")}, resolver=real, options=options).ok


def test_planner_supports_the_features_available_to_runs() -> None:
    """S5 5.6.1 excludes the staging store and real components from planning."""
    assert CURRENT_SUPPORT.features == {"wake_on", "measured", "directed_delivery"}


def test_the_lock_records_the_common_protocol_version_and_required_features() -> None:
    wide = {
        "versions": {"1": {"minor_min": 0, "minor_max": 3}},
        "features": ["measured"],
    }
    resolver = stub_resolver(
        a=manifest(protocol=wide, duration_source="measured"), b=manifest(protocol=wide)
    )
    support = FrameworkSupport({1: (0, 2)}, frozenset({"measured"}))
    result = planned(
        {
            "x": instance(
                "a", duration_source={"kind": "measured", "concurrency_limit": 2}
            ),
            "y": instance("b"),
        },
        resolver=resolver,
        support=support,
    )
    assert result.lock is not None
    assert result.lock.protocol_version == "1.2"
    assert result.lock.protocol_features == ("measured",)
    assert result.lock.instances["x"].concurrency_limit == 2
    assert result.lock.instances["x"].duration_source == "measured"


def test_the_duration_source_comes_from_the_manifest() -> None:
    result = planned(
        {"x": instance("a", duration_source={"kind": "measured"})},
        resolver=stub_resolver(a=manifest()),
    )
    assert only_refusal(result, "duration_source_mismatch").refusal_class is VALIDITY


def test_a_measured_component_with_a_declared_route_is_refused() -> None:
    """S4 4.5.6: `route_time_unprovable`; a measured route and a declared component are not refused for it."""
    wide = {
        "versions": {"1": {"minor_min": 0, "minor_max": 3}},
        "features": ["measured"],
    }
    anything = [{"name": "*", "optional": True}]
    resolver = stub_resolver(
        a=manifest(
            protocol=wide, duration_source="measured", version=1, network=anything
        ),
        b=manifest(protocol=wide, version=1, network=anything),
    )
    support = FrameworkSupport({1: (0, 2)}, frozenset({"measured"}))
    network: dict[str, JsonValue] = {
        "routes": {
            "slow.test": {
                **REAL,
                "duration_source": {"kind": "declared", "duration": "1/2"},
            },
            "live.test": {**REAL, "duration_source": {"kind": "measured"}},
        }
    }
    result = planned(
        {
            "x": instance(
                "a",
                duration_source={"kind": "measured"},
                network=["live.test", "slow.test"],
            ),
            "y": instance("b", network=["slow.test"]),
        },
        resolver=resolver,
        support=support,
        network=network,
    )
    found = [r for r in result.refusals if r.code == "route_time_unprovable"]
    assert [r.stopped for r in found] == ["instance x network slow.test"]
    assert found[0].refusal_class is VALIDITY
    assert set(codes(result)) == {"route_time_unprovable"}


# Isolation, credentials ---------------------------------------------------------------------


def test_isolation_is_locked_and_a_level_not_built_is_refused() -> None:
    """Every instance has its requested level in the lock; `debug` and L2 are built."""
    lock = planned({"x": instance("a")}).lock
    assert lock is not None
    locked: Any = lock.to_document()
    assert locked["instances"]["x"]["isolation"] == "debug"
    result = planned({"x": instance("a", isolation="L3")})
    assert [refusal.code for refusal in result.refusals] == ["isolation_unavailable"]
    lock = planned({"x": instance("a", isolation="L2")}).lock
    assert lock is not None and lock.instances["x"].isolation == "L2"


def test_credential_grant_outside_the_manifest_needs_is_a_validity_refusal() -> None:
    resolver = stub_resolver(
        a=manifest(
            credentials=[
                {
                    "name": "api-key",
                    "use": "insecure_plaintext",
                    "scope": "external-resource",
                }
            ]
        )
    )
    bad = planned(
        {
            "x": instance(
                "a",
                credentials={"api-key": "api-key", "other": "api-key"},
                allow_insecure_credentials=True,
            )
        },
        resolver=resolver,
        credential_identities={
            "api-key": {"use": "insecure_plaintext", "scope": "external-resource"}
        },
    )
    refusal = only_refusal(bad, "credential_need_not_declared")
    assert refusal.refusal_class is VALIDITY and "other" in refusal.stopped
    good = planned(
        {
            "x": instance(
                "a", credentials={"api-key": "api-key"}, allow_insecure_credentials=True
            )
        },
        resolver=resolver,
        credential_identities={
            "api-key": {"use": "insecure_plaintext", "scope": "external-resource"}
        },
    )
    assert good.lock is not None and good.lock.instances["x"].credentials == {
        "api-key": "api-key"
    }
    none = planned({"x": instance("a")}, resolver=resolver)
    only_refusal(none, "credential_grant_missing")


# Known-bad list ---------------------------------------------------------------------------


class _Bad:
    def __init__(self, policy: str) -> None:
        self.policy = policy
        self.asked: list[str] = []
        self.versions: list[str] = []

    def lookup(
        self, package_digest: str, framework_version: str
    ) -> KnownBadEntry | None:
        self.asked.append(package_digest)
        self.versions.append(framework_version)
        return KnownBadEntry(self.policy, "loses messages", "upgrade the SDK")


def test_known_bad_refuse_policy_refuses_and_warn_policy_notices() -> None:
    refuse = planned({"x": instance("a")}, known_bad=_Bad("refuse"))
    refusal = only_refusal(refuse, "known_bad_refused")
    assert refusal.refusal_class is VALIDITY and refusal.fix == "upgrade the SDK"
    warn = planned({"x": instance("a")}, known_bad=_Bad("warn"))
    assert warn.ok and "known_bad_warn" in notice_codes(warn)
    assert planned({"x": instance("a")}, known_bad=NoKnownBad()).ok
    assert "known_bad_warn" not in notice_codes(planned({"x": instance("a")}))


def test_known_bad_matches_the_locked_package_digest_and_the_framework_version() -> (
    None
):
    bad = _Bad("warn")
    resolver = stub_resolver(a=manifest())
    result = planned({"x": instance("a")}, resolver=resolver, known_bad=bad)
    assert bad.asked == [resolver.components["pkg/a"].package_digest]
    assert bad.versions == [SPEC_SUPPORT.framework_version]
    assert result.ok
    other = _Bad("warn")
    planned(
        {"x": instance("a")},
        resolver=resolver,
        known_bad=other,
        support=FrameworkSupport(SPEC_SUPPORT.versions, SPEC_SUPPORT.features, "0.9.0"),
    )
    assert other.versions == ["0.9.0"]


# Evaluators -----------------------------------------------------------------------------------


def _evaluator_resolver() -> StubResolver:
    return stub_resolver(ev=manifest(category="evaluator"), c=manifest())


def test_an_evaluator_in_a_run_is_refused() -> None:
    """Evaluators run on archives (S2 2.2, S8)."""
    result = planned(
        {"e": instance("ev"), "c": instance("c")},
        connections=[("c.out", "e.in")],
        resolver=_evaluator_resolver(),
    )
    refusal = only_refusal(result, "evaluator_in_run")
    assert refusal.refusal_class is ENGINEERING and "run export" in refusal.fix
    assert planned(
        {"c": instance("c", run_ending=True)}, resolver=_evaluator_resolver()
    ).ok


# Requests and replies ----------------------------------------------------------------------------


def _request_resolver() -> StubResolver:
    return stub_resolver(
        client=manifest(
            [
                port("ask", "out", role="request"),
                port("answer", "in", role="reply"),
                port("ask2", "out", role="request"),
                port("answer2", "in", role="reply"),
            ]
        ),
        server=manifest(
            [
                port("question", "in", role="request"),
                port("reply", "out", role="reply"),
                port("question2", "in", role="request"),
                port("reply2", "out", role="reply"),
            ]
        ),
    )


def _requests(connections: list[tuple[str, str]]) -> PlanResult:
    return planned(
        {"c": instance("client"), "s": instance("server"), "t": instance("server")},
        connections=connections,
        resolver=_request_resolver(),
    )


def test_a_request_connection_with_exactly_one_reverse_reply_is_accepted() -> None:
    result = _requests([("c.ask", "s.question"), ("s.reply", "c.answer")])
    assert result.ok, [str(r) for r in result.refusals]


def test_a_request_connection_without_a_reverse_reply_is_refused() -> None:
    result = _requests([("c.ask", "s.question")])
    refusal = only_refusal(result, "reply_connection_invalid")
    assert refusal.refusal_class is VALIDITY and "0 reply" in refusal.stopped


def test_two_reverse_replies_for_one_request_are_refused() -> None:
    result = _requests(
        [("c.ask", "s.question"), ("s.reply", "c.answer"), ("s.reply2", "c.answer2")]
    )
    only_refusal(result, "reply_connection_invalid")


def test_a_reply_connection_from_another_instance_does_not_count() -> None:
    result = _requests([("c.ask", "s.question"), ("t.reply", "c.answer")])
    # Both the missing route back from s and the unmatched one from t.
    assert codes(result) == ["reply_connection_invalid"] * 2
    assert "from c to s" in result.refusals[0].stopped
    assert "from c to t" in result.refusals[1].stopped


def test_two_requests_between_the_same_pair_need_two_replies() -> None:
    both = _requests(
        [
            ("c.ask", "s.question"),
            ("c.ask2", "s.question2"),
            ("s.reply", "c.answer"),
            ("s.reply2", "c.answer2"),
        ]
    )
    assert both.ok
    one = _requests(
        [("c.ask", "s.question"), ("c.ask2", "s.question2"), ("s.reply", "c.answer")]
    )
    only_refusal(one, "reply_connection_invalid")


def test_fan_out_on_a_request_port_is_refused() -> None:
    result = _requests(
        [
            ("c.ask", "s.question"),
            ("c.ask", "t.question"),
            ("s.reply", "c.answer"),
            ("t.reply", "c.answer"),
        ]
    )
    codes_found = codes(result)
    assert "request_fan_out_invalid" in codes_found
    assert (
        result.refusals[codes_found.index("request_fan_out_invalid")].refusal_class
        is VALIDITY
    )


def test_fan_out_and_fan_in_are_allowed_on_data_ports() -> None:
    resolver = stub_resolver(
        src=manifest([port("out", "out")]), dst=manifest([port("in", "in")])
    )
    result = planned(
        {
            "a": instance("src"),
            "b": instance("src"),
            "c": instance("dst"),
            "d": instance("dst"),
        },
        connections=[("a.out", "c.in"), ("a.out", "d.in"), ("b.out", "c.in")],
        resolver=resolver,
    )
    assert result.ok


def test_request_and_reply_ports_connect_only_to_the_same_role() -> None:
    result = planned(
        {"c": instance("client"), "s": instance("server")},
        connections=[("c.ask", "s.reply")],
        resolver=_request_resolver(),
    )
    assert "connection_invalid" in codes(result)


# same_instant_order ---------------------------------------------------------------------------------


def test_names_in_priority_lists_must_be_instances() -> None:
    bad = planned(
        {"x": instance("a")},
        options={
            "same_instant_order": {
                "default": {"kind": "priority", "senders": ["x", "ghost"]}
            }
        },
    )
    refusal = only_refusal(bad, "same_instant_order_instance_unknown")
    assert refusal.refusal_class is VALIDITY and "ghost" in refusal.stopped
    override = planned(
        {"x": instance("a")},
        options={
            "same_instant_order": {
                "receivers": {"x": {"kind": "priority", "senders": ["nope"]}}
            }
        },
    )
    only_refusal(override, "same_instant_order_instance_unknown")
    receiver = planned(
        {"x": instance("a")},
        options={
            "same_instant_order": {"receivers": {"ghost": {"kind": "seeded_shuffle"}}}
        },
    )
    only_refusal(receiver, "same_instant_order_instance_unknown")


def test_valid_priority_and_receiver_overrides_are_recorded() -> None:
    result = _two_instance_run(
        options={
            "seed": 5,
            "same_instant_order": {
                "default": {"kind": "priority", "senders": ["y", "x"]},
                "receivers": {"x": {"kind": "seeded_shuffle"}},
            },
        }
    )
    assert result.lock is not None
    order = result.lock.to_document()["same_instant_order"]
    assert order == {
        "seed": 5,
        "default": {"kind": "priority", "senders": ["y", "x"]},
        "receivers": {"x": {"kind": "seeded_shuffle"}},
    }


# Configuration, injections ------------------------------------------------------------------------------


def test_config_is_validated_against_the_config_schema() -> None:
    assert (
        only_refusal(planned({"x": {"component": "a"}}), "config_invalid").refusal_class
        is VALIDITY
    )
    for config in ({"name": 3}, {}, {"name": "x", "extra": 1}):
        result = planned({"x": instance("a", config=config)})
        refusal = only_refusal(result, "config_invalid")
        assert refusal.refusal_class is VALIDITY


def test_config_constraints_are_checked_at_planning() -> None:
    config_schema: dict[str, JsonValue] = {
        "format": "awere.schema",
        "format_version": 1,
        "id": "test.config",
        "version": "1.0",
        "root": {"type": "Config"},
        "types": {
            "Config": {
                "type": "struct",
                "fields": {
                    "name": {"type": "string", "pattern": "[a-z]{1,4}"},
                    "scale": {
                        "type": "number",
                        "optional": True,
                        "default": 1,
                        "min": 0.5,
                        "max": 8,
                    },
                },
            }
        },
    }
    resolver = stub_resolver()
    resolver.add_schema(config_schema)
    for config in (
        {"name": "abc"},
        {"name": "abc", "scale": 2.5},
        {"name": "a", "scale": 8},
    ):
        assert planned({"x": instance("a", config=config)}, resolver=resolver).lock
    for config in (
        {"name": "ABC"},
        {"name": "abcde"},
        {"name": "abc", "scale": 0.25},
        {"name": "abc", "scale": 9},
    ):
        result = planned({"x": instance("a", config=config)}, resolver=resolver)
        assert only_refusal(result, "config_invalid").refusal_class is VALIDITY


def test_planned_injections_are_validated_sorted_and_made_explicit() -> None:
    resolver = stub_resolver(a=manifest([port("in", "in", version="1.1")]))
    result = planned(
        {"x": instance("a")},
        resolver=resolver,
        options={
            "injections": [
                {"at": "2", "instance": "x", "port": "in", "value": {"text": "late"}},
                {
                    "at": "1/2",
                    "instance": "x",
                    "port": "in",
                    "value": {"text": "early"},
                },
            ]
        },
    )
    assert result.lock is not None
    assert [(i.at.seconds, i.value) for i in result.lock.injections] == [
        (Fraction(1, 2), {"text": "early", "extra": 0}),
        (Fraction(2), {"text": "late", "extra": 0}),
    ]
    assert "port_unconnected" not in [
        n.code for n in result.notices if n.subjects == ("x.in",)
    ]


@pytest.mark.parametrize(
    "injection",
    [
        {"at": "1", "instance": "ghost", "port": "in", "value": {"text": "a"}},
        {"at": "1", "instance": "x", "port": "out", "value": {"text": "a"}},
        {"at": "1", "instance": "x", "port": "nope", "value": {"text": "a"}},
        {"at": "1", "instance": "x", "port": "in", "value": {"text": 3}},
    ],
)
def test_invalid_injections_are_refused(injection: dict[str, JsonValue]) -> None:
    result = planned({"x": instance("a")}, options={"injections": [injection]})
    assert only_refusal(result, "injection_invalid").refusal_class is VALIDITY


# Populations -------------------------------------------------------------------------------------------------


def _population(**fields: Any) -> dict[str, JsonValue]:
    group: dict[str, JsonValue] = {
        "id": "crowd",
        "component": "m",
        "connections": [{"from": "instance.out", "to": "w.in"}],
        "max_instances": 3,
        "managers": ["w"],
    }
    group.update(fields)
    return group


def _population_run(**fields: Any) -> PlanResult:
    resolver = stub_resolver(
        w=manifest(
            [
                port("in", "in"),
                port(
                    "req",
                    "out",
                    schema="awere.dynamic-instances",
                    version="1.0",
                    role="request",
                ),
            ]
        ),
        m=manifest([port("out", "out")]),
    )
    return planned(
        {"w": instance("w")},
        resolver=resolver,
        dynamic_instances=[_population(**fields)],
    )


def test_replanning_preserves_instance_and_group_isolation_for_every_change_kind() -> (
    None
):
    from typing import get_args

    from awere.attempt import changes as engine
    from awere.base.lock.manifest import Manifest

    worker = manifest()
    manager = manifest(
        [
            port("in", "in"),
            port(
                "req",
                "out",
                schema="awere.dynamic-instances",
                version="1.0",
                role="request",
            ),
        ]
    )
    resolver = stub_resolver(w=manager, m=worker, a=worker)
    replacement = worker
    package = resolver.add_component("pkg/replacement", replacement)
    result = planned(
        {"w": instance("w", isolation="debug"), "a": instance("a", isolation="L2")},
        resolver=resolver,
        dynamic_instances=[_population(isolation="L2")],
    )
    lock = result.lock
    assert lock is not None, result.refusals
    updated = Manifest.from_document(replacement)
    changes = (
        engine.Rebind(
            "a",
            package,
            digest_of("replacement-manifest"),
            updated,
            Manifest.from_document(worker),
        ),
        engine.SetConfig("a", {"name": "new"}),
        engine.Settings(failure_preset="hold", retry={"a": "none"}),
        engine.Inject("a", "in", {"text": "injected"}),
        engine.ReplacePending("input"),
    )
    assert {type(change) for change in changes} == set(
        get_args(engine.Change.__value__)
    )
    for change_set in ((), *((change,) for change in changes), changes):
        replanned, _ = engine.replan(lock, change_set, resolver, SPEC_SUPPORT)
        assert {k: i.isolation for k, i in replanned.instances.items()} == {
            "w": "debug",
            "a": "L2",
        }
        assert {g.id: g.isolation for g in replanned.dynamic_instances} == {
            "crowd": "L2"
        }


def test_a_valid_group_is_locked() -> None:
    result = _population_run()
    assert result.lock is not None
    group = result.lock.dynamic_instances[0]
    assert (group.id, group.max_instances, group.managers) == (
        "crowd",
        3,
        ("w",),
    )
    assert [(c.source, c.target) for c in group.connections] == [
        ("instance.out", "w.in")
    ]
    assert group.component.package_digest.startswith("sha256:")
    assert Lock.from_document(result.lock.to_document()) == result.lock
    group_notices = [n for n in result.notices if n.code == "port_unconnected"]
    assert group_notices == [], "requester group ports are used implicitly"


def test_request_rules_apply_to_the_connections_of_a_group() -> None:
    """A group member's request needs the reverse reply connection."""
    resolver = stub_resolver(
        w=manifest(
            [
                port(
                    "req",
                    "out",
                    schema="awere.dynamic-instances",
                    version="1.0",
                    role="request",
                )
            ]
        ),
        s=manifest(
            [
                port("question", "in", role="request"),
                port("reply", "out", role="reply"),
            ]
        ),
        m=manifest(
            [port("ask", "out", role="request"), port("answer", "in", role="reply")]
        ),
    )

    def group(*connections: tuple[str, str]) -> PlanResult:
        group = _population(connections=[{"from": a, "to": b} for a, b in connections])
        return planned(
            {"w": instance("w"), "s": instance("s")},
            resolver=resolver,
            dynamic_instances=[group],
        )

    both = group(("instance.ask", "s.question"), ("s.reply", "instance.answer"))
    assert both.ok, [str(r) for r in both.refusals]
    refusal = only_refusal(
        group(("instance.ask", "s.question")), "reply_connection_invalid"
    )
    assert refusal.refusal_class is VALIDITY


def test_population_members_take_the_run_wide_watchdog() -> None:
    """The lock records the limits of the members: the defaults with `options.watchdog`."""
    resolver = stub_resolver(
        w=manifest(
            [
                port("in", "in"),
                port(
                    "req",
                    "out",
                    schema="awere.dynamic-instances",
                    version="1.0",
                    role="request",
                ),
            ]
        ),
        m=manifest([port("out", "out")]),
    )
    result = planned(
        {"w": instance("w")},
        resolver=resolver,
        dynamic_instances=[_population()],
        options={"watchdog": {"advance": 7}},
    )
    assert result.lock is not None, [str(r) for r in result.refusals]
    (group,) = result.lock.dynamic_instances
    assert group.watchdog["advance"] == 7
    assert set(group.watchdog) == set(result.lock.instances["w"].watchdog)
    assert Lock.from_document(result.lock.to_document()) == result.lock


def test_an_instance_may_not_have_the_form_of_a_dynamic_instance_of_a_group() -> None:
    """An add would overwrite an existing dynamic instance group (S6A)."""

    def run(name: str) -> PlanResult:
        resolver = stub_resolver(
            w=manifest(
                [
                    port("in", "in"),
                    port(
                        "req",
                        "out",
                        schema="awere.dynamic-instances",
                        version="1.0",
                        role="request",
                    ),
                ]
            ),
            m=manifest([port("out", "out")]),
        )
        return planned(
            {"w": instance("w"), name: instance("m")},
            resolver=resolver,
            dynamic_instances=[_population()],
        )

    group_id = _population()["id"]
    refusal = only_refusal(run(f"{group_id}-1"), "dynamic_instance_name_taken")
    assert refusal.refusal_class is VALIDITY
    for name in (f"{group_id}-0", f"{group_id}-01", "other-1"):
        assert "dynamic_instance_name_taken" not in [r.code for r in run(name).refusals]


def test_a_group_manager_must_be_an_instance() -> None:
    result = _population_run(managers=["ghost"])
    refusal = only_refusal(result, "dynamic_instance_manager_unknown")
    assert refusal.refusal_class is VALIDITY


@pytest.mark.parametrize("managers", [[], ["w", "w2"]])
def test_a_group_has_exactly_one_manager(
    managers: list[str],
) -> None:
    result = _population_run(managers=managers)
    refusal = next(
        r for r in result.refusals if r.code == "dynamic_instance_managers_invalid"
    )
    assert refusal.refusal_class is VALIDITY
    assert "exactly one manager" in refusal.why
    assert "one group per manager" in refusal.fix


@pytest.mark.parametrize("max_instances", [0, -2])
def test_a_group_max_instances_below_one_is_refused(max_instances: int) -> None:
    result = _population_run(max_instances=max_instances)
    assert only_refusal(result, "max_instances_invalid").refusal_class is VALIDITY


def test_population_connections_are_checked_like_any_connection() -> None:
    resolver = stub_resolver(
        w=manifest([port("in", "in", version="1.0")]),
        m=manifest([port("out", "out", version="1.2")]),
    )
    result = planned(
        {"w": instance("w")}, resolver=resolver, dynamic_instances=[_population()]
    )
    assert "schema_incompatible" in codes(result)


def test_real_members_are_refused_in_a_logical_run() -> None:
    resolver = stub_resolver(
        w=manifest([port("in", "in")]),
        m=manifest(
            [port("out", "out")],
            driving="real",
            protocol={**_PROTOCOL, "features": ["real_component"]},
        ),
    )
    result = planned(
        {"w": instance("w")}, resolver=resolver, dynamic_instances=[_population()]
    )
    assert "real_component_in_logical_run" in codes(result)


# Notices ----------------------------------------------------------------------------------------------------------


def test_zero_lookahead_cycle_notice() -> None:
    cycle = planned(
        {"x": instance("a"), "y": instance("a")},
        connections=[("x.out", "y.in"), ("y.out", "x.in")],
    )
    assert cycle.ok
    notice = next(n for n in cycle.notices if n.code == "zero_lookahead_cycle")
    assert notice.subjects == ("x", "y")


def test_a_cycle_with_a_positive_lookahead_gives_no_cycle_notice() -> None:
    resolver = stub_resolver(a=manifest(), slow=manifest(lookahead="1"))
    result = planned(
        {"x": instance("a"), "y": instance("slow")},
        connections=[("x.out", "y.in"), ("y.out", "x.in")],
        resolver=resolver,
    )
    assert "zero_lookahead_cycle" not in notice_codes(result)


def test_reconvergent_zero_delay_paths_notice_for_g_to_j_and_g_via_i_to_j() -> None:
    resolver = stub_resolver(
        g=manifest([port("out", "out")]),
        i=manifest([port("in", "in"), port("out", "out")]),
        j=manifest([port("from_g", "in"), port("from_i", "in")]),
    )
    result = planned(
        {"G": instance("g"), "I": instance("i"), "J": instance("j")},
        connections=[("G.out", "J.from_g"), ("G.out", "I.in"), ("I.out", "J.from_i")],
        resolver=resolver,
    )
    assert result.ok
    found = [n for n in result.notices if n.code == "reconvergent_zero_delay"]
    assert [n.subjects for n in found] == [("G", "J")]


def test_a_delay_on_the_indirect_path_removes_the_reconvergence_notice() -> None:
    resolver = stub_resolver(
        g=manifest([port("out", "out")]),
        i=manifest([port("in", "in"), port("out", "out")], lookahead="1/2"),
        j=manifest([port("from_g", "in"), port("from_i", "in")]),
    )
    result = planned(
        {"G": instance("g"), "I": instance("i"), "J": instance("j")},
        connections=[("G.out", "J.from_g"), ("G.out", "I.in"), ("I.out", "J.from_i")],
        resolver=resolver,
    )
    assert "reconvergent_zero_delay" not in notice_codes(result)


def test_evaluators_are_outside_the_graph_notices() -> None:
    result = planned(
        {"e": instance("ev"), "c": instance("c")},
        connections=[("c.out", "e.in"), ("e.out", "e.in")],
        resolver=_evaluator_resolver(),
    )
    assert "zero_lookahead_cycle" not in notice_codes(result)
    unconnected = {
        n.subjects[0] for n in result.notices if n.code == "port_unconnected"
    }
    assert not any(s.startswith("e.") for s in unconnected)


def test_declared_duration_notice_in_real_time_only() -> None:
    real = planned({"x": instance("a")}, options={"clock": {"kind": "real_time"}})
    assert real.ok and "declared_duration_real_time" in notice_codes(real)
    logical = planned({"x": instance("a")})
    assert "declared_duration_real_time" not in notice_codes(logical)
    resolver = stub_resolver(
        a=manifest(
            duration_source="measured", protocol={**_PROTOCOL, "features": ["measured"]}
        )
    )
    measured = planned(
        {"x": instance("a")},
        resolver=resolver,
        options={"clock": {"kind": "real_time"}},
    )
    assert measured.ok and "declared_duration_real_time" not in notice_codes(measured)


def test_unconnected_ports_notice() -> None:
    result = planned(
        {"x": instance("a"), "y": instance("a")}, connections=[("x.out", "y.in")]
    )
    subjects = {n.subjects[0] for n in result.notices if n.code == "port_unconnected"}
    assert subjects == {"x.in", "y.out"}
    full = planned(
        {"x": instance("a"), "y": instance("a")},
        connections=[("x.out", "y.in"), ("y.out", "x.in")],
    )
    assert "port_unconnected" not in notice_codes(full)


@pytest.mark.parametrize(
    ("options", "instances", "expect_notice"),
    [
        ({}, {"x": instance("a")}, True),
        ({"end": {"logical_end": "1"}}, {"x": instance("a")}, False),
        ({"end": {"max_messages": {"total": 3}}}, {"x": instance("a")}, False),
        (
            {"end": {"max_messages": {"per_instance": 3}}},
            {"x": instance("a")},
            False,
        ),
        ({}, {"x": instance("a", run_ending=True)}, False),
        ({"end": {"max_microsteps_per_instant": 10}}, {"x": instance("a")}, True),
    ],
)
def test_may_not_terminate_notice(
    options: dict[str, JsonValue],
    instances: dict[str, dict[str, JsonValue]],
    expect_notice: bool,
) -> None:
    result = planned(instances, options=options)
    assert result.ok
    assert ("run_may_not_terminate" in notice_codes(result)) is expect_notice


# Resolution failures and collection of refusals -------------------------------------------------------------------------


def test_unresolvable_components_manifests_and_schemas_are_refused() -> None:
    spec = RunSpec.from_document(run_spec({"x": instance("missing")}))
    result = plan(spec, stub_resolver())
    assert only_refusal(result, "component_not_found").refusal_class is ENGINEERING

    broken = stub_resolver(a={"format": "awere.manifest", "version": 1})
    result = planned({"x": instance("a")}, resolver=broken)
    assert only_refusal(result, "manifest_invalid").refusal_class is VALIDITY

    nowhere = stub_resolver(a=manifest([port("in", "in", schema="test.unknown")]))
    result = planned({"x": instance("a")}, resolver=nowhere)
    assert "schema_unresolved" in codes(result)


def test_an_invalid_schema_document_is_schema_invalid_not_unresolved() -> None:
    """A document that is there but breaks the format is not a missing document."""
    resolver = stub_resolver(a=manifest())
    broken = copy.deepcopy(resolver.schemas[("test.msg", "1.0")])
    types = cast(dict[str, Any], broken)["types"]
    types["Bad"] = {"type": "enum", "values": [""]}
    resolver.schemas[("test.msg", "1.0")] = broken
    result = planned({"x": instance("a")}, resolver=resolver)
    refusal = only_refusal(result, "schema_invalid")
    assert "schema_unresolved" not in codes(result)
    assert refusal.refusal_class is ENGINEERING
    assert "test.msg" in refusal.stopped
    assert refusal.pointer is not None and refusal.pointer.startswith("/types/Bad")
    assert refusal.pointer in refusal.why
    assert "correct the schema document" in refusal.fix
    assert "provide" not in refusal.fix


def test_a_schema_resolved_to_the_wrong_identity_is_refused() -> None:
    resolver = stub_resolver(a=manifest())
    resolver.schemas[("test.msg", "1.0")] = resolver.schemas[("test.msg", "2.0")]
    result = planned({"x": instance("a")}, resolver=resolver)
    assert "schema_unresolved" in codes(result)


def test_an_instance_without_a_snapshot_gets_a_notice() -> None:
    """The author learns at planning that restore and derive will be refused."""
    without = planned({"x": instance("a")}, resolver=stub_resolver(a=manifest()))
    assert without.lock is not None and "snapshot_unavailable" in notice_codes(without)
    notice = next(n for n in without.notices if n.code == "snapshot_unavailable")
    assert notice.subjects == ("x",)
    with_snapshot = planned(
        {"x": instance("a")}, resolver=stub_resolver(a=manifest(snapshot=True))
    )
    assert "snapshot_unavailable" not in notice_codes(with_snapshot)


def test_a_schema_without_root_that_a_port_uses_is_refused() -> None:
    """Outputs on such a port would pass unchecked, an injection is refused;
    one rule: planning refuses the schema (spec/schema/README.md)."""
    resolver = stub_resolver(a=manifest())
    rootless = dict(cast(dict[str, Any], resolver.schemas[("test.msg", "1.0")]))
    del rootless["root"]
    resolver.schemas[("test.msg", "1.0")] = cast(Any, rootless)
    result = planned({"x": instance("a")}, resolver=resolver)
    assert result.lock is None
    refusal = only_refusal(result, "schema_no_root")
    assert refusal.refusal_class is ENGINEERING and "root" in refusal.fix


def test_all_refusals_are_collected_and_each_states_stopped_why_fix_and_class() -> None:
    resolver = stub_resolver(
        a=manifest(
            credentials=[
                {"name": "s", "use": "insecure_plaintext", "scope": "external-resource"}
            ],
        ),
    )
    result = planned(
        {"x": instance("a", credentials={"t": "api-key"}, config={"name": 1})},
        resolver=resolver,
        options={
            "same_instant_order": {
                "default": {"kind": "priority", "senders": ["ghost"]}
            }
        },
    )
    assert result.lock is None and not result.ok
    assert set(codes(result)) == {
        "credential_need_not_declared",
        "credential_grant_missing",
        "credential_id_unknown",
        "credential_plaintext_not_allowed",
        "config_invalid",
        "same_instant_order_instance_unknown",
    }
    for refusal in result.refusals:
        assert refusal.stopped and refusal.why and refusal.fix
        assert refusal.refusal_class in (VALIDITY, ENGINEERING)
        assert set(refusal.to_document()) == {"class", "code", "fix", "stopped", "why"}


def test_a_refusal_must_state_all_of_stopped_why_fix() -> None:
    with pytest.raises(ValueError, match="fix"):
        Refusal("code", "stopped", "why", "", VALIDITY)


@pytest.mark.parametrize(
    ("options", "code"),
    [
        (
            {"end": {"logical_end": "5"}, "checkpoints": ["6"]},
            "checkpoint_after_end",
        ),
        (
            {
                "end": {"logical_end": "5"},
                "injections": [
                    {"at": "6", "instance": "x", "port": "in", "value": {"text": "a"}}
                ],
            },
            "injection_after_end",
        ),
        (
            {
                "end": {"logical_end": "5"},
                "injections": [
                    {"at": "5", "instance": "x", "port": "in", "value": {"text": "a"}}
                ],
            },
            "injection_after_end",
        ),
    ],
)
def test_a_checkpoint_or_injection_after_the_logical_end_is_refused(
    options: dict[str, JsonValue], code: str
) -> None:
    result = planned({"x": instance("a")}, options=options)
    assert only_refusal(result, code).refusal_class is VALIDITY
    at_end = planned(
        {"x": instance("a")},
        options={"end": {"logical_end": "5"}, "checkpoints": ["5"]},
    )
    assert at_end.lock is not None  # a checkpoint at the end itself is taken


def test_injection_rounding_to_the_logical_end_is_refused() -> None:
    result = planned(
        {"x": instance("a")},
        options={
            "timebase": 1,
            "end": {"logical_end": "1"},
            "injections": [
                {"at": "1/2", "instance": "x", "port": "in", "value": {"text": "a"}}
            ],
        },
    )
    assert result.lock is None
    refusal = only_refusal(result, "injection_after_end")
    assert refusal.refusal_class is VALIDITY
    assert "tick 1" in refusal.why
    assert "1/2 s" in refusal.stopped


@pytest.mark.parametrize("also_after_end", [False, True])
def test_planning_reports_every_injection_rounding_to_the_end_tick(
    also_after_end: bool,
) -> None:
    injections: list[JsonValue] = [
        {"at": "1", "instance": "x", "port": "in", "value": {"text": "safe"}},
        {"at": "3/2", "instance": "x", "port": "in", "value": {"text": "a"}},
        {"at": "7/4", "instance": "y", "port": "in", "value": {"text": "b"}},
    ]
    if also_after_end:
        injections.append(
            {"at": "3", "instance": "y", "port": "in", "value": {"text": "late"}}
        )
    result = planned(
        {"x": instance("a"), "y": instance("a")},
        options={
            "timebase": 1,
            "end": {"logical_end": "2"},
            "injections": injections,
        },
    )
    assert result.lock is None
    assert codes(result) == ["injection_after_end"] * (2 if also_after_end else 1)
    refusal = result.refusals[-1]
    assert "x.in at 3/2 s" in refusal.stopped
    assert "y.in at 7/4 s" in refusal.stopped
    assert "x.in at 1 s" not in refusal.stopped
    assert "tick 2" in refusal.why


def test_the_locked_launch_spec_records_the_host_of_the_manifest() -> None:
    resolver = stub_resolver()
    resolver.add_component("pkg/own", manifest(host={"command": ["h", "-x"]}))
    result = planned({"a": instance("own"), "b": instance("plain")}, resolver=resolver)
    assert result.lock is not None
    assert result.lock.instances["a"].launch.host == ("h", "-x")
    assert result.lock.instances["b"].launch.host == ("awere-host",)
    document: Any = result.lock.to_document()
    assert document["version"] == 1
    assert document["instances"]["a"]["launch"]["host"] == ["h", "-x"]
    assert document["instances"]["b"]["launch"]["host"] == ["awere-host"]
    assert Lock.from_document(document) == result.lock
    assert Lock.from_document(document).to_document() == document
    # The host is required.
    without = copy.deepcopy(document)
    del without["instances"]["a"]["launch"]["host"]
    with pytest.raises(DeclarationError, match="host"):
        Lock.from_document(without)


@pytest.mark.parametrize("version", [4, 7])
def test_an_unsupported_lock_version_is_refused_with_a_rerun_fix(
    version: int,
) -> None:
    result = planned({"a": instance("plain")})
    assert result.lock is not None
    document: Any = result.lock.to_document()
    document["version"] = version
    with pytest.raises(DeclarationError) as raised:
        Lock.from_document(document)
    assert raised.value.pointer == "/version"
    assert f"version {version}" in str(raised.value)
    assert raised.value.reason == (
        f"version {version} of awere.lock; this release reads version 1."
    )
    assert (
        getattr(raised.value, "fix")
        == "this release reads only version 1; read the data with the release that wrote it"
    )


def test_an_unsupported_manifest_version_precedes_other_planning_checks() -> None:
    resolver = stub_resolver()
    old = manifest(version=5)
    del old["host"]
    resolver.add_component("pkg/old", old)
    result = planned({"a": instance("old")}, resolver=resolver)
    assert result.lock is None
    refusal = only_refusal(result, "version_unsupported")
    assert refusal.why == "version 5 of awere.manifest; this release reads version 1."
    assert "write awere.manifest version 1 as described in S2 2.3" in refusal.fix


# Built-in dynamic-instance schema ------------------------------------------------------------------------------


class _BuiltinResolver(StubResolver):
    """A stub whose `awere.*` schemas are the framework's built-in documents."""

    def schema(self, ref: Any) -> JsonValue:
        from awere.schemas.builtin import builtin_document, is_builtin

        if is_builtin(ref.id):
            found = builtin_document(ref.id, ref.version)
            if found is None:
                raise ResolutionError(f"no schema {ref}", code="schema_unresolved")
            return found
        return super().schema(ref)


def _builtin_dynamic_instance_run(version: str, resolver: StubResolver | None = None):
    resolver = resolver or _BuiltinResolver()
    stub = stub_resolver(
        w=manifest(
            [
                port("in", "in"),
                port(
                    "req",
                    "out",
                    schema="awere.dynamic-instances",
                    version=version,
                    role="request",
                ),
            ]
        ),
        m=manifest([port("out", "out")]),
    )
    resolver.components.update(stub.components)
    resolver.schemas.update(
        {k: v for k, v in stub.schemas.items() if k[0] != "awere.dynamic-instances"}
    )
    return planned(
        {"w": instance("w")}, resolver=resolver, dynamic_instances=[_population()]
    )


def test_an_unpublished_dynamic_instance_version_is_an_unknown_schema_at_planning() -> (
    None
):
    for version in ("1.2", "1.7"):
        result = _builtin_dynamic_instance_run(version)
        assert result.lock is None
        assert codes(result) == ["schema_unresolved"], version
    published = _builtin_dynamic_instance_run("1.0")
    assert published.lock is not None
    assert "awere.dynamic-instances@1.0" in published.lock.schemas


def test_a_lock_is_replanned_against_the_digest_it_records_for_a_builtin() -> None:
    """Restore and derive plan the lock again and compare each schema with the lock's
    digest, including built-in schemas."""
    from awere.attempt.changes import replan
    from awere.base.refusal import Refused
    from awere.base.schema import Version, schema_from_value
    from awere.schemas.builtin import builtin_document

    resolver = _BuiltinResolver()
    result = _builtin_dynamic_instance_run("1.0", resolver)
    assert result.lock is not None
    lock = result.lock
    again, _ = replan(lock, (), resolver)
    assert again.schemas == lock.schemas
    old = dict(
        cast(
            dict[str, JsonValue],
            builtin_document("awere.dynamic-instances", Version(1, 0)),
        )
    )
    old["description"] = "changed built-in schema"
    legacy = schema_from_value(old).digest
    assert legacy != lock.schemas["awere.dynamic-instances@1.0"]
    tampered = replace(
        lock, schemas={**lock.schemas, "awere.dynamic-instances@1.0": legacy}
    )
    with pytest.raises(Refused) as caught:
        replan(tampered, (), resolver)
    [refusal] = caught.value.refusals
    assert refusal.code == "schema_conflict" and refusal.refusal_class is VALIDITY
    assert (
        legacy in refusal.why
        and lock.schemas["awere.dynamic-instances@1.0"] in refusal.why
    )
    assert "A built-in schema is the document this release publishes" in refusal.fix


def test_two_request_links_cannot_duplicate_one_reply() -> None:
    result = _requests(
        [
            ("c.ask", "s.question"),
            ("c.ask2", "s.question2"),
            ("s.reply", "c.answer"),
            ("s.reply", "c.answer2"),
        ]
    )
    only_refusal(result, "reply_connection_invalid")


@pytest.mark.parametrize(("capacity", "groups"), [(2, 1), (1, 2), (1, 1)])
def test_request_fan_out_counts_possible_members(capacity: int, groups: int) -> None:
    resolver = stub_resolver(
        w=manifest(
            [
                port(
                    "req",
                    "out",
                    schema="awere.dynamic-instances",
                    version="1.0",
                    role="request",
                ),
                port("ask", "out", role="request"),
                port("a", "in", role="reply"),
            ]
        ),
        m=manifest(
            [port("q", "in", role="request"), port("answer", "out", role="reply")]
        ),
    )
    templates = [
        _population(
            id=f"group{i}",
            max_instances=capacity,
            connections=[
                {"from": "w.ask", "to": "instance.q"},
                {"from": "instance.answer", "to": "w.a"},
            ],
        )
        for i in range(groups)
    ]
    result = planned(
        {"w": instance("w")}, resolver=resolver, dynamic_instances=templates
    )
    if capacity * groups == 1:
        assert result.ok, result.refusals
    else:
        assert "request_fan_out_invalid" in codes(result)


@pytest.mark.parametrize("timebase", [None, 1])
def test_planned_injection_sampled_past_end_is_refused(timebase: int | None) -> None:
    options: dict[str, JsonValue] = {
        "end": {"logical_end": "18"},
        "injections": [
            {"at": "13", "instance": "x", "port": "in", "value": {"text": "a"}}
        ],
    }
    if timebase:
        options["timebase"] = timebase
    result = planned(
        {"x": instance("a", input_acceptance={"kind": "sampled", "period": "10"})},
        options=options,
    )
    only_refusal(result, "injection_after_end")

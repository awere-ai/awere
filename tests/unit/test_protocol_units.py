"""Units of host protocol 11: catalogue, codec, negotiation, redaction, store backend."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from awere.base.canonical import parse_json_bytes
from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.catalogue import build_catalogue, parse_tag
from awere.base.protocol.codec import MessageCodec, default_schemas
from awere.base.protocol.errors import MessageError, ProtocolViolation
from awere.base.protocol.handshake import (
    Accepted,
    FrameworkProfile,
    HostProfile,
    RefusedHello,
    check_welcome,
    choose_from_ranges,
    negotiate,
)
from awere.base.protocol.objects import MemoryObjectBackend, listed_objects
from awere.base.protocol.redaction import Redactor
from awere.base.refusal import Refusal
from awere.base.schema.document import read_schema, schema_from_value
from awere.base.schema.model import Schema
from awere.protocol import store_backend
from awere.storage.objects import OBJECT_SCHEME, LocalObjectStore
from awere.values.errors import ObjectIntegrityError
from tests.support.protocol import (
    INSTANCE,
    Scripted,
    advance_body,
    advanced_body,
    connect,
    declarations,
    host_profile,
    start,
)

_SCHEMA_FILE = (
    Path(__file__).resolve().parents[2]
    / "spec/schema/awere/schemas/host-protocol-1.0.json"
)


def test_every_kind_states_its_routing_in_the_schema() -> None:
    catalogue = MessageCodec("framework").catalogue
    senders = {name: info.sender for name, info in catalogue.kinds.items()}
    assert senders["hello"] == "host" and senders["welcome"] == "framework"
    assert senders["want"] == senders["offer"] == senders["unavailable"] == "both"
    assert catalogue.kinds["failure"].scope == "either"
    assert catalogue.kinds["evidence_receipt"].answers == {"evidence"}
    assert catalogue.kinds["failure"].answers == {
        "advance",
        "capture",
        "close",
        "initialize",
        "restore",
    }
    assert catalogue.kinds["deliver"].feature == "real_component"
    assert catalogue.gated["AdvancedBody"] == {"wake_on": "wake_on"}
    # The connection-level kinds are exactly the ones that have no component instance.
    assert {k for k, i in catalogue.kinds.items() if i.scope == "connection"} == {
        "bye",
        "hello",
        "offer",
        "protocol_error",
        "unavailable",
        "want",
        "welcome",
    }


def test_routing_prefix_parser() -> None:
    assert parse_tag("[from=host scope=instance re=none] text") == {
        "from": "host",
        "re": "none",
        "scope": "instance",
    }
    assert parse_tag("no prefix") == {}


def test_a_kind_without_routing_is_refused_when_the_catalogue_is_built() -> None:
    document = parse_json_bytes(_SCHEMA_FILE.read_bytes())
    assert isinstance(document, dict)
    broken = copy.deepcopy(document)
    broken["types"]["Message"]["variants"]["bye"]["description"] = "no prefix"  # type: ignore[index]
    with pytest.raises(ValueError, match="bye"):
        build_catalogue(schema_from_value(broken))


def _with_a_late_minor_field() -> dict[int, Schema]:
    document = parse_json_bytes(_SCHEMA_FILE.read_bytes())
    assert isinstance(document, dict)
    later = copy.deepcopy(document)
    later["version"] = "1.1"
    later["types"]["AdvanceBody"]["fields"]["priority"] = {
        "type": "int",
        "optional": True,
        "default": 0,
    }  # type: ignore[index]
    return {0: schema_from_value(document), 1: schema_from_value(later)}


def test_a_field_of_a_later_minor_version_is_refused_at_the_negotiated_minor() -> None:
    schemas = _with_a_late_minor_field()
    payload = json.dumps(
        {
            "body": {
                "bound": {"kind": "none"},
                "execution": "e",
                "priority": 3,
                "t": 0,
            },
            "id": 1,
            "instance": INSTANCE,
            "kind": "advance",
        }
    ).encode()
    old = MessageCodec("host", schemas)
    old.negotiated(0, frozenset())
    with pytest.raises(MessageError) as refused:
        old.decode_value(payload)
    assert refused.value.code == "schema_invalid"
    new = MessageCodec("host", schemas)
    new.negotiated(1, frozenset())
    body = new.decode_value(payload)["body"]
    assert isinstance(body, dict) and body["priority"] == 3


def test_a_sender_does_not_send_a_gated_field_without_its_feature() -> None:
    codec = MessageCodec("host")
    codec.negotiated(0, frozenset())
    message = wire.MessageAdvanced(
        id=1,
        instance=INSTANCE,
        re=1,
        body=wire.AdvancedBody(t_end=1, wake_on=wire.WakeOnTimers()),
    )
    with pytest.raises(MessageError, match="wake_on"):
        codec.encode(message)
    codec.negotiated(0, frozenset({"wake_on"}))
    assert b'"wake_on"' in codec.encode(message)


def _directed_advanced() -> wire.MessageAdvanced:
    return wire.MessageAdvanced(
        id=1,
        instance=INSTANCE,
        re=1,
        body=wire.AdvancedBody(
            t_end=1, outputs=(wire.Output(port="out", value=1, receiver="alice"),)
        ),
    )


def test_a_sender_needs_the_feature_for_a_field_of_the_negotiated_minor() -> None:
    codec = MessageCodec("host")
    codec.negotiated(0, frozenset())
    with pytest.raises(MessageError) as refused:
        codec.encode(_directed_advanced())
    assert refused.value.code == "feature_unsupported"
    codec.negotiated(0, frozenset({"directed_delivery"}))
    data = codec.encode(_directed_advanced())
    assert b'"receiver":"alice"' in data
    receiver = MessageCodec("framework")
    receiver.negotiated(0, frozenset({"directed_delivery"}))
    assert receiver.decode(data) == _directed_advanced()


def test_a_sender_does_not_send_a_kind_of_the_wrong_direction_or_scope() -> None:
    codec = MessageCodec("host")
    codec.negotiated(0, frozenset())
    with pytest.raises(ValueError, match="does not send"):
        codec.encode(
            wire.MessageCredentials(
                id=1, instance=INSTANCE, re=None, body=wire.CredentialsBody(needs={})
            )
        )
    with pytest.raises(MessageError):
        codec.encode(
            wire.MessageBye(id=1, instance=INSTANCE, re=None, body=wire.Empty())
        )


def test_encoded_messages_are_canonical_and_round_trip() -> None:
    sender, receiver = MessageCodec("framework"), MessageCodec("host")
    for codec in (sender, receiver):
        codec.negotiated(0, frozenset())
    message = wire.MessageAdvance(
        id=sender.next_id(),
        instance=INSTANCE,
        re=None,
        body=wire.AdvanceBody(
            bound=wire.BoundTime(at=9), execution="e", t=1, inputs=()
        ),
    )
    data = sender.encode(message)
    assert (
        data
        == json.dumps(json.loads(data), sort_keys=True, separators=(",", ":")).encode()
    )
    assert receiver.decode(data) == message


def test_default_schema_is_the_checked_in_one() -> None:
    schemas = default_schemas()
    assert sorted(schemas) == [0]
    assert schemas[0].digest == wire.SCHEMA_DIGEST
    assert schemas[0].digest == read_schema(_SCHEMA_FILE).digest
    assert schemas[0].version.minor == 0


# Negotiation ------------------------------------------------------------------------


def _hello(**changes: object) -> wire.HelloBody:
    return host_profile(**changes).hello_body()


def test_negotiate_chooses_highest_common_and_intersects_features() -> None:
    profile = FrameworkProfile(
        expected_instance=INSTANCE,
        versions={1: (0, 3)},
        features=frozenset({"wake_on", "measured"}),
    )
    hello = _hello(
        versions={1: (1, 2)}, features=frozenset({"wake_on", "real_component"})
    )
    outcome = negotiate(hello, profile)
    assert isinstance(outcome, Accepted)
    assert outcome.welcome.version == wire.VersionChoice(major=1, minor=2)
    assert outcome.welcome.features == {"wake_on"}


def test_default_framework_negotiates_the_features_it_offers() -> None:
    profile = FrameworkProfile(expected_instance=INSTANCE)
    hello = _hello(
        features=frozenset(
            {
                "wake_on",
                "measured",
                "real_component",
                "directed_delivery",
                "shared_object_store",
            }
        )
    )
    outcome = negotiate(hello, profile)
    assert isinstance(outcome, Accepted)
    assert outcome.welcome.features == {
        "wake_on",
        "measured",
        "real_component",
        "directed_delivery",
    }


@pytest.mark.parametrize(
    ("offered", "chosen"),
    [
        ((0, 0), 0),
        ((0, 1), 1),
        ((1, 1), 1),
        ((0, 5), 1),
        ((1, 7), 1),
    ],
)
def test_choose_from_ranges_selects_a_minor_in_both_ranges(
    offered: tuple[int, int], chosen: int
) -> None:
    choice = choose_from_ranges({"1": offered}, {1: (0, 1)})
    assert choice == wire.VersionChoice(major=1, minor=chosen)


@pytest.mark.parametrize(
    ("offered", "code"),
    [
        ((1, 0), "protocol_versions_invalid"),
        ((-1, 1), "protocol_versions_invalid"),
        ((0, -1), "protocol_versions_invalid"),
        ((3, 4), "version_unsupported"),
    ],
)
def test_choose_from_ranges_refuses_a_malformed_or_disjoint_range(
    offered: tuple[int, int], code: str
) -> None:
    """The hello of a host and the checker's scripted framework share this rule."""
    refusal = choose_from_ranges({"1": offered}, {1: (0, 1)})
    assert isinstance(refusal, Refusal) and refusal.code == code
    hello = _hello(versions={1: offered})
    outcome = negotiate(hello, FrameworkProfile(expected_instance=INSTANCE))
    assert isinstance(outcome, RefusedHello) and outcome.refusal.code == code


@pytest.mark.parametrize("span", [(1, 0), (-1, 1), (0, -1), (3, 4)])
def test_the_checker_refuses_a_hello_with_a_malformed_or_disjoint_range(
    span: tuple[int, int],
) -> None:
    from awere.protocol_conformance.peer import HostMisbehaved
    from awere.protocol_conformance.session import check_hello

    hello = {
        "id": 1,
        "body": {
            "instance": INSTANCE,
            "versions": {"1": {"minor_min": span[0], "minor_max": span[1]}},
            "limits": {"frame_limit": 1, "chunk_size": 1, "evidence_window": 1},
        },
    }
    with pytest.raises(HostMisbehaved, match="range"):
        check_hello(hello, INSTANCE)
    hello["body"]["versions"]["1"] = {"minor_min": 0, "minor_max": 1}  # type: ignore[index]
    check_hello(hello, INSTANCE)


def test_check_welcome_refuses_a_framework_that_breaks_the_floors_or_the_offer() -> (
    None
):
    profile = host_profile()
    good = negotiate(profile.hello_body(), FrameworkProfile(expected_instance=INSTANCE))
    assert isinstance(good, Accepted)
    check_welcome(good.welcome, profile)
    bad_limits = wire.FrameworkLimits(
        chunk_size=1024,
        evidence_window=1,
        frame_limit=1 << 20,
        max_digests=1,
        max_requests=1,
        max_timers=1,
    )
    for changed in (
        wire.WelcomeBody(
            features=good.welcome.features,
            limits=bad_limits,
            version=good.welcome.version,
        ),
        wire.WelcomeBody(
            features=frozenset({"real_component"}),
            limits=good.welcome.limits,
            version=good.welcome.version,
        ),
        wire.WelcomeBody(
            features=good.welcome.features,
            limits=good.welcome.limits,
            version=wire.VersionChoice(major=1, minor=7),
        ),
    ):
        with pytest.raises(ProtocolViolation):
            check_welcome(changed, profile)


def test_check_welcome_negotiates_directed_delivery_at_the_baseline() -> None:
    profile = host_profile(features=frozenset({"wake_on", "directed_delivery"}))
    framework = FrameworkProfile(
        expected_instance=INSTANCE, features=frozenset({"wake_on", "directed_delivery"})
    )
    outcome = negotiate(profile.hello_body(), framework)
    assert isinstance(outcome, Accepted)
    assert outcome.welcome.version == wire.VersionChoice(major=1, minor=0)
    assert outcome.welcome.features == {"wake_on", "directed_delivery"}
    check_welcome(outcome.welcome, profile)


def test_host_profile_hello_only_names_known_features() -> None:
    profile = HostProfile(
        instance="i",
        implementation=wire.Implementation(name="x", version="1"),
        declarations=declarations(),
        features=frozenset({"wake_on", "invented"}),
    )
    assert profile.hello_body().features == {"wake_on"}


# Redaction --------------------------------------------------------------------------


def test_redaction_replaces_longest_credential_first_and_escaped_forms() -> None:
    redactor = Redactor(["abc", "abcdef", ""])
    assert redactor.text("x abcdef y abc") == "x <redacted> y <redacted>"
    quoted = Redactor(['pa"ss'])
    assert (
        quoted.text('{"k": "pa\\"ss"} and pa"ss')
        == '{"k": "<redacted>"} and <redacted>'
    )
    assert redactor.value({"abc": ["abcdef", 1, None]}) == {
        "<redacted>": ["<redacted>", 1, None]
    }
    body = wire.FailureBody(
        class_="component_error",
        finder="host",
        message="abc",
        detail="abc",
        code="abc",
        component_diagnosis="abc",
    )
    cleaned = redactor.failure(body)
    assert (
        cleaned.message,
        cleaned.detail,
        cleaned.code,
        cleaned.component_diagnosis,
    ) == ("<redacted>",) * 4
    assert not Redactor() and redactor


# Store backend ----------------------------------------------------------------------


def test_object_scheme_matches_the_store() -> None:
    assert store_backend.OBJECT_SCHEME == OBJECT_SCHEME


def test_objects_stream_between_two_object_stores(tmp_path: Path) -> None:
    async def scenario() -> None:
        framework_store = LocalObjectStore(_root(tmp_path, "framework"))
        host_store = LocalObjectStore(_root(tmp_path, "host"))
        data = bytes(range(256)) * 20_000  # 5 MB: several chunks of a small chunk size
        host_ref = host_store.put(data, media_type="application/octet-stream")
        reference = wire.ObjectReference(
            digest=host_ref.digest or "",
            media_type="application/octet-stream",
            size=len(data),
        )
        spool_f, spool_h = _root(tmp_path, "spool-f"), _root(tmp_path, "spool-h")
        handler = Scripted()

        async def advance(context, body):  # type: ignore[no-untyped-def]
            await context.evidence(
                {"big": True, "page": dataclasses.asdict(reference)},
                ["/page"],
            )
            return advanced_body()

        handler.on_advance = advance
        got: list[bytes] = []
        from awere.protocol.framework import EvidenceRecord, FrameworkHooks

        class Hooks(FrameworkHooks):
            async def evidence(self, evidence: EvidenceRecord) -> None:
                ((_, reference),) = listed_objects(
                    evidence.record, evidence.object_pointers
                )
                got.append(
                    framework_store.get(store_backend.cited_object_of(reference))
                )

        pair = await connect(
            handler,
            hooks=Hooks(),
            framework_backend=store_backend.StoreObjectBackend(
                framework_store, spool_f
            ),  # type: ignore[arg-type]
            host_backend=store_backend.StoreObjectBackend(host_store, spool_h),  # type: ignore[arg-type]
        )
        try:
            await start(pair)
            result = await pair.framework.advance(advance_body())
            assert not result.failed
            assert got == [data]
            assert list(spool_f.iterdir()) == []  # the spool is cleaned
        finally:
            await pair.stop()

    asyncio.run(asyncio.wait_for(scenario(), 60))


def test_read_only_backend_serves_but_takes_no_objects(tmp_path: Path) -> None:
    store = LocalObjectStore(_root(tmp_path, "s"))
    cited_object = store.put(b"hello", media_type="text/plain")
    read_only = LocalObjectStore(_root(tmp_path, "s"), read_only=True)
    backend = store_backend.StoreObjectBackend(
        read_only, _root(tmp_path, "spool"), read_only=True
    )
    reference = wire.ObjectReference(
        digest=cited_object.digest or "", media_type="text/plain", size=5
    )
    assert backend.has(reference)
    reader = backend.open(reference)
    assert reader is not None and reader.read(1, 3) == b"ell"
    missing = wire.ObjectReference(
        digest="sha256:" + hashlib.sha256(b"zz").hexdigest(),
        media_type="text/plain",
        size=2,
    )
    assert not backend.has(missing) and backend.open(missing) is None
    with pytest.raises(ObjectIntegrityError):
        backend.begin(missing)


def _root(base: Path, name: str) -> Path:
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    if name in ("framework", "host", "s"):
        (path / "objects").mkdir(parents=True, exist_ok=True)
        (path / "temporary").mkdir(exist_ok=True)
    return path


def test_memory_backend_round_trip() -> None:
    backend = MemoryObjectBackend()
    reference = backend.add(b"abc", "text/plain")
    assert backend.has(reference)
    writer = backend.begin(
        wire.ObjectReference(digest="sha256:" + "1" * 64, media_type="a/b", size=1)
    )
    writer.write(b"x")
    writer.commit()
    assert backend.objects["sha256:" + "1" * 64] == b"x"


def test_refusals_use_the_shared_type_and_classes() -> None:
    from awere.base.refusal import RefusalClass

    def refused(profile: FrameworkProfile, **hello: object):  # type: ignore[no-untyped-def]
        outcome = negotiate(host_profile(**hello).hello_body(), profile)
        assert not isinstance(outcome, Accepted)
        return outcome.refusal

    base = FrameworkProfile(expected_instance=INSTANCE)
    version = refused(base, versions={10: (13, 13)})
    assert (version.code, version.refusal_class) == (
        "version_unsupported",
        RefusalClass.ENGINEERING,
    )
    token = refused(
        FrameworkProfile(expected_instance=INSTANCE, check_token=lambda t: False)
    )
    assert (token.code, token.refusal_class) == ("token_invalid", RefusalClass.VALIDITY)
    other = refused(FrameworkProfile(expected_instance="other"))
    assert other.refusal_class is RefusalClass.VALIDITY
    features = refused(
        FrameworkProfile(
            expected_instance=INSTANCE, required_features=frozenset({"wake_on"})
        ),
        features=frozenset(),
    )
    assert features.refusal_class is RefusalClass.ENGINEERING
    declarations = refused(
        FrameworkProfile(expected_instance=INSTANCE, check_declarations=lambda d: "x")
    )
    assert declarations.refusal_class is RefusalClass.ENGINEERING


def test_an_entry_id_covers_the_kind_and_the_media_type_in_both_layers() -> None:
    """A change of only the kind or the media type is a new entry id, so a
    host cannot send it as `unchanged`; the run layer agrees."""
    from awere.attempt import snapshots
    from awere.base.protocol.snapshot import entry_id

    page = wire.ObjectReference(
        digest="sha256:" + "1" * 64, media_type="application/octet-stream", size=5
    )
    raw = wire.SnapshotEntryBinary(object=page)
    text = wire.SnapshotEntryBinary(
        object=wire.ObjectReference(digest=page.digest, media_type="text/plain", size=5)
    )
    as_value = wire.SnapshotEntryJson(value=dataclasses.asdict(page))
    number = wire.SnapshotEntryJson(value=5)
    assert len({entry_id(e) for e in (raw, text, as_value, number)}) == 4
    pairs = [
        (raw, snapshots.BinaryEntry(page.digest, 5)),
        (text, snapshots.BinaryEntry(page.digest, 5, "text/plain")),
        (as_value, snapshots.JsonEntry(dataclasses.asdict(page))),
        (number, snapshots.JsonEntry(5)),
    ]
    for wired, stored in pairs:
        assert entry_id(wired) == snapshots.entry_id(stored)
    with pytest.raises(snapshots.SnapshotViolation):
        snapshots.resolve(
            {"a": snapshots.UnchangedEntry(entry_id(text))},
            {"a": snapshots.BinaryEntry(page.digest, 5)},
        )


def test_the_baseline_hashes_an_entry_it_keeps_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`unchanged` is resolved against the baseline's entry ids, which
    are computed once per entry, not at every capture."""
    from awere.base.protocol import snapshot as snapshot_module

    computed: list[object] = []
    entry_id = snapshot_module.entry_id

    def counted(entry: wire.SnapshotEntry) -> str:
        computed.append(entry)
        return entry_id(entry)

    monkeypatch.setattr(snapshot_module, "entry_id", counted)
    big = wire.SnapshotEntryJson(value={"rows": list(range(1000))})
    small = wire.SnapshotEntryJson(value=1)
    baseline = snapshot_module.Baseline()
    baseline.adopt({"big": big, "small": small})
    unchanged = wire.SnapshotEntryUnchanged(entry_id=entry_id(big))
    for turn in range(3):
        fresh = wire.SnapshotEntryJson(value=turn)
        resolved = baseline.resolve(
            wire.Snapshot(entries={"big": unchanged, "small": fresh})
        )
        assert resolved["big"] is big
        baseline.adopt(resolved)
    assert computed.count(big) == 1


@pytest.mark.parametrize("receiver", ["framework", "sdk"])
@pytest.mark.parametrize(
    ("media_type", "size", "code"),
    [
        ("not/a media type", 1, "reference_invalid"),
        ("text/plain", -1, "reference_invalid"),
        ("text/plain", (512 << 30) + 1, "reference_oversized"),
    ],
)
def test_encoded_offers_reach_reference_checks(
    receiver: str, media_type: str, size: int, code: str
) -> None:
    from awere_sdk._protocol import codec as sdk_codec
    from awere_sdk._protocol import errors as sdk_errors
    from awere_sdk._protocol import objects as sdk_objects

    from awere.base.protocol import objects

    data = json.dumps(
        {
            "kind": "offer",
            "id": 1,
            "instance": "",
            "body": {
                "objects": [
                    {
                        "digest": "sha256:" + "f" * 64,
                        "media_type": media_type,
                        "size": size,
                    }
                ]
            },
        }
    ).encode()
    if receiver == "framework":
        offer = MessageCodec("framework").decode(data).body
        assert isinstance(offer, wire.OfferBody)
        with pytest.raises(ProtocolViolation) as framework_error:
            objects.check_reference(offer.objects[0], max_size=512 << 30)
        assert framework_error.value.code == code
    else:
        from awere_sdk._wire import host_protocol_1 as sdk_wire

        offer_sdk = sdk_codec.MessageCodec("host").decode(data).body
        assert isinstance(offer_sdk, sdk_wire.OfferBody)
        with pytest.raises(sdk_errors.ProtocolViolation) as sdk_error:
            sdk_objects.check_reference(offer_sdk.objects[0], max_size=512 << 30)
        assert sdk_error.value.code == code

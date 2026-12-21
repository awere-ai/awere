"""Streamed replies and WebSocket at L2 on bubblewrap (spec S9 9.6.8
step 15 and S7 7.7.1): a component reads server-sent events through the mediator with a raw
socket and sees the first event long before the last; a credential cut in two across
segments reaches neither the client nor the journal; a mediator killed mid-stream leaves
exactly the segments it released in the journal; a recording of the stream serves a
later run the same segments; and a WebSocket upgrade is refused with its own code.

The loopback destinations are reached through `NetworkTesting` pins, which only the
framework's tests set."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import signal
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.records import NETWORK
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.experiment.ids import mint_run_id
from awere.image.store import Store
from awere.localrun.network import NetworkTesting
from awere.localrun.options import AttemptOptions
from awere.localrun.run import run_local
from awere.lock.network_checks import tls_available
from awere.network.confine import MINIMUM_ABI, landlock_abi
from tests.integration.test_network_run import children
from tests.integration.test_sandbox_l2 import (
    image as image,  # noqa: PLC0414 - the module's fixture, used here
)
from tests.integration.test_sandbox_l2 import (
    image_store as image_store,  # noqa: PLC0414
)
from tests.support.network_servers import Authority, Destination, Part, Receipts
from tests.support.packing import pack_sdk
from tests.support.run_runs import run
from tests.support.sandbox_image import needs_bubblewrap
from tests.support.sdk_examples import local_resolver

pytestmark = [
    pytest.mark.integration,
    needs_bubblewrap,
    pytest.mark.skipif(
        landlock_abi() < MINIMUM_ABI, reason=f"needs Landlock ABI {MINIMUM_ABI}"
    ),
    pytest.mark.skipif(not tls_available(), reason="needs cryptography"),
]

REPOSITORY = Path(__file__).resolve().parents[2]
SOURCE = REPOSITORY / "tests" / "support" / "network_stream"
IMAGE_LINE = 'IMAGE = "sha256:" + "0" * 64'
EVENTS = [f"data: {word}\n\n".encode() for word in ("one", "two", "three", "four")]
PAUSE = 1.0
SECRET = "AWERE-SECRET-" + secrets.token_hex(8)
HALF = len(SECRET) // 2
SPLIT = [
    b"data: " + b"x" * 100 + SECRET[:HALF].encode(),
    SECRET[HALF:].encode() + b"\n\n",
    b"data: " + b"y" * 100 + b"\n\n",
]
"""A stream with the credential cut in two across its first two parts."""
POLICY = {
    "methods": ["GET"],
    "paths": ["/"],
    "query": [],
    "request_headers": [],
    "response_headers": ["content-type"],
}
KEY_NEED = {
    "name": "api",
    "position": {"header": "authorization", "prefix": "Bearer "},
    "placeholder": {"environment": "API_KEY"},
}
SSE = [("content-type", "text/event-stream")]
HANG_SECONDS = 300
"""A guard against a hang, not a measure: how long a test waits for a step of the run
that load can slow from a second to tens of seconds."""


def events(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], list[Part]]:
    if str(seen["path"]).startswith("/split"):
        return 200, SSE, [(PAUSE, part) for part in SPLIT]
    return 200, SSE, [(PAUSE, event) for event in EVENTS]


def _route(**members: Any) -> dict[str, Any]:
    return {
        "target": "real",
        "duration_source": {"kind": "declared", "duration": "1"},
        "timeout": "30",
        "limits": {"requests": "none", "bytes": "none"},
        "side_effects": False,
        **members,
    }


def package(base: Path, digest: str) -> None:
    source = base / "source"
    shutil.copytree(SOURCE, source, ignore=shutil.ignore_patterns("__pycache__"))
    text = (source / "streamer.py").read_text()
    (source / "streamer.py").write_text(text.replace(IMAGE_LINE, f'IMAGE = "{digest}"'))
    packed = pack_sdk(source, base / "packages" / "streamer")
    manifest = json.loads((packed / "manifest.json").read_text())
    manifest["network"] = [
        {"name": "plain.test", "optional": True},
        {"name": "secure.test", "optional": True, "credentials": [KEY_NEED]},
    ]
    (packed / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def spec(calls: list[list[str]], **route: Any) -> dict[str, Any]:
    names = sorted({url.split("/")[2] for _, url in calls})
    routes = {
        "plain.test": _route(scheme="http", **route),
        "secure.test": _route(credentials=["key"], **POLICY),
    }
    document: dict[str, Any] = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"streamer": {"path": "packages/streamer"}},
        "instances": {
            "a": {
                "component": "streamer",
                "config": {"name": json.dumps(calls)},
                "launch": {"launcher": "local"},
                "network": names,
            }
        },
        "network": {"routes": {name: routes[name] for name in names}},
        "options": {"isolation": "L2", "end": {"logical_end": "2"}},
    }
    if "secure.test" in names:
        document["instances"]["a"]["credentials"] = {"api": "key"}
        document["credential_identities"] = {
            "key": {"use": "mediated", "scope": "secure.test/", "placeholder": "sk-1"}
        }
    return document


@pytest.fixture
def authority(tmp_path: Path) -> Authority:
    (tmp_path / "ca").mkdir()
    return Authority(tmp_path / "ca")


@pytest.fixture
def servers(authority: Authority) -> Iterator[dict[str, Destination]]:
    made = {
        "plain.test": Destination(events),
        "secure.test": Destination(events, tls=authority, names=("secure.test",)),
    }
    yield made
    for server in made.values():
        server.close()


def pins(servers: dict[str, Destination], authority: Authority) -> NetworkTesting:
    return NetworkTesting(
        {name: ("127.0.0.1", server.port) for name, server in servers.items()},
        authority.pem,
    )


def network(root: Path) -> list[dict[str, Any]]:
    with RunStore(root / STORE, read_only=True) as store:
        attempt = store.attempts()[0][0]
        return [
            cast(dict[str, Any], record.payload)
            for _, record in store.iterate(attempt, only={NETWORK})
        ]


def body_of(root: Path, ref: dict[str, Any]) -> bytes:
    from awere.storage.objects.store import OBJECT_SCHEME
    from awere.values.common import CitedObjectReference

    with RunStore(root / STORE, read_only=True) as store:
        return store.storage.objects.get(
            CitedObjectReference(
                OBJECT_SCHEME,
                ref["digest"],
                digest=ref["digest"],
                media_type=ref["media_type"],
                size=ref["size"],
            )
        )


def offsets_of(parts: list[bytes]) -> list[int]:
    return [sum(len(part) for part in parts[:k]) for k in range(len(parts))]


def answers(result: Any) -> list[dict[str, Any]]:
    (evidence,) = result.evidence
    return json.loads(evidence.record["answers"])


def streamed(
    tmp_path: Path,
    digest: str,
    calls: list[list[str]],
    network_pins: NetworkTesting | None,
    credentials: dict[str, str] | None = None,
    *,
    run_id: str = "run",
    **route: Any,
) -> tuple[Path, Any]:
    package(tmp_path, digest)
    root = tmp_path / "run"
    result = run(
        run_local(
            spec(calls, **route),
            local_resolver(tmp_path),
            root,
            run_id=run_id,
            seed=1,
            options=AttemptOptions(
                network_testing=network_pins, credentials=credentials
            ),
        )
    )
    return root, result


def test_a_stream_reaches_the_client_incrementally_and_websocket_is_refused(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Acknowledge the first complete chunk from inside the sandbox. The upstream
    # withholds the rest until then: buffering the whole reply cannot pass this.
    source = tmp_path / "acknowledging-client"
    shutil.copytree(SOURCE, source, ignore=shutil.ignore_patterns("__pycache__"))
    client = source / "streamer.py"
    text = client.read_text()
    marker = '            chunks.append([now, rest[:length].decode("latin-1")])'
    assert text.count(marker) == 1
    client.write_text(
        text.replace(
            marker,
            marker + "\n            if len(chunks) == 1:\n"
            '                ack = call("ack", "http://plain.test/observed")\n'
            '                assert ack["complete"] and ack["head"].startswith("HTTP/1.1 200")',
        )
    )
    monkeypatch.setattr(f"{__name__}.SOURCE", source)
    observed = threading.Event()

    def wait_for_client() -> None:
        assert observed.wait(30), "client did not receive the first chunk before EOF"

    def gated(
        seen: dict[str, object],
    ) -> tuple[int, list[tuple[str, str]], bytes | list[Part]]:
        if seen["path"] == "/observed":
            observed.set()
            return 200, [], b""
        return (
            200,
            SSE,
            [
                (0, EVENTS[0]),
                (0, wait_for_client),
                *((PAUSE, event) for event in EVENTS[1:]),
            ],
        )

    calls = [
        ["stream", "http://plain.test/events"],
        ["websocket", "http://plain.test/ws"],
    ]
    destination = Destination(gated)
    try:
        given = pins({**servers, "plain.test": destination}, authority)
        root, result = streamed(tmp_path, image[1], calls, given)
        assert observed.is_set()
    finally:
        observed.set()  # unblock the server if the run failed before acknowledging
        destination.close()
    assert result.state == "succeeded", (result.failures, result.hold)
    stream, upgrade = answers(result)
    assert stream["complete"] and "transfer-encoding: chunked" in stream["head"]
    got = [text.encode() for _, text in stream["chunks"]]
    assert b"".join(got) == b"".join(EVENTS) and len(got) >= 2
    assert got[0] == EVENTS[0]  # received while the other events were withheld
    assert upgrade["head"] == ""

    records = network(root)
    (intent,) = [
        r
        for r in records
        if r["phase"] == "intent" and r["request"]["target"] == "/events"
    ]
    streamed_records = [r for r in records if r["network"] == intent["network"]]
    segments = [r for r in streamed_records if r["phase"] == "segment"]
    offsets = offsets_of(got)
    # The last chunk can be journaled before EOF too, if EOF is slow to arrive.
    assert len(segments) in (len(got) - 1, len(got))
    phases = [(r["phase"], r.get("offset")) for r in streamed_records]
    assert phases == [
        ("intent", None),
        *(("segment", offset) for offset in offsets[: len(segments)]),
        ("settled", None),
    ]
    settled = next(r for r in streamed_records if r["phase"] == "settled")
    assert settled["outcome"] == "ok" and settled["response"]["segments"] == offsets
    assert body_of(root, settled["response"]["body"]) == b"".join(EVENTS)
    # each segment names its place and digest; its bytes are the body's only copy
    for record, chunk in zip(segments, got[: len(segments)], strict=True):
        assert record["size"] == len(chunk) and "body" not in record.get("response", {})
        assert record["digest"] == "sha256:" + hashlib.sha256(chunk).hexdigest()
    assert "response" in segments[0] and all("response" not in r for r in segments[1:])
    assert settled["charge"] == {"duration": "1"}  # logical time unchanged
    refused = [r for r in records if r["phase"] == "settled" and not r["route"]]
    assert [r["code"] for r in refused] == ["websocket_unsupported"]


def test_a_credential_split_across_segments_is_scrubbed(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The client acknowledges each chunk it receives, and the destination sends each
    # part only once the last one has reached the client: however late the mediator
    # reads them, the parts are not merged and the credential is cut across segments.
    source = tmp_path / "acknowledging-client"
    shutil.copytree(SOURCE, source, ignore=shutil.ignore_patterns("__pycache__"))
    client = source / "streamer.py"
    text = client.read_text()
    marker = '            chunks.append([now, rest[:length].decode("latin-1")])'
    assert text.count(marker) == 1
    client.write_text(
        text.replace(
            marker,
            marker + '\n            call("ack", "https://secure.test/observed/%d" '
            "% len(chunks))",
        )
    )
    monkeypatch.setattr(f"{__name__}.SOURCE", source)
    receipts = Receipts()

    def gated(
        seen: dict[str, object],
    ) -> tuple[int, list[tuple[str, str]], bytes | list[Part]]:
        path = str(seen["path"])
        if path.startswith("/observed/"):
            receipts.received(int(path.removeprefix("/observed/")))
            return 200, [], b""
        return 200, SSE, receipts.after(SPLIT)

    secure = Destination(gated, tls=authority, names=("secure.test",))
    try:
        root, result = streamed(
            tmp_path,
            image[1],
            [["stream", "https://secure.test/split"]],
            pins({**servers, "secure.test": secure}, authority),
            credentials={"key": SECRET},
        )
    finally:
        receipts.release()
        secure.close()
    assert result.state == "succeeded", (result.failures, result.hold)
    (stream,) = answers(result)
    assert stream["complete"]
    # One chunk a part, as the destination waits: the first released before the
    # value was whole.
    assert len(stream["chunks"]) == len(SPLIT)
    body = "".join(text for _, text in stream["chunks"]).encode()
    assert body == b"".join(SPLIT).replace(SECRET.encode(), b"sk-1")
    # Verify segmentation from the journal, independently of the client's chunks.
    records = network(root)
    recorded = json.dumps(records).encode()
    assert SECRET[:HALF].encode() not in recorded
    assert SECRET[HALF:].encode() not in recorded
    for record in records:
        response = record.get("response")
        if response and response.get("body"):
            data = body_of(root, response["body"])
            assert SECRET[:HALF].encode() not in data
            assert SECRET[HALF:].encode() not in data
    (intent,) = [
        r
        for r in records
        if r["phase"] == "intent" and r["request"]["target"] == "/split"
    ]
    records = [r for r in records if r["network"] == intent["network"]]
    segments = [r for r in records if r["phase"] == "segment"]
    assert len(segments) >= 2 and segments[0]["offset"] == 0
    settled = next(r for r in records if r["phase"] == "settled")
    assert settled["outcome"] == "ok"
    assert body_of(root, settled["response"]["body"]) == body
    offsets = settled["response"]["segments"]
    assert offsets[: len(segments)] == [r["offset"] for r in segments]
    offset = 0
    for record in segments:
        assert record["offset"] == offset
        part = body[record["offset"] : record["offset"] + record["size"]]
        assert len(part) == record["size"] > 0
        assert record["digest"] == "sha256:" + hashlib.sha256(part).hexdigest()
        offset += record["size"]
    assert b"sk-1" in body
    assert settled["credential"] == "key"


def test_a_mediator_killed_mid_stream_leaves_exactly_the_released_segments(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # As in the incrementality test, acknowledge complete chunks from the client.
    # Gate each upstream event separately so load cannot merge the two segments,
    # and kill only once the client has received the second one.
    source = tmp_path / "acknowledging-client"
    shutil.copytree(SOURCE, source, ignore=shutil.ignore_patterns("__pycache__"))
    client = source / "streamer.py"
    text = client.read_text()
    marker = '            chunks.append([now, rest[:length].decode("latin-1")])'
    assert text.count(marker) == 1
    client.write_text(
        text.replace(
            marker,
            marker + '\n            call("ack", "http://plain.test/observed/" '
            "+ rest[:length].hex())",
        )
    )
    monkeypatch.setattr(f"{__name__}.SOURCE", source)
    observed = [threading.Event(), threading.Event()]
    cancelled = threading.Event()
    received: list[bytes] = []
    journaled: list[list[dict[str, Any]]] = []
    killed: list[int] = []

    def wait_for_first() -> None:
        assert observed[0].wait(HANG_SECONDS), (
            "client did not receive the first segment"
        )

    def kill() -> None:
        assert observed[1].wait(HANG_SECONDS), (
            "client did not receive the second segment"
        )
        if cancelled.is_set():
            return
        for pid in children(os.getpid(), "awere.network.parsing"):
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)

    def dying(
        seen: dict[str, object],
    ) -> tuple[int, list[tuple[str, str]], bytes | list[Part]]:
        path = str(seen["path"])
        if path.startswith("/observed/"):
            received.append(bytes.fromhex(path.removeprefix("/observed/")))
            # Read the actual journal while the stream is still open, before
            # permitting the next event or the kill. An ack adds its own exchange.
            records = network(tmp_path / "run")
            (intent,) = [
                r
                for r in records
                if r["phase"] == "intent" and r["request"]["target"] == "/events"
            ]
            journaled.append([r for r in records if r["network"] == intent["network"]])
            if len(received) <= len(observed):
                observed[len(received) - 1].set()
            return 200, [], b""
        return (
            200,
            SSE,
            [
                (0, EVENTS[0]),
                (0, wait_for_first),
                (0, EVENTS[1]),
                (0, kill),
            ],
        )

    slow = Destination(dying)
    try:
        given = pins(servers, authority)
        given = NetworkTesting(
            {**given.addresses, "plain.test": ("127.0.0.1", slow.port)}, given.trust
        )
        # The stream stays open until the kill, so the route's timeout must not end
        # it first: a segment journaled under load can take tens of seconds.
        root, result = streamed(
            tmp_path,
            image[1],
            [["stream", "http://plain.test/events"]],
            given,
            timeout=str(HANG_SECONDS),
        )
    finally:
        cancelled.set()
        for event in observed:
            event.set()  # unblock callbacks on failure without killing on cleanup
        slow.close()
    assert killed
    assert result.hold is not None and result.hold.reason.code == "mediator_lost"
    assert received == EVENTS[:2]
    for count, snapshot in enumerate(journaled, start=1):
        assert [(r["phase"], r.get("offset")) for r in snapshot] == [
            ("intent", None),
            *(("segment", offset) for offset in offsets_of(received[:count])),
        ]
    records = network(root)
    (intent,) = [
        r
        for r in records
        if r["phase"] == "intent" and r["request"]["target"] == "/events"
    ]
    records = [r for r in records if r["network"] == intent["network"]]
    assert [(r["phase"], r.get("offset")) for r in records] == [
        ("intent", None),
        ("segment", 0),
        ("segment", len(EVENTS[0])),
        ("settled", None),
    ]
    # the lost settlement holds the released bytes, their only copy
    lost = records[-1]
    assert (lost["outcome"], lost["resolved"]) == ("mediator_lost", False)
    assert body_of(root, lost["response"]["body"]) == EVENTS[0] + EVENTS[1]
    assert lost["response"]["segments"] == [0, len(EVENTS[0])]
    assert [r["size"] for r in records if r["phase"] == "segment"] == [
        len(EVENTS[0]),
        len(EVENTS[1]),
    ]
    segments = [r for r in records if r["phase"] == "segment"]
    for record, chunk in zip(segments, received, strict=True):
        assert record["digest"] == "sha256:" + hashlib.sha256(chunk).hexdigest()


def test_a_recording_of_a_stream_serves_the_same_segments(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = [["stream", "http://plain.test/events"]]
    run_id = mint_run_id("live")
    live, result = streamed(
        tmp_path, image[1], calls, pins(servers, authority), run_id=run_id
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    (original,) = answers(result)
    from tests.support.run_recordings import recording_from

    recording = recording_from(live)
    (entry,) = recording.entries("plain.test")
    assert entry.response is not None
    offsets = entry.response["segments"]
    sent = [text.encode() for _, text in original["chunks"]]
    assert len(sent) >= 2 and offsets == offsets_of(sent)
    resolver = local_resolver(tmp_path)
    document = spec(calls)
    document["network"]["routes"]["plain.test"] = {
        "scheme": "http",
        "target": {"recording": {"run": run_id}},
        "duration_source": {"kind": "declared", "duration": "1"},
    }
    root = tmp_path / "replica"
    replica = run(
        run_local(
            document,
            resolver,
            root,
            seed=1,
            resolve_recording=lambda selector, route, mode: (selector, None, recording),
        )
    )
    assert replica.state == "succeeded", (replica.failures, replica.hold)
    (served,) = answers(replica)
    assert served["complete"]
    assert [text for _, text in served["chunks"]] == [
        text for _, text in original["chunks"]
    ]  # the same segments, in order, at once:
    # the destination paused `PAUSE` before each event, so the live segments are at
    # least `PAUSE` apart; the recording does not keep those pauses. (When the first
    # segment arrives depends on how fast the replica starts, which load slows.)
    assert served["chunks"][-1][0] - served["chunks"][0][0] < PAUSE
    (settled,) = [r for r in network(root) if r["phase"] == "settled"]
    assert settled["source_mode"] == "recorded"
    assert settled["response"]["segments"] == offsets
    assert not [r for r in network(root) if r["phase"] == "segment"]


def test_a_credentialed_route_takes_its_durations_from_a_latency_model(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
) -> None:
    """A credentialed route with the token latency model: the
    credential process streams and journals the exchange, the parsing process asks
    the model at settlement, and the settlement gets its duration and the model's
    identity; the model sees the scrubbed reply, and the client the whole stream."""
    from awere.localrun.component_pool import ComponentPool
    from awere.localrun.plan import PackageResolver
    from awere.package.pack import pack
    from tests.support.sdk_examples import SCHEMA_POOL

    package(tmp_path, image[1])
    pool = ComponentPool(tmp_path / "components")
    model = tmp_path / "tokens"
    shutil.copytree(REPOSITORY / "examples" / "network" / "latency-tokens", model)
    manifest = json.loads((model / "manifest.json").read_text())
    manifest["image"] = {"digest": image[1]}
    (model / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    placed, _, _ = pool.place(pack(model, tmp_path / "tokens-package").path)
    document = spec([["stream", "https://secure.test/split"]])
    document["network"]["routes"]["secure.test"]["duration_source"] = {
        "kind": "declared",
        "model": {"package": "tokens", "parameters": {"base": "3"}},
    }
    document["network"]["packages"] = {"tokens": {"package": placed}}
    root = tmp_path / "run"
    result = run(
        run_local(
            document,
            PackageResolver(pool, tmp_path, SCHEMA_POOL),
            root,
            seed=1,
            options=AttemptOptions(
                network_testing=pins(servers, authority), credentials={"key": SECRET}
            ),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    (stream,) = answers(result)
    assert stream["complete"]
    assert b"".join(t.encode() for _, t in stream["chunks"]).count(b"sk-1") == 1
    (settled,) = [
        r
        for r in network(root)
        if r["phase"] == "settled" and r["route"] == "secure.test"
    ]
    assert settled["credential"] == "key" and settled["outcome"] == "ok"
    assert settled["charge"]["duration"] == "3" and settled["charge"]["by"]
    assert SECRET.encode() not in body_of(root, settled["response"]["body"])

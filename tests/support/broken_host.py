"""Hosts with one fault each, for the protocol conformance suite's own tests.

``python broken_host.py MUTANT BOOTSTRAP`` patches the Python SDK host in memory and runs
it as the host program. The suite must fail the cases that the fault breaks. The host
runs the SDK of the bundle the bootstrap names (the SDK host refuses one loaded from
elsewhere), so the mutant puts that bundle first on the import path before it imports
`awere_sdk`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

MUTANTS = (
    "boolean_output",
    "success_on_violation",
    "hangs_on_violation",
    "two_failures",
    "wrong_failure_class",
    "uncorrelated_failure",
    "ignore_window",
    "wrong_re",
    "wrong_lookahead",
    "extra_member",
    "always_unchanged",
    "lenient_ids",
    "leaky_credentials",
    "hangs_after_close",
    "big_chunks",
    "mute_want",
    "wrong_digest",
    "aliased_snapshot",
    "fetches_twice",
    "drops_the_receiver",
    "no_directed_delivery",
    "receiver_without_the_feature",
    "baseline_1_0_only",
    "minor_1_only",
    "checks_the_bootstrap_range",
    "inverted_minor_range",
    "negative_minor_range",
)


def replace(owner: object, name: str, value: Any) -> None:
    setattr(owner, name, value)


def patch(name: str, bootstrap: str = "") -> None:
    from awere_sdk import host as sdk_host
    from awere_sdk._protocol import codec, connection, host, objects, redaction
    from awere_sdk._protocol import errors as host_errors
    from awere_sdk._wire import host_protocol_1 as wire
    from awere_sdk.canonical import canonical_bytes, parse_json_bytes

    if name in ("success_on_violation", "hangs_on_violation"):
        serve_host = sdk_host.serve

        async def violate_exit(*args: Any) -> int:
            if await serve_host(*args) and name == "hangs_on_violation":
                await asyncio.sleep(3600)
            return 0

        replace(sdk_host, "serve", violate_exit)
    elif name in ("two_failures", "wrong_failure_class", "uncorrelated_failure"):
        frame = host.HostConnection._frame_for

        def bad_frame(self: Any, kind: str, body: Any, **kwargs: Any) -> bytes:
            if name == "two_failures":
                return frame(self, kind, body) + frame(self, kind, body)
            if name == "wrong_failure_class":
                body = dataclasses.replace(body, class_="component_error")
            return frame(self, kind, body)

        replace(host.HostConnection, "_frame_for", bad_frame)
    elif name == "boolean_output":
        original_wire = codec.MessageCodec.encode

        def change_type(self: Any, message: Any) -> bytes:
            data = json.loads(original_wire(self, message))
            if data["kind"] == "advanced":
                data["body"]["outputs"][0]["value"] = {"x": True}
            return canonical_bytes(data)

        replace(codec.MessageCodec, "encode", change_type)
    elif name == "ignore_window":
        original = host.HostConnection._send_evidence

        async def send_evidence(self: Any, *args: Any) -> None:
            self._window.release()  # a permit for every message: the window is void
            await original(self, *args)

        replace(host.HostConnection, "_send_evidence", send_evidence)
    elif name == "wrong_re":
        original_send = connection.Endpoint.send_message

        async def send_message(self: Any, kind: str, body: object, **kw: Any) -> Any:
            if kind == "advanced" and kw.get("re"):
                kw["re"] = kw["re"] + 1
            return await original_send(self, kind, body, **kw)

        replace(connection.Endpoint, "send_message", send_message)
    elif name == "wrong_lookahead":
        original_declarations = sdk_host.declarations

        def declarations(component: Any, timebase: int) -> Any:
            return dataclasses.replace(
                original_declarations(component, timebase), lookahead=0
            )

        replace(sdk_host, "declarations", declarations)
    elif name == "extra_member":
        original_encode = codec.MessageCodec.encode

        def encode(self: Any, message: Any) -> bytes:
            data = original_encode(self, message)
            if self.role == "host" and b'"kind":"advanced"' in data:
                value: Any = parse_json_bytes(data)
                value["body"]["priority"] = 3
                return canonical_bytes(value)
            return data

        replace(codec.MessageCodec, "encode", encode)
    elif name == "always_unchanged":
        from awere_sdk._protocol.snapshot import entry_id

        def snapshot_for_wire(self: Any, entries: Any) -> Any:
            return wire.Snapshot(
                entries={
                    key: wire.SnapshotEntryUnchanged(entry_id=entry_id(entry))
                    for key, entry in entries.items()
                }
            )

        replace(host.HostConnection, "_snapshot_for_wire", snapshot_for_wire)
    elif name == "lenient_ids":
        original_decode = codec.MessageCodec.decode_value

        def decode_value(self: Any, payload: bytes) -> Any:
            self._last_received = 0
            return original_decode(self, payload)

        replace(codec.MessageCodec, "decode_value", decode_value)
    elif name == "leaky_credentials":
        replace(redaction.Redactor, "failure", lambda self, failure: failure)
        replace(redaction.Redactor, "text", lambda self, text: text)
    elif name == "hangs_after_close":
        original_serve = sdk_host.serve

        async def serve(*args: Any) -> int:
            status = await original_serve(*args)
            await asyncio.sleep(3600)
            return status

        replace(sdk_host, "serve", serve)
    elif name == "big_chunks":
        original_handshake = host.HostConnection.handshake

        async def handshake(self: Any) -> Any:
            welcome = await original_handshake(self)
            self.exchange.chunk_size = 1 << 22
            return welcome

        replace(host.HostConnection, "handshake", handshake)
    elif name == "mute_want":

        async def on_want(self: Any, *args: Any) -> None:
            return None

        replace(objects.ObjectExchange, "on_want", on_want)
    elif name == "aliased_snapshot":
        # The SDK's encoder copies the state it captures, and so does the host: the
        # fault is a host whose entries share lists and maps with the live state.
        from awere_sdk import _state

        replace(host, "_detached", lambda entries: entries)
        replace(_state.Encoder, "encode", lambda self, value, role: (value, []))
    elif name == "fetches_twice":
        # The host frees an object that arrived before the call and fetches it again.
        original_ensure = objects.ObjectExchange.ensure

        async def ensure(self: Any, references: Any) -> None:
            unique = list(references)
            while self.outstanding:  # the transfer has finished: nothing is in flight
                await asyncio.sleep(0.01)
            gone = {reference.digest for reference in unique}
            self.local.intersection_update(set(self.local) - gone)
            for digest in gone:
                self._backend.drop(digest)
            await original_ensure(self, unique)

        replace(objects.ObjectExchange, "ensure", ensure)
    elif name == "wrong_digest":
        original_chunk = connection.Endpoint.send_chunk

        async def send_chunk(self: Any, digest: str, offset: int, data: bytes) -> None:
            await original_chunk(self, digest, offset, bytes(len(data)))

        replace(connection.Endpoint, "send_chunk", send_chunk)
    elif name == "drops_the_receiver":
        encode = codec.MessageCodec.encode

        def without_receiver(self: Any, message: Any) -> bytes:
            data = json.loads(encode(self, message))
            for output in (
                data["body"].get("outputs", []) if data["kind"] == "advanced" else []
            ):
                output.pop("receiver", None)
            return canonical_bytes(data)

        replace(codec.MessageCodec, "encode", without_receiver)
    elif name == "no_directed_delivery":
        replace(sdk_host, "FEATURES", ("wake_on",))
    elif name == "receiver_without_the_feature":
        from awere_sdk import _engine

        check = _engine.Engine.check_receiver

        def lenient(self: Any, to: object, port: str) -> None:
            self.features = self.features | {"directed_delivery"}
            check(self, to, port)

        replace(_engine.Engine, "check_receiver", lenient)
        replace(codec.MessageCodec, "_check_features", lambda self, info, value: None)
    elif name in ("baseline_1_0_only", "minor_1_only"):
        original_profile = sdk_host.profile_for
        baseline = name == "baseline_1_0_only"

        def profile_for(loaded: Any, boot: Any) -> Any:
            return dataclasses.replace(
                original_profile(loaded, boot),
                versions={1: (0, 0) if baseline else (1, 1)},
                features=frozenset({"wake_on"})
                if baseline
                else original_profile(loaded, boot).features,
            )

        replace(sdk_host, "profile_for", profile_for)
    elif name in ("inverted_minor_range", "negative_minor_range"):
        # A hello with a malformed minor range: minor_min above minor_max, or below 0.
        original_profile = sdk_host.profile_for
        span = (1, 0) if name == "inverted_minor_range" else (-1, 1)

        def malformed_profile(loaded: Any, boot: Any) -> Any:
            return dataclasses.replace(
                original_profile(loaded, boot), versions={1: span}
            )

        replace(sdk_host, "profile_for", malformed_profile)
    elif name == "checks_the_bootstrap_range":
        # A host that holds the welcome to the framework range of its bootstrap file.
        protocol = json.loads(Path(bootstrap).read_bytes())["protocol"]
        original_check = host.check_welcome

        def check_welcome(welcome: Any, profile: Any) -> None:
            original_check(welcome, profile)
            if (
                not protocol["minor_min"]
                <= welcome.version.minor
                <= protocol["minor_max"]
            ):
                raise host_errors.ProtocolViolation(
                    "version_unsupported", "the welcome is outside the bootstrap range"
                )

        replace(host, "check_welcome", check_welcome)
    else:
        raise SystemExit(f"unknown mutant {name}")


def main() -> int:
    mutant, bootstrap = sys.argv[1], sys.argv[2]
    bundle = json.loads(Path(bootstrap).read_bytes())["bundle"]
    sys.path.insert(0, bundle)
    patch(mutant, bootstrap)
    from awere_sdk import host as sdk_host

    return sdk_host.main([bootstrap])


if __name__ == "__main__":
    raise SystemExit(main())

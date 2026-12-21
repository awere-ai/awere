"""The cases of the protocol conformance suite that follow a correct framework (S5).

Handshake, every message kind, objects, the evidence window, failures and shutdown, each
against the probe component (`spec/conformance/probe.md`). The cases that break the rules on purpose, and
those that run the protocol vectors, are in `_violations.py`.
"""

from __future__ import annotations

import asyncio
from fractions import Fraction
from typing import Any

from awere.base.canonical import canonical_bytes, parse_json_bytes
from awere.base.digest import sha256_text
from awere.base.generated import host_protocol_1 as wire
from awere.base.lock.manifest import Manifest
from awere.base.protocol.constants import MAJOR
from awere.base.schema.validate import validate
from awere.protocol.failures import check_host_failure
from awere.protocol_conformance.peer import (
    PROBE_DIRECTORY,
    TIMING,
    Fail,
    HostSetup,
    Peer,
    Skip,
    Value,
    build,
)
from awere.protocol_conformance.runner import SHOULD, Trial, case
from awere.protocol_conformance.session import Answer, Session

R = 10**9
"""The default timebase of the suite: ticks per second."""
CREDENTIAL = "s3cr3t-Value-0451"


def ticks(seconds: str, rate: int = R) -> int:
    """Seconds as exact text (``"1/10"``) to ticks at `rate`."""
    return int(Fraction(seconds) * rate)


def command(
    op: str,
    *,
    at: int = 0,
    identifier: str = "i1",
    stamp: int | None = None,
    **members: object,
) -> Value:
    """An `input` carrying a probe command on `cmd`, effective at `at` ticks."""
    return {
        "effective": at,
        "sender": "other",
        "id": identifier,
        "port": "command",
        "stamp": at if stamp is None else stamp,
        "value": {"kind": op, **members},
    }


async def advance_command(
    session: Session,
    op: str,
    *,
    t: int = 0,
    at: int | None = None,
    bound: int | None = None,
    execution: str = "e1",
    identifier: str = "i1",
    **members: Any,
) -> Answer:
    when = t if at is None else at
    return await session.advance(
        t=t,
        bound=bound,
        execution=execution,
        inputs=[command(op, at=when, identifier=identifier, **members)],
    )


def advanced(answer: Answer) -> Value:
    """The body of an `advanced` answer; anything else fails the case."""
    if answer.kind != "advanced":
        raise Fail(f"expected advanced, the host answered {_describe(answer)}")
    return answer.body


def _describe(answer: Answer) -> str:
    if answer.kind == "failure":
        body = answer.body
        return f"failure {body['class']}: {body['message']}"
    return answer.kind


def timers_of(body: Value) -> tuple[list[Value], list[str]]:
    """The timers an `advanced` sets and cancels."""
    changes = body.get("timers") or {}
    return list(changes.get("set", [])), list(changes.get("cancel", []))


def outputs_of(body: Value, port: str = "out") -> list[object]:
    return [o["value"] for o in body.get("outputs", []) if o["port"] == port]


def expected_declarations(timebase: int) -> Value:
    """The probe's declarations as `hello` must restate them (S2 2.3, S5 5.6)."""
    from awere.base.launch.declarations import declarations_from_manifest

    document = parse_json_bytes((PROBE_DIRECTORY / "manifest.json").read_bytes())
    declarations = declarations_from_manifest(
        Manifest.from_document(document), timebase
    )
    value = validate(
        wire.BINDING.schema, wire.BINDING.to_value(declarations), "Declarations"
    )
    assert isinstance(value, dict)
    return value


def _sorted_ports(declarations: Value) -> Value:
    result = dict(declarations)
    result["ports"] = sorted(declarations["ports"], key=lambda p: p["name"])
    return result


def require_equal(actual: object, expected: object, what: str) -> None:
    if isinstance(actual, bytes) or isinstance(expected, bytes):
        equal = type(actual) is type(expected) and actual == expected
    else:
        equal = canonical_bytes(actual) == canonical_bytes(expected)
    if not equal:
        raise Fail(f"{what}: got {actual!r}, expected {expected!r}")


async def expect_exit(peer: Peer, what: str, *, violation: bool = False) -> None:
    """The host exits within the grace period (S5 5.13)."""
    code = await peer.exit_status()
    if code is None:
        raise Fail(f"{what}: the host did not exit within {TIMING.exit_grace:g} s")
    if violation and code == 0:
        raise Fail(f"{what}: the host exited with status zero after a violation")


async def expect_protocol_error(peer: Peer, what: str) -> None:
    """Before welcome there is no instance to fail (S5 5.12 item 6)."""
    sent = await peer.expect_ended(what, allow=("protocol_error",))
    if not sent:
        raise Fail(f"{what}: the host ended the connection without a protocol_error")
    body = sent[0]["body"]
    if not (body["stopped"] and body["why"] and body["fix"]):
        raise Fail(f"{what}: the protocol_error lacks stopped, why or fix")
    await expect_exit(peer, what, violation=True)


# Handshake (S5 5.2.2, 5.6) -----------------------------------------------------------


@case("handshake/hello", "5.6")
async def hello_is_first_and_complete(trial: Trial) -> None:
    """The host starts with one argument, connects, and its first message is `hello`
    with id 1, its instance, protocol 1.0, an implementation and limits."""
    session = await trial.open()
    body = session.hello["body"]
    if not body["implementation"]["name"] or not body["implementation"]["version"]:
        raise Fail("hello names no implementation")
    if body.get("token") is not None:
        raise Fail("hello carries a token on a connection that has none (S5 5.6)")


@case("handshake/declarations", "5.6")
async def hello_restates_the_manifest(trial: Trial) -> None:
    """`hello` restates the probe's declarations, and the features the manifest names."""
    session = await trial.open()
    actual = _sorted_ports(session.hello["body"]["declarations"])
    require_equal(actual, _sorted_ports(expected_declarations(R)), "declarations")
    features = set(session.hello["body"]["features"])
    if "wake_on" not in features:
        raise Fail(f"hello offers features {sorted(features)}, not wake_on")


@case("handshake/lookahead-in-ticks", "5.2.2")
async def hello_states_lookahead_at_the_timebase(trial: Trial) -> None:
    """The bootstrap file's timebase fixes the unit of `lookahead` in `hello`
    (rounded up): 1/10 s is 100 ticks at 1000 per second and 1 tick at 3."""
    for rate, expected in ((1000, 100), (3, 1)):
        session = await trial.open(timebase=rate)
        actual = session.hello["body"]["declarations"]["lookahead"]
        require_equal(actual, expected, f"lookahead at {rate} ticks per second")
        await session.close_peer()


@case("handshake/unix-socket", "5.2.2")
async def unix_socket_connection(trial: Trial) -> None:
    """A host connects to a `unix` socket named in the bootstrap file."""
    setup = HostSetup(
        trial.setup.command,
        trial.setup.bundle,
        trial.setup.entry,
        trial.setup.environment,
        connection="unix",
    )
    session = await trial.open(setup)
    answer = await session.start()
    require_equal(answer.kind, "initialized", "answer to initialize")


@case("handshake/bootstrap-on-stdin", "5.2.2", SHOULD)
async def bootstrap_from_standard_input(trial: Trial) -> None:
    """A host accepts `-` as its one argument and reads the bootstrap file from
    standard input (an implementation MAY pass it that way)."""
    setup = HostSetup(
        trial.setup.command,
        trial.setup.bundle,
        trial.setup.entry,
        trial.setup.environment,
        stdin_bootstrap=True,
    )
    session = await trial.open(setup)
    answer = await session.start()
    require_equal(answer.kind, "initialized", "answer to initialize")


@case("handshake/protocol-error", "5.12")
async def host_stops_at_protocol_error(trial: Trial) -> None:
    """After `protocol_error` instead of `welcome` the host sends nothing more and exits."""
    peer = await Peer.start(trial.setup)
    trial.adopt_peer(peer)
    hello = await peer.expect("hello")
    await peer.send(
        "protocol_error",
        {"fix": "use 1.0", "stopped": "hello", "why": "test"},
        re=hello["id"],
    )
    await peer.expect_ended("after protocol_error", allow=())
    await expect_exit(peer, "after protocol_error")


@case("handshake/unsupported-version", "5.6", SHOULD)
async def host_refuses_a_version_it_does_not_speak(trial: Trial) -> None:
    """A `welcome` that chooses a major version the host does not speak ends the
    connection with a `protocol_error`."""
    peer = await Peer.start(trial.setup)
    trial.adopt_peer(peer)
    hello = await peer.expect("hello")
    await peer.send(
        "welcome",
        {
            "features": [],
            "limits": _limits(),
            "version": {"major": MAJOR + 1, "minor": 0},
        },
        re=hello["id"],
    )
    await expect_protocol_error(peer, f"welcome of major {MAJOR + 1}")


def _limits(**changes: int) -> Value:
    from awere.protocol_conformance.session import DEFAULT_LIMITS

    return {**DEFAULT_LIMITS, **changes}


@case("handshake/feature-not-negotiated", "5.5.2", SHOULD)
async def host_does_not_use_a_feature_that_was_not_negotiated(trial: Trial) -> None:
    """When `wake_on` is not in the welcome, no answer uses it: a request that would
    wait fails the call or is sent without `wake_on`; a `wake_on` is never sent."""
    session = await trial.running(features=frozenset())
    answer = await advance_command(session, "ask", query=1)
    if answer.kind == "advanced" and "wake_on" in answer.body:
        raise Fail("advanced carries wake_on though the feature was not negotiated")
    session = await trial.running(features=frozenset())
    answer = await advance_command(session, "emit", value=1, name="alice")
    if answer.kind == "advanced" and any(
        "receiver" in output for output in answer.body.get("outputs", [])
    ):
        raise Fail("an output has a receiver though the feature was not negotiated")


# Lifecycle calls (S5 5.7) ------------------------------------------------------------


@case("lifecycle/initialize", "5.7.1")
async def initialize_returns_timers(trial: Trial) -> None:
    """`credentials` then `initialize` is answered with `initialized` and the initial
    timers, which start from `t0`; initialize produces no outputs."""
    session = await trial.open()
    config = {"timers": [{"name": "first", "after": "1/2"}]}
    answer = await session.start(config=config, t0=2 * R)
    require_equal(answer.kind, "initialized", "answer to initialize")
    timers = answer.body["timers"]
    require_equal([t["at"] for t in timers], [ticks("5/2")], "initial timers")
    if set(answer.body) - {"timers"}:
        raise Fail(f"initialized has members {sorted(answer.body)}, only timers")
    require_equal(answer.message["instance"], session.peer.instance, "instance")


@case("lifecycle/advance", "5.7.2")
async def advance_returns_outputs(trial: Trial) -> None:
    """`advance` with one input is answered with `advanced`: the output, stamped by
    the framework, ends the call at the time it was produced (R3)."""
    session = await trial.running()
    body = advanced(
        await advance_command(session, "emit", value={"x": 1}, after="1/10")
    )
    require_equal(outputs_of(body), [{"x": 1}], "outputs")
    require_equal(body.get("t_end"), ticks("1/10"), "t_end")


@case("lifecycle/timers", "5.7.2")
async def timers_are_reported_and_fire(trial: Trial) -> None:
    """A timer set in a call is returned in `timers.set`, fires when handed back in
    `timers_due`, and `timers.cancel` names a timer the component cancels."""
    session = await trial.running()
    first = advanced(await advance_command(session, "timer", name="later", after="1/2"))
    timers = timers_of(first)[0]
    require_equal([t["at"] for t in timers], [ticks("1/2")], "timers set")
    timer = timers[0]
    second = advanced(
        await session.advance(
            t=first.get("t_end", 0),
            timers=[timer],
            execution="e2",
        )
    )
    require_equal(outputs_of(second), [{"fired": "later"}], "output of the timer")
    require_equal(second.get("t_end"), ticks("1/2"), "t_end of the timer call")
    third = advanced(
        await advance_command(
            session,
            "timer",
            t=ticks("1/2"),
            at=ticks("1/2"),
            execution="e3",
            identifier="i3",
            name="gone",
            after="1",
        )
    )
    gone = timers_of(third)[0][0]
    fourth = advanced(
        await advance_command(
            session,
            "cancel",
            t=third.get("t_end", ticks("1/2")),
            at=ticks("1"),
            execution="e4",
            identifier="i4",
            name="gone",
        )
    )
    require_equal(
        timers_of(fourth)[1], [gone["id"]], "timers cancelled by the component"
    )


@case("lifecycle/bound", "5.7.2")
async def work_that_reaches_the_bound_becomes_a_timer(trial: Trial) -> None:
    """A component never advances past the bound: an output due after it is returned
    as a timer, and the output appears when that timer is handed back (S2 2.5)."""
    session = await trial.running()
    bound = ticks("1/2")
    first = advanced(
        await advance_command(session, "emit", bound=bound, value="late", after="1")
    )
    if first.get("t_end", 0) > bound:
        raise Fail(f"t_end {first['t_end']} is past the bound {bound}")
    if first.get("outputs"):
        raise Fail("an output due after the bound was sent in the call")
    timers = timers_of(first)[0]
    if not timers:
        raise Fail("the work after the bound was not returned as a timer")
    due = min(timers, key=lambda t: t["at"])
    if due["at"] < first.get("t_end", 0):
        raise Fail(f"timer at {due['at']} is before t_end {first.get('t_end')}")
    second = advanced(
        await session.advance(t=first.get("t_end", 0), timers=[due], execution="e2")
    )
    require_equal(outputs_of(second), ["late"], "output after the timer")
    require_equal(second.get("t_end"), ticks("1"), "t_end after the timer")


@case("lifecycle/directed-output", "5.7.2")
async def a_directed_output_names_its_receiver(trial: Trial) -> None:
    """With `directed_delivery` in use, a directed output carries its `receiver`, and
    an undirected one has none."""
    session = await trial.running()
    if "directed_delivery" not in session.features:
        raise Skip("the host does not offer directed_delivery")
    body = advanced(await advance_command(session, "emit", value=1, name="alice"))
    outputs = [o for o in body["outputs"] if o["port"] == "out"]
    require_equal([o.get("receiver") for o in outputs], ["alice"], "receiver")
    body = advanced(
        await advance_command(
            session,
            "emit",
            t=body.get("t_end", 0),
            execution="e2",
            identifier="i2",
            value=2,
        )
    )
    outputs = [o for o in body["outputs"] if o["port"] == "out"]
    require_equal([o.get("receiver") for o in outputs], [None], "receiver")


@case("lifecycle/request-reply", "5.7.2")
async def requests_wait_for_their_replies(trial: Trial) -> None:
    """A request carries a `request_id` and `wake_on` names it; the reply is
    delivered with `reply_to` set to that id (S3 3.4, S4 4.5.2)."""
    session = await trial.running()
    if "wake_on" not in session.features:
        raise Skip("the host does not offer wake_on")
    body = advanced(await advance_command(session, "ask", query=7))
    asks = [o for o in body["outputs"] if o["port"] == "ask"]
    require_equal([o["value"] for o in asks], [{"query": 7}], "request")
    request_id = asks[0].get("request_id")
    if not request_id:
        raise Fail("the request has no request_id")
    require_equal(
        body.get("wake_on"), {"kind": "replies", "ids": [request_id]}, "wake_on"
    )
    reply = {
        "effective": ticks("1/2"),
        "sender": "other",
        "id": "i-reply",
        "port": "answer",
        "reply_to": request_id,
        "stamp": ticks("1/2"),
        "value": 42,
    }
    second = advanced(
        await session.advance(t=body.get("t_end", 0), inputs=[reply], execution="e2")
    )
    require_equal(
        outputs_of(second), [{"answer": 42, "query": 7}], "output of the reply"
    )


@case("lifecycle/end", "5.7.2")
async def a_component_ends_itself(trial: Trial) -> None:
    """`end{outcome, reason}` is returned at once, at the time it happened (S2 2.6)."""
    session = await trial.running()
    body = advanced(await advance_command(session, "end", after="1/10"))
    require_equal(body.get("end"), {"outcome": "done", "reason": "probe"}, "end")
    require_equal(body.get("t_end"), ticks("1/10"), "t_end")


@case("lifecycle/state-and-snapshot", "5.7.4")
async def capture_and_restore_round_trip(trial: Trial) -> None:
    """`capture` answers with a snapshot whose entries are valid; `captured_ok` makes
    it the baseline; a second host restored from it continues identically."""
    session = await trial.running()
    advanced(await advance_command(session, "set", key="k", value={"v": [1, 2, 3]}))
    advanced(
        await advance_command(
            session, "set", t=0, at=0, execution="e2", identifier="i2", key="n", value=5
        )
    )
    # Without captured_ok nothing becomes the baseline: no entry may be `unchanged`.
    first, _ = await session.capture(confirm=False)
    _no_unchanged(first, "a capture with no baseline")
    second, snapshot = await session.capture(confirm=False)
    _no_unchanged(second, "a capture whose predecessor was not confirmed")
    third, snapshot = await session.capture(confirm=True)
    fourth, again = await session.capture(confirm=True)
    require_equal(again, snapshot, "snapshot of an unchanged component")
    before = advanced(
        await advance_command(
            session, "count", execution="e3", identifier="i3", after="1/10"
        )
    )
    # A second host, restored from the snapshot, continues with the same state.
    other = await trial.open()
    await other.credentials()
    restored = await other.restore(snapshot)
    require_equal(restored.kind, "restored", "answer to restore")
    if restored.body:
        raise Fail(f"restored carries a body: {restored.body}")
    after = advanced(
        await advance_command(
            other, "count", execution="e3", identifier="i3", after="1/10"
        )
    )
    require_equal(outputs_of(after), outputs_of(before), "continuation after restore")
    got = advanced(
        await advance_command(
            other, "get", execution="e4", identifier="i4", key="k", after="1/10"
        )
    )
    require_equal(
        outputs_of(got), [{"key": "k", "value": {"v": [1, 2, 3]}}], "restored state"
    )
    # Right after a restore the restored snapshot is the baseline (S5 5.7.4 item 1).
    held, _ = await other.capture(confirm=True)
    del held, third, fourth


def _no_unchanged(answer: Answer, what: str) -> None:
    for key, entry in answer.body["snapshot"]["entries"].items():
        if entry["kind"] == "unchanged":
            raise Fail(f"{what}: entry {key!r} is unchanged")


@case("lifecycle/baseline-is-a-copy", "5.7.4")
async def a_confirmed_capture_does_not_follow_the_components_data(
    trial: Trial,
) -> None:
    """The baseline that `captured_ok` fixes is a copy: when the component then changes
    a list or map that it captured, the next capture is not sent as `unchanged`."""
    session = await trial.running()
    advanced(await advance_command(session, "append", key="log", value=1))
    await session.capture(confirm=True)
    advanced(
        await advance_command(
            session, "append", execution="e2", identifier="i2", key="log", value=2
        )
    )
    _, snapshot = await session.capture(confirm=True)
    other = await trial.open()
    await other.credentials()
    require_equal((await other.restore(snapshot)).kind, "restored", "restore")
    got = advanced(
        await advance_command(
            other, "get", execution="e3", identifier="i3", key="log", after="1/10"
        )
    )
    require_equal(
        outputs_of(got), [{"key": "log", "value": [1, 2]}], "state after the restore"
    )


@case("lifecycle/restore-refused", "5.7.1")
async def restore_can_be_refused(trial: Trial) -> None:
    """A component that refuses a snapshot answers `refused{reason}`, a normal answer."""
    session = await trial.running()
    advanced(await advance_command(session, "set", key="a", value=1))
    _, snapshot = await session.capture()
    other = await trial.open()
    await other.credentials()
    answer = await other.restore(snapshot, config={"refuse_restore": True})
    require_equal(answer.kind, "refused", "answer to restore")
    if not answer.body["reason"]:
        raise Fail("refused states no reason")


@case("lifecycle/capture-every-boundary", "5.7.1")
async def capture_works_between_any_two_calls(trial: Trial) -> None:
    """A component with the `snapshot` capability answers `capture` after
    `initialize` and between every two calls; there is no 'not capturable' answer."""
    session = await trial.running(config={"timers": [{"name": "t", "after": "1"}]})
    answer, _ = await session.capture()
    require_equal(answer.kind, "captured", "capture right after initialize")
    for number in range(3):
        advanced(
            await advance_command(
                session,
                "set",
                execution=f"e{number}",
                identifier=f"i{number}",
                key=f"k{number}",
                value=number,
            )
        )
        answer, _ = await session.capture()
        require_equal(answer.kind, "captured", f"capture after call {number}")


# Evidence (S5 5.7.3) -----------------------------------------------------------------


@case("evidence/records", "5.7.3")
async def evidence_precedes_the_answer(trial: Trial) -> None:
    """Evidence goes out during the call: `sequence` counts from 1 in each execution, the
    execution id is the call's, and the answer follows the records."""
    session = await trial.running()
    first = await advance_command(session, "evidence", n=3, execution="e1")
    advanced(first)
    require_equal(
        [m["body"]["sequence"] for m in first.evidence],
        [1, 2, 3],
        "sequence of the first call",
    )
    require_equal(
        [m["body"]["record"]["i"] for m in first.evidence], [0, 1, 2], "records"
    )
    second = await advance_command(
        session, "evidence", n=2, execution="e2", identifier="i2"
    )
    advanced(second)
    require_equal(
        [m["body"]["sequence"] for m in second.evidence],
        [1, 2],
        "sequence restarts per execution",
    )


@case("evidence/objects", "5.7.3")
async def evidence_objects_are_fetched_before_receipt(trial: Trial) -> None:
    """Evidence pointers resolve within the record, and its bytes arrive before receipt."""
    session = await trial.running()
    answer = await advance_command(session, "evidence", n=1, size=257)
    advanced(answer)
    (message,) = answer.evidence
    require_equal(message["body"]["object_pointers"], ["/image"], "evidence pointers")
    reference = message["body"]["record"]["image"]
    expected = bytes(i % 251 for i in range(257))
    require_equal(reference["digest"], sha256_text(expected), "evidence object digest")
    require_equal(
        session.objects[reference["digest"]], expected, "evidence object bytes"
    )


@case("evidence/window", "5.7.3")
async def the_host_respects_the_window(trial: Trial) -> None:
    """At most the negotiated number of evidence messages is unacknowledged; the host
    waits for receipts beyond that, and goes on as they arrive (backpressure)."""
    for window in (1, 2):
        session = await trial.running(limits={"evidence_window": window})
        total = window + 3
        held: list[Value] = []

        async def hold(received, held=held) -> None:  # type: ignore[no-untyped-def]
            held.append(received.message)

        session.on_evidence = hold
        call = await session.send_advance(
            t=0,
            inputs=[command("evidence", n=total)],
            execution="e1",
        )
        waiter = asyncio.ensure_future(session.converse(call, execution="e1"))
        try:
            await _until(lambda held=held, window=window: len(held) >= window)
            await asyncio.sleep(TIMING.quiet + 0.3)
            require_equal(len(held), window, f"evidence sent with window {window}")
            sent = window
            while sent < total:
                receipt = held[sent - window]
                await session.acknowledge(receipt)
                sent += 1
                await _until(lambda held=held, sent=sent: len(held) >= sent)
                await asyncio.sleep(0.1)
                require_equal(len(held), sent, "evidence after one receipt")
            for receipt in held[total - window :]:
                await session.acknowledge(receipt)
            answer = await asyncio.wait_for(waiter, 30)
        finally:
            if not waiter.done():
                waiter.cancel()
        advanced(answer)
        require_equal(
            session.max_unacknowledged, window, "the most evidence unacknowledged"
        )


async def _until(condition, timeout: float = 30.0) -> None:  # type: ignore[no-untyped-def]
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise Fail("the host did not send the evidence that its window allows")
        await asyncio.sleep(0.02)


# Objects (S5 5.10) -------------------------------------------------------------------


@case("objects/output", "5.10")
async def an_output_object_arrives_in_chunks(trial: Trial) -> None:
    """An object in an output is announced (`offer`) or fetched with `want`, then sent
    as contiguous chunks of at most the negotiated size, and verified by digest."""
    session = await trial.running(limits={"chunk_size": 65536})
    size = 300_000
    body = advanced(await advance_command(session, "binary", size=size))
    blobs = [o for o in body["outputs"] if o["port"] == "binary"]
    if len(blobs) != 1:
        raise Fail(f"expected one object output on binary, got {body['outputs']}")
    require_equal(blobs[0].get("object_pointers", []), [""], "binary objects")
    reference = blobs[0]["value"]
    require_equal(reference["size"], size, "size of the object")
    expected = bytes(number % 251 for number in range(size))
    require_equal(reference["digest"], sha256_text(expected), "digest")
    require_equal(session.objects[reference["digest"]], expected, "bytes received")
    empty = advanced(
        await advance_command(
            session, "binary", execution="e2", identifier="i2", size=0
        )
    )
    blob = [o for o in empty["outputs"] if o["port"] == "binary"][0]["value"]
    require_equal(blob["size"], 0, "size of the empty object")


@case("objects/serving", "5.10.2")
async def the_host_serves_what_it_referenced(trial: Trial) -> None:
    """A host serves every object it referenced until its next lifecycle call, and
    answers a `want` for any other digest with `unavailable`."""
    session = await trial.running()
    body = advanced(await advance_command(session, "binary", size=1000))
    reference = [o for o in body["outputs"] if o["port"] == "binary"][0]["value"]
    peer = session.peer
    strange = sha256_text(b"never referenced")
    ask = await peer.send("want", {"digests": [strange]})
    answer = await peer.expect("unavailable", re=ask)
    require_equal(answer["body"]["digests"], [strange], "unavailable digests")
    del session.objects[reference["digest"]]
    session.incoming[reference["digest"]] = _transfer(reference)
    await peer.send("want", {"digests": [reference["digest"]]})
    await session.have(reference)
    require_equal(len(session.objects[reference["digest"]]), 1000, "fetched again")


def whole_object_input(reference: Value) -> Value:
    """An input on `blob_in` whose value is one object (S5 5.7.2)."""
    return {
        "effective": 0,
        "sender": "other",
        "id": "i-binary",
        "object_pointers": [""],
        "port": "binary_in",
        "stamp": 0,
        "value": reference,
    }


def _transfer(reference: Value):  # type: ignore[no-untyped-def]
    from awere.protocol_conformance.session import Transfer

    return Transfer(reference)


@case("objects/input", "5.10.2")
async def the_host_fetches_input_objects(trial: Trial) -> None:
    """An input object is fetched with `want` (the host lacks it); the framework serves
    it in chunks and the component sees its bytes."""
    session = await trial.running(limits={"chunk_size": 65536})
    data = bytes((number * 7) % 256 for number in range(200_000))
    reference = session.hold(data)
    item = whole_object_input(reference)
    body = advanced(await session.advance(t=0, inputs=[item]))
    import hashlib

    require_equal(
        outputs_of(body),
        [{"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}],
        "what the component saw",
    )


@case("objects/nested-output", "5.7.2")
async def an_object_inside_an_output_value_is_listed(trial: Trial) -> None:
    """An object inside an output value is its reference at that position, and the
    output lists its JSON pointer in `objects`; its bytes arrive by 5.10."""
    session = await trial.running(limits={"chunk_size": 65536})
    size = 70_000
    body = advanced(await advance_command(session, "document", caption="c", size=size))
    docs = [o for o in body["outputs"] if o["port"] == "document"]
    if len(docs) != 1:
        raise Fail(f"expected one output on document, got {body['outputs']}")
    expected = bytes(number % 251 for number in range(size))
    reference = {
        "digest": sha256_text(expected),
        "media_type": "image/png",
        "size": size,
    }
    require_equal(
        docs[0]["value"], {"caption": "c", "image": reference}, "document value"
    )
    require_equal(docs[0].get("object_pointers"), ["/image"], "document objects")
    require_equal(session.objects[reference["digest"]], expected, "bytes received")


@case("objects/nested-input", "5.7.2")
async def the_host_restores_an_object_inside_an_input_value(trial: Trial) -> None:
    """An object listed in an input's `objects` is fetched before the call, and the
    component sees the object's bytes at that position of the value."""
    session = await trial.running(limits={"chunk_size": 65536})
    data = bytes((number * 3) % 256 for number in range(90_000))
    reference = {**session.hold(data), "media_type": "image/png"}
    item = {
        "effective": 0,
        "sender": "other",
        "id": "i-document",
        "object_pointers": ["/image"],
        "port": "document_in",
        "stamp": 0,
        "value": {"caption": "seen", "image": reference},
    }
    body = advanced(await session.advance(t=0, inputs=[item]))
    import hashlib

    require_equal(
        outputs_of(body),
        [
            {
                "caption": "seen",
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        ],
        "what the component saw",
    )


@case("objects/offer", "5.10.2")
async def the_host_answers_an_offer_with_a_want(trial: Trial) -> None:
    """An `offer` of objects the host lacks is answered with a `want` (re = the offer)
    listing them; after the chunks the host holds them and asks for nothing more."""
    session = await trial.running(limits={"chunk_size": 65536})
    data = b"offered-object-" * 5000
    reference = session.hold(data)
    peer = session.peer
    offer = await peer.send("offer", {"objects": [reference]})
    want = await peer.expect("want", re=offer)
    require_equal(want["body"]["digests"], [reference["digest"]], "wanted digests")
    await peer.serve_object(data, reference["digest"])
    item = whole_object_input(reference)
    call = await session.send_advance(t=0, inputs=[item])
    answer = await session.converse(call, execution="e1")
    advanced(answer)
    require_equal(
        [digest for want in session.wants for digest in want["body"]["digests"]],
        [],
        "digests the host wanted after the chunks",
    )


@case("objects/unavailable", "5.10.2", SHOULD)
async def unavailable_from_the_framework_fails_the_call(trial: Trial) -> None:
    """When the framework answers a `want` with `unavailable`, the call fails (or the
    host ends the connection); it does not hang or invent the object."""
    session = await trial.running()
    data = b"x" * 5000
    reference = session.hold(data)
    session.referenced.discard(reference["digest"])  # the framework will refuse
    item = whole_object_input(reference)
    call = await session.peer.send(
        "advance",
        {
            "bound": {"kind": "none"},
            "execution": "e1",
            "inputs": [item],
            "t": 0,
            "timers_due": [],
        },
    )
    answer = await session.converse(call, execution="e1")
    if answer.kind != "failure":
        raise Fail(
            f"the call was answered with {answer.kind} for an unavailable object"
        )


# Credentials and failures (S5 5.9, 5.12) -----------------------------------------------------


@case("credentials/delivery", "5.9")
async def credentials_reach_the_component(trial: Trial) -> None:
    """The needs of `credentials` are available to the component for its life."""
    session = await trial.running(credentials={"token": CREDENTIAL})
    body = advanced(await advance_command(session, "credential_length", need="token"))
    require_equal(
        outputs_of(body), [{"length": len(CREDENTIAL)}], "the credential's length"
    )


@case("failures/component-error", "5.12")
async def a_component_error_is_reported(trial: Trial) -> None:
    """A failing component is answered with `failure`: class `component_error`, finder
    `host`, the call, and a message; the answer names the call (`re`)."""
    session = await trial.running()
    answer = await advance_command(session, "fail", message="probe went wrong")
    _check_failure(answer, "advance", execution="e1", text="probe went wrong")


@case("failures/initialize", "5.12")
async def a_failed_initialize_is_reported(trial: Trial) -> None:
    """`initialize` that fails is answered with a `failure` of the call `initialize`."""
    session = await trial.open()
    answer = await session.start(config={"fail_initialize": "cannot start"})
    _check_failure(answer, "initialize", execution=None, text="cannot start")


@case("failures/credential-redaction", "5.9")
async def credentials_are_redacted_from_failures(trial: Trial) -> None:
    """The host redacts credentials from the diagnostics it sends: a failure whose text
    contains a credential does not carry it (message, detail, diagnosis)."""
    session = await trial.running(credentials={"token": CREDENTIAL})
    answer = await advance_command(session, "leak", need="token")
    _check_failure(answer, "advance", execution="e1", text="the credential is")
    for member in ("message", "detail", "component_diagnosis"):
        if CREDENTIAL in str(answer.body.get(member)):
            raise Fail(f"the failure's {member} carries the credential (S5 5.9)")


def _check_failure(
    answer: Answer, call: str, *, execution: str | None, text: str
) -> None:
    if answer.kind != "failure":
        raise Fail(f"expected a failure, the host answered {answer.kind}")
    body = answer.body
    try:
        check_host_failure(build("FailureBody", body))
    except Exception as error:  # noqa: BLE001
        raise Fail(f"a failure that a host may not send: {error}") from None
    require_equal(body["class"], "component_error", "failure class")
    require_equal(body["finder"], "host", "failure finder")
    # An omitted optional member stays absent (S5 5.5.2 item 4).
    expected_call = (
        {"kind": call} if execution is None else {"execution": execution, "kind": call}
    )
    require_equal(body.get("call"), expected_call, "the failed call")
    if text not in body["message"]:
        raise Fail(f"the failure message {body['message']!r} lacks {text!r}")


# Shutdown (S5 5.13) --------------------------------------------------------------------


@case("shutdown/close", "5.13")
async def close_is_answered_and_the_host_exits(trial: Trial) -> None:
    """`close` is answered with `closed` (re = the close), nothing follows but an
    optional `bye`, and the host exits."""
    session = await trial.running()
    answer = await session.close("run ended")
    require_equal(answer.kind, "closed", "answer to close")
    peer = session.peer
    while True:
        received = await peer.receive()
        if received.kind == "eof":
            break
        if received.kind != "bye":
            raise Fail(f"{received.kind} after closed")
    await expect_exit(peer, "after close")


@case("shutdown/close-before-initialize", "5.13", SHOULD)
async def close_before_initialize(trial: Trial) -> None:
    """`close` right after `welcome` (no `initialize`) is answered and the host exits."""
    session = await trial.open()
    await session.credentials()
    answer = await session.close()
    require_equal(answer.kind, "closed", "answer to close")
    await expect_exit(session.peer, "after close")


@case("shutdown/connection-lost", "5.13", SHOULD)
async def the_host_exits_when_the_connection_ends(trial: Trial) -> None:
    """A connection that ends without `close` (the framework died) makes the host
    exit; it does not wait forever."""
    session = await trial.running()
    session.peer.writer.transport.abort()
    await expect_exit(session.peer, "after the connection was lost")

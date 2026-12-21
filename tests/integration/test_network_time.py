"""Network time at L2 on bubblewrap (spec S4 4.5.7, S5
5.7.5, S9 9.6.9 item 12): an SDK component whose task fetches two URLs one after the
other is charged 2D, and alongside D; a `real` route to a loopback server takes its
durations from a latency model, the token model of `examples/network/latency-tokens`; a
recording of that route serves a later run with the durations it had live; and a
`measured` route's interval lies on the upstream socket, after the intent's flush."""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.records import COMMIT, NETWORK
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.experiment.ids import mint_run_id
from awere.image.store import Store
from awere.localrun.component_pool import ComponentPool
from awere.localrun.network import NetworkTesting
from awere.localrun.options import AttemptOptions
from awere.localrun.plan import PackageResolver
from awere.localrun.run import run_local
from awere.network.attempt import NetworkAttempt
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.package.pack import pack
from tests.integration.test_replay_verification import assert_altered_store_refused
from tests.integration.test_sandbox_l2 import (
    image as image,  # noqa: PLC0414 - the module's fixture, used here
)
from tests.integration.test_sandbox_l2 import (
    image_store as image_store,  # noqa: PLC0414
)
from tests.support.network_servers import Destination, echo
from tests.support.packing import pack_sdk
from tests.support.run_runs import run
from tests.support.sandbox_image import needs_bubblewrap
from tests.support.sdk_examples import SCHEMA_POOL

pytestmark = [
    pytest.mark.integration,
    needs_bubblewrap,
    pytest.mark.skipif(
        landlock_abi() < MINIMUM_ABI, reason=f"needs Landlock ABI {MINIMUM_ABI}"
    ),
]

REPOSITORY = Path(__file__).resolve().parents[2]
CLOCK = REPOSITORY / "tests" / "support" / "network_clock"
TOKENS = REPOSITORY / "examples" / "network" / "latency-tokens"
IMAGE_LINE = 'IMAGE = "sha256:" + "0" * 64'
URLS = "http://plain.test/{step}"
LIMITS = {"requests": "none", "bytes": "none"}
USAGE = {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 50}}


def setup(
    base: Path, digest: str, *, reject_transient: bool = False
) -> tuple[PackageResolver, str]:
    """The clock component and the token model, with the image `digest`."""
    pool = ComponentPool(base / "components")
    source = base / "source"
    shutil.copytree(CLOCK, source, ignore=shutil.ignore_patterns("__pycache__"))
    text = (source / "clock.py").read_text()
    (source / "clock.py").write_text(text.replace(IMAGE_LINE, f'IMAGE = "{digest}"'))
    pack_sdk(source, base / "packages" / "clock")
    model = base / "tokens"
    shutil.copytree(TOKENS, model)
    if reject_transient:
        code = model / "bundle" / "tokens.py"
        code.write_text(
            code.read_text().replace(
                "    counted = tokens(reply)",
                '    if isinstance(reply, dict) and reply.get("status") == 429:\n'
                '        raise ValueError("transient reply reached the latency model")\n'
                "    counted = tokens(reply)",
            )
        )
    manifest = json.loads((model / "manifest.json").read_text())
    manifest["image"] = {"digest": digest}
    (model / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    placed, _, _ = pool.place(pack(model, base / "tokens-package").path)
    return PackageResolver(pool, base, SCHEMA_POOL), placed


def spec(mode: str, route: dict[str, Any], tokens: str | None = None) -> dict[str, Any]:
    network: dict[str, Any] = {
        "routes": {
            "plain.test": {
                "scheme": "http",
                "timeout": "30",
                "limits": LIMITS,
                **route,
            }
        }
    }
    if tokens is not None:
        network["packages"] = {"tokens": {"package": tokens}}
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"clock": {"path": "packages/clock"}},
        "instances": {
            "a": {
                "component": "clock",
                "config": {"name": f"{mode} {URLS}"},
                "launch": {"launcher": "local"},
                "network": ["plain.test"],
            }
        },
        "network": network,
        "options": {"isolation": "L2", "end": {"logical_end": "2"}},
    }


REAL = {"target": "real", "side_effects": False}
CONSTANT = {**REAL, "duration_source": {"kind": "declared", "duration": "2"}}
MODEL = {
    **REAL,
    "duration_source": {
        "kind": "declared",
        "model": {"package": "tokens", "parameters": {"base": "1"}},
    },
}


def journal(root: Path) -> list[tuple[str, dict[str, Any]]]:
    with RunStore(root / STORE, read_only=True) as store:
        attempt = store.attempts()[0][0]
        return [
            (record.record_type, cast(dict[str, Any], record.payload))
            for _, record in store.iterate(attempt)
        ]


def charged(root: Path) -> tuple[int, list[dict[str, Any]]]:
    """The charge of the call with requests, and its settled requests."""
    records = journal(root)
    (charge,) = [
        p["charge"] for kind, p in records if kind == COMMIT and p["charge"] is not None
    ]
    calls = [p for kind, p in records if kind == NETWORK and p["phase"] == "settled"]
    return charge, calls


def usage(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
    return 200, [("content-type", "application/json")], json.dumps(USAGE).encode()


def run_clock(
    base: Path,
    document: dict[str, Any],
    resolver: PackageResolver,
    answer: Any = echo,
    *,
    run_id: str = "run",
) -> tuple[int, list[dict[str, Any]], Any]:
    server = Destination(answer)
    try:
        pins = NetworkTesting({"plain.test": ("127.0.0.1", server.port)})
        result = run(
            run_local(
                document,
                resolver,
                base,
                run_id=run_id,
                seed=1,
                options=AttemptOptions(network_testing=pins),
            )
        )
    finally:
        server.close()
    assert result.state == "succeeded", (result.failures, result.hold)
    return (*charged(base), result)


def test_sequential_fetches_cost_2d_and_parallel_ones_d(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    resolver, _ = setup(tmp_path, image[1])
    sequential, calls, result = run_clock(
        tmp_path / "s", spec("sequential", CONSTANT), resolver
    )
    parallel, alongside, _ = run_clock(
        tmp_path / "p", spec("parallel", CONSTANT), resolver
    )
    assert sequential == 2 * parallel and parallel > 0
    assert [c["task"] for c in calls] == [
        {"id": "1", "sent": 1, "taken": 2},
        {"id": "1", "sent": 3, "taken": 4},
    ]  # send, take, send, take
    assert sorted(c["task"]["sent"] for c in alongside) == [1, 2]
    assert sorted(c["task"]["taken"] for c in alongside) == [3, 4]
    assert all("awere-task" not in dict(c["request"]["headers"]) for c in calls)
    (evidence,) = result.evidence
    assert evidence.record["a"][0] == evidence.record["b"][0] == 200


def test_replay_refuses_an_altered_store_with_a_rebuilt_chain(
    tmp_path: Path, image: tuple[Store, str], capsys: pytest.CaptureFixture[str]
) -> None:
    resolver, _ = setup(tmp_path, image[1])
    root = tmp_path / "original"
    expected, _, _ = run_clock(root, spec("sequential", CONSTANT), resolver)
    assert_altered_store_refused(root, tmp_path / "altered", expected, capsys)


def test_a_real_route_takes_its_durations_from_the_token_model(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    resolver, tokens = setup(tmp_path, image[1])
    constant, _, _ = run_clock(tmp_path / "c", spec("sequential", CONSTANT), resolver)
    # base 1 s and 50 output tokens at 1/50 s: 2 s per request, as the constant
    modelled, calls, _ = run_clock(
        tmp_path / "m", spec("sequential", MODEL, tokens), resolver, usage
    )
    assert modelled == constant
    assert [c["charge"]["duration"] for c in calls] == ["2", "2"]
    assert len({c["charge"]["by"] for c in calls}) == 1
    # a reply without `usage` costs the base alone
    bare, calls, _ = run_clock(
        tmp_path / "b", spec("sequential", MODEL, tokens), resolver
    )
    assert bare * 2 == constant and [c["charge"]["duration"] for c in calls] == [
        "1",
        "1",
    ]


def test_a_recording_is_served_with_the_durations_it_had_live(
    tmp_path: Path, image: tuple[Store, str], capsys: pytest.CaptureFixture[str]
) -> None:
    resolver, tokens = setup(tmp_path, image[1])
    run_id = mint_run_id("live")
    live, originals, _ = run_clock(
        tmp_path / "live",
        spec("parallel", MODEL, tokens),
        resolver,
        usage,
        run_id=run_id,
    )
    from tests.support.run_recordings import recording_from

    recording = recording_from(tmp_path / "live")
    assert [entry.duration for entry in recording.entries("plain.test")] == ["2", "2"]
    replica = spec(
        "parallel",
        {
            "target": {"recording": {"run": run_id}},
            "duration_source": MODEL["duration_source"],
        },
        tokens,
    )
    for field in ("limits", "timeout", "side_effects"):
        replica["network"]["routes"]["plain.test"].pop(field, None)
    root = tmp_path / "replica"
    result = run(
        run_local(
            replica,
            resolver,
            root,
            seed=1,
            resolve_recording=lambda selector, route, mode: (selector, None, recording),
        )
    )  # no server
    assert result.state == "succeeded", (result.failures, result.hold)
    served, calls = charged(root)
    assert served == live
    assert [c["source_mode"] for c in calls] == ["recorded"] * 2
    assert [c["charge"] for c in calls] == [c["charge"] for c in originals]


def test_a_measured_interval_lies_on_the_upstream_socket(
    tmp_path: Path, image: tuple[Store, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver, _ = setup(tmp_path, image[1])
    pause = 0.4
    attach = NetworkAttempt.attach

    def slowly(
        self: NetworkAttempt,
        write: Callable[..., None],
        put: Any,
        spool: Any = None,
        **kwargs: Any,
    ) -> None:
        def written(payload: dict[str, object], durable: bool) -> None:
            if payload["phase"] == "intent":
                time.sleep(pause)  # a slow flush of the intent
            write(payload, durable)

        attach(self, written, put, spool, **kwargs)

    monkeypatch.setattr(NetworkAttempt, "attach", slowly)
    handled: list[int] = []

    def answer(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        handled.append(time.monotonic_ns())  # the request read, the reply not sent
        return echo(seen)

    measured = {**REAL, "duration_source": {"kind": "measured"}}
    charge, calls, _ = run_clock(
        tmp_path / "t", spec("sequential", measured), resolver, answer
    )
    assert len(handled) == len(calls) == 2
    for call, at in zip(
        sorted(calls, key=lambda c: c["wall"][0]), handled, strict=True
    ):
        start, end = call["wall"]
        first, last = call["charge"]["interval"]
        assert start + pause * 1e9 <= first <= last <= end  # after the flush
        # On the upstream socket: from the request's first byte to the reply's last,
        # around the destination's own handling (one monotonic clock for all the
        # processes). How long that takes depends on load, so it is not bounded.
        assert first < at < last
    assert charge > 0


@pytest.mark.parametrize("modelled", [False, True])
def test_a_429_retry_costs_one_duration_live_and_from_an_export(
    tmp_path: Path,
    image: tuple[Store, str],
    capsys: pytest.CaptureFixture[str],
    modelled: bool,
) -> None:
    resolver, tokens = setup(tmp_path, image[1], reject_transient=True)
    route = MODEL if modelled else CONSTANT
    model = tokens if modelled else None
    seen: list[dict[str, object]] = []

    def retry(request: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        seen.append(request)
        if len(seen) == 1:
            return 429, [("content-type", "text/plain")], b"retry this request"
        return usage(request)

    run_id = mint_run_id("live")
    live, originals, result = run_clock(
        tmp_path / "live", spec("retry", route, model), resolver, retry, run_id=run_id
    )
    assert len(seen) == 2 and seen[0]["path"] == seen[1]["path"]
    assert [c["response"]["status"] for c in originals] == [429, 200]
    assert originals[0]["charge"] is None
    assert originals[1]["charge"]["duration"] == "2"
    assert [c["task"] for c in originals] == [
        {"id": "1", "sent": 1, "taken": 2},
        {"id": "1", "sent": 3, "taken": 4},
    ]
    # Both requests are in one SDK task. The 429 moves neither it nor the call.
    constant, _, _ = run_clock(
        tmp_path / "constant", spec("sequential", CONSTANT), resolver
    )
    assert 2 * live == constant
    assert result.evidence[0].record["a"] == [429, "retry this request"]

    from tests.support.run_recordings import recording_from

    recording = recording_from(tmp_path / "live")
    listed = recording.entries("plain.test")
    assert [entry.status for entry in listed] == [429, 200]
    assert listed[0].duration is None
    replica = spec(
        "retry",
        {
            "target": {"recording": {"run": run_id}},
            "duration_source": route["duration_source"],
        },
        model,
    )
    for field in ("limits", "timeout", "side_effects"):
        replica["network"]["routes"]["plain.test"].pop(field, None)
    root = tmp_path / "replica"
    replayed = run(
        run_local(
            replica,
            resolver,
            root,
            seed=1,
            resolve_recording=lambda selector, route, mode: (selector, None, recording),
        )
    )
    assert replayed.state == "succeeded", (replayed.failures, replayed.hold)
    served, calls = charged(root)
    assert served == live
    assert replayed.evidence[0].record == result.evidence[0].record
    assert [c["source_mode"] for c in calls] == ["recorded", "recorded"]
    assert calls[0]["charge"] is None
    assert calls[1]["charge"] == originals[1]["charge"]

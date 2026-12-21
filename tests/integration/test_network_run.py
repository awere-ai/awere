"""The network end to end (spec S9 9.10, S7 7.7.1): a component at L2 on
bubblewrap calls a loopback HTTP and a loopback HTTPS server through the mediator's
proxy, planned from a run spec with routes; every request is journaled as an intent
and a settlement, its bodies stored once, its time charged into `run.committed`. A
mediator killed mid-request settles the open intent as `mediator_lost` before the
hold; a framework killed mid-request leaves an intent with no settlement, which reads
the same way, and the mediator ends with it. A restore of a run with calls starts a
new mediator and calls again.

The loopback destinations use test pins or public run-spec pins; the latter also
exercise bound names, credentials and recording replay.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from fractions import Fraction
from math import ceil
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.changes import Rebind, SetConfig
from awere.attempt.netrecovery import NetworkChoice
from awere.attempt.records import (
    ATTEMPT_STARTED_RECORD_VERSION,
    COMMIT,
    FAILURE,
    HOLD,
    NETWORK,
    RETRY,
    STOP,
)
from awere.attempt.store import RunStore, stream_of
from awere.attempt.values import AttemptEngineering, RunControlRefused
from awere.base.experiment_layout import STORE
from awere.base.lock.manifest import Manifest
from awere.base.refusal import Refused
from awere.cli.entry import main
from awere.experiment.ids import mint_run_id
from awere.export.checkpoint_file import create_checkpoint_file, open_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.run_export import RUN_EXPORT_VERSION
from awere.export.verification import inspect_run_export
from awere.image.store import Store
from awere.localrun.network import NetworkTesting, framework_verify
from awere.localrun.options import AttemptOptions
from awere.localrun.run import (
    derive_from_file,
    derive_local,
    restore_local,
    run_local,
    start_local,
    store_lock,
)
from awere.lock.network_checks import tls_available
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.network.policy import substitution_check
from awere.network.upstream import tls_context, trust_snapshot
from awere.runs.network import calls, record_tags
from awere.sandbox.planning import SandboxRequest
from tests.integration.test_sandbox_l2 import (
    image as image,  # noqa: PLC0414 - the module's fixture, used here
)
from tests.integration.test_sandbox_l2 import (
    image_store as image_store,  # noqa: PLC0414
)
from tests.support.cli_documents import check as check_document
from tests.support.network_servers import Authority, Destination, echo
from tests.support.packing import pack_sdk
from tests.support.run_runs import rerun_with, run
from tests.support.sandbox_image import (
    needs_network_backend,
)
from tests.support.sandbox_image import (
    network_backend as network_backend,  # noqa: PLC0414
)
from tests.support.sdk_examples import local_resolver

pytestmark = [
    pytest.mark.integration,
    needs_network_backend,
    pytest.mark.skipif(
        landlock_abi() < MINIMUM_ABI, reason=f"needs Landlock ABI {MINIMUM_ABI}"
    ),
    pytest.mark.skipif(not tls_available(), reason="needs cryptography"),
]

REPOSITORY = Path(__file__).resolve().parents[2]
SOURCE = REPOSITORY / "tests" / "support" / "network_component"
IMAGE_LINE = 'IMAGE = "sha256:" + "0" * 64'
NAMES = ("plain.test", "secure.test", "slow.test")
PLAIN = "http://plain.test/hello?tick={tick}"
SECURE = "https://secure.test/secret"
SLOW = "http://slow.test/wait"
TIMEBASE_DURATION = "1/2"


def _route(**members: Any) -> dict[str, Any]:
    return {
        "target": "real",
        "duration_source": {"kind": "measured"},
        "timeout": "30",
        "limits": {"requests": "none", "bytes": "none"},
        "side_effects": False,
        **members,
    }


ROUTES = {
    "plain.test": _route(
        scheme="http",
        duration_source={"kind": "declared", "duration": TIMEBASE_DURATION},
    ),
    "secure.test": _route(side_effects=True),
    "slow.test": _route(scheme="http"),
}


def package(base: Path, digest: str) -> None:
    """The caller, packed with the image `digest` and the names it reaches."""
    source = base / "source"
    shutil.copytree(SOURCE, source, ignore=shutil.ignore_patterns("__pycache__"))
    text = (source / "caller.py").read_text()
    assert IMAGE_LINE in text
    (source / "caller.py").write_text(text.replace(IMAGE_LINE, f'IMAGE = "{digest}"'))
    packed = pack_sdk(source, base / "packages" / "caller")
    manifest = json.loads((packed / "manifest.json").read_text())
    manifest["network"] = [{"name": name, "optional": True} for name in NAMES]
    (packed / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def spec(urls: list[str], **options: Any) -> dict[str, Any]:
    listed = sorted({url.split("/")[2] for url in urls})
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"caller": {"path": "packages/caller"}},
        "instances": {
            "a": {
                "component": "caller",
                "config": {"name": " ".join(urls)},
                "launch": {"launcher": "local"},
                "network": listed,
            }
        },
        "network": {"routes": {key: ROUTES[key].copy() for key in listed}},
        "options": {"isolation": "L2", "end": {"logical_end": "3"}, **options},
    }


@pytest.fixture
def authority(tmp_path: Path) -> Authority:
    (tmp_path / "ca").mkdir()
    return Authority(tmp_path / "ca")


@pytest.fixture
def servers(authority: Authority) -> Iterator[dict[str, Destination]]:
    made = {
        "plain.test": Destination(),
        "secure.test": Destination(tls=authority, names=("secure.test",)),
    }
    yield made
    for server in made.values():
        server.close()


def pins_for(servers: dict[str, Destination], authority: Authority) -> NetworkTesting:
    return NetworkTesting(
        {name: ("127.0.0.1", server.port) for name, server in servers.items()},
        authority.pem,
    )


def journal(root: Path, attempt: int = 0) -> list[tuple[str, dict[str, Any]]]:
    with RunStore(root / STORE, read_only=True) as store:
        attempt_id = store.attempts()[attempt][0]
        return [
            (record.record_type, cast(dict[str, Any], record.payload))
            for _, record in store.iterate(attempt_id)
        ]


def network(root: Path, attempt: int = 0) -> list[dict[str, Any]]:
    return [payload for kind, payload in journal(root, attempt) if kind == NETWORK]


def children(parent: int, module: str) -> list[int]:
    """The processes of `parent` that run `module`."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            command = Path(f"/proc/{entry}/cmdline").read_bytes()
            status = Path(f"/proc/{entry}/status").read_text()
        except OSError:
            continue
        ppid = next(
            (
                line.split()[1]
                for line in status.splitlines()
                if line.startswith("PPid")
            ),
            "",
        )
        if module.encode() in command and ppid == str(parent):
            found.append(int(entry))
    return found


def test_a_component_at_l2_calls_http_and_https_through_the_proxy_and_each_call_is_journaled(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
    capsys: pytest.CaptureFixture[str],
) -> None:
    package(tmp_path, image[1])
    root = tmp_path / "run"
    result = run(
        run_local(
            spec([PLAIN, SECURE]),
            local_resolver(tmp_path),
            root,
            seed=1,
            options=AttemptOptions(network_testing=pins_for(servers, authority)),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    answers = [json.loads(item.record["answers"]) for item in result.evidence]
    assert len(answers) == 2
    for tick, answer in enumerate(answers, start=1):
        status, body = answer[PLAIN]
        assert status == 200 and json.loads(body)["path"] == f"/hello?tick={tick}"
        status, body = answer[SECURE]
        assert status == 200 and json.loads(body)["path"] == "/secret"

    records = network(root)
    assert [(r["phase"], r["route"]) for r in records] == [
        ("intent", "plain.test"),
        ("settled", "plain.test"),
        ("intent", "secure.test"),
        ("settled", "secure.test"),
    ] * 2
    settled = [r for r in records if r["phase"] == "settled"]
    assert all(r["outcome"] == "ok" and r["resolved"] is True for r in settled)
    assert all(r["source"] == "a" and r["visibility"] == "full" for r in settled)
    assert {r["authority"] for r in settled} == {
        "http://plain.test:80",
        "https://secure.test:443",
    }
    assert all(r["address"].startswith("127.0.0.1:") for r in settled)
    # The second call's secure request is the first's: one request digest, and its
    # identical response body is one object.
    secure = [r for r in settled if r["route"] == "secure.test"]
    assert secure[0]["request"]["digest"] == secure[1]["request"]["digest"]
    assert secure[0]["response"]["body"] == secure[1]["response"]["body"]
    plain = [r for r in settled if r["route"] == "plain.test"]
    assert plain[0]["request"]["digest"] != plain[1]["request"]["digest"]
    assert plain[0]["charge"] == {"duration": TIMEBASE_DURATION}
    assert set(secure[0]["charge"]) == {"interval"}
    with RunStore(root / STORE, read_only=True) as store:
        body = secure[0]["response"]["body"]
        stored = store.storage.objects.get(
            store_ref(body["digest"], body["size"], body["media_type"])
        )
    assert json.loads(stored)["path"] == "/secret"

    timebase = result.lock.timebase
    commits = [
        p for kind, p in journal(root) if kind == COMMIT and p["instance"] == "a"
    ]
    assert len(commits) == 2
    for commit, record in zip(commits, secure, strict=True):
        start, end = record["charge"]["interval"]
        seconds = Fraction(1, 2) + Fraction(end - start, 10**9)
        assert commit["charge"] == ceil(seconds * timebase)  # C = T + M (S4 4.5.6)

    started = next(p for kind, p in journal(root) if kind == "run.attempt_started")
    containment = started["containment"]
    assert containment["network"] == {
        "route": "proxy",
        "upstream_trust": trust_snapshot(
            tls_context(authority.pem, framework_verify())
        )[0],
    }
    assert containment["instances"]["a"]["preset"] == "web"
    assert containment["instances"]["a"]["tags"] == [{"tag": "outside_help_possible"}]
    assert record_tags(calls(records)) == [{"tag": "non_restorable_external_state"}]

    capsys.readouterr()
    assert main(["read", "network", "--path", str(root), "--jsonl"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["record"]["phase"] for line in lines] == [r["phase"] for r in records]
    assert all(line["format"] == "awere.cli.network" for line in lines)
    for line in lines:
        check_document(line)
    assert main(["read", "progress", "--path", str(root), "--json"]) == 0
    progress = json.loads(capsys.readouterr().out)
    assert progress["routes"]["plain.test"]["calls"] == 2
    assert progress["instances"]["a"]["controlled_bits"] > 0


def store_ref(digest: str, size: int, media_type: str) -> Any:
    from awere.storage.objects.store import OBJECT_SCHEME
    from awere.values.common import CitedObjectReference

    return CitedObjectReference(
        OBJECT_SCHEME, digest, digest=digest, media_type=media_type, size=size
    )


def test_a_mediator_killed_mid_request_settles_the_intent_as_lost_before_the_hold(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
) -> None:
    killed: list[int] = []

    def kill_parsing(
        seen: dict[str, object],
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        for pid in children(os.getpid(), "awere.network.parsing"):
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        time.sleep(1.0)
        return echo(seen)

    slow = Destination(kill_parsing)
    try:
        package(tmp_path, image[1])
        root = tmp_path / "run"
        pins = pins_for(servers, authority)
        pins = NetworkTesting(
            {**pins.addresses, "slow.test": ("127.0.0.1", slow.port)}, pins.trust
        )
        result = run(
            run_local(
                spec([PLAIN, SLOW]),
                local_resolver(tmp_path),
                root,
                seed=1,
                options=AttemptOptions(network_testing=pins),
            )
        )
    finally:
        slow.close()
    assert killed
    assert result.hold is not None and result.hold.reason.code == "mediator_lost"
    entries = journal(root)
    records = [p for kind, p in entries if kind == NETWORK]
    assert [(r["phase"], r["route"], r["outcome"]) for r in records] == [
        ("intent", "plain.test", None),
        ("settled", "plain.test", "ok"),
        ("intent", "slow.test", None),
        ("settled", "slow.test", "mediator_lost"),
    ]
    assert records[-1]["resolved"] is False
    kinds = [kind for kind, _ in entries]
    last = max(i for i, kind in enumerate(kinds) if kind == NETWORK)
    assert kinds.index(HOLD) > last
    assert not [p for kind, p in entries if kind == COMMIT and p["instance"] == "a"]


FRAMEWORK = """
import asyncio, json, sys
from pathlib import Path
from awere.localrun.network import NetworkTesting
from awere.localrun.options import AttemptOptions
from awere.localrun.run import run_local
from tests.support.sdk_examples import local_resolver

given = json.loads(sys.argv[1])
pins = {name: tuple(value) for name, value in given["addresses"].items()}
asyncio.run(
    run_local(
        given["spec"],
        local_resolver(Path(given["base"])),
        Path(given["root"]),
        seed=1,
        options=AttemptOptions(network_testing=NetworkTesting(pins, given["trust"])),
    )
)
"""


def test_a_framework_killed_mid_request_leaves_an_intent_that_reads_as_lost(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
) -> None:
    framework: list[subprocess.Popen[bytes]] = []
    mediator: list[int] = []

    def kill_framework(
        seen: dict[str, object],
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        pid = framework[0].pid
        for module in ("parsing", "broker"):
            mediator.extend(children(pid, f"awere.network.{module}"))
        os.kill(pid, signal.SIGKILL)
        time.sleep(2.0)
        return echo(seen)

    slow = Destination(kill_framework)
    try:
        package(tmp_path, image[1])
        root = tmp_path / "run"
        pins = pins_for(servers, authority)
        given = {
            "spec": spec([SLOW, SECURE]),
            "base": str(tmp_path),
            "root": str(root),
            "addresses": {**pins.addresses, "slow.test": ["127.0.0.1", slow.port]},
            "trust": pins.trust,
        }
        framework.append(
            subprocess.Popen(
                [sys.executable, "-c", FRAMEWORK, json.dumps(given)],
                cwd=REPOSITORY,
                # The parent's own search path, so that the child imports the same
                # `awere` (a checkout first), not one installed in the environment.
                env={
                    **os.environ,
                    "PYTHONPATH": os.pathsep.join(
                        [str(REPOSITORY), *(entry for entry in sys.path if entry)]
                    ),
                },
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        )
        _, error = framework[0].communicate(timeout=240)
    finally:
        slow.close()
    assert framework[0].returncode == -signal.SIGKILL, error.decode()[-2000:]
    assert len(mediator) == 2
    deadline = time.monotonic() + 30
    while any(Path(f"/proc/{pid}").exists() for pid in mediator):
        assert time.monotonic() < deadline, "the mediator outlived its framework"
        time.sleep(0.1)
    for place, _, files in os.walk(
        root / "code"
    ):  # the killed framework left it read-only
        os.chmod(place, 0o755)
        for name in files:
            os.chmod(os.path.join(place, name), 0o644)
    # The certificate scratch of the parsing process is in the run's attempts
    # directory.
    assert [p.name[:4] for p in (root / "attempts").glob("tls-*")] == ["tls-"]
    records = network(root)
    assert [(r["phase"], r["route"]) for r in records] == [("intent", "slow.test")]
    (lost,) = calls(records)
    assert (lost["outcome"], lost["resolved"], lost["unsettled"]) == (
        "mediator_lost",
        False,
        True,
    )


def test_a_restore_of_a_run_with_calls_calls_again_through_a_new_mediator(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
) -> None:
    package(tmp_path, image[1])
    root = tmp_path / "run"
    document = spec([PLAIN, SECURE], checkpoints=["2"])
    resolver = local_resolver(tmp_path)
    pins = pins_for(servers, authority)
    result = run(
        run_local(
            document,
            resolver,
            root,
            seed=1,
            options=AttemptOptions(network_testing=pins),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    assert len(network(root)) == 2 * 4  # ticks at 1 and 2

    async def again(choice: NetworkChoice | None = None) -> Any:
        local = await restore_local(
            root,
            "cp-1-1",
            resolver,
            options=AttemptOptions(network_testing=pins, network_choice=choice),
        )
        await local.drive()
        return await local.finish()

    # The secure route has side effects: its request after the cut needs an
    # acknowledgement, which a restore without it refuses and records (S10 10.6.1).
    with pytest.raises(RunControlRefused) as refused:
        run(again())
    assert refused.value.refusals[0].code == "external_effects_unacknowledged"
    with RunStore(root / STORE, read_only=True) as store:
        (entry,) = cast(list[Any], store.run()[1]["refused_restores"])
        assert entry["refusals"][0]["code"] == "external_effects_unacknowledged"
    restored = run(again(NetworkChoice(acknowledge_effects=True)))
    assert restored.state == "succeeded", (restored.failures, restored.hold)
    records = network(root, 1)
    assert [(r["phase"], r["route"], r["outcome"]) for r in records] == [
        ("intent", "plain.test", None),
        ("settled", "plain.test", "ok"),
        ("intent", "secure.test", None),
        ("settled", "secure.test", "ok"),
    ]
    assert json.loads(restored.evidence[-1].record["answers"])[SECURE][0] == 200
    commits = [
        p for kind, p in journal(root, 1) if kind == COMMIT and p["instance"] == "a"
    ]
    assert len(commits) == 1 and commits[0]["charge"] > 0
    with RunStore(root / STORE, read_only=True) as store:
        attempt = cast(dict[str, Any], store.attempts()[1][1])
    started = next(p for kind, p in journal(root, 1) if kind == "run.attempt_started")
    assert started["acknowledged_effects"] == attempt["effects"]["acknowledged"]
    (acknowledged,) = attempt["effects"]["acknowledged"]
    assert (acknowledged["route"], acknowledged["uncertain"]) == ("secure.test", False)
    assert attempt["effects"]["uncertain_calls_unacknowledged"] == 0
    assert attempt["route_sources"] == {
        "plain.test": {"mode": "live"},
        "secure.test": {"mode": "live"},
    }


def test_a_derive_serves_its_recorded_routes_with_the_servers_stopped(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
) -> None:
    """A strict derive uses the source suffix and fails at a differing request."""
    package(tmp_path, image[1])
    root = tmp_path / "run"
    document = spec([PLAIN, SECURE], checkpoints=["2"])
    resolver = local_resolver(tmp_path)
    pins = pins_for(servers, authority)
    result = run(
        run_local(
            document,
            resolver,
            root,
            seed=1,
            options=AttemptOptions(network_testing=pins),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    for server in servers.values():
        server.close()

    async def derive(target: str, choice: NetworkChoice, changes: Any = ()) -> Any:
        local = await derive_local(
            root,
            "cp-1-1",
            tmp_path / target,
            target,
            resolver,
            changes=changes,
            options=AttemptOptions(network_testing=pins, network_choice=choice),
        )
        await local.drive()
        return await local.finish()

    with pytest.raises(RunControlRefused) as refused:
        run(derive("unacknowledged", NetworkChoice()))
    assert refused.value.refusals[0].code == "external_effects_unacknowledged"

    strict = NetworkChoice({"plain.test": "recorded", "secure.test": "recorded"}, True)
    derived = run(derive("derived", strict))
    assert derived.state == "succeeded", (derived.failures, derived.hold)
    assert derived.evidence[-1].record == result.evidence[-1].record
    source_commits = [
        p for kind, p in journal(root) if kind == COMMIT and p["instance"] == "a"
    ]
    commits = [
        p
        for kind, p in journal(tmp_path / "derived")
        if kind == COMMIT and p["instance"] == "a"
    ]
    assert len(commits) == 1
    assert commits[0]["charge"] == source_commits[-1]["charge"]
    records = network(tmp_path / "derived")
    assert [(r["phase"], r["route"], r["source_mode"]) for r in records] == [
        ("settled", "plain.test", "recorded"),
        ("settled", "secure.test", "recorded"),
    ]
    original = [r for r in network(root) if r["phase"] == "settled"][-2:]
    for served, recorded in zip(records, original, strict=True):
        assert served["source_execution"] == recorded["execution"]
        assert served["response"] == recorded["response"]
        assert served["request"]["digest"] == recorded["request"]["digest"]
    with RunStore(tmp_path / "derived" / STORE, read_only=True) as store:
        attempt = cast(dict[str, Any], store.attempts()[0][1])
    assert attempt["route_sources"]["secure.test"] == {
        "mode": "recorded",
    }
    assert len(attempt["effects"]["acknowledged"]) == 1

    other = "http://plain.test/other"
    diverged = run(
        derive(
            "diverged",
            strict,
            [SetConfig("a", {"name": f"{PLAIN} {other}"})],
        )
    )
    assert diverged.state == "failed"
    assert any(f.code == "recording_miss" for f in diverged.failures.values())
    assert all(r["phase"] != "intent" for r in network(tmp_path / "diverged"))


CRED_NEED = {
    "name": "api",
    "position": {"header": "authorization", "prefix": "Bearer "},
    "placeholder": {"environment": "API_KEY"},
}


def credentialled(base: Path, digest: str) -> dict[str, Any]:
    """Pack the caller with a mediated credential need on `secure.test` and return a
    run spec whose `secure.test` route names that credential."""
    package(base, digest)
    packed = base / "packages" / "caller"
    manifest = json.loads((packed / "manifest.json").read_text())
    for need in manifest["network"]:
        if need["name"] == "secure.test":
            need["credentials"] = [CRED_NEED]
    (packed / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    document = spec([SECURE], checkpoints=["2"])
    document["network"]["routes"]["secure.test"].update(
        {
            "credentials": ["key"],
            "methods": ["GET"],
            "paths": ["/secret"],
            "query": [],
            "request_headers": [],
            "response_headers": ["content-type"],
        }
    )
    document["instances"]["a"]["credentials"] = {"api": "key"}
    document["credential_identities"] = {
        "key": {"use": "mediated", "scope": "secure.test/", "placeholder": "sk-ph-1"}
    }
    return document


def test_a_credentialed_deny_route_runs_without_a_value(
    tmp_path: Path,
    image: tuple[Store, str],
) -> None:
    document = credentialled(tmp_path, image[1])
    document["network"]["routes"]["secure.test"]["target"] = "deny"
    result = run(
        run_local(document, local_resolver(tmp_path), tmp_path / "run", seed=1)
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    settled = [r for r in network(tmp_path / "run") if r["phase"] == "settled"]
    assert settled and all(r["outcome"] == "denied" for r in settled)


def test_a_recorded_route_runs_without_its_credential_but_a_live_one_needs_it(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
) -> None:
    """Under S9 9.8, a live route needs its credential value. A derive that
    takes the route recorded with a deny miss never originates a request and runs
    without it; a live source keeps requiring it."""
    root = tmp_path / "run"
    document = credentialled(tmp_path, image[1])
    resolver = local_resolver(tmp_path)
    pins = pins_for(servers, authority)
    # A fresh live run refuses without the credential value and succeeds with it.
    with pytest.raises(Refused) as missing:
        run(
            run_local(
                document,
                resolver,
                tmp_path / "no-key",
                seed=1,
                options=AttemptOptions(network_testing=pins),
            )
        )
    assert missing.value.refusals[0].code == "credential_unavailable"
    result = run(
        run_local(
            document,
            resolver,
            root,
            seed=1,
            options=AttemptOptions(
                network_testing=pins, credentials={"key": "live-token-value"}
            ),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    for server in servers.values():
        server.close()

    async def derive(target: str, choice: NetworkChoice, credentials: Any) -> Any:
        local = await derive_local(
            root,
            "cp-1-1",
            tmp_path / target,
            target,
            resolver,
            options=AttemptOptions(
                network_testing=pins, network_choice=choice, credentials=credentials
            ),
        )
        await local.drive()
        return await local.finish()

    # Strict recorded routes run with no credential value.
    strict = NetworkChoice({"secure.test": "recorded"}, True)
    recorded = run(derive("recorded", strict, {}))
    assert recorded.state == "succeeded", (recorded.failures, recorded.hold)
    with RunStore(tmp_path / "recorded" / STORE, read_only=True) as store:
        attempt = cast(dict[str, Any], store.attempts()[0][1])
    assert attempt["route_sources"]["secure.test"] == {
        "mode": "recorded",
    }

    # A live source still refuses without the value: the route may originate a request.
    live = NetworkChoice({"secure.test": "live"}, acknowledge_effects=True)
    with pytest.raises(Refused) as refused:
        run(derive("live", live, {}))
    assert refused.value.refusals[0].code == "credential_unavailable"


def test_a_rerun_serves_the_calls_of_the_committed_executions_of_every_attempt(
    tmp_path: Path,
    image: tuple[Store, str],
    authority: Authority,
) -> None:
    """S7 7.12.1 and 7.12.3: a rerun's `recorded` routes serve the calls of the executions
    the source run committed, in whichever attempt. A restore after the first tick
    repeats the second in attempt 2, whose reply differs (the destination counts its
    requests); the rerun, with the destination stopped, gets attempt 2's reply."""
    count = [0]

    def counted(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        count[0] += 1
        return 200, [("content-type", "text/plain")], f"reply {count[0]}".encode()

    counter = Destination(counted)
    try:
        package(tmp_path, image[1])
        root = tmp_path / "run"
        resolver = local_resolver(tmp_path)
        pins = NetworkTesting({"plain.test": ("127.0.0.1", counter.port)})
        document = spec([PLAIN], checkpoints=["2"])
        result = run(
            run_local(
                document,
                resolver,
                root,
                seed=1,
                options=AttemptOptions(network_testing=pins),
            )
        )
        assert result.state == "succeeded", (result.failures, result.hold)

        async def again() -> Any:
            local = await restore_local(
                root, "cp-1-1", resolver, options=AttemptOptions(network_testing=pins)
            )
            await local.drive()
            return await local.finish()

        restored = run(again())
        assert restored.state == "succeeded", (restored.failures, restored.hold)
    finally:
        counter.close()
    assert count[0] == 3
    replies = [json.loads(e.record["answers"])[PLAIN] for e in restored.evidence]
    assert replies[-1] == [200, "reply 3"]
    first = [json.loads(e.record["answers"])[PLAIN] for e in result.evidence]
    assert first[-1] == [200, "reply 2"]

    async def rerun() -> Any:
        local = await rerun_with(
            resolver,
            root,
            tmp_path / "rerun",
            options=AttemptOptions(
                network_choice=NetworkChoice(
                    {
                        key: "recorded"
                        for key in cast(
                            dict[str, Any], store_lock(root).network["routes"]
                        )
                    }
                )
            ),
        )
        await local.drive()
        return await local.finish()

    again_run = run(rerun())
    assert again_run.state == "succeeded", (again_run.failures, again_run.hold)
    served = [json.loads(e.record["answers"])[PLAIN] for e in again_run.evidence]
    assert served == [[200, "reply 1"], [200, "reply 3"]]
    records = network(tmp_path / "rerun")
    assert [(r["source_mode"], r["outcome"]) for r in records] == [
        ("recorded", "ok"),
        ("recorded", "ok"),
    ]


def test_a_recording_target_stops_the_run_at_its_first_miss(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run route serves one ordered list and stops on its first mismatch."""
    from tests.support.run_recordings import recording_from

    package(tmp_path, image[1])
    root = tmp_path / "run"
    run_id = mint_run_id("run")
    resolver = local_resolver(tmp_path)
    pins = pins_for(servers, authority)
    # Two routes, so that `--route` has another route's exchanges to leave out;
    # both declared, so each tick costs one logical second whatever the TLS latency.
    document = spec([PLAIN, SECURE])
    document["network"]["routes"]["secure.test"] = _route(
        side_effects=True,
        duration_source={"kind": "declared", "duration": TIMEBASE_DURATION},
    )
    result = run(
        run_local(
            document,
            resolver,
            root,
            run_id=run_id,
            seed=1,
            options=AttemptOptions(network_testing=pins),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    assert any(
        r["phase"] == "settled" and r["route"] == "secure.test" for r in network(root)
    )

    recording = recording_from(root)
    originals = [
        r
        for r in network(root)
        if r["phase"] == "settled" and r["route"] == "plain.test"
    ]
    for entry, payload in zip(recording.entries("plain.test"), originals, strict=True):
        assert entry.request == payload["request"]
        assert entry.response == payload["response"]
    servers["plain.test"].close()

    other = "http://plain.test/other"
    document = spec([PLAIN, other])
    document["network"]["routes"]["plain.test"] = {
        "target": {"recording": {"run": run_id}},
        "scheme": "http",
        "duration_source": {"kind": "declared", "duration": TIMEBASE_DURATION},
    }
    replayed = run(
        run_local(
            document,
            resolver,
            tmp_path / "r",
            seed=1,
            resolve_recording=lambda selector, route, mode: (selector, None, recording),
        )
    )
    assert replayed.state == "failed" and replayed.hold is None
    records = network(tmp_path / "r")
    assert [(r["phase"], r["source_mode"], r["code"]) for r in records] == [
        ("settled", "recorded", None),
    ]
    assert records[0]["source_execution"] == originals[0]["execution"]
    assert records[0]["charge"] == {"duration": TIMEBASE_DURATION}
    (failure,) = replayed.failures.values()
    assert failure.code == "recording_miss" and "request 2" in failure.message
    assert "1 of 2 recorded replies" in replayed.notices[-1].message


def test_a_live_route_with_a_derived_rule_needs_the_same_substitution_key(
    tmp_path: Path,
    image: tuple[Store, str],
    servers: dict[str, Destination],
    authority: Authority,
) -> None:
    """S9 9.8: `run.attempt_started` and every checkpoint file carry the check value
    of each substitution key; a restore or derive with a live route that derives
    placeholders from a key needs the same key (`substitution_key_missing`,
    `substitution_key_changed`, at planning), and recorded routes need none."""
    package(tmp_path, image[1])
    root = tmp_path / "run"
    document = spec([SECURE], checkpoints=["2"])
    document["credential_identities"] = {"ids": {"use": "substitution_key"}}
    document["network"]["routes"]["secure.test"] = _route(
        methods=["GET"],
        paths=["/"],
        query=[],
        request_headers=[],
        response_headers=["content-type"],
        substitutions=[{"field": "/path", "derived": {"key": "ids", "prefix": "id-"}}],
    )
    resolver = local_resolver(tmp_path)
    pins = pins_for(servers, authority)
    key, other = "k" * 32, "o" * 32
    result = run(
        run_local(
            document,
            resolver,
            root,
            seed=1,
            options=AttemptOptions(network_testing=pins, credentials={"ids": key}),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    seen = json.loads(json.loads(result.evidence[-1].record["answers"])[SECURE][1])
    assert seen["path"].startswith("id-") and len(seen["path"]) == 29
    check = {"ids": substitution_check(key)}
    with RunStore(root / STORE, read_only=True) as store:
        assert store.attempts()[0][1]["substitution_checks"] == check
    started = next(p for kind, p in journal(root) if kind == "run.attempt_started")
    assert started["substitution_checks"] == check
    file = tmp_path / "cut.awere-ckpt"
    create_checkpoint_file(root / STORE, "cp-1-1", file)
    with open_checkpoint_file(file) as mounted:
        assert dict(mounted.substitution_checks) == check

    async def again(credentials: dict[str, str]) -> Any:
        local = await restore_local(
            root,
            "cp-1-1",
            resolver,
            options=AttemptOptions(network_testing=pins, credentials=credentials),
        )
        await local.drive()
        return await local.finish()

    for given, code in (({}, "substitution_key_missing"), ({"ids": other}, None)):
        with pytest.raises(RunControlRefused) as refused:
            run(again(given))
        assert refused.value.refusals[0].code == (code or "substitution_key_changed")
    restored = run(again({"ids": key}))
    assert restored.state == "succeeded", (restored.failures, restored.hold)

    async def derive(target: str, mode: str, ids: dict[str, str]) -> Any:
        local = await derive_local(
            root,
            "cp-1-1",
            tmp_path / target,
            target,
            resolver,
            options=AttemptOptions(
                network_testing=pins,
                network_choice=NetworkChoice({"secure.test": mode}),
                credentials=ids,
            ),
        )
        await local.drive()
        return await local.finish()

    # Recorded routes need no key; a live one needs the checkpoint's.
    derived = run(derive("recorded", "recorded", {}))
    assert derived.state == "succeeded", (derived.failures, derived.hold)
    with pytest.raises(RunControlRefused) as refused:
        run(derive("live", "live", {"ids": other}))
    assert refused.value.refusals[0].code == "substitution_key_changed"

    with pytest.raises(Refused, match="source_not_recorded"):
        run(
            derive_from_file(
                file,
                tmp_path / "from-file",
                "from-file",
                resolver,
                options=AttemptOptions(
                    network_choice=NetworkChoice({"secure.test": "recorded"})
                ),
            )
        )


def descendants(parent: int) -> dict[int, bytes]:
    """The command lines of the processes below `parent`."""
    parents: dict[int, int] = {}
    lines: dict[int, bytes] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            status = Path(f"/proc/{entry}/status").read_text()
            lines[int(entry)] = Path(f"/proc/{entry}/cmdline").read_bytes()
        except OSError:
            continue
        for line in status.splitlines():
            if line.startswith("PPid"):
                parents[int(entry)] = int(line.split()[1])
    found = {}
    for pid in lines:
        above = parents.get(pid)
        while above is not None and above != parent:
            above = parents.get(above)
        if above == parent:
            found[pid] = lines[pid]
    return found


def _kill_hosts() -> list[int]:
    """Kill the component hosts of the test, which run the bundle's `awere_sdk/host.py`
    inside their sandboxes on every backend; the sandbox ends with its first process."""
    killed = []
    for pid, line in descendants(os.getpid()).items():
        words = line.split(b"\0")
        if any(word.endswith(b"/awere_sdk/host.py") for word in words):
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
    if not killed:
        raise AssertionError("no component host process below the test process")
    return killed


def _paused(urls: list[str], pause: int, **routes: dict[str, Any]) -> dict[str, Any]:
    """The run spec of `spec`, whose call at tick `pause` waits after each answer,
    with the given members added to routes."""
    document = spec(urls, end={"logical_end": "4"})
    document["instances"]["a"]["config"]["name"] += f" pause={pause}"
    for key, members in routes.items():
        document["network"]["routes"][key.replace("_", ".")].update(members)
    return document


def _kill_later(killed: list[int]) -> None:
    """Kill the component hosts a second from now: after the reply that the caller is
    about to read, while it waits (`pause`) with no request in flight."""

    def kill() -> None:
        killed.extend(_kill_hosts())

    threading.Timer(1.0, kill).start()


def _failures(root: Path) -> list[dict[str, Any]]:
    return [p for kind, p in journal(root) if kind == FAILURE]


@pytest.mark.parametrize("side_effects", [False, True])
def test_a_call_killed_after_its_reply_is_retried_and_served_the_reply_again(
    tmp_path: Path, image: tuple[Store, str], side_effects: bool
) -> None:
    """S10 10.5 items 3 and 4, 10.6: a deterministic component that asked a model is
    killed after the reply arrived. Whatever the route's `side_effects`, a retry
    would send nothing again, so the call is retried: the fresh host's catch-up gets
    the replies of its journaled execution from that execution's list, the retry
    gets the reply of the failed execution from the record, and the model is not
    asked a second time. A rerun of the run serves the calls of its committed
    executions."""
    plain_hits: list[str] = []
    model_hits: list[str] = []
    killed: list[int] = []

    def plain(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        plain_hits.append(str(seen["path"]))
        return echo(seen)

    def model(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        model_hits.append(str(seen["path"]))
        if len(model_hits) == 2:  # the second tick's call dies after this reply
            _kill_later(killed)
        return (
            200,
            [("content-type", "text/plain")],
            f"reply {len(model_hits)}".encode(),
        )

    servers = {"plain.test": Destination(plain), "slow.test": Destination(model)}
    try:
        package(tmp_path, image[1])
        root = tmp_path / "run"
        resolver = local_resolver(tmp_path)
        pins = NetworkTesting(
            {name: ("127.0.0.1", server.port) for name, server in servers.items()}
        )
        document = _paused([PLAIN, SLOW], 2, slow_test={"side_effects": side_effects})
        result = run(
            run_local(
                document,
                resolver,
                root,
                seed=1,
                engineering=AttemptEngineering(backoff_base=0.0),
                options=AttemptOptions(network_testing=pins),
            )
        )
    finally:
        for server in servers.values():
            server.close()
    assert killed
    assert result.state == "succeeded", (result.failures, result.hold)
    entries = journal(root)
    (failure,) = _failures(root)
    assert (failure["repeats"], failure["uncertain"]) == (False, False)
    (retried,) = [p for kind, p in entries if kind == RETRY]
    commits = [p["execution"] for kind, p in entries if kind == COMMIT]
    first, failed = commits[0], retried["failed"]
    assert retried["execution"] in commits and failed not in commits
    # Each tick asked each destination once: the retry asked nobody.
    assert plain_hits == [f"/hello?tick={n}" for n in (1, 2, 3)]
    assert model_hits == ["/wait"] * 3
    committed = [e for e in result.evidence if e.tag is None]
    replies = [json.loads(e.record["answers"])[SLOW] for e in committed]
    assert replies == [[200, "reply 1"], [200, "reply 2"], [200, "reply 3"]]
    # The catch-up's evidence is the journaled call's, tagged (S10 10.6).
    (caught,) = [e for e in result.evidence if e.tag is not None]
    assert caught.record == committed[0].record
    served = [
        (r["route"], r["source_execution"], r["execution"])
        for r in network(root)
        if r["source_mode"] == "recorded"
    ]
    assert served == [
        ("plain.test", first, first),  # the catch-up, by the journaled execution
        ("slow.test", first, first),
        ("plain.test", failed, retried["execution"]),  # the retry list
        ("slow.test", failed, retried["execution"]),
    ]
    if side_effects:
        return

    async def rerun() -> Any:
        local = await rerun_with(
            resolver,
            root,
            tmp_path / "rerun",
            options=AttemptOptions(
                network_choice=NetworkChoice(
                    {
                        key: "recorded"
                        for key in cast(
                            dict[str, Any], store_lock(root).network["routes"]
                        )
                    }
                )
            ),
        )
        await local.drive()
        return await local.finish()

    again = run(rerun())
    assert again.state == "succeeded", (again.failures, again.hold)
    assert [e.record for e in again.evidence] == [e.record for e in committed]


@pytest.mark.parametrize(
    ("side_effects", "answer"),
    [
        pytest.param(False, "late", id="late-False"),
        pytest.param(True, "late", id="late-True"),
        pytest.param(False, "never", id="never-False"),
        pytest.param(True, "never", id="never-True"),
        pytest.param(True, "unsanitisable-5xx", id="unsanitisable-5xx"),
    ],
)
def test_a_call_killed_with_its_request_in_flight_is_not_retried(
    tmp_path: Path, image: tuple[Store, str], side_effects: bool, answer: str
) -> None:
    """S10 10.5 item 3, S9 9.10.7: the host dies while the model is still answering.
    Any retry would ask the model again, so there is none, whatever the route's
    `side_effects`: the run holds and says why. An answer that arrives after the call
    failed can be resolved (`not_delivered`) but no list serves it. No reply or a
    complete 5xx on a side-effecting route leaves the outcome uncertain, even
    when sanitisation rejects the 5xx (item 2)."""
    hits: list[str] = []
    killed: list[int] = []

    def model(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        hits.append(str(seen["path"]))
        if len(hits) == 2:  # the second tick's host dies mid-call
            killed.extend(_kill_hosts())
            time.sleep(4.0 if answer == "never" else 1.0)
            if answer == "unsanitisable-5xx":
                return 503, [("content-encoding", "gzip")], b"invalid"
        return 200, [("content-type", "text/plain")], f"reply {len(hits)}".encode()

    servers = {"plain.test": Destination(), "slow.test": Destination(model)}
    try:
        package(tmp_path, image[1])
        root = tmp_path / "run"
        pins = NetworkTesting(
            {name: ("127.0.0.1", server.port) for name, server in servers.items()}
        )
        route = {"side_effects": side_effects}
        if answer == "never":
            route["timeout"] = "2"
        elif answer == "unsanitisable-5xx":
            route["response_headers"] = []
        result = run(
            run_local(
                _paused([PLAIN, SLOW], 0, slow_test=route),
                local_resolver(tmp_path),
                root,
                seed=1,
                engineering=AttemptEngineering(backoff_base=0.0),
                options=AttemptOptions(network_testing=pins),
            )
        )
    finally:
        for server in servers.values():
            server.close()
    assert killed
    assert hits == ["/wait", "/wait"]  # never asked again
    entries = journal(root)
    assert not [p for kind, p in entries if kind == RETRY]
    (failure,) = _failures(root)
    execution = failure["position"]["failed_execution"]
    (settled,) = [
        r
        for r in network(root)
        if r["execution"] == execution
        and r["route"] == "slow.test"
        and r["phase"] == "settled"
    ]
    if answer == "late":
        assert (settled["outcome"], settled["resolved"]) == ("not_delivered", True)
        assert settled["response"]["status"] == 200
        fact = "a request was sent and its answer arrived after the call had failed"
    elif answer == "never":
        assert (settled["outcome"], settled["resolved"]) == ("timeout", False)
        fact = "a request was sent and its outcome is unresolved"
    else:
        assert (settled["outcome"], settled["resolved"]) == ("not_delivered", False)
        assert settled["code"] == "decoding_failed"
    uncertain = side_effects and answer != "late"
    assert (failure["repeats"], failure["uncertain"]) == (True, uncertain)
    hold = result.hold
    assert hold is not None and hold.instance == "a"
    assert hold.resumable is not uncertain
    if uncertain:  # no resume either: the outcome on a route with side effects
        assert hold.reason.code == "catch_up_unavailable"
        assert (
            "request with side effects whose outcome is unresolved" in hold.reason.why
        )
    else:
        assert hold.reason.code == "call_not_retried"
        assert f"{fact}; a retry would ask again" in hold.reason.why


def test_a_retry_after_a_retry_is_served_the_exchanges_of_the_retry_that_failed(
    tmp_path: Path,
    image: tuple[Store, str],
) -> None:
    """S10 10.5 item 4: the second retry gets the exchanges of the first retry, which
    failed, not those of the call. The call dies after /a answered and before it asked
    /b, which is no repeat; the first retry is served /a, asks /b and dies after its
    answer; the second retry is served both and asks nobody. Each reply served again
    names the execution that first received it (S4 4.5.6 item 3)."""
    hits: dict[str, list[str]] = {"/a": [], "/b": []}
    killed: list[int] = []

    def slow(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        path = str(seen["path"]).partition("?")[0]
        hits[path].append(str(seen["path"]))
        if len(hits[path]) == 2:  # the call dies after /a, its first retry after /b
            _kill_later(killed)
        return (
            200,
            [("content-type", "text/plain")],
            f"{path} {len(hits[path])}".encode(),
        )

    servers = {"plain.test": Destination(), "slow.test": Destination(slow)}
    try:
        package(tmp_path, image[1])
        root = tmp_path / "run"
        pins = NetworkTesting(
            {name: ("127.0.0.1", server.port) for name, server in servers.items()}
        )
        urls = [
            PLAIN,
            "http://slow.test/a?tick={tick}",
            "http://slow.test/b?tick={tick}",
        ]
        document = _paused(urls, 2)
        document["options"]["end"] = {"logical_end": "3"}
        result = run(
            run_local(
                document,
                local_resolver(tmp_path),
                root,
                seed=1,
                engineering=AttemptEngineering(backoff_base=0.0),
                options=AttemptOptions(network_testing=pins),
            )
        )
    finally:
        for server in servers.values():
            server.close()
    assert len(killed) == 2
    assert result.state == "succeeded", (result.failures, result.hold)
    entries = journal(root)
    retries = [p for kind, p in entries if kind == RETRY]
    assert [r["retry"] for r in retries] == [1, 2]
    call = retries[0]["failed"]
    assert hits == {"/a": ["/a?tick=1", "/a?tick=2"], "/b": ["/b?tick=1", "/b?tick=2"]}
    # The second retry is linked to the execution that failed: the first retry.
    assert retries[1]["failed"] == retries[0]["execution"]
    served = [
        (r["route"], r["request"]["target"], r["source_execution"])
        for r in network(root)
        if r["source_mode"] == "recorded" and r["execution"] == retries[1]["execution"]
    ]
    assert served == [
        ("plain.test", "/hello?tick=2", call),
        ("slow.test", "/a?tick=2", call),
        ("slow.test", "/b?tick=2", retries[0]["execution"]),
    ]
    replies = [
        json.loads(e.record["answers"]) for e in result.evidence if e.tag is None
    ]
    assert [r["http://slow.test/b?tick={tick}"] for r in replies] == [
        [200, "/b 1"],
        [200, "/b 2"],
    ]


def test_stop_now_fences_the_call_it_cancels_before_the_stop_record(
    tmp_path: Path,
    image: tuple[Store, str],
) -> None:
    """S7 7.7.1 item 3: `stop --now` during a request ends the host, then fences the
    mediator, so the open intent is settled before the stop record and the mediator's
    shutdown; no intent is left without its settlement."""
    stopping: list[Any] = []

    def slow(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        loop, controller = stopping[0]
        loop.call_soon_threadsafe(lambda: controller.stop(now=True))
        time.sleep(2.0)
        return 200, [("content-type", "text/plain")], b"late"

    server = Destination(slow)
    try:
        package(tmp_path, image[1])
        root = tmp_path / "run"
        pins = NetworkTesting({"slow.test": ("127.0.0.1", server.port)})

        async def go() -> Any:
            local = await start_local(
                spec([SLOW]),
                local_resolver(tmp_path),
                root,
                seed=1,
                options=AttemptOptions(network_testing=pins),
            )
            stopping.append((asyncio.get_running_loop(), local.controller))
            await local.drive()
            return await local.finish()

        result = run(go())
    finally:
        server.close()
    assert result.state == "stopped"
    entries = journal(root)
    records = [p for kind, p in entries if kind == NETWORK]
    assert [r["phase"] for r in records] == ["intent", "settled"]
    assert records[1]["outcome"] != "mediator_lost"
    kinds = [kind for kind, _ in entries]
    assert kinds.index(STOP) > max(i for i, kind in enumerate(kinds) if kind == NETWORK)


MANAGER = '''"""Adds one dynamic instance of the group `callers` at 1/2 s, whose config names the
URLs of this instance's config."""

from dataclasses import dataclass

import awere_sdk as sdk
from awere_sdk.dynamic_instances import DynamicInstance, DynamicInstanceAdd


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = ""


@dataclass
class State:
    urls: str = ""


class Manager(sdk.Component[Config, State]):
    deterministic = True
    image = sdk.Image(IMAGE)

    pop = sdk.Out(DynamicInstance)
    pop_reply = sdk.In(DynamicInstance)
    add = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.add, after="1/2")
        return State(urls=config.name)

    def restore(
        self, ctx: sdk.Context, config: Config, state: State, *, previous: Config
    ) -> State:
        return state

    @add.handler
    def on_add(self, ctx, event) -> None:
        ctx.emit(
            self.pop,
            DynamicInstanceAdd(group="callers", name="c", config={"name": self.state.urls}),
        )

    @pop_reply.handler
    def on_reply(self, ctx, input) -> None:
        pass
'''


def test_a_dynamic_instance_with_routes_is_charged_its_network_time(
    tmp_path: Path,
    image: tuple[Store, str],
) -> None:
    """S4 4.5.6: a dynamic instance whose group lists routes is an instance with
    routes: the tightest bound, and the charge of its calls is committed."""
    server = Destination()
    try:
        package(tmp_path, image[1])
        source = tmp_path / "manager-source"
        source.mkdir()
        (source / "manager.py").write_text(
            MANAGER.replace("IMAGE)", f'"{image[1]}")', 1)
        )
        pack_sdk(source, tmp_path / "packages" / "manager")
        document = {
            "format": "awere.run-spec",
            "version": 1,
            "components": {
                "caller": {"path": "packages/caller"},
                "manager": {"path": "packages/manager"},
            },
            "instances": {
                "m": {
                    "component": "manager",
                    "config": {"name": SLOW},
                    "launch": {"launcher": "local"},
                }
            },
            "dynamic_instances": [
                {
                    "id": "callers",
                    "component": "caller",
                    "connections": [],
                    "max_instances": 1,
                    "managers": ["m"],
                    "network": ["slow.test"],
                }
            ],
            "network": {"routes": {"slow.test": ROUTES["slow.test"]}},
            "options": {"isolation": "L2", "end": {"logical_end": "3"}},
        }
        root = tmp_path / "run"
        result = run(
            run_local(
                document,
                local_resolver(tmp_path),
                root,
                seed=1,
                options=AttemptOptions(
                    network_testing=NetworkTesting(
                        {"slow.test": ("127.0.0.1", server.port)}
                    )
                ),
            )
        )
    finally:
        server.close()
    assert result.state == "succeeded", (result.failures, result.hold)
    entries = journal(root)
    commits = [
        p for kind, p in entries if kind == COMMIT and p["instance"] == "callers-1"
    ]
    settled = [p for p in network(root) if p["phase"] == "settled"]
    assert len(commits) == len(settled) == 2  # ticks at 3/2 and 5/2
    assert all(p["source"] == "callers-1" and p["outcome"] == "ok" for p in settled)
    assert all(int(p.get("charge", 0)) > 0 for p in commits)


def test_a_derive_needs_the_acknowledgement_of_effects_in_attempts_restored_later(
    tmp_path: Path,
    image: tuple[Store, str],
    authority: Authority,
) -> None:
    """S9 9.10.7 item 4: the effects after a checkpoint are those of its attempt
    after its cut and of every later attempt. The run's host dies after its
    checkpoint, before its request with side effects; a restore from the checkpoint
    makes it: a derive from that checkpoint needs its acknowledgement, as a second
    restore would."""
    plain_hits: list[str] = []

    def plain(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        plain_hits.append(str(seen["path"]))
        if len(plain_hits) == 2:  # the second tick of the run: its agent dies
            assert _kill_hosts()
            time.sleep(1.0)
        return echo(seen)

    servers = {
        "plain.test": Destination(plain),
        "secure.test": Destination(tls=authority, names=("secure.test",)),
    }
    try:
        package(tmp_path, image[1])
        root = tmp_path / "run"
        resolver = local_resolver(tmp_path)
        pins = pins_for(servers, authority)
        document = spec([PLAIN, SECURE], checkpoints=["2"])
        # Each tick costs exactly one logical second, independent of TLS latency,
        # so the checkpoint precedes the second tick's host kill on every run.
        document["network"]["routes"]["secure.test"] = _route(
            side_effects=True,
            duration_source={"kind": "declared", "duration": TIMEBASE_DURATION},
        )
        result = run(
            run_local(
                document,
                resolver,
                root,
                seed=1,
                options=AttemptOptions(network_testing=pins),
            )
        )
        assert result.hold is not None, (result.state, result.failures)
        assert "secure.test" not in [r["route"] for r in network(root)[4:]]

        async def restore() -> Any:
            local = await restore_local(
                root, "cp-1-1", resolver, options=AttemptOptions(network_testing=pins)
            )
            await local.drive()
            return await local.finish()

        restored = run(restore())
        assert restored.state == "succeeded", (restored.failures, restored.hold)
        assert [r["route"] for r in network(root, 1) if r["phase"] == "settled"] == [
            "plain.test",
            "secure.test",
        ]

        async def derive(choice: NetworkChoice | None = None) -> Any:
            local = await derive_local(
                root,
                "cp-1-1",
                tmp_path / "derived",
                "derived",
                resolver,
                options=AttemptOptions(network_testing=pins, network_choice=choice),
            )
            await local.drive()
            return await local.finish()

        with pytest.raises(RunControlRefused) as refused:
            run(derive())
        assert refused.value.refusals[0].code == "external_effects_unacknowledged"
        derived = run(derive(NetworkChoice(acknowledge_effects=True)))
    finally:
        for server in servers.values():
            server.close()
    assert derived.state == "succeeded", (derived.failures, derived.hold)
    with RunStore(root / STORE, read_only=True) as store:
        later = store.attempts()[1][0]
    with RunStore(tmp_path / "derived" / STORE, read_only=True) as store:
        attempt = cast(dict[str, Any], store.attempts()[0][1])
    started = next(
        p for kind, p in journal(tmp_path / "derived") if kind == "run.attempt_started"
    )
    assert started["acknowledged_effects"] == attempt["effects"]["acknowledged"]
    (acknowledged,) = attempt["effects"]["acknowledged"]
    assert (acknowledged["route"], acknowledged["attempt"]) == ("secure.test", later)


# Public run-spec bindings and pins, rather than NetworkTesting addresses.
def bound_package(
    base: Path,
    digest: str,
    *,
    credentialed: bool = False,
    binding_view: str | None = None,
) -> None:
    source = base / "bound-source"
    shutil.copytree(SOURCE, source, ignore=shutil.ignore_patterns("__pycache__"))
    path = source / "caller.py"
    text = path.read_text().replace(IMAGE_LINE, f'IMAGE = "{digest}"')
    need = (
        'sdk.Need("provider", bound=True, credentials=(sdk.Mediated("api", '
        'header="authorization", prefix="Bearer ", environment="API_KEY"),))'
        if credentialed
        else 'sdk.Need("provider", bound=True)'
    )
    text = text.replace(
        "    deterministic = True", f"    deterministic = True\n    network = ({need},)"
    )
    if credentialed:
        text = text.replace("import json", "import json\nimport os")
        text = text.replace(
            "urllib.request.urlopen(url, timeout=30)",
            'urllib.request.urlopen(urllib.request.Request(url, headers={"authorization": '
            '"Bearer " + os.environ["API_KEY"]}), timeout=30)',
        )
    if binding_view is not None:
        text = text.replace("import json", "import json\nimport os")
        binding = (
            'ctx.network_bindings["provider"]'
            if binding_view == "context"
            else 'json.loads(os.environ["AWERE_NETWORK_BINDINGS"])["provider"]'
        )
        text = text.replace(
            "for url in self.state.urls",
            f'for url in ["http://" + {binding} + "/hello?tick={{tick}}"]',
        )
    path.write_text(text)
    packed = pack_sdk(source, base / "packages" / "caller")
    assert json.loads((packed / "manifest.json").read_text())["version"] == 1


@pytest.mark.parametrize("binding_view", ["context", "environment"])
def test_binding_view_alone_reaches_host_at_l2_after_restore_and_rebind(
    tmp_path: Path, image: tuple[Store, str], binding_view: str
) -> None:
    bound_package(tmp_path, image[1], binding_view=binding_view)
    resolver = local_resolver(tmp_path)
    root = tmp_path / "binding-view"
    server = Destination()
    try:
        document = bound_spec("plain.test", server.port)
        document["options"]["end"] = {"logical_end": "5"}
        document["instances"]["a"]["config"] = {}  # no endpoint copy
        result = run(run_local(document, resolver, root, seed=1))
        assert result.state == "succeeded", (result.failures, result.hold)

        async def resume() -> Any:
            local = await restore_local(root, "cp-1-1", resolver)
            await local.drive()
            return await local.finish()

        restored = run(resume())
        assert restored.state == "succeeded", (restored.failures, restored.hold)
        # A component rebind keeps the attempt lock's binding; the snapshot has no URL.
        source = tmp_path / "bound-source"
        with (source / "caller.py").open("a") as file:
            file.write("\n# The next component version.\n")
        replacement = resolver.add(pack_sdk(source, tmp_path / "packages" / "next"))
        old = store_lock(root).instances["a"].component
        previous = resolver.manifest(old.manifest)
        manifest = Manifest.from_document(cast(Any, replacement.manifest))

        async def derive() -> Any:
            local = await derive_local(
                root,
                "cp-1-1",
                tmp_path / "derived-view",
                "derived-view",
                resolver,
                changes=[
                    Rebind(
                        "a",
                        replacement.package_digest,
                        manifest.digest(),
                        manifest,
                        previous,
                    )
                ],
            )
            await local.drive()
            return await local.finish()

        derived = run(derive())
        assert derived.state == "succeeded", (derived.failures, derived.hold)
        for outcome in (result, restored, derived):
            assert outcome.evidence
            for item in outcome.evidence:
                answers = json.loads(item.record["answers"])
                assert len(answers) == 1
                status, body = next(iter(answers.values()))
                assert status == 200 and json.loads(body)["path"].startswith("/hello?")
    finally:
        server.close()


def bound_spec(
    host: str, port: int, *, level: str = "L2", credentialed: bool = False
) -> dict[str, Any]:
    url = SECURE if credentialed else PLAIN
    document = spec([url], checkpoints=["2"])
    document["options"]["isolation"] = level
    document["instances"]["a"]["network_bindings"] = {"provider": host}
    route = document["network"]["routes"][host]
    route["pin"] = {"address": "127.0.0.1", "port": port}
    route["side_effects"] = False
    route["duration_source"] = {"kind": "declared", "duration": TIMEBASE_DURATION}
    if credentialed:
        route.update(
            {
                "credentials": ["key"],
                "methods": ["GET"],
                "paths": ["/secret"],
                "query": [],
                "request_headers": [],
                "response_headers": ["content-type"],
            }
        )
        document["instances"]["a"]["credentials"] = {"api": "key"}
        document["credential_identities"] = {
            "key": {"use": "mediated", "scope": f"{host}/", "placeholder": "sk-bound"}
        }
    return document


@pytest.mark.parametrize("level", ["L2", "debug"])
def test_a_bound_http_pin_reaches_host_loopback_by_proxy_and_base_and_replays_without_pin(
    tmp_path: Path,
    image: tuple[Store, str],
    capsys: pytest.CaptureFixture[str],
    level: str,
) -> None:
    bound_package(tmp_path, image[1])
    server = Destination()
    root = tmp_path / "pinned"
    run_id = mint_run_id("pinned")
    document = bound_spec("plain.test", server.port, level=level)
    document["network"]["routes"]["plain.test"]["base"] = {"port": 18123}
    base_url = "http://127.0.0.1:18123/base"
    direct_url = f"http://127.0.0.1:{server.port}/direct"
    urls = [PLAIN, base_url, direct_url] if level == "L2" else [PLAIN]
    document["instances"]["a"]["config"]["name"] = " ".join(urls)
    resolver = local_resolver(tmp_path)
    try:
        result = run(
            run_local(
                document,
                resolver,
                root,
                run_id=run_id,
                seed=1,
                options=AttemptOptions(
                    sandbox=SandboxRequest(allow_environment_mismatch=level == "debug")
                ),
            )
        )
        assert result.state == "succeeded", (result.failures, result.hold)
        answers = json.loads(result.evidence[-1].record["answers"])
        assert answers[PLAIN][0] == 200
        if level == "L2":
            assert answers[base_url][0] == 200
        if level == "L2":
            assert answers[direct_url][0] == 0  # direct sandbox loopback is isolated
        settled = [r for r in network(root) if r["phase"] == "settled"]
        assert settled and all(
            r["route"] == "plain.test" and r["address"] == f"127.0.0.1:{server.port}"
            for r in settled
        )
        assert all(r["authority"] == "http://plain.test:80" for r in settled)
        original_lock = store_lock(root)
        assert original_lock.to_document()["version"] == 1
        exported_run = tmp_path / "pinned.awere-run"
        create_run_export(root / STORE, exported_run)
        assert inspect_run_export(exported_run).source_version == RUN_EXPORT_VERSION
        checkpoint_file = tmp_path / "pinned.awere-ckpt"
        create_checkpoint_file(root / STORE, "cp-1-1", checkpoint_file)
        with open_checkpoint_file(checkpoint_file) as mounted:
            assert mounted.lock_digest == original_lock.digest
        assert original_lock.instances["a"].network_bindings == {
            "provider": "plain.test"
        }

        # Restoring and deriving both replan the same lock, preserving binding and pin.
        async def restore() -> Any:
            local = await restore_local(
                root,
                "cp-1-1",
                resolver,
                options=AttemptOptions(
                    sandbox=SandboxRequest(allow_environment_mismatch=level == "debug")
                ),
            )
            await local.drive()
            return await local.finish()

        restored = run(restore())
        assert restored.state == "succeeded", (restored.failures, restored.hold)
        assert store_lock(root) == original_lock

        async def derive() -> Any:
            local = await derive_local(
                root,
                "cp-1-1",
                tmp_path / "derived-pin",
                "derived-pin",
                resolver,
                options=AttemptOptions(
                    sandbox=SandboxRequest(allow_environment_mismatch=level == "debug")
                ),
            )
            await local.drive()
            return await local.finish()

        derived = run(derive())
        assert derived.state == "succeeded", (derived.failures, derived.hold)
        assert store_lock(tmp_path / "derived-pin") == original_lock
        from tests.support.run_recordings import recording_from

        recording = recording_from(root)
    finally:
        server.close()
    replay_route = document["network"]["routes"]["plain.test"]
    del replay_route["pin"]
    replay_route["target"] = {"recording": {"run": run_id}}
    for field in ("timeout", "limits", "side_effects"):
        replay_route.pop(field, None)
    replayed = run(
        run_local(
            document,
            resolver,
            tmp_path / "pinned-replay",
            seed=1,
            resolve_recording=lambda selector, route, mode: (selector, None, recording),
            options=AttemptOptions(
                sandbox=SandboxRequest(allow_environment_mismatch=level == "debug")
            ),
        )
    )
    assert replayed.state == "succeeded", (replayed.failures, replayed.hold)
    assert json.loads(replayed.evidence[-1].record["answers"])[PLAIN][0] == 200
    assert all(
        r["source_mode"] == "recorded" and r["route"] == "plain.test"
        for r in network(tmp_path / "pinned-replay")
    )


@pytest.mark.parametrize("level", ["L2", "debug"])
def test_a_bound_https_pin_injects_its_credential_with_name_verified_by_test_ca(
    tmp_path: Path,
    image: tuple[Store, str],
    authority: Authority,
    level: str,
) -> None:
    bound_package(tmp_path, image[1], credentialed=True)
    seen: list[dict[str, object]] = []

    def destination(request: dict[str, object]) -> Any:
        seen.append(request)
        return 200, [("content-type", "text/plain")], b"accepted"

    server = Destination(destination, tls=authority, names=("secure.test",))
    document = bound_spec("secure.test", server.port, level=level, credentialed=True)
    root = tmp_path / "bound-secure"
    try:
        result = run(
            run_local(
                document,
                local_resolver(tmp_path),
                root,
                seed=1,
                options=AttemptOptions(
                    network_testing=NetworkTesting(trust=authority.pem),
                    credentials={"key": "bound-real-secret"},
                    sandbox=SandboxRequest(allow_environment_mismatch=level == "debug"),
                ),
            )
        )
        assert result.state == "succeeded", (result.failures, result.hold)
        assert seen and all(
            ["authorization", "Bearer bound-real-secret"]
            in cast(list[list[str]], request["headers"])
            for request in seen
        )
        assert json.loads(result.evidence[-1].record["answers"])[SECURE] == [
            200,
            "accepted",
        ]
        records = [r for r in network(root) if r["phase"] == "settled"]
        assert records and all(
            r["credential"] == "key"
            and r["route"] == "secure.test"
            and r["address"] == f"127.0.0.1:{server.port}"
            for r in records
        )
        assert "bound-real-secret" not in json.dumps(journal(root))
        expected_trust = trust_snapshot(tls_context(authority.pem, framework_verify()))[
            0
        ]
        started = next(p for kind, p in journal(root) if kind == "run.attempt_started")
        assert started["containment"]["network"]["upstream_trust"] == expected_trust
        assert authority.pem not in json.dumps(started)
        with RunStore(root / STORE, read_only=True) as store:
            attempt = store.attempts()[0][0]
            first = store.storage.journal.stored(
                stream_of(attempt), start_sequence=1, stop_sequence=1
            )[0]
            assert first.record_version == ATTEMPT_STARTED_RECORD_VERSION
    finally:
        server.close()


def test_two_instances_bind_one_need_to_different_hosts_and_refuse_crossed_placeholders(
    tmp_path: Path,
    image: tuple[Store, str],
    authority: Authority,
) -> None:
    bound_package(tmp_path, image[1], credentialed=True)
    seen: list[str] = []

    def destination(request: dict[str, object]) -> Any:
        seen.append(str(request["headers"]))
        return 200, [("content-type", "text/plain")], b"ok"

    first = Destination(destination, tls=authority, names=("secure.test",))
    second = Destination(destination, tls=authority, names=("other.test",))
    document = bound_spec("secure.test", first.port, credentialed=True)
    # Each caller sends both URLs; only its own name is granted and scoped.
    document["instances"]["a"]["config"]["name"] = f"{SECURE} https://other.test/secret"
    document["instances"]["b"] = {
        **document["instances"]["a"],
        "network": ["other.test"],
        "network_bindings": {"provider": "other.test"},
        "credentials": {"api": "other"},
    }
    document["network"]["routes"]["other.test"] = {
        **document["network"]["routes"]["secure.test"],
        "pin": {"address": "127.0.0.1", "port": second.port},
        "credentials": ["other"],
    }
    document["credential_identities"]["other"] = {
        "use": "mediated",
        "scope": "other.test/",
        "placeholder": "sk-other",
    }
    root = tmp_path / "two-bound"
    try:
        result = run(
            run_local(
                document,
                local_resolver(tmp_path),
                root,
                seed=1,
                options=AttemptOptions(
                    network_testing=NetworkTesting(trust=authority.pem),
                    credentials={"key": "first-secret", "other": "second-secret"},
                ),
            )
        )
        assert result.state == "succeeded", (result.failures, result.hold)
        assert any("first-secret" in request for request in seen)
        assert any("second-secret" in request for request in seen)
        records = [r for r in network(root) if r["phase"] == "settled"]
        assert any(
            r["source"] == "a" and r["credential"] == "key" and r["code"] is None
            for r in records
        )
        assert any(
            r["source"] == "b" and r["credential"] == "other" and r["code"] is None
            for r in records
        )
        assert all(
            r["credential"] in (None, "", "key") for r in records if r["source"] == "a"
        )
        assert all(
            r["credential"] in (None, "", "other")
            for r in records
            if r["source"] == "b"
        )
        for evidence in result.evidence:
            answers = json.loads(evidence.record["answers"])
            assert sorted(answer[0] for answer in answers.values()) == [0, 200]
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("level", ["debug", "L2"])
def test_attempt_records_pinned_route_and_mediator_tags(
    tmp_path: Path,
    image: tuple[Store, str],
    level: str,
) -> None:
    from awere.runs.history import open_run

    package(tmp_path, image[1])
    server = Destination()
    try:
        document = spec([PLAIN], isolation=level)
        pin = {"address": "127.0.0.1", "port": server.port}
        document["network"]["routes"]["plain.test"]["pin"] = pin
        root = tmp_path / "run"
        result = run(
            run_local(
                document,
                local_resolver(tmp_path),
                root,
                seed=1,
                options=AttemptOptions(
                    sandbox=SandboxRequest(allow_environment_mismatch=level == "debug")
                ),
            )
        )
        assert result.state == "succeeded", (result.failures, result.hold)
        started = next(
            payload for kind, payload in journal(root) if kind == "run.attempt_started"
        )
        assert started["containment"]["network"]["upstream_trust"] is None
        entry = started["containment"]["instances"]["a"]
        assert entry["preset"] == "web"
        assert {"tag": "outside_help_possible"} in entry["tags"]
        assert {"tag": "loopback_network_route", "route": "plain.test", **pin} in entry[
            "tags"
        ]
        with open_run(root) as history:
            assert {"loopback_network_route", "outside_help_possible"} <= set(
                history.tags
            )
            assert ("mediator_unconfined" in history.tags) == (level == "debug")
    finally:
        server.close()


def _pack_request_component(base: Path, image_digest: str | None, members: str) -> None:
    source = base / "request-component"
    source.mkdir()
    (source / "component.py").write_text(
        f"""import base64
import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = ""


class Client(sdk.Component[Config, str]):
    deterministic = True
    {f"image = sdk.Image({image_digest!r})" if image_digest else ""}
    network = (sdk.Need("plain.test"),)
    tick = sdk.Timer()
{members}
"""
    )
    pack_sdk(source, base / "packages" / "caller")


@pytest.mark.parametrize("level", ["debug", "L2"])
@pytest.mark.parametrize("client", ["threads", "sdk-tasks"])
def test_ordered_recording_keeps_overlap_when_recorded_again(
    tmp_path: Path, image: tuple[Store, str], client: str, level: str
) -> None:
    from tests.support.run_recordings import recording_from

    if client == "threads":
        members = """
    def initialize(self, ctx, config):
        ctx.set_timer(self.tick, after=1)
        return config.name

    @tick.handler
    def on_tick(self, ctx, event):
        def fetch(path):
            return ctx.fetch("GET", "http://plain.test/" + path).body.decode()
        if self.state == "parallel":
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(fetch, "ab"))
        else:
            results = [fetch(path) for path in self.state]
        ctx.evidence(dict(zip("ab" if self.state == "parallel" else self.state, results)))
"""
    else:
        members = """
    other = sdk.Timer()
    pending = None

    def initialize(self, ctx, config):
        ctx.set_timer(self.tick, after=1)
        if config.name == "parallel":
            ctx.set_timer(self.other, after=1)
        return config.name

    async def parallel(self, ctx, path):
        sent = ctx.fetch("GET", "http://plain.test/" + path)
        if self.pending is None:
            self.pending = (path, sent)
            return
        (first, pending), self.pending = self.pending, None
        ctx.evidence({first: (await pending).body.decode(), path: (await sent).body.decode()})

    @tick.handler
    async def on_tick(self, ctx, event):
        if self.state == "parallel":
            await self.parallel(ctx, "a")
        else:
            for path in self.state:
                reply = await ctx.fetch("GET", "http://plain.test/" + path)
                ctx.evidence({path: reply.body.decode()})

    @other.handler
    async def on_other(self, ctx, event):
        await self.parallel(ctx, "b")
"""
    _pack_request_component(tmp_path, image[1] if level == "L2" else None, members)

    barrier = threading.Barrier(2)
    seen = []

    def answer(request):
        path = request["path"]
        seen.append(path)
        barrier.wait(15)
        return 200, [], path[1:].encode()

    def document(order):
        made = spec(["http://plain.test/"], isolation=level)
        made["instances"]["a"]["config"]["name"] = order
        return made

    def settlements(root):
        return sorted(
            (row for row in network(root) if row["phase"] == "settled"),
            key=lambda row: row["network"],
        )

    resolver = local_resolver(tmp_path)
    source = tmp_path / "source-run"
    source_id = mint_run_id(source.name)
    server = Destination(answer)
    try:
        result = run(
            run_local(
                document("parallel"),
                resolver,
                source,
                run_id=source_id,
                options=AttemptOptions(
                    network_testing=NetworkTesting(
                        {"plain.test": ("127.0.0.1", server.port)}
                    )
                ),
            )
        )
        assert result.state == "succeeded", (result.failures, result.hold)
    finally:
        server.close()
    assert sorted(seen) == ["/a", "/b"]

    original = settlements(source)
    (first, second) = original
    assert first["execution"] == second["execution"]
    assert (
        bool(first.get("task")) == bool(second.get("task")) == (client == "sdk-tasks")
    )
    if client == "sdk-tasks":
        assert first["task"]["id"] != second["task"]["id"]
    intervals = {row["request"]["target"]: row["order_interval"] for row in original}
    assert max(start for start, _ in intervals.values()) <= min(
        end for _, end in intervals.values()
    )
    original_order = "".join(row["request"]["target"][1:] for row in original)

    for generation, order in enumerate((original_order[::-1], original_order), 1):
        objects = recording_from(source)
        target = tmp_path / f"generation-{generation}"
        run_id = mint_run_id(target.name)
        made = document(order)
        made["network"]["routes"]["plain.test"] = {
            "target": {"recording": {"run": source_id}},
            "scheme": "http",
            "duration_source": ROUTES["plain.test"]["duration_source"],
        }
        result = run(
            run_local(
                made,
                resolver,
                target,
                run_id=run_id,
                resolve_recording=lambda selector, _route, _mode: (
                    selector,
                    None,
                    objects,
                ),
            )
        )
        assert result.state == "succeeded", (result.failures, result.hold)
        rows = settlements(target)
        assert [row["recording_entry"] for row in rows] == [1, 0]
        assert [row["request"]["target"] for row in rows] == [
            f"/{path}" for path in order
        ]
        assert {
            row["request"]["target"]: row["order_interval"] for row in rows
        } == intervals
        exported = tmp_path / f"generation-{generation}.awere-run"
        create_run_export(target / STORE, exported)
        from tests.integration.test_independent_verifier import verify

        status, report = verify(exported)
        assert status == 0, report
        source = target
        source_id = run_id


@pytest.mark.parametrize("level", ["debug", "L2"])
def test_plaintext_request_credentials_stay_out_of_records_and_match_after_rotation(
    tmp_path: Path, image: tuple[Store, str], authority: Authority, level: str
) -> None:
    import base64

    from tests.integration.test_credentials import IDENTIFIER
    from tests.support.run_recordings import recording_from

    old, new = "plaintext-request-canary+1?", "rotated-request-canary/2!"
    _pack_request_component(
        tmp_path,
        image[1] if level == "L2" else None,
        """
    access = sdk.Credential(use="insecure_plaintext", scope="external-resource")

    def initialize(self, ctx, config):
        ctx.set_timer(self.tick, after=1)
        return ""

    @tick.handler
    def on_tick(self, ctx, event):
        key = ctx.insecure_credential(self.access)
        reply = ctx.fetch(
            "POST", "http://plain.test/send?key=" + quote(key, safe=""),
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            body=json.dumps({"key": key, "encoded": base64.b64encode(key.encode()).decode()}),
        )
        ctx.evidence({"status": reply.status})
""",
    )
    made = spec(["http://plain.test/send"], isolation=level)
    made["credential_identities"] = {
        IDENTIFIER: {"use": "insecure_plaintext", "scope": "external-resource"}
    }
    made["instances"]["a"].update(
        credentials={"access": IDENTIFIER}, allow_insecure_credentials=True
    )
    received = []

    def answer(request):
        received.append(request)
        return 200, [], b"fixed response"

    resolver = local_resolver(tmp_path)
    source = tmp_path / "plaintext"
    server = Destination(answer)
    try:
        result = run(
            run_local(
                made,
                resolver,
                source,
                options=AttemptOptions(
                    credentials={IDENTIFIER: old},
                    network_testing=NetworkTesting(
                        {"plain.test": ("127.0.0.1", server.port)}, authority.pem
                    ),
                ),
            )
        )
        assert result.state == "succeeded", (result.failures, result.hold)
    finally:
        server.close()
    (request,) = received
    assert ["authorization", "Bearer " + old] in request["headers"]
    from urllib.parse import parse_qs, urlsplit

    assert parse_qs(urlsplit(request["path"]).query) == {"key": [old]}
    assert json.loads(request["body"]) == {
        "key": old,
        "encoded": base64.b64encode(old.encode()).decode(),
    }

    exported = tmp_path / "plaintext.awere-run"
    create_run_export(source / STORE, exported)
    objects = recording_from(source)
    target = tmp_path / "rotated"
    alternate = AttemptOptions(
        credentials={IDENTIFIER: new},
        network_choice=NetworkChoice(sources={"plain.test": "recorded"}),
    )

    async def rerun():
        local = await rerun_with(resolver, exported, target, options=alternate)
        await local.drive()
        return await local.finish()

    result = run(rerun())
    assert result.state == "succeeded", (result.failures, result.hold)
    marker = f"~awere-credential-{IDENTIFIER}~"
    (served,) = network(target)
    assert served["recording_entry"] == 0
    assert served["request"]["target"] == f"/send?key={marker}"
    assert ["authorization", "Bearer " + marker] in served["request"]["headers"]
    (body,) = [data for _, data in objects.bodies.values() if data.startswith(b"{")]
    assert json.loads(body) == {"key": marker, "encoded": marker}

    import zipfile
    from urllib.parse import quote

    needles = [
        form
        for key in (old, new)
        for form in (
            key.encode(),
            quote(key, safe="").encode(),
            base64.b64encode(key.encode()),
        )
    ]
    with zipfile.ZipFile(exported) as archive:
        payloads = [archive.read(name) for name in archive.namelist()]
    payloads += [objects.data, *(data for _, data in objects.bodies.values())]
    payloads += [json.dumps(journal(root)).encode() for root in (source, target)]
    assert all(needle not in payload for payload in payloads for needle in needles)

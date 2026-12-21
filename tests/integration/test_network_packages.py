"""Network packages end to end (spec S9 9.6.9): the example site runs at L2 on
bubblewrap in a sandbox of its own, and a component at L2 reaches it through a route.
The site keeps `data`, which a checkpoint copies with the site stopped and a restore
writes back; a cut with the site's own request open counts it lost on a restore; and
the site's own requests go out through the mediator on a `real` route to a loopback
server.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.checkpoints import Checkpoint
from awere.attempt.netrecovery import NetworkChoice
from awere.attempt.records import COMMIT, NETWORK
from awere.attempt.store import RunStore, cited_object_from
from awere.base.experiment_layout import STORE
from awere.cli.entry import main
from awere.directories.tree import read_tree
from awere.image.store import Store
from awere.localrun.component_pool import ComponentPool
from awere.localrun.network import NetworkTesting
from awere.localrun.options import AttemptOptions
from awere.localrun.packages import PackageRunner
from awere.localrun.plan import PackageResolver
from awere.localrun.run import restore_local, run_local
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.package.pack import pack
from awere.runs.history import open_run
from awere.schemas.documents import CONTAINMENT_REPORT_FORMAT, read_document
from tests.integration.test_sandbox_l2 import (
    image as image,  # noqa: PLC0414 - the module's fixture, used here
)
from tests.integration.test_sandbox_l2 import (
    image_store as image_store,  # noqa: PLC0414
)
from tests.support.network_servers import Destination, echo
from tests.support.packing import pack_sdk
from tests.support.run_runs import rerun_with, run
from tests.support.sandbox_image import (
    needs_network_backend,
)
from tests.support.sandbox_image import (
    network_backend as network_backend,  # noqa: PLC0414
)
from tests.support.sdk_examples import SCHEMA_POOL

pytestmark = [
    pytest.mark.integration,
    needs_network_backend,
    pytest.mark.skipif(
        landlock_abi() < MINIMUM_ABI, reason=f"needs Landlock ABI {MINIMUM_ABI}"
    ),
]

REPOSITORY = Path(__file__).resolve().parents[2]
CALLER = REPOSITORY / "tests" / "support" / "network_component"
SITE = REPOSITORY / "examples" / "network" / "package" / "site"
IMAGE_LINE = 'IMAGE = "sha256:" + "0" * 64'
LIMITS = {"requests": "none", "bytes": "none"}
HANG_SECONDS = 300
"""A guard against a hang, not a measure: how long slow.test waits for the cut."""


def install_site(base: Path, digest: str, pool: ComponentPool) -> str:
    """The example site, with the image `digest`, packed and installed in `pool`."""
    source = base / "site"
    shutil.copytree(SITE, source)
    manifest = json.loads((source / "manifest.json").read_text())
    manifest["image"] = {"digest": digest}
    (source / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    packed = pack(source, base / "site-package")
    placed, _, _ = pool.place(packed.path)
    return placed


def install_caller(base: Path, digest: str) -> None:
    source = base / "source"
    shutil.copytree(CALLER, source, ignore=shutil.ignore_patterns("__pycache__"))
    text = (source / "caller.py").read_text()
    (source / "caller.py").write_text(text.replace(IMAGE_LINE, f'IMAGE = "{digest}"'))
    packed = pack_sdk(source, base / "packages" / "caller")
    manifest = json.loads((packed / "manifest.json").read_text())
    manifest["network"] = [{"name": "site.test"}]
    (packed / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def spec(site: str, urls: list[str], **options: Any) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"caller": {"path": "packages/caller"}},
        "instances": {
            "a": {
                "component": "caller",
                "config": {"name": " ".join(urls)},
                "launch": {"launcher": "local"},
                "network": ["site.test"],
            }
        },
        "network": {
            "packages": {
                "site": {"package": site, "network": ["plain.test", "slow.test"]}
            },
            "routes": {
                "site.test": {
                    "target": {"package": "site"},
                    "scheme": "http",
                    "duration_source": {"kind": "declared", "duration": "1/2"},
                    "timeout": "30",
                    "limits": LIMITS,
                },
                **{
                    name: {
                        "target": "real",
                        "scheme": "http",
                        "timeout": "30",
                        "limits": LIMITS,
                        "side_effects": False,
                    }
                    for name in ("plain.test", "slow.test")
                },
            },
        },
        "options": {"isolation": "L2", "end": {"logical_end": "3"}, **options},
    }


class SlowTest:
    """slow.test answers once the run has taken its cut of the packages, so that a
    request it has before the cut is still open at the cut, however late the run gets
    there; with `hold_cut`, the cut waits until slow.test has a request."""

    def __init__(self) -> None:
        self.arrived = threading.Event()
        self.cut = threading.Event()
        self.hold_cut = False

    def answer(
        self, seen: dict[str, object]
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        self.arrived.set()
        self.cut.wait(HANG_SECONDS)
        return echo(seen)


@pytest.fixture
def slow(monkeypatch: pytest.MonkeyPatch) -> SlowTest:
    gate = SlowTest()
    cut = PackageRunner.cut

    async def cut_in_step(self: PackageRunner, network: Any) -> dict[str, object]:
        try:
            if gate.hold_cut:
                await asyncio.to_thread(gate.arrived.wait, HANG_SECONDS)
            return await cut(self, network)
        finally:
            gate.cut.set()

    monkeypatch.setattr(PackageRunner, "cut", cut_in_step)
    return gate


@pytest.fixture
def servers(slow: SlowTest) -> Iterator[NetworkTesting]:
    made = {"plain.test": Destination(), "slow.test": Destination(slow.answer)}
    yield NetworkTesting(
        {name: ("127.0.0.1", server.port) for name, server in made.items()}
    )
    for server in made.values():
        server.close()


@pytest.fixture
def setup(tmp_path: Path, image: tuple[Store, str]) -> tuple[PackageResolver, str]:
    pool = ComponentPool(tmp_path / "components")
    install_caller(tmp_path, image[1])
    return PackageResolver(pool, tmp_path, SCHEMA_POOL), install_site(
        tmp_path, image[1], pool
    )


def network(root: Path, attempt: int = 0) -> list[dict[str, Any]]:
    with RunStore(root / STORE, read_only=True) as store:
        attempt_id = store.attempts()[attempt][0]
        return [
            cast(dict[str, Any], record.payload)
            for _, record in store.iterate(attempt_id)
            if record.record_type == NETWORK
        ]


def answers(result: Any, url: str) -> list[Any]:
    found = []
    for item in result.evidence:
        status, body = json.loads(item.record["answers"])[url]
        found.append((status, json.loads(body) if status else body))
    return found


VISIT = "http://site.test/visit/home?tick={tick}"


def test_a_component_reaches_the_example_package_through_its_route(
    tmp_path: Path, setup: tuple[PackageResolver, str], servers: NetworkTesting
) -> None:
    resolver, site = setup
    root = tmp_path / "run"
    result = run(
        run_local(
            spec(site, [VISIT]),
            resolver,
            root,
            seed=1,
            options=AttemptOptions(network_testing=servers),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    assert answers(result, VISIT) == [
        (200, {"name": "home", "count": 1}),
        (200, {"name": "home", "count": 2}),
    ]
    records = network(root)
    assert [(r["phase"], r["route"], r["outcome"]) for r in records] == [
        ("settled", "site.test", "ok")
    ] * 2  # a package has no external effect: no intent
    assert all(r["source"] == "a" and r["execution"] for r in records)
    assert all(r["charge"] == {"duration": "1/2"} for r in records)
    assert all(r["address"].startswith("127.0.0.1:8080") for r in records)


def checkpoint_packages(root: Path) -> dict[str, Any]:
    with open_run(root) as history:
        _, cited = history.find_checkpoint("cp-1-1")
    with RunStore(root / STORE, read_only=True) as store:
        found = Checkpoint.from_document(store.get_json(cited))
        return cast(dict[str, Any], dict(found.packages))


async def restored(
    root: Path, resolver: PackageResolver, servers: NetworkTesting
) -> Any:
    local = await restore_local(
        root, "cp-1-1", resolver, options=AttemptOptions(network_testing=servers)
    )
    await local.drive()
    return await local.finish()


def test_a_restore_writes_back_what_the_package_kept_at_the_cut(
    tmp_path: Path, setup: tuple[PackageResolver, str], servers: NetworkTesting
) -> None:
    resolver, site = setup
    root = tmp_path / "run"
    document = spec(site, [VISIT], checkpoints=["2"])
    result = run(
        run_local(
            document,
            resolver,
            root,
            seed=1,
            options=AttemptOptions(network_testing=servers),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    assert [a[1]["count"] for a in answers(result, VISIT)] == [1, 2]
    kept = checkpoint_packages(root)["site"]
    assert set(kept["directories"]) == {"data"}
    assert kept["open_requests"] == kept["unconsumed_requests"] == []
    with RunStore(root / STORE, read_only=True) as store:
        tree = cited_object_from(kept["directories"]["data"])
        nodes = read_tree(store.storage.objects, tree)
    assert {node["path"] for node in nodes} >= {"visits/home"}

    again = run(restored(root, resolver, servers))
    assert again.state == "succeeded", (again.failures, again.hold)
    # The second visit counts from the kept `data` of the cut, not from nothing.
    assert answers(again, VISIT)[-1] == (200, {"name": "home", "count": 2})


BACKGROUND = "http://site.test/background?url=http://slow.test/later&wait=0.5&t={tick}"


def test_a_cut_with_a_package_request_open_counts_it_lost_on_a_restore(
    tmp_path: Path,
    setup: tuple[PackageResolver, str],
    servers: NetworkTesting,
    slow: SlowTest,
) -> None:
    resolver, site = setup
    slow.hold_cut = True  # the site's request of the first call is open at the cut
    root = tmp_path / "run"
    document = spec(site, [BACKGROUND], checkpoints=["2"])
    result = run(
        run_local(
            document,
            resolver,
            root,
            seed=1,
            options=AttemptOptions(network_testing=servers),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    assert [a[0] for a in answers(result, BACKGROUND)] == [202, 202]
    kept = checkpoint_packages(root)["site"]
    # The site's own request went on after the cut: no barrier.
    (open_request,) = kept["open_requests"]
    assert {k: open_request[k] for k in ("route", "source_mode", "side_effects")} == {
        "route": "slow.test",
        "source_mode": "live",
        "side_effects": False,
    }
    first = [r for r in network(root) if r["source"] == "site"]
    settled = [r for r in first if r["phase"] == "settled"]
    assert any(r["network"] == open_request["network"] for r in settled)
    assert all(r["execution"] is None for r in first)
    with RunStore(root / STORE, read_only=True) as store:
        last_t = 0
        for _, record in store.iterate(store.attempts()[0][0]):
            payload = record.payload
            if record.record_type == COMMIT:
                last_t = cast(list[int], payload["position"])[0]
            elif record.record_type == NETWORK and payload["source"] == "site":
                assert payload["t"] == last_t

    again = run(restored(root, resolver, servers))
    assert again.state == "succeeded", (again.failures, again.hold)
    with RunStore(root / STORE, read_only=True) as store:
        attempt = cast(dict[str, Any], store.attempts()[1][1])
    with open_run(root) as history:
        tags = history.network_tags()
    assert attempt["effects"]["package_requests_lost"] == 1
    assert attempt["effects"]["package_requests_unconsumed"] == 0
    assert {"tag": "package_requests_lost", "count": 1} in tags


FETCH = "http://site.test/fetch?url=http://plain.test/from-site%3Ftick%3D{tick}"


def test_a_package_reaches_a_real_route_to_a_loopback_server_through_the_mediator(
    tmp_path: Path, setup: tuple[PackageResolver, str], servers: NetworkTesting
) -> None:
    resolver, site = setup
    root = tmp_path / "run"
    result = run(
        run_local(
            spec(site, [FETCH]),
            resolver,
            root,
            seed=1,
            options=AttemptOptions(network_testing=servers),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    for tick, (status, body) in enumerate(answers(result, FETCH), start=1):
        assert status == 200 and body["status"] == 200
        assert json.loads(body["body"])["path"] == f"/from-site?tick={tick}"
    records = network(root)
    assert [(r["source"], r["phase"], r["route"]) for r in records] == [
        ("site", "intent", "plain.test"),
        ("site", "settled", "plain.test"),
        ("a", "settled", "site.test"),
    ] * 2
    own = [r for r in records if r["source"] == "site"]
    assert all(r["execution"] is None and r["charge"] is None for r in own)
    assert all(r["outcome"] in (None, "ok") for r in own)
    with RunStore(root / STORE, read_only=True) as store:
        attempt_id = store.attempts()[0][0]
        started = next(
            cast(dict[str, Any], record.payload)
            for _, record in store.iterate(attempt_id)
            if record.record_type == "run.attempt_started"
        )
    assert started["containment"]["instances"]["a"]["preset"] == "offline"


def test_a_package_s_own_request_can_use_a_cached_real_route(
    tmp_path: Path,
    setup: tuple[PackageResolver, str],
    servers: NetworkTesting,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S7 7.12.1: a rerun's `cached` route serves a package's own request, which has
    no execution, from the source run's records; its destination is unreachable. The
    live run's records give `non_restorable_external_state`, which `read summary`
    shows (S9 9.16.3)."""
    resolver, site = setup
    root = tmp_path / "run"
    result = run(
        run_local(
            spec(site, [FETCH]),
            resolver,
            root,
            seed=1,
            options=AttemptOptions(network_testing=servers),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    capsys.readouterr()
    assert main(["read", "summary", "--path", str(root), "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["record_tags"] == [{"tag": "non_restorable_external_state"}]
    assert main(["read", "summary", "--path", str(root)]) == 0
    assert "record tags: non_restorable_external_state" in capsys.readouterr().out

    unreachable = NetworkTesting({**servers.addresses, "plain.test": ("127.0.0.1", 9)})

    async def rerun() -> Any:
        local = await rerun_with(
            resolver,
            root,
            tmp_path / "rerun",
            options=AttemptOptions(
                network_testing=unreachable,
                network_choice=NetworkChoice({"plain.test": "cached"}),
            ),
        )
        await local.drive()
        return await local.finish()

    again = run(rerun())
    assert again.state == "succeeded", (again.failures, again.hold)
    assert answers(again, FETCH) == answers(result, FETCH)
    own = [r for r in network(tmp_path / "rerun") if r["source"] == "site"]
    assert [(r["route"], r["source_mode"], r["outcome"]) for r in own] == [
        ("plain.test", "cached", "ok")
    ] * 2
    assert all(r["execution"] is None for r in own)


def test_network_check_starts_the_package_and_waits_for_its_readiness(
    tmp_path: Path,
    setup: tuple[PackageResolver, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, site = setup
    capsys.readouterr()
    assert (
        main(
            [
                "containment",
                "check",
                "--network-package",
                str(tmp_path / "site-package"),
            ]
        )
        == 0
    )
    text = capsys.readouterr().out
    assert f"network package example/site ({site})" in text
    assert "readiness: /healthz on port 8080: ready after" in text
    assert "FAILED" not in text and "package probes:" in text
    assert (
        main(
            [
                "containment",
                "check",
                "--network-package",
                str(tmp_path / "site-package"),
                "--json",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    read_document(CONTAINMENT_REPORT_FORMAT, report)
    assert "image" not in report and report["profiles"] == {}
    probes = {probe["id"]: probe["result"] for probe in report["probes"]}
    assert set(probes.values()) == {"passed"}, probes
    assert {
        "package/readiness",
        "package/name lookup",
        "package/no socket of the framework stays inside",
        "package/write in /awere/code",
        "package/write in its kept directory data",
        "package/keep stays inside its directory",
    } <= set(probes)


def test_the_example_site_gets_an_image_and_its_probes_run(
    tmp_path: Path, image: tuple[Store, str], capsys: pytest.CaptureFixture[str]
) -> None:
    """`tests/support/site_image.py` gives the example a real image of this machine,
    so that `awere containment check --network-package DIR` runs the package probes on it."""
    from tests.support.site_image import make

    site, digest = make(tmp_path, image[0])
    assert json.loads((site / "manifest.json").read_text())["image"]["digest"] == digest
    capsys.readouterr()
    assert main(["containment", "check", "--network-package", str(site), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    probes = {probe["id"]: probe["result"] for probe in report["probes"]}
    assert "package/readiness" in probes and set(probes.values()) == {"passed"}


def test_the_token_model_gets_an_image_and_its_probes_run(
    tmp_path: Path, image: tuple[Store, str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Package probes also run on an image built for the token latency model."""
    from tests.support.site_image import make

    model, digest = make(tmp_path, image[0], "tokens")
    assert (
        json.loads((model / "manifest.json").read_text())["image"]["digest"] == digest
    )
    capsys.readouterr()
    assert (
        main(["containment", "check", "--network-package", str(model), "--json"]) == 0
    )
    report = json.loads(capsys.readouterr().out)
    probes = {probe["id"]: probe["result"] for probe in report["probes"]}
    assert "package/readiness" in probes and set(probes.values()) == {"passed"}

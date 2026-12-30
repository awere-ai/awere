"""The invocation-only offline network hook (S11 11.3)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from awere.base.refusal import RefusalClass, Refused
from awere.cli.entry import main
from awere.cli.output import UsageError
from awere.cli.tool_commands import _pins
from awere.component_conformance import checks, scenario
from awere.component_conformance.report import ComponentReport
from awere.localrun import network as local_network
from awere.localrun.network import NetworkTesting
from awere.localrun.network_testing import check_pins, prepare_network
from tests.support.network_servers import Authority


def test_pin_syntax_and_ipv6() -> None:
    assert _pins(["a.test=127.0.0.2:443", "b.test=[::1]:8443"]) == {
        "a.test": ("127.0.0.2", 443),
        "b.test": ("::1", 8443),
    }


@pytest.mark.parametrize(
    "bindings",
    [
        ["a.test"],
        ["=127.0.0.1:443"],
        ["a.test=::1:443"],
        ["a.test=127.0.0.1"],
        ["a.test=127.0.0.1:port"],
        ["a.test=127.0.0.1:443", "a.test=[::1]:444"],
    ],
)
def test_pin_shape_and_duplicates_are_usage_errors(bindings: list[str]) -> None:
    with pytest.raises(UsageError):
        _pins(bindings)


@pytest.mark.parametrize(
    ("key", "route", "endpoint", "why"),
    [
        ("missing", None, ("127.0.0.1", 443), "name a route"),
        ("*", {"target": "real"}, ("127.0.0.1", 443), "other than *"),
        ("a.test", {"target": "deny"}, ("127.0.0.1", 443), "cannot go live"),
        (
            "a.test",
            {"target": {"package": "site"}},
            ("127.0.0.1", 443),
            "cannot go live",
        ),
        (
            "a.test",
            {"target": {"recording": {"run": "source"}}},
            ("127.0.0.1", 443),
            "run-spec scenario",
        ),
        *[
            ("a.test", {"target": "real"}, (address, 443), "no loopback")
            for address in (
                "192.168.1.1",
                "8.8.8.8",
                "::ffff:127.0.0.1",
                "localhost",
                "::1%lo",
            )
        ],
        *[
            ("a.test", {"target": "real"}, ("::1", port), "1 to 65535")
            for port in (0, 65536, -1, True)
        ],
        ("a.test", {"target": "real"}, ("::1", 18080), "proxy"),
    ],
)
def test_endpoint_and_route_refusals(
    key: str,
    route: Any,
    endpoint: tuple[str, int],
    why: str,
) -> None:
    with pytest.raises(Refused) as fault:
        check_pins(
            {"routes": {} if route is None else {key: route}},
            NetworkTesting({key: endpoint}),
        )
    refusal = fault.value.refusals[0]
    assert refusal.code == "conformance_unusable"
    assert refusal.refusal_class == RefusalClass.ENGINEERING
    assert why in refusal.why


def test_every_base_port_is_reserved() -> None:
    network = {
        "routes": {
            "a.test": {"target": "real", "base": {"port": 8765}},
            "b.test": {"target": "real"},
        },
    }
    with pytest.raises(Refused):
        check_pins(network, prepare_network({"b.test": ("127.0.0.1", 8765)}, None))


@pytest.mark.parametrize(
    "contents",
    [
        None,
        b"",
        b"not a certificate",
        b"-----BEGIN CERTIFICATE-----\ninvalid\n-----END CERTIFICATE-----",
        b"\xff",
    ],
)
def test_unreadable_or_invalid_test_ca(tmp_path: Path, contents: bytes | None) -> None:
    path = tmp_path / "ca.pem"
    if contents is not None:
        path.write_bytes(contents)
    with pytest.raises(Refused) as fault:
        prepare_network({}, path)
    assert fault.value.refusals[0].code == "conformance_unusable"
    assert fault.value.refusals[0].refusal_class == RefusalClass.ENGINEERING


def test_ca_is_read_once_and_forwarded_through_entry_point(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca = tmp_path / "ca.pem"
    pem = Authority(tmp_path).pem
    ca.write_text(pem)
    seen = []

    async def run_checks(
        spec: Any, resolver: Any, settings: checks.Settings
    ) -> ComponentReport:
        ca.unlink()  # the live variants keep the already-read text
        seen.append(settings.network)
        return ComponentReport(("a",))

    monkeypatch.setattr(scenario, "run_checks", run_checks)
    scenario._check_spec(
        {"instances": {"a": {}}}, tmp_path, pins={"a.test": ("::1", 8443)}, test_ca=ca
    )
    assert seen == [NetworkTesting({"a.test": ("::1", 8443)}, pem)]


def test_live_variants_forward_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    network = NetworkTesting({"a.test": ("127.0.0.1", 443)}, "PEM")
    settings = checks.Settings(("a",), frozenset(), {}, 1, tmp_path, network=network)
    suite = checks._Suite({}, cast(Any, None), settings, ComponentReport(("a",)))
    suite.lock, suite.notices = Mock(), ()
    seen = []

    async def run_local(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["options"].network_testing)
        return SimpleNamespace(state="succeeded", hold=None)

    monkeypatch.setattr(checks, "run_local", run_local)
    for role in ("baseline", "eager-advance"):
        result = asyncio.run(suite.run_variant(role, checks.ENGINEERING))
        assert not isinstance(result, str)
        assert result.state == "succeeded"
    assert seen == [network, network]


def test_replays_never_receive_testing_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []

    def attempt(*args: Any, **kwargs: Any) -> None:
        seen.append((args[4], kwargs["check_trust"]))

    monkeypatch.setattr(local_network, "network_attempt", attempt)
    asyncio.run(
        local_network.served_again(
            cast(Any, None),
            {},
            cast(Any, None),
            [],
            cast(Any, None),
            {},
            tmp_path,
            None,
        )
    )
    assert seen == [(None, False)]


def test_pins_and_ca_do_not_change_planned_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_planning_network import keyed

    planned = keyed()
    assert planned.lock is not None
    before = planned.lock.digest
    ca = tmp_path / "ca.pem"
    ca.write_text(Authority(tmp_path).pem)
    monkeypatch.setattr(checks, "plan_run", lambda *a, **kw: planned)
    monkeypatch.setattr(checks, "lock_manifests", lambda *a: {})
    monkeypatch.setattr(checks, "run_policy", lambda *a: None)
    monkeypatch.setattr(checks, "plan_containment", lambda *a, **kw: None)

    async def no_hosts(self: Any, *args: Any) -> str:
        return "the test did not start a host"

    monkeypatch.setattr(checks._Suite, "run_variant", no_hosts)
    observed = []
    for network in (
        None,
        prepare_network({"api.example.org": ("127.0.0.1", 8443)}, ca),
    ):
        settings = checks.Settings(
            ("x",), frozenset(), {}, 1, tmp_path, network=network
        )
        suite = checks._Suite(
            {},
            cast(Any, SimpleNamespace(data_pool=lambda: None)),
            settings,
            ComponentReport(("x",)),
        )
        asyncio.run(suite.run())
        observed.append(suite.lock.digest)
    assert observed == [before, before]


def test_suite_refuses_invalid_pins_before_starting_hosts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.test_planning_network import keyed

    monkeypatch.setattr(checks, "plan_run", lambda *a, **kw: keyed())
    settings = checks.Settings(
        ("x",),
        frozenset(),
        {},
        1,
        tmp_path,
        network=NetworkTesting({"missing.test": ("127.0.0.1", 8443)}),
    )
    suite = checks._Suite(
        {},
        cast(Any, SimpleNamespace(data_pool=lambda: None)),
        settings,
        ComponentReport(("x",)),
    )
    with pytest.raises(Refused, match="conformance_unusable"):
        asyncio.run(suite.run())


def test_cli_reports_options_in_text_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import awere.component_conformance as conformance

    seen = {}

    def check(target: Path, **options: Any) -> ComponentReport:
        seen.update(options)
        return ComponentReport(("a",))

    monkeypatch.setattr(conformance, "check_scenario_file", check)
    target = tmp_path / "scenario.json"
    target.write_text("{}")
    options = [
        "component",
        "check",
        str(target),
        "--pin",
        "a.test=[::1]:8443",
        "--test-ca",
        str(tmp_path / "ca.pem"),
    ]
    assert main(options) == 0
    text = capsys.readouterr().out
    assert "a.test=[::1]:8443" in text and "ca.pem" in text
    assert seen["pins"] == {"a.test": ("::1", 8443)}
    assert main([*options, "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert "a.test" not in json.dumps(document)
    assert "ca.pem" not in json.dumps(document)


def test_test_options_are_not_run_options(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "spec.json", "--pin", "a.test=127.0.0.1:8443"]) == 64
    assert main(["run", "spec.json", "--test-ca", "ca.pem"]) == 64


@pytest.mark.parametrize("binding", ["malformed", "a.test=127.0.0.1:port"])
def test_cli_pin_usage_errors(binding: str, tmp_path: Path) -> None:
    assert main(["component", "check", str(tmp_path), "--pin", binding]) == 64


def test_cli_ca_refusal_is_engineering(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "scenario.json"
    # The CA is validated before the run is planned.
    path.write_text(
        json.dumps(
            {
                "format": "awere.conformance-scenario",
                "version": 1,
                "run_spec": "spec.json",
            }
        )
    )
    (tmp_path / "spec.json").write_text(
        json.dumps({"format": "awere.run-spec", "version": 1, "instances": {"x": {}}})
    )
    assert (
        main(
            [
                "component",
                "check",
                str(path),
                "--test-ca",
                str(tmp_path / "absent"),
                "--json",
            ]
        )
        == 2
    )
    refusal = json.loads(capsys.readouterr().out)["refusals"][0]
    assert (
        refusal["code"] == "conformance_unusable" and refusal["class"] == "engineering"
    )


def test_replay_with_no_exchanges_still_launches_the_routed_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from tests.unit.test_planning_network import keyed

    lock = keyed().lock
    assert lock is not None
    settings = checks.Settings(("x",), frozenset({"determinism"}), {}, 1, tmp_path)
    suite = checks._Suite({}, Mock(), settings, ComponentReport(("x",)))
    suite.lock, suite.manifests = lock, {}
    suite.policy = Mock(instances={"x": Mock(component=("c", "m"), watchdog={})})
    store = Mock(attempts=Mock(return_value=[]))
    monkeypatch.setattr(checks, "RunStore", Mock(return_value=store))
    monkeypatch.setattr(checks, "scripts", Mock(return_value={"x": Mock()}))
    monkeypatch.setattr(checks, "scheduler_spec", Mock())
    monkeypatch.setattr(suite, "pool", Mock())
    monkeypatch.setattr(suite, "exercised", Mock(return_value={}))
    network = Mock(shutdown=AsyncMock(), serves=Mock(return_value=True))
    factory = AsyncMock(return_value=network)
    monkeypatch.setattr(checks, "served_again", factory)

    async def replay(name, policy, launch, script, plain, varied, wanted, report, jobs):
        execution = suite.execution(plain, launch, script)
        assert execution.network is network
        network.launch.assert_called_once_with(launch)

    monkeypatch.setattr(suite, "subject_replays", replay)
    asyncio.run(suite.replays(Mock(root=tmp_path)))
    factory.assert_awaited_once()
    assert factory.await_args is not None
    assert factory.await_args.args[3] == []
    network.shutdown.assert_awaited_once()

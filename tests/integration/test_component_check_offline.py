"""Exercise the testing guide's credentialed HTTPS example at L2 (70a 4.8)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.records import NETWORK
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.cli.entry import main
from awere.image.store import Store
from awere.lock.network_checks import tls_available
from awere.network.confine import MINIMUM_ABI, landlock_abi
from tests.integration.test_sandbox_l2 import image as image  # noqa: PLC0414
from tests.integration.test_sandbox_l2 import (
    image_store as image_store,  # noqa: PLC0414
)
from tests.support.network_servers import Authority, Destination
from tests.support.packing import pack_sdk
from tests.support.releases import write_release
from tests.support.sandbox_image import needs_network_backend
from tests.support.sandbox_image import (
    network_backend as network_backend,  # noqa: PLC0414
)

pytestmark = [
    pytest.mark.integration,
    needs_network_backend,
    pytest.mark.skipif(
        landlock_abi() < MINIMUM_ABI, reason=f"needs Landlock ABI {MINIMUM_ABI}"
    ),
    pytest.mark.skipif(not tls_available(), reason="needs cryptography"),
]
FIXTURES = Path(__file__).resolve().parents[2] / "docs/_snippets/guides/offline"


def example(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("test_ca", "override"), [(True, False), (True, True), (False, False)]
)
def test_component_check_offline_https_example(
    tmp_path: Path,
    image: tuple[Store, str],
    network_backend: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    test_ca: bool,
    override: bool,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    # Run the guide's exact component and schema, with its schema import inlined for
    # the single-module test packer. The real authoring command exports schemas itself.
    component = example("fetcher.py").replace(
        "from offline.schemas import Config", example("schemas.py")
    )
    (source / "fetcher.py").write_text(component)
    packed = pack_sdk(source, tmp_path / "build/components/fetcher")
    manifest = json.loads((packed / "manifest.json").read_text())
    manifest["image"] = {"digest": image[1]}
    (packed / "manifest.json").write_text(json.dumps(manifest))
    schemas = write_release(
        tmp_path / "schemas",
        "example.offline",
        [
            {
                "format": "awere.schema",
                "format_version": 1,
                "id": "example.offline.config",
                "version": "1.0",
                "root": {"type": "Root"},
                "types": {"Root": {"type": "struct", "fields": {}}},
            }
        ],
    )
    document = json.loads(example("run-spec.json"))
    document["options"]["isolation"] = "L2"
    (tmp_path / "run-spec.json").write_text(json.dumps(document))
    scenario = tmp_path / "scenario.json"
    scenario.write_text(example("scenario.json"))
    ca = Authority(tmp_path)
    pem = tmp_path / "ca.pem"
    pem.write_text(ca.pem)
    received: list[str] = []

    def answer(seen: dict[str, object]) -> tuple[int, list[tuple[str, str]], bytes]:
        headers = dict(cast(list[list[str]], seen["headers"]))
        value = headers.get("authorization", "")
        assert seen["path"] == "/credential-value"
        if override:
            assert value == "Bearer chosen-offline-test-value"
        else:
            assert re.fullmatch(r"Bearer awere-synthetic-[0-9a-f]{32}", value)
        assert "sk-offline" not in value
        received.append(value)
        return 200, [("content-type", "application/json")], b'{"ok":true}'

    server = Destination(answer, tls=ca, names=("secure.test",))
    work = tmp_path / "work"
    options = [
        "component",
        "check",
        str(scenario),
        "--schemas",
        str(schemas),
        "--pin",
        f"secure.test=127.0.0.1:{server.port}",
        "--work",
        str(work),
        "--verbose",
    ]
    if test_ca:
        options += ["--test-ca", str(pem)]
    if override:
        monkeypatch.setenv("OFFLINE_TEST_CREDENTIAL", "chosen-offline-test-value")
        options += ["--credential", "api=OFFLINE_TEST_CREDENTIAL"]
    try:
        status = main(options)
    finally:
        server.close()
    output = capsys.readouterr()
    assert status == (0 if test_ca else 1), (output.out, output.err)
    if test_ca:
        assert len(received) == 2  # baseline and policy invariance, no replay calls
        assert received[0] == received[1]
        assert "policy_invariance" in output.out and "snapshot_round_trip" in output.out
        for value in received:
            assert value not in output.out and value not in output.err
    else:
        assert not received
        with RunStore(work / "runs/baseline" / STORE, read_only=True) as store:
            records: list[Any] = [
                r.payload
                for attempt, _ in store.attempts()
                for _, r in store.iterate(attempt, only={NETWORK})
            ]
        assert any(r.get("code") == "upstream_certificate" for r in records), records

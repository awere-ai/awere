"""Task identity at L2 on bubblewrap (spec S9 9.6.8, S7 7.12.5, S10 10.6.1
item 3): a coroutine component calls with `ctx.fetch` through a `real` route, its host
names the tasks of each call and the open tasks at a capture, and a
checkpoint inside an open task holds the task's exchanges in its restore list. A
restore with the servers stopped re-executes the task, which gets its first reply from
the list, its second from a `recorded` route, and commits what the original did. A task
whose request differs on re-execution refuses the restore (`task_diverged`).
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.netrecovery import NetworkChoice
from awere.attempt.records import CHECKPOINT_PUBLISHED, COMMIT, NETWORK
from awere.attempt.store import RunStore, cited_object_from
from awere.attempt.values import RunControlRefused
from awere.base.experiment_layout import STORE
from awere.base.refusal import Refused
from awere.image.store import Store
from awere.localrun.network import NetworkTesting
from awere.localrun.options import AttemptOptions
from awere.localrun.run import restore_local, run_local
from awere.lock.network_checks import tls_available
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.runs import open_run
from awere.storage.retention import owned_digests
from tests.integration.test_sandbox_l2 import (
    image as image,  # noqa: PLC0414 - the module's fixture, used here
)
from tests.integration.test_sandbox_l2 import (
    image_store as image_store,  # noqa: PLC0414
)
from tests.support.network_servers import Authority, Destination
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
TASKER = REPOSITORY / "tests" / "support" / "network_tasks"
IMAGE_LINE = 'IMAGE = "sha256:" + "0" * 64'
TEMPLATE = "http://plain.test/{step}?tick={n}{random}"
ROUTE = {
    "target": "real",
    "scheme": "http",
    "duration_source": {"kind": "declared", "duration": "1/2"},
    "timeout": "30",
    "limits": {"requests": "none", "bytes": "none"},
    "side_effects": False,
}


def package(base: Path, source: Path, module: str, digest: str) -> None:
    copied = base / "source"
    shutil.copytree(source, copied, ignore=shutil.ignore_patterns("__pycache__"))
    text = (copied / module).read_text()
    assert IMAGE_LINE in text
    (copied / module).write_text(text.replace(IMAGE_LINE, f'IMAGE = "{digest}"'))
    pack_sdk(copied, base / "packages" / "subject")


def spec(name: str, **options: Any) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"subject": {"path": "packages/subject"}},
        "instances": {
            "a": {
                "component": "subject",
                "config": {"name": name},
                "launch": {"launcher": "local"},
                "network": ["plain.test"],
            }
        },
        "network": {"routes": {"plain.test": ROUTE}},
        "options": {"isolation": "L2", "end": {"logical_end": "3"}, **options},
    }


@pytest.fixture
def server() -> Iterator[Destination]:
    made = Destination()
    yield made
    made.close()


def pins(server: Destination, tmp_path: Path) -> NetworkTesting:
    (tmp_path / "ca").mkdir(exist_ok=True)
    return NetworkTesting(
        {"plain.test": ("127.0.0.1", server.port)}, Authority(tmp_path / "ca").pem
    )


def journal(root: Path, attempt: int = 0) -> list[tuple[str, dict[str, Any]]]:
    with RunStore(root / STORE, read_only=True) as store:
        attempt_id = store.attempts()[attempt][0]
        return [
            (record.record_type, cast(dict[str, Any], record.payload))
            for _, record in store.iterate(attempt_id)
        ]


def replay_list(root: Path) -> dict[str, Any]:
    """The restore list of instance `a` in the run's first checkpoint."""
    with RunStore(root / STORE, read_only=True) as store:
        attempt_id = store.attempts()[0][0]
        (published,) = [
            p
            for _, r in store.iterate(attempt_id, only={CHECKPOINT_PUBLISHED})
            for p in [r.payload]
        ]
        document = cast(
            dict[str, Any],
            store.get_json(cited_object_from(published["checkpoint"])),
        )
        network = document["components"]["a"]["network"]
        assert network is not None
        return cast(dict[str, Any], store.get_json(cited_object_from(network)))


async def _restore(root: Path, resolver: Any, testing: NetworkTesting) -> Any:
    local = await restore_local(
        root,
        "cp-1-1",
        resolver,
        options=AttemptOptions(
            network_testing=testing,
            network_choice=NetworkChoice(sources={"plain.test": "recorded"}),
        ),
    )
    await local.drive()
    return await local.finish()


def test_an_open_task_is_restored_from_its_list_with_the_server_stopped(
    tmp_path: Path, image: tuple[Store, str], server: Destination
) -> None:
    package(tmp_path, TASKER, "tasker.py", image[1])
    root = tmp_path / "run"
    resolver = local_resolver(tmp_path)
    testing = pins(server, tmp_path)
    document = spec(TEMPLATE.replace("{random}", ""), checkpoints=["2"])
    result = run(
        run_local(
            document, resolver, root, options=AttemptOptions(network_testing=testing)
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    first = journal(root)
    commits = [p for kind, p in first if kind == COMMIT and p["instance"] == "a"]
    # The task of tick 1 starts at 1 and closes at 2 (S5 5.7.2: `task_steps`).
    assert [c["task_steps"] for c in commits] == [["1"], ["1"]]
    calls = [p for kind, p in first if kind == NETWORK and p["phase"] == "settled"]
    assert [(c["execution"], c["outcome"]) for c in calls] == [
        (commits[0]["execution"], "ok"),
        (commits[1]["execution"], "ok"),
    ]
    # The checkpoint at 2 is inside the task: its list holds the first exchange.
    listed = replay_list(root)
    (task,) = listed["tasks"]
    assert task["task"] == "1" and "unattributed" not in task
    (exchange,) = task["exchanges"]
    assert exchange["request"]["target"].endswith("/a?tick=1")
    assert exchange["source_execution"] == commits[0]["execution"]
    assert exchange["response"] == calls[0]["response"]

    server.close()
    restored = run(_restore(root, resolver, testing))
    assert restored.state == "succeeded", (restored.failures, restored.hold)
    # The run's evidence: the original's tick, then the restored attempt's.
    assert [e.record for e in restored.evidence] == [
        e.record for e in [*result.evidence, *result.evidence]
    ]
    again = journal(root, 1)
    records = [p for kind, p in again if kind == NETWORK]
    # The re-executed first request is served from the list (no execution, no
    # charge); the second from the `recorded` route, as the original got it.
    (commit,) = [p for kind, p in again if kind == COMMIT and p["instance"] == "a"]
    assert [
        (r["execution"], r["source_execution"], r["source_mode"], r["charge"])
        for r in records
    ] == [
        (None, commits[0]["execution"], "recorded", None),
        (commit["execution"], commits[1]["execution"], "recorded", {"duration": "1/2"}),
    ]
    assert [r["response"] for r in records] == [c["response"] for c in calls]
    for member in ("result_digest", "charge", "task_steps", "tau"):
        assert commit[member] == commits[1][member], member


def test_a_task_whose_request_differs_on_re_execution_refuses_the_restore(
    tmp_path: Path, image: tuple[Store, str], server: Destination
) -> None:
    package(tmp_path, TASKER, "tasker.py", image[1])
    root = tmp_path / "run"
    resolver = local_resolver(tmp_path)
    testing = pins(server, tmp_path)
    random = TEMPLATE.replace("{random}", "&r={random}")
    result = run(
        run_local(
            spec(random, checkpoints=["2"]),
            resolver,
            root,
            options=AttemptOptions(network_testing=testing),
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    restored = run(_restore(root, resolver, testing))
    assert restored.hold is not None, (restored.state, restored.failures)
    assert restored.hold.reason.code == "task_diverged"
    (denied,) = [p for kind, p in journal(root, 1) if kind == NETWORK and p.get("code")]
    assert (denied["outcome"], denied["code"], denied["execution"]) == (
        "denied",
        "task_diverged",
        None,
    )


def test_under_digest_recording_records_keep_body_digests_and_lists_their_bodies(
    tmp_path: Path, image: tuple[Store, str], server: Destination
) -> None:
    """S7 7.6.1 item 7: at `digest` a network record keeps the digests of its bodies,
    not their bytes, and no recorded route or recording is served from it; the
    restore list of a checkpoint is stored exactly, so a restore re-executes the open
    task from it."""
    package(tmp_path, TASKER, "tasker.py", image[1])
    root = tmp_path / "run"
    resolver = local_resolver(tmp_path)
    testing = pins(server, tmp_path)
    document = spec(
        TEMPLATE.replace("{random}", ""),
        checkpoints=["2"],
        recording={"messages": "digest"},
    )
    result = run(
        run_local(
            document, resolver, root, options=AttemptOptions(network_testing=testing)
        )
    )
    assert result.state == "succeeded", (result.failures, result.hold)
    calls = [
        p for kind, p in journal(root) if kind == NETWORK and p["phase"] == "settled"
    ]
    bodies = [c["response"]["body"] for c in calls]
    assert len(bodies) == 2 and all(set(b) == {"awere.digest"} for b in bodies)
    (task,) = replay_list(root)["tasks"]
    (exchange,) = task["exchanges"]
    listed = exchange["response"]["body"]
    assert listed["digest"] == bodies[0]["awere.digest"]
    with RunStore(root / STORE, read_only=True) as store:
        objects = store.storage.objects
        # The list's body is stored; the body of the exchange after it is not.
        assert objects.size(bodies[0]["awere.digest"]) == listed["size"]
        assert objects.size(bodies[1]["awere.digest"]) is None
        assert owned_digests(store.storage)  # the records own no missing object
    with open_run(root) as history, pytest.raises(Refused) as refused:
        from awere.runs.history import source_recording

        source_recording(history, "plain.test")
    assert refused.value.refusals[0].code == "source_not_recorded"
    with pytest.raises(RunControlRefused) as refused_restore:
        run(_restore(root, resolver, testing))  # `recorded`: from digests, refused
    assert refused_restore.value.refusals[0].code == "source_not_recorded"

    async def live() -> Any:
        local = await restore_local(
            root, "cp-1-1", resolver, options=AttemptOptions(network_testing=testing)
        )
        await local.drive()
        return await local.finish()

    restored = run(live())
    assert restored.state == "succeeded", (restored.failures, restored.hold)
    records = [p for kind, p in journal(root, 1) if kind == NETWORK]
    assert records[0]["execution"] is None  # served from the list, no execution
    assert records[0]["source_mode"] == "recorded"

"""Directed delivery through the run controller: records, exports, digests, restore."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.lockspec import scheduler_spec
from awere.attempt.records import (
    Record,
    decode_output,
    encode_output,
    result_difference,
    result_digest,
    written_version,
)
from awere.attempt.store import RunStore, thaw
from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import ProtocolViolation
from awere.export.construction import create_run_export
from awere.export.verification import inspect_run_export
from awere.protocol.framework import _check_outputs
from awere.schedule.model import Output, Result
from tests.support.run_fakes import fake_lock
from tests.support.run_runs import (
    pool_for,
    reference,
    start_scenario,
    stored_trajectory,
)
from tests.support.schedule_harness import spec_from_json, table_component
from tests.unit.test_directed_delivery import ADD, IDLE, LOCK, timed, to
from tests.unit.test_run_restore import _restore, _run_with_checkpoint
from tests.unit.test_sched_properties import Scenario


def scenario(world: dict[str, object], sender: dict[str, object] = IDLE) -> Scenario:
    behaviours = {"W": world, "S": sender, "R": IDLE}
    return Scenario(
        spec_from_json(LOCK),
        lambda: {name: table_component(b) for name, b in behaviours.items()},
        {"t": lambda added: table_component(IDLE)},
        {},
    )


DIRECTED = scenario(
    timed((1, [ADD]), (4, [to("t-1", "one"), to("R", "two")]), (5, [])),
)


def journal(root: Path) -> list[tuple[str, int, dict[str, Any]]]:
    found: list[tuple[str, int, dict[str, Any]]] = []
    with RunStore(root, read_only=True) as store:
        for stream in store.storage.journal.list_streams():
            for record in store.storage.journal.read(stream.stream_id):
                found.append(
                    (
                        record.record_type,
                        record.record_version,
                        cast(dict[str, Any], thaw(record.payload)),
                    )
                )
    return found


def run(root: Path, data: Scenario, **options: Any) -> None:
    async def main() -> None:
        controller = await start_scenario(root, data, pool_for(data), **options)
        await controller.run()
        controller.store.close()

    asyncio.run(main())


def outputs(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return payload["result"]["outputs"]


def test_a_committed_record_writes_the_receiver_or_null(
    tmp_path: Path,
) -> None:
    root = tmp_path / "run"
    run(root, DIRECTED)
    commits = [line for line in journal(root) if line[0] == "run.committed"]
    assert {version for _, version, _ in commits} == {1}
    receivers = {
        output["receiver"] for _, _, payload in commits for output in outputs(payload)
    }
    assert None in receivers and receivers - {None}
    assert stored_trajectory(root) == reference(DIRECTED)
    export = tmp_path / "R.awere-run"
    create_run_export(root, export)
    assert inspect_run_export(export).content_root


def _add(members: dict[str, str]) -> dict[str, Any]:
    """The `ADD` request with more or other members."""
    return {"port": "pop", "value": {**cast(dict[str, Any], ADD["value"]), **members}}


REFERENCED = scenario(
    timed(
        (1, [_add({"reference": "mine"})]),
        (2, [_add({"name": "b"})]),
        (3, [{"port": "obs", "value": {"reference": "plain"}}]),
        (5, []),
    ),
)


@pytest.mark.parametrize("recording", ["full", "digest"])
def test_dynamic_instance_requests_with_and_without_references_use_the_same_form(
    tmp_path: Path, recording: str
) -> None:
    root = tmp_path / "run"
    run(root, REFERENCED, recording=recording)
    commits = [line for line in journal(root) if line[0] == "run.committed"]
    seen = {
        (output["port"], version)
        for _, version, payload in commits
        for output in outputs(payload)
    }
    assert seen == {("pop", 1), ("obs", 1)}
    assert {
        "reference" in output["value"]
        for _, _, payload in commits
        for output in outputs(payload)
        if output["port"] == "pop"
    } == {False, True}
    if recording == "full":
        assert stored_trajectory(root) == reference(REFERENCED)
    export = tmp_path / "R.awere-run"
    create_run_export(root, export)
    assert inspect_run_export(export).content_root


def test_each_result_record_type_writes_one_version() -> None:
    for kind in ("run.committed", "run.rejected"):
        for receiver in (None, "r"):
            payload = {
                "result": {"outputs": [{"port": "p", "value": 1, "receiver": receiver}]}
            }
            assert written_version(Record(kind, payload)) == 1


def test_digest_recording_keeps_the_receiver_in_clear(tmp_path: Path) -> None:
    root = tmp_path / "run"
    run(root, DIRECTED, recording="digest")
    directed = [
        output
        for kind, _, payload in journal(root)
        if kind == "run.committed"
        for output in outputs(payload)
        if output["receiver"] is not None
    ]
    assert [o["receiver"] for o in directed] == ["t-1", "R"]
    assert all("value_digest" in o and "value" not in o for o in directed)
    assert decode_output(encode_output(Output("p", 1, receiver="r"))).receiver == "r"


def test_a_changed_receiver_is_a_divergence() -> None:
    first = Result(t_end=1, outputs=(Output("p", 1, receiver="a"),))
    second = Result(t_end=1, outputs=(Output("p", 1, receiver="b"),))
    assert result_digest(first) != result_digest(second)
    assert result_difference(first, second) == "outputs"


def test_a_refused_receiver_is_journaled_in_a_rejected_record(tmp_path: Path) -> None:
    root = tmp_path / "run"
    data = scenario(timed((1, [to("nobody")])))
    run(root, data, preset="unattended")
    (rejected,) = [line for line in journal(root) if line[0] == "run.rejected"]
    assert rejected[1] == 1
    assert outputs(rejected[2])[0]["receiver"] == "nobody"
    assert "output_receiver_unknown" in str(rejected[2])
    assert not any(
        outputs(payload)
        for kind, _, payload in journal(root)
        if kind == "run.committed"
    )


@pytest.mark.parametrize("steps", [2, 6, 12, 24])
def test_a_restored_run_continues_with_its_directed_outputs(
    tmp_path: Path, steps: int
) -> None:
    data = scenario(
        timed((1, [ADD]), (4, [to("t-1", "one")]), (9, [to("t-1", "two")])),
        timed((5, [to("t-1", "ahead"), to("t-2", "lost")])),
    )
    root = tmp_path / "run"
    names = {decl.name for decl in data.spec.instances} | {"template-t"}
    name = _run_with_checkpoint(root, data, snapshot=names, steps=steps, stop=True)
    planned = replace(data, spec=scheduler_spec(fake_lock(data.spec)))
    assert _restore(root, planned, name, snapshot=names).attempt_id == "R:attempt-2"
    assert stored_trajectory(root) == reference(data)


@pytest.mark.parametrize(
    ("role", "allowed"),
    [("data", True), ("control", True), ("request", False), ("reply", False)],
)
def test_the_connection_refuses_a_receiver_on_a_port_that_is_not_plain(
    role: wire.PortRole, allowed: bool
) -> None:
    declarations = wire.Declarations(
        ports=(
            wire.PortDeclaration(
                direction="out",
                name="p",
                role=role,
                schema=wire.SchemaReference(id="s", version="1.0"),
            ),
        ),
        retry="none",
    )
    limits = wire.FrameworkLimits(
        chunk_size=1 << 16,
        evidence_window=1,
        frame_limit=1 << 20,
        max_digests=1,
        max_requests=4,
        max_timers=4,
    )
    output = wire.Output(port="p", value=1, receiver="r")
    if allowed:
        _check_outputs((output,), declarations, limits)
    else:
        with pytest.raises(ProtocolViolation) as caught:
            _check_outputs((output,), declarations, limits)
        assert caught.value.code == "output_receiver_not_allowed"

"""The public run layer `awere.runs` over real hosts from the shipped examples.

Plan, run, control, restore, derive from a store, a checkpoint file and an
archive, read back with `open_run`, `inspect`, `export` and `gc`.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest

from awere import runs as runs
from awere.attempt.changes import Settings
from awere.attempt.store import DEBUG_MODE_TAG, RunStore
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.localrun.component_pool import ComponentPool
from awere.package.inspection import package_digest
from awere.schedule.records import EndRecord
from examples.__main__ import packed_example, run_example, spec_path
from tests.support.packing import change_bundle
from tests.support.releases import pool_from_releases

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
"""Allow time for synchronous store commits when other runs are writing to disk."""


def example() -> Path:
    return packed_example("simultaneous")


def package(name: str) -> Path:
    return example() / "build" / "components" / f"simultaneous-{name}"


def key(value: str = "5e" * 32) -> str:
    return value


def document(checkpoints: tuple[str, ...] = ("1", "2")) -> dict[str, Any]:
    found = json.loads((example() / "run-spec.json").read_text(encoding="utf-8"))
    found["options"]["checkpoints"] = list(checkpoints)
    del found["options"]["seed"]  # the tests choose the seed
    return found


def execute[T](coroutine: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coroutine)


async def complete(live: runs.Run) -> runs.RunResult:
    await live.drive()
    return await live.finish()


def trajectory(result: Any) -> Any:
    return json.loads(result.trajectory_json())


class Fixture:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.pool = root / "components"
        pool_from_releases(root / "schemas", [example() / "build"])
        self.result = runs.run(
            runs.read_spec(document()),
            root / "first",
            pool=self.pool,
            base=example(),
            run_id="run",
            seed=1,
        )
        self.first = root / "first"
        with runs.open_run(self.first) as history:
            self.checkpoints = [c.name for c in history.checkpoints()]


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Fixture:
    return Fixture(tmp_path_factory.mktemp("runs-api"))


# Spec and planning ---------------------------------------------------------------------


def test_the_spec_is_read_strictly_and_errors_carry_a_pointer() -> None:
    spec = runs.read_spec(example() / "run-spec.json")
    assert set(spec.instances) == {"fast", "slow", "world"}
    assert runs.read_spec(document()).instances.keys() == spec.instances.keys()
    broken = document()
    broken["instances"]["fast"]["component"] = "nobody"
    with pytest.raises(Refused) as raised:
        runs.read_spec(broken)
    refusal = raised.value.refusal
    assert refusal.pointer == "/instances/fast/component"
    assert refusal.refusal_class is RefusalClass.VALIDITY
    assert refusal.stopped and refusal.why and refusal.fix
    assert "/instances/fast/component" in refusal.stopped
    with pytest.raises(Refused, match="no-such-file"):
        runs.read_spec(example() / "no-such-file.json")


def test_planning_is_a_lock_and_notices(base: Fixture) -> None:
    planned = runs.plan(runs.read_spec(document()), base.pool, base=example(), seed=3)
    assert planned.lock.digest.startswith("sha256:")
    assert planned.notices == () and planned.engineering == runs.Engineering()
    again = runs.plan(example() / "run-spec.json", base.pool, base=example())
    assert again.lock.same_instant_order.seed == 1


def test_a_planning_refusal_says_what_why_and_the_fix(base: Fixture) -> None:
    broken = document()
    broken["connections"][0]["to"] = "fast.no_such_port"
    with pytest.raises(Refused) as raised:
        runs.plan(broken, base.pool, base=example())
    refusal = raised.value.refusals[0]
    assert refusal.stopped and refusal.why and refusal.fix
    assert refusal.refusal_class in RefusalClass
    assert raised.value.refusal is refusal


def test_components_by_digest_are_found_in_the_pool(
    base: Fixture, tmp_path: Path
) -> None:
    digests = {name: package_digest(package(name)) for name in ("agent", "world")}
    spec = document()
    spec["components"] = {name: {"digest": digest} for name, digest in digests.items()}
    with pytest.raises(Refused) as missing:
        runs.plan(spec, tmp_path / "empty-pool", base=example())
    assert "digest" in missing.value.refusal.why or missing.value.refusals
    pool = ComponentPool(tmp_path / "pool")
    pool_from_releases(tmp_path / "schemas", [example() / "build"])
    for name in ("agent", "world"):
        assert pool.place(package(name))[0] == digests[name]
    planned = runs.plan(spec, pool.directory, seed=3)
    by_path = runs.plan(document(), base.pool, base=example(), seed=3)
    assert planned.lock.digest == by_path.lock.digest


# Running and reading back --------------------------------------------------------------------


def test_a_run_matches_the_example_runner(base: Fixture, tmp_path: Path) -> None:
    assert base.result.state == "succeeded" and base.result.hold is None
    plain = run_example("simultaneous", tmp_path / "plain")
    # The checkpoints in the spec change the lock, not the trajectory.
    assert plain.outputs == trajectory(base.result)["outputs"]
    assert base.checkpoints == ["cp-1-1", "cp-1-2"]


def test_the_history_of_a_store_equals_the_result(base: Fixture) -> None:
    with runs.open_run(base.first) as history:
        assert history.kind == "run_directory" and history.run_id == "run"
        assert history.tags == (DEBUG_MODE_TAG,) and history.origin is None
        assert json.loads(
            json.dumps(history.trajectory().to_json(), sort_keys=True)
        ) == json.loads(json.dumps(base.result.trajectory.to_json(), sort_keys=True))
        assert history.end() == base.result.end
        assert history.evidence() == base.result.evidence
        (attempt,) = history.attempts()
        assert attempt.state == "succeeded" and attempt.start == {"kind": "fresh"}
        assert isinstance(attempt.end, EndRecord) and attempt.hold is None
        assert base.result.end is not None
        assert attempt.end.condition == base.result.end.condition
        records = history.records(attempt)
        assert records[0][1].record_type == "run.attempt_started"
        assert history.records(attempt.id, start=3)[0][0] == 3
        assert history.lock().digest == base.result.lock.digest
        assert [c.name for c in history.checkpoints()] == base.checkpoints


def test_a_checkpoint_view_gives_the_state_and_the_snapshots(base: Fixture) -> None:
    with runs.open_run(base.first) as history:
        view = history.checkpoint(base.checkpoints[0])
        by_digest = history.checkpoint(view.info.content_digest)
        assert by_digest.info == view.info
        assert view.lock_digest == history.lock().digest
        assert set(view.components) == {"fast", "slow", "world"}
        assert "components" in view.state
        snapshots = view.snapshots()
        assert set(snapshots) == {"fast", "slow", "world"}
        for entries in snapshots.values():
            assert entries and all(
                e.kind in ("json", "binary") and e.id.startswith("sha256:")
                for e in entries.values()
            )
        assert view.snapshot("fast").keys() == snapshots["fast"].keys()
        with pytest.raises(Refused) as unknown:
            view.snapshot("nobody")
        assert unknown.value.refusal.code == "instance_unknown"
        with pytest.raises(Refused) as absent:
            history.checkpoint("cp-9-9")
        assert absent.value.refusal.code == "checkpoint_unknown"


def test_inspect_summarizes_a_store(base: Fixture) -> None:
    summary = runs.inspect(base.first)
    assert summary.kind == "run_directory" and summary.run_id == "run"
    assert summary.state == "succeeded" and summary.end is not None
    assert summary.holds == () and summary.origin is None
    assert [c.name for c in summary.checkpoints] == base.checkpoints
    assert runs.inspect(base.first / "store").lock_digest == summary.lock_digest


def test_opening_something_else_is_refused(base: Fixture, tmp_path: Path) -> None:
    for path, code in (
        (tmp_path / "nothing", "path_not_found"),
        (tmp_path, "run_invalid"),
    ):
        with pytest.raises(Refused) as raised:
            runs.open_run(path)
        assert raised.value.refusal.code == code
    junk = tmp_path / "junk.zip"
    junk.write_bytes(b"not a zip")
    with pytest.raises(Refused) as raised:
        runs.inspect(junk)
    assert raised.value.refusal.code == "file_unknown"


# Control ------------------------------------------------------------------------------


def test_a_live_run_is_paused_checkpointed_and_resumed(
    base: Fixture, tmp_path: Path
) -> None:
    async def scenario() -> runs.RunResult:
        live = await runs.start(
            runs.read_spec(document(())),
            tmp_path / "live",
            pool=base.pool,
            base=example(),
            seed=3,
        )
        assert live.run_id == "live" and live.status().state == "running"
        live.pause()
        assert live.status().state == "paused"
        driving = asyncio.create_task(live.drive())
        await asyncio.sleep(0.3)
        info = await live.checkpoint()
        assert info.kind == "on_demand" and info.sequence > 0
        await live.resume()
        assert await driving is None and live.end_state == "succeeded"
        with pytest.raises(Refused) as ended:
            await live.checkpoint()
        assert ended.value.refusal.code == "attempt_ended"
        return await live.finish()

    result = execute(scenario())
    assert result.state == "succeeded"
    with runs.open_run(tmp_path / "live") as history:
        assert [c.name for c in history.checkpoints()] == ["cp-1-1"]


def test_stop_ends_the_attempt_without_a_checkpoint(
    base: Fixture, tmp_path: Path
) -> None:
    async def scenario() -> runs.RunResult:
        live = await runs.start(
            runs.read_spec(document(())),
            tmp_path / "stopped",
            pool=base.pool,
            base=example(),
            seed=3,
        )
        live.pause()
        live.stop()
        await live.drive()
        return await live.finish()

    assert execute(scenario()).state == "stopped"
    assert runs.inspect(tmp_path / "stopped").state == "stopped"


def test_a_run_that_outlasts_its_timeout_is_stopped(
    base: Fixture, tmp_path: Path
) -> None:
    with pytest.raises(TimeoutError):
        runs.run(
            runs.read_spec(document(())),
            tmp_path / "slow",
            pool=base.pool,
            base=example(),
            seed=3,
            timeout=0.001,
        )
    assert runs.inspect(tmp_path / "slow").state in {"stopped", "succeeded"}
    assert runs.gc(tmp_path / "slow").deleted is False  # the store was released


def test_a_directory_holds_one_run(base: Fixture) -> None:
    with pytest.raises(Refused) as raised:
        execute(
            runs.start(
                runs.read_spec(document()), base.first, pool=base.pool, base=example()
            )
        )
    assert raised.value.refusal.code == "run_exists"


# Restore and derive --------------------------------------------------------------------------


def test_restore_starts_a_new_attempt_from_a_checkpoint(
    base: Fixture, tmp_path: Path
) -> None:
    root = tmp_path / "restored"
    shutil.copytree(base.first, root)

    async def scenario() -> runs.RunResult:
        return await complete(
            await runs.restore(root, checkpoint=base.checkpoints[0], pool=base.pool)
        )

    result = execute(scenario())
    assert result.state == "succeeded"
    assert trajectory(result) == trajectory(base.result)
    summary = runs.inspect(root)
    assert [a.start["kind"] for a in summary.attempts] == ["fresh", "restored"]
    assert summary.attempts[1].start["name"] == base.checkpoints[0]

    async def refused() -> None:
        await runs.restore(root, checkpoint="cp-9-9", pool=base.pool)

    with pytest.raises(Refused) as unknown:
        execute(refused())
    assert unknown.value.refusal.code == "checkpoint_unknown"


def test_restore_with_a_rebind_to_another_version(
    base: Fixture, tmp_path: Path
) -> None:
    root = tmp_path / "rebound"
    shutil.copytree(base.first, root)
    packages = tmp_path / "packages"
    shutil.copytree(package("agent"), packages / "agent-v2")
    change_bundle(packages / "agent-v2", {"NOTES.txt": "a new version"})
    by_path = runs.Rebind("fast", packages / "agent-v2")
    by_digest = runs.Rebind("fast", package_digest(packages / "agent-v2"))

    async def scenario() -> runs.RunResult:
        live = await runs.restore(
            root,
            checkpoint=base.checkpoints[0],
            pool=base.pool,
            changes=[by_path],
        )
        return await complete(live)

    assert execute(scenario()).state == "succeeded"
    assert runs.inspect(root).tags == (DEBUG_MODE_TAG, "patched")
    # A digest names the component as a path does, once the path put it in the pool.
    again = tmp_path / "rebound-by-digest"
    shutil.copytree(base.first, again)

    async def with_digest() -> runs.RunResult:
        return await complete(
            await runs.restore(
                again,
                checkpoint=base.checkpoints[0],
                pool=base.pool,
                changes=[by_digest],
            )
        )

    assert execute(with_digest()).state == "succeeded"
    assert runs.inspect(again).tags == (DEBUG_MODE_TAG, "patched")
    unknown = execute_refusal(
        runs.restore(
            again,
            checkpoint=base.checkpoints[0],
            pool=base.pool,
            changes=[runs.Rebind("nobody", packages / "agent-v2")],
        )
    )
    assert unknown.code == "instance_unknown"
    missing = execute_refusal(
        runs.restore(
            again,
            checkpoint=base.checkpoints[0],
            pool=base.pool,
            changes=[runs.Rebind("fast", "sha256:" + "0" * 64)],
        )
    )
    assert missing.code == "component_not_found" and "awere install" in missing.fix


def test_restore_refuses_when_a_package_is_missing(
    base: Fixture, tmp_path: Path
) -> None:
    root = tmp_path / "lost"
    shutil.copytree(base.first, root)

    async def scenario() -> None:
        await runs.restore(
            root,
            checkpoint=base.checkpoints[0],
            pool=tmp_path / "empty",
        )

    with pytest.raises(Refused) as raised:
        execute(scenario())
    assert raised.value.refusal.code == "component_not_found"
    assert "awere install" in raised.value.refusal.fix


def test_derive_from_a_store(base: Fixture, tmp_path: Path) -> None:
    async def scenario() -> runs.RunResult:
        return await complete(
            await runs.derive(
                base.first,
                tmp_path / "derived",
                checkpoint=base.checkpoints[1],
                pool=base.pool,
            )
        )

    result = execute(scenario())
    assert result.state == "succeeded"
    assert_continues_the_first_run(result, base)
    summary = runs.inspect(tmp_path / "derived")
    # The run id defaults to the directory's name, as for start.
    assert summary.run_id == "derived" and summary.tags == (
        DEBUG_MODE_TAG,
        "derived",
    )
    assert summary.origin is not None
    assert summary.origin.source_run_id == "run"
    assert summary.origin.source_export_root is None
    assert (
        summary.origin.source_checkpoint
        == runs.inspect(base.first).checkpoints[1].content_digest
    )
    assert summary.attempts[0].start["kind"] == "derived"
    # The checkpoint the run starts from is listed first, and opens.
    (start,) = [c for c in summary.checkpoints if c.kind == "derived_start"]
    assert summary.checkpoints[0] == start
    assert (start.name, start.attempt, start.sequence) == (
        "start",
        "derived:attempt-1",
        0,
    )
    assert summary.origin.start_checkpoint == runs.CheckpointRef(
        start.content_digest, "start"
    )
    with runs.open_run(tmp_path / "derived") as derived_history:
        view = derived_history.checkpoint(start.content_digest)
        assert view.info == start and "components" in view.state
        assert derived_history.checkpoint(start.name).info == start

    async def reused() -> None:
        await runs.derive(
            base.first,
            tmp_path / "again",
            checkpoint=base.checkpoints[1],
            pool=base.pool,
            run_id="run",
        )

    with pytest.raises(Refused) as raised:
        execute(reused())
    assert raised.value.refusal.code == "run_id_reused"


def test_the_lineage_of_a_two_level_derive_chain(base: Fixture, tmp_path: Path) -> None:
    """`lineage` walks the origin chain through the sources `locate` finds; the
    lineage trajectory joins each source's prefix up to the checkpoint derived from."""

    async def derive(source: Path, checkpoint: str, name: str) -> None:
        live = await runs.derive(
            source, tmp_path / name, checkpoint=checkpoint, pool=base.pool
        )
        await complete(live)

    execute(derive(base.first, base.checkpoints[0], "d1"))
    with runs.open_run(tmp_path / "d1") as d1:
        (published,) = [c for c in d1.checkpoints() if c.kind != "derived_start"]
    execute(derive(tmp_path / "d1", published.name, "d2"))
    found: dict[str, list[Path]] = {"d1": [tmp_path / "d1"]}

    def locate(run_id: str, checkpoint: str) -> list[Path]:
        return found.get(run_id, [])

    with runs.open_run(tmp_path / "d2") as d2:
        # Without `locate` the chain stops at level 1: its source is not found.
        (partial,) = d2.lineage()
        assert partial.origin == d2.origin and partial.source is None
        with pytest.raises(Refused) as raised:
            d2.lineage_trajectory()
        assert raised.value.refusal.code == "source_not_found"
        # Only d1 is located: the chain ends where the source is not found.
        first, second = d2.lineage(locate=locate)
        assert (first.origin.source_run_id, first.source) == ("d1", tmp_path / "d1")
        assert first.origin.source_checkpoint == published.content_digest
        assert first.origin.change_set == () and first.origin == d2.origin
        assert (second.origin.source_run_id, second.source) == ("run", None)
        with pytest.raises(Refused) as raised:
            d2.lineage_trajectory(locate=locate)
        assert raised.value.refusal.code == "source_not_found"
        # A run directory, or an archive of the run, is found, the first candidate
        # that holds the run and the checkpoint.
        found["run"] = [tmp_path / "nowhere", base.first]
        assert d2.lineage(locate=locate)[1].source == base.first
        assert (
            d2.lineage_trajectory(locate=locate).to_json()
            == base.result.trajectory.to_json()
        )
        assert (
            d2.trajectory_digest(lineage=True, locate=locate)
            == base.result.trajectory.digest()
        )
        runs.export(base.first, tmp_path / "base.awere-run")
        found["run"] = [tmp_path / "base.awere-run"]
        assert d2.lineage(locate=locate)[1].source == tmp_path / "base.awere-run"
        assert (
            d2.lineage_trajectory(locate=locate).to_json()
            == base.result.trajectory.to_json()
        )
        assert (
            d2.trajectory_digest(lineage=True, locate=locate)
            == base.result.trajectory.digest()
        )
        assert d2.trajectory_digest() == d2.trajectory().digest()
        # A derived run's own trajectory starts at its start checkpoint.
        assert d2.trajectory().to_json() != base.result.trajectory.to_json()
    with runs.open_run(base.first) as history:
        assert history.lineage() == ()
        assert history.lineage_trajectory() == history.trajectory()


def test_arguments_that_would_be_ignored_are_refused(
    base: Fixture, tmp_path: Path
) -> None:
    """O low L2: no silent `key` for a store, no ignored seed."""
    raised = pytest.raises(
        Refused,
        lambda: execute(
            runs.derive(
                base.first,
                tmp_path / "derived",
                checkpoint=base.checkpoints[1],
                pool=base.pool,
                key=key(),
            )
        ),
    )
    assert raised.value.refusal.code == "key_ignored"
    assert not (tmp_path / "derived").exists()
    seeded = document()
    seeded["options"]["seed"] = 5
    raised = pytest.raises(
        Refused,
        lambda: runs.plan(runs.read_spec(seeded), base.pool, base=example(), seed=3),
    )
    assert raised.value.refusal.code == "seed_ignored"


def test_derive_needs_a_checkpoint_of_a_store(base: Fixture, tmp_path: Path) -> None:
    with pytest.raises(Refused) as raised:
        execute(runs.derive(base.first, tmp_path / "x", pool=base.pool))
    assert raised.value.refusal.code == "checkpoint_required"


def test_a_checkpoint_file_from_a_store_derives_a_run(
    base: Fixture, tmp_path: Path
) -> None:
    out = tmp_path / "one.awere-ckpt"
    exported = runs.export(base.first, out, checkpoint=base.checkpoints[0])
    assert exported.kind == "checkpoint_file" and exported.checkpoint == "cp-1-1"
    summary = runs.inspect(out)
    assert summary.kind == "checkpoint_file" and summary.run_id == "run"
    assert [c.name for c in summary.checkpoints] == ["cp-1-1"]
    assert summary.source_export_root is None

    async def scenario() -> runs.RunResult:
        return await complete(
            await runs.derive(out, tmp_path / "from-file", pool=base.pool)
        )

    from_file = execute(scenario())
    assert from_file.state == "succeeded"
    assert_continues_the_first_run(from_file, base)
    wrong = execute_refusal(
        runs.derive(out, tmp_path / "x", checkpoint="cp-9-9", pool=base.pool)
    )
    assert wrong.code == "checkpoint_unknown"
    # A checkpoint file opens as a run with one checkpoint and no history:
    # its view gives the same snapshot digests as the store's.
    with runs.open_run(out) as history, runs.open_run(base.first) as store:
        assert history.kind == "checkpoint_file" and history.attempts() == []
        assert history.checkpoints() == [summary.checkpoints[0]]
        view = history.checkpoint("cp-1-1")
        expected = store.checkpoint("cp-1-1")
        assert view.state == expected.state
        assert {k: c.snapshot_digest for k, c in view.components.items()} == {
            k: c.snapshot_digest for k, c in expected.components.items()
        }
        assert history.lock().digest == expected.lock_digest
        with pytest.raises(Refused) as raised:
            history.trajectory()
        assert raised.value.refusal.code == "history_unavailable"


def assert_continues_the_first_run(result: runs.RunResult, base: Fixture) -> None:
    """A derived run reproduces the first run after the checkpoint it starts from."""
    derived = trajectory(result)["outputs"]
    original = trajectory(base.result)["outputs"]
    assert derived and original[-len(derived) :] == derived
    assert result.end is not None and base.result.end is not None
    assert result.end.to_json() == base.result.end.to_json()


def execute_refusal(coroutine: Coroutine[Any, Any, object]) -> Refusal:
    with pytest.raises(Refused) as raised:
        execute(coroutine)
    return raised.value.refusal


# Archives ---------------------------------------------------------------------------------


def test_an_archive_reads_like_a_store(base: Fixture, tmp_path: Path) -> None:
    archive = tmp_path / "all.awere-run"
    exported = runs.export(base.first, archive)
    assert exported.kind == "run_export" and exported.runs == ("run",)
    with runs.open_run(archive) as history:
        assert history.kind == "run_export" and history.run_id == "run"
        assert history.content_root == exported.content_root
        assert history.trajectory().to_json() == base.result.trajectory.to_json()
        assert history.evidence() == base.result.evidence
        assert [c.name for c in history.checkpoints()] == base.checkpoints
        view = history.checkpoint(base.checkpoints[0])
        with runs.open_run(base.first) as store_history:
            expected = store_history.checkpoint(base.checkpoints[0])
        assert view.state == expected.state
        assert {k: v.keys() for k, v in view.snapshots().items()} == {
            k: v.keys() for k, v in expected.snapshots().items()
        }
    summary = runs.inspect(archive)
    assert summary.kind == "run_export" and summary.run_id == "run"
    assert summary.content_root == exported.content_root
    assert summary.source_export_root is None
    assert summary.state == "succeeded"


def test_an_unknown_checkpoint_is_refused_on_export(
    base: Fixture, tmp_path: Path
) -> None:
    with pytest.raises(Refused) as unknown:
        runs.export(base.first, tmp_path / "y.awere-ckpt", checkpoint="cp-7-7")
    assert unknown.value.refusal.code == "checkpoint_unknown"


def test_derive_from_an_archive_records_the_archive(
    base: Fixture, tmp_path: Path
) -> None:
    # A second run of the same lock, under another id, in its own run export.
    async def second() -> None:
        live = await runs.derive(
            base.first,
            tmp_path / "r2",
            checkpoint=base.checkpoints[0],
            pool=base.pool,
            run_id="r2",
        )
        await complete(live)

    execute(second())
    both = tmp_path / "r2.awere-run"
    together = runs.export(tmp_path / "r2", both)
    assert together.runs == ("r2",)
    with runs.open_run(both, run_id="r2") as second_run:
        first, *_ = second_run.checkpoints()
        assert first.kind == "derived_start"
        assert second_run.checkpoint(first.content_digest).info == first
    with pytest.raises(Refused) as other:
        runs.open_run(both, run_id="run")
    assert other.value.refusal.code == "run_unknown"
    # A derive takes its source from the export of that one run.
    archive = tmp_path / "one.awere-run"
    exported = runs.export(base.first, archive)

    async def scenario() -> runs.RunResult:
        return await complete(
            await runs.derive(
                archive,
                tmp_path / "from-archive",
                checkpoint=base.checkpoints[0],
                pool=base.pool,
                run_id="from-archive",
            )
        )

    result = execute(scenario())
    assert result.state == "succeeded"
    assert_continues_the_first_run(result, base)
    origin = runs.inspect(tmp_path / "from-archive").origin
    assert origin is not None
    assert origin.source_export_root == exported.content_root
    assert origin.source_run_id == "run"


def test_a_checkpoint_file_from_an_archive_records_the_archive(
    base: Fixture, tmp_path: Path
) -> None:
    archive = tmp_path / "all.awere-run"
    exported = runs.export(base.first, archive)
    out = tmp_path / "from-archive.awere-ckpt"
    taken = runs.export(archive, out, checkpoint=base.checkpoints[1])
    assert taken.kind == "checkpoint_file" and taken.runs == ("run",)
    summary = runs.inspect(out)
    assert summary.source_export_root == exported.content_root
    assert summary.content_root == taken.content_root
    assert summary.checkpoints[0].content_digest == (
        runs.inspect(base.first).checkpoints[1].content_digest
    )

    async def scenario() -> runs.RunResult:
        return await complete(
            await runs.derive(out, tmp_path / "from-file", pool=base.pool)
        )

    result = execute(scenario())
    assert result.state == "succeeded"
    assert_continues_the_first_run(result, base)
    origin = runs.inspect(tmp_path / "from-file").origin
    assert origin is not None
    assert origin.source_export_root == exported.content_root
    with pytest.raises(Refused) as again:
        runs.export(out, tmp_path / "third.awere-ckpt", checkpoint="cp-1-1")
    assert again.value.refusal.code == "checkpoint_file_already_exported"


def test_a_derived_start_exported_from_its_store_cites_no_archive(
    base: Fixture, tmp_path: Path
) -> None:
    """The derived run's `start` is in no archive, so a checkpoint file of
    it taken from the store cites none; the origin still names the source archive."""
    archive = tmp_path / "all.awere-run"
    exported = runs.export(base.first, archive)

    async def scenario() -> runs.RunResult:
        return await complete(
            await runs.derive(
                archive,
                tmp_path / "derived",
                checkpoint=base.checkpoints[0],
                pool=base.pool,
                run_id="derived",
            )
        )

    assert execute(scenario()).state == "succeeded"
    out = tmp_path / "start.awere-ckpt"
    runs.export(tmp_path / "derived", out, checkpoint="start")
    summary = runs.inspect(out)
    assert summary.source_export_root is None
    assert summary.origin is not None
    assert summary.origin.source_export_root == exported.content_root


def test_an_encrypted_archive_needs_its_key(base: Fixture, tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    archive = tmp_path / "sealed.awere-run"
    exported = runs.export(base.first, archive, key=key())
    assert exported.kind == "run_export"
    with pytest.raises(Refused) as locked:
        runs.open_run(archive)
    assert locked.value.refusal.code == "run_export_unreadable"
    assert "key" in locked.value.refusal.fix
    with pytest.raises(Refused):
        runs.open_run(archive, key=key("a7" * 32))
    with runs.open_run(archive, key=key()) as history:
        assert history.trajectory().to_json() == base.result.trajectory.to_json()
    sealed_file = tmp_path / "sealed.awere-ckpt"
    runs.export(
        archive,
        sealed_file,
        checkpoint=base.checkpoints[0],
        key=key(),
        source_key=key(),
    )
    assert runs.inspect(sealed_file, key=key()).kind == "checkpoint_file"
    locked_file = execute_refusal(
        runs.derive(sealed_file, tmp_path / "x", pool=base.pool)
    )
    assert locked_file.code == "checkpoint_file_unreadable"

    async def from_sealed_file() -> runs.RunResult:
        return await complete(
            await runs.derive(
                sealed_file,
                tmp_path / "from-sealed-file",
                pool=base.pool,
                key=key(),
            )
        )

    keyed = execute(from_sealed_file())
    assert keyed.state == "succeeded"
    assert_continues_the_first_run(keyed, base)

    async def scenario() -> runs.RunResult:
        return await complete(
            await runs.derive(
                archive,
                tmp_path / "from-sealed",
                checkpoint=base.checkpoints[0],
                pool=base.pool,
                key=key(),
            )
        )

    result = execute(scenario())
    assert result.state == "succeeded"
    assert_continues_the_first_run(result, base)


def test_an_export_does_not_overwrite(base: Fixture, tmp_path: Path) -> None:
    archive = tmp_path / "a.awere-run"
    runs.export(base.first, archive)
    with pytest.raises(Refused) as raised:
        runs.export(base.first, archive)
    assert raised.value.refusal.code == "export_failed"


# Garbage ----------------------------------------------------------------------------------


def test_gc_reports_and_deletes_unreferenced_objects(
    base: Fixture, tmp_path: Path
) -> None:
    root = tmp_path / "garbage"
    shutil.copytree(base.first, root)
    assert runs.gc(root) == runs.GarbageReport(False, 0, 0)
    with RunStore(root / "store") as store:
        store.put_json({"orphan": 1}, "application/json")
        store.put_json({"orphan": 2}, "application/json")
    report = runs.gc(root)
    assert report.deleted is False and report.objects == 2 and report.bytes > 0
    assert runs.gc(root).objects == 2  # reporting deletes nothing
    done = runs.gc(root, confirm=True)
    assert done.deleted is True and (done.objects, done.bytes) == (
        report.objects,
        report.bytes,
    )
    assert runs.gc(root) == runs.GarbageReport(False, 0, 0)
    with runs.open_run(root) as history:
        assert history.checkpoint(base.checkpoints[0]).snapshots()


def test_gc_refuses_an_invalid_checkpoint_document(
    base: Fixture, tmp_path: Path
) -> None:
    from awere.attempt.checkpoints import Checkpoint
    from awere.attempt.records import CHECKPOINT_PUBLISHED, Record
    from awere.attempt.store import CHECKPOINT_MEDIA, STATE_MEDIA, cited_object_doc

    root = tmp_path / "invalid"
    shutil.copytree(base.first, root)
    with RunStore(root / "store") as store:
        good = store.put_json(
            {"format": "awere.checkpoint", "version": 1}, CHECKPOINT_MEDIA
        )
        attempt = store.attempts()[-1][0]
        store.append(
            attempt,
            [
                Record(
                    CHECKPOINT_PUBLISHED,
                    {
                        "name": "bad",
                        "kind": "on_demand",
                        "checkpoint": cited_object_doc(good),
                        "content_digest": good.digest,
                        "state_digest": "sha256:" + "0" * 64,
                        "cut": {},
                        "excluded": [],
                    },
                )
            ],
        )
    with pytest.raises(Refused) as incomplete:
        runs.gc(root, confirm=True)
    assert incomplete.value.refusal.code == "checkpoint_invalid"
    # A checkpoint whose framework state is not a framework state is refused too.
    other = tmp_path / "invalid-state"
    shutil.copytree(base.first, other)
    with RunStore(other / "store") as store:
        with runs.open_run(other) as history:
            document = Checkpoint.from_document(
                store.get_json(
                    next(a for n, a in history._published() if n.name == "cp-1-1")
                )
            ).document()
        document["framework_state"] = cited_object_doc(
            store.put_json({"format": "other"}, STATE_MEDIA)
        )
        changed = store.put_json(document, CHECKPOINT_MEDIA)
        store.append(
            store.attempts()[-1][0],
            [
                Record(
                    CHECKPOINT_PUBLISHED,
                    {
                        "name": "bad-state",
                        "kind": "on_demand",
                        "checkpoint": cited_object_doc(changed),
                        "content_digest": changed.digest,
                        "state_digest": "sha256:" + "0" * 64,
                        "cut": {},
                        "excluded": [],
                    },
                )
            ],
        )
    with pytest.raises(Refused) as wrong_state:
        runs.gc(other)
    assert wrong_state.value.refusal.code == "checkpoint_invalid"
    assert "framework state" in wrong_state.value.refusal.why
    # The valid original is untouched and still collects.
    assert runs.gc(base.first).deleted is False


def test_gc_refuses_a_running_store_and_a_non_run(
    base: Fixture, tmp_path: Path
) -> None:
    async def scenario() -> None:
        live = await runs.start(
            runs.read_spec(document(())),
            tmp_path / "busy",
            pool=base.pool,
            base=example(),
            seed=3,
        )
        live.pause()
        assert not runs.gc(tmp_path / "busy").deleted
        with pytest.raises(Refused) as busy:
            runs.gc(tmp_path / "busy", confirm=True)
        assert busy.value.refusal.code == "attempt_running"
        live.stop()
        await live.drive()
        await live.finish()

    execute(scenario())
    with pytest.raises(Refused) as raised:
        runs.gc(tmp_path / "nothing")
    assert raised.value.refusal.code == "run_invalid"


def test_the_example_spec_files_are_the_documents_of_the_examples() -> None:
    assert runs.read_spec(spec_path("chess")).instances


# Run IDs and live inspection


def test_the_default_run_id_is_the_directory_name(
    base: Fixture, tmp_path: Path
) -> None:
    result = runs.run(
        runs.read_spec(document(())),
        tmp_path / "named-directory",
        pool=base.pool,
        base=example(),
        seed=3,
    )
    assert result.state == "succeeded"
    assert runs.inspect(tmp_path / "named-directory").run_id == "named-directory"
    explicit = runs.run(
        runs.read_spec(document(())),
        tmp_path / "other-directory",
        pool=base.pool,
        base=example(),
        run_id="chosen",
        seed=3,
    )
    assert explicit.state == "succeeded"
    assert runs.inspect(tmp_path / "other-directory").run_id == "chosen"


def test_a_run_id_must_match_the_run_it_selects(base: Fixture, tmp_path: Path) -> None:
    refusal = pytest.raises(Refused, runs.open_run, base.first, run_id="other")
    assert refusal.value.refusal.code == "run_unknown"
    assert refusal.value.refusal.refusal_class is RefusalClass.VALIDITY
    assert "run" in refusal.value.refusal.why
    with runs.open_run(base.first, run_id="run") as history:
        assert history.run_id == "run"
    inspected = pytest.raises(Refused, runs.inspect, base.first, run_id="other")
    assert inspected.value.refusal.code == "run_unknown"
    assert runs.inspect(base.first, run_id="run").run_id == "run"


def test_a_checkpoint_file_takes_no_run_id(base: Fixture, tmp_path: Path) -> None:
    out = tmp_path / "one.awere-ckpt"
    runs.export(base.first, out, checkpoint=base.checkpoints[0])
    for chosen in ("run", "other"):
        raised = pytest.raises(Refused, runs.inspect, out, run_id=chosen)
        assert raised.value.refusal.code == "run_not_selectable"
        assert raised.value.refusal.refusal_class is RefusalClass.VALIDITY
    assert runs.inspect(out).run_id == "run"


def test_a_planned_run_has_its_seed(base: Fixture, tmp_path: Path) -> None:
    planned = runs.plan(runs.read_spec(document(())), base.pool, base=example(), seed=3)
    for call in (
        lambda: runs.run(planned, tmp_path / "a", pool=base.pool, seed=4),
        lambda: execute(runs.start(planned, tmp_path / "b", pool=base.pool, seed=3)),
    ):
        raised = pytest.raises(Refused, call)
        assert raised.value.refusal.code == "seed_fixed"
        assert raised.value.refusal.refusal_class is RefusalClass.VALIDITY
    assert not (tmp_path / "a").exists() and not (tmp_path / "b").exists()
    # The seed of the plan is the run's; a spec takes a seed when it is planned.
    result = runs.run(planned, tmp_path / "c", pool=base.pool)
    assert result.lock.same_instant_order.seed == 3


def test_an_unprotected_export_is_refused_naming_the_command_line_flags(
    base: Fixture, tmp_path: Path
) -> None:
    planned = runs.plan(runs.read_spec(document(())), base.pool, base=example(), seed=3)
    run_dir = tmp_path / "sensitive"
    runs.run(planned, run_dir, pool=base.pool)
    from awere.attempt.store import RunStore

    with RunStore(run_dir / "store") as store:
        store.update_run({"protect_data": True})
    raised = pytest.raises(Refused, runs.export, run_dir, tmp_path / "a.awere-run")
    refusal = raised.value.refusal
    assert refusal.code == "protection_required"
    assert refusal.refusal_class is RefusalClass.VALIDITY
    assert "requires an encrypted run export" in refusal.why
    assert "supply an archive key" not in refusal.why
    assert "--key ENV" in refusal.fix
    assert "--allow-unencrypted" in refusal.fix
    assert not (tmp_path / "a.awere-run").exists()


def test_real_time_runs_are_refused_at_planning(base: Fixture, tmp_path: Path) -> None:
    spec = document(())
    spec["options"]["clock"] = {"kind": "real_time", "pacing": "1/20"}
    raised = pytest.raises(Refused, runs.plan, spec, base.pool, base=example())
    refusal = raised.value.refusal
    assert refusal.code == "real_time_unsupported"
    assert "real-time runs are not implemented" in refusal.why
    assert refusal.stopped and refusal.fix
    for call in (
        lambda: runs.run(spec, tmp_path / "rt", pool=base.pool, base=example()),
        lambda: execute(
            runs.start(spec, tmp_path / "rt", pool=base.pool, base=example())
        ),
        lambda: runs.plan(runs.read_spec(spec), base.pool, base=example()),
    ):
        assert pytest.raises(Refused, call).value.refusal.code == (
            "real_time_unsupported"
        )
    assert not (tmp_path / "rt").exists()


def test_engineering_settings_apply_without_changing_the_results(
    base: Fixture, tmp_path: Path
) -> None:
    spec = document()
    spec["engineering"] = {
        "workers": 2,
        "eager_advance": {"policy": "threshold", "delta_min": "1/10"},
    }
    planned = runs.plan(spec, base.pool, base=example(), seed=3)
    assert planned.engineering == runs.Engineering(2, "threshold", "1/10")
    from_spec = runs.run(planned, tmp_path / "spec", pool=base.pool)
    given = runs.run(
        runs.plan(document(()), base.pool, base=example(), seed=3),
        tmp_path / "given",
        pool=base.pool,
        engineering=runs.Engineering(workers=1),
    )
    for result in (from_spec, given):
        assert result.state == "succeeded"
        assert trajectory(result)["outputs"] == trajectory(base.result)["outputs"]
    spec_attempt = runs.inspect(tmp_path / "spec").attempts[0].engineering
    assert spec_attempt["workers"] == 2
    assert spec_attempt["eager_advance"] == "threshold"
    assert spec_attempt["delta_min"] == "1/10"  # public names, in seconds
    assert runs.inspect(tmp_path / "given").attempts[0].engineering["workers"] == 1

    # A restore uses the settings the attempt journaled; a given one replaces them.
    root = tmp_path / "spec-restored"
    shutil.copytree(tmp_path / "spec", root)

    async def restored() -> runs.RunResult:
        live = await runs.restore(
            root,
            checkpoint=runs.inspect(root).checkpoints[0].name,
            pool=base.pool,
            engineering=runs.Engineering(workers=3),
        )
        return await complete(live)

    assert execute(restored()).state == "succeeded"
    assert runs.inspect(root).attempts[1].engineering["workers"] == 3


def test_a_failed_archive_open_closes_the_archive(
    base: Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.evidence import EvidenceError
    from awere.runs import sources as _sources

    archive = tmp_path / "closing.awere-run"
    runs.export(base.first, archive)
    closed: list[str] = []
    close = _sources.ExportSource.close

    def counting(self: Any) -> None:
        closed.append("closed")
        close(self)

    def damaged(self: Any) -> Any:
        raise EvidenceError("the run record is missing")

    monkeypatch.setattr(_sources.ExportSource, "close", counting)
    with monkeypatch.context() as patched:
        patched.setattr(_sources.ExportSource, "run", damaged)
        raised = pytest.raises(Refused, runs.open_run, archive)
        assert raised.value.refusal.code == "history_unreadable"
        assert closed == ["closed"]
        closed.clear()
        refusal = execute_refusal(
            runs.derive(
                archive,
                tmp_path / "x",
                checkpoint="cp-1-1",
                pool=base.pool,
            )
        )
        assert refusal.code == "history_unreadable" and closed == ["closed"]
    closed.clear()
    # A derive that fails after opening the archive closes it too.
    refusal = execute_refusal(
        runs.derive(
            archive,
            tmp_path / "y",
            checkpoint="cp-1-1",
            pool=base.pool,
            changes=[runs.Rebind("nobody", "agent")],
        )
    )
    assert refusal.code == "instance_unknown" and closed == ["closed"]
    closed.clear()
    execute_refusal(
        runs.derive(archive, tmp_path / "z", checkpoint="cp-9-9", pool=base.pool)
    )
    assert closed == ["closed"]


def test_keys_are_plain_hex_strings(base: Fixture, tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    for bad in ("not hex", "5e" * 31):
        raised = pytest.raises(
            Refused, runs.export, base.first, tmp_path / "k.awere-run", key=bad
        )
        assert raised.value.refusal.code == "key_invalid"
        assert (
            pytest.raises(
                Refused, runs.open_run, base.first, key=bad
            ).value.refusal.code
            == "key_invalid"
        )
        assert not (tmp_path / "k.awere-run").exists()
    sealed = tmp_path / "sealed.awere-run"
    runs.export(base.first, sealed, key=key())
    # `key` encrypts the output; `source_key` opens an encrypted source.
    out = tmp_path / "again.awere-ckpt"
    needs_source_key = pytest.raises(
        Refused, runs.export, sealed, out, checkpoint="cp-1-1", key=key()
    )
    assert needs_source_key.value.refusal.code == "run_export_unreadable"
    runs.export(sealed, out, checkpoint="cp-1-1", key=key("a7" * 32), source_key=key())
    assert runs.inspect(out, key=key("a7" * 32)).kind == "checkpoint_file"
    assert (
        pytest.raises(Refused, runs.inspect, out, key=key()).value.refusal.code
        == "checkpoint_file_unreadable"
    )


def test_export_selects_a_run_or_one_checkpoint(base: Fixture, tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        runs.export(base.first, tmp_path / "a.awere-run", checkpoints="all")  # ty: ignore[unknown-argument]
    with pytest.raises(TypeError):
        runs.export(base.first, tmp_path / "a.awere-run", checkpoint_file="cp-1-1")  # ty: ignore[unknown-argument]
    with pytest.raises(TypeError):
        runs.export(sources=base.first, out=tmp_path / "a.awere-run")  # ty: ignore[unknown-argument, missing-argument]
    exported = runs.export(source=base.first, out=tmp_path / "a.awere-run")
    # An export carries every checkpoint, whatever is asked for.
    with runs.open_run(exported.path) as history:
        assert [c.name for c in history.checkpoints()] == base.checkpoints
    one = runs.export(base.first, tmp_path / "one.awere-ckpt", checkpoint="cp-1-2")
    assert one.checkpoint == "cp-1-2" and one.kind == "checkpoint_file"


def test_public_run_names_and_checkpoint_arguments() -> None:
    assert "ExportKey" not in runs.__all__ and "DeclarationError" not in runs.__all__
    for name in ("Rebind", "ReplacePending", "KEEP", "Engineering", "Entry", "Hold"):
        assert name in runs.__all__
    import inspect as introspection

    def parameters(function: Any) -> list[str]:
        return list(introspection.signature(function).parameters)

    assert parameters(runs.restore)[:2] == ["run_dir", "checkpoint"]
    assert parameters(runs.derive)[:3] == ["source", "run_dir", "checkpoint"]
    assert parameters(runs.export)[:3] == ["source", "out", "checkpoint"]
    signature = introspection.signature(runs.restore)
    assert signature.parameters["checkpoint"].kind.name == "KEYWORD_ONLY"
    assert introspection.signature(runs.Run.stop).parameters["now"].kind.name == (
        "KEYWORD_ONLY"
    )


def test_a_derived_run_starts_from_its_own_checkpoint_named_start(
    base: Fixture, tmp_path: Path
) -> None:
    """The derived start is `start`, under the derived lock, so
    no name collides, and restore, derive and export find it by name in a store
    and in its archive, also after a change set changed the lock."""
    root = tmp_path / "arm"
    changes = [Settings(failure_preset="strict")]

    async def build() -> runs.CheckpointInfo:
        live = await runs.derive(
            base.first,
            root,
            checkpoint="cp-1-1",
            pool=base.pool,
            changes=changes,
        )
        live.pause()
        driving = asyncio.create_task(live.drive())
        await asyncio.sleep(0.3)
        info = await live.checkpoint()
        await live.resume()
        await driving
        await live.finish()
        return info

    own = execute(build())
    assert own.name == "cp-1-1"
    archive = tmp_path / "arm.awere-run"
    runs.export(root, archive)
    with runs.open_run(root) as history:
        lock = history.lock()
        assert lock.failure_preset == "strict"
        start = history.checkpoints()[0]
        assert (start.kind, start.name) == ("derived_start", "start")
        assert history.checkpoint("start").lock_digest == lock.digest
        assert history.checkpoint("cp-1-1").info.content_digest == own.content_digest
        assert history.origin is not None
        assert history.origin.start_checkpoint == runs.CheckpointRef(
            start.content_digest, "start"
        )
        with runs.open_run(base.first) as source:
            assert (
                history.origin.source_checkpoint
                == source.checkpoint("cp-1-1").info.content_digest
            )
    # The text summary shows each checkpoint's digest, which a refusal may ask for.
    for source in (root, archive):
        out = tmp_path / f"{source.name}-start.awere-ckpt"
        exported = runs.export(source, out, checkpoint="start")
        summary = runs.inspect(out)  # verifies the file, its lock included
        assert exported.checkpoint == "start" and summary.lock_digest == lock.digest
        assert summary.checkpoints[0].content_digest == start.content_digest
        if source == archive:
            assert summary.source_export_root == runs.inspect(archive).content_root
        else:
            assert summary.source_export_root is None

    async def from_start() -> list[runs.RunResult]:
        results = []
        for index, source in enumerate((root, archive)):
            results.append(
                await complete(
                    await runs.derive(
                        source,
                        tmp_path / f"chained-{index}",
                        checkpoint="start",
                        pool=base.pool,
                        changes=[Settings(recording="digest")],
                    )
                )
            )
        copy = tmp_path / "arm-copy"
        shutil.copytree(root, copy)
        results.append(
            await complete(await runs.restore(copy, checkpoint="start", pool=base.pool))
        )
        return results

    assert [r.state for r in execute(from_start())] == ["succeeded"] * 3
    for index in range(2):
        with runs.open_run(tmp_path / f"chained-{index}") as chained:
            assert chained.origin is not None
            assert chained.origin.source_checkpoint == start.content_digest
            assert chained.origin.version == 1
            source_ref = chained.origin.to_document()["source_checkpoint_object"]
            assert isinstance(source_ref, dict)
            assert source_ref["digest"] == start.content_digest
            assert chained.lock().recording_messages == "digest"
            assert chained.lock().failure_preset == "strict"


def test_exporting_a_zero_four_working_store_is_refused_with_the_fix(
    base: Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.base.versions import version_error, version_message
    from awere.export.run_export import RunExportError
    from awere.runs import exporting as _export

    def refuse_zero_four(*args: object, **kwargs: object) -> None:
        raise version_error("awere.store-layout", 14, RunExportError)

    monkeypatch.setattr(_export, "create_run_export", refuse_zero_four)
    with pytest.raises(Refused) as raised:
        runs.export(base.first, tmp_path / "out.awere-run")
    refusal = raised.value.refusal
    assert refusal.code == "version_unsupported"
    assert refusal.why == version_message("awere.store-layout", 14)
    assert "read the data with the release that wrote it" in refusal.fix
    assert not (tmp_path / "out.awere-run").exists()


def nested_components(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    """The example's packages in nested directories below a base directory, named
    by nested paths in the spec."""
    root = tmp_path / "base"
    for name in ("agent", "world"):
        shutil.copytree(
            package(name),
            root / "tests" / "awere05" / name,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    spec = document()
    spec["components"] = {
        name: {"path": f"tests/awere05/{name}"} for name in ("agent", "world")
    }
    return root, spec


def test_packages_resolved_by_nested_path_are_found_again_by_digest(
    tmp_path: Path,
) -> None:
    root, spec = nested_components(tmp_path)
    pool = tmp_path / "components"
    pool_from_releases(tmp_path / "schemas", [example() / "build"])
    first = tmp_path / "first"
    result = runs.run(spec, first, pool=pool, base=root, seed=3)
    assert result.state == "succeeded"
    with runs.open_run(first) as history:
        checkpoint = history.checkpoints()[0].name

    # The packages were copied into the pool: restore and derive find them by digest.
    async def restored() -> runs.RunResult:
        shutil.copytree(first, tmp_path / "restored")
        return await complete(
            await runs.restore(tmp_path / "restored", checkpoint=checkpoint, pool=pool)
        )

    async def derived() -> runs.RunResult:
        return await complete(
            await runs.derive(
                first, tmp_path / "derived", checkpoint=checkpoint, pool=pool
            )
        )

    assert execute(restored()).state == "succeeded"
    assert execute(derived()).state == "succeeded"
    # A spec that names the packages by digest needs no base.
    by_digest = document()
    by_digest["components"] = {
        name: {"digest": package_digest(root / "tests" / "awere05" / name)}
        for name in ("agent", "world")
    }
    again = runs.run(by_digest, tmp_path / "again", pool=pool, seed=3)
    assert again.state == "succeeded"


def test_a_missing_package_refusal_names_how_to_add_the_directory(
    tmp_path: Path,
) -> None:
    spec = document()
    spec["components"] = {
        name: {"digest": package_digest(package(name))} for name in ("agent", "world")
    }
    with pytest.raises(Refused) as raised:
        runs.plan(spec, tmp_path / "components")
    text = " ".join(f"{r.stopped} {r.why} {r.fix}" for r in raised.value.refusals)
    assert "awere install PACKAGE -e DIR" in text

"""Accepted containment failures survive restores, derives, reruns and exports."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.attempt.preparation import derive_from, store_source
from awere.attempt.store import RunStore
from awere.export.checkpoint_file import create_checkpoint_file, open_checkpoint_file
from awere.export.construction import create_run_export
from awere.localrun.hosts import ProcessHosts
from awere.localrun.run import LocalRun, checkpoint_file_source
from awere.lock.tags import probe_failure_tag
from awere.runs import running
from awere.runs.exporting import export
from awere.runs.history import open_run
from tests.support.run_fakes import fake_planner, fake_policy
from tests.support.run_runs import pool_for, start_scenario
from tests.unit.test_run_restore import _restore, _run_with_checkpoint
from tests.unit.test_runs_fakes import make_pool
from tests.unit.test_sched_properties import FAMILIES

TAG = probe_failure_tag("filesystem/write")


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, str, Any]:
    scenario = FAMILIES["graph"](1)
    root = tmp_path / "source"
    names = {item.name for item in scenario.spec.instances}
    checkpoint = _run_with_checkpoint(root / "store", scenario, snapshot=names)
    with RunStore(root / "store") as store:
        store.update_run({"tags": [TAG, "unrelated source tag"]})
    return root, checkpoint, scenario


@pytest.mark.parametrize("kind", ["store", "export", "checkpoint", "export_checkpoint"])
def test_derive_inherits_probe_failure_tags_from_every_source(
    source: tuple[Path, str, Any], tmp_path: Path, kind: str
) -> None:
    root, checkpoint, scenario = source
    origin = root
    if kind in ("export", "export_checkpoint"):
        origin = tmp_path / "source.awere-run"
        create_run_export(root / "store", origin)
    if kind == "checkpoint":
        origin = tmp_path / "cut.awere-ckpt"
        create_checkpoint_file(root / "store", checkpoint, origin)
    if kind == "export_checkpoint":
        output = tmp_path / "exported-cut.awere-ckpt"
        export(origin, output, checkpoint=checkpoint)
        origin = output

    async def derive(material: Any) -> None:
        assert material.containment_tags == (TAG,)
        names = {item.name for item in scenario.spec.instances}
        controller = await derive_from(
            material,
            tmp_path / "derived" / "store",
            "D",
            fake_planner(
                scenario.spec,
                fake_policy(scenario.spec, snapshot=names),
                pool_for(scenario),
            ),
        )
        await controller.run()
        controller.store.close()

    if kind in ("checkpoint", "export_checkpoint"):
        with open_checkpoint_file(origin) as mounted:
            assert mounted.containment_tags == (TAG,)
            asyncio.run(derive(checkpoint_file_source(mounted)))
    else:
        with open_run(origin) as history:
            material, _ = history.derive_source(checkpoint)
            asyncio.run(derive(material))
        if kind == "store":
            with RunStore(root / "store", read_only=True) as store:
                assert store_source(store, checkpoint).containment_tags == (TAG,)
    with RunStore(tmp_path / "derived" / "store", read_only=True) as store:
        tags = cast(list[str], store.run()[1]["tags"])
        assert TAG in tags
        assert "unrelated source tag" not in tags


def test_restore_keeps_prior_probe_failure_tags(source: tuple[Path, str, Any]) -> None:
    root, checkpoint, scenario = source
    _restore(
        root / "store",
        scenario,
        checkpoint,
        snapshot={item.name for item in scenario.spec.instances},
    )
    with RunStore(root / "store", read_only=True) as store:
        assert TAG in cast(list[str], store.run()[1]["tags"])


@pytest.mark.parametrize("kind", ["store", "export", "checkpoint"])
def test_rerun_inherits_tags_without_inheriting_probe_permissions(
    source: tuple[Path, str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    root, checkpoint, scenario = source
    origin = root
    if kind == "export":
        origin = tmp_path / "source.awere-run"
        create_run_export(root / "store", origin)
    elif kind == "checkpoint":
        origin = tmp_path / "cut.awere-ckpt"
        create_checkpoint_file(root / "store", checkpoint, origin)

    # Use the real rerun and create_run paths, with in-process hosts at the launch boundary.
    monkeypatch.setattr(running, "resolver_for", lambda pool: None)
    monkeypatch.setattr(running, "lock_manifests", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        running,
        "replan_result",
        lambda lock, *args: SimpleNamespace(lock=lock, notices=(), network=()),
    )

    def prepare(lock: Any, notices: Any, *args: Any, **settings: Any) -> Any:
        assert settings["options"].sandbox is None
        return SimpleNamespace(
            lock=lock,
            notices=notices,
            tags=settings["inherited_containment_tags"],
        )

    async def start(
        prepared: Any, target: Path, run_id: str, **kwargs: Any
    ) -> LocalRun:
        pool = make_pool(scenario)
        controller = await start_scenario(
            target / "store",
            scenario,
            pool,
            run_id=run_id,
            inherited_containment_tags=prepared.tags,
        )
        return LocalRun(
            target,
            prepared.lock,
            controller,
            cast(ProcessHosts, pool),
            prepared.notices,
        )

    monkeypatch.setattr(running, "prepare_start", prepare)
    monkeypatch.setattr(running, "begin_start", start)

    async def rerun() -> None:
        async with await running.rerun(origin, tmp_path / "rerun", pool=None) as live:
            await live.drive()

    asyncio.run(rerun())
    with RunStore(tmp_path / "rerun" / "store", read_only=True) as store:
        tags = cast(list[str], store.run()[1]["tags"])
        assert TAG in tags
        assert "unrelated source tag" not in tags

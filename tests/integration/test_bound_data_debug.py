"""The same bound data contract at debug, with host handles and fresh defaults."""

from pathlib import Path

import pytest

from awere.attempt.store import DEBUG_MODE_TAG, RunStore
from awere.base.experiment_layout import STORE
from awere.localrun.run import run_local
from tests.support.bound_data import prepare
from tests.support.run_runs import run

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("relative", [False, True])
@pytest.mark.parametrize("source_kind", ["path", "digest"])
def test_bound_data_at_debug_uses_host_directory_and_never_places_mount(
    tmp_path: Path,
    relative: bool,
    source_kind: str,
) -> None:
    document, resolver, host = prepare(
        tmp_path, relative=relative, source_kind=source_kind
    )
    result = run(run_local(document, resolver, tmp_path / "run", seed=1))
    assert result.state == "succeeded", result.failures
    with RunStore(tmp_path / "run" / STORE, read_only=True) as store:
        tags = store.run()[1]["tags"]
    assert isinstance(tags, list)
    assert DEBUG_MODE_TAG in tags
    assert ("mutable data mount" in tags) == (source_kind == "path")
    for item in result.evidence:
        assert item.record["content"] == "experimenter"
        assert item.record["map"] == {"corpus": item.record["path"]}
        assert item.record["placed"] is False
        if source_kind == "path":
            assert item.record["path"] == str(host)


def test_optional_unbound_default_at_debug_is_private_and_outside_scratch(
    tmp_path: Path,
) -> None:
    document, resolver, _ = prepare(tmp_path, optional=True, bound=False, relative=True)
    document["instances"]["second"] = document["instances"]["reader"].copy()
    result = run(run_local(document, resolver, tmp_path / "run", seed=1))
    assert result.state == "succeeded", result.failures
    paths = set()
    for item in result.evidence:
        assert item.record["content"] == "default"
        assert item.record["placed"] is False
        assert not Path(item.record["path"]).is_relative_to(item.record["scratch"])
        paths.add(item.record["path"])
    assert len(paths) == 2


def test_bound_lock_4_survives_run_export_and_checkpoint_file(tmp_path: Path) -> None:
    from awere import runs
    from awere.export.checkpoint_file import create_checkpoint_file
    from awere.export.construction import create_run_export

    document, resolver, _ = prepare(tmp_path, source_kind="digest")
    root = tmp_path / "run"
    result = run(run_local(document, resolver, root, seed=1))
    assert result.state == "succeeded", result.failures
    archive = tmp_path / "bound.awere-run"
    checkpoint = tmp_path / "bound.awere-ckpt"
    create_run_export(root / STORE, archive)
    create_checkpoint_file(root / STORE, "cp-1-1", checkpoint)
    with runs.open_run(archive) as history:
        assert history.lock() == result.lock
        assert history.lock().to_document()["version"] == 1
    assert runs.source_lock(checkpoint)[0] == result.lock


def test_named_run_records_digests_and_continues_after_index_deletion(
    tmp_path: Path,
) -> None:
    from shutil import copytree

    from awere_verify.report import verify

    from awere import runs
    from awere.base.canonical import canonical_bytes
    from awere.experiment import operations
    from awere.experiment.directory import Experiment
    from awere.release.packing import pack
    from tests.support.sdk_examples import import_schemas

    document, _, host = prepare(tmp_path)
    experiment = Experiment.create(tmp_path / "project")
    import_schemas(experiment.root)
    source = tmp_path / "release-source"
    copytree(
        Path(document["components"]["reader"]["path"]), source / "components/reader"
    )
    (source / "awere-release.json").write_bytes(
        canonical_bytes(
            {
                "format": "awere.release",
                "version": 1,
                "name": "example",
                "release_version": "1.0.0",
            }
        )
    )
    release = pack(source, tmp_path / "release")
    experiment.install_path(release.path)
    installed = experiment.install_data(host, name="sample")
    assert installed.digest is not None
    component_name = "example.reader"
    component_version = "1.0.0"
    document["version"] = 1
    document["components"] = {component_name: component_version}
    document["instances"]["reader"]["component"] = component_name
    document["instances"]["reader"]["data_bindings"]["corpus"] = {"name": "sample"}
    spec = tmp_path / "run-spec.json"
    spec.write_bytes(canonical_bytes(document))

    async def exercise() -> str:
        async with await operations.start(experiment, spec, seed=1) as first:
            assert first.lock.instances["reader"].data_bindings == {
                "corpus": {"digest": installed.digest}
            }
            assert (
                first.lock.instances["reader"].component.package_digest
                == release.components["reader"].digest
            )
            await first.drive()
            assert first.end_state == "succeeded"
            run_id = first.run_id

        changes = runs.read_changes(
            {
                "format": "awere.change-set",
                "version": 1,
                "changes": [
                    {
                        "kind": "rebind",
                        "instance": "reader",
                        "component": {
                            "component": component_name,
                            "version": component_version,
                        },
                    }
                ],
            }
        )
        async with await operations.restore(
            experiment,
            run_id,
            checkpoint="cp-1-1",
            changes=changes,
        ) as rebound:
            await rebound.drive()
            assert rebound.end_state == "succeeded"

        experiment.index_path.unlink()
        for begin in (
            lambda: operations.again(experiment, run_id),
            lambda: operations.restore(experiment, run_id, checkpoint="cp-1-1"),
            lambda: operations.derive(experiment, run_id, checkpoint="cp-1-1"),
        ):
            async with await begin() as live:
                await live.drive()
                assert live.end_state == "succeeded"
        return run_id

    run_id = run(exercise())
    archive = tmp_path / "run.awere-run"
    operations.export_run(experiment, run_id, archive)
    assert verify(str(archive))["verdict"] == "valid"

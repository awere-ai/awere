"""The view store (S8): a real run with a component that emits views."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest

import awere.runs as runs
from awere.attempt.records import ATTEMPT_STARTED
from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from awere.attempt.viewreader import ViewItem
from awere.base.canonical import canonical_bytes
from awere.base.experiment_layout import STORE
from awere.base.protocol.connection import Endpoint
from awere.base.refusal import Refused
from awere.cli import main
from awere.image.store import Store
from awere.localrun.options import AttemptOptions
from awere.localrun.run import RunResult, restore_local, run_local
from awere.runs import open_run
from awere.runs.observe import view_items
from tests.support.cli_documents import check as check_document
from tests.support.packing import pack_sdk
from tests.support.run_summary import trajectory_summary
from tests.support.sandbox_image import install_host_image, needs_bubblewrap
from tests.support.sdk_examples import (
    ROOT,
    import_schemas,
    local_resolver,
    resolver,
    turn_based_spec,
)

pytestmark = pytest.mark.integration

TIMEOUT = 120


def _spec(end: str = "3") -> dict[str, Any]:
    spec = turn_based_spec(end)
    spec["components"]["world"] = {"path": "view_world"}
    return spec


def _run(root: Path, views: str = "all", end: str = "3") -> RunResult:
    return asyncio.run(
        asyncio.wait_for(
            run_local(
                _spec(end),
                resolver(),
                root,
                run_id="run",
                seed=3,
                engineering=AttemptEngineering(backoff_base=0.0),
                options=AttemptOptions(views=views),
            ),
            TIMEOUT,
        )
    )


def _lines(root: Path, instance: str = "world") -> list[dict[str, Any]]:
    path = root / "views" / "attempt-1" / f"{instance}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def _journal(root: Path) -> list[tuple[str, Any]]:
    """Every record of the run's journal without the setting that differs."""
    with RunStore(root / STORE, read_only=True) as store:
        (attempt,) = [name for name, _ in store.attempts()]
        found = []
        for _, record in store.iterate(attempt):
            if record.record_type == "run.host_started":
                continue  # hosts start in the order they connect: wall time
            payload = dict(record.payload)
            if record.record_type == ATTEMPT_STARTED:
                payload.pop("views")
            found.append((record.record_type, json.loads(canonical_bytes(payload))))
        return found


def _sent(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[bytes]]:
    """The frames the framework writes, by instance, in the order they were written."""
    sent: dict[str, list[bytes]] = {}
    write = Endpoint._write

    async def recording(self: Endpoint, kind: int, payload: bytes) -> None:
        if self.role == "framework":
            sent.setdefault(self.instance, []).append(bytes([kind]) + payload)
        await write(self, kind, payload)

    monkeypatch.setattr(Endpoint, "_write", recording)
    return sent


def _normal(frames: list[bytes]) -> list[object]:
    """The frames as documents, without the directories that differ between runs
    (the scratch directory of `initialize`, the staging directory of `welcome`)."""
    found = []
    for frame in frames:
        document = json.loads(frame[1:])
        body = document.get("body", {})
        body.get("environment", {}).pop("scratch", None)
        body.pop("staging", None)
        found.append(document)
    return found


def test_a_declared_run_does_not_depend_on_the_views_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S8 8.2.8: compare the trajectory, normalized journal and host traffic
    across retention settings in one run with declared time."""
    sent = _sent(monkeypatch)
    results: dict[str, tuple[RunResult, dict[str, list[bytes]]]] = {}
    for views in ("all", "off", "sync=1/2"):
        sent.clear()
        root = tmp_path / views.replace("=", "-").replace("/", "-")
        result = _run(root, views)
        assert result.state == "succeeded"
        results[views] = (result, {k: list(v) for k, v in sent.items()})
    kept = results["all"]
    assert kept[1]["world"]
    for views in ("off", "sync=1/2"):
        other = results[views]
        assert trajectory_summary(other[0].trajectory) == trajectory_summary(
            kept[0].trajectory
        )
        assert other[0].end == kept[0].end
        for instance, frames in kept[1].items():
            assert _normal(other[1][instance]) == _normal(frames)
    assert _journal(tmp_path / "all") == _journal(tmp_path / "off")
    assert _journal(tmp_path / "all") == _journal(tmp_path / "sync-1-2")
    assert _lines(tmp_path / "all")
    assert not (tmp_path / "off" / "views").exists()
    sampled = _lines(tmp_path / "sync-1-2")
    assert sampled and all(line["sync"] for line in sampled)
    times = [line["position"][0] for line in sampled]
    assert all(b - a >= 500_000_000 for a, b in zip(times, times[1:], strict=False))


def test_the_setting_is_recorded_in_the_attempt_start(tmp_path: Path) -> None:
    """A `measured` run takes `--views` as an experimental condition: it is in the run."""
    recorded = {}
    for views in ("all", "off", "sync=3/2"):
        root = tmp_path / views.replace("=", "-").replace("/", "-")
        assert _run(root, views).state == "succeeded"
        with RunStore(root / STORE, read_only=True) as store:
            (attempt,) = [name for name, _ in store.attempts()]
            (first,) = list(store.iterate(attempt, 1, only={ATTEMPT_STARTED}))
            recorded[views] = first[1].payload["views"]
    assert recorded == {"all": "all", "off": "off", "sync=3/2": "sync=3/2"}


def test_the_views_of_committed_calls_are_stored_beside_the_store(
    tmp_path: Path,
) -> None:
    result = _run(tmp_path / "r")
    assert result.state == "succeeded"
    lines = _lines(tmp_path / "r")
    assert [line["data"]["turn"] for line in lines] == list(range(len(lines)))
    assert lines[0]["sync"] is True
    assert [line["sync"] for line in lines] == [
        turn % 3 == 0 for turn in range(len(lines))
    ]
    assert {line["format"] for line in lines} == {"example.world"}
    assert (tmp_path / "r" / STORE).is_dir()


# The command line ----------------------------------------------------------------------


class Called:
    def __init__(self, status: int, out: str, err: str) -> None:
        self.status, self.out, self.err = status, out, err

    @property
    def lines(self) -> list[dict[str, Any]]:
        found = [json.loads(line) for line in self.out.splitlines()]
        for document in found:
            check_document(document)  # every document conforms to S11 11.4
        return found


def call(*argv: str | Path) -> Called:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = main([str(a) for a in argv])
    return Called(status, out.getvalue(), err.getvalue())


def _experiment(root: Path) -> Path:
    """An experiment directory that holds a finished run `r1` that emitted views."""
    experiment = root / "study"
    assert call("init", experiment).status == 0
    import_schemas(experiment / ".awere")
    spec = _spec("3")
    for alias in spec["components"].values():
        alias["path"] = str(ROOT / alias["path"])
    path = root / "spec.json"
    path.write_text(json.dumps(spec))
    ran = call("run", path, "-e", experiment, "-n", "r1", "-s", "3", "--jsonl")
    assert ran.status == 0, ran.err
    return experiment


def test_read_views_prints_one_document_per_view(tmp_path: Path) -> None:
    experiment = _experiment(tmp_path)
    called = call("read", "views", "r1", "-e", experiment, "--jsonl")
    assert called.status == 0, called.err
    lines = called.lines
    assert {line["format"] for line in lines} == {"awere.cli.views"}
    assert [line["data"]["turn"] for line in lines] == list(range(len(lines)))
    first = lines[0]
    assert first["instance"] == "world"
    assert (first["format_name"], first["format_version"]) == ("example.world", 1)
    assert first["sync"] is True and first["gap"] == 0
    assert first["position"]["t"] == 100_000_000
    assert first["position"]["attempt"].endswith(":attempt-1")
    other = call("read", "views", "r1", "-e", experiment, "--jsonl", "--format", "x.y")
    assert other.lines == []
    one = call(
        "read", "views", "r1", "-e", experiment, "--jsonl", "--instance", "agent"
    )
    assert one.lines == []


def test_read_progress_is_computed_from_the_records(tmp_path: Path) -> None:
    experiment = _experiment(tmp_path)
    called = call("read", "progress", "r1", "-e", experiment, "--json")
    assert called.status == 0, called.err
    (document,) = called.lines
    assert document["format"] == "awere.cli.progress"
    assert document["state"] == "succeeded"
    assert document["t"] == 3_000_000_000
    assert set(document["instances"]) == {"agent", "world"}
    assert document["commits"] == sum(
        i["commits"] for i in document["instances"].values()
    )
    assert document["views_dropped"] == 0 and document["routes"] == {}


def test_a_finished_run_follows_to_its_ended_line(tmp_path: Path) -> None:
    experiment = _experiment(tmp_path)
    called = call("read", "views", "r1", "-e", experiment, "--jsonl", "--follow")
    assert called.status == 0, called.err
    lines = called.lines
    assert lines[-1]["format"] == "awere.cli.ended"
    assert lines[-1]["state"] == "succeeded"
    assert {line["format"] for line in lines[:-1]} == {"awere.cli.views"}
    plain = call("read", "views", "r1", "-e", experiment, "--jsonl").lines
    assert lines[:-1] == plain
    for command in ("trajectory", "records", "evidence", "progress"):
        followed = call("read", command, "r1", "-e", experiment, "--jsonl", "--follow")
        assert followed.status == 0, followed.err
        assert followed.lines[-1]["format"] == "awere.cli.ended"
    for flags in ([], ["--batches"]):
        args = ["read", "trajectory", "r1", "-e", experiment, "--jsonl", *flags]
        stream = call(*args, "--follow")
        assert stream.status == 0
        assert stream.lines[:-1] == call(*args).lines
    finished = call("read", "records", "r1", "-e", experiment, "--jsonl").lines
    args = ("read", "progress", "r1", "-e", experiment)
    refused = call(*args, "--json", "--follow")
    assert refused.status == 64 and "--jsonl" in refused.err
    assert json.loads(call(*args, "--json").out)["format"] == "awere.cli.progress"
    progress = call(*args, "--jsonl", "--follow")
    assert progress.status == 0, progress.err
    assert [line["format"] for line in progress.lines] == [
        "awere.cli.progress",
        "awere.cli.ended",
    ]

    followed = call("read", "records", "r1", "-e", experiment, "--jsonl", "--follow")
    assert followed.lines[:-1] == finished


def test_remove_views_deletes_the_view_files_and_nothing_else(tmp_path: Path) -> None:
    experiment = _experiment(tmp_path)
    before = call("read", "records", "r1", "-e", experiment, "--jsonl").lines
    run = next((experiment / ".awere" / "runs").iterdir())
    assert (run / "views").is_dir()
    called = call("remove", "views", "r1", "-e", experiment, "--json")
    assert called.status == 0, called.err
    (document,) = called.lines
    assert document["deleted"] is True and document["version"] == 1
    assert document["kind"] == "views"
    assert document["items"][0]["files"] == 1
    assert not (run / "views").exists()
    assert call("read", "views", "r1", "-e", experiment, "--jsonl").lines == []
    assert call("read", "records", "r1", "-e", experiment, "--jsonl").lines == before


# A viewer that follows a run in progress ------------------------------------------------


def test_the_viewer_example_follows_a_run_while_it_runs(tmp_path: Path) -> None:
    """The path of S8 8.3: the run writes views, `read views --follow` delivers them as
    they commit, and a program the user runs draws them and stops at the `ended` line."""
    spec = _spec("6")
    spec["instances"]["world"]["config"] = {"name": "slow"}  # 50 ms per turn
    root = tmp_path / "r"
    outcome: list[RunResult] = []

    def drive() -> None:
        outcome.append(
            asyncio.run(
                run_local(
                    spec,
                    resolver(),
                    root,
                    run_id="run",
                    seed=3,
                    engineering=AttemptEngineering(backoff_base=0.0),
                )
            )
        )

    runner = threading.Thread(target=drive)
    runner.start()
    try:
        file = root / "views" / "attempt-1" / "world.jsonl"
        deadline = time.monotonic() + 60
        while not file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert file.exists() and runner.is_alive()
        viewer = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "examples.viewer",
                "--follow",
                "--path",
                str(root),
            ],
            cwd=Path(__file__).parents[2],
            stdout=subprocess.PIPE,
            text=True,
        )
        started = len(file.read_text().splitlines())
        output, _ = viewer.communicate(timeout=120)
    finally:
        runner.join(timeout=120)
    assert viewer.returncode == 0
    assert outcome[0].state == "succeeded"
    total = len(_lines(root))
    assert started < total, "the viewer began while the run was still writing"
    frames = output.splitlines()
    assert frames[-1] == "ended: succeeded"
    assert len(frames) == total + 1
    assert [int(line.split("turn=")[1].split()[0]) for line in frames[:-1]] == list(
        range(total)
    )
    assert frames[0].startswith("[   0.10 s] world/example.world: action=0 frame=True")


# Exports ---------------------------------------------------------------------------------


def _members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _write(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def test_a_run_export_carries_the_view_inventory_when_asked(tmp_path: Path) -> None:
    experiment = _experiment(tmp_path)
    plain = tmp_path / "plain.awere-run"
    full = tmp_path / "views.awere-run"
    assert call("export", "run", "r1", "-e", experiment, "-o", plain).status == 0
    exported = call("export", "run", "r1", "-e", experiment, "-o", full, "--views")
    assert exported.status == 0, exported.err
    root = json.loads(_members(full)["run-export.json"])
    assert root["version"] == 1
    inventory = root["content"]["views"]
    assert inventory["count"] == 1 and inventory["segments"][0]["path"] == (
        "manifest/views/000001.jsonl"
    )
    (row,) = [
        json.loads(line)
        for line in _members(full)[inventory["segments"][0]["path"]].splitlines()
    ]
    assert row["path"] == "views/attempt-1/world.jsonl"
    assert row["formats"] == ["example.world"] and row["attempt"].endswith(":attempt-1")
    member = _members(full)[row["path"]]
    assert row["size"] == len(member) and row["lines"] == len(member.splitlines())
    assert row["digest"] == "sha256:" + hashlib.sha256(member).hexdigest()
    # An export without views holds a complete run: `views` is null (outside the closure).
    assert json.loads(_members(plain)["run-export.json"])["content"]["views"] is None
    assert not [name for name in _members(plain) if name.startswith("views/")]
    # Both are read: the views of the export are the views of the run.
    live = call("read", "views", "r1", "-e", experiment, "--jsonl").out
    assert call("read", "views", "--path", full, "--jsonl").out == live != ""
    assert call("read", "views", "--path", plain, "--jsonl").out == ""
    assert call("read", "summary", "--path", full, "--json").status == 0
    # A followed export is refused: it is finished.
    refused = call("read", "views", "--path", full, "--jsonl", "--follow")
    assert refused.status != 0 and "follow_unavailable" in refused.out + refused.err


def test_a_damaged_missing_or_extra_view_file_fails_the_container(
    tmp_path: Path,
) -> None:
    experiment = _experiment(tmp_path)
    full = tmp_path / "views.awere-run"
    assert (
        call("export", "run", "r1", "-e", experiment, "-o", full, "--views").status == 0
    )
    members = _members(full)
    path = "views/attempt-1/world.jsonl"
    damaged = dict(members)
    damaged[path] = members[path].replace(b'"turn":1', b'"turn":9', 1)
    missing = {name: data for name, data in members.items() if name != path}
    extra = {**members, "views/attempt-1/other.jsonl": members[path]}
    for name, changed in (("damaged", damaged), ("missing", missing), ("extra", extra)):
        bad = _write(tmp_path / f"{name}.awere-run", changed)
        refused = call("read", "views", "--path", bad, "--jsonl")
        assert refused.status != 0, name
        assert "run_export_unreadable" in refused.out + refused.err, name


def test_a_sealed_export_seals_the_views_with_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIEWS_KEY", "5e" * 32)
    experiment = _experiment(tmp_path)
    sealed = tmp_path / "sealed.awere-run"
    done = call(
        "export",
        "run",
        "r1",
        "-e",
        experiment,
        "-o",
        sealed,
        "--views",
        "--key",
        "VIEWS_KEY",
    )
    assert done.status == 0, done.err
    assert b'"example.world"' not in sealed.read_bytes()
    live = call("read", "views", "r1", "-e", experiment, "--jsonl").out
    opened = call("read", "views", "--path", sealed, "--key", "VIEWS_KEY", "--jsonl")
    assert opened.status == 0, opened.err
    assert opened.out == live
    assert call("read", "views", "--path", sealed, "--jsonl").status != 0


def test_views_take_the_protection_the_runs_data_gives_the_export(
    tmp_path: Path,
) -> None:
    """Views share the protection of the run export (S7 7.4.4 rules 8 to 10)."""
    root = tmp_path / "r"
    asyncio.run(
        run_local(
            _spec(),
            resolver(),
            root,
            run_id="run",
            seed=3,
            engineering=AttemptEngineering(backoff_base=0.0),
            protect_data=True,
        )
    )
    with pytest.raises(Refused) as refused:
        runs.export(root, tmp_path / "a.awere-run", views=True)
    assert refused.value.refusals[0].code == "protection_required"
    with pytest.warns(Warning, match="unprotected"):
        unprotected = runs.export(
            root, tmp_path / "b.awere-run", views=True, allow_unencrypted=True
        )
    assert unprotected.content_root
    sealed = runs.export(root, tmp_path / "c.awere-run", views=True, key="5e" * 32)
    assert b'"example.world"' not in (tmp_path / "c.awere-run").read_bytes()
    assert sealed.content_root != unprotected.content_root


def _turn(item: ViewItem) -> int:
    return cast(dict[str, int], item.data)["turn"]


# Several attempts ------------------------------------------------------------------------


def test_a_restored_run_shows_the_views_of_its_history(tmp_path: Path) -> None:
    """S8 8.2: the views of committed executions on the run's history, from the journal.
    The first attempt's views after the checkpoint are not on it; the new attempt starts
    every stream in a gap, so its first view is a sync view that shows what was lost."""
    spec = _spec("5")
    spec["options"]["checkpoints"] = ["2"]
    root = tmp_path / "r"
    first = asyncio.run(
        run_local(
            spec,
            resolver(),
            root,
            run_id="run",
            seed=3,
            engineering=AttemptEngineering(backoff_base=0.0),
        )
    )
    assert first.state == "succeeded"
    whole = [line["data"]["turn"] for line in _lines(root)]
    assert whole == list(range(len(whole)))

    async def again() -> RunResult:
        with open_run(root) as history:
            checkpoint = history.checkpoints()[0].name
        run = await restore_local(
            root,
            checkpoint,
            resolver(),
            engineering=AttemptEngineering(backoff_base=0.0),
        )
        await run.drive()
        return await run.finish()

    assert asyncio.run(again()).state == "succeeded"
    with open_run(root) as history:
        items = list(view_items(history))
        (cut,) = [c for c in history.checkpoints() if c.attempt.endswith("attempt-1")]
    second = [item for item in items if item.attempt.endswith("attempt-2")]
    first_part = [item for item in items if item.attempt.endswith("attempt-1")]
    assert second and first_part
    assert all(item.commit <= cut.sequence for item in first_part)
    assert len(first_part) < len(whole)
    turns = [_turn(item) for item in items]
    assert turns == sorted(turns) and len(set(turns)) == len(turns)
    assert (
        second[0].sync and second[0].gap == _turn(second[0]) - _turn(first_part[-1]) - 1
    )
    assert _turn(second[-1]) == whole[-1]


@needs_bubblewrap
def test_the_views_of_a_run_at_l2_are_those_of_a_run_at_debug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S8 with S9: a component in a sandbox emits the same views, to the same store."""
    store = Store(tmp_path / "images")
    digest = install_host_image(store, tmp_path / "image")
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(store.root))
    sources = Path(__file__).resolve().parents[1] / "support" / "sdk_components"
    for name in ("view_world", "turn_agent"):
        target = pack_sdk(sources / name, tmp_path / "packages" / name)
        path = target / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest.update(image={"digest": digest})
        path.write_text(json.dumps(manifest))
    spec = _spec()
    spec["components"]["agent"] = {"path": "packages/turn_agent"}
    spec["components"]["world"] = {"path": "packages/view_world"}
    results = {}
    for level in ("debug", "L2"):
        document = json.loads(json.dumps(spec))
        document["options"]["isolation"] = level
        if level == "debug":
            document["components"] = _spec()["components"]
        root = tmp_path / level
        resolve = resolver() if level == "debug" else local_resolver(tmp_path)
        results[level] = (
            root,
            asyncio.run(
                asyncio.wait_for(
                    run_local(
                        document,
                        resolve,
                        root,
                        run_id="run",
                        seed=3,
                        engineering=AttemptEngineering(backoff_base=0.0),
                    ),
                    TIMEOUT,
                )
            ),
        )
    assert results["L2"][1].state == "succeeded"
    assert trajectory_summary(results["L2"][1].trajectory) == trajectory_summary(
        results["debug"][1].trajectory
    )
    assert _lines(results["L2"][0]) == _lines(results["debug"][0])
    assert _lines(results["L2"][0])

"""Output directories (S11 11.3) at `debug` and at L2 under bubblewrap: a run that
writes files, a link, a FIFO and an executable; the tree in the run record; the export
twice to identical bytes; a restore and a derive that give the same final tree; and the
refusals."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tarfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

import awere.runs as runs
from awere.base.refusal import Refused
from awere.cli import main
from awere.image.store import Store
from awere.localrun.component_pool import PackageResolver
from awere.localrun.run import derive_local, restore_local, run_local
from tests.support.cli_documents import check as check_document
from tests.support.packing import pack_sdk
from tests.support.run_runs import run
from tests.support.sandbox_image import install_host_image, needs_bubblewrap
from tests.support.sdk_examples import import_schemas, local_resolver

pytestmark = [pytest.mark.integration]

SOURCE = Path(__file__).resolve().parents[1] / "support" / "output_component"
LEVELS = [
    "debug",
    pytest.param("L2", marks=needs_bubblewrap),
]


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> tuple[Store, str]:
    base = tmp_path_factory.mktemp("image")
    store = Store(base / "store")
    return store, install_host_image(store, base)


@pytest.fixture(autouse=True)
def image_store(
    image: tuple[Store, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(image[0].root))
    yield


def package(base: Path, digest: str | None) -> Path:
    target = pack_sdk(SOURCE, base / "packages" / "writer")
    path = target / "manifest.json"
    manifest = json.loads(path.read_text())
    assert manifest["output_directories"] == ["results", "extra/deep"]
    if digest is not None:
        manifest.update(image={"digest": digest})
    path.write_text(json.dumps(manifest))
    return target


def spec(
    level: str, *, mode: str = "plain", checkpoints: tuple[str, ...] = ("2",)
) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"writer": {"path": "packages/writer"}},
        "instances": {
            "a": {
                "component": "writer",
                "config": {"name": mode},
                "launch": {"launcher": "local"},
            }
        },
        "options": {
            "isolation": level,
            "end": {"logical_end": "4"},
            "checkpoints": list(checkpoints),
        },
    }


class Called:
    def __init__(self, status: int, out: str, err: str) -> None:
        self.status, self.out, self.err = status, out, err

    @property
    def document(self) -> dict[str, Any]:
        found = json.loads(self.out)
        check_document(found)  # the document conforms to S11 11.4
        return cast(dict[str, Any], found)


def call(*argv: str | Path) -> Called:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = main([str(a) for a in argv])
    return Called(status, out.getvalue(), err.getvalue())


def finished(tmp_path: Path, digest: str, level: str, **options: Any) -> Path:
    """An experiment whose run has finished; its run directory is `runs/<id>`."""
    package(tmp_path, None if level == "debug" else digest)
    experiment = tmp_path / "study"
    assert call("init", experiment).status == 0
    import_schemas(experiment / ".awere")
    identifier = "20261103T000000-abcdefgh-r1"
    result = run(
        run_local(
            spec(level, **options),
            local_resolver(tmp_path),
            experiment / ".awere" / "runs" / identifier,
            run_id=identifier,
            seed=1,
        )
    )
    assert result.state == "succeeded", result.failures
    return experiment


def plain(tmp_path: Path, digest: str, level: str) -> tuple[Path, PackageResolver]:
    """A finished run outside any experiment, for restore and derive."""
    package(tmp_path, None if level == "debug" else digest)
    root = tmp_path / "run"
    resolver = local_resolver(tmp_path)
    result = run(run_local(spec(level), resolver, root, seed=1))
    assert result.state == "succeeded", result.failures
    return root, resolver


def run_directory(experiment: Path) -> Path:
    (found,) = (experiment / ".awere" / "runs").iterdir()
    return found


def run_id(experiment: Path) -> str:
    return run_directory(experiment).name


def tree_of(root: Path, path: str = "results") -> tuple[str, dict[str, dict[str, Any]]]:
    with runs.open_run(root) as history:
        reference, nodes = history.output_directory("a", path)
    return str(reference.digest), {
        cast(str, node["path"]): dict(node) for node in nodes
    }


def members(path: Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(path) as opened:
        return {item.name: item for item in opened.getmembers()}


@pytest.mark.parametrize("level", LEVELS)
def test_a_tree_is_recorded_exported_twice_and_refused_where_it_must_be(
    tmp_path: Path, image: tuple[Store, str], level: str
) -> None:
    experiment = finished(tmp_path, image[1], level)
    root = run_directory(experiment)
    rid = root.name

    digest, nodes = tree_of(root)
    assert nodes["."]["kind"] == "directory"
    assert nodes["counter"]["object"]["size"] == 1
    assert nodes["latest"] == {"path": "latest", "kind": "link", "target": "counter"}
    assert nodes["pipe"]["kind"] == "fifo" and nodes["pipe"]["mode"] == 0o640
    assert nodes["run.sh"]["mode"] == 0o755
    assert nodes["empty"]["kind"] == "directory"
    assert nodes["sub/data.bin"]["object"]["size"] == 3
    # A declared directory that the component never made is a tree without nodes.
    assert tree_of(root, "extra/deep")[1] == {}

    got = call("read", "summary", rid, "-e", experiment, "--json")
    assert got.status == 0, got.out + got.err
    shown = got.document
    outputs = shown["attempts"][0]["outputs"]
    assert [item["instance"] for item in outputs] == ["a"]
    assert outputs[0]["reason"] == "succeeded"
    assert outputs[0]["directories"]["results"]["digest"] == digest
    assert outputs[0]["directories"]["results"]["nodes"]["file"] == 4

    first, second = tmp_path / "first.tar", tmp_path / "second.tar"
    exported = call(
        "export",
        "directory",
        rid,
        "a",
        "results",
        "-e",
        experiment,
        "--out",
        first,
        "--json",
    )
    assert exported.status == 0, exported.err
    report = exported.document
    assert report["kind"] == "output_directory" and report["content_root"] == digest
    assert (report["files"], report["directories"], report["bytes"]) == (4, 2, 35)
    assert report["omitted"] == [
        {"path": "latest", "kind": "link", "target": "counter"},
        {"path": "pipe", "kind": "fifo"},
    ]
    assert (
        call(
            "export", "directory", rid, "a", "results", "-e", experiment, "-o", second
        ).status
        == 0
    )
    assert first.read_bytes() == second.read_bytes()
    assert (
        report["tar"].removeprefix("sha256:")
        == __import__("hashlib").sha256(first.read_bytes()).hexdigest()
    )

    listed = members(first)
    assert list(listed) == [
        "counter",
        "empty",
        "log.txt",
        "run.sh",
        "sub",
        "sub/data.bin",
    ]
    for item in listed.values():
        assert (item.mtime, item.uid, item.gid, item.uname, item.gname) == (
            0,
            0,
            0,
            "",
            "",
        )
    assert listed["run.sh"].mode == 0o755 and listed["counter"].mode == 0o644
    assert listed["sub"].isdir() and listed["sub"].mode == 0o755
    with tarfile.open(first) as opened:
        assert cast(Any, opened.extractfile("log.txt")).read() == (
            b"tick 1\ntick 2\ntick 3\n"
        )

    # The refusals: an existing output file, an undeclared path, an unknown instance.
    again = call(
        "export", "directory", rid, "a", "results", "-e", experiment, "-o", first
    )
    assert again.status != 0 and "output_exists" in again.err + again.out
    for instance, path in (("a", "elsewhere"), ("b", "results"), ("a", "/etc")):
        refused = call(
            "export", "directory", rid, instance, path, "-e", experiment,
            "-o", tmp_path / "none.tar",
        )  # fmt: skip
        assert refused.status != 0
        assert "output_directory_unknown" in refused.err + refused.out
        assert not (tmp_path / "none.tar").exists()


@pytest.mark.parametrize("level", LEVELS)
def test_a_restore_and_a_derive_give_the_final_tree_of_an_uninterrupted_run(
    tmp_path: Path, image: tuple[Store, str], level: str
) -> None:
    root, resolver = plain(tmp_path, image[1], level)
    expected, _ = tree_of(root)

    async def again() -> Any:
        local = await restore_local(root, "cp-1-1", resolver)
        await local.drive()
        return await local.finish()

    assert run(again()).state == "succeeded"
    with runs.open_run(root) as history:
        assert len(history.attempts()) == 2
        assert [len(a.outputs) for a in history.attempts()] == [1, 1]
    assert tree_of(root)[0] == expected

    async def derived(target: Path) -> Any:
        local = await derive_local(root, "cp-1-1", target, "derived", resolver)
        await local.drive()
        return await local.finish()

    child = tmp_path / "derived"
    assert run(derived(child)).state == "succeeded"
    assert tree_of(child)[0] == expected


@pytest.mark.parametrize("level", LEVELS)
def test_a_directory_that_cannot_be_captured_is_a_notice_and_no_tree(
    tmp_path: Path, image: tuple[Store, str], level: str
) -> None:
    experiment = finished(tmp_path, image[1], level, mode="badroot", checkpoints=())
    root = run_directory(experiment)
    rid = root.name
    with runs.open_run(root) as history:
        refused = history.attempts()[0].outputs[0]["refused"]
        assert cast(dict[str, Any], refused)["results"]["code"] == (
            "directory_capture_refused"
        )
        assert [n["code"] for n in runs.inspect(root).notices] == [
            "output_directory_refused"
        ]
        with pytest.raises(Refused, match="output_directory_refused"):
            history.output_directory("a", "results")
    out = call(
        "export", "directory", rid, "a", "results", "-e", experiment,
        "-o", tmp_path / "x.tar",
    )  # fmt: skip
    assert out.status != 0 and "output_directory_refused" in out.err + out.out


@pytest.mark.parametrize("level", LEVELS)
def test_a_failed_host_leaves_the_directory_as_far_as_it_can_be_read(
    tmp_path: Path, image: tuple[Store, str], level: str
) -> None:
    package(tmp_path, None if level == "debug" else image[1])
    root = tmp_path / "run"
    result = run(
        run_local(
            spec(level, mode="crash", checkpoints=()),
            local_resolver(tmp_path),
            root,
            seed=1,
        )
    )
    assert result.state != "succeeded"
    with runs.open_run(root) as history:
        outputs = [o for a in history.attempts() for o in a.outputs]
        assert outputs and {o["reason"] for o in outputs} == {"terminated"}
        output = outputs[-1]
        digest, nodes = tree_of(root)
        assert nodes["counter"]["object"]["size"] == 1
        assert (
            cast(dict[str, Any], output["directories"])["results"]["digest"] == digest
        )


@pytest.mark.parametrize("level", LEVELS)
def test_a_link_to_a_non_utf8_name_reports_its_escaped_target(
    tmp_path: Path, image: tuple[Store, str], level: str
) -> None:
    experiment = finished(tmp_path, image[1], level, mode="badlink", checkpoints=())
    root = run_directory(experiment)
    output = tmp_path / "bytes.tar"
    with runs.open_run(root) as history:
        reference, nodes = history.output_directory("a", "results")
        assert (
            next(node for node in nodes if node["path"] == "bad")["target"] == "bad\0FF"
        )
        _, report = history.export_output_directory("a", "results", output)
        assert {"path": "bad", "kind": "link", "target": "bad\0FF"} in report.omitted
    result = call(
        "export",
        "directory",
        root.name,
        "a",
        "results",
        "-e",
        experiment,
        "-o",
        tmp_path / "json.tar",
        "--json",
    )
    assert result.status == 0, result.err
    assert result.document["content_root"] == str(reference.digest)
    assert {"path": "bad", "kind": "link", "target": "bad\0FF"} in result.document[
        "omitted"
    ]
    shown = call(
        "export",
        "directory",
        root.name,
        "a",
        "results",
        "-e",
        experiment,
        "-o",
        tmp_path / "human.tar",
    )
    assert shown.status == 0, shown.err
    assert " -> bad\\xFF" in shown.out and "\0" not in shown.out
    with tarfile.open(output, errors="surrogateescape") as archive:
        assert "bad" not in archive.getnames()
        assert all(member.isfile() or member.isdir() for member in archive.getmembers())
        assert b"bad\xff" in [
            os.fsencode(member.name) for member in archive.getmembers()
        ]

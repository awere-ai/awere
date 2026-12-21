"""A run unpacks each bundle once (Architecture §7) and records changed code (S7B 7B.9).

At the start of an attempt the framework unpacks each component's bundle once into a
code directory with read-only files, verifying the digest while it unpacks;
the attempt's instances share it. At the end of the attempt it verifies the code again:
a change does not fail the run, it is recorded as the notice `bundle_modified` in the run
record with the tag "code changed during a run". The next attempt unpacks fresh code.
"""

from __future__ import annotations

import asyncio
import os
import sys
import textwrap
import venv
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.preparation import list_checkpoints
from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from awere.base.experiment_layout import CODE, STORE
from awere.launch import unpack as unpacking
from awere.localrun import hosts as pool_module
from awere.localrun.run import LocalRun, RunResult, restore_local, run_local
from tests.support.packing import pack_sdk as pack
from tests.support.sdk_examples import local_resolver

FAST = AttemptEngineering(backoff_base=0.0)
CODER = '''
import os
import sys
from dataclasses import dataclass

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "agent"


@dataclass
class State:
    name: str


class Coder(sdk.Component[Config, State]):
    """Says where its code is; the instance named `tamper` changes that code."""

    deterministic = True

    look = sdk.Timer()
    again = sdk.Timer()

    def initialize(self, ctx, config):
        ctx.set_timer(self.look, after="1/10")
        ctx.set_timer(self.again, after="3/4")
        return State(name=config.name)

    def report(self, ctx):
        here = os.path.dirname(os.path.abspath(__file__))
        ctx.evidence(
            {
                "code": here,
                "writable": os.access(os.path.abspath(__file__), os.W_OK),
                "directory_writable": os.access(here, os.W_OK),
                "cwd": os.getcwd(),
                "interpreter": sys.executable,
                "path": os.environ["PATH"],
                "planted": os.path.exists(os.path.join(here, "planted.txt")),
            }
        )
        return here

    @look.handler
    def on_look(self, ctx, event):
        here = self.report(ctx)
        if self.state.name == "tamper":
            with open(os.path.join(here, "planted.txt"), "w") as stream:
                stream.write("planted during the run")

    @again.handler
    def on_again(self, ctx, event):
        self.report(ctx)
'''


def spec(*, tamper: bool, checkpoints: tuple[str, ...] = ()) -> dict[str, Any]:
    instance = {"component": "coder", "launch": {"launcher": "local"}}
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"coder": {"path": "coder"}},
        "instances": {
            "a": {**instance, "config": {"name": "plain"}},
            "b": {**instance, "config": {"name": "tamper" if tamper else "plain"}},
        },
        "options": {
            "isolation": "debug",
            "end": {"logical_end": "1"},
            "checkpoints": list(checkpoints),
        },
    }


@pytest.fixture
def packages(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "coder.py").write_text(textwrap.dedent(CODER))
    pack(source, tmp_path / "packages" / "coder")
    return tmp_path / "packages"


@pytest.fixture
def unpacked(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """The code directories that the runs unpack, in order."""
    found: list[Path] = []

    def counting(
        root: Path, target: Path, expected: str, data: Path | None = None
    ) -> Any:
        found.append(target)
        return unpacking.unpack(root, target, expected, data)

    monkeypatch.setattr(pool_module, "unpack", counting)
    return found


def run(coroutine: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(asyncio.wait_for(coroutine, 120))


def evidence(result: RunResult, attempt: str | None = None) -> list[dict[str, Any]]:
    return [
        {"instance": item.instance, **cast(dict[str, Any], item.record)}
        for item in result.evidence
        if attempt is None or item.attempt == attempt
    ]


def run_record(root: Path) -> dict[str, Any]:
    with RunStore(root / STORE, read_only=True) as store:
        return cast(dict[str, Any], store.run()[1])


def test_a_bundle_is_unpacked_once_read_only_and_shared_by_the_instances(
    tmp_path: Path, packages: Path, unpacked: list[Path]
) -> None:
    root = tmp_path / "run"
    result = run(run_local(spec(tamper=False), local_resolver(packages), root, seed=1))
    assert result.state == "succeeded", result.failures
    assert len(unpacked) == 1  # one package, one unpacking for both instances
    (code,) = unpacked
    assert code.parent == root / CODE and code.name.startswith("sha256-")
    seen = evidence(result)
    assert {item["instance"] for item in seen} == {"a", "b"}
    assert {item["code"] for item in seen} == {str(code)}
    assert not any(item["writable"] for item in seen)
    assert all(item["directory_writable"] for item in seen)
    # The working directory stays the attempt's scratch directory.
    assert all(item["cwd"].endswith("scratch") for item in seen)
    # The code is removed when the attempt ends, and nothing was changed.
    assert not code.exists()
    record = run_record(root)
    assert record["notices"] == []
    assert "code changed during a run" not in record["tags"]


def test_an_sdk_host_uses_the_python3_on_the_callers_path(
    tmp_path: Path, packages: Path
) -> None:
    root = tmp_path / "run"
    result = run(run_local(spec(tamper=False), local_resolver(packages), root, seed=1))
    assert result.state == "succeeded", result.failures
    expected = Path(sys.executable).with_name("python3")
    seen = evidence(result)
    assert {item["interpreter"] for item in seen} == {str(expected)}
    assert {item["path"] for item in seen} == {os.environ["PATH"]}
    assert result.lock.instances["a"].launch.environment == {}


def test_run_spec_path_selects_another_interpreter_and_enters_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    variable = "AWERE_PYTHON"
    monkeypatch.setenv(variable, "from the caller")
    source = tmp_path / "source"
    source.mkdir()
    (source / "coder.py").write_text(
        CODER.replace('"code": here,', f'"value": os.environ.get({variable!r}),')
    )
    packages = tmp_path / "packages"
    pack(source, packages / "coder")
    alternate = tmp_path / "alternate"
    venv.create(alternate, symlinks=True, with_pip=False)
    path = f"{alternate / 'bin'}{os.pathsep}{os.environ['PATH']}"
    environment = {"PATH": path, variable: "from the run spec"}
    document = spec(tamper=False)
    document["instances"]["a"]["launch"] = {
        "launcher": "local",
        "environment": environment,
    }

    result = run(
        run_local(document, local_resolver(packages), tmp_path / "run", seed=1)
    )
    assert result.state == "succeeded", result.failures
    seen = {item["instance"]: item for item in evidence(result)}
    assert seen["a"]["interpreter"] == str(alternate / "bin" / "python3")
    assert seen["a"]["path"] == path
    assert seen["a"]["value"] == "from the run spec"
    assert seen["b"]["value"] is None
    assert seen["b"]["interpreter"] == str(Path(sys.executable).with_name("python3"))
    assert result.lock.instances["a"].launch.environment == environment


def test_changed_code_is_recorded_at_the_end_of_the_attempt_and_fails_nothing(
    tmp_path: Path, packages: Path, unpacked: list[Path]
) -> None:
    root = tmp_path / "run"
    result = run(run_local(spec(tamper=True), local_resolver(packages), root, seed=1))
    assert result.state == "succeeded", result.failures
    record = run_record(root)
    (notice,) = record["notices"]
    assert notice["code"] == "bundle_modified"
    assert notice["paths"] == ["planted.txt"]
    assert notice["attempt"] == "run:attempt-1"
    assert notice["package_digest"] == "sha256:" + unpacked[0].name[len("sha256-") :]
    assert "code changed during a run" in record["tags"]
    # Both instances share the code: the plain one sees what the other planted.
    later = [item for item in evidence(result) if item["planted"]]
    assert {item["instance"] for item in later} == {"a", "b"}


def test_a_restore_unpacks_fresh_code(
    tmp_path: Path, packages: Path, unpacked: list[Path]
) -> None:
    root = tmp_path / "run"
    resolver = local_resolver(packages)
    first = run(
        run_local(spec(tamper=True, checkpoints=("1/2",)), resolver, root, seed=1)
    )
    assert first.state == "succeeded", first.failures
    with RunStore(root / STORE, read_only=True) as store:
        (listed,) = list_checkpoints(store)
        name = listed.published.checkpoint.name

    async def restored() -> RunResult:
        local: LocalRun = await restore_local(root, name, resolver, engineering=FAST)
        await local.drive()
        return await local.finish()

    second = run(restored())
    assert second.state == "succeeded", second.failures
    assert len(unpacked) == 2 and unpacked[0] == unpacked[1]  # the same place, anew
    after = evidence(second, "run:attempt-2")
    assert {item["instance"] for item in after} == {"a", "b"}
    assert not any(item["planted"] for item in after)  # fresh code
    record = run_record(root)
    assert [n["attempt"] for n in record["notices"]] == ["run:attempt-1"]
    assert "code changed during a run" in record["tags"]
    assert not os.path.exists(unpacked[1])


DATA_CODER = '''
import os
from dataclasses import dataclass

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "agent"


@dataclass
class State:
    name: str


class Reader(sdk.Component[Config, State]):
    """Reads its data mount, and changes it: `data/example/note.txt` below its working
    directory."""

    deterministic = True

    look = sdk.Timer()
    again = sdk.Timer()

    def initialize(self, ctx, config):
        ctx.set_timer(self.look, after="1/10")
        ctx.set_timer(self.again, after="3/4")
        return State(name=config.name)

    def note(self):
        with open(os.path.join("data", "example", "note.txt")) as stream:
            return stream.read()

    @look.handler
    def on_look(self, ctx, event):
        before = self.note()
        with open(os.path.join("data", "example", "note.txt"), "a") as stream:
            stream.write(" " + self.state.name)
        ctx.evidence({"at": "look", "note": before, "cwd": os.getcwd()})

    @again.handler
    def on_again(self, ctx, event):
        ctx.evidence({"at": "again", "note": self.note()})
'''


def with_data(package: Path, mount: str = "data/example") -> Path:
    """`package` with the data entry `example` at `mount`, whose part holds `note.txt`
    and `deeper/tool` (executable)."""
    import json

    from awere.base.tar import Entry, write_tar_file

    manifest = json.loads((package / "manifest.json").read_text())
    manifest["data"] = {"example": {"mount": mount}}
    (package / "manifest.json").write_text(json.dumps(manifest))
    (package / "data").mkdir()
    write_tar_file(
        package / "data" / "example.tar",
        [
            Entry("note.txt", False, b"original"),
            Entry("deeper/tool", True, b"#!/bin/sh\n"),
        ],
    )
    return package


@pytest.fixture
def data_packages(tmp_path: Path) -> Path:
    source = tmp_path / "data-source"
    source.mkdir()
    (source / "reader.py").write_text(textwrap.dedent(DATA_CODER))
    pack(source, tmp_path / "data-packages" / "coder")
    with_data(tmp_path / "data-packages" / "coder")
    return tmp_path / "data-packages"


def test_data_parts_are_mounted_fresh_writable_and_apart_for_each_instance(
    tmp_path: Path, data_packages: Path, unpacked: list[Path]
) -> None:
    root = tmp_path / "run"
    resolver = local_resolver(data_packages)
    result = run(run_local(spec(tamper=False), resolver, root, seed=1))
    assert result.state == "succeeded", result.failures
    seen = evidence(result)
    looked = {item["instance"]: item for item in seen if item["at"] == "look"}
    again = {item["instance"]: item["note"] for item in seen if item["at"] == "again"}
    # Each instance sees the part as packed, changes its own copy only.
    assert {name: item["note"] for name, item in looked.items()} == {
        "a": "original",
        "b": "original",
    }
    assert again == {"a": "original plain", "b": "original plain"}
    assert looked["a"]["cwd"] != looked["b"]["cwd"]
    # The unpacked parts are removed with the code when the attempt ends; the
    # framework records no change of data.
    (code,) = unpacked
    assert not code.exists() and not code.with_name(code.name + ".data").exists()
    assert run_record(root)["notices"] == []


def test_a_restore_mounts_the_data_parts_afresh(
    tmp_path: Path, data_packages: Path
) -> None:
    root = tmp_path / "run"
    resolver = local_resolver(data_packages)
    first = run(
        run_local(spec(tamper=False, checkpoints=("1/2",)), resolver, root, seed=1)
    )
    assert first.state == "succeeded", first.failures
    with RunStore(root / STORE, read_only=True) as store:
        (listed,) = list_checkpoints(store)
        name = listed.published.checkpoint.name

    async def restored() -> RunResult:
        local: LocalRun = await restore_local(root, name, resolver, engineering=FAST)
        await local.drive()
        return await local.finish()

    second = run(restored())
    assert second.state == "succeeded", second.failures
    # The component keeps no data in its snapshot, so a restored instance sees the
    # part as packed: the mount is unpacked before the restore.
    after = evidence(second, "run:attempt-2")
    assert {item["note"] for item in after if item["at"] == "again"} == {"original"}


def test_an_absolute_mount_is_refused_at_planning(tmp_path: Path) -> None:
    from awere.base.refusal import Refused

    source = tmp_path / "source"
    source.mkdir()
    (source / "reader.py").write_text(textwrap.dedent(DATA_CODER))
    pack(source, tmp_path / "packages" / "coder")
    with_data(tmp_path / "packages" / "coder", "/srv/example")
    with pytest.raises(Refused) as refused:
        run(
            run_local(
                spec(tamper=False),
                local_resolver(tmp_path / "packages"),
                tmp_path / "r",
            )
        )
    assert {r.code for r in refused.value.refusals} == {"data_mount_unsupported"}


UNREADABLE = '''
import os
from dataclasses import dataclass

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "agent"


@dataclass
class State:
    name: str


class Hider(sdk.Component[Config, State]):
    """Makes a directory of its code, and then the code root, unreadable."""

    deterministic = True

    hide = sdk.Timer()

    def initialize(self, ctx, config):
        ctx.set_timer(self.hide, after="1/10")
        return State(name=config.name)

    @hide.handler
    def on_hide(self, ctx, event):
        if self.state.name != "tamper":
            return
        here = os.path.dirname(os.path.abspath(__file__))
        os.chmod(os.path.join(here, "cache"), 0)
        os.chmod(here, 0)
'''


def test_unreadable_code_directories_are_checked_and_removed(
    tmp_path: Path, unpacked: list[Path]
) -> None:
    """A component that leaves an unreadable directory, or an
    unreadable code root, does not make the end of the attempt fail."""
    source = tmp_path / "source"
    (source / "cache").mkdir(parents=True)
    (source / "cache" / "keep.txt").write_text("kept")
    (source / "hider.py").write_text(textwrap.dedent(UNREADABLE))
    pack(source, tmp_path / "packages" / "coder")
    root = tmp_path / "run"
    resolver = local_resolver(tmp_path / "packages")
    result = run(run_local(spec(tamper=True), resolver, root, seed=1))
    assert result.state == "succeeded", result.failures
    (code,) = unpacked
    assert not code.exists()
    record = run_record(root)
    assert record["notices"] == []  # nothing changed in content


def test_the_command_line_shows_changed_code(
    tmp_path: Path, packages: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An attempt that ends with changed code emits an
    `awere.cli.notice`, and `read summary` shows the run record's notices."""
    import json

    from awere.cli import main
    from tests.support.cli_documents import check as check_document

    (packages / "run-spec.json").write_text(json.dumps(spec(tamper=True)))
    from awere.release.packing import pack as pack_release
    from tests.support.releases import write_release
    from tests.support.schema_packages import schema

    experiment = tmp_path / "study"
    assert main(["init", str(experiment)]) == 0
    source = write_release(
        tmp_path / "schema-source", "example", [schema("example.config")]
    )
    schemas = tmp_path / "schemas"
    pack_release(source, schemas)
    assert main(["install", str(schemas), "-e", str(experiment)]) == 0
    capsys.readouterr()
    arguments = ["-e", str(experiment), "--json"]
    status = main(
        ["run", str(packages / "run-spec.json"), "-n", "tampered", *arguments]
    )
    captured = capsys.readouterr()
    assert status == 0, captured.out + captured.err
    notices = [json.loads(line) for line in captured.err.splitlines() if line]
    changed = [
        notice
        for document in notices
        for notice in document["notices"]
        if notice["code"] == "bundle_modified"
    ]
    assert len(changed) == 1 and changed[0]["subjects"] == ["planted.txt"]
    for document in notices:
        check_document(document)
    run_id = json.loads(captured.out)["run_id"]
    assert main(["read", "summary", run_id, *arguments]) == 0
    summary = json.loads(capsys.readouterr().out)
    check_document(summary)
    (recorded,) = summary["notices"]
    assert recorded["code"] == "bundle_modified" and recorded["paths"] == [
        "planted.txt"
    ]
    assert main(["read", "summary", run_id, "-e", str(experiment)]) == 0
    assert "notice bundle_modified:" in capsys.readouterr().out
    # A run export keeps the run record's notices.
    export = tmp_path / "tampered.awere-run"
    assert main(["export", "run", run_id, "--out", str(export), *arguments]) == 0
    capsys.readouterr()
    assert main(["read", "summary", "--path", str(export), "--json"]) == 0
    exported = json.loads(capsys.readouterr().out)
    check_document(exported)
    assert exported["notices"] == summary["notices"]

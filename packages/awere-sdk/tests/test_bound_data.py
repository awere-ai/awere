"""Bound data handles and the debug restore guard (S9 9.4.3 and 9.4.9)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from engine_support import Base, Config, Holds, fields, make, new_engine, restore

import awere_sdk as sdk
from awere_sdk._manifest import manifest_document
from awere_sdk._protocol.filestore import FileObjectBackend
from awere_sdk.testing import Driver


class Reader(Base):
    corpus = sdk.Data(mount="/data/corpus", mode="ro", bound=True)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> Any:
        ctx.set_timer(self.tick, after=1)
        return self.corpus.path.joinpath("file").read_text()

    def restore(
        self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
    ) -> Any:
        return self.corpus.path.joinpath("file").read_text()

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        self.state = self.corpus.path.joinpath("file").read_text()


@pytest.mark.parametrize(
    "options",
    [
        {"bound": True},
        {"optional": True},
        {"bound": True, "optional": "yes", "mode": "ro"},
    ],
)
def test_invalid_bound_declarations(options: Any) -> None:
    with pytest.raises(sdk.AuthorError):
        sdk.Data(mount="data", **options)


def test_data_document_and_manifest_version() -> None:
    assert Reader.corpus.document() == {
        "mount": "/data/corpus",
        "mode": "ro",
        "bound": True,
    }
    assert manifest_document(Reader, "m:Reader")["version"] == 1
    assert manifest_document(Base, "m:Base")["version"] == 1
    assert sdk.Data(mount="data").document() == {"mount": "data"}


def test_data_path_reads_the_attempt_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").write_text("experimenter")
    monkeypatch.setenv("AWERE_DATA_MOUNTS", json.dumps({"corpus": str(tmp_path)}))
    engine = make(Reader(), scratch=tmp_path / "scratch")
    assert engine.component.state == "experimenter"
    entry = engine.component.corpus
    assert entry.path == tmp_path
    with pytest.raises(AttributeError):
        setattr(entry, "path", tmp_path / "other")
    assert str(tmp_path) not in engine.roots.mounts


def test_data_path_requires_an_initialized_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWERE_DATA_MOUNTS", "{}")
    reader = Reader()
    new_engine(reader)
    with pytest.raises(sdk.AuthorError, match=r"from initialize\(\) or restore\(\)"):
        _ = reader.corpus.path
    with pytest.raises(sdk.AuthorError, match=r"through the class.*initialize"):
        _ = Reader.corpus.path
    with pytest.raises(sdk.AuthorError, match="has no bound data entry 'corpus'"):
        make(reader)


def test_data_paths_are_per_instance(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    for folder in (first, second):
        folder.mkdir()
        (folder / "file").write_text(folder.name)
    with (
        Driver(Reader, config=Config(), data={"corpus": first}) as first_reader,
        Driver(Reader, config=Config(), data={"corpus": second}) as second_reader,
    ):
        assert first_reader.component.corpus.path == first
        assert second_reader.component.corpus.path == second
        second_reader.run_until(1)
        assert second_reader.state == "second"
        assert first_reader.component.corpus.path == first


@pytest.mark.parametrize(
    "value",
    [
        "{",
        "[]",
        '{"corpus":1}',
        '{"corpus":"relative"}',
        '{"corpus":"/a","corpus":"/b"}',
    ],
)
def test_malformed_data_mount_variable_is_an_author_error(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_DATA_MOUNTS", value)
    with pytest.raises(sdk.AuthorError, match="AWERE_DATA_MOUNTS"):
        new_engine(Base())


def test_driver_passes_bound_data_in_place_including_task_and_restore(
    tmp_path: Path,
) -> None:
    (tmp_path / "file").write_text("before")
    with Driver(Reader, config=Config(), data={"corpus": tmp_path}) as driver:
        assert driver.state == "before"
        (tmp_path / "file").write_text("after")
        driver.run_until(1)
        assert driver.state == "after"
        (tmp_path / "file").write_text("restored")
        with driver.restored(driver.capture()) as restored:
            assert restored.component.corpus.path == tmp_path
            assert restored.state == "restored"
    assert (tmp_path / "file").read_text() == "restored"
    with pytest.raises(sdk.AuthorError, match="required bound"):
        Driver(Reader, config=Config())


@pytest.mark.parametrize("kind", [sdk.FileState, sdk.DirectoryState])
def test_file_state_in_bound_data_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: Any
) -> None:
    (tmp_path / "file").write_text("untouched")
    monkeypatch.setenv("AWERE_DATA_MOUNTS", json.dumps({"corpus": str(tmp_path)}))

    class Bad(Reader):
        def initialize(self, ctx: sdk.Context, config: Config) -> Any:
            path = self.corpus.path
            return fields(value=kind(path / "file" if kind is sdk.FileState else path))

    engine = make(
        Bad(),
        scratch=tmp_path / "scratch",
        objects=FileObjectBackend(tmp_path / "objects"),
    )
    with pytest.raises(sdk.AuthorError, match="bound data"):
        engine.capture()
    assert (tmp_path / "file").read_text() == "untouched"


def test_debug_restore_never_clears_experimenters_bound_host_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A previous snapshot must not turn a newly bound directory into writable file state."""
    host = tmp_path / "host"
    host.mkdir()
    (host / "file").write_text("original")
    objects = FileObjectBackend(tmp_path / "objects")
    first = make(
        Holds(fields(tree=sdk.DirectoryState(host))), scratch=tmp_path, objects=objects
    )
    entries = first.capture()
    (host / "experimenter-notes").write_text("keep me")
    (host / "file").write_text("experimenter edit")
    monkeypatch.setenv("AWERE_DATA_MOUNTS", json.dumps({"corpus": str(host)}))

    class BoundAtHost(Reader):
        corpus = sdk.Data(mount=str(host), mode="ro", bound=True)

    second = new_engine(BoundAtHost(), objects=objects)
    # The snapshot is refused before write_back or _clear can alter host files.
    assert restore(second, entries, scratch=tmp_path) is not None
    assert str(host) not in second.roots.mounts
    assert sorted(p.name for p in host.iterdir()) == ["experimenter-notes", "file"]
    assert (host / "experimenter-notes").read_text() == "keep me"
    assert (host / "file").read_text() == "experimenter edit"


def test_driver_optional_default_is_a_fresh_copy_outside_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import awere_sdk.testing as testing

    class Optional(Reader):
        corpus = sdk.Data(mount="relative-corpus", mode="ro", bound=True, optional=True)

    part = tmp_path / "data" / "corpus"
    part.mkdir(parents=True)
    (part / "file").write_text("default")
    monkeypatch.setattr(testing, "_project_data", lambda cls: part.parent)
    with Driver(Optional, config=Config()) as driver:
        assert driver.state == "default"
        path = driver.component.corpus.path
        assert not path.is_relative_to(driver.workdir)
        (path / "file").write_text("local edit")
        with driver.restored(driver.capture()) as restored:
            new_path = restored.component.corpus.path
            assert new_path != path
            assert restored.state == "default"
            assert (new_path / "file").read_text() == "default"
    assert (part / "file").read_text() == "default"

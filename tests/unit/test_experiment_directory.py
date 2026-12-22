"""The experiment directory (S7 7.4.1): run ids, layout, renamed directories, and the
schema documents that the in-tree packages carry (S6 6.2 item 7)."""

from __future__ import annotations

import asyncio
import fcntl
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from awere.base.refusal import RefusalClass, Refused
from awere.experiment.directory import (
    Experiment,
    LockMode,
    checkpoint_file_name,
    source_name,
)
from awere.experiment.ids import (
    RunIdError,
    check_name,
    check_run_id,
    is_run_id,
    mint_run_id,
)
from awere.localrun.component_pool import MANIFEST_FILE, schema_content
from examples.__main__ import packed_root
from tests.support.packing import packed_tree

REPOSITORY = Path(__file__).parents[2]


def test_minted_ids_have_the_time_a_random_part_and_the_name() -> None:
    moment = datetime(2026, 10, 23, 22, 6, 58, tzinfo=UTC)
    minted = mint_run_id("baseline", now=moment)
    assert minted.startswith("20261023T220658-") and minted.endswith("-baseline")
    assert is_run_id(minted) and check_run_id(minted) == minted
    assert len(minted.split("-")[1]) == 8
    assert len({mint_run_id() for _ in range(200)}) == 200
    for text in (
        "run",
        "20261023T220658-k3v9q2m7-.hidden",
        "20261023T220658-k3v9q2m7-..",
        "20261023T220658-k3v9q2m7-_arm",
        "20261023T220658-k3v9q2m7-",
        "20261023T220658-K3V9Q2M7",
        "20261023T220658-k3v9q2mi",  # i is not Crockford base32
        "20261399T220658-k3v9q2m7",  # no such date
        "20261023T220658-k3v9q2m7-" + "x" * 65,
    ):
        assert not is_run_id(text), text
        with pytest.raises(RunIdError):
            check_run_id(text)
    assert is_run_id("20261023T220658-k3v9q2m7-a.b_c-1")


def test_a_run_name_is_short_lowercase_text() -> None:
    assert check_name("arm-b.2_x") == "arm-b.2_x"
    for valid in ("a", "0", "a.", "a..b", "a" * 64):
        assert check_name(valid) == valid
        assert is_run_id(mint_run_id(valid))
    for bad in (
        "",
        ".",
        "..",
        ".hidden",
        "_arm",
        "-arm",
        "Arm",
        "C4_PH_FISH1",
        "a b",
        "a/b",
        "x" * 65,
    ):
        with pytest.raises(RunIdError):
            check_name(bad)
        with pytest.raises(RunIdError):
            mint_run_id(bad)


def test_source_names_carry_the_run_id_and_the_checkpoint_digest() -> None:
    run = "20261023T220658-k3v9q2m7"
    digest = "sha256:" + "ab" * 32
    name = checkpoint_file_name(run, digest)
    assert name == f"{run}.sha256-{'ab' * 32}.awere-ckpt"
    assert source_name(name) == (run, digest)
    assert source_name(f"{run}-arm.awere-run") == (f"{run}-arm", None)
    assert source_name("notes.awere-run") is None
    assert source_name(f"{run}.awere.txt") is None


def test_a_new_run_directory_is_minted_and_a_directory_ignores_other_entries(
    tmp_path: Path,
) -> None:
    experiment = Experiment.create(tmp_path / "exp", name="study")
    assert experiment.name == "study"
    (experiment.path / "notes.md").write_text("mine")
    (experiment.runs_directory / "scratch").mkdir()  # not a run: ignored
    run_id, directory = experiment.new_run_directory("arm")
    assert directory == experiment.runs_directory / run_id and directory.is_dir()
    assert is_run_id(run_id) and run_id.endswith("-arm")
    assert list(experiment.entries()) == []  # no store yet
    experiment.discard(directory)
    assert not directory.exists()
    with pytest.raises(Refused) as refused:
        experiment.new_run_directory("Not Valid")
    assert refused.value.refusal.code == "run_name_invalid"
    assert "1 to 64" in refused.value.refusal.why
    assert "a-z, 0-9" in refused.value.refusal.why
    assert "starting with a-z or 0-9" in refused.value.refusal.why
    with pytest.raises(Refused) as refused:
        experiment.run_directory("20261023T220658-k3v9q2m7")
    assert refused.value.refusal.code == "run_unknown"


def _roots() -> tuple[Path, ...]:
    """The packed examples (`awere-sdk pack` of each SDK project), and the packed test
    components."""
    return (
        packed_root(),
        packed_tree(REPOSITORY / "tests" / "support" / "conformance_components"),
        packed_tree(REPOSITORY / "tests" / "support" / "soak_components"),
    )


def _packages() -> list[Path]:
    return sorted(m.parent for root in _roots() for m in root.rglob(MANIFEST_FILE))


def test_every_in_tree_package_names_schemas_that_a_schema_package_beside_it_holds() -> (
    None
):
    """A component package carries no schema,
    and every schema its manifest names is built in or is in a schema package of its
    tree; the schema packages of the repository agree on every (id, version)."""
    from awere.base.schema import Version
    from awere.release.reader import checks_for_schemas
    from awere.schemas.builtin import builtin_document

    seen: dict[tuple[str, str], tuple[str, Path]] = {}
    for descriptor in sorted(
        {path for root in _roots() for path in root.rglob("awere-release.json")}
    ):
        checked = checks_for_schemas(descriptor.parent)
        assert checked.ok, (descriptor, checked.first_problem())
        for schema in checked.schemas():
            key = (schema.id, str(schema.version))
            first = seen.setdefault(key, (schema.digest, descriptor.parent))
            assert first[0] == schema.digest, (key, first[1], descriptor.parent)
    packages = _packages()
    assert len(packages) > 40
    for package in packages:
        assert schema_content(package) is None, package
        manifest = json.loads((package / MANIFEST_FILE).read_text())
        for reference in [
            manifest["config_schema"],
            *(p["schema"] for p in manifest["ports"]),
        ]:
            major, minor = (int(part) for part in reference["version"].split("."))
            if builtin_document(reference["id"], Version(major, minor)) is not None:
                continue
            assert (reference["id"], reference["version"]) in seen, (package, reference)
    assert (packed_root() / "turn-based" / "build" / "schemas").is_dir()


VECTORS = json.loads((REPOSITORY / "spec/vectors/experiment-1.json").read_text())


@pytest.mark.parametrize(
    "case", VECTORS["cases"], ids=[c["name"] for c in VECTORS["cases"]]
)
def test_discovery_vector(case: dict, tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    given = case["input"]

    for location in (parent, child):
        for relative, value in given.get(location.name, {}).items():
            path = location / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(value, dict):
                path.write_text(json.dumps(value))
            elif value == "directory":
                path.mkdir()
            elif value == "file":
                path.touch()
            elif value == "malformed":
                path.write_text("{")
            else:
                assert value == "link"
                path.symlink_to("absent")

    expected = case["expected"]
    selected = Experiment if given.get("explicit") else Experiment.discover
    before = sorted(tmp_path.rglob("*"))
    if "project" in expected:
        experiment = selected(child)
        assert experiment is not None and experiment.path.name == expected["project"]
        if "protect_data" in expected:
            assert experiment.protect_data is expected["protect_data"]
    elif not given.get("explicit") and case["name"] == "no-marker":
        assert selected(child) is None
    else:
        with pytest.raises(Refused) as caught:
            selected(child)
        refusal = caught.value.refusal
        assert refusal.code == expected["code"]
        if "fix" in expected:
            assert expected["fix"] in refusal.fix
        if "pointer" in expected:
            assert expected["pointer"] == refusal.pointer
    assert sorted(tmp_path.rglob("*")) == before


def test_legacy_marker_follows_a_link_to_a_regular_descriptor(tmp_path: Path) -> None:
    parent = Experiment.create(tmp_path / "parent")
    project = parent.path / "child"
    project.mkdir()
    (project / "descriptor").write_text('{"format":"awere.experiment","version":1}')
    (project / "experiment.json").symlink_to("descriptor")
    with pytest.raises(Refused) as caught:
        Experiment.discover(project)
    assert caught.value.refusal.code == "experiment_invalid"
    assert "descriptor belongs in .awere/" in caught.value.refusal.why


def test_init_repairs_only_an_absent_descriptor(tmp_path: Path) -> None:
    project = tmp_path / "study"
    root = project / ".awere"
    root.mkdir(parents=True)
    (project / "experiment.json").write_text("user's file")
    (root / "index.json").write_text("existing index")
    (root / ".gitignore").write_text("existing ignore file")
    (root / "components").mkdir()
    inode = (root / "components").stat().st_ino
    with pytest.raises(Refused) as caught:
        Experiment(project)
    assert caught.value.refusal.code == "experiment_invalid"
    assert "awere init" in caught.value.refusal.fix
    experiment = Experiment.create(project, name="repaired")
    assert experiment.name == "repaired"
    assert (project / "experiment.json").read_text() == "user's file"
    assert experiment.index_path.read_text() == "existing index"
    assert (root / ".gitignore").read_text() == "existing ignore file"
    assert (root / "components").stat().st_ino == inode
    assert experiment.runs_directory.is_dir()
    for text in ("{}", '{"format":"awere.experiment","version":1}'):
        descriptor = root / "experiment.json"
        descriptor.write_text(text)
        with pytest.raises(Refused) as caught:
            Experiment.create(project)
        assert caught.value.refusal.code == "experiment_exists"
        assert descriptor.read_text() == text


def test_directory_lock_uses_the_awere_inode_and_creates_no_files(
    tmp_path: Path,
) -> None:
    import os

    experiment = Experiment.create(tmp_path / "project")
    before = sorted(experiment.root.iterdir())
    descriptor = os.open(experiment.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with experiment.lock("shared"), experiment.lock("shared"):
            with pytest.raises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with experiment.lock("exclusive"):
            with pytest.raises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(descriptor)
    assert sorted(experiment.root.iterdir()) == before


@pytest.mark.parametrize(
    "held,requested",
    [("exclusive", "shared"), ("shared", "exclusive"), ("exclusive", "exclusive")],
)
def test_async_lock_refuses_conflicting_sync_reentry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: LockMode, requested: LockMode
) -> None:
    experiment = Experiment.create(tmp_path / "project")
    alias = tmp_path / "alias"
    alias.symlink_to(experiment.path)
    same_experiment = Experiment(alias)
    flock = fcntl.flock

    def fail_instead_of_blocking(descriptor: int, operation: int) -> None:
        # A regression would block the event loop and prevent pytest from exiting.
        try:
            flock(descriptor, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            pytest.fail("a conflicting request reached flock")

    monkeypatch.setattr(fcntl, "flock", fail_instead_of_blocking)

    async def reenter() -> None:
        async with experiment.async_lock(held):
            with pytest.raises(Refused) as caught, same_experiment.lock(requested):
                pytest.fail("the conflicting lock was granted")
            refusal = caught.value.refusal
            assert refusal.code == "experiment_lock_conflict"
            assert refusal.refusal_class == RefusalClass.ENGINEERING
            assert f"already holds the {held} lock" in refusal.why
        with same_experiment.lock(requested):
            pass

    asyncio.run(reenter())


def test_racing_init_does_not_replace_the_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.experiment import directory

    original = directory.rename_new

    def raced(source: Path, target: Path) -> None:
        target.symlink_to("someone-elses-marker")
        original(source, target)

    project = tmp_path / "project"
    monkeypatch.setattr(directory, "rename_new", raced)
    with pytest.raises(Refused) as caught:
        Experiment.create(project)
    assert caught.value.refusal.code == "experiment_exists"
    (marker,) = project.iterdir()
    assert marker.name == ".awere" and marker.readlink() == Path("someone-elses-marker")


def test_new_entries_are_published_without_the_no_replace_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.experiment import layout
    from tests.support.no_flag_rename import FlaglessLibc

    monkeypatch.setattr(layout.ctypes, "CDLL", FlaglessLibc)
    file, tree = tmp_path / "file", tmp_path / "tree"
    file.write_text("new")
    tree.mkdir()
    (tree / "a").write_text("new")
    layout.rename_new(file, tmp_path / "file-out")
    layout.rename_new(tree, tmp_path / "tree-out")
    assert (tmp_path / "file-out").read_text() == "new" and not file.exists()
    assert (tmp_path / "tree-out/a").read_text() == "new" and not tree.exists()

    file.write_text("newer")
    dangling = tmp_path / "dangling"
    dangling.symlink_to("nowhere")
    for taken in (tmp_path / "file-out", tmp_path / "tree-out", dangling):
        with pytest.raises(FileExistsError):
            layout.rename_new(file, taken)
    assert file.read_text() == "newer"
    assert (tmp_path / "file-out").read_text() == "new"


def test_a_directory_that_appears_in_the_meantime_is_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.experiment import layout
    from tests.support.no_flag_rename import FlaglessLibc

    monkeypatch.setattr(layout.ctypes, "CDLL", FlaglessLibc)
    monkeypatch.setattr(layout, "entry_mode", lambda path: None)
    source, target = tmp_path / "source", tmp_path / "target"
    for directory in (source, target):
        directory.mkdir()
        (directory / "name").write_text(directory.name)
    with pytest.raises(FileExistsError):
        layout.rename_new(source, target)
    assert (target / "name").read_text() == "target"


def test_init_and_install_work_without_the_no_replace_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.cli import main
    from awere.experiment import layout
    from tests.support.no_flag_rename import FlaglessLibc, _Rename

    release = packed_root() / "turn-based" / "build"
    monkeypatch.setattr(layout.ctypes, "CDLL", FlaglessLibc)
    _Rename.calls = 0
    study = str(tmp_path / "study")
    assert main(["init", study]) == 0
    assert main(["init", study]) == 2
    assert main(["install", str(release), "-e", study]) == 0
    assert main(["install", str(release), "-e", study]) == 0
    assert "unchanged" in capsys.readouterr().out
    assert _Rename.calls > 3

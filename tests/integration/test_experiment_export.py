"""The experiment export and its load (S7 7.4.9, S11 11.3.3), over real hosts.

One experiment directory is made once: a run with checkpoints, a rerun of it, a run derived
from a checkpoint, and an imported run export in `sources/`. `export experiment` writes it
as one file and `load` creates a new directory from the file, whose runs are ordinary local
runs.
"""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import stat
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.store import thaw
from awere.base.canonical import canonical_bytes
from awere.base.tar import Entry, write_tar
from awere.export.container import MANIFEST_SEGMENT_RECORDS  # noqa: F401
from awere.export.experiment_export import package_member_prefix
from awere.framework_digest import framework_digest
from awere.package.content import PackedContent, content_digest
from awere.package.layout import check_names
from awere.values.common import Sha256Digest
from tests.integration.test_cli import (
    AGENT,
    KEY,
    SCHEMAS,
    Base,
    call,
    new_experiment,
    refusal_code,
    run_ids,
)

pytestmark = pytest.mark.integration


class Source:
    """A directory with every kind of content the export carries."""

    def __init__(self, root: Path, base: Base) -> None:
        self.experiment = root / "experiment"
        shutil.copytree(base.experiment, self.experiment)
        self.base = base.run
        again = call("rerun", self.base, "-e", self.experiment, "--json")
        assert again.status == 0, again.err
        self.again = again.document["run_id"]
        derived = call(
            "derive", self.base, "-e", self.experiment, "cp-1-1",
            "--name", "arm", "--json",
        )  # fmt: skip
        assert derived.status == 0, derived.err
        self.derived = derived.document["run_id"]
        # A source: the run export of a run of another directory, imported here.
        other = new_experiment(root / "other", base.example / SCHEMAS)
        started = call("run", base.spec, "-e", other, "--seed", "5", "--json")
        assert started.status == 0, started.err
        self.imported = started.document["run_id"]
        self.file = root / "imported.awere-run"
        assert (
            call("export", "run", self.imported, "-e", other, "--out", self.file).status
            == 0
        )
        assert call("import", self.file, "-e", self.experiment).status == 0
        self.note = root / "notes.txt"
        self.note.write_text("lab notes\n")
        self.directory = root / "analysis"
        (self.directory / "plots").mkdir(parents=True)
        (self.directory / "plots" / "a.py").write_text(
            "raise SystemExit('never run')\n"
        )
        (self.directory / "plots" / "run.sh").write_text("exit 1\n")
        (self.directory / "plots" / "run.sh").chmod(0o755)
        self.export = root / "experiment.awere-exp"
        exported = call(
            "export", "experiment", "-e", self.experiment, "--out", self.export,
            "--attach", self.note, "--attach", self.directory, "--json",
        )  # fmt: skip
        assert exported.status == 0, exported.err
        self.exported = exported.document


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Base:
    return Base(tmp_path_factory.mktemp("exp-base"))


@pytest.fixture(scope="module")
def source(base: Base, tmp_path_factory: pytest.TempPathFactory) -> Source:
    return Source(tmp_path_factory.mktemp("exp-source"), base)


def pool(experiment: Path) -> list[str]:
    return sorted(
        path.name for path in (experiment / ".awere" / "components").iterdir()
    )


def members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as container:
        return {name: container.read(name) for name in container.namelist()}


def rewrite(path: Path, content: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as container:
        for name, data in content.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            container.writestr(info, data)
    return path


def reseal(content: dict[str, bytes], change: Any) -> None:
    """Change the manifest content and recompute its root, like a forger could."""
    root = json.loads(content["experiment-export.json"])
    change(root["content"])
    root["content_root"] = Sha256Digest.from_bytes(
        canonical_bytes(root["content"])
    ).value
    content["experiment-export.json"] = canonical_bytes(root)


# The export ---------------------------------------------------------------------------


def test_the_export_document_and_the_container(source: Source) -> None:
    document = source.exported
    assert (
        document["format"] == "awere.cli.export"
        and document["kind"] == "experiment_export"
    )
    assert document["path"] == str(source.export)
    assert document["runs"] == sorted([source.base, source.again, source.derived])
    assert document["sources"] == [f"{source.imported}.awere-run"]
    assert document["attachments"] == [
        "analysis/plots/a.py",
        "analysis/plots/run.sh",
        "notes.txt",
    ]
    assert document["packages"] == sorted(
        "sha256:" + name.removeprefix("sha256-") for name in pool(source.experiment)
    )
    found = members(source.export)
    root = json.loads(found["experiment-export.json"])
    assert root["format"] == "awere.experiment-export" and root["version"] == 1
    assert root["content_root"] == document["content_root"]
    assert root["content"]["experiment"] == {"name": "cli"}
    names = set(found)
    assert {f"runs/{run}.awere-run" for run in document["runs"]} <= names
    assert f"sources/{source.imported}.awere-run" in names
    assert "attachments/notes.txt" in names

    # Each pool package is carried as its files: the manifest, the bundle and the
    # scenario that an SDK package carries, each
    # the pool's bytes.
    def files(package: Path) -> list[str]:
        return sorted(path.name for path in package.iterdir())

    for entry in root["content"]["components"]:
        prefix = "components/" + entry["package_digest"].replace(":", "-")
        pooled = files(source.experiment / ".awere" / prefix)
        assert {"bundle.tar", "manifest.json"} <= set(pooled)
        assert [item["path"] for item in entry["files"]] == pooled
        assert all(set(item) == {"path", "digest", "size"} for item in entry["files"])
        for name in pooled:
            assert (
                found[f"{prefix}/{name}"]
                == (source.experiment / ".awere" / prefix / name).read_bytes()
            )
    assert {name for name in names if name.startswith("components/")} == {
        f"components/{package}/{name}"
        for package in pool(source.experiment)
        for name in files(source.experiment / ".awere" / "components" / package)
    }
    # Sources and attachments are carried byte for byte.
    assert found[f"sources/{source.imported}.awere-run"] == source.file.read_bytes()
    assert found["attachments/notes.txt"] == b"lab notes\n"


def test_every_run_member_is_an_ordinary_run_export_of_one_run(source: Source) -> None:
    with zipfile.ZipFile(source.export) as container:
        for run in (source.base, source.again, source.derived):
            nested = Path(source.export.parent / f"{run}.awere-run")
            nested.write_bytes(container.read(f"runs/{run}.awere-run"))
            content = json.loads(members(nested)["run-export.json"])["content"]
            assert content["run"]["run_id"] == run and "runs" not in content
            assert call("read", "summary", "--path", nested, "--json").status == 0


def test_the_export_refuses_what_it_cannot_carry(
    source: Source, tmp_path: Path
) -> None:
    e = ("-e", source.experiment)
    out = tmp_path / "x.awere-exp"
    assert refusal_code(call("export", "experiment", *e, "--out", source.export)) == (
        "output_exists"
    )
    missing = tmp_path / "none"
    assert refusal_code(
        call("export", "experiment", *e, "--out", out, "--attach", missing)
    ) == ("attachment_invalid")
    link = tmp_path / "link"
    os.symlink(source.note, link)
    assert refusal_code(
        call("export", "experiment", *e, "--out", out, "--attach", link)
    ) == ("attachment_invalid")
    twin = tmp_path / "other"
    twin.mkdir()
    (twin / "notes.txt").write_text("another\n")
    refused = call(
        "export", "experiment", *e, "--out", out, "--attach", source.note,
        "--attach", twin / "notes.txt",
    )  # fmt: skip
    assert refusal_code(refused) == "attachment_invalid"
    assert not out.exists()
    assert not (tmp_path / ".awere-scratch-export").exists()


def test_the_export_refuses_a_renamed_run_and_a_modified_package(
    source: Source, tmp_path: Path
) -> None:
    copy = tmp_path / "copy"
    shutil.copytree(source.experiment, copy)
    out = tmp_path / "x.awere-exp"
    (copy / ".awere" / "runs" / source.base).rename(copy / ".awere" / "runs" / "moved")
    assert (
        refusal_code(call("export", "experiment", "-e", copy, "--out", out))
        == "run_renamed"
    )
    (copy / ".awere" / "runs" / "moved").rename(copy / ".awere" / "runs" / source.base)
    package = copy / ".awere" / "components" / pool(copy)[0]
    shutil.copytree(package, tmp_path / "keep")
    (package / "stray.py").write_text("x = 1\n")
    assert refusal_code(call("export", "experiment", "-e", copy, "--out", out)) == (
        "package_modified"
    )
    assert not out.exists()


# The load -----------------------------------------------------------------------------


def test_load_creates_a_directory_whose_runs_are_ordinary_local_runs(
    source: Source, tmp_path: Path
) -> None:
    into = tmp_path / "loaded"
    loaded = call("init", into, "--from", source.export, "--json")
    assert loaded.status == 0, loaded.err
    document = loaded.document
    assert document["format"] == "awere.cli.init" and document["path"] == str(into)
    assert document["content_root"] == source.exported["content_root"]
    assert document["name"] == "cli"
    assert document["runs"] == source.exported["runs"]
    assert document["attachments"] == source.exported["attachments"]
    assert (
        json.loads((into / ".awere" / "experiment.json").read_text())["name"] == "cli"
    )
    assert run_ids(into) == sorted([source.base, source.again, source.derived])
    assert pool(into) == pool(source.experiment)
    for package in pool(into):  # each placed as the pool places a package
        placed = into / ".awere" / "components" / package
        assert sorted(path.name for path in placed.iterdir()) == sorted(
            path.name
            for path in (
                source.experiment / ".awere" / "components" / package
            ).iterdir()
        )
        assert {"bundle.tar", "manifest.json"} <= {
            path.name for path in placed.iterdir()
        }
        for path in placed.iterdir():
            original = source.experiment / ".awere" / "components" / package / path.name
            assert path.read_bytes() == original.read_bytes()
            assert stat.S_IMODE(path.stat().st_mode) == 0o444
    assert (
        into / ".awere" / "sources" / f"{source.imported}.awere-run"
    ).read_bytes() == source.file.read_bytes()
    assert (
        stat.S_IMODE(
            (into / ".awere" / "sources" / f"{source.imported}.awere-run")
            .stat()
            .st_mode
        )
        == 0o444
    )
    # Attachments are never unpacked; nothing but the experiment's own entries exists.
    assert {p.name for p in into.iterdir()} == {".awere"}
    assert {p.name for p in (into / ".awere").iterdir()} == {
        ".gitignore",
        "imported",
        "index.json",
        "data",
        "experiment.json",
        "components",
        "schemas",
        "runs",
        "sources",
    }
    assert not any(into.rglob("notes.txt")) and not any(into.rglob("a.py"))
    assert not list(tmp_path.glob(".awere-load-*"))


def test_loaded_runs_read_like_the_originals(source: Source, tmp_path: Path) -> None:
    into = tmp_path / "loaded"
    assert call("init", into, "--from", source.export).status == 0
    for run in (source.base, source.again, source.derived):
        before = call(
            "read", "summary", run, "-e", source.experiment, "--json"
        ).document
        after = call("read", "summary", run, "-e", into, "--json").document
        assert before == after
        for command in ("trajectory", "records", "evidence"):
            first = call("read", command, run, "-e", source.experiment, "--jsonl").out
            second = call("read", command, run, "-e", into, "--jsonl").out
            assert first == second, command
    rerun = call("read", "summary", source.again, "-e", into, "--json").document
    assert rerun["rerun_of"]["run_id"] == source.base
    assert rerun["framework_digest"] == framework_digest()
    derived = call("read", "summary", source.derived, "-e", into, "--json").document
    assert derived["origin"]["source_run_id"] == source.base
    assert "randomness" not in derived["origin"] and derived["origin"]["version"] == 1
    assert "source_checkpoint_object" in derived["origin"]
    lineage = call("read", "lineage", source.derived, "-e", into, "--json").document
    assert lineage["partial"] is False
    assert [level["origin"]["source_run_id"] for level in lineage["levels"]] == [
        source.base
    ]


def test_a_loaded_run_can_be_restored_derived_rerun_and_exported_again(
    source: Source, base: Base, tmp_path: Path
) -> None:
    into = tmp_path / "loaded"
    assert call("init", into, "--from", source.export).status == 0
    allow = "--allow-no-sandbox"
    for args in (
        ("run", base.spec),
        ("restore", source.base, "cp-1-1"),
        ("derive", source.base, "cp-1-1"),
        ("rerun", source.imported),
    ):
        rejected = call(*args, "-e", into, "--json")
        assert refusal_code(rejected) == "sandbox_required"
        assert (
            allow in rejected.out
            and "files" in rejected.out
            and "network" in rejected.out
        )
    started = call("run", base.spec, "-e", into, allow, "--json")
    assert started.status == 0, started.err or started.out
    assert refusal_code(call("run", base.spec, "-e", into)) == "sandbox_required"
    restored = call("restore", source.base, "-e", into, "cp-1-1", allow, "--json")
    assert restored.status == 0, restored.err
    derived = call(
        "derive",
        source.base,
        "-e",
        into,
        "cp-1-2",
        "--name",
        "more",
        allow,
        "--json",
    )
    assert derived.status == 0, derived.err
    again = call(
        "rerun", source.imported, "-e", into, "--name", "viaimport", allow, "--json"
    )
    assert again.status == 0, again.err
    exported = tmp_path / "again.awere-run"
    assert call("export", "run", source.base, "-e", into, "--out", exported).status == 0
    assert (
        call("read", "summary", "--path", exported, "--json").document["run_id"]
        == source.base
    )
    # The whole loaded directory exports and loads again.
    second = tmp_path / "second.awere-exp"
    assert call("export", "experiment", "-e", into, "--out", second).status == 0
    assert call("init", tmp_path / "again", "--from", second).status == 0
    assert call("gc", "-e", into, "--json").document["packages"] == []


@pytest.mark.parametrize("operation", ["rerun", "derive"])
def test_a_start_directly_from_an_imported_run_needs_its_own_debug_consent(
    source: Source, base: Base, tmp_path: Path, operation: str
) -> None:
    into = new_experiment(tmp_path / "own", base.example / SCHEMAS)
    assert call("install", base.example / SCHEMAS, "-e", into).status == 0
    assert call("import", source.file, "-e", into).status == 0
    checkpoint = ("cp-1-1",) if operation == "derive" else ()
    selection = (operation, source.imported, *checkpoint, "-e", into, "--json")
    for mode in ((), ("--plan",)):
        assert refusal_code(call(*selection, *mode)) == "sandbox_required"
    started = call(*selection, "--allow-no-sandbox")
    assert started.status == 0, started.err or started.out
    later = call("rerun", started.document["run_id"], "-e", into, "--json")
    assert later.status == 0, later.err or later.out
    assert refusal_code(call(*selection)) == "sandbox_required"


def test_trusted_load_treats_the_experiment_as_own_but_preserves_imported_sources(
    source: Source, tmp_path: Path
) -> None:
    into = tmp_path / "trusted"
    assert call("init", into, "--from", source.export, "--trusted").status == 0
    assert not (into / ".awere/imported").exists()
    assert call("rerun", source.base, "-e", into).status == 0
    assert (
        refusal_code(call("rerun", source.imported, "-e", into)) == "sandbox_required"
    )
    usage = call("init", tmp_path / "plain", "--trusted")
    assert usage.status == 64 and "--trusted requires --from FILE" in usage.err


def _consent_spec(base: Base, tmp_path: Path, **members: Any) -> Path:
    """Copy the example and add test declarations to its inert agent manifest."""
    example = tmp_path / "consent"
    shutil.copytree(base.example, example)
    manifest_path = example / AGENT / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest_path.write_bytes(canonical_bytes({**manifest, **members}))
    return example / base.spec.name


def test_imported_data_paths_need_individual_consent(
    source: Source, base: Base, tmp_path: Path
) -> None:
    spec = _consent_spec(
        base,
        tmp_path,
        data={
            key: {"mount": key, "mode": "ro", "bound": True}
            for key in ("first", "second", "inside")
        },
    )
    document = json.loads(spec.read_bytes())
    outside = tmp_path / "outside data"
    outside.mkdir()
    second = tmp_path / "other data"
    second.mkdir()

    imported_run = new_experiment(tmp_path / "own", base.example / SCHEMAS)
    loaded = tmp_path / "loaded"
    assert call("init", loaded, "--from", source.export).status == 0
    for target in (loaded, imported_run):
        inside = target / "inside"
        inside.mkdir()
        link = target / "link"
        link.symlink_to(outside, target_is_directory=True)
        for instance in document["instances"].values():
            if instance["component"] == "agent":
                instance["data_bindings"] = {
                    "first": {"path": str(link)},
                    "second": {"path": str(second)},
                    "inside": {"path": str(inside)},
                }
        spec.write_bytes(canonical_bytes(document))
        if target == imported_run:
            origin = new_experiment(tmp_path / "origin", base.example / SCHEMAS)
            started = call("run", spec, "-e", origin, "--json")
            assert started.status == 0, started.err or started.out
            run = started.document["run_id"]
            exported = tmp_path / "paths.awere-run"
            assert (
                call("export", "run", run, "-e", origin, "--out", exported).status == 0
            )
            assert call("install", spec.parent / AGENT, "-e", target).status == 0
            assert call("install", base.example / SCHEMAS, "-e", target).status == 0
            assert call("import", exported, "-e", target).status == 0
            commands = (("rerun", run), ("derive", run, "cp-1-1"))
        else:
            commands = (("run", spec),)

        for command in commands:
            args = (*command, "-e", target, "--allow-no-sandbox", "--json")
            for mode in ((), ("--plan",)):
                refused = call(*args, *mode)
                assert refusal_code(refused) == "path_consent_required"
                reason = refused.document["refusals"][0]
                assert str(outside) in reason["why"] and str(second) in reason["why"]
                assert str(inside) not in reason["why"]
                assert reason["fix"].count("--allow-path") == 2
            partial = call(*args, "--allow-path", link)
            assert refusal_code(partial) == "path_consent_required"
            assert partial.document["refusals"][0]["fix"].count("--allow-path") == 1
            allowed = (*args, "--allow-path", link, "--allow-path", second)
            assert call(*allowed, "--plan").status == 0
            started = call(*allowed)
            assert started.status == 0, started.err or started.out
            assert refusal_code(call(*args)) == "path_consent_required"
            if target == imported_run:
                later = call("rerun", started.document["run_id"], "-e", target)
                assert later.status == 0, later.err or later.out


def test_imported_setups_require_a_missing_image_to_be_installed(
    source: Source, base: Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.image import registry
    from awere.image.operations import import_file
    from awere.image.store import Store
    from awere.launch.local import LocalProcessLauncher
    from awere.sandbox import planning
    from tests.support.image_fixtures import build_image, file, tar_bytes, write_layout
    from tests.unit.test_sandbox_planning import Stand

    def unexpected_contact(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("the fake registry was contacted")

    monkeypatch.setattr(registry.Client, "_dial", unexpected_contact)
    image = build_image([tar_bytes([file("x")])])
    reference = "registry.invalid/consent:fixture"
    spec = _consent_spec(
        base, tmp_path, image={"digest": image.manifest_digest, "reference": reference}
    )
    document = json.loads(spec.read_bytes())
    for instance in document["instances"].values():
        if instance["component"] == "agent":
            instance["isolation"] = "L2"
    spec.write_bytes(canonical_bytes(document))

    # Record the example with a stand-in for the L2 backend. The source lock
    # and all planning are real. Only known test hosts are launched at debug.
    original_start = LocalProcessLauncher.start

    async def start(self, spec, bootstrap):
        return await original_start(self, replace(spec, sandbox=None), bootstrap)

    monkeypatch.setattr(LocalProcessLauncher, "start", start)
    monkeypatch.setattr(planning, "BACKENDS", (Stand,))
    monkeypatch.setattr(
        planning, "_preflight", lambda *_: planning.ProbeOutcome(image.manifest_digest)
    )
    store = Store(tmp_path / "images")
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(store.root))
    layout = write_layout(tmp_path / "layout", [image])
    import_file(store, layout)
    origin = new_experiment(tmp_path / "origin", base.example / SCHEMAS)
    started = call("run", spec, "-e", origin, "--json")
    assert started.status == 0, started.err or started.out
    run = started.document["run_id"]
    exported = tmp_path / "image.awere-run"
    assert call("export", "run", run, "-e", origin, "--out", exported).status == 0

    own = new_experiment(tmp_path / "own", base.example / SCHEMAS)
    assert call("install", spec.parent / AGENT, "-e", own).status == 0
    assert call("install", base.example / SCHEMAS, "-e", own).status == 0
    assert call("import", exported, "-e", own).status == 0
    loaded = tmp_path / "loaded"
    assert call("init", loaded, "--from", source.export).status == 0

    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "empty-images"))
    commands = (
        ("run", spec, "-e", loaded),
        ("rerun", run, "-e", own),
        ("derive", run, "cp-1-1", "-e", own),
    )
    for command in commands:
        for mode in ((), ("--plan",)):
            rejected = call(*command, "--allow-no-sandbox", "--json", *mode)
            assert refusal_code(rejected) == "image_install_required"
            reason = rejected.document["refusals"][0]
            assert "registry.invalid" in reason["why"]
            assert image.manifest_digest in reason["why"]
            assert f"awere install {reference}@{image.manifest_digest}" in reason["fix"]
    assert call("install", layout).status == 0
    plan_flags = (
        "--plan",
        "--json",
        "--backend",
        "bubblewrap",
        "--allow-environment-mismatch",
    )
    for command in (*commands, ("restore", run, "cp-1-1", "-e", origin)):
        plan = call(*command, "--allow-no-sandbox", *plan_flags)
        assert plan.status == 0, plan.err or plan.out
        assert {
            k: v["isolation"] for k, v in plan.document["lock"]["instances"].items()
        } == {
            "fast": "L2",
            "slow": "L2",
            "world": "debug",
        }
    child = call("rerun", run, "-e", own, "--allow-no-sandbox", "--json")
    assert child.status == 0, child.err or child.out
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "another-empty-store"))
    plan = call("rerun", child.document["run_id"], "-e", own, "--plan", "--json")
    assert plan.status == 0, plan.err or plan.out
    assert any(
        "the start downloads it" in check for check in plan.document["not_checked"]
    )


def test_load_goes_into_an_empty_directory_and_refuses_a_used_one(
    source: Source, tmp_path: Path
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert call("init", empty, "--from", source.export).status == 0
    assert (
        refusal_code(call("init", empty, "--from", source.export))
        == "experiment_exists"
    )
    used = tmp_path / "used"
    used.mkdir()
    (used / "mine.txt").write_text("keep")
    assert (
        refusal_code(call("init", used, "--from", source.export)) == "experiment_exists"
    )
    assert (used / "mine.txt").read_text() == "keep"
    nowhere = tmp_path / "a" / "b"
    assert (
        refusal_code(call("init", nowhere, "--from", source.export)) == "output_invalid"
    )


# Damaged and foreign files --------------------------------------------------------------


def refused_load(
    path: Path, tmp_path: Path, code: str = "experiment_export_unreadable"
) -> None:
    into = tmp_path / "into"
    assert refusal_code(call("init", into, "--from", path)) == code
    assert not into.exists()
    assert not list(tmp_path.glob(".awere-load-*"))


def test_a_changed_member_is_found_whatever_it_is(
    source: Source, tmp_path: Path
) -> None:
    for prefix in (
        "runs/",
        "components/",
        f"sources/{source.imported}",
        "attachments/notes",
    ):
        content = members(source.export)
        name = next(n for n in content if n.startswith(prefix))
        content[name] = content[name][:-1] + bytes([content[name][-1] ^ 1])
        damaged = rewrite(tmp_path / "damaged.awere-exp", content)
        refused_load(damaged, tmp_path)
        damaged.unlink()


def test_a_member_that_is_missing_or_extra_is_found(
    source: Source, tmp_path: Path
) -> None:
    content = members(source.export)
    del content["attachments/notes.txt"]
    refused_load(rewrite(tmp_path / "a.awere-exp", content), tmp_path)
    content = members(source.export)
    content["attachments/extra.txt"] = b"not listed"
    refused_load(rewrite(tmp_path / "b.awere-exp", content), tmp_path)


def test_the_manifest_cannot_be_changed_without_the_root(
    source: Source, tmp_path: Path
) -> None:
    content = members(source.export)
    root = json.loads(content["experiment-export.json"])
    root["content"]["experiment"] = {"name": "forged"}
    content["experiment-export.json"] = canonical_bytes(root)
    refused_load(rewrite(tmp_path / "root.awere-exp", content), tmp_path)


def test_a_manifest_that_is_not_canonical_json_or_not_an_object_is_refused(
    source: Source, tmp_path: Path
) -> None:
    for number, text in enumerate((b"{ not json", b"[1, 2]", b'{"format": 1}', b"")):
        content = members(source.export)
        content["experiment-export.json"] = text
        refused_load(rewrite(tmp_path / f"m{number}.awere-exp", content), tmp_path)


def test_a_package_whose_files_do_not_have_its_digest_is_refused(
    source: Source, tmp_path: Path
) -> None:
    content = members(source.export)

    def forge(body: dict[str, Any]) -> None:
        package = body["components"][0]
        data = b"# forged\n"
        member = f"components/sha256-{package['package_digest'].removeprefix('sha256:')}/{package['files'][0]['path']}"
        content[member] = data
        package["files"][0]["digest"] = Sha256Digest.from_bytes(data).value
        package["files"][0]["size"] = len(data)

    reseal(content, forge)
    refused_load(rewrite(tmp_path / "pkg.awere-exp", content), tmp_path)


def _forged_package(
    content: dict[str, bytes],
    body: dict[str, Any],
    manifest: dict[str, Any],
    extra: dict[str, bytes],
) -> None:
    """Add to the export a package that a forger made from its first one: `manifest`
    and `extra` files, under the package digest those files really have."""
    first = body["components"][0]
    old = package_member_prefix(first["package_digest"])
    files = {item["path"]: content[old + item["path"]] for item in first["files"]}
    files["manifest.json"] = json.dumps(manifest).encode()
    files.update(extra)
    layout = check_names("the forged package", sorted(files))
    digest = content_digest(PackedContent(layout, lambda name: io.BytesIO(files[name])))
    prefix = package_member_prefix(digest)
    for path, data in files.items():
        content[prefix + path] = data
    entry = {
        "package_digest": digest,
        "files": [
            {
                "path": path,
                "digest": Sha256Digest.from_bytes(data).value,
                "size": len(data),
            }
            for path, data in sorted(files.items())
        ],
    }
    body["components"] = sorted(
        [*body["components"], entry], key=lambda item: item["package_digest"]
    )


def test_a_package_whose_data_parts_differ_from_its_manifest_is_refused(
    source: Source, tmp_path: Path
) -> None:
    """The export checks a package's data parts against its
    manifest as a pool does, even when the files have the package's digest."""
    original = members(source.export)
    first = json.loads(original["experiment-export.json"])["content"]["components"][0]
    manifest = json.loads(
        original[package_member_prefix(first["package_digest"]) + "manifest.json"]
    )
    part = io.BytesIO()
    write_tar(part, [Entry("README.md", False, b"# x\n")])
    for number, (declared, extra) in enumerate(
        (
            ({"x": {"mount": "data/x"}}, {}),  # declared, but no part
            ({}, {"data/x.tar": part.getvalue()}),  # a part, but not declared
        )
    ):
        content = members(source.export)
        changed = {**manifest, "data": declared} if declared else manifest
        reseal(content, lambda body: _forged_package(content, body, changed, extra))
        refused_load(rewrite(tmp_path / f"data{number}.awere-exp", content), tmp_path)


def test_an_unknown_version_and_foreign_files_are_refused(
    source: Source, tmp_path: Path
) -> None:
    content = members(source.export)
    root = json.loads(content["experiment-export.json"])
    root["version"] = 3
    content["experiment-export.json"] = canonical_bytes(root)
    refused_load(
        rewrite(tmp_path / "v3.awere-exp", content),
        tmp_path,
        "version_unsupported",
    )
    assert call("init", tmp_path / "x", "--from", tmp_path / "v3.awere-exp").err
    run_export = tmp_path / "run.awere-run"
    assert (
        call(
            "export", "run", source.base, "-e", source.experiment, "--out", run_export
        ).status
        == 0
    )
    refused_load(run_export, tmp_path)
    plain = tmp_path / "plain.zip"
    with zipfile.ZipFile(plain, "w") as container:
        container.writestr("a.txt", "x")
    refused_load(plain, tmp_path)
    junk = tmp_path / "junk"
    junk.write_bytes(b"not a zip")
    refused_load(junk, tmp_path)


def test_an_experiment_export_is_not_a_run_export_or_a_source(
    source: Source, tmp_path: Path
) -> None:
    other = new_experiment(tmp_path / "other")
    assert (
        refusal_code(call("import", source.export, "-e", other))
        == "experiment_export_needs_init"
    )
    assert (
        refusal_code(call("read", "summary", "--path", source.export))
        == "experiment_export_needs_init"
    )


def replace_member(content: dict[str, bytes], member: str, data: bytes) -> None:
    """Put `data` in `member` and make the manifest list it with the right digest and
    size, like a forger who keeps the container consistent."""

    def change(body: dict[str, Any]) -> None:
        for group in ("runs", "sources"):
            for entry in body[group]:
                if entry["path"] == member:
                    entry["digest"] = Sha256Digest.from_bytes(data).value
                    entry["size"] = len(data)

    content[member] = data
    reseal(content, change)


def test_a_source_that_holds_another_run_is_refused_at_load(
    source: Source, tmp_path: Path
) -> None:
    other = tmp_path / "other.awere-run"
    assert (
        call(
            "export", "run", source.base, "-e", source.experiment, "--out", other
        ).status
        == 0
    )
    content = members(source.export)
    replace_member(content, f"sources/{source.imported}.awere-run", other.read_bytes())
    forged = rewrite(tmp_path / "forged.awere-exp", content)
    into = tmp_path / "into"
    refused = call("init", into, "--from", forged)
    assert refusal_code(refused) == "experiment_export_unreadable"
    assert f"sources/{source.imported}.awere-run" in refused.err
    assert f"holds run {source.base}" in refused.err
    assert not into.exists() and not list(tmp_path.glob(".awere-load-*"))


def test_a_source_that_is_not_a_run_export_is_refused_at_load(
    source: Source, tmp_path: Path
) -> None:
    content = members(source.export)
    replace_member(content, f"sources/{source.imported}.awere-run", b"garbage")
    forged = rewrite(tmp_path / "garbage.awere-exp", content)
    refused_load(forged, tmp_path)


def test_a_source_file_named_for_another_run_is_refused_when_it_is_used(
    source: Source, tmp_path: Path
) -> None:
    directory = tmp_path / "directory"
    assert call("init", directory, "--from", source.export).status == 0
    sources = directory / ".awere" / "sources"
    real = sources / f"{source.imported}.awere-run"
    other = tmp_path / "other.awere-run"
    assert (
        call(
            "export", "run", source.base, "-e", source.experiment, "--out", other
        ).status
        == 0
    )
    real.chmod(0o644)
    real.write_bytes(other.read_bytes())
    for argv in (
        ("read", "summary", source.imported, "-e", directory),
        ("rerun", source.imported, "-e", directory),
        ("derive", source.imported, "-e", directory, "cp-1-1"),
    ):
        assert refusal_code(call(*argv)) == "source_renamed", argv
    assert run_ids(directory) == sorted([source.base, source.again, source.derived])


def test_a_checkpoint_file_source_must_hold_the_checkpoint_its_name_says(
    tmp_path: Path,
) -> None:
    from awere import runs
    from awere.experiment.directory import Experiment
    from tests.support.run_fixture import paged_run

    original = Experiment.create(tmp_path / "original")
    run_id, directory = original.new_run_directory("source")
    paged_run(directory, run_id, checkpoints=1)
    with runs.open_run(directory) as history:
        checkpoint = history.checkpoints()[0]
    file = tmp_path / "cp.awere-ckpt"
    runs.export(directory, file, checkpoint=checkpoint.name)
    project = Experiment.create(tmp_path / "project")
    project.import_path(file)
    honest = tmp_path / "checkpoint-only.awere-exp"
    exported = call("export", "experiment", "-e", project.path, "--out", honest)
    assert exported.status == 0, exported.err
    loaded = call("init", tmp_path / "ok", "--from", honest)
    assert loaded.status == 0, loaded.err

    content = members(honest)
    (member,) = [path for path in content if path.startswith("sources/")]
    wrong = f"sources/{run_id}.sha256-{'0' * 64}.awere-ckpt"
    content[wrong] = content.pop(member)
    reseal(content, lambda body: body["sources"][0].update(path=wrong))
    lying = rewrite(tmp_path / "wrong-digest.awere-exp", content)
    refused = call("init", tmp_path / "bad", "--from", lying)
    assert refusal_code(refused) == "experiment_export_unreadable"
    assert "holds the checkpoint" in refused.err
    assert not (tmp_path / "bad").exists()
    assert not list(tmp_path.glob(".awere-load-*"))


def test_a_checkpoint_file_name_needs_a_whole_digest() -> None:
    from awere.experiment.directory import source_name

    run_id = "20261023T220658-k3v9q2m7"
    good = f"{run_id}.sha256-{'a' * 64}.awere-ckpt"
    assert source_name(good) == (run_id, "sha256:" + "a" * 64)
    for bad in (
        f"{run_id}.sha256-{'a' * 63}.awere-ckpt",
        f"{run_id}.sha256-{'g' * 64}.awere-ckpt",
        f"{run_id}.sha256-{'A' * 64}.awere-ckpt",
        f"{run_id}.sha256-.awere-ckpt",
    ):
        assert source_name(bad) is None


def test_a_damaged_run_export_is_named_by_its_member_not_a_scratch_path(
    source: Source, tmp_path: Path
) -> None:
    content = members(source.export)
    replace_member(content, f"runs/{source.base}.awere-run", b"not a run export")
    forged = rewrite(tmp_path / "damaged-run.awere-exp", content)
    into = tmp_path / "into"
    refused = call("init", into, "--from", forged, "--json")
    assert refusal_code(refused) == "experiment_export_unreadable"
    shown = refused.document["refusals"][0]
    assert shown["class"] == "validity"
    assert f"runs/{source.base}.awere-run of {forged}" in shown["stopped"]
    assert ".awere-load-" not in refused.out
    assert not into.exists() and not list(tmp_path.glob(".awere-load-*"))


def test_every_run_export_is_verified_before_anything_is_placed(
    source: Source, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.localrun.component_pool import ComponentPool

    placed: list[object] = []
    place = ComponentPool.place
    monkeypatch.setattr(
        ComponentPool,
        "place",
        lambda self, path: placed.append(path) or place(self, path),
    )
    content = members(source.export)
    replace_member(content, f"runs/{source.derived}.awere-run", b"not a run export")
    forged = rewrite(tmp_path / "late.awere-exp", content)
    refused_load(forged, tmp_path)
    assert placed == []
    # The same load without the damage places the pool.
    assert call("init", tmp_path / "ok", "--from", source.export).status == 0
    assert placed


def test_load_into_a_link_is_refused(source: Source, tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert refusal_code(call("init", link, "--from", source.export)) == "output_invalid"
    assert not any(real.iterdir())


def test_load_leaves_sibling_project_files_alone(
    source: Source, tmp_path: Path
) -> None:
    sibling = tmp_path / ".awere-load-4199999-abcd1234"
    sibling.mkdir()
    note = sibling / "notes.txt"
    note.write_text("project files")
    assert call("init", tmp_path / "into", "--from", source.export).status == 0
    assert note.read_text() == "project files"
    assert list(tmp_path.glob(".awere-load-*")) == [sibling]


# Protection -----------------------------------------------------------------------------


def test_a_key_seals_the_run_exports_and_loading_them_needs_it(
    source: Source, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLI_KEY", KEY)
    key = ("--key", "CLI_KEY")
    sealed = tmp_path / "sealed.awere-exp"
    exported = call(
        "export", "experiment", "-e", source.experiment, "--out", sealed, *key, "--json"
    )
    assert exported.status == 0, exported.err
    found = members(sealed)
    for run in exported.document["runs"]:
        nested = tmp_path / f"{run}.awere-run"
        nested.write_bytes(found[f"runs/{run}.awere-run"])
        assert "envelope.json" in members(nested)
    # Packages, sources and attachments are stored as they are.
    assert any(name.startswith("components/") for name in found)
    refused_load(sealed, tmp_path, "export_key_missing")
    into = tmp_path / "keyed"
    loaded = call("init", into, "--from", sealed, *key, "--json")
    assert loaded.status == 0, loaded.err
    assert run_ids(into) == sorted(exported.document["runs"])
    summary = call("read", "summary", source.base, "-e", into, "--json").document
    assert summary["run_id"] == source.base


def test_an_encrypted_source_needs_a_key_that_opens_it_to_be_loaded(
    source: Source, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source is verified like at import, so a sealed one needs its key."""
    monkeypatch.setenv("CLI_KEY", KEY)
    key = ("--key", "CLI_KEY")
    sealed = tmp_path / "sealed-run.awere-run"
    assert (
        call(
            "export", "run", source.base, "-e", source.experiment, "--out", sealed, *key
        ).status
        == 0
    )
    directory = new_experiment(tmp_path / "directory")
    assert call("import", sealed, "-e", directory, *key).status == 0
    export = tmp_path / "with-sealed-source.awere-exp"
    assert call("export", "experiment", "-e", directory, "--out", export).status == 0
    into = tmp_path / "into"
    refused = call("init", into, "--from", export)
    assert refusal_code(refused) == "export_key_missing"
    assert f"sources/{source.base}.awere-run" in refused.err and "--key" in refused.err
    assert not into.exists() and not list(tmp_path.glob(".awere-load-*"))
    assert call("init", into, "--from", export, *key).status == 0
    assert (into / ".awere" / "sources" / f"{source.base}.awere-run").is_file()


def test_a_wrong_key_leaves_nothing_behind(
    source: Source, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLI_KEY", KEY)
    monkeypatch.setenv("OTHER_KEY", "a7" * 32)
    sealed = tmp_path / "sealed.awere-exp"
    assert (
        call(
            "export",
            "experiment",
            "-e",
            source.experiment,
            "--out",
            sealed,
            "--key",
            "CLI_KEY",
        ).status
        == 0
    )
    into = tmp_path / "wrong"
    refused = call("init", into, "--from", sealed, "--key", "OTHER_KEY")
    assert refused.status == 2
    assert not into.exists() and not list(tmp_path.glob(".awere-load-*"))


# The records ----------------------------------------------------------------------------


def test_a_rerun_records_what_it_reran_and_lineage_does_not_follow_it(
    source: Source,
) -> None:
    e = ("-e", source.experiment)
    again = call("read", "summary", source.again, *e, "--json").document
    assert again["rerun_of"] == {
        "run_id": source.base,
        "lock_digest": call("read", "summary", source.base, *e, "--json").document[
            "lock_digest"
        ],
    }
    assert "origin" not in again
    assert "rerun_of" not in call("read", "summary", source.base, *e, "--json").document
    lineage = call("read", "lineage", source.again, *e, "--json").document
    assert lineage["format"] == "awere.cli.lineage"
    assert [
        level["origin"]["source_run_id"] for level in lineage.get("levels", [])
    ] == []


def test_a_rerun_of_a_rerun_names_the_run_it_took_the_lock_from(
    source: Source, tmp_path: Path
) -> None:
    copy = tmp_path / "copy"
    shutil.copytree(source.experiment, copy)
    third = call("rerun", source.again, "-e", copy, "--json")
    assert third.status == 0, third.err
    summary = call(
        "read", "summary", third.document["run_id"], "-e", copy, "--json"
    ).document
    assert summary["rerun_of"]["run_id"] == source.again


def test_a_run_export_holds_one_run_and_records_the_core(
    source: Source, tmp_path: Path
) -> None:
    from awere.evidence import EvidenceKind, open_evidence

    with zipfile.ZipFile(source.export) as container:
        nested = tmp_path / "derived.awere-run"
        nested.write_bytes(container.read(f"runs/{source.derived}.awere-run"))
    root = json.loads(members(nested)["run-export.json"])
    assert root["version"] == 1
    assert "runs" not in root["content"] and "runs" not in root["content"]["counts"]
    assert root["content"]["run"]["run_id"] == source.derived
    assert root["content"]["run"]["origin"]["version"] == 1
    assert "source_checkpoint_object" in root["content"]["run"]["origin"]
    assert "randomness" not in root["content"]["run"]["origin"]
    with open_evidence(nested) as archive:
        assert archive.run_id == source.derived
        documents = {
            kind: [
                cast(dict[str, Any], thaw(record.document))
                for record in archive.records(kind=kind)
            ]
            for kind in (EvidenceKind.METADATA, EvidenceKind.JOURNAL_RECORD)
        }
    (run,) = (d for d in documents[EvidenceKind.METADATA] if d["kind"] == "run")
    assert run["payload"]["framework_digest"] == framework_digest()
    assert run["payload"]["rerun_of"] is None
    started = [
        d
        for d in documents[EvidenceKind.JOURNAL_RECORD]
        if d["record_type"] == "run.attempt_started"
    ]
    assert started
    for document in started:
        assert document["record_version"] == 1
        assert document["payload"]["framework_digest"] == framework_digest()


# A directory built from fixture runs ---------------------------------------------------------


def directory_with_sensitive_run(root: Path) -> tuple[Path, str]:
    """An experiment directory with one protected fixture run and a minted run id."""
    from awere.experiment.directory import Experiment
    from awere.experiment.ids import mint_run_id
    from tests.support.run_fixture import real_run

    folder = Experiment.create(root / "sensitive", name="sensitive")
    run_id = mint_run_id("credential")
    real_run(folder.runs_directory / run_id, run_id, protect_data=True)
    return folder.path, run_id


def test_a_run_that_needs_protection_is_protected_or_refused_as_in_a_run_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, run_id = directory_with_sensitive_run(tmp_path)
    out = tmp_path / "sensitive.awere-exp"
    refused = call("export", "experiment", "-e", directory, "--out", out)
    assert refusal_code(refused) == "protection_required"
    assert f"runs/{run_id}" in refused.err
    assert not out.exists()
    monkeypatch.setenv("CLI_KEY", KEY)
    key = ("--key", "CLI_KEY")
    assert call("export", "experiment", "-e", directory, "--out", out, *key).status == 0
    into = tmp_path / "loaded"
    assert refusal_code(call("init", into, "--from", out)) == "export_key_missing"
    assert call("init", into, "--from", out, *key).status == 0
    summary = call("read", "summary", run_id, "-e", into, "--json").document
    assert summary["protect_data"] is True
    # The weaker, labelled export is accepted explicitly, and loads without a key.
    weaker = tmp_path / "weaker.awere-exp"
    accepted = call(
        "export", "experiment", "-e", directory, "--out", weaker,
        "--allow-unencrypted",
    )  # fmt: skip
    assert accepted.status == 0, accepted.err
    assert "protected data, unprotected export" in accepted.err
    assert call("init", tmp_path / "weaker", "--from", weaker).status == 0


def test_experiment_export_reports_both_missing_protection_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.experiment.directory import Experiment
    from tests.support.run_fixture import paged_run

    study = Experiment.create(tmp_path / "sensitive", protect_data=True)
    directory = study.path
    run_id, run_path = study.new_run_directory("recorded")
    paged_run(run_path, run_id, checkpoints=1)
    carrier = tmp_path / "notes.txt"
    carrier.write_text("study notes")
    out = tmp_path / "study.awere-exp"
    args = ("export", "experiment", "-e", directory, "--out", out, "--attach", carrier)

    refused = call(*args)
    assert refusal_code(refused) == "protection_required"
    assert "export_carriers_unreviewed" in refused.err
    assert f"runs/{run_id}" in refused.err
    assert "attachment files: 1 files, 11 bytes" in refused.err
    (fix,) = [line for line in refused.err.splitlines() if line.startswith("  fix: ")]
    assert all(
        flag in fix for flag in ("--key", "--allow-unencrypted", "--accept-carriers")
    )
    reported = call(*args, "--json").document["refusals"]
    assert [r["code"] for r in reported] == [
        "protection_required",
        "export_carriers_unreviewed",
    ]
    assert {r["fix"] for r in reported} == {fix.removeprefix("  fix: ")}

    monkeypatch.setenv("CLI_KEY", KEY)
    key = ("--key", "CLI_KEY")
    assert refusal_code(call(*args, *key)) == "export_carriers_unreviewed"
    assert refusal_code(call(*args, "--accept-carriers")) == "protection_required"
    assert not out.exists()
    assert not list(tmp_path.glob(".awere-export-*"))
    assert call(*args, *key, "--accept-carriers").status == 0

    run = (
        "export",
        "run",
        run_id,
        "-e",
        directory,
        "--out",
        tmp_path / "single.awere-run",
    )
    only = call(*run, "--json").document["refusals"]
    assert [r["code"] for r in only] == ["protection_required"]
    assert "--accept-carriers" not in only[0]["fix"]
    assert call(*run, *key).status == 0


@pytest.mark.parametrize(
    ("error", "cause"),
    [(errno.EROFS, "read-only filesystem"), (errno.EXDEV, "different filesystems")],
)
def test_load_names_the_filesystem_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int, cause: str
) -> None:
    from awere.experiment import directory, exchange

    study = directory.Experiment.create(tmp_path / "study")
    archive = exchange.export_experiment(study, tmp_path / "study.awere-exp").path
    target = tmp_path / "target"
    rename_new = directory.rename_new

    def fail_rename(source: Path, destination: Path) -> None:
        if destination != target / ".awere":
            rename_new(source, destination)
            return
        assert source.parent.parent.name.startswith(".awere-load-")
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(directory, "rename_new", fail_rename)
    refused = call("init", target, "--from", archive, "--json")
    assert refusal_code(refused) == "output_invalid"
    assert cause in refused.document["refusals"][0]["why"]
    assert not target.exists()
    assert not list(tmp_path.glob(".awere-load-*"))


def test_an_experiment_without_a_name_or_runs_exports_and_loads(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "notes.md").write_text("not exported\n")
    out = tmp_path / "plain.awere-exp"
    # Without experiment.json the directory is not an experiment.
    refused = call("export", "experiment", "-e", plain, "--out", out, "--json")
    assert refused.status == 2 and not out.exists()
    (plain / ".awere").mkdir()
    (plain / ".awere" / "experiment.json").write_text(
        '{"format": "awere.experiment", "version": 1}'
    )
    exported = call("export", "experiment", "-e", plain, "--out", out, "--json")
    assert exported.status == 0, exported.err
    assert exported.document["runs"] == [] and exported.document["packages"] == []
    assert "notes.md" not in " ".join(members(out))
    loaded = call("init", tmp_path / "loaded", "--from", out, "--json")
    assert loaded.status == 0, loaded.err
    assert "name" not in loaded.document
    assert (tmp_path / "loaded/.awere/imported").is_file()
    second = tmp_path / "again.awere-exp"
    assert (
        call("export", "experiment", "-e", tmp_path / "loaded", "-o", second).status
        == 0
    )
    assert set(members(second)) == set(members(out))
    assert call("list", "-e", tmp_path / "loaded", "--json").document["runs"] == []


def test_a_loaded_run_exports_the_run_export_that_was_loaded(
    source: Source, tmp_path: Path
) -> None:
    """Export, load, export: the loaded run is the run as recorded, times included, so
    its run export has the same content root and the same members. Only the root's
    `creation` (the time of the export) differs."""
    into = tmp_path / "loaded"
    assert call("init", into, "--from", source.export).status == 0
    for run in (source.base, source.again, source.derived):
        first, second = tmp_path / f"{run}-1.awere-run", tmp_path / f"{run}-2.awere-run"
        assert (
            call("export", "run", run, "-e", source.experiment, "--out", first).status
            == 0
        )
        assert call("export", "run", run, "-e", into, "--out", second).status == 0
        one, two = members(first), members(second)
        assert sorted(one) == sorted(two)
        assert {n: d for n, d in one.items() if n != "run-export.json"} == {
            n: d for n, d in two.items() if n != "run-export.json"
        }
        root_one = json.loads(one["run-export.json"])
        root_two = json.loads(two["run-export.json"])
        assert root_one["content_root"] == root_two["content_root"]
        assert root_one["content"] == root_two["content"]
        assert root_one.pop("creation") != root_two.pop("creation")
        assert root_one == root_two
    # A second hop: the loaded directory exported and loaded again keeps the runs too.
    second = tmp_path / "second.awere-exp"
    assert call("export", "experiment", "-e", into, "--out", second).status == 0
    assert call("init", tmp_path / "third", "--from", second).status == 0
    for run in (source.base, source.again, source.derived):
        first, third = tmp_path / f"{run}-1.awere-run", tmp_path / f"{run}-3.awere-run"
        assert (
            call("export", "run", run, "-e", tmp_path / "third", "--out", third).status
            == 0
        )
        assert members(third).keys() == members(first).keys()
        assert (
            json.loads(members(third)["run-export.json"])["content_root"]
            == json.loads(members(first)["run-export.json"])["content_root"]
        )


def test_annex_experiment_load_example_can_be_loaded(tmp_path):
    from awere.experiment.exchange import load_experiment
    from tests.support.vectors import VECTOR_DIRECTORY

    path = VECTOR_DIRECTORY / "exports/experiment-export-load-1.awere-exp"
    target = tmp_path / "loaded"
    result = load_experiment(path, target)
    assert len(result.runs) == 1

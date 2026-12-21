"""The component pool of an experiment directory and resolution from it (S6, S7 7.4.1)."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.filesystem import remove_tree
from awere.base.refusal import Refused
from awere.base.schema.compat import SchemaRef
from awere.base.schema.model import parse_version
from awere.localrun.component_pool import (
    TEMPORARY_PREFIX,
    ComponentPool,
    PackageResolver,
    PoolError,
    pool_name,
)
from awere.localrun.plan import lock_manifests, plan_run
from awere.lock.resolver import ResolutionError
from awere.lock.runspec import ComponentRef
from awere.package.inspection import package_digest
from awere.schemas.builtin import builtin_document
from tests.support.packing import bundle_files, change_bundle
from tests.support.sdk_examples import ROOT, SCHEMAS, import_schemas, turn_based_spec


def _package(tmp_path: Path, name: str = "turn_agent") -> Path:
    target = tmp_path / "src" / name
    shutil.copytree(ROOT / name, target, ignore=shutil.ignore_patterns("__pycache__"))
    return target


def test_the_digest_covers_the_executable_bit_and_nothing_else(tmp_path: Path) -> None:
    package = _package(tmp_path)
    plain = package_digest(change_bundle(package, {"run.sh": (False, b"#!/bin/sh\n")}))
    executable = package_digest(
        change_bundle(package, {"run.sh": (True, b"#!/bin/sh\n")})
    )
    assert executable != plain
    # The modes of the package's own files and the times do not count.
    (package / "manifest.json").chmod(0o600)
    os.utime(package / "bundle.tar", (1, 1))
    assert package_digest(package) == executable


def test_a_package_is_placed_once_read_only_with_its_executable_bit(
    tmp_path: Path,
) -> None:
    package = change_bundle(_package(tmp_path), {"run.sh": (True, b"#!/bin/sh\n")})
    pool = ComponentPool(tmp_path / "components")
    digest, placed, added = pool.place(package)
    assert added and placed.name == pool_name(digest)
    assert package_digest(placed) == digest == package_digest(package)
    assert bundle_files(placed)["run.sh"][0]
    assert sorted(path.name for path in placed.iterdir()) == [
        "bundle.tar",
        "manifest.json",
    ]
    assert placed.stat().st_mode & stat.S_IWUSR
    for path in placed.iterdir():
        assert not path.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    assert pool.place(package) == (digest, placed, False)
    assert pool.packages() == [digest]
    assert pool.verify(digest) == placed
    pool.remove(digest)
    assert pool.packages() == []


def test_a_modified_pool_package_is_refused_with_delete_and_import(
    tmp_path: Path,
) -> None:
    pool = ComponentPool(tmp_path / "components")
    digest, placed, _ = pool.place(_package(tmp_path))
    change_bundle(placed, {"turn_agent.py": "# changed\n"})
    with pytest.raises(PoolError) as raised:
        pool.verify(digest)
    assert raised.value.code == "package_modified"
    assert "delete it and install it again" in raised.value.fix


def test_leftover_copies_of_ended_processes_are_cleaned(tmp_path: Path) -> None:
    pool = ComponentPool(tmp_path / "components")
    pool.place(_package(tmp_path))
    stale = pool.directory / f"{TEMPORARY_PREFIX}999999999-0000"
    stale.mkdir()
    (stale / "file").write_text("x")
    stale.chmod(0o555)
    live = pool.directory / f"{TEMPORARY_PREFIX}{os.getpid()}-0001"
    live.mkdir()
    assert pool.clean() == [stale]
    assert not stale.exists() and live.exists()
    remove_tree(live)


def test_a_path_is_copied_into_the_pool_and_a_digest_is_found_there(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path)
    pool = ComponentPool(tmp_path / "components")
    resolver = PackageResolver(pool, package.parent)
    resolved = resolver.component(ComponentRef(path="turn_agent"))
    digest = resolved.package_digest
    # Resolving writes nothing: the package waits until the plan is accepted.
    assert pool.path(digest) is None and resolver.placed == []
    assert resolver.package_path(digest) is None
    resolver.commit()
    assert resolver.package_path(digest) == pool.path(digest)
    assert resolver.placed == [digest]
    again = PackageResolver(pool)
    assert again.component(ComponentRef(digest=digest)).package_digest == digest
    with pytest.raises(ResolutionError, match="awere install PACKAGE -e DIR"):
        again.component(ComponentRef(digest="sha256:" + "0" * 64))
    with pytest.raises(ResolutionError, match="relative to the run spec"):
        again.component(ComponentRef(path="turn_agent"))


def test_without_a_pool_paths_resolve_in_place_and_digests_are_refused(
    tmp_path: Path,
) -> None:
    package = _package(tmp_path)
    resolver = PackageResolver(None, package.parent)
    digest = resolver.component(ComponentRef(path="turn_agent")).package_digest
    assert resolver.package_path(digest) == package
    with pytest.raises(ResolutionError, match="no experiment directory"):
        PackageResolver(None).component(ComponentRef(digest=digest))


def test_schemas_come_from_the_builtins_then_the_pool_and_a_missing_one_is_unresolved(
    tmp_path: Path,
) -> None:
    """Planning resolves a reference from the
    built-ins, then from the schema pool beside the component pool; a missing
    (id, version) is `schema_unresolved` with the fix to install its release."""
    pool = ComponentPool(tmp_path / "study" / "components")
    refused = plan_run(turn_based_spec(), PackageResolver(pool, ROOT), seed=1)
    assert {r.code for r in refused.refusals} == {"schema_unresolved"}
    assert all(
        "install the release that provides it" in r.fix for r in refused.refusals
    )
    import_schemas(tmp_path / "study")
    planned = plan_run(turn_based_spec(), PackageResolver(pool, ROOT), seed=1)
    assert planned.lock is not None
    assert set(planned.lock.schemas) == {
        "example.config@1.0",
        "turn.act@1.0",
        "turn.obs@1.0",
    }
    built_in = PackageResolver(pool).schema(
        SchemaRef("awere.probe.command", parse_version("1.0"))
    )
    assert isinstance(built_in, dict) and built_in["id"] == "awere.probe.command"


def test_schema_documents_that_differ_only_as_one_and_one_point_zero_conflict(
    tmp_path: Path,
) -> None:
    from awere.base.schema import schema_from_value
    from awere.schemas.pool import SchemaPool, SchemaPoolError

    pool = SchemaPool(tmp_path / "schemas")
    documents = []
    for number in (1, 1.0):
        document = dict(cast(dict[str, Any], SCHEMAS[("turn.obs", "1.0")]))
        root = dict(document["types"]["Root"])
        root["fields"] = {
            **root["fields"],
            "n": {"type": "number", "optional": True, "default": number},
        }
        document["types"] = {"Root": root}
        documents.append(schema_from_value(document))
    pool.add([documents[0]], "first")
    with pytest.raises(SchemaPoolError) as caught:
        pool.add([documents[1]], "second")
    assert caught.value.code == "schema_conflict"


def test_a_lock_whose_packages_are_not_in_the_pool_is_refused(tmp_path: Path) -> None:
    import_schemas(tmp_path)
    pool = ComponentPool(tmp_path / "components")
    resolver = PackageResolver(pool, ROOT)
    planned = plan_run(turn_based_spec(), resolver, seed=1)
    assert planned.lock is not None
    resolver.commit()
    empty = PackageResolver(ComponentPool(tmp_path / "other"))
    with pytest.raises(Refused) as raised:
        lock_manifests(planned.lock, empty)
    (refusal,) = raised.value.refusals
    assert refusal.code == "component_not_found"
    assert "awere install PACKAGE -e DIR" in refusal.fix
    assert lock_manifests(planned.lock, PackageResolver(pool))


def test_a_pool_package_holds_exactly_the_packages_files(tmp_path: Path) -> None:
    """A planted file is an unknown pool entry or a changed bundle: either way the
    pool package was modified."""
    pool = ComponentPool(tmp_path / "components")
    digest, placed, _ = pool.place(_package(tmp_path))
    for planted in ("__pycache__/turn_agent.cpython-312.pyc", "x.pyc", "y.txt"):
        target = placed / planted
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"planted")
        with pytest.raises(PoolError) as raised:
            pool.verify(digest)
        assert raised.value.code == "package_modified"
        assert "delete it and install it again" in raised.value.fix
        assert planted.partition("/")[0] in raised.value.why
        target.unlink()
        if target.parent != placed:
            target.parent.rmdir()
        assert pool.verify(digest) == placed
    original = (placed / "bundle.tar").read_bytes()
    for planted in ("__pycache__/turn_agent.cpython-312.pyc", "a.pyo", "y.txt"):
        # A file of any kind added to the bundle, byte-code included, changes the
        # digest.
        change_bundle(placed, {planted: b"planted"})
        assert package_digest(placed) != digest
        with pytest.raises(PoolError) as raised:
            pool.verify(digest)
        assert raised.value.code == "package_modified"
        (placed / "bundle.tar").unlink()
        (placed / "bundle.tar").write_bytes(original)
        assert pool.verify(digest) == placed
    (placed / "empty").mkdir()  # an empty directory is no package file either
    with pytest.raises(PoolError, match="empty"):
        pool.verify(digest)
    (placed / "empty").rmdir()
    assert pool.verify(digest) == placed


def test_an_existing_pool_copy_is_verified_before_it_is_used(tmp_path: Path) -> None:
    package = _package(tmp_path)
    pool = ComponentPool(tmp_path / "components")
    digest, placed, _ = pool.place(package)
    (placed / "__pycache__").mkdir()
    (placed / "__pycache__" / "m.pyc").write_bytes(b"planted")
    with pytest.raises(PoolError) as raised:
        pool.place(package)
    assert raised.value.code == "package_modified"
    resolver = PackageResolver(pool, package.parent)
    with pytest.raises(ResolutionError, match="modified") as by_path:
        resolver.component(ComponentRef(path="turn_agent"))
    assert by_path.value.code == "package_modified"
    assert "delete it and install it again" in str(by_path.value.fix)
    with pytest.raises(ResolutionError, match="modified") as by_digest:
        PackageResolver(pool).component(ComponentRef(digest=digest))
    assert by_digest.value.code == "package_modified"
    # Locating the packages of a lock for reading does not verify them.
    PackageResolver(pool).locate({digest})


def test_import_diagnoses_unrelated_json(tmp_path):
    from awere.experiment.directory import _unknown_import

    example = tmp_path / "example.json"
    example.write_text('{"format":"awere-schema-3"}')
    assert "neither a run export" in _unknown_import(example)
    example.write_text('{"format":"awere.schema"}')
    assert "install the packed release" in _unknown_import(example)
    example.write_text(r'{"format":"awere\u002eschema"}')
    assert "install the packed release" in _unknown_import(example)


def test_a_package_that_carries_a_schema_is_refused(tmp_path) -> None:
    """A component package that holds a
    `schemas/` directory or any schema document (with format
    `awere.schema`) is refused, at import and at planning; unrelated JSON is not a schema."""
    import json

    from awere.localrun.component_pool import schema_content

    package = _package(tmp_path)
    change_bundle(
        package,
        {
            f"unrelated-{index}.json": json.dumps(document)
            for index, document in enumerate(
                [
                    {},
                    [],
                    {"format": "elsewhere"},
                    {"format": "awere-schema-3"},
                    {"data": "ordinary JSON"},
                ]
            )
        },
    )
    assert schema_content(package) is None
    pool = ComponentPool(tmp_path / "components")
    for carried in (
        {"format": "awere.schema", "format_version": 1},
        {"format": "awere.schema", "format_version": 99},
    ):
        change_bundle(package, {"nested/document.json": json.dumps(carried)})
        assert schema_content(package) == "nested/document.json"
        with pytest.raises(PoolError) as caught:
            pool.place(package)
        assert caught.value.code == "component_schema_present"
        assert "awere-release.json" in caught.value.fix
        with pytest.raises(ResolutionError) as resolved:
            PackageResolver(None, package.parent).component(
                ComponentRef(path=package.name)
            )
        assert resolved.value.code == "component_schema_present"
    change_bundle(package, {"nested/document.json": None, "schemas/notes.txt": "x"})
    assert schema_content(package) == "schemas/"
    assert pool.packages() == []


def test_framework_dynamic_instances_schema_is_read_as_published():
    resolver = PackageResolver(None)
    ref = SchemaRef("awere.dynamic-instances", parse_version("1.0"))
    document = resolver.schema(ref)
    assert isinstance(document, dict)
    assert document["id"] == ref.id and document["version"] == "1.0"
    types = cast(dict[str, Any], document["types"])
    members = types["DynamicInstance"]["variants"]["add"]["fields"]
    assert "group" in members and "reference" in members


@pytest.mark.parametrize("minor", [1, 2, 7, 999])
def test_framework_dynamic_instances_schema_refuses_unpublished_minors(minor):
    ref = SchemaRef("awere.dynamic-instances", parse_version(f"1.{minor}"))
    assert builtin_document(ref.id, ref.version) is None
    with pytest.raises(ResolutionError) as caught:
        PackageResolver(None).schema(ref)
    assert caught.value.code == "schema_unresolved"
    assert "publishes awere.dynamic-instances only at 1.0" in str(caught.value)
    assert "install" not in (caught.value.fix or "")

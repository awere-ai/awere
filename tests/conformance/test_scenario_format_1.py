"""Conformance scenario format 1: request objects in the message form, the development
form and its packing, external scenarios, the run-spec form, and refusals that point at
the faulty member."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from awere.base.canonical import canonical_json_bytes
from awere.base.digest import sha256_text
from awere.base.tar import Entry, TarReader, write_tar
from awere.cli import main
from awere.component_conformance import ScenarioFault
from awere.component_conformance import check_package as _check_package
from awere.component_conformance import check_scenario as _check_scenario
from awere.component_conformance import check_scenario_file as _check_scenario_file
from awere.component_conformance import scenario as _scenario
from awere.component_conformance.faults import CODES
from awere.package import scenario as _objects_reading
from awere.package.inspection import package_digest
from awere.package.objects import object_file, read_object
from examples.__main__ import spec_path
from tests.support.cli_documents import check as check_document
from tests.support.packing import bundle_files, change_bundle, packed

OBJECTS = "conformance-objects.tar"

COMPONENTS = packed(
    Path(__file__).resolve().parents[1] / "support" / "conformance_components"
)
SCHEMA_PACKAGES = (COMPONENTS / "schemas", COMPONENTS / "object-schemas")
"""The schema packages of the conformance components (a package carries none)."""


def _with_schemas(options: dict[str, Any]) -> dict[str, Any]:
    if "schemas" not in options:
        options["schemas"] = [
            *SCHEMA_PACKAGES,
            *(spec_path(name).parent / "build" for name in ("turn-based", "chess")),
        ]
    return options


def check_package(*arguments: Any, **options: Any) -> Any:
    return _check_package(*arguments, **_with_schemas(options))


def check_scenario(*arguments: Any, **options: Any) -> Any:
    return _check_scenario(*arguments, **_with_schemas(options))


def check_scenario_file(*arguments: Any, **options: Any) -> Any:
    return _check_scenario_file(*arguments, **_with_schemas(options))


SCHEMA_ARGUMENTS = [
    argument for package in SCHEMA_PACKAGES for argument in ("--schemas", str(package))
]
FAST = ["declarations", "run"]
PNG = b"\x89PNG\r\n\x1a\n-pixel"


def scenario_of(package: Path) -> dict[str, Any]:
    return json.loads((package / "conformance.json").read_text())


def write(path: Path, document: dict[str, Any]) -> Path:
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    return path


def ref_of(data: bytes, media_type: str = "image/png") -> dict[str, Any]:
    return {"digest": sha256_text(data), "size": len(data), "media_type": media_type}


def echo(tmp_path: Path) -> Path:
    """A writable copy of the `echo_object` package, its objects removed."""
    package = tmp_path / "echo_object"
    shutil.copytree(COMPONENTS / "echo_object", package)
    (package / OBJECTS).unlink()
    return package


def suite(tmp_path: Path) -> Path:
    """A directory beside the `echo_object` package for scenario files that name it
    (`in_suite`). A package holds only its own files, so the files that a scenario of
    the development form names lie beside such a scenario, outside the package."""
    directory = tmp_path / "suite"
    directory.mkdir(exist_ok=True)
    return directory


def in_suite(scenario: dict[str, Any]) -> dict[str, Any]:
    """`scenario` as a file of `suite` that names the `echo_object` package."""
    return scenario | {"package": "../echo_object"}


def request_with(data: bytes = PNG, **change: Any) -> dict[str, Any]:
    request = {
        "at": "0",
        "port": "ask",
        "value": {"caption": "one", "image": ref_of(data)},
        "object_pointers": ["/image"],
    }
    return request | change


def stored(package: Path, data: bytes = PNG) -> Path:
    """Add `data` to the `conformance-objects.tar` beside the scenario; the tar."""
    members: dict[str, bytes] = {}
    if (package / OBJECTS).exists():
        with (package / OBJECTS).open("rb") as stream:
            with TarReader(stream, compressed=False) as reader:
                members = {m.path: reader.read(m) for m in reader.members}
    members[object_file(sha256_text(data))] = data
    return objects_tar(package, members)


def objects_tar(directory: Path, members: dict[str, bytes]) -> Path:
    """Write `conformance-objects.tar` in `directory` with exactly `members`."""
    path = directory / OBJECTS
    if path.exists() or path.is_symlink():
        path.unlink()
    with path.open("xb") as stream:
        write_tar(stream, [Entry(name, False, data) for name, data in members.items()])
    return path


def scenario_with(*requests: dict[str, Any]) -> dict[str, Any]:
    return {
        "format": "awere.conformance-scenario",
        "version": 1,
        "config": {},
        "end": "3",
        "requests": list(requests),
    }


def dev_request(
    file: str = "conformance-objects/pixel.png", **change: Any
) -> dict[str, Any]:
    return {
        "at": "0",
        "port": "ask",
        "value": {"caption": "one", "image": None},
        "objects": [{"pointer": "/image", "file": file, "media_type": "image/png"}],
    } | change


def refused(
    package: Path,
    scenario: dict[str, Any],
    code: str,
    pointer: str | None,
    match: str,
) -> ScenarioFault:
    with pytest.raises(ScenarioFault, match=match) as raised:
        if (package / "manifest.json").exists():
            check_package(package, scenario)
        else:  # a suite beside the package (`suite`)
            check_scenario(in_suite(scenario), package)
    fault = raised.value
    assert (fault.code, fault.pointer) == (code, pointer), str(fault)
    assert fault.code in CODES and fault.why and fault.fix
    return fault


# The default form: references in place, bytes by digest ---------------------------------


def test_the_default_form_runs_with_the_bytes_of_conformance_objects(
    tmp_path: Path,
) -> None:
    package = echo(tmp_path)
    stored(package)
    report = check_package(package, scenario_with(request_with()), checks=FAST)
    assert report.ok, report.format(verbose=True)


def test_the_bytes_are_opened_by_digest_only_and_verified(tmp_path: Path) -> None:
    package = echo(tmp_path)
    path = stored(package)
    scenario = scenario_with(request_with())
    where = "/requests/0/value/image"
    name = object_file(sha256_text(PNG))
    # Absent (no tar, no member), wrong bytes of the right size, a wrong size.
    path.unlink()
    refused(package, scenario, "scenario_object_unavailable", where, "cannot be read")
    objects_tar(package, {"other": PNG})
    refused(package, scenario, "scenario_object_unavailable", where, "cannot be read")
    objects_tar(package, {name: b"X" * len(PNG)})
    refused(package, scenario, "scenario_object_unavailable", where, "holds 14 bytes")
    objects_tar(package, {name: PNG})
    wrong = copy.deepcopy(scenario)
    wrong["requests"][0]["value"]["image"]["size"] = 3
    refused(package, wrong, "scenario_object_unavailable", where, "holds 14 bytes")
    assert check_package(package, scenario, checks=["declarations"]).ok


def test_the_bytes_are_never_read_through_a_link_or_from_a_shared_inode(
    tmp_path: Path,
) -> None:
    # A package holds only regular files, so the tar is read beside a scenario outside it.
    echo(tmp_path)
    package = suite(tmp_path)
    path = stored(package)
    scenario = scenario_with(request_with())
    where = "/requests/0/value/image"
    outside = tmp_path / "outside"
    shutil.copyfile(path, outside)
    # The tar is a link to a copy with the right bytes.
    path.unlink()
    path.symlink_to(outside)
    refused(package, scenario, "scenario_object_unavailable", where, "symbolic link")
    path.unlink()
    # The member is a link inside the tar.
    import io
    import tarfile

    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as archive:
        member = tarfile.TarInfo(object_file(sha256_text(PNG)))
        member.type, member.linkname, member.mode = (
            tarfile.SYMTYPE,
            "/etc/passwd",
            0o644,
        )
        archive.addfile(member)
        archive.addfile(tarfile.TarInfo("plain"), io.BytesIO())
    refused(package, scenario, "scenario_object_unavailable", where, "link")
    path.unlink()
    # A second name for the same bytes (a hard link) is another way to reach a file
    # that is somewhere else.
    stored(package)
    os.link(path, tmp_path / "second-name")
    refused(package, scenario, "scenario_object_unavailable", where, "2 links")
    (tmp_path / "second-name").unlink()
    # Not a regular file.
    path.unlink()
    os.mkfifo(path)
    refused(package, scenario, "scenario_object_unavailable", where, "not a regular")


def test_objects_have_size_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = echo(tmp_path)
    stored(package)
    scenario = scenario_with(request_with())
    where = "/requests/0/value/image"
    monkeypatch.setattr(_objects_reading, "MAX_OBJECT_BYTES", len(PNG) - 1)
    refused(package, scenario, "scenario_object_unavailable", where, "over the")
    monkeypatch.setattr(_objects_reading, "MAX_OBJECT_BYTES", 10**6)
    monkeypatch.setattr(_scenario, "MAX_TOTAL_BYTES", len(PNG) + 3)
    two = scenario_with(request_with(), request_with(at="1"))
    refused(
        package,
        two,
        "scenario_object_unavailable",
        "/requests/1/value/image",
        "over the",
    )


def test_a_reference_and_its_pointer_are_checked(tmp_path: Path) -> None:
    package = echo(tmp_path)
    stored(package)
    base = request_with()

    def faulty(pointer: str, match: str, **change: Any) -> None:
        refused(
            package,
            scenario_with(base | change),
            "scenario_invalid",
            pointer,
            match,
        )

    value = base["value"]
    here = "/requests/0/value/image"
    shape = "not an object reference"
    faulty(here, shape, value=value | {"image": None})
    faulty(here, shape, value=value | {"image": {**ref_of(PNG), "x": 1}})
    faulty(here, shape, value=value | {"image": {**ref_of(PNG), "digest": "sha256:ab"}})
    faulty(here, shape, value=value | {"image": {**ref_of(PNG), "size": -1}})
    faulty(here, shape, value=value | {"image": {**ref_of(PNG), "size": True}})
    faulty(here, shape, value=value | {"image": {**ref_of(PNG), "media_type": ""}})
    at = "/requests/0/object_pointers/0"
    faulty(at, "names no member", object_pointers=["/missing"])
    faulty(at, "names no member", object_pointers=["/image/deeper"])
    faulty(at, "is empty or starts with /", object_pointers=["image"])
    faulty(at, "every ~ is followed by 0", object_pointers=["/im~age"])
    faulty(at, "every ~ is followed by 0", object_pointers=["/~~01"])
    faulty(at, "neither a pointer", object_pointers=[3])
    faulty("/requests/0/object_pointers", "not a list", object_pointers="/image")
    faulty(
        "/requests/0/object_pointers/1",
        "not after",
        object_pointers=["/image", "/caption"],
    )
    faulty(
        "/requests/0/object_pointers/1",
        "not after",
        object_pointers=["/image", "/image"],
    )
    faulty(
        "/requests/0/object_pointers/1",
        "inside the object at '/image'",
        object_pointers=["/image", "/image/size"],
    )
    # A caption is no reference; a pointer to a string member says so.
    faulty("/requests/0/value/caption", shape, object_pointers=["/caption"])


def test_the_value_with_its_references_is_checked_against_the_port_schema(
    tmp_path: Path,
) -> None:
    package = echo(tmp_path)
    stored(package)
    base = request_with()
    other = base["value"] | {"image": ref_of(PNG, "text/plain")}
    stored(package, PNG)
    fault = refused(
        package,
        scenario_with(base | {"value": other}),
        "scenario_request_value_invalid",
        "/requests/0/value",
        "expected one of image/png",
    )
    assert "request 0" in str(fault) and "'ask'" in str(fault)
    refused(
        package,
        scenario_with(base | {"value": base["value"] | {"caption": 1}}),
        "scenario_request_value_invalid",
        "/requests/0/value",
        "caption",
    )


# The development form: outside a package, and packed ------------------------------------


def with_data(directory: Path, data: bytes = PNG) -> Path:
    (directory / "conformance-objects").mkdir(exist_ok=True)
    path = directory / "conformance-objects" / "pixel.png"
    path.write_bytes(data)
    return path


def development(tmp_path: Path, scenario: dict[str, Any] | None = None) -> Path:
    """A development directory of the `echo_object` component: its manifest, its bundle
    as `bundle/`, the data file of `dev_request`, and `scenario` (default: one request
    of the development form)."""
    from tests.support.packing import bundle_files

    directory = tmp_path / "echo_dev"
    (directory / "bundle").mkdir(parents=True)
    shutil.copyfile(
        COMPONENTS / "echo_object" / "manifest.json", directory / "manifest.json"
    )
    for path, (executable, data) in bundle_files(COMPONENTS / "echo_object").items():
        file = directory / "bundle" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        file.chmod(0o755 if executable else 0o644)
    with_data(directory)
    write(directory / "conformance.json", scenario or scenario_with(dev_request()))
    return directory


def test_the_development_form_is_refused_in_a_package_with_pack_as_the_fix(
    tmp_path: Path,
) -> None:
    package = echo(tmp_path)
    scenario = scenario_with(dev_request())
    fault = refused(
        package,
        scenario,
        "scenario_needs_development",
        "/requests/0/objects/0/file",
        "names a file",
    )
    assert "awere component pack" in fault.fix
    # Outside a package the development form needs no option.
    directory = suite(tmp_path)
    with_data(directory)
    report = check_scenario(in_suite(scenario), directory, checks=FAST)
    assert report.ok, report.format(verbose=True)


def test_a_file_of_the_development_form_is_confined_and_read_without_links(
    tmp_path: Path,
) -> None:
    echo(tmp_path)
    package = suite(tmp_path)
    with_data(package)
    data = package / "conformance-objects"
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    (data / "link.png").symlink_to(outside)
    (data / "other").mkdir()
    (data / "other" / "x.png").write_bytes(PNG)
    shutil.move(data / "other", tmp_path / "moved")
    (data / "other").symlink_to(tmp_path / "moved")
    os.mkfifo(data / "pipe")
    os.link(data / "pixel.png", tmp_path / "second-name")
    where = "/requests/0/objects/0/file"

    def faulty(file: str, code: str, match: str) -> None:
        refused(package, scenario_with(dev_request(file)), code, where, match)

    unavailable = "scenario_object_unavailable"
    objects = "conformance-objects"
    faulty(f"{objects}/link.png", unavailable, "symbolic link")
    faulty(f"{objects}/other/x.png", unavailable, "symbolic link")
    faulty(f"{objects}/pixel.png", unavailable, "2 links")
    os.unlink(tmp_path / "second-name")
    faulty(f"{objects}/missing.png", unavailable, "cannot be read")
    faulty(objects, unavailable, "not a regular file")
    faulty(f"{objects}/pipe", unavailable, "not a regular file")
    faulty(f"../suite/{objects}/pixel.png", "scenario_invalid", "not a plain path")
    faulty(f"{objects}//pixel.png", "scenario_invalid", "not a plain path")
    faulty("/etc/passwd", "scenario_invalid", "absolute path")
    faulty(f"{objects}/pixel\0.png", "scenario_invalid", "NUL character")
    faulty("", "scenario_invalid", "not a path")


def test_the_development_form_wants_a_null_placeholder_and_one_form_per_request(
    tmp_path: Path,
) -> None:
    echo(tmp_path)
    package = suite(tmp_path)
    with_data(package)
    stored(package)
    request = dev_request()
    refused(
        package,
        scenario_with(request | {"value": {"caption": "c", "image": "x"}}),
        "scenario_invalid",
        "/requests/0/value/image",
        "must be null",
    )
    refused(
        package,
        scenario_with(request | {"objects": [request["objects"][0], "/caption"]}),
        "scenario_invalid",
        "/requests/0/objects/1",
        "all pointers or all",
    )
    entry = request["objects"][0]
    refused(
        package,
        scenario_with(request | {"objects": [entry | {"extra": 1}]}),
        "scenario_invalid",
        "/requests/0/objects/0",
        "members at, file and media_type",
    )
    refused(
        package,
        scenario_with(request | {"objects": [entry | {"media_type": 3}]}),
        "scenario_invalid",
        "/requests/0/objects/0/media_type",
        "`media_type` is not text",
    )


def test_pack_converts_the_development_form_and_both_forms_have_one_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = development(tmp_path)
    report = check_package(directory, checks=FAST)
    assert report.ok, report.format(verbose=True)
    out = tmp_path / "packed"
    assert main(["component", "pack", str(directory), "-o", str(out)]) == 0
    capsys.readouterr()
    assert read_object(out, object_file(sha256_text(PNG))) == PNG
    assert scenario_of(out) == scenario_with(request_with())
    # The converted scenario is canonical JSON (S2 2.13 item 4).
    assert (out / "conformance.json").read_bytes() == canonical_json_bytes(
        scenario_with(request_with())
    )
    assert sorted(path.name for path in out.iterdir()) == [
        "bundle.tar",
        OBJECTS,
        "conformance.json",
        "manifest.json",
    ]
    assert package_digest(directory) == package_digest(out)
    report = check_package(out, checks=FAST)
    assert report.ok, report.format(verbose=True)
    # A scenario without objects that name files is packed unchanged.
    plain = development(tmp_path / "plain", scenario_with())
    shutil.rmtree(plain / "conformance-objects")
    before = (plain / "conformance.json").read_bytes()
    assert main(["component", "pack", str(plain), "-o", str(tmp_path / "p2")]) == 0
    assert (tmp_path / "p2" / "conformance.json").read_bytes() == before
    assert not (tmp_path / "p2" / OBJECTS).exists()


def test_pack_refuses_a_scenario_that_is_not_in_package_form(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = development(tmp_path)

    def refusal(document: dict[str, Any]) -> dict[str, Any]:
        write(directory / "conformance.json", document)
        out = tmp_path / "out"
        capsys.readouterr()
        assert (
            main(["component", "pack", str(directory), "-o", str(out), "--json"]) == 2
        )
        assert not out.exists()
        (found,) = last_document(capsys)["refusals"]
        return found

    found = refusal(scenario_with(dev_request()) | {"package": "../elsewhere"})
    assert found["code"] == "scenario_invalid"
    assert "awere component check SCENARIO" in found["fix"]
    assert "check_scenario_file" not in found["fix"]
    found = refusal(scenario_with() | {"run_spec": "run-spec.json"})
    assert found["code"] == "scenario_invalid"
    found = refusal(scenario_with(dev_request("pixel.png")))
    assert (
        found["code"] == "scenario_invalid" and "conformance-objects/" in found["why"]
    )
    found = refusal(scenario_with(dev_request("conformance-objects/missing.png")))
    assert found["code"] == "scenario_object_unavailable"
    # conformance-objects/ follows the development-directory rules: a reference to an
    # ignored entry is refused, and so is a link or a special file that no request
    # names; an ignored entry is never looked at.
    hidden = directory / "conformance-objects" / ".hidden"
    hidden.mkdir()
    shutil.copyfile(directory / "conformance-objects" / "pixel.png", hidden / "p.png")
    found = refusal(scenario_with(dev_request("conformance-objects/.hidden/p.png")))
    assert found["code"] == "scenario_invalid" and "'.'" in found["why"]
    (hidden / "loop").symlink_to(hidden)
    stray = directory / "conformance-objects" / "unused"
    stray.symlink_to(directory / "manifest.json")
    found = refusal(scenario_with(dev_request()))
    assert found["code"] == "source_link_present" and "unused" in found["why"]
    stray.unlink()
    os.mkfifo(stray)
    found = refusal(scenario_with(dev_request()))
    assert found["code"] == "source_link_present"
    stray.unlink()
    write(directory / "conformance.json", scenario_with(dev_request()))
    assert main(["component", "pack", str(directory), "-o", str(tmp_path / "ok")]) == 0
    found = refusal(scenario_with(request_with()))
    assert found["code"] == "scenario_invalid" and "object_pointers" in found["why"]
    found = refusal(scenario_with() | {"version": 2})
    assert found["code"] == "version_unsupported"


# External scenarios: the package by path and digest -------------------------------------


def pooled(tmp_path: Path) -> Path:
    """A package directory named by its digest, the way a pool names it, that holds no
    scenario and no objects."""
    package = echo(tmp_path)
    (package / "conformance.json").unlink()
    digest = package_digest(package)
    named = tmp_path / "pool" / ("sha256-" + digest.removeprefix("sha256:"))
    named.parent.mkdir()
    package.rename(named)
    return named


def external(tmp_path: Path, **change: Any) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir(exist_ok=True)
    pool = (
        pooled(tmp_path)
        if not (tmp_path / "pool").exists()
        else next((tmp_path / "pool").iterdir())
    )
    document = scenario_with(request_with()) | {
        "package": os.path.relpath(pool, suite),
        "digest": "sha256:" + pool.name.removeprefix("sha256-"),
    }
    return write(suite / "scenario.json", document | change)


def test_a_scenario_outside_its_package_takes_the_objects_from_beside_itself(
    tmp_path: Path,
) -> None:
    scenario = external(tmp_path)
    suite = scenario.parent
    # The package has no objects and the scenario names none by path: they are by digest
    # beside the scenario file.
    refused_here = pytest.raises(ScenarioFault, match="cannot be read")
    with refused_here as raised:
        check_scenario_file(scenario, checks=FAST)
    assert raised.value.code == "scenario_object_unavailable"
    stored(suite)
    report = check_scenario_file(scenario, checks=FAST)
    assert report.ok, report.format(verbose=True)


def test_the_package_digest_and_the_name_of_a_pool_directory_are_verified(
    tmp_path: Path,
) -> None:
    scenario = external(tmp_path)
    stored(scenario.parent)
    pool = next((tmp_path / "pool").iterdir())
    document = json.loads(scenario.read_text())
    wrong = "sha256:" + "0" * 64

    def faulty(change: dict[str, Any], pointer: str, match: str) -> None:
        write(scenario, document | change)
        with pytest.raises(ScenarioFault, match=match) as raised:
            check_scenario_file(scenario, checks=FAST)
        assert raised.value.code == "scenario_package_invalid"
        assert raised.value.pointer == pointer

    faulty({"digest": wrong}, "/digest", "not the sha256:0+ that the scenario says")
    # Without a `digest` a pool directory is still checked against its own name.
    change_bundle(pool, {"added.txt": "changed"})
    without = {k: v for k, v in document.items() if k != "digest"}
    write(scenario, without)
    with pytest.raises(ScenarioFault, match="its name is not its digest") as raised:
        check_scenario_file(scenario, checks=FAST)
    assert (raised.value.code, raised.value.pointer) == (
        "scenario_package_invalid",
        "/package",
    )
    assert "delete it and install the package again" in raised.value.fix
    change_bundle(pool, {"added.txt": None})
    # A file that no package has is a fault of the package as well.
    (pool / "added.txt").write_text("changed")
    write(scenario, without)
    with pytest.raises(ScenarioFault, match="which no component package has"):
        check_scenario_file(scenario, checks=FAST)
    (pool / "added.txt").unlink()
    write(scenario, document | {"digest": "sha256:abc"})
    with pytest.raises(ScenarioFault, match="not sha256") as raised:
        check_scenario_file(scenario, checks=FAST)
    assert raised.value.pointer == "/digest"
    # The digest of the package that the scenario sits in is verified too.
    inside = tmp_path / "inside"
    inside.mkdir()
    package = echo(inside)
    write(package / "conformance.json", scenario_with() | {"digest": wrong})
    with pytest.raises(ScenarioFault, match="not the sha256:0+") as raised:
        check_package(package)
    assert raised.value.pointer == "/digest"


def test_a_package_that_cannot_be_found_is_a_fault_of_the_scenario(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    file = write(suite / "scenario.json", scenario_with())
    with pytest.raises(ScenarioFault, match="names no `package`") as raised:
        check_scenario_file(file)
    assert (raised.value.code, raised.value.pointer) == ("scenario_package_invalid", "")
    for named, match, code in (
        (
            "nowhere",
            "neither a component package nor a development",
            "scenario_package_invalid",
        ),
        ("/abs", "absolute path", "scenario_invalid"),
        (3, "not a path", "scenario_invalid"),
    ):
        write(file, scenario_with() | {"package": named})
        with pytest.raises(ScenarioFault, match=match) as raised:
            check_scenario_file(file)
        assert (raised.value.code, raised.value.pointer) == (code, "/package")
    with pytest.raises(ScenarioFault, match="names no `package`: the component"):
        check_package(echo(tmp_path), scenario_with() | {"package": "."})


# The run-spec form ------------------------------------------------------------------------


def run_spec_scenario(tmp_path: Path, **change: Any) -> Path:
    spec = spec_path("turn-based")
    document = {
        "format": "awere.conformance-scenario",
        "version": 1,
        "run_spec": os.path.relpath(spec, tmp_path),
        "deterministic": False,
    }
    return write(tmp_path / "scenario.json", document | change)


def test_a_run_spec_scenario_checks_the_components_of_the_run_spec(
    tmp_path: Path,
) -> None:
    scenario = run_spec_scenario(tmp_path)
    report = check_scenario_file(scenario, checks=["declarations", "run"])
    assert report.ok, report.format(verbose=True)
    assert set(report.subjects) >= {"agent", "world"} and not report.deterministic
    # The scenario is where determinism is declared, and it picks the instances.
    scenario = run_spec_scenario(tmp_path, deterministic=True)
    report = check_scenario_file(scenario, checks=["declarations"], subjects=["world"])
    assert report.deterministic and report.subjects == ("world",)


def test_a_run_spec_scenario_has_its_two_members_only(tmp_path: Path) -> None:
    scenario = run_spec_scenario(tmp_path, config={})
    with pytest.raises(ScenarioFault, match="`config` is not a member") as raised:
        check_scenario_file(scenario)
    assert (raised.value.code, raised.value.pointer) == ("scenario_invalid", "/config")
    scenario = run_spec_scenario(tmp_path, package="x")
    with pytest.raises(ScenarioFault) as raised:
        check_scenario_file(scenario)
    assert raised.value.pointer == "/package"
    for named, match in (
        ("nowhere.json", "cannot be read"),
        ("scenario.json", "not a run spec"),
    ):
        write(scenario, json.loads(scenario.read_text()) | {"run_spec": named})
        scenario_document = json.loads(scenario.read_text())
        scenario_document.pop("package", None)
        write(scenario, scenario_document)
        with pytest.raises(ScenarioFault, match=match) as raised:
            check_scenario_file(scenario)
        assert (raised.value.code, raised.value.pointer) == (
            "scenario_invalid",
            "/run_spec",
        )
    write(scenario, scenario_document | {"deterministic": "yes"})
    with pytest.raises(ScenarioFault, match="not true or false"):
        check_scenario_file(scenario)


def test_a_run_spec_file_is_not_a_scenario(tmp_path: Path) -> None:
    with pytest.raises(ScenarioFault, match="the file is a run spec") as raised:
        check_scenario_file(spec_path("turn-based"))
    assert raised.value.code == "scenario_is_run_spec"
    assert '"run_spec": "<the run spec file' in raised.value.fix
    package_scenario = write(tmp_path / "s.json", scenario_with())
    with pytest.raises(
        ScenarioFault, match="a package scenario has the one subject"
    ) as raised:
        check_scenario_file(package_scenario, subjects=["a"])
    assert raised.value.code == "conformance_unusable"


# Refusals point at the faulty member ------------------------------------------


def test_every_fault_of_the_requests_points_at_the_request(tmp_path: Path) -> None:
    package = echo(tmp_path)
    stored(package)
    good = request_with()

    def faulty(pointer: str, match: str, **change: Any) -> None:
        refused(
            package,
            scenario_with(good, good | {"at": "1"} | change),
            "scenario_invalid",
            pointer,
            match,
        )

    faulty("/requests/1/port", "not a request input port", port="answer")
    faulty("/requests/1/at", "would never be sent", at="3")
    faulty("/requests/1/at", "whole number of nanoseconds", at="1/3")
    faulty("/requests/1/at", "not a nonnegative rational", at="-1")
    faulty("/requests/1/at", "written as text", at=1)
    refused(
        package,
        scenario_with(good, {"at": "1", "port": "ask"}),
        "scenario_invalid",
        "/requests/1",
        "members at, port and value",
    )
    refused(
        package,
        scenario_with(good) | {"requests": [good, 3]},
        "scenario_invalid",
        "/requests",
        "not a list of objects",
    )
    injection = {"at": "0", "port": "ask", "value": {}}
    refused(
        package,
        scenario_with() | {"injections": [injection]},
        "scenario_invalid",
        "/injections/0",
        "targets a request port",
    )
    refused(
        package,
        scenario_with() | {"injections": [injection | {"object_pointers": []}]},
        "scenario_invalid",
        "/injections/0/object_pointers",
        "carries no objects",
    )
    refused(
        package,
        scenario_with() | {"extra": 1},
        "scenario_invalid",
        "/extra",
        "not a member",
    )
    refused(package, scenario_with() | {"end": "x"}, "scenario_invalid", "/end", "end")
    refused(
        package,
        scenario_with() | {"credentials": {"a": 1}},
        "scenario_invalid",
        "/credentials",
        "credentials",
    )


# The command line -------------------------------------------------------------------------


def last_document(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    return json.loads(capsys.readouterr().out.splitlines()[-1])


def test_a_scenario_fault_is_a_refusal_with_its_own_fix_and_pointer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    package = echo(tmp_path)
    write(package / "conformance.json", scenario_with(request_with(port="answer")))
    assert main(["component", "check", str(package), "--json"]) == 2
    document = last_document(capsys)
    check_document(document)
    (refusal,) = document["refusals"]
    assert refusal["code"] == "scenario_invalid"
    assert refusal["pointer"] == "/requests/0/port"
    assert "request 0" in refusal["why"] and refusal["fix"]
    assert "manifest.json" not in json.dumps(refusal)
    assert main(["component", "check", str(package)]) == 2
    err = capsys.readouterr().err
    assert "scenario_invalid" in err and "pointer: /requests/0/port" in err


def test_the_command_line_checks_a_scenario_file_of_the_development_form(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    package = echo(tmp_path)
    scenario = write(
        tmp_path / "development-scenario.json", scenario_with(dev_request())
    )
    scenario_document = json.loads(scenario.read_text()) | {
        "package": os.path.relpath(package, tmp_path)
    }
    write(scenario, scenario_document)
    arguments = ["component", "check", str(scenario), *SCHEMA_ARGUMENTS, "--json"]
    assert main(arguments) == 2
    refusal = last_document(capsys)["refusals"][0]
    assert refusal["code"] == "scenario_object_unavailable"
    assert refusal["pointer"] == "/requests/0/objects/0/file"
    # The data file is read below the scenario's directory, never from the package.
    with_data(tmp_path)
    assert main(arguments) == 0
    assert last_document(capsys)["ok"] is True
    # Inside a package the development form is refused, with pack as the fix.
    write(package / "conformance.json", scenario_with(dev_request()))
    arguments = ["component", "check", str(package), *SCHEMA_ARGUMENTS, "--json"]
    assert main(arguments) == 2
    refusal = last_document(capsys)["refusals"][0]
    assert refusal["code"] == "scenario_needs_development"
    assert "awere component pack" in refusal["fix"]


def test_a_development_directory_is_checked_as_its_package(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = development(tmp_path)
    arguments = ["component", "check", str(directory), *SCHEMA_ARGUMENTS, "--json"]
    assert main(arguments) == 0
    document = last_document(capsys)
    check_document(document)
    assert document["package_digest"] == package_digest(directory)


def test_a_run_spec_file_given_to_the_command_line_is_refused_with_the_fix(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["component", "check", str(spec_path("turn-based")), "--json"]) == 2
    (refusal,) = last_document(capsys)["refusals"]
    assert refusal["code"] == "scenario_is_run_spec"
    assert "run_spec" in refusal["fix"]


def test_the_codes_of_the_faults_are_the_documented_ones() -> None:
    root = Path(__file__).parents[2]
    versioning = (root / "spec" / "S0-versioning.md").read_text()
    scenarios = (root / "spec" / "S2-component-model.md").read_text()
    schema_sources = (root / "spec" / "S11-command-line.md").read_text()
    docs = (root / "docs" / "reference" / "conformance.md").read_text()
    for code in CODES:
        if code in {"scenario_is_run_spec", "version_unsupported"}:
            chapter = versioning
        elif code.startswith("scenario_") or code == "conformance_unusable":
            chapter = scenarios
        else:
            chapter = schema_sources
        assert f"`{code}`" in chapter, code
        assert f"`{code}`" in docs, code


def test_every_code_a_check_can_refuse_with_is_one_of_the_codes() -> None:
    """The faults raised in the suite's source, and every problem code of a schema
    package (which `--schemas` re-raises), are in `CODES`, so the test above covers
    them."""
    import re

    root = Path(__file__).parents[2] / "src" / "awere"
    raised = set()
    for path in [
        *(root / "component_conformance").glob("*.py"),
        *(root / "package").glob("*.py"),
    ]:
        raised |= set(re.findall(r'ScenarioFault\(\s*"(\w+)"', path.read_text()))
    package = (root / "schemas" / "package.py").read_text()
    pool = (root / "schemas" / "pool.py").read_text()
    raised |= set(
        re.findall(r'Problem\(\s*"(\w+)"', package.split("def _release_files", 1)[1])
    )
    raised |= set(re.findall(r'SchemaPoolError\(\s*"(\w+)"', pool))
    # Only `show schema` and `remove schema` select by name; a check never does.
    raised -= {"schema_ambiguous", "schema_unknown"}
    assert raised and raised <= set(CODES), sorted(raised - set(CODES))


def test_a_scenario_in_memory_is_checked_in_either_form(tmp_path: Path) -> None:
    run_spec = json.loads(run_spec_scenario(tmp_path).read_text())
    report = check_scenario(run_spec, tmp_path, checks=["declarations"])
    assert report.ok and not report.deterministic
    echo(tmp_path)
    stored(tmp_path)  # beside the scenario, which would be in tmp_path
    report = check_scenario(
        scenario_with(request_with()) | {"package": "echo_object"},
        tmp_path,
        checks=FAST,
    )
    assert report.ok, report.format(verbose=True)


def test_the_deterministic_option_of_the_python_entry_points_is_gone(
    tmp_path: Path,
) -> None:
    echo(tmp_path)
    with pytest.raises(TypeError, match="declared in the scenario"):
        check_package(tmp_path / "echo_object", deterministic=True)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="unexpected option 'bogus'"):
        check_package(tmp_path / "echo_object", bogus=1)  # type: ignore[call-arg]


def test_a_component_environment_without_awere_runs_a_scenario_with_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subject runs in its own environment, here one without `awere` and without
    the SDK installed. The bundle carries the SDK. The framework runs the requester
    internally and the subject's launcher finds the shim on `PATH` (S5 5.2.1 item 6).
    """
    import sys

    shim = tmp_path / "shim"
    shim.mkdir()
    python = shim / "python3"
    # `-S` leaves site-packages out, where `awere` and `awere_sdk` are installed.
    used = tmp_path / "shim-used"
    python.write_text(
        f'#!/bin/sh\necho "$0" >> {used}\nexec {sys.executable} -B -S "$@"\n'
    )
    python.chmod(0o755)
    probe = subprocess.run(
        [
            str(python),
            "-c",
            "for name in ('awere', 'awere_sdk'):\n"
            " try:\n  __import__(name)\n except ImportError:\n  print('no', name)",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
    )
    assert probe.stdout.split("\n")[:2] == ["no awere", "no awere_sdk"], probe.stderr
    echo(tmp_path)
    stored(tmp_path)
    monkeypatch.setenv("PATH", str(shim), prepend=os.pathsep)
    report = check_scenario(
        scenario_with(request_with()) | {"package": "echo_object"},
        tmp_path,
        checks=FAST,
    )
    assert report.ok, report.format(verbose=True)
    assert str(python) in used.read_text().split()


def test_the_requester_package_is_a_fixed_file_and_its_requests(tmp_path: Path) -> None:
    from awere.component_conformance.requester import PEER_HOST, write_requester

    write_requester(tmp_path / "requester", {"ports": []}, [])
    files = bundle_files(tmp_path / "requester")
    assert sorted(files) == ["host", "requester.json"]
    executable, launcher = files["host"]
    assert executable and launcher == PEER_HOST
    assert json.loads(files["requester.json"][1])["requests"] == []


def test_objects_that_do_not_match_the_port_schema_are_a_scenario_fault(
    tmp_path: Path,
) -> None:
    """The listed pointers must be the positions where the port's schema finds a
    reference: a fault of the scenario with a pointer, not a failure of the run."""
    package = echo(tmp_path)
    stored(package)
    base = request_with()
    without = {k: v for k, v in base.items() if k != "object_pointers"}
    for request in (without, base | {"object_pointers": []}):
        fault = refused(
            package,
            scenario_with(request),
            "scenario_request_value_invalid",
            "/requests/0/object_pointers",
            "objects listed are none, but the schema obj.ask 1.0 of port 'ask' finds "
            r"objects at \['/image'\]",
        )
        assert "not of the component" in fault.fix


def test_a_scenario_names_its_format_and_version_in_a_file_and_in_memory(
    tmp_path: Path,
) -> None:
    """An unversioned scenario cannot be told from the current one, so it is refused
    (S0 0.4, S2 2.13 item 4)."""
    package = echo(tmp_path)
    stored(package)
    full = scenario_with(request_with())
    for member in ("format", "version"):
        scenario = {k: v for k, v in full.items() if k != member}
        fault = refused(
            package, scenario, "scenario_invalid", f"/{member}", f"names no `{member}`"
        )
        assert '"version": 1' in fault.fix and "awere.conformance-scenario" in fault.fix
        with pytest.raises(ScenarioFault) as raised:
            check_scenario(scenario | {"package": "echo_object"}, tmp_path)
        assert raised.value.pointer == f"/{member}"
        path = write(
            tmp_path / f"no-{member}.json", scenario | {"package": "echo_object"}
        )
        with pytest.raises(ScenarioFault) as raised:
            check_scenario_file(path)
        assert (raised.value.code, raised.value.pointer) == (
            "scenario_invalid",
            f"/{member}",
        )
    run_spec = json.loads(run_spec_scenario(tmp_path).read_text())
    for member in ("format", "version"):
        bare = {k: v for k, v in run_spec.items() if k != member}
        with pytest.raises(ScenarioFault) as raised:
            check_scenario(bare, tmp_path, checks=["declarations"])
        assert raised.value.pointer == f"/{member}"


def test_no_scenario_fault_falls_into_the_generic_package_fix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run spec without instances and a manifest that is not JSON are faults of the
    scenario's target, each with a code and a pointer."""
    spec = tmp_path / "bare-spec.json"
    spec.write_text(
        json.dumps(
            {
                "format": "awere.run-spec",
                "version": 1,
                "components": {},
                "options": {"isolation": "debug"},
            }
        )
    )
    scenario = run_spec_scenario(tmp_path, run_spec="bare-spec.json")
    assert main(["component", "check", str(scenario), "--json"]) == 2
    (refusal,) = last_document(capsys)["refusals"]
    assert (refusal["code"], refusal["pointer"]) == ("scenario_invalid", "/run_spec")
    assert "no `instances`" in refusal["why"]

    package = echo(tmp_path)
    (package / "manifest.json").write_text("{ not json")
    assert main(["component", "check", str(package), "--json"]) == 2
    (refusal,) = last_document(capsys)["refusals"]
    assert refusal["code"] == "scenario_package_invalid" and refusal["pointer"] == ""
    assert "manifest.json" in refusal["why"]
    assert "a package needs manifest.json" not in json.dumps(refusal)
    (package / "manifest.json").unlink()
    assert main(["component", "check", str(package), "--json"]) == 2
    (refusal,) = last_document(capsys)["refusals"]
    assert refusal["code"] == "scenario_package_invalid"


@pytest.mark.parametrize(
    ("format_id", "code"),
    [
        ("awere.run-spec", "scenario_is_run_spec"),
        ("other", "scenario_invalid"),
    ],
)
def test_scenario_checks_format_before_missing_version(
    format_id: str, code: str
) -> None:
    from awere.package.scenario import ScenarioFault, check_head

    with pytest.raises(ScenarioFault) as error:
        check_head({"format": format_id})
    assert (error.value.code, error.value.pointer) == (code, "/format")

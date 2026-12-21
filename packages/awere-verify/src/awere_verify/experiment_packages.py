"""Component identities and image inventory (S2 2.3 and S7A 7A.4)."""

import hashlib
import re
import tarfile

from .experiment_archive import BUFFER_SIZE, ZIP_ERRORS
from .experiment_tar import headers
from .records import DIGEST, check, unsupported
from .wire import Invalid, decode, digest_name, matches, path_ok, require

TAR_FILE = r"(?:bundle|data/[a-z][a-z0-9-]*)\.tar(?:\.gz)?"
SCENARIO = "conformance.json"
SCENARIO_OBJECTS = "conformance-objects.tar"


def _length(digest, size):
    digest.update(size.to_bytes(8, "big"))


def _frame(digest, data):
    _length(digest, len(data))
    digest.update(data)


def _file_start(digest, name, executable, size):
    _frame(digest, name.encode("utf-8"))
    digest.update(bytes((executable,)))
    _length(digest, size)


def _tar(digest, archive, path, prefix, budget, *, nonempty=False):
    """Stream tar members into the package digest, checking file kinds and paths."""
    try:
        with (
            archive.seekable(path, budget) as (stream, length),
            tarfile.open(
                fileobj=stream,
                mode="r:",
                tarinfo=headers(budget, stream),
                encoding="utf-8",
                errors="strict",
            ) as tar,
        ):
            entries = {}
            for member in tar:
                budget.member(member, length)
                name = member.name
                require(path_ok(name), f"{path}: invalid tar path {name!r}")
                require(name not in entries, f"{path}: repeated tar path {name!r}")
                require(
                    (
                        member.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        and member.mode in (0o644, 0o755)
                    )
                    or (member.isdir() and member.mode == 0o755),
                    f"{path}: invalid tar type or mode for {name!r}",
                )
                entries[name] = member
            files = sorted(name for name, member in entries.items() if member.isfile())
            require(files or not nonempty, f"{path}: empty data part")
            dirs = {name for name, member in entries.items() if member.isdir()}
            for name in files:
                parent = name.rpartition("/")[0]
                while parent:
                    require(
                        parent not in entries or entries[parent].isdir(),
                        f"{path}: invalid tar directory structure",
                    )
                    dirs.discard(parent)
                    parent = parent.rpartition("/")[0]
            require(not dirs, f"{path}: invalid tar directory structure")
            if prefix == "/conformance-objects/":
                require(
                    all(matches(r"sha256-[0-9a-f]{64}", name) for name in files),
                    f"{path}: invalid conformance object path",
                )
            for name in files:
                member = entries[name]
                _file_start(
                    digest, prefix + name, bool(member.mode & 0o111), member.size
                )
                file = tar.extractfile(member)
                require(file is not None, f"{path}: missing bytes for {name!r}")
                assert file is not None
                with file:
                    while chunk := file.read(BUFFER_SIZE):
                        digest.update(chunk)
    except Invalid:
        raise
    except (tarfile.TarError, *ZIP_ERRORS) as error:
        raise Invalid(f"{path}: unreadable tar: {error}") from None


def package(archive, row, budget):
    """Check a package digest and return its image declaration."""
    identity = row["package_digest"]
    prefix = "components/" + digest_name(identity) + "/"
    paths = {entry["path"] for entry in row["files"]}
    manifest_path = prefix + "manifest.json"
    require("manifest.json" in paths, f"{prefix}: missing manifest.json")
    bundle = paths & {"bundle.tar", "bundle.tar.gz"}
    require(len(bundle) == 1, f"{prefix}: expected one bundle")
    require(
        all(
            re.fullmatch(TAR_FILE, path)
            or path in ("manifest.json", SCENARIO, SCENARIO_OBJECTS)
            for path in paths
        ),
        f"{prefix}: extra package file",
    )
    raw = archive.read(manifest_path)
    budget.charge(len(raw), "decoded package bytes and other expanded bytes")
    manifest = decode(raw, manifest_path, strictly=False)
    require(type(manifest) is dict, f"{manifest_path}: invalid manifest header")
    format_id = manifest.get("format")
    require(
        format_id in ("awere.manifest", "awere.network-package"),
        f"{manifest_path}: invalid manifest format",
    )
    require("version" in manifest, f"{manifest_path}: missing version")
    version = manifest["version"]
    require(
        type(version) is int and version == 1,
        f"{manifest_path}: {unsupported(format_id, version, '1')}",
    )
    image = manifest.get("image")
    if "image" in manifest or manifest["format"] == "awere.network-package":
        require(
            type(image) is dict
            and "digest" in image
            and not (image.keys() - {"digest", "reference"})
            and not check(DIGEST, image["digest"])
            and (
                "reference" not in image
                or (type(image["reference"]) is str and image["reference"])
            ),
            f"{manifest_path}: invalid image declaration",
        )
    data = manifest.get("data", {})
    require(
        type(data) is dict and all(type(entry) is dict for entry in data.values()),
        f"{manifest_path}: invalid data declaration",
    )
    parts = {
        path.split("/", 1)[1].split(".", 1)[0]: path
        for path in paths
        if path.startswith("data/")
    }
    wanted = {
        name
        for name, entry in data.items()
        if not entry.get("bound") or entry.get("optional")
    }
    require(
        parts.keys() == wanted
        and len(parts) == sum(p.startswith("data/") for p in paths),
        f"{prefix}: wrong package data parts",
    )
    require(
        SCENARIO_OBJECTS not in paths or SCENARIO in paths,
        f"{prefix}: conformance objects without scenario",
    )

    digest = hashlib.sha256()
    _frame(digest, raw)
    _tar(digest, archive, prefix + next(iter(bundle)), "", budget)
    for name, path in sorted(parts.items()):
        _tar(digest, archive, prefix + path, f"/data/{name}/", budget, nonempty=True)
    if SCENARIO in paths:
        scenario = archive.read(prefix + SCENARIO)
        budget.charge(len(scenario), "decoded package bytes and other expanded bytes")
        _file_start(digest, "/" + SCENARIO, False, len(scenario))
        digest.update(scenario)
    if SCENARIO_OBJECTS in paths:
        _tar(
            digest, archive, prefix + SCENARIO_OBJECTS, "/conformance-objects/", budget
        )
    require(
        "sha256:" + digest.hexdigest() == identity, f"{prefix}: package digest differs"
    )
    return image


def images(rows, manifests, known_packages):
    """Verify image membership and references against the carried manifests."""
    by_digest = {row["digest"]: row for row in rows}
    for row in rows:
        image = row["digest"]
        require(
            row["packages"] and set(row["packages"]) <= known_packages,
            f"image row {image}: package inventory differs",
        )
        present = set(row["packages"]) & manifests.keys()
        references = set()
        for package_digest in present:
            manifest_image = manifests[package_digest]
            require(
                manifest_image and manifest_image["digest"] == image,
                f"image row {image}: package {package_digest} names another image or none",
            )
            if "reference" in manifest_image:
                references.add(manifest_image["reference"])
        listed = set(row["references"])
        require(
            references <= listed
            and (len(present) != len(row["packages"]) or references == listed),
            f"image row {image}: references differ from carried manifests",
        )
    for package_digest, image in manifests.items():
        if image:
            row = by_digest.get(image["digest"])
            require(
                row is not None and package_digest in row["packages"],
                f"package {package_digest}: no matching image row",
            )

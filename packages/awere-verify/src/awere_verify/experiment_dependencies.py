"""Cross-row checks and the dependency walk of S7A 7A.4."""

from .schema_document import check_carried_schema
from .wire import (
    UNKNOWN_BUILTIN,
    digest_name,
    ordered,
    path_ok,
    require,
    schema_catalog,
    unknown_builtin,
    validate_document,
)


def schema_rows(archive, rows):
    """Read carried schema identities and confirm the document named by each path."""
    schemas = {}
    for row in rows:
        path = row["path"]
        doc = archive.document(path)
        check_carried_schema(doc, path)
        schemas[doc["id"] + "@" + doc["version"]] = row["digest"]
    return schemas


def _tree_nodes(row, archive, blobs):
    path = row["member"]["path"]
    nodes = archive.document(path)
    # S7A 7A.4. NodeDocument closes both TreeNode variants in document_forms.json.
    validate_document(
        "experiment-export-1.0", nodes, f"{path}: node document", root="NodeDocument"
    )
    file_digests, directories = set(), {""}
    size, files, prior = 0, 0, ""
    for index, node in enumerate(nodes):
        label = f"{path}: node {index}"
        name = node["path"]
        require(
            path_ok(name) and name > prior,
            f"{label}: invalid or unordered node path {name!r}",
        )
        require(
            name.rpartition("/")[0] in directories,
            f"{label}: parent is not a directory node",
        )
        prior = name
        if node["kind"] == "directory":
            directories.add(name)
        else:
            digest = node["digest"]
            require(
                digest in blobs and blobs[digest] == node["size"],
                f"{label}: missing blob or wrong blob size",
            )
            file_digests.add(digest)
            size += node["size"]
            files += 1
    require(
        (size, files) == (row["size"], row["files"]),
        f"{path}: wrong tree total or file count",
    )
    return file_digests


def trees(archive, content, budget):
    """Validate availability, privacy fields and the exact carried data closure."""
    protected = content["protect_data"]
    has_carried = any(row["state"] == "carried" for row in content["data"])
    names, file_digests = set(), set()
    blobs = {row["digest"]: row["size"] for row in content["blobs"]}
    for row in content["data"]:
        label = f"data {row['digest']}"
        state = row["state"]
        carried, referenced = state == "carried", state == "referenced"
        require(not (protected and carried), f"{label}: protected tree is carried")
        require(("member" in row) == carried, f"{label}: wrong member presence")
        require(("reason" in row) == referenced, f"{label}: wrong reason presence")
        require(("names" in row) == (not protected), f"{label}: wrong names presence")
        for field in ("size", "files"):
            require(
                (field in row) == (not protected and (carried or referenced)),
                f"{label}: wrong {field} presence",
            )
        if referenced:
            reason = row["reason"]
            require(
                reason != "not_requested" or not has_carried,
                f"{label}: not_requested conflicts with a carried tree",
            )
            require(
                (reason == "protected") == protected,
                f"{label}: wrong protection reason",
            )
        aliases = row.get("names", [])
        ordered(aliases, f"{label} names")
        require(
            not names.intersection(aliases),
            f"{label}: name occurs in more than one row",
        )
        names.update(aliases)
        if carried:
            path = f"data/trees/{digest_name(row['digest'])}.json"
            require(
                (row["member"]["path"], row["member"]["digest"])
                == (path, row["digest"]),
                f"{label}: tree member path or digest differs",
            )
            file_digests.update(_tree_nodes(row, archive, blobs))
            budget.charge(
                row["size"], "materialized tree bytes and other expanded bytes"
            )
    require(file_digests == blobs.keys(), "the blob set differs from the carried trees")


def lock_dependencies(lock, origin):
    """Return dependencies of a lock already checked by the lock reader."""
    subjects = list(lock["instances"].items())
    subjects.extend((row["id"], row) for row in lock["dynamic_instances"])
    packages = {row["package"] for row in lock["network"].get("packages", {}).values()}
    data, externals = set(), set()
    for name, row in subjects:
        packages.add(row["component"]["package_digest"])
        for entry, source in row.get("data_bindings", {}).items():
            if "path" in source:
                externals.add((origin, name, entry))
            if "digest" in source:
                data.add(source["digest"])
    return packages, lock["schemas"], data, externals


def check_inventory(archive, content, evidence):
    """Validate inventory cross-references and the claims of readable locks."""
    present = {row["package_digest"] for row in content["components"]}
    absent = {row["package_digest"] for row in content["packages_missing"]}
    require(not present & absent, "carried and missing package rows overlap")
    packages = present | absent
    unchecked = set()
    carried = schema_rows(archive, content["schemas"])
    missing = {
        row["id"] + "@" + row["version"]: row["digest"]
        for row in content["schemas_missing"]
    }
    require(
        not carried.keys() & missing.keys(), "carried and missing schema rows overlap"
    )
    schemas = carried | missing
    require(
        not schemas.keys() & schema_catalog().keys(),
        "built-in schema listed in the archive",
    )
    require(
        {row["digest"] for row in content["component_names"]} <= packages,
        "component name refers to an unlisted package",
    )

    trees_by_digest = {row["digest"] for row in content["data"]}
    external = {(e["origin"], e["subject"], e["entry"]) for e in content["externals"]}
    origins = {r["run_id"] for r in content["runs"]} | {
        s["path"].split("/", 1)[1] for s in content["sources"]
    }
    require(
        all(origin in origins for origin, _, _ in external),
        "external row names an unknown origin",
    )
    unchecked.update(
        f"{row['path']}: not checked: the exporter could not read this source"
        for row in content["unread_sources"]
    )
    witnessed = set()
    for origin, locks in evidence:
        for lock in locks:
            locked_packages, locked_schemas, locked_data, locked_external = (
                lock_dependencies(lock, origin)
            )
            require(
                locked_packages <= packages,
                f"{origin}: locked package absent from inventory: {sorted(locked_packages - packages)}",
            )
            for key, digest in locked_schemas.items():
                builtin = schema_catalog().get(key)
                if builtin is not None:
                    require(
                        digest == builtin,
                        f"{origin}: locked built-in schema {key} has wrong digest",
                    )
                elif unknown_builtin(key):
                    unchecked.add(f"{origin}: {UNKNOWN_BUILTIN} ({key})")
                else:
                    require(
                        key in schemas,
                        f"{origin}: locked schema {key} absent from inventory",
                    )
                    require(
                        schemas[key] == digest, f"{origin}: schema conflict for {key}"
                    )
            for digest in sorted(locked_data):
                require(
                    digest in trees_by_digest,
                    f"{origin}: locked tree {digest} absent from inventory",
                )
            require(
                locked_external <= external,
                f"{origin}: locked path source absent from externals",
            )
            witnessed.update(locked_external)
    if len(evidence) == len(content["runs"]) + len(content["sources"]) - len(
        content["unread_sources"]
    ):
        require(
            witnessed == external, "external row has no matching locked path source"
        )
    return sorted(unchecked)

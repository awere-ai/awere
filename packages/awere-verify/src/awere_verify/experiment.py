"""Independent verification of awere.experiment-export version 1."""

from operator import itemgetter

from . import canonical, records, report
from .container import Unreadable, decoded_zip_size
from .experiment_archive import ZIP_ERRORS, Archive, open_archive
from .experiment_dependencies import check_inventory, trees
from .experiment_documents import named_document
from .experiment_evidence import nested
from .experiment_packages import images, package
from .experiment_tar import TarBudget
from .schema_document import SCHEMA_PATH
from .terminal import visible_controls
from .wire import (
    NAME,
    RELEASE_VERSION,
    Invalid,
    component_name_ok,
    digest_name,
    matches,
    max_decoded_bytes,
    ordered,
    path_ok,
    require,
    size_refusal,
    validate_document,
)

ROOT = "experiment-export.json"
FORMAT = "awere.experiment-export"
PATH_ROWS = ("schemas", "sources", "attachments")
NEW_PATH_ROWS = ("specs", "changes", "blobs")
DEPENDENCIES = (
    "protect_data",
    "unread_sources",
    "components",
    "packages_missing",
    "schemas",
    "schemas_missing",
    "component_names",
    "data",
    "externals",
    "images",
)
CHECKS = {
    "container": "S7A 7A.1, 7A.4",
    "packages": "S2 2.3; S7A 7A.4",
    "trees": "S7A 7A.4 Node documents",
    "documents": "S6A; S10 10.8.1; S7A 7A.4",
    "dependencies": "S6B; S7A 7A.4 Reader checks",
}


def _root(archive):
    if ROOT not in archive.infos:
        raise Unreadable(f"no {ROOT}: not an {FORMAT} document")
    try:
        root = archive.document(ROOT, strictly=False)
    except Invalid as error:
        raise Unreadable(str(error)) from None
    if type(root) is not dict or root.get("format") != FORMAT:
        raise Unreadable(f"{ROOT}: not an {FORMAT} document")
    if "version" not in root:
        raise Unreadable(f"{ROOT}: missing version of {FORMAT}")
    version = root["version"]
    if type(version) is not int or version != 1:
        raise Unreadable(records.unsupported(FORMAT, version, "1"))
    return root


def _member_rows(content):
    rows = {}

    def add(path, row):
        require(path_ok(path) and "\\" not in path, f"invalid member path {path!r}")
        require(path != ROOT and path not in rows, f"duplicate member row for {path!r}")
        rows[path] = row

    ordered([row["run_id"] for row in content["runs"]], "runs")
    for row in content["runs"]:
        run_id = row["run_id"]
        path = row["path"]
        require(
            "/" not in run_id and path == f"runs/{run_id}.awere-run",
            f"runs: path differs from run id {run_id!r}",
        )
        add(path, row)
    ordered([row["package_digest"] for row in content["components"]], "components")
    for package_row in content["components"]:
        prefix = "components/" + digest_name(package_row["package_digest"]) + "/"
        ordered([row["path"] for row in package_row["files"]], prefix)
        for row in package_row["files"]:
            add(prefix + row["path"], row)
    for key in (*PATH_ROWS, *NEW_PATH_ROWS):
        listed = content[key]
        ordered([row["path"] for row in listed], key)
        for row in listed:
            path = row["path"]
            require(
                path.startswith(key + "/")
                if key != "blobs"
                else path == "data/blobs/" + digest_name(row["digest"]),
                f"{key}: invalid member path {path!r}",
            )
            add(path, row)

    require(
        all(matches(SCHEMA_PATH, row["path"]) for row in content["schemas"]),
        "schemas: invalid member path",
    )
    require(
        all(row["path"].count("/") == 1 for row in content["sources"]),
        "sources: invalid member name",
    )
    _source_collection(content["sources"], {row["run_id"] for row in content["runs"]})
    keys = {
        "packages_missing": ("package_digest",),
        "schemas_missing": ("id", "version"),
        "component_names": ("name", "version"),
        "data": ("digest",),
        "images": ("digest",),
        "externals": ("origin", "subject", "entry"),
        "unread_sources": ("path",),
    }
    for section, fields in keys.items():
        ordered([itemgetter(*fields)(row) for row in content[section]], section)
    unread = {row["path"] for row in content["unread_sources"]}
    require(
        unread <= {row["path"] for row in content["sources"]},
        "unread_sources must name members in sources",
    )
    require(
        content["protect_data"]
        or (not unread and content["experiment"].get("protect_data") is not True),
        "unread sources or project protection contradict the outer protect_data decision",
    )
    for row in content["images"]:
        ordered(row["references"], "image references")
        ordered(row["packages"], "image packages")
    for row in content["data"]:
        if "member" in row:
            add(row["member"]["path"], row["member"])
    for row in content["component_names"]:
        require(
            component_name_ok(row["name"]) and matches(RELEASE_VERSION, row["version"]),
            "invalid component identity",
        )
    for row in content["externals"]:
        require(matches(NAME, row["subject"]), "invalid external subject")
    return rows


def _source_collection(rows, runs):
    paths = [row["path"].removeprefix("sources/") for row in rows]
    full = {
        path.removesuffix(".awere-run") for path in paths if path.endswith(".awere-run")
    }
    require(not full & runs, f"conflicting sources for runs {sorted(full & runs)}")
    for path in paths:
        run_id, _, digest = path.removesuffix(".awere-ckpt").rpartition(".")
        if path.endswith(".awere-ckpt") and matches(r"sha256-[0-9a-f]{64}", digest):
            require(
                run_id not in full and run_id not in runs,
                f"sources/{path}: conflicting sources for run {run_id}",
            )


def _container(archive, root):
    version = root["version"]
    archive.structure(stored=True)
    validate_document(f"experiment-export-{version}.0", root, ROOT)
    require(
        canonical.encode(root) == archive.read(ROOT),
        f"{ROOT}: not canonical awere-json-1",
    )
    content = root["content"]
    require(
        canonical.digest(content) == root["content_root"],
        f"{ROOT}: content_root differs",
    )
    rows = _member_rows(content)
    archive.exact({ROOT, *rows})
    for path, row in rows.items():
        archive.verify(path, row)


def _packages(archive, content, budget):
    manifests = {
        row["package_digest"]: package(archive, row, budget)
        for row in content["components"]
    }
    missing = {row["package_digest"] for row in content["packages_missing"]}
    images(content["images"], manifests, manifests.keys() | missing)


def _documents(archive, content):
    for kind in ("specs", "changes"):
        for row in content[kind]:
            path = row["path"]
            named_document(path, archive.document(path, strictly=False), kind)


def _evidence(archive, content, key, source_key, budget):
    members, evidence = [], []
    excluded = {row["path"] for row in content.get("unread_sources", [])}
    missing_keys = False
    project_protected = content["experiment"].get("protect_data") is True
    outer_protected = content.get("protect_data", False)
    for kind, secret in (("runs", key), ("sources", source_key)):
        is_run = kind == "runs"
        for row in content[kind]:
            path = row["path"]
            status, detail, decoded = nested(
                archive, row, secret, run=is_run, named_sources=True, budget=budget
            )
            if decoded is not None:
                protected, _, project_protection = decoded
                if is_run and project_protection is not project_protected:
                    status = "fail"
                    detail = "project protection differs from the descriptor"
                elif protected and not outer_protected:
                    status = "fail"
                    detail = "outer protect_data omits protected evidence"
            members.append(dict(path=path, status=status, detail=detail))
            if not is_run and path in excluded:
                continue
            if decoded is not None and status != "fail":
                origin = row["run_id"] if is_run else path.split("/", 1)[1]
                evidence.append((origin, decoded[1]))
            missing_keys |= (
                status == "not_checked" and detail == "not verified: key needed"
            )
    return sorted(members, key=itemgetter("path")), evidence, missing_keys


def _check(checks, check, fn, *args):
    try:
        unchecked = fn(*args)
    except (Invalid, *ZIP_ERRORS) as error:
        checks[check] = "fail", str(error)
    else:
        checks[check] = (
            ("not_checked", "; ".join(unchecked)) if unchecked else ("pass", None)
        )


def verify(file, key=None, source_key=None, *, directory=None):
    """Verify one experiment, with distinct integrity and dependency results."""
    checks, members, dependencies = {}, [], None
    with open_archive(file) as z:
        if decoded_zip_size(z) > max_decoded_bytes.get():
            raise size_refusal("decoded experiment ZIP member bytes")
        archive = Archive(z, directory=directory)
        budget = TarBudget()
        root = _root(archive)
        version = root["version"]
        _check(checks, "container", _container, archive, root)
        if checks["container"][0] == "pass":
            content = root["content"]
            _check(checks, "packages", _packages, archive, content, budget)
            dependencies = {k: content[k] for k in DEPENDENCIES}
            _check(checks, "trees", trees, archive, content, budget)
            _check(checks, "documents", _documents, archive, content)
            members, evidence, missing_keys = _evidence(
                archive,
                content,
                key,
                source_key if source_key is not None else key,
                budget,
            )
            _check(checks, "dependencies", check_inventory, archive, content, evidence)
            status, detail = checks["dependencies"]
            if missing_keys and status != "fail":
                reason = "some carried locks need a key"
                checks["dependencies"] = (
                    "not_checked",
                    f"{detail}; {reason}" if detail else reason,
                )

    for expected in CHECKS:
        checks.setdefault(
            expected, ("not_checked", "the outer inventory is unreadable")
        )
    overall = checks | {
        member["path"]: (member["status"], member["detail"]) for member in members
    }
    return {
        **report.report_fields(CHECKS, checks),
        "input": {
            "kind": "experiment",
            "version": version,
            "content_root": root.get("content_root")
            if matches(r"sha256:[0-9a-f]{64}", root.get("content_root"))
            else None,
        },
        "verdict": report._verdict(overall),
        "members": members,
        "dependencies": dependencies,
    }


def text(doc):
    """Print the integrity verdict and the dependency inventory."""
    input_ = doc["input"]
    lines = [
        f"experiment export {input_['version']} (content root {input_['content_root']})  {doc['verdict']}"
    ]
    for check in doc["checks"]:
        if check["status"] != "pass":
            lines.append(f"  {check['id']} {check['status']}: {check['detail']}")
    for member in doc["members"]:
        detail = f": {member['detail']}" if member["detail"] else ""
        lines.append(f"  {member['path']}  {member['status']}{detail}")
    deps = doc["dependencies"]
    if deps is not None:
        lines += [
            "dependencies",
            f"  data protection: {'enabled' if deps['protect_data'] else 'disabled'}",
        ]
        for label, kind, field, status in (
            ("package", "components", "package_digest", "carried"),
            ("package", "packages_missing", "package_digest", "missing"),
            ("schema", "schemas", "path", "carried"),
            ("schema", "schemas_missing", "digest", "missing"),
        ):
            for row in deps[kind]:
                identity = (
                    row[field]
                    if "id" not in row
                    else f"{row['id']}@{row['version']} {row[field]}"
                )
                lines.append(f"  {label} {identity} {status}")
        for row in deps["data"]:
            detail = f" ({row['reason']})" if "reason" in row else ""
            lines.append(f"  tree {row['digest']} {row['state']}{detail}")
        for row in deps["externals"]:
            lines.append(f"  external {row['origin']} {row['subject']} {row['entry']}")
        for row in deps["images"]:
            references = ", ".join(row["references"]) or "no pull reference"
            lines.append(f"  image {row['digest']} {references}")
    return "\n".join(map(visible_controls, lines))

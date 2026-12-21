"""Verify the run exports and checkpoint files carried by an experiment."""

from contextlib import closing

from . import canonical, records, report, run_objects
from .container import (
    PROTECTION,
    ROOT,
    Export,
    KeyNeeded,
    Unreadable,
    decoded_zip_size,
    protection_problem,
)
from .experiment_archive import Archive, open_archive
from .experiment_dependencies import lock_dependencies, schema_rows
from .foldbase import state_digest
from .run_index import ObjectIndex
from .run_lock import read_lock
from .wire import (
    UNKNOWN_BUILTIN,
    Invalid,
    digest_name,
    form_check,
    ordered,
    require,
    schema_catalog,
    unknown_builtin,
    validate_document,
)

CHECKPOINT_ROOT = "checkpoint-file.json"


def nested(archive, row, key, *, run, named_sources, budget):
    """Return the result and the locks and protection of a readable member."""
    path = row["path"]
    try:
        with archive.seekable(path) as (file, _), open_archive(file) as z:
            budget.charge(
                decoded_zip_size(z),
                f"decoded {path} member bytes and other expanded bytes",
            )
            member = Archive(z, nested=True)
            if ROOT in member.infos and CHECKPOINT_ROOT not in member.infos:
                return _run(file, row, key, named_sources)
            if CHECKPOINT_ROOT in member.infos and ROOT not in member.infos and not run:
                member.structure(stored="envelope.json" in member.infos)
                protected, locks, unchecked = verify_checkpoint(
                    member, path, key, named=named_sources
                )
                if unchecked:
                    return (
                        "not_checked",
                        "; ".join(unchecked),
                        (protected, locks, None),
                    )
                return "pass", None, (protected, locks, None)
            raise Invalid(
                "expected a run export"
                if run
                else "expected a run export or checkpoint file"
            )
    except KeyNeeded:
        return "not_checked", "not verified: key needed", None
    except (Invalid, Unreadable, AttributeError, KeyError, TypeError) as error:
        return "fail", str(error), None


def _run(file, row, key, named_sources):
    results = report.Results()
    try:
        exp = Export(file, results.fail, key)
    except KeyNeeded:
        if results.failures.get("container"):
            return "fail", results.failures["container"][0], None
        raise
    with exp:
        result, _, _, _ = report.verify_open(
            exp, results, row.get("content_root"), [], key
        )
        faults = [check for check in result["checks"] if check["status"] == "fail"]
        unread = [
            check for check in result["checks"] if check["status"] == "not_checked"
        ]
        if faults:
            first = faults[0]
            return "fail", f"{first['id']}: {first['detail']}", None
        content = exp.content
        if content is None:
            return "not_checked", unread[0]["detail"], None
        run_id = content["run"]["run_id"]
        if "run_id" in row:
            require(row["run_id"] == run_id, "run id differs from the inventory row")
        elif named_sources:
            require(
                row["path"] == f"sources/{run_id}.awere-run",
                "source run id differs from its member name",
            )
        locks = [exp.lock(lock["content_digest"]) for lock in exp.run_locks]
        evidence = content["protect_data"], locks, content["project_protect_data"]
        if unread:
            first = unread[0]
            return "not_checked", f"{first['id']}: {first['detail']}", evidence
        return "pass", None, evidence


def verify_checkpoint(archive, label, key, *, named=False):
    """Verify an ordinary or sealed checkpoint and collect its lock."""
    format_ = "awere.checkpoint-file"
    archive.open_sealed(key, format_)
    root = archive.document(CHECKPOINT_ROOT)
    require(type(root) is dict and root.get("format") == format_, f"expected {format_}")
    require("version" in root, f"{label}: missing version of {format_}")
    version = root["version"]
    require(
        type(version) is int and version == 1,
        records.unsupported(format_, version, "1"),
    )
    validate_document("checkpoint-file-1.0", root, label)
    content = root["content"]
    require(
        canonical.digest(content) == root["content_root"],
        "checkpoint file content root differs",
    )
    ordered(content["tags"], "checkpoint file tags")
    if "containment_tags" in content:
        ordered(content["containment_tags"], "checkpoint file containment tags")
    form_check(
        records.nullable(records.DIGEST),
        content["source_export_root"],
        "checkpoint file source root",
    )
    if content["origin"] is not None:
        form_check(records.ORIGIN, content["origin"], "checkpoint file origin")
    form_check(PROTECTION, content["protection"], "checkpoint file protection")
    if problem := protection_problem(content, bool(archive.sealed)):
        raise Invalid(f"checkpoint file: {problem}")
    if archive.sealed:
        archive.root, archive.content = root, content
        archive.sealed.check(archive)
    ordered([row["digest"] for row in content["objects"]], "checkpoint objects")
    ordered([row["path"] for row in content["schemas"]], "checkpoint schemas")
    ordered(
        [canonical.encode(ref) for ref in content["external_objects"]],
        "checkpoint external objects",
    )
    for item in content["objects"]:
        require(
            item["path"] == "objects/" + digest_name(item["digest"]),
            "wrong checkpoint object path",
        )
        ordered(item["roles"], "checkpoint object roles")
        ordered(item["media_types"], "checkpoint object media types")
        require(item["media_types"], "checkpoint object has no media type")
    rows = content["objects"] + content["schemas"]
    archive.exact([CHECKPOINT_ROOT, *(row["path"] for row in rows)])
    for row in rows:
        archive.verify(row["path"], row)
    with closing(ObjectIndex(bool(archive.sealed))) as objects:
        evidence = CheckpointFile(archive, content, objects)
        lock, checkpoint = evidence.verify()
    schemas = lock_dependencies(lock, label)[1]
    unchecked = set()
    carried = schema_rows(archive, content["schemas"])
    unknown = sorted(key for key in schemas if unknown_builtin(key))
    require(
        carried
        == {
            k: v
            for k, v in schemas.items()
            if k not in schema_catalog() and (k not in unknown or k in carried)
        },
        "checkpoint file schemas differ from its lock",
    )
    if named:
        digest = digest_name(content["checkpoint"]["content_digest"])
        require(
            label == f"sources/{checkpoint['run_id']}.{digest}.awere-ckpt",
            "source checkpoint identity differs from its member name",
        )
    if unknown:
        unchecked.add(f"{UNKNOWN_BUILTIN} ({', '.join(unknown)})")
    return content["protect_data"], [lock], sorted(unchecked)


class CheckpointFile:
    """Supply the S7A 7A.3 roots and member reads for the shared ownership walk."""

    def __init__(self, archive, content, objects):
        self.archive, self.content, self.objects = archive, content, objects
        self.docs = {}
        for row in content["objects"]:
            objects.insert(row)

    def has(self, path):
        return self.archive.stored(path) in self.archive.infos

    def object_document(self, digest):
        return self.archive.document(self.objects.get(digest)["path"])

    def lock(self, digest):
        self.checked_lock = read_lock(self.object_document(digest), f"lock {digest}")
        return self.checked_lock

    def fail(self, check, detail):
        raise Invalid(detail)

    def verify(self):
        content = self.content
        closure = run_objects.Closure(self, checkpoint=True)
        for kind in ("lock", "checkpoint"):
            row = content[kind]
            require(
                row["content_digest"] == row["object"]["digest"],
                f"{kind}: wrong content digest",
            )
            closure.add(kind, row["object"], kind)
        if origin := content["origin"]:
            ref = origin["source_checkpoint_object"]
            require(
                ref["scheme"] != "awere-object" or ref["locator"] == ref["digest"],
                "checkpoint object locator differs from digest",
            )
            closure.external[canonical.encode(ref)] = ref
        closure.compare()
        checkpoint = self.docs[content["checkpoint"]["content_digest"]]
        require(
            checkpoint["lock_digest"] == content["lock"]["content_digest"]
            and checkpoint["name"] == content["checkpoint"]["name"],
            "checkpoint lock or name differs from its row",
        )
        state = self.docs[checkpoint["framework_state"]["digest"]]
        full = self.checked_lock["recording"]["messages"] == "full"
        require(
            state_digest(state, full) == checkpoint["state_digest"],
            "checkpoint state digest differs",
        )
        return self.checked_lock, checkpoint

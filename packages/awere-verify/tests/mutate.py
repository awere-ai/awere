"""A mutator of run exports as data. ``Run`` holds an export's members;
``rebuild`` recomputes every digest after a change (payload digests, chain heads,
entries, object digests and the citations of rewritten objects, segments, the content
root), so a rebuilt mutation reaches the semantic checks."""

import json
import zipfile
from types import SimpleNamespace

from awere_verify import canonical as c
from awere_verify import run_summary
from awere_verify.container import chain_link, chain_start


def lines(data):
    return [c.decode(x) for x in data.split(b"\n")[:-1]]


def jsonl(rows):
    return b"".join(c.encode(x) + b"\n" for x in rows)


class Run:
    def __init__(self, path):
        with zipfile.ZipFile(path) as z:
            self.members = {i.filename: z.read(i) for i in z.infolist()}
        self.root = c.decode(self.members["run-export.json"])

    # -- views
    # ---------------------------------------------------------------------------
    def journal(self, n=1):
        return lines(self.members[f"run/journals/{n:06}.jsonl"])

    def set_journal(self, rows, n=1):
        self.members[f"run/journals/{n:06}.jsonl"] = jsonl(rows)

    def metadata(self):
        return lines(self.members["run/metadata.jsonl"])

    def set_metadata(self, rows):
        self.members["run/metadata.jsonl"] = jsonl(rows)

    def obj(self, digest):
        return c.decode(self.members["objects/sha256-" + digest[7:]])

    def replace_object(self, old, value):
        """Write an object again with new content; every citation of it follows, also
        inside other objects.
        """
        data = c.encode(value)
        new = c.digest_bytes(data)
        del self.members["objects/sha256-" + old[7:]]
        self.members["objects/sha256-" + new[7:]] = data
        for name in list(self.members):
            if (
                name.startswith("objects/")
                and old.encode() in self.members[name]
                and name != "objects/sha256-" + new[7:]
            ):
                doc = c.decode(self.members[name])
                self.replace_object(
                    "sha256:" + name[15:], _cite(doc, old, new, len(data))
                )
        for name in [
            n
            for n in self.members
            if n.startswith("run/") and not n.startswith("run/manifest/")
        ]:
            self.members[name] = jsonl(
                [_cite(x, old, new, len(data)) for x in lines(self.members[name])]
            )
        self.root = _cite(self.root, old, new, len(data))
        rows = [_cite(x, old, new, len(data)) for x in self.rows("manifest/objects")]
        self.set_rows(
            "manifest/objects", sorted(rows, key=lambda x: x["digest"]), ("objects",)
        )
        self.set_rows(
            "run/manifest/run-locks",
            sorted(
                (
                    _cite(x, old, new, len(data))
                    for x in self.rows("run/manifest/run-locks")
                ),
                key=lambda x: x["content_digest"],
            ),
            ("run", "run_locks"),
        )
        return new

    def add_object(self, value, media_type):
        """A new embedded object; returns its CitedObject."""
        data = c.encode(value)
        d = c.digest_bytes(data)
        self.members["objects/sha256-" + d[7:]] = data
        row = {
            "digest": d,
            "size": len(data),
            "media_types": [media_type],
            "roles": ["checkpoint"],
            "path": "objects/sha256-" + d[7:],
        }
        self.set_rows(
            "manifest/objects",
            sorted(self.rows("manifest/objects") + [row], key=lambda x: x["digest"]),
            (),
        )
        return {
            "scheme": "awere-object",
            "locator": d,
            "digest": d,
            "media_type": media_type,
            "size": len(data),
        }

    def rows(self, prefix):
        return lines(self.members[f"{prefix}/000001.jsonl"])

    def set_rows(self, prefix, rows, where):
        self.members[f"{prefix}/000001.jsonl"] = jsonl(rows)

    # -- rebuild
    # -------------------------------------------------------------------------
    def rebuild(self, chain=True):
        content = self.root["content"]
        streams = self.rows("run/manifest/journal-streams")
        for s in streams:
            rows = lines(self.members[s["path"]])
            head = chain_start(s["stream_id"])
            for i, x in enumerate(rows, 1):
                x["sequence"], x["payload_digest"] = i, c.digest(x["payload"])
                keys = (
                    "stream_id",
                    "sequence",
                    "record_type",
                    "record_version",
                    "payload_digest",
                )
                head = chain_link(head, {k: x[k] for k in keys})
            self.members[s["path"]] = jsonl(rows)
            s["record_count"] = len(rows)
            if chain:
                s["journal_digest"] = head
        self.members["run/manifest/journal-streams/000001.jsonl"] = jsonl(streams)
        meta = self.metadata()
        for x in meta:
            x["payload_digest"] = c.digest(x["payload"])
        self.set_metadata(meta)
        entries = self.rows("run/manifest/entries")
        for e in entries:
            data = self.members[e["path"]]
            e |= {
                "digest": c.digest_bytes(data),
                "size": len(data),
                "record_count": data.count(b"\n"),
            }
        self.members["run/manifest/entries/000001.jsonl"] = jsonl(entries)
        for prefix, seg in (
            ("run/manifest/entries", content["run"]["entries"]),
            ("run/manifest/journal-streams", content["run"]["journal_streams"]),
            ("run/manifest/run-locks", content["run"]["run_locks"]),
            ("manifest/objects", content["objects"]),
        ):
            data = self.members[f"{prefix}/000001.jsonl"]
            n = data.count(b"\n")
            seg["count"] = n
            seg["segments"] = (
                [
                    {
                        "path": f"{prefix}/000001.jsonl",
                        "digest": c.digest_bytes(data),
                        "size": len(data),
                        "count": n,
                    }
                ]
                if n
                else []
            )
        # These mutations target later checks; refresh the summaries just as we
        # refresh the chain and the content root. Summary regressions use fixed vectors.
        objects = self.rows("manifest/objects")
        known = {row["digest"] for row in objects}
        docs = SimpleNamespace(
            get=lambda digest: self.obj(digest) if digest in known else None
        )
        attempts = [row for row in meta if row["kind"] == "attempt"]
        evidence = SimpleNamespace(
            run_id=content["run"]["run_id"],
            run_line=next(row for row in meta if row["kind"] == "run"),
            attempts={i: row for i, row in enumerate(attempts, 1)},
            journals={
                row["stream_id"]: lines(self.members[row["path"]]) for row in streams
            },
            docs=docs,
            lock=docs.get,
            objects=SimpleNamespace(owned_count=lambda: len(objects)),
            closure=SimpleNamespace(
                external={c.encode(ref): ref for ref in content["external_objects"]}
            ),
        )
        content.update(run_summary.derive(evidence))
        self.root["content_root"] = c.digest(content)
        self.members["run-export.json"] = c.encode(self.root)
        return self

    def write(self, path, compression=zipfile.ZIP_DEFLATED):
        with zipfile.ZipFile(path, "w") as z:
            for name, data in self.members.items():
                info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                info.external_attr, info.create_system, info.compress_type = (
                    0o100600 << 16,
                    3,
                    compression,
                )
                z.writestr(info, data)
        return path


def _cite(value, old, new, size):
    """``value`` with the digest ``old`` replaced by ``new``; a CitedObject or object
    row also takes the new size.
    """
    if type(value) is dict:
        out = {k: _cite(v, old, new, size) for k, v in value.items()}
        if out.get("digest") == new and "size" in out and value.get("digest") == old:
            out["size"] = size
        if out.get("path") == "objects/sha256-" + old[7:]:
            out["path"] = "objects/sha256-" + new[7:]
        return out
    if type(value) is list:
        return [_cite(v, old, new, size) for v in value]
    return new if value == old else value


def find(rows, record_type, start=0):
    return next(
        i for i, x in enumerate(rows) if i >= start and x["record_type"] == record_type
    )


def dump(value):
    return json.dumps(value, sort_keys=True)

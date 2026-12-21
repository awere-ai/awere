"""Check published run archive vectors, streaming limits, and carried schemas."""

import zipfile

from conftest import EXPORTS, VECTORS

from awere_verify import container, vectors
from awere_verify.report import verify


def test_run_archive_vectors():
    outcomes = dict(
        vectors._audit_runs(
            VECTORS, has_sealed=vectors.find_spec("cryptography") is not None
        )
    )
    assert outcomes and not [name for name, ok in outcomes.items() if ok is False]


def test_run_verification_streams_large_members(monkeypatch):
    read = zipfile.ZipFile.read

    def bounded_read(self, name, *args, **kwargs):
        path = name.filename if isinstance(name, zipfile.ZipInfo) else name
        assert not path.endswith(".jsonl") and not path.startswith("objects/")
        return read(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", bounded_read)
    assert (
        verify(str(EXPORTS / "run-export-turn-based-fresh.awere-run"))["verdict"]
        == "valid"
    )


def test_run_rejects_long_record_before_decoding(monkeypatch):
    monkeypatch.setattr(container, "LINE_MAX", 2048)
    decode = container.canonical.decode

    def bounded_decode(data):
        if data.startswith(b'{"created_at_unix_ns":') and b'"record_type":' in data:
            assert len(data) <= container.LINE_MAX
        return decode(data)

    path = EXPORTS / "run-export-turn-based-fresh.awere-run"
    monkeypatch.setattr(container.canonical, "decode", bounded_decode)
    report = verify(str(path))
    assert report["verdict"] == "invalid"
    checks = report["checks"]
    assert isinstance(checks, list)
    assert any(
        isinstance(row, dict) and "line exceeds" in str(row["detail"]) for row in checks
    ), report


def test_jsonl_limit_includes_newline(monkeypatch, tmp_path):
    path = tmp_path / "line.zip"
    data = b'{"a":1}\n'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("line.jsonl", data)
    monkeypatch.setattr(container, "LINE_MAX", len(data) - 1)
    with zipfile.ZipFile(path) as archive:
        reader = container.Export.__new__(container.Export)
        monkeypatch.setattr(reader, "open", archive.open)
        monkeypatch.setattr(reader, "fail", lambda *args: None, raising=False)
        assert list(reader.jsonl("line.jsonl")) == [None]


def test_run_rejects_carried_schema_without_types(tmp_path):
    from mutate import Run

    from awere_verify import canonical

    run = Run(EXPORTS / "run-export-turn-based-fresh.awere-run")
    row = run.root["content"]["schemas"][0]
    doc = canonical.decode(run.members[row["path"]])
    del doc["types"]
    data = canonical.encode(doc)
    old = row["digest"]
    row.update(digest=canonical.digest_bytes(data), size=len(data))
    run.members[row["path"]] = data
    for lock in run.rows("run/manifest/run-locks"):
        digest = lock["content_digest"]
        doc = run.obj(digest)
        key = next(k for k, value in doc["schemas"].items() if value == old)
        doc["schemas"][key] = row["digest"]
        run.replace_object(digest, doc)
    report = verify(str(run.rebuild().write(tmp_path / "schema.awere-run")))
    checks = report["checks"]
    assert isinstance(checks, list)
    assert any(
        isinstance(check, dict)
        and check["id"] == "container"
        and check["status"] == "fail"
        and "/types" in str(check["detail"])
        for check in checks
    ), report

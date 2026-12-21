"""Independent experiment fixtures, key handling and archive-level checks."""

import builtins
import io
import json
import zipfile
from pathlib import Path

import pytest
from mutate import Run

from awere_verify import canonical, experiment, sealed, vectors
from awere_verify.cli import main
from awere_verify.report import verify as verify_run
from awere_verify.wire import schema_catalog

EXPORTS = Path(__file__).resolve().parents[3] / "spec" / "vectors" / "exports"
RUN_KEY = bytes.fromhex("16" * 32)
SOURCE_KEY = bytes.fromhex("27" * 32)


def unpack(archive):
    with zipfile.ZipFile(archive) as z:
        return {name: z.read(name) for name in z.namelist()}


def pack(members):
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as z:
        for path, data in sorted(members.items()):
            member = zipfile.ZipInfo(path)
            member.create_system = 3
            member.external_attr = 0o100600 << 16
            z.writestr(member, data)
    return target.getvalue()


def _seal(members, root_name, key):
    """Create a deterministic sealed test fixture using the S7A wire construction."""
    aead = pytest.importorskip("cryptography.hazmat.primitives.ciphers.aead").AESGCM
    root = canonical.decode_canonical(members[root_name])
    salt, data_key = bytes.fromhex("38" * 32), bytes.fromhex("49" * 32)
    suite = "aes-256-gcm+hkdf-sha256"
    kwk = sealed.hkdf(key, salt, b"awere-seal/1 key-wrap " + suite.encode(), 32)
    encryption = {
        "kind": "aead",
        "suite": suite,
        "key_id": sealed.key_id(key),
        "salt": salt.hex(),
        "wrapped_key": aead(kwk)
        .encrypt(bytes(12), data_key, b"awere-seal/1 data-key")
        .hex(),
    }
    root["content"]["protection"]["encryption"] = encryption
    root["content_root"] = canonical.digest(root["content"])
    encoded = members | {root_name: canonical.encode(root)}
    out = {
        "envelope.json": canonical.encode(
            {
                "format": "awere.sealed-export",
                "version": 1,
                "container": {k: root[k] for k in ("format", "version")},
            }
            | {k: root["content"][k] for k in ("protect_data", "tags", "protection")}
        )
    }
    for path, data in encoded.items():
        name = (
            sealed.object_name(data_key, salt, path)
            if path.startswith("objects/sha256-")
            else path
        )
        member_key = sealed.hkdf(
            data_key, salt, b"awere-seal/1 member\0" + path.encode(), 32
        )
        ad = b"awere-seal/1 chunk\0" + salt + path.encode()
        chunks = [
            data[n : n + sealed.CHUNK] for n in range(0, len(data), sealed.CHUNK)
        ] or [b""]
        out[name] = b"".join(
            aead(member_key).encrypt(
                i.to_bytes(11, "big") + bytes([i == len(chunks) - 1]), chunk, ad
            )
            for i, chunk in enumerate(chunks)
        )
    return out, root


def outer_fixture():
    members = unpack(EXPORTS / "experiment-export-1.awere-exp")
    root = canonical.decode_canonical(members.pop("experiment-export.json"))
    return root, members


def put(root, members, kind, path, data, **fields):
    members[path] = data
    rows = root["content"][kind]
    row = {"path": path, "digest": canonical.digest_bytes(data), "size": len(data)}
    for index, existing in enumerate(rows):
        if existing["path"] == path:
            rows[index] = row | fields
            return
    rows.append(row | fields)


def write_outer(path, root, members):
    root["content_root"] = canonical.digest(root["content"])
    path.write_bytes(pack(members | {"experiment-export.json": canonical.encode(root)}))
    return path


def _with_keys(path, key=SOURCE_KEY, *, corrupt=None):
    root, members = outer_fixture()
    source_path = root["content"]["sources"][0]["path"]
    checkpoint = unpack(io.BytesIO(members[source_path]))
    checkpoint, _ = _seal(checkpoint, "checkpoint-file.json", key)
    if corrupt == "envelope":
        checkpoint["envelope.json"] = b"{}"
    if corrupt == "payload":
        checkpoint["checkpoint-file.json"] = bytes(
            len(checkpoint["checkpoint-file.json"])
        )
    if corrupt == "wrapped_key":
        envelope = canonical.decode_canonical(checkpoint["envelope.json"])
        encryption = envelope["protection"]["encryption"]
        wrapped = bytearray.fromhex(encryption["wrapped_key"])
        wrapped[0] ^= 1
        encryption["wrapped_key"] = wrapped.hex()
        checkpoint["envelope.json"] = canonical.encode(envelope)
    put(root, members, "sources", source_path, pack(checkpoint))
    run, run_root = _seal(
        unpack(EXPORTS / "run-export-turn-based-fresh.awere-run"),
        "run-export.json",
        RUN_KEY,
    )
    run_id = run_root["content"]["run"]["run_id"]
    run_path = f"runs/{run_id}.awere-run"
    put(
        root,
        members,
        "runs",
        run_path,
        pack(run),
        run_id=run_id,
        content_root=run_root["content_root"],
    )
    lock_digests = set()
    ordinary = unpack(EXPORTS / "run-export-turn-based-fresh.awere-run")
    for member in ordinary:
        if member.startswith("run/manifest/run-locks/"):
            for line in ordinary[member].splitlines():
                row = canonical.decode_canonical(line)
                lock_digests.add(row["object"]["digest"])
    listed = {p["package_digest"] for p in root["content"]["packages_missing"]}
    for digest in lock_digests:
        lock = canonical.decode_canonical(
            ordinary["objects/" + digest.replace(":", "-")]
        )
        listed.update(
            i["component"]["package_digest"] for i in lock["instances"].values()
        )
    root["content"]["packages_missing"] = [
        {"package_digest": d} for d in sorted(listed)
    ]
    for member, data in ordinary.items():
        if member.startswith("schemas/"):
            put(root, members, "schemas", member, data)
    root["content"]["schemas"].sort(key=lambda r: r["path"])
    return write_outer(path, root, members), run_path, source_path


def _states(doc):
    return {row["path"]: (row["status"], row["detail"]) for row in doc["members"]}


def test_experiment_vectors_are_explicit(spec_dir):
    expected = json.loads(
        (spec_dir / "vectors" / "experiment-export-1.json").read_bytes()
    )
    results = {
        case: passed
        for label, case, passed in vectors.run(spec_dir)
        if label == "experiment-export-1.json"
    }
    assert results == dict.fromkeys(
        expected["archives"]
        | expected["cases"]
        | expected["refusals"]
        | expected["member_cases"],
        True,
    )


def test_catalog_uses_published_documents(spec_dir):
    catalog = schema_catalog()
    for schema in (spec_dir / "schema" / "awere" / "schemas").glob("*.json"):
        doc = canonical.decode(schema.read_bytes())
        assert catalog[f"{doc['id']}@{doc['version']}"] == canonical.digest(doc)


def test_cli_keys_can_differ(tmp_path, monkeypatch, capsys):
    archive, run, source = _with_keys(tmp_path / "different.awere-exp")
    for name, key in (("RUN_SECRET", RUN_KEY), ("SOURCE_SECRET", SOURCE_KEY)):
        monkeypatch.setenv(name, key.hex())
    args = [str(archive), "--json"]
    assert main(args) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["version"] == 1 and report["input"]["kind"] == "experiment"
    assert _states(report) == dict.fromkeys(
        (run, source), ("not_checked", "not verified: key needed")
    )

    assert main(args + ["--key", "RUN_SECRET"]) == 3
    report = json.loads(capsys.readouterr().out)
    assert _states(report) == {
        run: ("pass", None),
        source: ("not_checked", "not verified: key needed"),
    }
    assert report["dependencies"]["data"][0]["state"] == "carried"

    assert main(args + ["--source-key", "SOURCE_SECRET"]) == 3
    assert _states(json.loads(capsys.readouterr().out)) == {
        run: ("not_checked", "not verified: key needed"),
        source: ("pass", None),
    }
    assert main(args + ["--key", "RUN_SECRET", "--source-key", "SOURCE_SECRET"]) == 0
    assert _states(json.loads(capsys.readouterr().out)) == dict.fromkeys(
        (run, source), ("pass", None)
    )

    assert main(args + ["--source-key", "UNSET_SECRET"]) == 2
    assert "not set to a 256-bit key" in capsys.readouterr().err


def test_experiment_source_key_fallback(tmp_path):
    archive, _, source = _with_keys(tmp_path / "one-key.awere-exp", RUN_KEY)
    assert experiment.verify(archive, key=RUN_KEY)["verdict"] == "valid"
    report = experiment.verify(archive, key=RUN_KEY, source_key=SOURCE_KEY)
    assert report["verdict"] == "incomplete"
    assert _states(report)[source] == ("not_checked", "not verified: key needed")


@pytest.mark.parametrize(
    ("corrupt", "key"),
    [("envelope", None), ("payload", SOURCE_KEY), ("wrapped_key", SOURCE_KEY)],
)
def test_corrupt_sealed_source_is_a_failure(tmp_path, corrupt, key):
    archive, _, source = _with_keys(tmp_path / "bad-source.awere-exp", corrupt=corrupt)
    report = experiment.verify(archive, source_key=key)
    assert report["verdict"] == "invalid"
    status, detail = _states(report)[source]
    assert status == "fail"
    assert (
        "envelope.json" in detail
        if corrupt == "envelope"
        else "authentication" in detail
    )


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("format", "awere.run-export", "not an awere.experiment-export document"),
        ("version", None, "missing version"),
        ("version", True, "version_unsupported"),
        ("version", 3, "version_unsupported"),
    ],
)
def test_distinct_outer_header_refusals(tmp_path, capsys, field, value, error):
    root, members = outer_fixture()
    if value is None:
        del root[field]
    else:
        root[field] = value
    archive = write_outer(tmp_path / "header.awere-exp", root, members)
    assert main([str(archive)]) == 2
    assert error in capsys.readouterr().err


@pytest.mark.parametrize("origin", ["run-a", "source-a.awere-ckpt"])
def test_dependency_walk_from_each_attempt_and_group(origin):
    from awere_verify.experiment_dependencies import lock_dependencies

    def digest(digit):
        return "sha256:" + digit * 64

    component = {"package_digest": digest("1"), "manifest": digest("2")}
    attempts = [
        {
            "instances": {"a": {"component": component}},
            "dynamic_instances": [],
            "network": {},
        },
        {
            "instances": {},
            "dynamic_instances": [
                {
                    "id": "new-group",
                    "component": component,
                    "data_bindings": {
                        "corpus": {"path": "/outside", "digest": digest("3")}
                    },
                }
            ],
            "network": {"packages": {"p": {"package": digest("4")}}},
        },
    ]
    findings = [
        lock_dependencies(
            {"format": "awere.lock", "version": 1, "schemas": {}} | lock, origin
        )
        for lock in attempts
    ]
    assert findings == [
        ({digest("1")}, {}, set(), set()),
        (
            {digest("1"), digest("4")},
            {},
            {digest("3")},
            {(origin, "new-group", "corpus")},
        ),
    ]


def test_network_package_contributes_to_a_shared_image(tmp_path):
    root, members = outer_fixture()
    content = root["content"]
    existing = content["components"][0]
    prefix = "components/" + existing["package_digest"].replace(":", "-") + "/"
    bundle = members[prefix + "bundle.tar.gz"]
    image = content["images"][0]
    extra_ref = "docker://network.example.invalid/fixture:1"
    manifest = canonical.encode(
        {
            "format": "awere.network-package",
            "version": 1,
            "package": "fixture",
            "image": {"digest": image["digest"], "reference": extra_ref},
            "names": ["example.invalid"],
            "network": [],
            "ports": [{"port": 8080, "protocol": "http"}],
            "start": ["bin/host"],
            "readiness": {"port": 8080, "path": "/", "timeout": "3"},
            "keep": [],
            "concurrency": 1,
        }
    )
    # Both packages carry the same executable at bin/host. The manifest's raw
    # bytes make their package identities distinct.
    host = b"#!/bin/sh\nexec true\n"

    def frame(value):
        return len(value).to_bytes(8, "big") + value

    digest = canonical.digest_bytes(
        frame(manifest) + frame(b"bin/host") + b"\x01" + frame(host)
    )
    prefix = "components/" + digest.replace(":", "-") + "/"
    files = {"bundle.tar.gz": bundle, "manifest.json": manifest}
    content["components"].append(
        {
            "package_digest": digest,
            "files": [
                {
                    "path": path,
                    "size": len(data),
                    "digest": canonical.digest_bytes(data),
                }
                for path, data in files.items()
            ],
        }
    )
    content["components"].sort(key=lambda package: package["package_digest"])
    members.update({prefix + path: data for path, data in files.items()})
    image["packages"] = sorted([*image["packages"], digest])
    image["references"] = sorted([*image["references"], extra_ref])
    archive = write_outer(tmp_path / "network-package.awere-exp", root, members)
    assert experiment.verify(archive)["verdict"] == "valid"

    # A missing package could contribute another reference. The carried
    # package's own reference must still appear.
    missing = content["packages_missing"][0]["package_digest"]
    image["packages"] = sorted([*image["packages"], missing])
    image["references"].append("docker://third.example.invalid/fixture:1")
    write_outer(archive, root, members)
    assert experiment.verify(archive)["verdict"] == "valid"

    image["references"].remove(extra_ref)
    write_outer(archive, root, members)
    assert experiment.verify(archive)["verdict"] == "invalid"


def test_unread_source_reports_availability(tmp_path):
    archive, _, source = _with_keys(tmp_path / "unknown.awere-exp")
    members = unpack(archive)
    root = canonical.decode_canonical(members.pop("experiment-export.json"))
    content = root["content"]
    content["protect_data"] = True
    content["unread_sources"] = [{"path": source, "reason": "wrong_key"}]
    tree = content["data"][0]
    del members[tree["member"]["path"]]
    for blob in content["blobs"]:
        del members[blob["path"]]
    content["blobs"] = []
    for field in ("member", "names", "size", "files"):
        del tree[field]
    tree.update(state="referenced", reason="protected")
    write_outer(archive, root, members)
    doc = experiment.verify(archive, key=RUN_KEY)
    assert doc["verdict"] == "incomplete"
    assert _states(doc)[source] == ("not_checked", "not verified: key needed")
    assert doc["dependencies"]["protect_data"] is True
    assert doc["dependencies"]["data"] == [tree]
    doc = experiment.verify(archive, key=RUN_KEY, source_key=SOURCE_KEY)
    assert doc["verdict"] == "incomplete"
    assert _states(doc)[source] == ("pass", None)
    assert doc["dependencies"]["unread_sources"] == content["unread_sources"]
    check = next(check for check in doc["checks"] if check["id"] == "dependencies")
    assert check["status"] == "not_checked"
    assert (
        check["detail"]
        == f"{source}: not checked: the exporter could not read this source"
    )


def test_default_export_reports_a_referenced_tree(tmp_path):
    root, members = outer_fixture()
    content = root["content"]
    row = content["data"][0]
    del members[row.pop("member")["path"]]
    for blob in content["blobs"]:
        del members[blob["path"]]
    content["blobs"] = []
    row.update(state="referenced", reason="not_requested")
    archive = write_outer(tmp_path / "references.awere-exp", root, members)
    report = experiment.verify(archive)
    assert report["verdict"] == "valid"
    assert report["dependencies"]["data"] == [row]


def test_checkpoint_source_name_must_match_its_identity(tmp_path):
    root, members = outer_fixture()
    source = root["content"]["sources"].pop()
    renamed = "sources/renamed.awere-ckpt"
    put(root, members, "sources", renamed, members.pop(source["path"]))
    archive = write_outer(tmp_path / "renamed-source.awere-exp", root, members)
    report = experiment.verify(archive)
    assert report["verdict"] == "invalid"
    assert _states(report)[renamed] == (
        "fail",
        "source checkpoint identity differs from its member name",
    )


def test_unsupported_run_export_inside_current_experiment(tmp_path):
    root, members = outer_fixture()
    row = {"path": "runs/R.awere-run", "run_id": "R"}
    historical = (EXPORTS / "run-export-a3/unsupported-version.awere-run").read_bytes()
    run_root = canonical.decode_canonical(
        unpack(io.BytesIO(historical))["run-export.json"]
    )
    put(
        root,
        members,
        "runs",
        row["path"],
        historical,
        run_id=row["run_id"],
        content_root=run_root["content_root"],
    )
    archive = write_outer(tmp_path / "unsupported-run.awere-exp", root, members)
    report = experiment.verify(archive)
    assert report["verdict"] == "invalid"
    status, detail = _states(report)[row["path"]]
    assert status == "fail" and "version_unsupported" in detail


@pytest.mark.parametrize("with_key", [False, True])
def test_missing_crypto_extra_is_an_engineering_refusal(
    tmp_path, monkeypatch, capsys, with_key
):
    archive, _, _ = _with_keys(tmp_path / "sealed.awere-exp")
    original = builtins.__import__

    def hide_crypto(name, *args, **kwargs):
        if name.startswith("cryptography"):
            raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", hide_crypto)
    args = [str(archive)]
    if with_key:
        monkeypatch.setenv("SOURCE_SECRET", SOURCE_KEY.hex())
        args.extend(("--source-key", "SOURCE_SECRET"))
    assert main(args) == 2
    stderr = capsys.readouterr().err
    assert "install awere-verify[sealed]" in stderr
    assert "key needed" not in stderr


def test_unknown_built_in_is_unchecked_by_the_run_verifier(tmp_path):
    run = Run(EXPORTS / "run-export-turn-based-fresh.awere-run")
    digest = run.root["content"]["run"]["lock_digest"]
    lock = run.obj(digest)
    lock["schemas"]["awere.future@1.0"] = "sha256:" + "0" * 64
    run.replace_object(digest, lock)
    export = run.rebuild().write(tmp_path / "future.awere-run")
    report = verify_run(str(export))
    assert report["verdict"] == "incomplete", report["checks"]
    checks = report["checks"]
    assert isinstance(checks, list)
    check = next(
        row for row in checks if isinstance(row, dict) and row["id"] == "container"
    )
    assert check["status"] == "not_checked"
    assert (
        check["detail"]
        == "not checked: a built-in this verifier does not know (awere.future@1.0)"
    )


def test_an_exporter_unread_source_does_not_exempt_other_locks(tmp_path):
    pytest.importorskip("cryptography")
    members = unpack(EXPORTS / "experiment-export-1-unread-source.awere-exp")
    root = canonical.decode_canonical(members.pop("experiment-export.json"))
    ordinary_root, ordinary_members = outer_fixture()
    source = ordinary_root["content"]["sources"][0]["path"]
    put(root, members, "sources", source, ordinary_members[source])
    root["content"]["sources"].sort(key=lambda row: row["path"])
    root["content"]["packages_missing"] = []
    path = write_outer(tmp_path / "mixed.awere-exp", root, members)
    report = experiment.verify(path, source_key=SOURCE_KEY)
    assert _states(report)[source] == ("pass", None)
    assert report["verdict"] == "invalid"
    check = next(check for check in report["checks"] if check["id"] == "dependencies")
    assert check["status"] == "fail"
    assert source.removeprefix("sources/") in check["detail"]
    assert "locked package" in check["detail"]


def test_run_spec_and_change_set_document_edge_cases():
    from awere_verify import experiment_documents
    from awere_verify.wire import Invalid

    # S6A A.3 allows LatencyModel in declared duration and field without derived,
    # while requiring options.
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            "lab.worker": "1.0.0",
            "other": {"component": "lab.worker", "version": "2.0.0"},
            "c": {"digest": "sha256:" + "1" * 64},
        },
        "metadata": {"description": "A study with recorded replies"},
        "instances": {"worker": {"component": "lab.worker"}},
        "dynamic_instances": [
            {
                "id": "workers",
                "component": "other",
                "connections": [],
                "managers": ["worker"],
                "max_instances": 2,
            }
        ],
        "options": {"isolation": "debug", "seed": 0},
        "network": {
            "routes": {
                "api.test": {
                    "target": {"recording": {"run": "baseline"}},
                    "duration_source": {
                        "kind": "declared",
                        "model": {"package": "net"},
                    },
                    "substitutions": [{"field": "/token"}],
                }
            }
        },
    }
    experiment_documents.named_document("specs/study.json", spec, "specs")

    for update, fix in (
        (
            {"components": {"lab.worker": {"digest": "sha256:" + "1" * 64}}},
            "exact version",
        ),
        ({"components": {"worker": "1.0.0"}}, "expected a label"),
        ({"instances": {"worker": {"component": "old"}}}, "use a components key"),
        (
            {"options": {"isolation": "debug", "same_instant_order": {"seed": 0}}},
            "unknown member at /options/same_instant_order/seed",
        ),
        (
            {
                "options": {
                    "seed": 1,
                    "isolation": "debug",
                    "same_instant_order": {"seed": 0, "extra": 1},
                }
            },
            "unknown member at /options/same_instant_order/extra",
        ),
    ):
        with pytest.raises(Invalid, match=fix):
            experiment_documents.named_document(
                "specs/study.json", spec | update, "specs"
            )

    without_options = dict(spec)
    del without_options["options"]
    with pytest.raises(Invalid, match="/options"):
        experiment_documents.named_document(
            "specs/study.json", without_options, "specs"
        )

    bad_cs = {
        "format": "awere.change-set",
        "version": 1,
        "set_data_bindings": [
            {"instance": "a", "data": "input", "to": {"digest": "bad"}}
        ],
    }
    with pytest.raises(Invalid):
        experiment_documents.named_document("changes/bad.json", bad_cs, "changes")


def test_named_run_spec_refuses_unknown_option():
    from awere_verify import experiment_documents
    from awere_verify.wire import Invalid

    document = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {},
        "instances": {},
        "options": {"isolation": "debug", "unknown_option": False},
    }
    with pytest.raises(Invalid, match="/options/unknown_option"):
        experiment_documents.named_document("specs/run.json", document, "specs")


@pytest.mark.parametrize(
    "kind,format_id,version,section",
    [
        ("specs", "awere.run-spec", 1, "S6A"),
        ("changes", "awere.change-set", 1, "S10 10.8.1"),
    ],
)
def test_named_document_version_refusal_has_an_authoring_fix(
    kind, format_id, version, section
):
    from awere_verify import experiment_documents
    from awere_verify.wire import Invalid

    with pytest.raises(
        Invalid, match=f"Write {format_id} version {version} as described in {section}"
    ):
        experiment_documents.named_document(
            f"{kind}/run.json", {"format": format_id, "version": 99}, kind
        )


@pytest.mark.parametrize(
    "members", [{"set": {"a": 1}}, {"config": {}}, {}, {"config": {}, "set": {}}]
)
def test_a_named_set_config_has_exactly_one_of_config_and_set(members):
    from awere_verify import experiment_documents
    from awere_verify.wire import Invalid

    change = {"kind": "set_config", "instance": "a", **members}
    document = {"format": "awere.change-set", "version": 1, "changes": [change]}
    if len(members) == 1:
        experiment_documents.named_document("changes/run.json", document, "changes")
        return
    with pytest.raises(Invalid, match="/changes/0: give exactly one"):
        experiment_documents.named_document("changes/run.json", document, "changes")


def test_named_change_set_refuses_unknown_setting():
    from awere_verify import experiment_documents
    from awere_verify.wire import Invalid

    document = {
        "format": "awere.change-set",
        "version": 1,
        "changes": [{"kind": "settings", "unknown_setting": False}],
    }
    with pytest.raises(Invalid, match="/changes/0/unknown_setting"):
        experiment_documents.named_document("changes/run.json", document, "changes")


@pytest.mark.parametrize(
    "tags,upload",
    [([], "refused"), (["protected data, unprotected export"], "permitted")],
)
def test_checkpoint_source_tags_must_match_protection(tmp_path, tags, upload):
    outer, members = outer_fixture()
    source = outer["content"]["sources"][0]["path"]
    checkpoint = unpack(io.BytesIO(members[source]))
    root = canonical.decode_canonical(checkpoint["checkpoint-file.json"])
    root["content"]["protect_data"] = True
    root["content"]["tags"] = tags
    root["content"]["protection"]["public_hub_upload"] = upload
    root["content_root"] = canonical.digest(root["content"])
    checkpoint["checkpoint-file.json"] = canonical.encode(root)
    put(outer, members, "sources", source, pack(checkpoint))
    archive = write_outer(tmp_path / "contradictory.awere-exp", outer, members)

    result = experiment.verify(archive)
    status, detail = _states(result)[source]
    assert status == "fail"
    assert "protection" in detail


def test_named_route_listed_by_a_package_and_instance_requires_duration():
    from awere_verify import experiment_documents
    from awere_verify.wire import Invalid

    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"c": {"digest": "sha256:" + "1" * 64}},
        "instances": {
            "worker": {
                "component": "c",
                "config": {},
                "launch": {"launcher": "local"},
                "network": ["shared"],
            }
        },
        "options": {"isolation": "debug"},
        "network": {
            "packages": {
                "gateway": {"package": "sha256:" + "2" * 64, "network": ["shared"]}
            },
            "routes": {"shared": {"target": {"recording": {"run": "baseline"}}}},
        },
    }
    with pytest.raises(Invalid, match="/network/routes/shared/duration_source"):
        experiment_documents.named_document("specs/shared.json", spec, "specs")


def test_carried_schema_requires_types(tmp_path):
    outer, members = outer_fixture()
    source = "schemas/demo.config/1.0.json"
    put(
        outer,
        members,
        "schemas",
        source,
        canonical.encode(
            {
                "format": "awere.schema",
                "format_version": 1,
                "id": "demo.config",
                "version": "1.0",
                "root": "string",
            }
        ),
    )
    outer["content"]["schemas"].sort(key=lambda row: row["path"])
    archive = write_outer(tmp_path / "missing-types.awere-exp", outer, members)
    result = experiment.verify(archive)
    check = next(check for check in result["checks"] if check["id"] == "dependencies")
    assert check["status"] == "fail"
    assert "types" in check["detail"]


def test_experiment_refuses_conflicting_sources_for_one_run(tmp_path):
    outer, _ = outer_fixture()
    content = outer["content"]
    for key, value in content.items():
        if isinstance(value, list):
            value.clear()
    members = {}
    full = EXPORTS / "run-export-turn-based-fresh.awere-run"
    partial = EXPORTS / "checkpoint-file-1.awere-ckpt"
    run = unpack(full)
    checkpoint = unpack(partial)
    for path, data in sorted(run.items()):
        if path.startswith("schemas/"):
            put(outer, members, "schemas", path, data)
    root = canonical.decode_canonical(checkpoint["checkpoint-file.json"])
    digest = root["content"]["checkpoint"]["content_digest"].replace(":", "-")
    run_name, checkpoint_name = (
        "sources/R.awere-run",
        f"sources/R.{digest}.awere-ckpt",
    )
    for path, data in [
        (run_name, full.read_bytes()),
        (checkpoint_name, partial.read_bytes()),
    ]:
        put(outer, members, "sources", path, data)
    content["sources"].sort(key=lambda row: row["path"])
    from awere_verify.experiment_dependencies import lock_dependencies

    locks = [
        canonical.decode_canonical(data)
        for group in (run, checkpoint)
        for path, data in group.items()
        if path.startswith("objects/") and b'"format":"awere.lock"' in data
    ]
    content["packages_missing"] = [
        {"package_digest": digest}
        for digest in sorted(
            set().union(*(lock_dependencies(doc, "fixture")[0] for doc in locks))
        )
    ]
    path = write_outer(tmp_path / "conflicting.awere-exp", outer, members)
    checked = experiment.verify(path)
    assert checked["verdict"] == "invalid", checked
    assert any(
        "conflicting sources" in (check["detail"] or "") for check in checked["checks"]
    ), checked


def test_carried_schema_checks_patterns_and_matching_defaults(tmp_path):
    outer, members = outer_fixture()
    schema = "schemas/demo.config/1.0.json"
    put(
        outer,
        members,
        "schemas",
        schema,
        canonical.encode(
            {
                "format": "awere.schema",
                "format_version": 1,
                "id": "demo.config",
                "version": "1.0",
                "types": {"Code": {"type": "string", "pattern": r"^\p{Lu}[^\P{Ll}]+$"}},
                "root": {
                    "type": "struct",
                    "fields": {
                        "code": {"type": "Code", "optional": True, "default": "^Été$"}
                    },
                },
            }
        ),
    )
    outer["content"]["schemas"].sort(key=lambda row: row["path"])
    archive = write_outer(tmp_path / "pattern.awere-exp", outer, members)
    check = next(
        c for c in experiment.verify(archive)["checks"] if c["id"] == "dependencies"
    )
    assert check["status"] == "pass", check


def test_carried_schema_identity_uses_text_fields(tmp_path):
    outer, members = outer_fixture()
    schema = "schemas/demo.config/1.0.json"
    put(
        outer,
        members,
        "schemas",
        schema,
        canonical.encode(
            {
                "format": "awere.schema",
                "format_version": 1,
                "id": "demo.config",
                "version": 1.0,
                "types": {},
            }
        ),
    )
    outer["content"]["schemas"].sort(key=lambda row: row["path"])
    archive = write_outer(tmp_path / "numeric-version.awere-exp", outer, members)
    check = next(
        c for c in experiment.verify(archive)["checks"] if c["id"] == "dependencies"
    )
    assert check["status"] == "fail"
    assert "path and schema identity differ" in check["detail"]


@pytest.mark.parametrize("description", ["A study", 7])
def test_experiment_description(tmp_path, description):
    root, members = outer_fixture()
    root["content"]["experiment"]["description"] = description
    doc = experiment.verify(write_outer(tmp_path / "study.awere-exp", root, members))
    if isinstance(description, str):
        assert doc["verdict"] == "valid"
    else:
        assert doc["verdict"] == "invalid"
        assert "invalid at /content/experiment/description" in str(doc["checks"])


def checkpoint_source(tmp_path, change):
    """Rewrite a checkpoint source and refresh both inventories (S7A 7A.3–4)."""
    outer, members = outer_fixture()
    source = outer["content"]["sources"].pop()
    files = unpack(io.BytesIO(members.pop(source["path"])))
    root = canonical.decode_canonical(files["checkpoint-file.json"])
    content = root["content"]
    rows = content["objects"]

    def take(ref):
        row = next(r for r in rows if r["digest"] == ref["digest"])
        rows.remove(row)
        return canonical.decode_canonical(files.pop(row["path"]))

    def add(data, media, role):
        digest = canonical.digest_bytes(data)
        path = "objects/" + digest.replace(":", "-")
        put(root, files, "objects", path, data, roles=[role], media_types=[media])
        return dict(digest=digest, size=len(data), media_type=media)

    lock = take(content["lock"]["object"])
    checkpoint = take(content["checkpoint"]["object"])
    change(lock, checkpoint, add, take, rows)
    for name, doc in (("lock", lock), ("checkpoint", checkpoint)):
        ref = content[name]["object"]
        ref.update(add(canonical.encode(doc), ref["media_type"], name))
        digest = content[name]["content_digest"] = ref["locator"] = ref["digest"]
        if name == "lock":
            checkpoint["lock_digest"] = digest
    rows.sort(key=lambda r: r["digest"])
    root["content_root"] = canonical.digest(content)
    files["checkpoint-file.json"] = canonical.encode(root)
    name = content["checkpoint"]["content_digest"].replace(":", "-")
    path = f"sources/{checkpoint['run_id']}.{name}.awere-ckpt"
    put(outer, members, "sources", path, pack(files))
    doc = experiment.verify(write_outer(tmp_path / "study.awere-exp", outer, members))
    return _states(doc)[path]


def recording_entry():
    run = Run(EXPORTS / "run-export-a3/recorded-stream.awere-run")
    lock = run.obj(run.journal()[0]["payload"]["lock_digest"])
    route = lock["network"]["routes"]["api.test"]
    entry = run.obj(route["target"]["recording"]["list"]["digest"])[0]
    body = entry["response"]["body"]
    return route, entry, run.members["objects/" + body["digest"].replace(":", "-")]


@pytest.mark.parametrize("omit", [None, "list", "body"])
def test_checkpoint_owns_recording(tmp_path, omit):
    def change(lock, checkpoint, add, take, rows):
        route, entry, data = recording_entry()
        if omit is None:
            add(data, entry["response"]["body"]["media_type"], "replay_list")
        ref = add(
            canonical.encode([entry]),
            "application/vnd.awere.recording-list+json",
            "replay_list",
        )
        if omit == "list":
            take(ref)
        lock["instances"]["c0"]["network"] = ["api.test"]
        lock["network"]["routes"] = {"api.test": route}

    status, detail = checkpoint_source(tmp_path, change)
    if omit:
        assert status == "fail" and "not embedded" in detail
    else:
        assert (status, detail) == ("pass", None)


@pytest.mark.parametrize("field", ["roles", "media_types"])
def test_checkpoint_exact_ownership(tmp_path, field):
    def change(lock, checkpoint, add, take, rows):
        rows[0][field].append("message" if field == "roles" else "text/plain")

    status, detail = checkpoint_source(tmp_path, change)
    assert status == "fail" and "media types or roles" in detail


@pytest.mark.parametrize("missing", ["component", "snapshot", "none"])
def test_checkpoint_capture_coverage(tmp_path, missing):
    def change(lock, checkpoint, add, take, rows):
        capture = checkpoint["components"]["c0"]
        if missing == "none":
            capture["capture"] = "none"
            return
        snapshot = take(capture["snapshot"])
        take(snapshot["entries"]["state"]["object"])
        capture["snapshot"] = None
        if missing == "component":
            del checkpoint["components"]["c0"]

    status, detail = checkpoint_source(tmp_path, change)
    assert status == "fail" and "incomplete snapshot coverage" in detail


@pytest.mark.parametrize("field", [None, "format", "version", "response/status"])
def test_checkpoint_replay_list(tmp_path, field):
    def change(lock, checkpoint, add, take, rows):
        _, entry, data = recording_entry()
        add(data, entry["response"]["body"]["media_type"], "replay_list")
        doc = dict(
            format="awere.replay-list",
            version=1,
            tasks=[dict(task="1", exchanges=[entry])],
        )
        if field == "response/status":
            entry["response"]["status"] = "200"
        elif field:
            doc[field] = 2 if field == "version" else "other"
        ref = add(
            canonical.encode(doc),
            "application/vnd.awere.replay-list+json",
            "replay_list",
        )
        checkpoint["components"]["c0"]["network"] = dict(
            ref, scheme="awere-object", locator=ref["digest"]
        )

    status, detail = checkpoint_source(tmp_path, change)
    if field is None:
        assert (status, detail) == ("pass", None)
    else:
        assert status == "fail" and "/" + field in detail
        if field == "version":
            assert "version_unsupported" in detail

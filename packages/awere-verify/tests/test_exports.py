"""S7A containers end to end (integrity only in V1): vectors/exports/."""

import json
import struct
import zipfile
from collections import Counter
from pathlib import Path

import pytest
from conftest import EXPORTS, VECTORS
from mutate import Run
from test_mutations import FRESH, failing

from awere_verify import canonical as c
from awere_verify import container, replay
from awere_verify import records as r
from awere_verify.cli import main
from awere_verify.container import Unreadable
from awere_verify.report import verify
from awere_verify.run_lock import read_lock
from awere_verify.run_objects import at_pointer
from awere_verify.wire import Invalid

RUNS = ["run-export-1.awere-run", "derived-run-export-1.awere-run"]
INTEGRITY = ("container", "chain", "objects")


def test_cli_stays_plain_with_colour_overrides(monkeypatch, capsys):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    args = [str(EXPORTS / RUNS[0])]
    status = main(args)
    plain = capsys.readouterr()
    assert plain.out.startswith("Run export: ")
    assert "\x1b" not in plain.out + plain.err
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert main(args) == status
    assert capsys.readouterr() == plain
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(args) == status
    assert capsys.readouterr() == plain


def statuses(report):
    return {ch["id"]: (ch["status"], ch["detail"]) for ch in report["checks"]}


def rewrite(src, dst, change=None, add=None):
    """Copy a ZIP member by member with the same attributes; ``change(name, data)``
    edits bytes.
    """
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info)
            zout.writestr(info, change(info.filename, data) if change else data)
        for name, data in (add or {}).items():
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o100600 << 16
            zout.writestr(info, data)
    return dst


@pytest.mark.parametrize(
    "name",
    RUNS
    + [
        "run-export-turn-based-fresh.awere-run",
        "run-export-turn-based-restored.awere-run",
        "run-export-turn-based-derived.awere-run",
    ],
)
def test_integrity_passes(name):
    report = verify(EXPORTS / name)
    got = statuses(report)
    assert all(got[k] == ("pass", None) for k in INTEGRITY), got
    assert report["verdict"] in ("valid", "incomplete", "invalid")


@pytest.mark.parametrize(
    "name",
    RUNS
    + [
        "run-export-turn-based-fresh.awere-run",
        "run-export-turn-based-restored.awere-run",
        "run-export-turn-based-derived.awere-run",
    ],
)
def test_each_journal_is_decoded_once_and_no_stage_changes_its_lines(name, monkeypatch):
    read, journals = [], []
    jsonl, journal = container.Export.jsonl, container.Journal

    def counted(self, member, *args, **kwargs):
        read.append(member)
        return jsonl(self, member, *args, **kwargs)

    def kept(export, member):
        journals.append(made := journal(export, member))
        return made

    monkeypatch.setattr(container.Export, "jsonl", counted)
    monkeypatch.setattr(container, "Journal", kept)
    verify(EXPORTS / name)
    assert journals
    with zipfile.ZipFile(EXPORTS / name) as archive:
        for made in journals:
            assert read.count(made.name) == 1
            lines = archive.read(made.name).splitlines()
            assert [c.encode(line) for line in made.lines] == lines


def test_a_journal_beyond_the_kept_bytes_is_decoded_for_each_stage(monkeypatch):
    path = EXPORTS / "run-export-turn-based-restored.awere-run"
    decodes = Counter()
    jsonl = container.Export.jsonl

    def counted(self, member, *args, **kwargs):
        if member.startswith("run/journals/"):
            decodes[member] += 1
        return jsonl(self, member, *args, **kwargs)

    monkeypatch.setattr(container.Export, "jsonl", counted)
    kept = verify(path)
    kept_decodes = decodes.copy()
    assert kept_decodes and all(count == 1 for count in kept_decodes.values())

    decodes.clear()
    monkeypatch.setattr(container, "JOURNALS_KEPT", 0)
    assert verify(path) == kept
    assert decodes.keys() == kept_decodes.keys()
    assert all(count > 1 for count in decodes.values()), decodes


TURN_BASED = [
    "run-export-turn-based-fresh.awere-run",
    "run-export-turn-based-restored.awere-run",
    "run-export-turn-based-derived.awere-run",
]


@pytest.mark.parametrize("name", RUNS + TURN_BASED)
def test_records_pass(name):
    assert statuses(verify(EXPORTS / name))["records"] == ("pass", None)


@pytest.mark.parametrize(
    "name", ["checkpoint-file-1.awere-ckpt", "experiment-export-annex-1.awere-exp"]
)
def test_other_containers_are_not_run_exports(name):
    with pytest.raises(Unreadable):
        verify(EXPORTS / name)


def test_the_run_export_inside_the_experiment_export(tmp_path):
    with zipfile.ZipFile(EXPORTS / "experiment-export-annex-1.awere-exp") as z:
        root = json.loads(z.read("experiment-export.json"))
        (row,) = root["content"]["runs"]
        data = z.read(row["path"])
    assert c.digest_bytes(data) == row["digest"]
    (tmp_path / "R.awere-run").write_bytes(data)
    assert (
        verify(tmp_path / "R.awere-run")["input"]["content_root"] == row["content_root"]
    )


def test_expected_root(tmp_path):
    path = EXPORTS / "run-export-1.awere-run"
    report = verify(path, expect_root="sha256:" + "0" * 64)
    assert statuses(report)["container"][0] == "fail"
    assert (
        statuses(verify(path, expect_root=report["input"]["content_root"]))[
            "container"
        ][0]
        == "pass"
    )


def test_a_changed_journal_byte_fails_container_and_chain(tmp_path):
    def change(name, data):
        return (
            data.replace(b'"t":0', b'"t":1', 1)
            if name == "run/journals/000001.jsonl"
            else data
        )

    report = verify(
        rewrite(EXPORTS / "run-export-1.awere-run", tmp_path / "x.awere-run", change)
    )
    got = statuses(report)
    assert (
        got["container"][0] == "fail"
        and got["chain"][0] == "fail"
        and report["verdict"] == "invalid"
    )
    assert "payload_digest" in got["chain"][1]


def test_a_changed_object_fails_objects(tmp_path):
    def change(name, data):
        return data + b" " if name.startswith("objects/") else data

    got = statuses(
        verify(
            rewrite(
                EXPORTS / "run-export-1.awere-run", tmp_path / "x.awere-run", change
            )
        )
    )
    assert got["objects"][0] == "fail"


def test_an_unlisted_member_fails_container(tmp_path):
    path = rewrite(
        EXPORTS / "run-export-1.awere-run",
        tmp_path / "x.awere-run",
        add={"extra.txt": b"x"},
    )
    assert "extra.txt" in statuses(verify(path))["container"][1]


def test_a_schema_the_locks_do_not_name_fails_container(tmp_path):
    doc = {
        "format": "awere.schema",
        "format_version": 1,
        "id": "x.y",
        "version": "1.0",
        "root": {"type": "any"},
    }
    data = c.encode(doc)

    def change(name, old):
        if name != "run-export.json":
            return old
        root = c.decode(old)
        path = "schemas/x.y/1.0.json"
        root["content"]["schemas"] = [
            {"path": path, "digest": c.digest_bytes(data), "size": len(data)}
        ]
        root["content_root"] = c.digest(root["content"])
        return c.encode(root)

    src = EXPORTS / "run-export-1.awere-run"
    path = rewrite(
        src, tmp_path / "x.awere-run", change, add={"schemas/x.y/1.0.json": data}
    )
    status, detail = statuses(verify(path))["container"]
    assert (
        status == "fail"
        and "differ from the locks'" in detail
        and "not listed" not in detail
    )


def test_json_report(capsys):
    assert main([str(EXPORTS / "derived-run-export-1.awere-run"), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["format"] == "awere.verification-report" and doc["version"] == 1
    assert doc["input"]["run_id"] == "D" and len(doc["checks"]) == 26
    assert doc["verifier"]["source_digest"].startswith("sha256:")


def test_usage_and_unreadable_input(tmp_path):
    assert main([]) == 2
    (tmp_path / "x").write_bytes(b"not a zip")
    assert main([str(tmp_path / "x")]) == 2


@pytest.mark.parametrize(
    ("flag", "filename"),
    [("--key", RUNS[0]), ("--source-key", "experiment-export-1.awere-exp")],
)
def test_key_errors_omit_literal_arguments(capsys, flag, filename):
    for literal in ("ab" * 32, "AC" * 32):
        assert main([str(EXPORTS / filename), flag, literal]) == 2
        read = capsys.readouterr()
        assert literal not in read.err + read.out
        assert f"{flag} requires the name of an environment variable" in read.err


@pytest.mark.parametrize(
    "option",
    [
        ("--source", "f"),
        ("--expect-root", "abc"),
        ("--states", "where"),
        ("--key", "KEY"),
        ("--source-key", "KEY"),
        ("--json",),
    ],
)
def test_vectors_refuse_export_options_before_running(option, capsys, monkeypatch):
    from awere_verify import vectors

    called = []

    def run(directory):
        called.append(directory)
        yield "fixture", "case", True

    monkeypatch.setattr(vectors, "run", run)
    assert main(["--vectors", "spec", *option]) == 2
    assert f"{option[0]} cannot be used with --vectors" in capsys.readouterr().err
    assert called == []
    assert main(["--vectors", "spec"]) == 0
    assert called == ["spec"]


def test_checkpoint_output_errors_preserve_verdict_and_previous_files(
    tmp_path, capsys, monkeypatch
):
    from awere_verify import report

    def verify_states(_export, *, states, **_):
        states.update({"sha256:a": b"first", "sha256:b": b"second"})
        return {"verdict": "valid"}

    monkeypatch.setattr(report, "verify", verify_states)
    target = tmp_path / "states"
    target.touch()
    options = ["fixture", "--states", str(target), "--json"]
    assert main(options) == 2
    result = capsys.readouterr()
    assert json.loads(result.out)["verdict"] == "valid"
    assert str(target) in result.err and "Traceback" not in result.err
    target.unlink()
    target.mkdir()
    previous = target / "sha256-b.json"
    previous.write_bytes(b"previous")
    replace = Path.replace

    def fail_second(self, destination):
        if destination == previous:
            raise OSError("fixture disk failure")
        return replace(self, destination)

    monkeypatch.setattr(Path, "replace", fail_second)
    assert main(options) == 2
    assert "fixture disk failure" in capsys.readouterr().err
    assert (target / "sha256-a.json").read_bytes() == b"first"
    assert (target / "sha256-a.json").stat().st_mode & 0o077 == 0
    assert previous.read_bytes() == b"previous"
    assert sorted(p.name for p in target.iterdir()) == [
        "sha256-a.json",
        "sha256-b.json",
    ]


def test_the_file_says_what_it_is(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    study = EXPORTS / "experiment-export-1.awere-exp"
    (tmp_path / "study.awere-run").write_bytes(study.read_bytes())
    main(["study.awere-run", "--json"])
    assert json.loads(capsys.readouterr().out)["input"]["kind"] == "experiment"
    run = EXPORTS / "derived-run-export-1.awere-run"
    (tmp_path / "run").write_bytes(run.read_bytes())
    assert main(["run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["input"]["run_id"] == "D"


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("run x.awere-run", "unrecognized arguments: x.awere-run"),
        ("experiment x", "unrecognized arguments: x"),
        ("vectors spec", "unrecognized arguments: spec"),
        ("run", "run: no such file"),
        ("experiment", "experiment: no such file"),
        ("vectors", "vectors: no such file"),
        ("STUDY --source RUN", "--source is for run exports; FILE: experiment"),
        ("RUN --source-key K", "--source-key is for experiment exports"),
        ("RUN RUN", "unrecognized arguments"),
        ("RUN --ver", "unrecognized arguments: --ver"),
        ("RUN --versio", "unrecognized arguments: --versio"),
        ("RUN --max-size -1", "--max-size BYTES requires a positive integer"),
        ("RUN --vectors spec", "not allowed with argument"),
        ("missing", "missing: no such file"),
        ("missing --source-key K", "missing: no such file"),
        ("CHECKPOINT", "not a run or experiment export"),
    ],
)
def test_usage_messages(line, message, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    names = {
        "RUN": "derived-run-export-1.awere-run",
        "STUDY": "experiment-export-1.awere-exp",
        "CHECKPOINT": "checkpoint-file-1.awere-ckpt",
    }
    words = [
        str(EXPORTS / names[word]) if word in names else word for word in line.split()
    ]
    assert main(words) == 2
    assert message in capsys.readouterr().err


def test_version(capsys):
    from importlib.metadata import version

    assert main(["--version"]) == 0
    assert capsys.readouterr().out == f"awere-verify {version('awere-verify')}\n"
    assert main(["--help"]) == 0
    assert "--version" in capsys.readouterr().out


def _states(path):
    data = json.loads(path.read_text())
    for case in data["cases"]:
        for key in ("expected", "input"):
            for name in ("state", "start_state", "source_state"):
                v = case.get(key, {}).get(name)
                if isinstance(v, dict) and v.get("format") == "awere.framework-state":
                    yield case["name"], v


STATES = [
    s
    for f in sorted(VECTORS.glob("fold-1-*.json")) + [VECTORS / "derive-1.json"]
    for s in _states(f)
]


@pytest.mark.parametrize("name, state", STATES, ids=[n for n, _ in STATES])
def test_framework_states_of_the_vectors_decode(name, state):
    assert r.check(r.FOLDED_STATE, state) == []
    if name in ("messages-recorded-as-digests", "objects-inside-digest-values"):
        assert r.check(r.FRAMEWORK_STATE, state)
    else:
        assert r.check(r.FRAMEWORK_STATE, state) == []


@pytest.mark.parametrize(
    "variant, senders",
    [
        ("debug", None),
        ("L2", None),
        ("default", ["s", "s"]),
        ("receivers", ["s", "s"]),
        ("default", ["missing"]),
        ("receivers", ["missing"]),
    ],
)
def test_lock_subjects_and_priority_senders(variant, senders):
    cases = json.loads((VECTORS / "lock-1-resolution.json").read_text())["cases"]
    case = next(c for c in cases if c["name"] == "dynamic-group-port-kinds-and-timing")
    lock = case["expected"]["lock"]
    read_lock(lock, "lock")
    if variant in ("debug", "L2"):
        lock["dynamic_instances"][0].update(id="s", isolation=variant)
        pointer = "/dynamic_instances/0/id"
    else:
        priority = {"kind": "priority", "senders": senders}
        order = lock["same_instant_order"]
        if variant == "default":
            order["default"] = priority
            pointer = "/same_instant_order/default/senders"
        else:
            order["receivers"]["w"] = priority
            pointer = "/same_instant_order/receivers/w/senders"
    with pytest.raises(Invalid, match=pointer):
        read_lock(lock, "lock")


def test_object_pointer_array_indexes_and_diagnostics():
    value = {"a/b": ["first", "second"]}
    assert at_pointer(value, "/a~1b/1") == "second"
    assert at_pointer(value, "/a~1b/01", checkpoint=True) == "second"
    with pytest.raises(Invalid, match="object pointer '/a~1b/01' does not resolve"):
        at_pointer(value, "/a~1b/01")
    with pytest.raises(Invalid, match="checkpoint object pointer does not resolve"):
        at_pointer(value, "/a~1b/2", checkpoint=True)


SPECS = [
    (case["name"], case["expected"]["schedule_spec"])
    for case in json.loads((VECTORS / "lock-1-resolution.json").read_text())["cases"]
    if isinstance(case.get("expected"), dict) and "schedule_spec" in case["expected"]
]


@pytest.mark.parametrize("name, spec", SPECS, ids=[n for n, _ in SPECS])
def test_schedule_specs_of_the_lock_vectors_decode(name, spec):
    assert r.check(r.SCHEDULE_SPEC, spec) == []


@pytest.mark.parametrize("name", TURN_BASED)
def test_the_v07_exports_fold(name):
    got = statuses(verify(EXPORTS / name))
    assert all(got[k] == ("pass", None) for k in replay.CHECKS), {
        k: got[k] for k in replay.CHECKS
    }


def test_a_restore_reproduces_the_trajectory():
    fresh, restored, derived = (
        verify(EXPORTS / name)["trajectory_digest"] for name in TURN_BASED
    )
    assert (
        fresh == restored
        and fresh.startswith("sha256:")
        and derived not in (None, fresh)
    )


@pytest.mark.parametrize("name", ["derived-run-export-1.awere-run"])
def test_current_fixture_scheduling_specs_follow_their_locks(name):
    got = statuses(verify(EXPORTS / name))
    assert got["spec_lock"] == ("pass", None)
    assert got["fold"] == ("pass", None)


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"sync": "true"},
        {"format": []},
        {"version": True},
        {"commit": "1"},
        {"position": [0, False]},
        {"position": [0]},
        {"sequence": 1.5},
        {"gap": False},
    ],
    ids=[
        "valid",
        "sync",
        "format",
        "version",
        "commit",
        "position-type",
        "position-length",
        "sequence",
        "gap",
    ],
)
def test_stored_view_line_shape(change, tmp_path):
    from mutate import jsonl

    line = {
        "format": "example.view",
        "version": 1,
        "commit": 1,
        "position": [0, 0],
        "sequence": 1,
        "sync": True,
        "data": None,
    }
    status, detail = view_container(jsonl([line | change]), tmp_path)
    assert status == ("fail" if change else "pass"), detail
    if change:
        assert "line shape" in detail


# The former table order fails the same canonical check as other key orders.
TABLE = b'"format":"example.view","version":1,"commit":1,"position":[0,0],"sequence":1'


@pytest.mark.parametrize(
    "line",
    [
        b"{" + TABLE + b',"sync":true,"data":{"a":1,"b":[]}}',
        b"{" + TABLE + b',"sync":false,"gap":2,"data":null}',
        b"{" + TABLE + b',"sync":true,"data":null}',
        b"{" + TABLE + b',"data":null,"sync":true}',
        b"{" + TABLE + b',"sync":false,"data":null,"gap":2}',
        b"{" + TABLE + b',"sync":true,"data":{"b":[],"a":1}}',
        b"{" + TABLE + b', "sync":true,"data":null}',
        (
            b'{"version":1,"format":"example.view","commit":1,"position":[0,0],'
            b'"sequence":1,"sync":true,"data":null}'
        ),
    ],
    ids=[
        "table",
        "table-gap",
        "table-null",
        "data-sync",
        "gap-last",
        "data-unsorted",
        "space",
        "version-first",
    ],
)
def test_stored_view_line_requires_canonical_order(line, tmp_path):
    status, detail = view_container(line + b"\n", tmp_path)
    assert status == "fail" and "noncanonical" in detail, detail


@pytest.mark.parametrize("extra", [0, 1])
def test_view_line_limit_includes_newline(monkeypatch, tmp_path, extra):
    data = (
        c.encode(
            {
                "format": "example.view",
                "version": 1,
                "commit": 1,
                "position": [0, 0],
                "sequence": 1,
                "sync": True,
                "data": None,
            }
        )
        + b"\n"
    )
    monkeypatch.setattr(container, "VIEW_MAX", len(data) - extra)
    status, detail = view_container(data, tmp_path)
    assert status == ("fail" if extra else "pass"), detail
    if extra:
        assert "line exceeds" in detail


def view_container(data, tmp_path):
    """The container status of the v07 fresh export with one view file of ``data``."""
    from mutate import Run, jsonl

    export = Run(EXPORTS / "run-export-turn-based-fresh.awere-run")
    instance = "world"
    path = f"views/attempt-1/{instance}.jsonl"
    export.members[path] = data
    index = "manifest/views/000001.jsonl"
    row = export.members[index] = jsonl(
        [
            {
                "path": path,
                "attempt": f"{export.root['content']['run']['run_id']}:attempt-1",
                "instance": instance,
                "formats": ["example.view"],
                "lines": 1,
                "size": len(data),
                "digest": c.digest_bytes(data),
            }
        ]
    )
    export.root["content"]["views"] = {
        "count": 1,
        "segments": [
            {"path": index, "count": 1, "size": len(row), "digest": c.digest_bytes(row)}
        ],
    }
    return statuses(verify(export.rebuild().write(tmp_path / "views.awere-run")))[
        "container"
    ]


@pytest.mark.parametrize("schema_id", ["example.doc", "example/doc", "example.d/oc"])
def test_a_schema_id_with_a_slash_fails_container(schema_id, tmp_path):
    """spec/schema/README.md: a schema id is ASCII letters, digits and `_ . : -`, so
    no `/`; read from a lock's `schemas` and from a schema member's path."""
    from mutate import Run

    export = Run(EXPORTS / "run-export-turn-based-fresh.awere-run")
    doc = {
        "format": "awere.schema",
        "format_version": 1,
        "id": schema_id,
        "version": "1.0",
        "root": {"type": "any"},
        "types": {},
    }
    data = c.encode(doc)
    for row in export.rows("run/manifest/run-locks"):
        lock = export.obj(row["content_digest"])
        lock["schemas"][f"{schema_id}@1.0"] = c.digest_bytes(data)
        export.replace_object(row["content_digest"], lock)
    path = f"schemas/{schema_id}/1.0.json"
    export.members[path] = data
    row = {"path": path, "digest": c.digest_bytes(data), "size": len(data)}
    schemas = export.root["content"]["schemas"]
    schemas[:] = sorted(schemas + [row], key=lambda x: x["path"])
    result = verify(export.rebuild().write(tmp_path / "schema.awere-run"))
    status, detail = statuses(result)["container"]
    if "/" not in schema_id:
        assert status == "pass", detail
    else:
        assert status == "fail" and "not a schema id" in detail, detail
        assert "path and schema identity differ" in detail


def test_terminal_controls_are_escaped_and_zip_member_names_are_refused(
    tmp_path, capsys
):
    from awere_verify import report

    controls = "\x00\r\n\x1b[2A\x7f\x85\u202e\u2066"
    path = rewrite(
        EXPORTS / "run-export-1.awere-run",
        tmp_path / "terminal.awere-run",
        add={"extra" + controls[1:]: b"unlisted"},
    )
    with pytest.raises(Unreadable, match="normalized relative UTF-8 path"):
        verify(path)
    assert main([str(path)]) == 2
    printed = capsys.readouterr()
    assert "\x1b" not in printed.out + printed.err
    assert "\u202e" not in printed.out + printed.err

    report_text = report.text(
        {
            "verdict": "invalid",
            "checks": [{"id": "container", "status": "fail", "detail": controls}],
        }
    )
    assert report_text.splitlines()[0] == "Run export: invalid"
    assert len(report_text.splitlines()) == 2
    for escape in (
        r"\x00",
        r"\r",
        r"\n",
        r"\x1b",
        r"\x7f",
        r"\x85",
        r"\u202e",
        r"\u2066",
    ):
        assert escape in report_text


# Header refusals distinguish a missing field from an unsupported version.
@pytest.mark.parametrize(
    ("version", "detail"),
    [
        (999, "version_unsupported"),
        (2.0, "version_unsupported"),
        (None, "missing version"),
    ],
)
def test_an_unsupported_export_root_version_is_refused(
    version, detail, tmp_path, capsys
):
    r = Run(FRESH)
    r.root["version"] = version
    if version is None:
        del r.root["version"]
    r.members["run-export.json"] = c.encode(r.root)
    assert main([str(r.write(tmp_path / "v.awere-run"))]) == 2
    assert detail in capsys.readouterr().err


# Hostile ZIP errors give exit 2.
def _flag(data, name, bit):
    """Set a general-purpose flag bit of ``name`` in its local and central headers."""
    data = bytearray(data)
    for sig, off in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        i = data.find(sig)
        while i >= 0:
            j = i + (28 if sig == b"PK\x03\x04" else 46)
            n = struct.unpack(
                "<H",
                data[
                    i + (26 if sig == b"PK\x03\x04" else 28) : i
                    + (28 if sig == b"PK\x03\x04" else 30)
                ],
            )[0]
            if bytes(data[j : j + n]) == name.encode():
                data[i + off] |= bit
            i = data.find(sig, i + 4)
    return bytes(data)


def test_the_verifier_refuses_encrypted_zip_members(tmp_path):
    path = tmp_path / "e.awere-run"
    path.write_bytes(_flag(FRESH.read_bytes(), "run-export.json", 1))
    assert main([str(path)]) == 2


def test_bad_crc_in_the_envelope(tmp_path, monkeypatch):
    data = bytearray((EXPORTS / "sealed-run-export-1.awere-run").read_bytes())
    with zipfile.ZipFile(EXPORTS / "sealed-run-export-1.awere-run") as z:
        info = z.getinfo("envelope.json")
    start = info.header_offset + 30 + len(info.filename) + len(info.extra)
    data[start + 5] ^= 0xFF
    (tmp_path / "s.awere-run").write_bytes(bytes(data))
    monkeypatch.setenv("AWERE_TEST_KEY", "5e" * 32)
    assert main([str(tmp_path / "s.awere-run"), "--key", "AWERE_TEST_KEY"]) == 2


# Object rows in digest order, each once, each member present.
@pytest.mark.parametrize("how", ["reversed", "duplicate", "missing"])
def test_object_table_refuses_invalid_rows(how, tmp_path):
    r = Run(FRESH)
    rows = r.rows("manifest/objects")
    if how == "missing":
        name = next(
            n
            for n, d in r.members.items()
            if n.startswith("objects/") and b"awere.snapshot" in d
        )
        del r.members[name]
    r.set_rows(
        "manifest/objects",
        rows[::-1]
        if how == "reversed"
        else rows + rows[-1:]
        if how == "duplicate"
        else rows,
        (),
    )
    got = failing(r, tmp_path, rebuild=how != "missing")[0]
    assert got & {"container", "objects"}


def test_call_and_commit_records_must_name_valid_executions(tmp_path):
    r = Run(FRESH)
    rows = r.journal()
    for x in rows:
        if x["record_type"] in ("run.called", "run.committed"):
            x["payload"]["execution"] = "arbitrary:" + x["payload"]["execution"]
    r.set_journal(rows)
    assert "records" in failing(r, tmp_path)[0]


# The envelope and its enclosed run use version 1.
@pytest.mark.parametrize(
    "change",
    [
        {"version": 1.0},
        {"container": {"format": "awere.run-export", "version": 999}},
        {"container": {"format": "awere.run-export", "version": 0}},
    ],
    ids=["float", "future", "zero"],
)
def test_the_verifier_refuses_invalid_envelope_versions(change, tmp_path, monkeypatch):
    src, path = EXPORTS / "sealed-run-export-1.awere-run", tmp_path / "s.awere-run"
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(path, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info)
            zout.writestr(
                info,
                c.encode(c.decode(data) | change)
                if info.filename == "envelope.json"
                else data,
            )
    monkeypatch.setenv("AWERE_TEST_KEY", "5e" * 32)
    assert main([str(path), "--key", "AWERE_TEST_KEY", "--json"]) in (1, 2)


def test_turn_based_exports_are_valid():
    for name in ("fresh", "restored", "derived"):
        report = verify(EXPORTS / f"run-export-turn-based-{name}.awere-run")
        assert report["verdict"] == "valid", {
            k: v for k, v in statuses(report).items() if v[0] != "pass"
        }

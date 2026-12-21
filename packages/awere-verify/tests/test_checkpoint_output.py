"""Check checkpoint state and output when verifying fresh and restored runs."""

import copy

import pytest
from conftest import EXPORTS
from mutate import Run, find, jsonl
from test_mutations import FRESH, failing

from awere_verify import canonical as c
from awere_verify import report
from awere_verify.cli import main


def _pub(r):
    rows = r.journal()
    return rows, find(rows, "run.checkpoint_published")


# A published checkpoint's state, lock and cut are those of the fold and the
# attempt.
def test_state_object_unbound_from_its_state_digest(tmp_path):
    r = Run(FRESH)
    rows, k = _pub(r)
    doc_digest = rows[k]["payload"]["content_digest"]
    doc = r.obj(doc_digest)
    state = r.obj(doc["framework_state"]["digest"]) | {"changes": 999}
    cited = r.add_object(state, "application/vnd.awere.framework-state+json")
    r.replace_object(
        doc_digest, doc | {"framework_state": cited}
    )  # the old state_digest stays
    assert "checkpoint_state" in failing(r, tmp_path)[0]


def test_a_checkpoint_lock_digest_must_match_the_fold(tmp_path):
    r = Run(FRESH)
    rows, k = _pub(r)
    d = rows[k]["payload"]["content_digest"]
    r.replace_object(d, r.obj(d) | {"lock_digest": "sha256:" + "0" * 64})
    assert "checkpoint_state" in failing(r, tmp_path)[0]


def test_a_checkpoint_cut_must_match_the_folded_state(tmp_path):
    r = Run(FRESH)
    rows, k = _pub(r)
    cut = copy.deepcopy(rows[k]["payload"]["cut"])
    for x in cut["components"].values():
        x["tau"] = [0, 0]
    rows[k]["payload"]["cut"] = cut
    r.set_journal(rows)
    d = rows[k]["payload"]["content_digest"]
    r.replace_object(d, r.obj(d) | {"cut": cut})
    assert "checkpoint_state" in failing(r, tmp_path)[0]


# `--states DIR` writes the folded state at each published
# checkpoint. Each file should match the framework state carried in the export.
@pytest.mark.parametrize("name", ["fresh", "restored", "derived"])
def test_states_are_the_published_framework_states(name, tmp_path):
    from awere_verify.container import Export

    path = EXPORTS / f"run-export-turn-based-{name}.awere-run"
    sources = (
        [EXPORTS / "run-export-turn-based-fresh.awere-run"] if name == "derived" else []
    )
    args = [str(path), "--states", str(tmp_path)]
    for source in sources:
        args += ["--source", str(source)]
    assert main(args) == 0
    with Export(path, lambda *a: None) as exp:
        exp.container()
        exp.chain()
        exp.objects_check()
        written = sorted(p.name for p in tmp_path.iterdir())
        published = set()
        for lines in exp.journals.values():
            for line in lines:
                if line["record_type"] == "run.checkpoint_published":
                    published.add(line["payload"]["content_digest"])
        # The derived fixture publishes none; its source's states are not written.
        assert bool(written) == (name != "derived")
        assert written == sorted(d.replace(":", "-") + ".json" for d in published)
        for digest in published:
            document = exp.docs[digest]
            state = exp.docs[document["framework_state"]["digest"]]
            data = (tmp_path / (digest.replace(":", "-") + ".json")).read_bytes()
            assert data == c.encode(state)


def _interrupted_restore():
    """S7B 7B.5: a second attempt restores a published checkpoint and stops
    after recording its start. The verifier can fold that prefix."""
    from awere_verify import replay

    run = Run(EXPORTS / "run-export-1.awere-run")
    meta = run.metadata()
    first = next(x for x in meta if x.get("identity") == "R:attempt-1")
    lock = run.obj(first["payload"]["lock"]["digest"])
    spec = replay.spec_of(lock)
    first["payload"]["spec"] = spec
    journal = run.journal(1)
    published = next(
        x["payload"] for x in journal if x["record_type"] == "run.checkpoint_published"
    )
    start = {
        "kind": "restored",
        "checkpoint": published["checkpoint"],
        "name": published["name"],
        "content_digest": published["content_digest"],
    }
    second = copy.deepcopy(first)
    second["identity"] = "R:attempt-2"
    second["payload"] |= {
        "number": 2,
        "journal_stream_id": "journal:R:attempt-2",
        "start": start,
        "state": "interrupted",
    }
    meta.insert(meta.index(first) + 1, second)
    run.set_metadata(meta)
    started = copy.deepcopy(journal[0])
    started["stream_id"] = "journal:R:attempt-2"
    started["payload"] |= {
        "attempt": "R:attempt-2",
        "start": start,
        "state_digest": published["state_digest"],
    }
    run.members["run/journals/000002.jsonl"] = jsonl([started])
    streams = run.rows("run/manifest/journal-streams")
    streams.append(
        dict(
            streams[0], path="run/journals/000002.jsonl", stream_id=started["stream_id"]
        )
    )
    run.set_rows("run/manifest/journal-streams", streams, ())
    entries = run.rows("run/manifest/entries")
    entries.insert(1, dict(entries[0], path="run/journals/000002.jsonl"))
    run.set_rows("run/manifest/entries", entries, ())
    return run.rebuild()


@pytest.mark.parametrize("changed", [False, True])
def test_attempt_before_journal_still_checks_the_locked_spec(tmp_path, changed):
    run = _interrupted_restore()
    path = "run/journals/000002.jsonl"
    del run.members[path]
    for prefix in ("run/manifest/entries", "run/manifest/journal-streams"):
        run.set_rows(prefix, [r for r in run.rows(prefix) if r["path"] != path], ())
    if changed:
        meta = run.metadata()
        second = next(x for x in meta if x.get("identity") == "R:attempt-2")
        second["payload"]["spec"]["end_time"] = 12345
        run.set_metadata(meta)
    result = report.verify(run.rebuild().write(tmp_path / "prefix.awere-run"))
    status = {check["id"]: check["status"] for check in result["checks"]}
    assert status["spec_lock"] == ("fail" if changed else "pass")
    assert result["verdict"] == ("invalid" if changed else "incomplete")
    assert status["fold"] == "not_checked"


def test_an_interrupted_restore_has_a_verifiable_prefix(tmp_path):
    path = _interrupted_restore().write(tmp_path / "x.awere-run")
    result = report.verify(path)
    status = {check["id"]: check for check in result["checks"]}
    for check in ("container", "chain", "objects", "start", "spec_lock", "fold"):
        assert status[check]["status"] == "pass", status[check]
    assert result["verdict"] == "valid"
    assert result["trajectory_digest"].startswith("sha256:")


def test_an_interrupted_restore_checks_the_start_digest(tmp_path):
    """Under full recording the start state has the cited checkpoint's state digest
    (S7B 7B.5 rule 3)."""
    run = _interrupted_restore()
    (started,) = run.journal(2)
    digest = started["payload"]["start"]["content_digest"]
    document = run.obj(digest)
    document["state_digest"] = "sha256:" + "0" * 64
    run.replace_object(digest, document)
    result = report.verify(run.rebuild().write(tmp_path / "x.awere-run"))
    status = {check["id"]: check["status"] for check in result["checks"]}
    assert status["start"] == "fail" and result["verdict"] == "invalid"

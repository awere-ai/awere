"""Plan resolves locks and reports refusals without starting runs or reading credentials."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.store import RunStore
from awere.base.experiment_layout import DATABASE_FILENAME
from awere.experiment import operations
from awere.lock.lock import Lock
from examples.__main__ import spec_path
from tests.integration.test_cli import (
    Base,
    Called,
    call,
    new_experiment,
    refusal_code,
    run_ids,
)
from tests.integration.test_cli import base as base
from tests.integration.test_cli import change_set_text as changes
from tests.integration.test_credentials import IDENTIFIER, VARIABLE, credential_spec

pytestmark = pytest.mark.integration


def test_plan_reports_the_lock_without_starting_a_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = new_experiment(
        tmp_path / "study", spec_path("turn-based").parent / "build"
    )
    seeded = spec_path("turn-based")
    document = json.loads(seeded.read_text())
    del document["options"]["seed"]
    for component in document["components"].values():
        component["path"] = str(seeded.parent / component["path"])
    spec = tmp_path / "unseeded.json"
    spec.write_text(json.dumps(document))

    def unexpected_start(*args: Any, **kwargs: Any) -> None:
        pytest.fail("planning attempted to start a run")

    monkeypatch.setattr(operations, "begin_start", unexpected_start)
    planned = call(
        "run",
        "--plan",
        spec,
        "-e",
        experiment,
        "-s",
        "7",
        "--json",
    )
    assert planned.status == 0, planned.err or planned.out
    document = planned.document  # also validates against S11
    assert document["format"] == "awere.cli.plan" and document["version"] == 1
    assert document["seed"] == 7 and document["operation"] == "run"
    assert document["lock_digest"] == Lock.from_document(document["lock"]).digest
    assert set(document["instances"]) == {"agent", "world"}
    assert document["connections"] == 2 and document["engineering"]["workers"] >= 1
    assert run_ids(experiment) == []
    assert list((experiment / ".awere" / "components").iterdir()) == []
    nested = experiment / "notes" / "deep"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    again = call("run", "--plan", spec, "--seed", "7", "--json")
    assert again.document["lock_digest"] == document["lock_digest"]
    assert "out" not in again.document
    assert "planned: 2 instances" in call("run", "--plan", seeded).out
    assert call("run", "--plan", seeded, "--json").document["seed"] == 1
    assert refusal_code(call("run", "--plan", seeded, "-s", "7")) == "seed_ignored"
    assert call("run", "--plan", seeded, "--out", tmp_path / "lock.json").status == 64
    assert run_ids(experiment) == []


def test_plan_reports_missing_values_and_refuses_unknown_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = credential_spec(tmp_path)
    experiment = new_experiment(tmp_path / "study", tmp_path / "test-schemas")
    monkeypatch.delenv(VARIABLE, raising=False)
    monkeypatch.delenv("PLAN_TEST_MISSING_CREDENTIAL", raising=False)
    # Validate an override id before copying accepted packages into the pool.
    refused = call(
        "run",
        "--plan",
        spec,
        "-e",
        experiment,
        "--credential",
        "other=PLAN_TEST_MISSING_CREDENTIAL",
        "--json",
    )
    assert refusal_code(refused) == "credential_not_granted"
    assert list((experiment / ".awere" / "components").iterdir()) == []
    # Neither a conventional value nor an override value is required for planning.
    for extra in ((), ("--credential", f"{IDENTIFIER}=PLAN_TEST_MISSING_CREDENTIAL")):
        planned = call("run", "--plan", spec, "-e", experiment, *extra, "--json")
        assert planned.status == 0, planned.err or planned.out
        assert "credential_unavailable" not in planned.out
        assert f"credential values ({IDENTIFIER})" in planned.document["not_checked"]
    monkeypatch.setenv("PLAN_TEST_MISSING_CREDENTIAL", "private-plan-canary")
    planned = call(
        "run",
        "--plan",
        spec,
        "-e",
        experiment,
        "--credential",
        f"{IDENTIFIER}=PLAN_TEST_MISSING_CREDENTIAL",
        "--json",
    )
    assert planned.status == 0, planned.err or planned.out
    assert "private-plan-canary" not in planned.out + planned.err
    assert planned.document["not_checked"] == ["component startup"]
    assert run_ids(experiment) == []


@pytest.mark.parametrize(
    "fault",
    [
        "credential_grant_missing",
        "credential_need_not_declared",
        "credential_id_unknown",
        "credential_grant_mismatch",
        "credential_plaintext_not_allowed",
        "credential_use_unsupported",
    ],
)
def test_plan_reports_credential_planning_refusals(tmp_path: Path, fault: str) -> None:
    spec = credential_spec(tmp_path)
    body = json.loads(spec.read_text())
    instance = body["instances"]["worker"]
    if fault == "credential_grant_missing":
        instance["credentials"] = {}
    elif fault == "credential_need_not_declared":
        instance["credentials"]["extra"] = IDENTIFIER
    elif fault == "credential_id_unknown":
        body["credential_identities"] = {}
    elif fault == "credential_grant_mismatch":
        body["credential_identities"][IDENTIFIER]["scope"] = "different"
    elif fault == "credential_plaintext_not_allowed":
        del instance["allow_insecure_credentials"]
    else:
        body["credential_identities"][IDENTIFIER]["use"] = "oauth2"
    spec.write_text(json.dumps(body))
    experiment = new_experiment(tmp_path / "study", tmp_path / "test-schemas")
    refused = call("run", "--plan", spec, "-e", experiment, "--json")
    assert refused.status == 2, refused.err or refused.out
    assert fault in {r["code"] for r in refused.document["refusals"]}
    assert run_ids(experiment) == []
    assert list((experiment / ".awere" / "components").iterdir()) == []


def test_plan_reports_multiple_refusals_and_binding_usage_errors(
    tmp_path: Path,
) -> None:
    spec = credential_spec(tmp_path)
    body = json.loads(spec.read_text())
    body["instances"]["worker"]["credentials"] = {"extra": "unknown"}
    spec.write_text(json.dumps(body))
    experiment = new_experiment(tmp_path / "study", tmp_path / "test-schemas")
    refused = call("run", "--plan", spec, "-e", experiment, "--json")
    assert refused.status == 2
    assert {r["code"] for r in refused.document["refusals"]} >= {
        "credential_grant_missing",
        "credential_need_not_declared",
        "credential_id_unknown",
    }
    for extra in (
        ("--credential", "INVALID"),
        ("--credential", "x=A", "--credential", "x=B"),
        ("--lock-out", "lock.json"),
    ):
        assert call("run", "--plan", spec, "-e", experiment, *extra).status == 64
    assert run_ids(experiment) == []


@pytest.mark.parametrize(
    "fault",
    ["document_invalid", "component_not_found", "schema_invalid", "seed_ignored"],
)
def test_plan_reports_noncredential_planning_refusals(
    tmp_path: Path, fault: str
) -> None:
    spec = credential_spec(tmp_path)
    body = json.loads(spec.read_text())
    extra: tuple[str, ...] = ()
    if fault == "document_invalid":
        del body["instances"]
    elif fault == "component_not_found":
        body["components"]["c"] = {"digest": "sha256:" + "0" * 64}
    elif fault == "seed_ignored":
        body["options"]["seed"] = 2
        extra = ("-s", "7")
    spec.write_text(json.dumps(body))
    experiment = new_experiment(tmp_path / "study", tmp_path / "test-schemas")
    if fault == "schema_invalid":
        # A pool document that was changed after its import no longer reads.
        schema = experiment / ".awere" / "schemas" / "test.config" / "1.0.json"
        invalid = json.loads(schema.read_text())
        invalid["types"]["Bad"] = {"type": "enum", "values": [""]}
        schema.chmod(0o644)
        schema.write_text(json.dumps(invalid))
    refused = call("run", "--plan", spec, "-e", experiment, *extra, "--json")
    assert refused.status == 2, refused.err or refused.out
    assert fault in {r["code"] for r in refused.document["refusals"]}
    assert run_ids(experiment) == []
    assert list((experiment / ".awere" / "components").iterdir()) == []


def test_plan_outside_an_experiment_refuses_with_discovery_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    refused = call("run", "--plan", spec_path("turn-based"))
    assert refusal_code(refused) == "experiment_not_found"
    assert "use `-e DIR` or run inside an experiment directory" in refused.err


def test_plan_reports_optional_engineering_and_uses_pool_digests(
    tmp_path: Path,
) -> None:
    from awere.package.inspection import package_digest

    spec = credential_spec(tmp_path)
    body = json.loads(spec.read_text())
    experiment = new_experiment(tmp_path / "study", tmp_path / "test-schemas")
    first = call("run", "--plan", spec, "-e", experiment, "-s", "7", "--json").document
    assert "delta_min" not in first["engineering"]
    assert "null" not in json.dumps(first["engineering"])
    package = tmp_path / "component"
    assert call("install", package, "-e", experiment).status == 0
    body["components"]["c"] = {"digest": package_digest(package)}
    body["engineering"] = {
        "eager_advance": {"policy": "threshold", "delta_min": "1/10"}
    }
    spec.write_text(json.dumps(body))
    by_digest = call(
        "run", "--plan", spec, "-e", experiment, "-s", "7", "--json"
    ).document
    assert by_digest["lock_digest"] == first["lock_digest"]
    assert by_digest["engineering"]["delta_min"] == "1/10"
    assert run_ids(experiment) == []


def test_plan_refuses_an_imageless_l2_component(tmp_path: Path) -> None:
    spec = credential_spec(tmp_path)
    body = json.loads(spec.read_text())
    body["options"]["isolation"] = "L2"
    spec.write_text(json.dumps(body))
    experiment = new_experiment(tmp_path / "study", tmp_path / "test-schemas")
    planned = call("run", "--plan", spec, "-e", experiment, "--json")
    assert planned.status == 2, planned.err or planned.out
    assert planned.document["refusals"] == [
        {
            "code": "image_unavailable",
            "class": "engineering",
            "stopped": "the launch of worker",
            "why": "L2 needs an image, and its component declares none",
            "fix": "build an image, set `image` in the component and pack it again",
        }
    ]
    assert run_ids(experiment) == []
    assert not list((experiment / ".awere" / "components").iterdir())


def _audit_plan(event: str, args: tuple[object, ...]) -> None:
    scratch = _AUDIT.get()
    if scratch is None:
        return
    paths = [
        Path(os.fsdecode(value))
        for value in (args[:2] if event in {"os.link", "os.rename"} else args[:1])
        if isinstance(value, (str, bytes, os.PathLike))
    ]
    private = bool(paths) and all(path.is_relative_to(scratch) for path in paths)
    bytecode = bool(paths) and all(
        "__pycache__" in path.parts and not path.is_relative_to(scratch.parent)
        for path in paths
    )
    if event == "open":
        flags = args[2]
        assert isinstance(flags, int)
        assert (
            private
            or bytecode
            or not flags
            & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        ), args
    if event == "sqlite3.connect":
        assert args[0] in ("", ":memory:") or "mode=ro" in str(args[0]), args
    if event in {
        "os.mkdir",
        "os.remove",
        "os.rename",
        "os.rmdir",
        "tempfile.mkdtemp",
        "tempfile.mkstemp",
    } and (private or bytecode):
        return
    assert event not in {
        "os.chdir",
        "os.chmod",
        "os.chown",
        "os.exec",
        "os.fork",
        "os.forkpty",
        "os.link",
        "os.mknod",
        "os.setxattr",
        "os.removexattr",
        "os.mkdir",
        "os.posix_spawn",
        "os.remove",
        "os.rename",
        "os.rmdir",
        "os.symlink",
        "os.system",
        "os.truncate",
        "os.utime",
        "socket.bind",
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.sendto",
        "subprocess.Popen",
        "tempfile.mkdtemp",
        "tempfile.mkstemp",
    }, (event, args)


_AUDIT: ContextVar[Path | None] = ContextVar("audit_plan", default=None)
sys.addaudithook(_audit_plan)


def _snapshot(*roots: Path) -> dict[Path, tuple[int, int, bytes | str | None]]:
    seen = {}
    for root in roots:
        for path in (root, *root.rglob("*")):
            if path.name == f"{DATABASE_FILENAME}-shm" and path.parent.name == "store":
                continue
            stat = path.lstat()
            content = (
                os.readlink(path)
                if path.is_symlink()
                else path.read_bytes()
                if path.is_file()
                else None
            )
            seen[path] = stat.st_mode, stat.st_mtime_ns, content
    return seen


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    cache = tmp_path / "cache"
    image_store = tmp_path / "images"
    cache.mkdir()
    image_store.mkdir()
    scratch = tmp_path / "temporary"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    (cache / "existing").write_text("untouched")
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(image_store))
    return tmp_path, cache, image_store


def _audited(roots: tuple[Path, ...], *args: str | Path) -> Called:
    snapshot = _snapshot(*roots)
    token = _AUDIT.set(roots[0] / "temporary")
    try:
        result = call(*args, "--plan", "--json")
    finally:
        _AUDIT.reset(token)
    assert _snapshot(*roots) == snapshot
    assert result.status in (0, 2), result.err
    return result


@contextmanager
def _read_only(root: Path) -> Iterator[None]:
    modes = {path: path.stat().st_mode for path in (root, *root.rglob("*"))}
    for path, mode in modes.items():
        path.chmod(mode & ~0o222)
    try:
        assert not os.access(root, os.W_OK)
        yield
    finally:
        for path, mode in modes.items():
            path.chmod(mode)


def test_all_four_plans_are_read_only_and_predict_the_start_lock(
    roots: tuple[Path, Path, Path],
) -> None:
    tmp_path, _, _ = roots
    source_spec = spec_path("simultaneous")
    spec = tmp_path / "draft.json"
    document = json.loads(source_spec.read_bytes())
    for component in document["components"].values():
        component["path"] = str(source_spec.parent / component["path"])
    document["options"]["checkpoints"] = ["1"]
    del document["options"]["seed"]
    spec.write_text(json.dumps(document))
    experiment = new_experiment(tmp_path / "experiment")
    scope = ("-e", experiment)
    commands = tmp_path / "commands.txt"
    commands.write_text("")
    run_args = (
        "run",
        spec,
        *scope,
        "--seed",
        "7",
        "--views",
        "off",
        "--commands",
        commands,
    )
    with _read_only(experiment):
        planned = _audited(roots, *run_args)
        assert planned.document["operation"] == "run"
        assert planned.document["source"] == {}
        assert planned.document["not_checked"] == ["component startup"]
        assert (
            planned.document["lock_digest"]
            == Lock.from_document(planned.document["lock"]).digest
        )
    live = call(*run_args, "--json")
    assert live.status == 0, live.err or live.out
    assert live.document["lock_digest"] == planned.document["lock_digest"]
    source = live.document["run_id"]

    digest_spec = tmp_path / "digest-spec.json"
    for name, entry in document["instances"].items():
        document["components"][entry["component"]] = {
            "digest": planned.document["instances"][name]["component"],
        }
    digest_spec.write_text(json.dumps(document))
    assert call("add", "spec", "baseline", digest_spec, *scope).status == 0
    with _read_only(experiment):
        named = _audited(roots, "run", "baseline", *scope, "--seed", "7")
        save = _audited(
            roots, "run", digest_spec, *scope, "--seed", "7", "--save", "draft"
        )
        assert (
            named.document["lock_digest"]
            == save.document["lock_digest"]
            == live.document["lock_digest"]
        )

    change = tmp_path / "change.json"
    change.write_text(changes('[{"kind":"settings","failure_preset":"strict"}]'))
    assert call("add", "change", "strict", change, *scope).status == 0
    for operation in ("derive", "restore", "rerun"):
        invocation = (operation, source, *scope)
        if operation != "rerun":
            invocation += ("cp-1-1", "-c", "strict")
        with _read_only(experiment):
            report = _audited(roots, *invocation).document
            assert report["operation"] == operation
            assert report["source"]["run_id"] == source
            if operation != "rerun":
                assert report["source"]["checkpoint"] == "cp-1-1"
                assert report["changes"][0]["failure_preset"] == "strict"
        started = call(*invocation, "--json")
        assert started.status == 0, started.err or started.out
        assert started.document["lock_digest"] == report["lock_digest"]
        assert Lock.from_document(report["lock"]).digest == report["lock_digest"]


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        (("--backend", "unknown"), "isolation_unavailable"),
        (("--accept-probe-failure", "*"), "option_invalid"),
        (("--views", "wrong"), "views_invalid"),
        (("--name", "BAD"), "run_name_invalid"),
        (("--commands", "./missing"), "commands_unreadable"),
    ],
)
def test_read_only_option_refusals_match_start(
    roots: tuple[Path, Path, Path],
    arguments: tuple[str, ...],
    code: str,
) -> None:
    tmp_path = roots[0]
    experiment = new_experiment(tmp_path / "experiment")
    invocation = ("run", spec_path("simultaneous"), "-e", experiment, *arguments)
    planned = _audited(roots, *invocation)
    started = call(*invocation, "--json")
    assert refusal_code(planned) == refusal_code(started) == code
    assert planned.document == started.document
    assert run_ids(experiment) == []


def test_checkpoint_plan_checks_an_active_claim_and_leaves_wal_intact(
    roots: tuple[Path, Path, Path],
    base: Base,
) -> None:
    tmp_path = roots[0]
    experiment = tmp_path / "experiment"
    shutil.copytree(base.experiment, experiment)
    store_dir = experiment / ".awere" / "runs" / base.run / "store"
    restore = ("restore", base.run, "cp-1-1", "-e", experiment)
    with RunStore(store_dir) as store:
        store.claim()
        store.update_run({"protect_data": True})
        assert list(store_dir.glob("*-wal"))
        refused = _audited(roots, *restore)
        assert refusal_code(refused) == "attempt_running"
        assert refused.document == call(*restore, "--json").document
        rerun = _audited(roots, "rerun", base.run, "-e", experiment)
        assert rerun.status == 0, rerun.err or rerun.out
        derived = _audited(roots, "derive", base.run, "cp-1-1", "-e", experiment)
        assert derived.status == 0, derived.err or derived.out


def test_derive_plan_allows_writes_while_the_source_is_open(
    tmp_path: Path,
    base: Base,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = tmp_path / "experiment"
    shutil.copytree(base.experiment, experiment)
    store_dir = experiment / ".awere" / "runs" / base.run / "store"
    database = store_dir / DATABASE_FILENAME
    check_input = operations.check_derive_input
    written: list[int] = []

    def write() -> None:
        # A writer with no busy timeout either commits immediately or fails.
        with closing(sqlite3.connect(database, timeout=0)) as connection:
            for value in range(3):
                with connection:
                    connection.execute(
                        "INSERT INTO concurrent_writes VALUES (?)", (value,)
                    )
                written.append(value)

    with RunStore(store_dir) as active, ThreadPoolExecutor(1) as writer:
        active.claim()
        active.storage.sqlite_connection.execute(
            "CREATE TABLE concurrent_writes (value)"
        )

        def while_open(*args: Any) -> None:
            writer.submit(write).result(timeout=5)
            check_input(*args)

        monkeypatch.setattr(operations, "check_derive_input", while_open)
        result = call(
            "derive", base.run, "cp-1-1", "-e", experiment, "--plan", "--json"
        )
        assert result.status == 0, result.err or result.out
        assert written == [0, 1, 2]


def test_plan_has_no_effects_on_an_encrypted_checkpoint_source(
    roots: tuple[Path, Path, Path],
    base: Base,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_path = roots[0]
    monkeypatch.setenv("PLAN_TEST_KEY", "63" * 32)
    sealed = tmp_path / f"{base.run}--cp-1-1.awere-ckpt"
    exported = call(
        "export",
        "checkpoint",
        base.run,
        "cp-1-1",
        "-e",
        base.experiment,
        "-o",
        sealed,
        "--key",
        "PLAN_TEST_KEY",
    )
    assert exported.status == 0, exported.err
    experiment = tmp_path / "experiment"
    shutil.copytree(base.experiment, experiment)
    shutil.rmtree(experiment / ".awere" / "runs" / base.run)
    assert (
        call("import", sealed, "-e", experiment, "--key", "PLAN_TEST_KEY").status == 0
    )
    invocation = ("derive", base.run, "-e", experiment, "--key", "PLAN_TEST_KEY")
    refused = _audited(roots, *invocation)
    assert refused.status == 2
    assert refused.document["refusals"][0]["code"] == "sandbox_required"
    invocation += ("--allow-no-sandbox",)
    result = _audited(roots, *invocation)
    assert result.status == 0, result.err or result.out
    assert result.document["source"]["checkpoint"] == "cp-1-1"
    monkeypatch.setenv("PLAN_TEST_KEY", "00" * 32)
    failed = _audited(roots, *invocation)
    assert failed.status == 2
    assert failed.document == call(*invocation, "--json").document
    assert run_ids(experiment) == []


def test_plan_checks_installed_images_data_and_network_without_a_backend(
    roots: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere.image.operations import import_file
    from awere.image.store import Store
    from awere.sandbox import planning
    from tests.support.image_fixtures import build_image, file, tar_bytes, write_layout

    tmp_path, _, image_store = roots
    store = Store(image_store)
    image = build_image([tar_bytes([file("bin/host")])])
    archive = write_layout(tmp_path / "layout", [image])
    import_file(store, archive)

    spec = credential_spec(tmp_path)
    experiment = new_experiment(tmp_path / "experiment", tmp_path / "test-schemas")
    package = tmp_path / "component"
    manifest = package / "manifest.json"
    declared = json.loads(manifest.read_bytes())
    declared["image"] = {
        "digest": image.manifest_digest,
        "reference": "registry.example/study:1",
    }
    declared["network"] = [{"name": "api.example.org", "optional": True}]
    declared["data"] = {"corpus": {"mount": "/inputs", "mode": "ro", "bound": True}}
    manifest.write_text(json.dumps(declared))
    tree = tmp_path / "corpus"
    tree.mkdir()
    (tree / "data").write_text("contents")
    scope = ("-e", experiment)
    installed = call("install", "--data", tree, "--name", "corpus", *scope, "--json")
    assert installed.status == 0, installed.err or installed.out
    body = json.loads(spec.read_bytes())
    use = body["instances"]["worker"]
    use["data_bindings"] = {"corpus": {"name": "corpus"}}
    use["network"] = ["api.example.org"]
    body["network"] = {
        "routes": {
            "api.example.org": {
                "target": "deny",
                "duration_source": {"kind": "declared", "duration": "1"},
                "timeout": "30",
                "limits": {"requests": 1, "bytes": 4096},
                "side_effects": False,
            }
        }
    }
    body["options"]["isolation"] = "L2"
    spec.write_text(json.dumps(body))
    monkeypatch.setenv("PLAN_CREDENTIAL", "value-present")

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("plan selected, ran or fetched a backend")

    monkeypatch.setattr(planning.Bubblewrap, "availability", unexpected)
    monkeypatch.setattr(planning.Apptainer, "availability", unexpected)
    monkeypatch.setattr(planning, "run_suite", unexpected)
    monkeypatch.setattr(planning, "pull", unexpected)
    invocation = ("run", spec, *scope, "--credential", f"{IDENTIFIER}=PLAN_CREDENTIAL")
    accepted = _audited(roots, *invocation)
    assert accepted.status == 0, accepted.err or accepted.out
    assert accepted.document["not_checked"] == [
        "sandbox backend availability",
        "containment probes",
        "component startup",
    ]
    assert accepted.document["network"][0]["route"] == "api.example.org"
    assert accepted.document["references"][0]["resolved"] == "corpus"

    store.remove(image.manifest_digest)
    del declared["image"]["reference"]
    manifest.write_text(json.dumps(declared))
    absent = _audited(roots, *invocation)
    assert refusal_code(absent) == "image_unavailable"
    assert absent.document == call(*invocation, "--json").document
    assert run_ids(experiment) == []

    body["options"]["isolation"] = "debug"
    spec.write_text(json.dumps(body))
    mismatch = _audited(roots, *invocation)
    assert refusal_code(mismatch) == "image_without_sandbox"
    assert mismatch.document == call(*invocation, "--json").document
    debug = (*invocation, "--allow-environment-mismatch")
    assert _audited(roots, *debug).status == 0


@pytest.mark.parametrize("network_package", [False, True], ids=["component", "package"])
def test_referenced_image_is_downloaded_only_at_start(
    roots: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    network_package: bool,
) -> None:
    from awere.base.refusing import refuse
    from awere.image.errors import fail
    from awere.image.operations import import_file
    from awere.image.store import Store
    from awere.package.pack import pack
    from awere.sandbox import planning
    from tests.support.image_fixtures import build_image, file, tar_bytes, write_layout

    tmp_path, _, image_store = roots
    image = build_image([tar_bytes([file("bin/host")])])
    layout = write_layout(tmp_path / "layout", [image])
    reference = "registry.example/study:1"
    declaration = {"digest": image.manifest_digest, "reference": reference}
    spec = credential_spec(tmp_path)
    experiment = new_experiment(tmp_path / "experiment", tmp_path / "test-schemas")
    component = tmp_path / "component"
    manifest_path = component / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    body = json.loads(spec.read_bytes())
    scope = ("-e", experiment)
    if network_package:
        site = tmp_path / "site"
        repository = Path(__file__).resolve().parents[2]
        shutil.copytree(repository / "examples/network/package/site", site)
        site_manifest = site / "manifest.json"
        document = json.loads(site_manifest.read_bytes())
        document["image"] = declaration
        site_manifest.write_text(json.dumps(document))
        packed = pack(site, tmp_path / "packed-site")
        installed = call("install", packed.path, *scope, "--json")
        assert installed.status == 0, installed.err or installed.out
        manifest["network"] = [{"name": "site.test"}]
        body["instances"]["worker"]["network"] = ["site.test"]
        body["network"] = {
            "packages": {"site": {"package": installed.document["digest"]}},
            "routes": {
                "site.test": {
                    "target": {"package": "site"},
                    "scheme": "http",
                    "duration_source": {"kind": "declared", "duration": "1"},
                    "timeout": "30",
                    "limits": {"requests": 1, "bytes": 4096},
                }
            },
        }
    else:
        manifest["image"] = declaration
        body["options"]["isolation"] = "L2"
    manifest_path.write_text(json.dumps(manifest))
    installed = call("install", component, *scope, "--json")
    assert installed.status == 0, installed.err or installed.out
    body["components"]["c"] = {"digest": installed.document["digest"]}
    spec.write_text(json.dumps(body))
    monkeypatch.setenv(VARIABLE, "test-credential")
    invocation = (
        "run",
        spec,
        *scope,
        "--save",
        "saved",
        "--credential",
        f"{IDENTIFIER}={VARIABLE}",
    )
    saved = experiment / ".awere/specs/saved.json"
    pulled: list[str] = []
    download_fails = True

    def pull(store: Store, pinned: str) -> None:
        assert run_ids(experiment) == []
        assert not saved.exists()
        pulled.append(pinned)
        if download_fails:
            fail("image_source_invalid", "pulling", "registry unavailable", "retry")
        import_file(store, layout)

    async def begin(*args: object, **kwargs: object) -> None:
        assert Store(image_store).has(image.manifest_digest)
        refuse("isolation_unavailable", "launch", "test backend unavailable", "retry")

    monkeypatch.setattr(planning, "pull", pull)
    monkeypatch.setattr(operations, "begin_start", begin)
    preview = _audited(roots, *invocation)
    assert preview.status == 0, preview.err or preview.out
    assert (
        f"image {image.manifest_digest} (not installed; the start downloads it)"
        in (preview.document["not_checked"])
    )
    assert pulled == []
    before = _snapshot(*roots)
    failed = call(*invocation, "--json")
    assert refusal_code(failed) == "image_unavailable"
    assert "registry unavailable" in failed.out
    assert _snapshot(*roots) == before

    download_fails = False
    started = call(*invocation, "--json")
    assert started.document["refusals"][0]["code"] == "isolation_unavailable"
    assert saved.read_bytes() == spec.read_bytes()
    assert run_ids(experiment) == []
    assert pulled == [f"{reference}@{image.manifest_digest}"] * 2


@pytest.mark.parametrize(
    ("verb", "extra", "code"),
    [
        ("derive", ("unknown",), "checkpoint_unknown"),
        ("restore", ("unknown",), "checkpoint_unknown"),
        ("rerun", ("--source", "ghost=live"), "route_unknown"),
        ("derive", ("cp-1-1", "--source", "ghost"), "option_invalid"),
        ("restore", ("cp-1-1", "--source", "ghost=live"), "route_unknown"),
        ("rerun", ("--credential", "ghost=ENV"), "credential_not_granted"),
        ("rerun", (), "sandbox_required"),
    ],
)
def test_continuation_refusals_match_and_never_create_a_run(
    roots: tuple[Path, Path, Path],
    base: Base,
    verb: str,
    extra: tuple[str, ...],
    code: str,
) -> None:
    from awere.experiment.directory import IMPORT_MARKER

    tmp_path = roots[0]
    experiment = tmp_path / "experiment"
    shutil.copytree(base.experiment, experiment)
    if code == "sandbox_required":
        (experiment / ".awere" / IMPORT_MARKER).touch()
    before = run_ids(experiment)
    invocation = (verb, base.run, "-e", experiment, *extra)
    planned = _audited(roots, *invocation)
    assert refusal_code(planned) == code
    assert planned.document == call(*invocation, "--json").document
    assert run_ids(experiment) == before


def test_development_path_digests_are_computed_without_packing(
    roots: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.packing import bundle_files

    tmp_path = roots[0]
    spec = credential_spec(tmp_path)
    packed = tmp_path / "component"
    development = tmp_path / "development"
    bundle = development / "bundle"
    bundle.mkdir(parents=True)
    shutil.copyfile(packed / "manifest.json", development / "manifest.json")
    for name, (executable, data) in bundle_files(packed).items():
        target = bundle / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if executable:
            target.chmod(0o755)
    body = json.loads(spec.read_bytes())
    body["components"]["c"] = {"path": "development"}
    spec.write_text(json.dumps(body))
    experiment = new_experiment(tmp_path / "experiment", tmp_path / "test-schemas")
    monkeypatch.setenv("PLAN_CREDENTIAL", "value-present")
    invocation = (
        "run",
        spec,
        "-e",
        experiment,
        "--seed",
        "7",
        "--credential",
        f"{IDENTIFIER}=PLAN_CREDENTIAL",
    )
    plan = _audited(roots, *invocation)
    assert plan.status == 0, plan.err or plan.out
    assert not list((experiment / ".awere" / "components").iterdir())
    live = call(*invocation, "--json")
    assert live.status == 0, live.err or live.out
    assert live.document["lock_digest"] == plan.document["lock_digest"]


@pytest.mark.parametrize("operation", ["run", "derive", "restore", "rerun"])
def test_a_plan_cannot_be_a_json_line_stream(operation: str) -> None:
    args = (operation, "subject")
    if operation == "restore":
        args += ("cp-1-1",)
    result = call(*args, "--plan", "--jsonl")
    assert result.status == 64
    assert "cannot be used with --jsonl" in result.err


def test_restore_plan_checks_acknowledgement_against_the_checkpoint_records(
    roots: tuple[Path, Path, Path],
    base: Base,
) -> None:
    from awere.attempt.records import NETWORK, Record
    from awere.attempt.store import LOCK_MEDIA, cited_object_doc
    from tests.unit.test_network_recovery import settled

    tmp_path = roots[0]
    experiment = tmp_path / "experiment"
    shutil.copytree(base.experiment, experiment)
    spec = tmp_path / "route.json"
    authored = json.loads(base.spec.read_bytes())
    for component in authored["components"].values():
        component["path"] = str(base.spec.parent / component["path"])
    authored["network"] = {
        "routes": {
            "api.test": {
                "target": "real",
                "duration_source": {"kind": "declared", "duration": "1"},
                "timeout": "30",
                "limits": {"requests": 1, "bytes": 4096},
                "side_effects": True,
            }
        }
    }
    spec.write_text(json.dumps(authored))
    scope = ("-e", experiment)
    planned = _audited(roots, "run", spec, *scope, "--seed", "3")
    assert planned.status == 0, planned.err or planned.out
    with RunStore(experiment / ".awere" / "runs" / base.run / "store") as store:
        ((attempt, _),) = store.attempts()
        ref = store.put_json(planned.document["lock"], LOCK_MEDIA)
        store.update_attempt(attempt, {"lock": cited_object_doc(ref)})
        intent = settled(
            1,
            None,
            phase="intent",
            source="fast",
            response=None,
            resolved=None,
            outcome=None,
            charge=None,
            wall=[10, None],
            bytes={"request": 0, "response": 0},
        )
        store.append(attempt, [Record(NETWORK, intent)])

    invocation = ("restore", base.run, "cp-1-1", *scope)
    denied = _audited(roots, *invocation)
    assert refusal_code(denied) == "external_effects_unacknowledged"
    assert denied.document == call(*invocation, "--json").document
    acknowledged = _audited(roots, *invocation, "--acknowledge-effects")
    assert acknowledged.status == 0, acknowledged.err or acknowledged.out
    assert acknowledged.document["lock_digest"] == planned.document["lock_digest"]
    assert run_ids(experiment) == [base.run]


def test_path_rebinds_stay_out_of_the_pool_until_start(
    roots: tuple[Path, Path, Path],
    base: Base,
) -> None:
    from tests.integration.test_cli import AGENT
    from tests.support.packing import change_bundle

    tmp_path = roots[0]
    experiment = tmp_path / "experiment"
    shutil.copytree(base.experiment, experiment)
    package = tmp_path / "replacement"
    shutil.copytree(base.example / AGENT, package)
    change_bundle(package, {"NOTES.txt": "a new package digest"})
    change = tmp_path / "rebind.json"
    change.write_text(
        changes(
            json.dumps(
                [
                    {"kind": "rebind", "instance": "fast", "component": str(package)},
                ]
            )
        )
    )
    pool = experiment / ".awere" / "components"
    before = len(list(pool.iterdir()))
    command = ("derive", base.run, "cp-1-1", "-e", experiment, "-c", change)
    plan = _audited(roots, *command)
    assert plan.status == 0, plan.err or plan.out
    assert len(list(pool.iterdir())) == before
    result = call(*command, "--json")
    assert result.status == 0, result.err or result.out
    assert result.document["lock_digest"] == plan.document["lock_digest"]
    assert len(list(pool.iterdir())) == before + 1

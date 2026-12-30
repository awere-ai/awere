"""The component conformance suite (S2 2.13): conforming SDK components pass it through
real hosts, and deliberately broken components fail the check that their fault breaks."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from awere.component_conformance import (
    CHECKS,
    ComponentReport,
    ScenarioFault,
    checks,
)
from awere.component_conformance import check_package as _check_package
from awere.component_conformance.run import SuiteLauncher
from awere.component_conformance.scenario import _check_spec
from awere.component_conformance.signature import first_difference, signature
from awere.launch.local import LocalProcessHandle
from awere.localrun.options import AttemptOptions
from tests.support.packing import packed
from tests.support.releases import pool_from_releases
from tests.support.sdk_examples import (
    ROOT,
    SCHEMA_POOL,
    SCHEMAS,
    ask_spec,
    resolver,
    turn_based_spec,
)

COMPONENTS = packed(
    Path(__file__).resolve().parents[1] / "support" / "conformance_components"
)
SCHEMA_PACKAGES = (COMPONENTS / "schemas", COMPONENTS / "object-schemas")
"""The schema packages of the conformance components (a package carries none)."""
SDK_HOME = SCHEMA_POOL.directory.parent.parent
"""Where the schema pool of the SDK fixtures is, as an experiment directory's."""


def check_package(*arguments: Any, **options: Any) -> ComponentReport:
    options.setdefault("schemas", SCHEMA_PACKAGES)
    return _check_package(*arguments, **options)


def check_run(*arguments: Any, **options: Any) -> ComponentReport:
    options.setdefault("experiment", SDK_HOME)
    return _check_spec(*arguments, **options)


LIAR = COMPONENTS / "liar_host.py"
PASS, FAIL, SKIP = "pass", "fail", "skip"


def statuses(report: ComponentReport, subject: str | None = None) -> dict[str, str]:
    """Check -> status (a failing instance makes the check fail)."""
    names = [subject] if subject else list(report.subjects)
    result: dict[str, str] = {}
    for check in CHECKS:
        found = [report.status(check, name) for name in names if report.of(check)]
        if not found:
            continue
        result[check] = FAIL if FAIL in found else PASS if PASS in found else SKIP
    return result


def package(name: str, **options: Any) -> ComponentReport:
    return check_package(COMPONENTS / name, **options)


# Conforming components ----------------------------------------------------------------


def blob_spec() -> dict[str, Any]:
    launch = {"launcher": "local"}
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            "source": {"path": "blob_source"},
            "sink": {"path": "blob_sink"},
        },
        "instances": {
            "source": {"component": "source", "config": {}, "launch": launch},
            "sink": {"component": "sink", "config": {}, "launch": launch},
        },
        "connections": [{"from": "source.blob", "to": "sink.blob"}],
        "options": {"isolation": "debug", "end": {"logical_end": "4"}},
    }


@pytest.mark.parametrize(
    "spec",
    [turn_based_spec, ask_spec, blob_spec],
    ids=["turn-based", "request-reply", "objects"],
)
def test_the_sdk_fixtures_pass(spec: Any, tmp_path: Path) -> None:
    report = check_run(spec(), ROOT, work=tmp_path)
    assert list((tmp_path / "components").iterdir())  # the check's own pool
    assert report.ok, report.format(verbose=True)
    assert set(report.runs.values()) == {"succeeded"}
    assert set(report.runs) == {"baseline", "smallest-bounds", "eager-advance"}
    for subject in report.subjects:
        status = statuses(report, subject)
        # A lookahead of 0 promises nothing, so there is nothing to check.
        assert {c: s for c, s in status.items() if s != PASS} in (
            {},
            {"lookahead": SKIP},
        ), (subject, status)
        assert len(status) == len(CHECKS)


def test_the_good_counter_passes_every_check() -> None:
    report = package("good_counter")
    assert report.ok, report.format(verbose=True)
    assert statuses(report) == dict.fromkeys(CHECKS, PASS)
    assert "scenario [subject]" in report.format()
    assert "inputs (in=5), outputs (out=5)" in report.format()
    assert "0 requests" in report.format()
    assert "capture boundaries" in report.format()
    assert "exercise" not in report.to_json()


def test_an_idle_scenario_notes_unexercised_ports_without_affecting_checks() -> None:
    report = package(
        "good_counter", scenario=scenario_of("good_counter") | {"injections": []}
    )
    assert report.ok, report.format(verbose=True)
    assert "input port in received no input" in report.format()
    assert "the scenario produced no output" in report.format()


def test_a_failed_step_joins_a_sibling_and_removes_its_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched = asyncio.Event()
    hosts: list[LocalProcessHandle] = []
    launch = SuiteLauncher.launch

    async def note_launch(self, spec, bootstrap):
        host = await launch(self, spec, bootstrap)
        if isinstance(host, LocalProcessHandle):
            hosts.append(host)
            launched.set()
        return host

    async def fail_declarations(self):
        await asyncio.wait_for(launched.wait(), 10)
        raise RuntimeError("declarations failed unexpectedly")

    monkeypatch.setattr(checks, "process_limit", lambda: 2)
    monkeypatch.setattr(checks._Suite, "declarations", fail_declarations)
    monkeypatch.setattr(SuiteLauncher, "launch", note_launch)
    monkeypatch.setattr(checks.tempfile, "tempdir", str(tmp_path))
    with pytest.raises(RuntimeError, match="declarations failed unexpectedly"):
        package("good_counter")
    (host,) = hosts
    assert host.process.returncode is not None
    assert host.wiped
    assert list(tmp_path.iterdir()) == []


@pytest.mark.timeout(15)
def test_run_timeout_stops_a_host_waiting_to_say_hello(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts: list[LocalProcessHandle] = []
    start = SuiteLauncher.start_host

    async def silent_host(self, spec, bootstrap):
        self.command = (sys.executable, "-c", "import time; time.sleep(60)")
        host = await start(self, spec, bootstrap)
        if isinstance(host, LocalProcessHandle):
            hosts.append(host)
        return host

    monkeypatch.setattr(SuiteLauncher, "start_host", silent_host)
    monkeypatch.setattr(checks.tempfile, "tempdir", str(tmp_path))
    report = package("good_counter", checks=["run"], timeout=3)
    (result,) = report.of("run")
    assert (result.status, result.message) == (FAIL, "the run took more than 3 s")
    (host,) = hosts
    assert host.process.returncode is not None
    assert host.wiped
    assert list(tmp_path.iterdir()) == []


def test_determinism_is_checked_only_for_a_class_that_declares_it(
    tmp_path: Path,
) -> None:
    """`deterministic` defaults to false on the class, and the
    determinism check runs only when the class declares `deterministic = True`."""
    import shutil

    from tests.support.packing import pack_sdk

    group = Path(__file__).resolve().parents[1] / "support" / "conformance_components"
    source = tmp_path / "source"
    shutil.copytree(group / "good_counter", source)
    # The group's schema classes, beside the source as in the group.
    shutil.copy(group / "fixture_schemas.py", tmp_path)
    code = source / "conf_good.py"
    assert "    deterministic = True\n" in code.read_text()
    code.write_text(code.read_text().replace("    deterministic = True\n", ""))
    pack_sdk(source, tmp_path / "package")
    manifest = json.loads((tmp_path / "package" / "manifest.json").read_text())
    assert manifest["deterministic"] is False
    report = check_package(tmp_path / "package", checks=["determinism"])
    (result,) = [r for r in report.results if r.check == "determinism"]
    assert result.status == SKIP, report.format(verbose=True)
    assert "deterministic: false" in result.message
    declared = package("good_counter", checks=["determinism"])
    assert declared.status("determinism", "subject") == PASS
    # a scenario that says deterministic gets the check for its
    # own run, and the manifest's claim is unchanged.
    scenario = json.loads((group / "good_counter" / "conformance.json").read_text())
    claimed = check_package(
        tmp_path / "package",
        scenario | {"deterministic": True},
        checks=["determinism"],
    )
    assert claimed.status("determinism", "subject") == PASS, claimed.format(
        verbose=True
    )
    assert claimed.deterministic is True
    assert manifest["deterministic"] is False


def test_an_agent_with_a_plaintext_credential_need_is_checked(tmp_path: Path) -> None:
    """`component check` gives the need a synthetic value in its own run, so the subject
    may be of role agent: the check's run spec allows plaintext credentials for it. A
    real run still needs `allow_insecure_credentials` (S5 5.9)."""
    import shutil

    from awere.component_conformance.scenario import package_spec
    from tests.support.packing import pack_sdk

    group = Path(__file__).resolve().parents[1] / "support" / "conformance_components"
    source = tmp_path / "source"
    shutil.copytree(group / "good_counter", source)
    shutil.copy(group / "fixture_schemas.py", tmp_path)
    code = source / "conf_good.py"
    code.write_text(
        code.read_text()
        .replace(
            '    lookahead = "1/10"\n',
            '    lookahead = "1/10"\n'
            '    token = sdk.Credential(use="insecure_plaintext", scope="api.example.org")\n',
        )
        .replace(
            "        self.state.total += input.value.n\n",
            "        assert ctx.insecure_credential(self.token)\n"
            "        self.state.total += input.value.n\n",
        )
    )
    pack_sdk(source, tmp_path / "package")
    manifest = json.loads((tmp_path / "package" / "manifest.json").read_text())
    assert "role" not in manifest
    assert manifest["credentials"][0]["use"] == "insecure_plaintext"
    scenario = json.loads((source / "conformance.json").read_text())
    spec = package_spec(tmp_path / "package", scenario)
    instances = cast(dict[str, Any], spec["instances"])
    assert instances["subject"]["allow_insecure_credentials"] is True
    report = check_package(tmp_path / "package", checks=["declarations", "run"])
    assert report.ok, report.format(verbose=True)


def test_a_scenario_can_be_given_in_memory_and_checks_can_be_chosen(
    tmp_path: Path,
) -> None:
    scenario = {
        "format": "awere.conformance-scenario",
        "version": 1,
        "injections": [{"at": "0", "port": "in", "value": {"n": 1}}],
        "end": "2",
    }
    report = package(
        "good_counter",
        scenario=scenario,
        checks=["declarations", "snapshot_round_trip"],
        work=tmp_path,
    )
    assert report.ok, report.format(verbose=True)
    assert {r.check for r in report.results} == {
        "declarations",
        "snapshot_round_trip",
        "run",
        "lookahead",
        "obligations",
    } or {r.check for r in report.results} >= {"declarations", "snapshot_round_trip"}


def test_the_work_directory_keeps_the_runs(tmp_path: Path) -> None:
    package("good_counter", work=tmp_path, checks=["bound_invariance"])
    # The work directory is the check's experiment directory: its pool and its runs.
    assert (tmp_path / "runs" / "baseline" / "store").is_dir()
    assert (tmp_path / "runs" / "smallest-bounds" / "store").is_dir()
    assert [p.name[:7] for p in (tmp_path / "components").iterdir()] == ["sha256-"]


# A replier, exercised by the suite as a requester ----------------------------------------


def scenario_of(name: str) -> dict[str, Any]:
    return json.loads((COMPONENTS / name / "conformance.json").read_text())


def test_a_replier_is_checked_through_the_requests_of_its_scenario(
    tmp_path: Path,
) -> None:
    report = package("echo_server", work=tmp_path)
    assert report.ok, report.format(verbose=True)
    assert statuses(report) == dict.fromkeys(CHECKS, PASS)
    assert set(report.subjects) == {"subject"}
    assert "inputs (ask=3)" in report.format() and "3 requests" in report.format()


def test_a_replier_that_answers_in_a_later_batch_passes_capture_every_boundary(
    tmp_path: Path,
) -> None:
    """The kept `Requested` is in every capture between request and reply."""
    report = package("deferred_server", work=tmp_path)
    assert report.ok, report.format(verbose=True)
    assert statuses(report) == dict.fromkeys(CHECKS, PASS)
    assert report.status("capture_every_boundary", "subject") == PASS


def dynamic_run(
    tmp_path: Path, scenario: dict[str, Any] | None = None
) -> tuple[Any, dict[str, str]]:
    """The run of `population_world` (a world that adds and removes dynamic instances) as the checks make it: the run, and the outcome
    that the world recorded for each request, by the tag of the request's `Pending`."""
    import asyncio

    from awere.component_conformance.peer import peers
    from awere.component_conformance.scenario import package_spec
    from awere.launch.local import LocalProcessLauncher
    from awere.localrun.component_pool import PackageResolver
    from awere.localrun.run import run_local

    spec = package_spec(
        COMPONENTS / "population_world",
        scenario or scenario_of("population_world"),
        stub_directory=tmp_path / "stub-instance",
    )
    result = asyncio.run(
        run_local(
            spec,
            PackageResolver(
                None,
                COMPONENTS,
                pool_from_releases(tmp_path / "schemas", SCHEMA_PACKAGES),
            ),
            tmp_path / "run",
            seed=1,
            options=AttemptOptions(
                launcher=LocalProcessLauncher(tmp_path / "attempts", peers=peers())
            ),
        )
    )
    assert result.state == "succeeded"
    records = [
        cast(dict[str, str], e.record)
        for e in result.evidence
        if e.instance == "subject"
    ]
    return result, {r["tag"]: r["outcome"] for r in records}


def test_a_world_that_changes_its_dynamic_instances_passes_every_check(
    tmp_path: Path,
) -> None:
    """The dynamic-instance paths run in the checks, so the checks of the world
    cover its handling of `added`, `removed` and `refused`."""
    report = package("population_world", work=tmp_path)
    assert report.ok, report.format(verbose=True)
    assert statuses(report) == dict.fromkeys(CHECKS, PASS)
    assert set(report.subjects) == {"subject"}


def test_the_checks_answer_add_and_remove_as_the_framework_does(
    tmp_path: Path,
) -> None:
    """By default a group `member` with `max_instances` 3; the
    fourth `add` is `refused` at `max_instances`; each reply, `refused` included, is
    matched to its request through the `tag` of the `Pending`."""
    result, outcomes = dynamic_run(tmp_path)
    assert outcomes == {
        "add-1": "added member-1 m1",
        "add-2": "added member-2 m2",
        "add-3": "added member-3 m3",
        "add-4": "refused add max_instances",
        "remove-first": "removed member-1",
        "remove-unknown": "refused remove unknown_instance",
    }
    records = cast(
        list[dict[str, Any]], result.trajectory.to_json()["dynamic_instances"]
    )
    assert [(r["kind"], r["outcome"], r["requester"]) for r in records] == [
        ("add", "added", "subject"),
        ("add", "added", "subject"),
        ("add", "added", "subject"),
        ("add", "refused", "subject"),
        ("remove", "removed", "subject"),
        ("remove", "refused", "subject"),
    ]
    assert {r["group"] for r in records} == {"member", None}


def test_a_scenario_states_the_group_and_its_max_instances(tmp_path: Path) -> None:
    named = {**scenario_of("population_world"), "dynamic_instances": {"group": "crowd"}}
    _, outcomes = dynamic_run(tmp_path / "named", named)
    # The world asks for `member`, which this run does not declare.
    assert set(outcomes.values()) == {
        "refused add unknown_group",
        "refused remove unknown_instance",
    }
    assert outcomes["remove-first"] == "refused remove unknown_instance"
    one = {
        **scenario_of("population_world"),
        "dynamic_instances": {"group": "member", "max_instances": 4},
    }
    _, outcomes = dynamic_run(tmp_path / "four", one)
    assert outcomes["add-4"] == "added member-4 m4"
    one = {**one, "dynamic_instances": {"max_instances": 1}}
    _, outcomes = dynamic_run(tmp_path / "one", one)
    assert outcomes["add-2"] == "refused add max_instances"
    assert outcomes["remove-first"] == "removed member-1"


@pytest.mark.parametrize(
    ("dynamic_instances", "pointer"),
    [
        ({"group": "1 bad"}, "/dynamic_instances/group"),
        ({"group": 3}, "/dynamic_instances/group"),
        ({"max_instances": 0}, "/dynamic_instances/max_instances"),
        ({"max_instances": None}, "/dynamic_instances/max_instances"),
        ({"max_instances": "2"}, "/dynamic_instances/max_instances"),
        ({"max_instances": True}, "/dynamic_instances/max_instances"),
        ({"size": 2}, "/dynamic_instances"),
        ([], "/dynamic_instances"),
    ],
)
def test_dynamic_instances_the_scenario_states_wrongly_are_refused(
    dynamic_instances: object, pointer: str
) -> None:
    scenario = {
        **scenario_of("population_world"),
        "dynamic_instances": dynamic_instances,
    }
    with pytest.raises(ScenarioFault) as refused:
        check_package(COMPONENTS / "population_world", scenario)
    assert (refused.value.code, refused.value.pointer) == ("scenario_invalid", pointer)


def test_dynamic_instances_are_refused_for_a_component_without_a_request_port() -> None:
    scenario = {
        **scenario_of("good_counter"),
        "version": 1,
        "dynamic_instances": {"max_instances": 2},
    }
    with pytest.raises(ScenarioFault) as refused:
        check_package(COMPONENTS / "good_counter", scenario)
    assert refused.value.pointer == "/dynamic_instances"
    assert "no dynamic-instance request port" in refused.value.why


def test_the_dynamic_instances_example_of_the_docs_is_read_by_the_implementation(
    tmp_path: Path,
) -> None:
    """`dynamic-instances.md` shows a scenario with `dynamic_instances`; it must be one that the suite
    reads."""
    from awere.component_conformance.scenario import package_spec

    fixture = Path(__file__).parents[2] / "docs/_snippets/guides/dynamic-instances.json"
    example = json.loads(fixture.read_text(encoding="utf-8"))
    assert example["version"] == 1 and "dynamic_instances" in example
    spec = package_spec(
        COMPONENTS / "population_world",
        example,
        stub_directory=tmp_path / "stub-instance",
    )
    (group,) = cast(list[dict[str, Any]], spec["dynamic_instances"])
    assert (group["id"], group["max_instances"]) == ("agents", 2)


def test_population_is_an_unknown_member_of_the_current_scenario() -> None:
    scenario = {
        **scenario_of("population_world"),
        "population": {"template": "agents", "capacity": 2},
    }
    with pytest.raises(ScenarioFault, match="population") as raised:
        check_package(COMPONENTS / "population_world", scenario)
    assert raised.value.code == "scenario_invalid"


@pytest.mark.parametrize(
    ("receivers", "pointer"),
    [
        ("alice", "/receivers"),
        ([1], "/receivers/0"),
        (["1 bad"], "/receivers/0"),
        (["subject"], "/receivers/0"),
        (["requester"], "/receivers/0"),
        (["alice", "alice"], "/receivers/1"),
    ],
)
def test_bad_receivers_are_refused_with_their_pointer(
    receivers: object, pointer: str
) -> None:
    scenario = {**scenario_of("good_counter"), "receivers": receivers}
    with pytest.raises(ScenarioFault) as refused:
        check_package(COMPONENTS / "good_counter", scenario)
    assert refused.value.pointer == pointer


def test_a_receiver_is_a_stub_connected_from_every_plain_output_port(
    tmp_path: Path,
) -> None:
    from awere.component_conformance.scenario import package_spec

    scenario = {**scenario_of("good_counter"), "receivers": ["alice"]}
    spec = package_spec(
        COMPONENTS / "good_counter",
        scenario,
        tmp_path / "requester",
        stub_directory=tmp_path / "stub",
    )
    instances = cast(dict[str, Any], spec["instances"])
    assert instances["alice"]["component"] == "stub-instance"
    connections = cast(list[dict[str, str]], spec["connections"])
    assert connections
    assert all(
        c["from"].startswith("subject.") and c["to"].startswith("alice.")
        for c in connections
    )
    manifest = json.loads((tmp_path / "stub" / "manifest.json").read_text())
    assert {p["direction"] for p in manifest["ports"]} == {"in"}


def test_the_requests_are_proper_requests_and_the_replies_are_recorded(
    tmp_path: Path,
) -> None:
    import asyncio

    from awere.component_conformance.peer import peers
    from awere.component_conformance.scenario import package_spec
    from awere.launch.local import LocalProcessLauncher
    from awere.localrun.component_pool import PackageResolver
    from awere.localrun.run import run_local

    package_dir = COMPONENTS / "echo_server"
    spec = package_spec(package_dir, scenario_of("echo_server"), tmp_path / "requester")
    result = asyncio.run(
        run_local(
            spec,
            PackageResolver(
                None,
                COMPONENTS,
                pool_from_releases(tmp_path / "schemas", SCHEMA_PACKAGES),
            ),
            tmp_path / "run",
            seed=1,
            options=AttemptOptions(
                launcher=LocalProcessLauncher(tmp_path / "attempts", peers=peers())
            ),
        )
    )
    assert result.state == "succeeded"
    outputs = cast(list[dict[str, Any]], result.trajectory.to_json()["outputs"])
    asked = [o for o in outputs if o["sender"] == "requester"]
    assert [(o["port"], o["value"]) for o in asked] == [
        ("ask", {"q": 1}),
        ("ask", {"q": 2}),
        ("ask", {"q": 3}),
    ]
    assert all(o["request_id"] is not None for o in asked)
    assert [o["position"][0] for o in asked] == [0, 10**9, 10**9]
    replies = [o for o in outputs if o["sender"] == "subject"]
    assert [o["value"] for o in replies] == [{"a": 2}, {"a": 4}, {"a": 6}]
    # Each reply answers the input that delivered a request, and reaches the requester.
    delivered = {d for o in asked for d in o["deliveries"]}
    assert {o["reply_to"] for o in replies} == delivered
    assert all(o["deliveries"] for o in replies)


def object_scenario() -> dict[str, Any]:
    return scenario_of("echo_object")


def object_bytes() -> bytes:
    """The bytes of the one object of the `echo_object` scenario."""
    from awere.package.objects import object_file, read_object

    reference = object_scenario()["requests"][0]["value"]["image"]
    return read_object(COMPONENTS / "echo_object", object_file(reference["digest"]))


def test_a_replier_that_requires_an_object_passes_as_a_package(tmp_path: Path) -> None:
    import asyncio

    from awere.component_conformance.peer import peers
    from awere.component_conformance.scenario import package_spec
    from awere.launch.local import LocalProcessLauncher
    from awere.localrun.component_pool import PackageResolver
    from awere.localrun.run import run_local

    report = package("echo_object", work=tmp_path / "work")
    assert report.ok, report.format(verbose=True)
    assert statuses(report) == dict.fromkeys(CHECKS, PASS)
    package_dir = COMPONENTS / "echo_object"
    spec = package_spec(package_dir, object_scenario(), tmp_path / "requester")
    result = asyncio.run(
        run_local(
            spec,
            PackageResolver(
                None,
                COMPONENTS,
                pool_from_releases(tmp_path / "schemas", SCHEMA_PACKAGES),
            ),
            tmp_path / "run",
            seed=1,
            options=AttemptOptions(
                launcher=LocalProcessLauncher(tmp_path / "attempts", peers=peers())
            ),
        )
    )
    assert result.state == "succeeded"
    outputs = cast(list[dict[str, Any]], result.trajectory.to_json()["outputs"])
    replies = [o["value"] for o in outputs if o["sender"] == "subject"]
    assert replies == [{"caption": "one", "size": len(object_bytes())}]


def test_the_requester_package_holds_the_bytes_it_sends(tmp_path: Path) -> None:
    import base64
    import shutil

    from awere.component_conformance.scenario import package_spec
    from awere.package.inspection import package_digest
    from tests.support.packing import bundle_files

    package_dir = tmp_path / "echo_object"
    shutil.copytree(COMPONENTS / "echo_object", package_dir)
    data = object_bytes()
    package_spec(package_dir, object_scenario(), tmp_path / "one")
    files = bundle_files(tmp_path / "one")
    assert sorted(files) == ["host", "requester.json"]
    assert files["host"][0] and not files["requester.json"][0]
    requests = json.loads(files["requester.json"][1])["requests"]
    assert requests[0]["objects"][0]["data"] == base64.b64encode(data).decode()
    # Other bytes with their own reference give another requester package.
    other = data + b"!"
    from awere.base.digest import sha256_text
    from awere.base.tar import Entry, TarReader, write_tar
    from awere.package.objects import object_file

    objects = package_dir / "conformance-objects.tar"
    with objects.open("rb") as stream, TarReader(stream, compressed=False) as reader:
        members = {m.path: reader.read(m) for m in reader.members}
    members[object_file(sha256_text(other))] = other
    objects.chmod(0o644)
    objects.unlink()
    with objects.open("xb") as stream:
        write_tar(stream, [Entry(name, False, d) for name, d in members.items()])
    scenario = json.loads(json.dumps(object_scenario()))
    ref = scenario["requests"][0]["value"]["image"]
    ref.update(digest=sha256_text(other), size=len(other))
    package_spec(package_dir, scenario, tmp_path / "two")
    assert package_digest(tmp_path / "one") != package_digest(tmp_path / "two")


def test_a_request_that_is_never_answered_fails_the_run_check() -> None:
    report = package("silent_server")
    assert not report.ok
    assert statuses(report)["run"] == FAIL
    (failure,) = report.failed
    assert "3 request(s)" in failure.message and "ask at 1 s" in failure.message
    assert "not answered" in failure.message


def test_a_reply_that_breaks_the_schema_of_its_port_fails() -> None:
    report = package("bad_reply_server")
    assert not report.ok
    assert statuses(report)["obligations"] == FAIL
    assert "output on 'answer'" in report.of("obligations")[0].message


def test_the_requester_is_served_in_process_and_its_host_file_is_fixed(
    tmp_path: Path,
) -> None:
    """The requester's package holds no SDK code and no interpreter path: its `host` is a
    fixed file that nothing executes, and the suite's own host program serves it as a task
    of this process (launcher `peer`), whatever the subject's host is."""
    from awere.component_conformance.requester import PEER_HOST, launcher

    assert launcher() == PEER_HOST
    assert b"awere_sdk" not in PEER_HOST and b"python" not in PEER_HOST
    report = package(
        "echo_server", checks=["declarations", "run"], work=tmp_path / "work"
    )
    assert report.ok, report.format(verbose=True)


def requester_host_file() -> bytes:
    from awere.component_conformance.requester import PEER_HOST

    return PEER_HOST


def test_the_stub_instance_is_served_in_process_too(tmp_path: Path) -> None:
    """The stub instance of a dynamic group is a peer as well, and only a component with a
    dynamic-instance request port gets a group."""
    from awere.component_conformance.scenario import package_spec
    from awere.component_conformance.stub_instance import launcher

    assert launcher() == requester_host_file()
    with_port = package_spec(
        COMPONENTS / "population_world",
        scenario_of("population_world"),
        stub_directory=tmp_path / "stub-instance",
    )
    assert with_port["dynamic_instances"] == [
        {
            "id": "member",
            "component": "stub-instance",
            "connections": [],
            "managers": ["subject"],
            "max_instances": 3,
            "launch": {"launcher": "peer"},
            "isolation": "debug",
        }
    ]
    assert (tmp_path / "stub-instance" / "manifest.json").is_file()
    without = package_spec(COMPONENTS / "good_counter", scenario_of("good_counter"))
    assert "dynamic_instances" not in without


def test_the_requests_of_a_scenario_are_checked_before_the_run() -> None:
    echo = COMPONENTS / "echo_server"
    base = scenario_of("echo_server")
    request = {"at": "0", "port": "ask", "value": {"q": 1}}

    def refused(match: str, **scenario: Any) -> None:
        with pytest.raises(ValueError, match=match):
            check_package(echo, base | scenario)

    refused(
        "version 2 of awere.conformance-scenario; this release reads version 1",
        version=2,
    )
    refused("not a list of objects", requests="no")
    refused("members at, port and value", requests=[{"at": "0", "port": "ask"}])
    refused("not a request input port", requests=[request | {"port": "answer"}])
    refused("not a request input port", requests=[request | {"port": "nowhere"}])
    refused("written as text", requests=[request | {"at": 1}])
    refused("not a nonnegative rational", requests=[request | {"at": "-1"}])
    refused("whole number of nanoseconds", requests=[request | {"at": "1/3"}])
    refused(
        "targets a request port",
        injections=[request],
        requests=[],
    )


def test_a_request_at_or_after_the_end_of_the_scenario_is_refused() -> None:
    echo = COMPONENTS / "echo_server"
    base = scenario_of("echo_server")
    for at, end in (("3", "3"), ("5", "3"), ("20", "10")):
        scenario = base | {
            "end": end,
            "requests": [{"at": at, "port": "ask", "value": {"q": 1}}],
        }
        with pytest.raises(ValueError, match="would never be sent.*at or after") as e:
            check_package(echo, scenario)
        assert "set `at` before `end`" in str(e.value)
    # Silent servers are refused the same way: no run is needed to see it.
    silent = COMPONENTS / "silent_server"
    scenario = scenario_of("silent_server") | {
        "requests": [{"at": "3", "port": "ask", "value": {"q": 1}}]
    }
    with pytest.raises(ValueError, match="would never be sent"):
        check_package(silent, scenario)
    last = base | {"requests": [{"at": "27/10", "port": "ask", "value": {"q": 1}}]}
    assert check_package(echo, last).ok


def test_a_request_the_run_ended_before_sending_fails_the_run_check(
    tmp_path: Path,
) -> None:
    import shutil

    from tests.support.packing import bundle_files, change_bundle

    package_dir = tmp_path / "ender"
    shutil.copytree(COMPONENTS / "echo_server", package_dir)
    module = bundle_files(package_dir)["conf_echo.py"][1].decode()
    change_bundle(
        package_dir,
        {
            "conf_echo.py": module.replace(
                'after="1/5")', 'after="1/5")\n        ctx.end("done", after=1)'
            )
        },
    )
    first = scenario_of("echo_server")["requests"][0]
    scenario = scenario_of("echo_server") | {
        "run_ending": True,
        "requests": [first, {"at": "2", "port": "ask", "value": {"q": 2}}],
    }
    report = check_package(package_dir, scenario, checks=["run"], work=tmp_path / "w")
    assert not report.ok
    (failure,) = report.failed
    assert "1 of the scenario's 2 request(s) were never sent" in failure.message


# Components with one fault ---------------------------------------------------------------

BROKEN = {
    "early_output": {"lookahead": FAIL, "run": FAIL, "bound_invariance": SKIP},
    "lossy_snapshot": {"snapshot_round_trip": FAIL},
    "not_capturable": {
        "capture_every_boundary": FAIL,
        "non_causal_handles": FAIL,
        "snapshot_round_trip": SKIP,
    },
    "refuses_restore": {"snapshot_round_trip": FAIL},
    # Its snapshot() changes what it emits later: a capture with a side effect.
    "impure_snapshot": {
        "capture_every_boundary": FAIL,
        "non_causal_handles": SKIP,
        "snapshot_round_trip": SKIP,
    },
    "host_dependent": {
        "bound_invariance": FAIL,
        "policy_invariance": FAIL,
        "determinism": FAIL,
        "non_causal_handles": FAIL,
        "capture_every_boundary": SKIP,
        "snapshot_round_trip": SKIP,
    },
    "handle_dependent": {"non_causal_handles": FAIL},
    # One list reached from two places of the state: the SDK refuses the capture.
    "aliased_state": {
        "capture_every_boundary": FAIL,
        "non_causal_handles": FAIL,
        "snapshot_round_trip": SKIP,
    },
}


@pytest.mark.parametrize("name", sorted(BROKEN))
def test_a_broken_component_fails_the_check_that_its_fault_breaks(name: str) -> None:
    report = package(name)
    assert not report.ok
    status = statuses(report)
    expected = BROKEN[name]
    assert {c: s for c, s in status.items() if c in expected} == expected, (
        report.format(verbose=True)
    )
    # Nothing else fails: a fault is put at the check that it belongs to.
    assert {c for c, s in status.items() if s == FAIL} == {
        c for c, s in expected.items() if s == FAIL
    }, report.format(verbose=True)


def test_a_capture_that_changes_later_behaviour_fails_capture_every_boundary() -> None:
    """A component's capture must have no side effects, and
    the capture at every boundary detects one. Without captures the component
    reproduces its journal, so determinism passes."""
    report = package("impure_snapshot")
    status = statuses(report)
    assert status["determinism"] == PASS, report.format(verbose=True)
    (failure,) = report.failed
    assert failure.check == "capture_every_boundary"
    assert "capturing changed the component's later results" in failure.message
    assert "without captures the journal is reproduced" in failure.message
    assert "grade: none (conformance failed)" in report.format().splitlines()


def test_a_shared_reference_in_the_state_is_reported_by_the_snapshot_round_trip() -> (
    None
):
    # With only the round trip asked for, the failed first capture is its failure.
    report = package("aliased_state", checks=["snapshot_round_trip"])
    assert statuses(report)["snapshot_round_trip"] == FAIL, report.format(verbose=True)
    message = report.of("snapshot_round_trip")[0].message
    assert "first capture failed" in message
    assert "one list from two places" in message
    assert "state field 'seen'" in message and "state field 'also' at /again" in message


def test_the_messages_say_what_differs() -> None:
    report = package("lossy_snapshot", checks=["snapshot_round_trip"])
    (failure,) = report.failed
    assert "restored after call" in failure.message
    assert "{'n': 2}" in failure.message and "{'n': 3}" in failure.message
    report = package("host_dependent", checks=["bound_invariance"])
    assert "first difference is in outputs of subject" in report.failed[0].message


def test_declarations_that_differ_from_the_manifest_fail(tmp_path: Path) -> None:
    import shlex
    import shutil

    from tests.support.packing import change_bundle

    for lie, field in (("lookahead", "lookahead"), ("snapshot", "snapshot")):
        # The package's own host program is the liar: each package declares its host.
        liar = tmp_path / f"liar-{lie}"
        shutil.copytree(COMPONENTS / "good_counter", liar)
        command = shlex.join([sys.executable, "-B", str(LIAR), lie])
        change_bundle(
            liar, {"awere-host": (True, f'#!/bin/sh\nexec {command} "$@"\n'.encode())}
        )
        report = check_package(
            liar,
            checks=["declarations"],
            work=tmp_path / lie,
        )
        (failure,) = report.of("declarations")
        assert failure.status == FAIL
        assert f"differs in {field}" in failure.message
        assert not report.ok


def test_components_that_declare_less_are_checked_for_less() -> None:
    report = package("stateless")
    assert report.ok, report.format(verbose=True)
    status = statuses(report)
    # Even a stateless SDK class has the SDK's derived snapshot capability.
    assert status["capture_every_boundary"] == PASS
    assert status["snapshot_round_trip"] == PASS
    assert status["determinism"] == PASS
    report = package("not_deterministic")
    assert report.ok, report.format(verbose=True)
    status = statuses(report)
    assert status["determinism"] == SKIP
    # A component with snapshots is checked for them whether or not it is deterministic.
    assert status["snapshot_round_trip"] == PASS
    assert status["non_causal_handles"] == PASS
    assert status["bound_invariance"] == status["policy_invariance"] == SKIP


def test_the_snapshot_round_trip_of_an_not_deterministic_component_is_checked() -> None:
    report = package("not_deterministic_lossy")
    assert not report.ok
    status = statuses(report)
    assert status["snapshot_round_trip"] == FAIL, report.format(verbose=True)
    assert status["determinism"] == SKIP
    (failure,) = report.failed
    assert "second capture" in failure.message and "author" in failure.message


def test_a_snapshot_that_holds_a_non_causal_handle_fails_the_handles_check() -> None:
    report = package("not_deterministic_handle")
    status = statuses(report)
    assert status["non_causal_handles"] == FAIL, report.format(verbose=True)
    assert status["snapshot_round_trip"] == PASS
    (failure,) = report.failed
    assert "non-causal handle '/conformance/workspace'" in failure.message


def test_a_handle_inside_a_compressed_group_entry_fails_the_handles_check() -> None:
    """The check reads binary entries in a stream and looks inside the
    Python SDK's gzip groups, where small payloads are packed."""
    report = package("grouped_handle", checks=["non_causal_handles"])
    status = statuses(report)
    assert status["non_causal_handles"] == FAIL, report.format(verbose=True)
    (failure,) = report.failed
    assert "non-causal handle '/conformance/workspace'" in failure.message
    assert "'blobs/" in failure.message


def test_a_failed_capture_fails_the_handles_check_it_cuts_short() -> None:
    # The capture fails after the third input: the later calls were never compared with
    # other handles, so a run of this check alone must not pass.
    report = package("not_capturable", checks=["non_causal_handles"])
    assert statuses(report)["non_causal_handles"] == FAIL, report.format(verbose=True)
    (failure,) = report.failed
    assert "a capture failed" in failure.message


def test_a_capture_that_cannot_be_read_fails_the_handles_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere.component_conformance import harness as _harness

    def unreadable(*_args: object) -> bytes:
        raise OSError("the object is gone")

    # The entries of `good_counter` are JSON: their content is read through this.
    monkeypatch.setattr(_harness, "canonical_bytes", unreadable)
    report = package("good_counter", checks=["non_causal_handles"])
    assert statuses(report)["non_causal_handles"] == FAIL, report.format(verbose=True)
    (failure,) = report.failed
    assert "cannot be read" in failure.message


def test_a_component_that_is_not_deterministic_is_told_so_before_the_restore() -> None:
    scenario = json.loads(
        (COMPONENTS / "not_deterministic_random" / "conformance.json").read_text()
    )
    assert scenario["deterministic"] is True
    report = package("not_deterministic_random")
    assert statuses(report)["snapshot_round_trip"] == FAIL, report.format(verbose=True)
    # The scenario's claim also runs the determinism check, which the
    # random outputs fail too.
    assert {r.check for r in report.failed} == {"snapshot_round_trip", "determinism"}
    (failure,) = report.of("snapshot_round_trip")
    assert "deterministic" in failure.message
    assert "did not reproduce" in failure.message
    assert "restored after call" not in failure.message
    assert "option" not in failure.message
    # Without the claim, the same component passes: its snapshot is faithful.
    assert package(
        "not_deterministic_random", scenario=scenario | {"deterministic": False}
    ).ok


def test_deterministic_asks_an_not_deterministic_component_for_the_same_outputs() -> (
    None
):
    # The snapshot is empty before and after the restore, so the captures agree.
    assert package("not_deterministic_forgetful").ok
    scenario = json.loads(
        (COMPONENTS / "not_deterministic_forgetful" / "conformance.json").read_text()
    )
    scenario["deterministic"] = True
    report = package("not_deterministic_forgetful", scenario=scenario)
    assert statuses(report)["snapshot_round_trip"] == FAIL, report.format(verbose=True)
    (failure,) = report.failed
    assert "restored after call" in failure.message
    assert "gave another outputs" in failure.message


def test_only_the_current_scenario_format_is_read() -> None:
    from awere.package.scenario import check_head

    scenario = scenario_of("not_deterministic_forgetful")
    assert scenario["version"] == 1
    check_head(scenario)
    for version in (0, 2, 4, True, "1"):
        with pytest.raises(
            ScenarioFault, match="this release reads version 1"
        ) as raised:
            package(
                "not_deterministic_forgetful", scenario=scenario | {"version": version}
            )
        assert raised.value.code == "version_unsupported"
        assert raised.value.pointer == "/version"
        assert raised.value.fix == (
            "write awere.conformance-scenario version 1 as described in S2 2.13"
        )
    with pytest.raises(ScenarioFault, match="not true or false") as raised:
        package(
            "not_deterministic_forgetful", scenario=scenario | {"deterministic": "yes"}
        )
    assert raised.value.pointer == "/deterministic"


def test_an_unknown_instance_or_check_is_refused() -> None:
    spec = turn_based_spec()
    report = check_run(spec, ROOT, subjects=["nobody"], checks=["declarations"])
    assert not report.ok and "nobody" in report.failed[0].message
    assert report.to_json()["grades"] == {
        "nobody": {
            "name": "none",
            "untested": [],
            "summary": "none (conformance failed)",
            "next_step": "for 1 Recorded: fix the failed checks",
            "next_step_code": "fix_failed_checks",
        }
    }
    with pytest.raises(ValueError, match="unknown checks"):
        check_run(spec, ROOT, checks=["telepathy"])


def test_an_invalid_schema_document_is_told_from_a_missing_one(tmp_path: Path) -> None:
    """A schema package with an invalid document is refused before the check runs;
    without the package, the run's planning reports the schemas as unresolved."""
    import shutil

    schemas = tmp_path / "schemas"
    shutil.copytree(SCHEMA_PACKAGES[0], schemas)
    document = schemas / "schemas/conf.number/1.0.json"
    broken = json.loads(document.read_text())
    broken["types"]["Bad"] = {"type": "enum", "values": [""]}
    document.write_text(json.dumps(broken))
    with pytest.raises(ScenarioFault) as refused:
        check_package(COMPONENTS / "good_counter", schemas=[schemas])
    assert refused.value.code == "schema_invalid"
    assert "/types/Bad/values" in refused.value.why
    report = check_package(COMPONENTS / "good_counter", schemas=[])
    (failure,) = report.failed
    assert failure.check == "run"
    assert "schema_unresolved" in failure.message and "conf.number" in failure.message
    assert "schema_invalid" not in failure.message


def test_a_spec_that_cannot_be_planned_fails_the_run() -> None:
    spec = turn_based_spec()
    spec["connections"] = [{"from": "world.nothing", "to": "agent.observation"}]
    report = check_run(spec, ROOT, checks=["declarations"])
    assert not report.ok and report.failed[0].check == "run"


# The signature ---------------------------------------------------------------------------


def test_the_signature_puts_a_difference_at_the_component_that_made_it() -> None:
    def output(sender: str, t: int, value: int) -> dict[str, Any]:
        return {"sender": sender, "position": [t, 1], "port": "out", "value": value}

    def sig(outputs: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "outputs": outputs,
            "batches": [],
            "drops": [],
            "ends": [],
            "dynamic_instances": [],
            "end": None,
        }

    left = sig([output("a", 1, 1), output("b", 2, 2), output("a", 3, 3)])
    assert first_difference(left, left) is None
    changed = sig([output("a", 1, 1), output("b", 2, 9), output("a", 3, 7)])
    difference = first_difference(left, changed)
    assert difference is not None and difference[:2] == ("outputs", "b")
    shorter = sig([output("a", 1, 1), output("b", 2, 2)])
    difference = first_difference(left, shorter)
    assert difference is not None and difference[1] == "a"


def test_the_signature_leaves_out_completion_timers(tmp_path: Path) -> None:
    import asyncio

    from awere.localrun.run import run_local

    results = [
        asyncio.run(run_local(turn_based_spec(), resolver(), tmp_path / str(i), seed=3))
        for i in range(2)
    ]
    first, second = (signature(r.trajectory) for r in results)
    assert first == second and first["outputs"]
    assert all("timers" not in batch for batch in first["batches"])


# Command line ----------------------------------------------------------------------------


def run_cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "awere",
            "component",
            "check",
            *arguments,
            *(a for package in SCHEMA_PACKAGES for a in ("--schemas", str(package))),
        ],  # fmt: skip
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )


def test_the_command_line_checks_a_package() -> None:
    good = run_cli(str(COMPONENTS / "good_counter"), "--json")
    assert good.returncode == 0, good.stdout + good.stderr
    assert json.loads(good.stdout)["ok"] is True
    bad = run_cli(
        str(COMPONENTS / "lossy_snapshot"),
        "--check",
        "snapshot_round_trip",
    )
    assert bad.returncode == 1 and "NOT CONFORMANT" in bad.stdout
    listing = run_cli("--list")
    assert listing.returncode == 0
    assert {line.split("\t")[0] for line in listing.stdout.splitlines()} == set(CHECKS)


def test_a_scenario_fault_of_a_package_gets_its_own_fix(tmp_path: Path) -> None:
    """A fault of the scenario's files gets a fix about the
    scenario, not the generic hint about the package's files."""
    import shutil

    package_dir = tmp_path / "counter"
    shutil.copytree(COMPONENTS / "good_counter", package_dir)
    (package_dir / "conformance-objects.tar").write_bytes(b"not a tar")
    junk = run_cli(str(package_dir), "--check", "declarations")
    assert junk.returncode == 2, junk.stdout + junk.stderr
    assert "fix: conformance-objects.tar holds the bytes of the scenario's request" in (
        junk.stderr
    )
    assert "pack it: `awere component pack" not in junk.stderr
    # The objects without their scenario, through a scenario file that names the package.
    (package_dir / "conformance.json").rename(tmp_path / "kept.json")
    scenario = json.loads((tmp_path / "kept.json").read_text()) | {"package": "counter"}
    (tmp_path / "scenario.json").write_text(json.dumps(scenario))
    orphan = run_cli(str(tmp_path / "scenario.json"))
    assert orphan.returncode == 2, orphan.stdout + orphan.stderr
    assert "scenario_package_invalid" in orphan.stderr
    assert "fix: put the scenario back as conformance.json, or remove" in orphan.stderr
    # A stray file: remove it (not "point `package` at ...").
    (package_dir / "conformance-objects.tar").unlink()
    (package_dir / "notes.txt").write_text("x")
    stray = run_cli(str(tmp_path / "scenario.json"))
    assert "fix: remove the files that the message names" in stray.stderr, stray.stderr


def test_the_packages_carry_no_schemas_and_the_schema_package_has_them() -> None:
    """A component package carries no schemas: the schemas its
    manifest names come from the conformance components' schema package."""
    from awere.localrun.component_pool import schema_content
    from awere.release.reader import checks_for_schemas as check_schemas

    assert schema_content(COMPONENTS / "echo_server") is None
    manifest = json.loads((COMPONENTS / "echo_server" / "manifest.json").read_text())
    named = {
        (r["id"], r["version"])
        for r in [manifest["config_schema"], *(p["schema"] for p in manifest["ports"])]
    }
    assert named == {
        ("conf.config", "1.0"),
        ("conf.ask", "1.0"),
        ("conf.answer", "1.0"),
    }
    checked = check_schemas(SCHEMA_PACKAGES[0])
    assert checked.ok
    assert named <= {(s.id, str(s.version)) for s in checked.schemas()}
    assert ROOT.is_dir() and SCHEMAS


def test_the_report_states_whether_the_run_was_checked_as_deterministic() -> None:
    plain = package("not_deterministic_forgetful")
    assert plain.to_json()["deterministic"] is False
    assert "not checked as deterministic" in plain.format()
    scenario = scenario_of("not_deterministic_forgetful")
    said = package(
        "not_deterministic_forgetful", scenario=scenario | {"deterministic": True}
    )
    assert said.to_json()["deterministic"] is True
    assert "(checked as deterministic)" in said.format()
    # A run spec given directly is never declared deterministic.
    assert (
        check_run(turn_based_spec(), ROOT, checks=["declarations"]).deterministic
        is False
    )


def test_component_check_takes_deterministic_from_the_scenario_only(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import shutil

    from awere.cli import main

    # This component forgets its state when it is restored: asking for the same
    # outputs fails it, which shows that the declaration took effect.
    target = tmp_path / "forgetful"
    shutil.copytree(COMPONENTS / "not_deterministic_forgetful", target)
    scenario = target / "conformance.json"
    declared = json.loads(scenario.read_text())
    for flag, expected in ((False, False), (True, True)):
        scenario.write_text(json.dumps(declared | {"deterministic": flag}))
        capsys.readouterr()
        status = main(
            ["component", "check", str(target), "--schemas", str(SCHEMA_PACKAGES[0]),
             "--json"]
        )  # fmt: skip
        document = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert status == (1 if expected else 0), document
        assert document["report"]["deterministic"] is expected
    # Determinism is declared by the scenario; the retired option is a usage error.
    assert main(["component", "check", str(target), "--deterministic"]) == 64
    assert "unrecognized arguments" in capsys.readouterr().err
    done = run_cli(str(target), "--deterministic")
    assert done.returncode == 64 and "unrecognized arguments" in done.stderr


def test_directory_only_handle_fails_the_handles_check() -> None:
    report = package("directory_handle", checks=["non_causal_handles"])
    (failure,) = report.failed
    assert failure.check == "non_causal_handles"
    assert "non-causal handle '/conformance/workspace'" in failure.message
    assert "directory 'workspace'" in failure.message

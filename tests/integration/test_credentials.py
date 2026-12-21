"""Invocation credentials across run, rerun, restore, derive and exports."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from awere import runs as runs
from awere.component_conformance import check_package
from tests.integration.test_cli import call, new_experiment, refusal_code, run_ids
from tests.support.packing import derived_manifest, pack_sdk, write_package
from tests.support.releases import pool_from_releases, write_release
from tests.support.schema_packages import schema

DEFAULT = "default-plaintext-canary-f927c60a"
OVERRIDE = "override-plaintext-canary-8b52d91e"
VARIABLE = "AWERE_CREDENTIAL_LAB_API_V2"
IDENTIFIER = "lab-api-v2"


def credential_spec(root: Path, *, fail: bool = False) -> Path:
    package = root / "component"
    package.mkdir(parents=True)
    (package / "component.py").write_text("""import sys
from dataclasses import dataclass

import awere_sdk as sdk


@dataclass
class State:
    count: int
    fail: bool


class C(sdk.Component[sdk.JsonValue, State]):
    config_schema = sdk.alias("test.config", "1.0", sdk.JsonValue)
    deterministic = True

    access = sdk.Credential(use="insecure_plaintext", scope="external-resource")
    tick = sdk.Timer()

    def initialize(self, ctx, config):
        ctx.insecure_credential(self.access)
        ctx.set_timer(self.tick, after=1)
        return State(count=0, fail=config["fail"])

    @tick.handler
    def on_tick(self, ctx, event):
        if self.state.fail:
            value = ctx.insecure_credential(self.access)
            print("login failed: " + value, file=sys.stderr)
            raise RuntimeError("login failed: " + value)
        self.state.count += 1
        ctx.set_timer(self.tick, after=1)
""")
    write_package(package, derived_manifest(package, "component:C"))
    schema = {
        "format": "awere.schema",
        "format_version": 1,
        "id": "test.config",
        "version": "1.0",
        "root": {"type": "Config"},
        "types": {"Config": {"type": "any"}},
    }
    write_release(root / "test-schemas", "test", [schema])
    document: dict[str, Any] = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"c": {"path": "component"}},
        "credential_identities": {
            IDENTIFIER: {
                "use": "insecure_plaintext",
                "scope": "external-resource",
                "account": "test-account",
            }
        },
        "instances": {
            "worker": {
                "component": "c",
                "config": {"fail": fail},
                "launch": {"launcher": "local"},
                "credentials": {"access": IDENTIFIER},
                "allow_insecure_credentials": True,
            }
        },
        "options": {
            "isolation": "debug",
            "end": {"logical_end": "3"},
            "checkpoints": ["1/2"],
            "failure_preset": "strict",
        },
    }
    path = root / "run-spec.json"
    path.write_text(json.dumps(document))
    return path


def assert_no_values(root: Path, output: str = "") -> None:
    needles = [DEFAULT.encode(), OVERRIDE.encode()]
    assert all(needle not in output.encode() for needle in needles)
    for path in root.rglob("*"):
        assert all(needle not in str(path).encode() for needle in needles)
        if path.is_file():
            raw = path.read_bytes()
            assert all(needle not in raw for needle in needles), path
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as exported:
                    for name in exported.namelist():
                        assert all(
                            needle not in exported.read(name) for needle in needles
                        ), name


def test_every_starting_command_resolves_values_again_and_accepts_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = credential_spec(tmp_path)
    experiment = new_experiment(tmp_path / "experiment", tmp_path / "test-schemas")
    monkeypatch.setenv(VARIABLE, DEFAULT)
    missing = call("run", spec, "-e", experiment, "--json")
    assert refusal_code(missing) == "credential_unavailable"
    assert run_ids(experiment) == []
    assert f"--credential {IDENTIFIER}=ENV" in missing.out
    first = call(
        "run",
        spec,
        "-e",
        experiment,
        "--credential",
        f"{IDENTIFIER}={VARIABLE}",
        "--json",
    )
    assert first.status == 0, first.err or first.out
    (run_id,) = run_ids(experiment)
    directory = experiment / ".awere" / "runs" / run_id
    summary = runs.inspect(directory)
    assert "insecure_plaintext" in summary.tags
    checkpoint = summary.checkpoints[0].name
    override_variable = "OVERRIDE_TEST_CREDENTIAL"
    monkeypatch.setenv(override_variable, OVERRIDE)
    commands = [
        ("rerun", run_id),
        ("restore", run_id, checkpoint),
        ("derive", run_id, checkpoint),
    ]
    output = missing.out + missing.err + first.out + first.err
    for argv in commands:
        refused = call(*argv, "-e", experiment, "--json")
        assert refusal_code(refused) == "credential_unavailable", (
            refused.out + refused.err
        )
        assert f"--credential {IDENTIFIER}=ENV" in refused.out
        if argv[0] == "restore":
            from awere.attempt.store import RunStore

            with RunStore(directory / "store", read_only=True) as store:
                assert not store.run()[1].get("refused_restores")
                assert store.run()[1]["credential_recipients"] == [
                    {
                        "instance": "worker",
                        "need": "access",
                        "credential_id": IDENTIFIER,
                    }
                ]
        continued = call(
            *argv,
            "-e",
            experiment,
            "--credential",
            f"{IDENTIFIER}={override_variable}",
            "--json",
        )
        assert continued.status == 0, continued.err or continued.out
        output += refused.out + refused.err + continued.out + continued.err
    overridden = call(
        "run",
        spec,
        "-e",
        experiment,
        "--credential",
        f"{IDENTIFIER}={override_variable}",
        "--json",
    )
    assert overridden.status == 0, overridden.err or overridden.out
    output += overridden.out + overridden.err
    for identifier in run_ids(experiment):
        exported = call(
            "export",
            "run",
            identifier,
            "-e",
            experiment,
            "--out",
            tmp_path / f"{identifier}.awere-run",
            "--json",
        )
        assert exported.status == 0, exported.err or exported.out
        output += exported.out + exported.err
        assert (
            "insecure_plaintext"
            in runs.inspect(experiment / ".awere" / "runs" / identifier).tags
        )
    assert_no_values(experiment, output)
    assert_no_values(tmp_path)


def test_failure_diagnostics_and_export_never_hold_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = credential_spec(tmp_path, fail=True)
    experiment = new_experiment(tmp_path / "experiment", tmp_path / "test-schemas")
    monkeypatch.setenv(VARIABLE, DEFAULT)
    failed = call(
        "run",
        spec,
        "-e",
        experiment,
        "--credential",
        f"{IDENTIFIER}={VARIABLE}",
        "--json",
    )
    assert failed.status == 1, failed.err or failed.out
    (identifier,) = run_ids(experiment)
    exported = call(
        "export",
        "run",
        identifier,
        "-e",
        experiment,
        "--out",
        tmp_path / "failed.awere-run",
        "--allow-unencrypted",
        "--json",
    )
    assert exported.status == 0, exported.err or exported.out
    assert_no_values(tmp_path, failed.out + failed.err + exported.out + exported.err)


def test_plaintext_credential_requires_explicit_instance_allowance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = credential_spec(tmp_path)
    document = json.loads(spec.read_text())
    del document["instances"]["worker"]["allow_insecure_credentials"]
    spec.write_text(json.dumps(document))
    experiment = new_experiment(tmp_path / "experiment", tmp_path / "test-schemas")
    monkeypatch.setenv(VARIABLE, DEFAULT)
    refused = call("run", spec, "-e", experiment, "--json")
    assert refusal_code(refused) == "credential_plaintext_not_allowed"
    assert run_ids(experiment) == []
    document["instances"]["worker"]["allow_insecure_credentials"] = True
    spec.write_text(json.dumps(document))
    allowed = call(
        "run",
        spec,
        "-e",
        experiment,
        "--credential",
        f"{IDENTIFIER}={VARIABLE}",
        "--json",
    )
    assert allowed.status == 0, allowed.out + allowed.err
    assert_no_values(experiment, refused.out + refused.err + allowed.out + allowed.err)


# Component check: synthetic values unless the checker passes one.

REAL = "live-checker-credential-0c7f44d1"
NEED = "api_key"
"""A need name with an underscore: need names follow the general name rule."""


def checked_package(root: Path, *, dependent: bool = False) -> Path:
    """A packed component with the need `api_key` that writes what it sees (its
    credential value and its environment) to the file named by its configuration."""
    source = root / "source"
    source.mkdir(parents=True)
    write_release(
        root / "test-schemas",
        "test",
        [
            schema("test.config", {"type": "any"}),
            schema("test.count", {"type": "int"}),
        ],
    )
    count = "len(ctx.insecure_credential(self.api_key))" if dependent else "1"
    (source / "viewer.py").write_text(f"""import os
from dataclasses import dataclass

import awere_sdk as sdk

Count = sdk.alias("test.count", "1.0", int)


@dataclass
class State:
    count: int


class Viewer(sdk.Component[sdk.JsonValue, State]):
    config_schema = sdk.alias("test.config", "1.0", sdk.JsonValue)
    lookahead = 1
    deterministic = True

    out = sdk.Out(Count)
    api_key = sdk.Credential(
        use="insecure_plaintext", scope="external-resource", name="{NEED}"
    )
    tick = sdk.Timer()

    def initialize(self, ctx, config):
        with open(config["view"], "a") as view:
            view.write("value " + ctx.insecure_credential(self.api_key) + "\\n")
            view.write("environment " + repr(sorted(os.environ.items())) + "\\n")
        ctx.set_timer(self.tick, after=1)
        return State(count=0)

    @tick.handler
    def on_tick(self, ctx, event):
        self.state.count += {count}
        ctx.emit(self.out, self.state.count, after=1)
        ctx.set_timer(self.tick, after=1)
""")
    pack_sdk(source, root / "package")
    (root / "package" / "conformance.json").write_text(
        json.dumps(
            {
                "format": "awere.conformance-scenario",
                "version": 1,
                "config": {"view": str(root / "view.txt")},
                "end": "3",
            }
        )
    )
    return root / "package"


def seen_values(root: Path) -> set[str]:
    lines = (root / "view.txt").read_text().splitlines()
    return {line.split(" ", 1)[1] for line in lines if line.startswith("value ")}


def scan(root: Path, needle: str, *texts: str) -> None:
    """`needle` is in no text and in no file below `root`, archives included."""
    raw = needle.encode()
    assert all(raw not in text.encode() for text in texts)
    for path in root.rglob("*"):
        assert raw not in str(path).encode()
        if path.is_file():
            assert raw not in path.read_bytes(), path
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as exported:
                    for name in exported.namelist():
                        assert raw not in exported.read(name), name


def test_component_check_never_reads_the_checkers_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = checked_package(tmp_path)
    # The conventional variables of the need's name and of the id the check grants.
    for variable in ("AWERE_CREDENTIAL_API_KEY", "AWERE_CREDENTIAL_CREDENTIAL_1"):
        monkeypatch.setenv(variable, REAL)
    work = tmp_path / "work"
    report = call(
        "component",
        "check",
        package,
        "--schemas",
        tmp_path / "test-schemas",
        "--work",
        work,
        "--json",
    )
    assert report.status == 0, report.out + report.err
    assert report.document["ok"] is True
    text = call(
        "component",
        "check",
        package,
        "--schemas",
        tmp_path / "test-schemas",
        "--work",
        tmp_path / "again",
    )
    assert text.status == 0, text.out + text.err
    # The component's view holds synthetic values only, and its environment holds
    # no credential variable.
    view = (tmp_path / "view.txt").read_text()
    assert "AWERE_CREDENTIAL" not in view
    values = seen_values(tmp_path)
    assert values and all(v.startswith("awere-synthetic-") for v in values)
    scan(tmp_path, REAL, report.out, report.err, text.out, text.err)


def test_a_real_value_is_used_only_when_the_checker_passes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = checked_package(tmp_path)
    monkeypatch.setenv("AWERE_CREDENTIAL_API_KEY", "unused-conventional-key-71b2")
    monkeypatch.setenv("CHECKER_TEST_KEY", REAL)
    report = call(
        "component", "check", package, "--schemas", tmp_path / "test-schemas", "--work", tmp_path / "work",
        "--credential", f"{NEED}=CHECKER_TEST_KEY", "--json",
    )  # fmt: skip
    assert report.status == 0, report.out + report.err
    values = seen_values(tmp_path)
    assert REAL in values  # the baseline run's host
    assert REAL + "-other" in values  # the varied run of non_causal_handles
    (tmp_path / "view.txt").unlink()
    scan(tmp_path, REAL, report.out, report.err)
    scan(tmp_path, "unused-conventional-key-71b2", report.out, report.err)


@pytest.mark.parametrize("json_mode", [False, True])
def test_an_undeclared_need_is_refused_without_echoing_the_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_mode: bool
) -> None:
    package = checked_package(tmp_path)
    need, variable = "hf_SuperSecretToken123", "SECRET_TEST_VARIABLE_NAME"
    monkeypatch.setenv(variable, REAL)
    result = call(
        "component", "check", package, "--schemas", tmp_path / "test-schemas", "--work", tmp_path / "work",
        "--credential", f"{need}={variable}", *(["--json"] if json_mode else []),
    )  # fmt: skip
    assert result.status == 2
    assert "credential_need_not_declared" in result.out + result.err
    assert NEED in result.out + result.err  # the fix lists the declared needs
    for private in (need, variable, REAL):
        assert private.encode() not in (result.out + result.err).encode()
    assert not (tmp_path / "view.txt").exists()  # nothing was started
    # A malformed binding is a usage error that does not repeat its text either.
    malformed = call(
        "component",
        "check",
        package,
        "--schemas",
        tmp_path / "test-schemas",
        "--credential",
        f"{need}",
    )
    assert malformed.status == 64 and "NEED=ENV" in malformed.err
    assert need.encode() not in (malformed.out + malformed.err).encode()


def test_a_scenario_with_credentials_is_refused_with_the_option_as_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = checked_package(tmp_path)
    monkeypatch.setenv("AWERE_CREDENTIAL_CHECKER_TOKEN", REAL)
    scenario = package / "conformance.json"
    document = json.loads(scenario.read_text())
    scenario.write_text(json.dumps(document | {"credentials": {NEED: "checker-token"}}))
    result = call(
        "component", "check", package, "--schemas", tmp_path / "test-schemas", "--json"
    )
    assert result.status == 2
    (refusal,) = result.document["refusals"]
    assert refusal["code"] == "scenario_invalid"
    assert refusal["pointer"] == "/credentials"
    assert "--credential" in refusal["fix"]
    assert not (tmp_path / "view.txt").exists()


@pytest.mark.parametrize("dependent", [False, True])
def test_the_variation_check_still_changes_the_values(
    tmp_path: Path, dependent: bool
) -> None:
    package = checked_package(tmp_path, dependent=dependent)
    report = check_package(
        package,
        checks=["non_causal_handles"],
        work=tmp_path / "conformance",
        schemas=[tmp_path / "test-schemas"],
    )
    assert report.status("non_causal_handles", "subject") == (
        "fail" if dependent else "pass"
    ), report.format()
    values = seen_values(tmp_path)
    # The baseline value and the value of the varied run differ.
    assert len(values) == 2, values
    (value,) = [v for v in values if not v.endswith("-other")]
    assert value + "-other" in values and value.startswith("awere-synthetic-")


@pytest.mark.parametrize("canary", ["hf_SuperSecretToken123", "abcdef01" * 8])
@pytest.mark.parametrize("json_mode", [False, True])
def test_cli_credential_arguments_are_not_echoed_before_or_after_grant_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    canary: str,
    json_mode: bool,
) -> None:
    monkeypatch.delenv(canary, raising=False)
    spec = credential_spec(tmp_path)
    experiment = new_experiment(tmp_path / "experiment", tmp_path / "test-schemas")
    for identifier, code in [
        (IDENTIFIER, "credential_unavailable"),
        ("ungranted", "credential_not_granted"),
    ]:
        result = call(
            "run",
            spec,
            "-e",
            experiment,
            "--credential",
            f"{identifier}={canary}",
            *(["--json"] if json_mode else []),
        )
        assert result.status == 2
        assert code in result.out + result.err
        assert canary.encode() not in (result.out + result.err).encode()
    assert not run_ids(experiment)


@pytest.mark.parametrize("option", ["--key", "--source-key"])
@pytest.mark.parametrize(
    "canary", ["hf_SuperSecretToken123", "abcdef01" * 8, "01234567" * 8]
)
@pytest.mark.parametrize("json_mode", [False, True])
def test_cli_export_key_arguments_are_not_echoed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    canary: str,
    json_mode: bool,
) -> None:
    monkeypatch.delenv(canary, raising=False)
    experiment = new_experiment(tmp_path)
    if option == "--key":
        argv = ["import", str(tmp_path / "missing.awere-run")]
    else:
        spec = credential_spec(tmp_path)
        pool_from_releases(
            experiment / ".awere" / "schemas", [tmp_path / "test-schemas"]
        )
        monkeypatch.setenv(VARIABLE, DEFAULT)
        started = call(
            "run",
            spec,
            "-e",
            experiment,
            "--credential",
            f"{IDENTIFIER}={VARIABLE}",
            "--json",
        )
        assert started.status == 0, started.out + started.err
        (run_id,) = run_ids(experiment)
        argv = [
            "export",
            "checkpoint",
            run_id,
            "1/2",
            "-o",
            str(tmp_path / "out.awere-ckpt"),
        ]
    result = call(
        *argv, "-e", experiment, option, canary, *(["--json"] if json_mode else [])
    )
    assert result.status == (64 if len(canary) == 64 else 2), result.out + result.err
    assert canary.encode() not in (result.out + result.err).encode()
    assert option in result.out + result.err


def test_sdk_needs_explicit_credentials_and_import_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere_sdk import runs as client

    spec = credential_spec(tmp_path)
    own = new_experiment(tmp_path / "own", tmp_path / "test-schemas")
    monkeypatch.setenv(VARIABLE, DEFAULT)
    with pytest.raises(client.Refused) as missing:
        client.Experiment(own).run(spec)
    assert missing.value.refusals[0].code == "credential_unavailable"
    assert f"--credential {IDENTIFIER}=ENV" in missing.value.refusals[0].fix
    archive = tmp_path / "copy.awere-exp"
    assert call("export", "experiment", "-e", own, "-o", archive).status == 0
    imported = client.Experiment.init(tmp_path / "copy", from_export=archive)
    with pytest.raises(client.Refused) as blocked:
        imported.run(spec)
    assert blocked.value.refusals[0].code == "sandbox_required"
    with pytest.raises(client.Refused) as allowed:
        imported.run(spec, allow_no_sandbox=True)
    assert allowed.value.refusals[0].code == "credential_unavailable"


def test_plan_and_run_identify_live_destinations_without_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = credential_spec(tmp_path)
    own = new_experiment(tmp_path / "own", tmp_path / "test-schemas")
    body = json.loads(spec.read_text())
    body["credential_identities"]["customer"] = {"use": "substitution"}
    body["network"] = {
        "routes": {
            host: {
                "target": "real",
                "duration_source": {"kind": "measured"},
                "timeout": "30",
                "limits": {"requests": 1, "bytes": 4096},
                "side_effects": False,
                "methods": ["POST"],
                "paths": ["/v1/chat"],
                "query": [],
                "request_headers": ["content-type"],
                "response_headers": ["content-type"],
                "substitutions": [{"value": "customer", "placeholder": "cust-1"}],
            }
            for host in ("b.test", "a.test")
        }
    }
    spec.write_text(json.dumps(body))
    monkeypatch.setenv("PRIVATE", OVERRIDE)
    args = (spec, "-e", own, "--credential", "customer=PRIVATE")
    planned = call("run", "--plan", *args)
    assert planned.status == 0, planned.err
    assert planned.err.splitlines() == [
        "key customer → a.test",
        "key customer → b.test",
    ]
    started = call("run", *args, "--json")
    assert started.document["refusals"][0]["code"] == "credential_unavailable"
    assert [
        json.loads(line)["notices"][0]["message"] for line in started.err.splitlines()
    ] == planned.err.splitlines()
    from awere_sdk import runs as client

    # Exercise the actual SDK/CLI acknowledgement before the missing plaintext
    # credential refuses this invocation. Neither host nor network is needed.
    for live in (False, True):
        experiment = client.Experiment(own)
        credentials = {"customer": OVERRIDE}
        with (
            pytest.warns(client.AwereNotice) as notices,
            pytest.raises(client.Refused) as refused,
        ):
            if live:
                with experiment.start_run(spec, credentials=credentials) as attempt:
                    attempt.wait()
            else:
                experiment.run(spec, credentials=credentials)
        assert refused.value.refusal.code == "credential_unavailable"
        assert not refused.value.stderr
        assert [str(w.message) for w in notices] == [
            f"credential_destination: {line}" for line in planned.err.splitlines()
        ]
    assert_no_values(own, planned.out + planned.err + started.out + started.err)

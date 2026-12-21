"""Credential needs, identities and grants are checked without resolving values."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from awere.base.lock.credentials import CREDENTIAL_USES
from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.base.refusal import Refused
from awere.localrun.credentials import credential_values
from awere.lock.lock import Lock
from awere.lock.planning import lock_spec, plan
from awere.lock.runspec import RunSpec
from tests.support.lock_fixtures import instance, manifest, run_spec, stub_resolver

IDENTIFIER = "lab-api-v2"
SCOPE = {"host": "example.test", "paths": ["/api"]}


def credential_plan(
    *,
    use: str = "insecure_plaintext",
    allowance: bool = True,
    grant: bool = True,
    identity: bool = True,
    extra: bool = False,
    population: bool = False,
):
    needs = [{"name": "access", "use": use, "destination": SCOPE}]
    resolver = stub_resolver(a=manifest(credentials=needs))
    grants = {"access": IDENTIFIER} if grant else {}
    if extra:
        grants["other"] = IDENTIFIER
    spec: Any = run_spec(
        {"x": instance("a", credentials=grants, allow_insecure_credentials=allowance)},
        credential_identities={
            IDENTIFIER: {"use": use, "scope": SCOPE, "account": "test-account"}
        }
        if identity
        else {},
    )
    if population:
        spec["dynamic_instances"] = [
            {
                **{k: v for k, v in spec["instances"]["x"].items() if k != "config"},
                "id": "agents",
                "connections": [],
                "max_instances": 2,
                "managers": ["x"],
            }
        ]
        spec["instances"]["x"]["allow_insecure_credentials"] = True
    return plan(RunSpec.from_document(spec), resolver, seed_source=lambda: 1)


@pytest.mark.parametrize("use", CREDENTIAL_USES)
def test_every_use_is_parsed_and_only_plaintext_is_planned(use: str) -> None:
    result = credential_plan(use=use)
    if use == "insecure_plaintext":
        assert result.lock is not None
    else:
        assert result.lock is None
        assert {r.code for r in result.refusals} == {"credential_use_unsupported"}
        assert all(
            "not supported by this implementation" in r.why for r in result.refusals
        )
        assert any(
            r.stopped == f"credential identity {IDENTIFIER}" for r in result.refusals
        )


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"grant": False}, "credential_grant_missing"),
        ({"extra": True}, "credential_need_not_declared"),
        ({"identity": False}, "credential_id_unknown"),
        ({"allowance": False}, "credential_plaintext_not_allowed"),
        (
            {"population": True, "allowance": False},
            "credential_plaintext_not_allowed",
        ),
    ],
)
def test_planning_refusals(options: dict[str, Any], code: str) -> None:
    result = credential_plan(**options)
    assert result.lock is None
    assert [r.code for r in result.refusals] == [code]


def test_allowance_and_lock_round_trip_preserve_only_identities() -> None:
    result = credential_plan(allowance=True)
    assert result.lock is not None
    lock = result.lock
    assert lock.credential_identities[IDENTIFIER].account == "test-account"
    assert lock.credential_identities[IDENTIFIER].scope == SCOPE
    assert lock.instances["x"].credentials == {"access": IDENTIFIER}
    assert lock.instances["x"].allow_insecure_credentials
    assert Lock.from_document(lock.to_document()) == lock
    assert lock_spec(lock).credential_identities == lock.credential_identities
    assert lock_spec(lock).instances["x"].allow_insecure_credentials


@pytest.mark.parametrize(
    "change",
    [
        {"use": "unknown"},
        {"destination": "https://example.test", "scope": "also"},
        {"name": "duplicate"},
    ],
)
def test_manifest_refuses_bad_credential_needs(change: dict[str, Any]) -> None:
    need = {"name": "duplicate", "use": "insecure_plaintext", "scope": "resource"}
    needs = (
        [need, dict(need)] if change == {"name": "duplicate"} else [{**need, **change}]
    )
    with pytest.raises(DeclarationError):
        Manifest.from_document(manifest(credentials=needs))


def test_plaintext_identity_must_match_the_needs_use_and_scope() -> None:
    result = credential_plan()
    assert result.lock is not None
    spec = lock_spec(result.lock)
    document: Any = copy.deepcopy(result.lock.to_document())
    document["credential_identities"][IDENTIFIER]["scope"] = "different-resource"
    changed = Lock.from_document(document)
    resolver = stub_resolver(
        a=manifest(
            credentials=[
                {"name": "access", "use": "insecure_plaintext", "scope": SCOPE}
            ]
        )
    )
    # Replanning a lock is also the restore/derive/rerun validation path.
    resolver.components[spec.instances["x"].component] = next(
        iter(resolver.components.values())
    )
    replanned = plan(lock_spec(changed), resolver, seed_source=lambda: 1)
    assert "credential_grant_mismatch" in [r.code for r in replanned.refusals]


def test_only_explicit_values_supply_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = credential_plan()
    assert result.lock is not None
    variable = "AWERE_CREDENTIAL_LAB_API_V2"
    monkeypatch.setenv(variable, "default-canary")
    assert credential_values(result.lock, {IDENTIFIER: "override-canary"}) == {
        IDENTIFIER: "override-canary"
    }
    for overrides in ({}, {IDENTIFIER: ""}):
        with pytest.raises(Refused) as raised:
            credential_values(result.lock, overrides)
        assert raised.value.refusals[0].code == "credential_unavailable"
        assert f"--credential {IDENTIFIER}=ENV" in raised.value.refusal.fix


@pytest.mark.parametrize(
    "identifier", ["lab.api", "lab_api", "LAB-API", "1lab", "", "lab/api"]
)
def test_credential_ids_are_unambiguous_at_run_spec_reading(identifier: str) -> None:
    document = run_spec(
        {"x": instance("a")},
        credential_identities={
            identifier: {"use": "insecure_plaintext", "scope": "resource"}
        },
    )
    with pytest.raises(DeclarationError, match="credential id"):
        RunSpec.from_document(document)


def test_override_id_must_be_granted() -> None:
    result = credential_plan()
    assert result.lock is not None
    with pytest.raises(Refused) as raised:
        credential_values(result.lock, {"lab-api-v3": "canary"})
    assert raised.value.refusal.code == "credential_not_granted"
    assert "canary" not in str(raised.value)


@pytest.mark.parametrize("argument", ["sk-live-canary", "lab=sk-live-canary"])
def test_credential_usage_errors_do_not_echo_values(argument: str) -> None:
    from awere.cli.args import credentials
    from awere.cli.output import UsageError

    with pytest.raises(UsageError) as raised:
        credentials([argument])
    assert "sk-live-canary" not in str(raised.value)
    assert "--credential" in str(raised.value) and "ID=ENV" in str(raised.value)


def test_invocation_value_fields_are_hidden_from_repr() -> None:
    from dataclasses import fields

    from awere.component_conformance.checks import Settings
    from awere.localrun.options import AttemptOptions

    for cls in [AttemptOptions, Settings]:
        assert not next(f for f in fields(cls) if f.name == "credentials").repr


@pytest.mark.parametrize("canary", ["hf_SuperSecretToken123", "abcdef01" * 8])
def test_credential_refusals_never_echo_environment_arguments(
    canary: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere.cli.args import credentials

    monkeypatch.delenv(canary, raising=False)
    result = credential_plan()
    assert result.lock is not None
    overrides = credentials([f"{IDENTIFIER}={canary}"])
    assert overrides is not None
    with pytest.raises(Refused) as raised:
        credential_values(result.lock, overrides)
    refusal = raised.value.refusal
    assert refusal.code == "credential_unavailable"
    assert canary.encode() not in str(refusal.to_document()).encode()
    assert f"--credential {IDENTIFIER}=ENV" in refusal.fix
    overrides = credentials([f"ungranted={canary}"])
    assert overrides is not None
    with pytest.raises(Refused) as raised:
        credential_values(result.lock, overrides)
    assert raised.value.refusal.code == "credential_not_granted"
    assert canary.encode() not in str(raised.value.refusal.to_document()).encode()


@pytest.mark.parametrize("option", ["--key", "--source-key"])
@pytest.mark.parametrize(
    "canary", ["hf_SuperSecretToken123", "abcdef01" * 8, "01234567" * 8]
)
def test_key_refusals_never_echo_environment_arguments(
    option: str,
    canary: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere.cli.args import key_value
    from awere.cli.output import UsageError

    monkeypatch.delenv(canary, raising=False)
    with pytest.raises((UsageError, Refused)) as raised:
        key_value(canary, option)
    assert canary.encode() not in str(raised.value).encode()
    assert option in str(raised.value)
    if len(canary) == 64:
        assert isinstance(raised.value, UsageError)


def test_unknown_identity_fix_names_the_identity_registry() -> None:
    result = credential_plan(identity=False)
    assert result.refusals[0].code == "credential_id_unknown"
    assert "credential_identities" in result.refusals[0].fix


def test_credential_values_refuse_non_utf8_without_showing_the_value() -> None:
    lock = credential_plan().lock
    assert lock is not None
    with pytest.raises(Refused) as refused:
        credential_values(lock, {IDENTIFIER: "secret-value\udcff"})
    assert refused.value.refusal.code == "credential_invalid"
    assert "secret-value" not in repr(refused.value.refusal)

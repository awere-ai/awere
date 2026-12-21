"""Every local launch gets only its own current lock's bindings, including groups."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.attempt.hosts import Launch
from awere.localrun.hosts import ProcessHosts
from awere.lock.lock import Lock
from awere.lock.planning import lock_spec, plan
from tests.support.lock_fixtures import SPEC_SUPPORT
from tests.unit.test_network_bindings_pins import bound_plan
from tests.unit.test_planning_network import KEY_NEED, codes


@pytest.mark.parametrize("group", [False, True])
def test_launch_uses_its_attempt_lock_after_roundtrip_and_replan(
    tmp_path: Path, group: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned, manifest, resolver = bound_plan(group=group, credentialed=False)
    assert planned.lock is not None
    lock = Lock.from_document(planned.lock.to_document())
    replanned = plan(lock_spec(lock), resolver, support=SPEC_SUPPORT)
    assert replanned.lock is not None
    monkeypatch.setenv("AWERE_NETWORK_BINDINGS", '{"provider":"invoker.test"}')
    for attempt_lock in (lock, replanned.lock):
        pool = ProcessHosts(
            attempt_lock,
            cast(Any, SimpleNamespace(manifest=lambda _: manifest)),
            cast(Any, None),
            tmp_path,
        )
        use = (
            attempt_lock.dynamic_instances[0] if group else attempt_lock.instances["x"]
        )
        launch = Launch(
            "workers-1" if group else "x",
            "run:attempt-2",
            (use.component.package_digest, use.component.manifest),
            None,
            group="workers" if group else None,
        )
        settings = replace(use.launch, environment={"AWERE_NETWORK_BINDINGS": "wrong"})
        spec = pool._launch_spec(launch, settings, manifest, tmp_path, tmp_path, {})
        assert json.loads(spec.environment["AWERE_NETWORK_BINDINGS"]) == {
            "provider": "api.example.org"
        }
        # Another attempt must read its own lock rather than any cached launch value.
        changed = replace(use, network_bindings={"provider": "rebound.test"})
        pool.lock = (
            replace(attempt_lock, dynamic_instances=(changed,))
            if group
            else replace(attempt_lock, instances={"x": changed})
        )
        spec = pool._launch_spec(launch, settings, manifest, tmp_path, tmp_path, {})
        assert json.loads(spec.environment["AWERE_NETWORK_BINDINGS"]) == {
            "provider": "rebound.test"
        }


def test_empty_binding_map_overrides_the_invokers_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planned, manifest, resolver = bound_plan(group=True, credentialed=False)
    assert planned.lock is not None
    lock = planned.lock
    pool = ProcessHosts(
        lock,
        cast(Any, SimpleNamespace(manifest=lambda _: manifest)),
        cast(Any, None),
        tmp_path,
    )
    use = lock.instances["x"]  # the group's manager has no binding
    monkeypatch.setenv("AWERE_NETWORK_BINDINGS", '{"provider":"other.test"}')
    launch = Launch(
        "x",
        "run:attempt-1",
        (use.component.package_digest, use.component.manifest),
        None,
    )
    spec = pool._launch_spec(launch, use.launch, manifest, tmp_path, tmp_path, {})
    assert spec.environment["AWERE_NETWORK_BINDINGS"] == "{}"


def test_a_granted_placeholder_cannot_take_the_binding_view_variable() -> None:
    result, _, _ = bound_plan(
        names=[
            {
                "name": "provider",
                "bound": True,
                "credentials": [
                    {
                        **KEY_NEED,
                        "placeholder": {"environment": "AWERE_NETWORK_BINDINGS"},
                    }
                ],
            }
        ]
    )
    assert "placeholder_variable_taken" in codes(result)

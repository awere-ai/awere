"""Real host processes through the run controller."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.values import AttemptEngineering
from awere.launch.local import LocalProcessLauncher
from awere.localrun.component_pool import PackageResolver
from awere.localrun.options import AttemptOptions
from awere.localrun.plan import PlanRefused
from awere.localrun.run import RunResult, run_local
from tests.support import packing
from tests.support.run_summary import trajectory_summary
from tests.support.schedule_harness import drive, summary
from tests.support.sdk_examples import (
    ROOT,
    SCHEMA_POOL,
    ask_executor,
    ask_spec,
    local_resolver,
    resolver,
    turn_based_executor,
    turn_based_spec,
)


def run(
    spec: dict[str, Any],
    tmp_path: Path,
    *,
    seed: int = 5,
    resolve: PackageResolver | None = None,
    **kwargs: Any,
) -> RunResult:
    kwargs.setdefault("engineering", AttemptEngineering(backoff_base=0.0))
    return asyncio.run(
        asyncio.wait_for(
            run_local(spec, resolve or resolver(), tmp_path, seed=seed, **kwargs), 120
        )
    )


def trajectory(result: RunResult) -> dict[str, object]:
    """The bound-independent trajectory (S4 4.14): completion timers are left out."""
    return trajectory_summary(result.trajectory)


def last_logs(result: RunResult, name: str) -> Any:
    return result.logs[name][-1]


def attempts_left(tmp_path: Path) -> list[Path]:
    root = tmp_path / "attempts"
    return list(root.iterdir()) if root.exists() else []


# The examples ---------------------------------------------------------------------------


def test_turn_based_example_is_deterministic_across_runs_and_hosts(
    tmp_path: Path, example_path: None
) -> None:
    first = run(turn_based_spec(), tmp_path / "one")
    second = run(turn_based_spec(), tmp_path / "two")
    assert first.state == second.state == "succeeded"
    assert first.end is not None and second.end is not None
    assert first.end.condition == second.end.condition == "end_time"
    assert trajectory(first) == trajectory(second)
    assert json.dumps(trajectory(first), sort_keys=True) != "{}"
    # The same trajectory as the components give in this process, under another schedule.
    in_process = drive(turn_based_executor(), seed=3, bounds="random")
    assert trajectory(first) == summary(in_process)
    outputs = trajectory(first)["outputs"]
    assert isinstance(outputs, list) and len(outputs) >= 10
    assert outputs[0] == [
        "world",
        [100_000_000, 1],
        "observation",
        {"turn": 0, "action": 0},
    ]
    assert outputs[1] == [
        "agent",
        [350_000_000, 1],
        "action",
        {"agent": "ada", "action": 1, "observed": 0},
    ]


def test_hosts_leave_nothing_behind(tmp_path: Path) -> None:
    result = run(turn_based_spec(), tmp_path)
    assert result.failures == {}
    assert set(result.logs) == {"agent", "world"}
    for logs in result.logs.values():
        assert [(log.exit_status, log.stdout, log.stderr) for log in logs] == [
            (0, "", "")
        ]
    assert attempts_left(tmp_path) == []  # scratch directories and logs are wiped


def test_evidence_reaches_the_sink_in_order(tmp_path: Path) -> None:
    result = run(turn_based_spec(), tmp_path)
    mine = [e for e in result.evidence if e.instance == "agent"]
    batches = [b for b in result.trajectory.batches if b.component == "agent"]
    assert len(mine) == len(batches) >= 5
    assert [e.record for e in mine][:3] == [
        {"thought": 1, "seen": 0},
        {"thought": 2, "seen": 1},
        {"thought": 3, "seen": 2},
    ]
    assert {e.sequence for e in mine} == {1}  # sequence counts from 1 in each execution
    # Wire execution ids carry the attempt (S5 5.7.2).
    assert [e.execution for e in mine] == [
        f"run:attempt-1:{b.execution}" for b in batches
    ]
    assert all(e.instance != "world" for e in result.evidence)


def test_request_reply_and_wake_on_through_real_hosts(
    tmp_path: Path, example_path: None
) -> None:
    result = run(ask_spec(), tmp_path)
    assert result.failures == {}
    assert result.end is not None
    end = result.end.ends[0]
    assert (end.condition, end.component, end.outcome, end.reason) == (
        "end",
        "client",
        "answered",
        "life=42",
    )
    assert result.end.violations == {}
    again = run(ask_spec(), tmp_path / "again")
    assert trajectory(result) == trajectory(again)
    assert trajectory(result) == summary(drive(ask_executor(), seed=1, bounds="random"))
    outputs = trajectory(result)["outputs"]
    assert outputs == [
        ["client", [1_000_000_000, 1], "ask", {"q": 21}],
        ["server", [1_300_000_000, 1], "reply", {"a": 42}],
    ]  # 0.3 s: the float rounds to the exact tick count


def test_the_seed_is_in_the_lock(tmp_path: Path) -> None:
    assert run(turn_based_spec(), tmp_path, seed=11).lock.same_instant_order.seed == 11


# Failures ---------------------------------------------------------------------------------


def credential_spec() -> dict[str, Any]:
    return {
        "credential_identities": {
            "token": {"use": "insecure_plaintext", "scope": "external-resource"}
        },
        "format": "awere.run-spec",
        "version": 1,
        "components": {"fault": {"path": "fault"}},
        "instances": {
            "fault": {
                "component": "fault",
                "config": {},
                "launch": {"launcher": "local"},
                "credentials": {"token": "token"},
                "allow_insecure_credentials": True,
            }
        },
        "options": {"isolation": "debug", "end": {"logical_end": "5"}},
    }


def test_a_component_failure_holds_the_run_and_credentials_are_redacted(
    tmp_path: Path,
) -> None:
    """Under the default `hold` preset a failed call is retried, then held."""
    token = "placeholder-\x01-é"
    result = run(
        credential_spec(),
        tmp_path,
        options=AttemptOptions(credentials={"token": token}),
    )
    assert result.hold is not None and result.hold.instance == "fault"
    assert result.state == "stopped"
    failure = result.failures["fault"]
    assert (failure.class_, failure.finder) == ("component_error", "host")
    assert "<redacted>" in failure.message
    for spelling in (
        token,
        repr(token)[1:-1],
        ascii(token)[1:-1],
        json.dumps(token)[1:-1],
        json.dumps(token, ensure_ascii=False)[1:-1],
    ):
        assert spelling not in failure.message
        assert spelling not in (failure.detail or "")
        assert all(
            spelling not in log.stderr + log.stdout for log in result.logs["fault"]
        )
    assert failure.detail is not None
    assert any(
        "about to fail with <redacted>" in log.stderr for log in result.logs["fault"]
    )
    assert attempts_left(tmp_path) == []


PRELUDE = """
    import awere_sdk as sdk

    Config = sdk.alias("example.config", "1.0", sdk.JsonValue)
    Question = sdk.alias("ask.question", "1.0", sdk.JsonValue)
    Answer = sdk.alias("ask.answer", "1.0", sdk.JsonValue)
"""
"""The schemas of the components that these tests write inline (the values are chosen
freely by each test; the framework's pool holds the installed documents)."""


def write_package(
    root: Path, name: str, source: str, manifest: dict[str, Any] | None = None
) -> None:
    """Pack the component source `source` (a class `C`, after `PRELUDE`) as the package
    `name` under `root`. Its manifest is the one its class declares, unless `manifest`
    is given (a host that lies about its component)."""
    directory = root / name
    directory.mkdir(parents=True)
    (directory / f"{name}.py").write_text(
        textwrap.dedent(PRELUDE) + textwrap.dedent(source)
    )
    packing.write_package(
        directory, manifest or packing.derived_manifest(directory, f"{name}:C")
    )


def turn_world_manifest(name: str) -> dict[str, Any]:
    """The manifest of the turn-based world, with its entry at `name:C`: a manifest
    that the code of the package does not match."""
    document = json.loads((ROOT / "turn_world" / "manifest.json").read_text())
    document["entry"] = f"{name}:C"
    return cast(dict[str, Any], document)


def single(name: str) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {name: {"path": name}},
        "instances": {
            name: {"component": name, "config": {}, "launch": {"launcher": "local"}}
        },
        "options": {"isolation": "debug", "end": {"logical_end": "1"}},
    }


def test_sdk_pack_supplies_the_wake_on_feature(
    tmp_path: Path,
) -> None:
    """An SDK author uses waits without writing protocol declarations."""
    source = """
        class C(sdk.Component[Config, None]):
            go = sdk.Timer()

            def initialize(self, ctx, config):
                ctx.set_timer(self.go, after="1/10")

            @go.handler
            def on_go(self, ctx, event):
                ctx.wake_on_timers()
    """
    write_package(tmp_path / "pkgs", "waiter", source)
    manifest = json.loads((tmp_path / "pkgs" / "waiter" / "manifest.json").read_text())
    assert "wake_on" in manifest["protocol"]["features"]
    result = run(
        single("waiter"),
        tmp_path,
        resolve=local_resolver(tmp_path / "pkgs"),
    )
    assert result.failures == {} and result.state == "succeeded"


def test_a_component_sets_the_code_and_diagnosis_of_its_failure(tmp_path: Path) -> None:
    """S2 2.12, S5 5.12: `sdk.Fail` carries a stable code and the component's
    own diagnosis into the failure record."""
    source = """
        class C(sdk.Component[Config, None]):
            go = sdk.Timer()

            def initialize(self, ctx, config):
                ctx.set_timer(self.go, after="1/10")

            @go.handler
            def on_go(self, ctx, event):
                raise sdk.Fail("the disk is full", code="E_DISK", diagnosis={"free": 0})
    """
    write_package(tmp_path / "pkgs", "failing", source)
    result = run(
        single("failing"),
        tmp_path,
        resolve=local_resolver(tmp_path / "pkgs"),
    )
    failure = result.failures["failing"]
    assert (failure.class_, failure.finder) == ("component_error", "host")
    assert failure.message == "the disk is full"
    assert failure.code == "E_DISK" and failure.component_diagnosis == {"free": 0}


def test_a_fail_diagnosis_must_be_plain_data() -> None:
    import awere_sdk as sdk

    with pytest.raises(sdk.AuthorError, match="plain data"):
        sdk.Fail("x", diagnosis=cast(Any, {"bad": object()}))


def test_a_replier_that_fails_leaves_each_output_once(tmp_path: Path) -> None:
    """The asker's last request is listed once after the answerer fails on it."""
    asker = """
        class C(sdk.Component[Config, None]):
            ask = sdk.Request(Question, Answer, reply_port="answer")
            one = sdk.Timer()
            two = sdk.Timer()

            def initialize(self, ctx, config):
                ctx.set_timer(self.one, after=1)
                ctx.set_timer(self.two, after="102/100")

            @one.handler
            def on_one(self, ctx, event):
                ctx.request(self.ask, {"q": 1})

            @two.handler
            def on_two(self, ctx, event):
                ctx.request(self.ask, {"q": 2})

            @ask.handler
            def answer(self, ctx, reply):
                pass
    """
    answerer = """
        from dataclasses import dataclass

        @dataclass
        class State:
            asked: int = 0

        class C(sdk.Component[Config, State]):
            lookahead = "1/10"
            question = sdk.Serve(Question, Answer, reply_port="reply")

            def initialize(self, ctx, config):
                return State()

            @question.handler
            def on_question(self, ctx, request):
                self.state.asked += 1
                if self.state.asked == 2:
                    raise sdk.Fail("no second answer")
                ctx.reply(request, {"a": 1}, after="1/10")
    """
    packages = tmp_path / "pkgs"
    write_package(packages, "asker", asker)
    write_package(packages, "answerer", answerer)
    spec = ask_spec()
    spec["components"] = {"asker": {"path": "asker"}, "answerer": {"path": "answerer"}}
    spec["instances"] = {
        name: {"component": name, "config": {}, "launch": {"launcher": "local"}}
        for name in ("asker", "answerer")
    }
    spec["connections"] = [
        {"from": "asker.ask", "to": "answerer.question"},
        {"from": "answerer.reply", "to": "asker.answer"},
    ]
    result = run(spec, tmp_path, resolve=local_resolver(packages))
    assert result.hold is not None and result.hold.instance == "answerer"
    outputs = result.trajectory.outputs
    assert [(o.request_id, o.position.t_ticks) for o in outputs] == [
        ("asker-rq1", 1_000_000_000),
        ("asker-rq2", 1_020_000_000),
    ]
    assert [
        b.execution for b in result.trajectory.batches if b.component == "answerer"
    ] == ["exec:answerer:1000000000.1"]


def test_a_host_that_cannot_load_its_component_is_a_launch_failure_with_its_logs(
    tmp_path: Path,
) -> None:
    write_package(
        tmp_path / "pkgs",
        "broken",
        "raise RuntimeError('boom at import')\n",
        manifest=turn_world_manifest("broken"),
    )
    result = run(
        single("broken"),
        tmp_path,
        resolve=local_resolver(tmp_path / "pkgs"),
    )
    assert result.hold is not None and result.hold.instance == "broken"
    failure = result.failures["broken"]
    assert (failure.class_, failure.code) == ("launch_failure", "host_exited")
    assert "boom at import" in last_logs(result, "broken").stderr
    assert attempts_left(tmp_path) == []


def test_a_component_that_disagrees_with_its_manifest_is_refused_at_hello(
    tmp_path: Path,
) -> None:
    source = """
        class C(sdk.Component[Config, None]):
            nowhere = sdk.In(Question)

            def initialize(self, ctx, config):
                return None

            @nowhere.handler
            def handle(self, ctx, input):
                pass
    """
    write_package(
        tmp_path / "pkgs", "mismatch", source, manifest=turn_world_manifest("mismatch")
    )
    result = run(
        single("mismatch"),
        tmp_path,
        resolve=local_resolver(tmp_path / "pkgs"),
    )
    assert result.failures["mismatch"].class_ == "launch_failure"
    # The host derives its declarations from the class and restates them in `hello`;
    # the framework refuses a hello that differs from the locked manifest.
    stderr = last_logs(result, "mismatch").stderr
    assert "refused the connection" in stderr
    assert "differ from the manifest" in stderr


def test_a_host_that_is_slow_to_start_trips_the_launch_watchdog(tmp_path: Path) -> None:
    script = tmp_path / "slow_host.py"
    script.write_text("import time\ntime.sleep(60)\n")
    launcher = LocalProcessLauncher(
        tmp_path / "attempts", command=(sys.executable, str(script)), grace_seconds=0.2
    )
    spec = single("fault")
    spec["components"] = {"fault": {"path": "fault"}}
    spec["instances"]["fault"] = {
        "component": "fault",
        "config": {},
        "launch": {"launcher": "local"},
        "credentials": {"token": "token"},
        "allow_insecure_credentials": True,
        "watchdog": {"launch": 1},
    }
    spec["credential_identities"] = {
        "token": {"use": "insecure_plaintext", "scope": "external-resource"}
    }
    result = run(
        spec,
        tmp_path,
        options=AttemptOptions(launcher=launcher, credentials={"token": "t"}),
    )
    assert result.failures["fault"].code == "launch_timeout"
    assert result.hold is not None and result.hold.kind == "start"
    assert attempts_left(tmp_path) == []


def test_a_package_changed_after_planning_is_not_started(tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    shutil.copytree(ROOT / "turn_world", copy)
    original = packing.bundle_files(copy)["turn_world.py"][1]
    packing.change_bundle(copy, {"turn_world.py": b"# tampered\n" + original})

    class Tampering(PackageResolver):
        def package_path(self, digest: str) -> Path | None:
            return (
                copy
                if digest == self.component_digest("turn_world")
                else super().package_path(digest)
            )

        def component_digest(self, alias: str) -> str:
            from awere.package.inspection import package_digest

            return package_digest(ROOT / alias)

    result = run(
        turn_based_spec(), tmp_path, resolve=Tampering(None, ROOT, SCHEMA_POOL)
    )
    assert result.failures["world"].code == "digest_mismatch"
    assert result.hold is not None and not result.hold.resumable  # validity
    assert result.hold.reason.refusal_class.value == "validity"
    assert attempts_left(tmp_path) == []


def test_a_refused_plan_starts_nothing(tmp_path: Path) -> None:
    spec = turn_based_spec()
    spec["connections"] = [{"from": "world.observation", "to": "agent.action"}]
    with pytest.raises(PlanRefused) as refused:
        run(spec, tmp_path)
    assert refused.value.refusals
    assert attempts_left(tmp_path) == []


def test_the_host_program_reports_a_bad_start_with_exit_status_2(
    tmp_path: Path,
) -> None:
    program = [sys.executable, "-m", "awere_sdk.host"]
    nothing = subprocess.run(program, capture_output=True, text=True, timeout=60)
    assert nothing.returncode == 2 and "usage" in nothing.stderr
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    broken = subprocess.run(
        [*program, str(bad)], capture_output=True, text=True, timeout=60
    )
    assert broken.returncode == 2 and "awere host" in broken.stderr
    missing = subprocess.run(
        [*program, str(tmp_path / "absent.json")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert missing.returncode == 2

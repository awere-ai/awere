"""The contract 1.0 command line (`awere.cli`) over the in-process fakes.

Live control, holds, arguments and exit statuses; `tests/integration/test_cli.py` runs
every command against real hosts.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from queue import Queue
from typing import Any, cast

import pytest

from awere import runs as runs
from awere.cli import foreground as _foreground
from awere.cli import main
from awere.cli import output as _output
from awere.experiment import operations
from awere.localrun.run import LocalRun
from tests.support.cli_documents import check as check_document
from tests.support.lock_fixtures import manifest
from tests.support.packing import write_package
from tests.support.run_fakes import Fault
from tests.unit.test_runs_fakes import FAMILIES, live_run, make_pool

type Patch = Callable[..., None]


def test_plan_groups_only_matching_instance_notices() -> None:
    from awere.base.refusal import Notice
    from awere.cli.run_commands import _plan_messages

    notices = [
        Notice(
            "snapshot_unavailable", f"instance {name} declares snapshot: false", (name,)
        )
        for name in ("left", "right")
    ]
    notices.append(Notice("other", "the run may never end"))
    assert _plan_messages(notices) == [
        "instances left, right declare snapshot: false",
        "the run may never end",
    ]


@pytest.mark.parametrize("flag", ["-e", "--experiment"])
def test_containment_accepts_an_experiment_option(
    flag: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = main(
        ["containment", "check", flag, str(tmp_path), "--level", "L3", "--json"]
    )
    assert status == 2
    result = json.loads(capsys.readouterr().out)
    assert result["refusals"][0]["code"] == "isolation_unavailable"


@pytest.fixture
def fake_start(monkeypatch: pytest.MonkeyPatch) -> Patch:
    """Start a fake-backed run in the requested directory."""

    def install(
        *, faults: list[Fault] | None = None, paused: bool = False, **options: Any
    ) -> None:
        scenario = FAMILIES["graph"](1)
        name = scenario.spec.instances[0].name
        pool = make_pool(scenario, faults=faults or [])

        async def start(_spec: object, run_dir: Path, **_ignored: object) -> LocalRun:
            live = await live_run(
                Path(run_dir),
                scenario,
                pool,
                overrides={name: {"retry": "none"}},
                **options,
            )
            if paused:
                live.pause()
            return live._local

        monkeypatch.setattr(operations, "begin_start", start)

    return install


def events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """The JSON lines of standard output, without `format` and `version`."""
    found = []
    for line in capsys.readouterr().out.splitlines():
        document = json.loads(line)
        check_document(document)  # every line conforms to S11 11.4
        assert document.pop("format") == "awere.cli.event"
        assert document.pop("version") == 1
        found.append(document)
    return found


def experiment(tmp_path: Path) -> Path:
    """The experiment directory of a test, created on first use."""
    from awere.experiment.directory import Experiment

    directory = tmp_path / "exp"
    if not directory.exists():
        Experiment.create(directory)
    return directory


def run_args(tmp_path: Path, *more: str) -> list[str]:
    spec = tmp_path / "spec.json"
    if not spec.exists():
        spec.write_text(
            json.dumps(
                {
                    "format": "awere.run-spec",
                    "version": 1,
                    "components": {},
                    "instances": {},
                    "options": {"isolation": "debug"},
                }
            )
        )
    return ["run", str(spec), "-e", str(experiment(tmp_path)), *more]


def run_dir(tmp_path: Path) -> Path:
    """The one run directory of the test's experiment."""
    (found,) = (experiment(tmp_path) / ".awere" / "runs").iterdir()
    return found


class Console(io.TextIOBase):
    """A standard input whose lines come one at a time, when a hold was reported."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *lines: str) -> None:
        self._lines = list(lines)
        self._held = threading.Event()
        original = _output.Output.line

        def line(out: _output.Output, name: str, document: Any, text: Any) -> None:
            original(out, name, document, text)
            if document.get("kind") == "held":
                self._held.set()

        monkeypatch.setattr(_output.Output, "line", line)

    def __iter__(self) -> Iterator[str]:
        assert self._held.wait(30), "the run never held"
        yield from self._lines


# Holds and the console ------------------------------------------------------------


def hold_fault() -> list[Fault]:
    name = FAMILIES["graph"](1).spec.instances[0].name
    return [Fault(name, "component_error", call=2)]


class ForegroundTerminal(io.StringIO):
    """A fake diagnostic terminal whose prompt can release the next input line."""

    def __init__(self) -> None:
        super().__init__()
        self.prompts: Queue[None] = Queue()
        self.finished = threading.Event()

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        written = super().write(text)
        if text == "awere> ":
            self.prompts.put(None)
        return written

    def input(self, *commands: str, tty: bool = True) -> io.TextIOBase:
        terminal = self

        class Input(io.TextIOBase):
            def isatty(self) -> bool:
                return tty

            def __iter__(self) -> Iterator[str]:
                for command in commands:
                    terminal.prompts.get(timeout=5)
                    yield command + "\n"
                terminal.finished.wait(5)

        return Input()

    def screen(self) -> str:
        return self.getvalue().replace("awere> \r       \r", "")


@pytest.mark.parametrize(
    "mode",
    ["short", "slow", "discovered", "pipe", "stderr pipe", "file", "json", "jsonl"],
)
def test_foreground_terminal_hint(
    mode: str,
    fake_start: Patch,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_start(run_id="20261218T000000-aaaaaaaa-my-run")
    terminal = ForegroundTerminal()
    stderr = io.StringIO() if mode == "stderr pipe" else terminal
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(sys, "stdin", terminal.input(tty=mode != "pipe"))
    if mode != "short":
        drive = runs.Run.drive

        async def slow(self, announce):
            await asyncio.sleep(0.06)
            return await drive(self, announce)

        monkeypatch.setattr(runs.Run, "drive", slow)
        monkeypatch.setattr(_foreground, "_RUN_HINT_SECONDS", 0.01)
    extra = ["--" + mode] if mode in {"json", "jsonl"} else []
    if mode == "file":
        commands = tmp_path / "commands"
        commands.touch()
        extra.extend(("--commands", str(commands)))
    args = run_args(tmp_path, "-n", "my-run", *extra)
    moved = tmp_path / "experiment with spaces"
    Path(args[3]).rename(moved)
    if mode == "discovered":
        monkeypatch.chdir(moved)
        del args[2:4]
    else:
        monkeypatch.chdir(tmp_path)
        args[3] = moved.name
    try:
        assert main(args) == 0
    finally:
        terminal.finished.set()
    if mode in {"slow", "discovered"}:
        location = f" -e '{moved}'" if mode == "slow" else ""
        assert terminal.getvalue() == (
            "my-run is running. Type pause, checkpoint or stop here,\n"
            "or follow it from another terminal: "
            f"awere read progress my-run --follow{location}\n"
        )
    else:
        assert stderr.getvalue() == ""
    if mode == "jsonl":
        assert [event["kind"] for event in events(capsys)] == ["started", "ended"]


def test_a_terminal_hold_repeats_the_prompt_after_an_answer(
    fake_start: Patch,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_start(faults=hold_fault())
    terminal = ForegroundTerminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    monkeypatch.setattr(sys, "stdin", terminal.input("bogus", "resume"))
    try:
        assert main(run_args(tmp_path)) == 0
    finally:
        terminal.finished.set()
    assert terminal.getvalue().count("awere> ") == 2
    assert terminal.screen() == ""
    text = capsys.readouterr().out
    assert "resume or stop on the console" in text
    assert "unknown command" in text and "resume: ok" in text


@pytest.mark.parametrize("end", ["timeout", "stop", "resume"])
def test_a_terminal_hold_erases_the_prompt_when_input_is_idle(
    end: str,
    fake_start: Patch,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    preset = {"preset": "unattended", "hold_timeout": 0.2} if end != "resume" else {}
    fake_start(faults=hold_fault(), **preset)
    terminal = ForegroundTerminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    monkeypatch.setattr(sys, "stdin", terminal.input())
    monkeypatch.setattr(_foreground, "_PROMPT_CHECK_SECONDS", 0.01)
    if end != "timeout":
        drive = runs.Run.drive

        async def outside_console(self, announce):
            def held(hold):
                announce(hold)
                if end == "stop":
                    asyncio.get_running_loop().call_soon(self.stop)
                else:
                    asyncio.create_task(self.resume())

            return await drive(self, held)

        monkeypatch.setattr(runs.Run, "drive", outside_console)
    document = _output.Output.document

    def check_screen(out, name, body, text):
        if name == "run":
            assert terminal.screen() == ""
        document(out, name, body, text)

    monkeypatch.setattr(_output.Output, "document", check_screen)
    try:
        assert main(run_args(tmp_path)) == (0 if end == "resume" else 1)
    finally:
        terminal.finished.set()
    assert terminal.getvalue().count("awere> ") == 1
    assert terminal.screen() == ""
    assert (
        f": {'succeeded' if end == 'resume' else 'stopped' if end == 'stop' else 'failed'}"
        in (capsys.readouterr().out)
    )


def test_a_hold_without_a_console_stops_the_attempt_and_reports_the_fix(
    fake_start: Patch,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_start(faults=hold_fault())
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert main(run_args(tmp_path, "--jsonl")) == 1
    found = events(capsys)
    assert [e["kind"] for e in found] == ["started", "held", "ended"]
    assert found[1]["console"] is False and found[1]["hold"]["resumable"] is True
    # A `hold` hold waits for ever and says nothing about a deadline.
    assert "timeout" not in found[1]["hold"]
    assert "hold_expired" not in found[1]["hold"]["reason"]["fix"]
    outcome = found[2]
    assert outcome["state"] == "failed" and outcome["hold"]["reason"]["fix"]
    # The end is not a user stop that nobody made.
    assert outcome["end"]["ends"][0]["condition"] == "failure"
    assert outcome["end"]["ends"][0]["outcome"] == "hold_abandoned"


def test_an_unattended_hold_expires_without_a_console(
    fake_start: Patch,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The hold of the `unattended` preset runs its time, then the attempt
    ends as failed with a failure-boundary checkpoint."""
    fake_start(faults=hold_fault(), preset="unattended", hold_timeout=0.2)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert main(run_args(tmp_path, "--jsonl")) == 1
    found = events(capsys)
    assert [e["kind"] for e in found] == ["started", "held", "ended"]
    ends = found[2]["end"]["ends"][0]
    assert found[2]["state"] == "failed"
    # `inspect` reads the stored hold with the wait in its reason.
    stored = runs.inspect(run_dir(tmp_path))
    (hold,) = stored.holds
    assert "unless it is resumed within 0.2 s" in hold.reason.fix
    text = _output.summary_text(stored)
    assert "unless it is resumed within 0.2 s" in text
    # The summary shows each instance's level from the attempt record.
    assert re.search(r"containment \w+: debug", text)
    # The hold says how long it waits, live and as recorded.
    assert found[1]["hold"]["timeout"] == 0.2
    for reason in (found[1]["hold"]["reason"], found[2]["hold"]["reason"]):
        assert "unless it is resumed within 0.2 s" in reason["fix"]
        assert "ends as failed (hold_expired)" in reason["fix"]
    assert ends["condition"] == "failure" and ends["outcome"] == "hold_expired"
    from awere.attempt.store import RunStore

    with RunStore(run_dir(tmp_path) / "store", read_only=True) as store:
        types = [r.record_type for _, r in store.read("R:attempt-1")]
        kinds = [
            r.payload["kind"]
            for _, r in store.read("R:attempt-1")
            if r.record_type == "run.checkpoint_published"
        ]
    assert "run.hold_expired" in types and kinds == ["failure_boundary"]


def test_the_report_shows_the_standard_error_tail_of_a_failed_host(
    tmp_path: Path,
) -> None:
    """The attempt directory is wiped, so the report is where the cause is."""
    import asyncio
    import dataclasses

    from awere.cli import output as _output

    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name

    async def result() -> runs.RunResult:
        pool = make_pool(scenario, faults=hold_fault())
        live = await live_run(
            tmp_path / "r", scenario, pool, overrides={name: {"retry": "none"}}
        )
        async with live:
            await live.drive()
            return await live.finish()

    outcome = asyncio.run(result())
    from awere.base.generated import host_protocol_1 as wire
    from awere.runs.values import failure_of

    failure = failure_of(
        wire.FailureBody(class_="host_lost", finder="host", message="gone")
    )
    lines = [f"line {n}" for n in range(30)]
    logged = dataclasses.replace(
        outcome,
        failures={name: failure},
        logs={name: (runs.HostLog(1, "", "\n".join(lines)),)},
    )
    text = _output.result_text("R", logged)
    assert "evidence record" in text and "across all attempts" not in text
    assert "across all attempts" in _output.result_text(
        "R", logged, multiple_attempts=True
    )
    assert "batches" not in text
    assert f"standard error of {name}" in text and "exit status 1" in text
    assert "    line 29" in text and "    line 9\n" not in text + "\n"  # the last 20
    document = _output.result_doc("R", logged)
    assert document["logs"] == {name: {"exit_status": 1, "stderr_tail": lines[-20:]}}
    # A run that went on after a retry says so, counting the hosts after the first.
    retried = dataclasses.replace(
        logged, state="succeeded", logs={name: (runs.HostLog(1, "", ""),) * 2}
    )
    assert f"  {name} failed once and was retried: host_lost: gone" in (
        _output.result_text("R", retried)
    )


def test_the_report_shows_the_failed_hosts_log_not_a_later_hosts(
    tmp_path: Path,
) -> None:
    """After a failure-boundary checkpoint the latest host of the instance
    is the catch-up relaunch; the report shows the failed host's stored log."""
    import asyncio
    import dataclasses

    from awere.cli import output as _output

    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name

    async def result() -> runs.RunResult:
        pool = make_pool(scenario, faults=hold_fault())
        live = await live_run(
            tmp_path / "r", scenario, pool, overrides={name: {"retry": "none"}}
        )
        async with live:
            await live.drive()
            return await live.finish()

    outcome = asyncio.run(result())
    assert outcome.hold is not None and outcome.hold.instance == name
    from awere.base.generated import host_protocol_1 as wire
    from awere.runs.values import failure_of

    logged = dataclasses.replace(
        outcome,
        failures={
            name: failure_of(
                wire.FailureBody(class_="host_lost", finder="host", message="gone")
            )
        },
        logs={name: (runs.HostLog(0, "", "diagnostic: count=1"),)},
        hold=dataclasses.replace(outcome.hold, log=("crash one", "crash two")),
    )
    text = _output.result_text("R", logged)
    assert "    crash two" in text and "count=1" not in text
    document: Any = _output.result_doc("R", logged)
    assert document["logs"][name]["stderr_tail"] == ["crash one", "crash two"]


def test_a_hold_is_resumed_from_the_console(
    fake_start: Patch,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_start(faults=hold_fault())
    monkeypatch.setattr(sys, "stdin", Console(monkeypatch, "resume\n"))
    assert main(run_args(tmp_path, "--jsonl")) == 0
    found = events(capsys)
    assert [e["kind"] for e in found] == ["started", "held", "resumed", "ended"]
    assert found[1]["console"] is True
    assert found[2] == {"kind": "resumed", "command": "resume"}
    assert found[3]["state"] == "succeeded" and "hold" not in found[3]


def test_a_hold_is_ended_from_the_console(
    fake_start: Patch,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_start(faults=hold_fault())
    monkeypatch.setattr(sys, "stdin", Console(monkeypatch, "stop\n"))
    assert main(run_args(tmp_path)) == 1
    text = capsys.readouterr().out
    assert "resume or stop on the console" in text
    assert "stop: ok" in text and text.count(": stopped") == 1
    assert "the run ended after the hold" in text


def test_a_file_of_commands_controls_the_attempt(
    fake_start: Patch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_start(paused=True)
    commands = tmp_path / "commands.txt"
    commands.write_text(
        "# a comment\n\ncheckpoint\nbogus now\nresume\n", encoding="utf-8"
    )
    assert main(run_args(tmp_path, "--commands", str(commands), "--jsonl")) == 0
    found = events(capsys)
    assert [e["kind"] for e in found] == [
        "started",
        "checkpoint_published",
        "command_applied",
        "resumed",
        "ended",
    ]
    checkpoint, unknown, resumed = found[1:4]
    assert checkpoint["checkpoint"]["kind"] == "on_demand"
    assert unknown["ok"] is False and "pause, resume" in unknown["error"]
    assert resumed == {"kind": "resumed", "command": "resume"}
    assert found[4]["state"] == "succeeded"


def test_stop_now_and_a_refused_command_are_reported(
    fake_start: Patch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_start(paused=True)
    commands = tmp_path / "commands.txt"
    commands.write_text("resume\nresume\nstop --now\n", encoding="utf-8")
    status = main(run_args(tmp_path, "--commands", str(commands), "--jsonl"))
    found = events(capsys)
    refusals = [e for e in found if e["kind"] == "command_applied" and not e["ok"]]
    assert all(e["refusal"]["code"] for e in refusals)
    assert found[-1]["state"] in {"stopped", "succeeded"}
    assert status == (0 if found[-1]["state"] == "succeeded" else 1)


def test_a_console_that_ends_while_the_attempt_is_paused_stops_it(
    fake_start: Patch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reaching the end of a command file while paused stops the attempt."""
    fake_start(paused=True)
    commands = tmp_path / "commands.txt"
    commands.write_text("pause\n", encoding="utf-8")
    result: list[int] = []
    worker = threading.Thread(
        target=lambda: result.append(
            main(run_args(tmp_path, "--commands", str(commands), "--jsonl"))
        ),
        daemon=True,
    )
    worker.start()
    worker.join(60)
    assert not worker.is_alive(), "the CLI waits for ever on a paused attempt"
    found = events(capsys)
    assert [e["kind"] for e in found] == [
        "started",
        "command_applied",
        "console_closed",
        "ended",
    ]
    assert found[2] == {"kind": "console_closed", "state": "paused", "action": "stop"}
    assert found[3]["state"] == "stopped"
    assert found[3]["end"]["ends"][0]["condition"] == "user_stop"
    assert result == [1]


def test_a_cut_is_shown_in_seconds_or_ticks_and_never_fails() -> None:
    cut = {
        "kind": "single",
        "time": 3_000_000_000,
        "components": {
            "b": {"tau": [3_500_000_000, 2]},
            "a": {"tau": [3_000_000_000, 0]},
            "c": {"tau": None},
        },
    }
    assert _output.cut_text(cut, 10**9) == (
        "single at 3 s (a 3 s; b 3.5 s, microstep 2; c infinity)"
    )
    assert "a 3000000000 ticks" in _output.cut_text(cut, None)
    mixed = {"kind": "mixed", "components": {"a": {"tau": [1, 0]}}}
    assert _output.cut_text(mixed, 2) == "mixed (a 0.5 s)"
    odd = {"unexpected": [1]}
    assert _output.cut_text(odd, 10**9) == '{"unexpected": [1]}'


def test_a_commands_file_that_cannot_be_read_is_refused_before_the_start(
    fake_start: Patch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_start()
    assert main(run_args(tmp_path, "--commands", str(tmp_path / "none.txt"))) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "refused [engineering] commands_unreadable" in captured.err
    assert "stopped:" in captured.err and "fix:" in captured.err
    assert list((experiment(tmp_path) / ".awere" / "runs").iterdir()) == []


def test_read_trajectory_folds_the_journals_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`read trajectory` streams every part and the end from one fold of each
    attempt's journal (it folded once per part and once more for the end), and
    prints what the parts read one by one give."""
    import asyncio

    from awere.attempt import trajectory_stream
    from awere.cli.read import PARTS

    scenario = FAMILIES["population"](3)
    root = tmp_path / "r"

    async def finish() -> None:
        live = await live_run(root, scenario, make_pool(scenario))
        async with live:
            assert await live.drive() is None

    asyncio.run(finish())
    with runs.open_run(root) as history:
        expected: list[dict[str, Any]] = [
            {"part": "component_ends" if p == "ends" else p, "record": r.to_json()}
            for p in ("batches", *PARTS)
            for r in history.iter_trajectory(p)
        ]
        end = history.end()
        attempts = len(history.attempts())
    expected.append(
        {"part": "run_end", "record": None if end is None else end.to_json()}
    )
    folds = 0
    replay = trajectory_stream.replay_attempt

    def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal folds
        folds += 1
        return replay(*args, **kwargs)

    monkeypatch.setattr(trajectory_stream, "replay_attempt", counted)
    arguments = ["read", "trajectory", "--path", str(root), "--batches", "--jsonl"]
    assert main(arguments) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [
        {"part": line["part"], "record": line["record"]} for line in lines
    ] == json.loads(json.dumps(expected))
    assert len(expected) > 10 and folds == attempts, (folds, attempts)
    folds = 0
    assert main([*arguments, "--follow"]) == 0
    followed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert followed[:-1] == lines
    assert followed[-1]["format"] == "awere.cli.ended"
    assert folds == attempts
    with runs.open_run(root) as history:
        expected_digest = history.trajectory().digest()
    assert main(["read", "trajectory", "--path", str(root), "--digest"]) == 0
    assert (
        capsys.readouterr().out.strip() == f"trajectory digest: {expected_digest[:19]}"
    )
    assert main(["read", "trajectory", "--path", str(root), "--json"]) == 64
    for mode in (["--json"], ["--jsonl"]):
        folds = 0
        assert main(["read", "trajectory", "--path", str(root), "--digest", *mode]) == 0
        (line,) = capsys.readouterr().out.splitlines()
        found = json.loads(line)
        check_document(found)
        assert found == {
            "format": "awere.cli.trajectory-digest",
            "version": 1,
            "run_id": "R",
            "lineage": False,
            "ended": True,
            "digest": expected_digest,
        }
        assert folds == attempts
    for incompatible in ("--batches", "--follow"):
        assert (
            main(["read", "trajectory", "--path", str(root), "--digest", incompatible])
            == 64
        )
        assert "--digest cannot be combined" in capsys.readouterr().err


def test_inspect_shows_the_stored_standard_error_of_a_held_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The log outlives the attempt directory, in the store."""
    import asyncio

    from awere.attempt.hosts import HostLog

    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name
    pool: Any = make_pool(scenario, faults=hold_fault())
    pool.logs[name] = HostLog(1, ("boom happened", "second line"))

    async def hold() -> None:
        live = await live_run(
            tmp_path / "r", scenario, pool, overrides={name: {"retry": "none"}}
        )
        async with live:
            assert await live.drive() is not None

    asyncio.run(hold())
    assert main(["read", "summary", "--path", str(tmp_path / "r"), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["format"] == "awere.cli.summary"
    (hold_document,) = [h for h in document["holds"] if h is not None]
    assert hold_document["log"] == ["boom happened", "second line"]
    assert "stored with failure record" in hold_document["reason"]["fix"]
    assert main(["read", "summary", "--path", str(tmp_path / "r")]) == 0
    text = capsys.readouterr().out
    assert "boom happened" in text and "second line" in text


def test_the_reference_lists_every_exit_status() -> None:
    """The CLI reference lists every framework exit status."""
    reference = Path(__file__).parents[2] / "docs/_tools/reference_text/awere.md.in"
    table = reference.read_text().partition("## Exit status")[2].partition("\n## ")[0]
    listed = {int(row) for row in re.findall(r"^\| (\d+) \|", table, re.M)}
    statuses = {
        getattr(_output, name) for name in dir(_output) if name.startswith("EXIT_")
    }
    assert listed == statuses


def test_a_keyboard_interrupt_ends_with_130(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    async def interrupted(*_args: object, **_kwargs: object) -> runs.Run:
        raise KeyboardInterrupt

    monkeypatch.setattr(operations, "begin_start", interrupted)
    assert main(run_args(tmp_path)) == 130
    assert "interrupted" in capsys.readouterr().err


# Arguments, refusals and statuses -------------------------------------------------


def test_usage_errors_exit_64_and_help_exits_0(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([]) == 64
    assert main(["plan"]) == 64
    assert main(["run", "spec.json"]) == 2  # no experiment discovered
    assert main(["run", "-e", "exp"]) == 64  # no spec
    assert main(["read", "summary"]) == 64  # neither RUN -e DIR nor --path
    assert main(["run", "--plan", "spec.json", "--seed", "x"]) == 64
    assert "usage:" in capsys.readouterr().err
    assert main(["--help"]) == 0
    assert main(["component", "check", "--help"]) == 0


def test_credentials_and_keys_are_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.localrun.credentials import credential_values
    from tests.unit.test_credentials import IDENTIFIER, credential_plan

    planned = credential_plan()
    lock = planned.lock
    assert lock is not None

    async def start(
        _spec: object,
        _run_dir: object,
        *,
        options: runs.AttemptOptions,
        **_ignored: object,
    ) -> runs.Run:
        # The real start validates a lock before resolving environment bindings.
        # This fake supplies the lock with the credential under test.
        credential_values(lock, options.credentials or {})
        raise AssertionError("the missing credential must refuse before starting")

    monkeypatch.setattr(operations, "start", start)
    arguments = run_args(tmp_path)
    monkeypatch.delenv("AWERE_TEST_MISSING", raising=False)
    assert main([*arguments, "--credential", f"{IDENTIFIER}=AWERE_TEST_MISSING"]) == 2
    err = capsys.readouterr().err
    assert "credential_unavailable" in err and "--credential" in err
    assert "AWERE_TEST_MISSING" not in err
    assert main([*arguments, "--credential", "S"]) == 64
    assert main([*arguments, "--credential", "s=A", "--credential", "s=B"]) == 64
    monkeypatch.setenv("AWERE_TEST_KEY", "5e" * 32)
    read = ["read", "summary", "--path", str(tmp_path)]
    assert main([*read, "--key", "AWERE_TEST_MISSING", "--json"]) == 2
    document = json.loads(capsys.readouterr().out)
    assert document["format"] == "awere.cli.refusal"
    assert document["refusals"][0]["code"] == "key_unavailable"
    assert "5e5e" not in json.dumps(document)
    assert main([*read, "--key", "AWERE_TEST_KEY"]) == 2
    assert "run_invalid" in capsys.readouterr().err


def test_a_refusal_prints_stopped_why_fix_and_the_class(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = tmp_path / "spec.json"
    spec.write_text(
        '{"format": "awere.run-spec", "version": 1, "options": {"isolation": "debug"}}',
        encoding="utf-8",
    )
    assert main(["run", str(spec), "-e", str(experiment(tmp_path))]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert lines[0] == "refused [validity] document_invalid"
    assert [line.split(":")[0].strip() for line in lines[1:4]] == [
        "stopped",
        "why",
        "fix",
    ]
    assert main(["run", str(spec), "-e", str(experiment(tmp_path)), "--json"]) == 2
    document = json.loads(capsys.readouterr().out)
    assert document["format"] == "awere.cli.refusal" and document["version"] == 1
    refusal = document["refusals"][0]
    assert refusal["class"] == "validity" and refusal["pointer"].startswith("/")


def test_force_colour_marks_run_status_and_keeps_table_alignment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    spec = tmp_path / "empty.json"
    spec.write_text(
        json.dumps(
            {
                "format": "awere.run-spec",
                "version": 1,
                "components": {},
                "instances": {},
                "connections": [],
                "options": {"isolation": "debug"},
            }
        )
    )
    directory = str(experiment(tmp_path))
    run = ["run", str(spec), "-e", directory]
    assert main([*run, "--name", "failed"]) == 0
    assert "run failed: succeeded\n" in capsys.readouterr().out
    name = "longer-failed-name"
    assert main([*run, "--name", name]) == 0
    capsys.readouterr()

    command = ["list", "-e", directory]
    assert main(command) == 0
    plain = capsys.readouterr().out
    assert "\x1b" not in plain
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("NO_COLOR", "")
    assert main(command) == 0
    coloured = capsys.readouterr().out
    assert re.sub(r"\x1b\[\d+m", "", coloured) == plain
    assert "  \x1b[1mNAME" in coloured
    assert "  failed" in coloured
    assert f"  {name}" in coloured
    assert coloured.count("\x1b[32msucceeded\x1b[0m") == 2
    assert "\x1b[31m" not in coloured
    assert main([*run, "--name", "another-failed"]) == 0
    assert "run another-failed: \x1b[32msucceeded\x1b[0m\n" in capsys.readouterr().out
    assert main(["read", "progress", "failed", "-e", directory]) == 0
    assert re.match(
        r"\x1b\[2m\d{8}T\d{6}-\w{8}-failed\x1b\[0m:", capsys.readouterr().out
    )


@pytest.mark.parametrize("terminal", ["stdout", "stderr"])
def test_colour_respects_each_stream_and_no_colour(
    terminal: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(getattr(sys, terminal), "isatty", lambda: True)
    path = experiment(tmp_path)
    schema = Path(__file__).parents[2] / "spec/schema/awere/schemas/cli-1.0.json"
    assert main(["schema", "check", str(schema)]) == 0
    checked = capsys.readouterr()
    assert ("\x1b[32mok\x1b[0m:" in checked.out) == (terminal == "stdout")
    assert ("\x1b[2msha256:" in checked.out) == (terminal == "stdout")
    command = ["run", "missing", "-e", str(path)]
    assert main(command) == 2
    refused = capsys.readouterr()
    assert ("\x1b[31mrefused\x1b[0m" in refused.err) == (terminal == "stderr")
    assert ("  \x1b[1mfix:" in refused.err) == (terminal == "stderr")

    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("NO_COLOR", "0")
    assert main(command) == 2
    assert "\x1b" not in capsys.readouterr().err
    assert main(["schema", "check", str(schema)]) == 0
    assert "\x1b" not in capsys.readouterr().out


@pytest.mark.parametrize("flag", ["--json", "--jsonl"])
def test_json_modes_disable_colour_even_when_forced(
    flag: str,
    fake_start: Patch,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    fake_start()
    assert main(run_args(tmp_path, flag)) == 0
    captured = capsys.readouterr()
    assert "\x1b" not in captured.out + captured.err
    records = [json.loads(line) for line in captured.out.splitlines()]
    assert records[-1]["state"] == "succeeded"


def test_an_unexpected_error_is_an_internal_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(operations, "begin_start", broken)
    assert main(run_args(tmp_path)) == 70
    assert "internal error: RuntimeError: boom" in capsys.readouterr().err


def test_conformance_reports_map_to_exit_statuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class Report:
        def __init__(self, ok: bool) -> None:
            self.ok = ok

        def to_json(self) -> dict[str, object]:
            return {"ok": self.ok}

        def format(self, verbose: bool = False, **kwargs: object) -> str:
            return f"report ok={self.ok}"

    import awere.component_conformance as component
    import awere.protocol_conformance as protocol
    from awere.protocol_conformance.runner import FAIL, CaseResult, ProtocolReport

    seen: dict[str, Any] = {}

    def suite(setup: Any, **options: Any) -> ProtocolReport:
        seen.update(command=setup.command, **options)
        return ProtocolReport(
            setup.command,
            [CaseResult("a/b", "S5 5.16", "must", FAIL)] if options["case"] else [],
        )

    monkeypatch.setattr(protocol, "run_suite", suite)
    assert (
        main(["protocol", "check", "--command", "my-host --fast", "--bundle", "probe"])
        == 0
    )
    assert seen["command"] == ("my-host", "--fast") and seen["case"] == []
    assert (
        main(
            [
                "protocol",
                "check",
                "--command",
                "h",
                "--bundle",
                "p",
                "--case",
                "a/b",
                "--json",
            ]
        )
        == 1
    )
    # There is no default host and no default probe: both are named.
    assert main(["protocol", "check", "--bundle", "p"]) == 64
    assert main(["protocol", "check", "--command", "h"]) == 64
    document = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert document == {
        "format": "awere.cli.conformance",
        "version": 1,
        "suite": "protocol",
        "ok": False,
        "report": ProtocolReport(
            ("h",), [CaseResult("a/b", "S5 5.16", "must", FAIL)]
        ).to_json(),
    }
    assert seen["case"] == ["a/b"]

    package = tmp_path / "package"
    package.mkdir()
    (package / "m.py").write_text("x = 1\n")
    write_package(package, manifest([], entry="m:C"), host=["host"])
    scenario = tmp_path / "scenario.json"
    scenario.write_text("{}", encoding="utf-8")
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        component,
        "check_package",
        lambda p, **o: calls.append(("package", p, "command" in o)) or Report(True),
    )
    monkeypatch.setattr(
        component,
        "check_scenario_file",
        lambda p, **o: (
            calls.append(("scenario", o["subjects"], "command" in o)) or Report(False)
        ),
    )
    assert main(["component", "check", str(package)]) == 0
    assert (
        main(
            [
                "component",
                "check",
                str(scenario),
                "--subject",
                "a",
                "--subject",
                "b",
            ]
        )
        == 1
    )
    assert calls == [
        ("package", package, False),
        ("scenario", ["a", "b"], False),
    ]
    assert main(["component", "check", str(package), "--subject", "a"]) == 2
    assert "conformance_unusable" in capsys.readouterr().err
    assert main(["component", "check", str(tmp_path / "none")]) == 2
    assert "does not exist" in capsys.readouterr().err


from examples.__main__ import example_source, pack_tree  # noqa: E402
from tests.support.releases import pool_from_releases  # noqa: E402


def test_run_reads_the_schemas_of_the_experiments_pool(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Planning resolves schemas from built-ins and the experiment's schema pool."""
    example = tmp_path / "example"
    pack_tree(example_source("turn-based"), example)
    spec = example / "run-spec.json"
    release = example / "build"
    assert main(["run", str(spec), "-e", str(experiment(tmp_path)), "--json"]) == 2
    refusals = json.loads(capsys.readouterr().out)["refusals"]
    assert {r["code"] for r in refusals} == {"schema_unresolved"}
    assert all("install the release" in r["fix"] for r in refusals)
    command = ["run", str(spec), "-e", str(experiment(tmp_path))]
    pool_from_releases(experiment(tmp_path) / ".awere" / "schemas", [release])
    capsys.readouterr()
    assert main([*command, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["format"] == "awere.cli.run"


def test_run_tells_an_invalid_schema_document_from_a_missing_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An invalid document never enters the pool; a pool document changed after its
    import is reported as invalid, with its pointer, not as missing."""
    example = tmp_path / "example"
    pack_tree(example_source("turn-based"), example)
    spec = example / "run-spec.json"
    release = example / "build"
    document = release / "schemas" / "turn-based.observation" / "1.0.json"
    original = document.read_text()
    broken = json.loads(original)
    broken["types"]["Bad"] = {"type": "enum", "values": [""]}
    document.write_text(json.dumps(broken))
    study = str(experiment(tmp_path))
    assert main(["release", "check", str(release), "--json"]) == 2
    (refused,) = json.loads(capsys.readouterr().out)["refusals"]
    assert refused["code"] == "schema_invalid"
    document.write_text(original)
    pool_from_releases(Path(study) / ".awere" / "schemas", [release])
    capsys.readouterr()
    pooled = Path(study) / ".awere" / "schemas" / "turn-based.observation" / "1.0.json"
    pooled.chmod(0o644)
    pooled.write_text(json.dumps(broken))
    assert main(["run", str(spec), "-e", study, "--json"]) == 2
    refusals = json.loads(capsys.readouterr().out)["refusals"]
    (invalid,) = [r for r in refusals if r["code"] == "schema_invalid"]
    assert invalid["pointer"] == "/types/Bad/values"
    assert "turn-based.observation" in invalid["stopped"]
    assert "/types/Bad/values" in invalid["why"]
    assert "correct the schema document" in invalid["fix"]
    assert not [r for r in refusals if r["code"] == "schema_unresolved"]
    # The text form names the pointer too.
    assert main(["run", str(spec), "-e", study]) == 2
    assert "schema_invalid" in capsys.readouterr().err


def test_the_weaker_setting_of_an_unencrypted_export_is_a_line_not_a_python_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import warnings

    from awere.cli.exchange_commands import weaker_settings
    from awere.cli.output import Output
    from awere.values.recording import WeakerSettingWarning

    with weaker_settings(Output("text")):
        warnings.warn("weaker-than-default data handling applied", WeakerSettingWarning)
    shown = capsys.readouterr().err
    assert shown == "awere: warning: weaker-than-default data handling applied\n"


@pytest.mark.parametrize("mode", ["json", "jsonl"])
def test_the_weaker_setting_of_an_unencrypted_export_is_a_notice_in_json_modes(
    capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    import json
    import warnings

    from awere.cli.exchange_commands import weaker_settings
    from awere.cli.output import Output
    from awere.values.recording import WeakerSettingWarning

    with weaker_settings(Output("json") if mode == "json" else Output("jsonl")):
        warnings.warn("weaker-than-default data handling applied", WeakerSettingWarning)
    captured = capsys.readouterr()
    assert captured.out == ""
    (line,) = captured.err.splitlines()
    document = json.loads(line)
    check_document(document)
    assert document["notices"] == [
        {
            "code": "weaker_setting_applied",
            "message": "weaker-than-default data handling applied",
            "subjects": [],
        }
    ]


def test_a_document_has_the_version_the_spec_table_gives_it() -> None:
    """Every S11 document declares the first-release baseline."""
    from awere.cli.output import DOCUMENT_PREFIX, document
    from tests.support.cli_documents import versions

    table = versions()
    assert set(table.values()) == {1}
    for format_, version in table.items():
        name = format_.removeprefix(DOCUMENT_PREFIX)
        assert document(name, {})["version"] == version


def test_experiment_export_key_help_distinguishes_runs_and_imported_sources(
    capsys: pytest.CaptureFixture[str],
) -> None:
    texts: dict[str, str] = {}
    for unit in ("run", "experiment"):
        assert main(["export", unit, "--help"]) == 0
        texts[unit] = " ".join(capsys.readouterr().out.split())
    assert "seals newly written run exports" in texts["experiment"]
    assert "imported sources retain their original protection" in texts["experiment"]
    assert "imported sources" not in texts["run"]
    assert "encrypts the output" in texts["run"]


def _failure(**members: Any) -> runs.Failure:
    from awere.base.generated import host_protocol_1 as wire
    from awere.runs.values import failure_of

    return failure_of(wire.FailureBody(**members))


def test_a_failure_is_the_record_of_s5_5_12_without_absent_members() -> None:
    """`failures` hold the S5 5.12 names, a nested `call`, and no `null`."""
    from awere.base.generated import host_protocol_1 as wire

    minimal = _failure(class_="host_lost", finder="framework", message="gone")
    assert _output.failure_doc(minimal) == {
        "class": "host_lost",
        "finder": "framework",
        "message": "gone",
        "conditions": [],
    }
    full = _failure(
        class_="component_error",
        finder="host",
        message="boom",
        code="E1",
        detail="Traceback ...",
        component_diagnosis={"reason": "x", "extra": None},
        call=wire.CallReference(kind="advance", execution="e-1"),
    )
    assert _output.failure_doc(full) == {
        "class": "component_error",
        "finder": "host",
        "message": "boom",
        "conditions": [],
        "code": "E1",
        "detail": "Traceback ...",
        "component_diagnosis": {"reason": "x", "extra": None},
        "call": {"kind": "advance", "execution": "e-1"},
    }
    initialize = _failure(
        class_="launch_failure",
        finder="launcher",
        message="no host",
        call=wire.CallReference(kind="initialize"),
    )
    assert _output.failure_doc(initialize)["call"] == {"kind": "initialize"}


def test_run_and_event_documents_write_typed_failures(tmp_path: Path) -> None:
    """Run and event documents keep the `null` members of a typed failure diagnosis."""
    import asyncio
    import dataclasses

    scenario = FAMILIES["graph"](1)
    name = scenario.spec.instances[0].name

    async def result() -> runs.RunResult:
        pool = make_pool(scenario, faults=hold_fault())
        live = await live_run(
            tmp_path / "r", scenario, pool, overrides={name: {"retry": "none"}}
        )
        async with live:
            await live.drive()
            return await live.finish()

    outcome = asyncio.run(result())
    failure = _failure(
        class_="component_error",
        finder="host",
        message="boom",
        component_diagnosis={"cause": None, "n": 1},
    )
    logged = dataclasses.replace(outcome, failures={name: failure})
    body = _output.result_doc("R", logged)
    run = _output.document("run", body)
    event = _output.document("event", {"kind": "ended", **body})
    assert run["version"] == event["version"] == 1
    for document in (run, event):
        check_document(document)
        assert document["failures"] == {
            name: {
                "class": "component_error",
                "finder": "host",
                "message": "boom",
                "component_diagnosis": {"cause": None, "n": 1},
                "conditions": [],
            }
        }
    old = {"failure_class": "host_lost", "finder": "host", "message": "m", "call": None}
    with pytest.raises(AssertionError):
        check_document({**run, "failures": {name: old}})
    with pytest.raises(AssertionError):
        check_document(
            {**run, "failures": {name: {"class": "x", "finder": "host", "message": ""}}}
        )


def test_the_cli_schema_types_the_conformance_report_cuts_and_engineering() -> None:
    """`Conformance.report`, `CheckpointInfo.cut` and `Attempt.engineering` are
    typed, so a wrong member or value is not valid."""
    ok = {
        "format": "awere.cli.conformance",
        "version": 1,
        "suite": "protocol",
        "ok": True,
        "report": {
            "format": "awere.protocol-conformance-report",
            "version": 1,
            "protocol": "1.0",
            "command": ["host"],
            "ok": True,
            "counts": {"fail": 0, "pass": 1, "skip": 0, "warn": 0},
            "message_kinds_exchanged": ["hello"],
            "cases": [],
        },
    }
    check_document(ok)
    with pytest.raises(AssertionError):
        check_document({**ok, "report": {**ok["report"], "extra": 1}})  # type: ignore[dict-item]
    with pytest.raises(AssertionError):
        check_document({**ok, "suite": "component"})  # a protocol report is not one
    with pytest.raises(AssertionError):
        check_document({**ok, "report": {"ok": True}})

    cut = {
        "kind": "mixed",
        "time": None,
        "components": {"a": {"tau": [0, 1], "busy_until": None, "status": "idle"}},
    }
    checkpoint = {
        "name": "c",
        "content_digest": "sha256:" + "0" * 64,
        "kind": "on_demand",
        "attempt": "a1",
        "sequence": 1,
        "cut": cut,
    }
    attempt = {
        "id": "a1",
        "number": 1,
        "state": "succeeded",
        "start": {},
        "tags": [],
        "engineering": {"workers": 4, "eager_advance": "threshold", "delta_min": "1/2"},
        "hosts": [],
        "outputs": [],
    }
    summary = {
        "format": "awere.cli.summary",
        "version": 1,
        "protect_data": False,
        "kind": "run_directory",
        "run_id": "r",
        "lock_digest": "sha256:" + "0" * 64,
        "state": "succeeded",
        "holds": [],
        "attempts": [attempt],
        "checkpoints": [checkpoint],
        "tags": [],
        "notices": [],
    }
    check_document(summary)
    bad_cut = {**checkpoint, "cut": {**cut, "kind": "other"}}
    with pytest.raises(AssertionError):
        check_document({**summary, "checkpoints": [bad_cut]})
    bad_engineering = {
        **attempt,
        "engineering": {"workers": 0, "eager_advance": "never"},
    }
    with pytest.raises(AssertionError):
        check_document({**summary, "attempts": [bad_engineering]})


# The members of a `run.network` intent or settlement that the test does not set.
_SETTLEMENT: dict[str, object] = {
    "source_execution": None,
    "t": 0,
    "authority": None,
    "source_mode": "recorded",
    "credential": None,
    "visibility": "full",
    "request": None,
    "response": None,
    "outcome": None,
    "code": None,
    "resolved": True,
    "address": None,
    "wall": [0, 0],
    "charge": None,
    "bytes": {"request": 0, "response": 0},
}


@pytest.mark.parametrize("named_network", [None, 17, 18, 99])
def test_reports_derive_network_conditions_for_every_failed_call(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], named_network: int | None
) -> None:
    import asyncio
    import dataclasses

    from awere.attempt.records import FAILURE, NETWORK, Record
    from awere.attempt.store import RunStore
    from awere.runs.network import conditions
    from tests.support.run_fakes import fake_lock

    scenario = FAMILIES["graph"](1)
    first, *others = scenario.spec.instances
    spec = dataclasses.replace(
        scenario.spec, instances=(dataclasses.replace(first, routes=True), *others)
    )
    scenario = dataclasses.replace(scenario, spec=spec)
    lock = fake_lock(spec, network={"routes": {"api.test": {"target": "real"}}})
    name = first.name
    root = tmp_path / "r"

    async def failed() -> runs.RunResult:
        live = await live_run(
            root,
            scenario,
            make_pool(scenario, faults=hold_fault()),
            overrides={name: {"retry": "none"}},
            lock=lock,
        )
        async with live:
            await live.drive()
            return await live.finish()

    outcome = asyncio.run(failed())
    with RunStore(root / "store") as store:
        attempt = store.attempts()[-1][0]
        failure = [
            r.payload for _, r in store.read(attempt) if r.record_type == FAILURE
        ][-1]
        execution = cast(
            str, cast(Mapping[str, object], failure["position"])["failed_execution"]
        )
        # Settlements can follow the failure while the execution drains. Include a
        # condition after a destination reply, plus unrelated calls and an intent.
        records = [
            {
                "phase": "settled",
                "recording_entry": None,
                "source": name,
                "execution": execution,
                "network": 7,
                "code": "route_limit",
                "outcome": "denied",
                "route": "api.test",
            },
            {
                "phase": "settled",
                "recording_entry": None,
                "source": name,
                "execution": execution,
                "network": 8,
                "code": "timeout",
                "outcome": "timeout",
                "route": "api.test",
            },
            {
                "phase": "intent",
                "source": name,
                "execution": execution,
                "network": 9,
                "source_mode": "live",
                "authority": "https://api.test:443",
                "resolved": None,
                "wall": [0, None],
                "route": "api.test",
            },
            {
                "phase": "settled",
                "recording_entry": None,
                "source": name,
                "execution": "other",
                "network": 10,
                "code": "other_call",
                "route": "api.test",
            },
        ]
        diagnosed = {
            **failure,
            "position": {
                **cast(Mapping[str, object], failure["position"]),
                "failed_execution": "diagnosed",
            },
            "code": "network_condition",
            "diagnosis": {"network": named_network, "code": "timeout"},
        }
        diagnosed_records = [
            {**p, "execution": "diagnosed", "network": cast(int, p["network"]) + 10}
            for p in records[:2]
        ]
        store.append(attempt, [Record(FAILURE, diagnosed)])
        store.append(
            attempt,
            [
                Record(NETWORK, {**_SETTLEMENT, **p})
                for p in records + diagnosed_records
            ],
        )
    expected = [
        {"network": 7, "code": "route_limit", "route": "api.test"},
        {"network": 8, "code": "timeout", "route": "api.test"},
    ]
    summary = runs.inspect(root)
    assert len(summary.failed_calls) == 2
    assert summary.failed_calls[0]["conditions"] == expected
    assert (
        _output.plain(_output.summary_doc(summary))["failed_calls"][0]["conditions"]
        == expected
    )
    assert main(["read", "summary", "--path", str(root)]) == 0
    text = capsys.readouterr().out
    marked = [line for line in text.splitlines() if "← named by the failure" in line]
    assert len(marked) == (1 if named_network in (17, 18) else 0)
    if marked:
        assert f"network {named_network};" in marked[0]
    assert "network 7; route api.test ←" not in text
    assert "network 7" in text and "route_limit" in text and "route api.test" in text
    assert main(["read", "summary", "--path", str(root), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    check_document(document)
    assert document["failed_calls"] == _output.plain(summary.failed_calls)
    assert "← named by the failure" not in json.dumps(document, ensure_ascii=False)
    found = _failure(class_="host_lost", finder="framework", message="gone")
    found = dataclasses.replace(
        found,
        code="network_condition",
        diagnosis={"network": named_network, "code": "timeout"},
        execution="diagnosed",
        conditions=conditions(diagnosed_records, name, "diagnosed"),
    )
    reported = dataclasses.replace(outcome, failures={name: found})
    assert _output.plain(_output.result_doc("R", reported))["failures"][name][
        "conditions"
    ] == [{**c, "network": cast(int, c["network"]) + 10} for c in expected]
    text = _output.result_text("R", reported)
    assert "timeout; network 18; route api.test" in text
    marked = [line for line in text.splitlines() if "← named by the failure" in line]
    assert len(marked) == (1 if named_network in (17, 18) else 0)
    if marked:
        assert f"network {named_network};" in marked[0]
    # An arbitrary component diagnosis is not a network_condition claim.
    other = dataclasses.replace(found, code="custom", diagnosis={"network": 18})
    assert "← named by the failure" not in _output.result_text(
        "R", dataclasses.replace(outcome, failures={name: other})
    )


def test_view_data_keeps_null_members_and_a_gap_keeps_null_data() -> None:
    for data in ({"a": None, "nested": [{"b": None}]}, None):
        body = {
            "instance": "world",
            "format_name": "frame",
            "format_version": 1,
            "position": {
                "attempt": "r:attempt-1",
                "commit": 1,
                "t": 0,
                "microstep": 0,
                "sequence": 1,
            },
            "sync": data is not None,
            "gap": 1,
            "data": data,
        }
        document = _output.document("views", body)
        check_document(document)
        assert "data" in document and document["data"] == data


def test_the_cli_schema_checks_view_positions_and_progress_counters() -> None:
    view = _output.document(
        "views",
        {
            "instance": "world",
            "format_name": "frame",
            "format_version": 1,
            "position": {
                "attempt": "r:attempt-1",
                "commit": 1,
                "t": 0,
                "microstep": 0,
                "sequence": 1,
            },
            "sync": True,
            "gap": 0,
            "data": {},
        },
    )
    check_document(view)
    with pytest.raises(AssertionError):
        check_document({**view, "position": []})
    progress = _output.document(
        "progress",
        {
            "run_id": "r",
            "attempt": "r:attempt-1",
            "state": "running",
            "t": 0,
            "commits": 1,
            "messages": 0,
            "routes": {"a.test": {"calls": 1, "bytes": 7}},
            "instances": {"world": {"commits": 1, "t": 0, "controlled_bits": 0}},
            "views_dropped": 0,
        },
    )
    check_document(progress)
    for member, bad in (
        ("routes", {"a.test": {"calls": "one", "bytes": 7}}),
        ("instances", {"world": {"commits": 1}}),
    ):
        with pytest.raises(AssertionError):
            check_document({**progress, member: bad})


def test_install_name_requires_data(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = experiment(tmp_path)
    assert (
        main(["install", str(tmp_path), "--name", "dataset", "-e", str(folder)]) == 64
    )
    assert "--name applies to `install --data`" in capsys.readouterr().err


def test_install_data_accepts_writable_directories_and_reports_version_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.experiment.directory import Experiment

    experiment = Experiment.create(tmp_path / "experiment")
    source = tmp_path / "data"
    source.mkdir()
    (source / "file").write_text("data")
    arguments = ["install", str(source), "--data", "-e", str(experiment.path), "--json"]
    assert main(arguments) == 0
    document = json.loads(capsys.readouterr().out)
    check_document(document)
    assert document["version"] == 1 and document["kind"] == "data"
    source.chmod(0o555)
    try:
        assert main(arguments) == 0
        readonly = json.loads(capsys.readouterr().out)
        check_document(readonly)
        assert readonly["digest"] == document["digest"]
        assert readonly["added"] is False
    finally:
        source.chmod(0o755)


def test_time_and_checkpoint_text() -> None:
    assert _output.seconds_text(34, 5) == "6.8 s"
    assert _output.seconds_text(1, 200) == "0.005 s"
    assert _output.seconds_text(1, 3) == "1/3 s"
    assert _output.short_run("20261213T123456-abcdefgh-first-run") == "first-run"
    info = runs.CheckpointInfo(
        "cp-1-1", "sha256:" + "a" * 64, "scheduled", "run:attempt-1", 1, {"time": 15}
    )
    assert _output.checkpoint_rows([info], 4) == [
        "cp-1-1  at 3.75 s  scheduled  attempt 1"
    ]


@pytest.mark.parametrize(
    "command", [("rerun", "base"), ("restore", "base", "cp"), ("derive", "base", "cp")]
)
@pytest.mark.parametrize("option", ["--isolation", "--level"])
def test_continuations_have_no_isolation_override(
    command: tuple[str, ...], option: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*command, option, "debug"]) == 64
    assert option in capsys.readouterr().err


def test_live_key_notices(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.cli.parser import build_parser
    from awere.cli.run_commands import _attempt_options
    from tests.unit.test_planning_network import keyed

    lock = keyed().lock
    assert lock is not None
    monkeypatch.setenv("PRIVATE_KEY", "secret-value")
    args = build_parser().parse_args(["run", "spec", "--credential", "key=PRIVATE_KEY"])
    options = _attempt_options(args, _output.Output("text"))
    assert options.before_launch is not None
    options.before_launch(lock)
    assert capsys.readouterr().err == "key key → api.example.org\n"


def test_evidence_text_keeps_unicode() -> None:
    from awere.cli.read import _compact

    record = {"reply": "You’re welcome, Zoë."}
    assert _compact(record, ascii_only=False) == '{"reply":"You’re welcome, Zoë."}'
    assert _compact(record) == r'{"reply":"You\u2019re welcome, Zo\u00eb."}'


@pytest.mark.parametrize("answer", [b"+", b"-", b""])
def test_sdk_destination_acknowledgement(
    answer: bytes, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os
    from contextlib import nullcontext

    from awere.cli.run_commands import _show_keys
    from tests.unit.test_planning_network import keyed

    lock = keyed().lock
    assert lock is not None
    reader, writer = os.pipe()
    monkeypatch.setenv("_AWERE_LAUNCH_NOTICE_FD", str(reader))
    os.write(writer, answer)
    os.close(writer)
    with nullcontext() if answer == b"+" else pytest.raises(_output.UsageError):
        _show_keys(_output.Output("json"), lock, "run", None)
    assert "_AWERE_LAUNCH_NOTICE_FD" not in os.environ
    assert (
        json.loads(capsys.readouterr().err)["notices"][0]["code"]
        == "credential_destination"
    )


@pytest.mark.parametrize(
    ("command", "names"),
    [("summary", []), ("checkpoints", []), ("checkpoints", ["cp-1-1"])],
)
def test_checkpoint_file_shows_seconds(
    command: str, names: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.support.vectors import VECTOR_DIRECTORY

    path = VECTOR_DIRECTORY / "exports/checkpoint-file-1.awere-ckpt"
    assert main(["read", command, "--path", str(path), *names]) == 0
    text = capsys.readouterr().out
    assert "c0 5 s" in text and "ticks" not in text


def test_lineage_names_each_change_in_one_short_line() -> None:
    digest = "sha256:" + "a" * 64
    configs = {"ben": {"name": "ben", "memory": 10, "limits": {"a": 1, "b": 2}}}
    changes = [
        {
            "kind": "set_config",
            "instance": "ben",
            "config": {"name": "ben", "memory": 1, "limits": {"a": 1, "b": 3}},
        },
        {"kind": "set_config", "instance": "room", "config": {}},
        {"kind": "rebind", "instance": "ben", "component": {"package_digest": digest}},
        {"kind": "inject", "instance": "room", "port": "hear", "value": 1, "at": "5/2"},
        {"kind": "replace_pending", "input": "input-3", "at": "2", "value": None},
        {"kind": "settings", "failure_preset": "strict"},
    ]
    assert _output.change_lines(changes, configs) == [
        "ben: limits.b 2 -> 3, memory 10 -> 1",
        "room: new configuration",
        "ben: rebound to sha256:aaaaaaaaaaaa",
        "input injected into room.hear at 5/2 s",
        "pending input input-3 replaced: at 2 s, new value",
        'settings: failure_preset "strict"',
    ]
    assert _output.change_lines(changes[:1], None) == ["ben: new configuration"]


@pytest.mark.parametrize("place", ["local", "imported", "missing"])
def test_lineage_notice_names_only_available_sources(
    place: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse
    import shlex
    from contextlib import nullcontext
    from types import SimpleNamespace

    from awere.cli import exchange_commands
    from awere.experiment.directory import Experiment

    experiment = Experiment.create(tmp_path / "study name")
    source = None
    if place == "local":
        source = experiment.runs_directory / "parent"
        source.mkdir()
    elif place == "imported":
        source = experiment.sources_directory / "parent copy.awere-run"
        source.touch()
    target = tmp_path / "derived export.awere-run"
    monkeypatch.setattr(
        operations,
        "open_run",
        lambda *_: nullcontext(
            SimpleNamespace(
                origin=SimpleNamespace(source_run_id="parent"),
                run_id="child",
                lineage=lambda **_: (SimpleNamespace(source=source),),
            )
        ),
    )
    monkeypatch.setattr(exchange_commands, "_name", lambda _, name: name)
    exchange_commands._lineage_hint(
        _output.Output("text"),
        experiment,
        argparse.Namespace(run="child", key="SEALED_KEY", allow_unencrypted=False),
        target,
        "f" * 64,
    )
    lines = capsys.readouterr().err.splitlines()
    assert lines[0] == "note: child branches off from parent"
    if source is None:
        assert lines[1:] == ["  supply a run export of parent separately with --source"]
    else:
        source_export = (
            target.with_name("parent.awere-run") if place == "local" else source
        )
        assert shlex.split(lines[-1]) == [
            "awere-verify",
            "--source",
            str(source_export),
            "--key",
            "SEALED_KEY",
            "--",
            str(target),
        ]
        if place == "local":
            assert shlex.split(lines[-2]) == [
                "awere",
                "export",
                "run",
                "parent",
                "-e",
                str(experiment.path),
                "-o",
                str(source_export),
                "--key",
                "SEALED_KEY",
            ]
        else:
            assert lines[1:-1] == ["  supply the existing source export separately"]


@pytest.mark.parametrize("view", ["trajectory", "records", "progress"])
def test_follow_while_a_run_has_committed_an_output(
    view: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace

    from awere.attempt.records import COMMIT
    from awere.cli import follow
    from tests.support.run_runs import pool_for, start_scenario

    waiting, finished = threading.Event(), threading.Event()

    def wait(_: float) -> None:
        waiting.set()
        assert finished.wait(5)

    monkeypatch.setattr(
        follow, "WalChanges", lambda _: nullcontext(SimpleNamespace(wait=wait))
    )
    arguments = ["read", view, "--path", str(tmp_path), "--jsonl"]

    async def drive() -> list[dict[str, Any]]:
        scenario = FAMILIES["graph"](2)
        controller = await start_scenario(
            tmp_path / "store", scenario, pool_for(scenario)
        )

        def have_output() -> bool:
            return any(
                record.payload.get("deliveries")
                for _, record in controller.store.iterate(
                    controller.attempt_id, only={COMMIT}
                )
            )

        try:
            await asyncio.wait_for(controller._drive(have_output), 5)
            assert have_output() and controller._result is None
            reader = asyncio.create_task(
                asyncio.to_thread(main, [*arguments, "--follow"])
            )
            ready = await asyncio.to_thread(waiting.wait, 5)
            before = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
            await controller.run()
        finally:
            controller.store.close()
            finished.set()
        assert ready and await reader == 0
        return before

    before = asyncio.run(drive())
    stream = before + [
        json.loads(line) for line in capsys.readouterr().out.splitlines()
    ]
    assert [line["format"] for line in stream].count("awere.cli.ended") == 1
    assert stream[-1]["format"] == "awere.cli.ended"
    if view == "progress":
        assert before and before[0]["state"] == "running"
        assert stream[-2]["state"] == "succeeded"
        assert main(["read", view, "--path", str(tmp_path), "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == stream[-2]
    else:
        if view == "trajectory":
            assert before == []
        else:
            assert any(line["record_type"] == COMMIT for line in before)
        assert main(arguments) == 0
        assert stream[:-1] == [
            json.loads(line) for line in capsys.readouterr().out.splitlines()
        ]


def test_foreground_run_and_rerun_both_announce_isolation(capsys, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from typing import cast

    from awere import runs
    from awere.cli.foreground import foreground
    from awere.cli.output import Output

    class StopAfterStart(Exception):
        pass

    class Started:
        lock = SimpleNamespace(
            instances={"component": SimpleNamespace(isolation="debug")},
            dynamic_instances=(),
            digest="digest",
        )
        run_id = "run"
        root = "/run"
        notices = ()

        async def __aenter__(self):
            raise StopAfterStart

        async def __aexit__(self, *exc):
            pass

    async def start():
        return cast(runs.Run, Started())

    monkeypatch.setenv("NO_COLOR", "1")
    for operation in ("run", "rerun"):
        with pytest.raises(StopAfterStart):
            asyncio.run(foreground(start, [], Output("text"), operation=operation))
        assert capsys.readouterr().out.splitlines()[:2] == [
            "isolation: debug (no sandbox)",
            "started run run",
        ]


def test_output_escapes_control_characters_and_preserves_json(capsys, monkeypatch):
    import json

    from awere.base.refusal import Notice
    from awere.cli.output import Output

    crafted = "title\x1b[2A\x7f\x85\u202e"
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    output = Output("text")
    output.document("test", {"name": crafted}, output.stdout.bold("name: ") + crafted)
    shown = capsys.readouterr().out
    assert shown == "\x1b[1mname: \x1b[0m" + r"title\x1b[2A\x7f\x85\u202e" + "\n"

    Output("json").verbatim({"name": crafted}, None)
    assert json.loads(capsys.readouterr().out)["name"] == crafted

    notice = Notice("example", "heading\nuntrusted")
    output.notice(notice, crafted)
    lines = capsys.readouterr().err.splitlines()
    assert lines[0].endswith(r" heading\nuntrusted")
    assert lines[1] == r"  title\x1b[2A\x7f\x85\u202e"

    Output("json").notice(notice, crafted)
    message = json.loads(capsys.readouterr().err)["notices"][0]["message"]
    assert message == f"heading\nuntrusted\n{crafted}"

    field = "heading\nuntrusted\t" + crafted
    output.table_document("test", {"name": field}, [("field", field)])
    assert (
        capsys.readouterr().out
        == "field\t" + r"heading\nuntrusted\ttitle\x1b[2A\x7f\x85\u202e" + "\n"
    )

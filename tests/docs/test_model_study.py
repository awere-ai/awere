"""Execute the guide's files with a local provider and a recording per run."""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import awere_sdk as sdk
import pytest
from awere_sdk.testing import Driver

from docs._tools.sessions import ROOT

GUIDES = ROOT / "docs/guide"


def test_sdk_overview(tmp_path: Path) -> None:
    page = (GUIDES / "components/component.md").read_text()
    package = tmp_path / "chess"
    package.mkdir()
    (package / "__init__.py").touch()
    for name in ("schemas.py", "agent.py"):
        code = page.split(f'title="src/chess/{name}"\n')[1].split("```")[0]
        if name == "schemas.py":
            code = "import awere_sdk as sdk\n\n" + code
        (package / name).write_text(code)
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from awere_sdk.testing import Driver\n"
            "from chess.agent import Agent, Settings\n"
            "with Driver(Agent, config=Settings()) as driver:\n"
            "    driver.run_until(1)\n"
            "    assert driver.evidence == [{'ready': True}]\n",
        ],
        cwd=tmp_path,
        check=True,
    )


EXAMPLES = ROOT / "packages/awere-sdk/src/awere_sdk/_authoring/examples"
FILES = ROOT / "docs/_snippets/guides"


def test_model_drafts_select_the_shipped_run_by_id() -> None:
    from awere.runs.history import open_run

    example = EXAMPLES / "model-bot"
    with open_run(example / "model-live.awere-run") as source:
        run_id = source.run_id
    selectors = []
    for path in (example / "drafts").glob("*.json"):
        draft = json.loads(path.read_text(encoding="utf-8"))
        for route in draft.get("network", {}).get("routes", {}).values():
            target = route["target"]
            if isinstance(target, dict) and "recording" in target:
                selectors.append(target["recording"]["run"])
            if "cache" in route:
                selectors.append(route["cache"]["run"])
    assert set(selectors) == {run_id}


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWERE_NETWORK_BINDINGS", '{"provider":"openrouter.ai"}')
    monkeypatch.setenv("AWERE_MODEL_PROVIDER", "awere-provider-placeholder")
    monkeypatch.syspath_prepend(str(EXAMPLES / "meeting/src"))
    monkeypatch.syspath_prepend(str(FILES))


def test_recorded_chat(provider: None, monkeypatch: pytest.MonkeyPatch) -> None:
    setup = json.loads((EXAMPLES / "model-bot/drafts/model-recorded.json").read_text())
    monkeypatch.syspath_prepend(str(EXAMPLES / "model-bot/src"))
    from model_bot.bot import Bot
    from model_bot.external.memory_bot_message_v1_0 import Message
    from model_bot.schemas import Config

    from awere.runs.history import open_run, source_recording

    with open_run(EXAMPLES / "model-bot/model-live.awere-run") as history:
        recording = source_recording(history, "openrouter.ai")
    exchanges = iter(recording.entries("openrouter.ai"))

    def recorded(request: sdk.FetchRequest) -> sdk.Fetched:
        row = next(exchanges)
        assert row.request and row.response
        request_body, response_body = row.request["body"], row.response["body"]
        assert isinstance(request_body, dict) and isinstance(response_body, dict)
        assert request.body == recording.body(request_body)
        return sdk.Fetched(200, (), recording.body(response_body))

    config = Config.from_json(setup["instances"]["bot"]["config"])
    with Driver(Bot, config=config, network=recorded) as bot:
        for i, line in enumerate(
            setup["instances"]["user"]["config"]["lines"], start=1
        ):
            bot.inject(Bot.hears, Message(text=line), at=i)
            bot.run_until(i)
        answers = [out.value.text for out in bot.outputs(Bot.says)]
        assert len(answers) == 3 and all(answers)
        assert list(exchanges) == []


def test_model_study(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider: None,
) -> None:
    for folder, name in (
        ("model-meeting", "meeting"),
        ("model-bot-reference", "model-bot"),
    ):
        shutil.copytree(EXAMPLES / name / "drafts", tmp_path / folder / "drafts")
    monkeypatch.chdir(tmp_path / "model-meeting")
    guest = importlib.import_module("custom_agent")
    attendee = importlib.import_module("meeting.attendee")
    room = importlib.import_module("meeting.room")
    study = importlib.import_module("model_study")
    recordings = {}
    evidence = {}
    specs = {}

    def drive(name, recorded):
        spec = specs[name]
        inputs = spec["instances"]
        calls = recordings.setdefault(name, [])
        pending = iter(calls)

        def provider_call(request):
            assert (
                request.route == "openrouter.ai"
                and request.path == "/api/v1/chat/completions"
            )
            if recorded:
                body, reply = next(pending)
                assert body == request.body
                return reply
            payload = json.loads(request.body)
            assert payload["model"] == "openai/gpt-4.1-mini"
            assert "Friday" in payload["messages"][0]["content"]
            reply = sdk.Fetched(
                200, (), b'{"choices":[{"message":{"content":"Friday"}}]}'
            )
            calls.append((request.body, reply))
            return reply

        with ExitStack() as stack:
            world = stack.enter_context(Driver(room.Room, config=room.Limits()))
            people = []
            for person in room.ORDER:
                row = inputs[person]
                agent = (
                    guest.Guest
                    if row["component"] == "meeting.guest"
                    else attendee.Attendee
                )
                cfg = guest.Schedule.from_json(row["config"])
                people.append(
                    (
                        agent,
                        stack.enter_context(
                            Driver(agent, config=cfg, network=provider_call)
                        ),
                    )
                )
            world.run_until(1)
            for i in range(3):
                turn = world.outputs(room.Room.floor)[-1].value
                for agent, bot in people:
                    bot.inject(agent.listen, turn, at=i * 2 + 1)
                    bot.run_until(i * 2 + 2)
                speaker, bot = people[i]
                (message,) = bot.outputs(speaker.speak)
                world.inject(room.Room.hear, message.value, at=i * 2 + 2)
                world.run_until(i * 2 + 3)
            assert world.evidence[-1] == {"day": "Friday", "messages": 3}
            evidence[name + ("-recorded" if recorded else "")] = world.evidence
            assert len(calls) == int(name.split("-")[1])
            if recorded:
                assert list(pending) == []

    class Experiment:
        def run(self, spec, *, name, credentials):
            assert credentials == {"provider": "fake"}
            assert spec["options"]["failure_preset"] == "strict"
            specs[name] = spec
            drive(name, False)
            return SimpleNamespace(name=name, state="succeeded")

        def read_evidence(self, run):
            return [
                SimpleNamespace(record=item)
                for item in evidence[getattr(run, "name", run)]
            ]

    def rerun(args, **kwargs):
        name = args[2]
        assert args == [
            "awere",
            "rerun",
            name,
            "--name",
            name + "-recorded",
            "--source",
            "openrouter.ai=recorded",
            "--json",
        ]
        drive(name, True)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(study, "subprocess", SimpleNamespace(run=rerun))
    study.compare(Experiment(), "fake")
    table = capsys.readouterr().out.splitlines()
    assert len(recordings) == 9 and len(table) == 10
    assert table[0].split() == ["Models", "Trial", "Day", "Messages", "Same"]
    for count in (1, 2, 3):
        for trial in (1, 2, 3):
            assert specs[f"run-{count}-{trial}"] == specs[f"run-{count}-1"]
            assert f"{count} {trial} Friday 3 True" in table[1:]


@pytest.mark.parametrize(
    "body", [b"invalid", b'{"choices":[{"message":{"content":"Tuesday"}}]}']
)
def test_guest_refuses_unusable_answer(provider: None, body: bytes) -> None:
    guest = importlib.import_module("custom_agent")
    with Driver(
        guest.Guest,
        config=guest.Schedule(name="ana", busy=["Tuesday"]),
        network=lambda request: sdk.Fetched(200, (), body),
    ) as driver:
        driver.inject(
            guest.Guest.listen,
            guest.Turn(next_speaker="ana", remark=guest.Remark(text="")),
            at=1,
        )
        with pytest.raises(sdk.AuthorError):
            driver.run_until(2)

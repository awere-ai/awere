"""Check chat requests and replies using the Driver's network handler."""

import json

import awere_sdk as sdk
import pytest
from awere_sdk.testing import Driver

from model_bot.bot import PROVIDER_TOKEN, Bot
from model_bot.external.memory_bot_message_v1_0 import Message
from model_bot.schemas import Config


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWERE_NETWORK_BINDINGS", '{"provider":"chat.example"}')
    monkeypatch.setenv(PROVIDER_TOKEN, "test-placeholder")


def test_conversation(provider: None) -> None:
    requests = []

    def network(request: sdk.FetchRequest) -> sdk.Fetched:
        assert request.method == "POST"
        assert (request.route, request.path) == ("chat.example", "/v1/chat/completions")
        assert dict(request.headers)["authorization"] == "Bearer test-placeholder"
        requests.append(json.loads(request.body))
        text = ("OK.", "Ana")[len(requests) - 1]
        return sdk.Fetched(
            200, (), json.dumps({"choices": [{"message": {"content": text}}]}).encode()
        )

    with Driver(
        Bot,
        config=Config(model="test", system="Remember."),
        network=network,
    ) as driver:
        driver.inject(Bot.hears, Message(text="My name is Ana."), at=1)
        driver.run_until(1)
        assert [row.value.text for row in driver.outputs(Bot.says)] == ["OK."]
        with driver.restored(driver.capture()) as restored:
            restored.inject(Bot.hears, Message(text="What is my name?"), at=2)
            restored.run_until(3)
            assert [row.value.text for row in restored.outputs(Bot.says)] == ["Ana"]

    assert requests == [
        {
            "model": "test",
            "messages": [
                {"role": "system", "content": "Remember."},
                {"role": "user", "content": "My name is Ana."},
            ],
        },
        {
            "model": "test",
            "messages": [
                {"role": "system", "content": "Remember."},
                {"role": "user", "content": "My name is Ana."},
                {"role": "assistant", "content": "OK."},
                {"role": "user", "content": "What is my name?"},
            ],
        },
    ]


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (429, b"", "HTTP 429"),
        (200, b"invalid JSON", "invalid reply"),
        (200, b'{"choices":[{"message":{"content":null}}]}', "invalid reply"),
    ],
)
def test_invalid_reply(provider: None, status: int, body: bytes, error: str) -> None:
    with Driver(
        Bot,
        config=Config(model="test"),
        network=lambda _: sdk.Fetched(status, (), body),
    ) as driver:
        driver.inject(Bot.hears, Message(text="Hello."), at=1)
        with pytest.raises(sdk.AuthorError, match=error):
            driver.run_until(2)

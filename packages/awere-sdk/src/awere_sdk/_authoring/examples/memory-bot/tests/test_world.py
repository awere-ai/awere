"""Exercise the bot, including a restore between turns."""

from awere_sdk.testing import Driver

from memory_bot.bot import Bot
from memory_bot.schemas import BotConfig, Message


def test_reply() -> None:
    with Driver(Bot, config=BotConfig(), check_restore=True) as driver:
        lines = ["My name is Ana.", "My city is Lima.", "What is my name?"]
        for t, text in enumerate(lines):
            driver.inject(Bot.hears, Message(text=text), at=t)
        driver.run_until(3)
        replies = [row.value.text for row in driver.outputs(Bot.says)]
        assert replies == ["OK.", "OK.", "Ana"]

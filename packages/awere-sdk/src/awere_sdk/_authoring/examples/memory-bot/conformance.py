"""Exercise a short conversation on each side."""

import awere_sdk as sdk

from memory_bot.bot import Bot
from memory_bot.schemas import BotConfig, Config, Message
from memory_bot.user import User

lines = ["My name is Ana.", "What is my name?"]
user = sdk.Scenario(
    User,
    config=Config(lines=lines),
    end=5,
    injections=[
        sdk.inject(User.hears, Message(text=reply), at=t)
        for t, reply in [(2, "OK."), (4, "Ana")]
    ],
    deterministic=True,
    run_ending=True,
)
bot = sdk.Scenario(
    Bot,
    config=BotConfig(),
    end=3,
    injections=[
        sdk.inject(Bot.hears, Message(text=text), at=t) for t, text in enumerate(lines)
    ],
    deterministic=True,
)

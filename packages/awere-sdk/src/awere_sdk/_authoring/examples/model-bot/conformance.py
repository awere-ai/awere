"""Check startup without a provider binding."""

import awere_sdk as sdk

from model_bot.bot import Bot
from model_bot.schemas import Config

scenario = sdk.Scenario(Bot, config=Config(model="example-model"), end=1)

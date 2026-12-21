"""Reply to each message using a chat-completions endpoint."""

import json
import os

import awere_sdk as sdk

from model_bot.external.memory_bot_message_v1_0 import Message
from model_bot.schemas import Config

PROVIDER_TOKEN = "AWERE_MODEL_PROVIDER"


class Bot(sdk.Component[Config, list[dict[str, str]]]):
    deterministic = True
    hears = sdk.In(Message)
    says = sdk.Out(Message)
    network = (
        sdk.Need(
            "provider",
            bound=True,
            optional=True,
            credentials=(
                sdk.Mediated(
                    "provider",
                    header="authorization",
                    prefix="Bearer ",
                    environment=PROVIDER_TOKEN,
                ),
            ),
        ),
    )

    def check_config(self, config: Config) -> None:
        if (
            not config.path.startswith("/")
            or config.path.startswith("//")
            or any(char in config.path for char in "?#")
        ):
            raise sdk.Invalid("/path", "use an absolute path within the provider route")

    def initialize(self, ctx: sdk.Context, config: Config) -> list[dict[str, str]]:
        return []

    @hears.handler
    def respond(self, ctx: sdk.Context, event: sdk.Input[Message]) -> None:
        host = ctx.network_bindings.get("provider")
        if host is None:
            raise sdk.AuthorError(
                "Bind the provider network need before sending messages"
            )

        messages = [*self.state, {"role": "user", "content": event.value.text}]
        body = {
            "model": self.config.model,
            "messages": [{"role": "system", "content": self.config.system}, *messages],
        }
        reply = ctx.fetch(
            "POST",
            f"https://{host}{self.config.path}",
            headers={
                "authorization": f"Bearer {os.environ[PROVIDER_TOKEN]}",
                "content-type": "application/json",
            },
            body=json.dumps(body).encode(),
        )
        if reply.status != 200:
            raise sdk.AuthorError(f"Chat completions returned HTTP {reply.status}")
        try:
            text = json.loads(reply.body)["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise sdk.AuthorError(
                "Chat completions returned an invalid reply"
            ) from None
        if not isinstance(text, str) or not text.strip():
            raise sdk.AuthorError("Chat completions returned an invalid reply")

        self.state = [*messages, {"role": "assistant", "content": text}]
        ctx.emit(self.says, Message(text=text))

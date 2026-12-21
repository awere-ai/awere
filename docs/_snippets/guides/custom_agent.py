# --8<-- [start:request]
import json
import os

import awere_sdk as sdk
from meeting.attendee import DAYS
from meeting.schemas import Remark, Schedule, Turn


def ask(ctx, prompt, history, free):
    body = {
        "model": "openai/gpt-4.1-mini",
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": history or "Start."},
        ],
    }
    host = ctx.network_bindings["provider"]
    token = os.environ["AWERE_MODEL_PROVIDER"]
    reply = ctx.fetch(
        "POST",
        f"https://{host}/api/v1/chat/completions",
        headers={
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
        },
        body=json.dumps(body).encode(),
    )
    if reply.status != 200:
        raise sdk.AuthorError(f"Chat returned HTTP {reply.status}")
    try:
        data = json.loads(reply.body)
        day = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise sdk.AuthorError("Cannot read the model reply") from None
    if day not in free:
        raise sdk.AuthorError("Expected one free weekday")
    return day


# --8<-- [end:request]


# --8<-- [start:provider]
PROVIDER = (
    sdk.Need(
        "provider",
        bound=True,
        credentials=(
            sdk.Mediated(
                "provider",
                header="authorization",
                prefix="Bearer ",
                environment="AWERE_MODEL_PROVIDER",
            ),
        ),
    ),
)
# --8<-- [end:provider]


# --8<-- [start:guest]
class Guest(sdk.Component[Schedule, list[str]]):
    deterministic = True
    lookahead = "1/2"
    listen = sdk.In(Turn)
    speak = sdk.Out(Remark)
    network = PROVIDER

    def initialize(self, ctx, config):
        return []

    @listen.handler
    def hear(self, ctx, event):
        turn = event.value
        if turn.remark.text:
            self.state.append(turn.remark.text)
        if turn.next_speaker != self.config.name:
            return

        free = [day for day in DAYS if day not in self.config.busy]
        prompt = (
            f"You are {self.config.name}. Free days: {free}. "
            "Agree if possible. Avoid rejected days. "
            "Return just one free weekday, without punctuation."
        )
        history = "\n".join(self.state[-self.config.memory :])
        day = ask(ctx, prompt, history, free)
        old = turn.remark.day
        ruled_out = old if old in self.config.busy else ""
        reason = f"I can't do {old}. " if ruled_out else ""
        text = f"{day} works for me." if old == day else f"How about {day}?"
        answer = Remark(text=reason + text, day=day, ruled_out=ruled_out)
        ctx.emit(self.speak, answer, after="1/2")


# --8<-- [end:guest]

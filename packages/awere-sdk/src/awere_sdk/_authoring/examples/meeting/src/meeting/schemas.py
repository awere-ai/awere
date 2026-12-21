"""The room passes on each remark and announces who speaks next."""

from typing import Annotated, Literal

import awere_sdk as sdk

type Day = Literal["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]


@sdk.schema(id="meeting.remark", version="1.0")
class Remark(sdk.Struct):
    text: str
    day: str = ""
    ruled_out: str = ""


@sdk.schema(id="meeting.turn", version="1.0")
class Turn(sdk.Struct):
    next_speaker: str
    remark: Remark


@sdk.schema(id="meeting.schedule", version="1.0")
class Schedule(sdk.Struct):
    name: str
    busy: list[Day]
    memory: Annotated[int, sdk.Min(1)] = 10


@sdk.schema(id="meeting.limits", version="1.0")
class Limits(sdk.Struct):
    messages: Annotated[int, sdk.Min(1)] = 18

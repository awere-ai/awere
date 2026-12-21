"""Check both sides of a proposal."""

import awere_sdk as sdk

from meeting.attendee import Attendee
from meeting.room import Room
from meeting.schemas import Limits, Remark, Schedule, Turn

proposal = Remark(day="Tuesday", text="How about Tuesday?")
room = sdk.Scenario(
    Room,
    config=Limits(),
    end=3,
    injections=[sdk.inject(Room.hear, proposal, at=1)],
    deterministic=True,
)
attendee = sdk.Scenario(
    Attendee,
    config=Schedule(name="ben", busy=[]),
    end=3,
    injections=[
        sdk.inject(Attendee.listen, Turn(next_speaker="ben", remark=proposal), at=1)
    ],
    deterministic=True,
)

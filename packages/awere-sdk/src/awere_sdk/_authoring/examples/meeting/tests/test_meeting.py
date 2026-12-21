"""Check that the conversation stops and memory survives a restore."""

from awere_sdk.testing import Driver

from meeting.attendee import Attendee
from meeting.room import Room
from meeting.schemas import Limits, Remark, Schedule, Turn


def test_message_limit() -> None:
    with Driver(Room, config=Limits(messages=1), check_restore=True) as driver:
        driver.inject(Room.hear, Remark(day="Monday", text="How about Monday?"), at=1)
        driver.run_until(2)
        assert driver.evidence[-1] == {"day": None, "messages": 1}
        assert driver.outputs(Room.floor)[-1].value.next_speaker == ""


def test_attendee_remembers() -> None:
    config = Schedule(name="ben", busy=["Wednesday"])
    with Driver(Attendee, config=config, check_restore=True) as driver:
        objection = Remark(text="I can't do Monday.", ruled_out="Monday")
        driver.inject(Attendee.listen, Turn(next_speaker="ana", remark=objection), at=1)
        proposal = Remark(text="How about Wednesday?", day="Wednesday")
        driver.inject(Attendee.listen, Turn(next_speaker="ben", remark=proposal), at=2)
        driver.run_until(3)
        assert driver.outputs(Attendee.speak)[0].value.day == "Tuesday"

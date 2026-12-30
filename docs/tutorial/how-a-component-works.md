---
description: Trace a meeting turn through the Python code that handles messages and saves state.
minutes: 10
prerequisite: "1.4"
download: none
---

# 1.5 How a component works

Follow one turn of the meeting through the Python code you ran. Return from
`copy` to `my-study`.

```bash
cd ~/awere-tutorial/my-study
```

The code is in `my-study/meeting/src/`.

## Two components, four instances

The meeting is made of two [components](../guide/glossary.md#component), each in its own file.

- `Attendee` in `attendee.py` has three [instances](../guide/glossary.md#instance), Ana, Ben and Chloe.
- `Room` in `room.py` is the chair. It runs once. It passes on what was said and
  decides who speaks next.

Attendees never talk to each other directly. Everything goes through the room, and the two
directions carry different things:

| | From | To | Says |
|---|---|---|---|
| `Remark` | one attendee | the room | "I can't do Monday. How about Tuesday?" |
| `Turn` | the room | all three attendees | "Chloe said that. Ana, you are next." |

An attendee knows only what it wants to say, not whose turn comes after. The room knows the
order, but has no opinion about the days. That is why there are two.

Everyone hears each objection.

## Start with Ben

Open `meeting/src/meeting/attendee.py`. The Python software development kit
(**[SDK](../guide/glossary.md#sdk)**) supplies the classes that let your program
talk to AWERE.

```{.python title="meeting/src/meeting/attendee.py"}
import awere_sdk as sdk

from meeting.schemas import Remark, Schedule, Turn
```

```{.python title="meeting/src/meeting/attendee.py"}
class Attendee(sdk.Component[Schedule, State]):
    lookahead = "1/2"
    deterministic = True

    listen = sdk.In(Turn)
    speak = sdk.Out(Remark)
```

```json title="drafts/meeting-setup.json"
    {
      "from": "room.floor",
      "to": "ben.listen"
    },
```

A **[port](../guide/glossary.md#port)** is a named input or output for messages.
The room’s `floor = sdk.Out(Turn)` sends to Ben’s
`listen = sdk.In(Turn)` through the connection above. Ana and Chloe have
their own connections to the same output, so one `Turn` sent on `floor` reaches all three.

The two types in brackets name its settings and the [state](../guide/glossary.md#state)
it remembers between calls.
**[Lookahead](../guide/glossary.md#lookahead)** promises that any reply
will arrive at least half a second later in
[logical time](../guide/glossary.md#logical-time).
`deterministic = True` promises the same answers given the same settings,
state and inputs.

## What comes in and goes out?

Open `meeting/src/meeting/schemas.py`. A `Struct` names the fields of a value
and their types. `@sdk.schema` registers it as a [schema](../guide/glossary.md#schema). Fields without defaults are required.

```{.python title="meeting/src/meeting/schemas.py"}
@sdk.schema(id="meeting.remark", version="1.0")
class Remark(sdk.Struct):
    text: str
    day: str = ""
    ruled_out: str = ""


@sdk.schema(id="meeting.turn", version="1.0")
class Turn(sdk.Struct):
    next_speaker: str
    remark: Remark
```

A `Remark` is what one attendee says. The sentence in `text` is for you to read. The
programs do not try to understand it. They use the other two fields, which say the
same thing in a form that is easy to compare. Take Chloe's line from step 1.1,
"I can't do Monday. How about Tuesday?":

| Field | Value | What it tells the others |
|---|---|---|
| `text` | `I can't do Monday. How about Tuesday?` | Nothing, it is for people |
| `day` | `Tuesday` | The day she suggests |
| `ruled_out` | `Monday` | The day she cannot do |

Chloe sends this `Remark` to the room. The room puts it into a `Turn`, adds who
speaks next, and sends the `Turn` to all three attendees:

| Field | Value | What it tells the others |
|---|---|---|
| `next_speaker` | `ana` | It is Ana's turn now |
| `remark` | Chloe's `Remark`, unchanged | What was just said |

```{.python title="meeting/src/meeting/schemas.py"}
@sdk.schema(id="meeting.schedule", version="1.0")
class Schedule(sdk.Struct):
    name: str
    busy: list[Day]
    memory: Annotated[int, sdk.Min(1)] = 10
```

Settings are structs too. `Day` allows the five weekday names.
`sdk.Min(1)` explains the refusal in step 1.2. Each instance
gets its own `config` from the [run spec](../guide/glossary.md#run-spec).
Ben gets `name="ben"`, Wednesday and Thursday busy, and memory 10.

## What happens on a turn?

<div class="awere-figure" role="img" aria-labelledby="message-handler-desc">
--8<-- "docs/assets/diagrams/message-handler.svg"
</div>

Back in `attendee.py`, `@listen.handler` tells AWERE to call `hear`
whenever a turn arrives. The **[handler](../guide/glossary.md#handler)**
reads the [input](../guide/glossary.md#input) value from `event.value`. You don’t write a loop to wait for it.

```{.python title="meeting/src/meeting/attendee.py"}
    @listen.handler
    def hear(self, ctx: sdk.Context, event: sdk.Input[Turn]) -> None:
        turn = event.value
        if turn.remark.text:
            # Even an acceptance takes up one place in memory.
            self.state.recent.append(turn.remark.ruled_out)
            self.state.recent = self.state.recent[-self.config.memory :]
```

Every listener adds the objection to its list, or an empty string
for an acceptance. The last line keeps only the last `self.config.memory`
entries. Only the named speaker replies.

```{.python title="meeting/src/meeting/attendee.py"}
        if turn.next_speaker == self.config.name:
            ctx.emit(self.speak, self.reply(turn.remark.day), after="1/2")
```

`ctx` is the [context](../guide/glossary.md#context) AWERE gives the handler to act in the study.
`reply` chooses a `Remark`. `emit` sends it through `speak`.
`after` schedules delivery in logical seconds. The room receives Ana’s reply
at 4 seconds. If the handler fails, AWERE discards its scheduled work.

## Where did Ben forget Monday?

```{.python title="meeting/src/meeting/attendee.py"}
@dataclass
class State:
    recent: list[str] = field(default_factory=list)
```

At a fresh start AWERE calls `initialize(ctx, config)` once.
Its `return State()` gives each attendee a new empty list.
AWERE saves `self.state` at a [checkpoint](../guide/glossary.md#checkpoint).
When starting there, it calls `restore` instead.

```{.python title="meeting/src/meeting/attendee.py"}
    def initialize(self, ctx: sdk.Context, config: Schedule) -> State:
        return State()

    def restore(
        self, ctx: sdk.Context, config: Schedule, state: State, *, previous: Schedule
    ) -> State:
        state.recent = state.recent[-config.memory :]
        return state
```

`state` holds the saved memory. `previous` has the old settings and
`config` has the settings to use now. The returned state becomes
`self.state`. In the branch Ben kept only Chloe’s objection. When Ana
ruled out Tuesday, that new entry pushed Monday out.

## Now open the room

The room starts the conversation with a **[timer](../guide/glossary.md#timer)**,
which schedules a handler call at a chosen time.
Open `meeting/src/meeting/room.py`.

```{.python title="meeting/src/meeting/room.py"}
    start = sdk.Timer()
    hear = sdk.In(Remark)
    floor = sdk.Out(Turn)

    def initialize(self, ctx: sdk.Context, config: Limits) -> State:
        ctx.set_timer(self.start, at=0)
        return State()
```

`set_timer` schedules `@start.handler` once at the time given by `at`.
`initialize` sets the timer because it cannot send messages.

At zero the room gives Ana the first turn, with an empty remark.

```{.python title="meeting/src/meeting/room.py"}
    @start.handler
    def begin(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.emit(
            self.floor,
            Turn(next_speaker=ORDER[0], remark=Remark(text="")),
            after="1/2",
        )
```

When a reply arrives, `@hear.handler` calls `relay`.

```{.python title="meeting/src/meeting/room.py"}
    @hear.handler
    def relay(self, ctx: sdk.Context, event: sdk.Input[Remark]) -> None:
        state, remark = self.state, event.value
        speaker = ORDER[state.count % len(ORDER)]
        ctx.evidence({"speaker": speaker, "text": remark.text})
```

`ORDER` lists Ana, Ben and Chloe. The count cycles through them. `evidence` writes the row
you read in step 1.1. After agreement the room announces no next speaker.
Nobody replies, and the run ends.

This is also how the logical clock moves. It does not tick. It jumps to the next thing that is
due, a message or a timer, and nobody waits for the time in between. When nothing is due any
more, the run is over, even if the spec allows 20 seconds. Without the room's
timer, this one would end at once with nothing said.

## Go further

| Names | Where to look |
|---|---|
| `Component`, `In`, `Out` | [Classes and ports](../guide/components/component.md) |
| `Struct`, `config` | [Messages and settings](../guide/components/schemas-and-config.md) |
| `initialize`, `state`, `restore` | [Saving memory](../guide/state/index.md) |
| `handler`, `ctx`, `emit`, `end` | [Reacting to an input](../guide/components/component-handlers.md) |
| `Timer`, `set_timer`, `after`, `lookahead` | [Timing](../guide/time/time.md) |
| `evidence` | [Writing results](../guide/evidence/evidence-and-views.md) |
| `deterministic` | [Checking declarations](../guide/components/grades.md) |
